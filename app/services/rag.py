"""
Retrieval-augmented answering, scoped to one workspace.

    embed question -> nearest passages in this workspace (pgvector HNSW, RLS)
    -> grounded answer with [passage id] citations -> keep only real citations

Passage ids shown to the model are short ("3f9a1c2e#12": document id prefix +
chunk number) so they are cheap to cite and easy to validate.
"""

import logging
import re
import time
from typing import Any, Dict, List, Optional

from ..core.db import db, vector_literal
from .chat import chat_service, describe_error
from .embedding import embedding_service

logger = logging.getLogger(__name__)

NO_CONTEXT_ANSWER = ("I couldn't find anything relevant in this workspace's documents. "
                     "Try rephrasing, or upload a document that covers this topic.")


def passage_id(document_id, ord_: int) -> str:
    return f"{str(document_id).replace('-', '')[:8]}#{ord_}"


async def search(workspace_id: str, embedding: List[float], top_k: int,
                 document_ids: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    async with db.tenant(workspace_id) as cur:
        await cur.execute(
            "SELECT * FROM docrhino.match_chunks(%s::vector, %s, %s::uuid[])",
            (vector_literal(embedding), top_k, document_ids or None))
        rows = await cur.fetchall()
    return [{
        "chunk_id": passage_id(r["document_id"], r["ord"]),
        "document_id": str(r["document_id"]),
        "source": f"{r['document_name']} · {r['location']}" if r["location"] else r["document_name"],
        "text": r["content"],
        "similarity": round(float(r["similarity"] or 0), 4),
    } for r in rows if (r["content"] or "").strip()]


def extract_citations(answer: str, blocks: List[Dict[str, Any]]) -> List[str]:
    valid = {b["chunk_id"] for b in blocks}
    return list(dict.fromkeys(c for c in re.findall(r"\[([^\]]+)\]", answer) if c in valid))


async def answer(workspace_id: str, query: str, top_k: int = 6,
                 document_ids: Optional[List[str]] = None) -> Dict[str, Any]:
    t0 = time.perf_counter()
    timings: Dict[str, int] = {}

    def lap(name: str, since: float) -> float:
        now = time.perf_counter()
        timings[name] = int((now - since) * 1000)
        return now

    try:
        vec = await embedding_service.embed_query(query)
        t1 = lap("embed_ms", t0)
        blocks = await search(workspace_id, vec, top_k, document_ids)
        t2 = lap("retrieve_ms", t1)
        if not blocks:
            timings["generate_ms"] = 0
            return {"text": NO_CONTEXT_ANSWER, "citations": [], "sources": [],
                    "debug": {"top_doc_ids": [], "latency_ms": int((time.perf_counter() - t0) * 1000), **timings}}
        text = await chat_service.generate_answer(query, blocks)
        lap("generate_ms", t2)
        citations = extract_citations(text, blocks)
        return {
            "text": text,
            "citations": citations,
            "sources": blocks,
            "debug": {"top_doc_ids": [b["chunk_id"] for b in blocks],
                      "latency_ms": int((time.perf_counter() - t0) * 1000), **timings},
        }
    except Exception as e:
        logger.error("Answering failed: %s", e)
        err = describe_error(e)
        return {"text": err["message"], "citations": [], "sources": [],
                "error": {"type": err["type"], "retry_at": err["retry_at"]},
                "debug": {"top_doc_ids": [], "latency_ms": int((time.perf_counter() - t0) * 1000), **timings}}


def query_log_row(question: str, result: Dict[str, Any]) -> Dict[str, Any]:
    sources = result.get("sources") or []
    names = {s["chunk_id"]: s.get("source", "").split(" · ")[0] for s in sources}
    cited = list(dict.fromkeys(names[c] for c in result.get("citations") or [] if c in names))
    return {
        "question": question[:500],
        "answered": bool(cited) and not result.get("error"),
        "latency_ms": (result.get("debug") or {}).get("latency_ms"),
        "top_similarity": max((s.get("similarity") or 0 for s in sources), default=None),
        "cited_docs": cited,
    }
