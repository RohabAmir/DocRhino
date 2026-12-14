"""
/api/v1/workspaces/{workspace_id}: documents, questions and dashboard stats.

Upload flow (files never pass through this server):
  1. POST /documents             -> row in 'uploading' + signed storage URL
  2. browser PUTs the file to storage
  3. POST /documents/{id}/complete -> 'queued'; a worker indexes it
  4. GET  /documents/{id}         -> poll status / progress
"""

import logging
import re
import uuid
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import RedirectResponse
from psycopg import errors as pg_errors
from pydantic import BaseModel, Field

from ..auth.deps import WorkspaceCtx, workspace
from ..auth.permissions import Perm
from ..core.config import settings
from ..core.db import db
from ..core.ratelimit import RateLimiter
from ..services import audit, plans, rag
from ..services.analytics import dashboard_stats
from ..services.ingest import document_payload, ext_of, worker
from ..services.storage import StorageError, object_path, storage

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/workspaces/{workspace_id}", tags=["Documents"])
_ask_limiter = RateLimiter(settings.rate_limit_ask_per_minute)

_DOC_SELECT = """SELECT d.*, u.full_name AS uploader_name, u.email AS uploader_email
                 FROM docrhino.documents d LEFT JOIN docrhino.users u ON u.id = d.uploaded_by"""


class NewDocument(BaseModel):
    filename: str = Field(..., min_length=1, max_length=255)
    size_bytes: int = Field(..., gt=0)
    sha256: Optional[str] = Field(None, pattern=r"^[0-9a-f]{64}$",
                                  description="Lets us skip files already in the workspace")
    mime: Optional[str] = Field(None, max_length=120)


async def _get_doc(cur, document_id: str):
    try:
        uuid.UUID(document_id)
    except ValueError:
        raise HTTPException(404, "Document not found.")
    await cur.execute(_DOC_SELECT + " WHERE d.id = %s", (document_id,))
    row = await cur.fetchone()
    if not row:
        raise HTTPException(404, "Document not found.")
    return row


@router.get("/documents")
async def list_documents(ctx: WorkspaceCtx = Depends(workspace(Perm.READ))):
    async with db.tenant(ctx.workspace_id) as cur:
        await cur.execute(_DOC_SELECT + " WHERE d.status <> 'uploading' ORDER BY d.created_at DESC")
        return [document_payload(r) for r in await cur.fetchall()]


