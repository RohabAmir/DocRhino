"""
Plans, limits and usage metering. Limits are enforced where the cost is
incurred (upload, question, invite, key creation) and shown on the Usage page.
"""

from dataclasses import asdict, dataclass
from typing import Any, Dict

from fastapi import HTTPException


@dataclass(frozen=True)
class Plan:
    key: str
    name: str
    documents: int
    storage_mb: int
    questions_per_month: int
    seats: int
    api_keys: int


PLANS: Dict[str, Plan] = {
    "free": Plan("free", "Free", documents=100, storage_mb=1024, questions_per_month=500, seats=5, api_keys=3),
    "team": Plan("team", "Team", documents=5_000, storage_mb=51_200, questions_per_month=20_000, seats=50, api_keys=20),
    "enterprise": Plan("enterprise", "Enterprise", documents=1_000_000, storage_mb=1_048_576,
                       questions_per_month=1_000_000, seats=10_000, api_keys=200),
}


def plan_of(key: str) -> Plan:
    return PLANS.get(key, PLANS["free"])


async def usage(cur) -> Dict[str, Any]:
    """Current usage for the workspace bound to this tenant transaction."""
    await cur.execute(
        """SELECT
             (SELECT count(*) FROM docrhino.documents WHERE status <> 'failed') AS documents,
             (SELECT coalesce(sum(size_bytes), 0) FROM docrhino.documents WHERE status <> 'failed') AS storage_bytes,
             (SELECT coalesce(sum(chunk_count), 0) FROM docrhino.documents WHERE status = 'ready') AS chunks,
             (SELECT count(*) FROM docrhino.queries
               WHERE created_at >= date_trunc('month', now())) AS questions_this_month,
             (SELECT count(*) FROM docrhino.memberships) AS members,
             (SELECT count(*) FROM docrhino.invitations
               WHERE accepted_at IS NULL AND revoked_at IS NULL AND expires_at > now()) AS pending_invites,
             (SELECT count(*) FROM docrhino.api_keys WHERE revoked_at IS NULL) AS api_keys""")
    row = await cur.fetchone()
    return {k: int(v) for k, v in row.items()}


def limits_payload(plan_key: str) -> Dict[str, Any]:
    return asdict(plan_of(plan_key))


def enforce(condition_ok: bool, message: str) -> None:
    if not condition_ok:
        raise HTTPException(402, message)
