"""
Ingestion pipeline and its background worker.

A document moves through   uploading -> queued -> processing -> ready | failed.

The API only records intent (a row in `queued`). Workers inside the app
claim rows with SELECT ... FOR UPDATE SKIP LOCKED, so any number of workers,
in any number of instances, share the queue without double-processing. A
worker that dies mid-file stops heart-beating; after LEASE its document is
claimed again. Clients poll the document row for progress.

Per document: download from storage -> extract text with page/slide/sheet
locations -> chunk -> embed in batches -> write chunks (tenant-scoped).
"""

import asyncio
import hashlib
import logging
import os
import re
import tempfile
from typing import Any, Dict, List, Optional, Tuple

from ..core.db import db, vector_literal
from ..core.observability import workspace_var
from .chat import _retry_after_seconds, describe_error
from .chunker import chunker
from .embedding import embedding_service
from .extractor import ExtractionError, Segment, extract
from .storage import storage

logger = logging.getLogger(__name__)

EMBED_BATCH = 50
MAX_RATE_LIMIT_WAIT = 90
MAX_RETRIES = 6
MAX_ATTEMPTS = 3
LEASE = "5 minutes"
POLL_SECONDS = 3.0
STALE_UPLOAD = "24 hours"

_PLURAL = {"page": "pp.", "slide": "slides", "sheet": "sheets"}
_SINGULAR = {"page": "p.", "slide": "slide", "sheet": "sheet"}


# --------------------------------------------------------------------------- chunking

def _location(first: Segment, last: Segment) -> Optional[str]:
    if not first.kind:
        return None
    if first.label == last.label:
        return f"{_SINGULAR[first.kind]} {first.label}"
    sep = "–" if first.kind != "sheet" else ", "
    return f"{_PLURAL[first.kind]} {first.label}{sep}{last.label}"


def chunk_segments(segments: List[Segment]) -> List[Dict[str, Any]]:
    """Word-window chunking across segments; each chunk records where it came from."""
    words: List[str] = []
    owners: List[int] = []
    for i, seg in enumerate(segments):
        seg_words = [w for w in re.sub(r"\s+", " ", seg.text).strip().split(" ") if w]
        words.extend(seg_words)
        owners.extend([i] * len(seg_words))

    size, overlap = chunker.words_per_chunk, chunker.overlap_words
    chunks, start, n = [], 0, 1
    while start < len(words):
        end = min(start + size, len(words))
        chunks.append({
            "ord": n,
            "location": _location(segments[owners[start]], segments[owners[end - 1]]),
            "content": " ".join(words[start:end]),
        })
        if end >= len(words):
            break
        start, n = end - overlap, n + 1
    return chunks