@router.post("/documents", status_code=201)
async def create_document(body: NewDocument, ctx: WorkspaceCtx = Depends(workspace(Perm.DOCS_WRITE))):
    """Register an upload and get a signed URL to PUT the file to."""
    if not storage.available:
        raise HTTPException(503, "File storage is unavailable right now.")
    name = re.sub(r"[\x00-\x1f/\\]", "", body.filename).strip()[:255] or "document"
    if body.size_bytes > settings.max_upload_mb * 1024 * 1024:
        raise HTTPException(413, f"{name} is larger than the {settings.max_upload_mb} MB limit.")
    plan = plans.plan_of(ctx.plan)
    async with db.tenant(ctx.workspace_id) as cur:
        if body.sha256:
            await cur.execute(_DOC_SELECT + " WHERE d.sha256 = %s AND d.status <> 'failed'", (body.sha256,))
            dup = await cur.fetchone()
            if dup:
                return {"duplicate": True, "document": document_payload(dup)}
        use = await plans.usage(cur)
        plans.enforce(use["documents"] < plan.documents,
                      f"The {plan.name} plan holds {plan.documents} documents. Delete some to add more.")
        plans.enforce(use["storage_bytes"] + body.size_bytes <= plan.storage_mb * 1024 * 1024,
                      f"This upload would exceed the {plan.name} plan's {plan.storage_mb // 1024} GB of storage.")
        await cur.execute("SELECT gen_random_uuid() AS id")
        doc_id = str((await cur.fetchone())["id"])
        path = object_path(ctx.workspace_id, doc_id, name)
        try:
            await cur.execute(
                """INSERT INTO docrhino.documents
                     (id, workspace_id, name, ext, mime, size_bytes, sha256, storage_path, uploaded_by)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (doc_id, ctx.workspace_id, name, ext_of(name), body.mime, body.size_bytes, body.sha256,
                 path, ctx.principal.user_id))
        except pg_errors.UniqueViolation:
            raise HTTPException(409, f"{name} is already being uploaded.")
    try:
        upload_url = await storage.create_upload_url(path)
    except StorageError as e:
        logger.error("Couldn't sign upload: %s", e)
        async with db.tenant(ctx.workspace_id) as cur:
            await cur.execute("DELETE FROM docrhino.documents WHERE id = %s", (doc_id,))
        raise HTTPException(502, "Couldn't prepare the upload. Please try again.")
    return {"duplicate": False, "document_id": doc_id, "upload_url": upload_url}


@router.post("/documents/{document_id}/complete")
async def complete_upload(document_id: str, ctx: WorkspaceCtx = Depends(workspace(Perm.DOCS_WRITE))):
    """The browser finished uploading: queue the document for indexing."""
    async with db.tenant(ctx.workspace_id) as cur:
        doc = await _get_doc(cur, document_id)
        if doc["status"] != "uploading":
            return document_payload(doc)
        await cur.execute(
            """UPDATE docrhino.documents SET status = 'queued', stage = 'queued', updated_at = now()
               WHERE id = %s RETURNING *""", (document_id,))
        doc = {**doc, **(await cur.fetchone())}
        await audit.record(cur, ctx, "document.uploaded", target_type="document", target_id=document_id,
                           target_label=doc["name"], metadata={"size_bytes": doc["size_bytes"]})
    worker.notify()
    return document_payload(doc)


@router.get("/documents/{document_id}")
async def get_document(document_id: str, ctx: WorkspaceCtx = Depends(workspace(Perm.READ))):
    async with db.tenant(ctx.workspace_id) as cur:
        return document_payload(await _get_doc(cur, document_id))


@router.post("/documents/{document_id}/retry")
async def retry_document(document_id: str, ctx: WorkspaceCtx = Depends(workspace(Perm.DOCS_WRITE))):
    async with db.tenant(ctx.workspace_id) as cur:
        doc = await _get_doc(cur, document_id)
        if doc["status"] not in ("failed", "ready"):
            raise HTTPException(409, "This document is already being processed.")
        await cur.execute(
            """UPDATE docrhino.documents SET status = 'queued', stage = 'queued', error = NULL, attempts = 0,
                 progress = 0, updated_at = now() WHERE id = %s RETURNING *""", (document_id,))
        doc = {**doc, **(await cur.fetchone())}
        await audit.record(cur, ctx, "document.reindexed", target_type="document", target_id=document_id,
                           target_label=doc["name"])
    worker.notify()
    return document_payload(doc)


@router.get("/documents/{document_id}/download")
async def download_document(document_id: str, ctx: WorkspaceCtx = Depends(workspace(Perm.READ))):
    """Redirect to a 5-minute signed URL for the original file."""
    async with db.tenant(ctx.workspace_id) as cur:
        doc = await _get_doc(cur, document_id)
    try:
        url = await storage.signed_download_url(doc["storage_path"], doc["name"])
    except StorageError:
        raise HTTPException(404, "The original file is no longer available.")
    return RedirectResponse(url, status_code=307)


@router.delete("/documents/{document_id}")
async def delete_document(document_id: str, ctx: WorkspaceCtx = Depends(workspace(Perm.DOCS_WRITE))):
    async with db.tenant(ctx.workspace_id) as cur:
        doc = await _get_doc(cur, document_id)
        await cur.execute("DELETE FROM docrhino.documents WHERE id = %s", (document_id,))  # chunks cascade
        await audit.record(cur, ctx, "document.deleted", target_type="document", target_id=document_id,
                           target_label=doc["name"], metadata={"chunks": doc["chunk_count"]})
    await storage.remove([doc["storage_path"]])
    return {"status": "deleted", "deleted_chunks": doc["chunk_count"]}


# --------------------------------------------------------------------------- questions

class AskIn(BaseModel):
    question: str = Field(..., min_length=1, max_length=2000)
    top_k: int = Field(6, ge=1, le=20)
    document_ids: Optional[List[str]] = Field(None, max_length=50,
                                              description="Limit the search to these documents")


@router.post("/ask", tags=["Questions"])
async def ask(body: AskIn, ctx: WorkspaceCtx = Depends(workspace(Perm.ASK))):
    """Answer from this workspace's documents, with [passage] citations."""
    _ask_limiter.check(f"{ctx.workspace_id}:{ctx.principal.id}", "questions")
    plan = plans.plan_of(ctx.plan)
    async with db.tenant(ctx.workspace_id) as cur:
        await cur.execute("SELECT count(*) AS n FROM docrhino.queries WHERE created_at >= date_trunc('month', now())")
        used = (await cur.fetchone())["n"]
    plans.enforce(used < plan.questions_per_month,
                  f"This workspace has used its {plan.questions_per_month} questions for this month.")
    doc_ids = None
    if body.document_ids:
        try:
            doc_ids = [str(uuid.UUID(d)) for d in body.document_ids]
        except ValueError:
            raise HTTPException(422, "document_ids must be document ids.")

    result = await rag.answer(ctx.workspace_id, body.question.strip(), body.top_k, doc_ids)

    if not result.get("error"):
        row = rag.query_log_row(body.question, result)
        async with db.tenant(ctx.workspace_id) as cur:
            await cur.execute(
                """INSERT INTO docrhino.queries (workspace_id, user_id, api_key_id, question, answered,
                     latency_ms, top_similarity, cited_docs) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)""",
                (ctx.workspace_id, ctx.principal.user_id, ctx.principal.api_key_id, row["question"],
                 row["answered"], row["latency_ms"], row["top_similarity"], row["cited_docs"]))
    return result


@router.get("/stats", tags=["Questions"])
async def stats(ctx: WorkspaceCtx = Depends(workspace(Perm.READ))):
    """Everything the dashboard draws, for this workspace."""
    async with db.tenant(ctx.workspace_id) as cur:
        data = await dashboard_stats(cur)
        data["usage"] = await plans.usage(cur)
    data["plan"] = plans.limits_payload(ctx.plan)
    return data

