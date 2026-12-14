"""
Dashboard figures for one workspace. Day bucketing happens in the browser so
days follow the viewer's own time zone.
"""

from datetime import datetime, timezone
from typing import Any, Dict

from .ingest import document_payload

ACTIVITY_DAYS = 90
RECENT_QUESTIONS = 8


async def dashboard_stats(cur) -> Dict[str, Any]:
    """`cur` is a tenant-scoped cursor (RLS limits every query to one workspace)."""
    await cur.execute(
        """SELECT d.*, u.full_name AS uploader_name, u.email AS uploader_email
           FROM docrhino.documents d LEFT JOIN docrhino.users u ON u.id = d.uploaded_by
           WHERE d.status <> 'uploading'
           ORDER BY d.created_at DESC""")
    documents = [document_payload(r) for r in await cur.fetchall()]

    await cur.execute(
        f"""SELECT q.created_at, q.question, q.answered, q.latency_ms, q.top_similarity, q.cited_docs,
                   CASE WHEN q.user_id IS NULL THEN 'API key' ELSE coalesce(u.full_name, u.email) END AS asker
            FROM docrhino.queries q LEFT JOIN docrhino.users u ON u.id = q.user_id
            WHERE q.created_at >= now() - interval '{ACTIVITY_DAYS} days'
            ORDER BY q.created_at DESC LIMIT 5000""")
    rows = await cur.fetchall()

    await cur.execute("SELECT count(*) AS n FROM docrhino.memberships")
    members = (await cur.fetchone())["n"]

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "activity_days": ACTIVITY_DAYS,
        "documents": documents,
        "members": members,
        "questions": {
            # compact rows: [time, answered, latency_ms, top_similarity, cited document names, asker]
            "activity": [[r["created_at"].isoformat(), 1 if r["answered"] else 0, r["latency_ms"],
                          r["top_similarity"], r["cited_docs"] or [], r["asker"]] for r in rows],
            "recent": [{"question": r["question"], "created_at": r["created_at"].isoformat(),
                        "answered": r["answered"], "latency_ms": r["latency_ms"],
                        "cited_docs": r["cited_docs"] or [], "asker": r["asker"]}
                       for r in rows[:RECENT_QUESTIONS]],
        },
    }