def file_digest(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


async def embed_with_retry(texts: List[str]) -> List[List[float]]:
    """Embed a batch, waiting out short provider rate limits."""
    for attempt in range(MAX_RETRIES):
        try:
            return await embedding_service.embed_texts(texts)
        except Exception as e:
            text = str(e).lower()
            limited = "429" in text or "resource_exhausted" in text or "rate limit" in text
            if not limited or attempt == MAX_RETRIES - 1:
                raise
            delay = _retry_after_seconds(str(e)) or min(5 * 2 ** attempt, 60)
            if delay > MAX_RATE_LIMIT_WAIT:
                raise
            logger.info("Embedding rate-limited; retrying in %.0fs", delay)
            await asyncio.sleep(delay)
    raise RuntimeError("unreachable")


# --------------------------------------------------------------------------- worker

class IngestWorker:
    def __init__(self) -> None:
        self._wake = asyncio.Event()
        self._tasks: List[asyncio.Task] = []
        self._stopping = False

    def notify(self) -> None:
        """A document was queued in this process: start on it right away."""
        self._wake.set()

    def start(self, concurrency: int) -> None:
        self._stopping = False
        self._tasks = [asyncio.create_task(self._loop(i), name=f"ingest-{i}") for i in range(concurrency)]
        logger.info("Ingestion workers started: %d", concurrency)

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []

    async def _loop(self, n: int) -> None:
        idle_rounds = 0
        while not self._stopping:
            try:
                job = await self.claim()
                if job:
                    idle_rounds = 0
                    await self.process(job)
                    continue
                idle_rounds += 1
                if n == 0 and idle_rounds % 200 == 1:
                    await self._sweep_abandoned_uploads()
                self._wake.clear()
                try:
                    await asyncio.wait_for(self._wake.wait(), POLL_SECONDS)
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Ingestion worker loop error")
                await asyncio.sleep(POLL_SECONDS)

    async def claim(self) -> Optional[Dict[str, Any]]:
        async with db.system() as cur:
            await cur.execute(
                f"""UPDATE docrhino.documents d
                    SET status = 'processing', stage = 'starting', progress = 0,
                        attempts = d.attempts + 1, locked_at = now(), updated_at = now(), error = NULL
                    WHERE d.id = (
                      SELECT id FROM docrhino.documents
                      WHERE status = 'queued'
                         OR (status = 'processing' AND locked_at < now() - interval '{LEASE}')
                      ORDER BY created_at
                      FOR UPDATE SKIP LOCKED
                      LIMIT 1)
                    RETURNING d.id, d.workspace_id, d.name, d.storage_path, d.sha256, d.size_bytes, d.attempts""")
            return await cur.fetchone()

    async def _progress(self, job, stage: str, progress: float) -> None:
        async with db.tenant(job["workspace_id"]) as cur:
            await cur.execute(
                """UPDATE docrhino.documents SET stage = %s, progress = %s, locked_at = now(), updated_at = now()
                   WHERE id = %s AND status = 'processing'""", (stage, progress, job["id"]))

    async def _fail(self, job, message: str, retry: bool = False) -> None:
        async with db.tenant(job["workspace_id"]) as cur:
            if retry and job["attempts"] < MAX_ATTEMPTS:
                # Leave it 'processing' with a fresh lease: it is claimed again once
                # the lease runs out, which doubles as a back-off for rate limits.
                await cur.execute(
                    """UPDATE docrhino.documents SET stage = 'waiting', error = %s,
                         locked_at = now(), updated_at = now() WHERE id = %s""", (message[:500], job["id"]))
                logger.warning("Document %s will retry: %s", job["id"], message)
                return
            await cur.execute(
                """UPDATE docrhino.documents SET status = 'failed', stage = NULL, error = %s,
                     locked_at = NULL, updated_at = now() WHERE id = %s""", (message[:500], job["id"]))
        logger.warning("Document %s failed: %s", job["id"], message)

    async def process(self, job: Dict[str, Any]) -> None:
        token = workspace_var.set(str(job["workspace_id"]))
        fd, tmp = tempfile.mkstemp(suffix=os.path.splitext(job["name"])[1])
        os.close(fd)
        try:
            await self._progress(job, "downloading", 0.02)
            try:
                size = await storage.download_to(job["storage_path"], tmp)
            except FileNotFoundError:
                return await self._fail(job, "The uploaded file wasn't found in storage. Please upload it again.")
            if size != job["size_bytes"]:
                return await self._fail(job, "The upload was incomplete. Please upload the file again.")
            digest = await asyncio.to_thread(file_digest, tmp)
            if job["sha256"] and digest != job["sha256"]:
                return await self._fail(job, "The file changed during upload (checksum mismatch). Please retry.")

            await self._progress(job, "extracting", 0.06)
            segments = await asyncio.to_thread(extract, tmp, job["name"])
            chunks = chunk_segments(segments)
            if not chunks:
                return await self._fail(job, "No readable text was found in this file.")
            total = len(chunks)
            words = sum(len(c["content"].split()) for c in chunks) - chunker.overlap_words * max(total - 1, 0)
            kinds = {s.kind for s in segments if s.kind}
            location_kind = segments[0].kind if kinds else None
            location_count = len({s.label for s in segments if s.kind}) or None

            async with db.tenant(job["workspace_id"]) as cur:   # re-index replaces old chunks
                await cur.execute("DELETE FROM docrhino.chunks WHERE document_id = %s", (job["id"],))

            done = 0
            for i in range(0, total, EMBED_BATCH):
                batch = chunks[i:i + EMBED_BATCH]
                await self._progress(job, "embedding", 0.1 + 0.88 * done / total)
                vectors = await embed_with_retry([c["content"] for c in batch])
                async with db.tenant(job["workspace_id"]) as cur:
                    await cur.executemany(
                        """INSERT INTO docrhino.chunks (workspace_id, document_id, ord, location, content, embedding)
                           VALUES (%s, %s, %s, %s, %s, %s::vector)
                           ON CONFLICT (document_id, ord) DO UPDATE
                             SET location = EXCLUDED.location, content = EXCLUDED.content,
                                 embedding = EXCLUDED.embedding""",
                        [(job["workspace_id"], job["id"], c["ord"], c["location"], c["content"], vector_literal(v))
                         for c, v in zip(batch, vectors)])
                done += len(batch)

            async with db.tenant(job["workspace_id"]) as cur:
                await cur.execute(
                    """UPDATE docrhino.documents SET status = 'ready', stage = NULL, progress = 1,
                         sha256 = %s, chunk_count = %s, word_count = %s, location_kind = %s,
                         location_count = %s, locked_at = NULL, indexed_at = now(), updated_at = now()
                       WHERE id = %s""",
                    (digest, total, max(words, 0), location_kind, location_count, job["id"]))
            logger.info("Indexed document %s: %d chunks", job["id"], total)
        except ExtractionError as e:
            await self._fail(job, str(e))
        except asyncio.CancelledError:
            raise  # shutdown: the lease expires and another worker picks it up
        except Exception as e:
            logger.exception("Indexing document %s failed", job["id"])
            err = describe_error(e)
            await self._fail(job, err["message"], retry=err["type"] in ("rate_limit", "unavailable"))
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
            workspace_var.reset(token)

    async def _sweep_abandoned_uploads(self) -> None:
        """Remove rows whose browser upload never completed."""
        async with db.system() as cur:
            await cur.execute(
                f"""DELETE FROM docrhino.documents
                    WHERE status = 'uploading' AND created_at < now() - interval '{STALE_UPLOAD}'
                    RETURNING storage_path""")
            rows = await cur.fetchall()
        if rows:
            await storage.remove([r["storage_path"] for r in rows])
            logger.info("Swept %d abandoned uploads", len(rows))


worker = IngestWorker()


def document_payload(row: Dict[str, Any]) -> Dict[str, Any]:
    """Public JSON shape of a document row."""
    ext = row.get("ext") or ""
    return {
        "id": str(row["id"]),
        "name": row["name"],
        "ext": ext,
        "size_bytes": row["size_bytes"],
        "status": row["status"],
        "stage": row.get("stage"),
        "progress": round(float(row.get("progress") or 0), 3),
        "error": row.get("error"),
        "chunks": row.get("chunk_count") or 0,
        "words": row.get("word_count") or 0,
        "location_kind": row.get("location_kind"),
        "locations": row.get("location_count"),
        "uploaded_by": ({"id": str(row["uploaded_by"]), "name": row.get("uploader_name"),
                         "email": row.get("uploader_email")} if row.get("uploaded_by") else None),
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        "indexed_at": row["indexed_at"].isoformat() if row.get("indexed_at") else None,
    }


def ext_of(filename: str) -> str:
    return (os.path.splitext(filename)[1][1:] or "").lower()[:10]

