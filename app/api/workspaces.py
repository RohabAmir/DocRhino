"""
/api/v1: the signed-in user, their workspaces, members, invitations,
API keys, usage and the audit log.
"""

import logging
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from typing import List, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from psycopg import errors as pg_errors
from pydantic import BaseModel, EmailStr, Field

from ..api.auth import _set_session
from ..auth.deps import (Principal, WorkspaceCtx, _sync_user, client_ip, current_principal, current_user,
                         workspace)
from ..auth.gotrue import AuthError, gotrue
from ..auth.permissions import ROLE_PERMS, Perm, Role, can_assign
from ..auth.tokens import new_api_key, new_invite_token, sha256_hex
from ..core.config import settings
from ..core.db import db
from ..core.ratelimit import RateLimiter
from ..services import audit, mailer, plans
from ..services.storage import storage

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1", tags=["Workspaces"])

INVITE_TTL = timedelta(days=7)
_register_limiter = RateLimiter(settings.rate_limit_auth_per_minute)


# --------------------------------------------------------------------------- helpers

def _iso(v):
    return v.isoformat() if isinstance(v, datetime) else v


def _workspace_json(row, role: str) -> dict:
    return {"id": str(row["id"]), "name": row["name"], "plan": row["plan"], "role": role,
            "permissions": sorted(p.value for p in ROLE_PERMS[Role(role)]),
            "created_at": _iso(row["created_at"])}


def _default_workspace_name(user: Principal) -> str:
    first = (user.full_name or user.email.split("@")[0]).split()[0][:40]
    return f"{first}'s workspace"


async def _create_workspace(user: Principal, name: str, ip: Optional[str], first: bool = False) -> Optional[dict]:
    async with db.system() as cur:
        if first:
            # Two tabs signing in at once must not create two first workspaces
            await cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (user.id,))
            await cur.execute("SELECT 1 FROM docrhino.memberships WHERE user_id = %s LIMIT 1", (user.id,))
            if await cur.fetchone():
                return None
        await cur.execute(
            "INSERT INTO docrhino.workspaces (name, created_by) VALUES (%s, %s) RETURNING *",
            (name, user.id))
        ws = await cur.fetchone()
        await cur.execute(
            "INSERT INTO docrhino.memberships (workspace_id, user_id, role) VALUES (%s, %s, 'owner')",
            (ws["id"], user.id))
        ctx = WorkspaceCtx(user, str(ws["id"]), ws["name"], ws["plan"], "owner", ip)
        await audit.record(cur, ctx, "workspace.created", target_type="workspace",
                           target_id=ws["id"], target_label=ws["name"])
    return _workspace_json(ws, "owner")


# --------------------------------------------------------------------------- me

@router.get("/me")
async def me(request: Request, principal: Principal = Depends(current_principal)):
    """The caller and the workspaces they can open. New users get a first workspace."""
    if principal.kind == "api_key":
        async with db.system() as cur:
            await cur.execute("SELECT * FROM docrhino.workspaces WHERE id = %s", (principal.key_workspace_id,))
            ws = await cur.fetchone()
        return {"user": None, "api_key": {"id": principal.id, "label": principal.label},
                "workspaces": [_workspace_json(ws, principal.key_role)] if ws else []}

    async with db.system() as cur:
        await cur.execute(
            """SELECT w.*, m.role FROM docrhino.memberships m
               JOIN docrhino.workspaces w ON w.id = m.workspace_id
               WHERE m.user_id = %s ORDER BY w.created_at""", (principal.id,))
        rows = await cur.fetchall()
    workspaces = [_workspace_json(r, r["role"]) for r in rows]
    if not workspaces:
        created = await _create_workspace(principal, _default_workspace_name(principal), client_ip(request), first=True)
        if created is None:   # another request just created it
            return await me(request, principal)
        workspaces = [created]
    return {"user": {"id": principal.id, "email": principal.email, "full_name": principal.full_name},
            "workspaces": workspaces}


# --------------------------------------------------------------------------- workspaces

class WorkspaceIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)


@router.post("/workspaces", status_code=201)
async def create_workspace(body: WorkspaceIn, request: Request, user: Principal = Depends(current_user)):
    async with db.system() as cur:
        await cur.execute("SELECT count(*) AS n FROM docrhino.memberships WHERE user_id = %s AND role = 'owner'",
                          (user.id,))
        if (await cur.fetchone())["n"] >= 10:
            raise HTTPException(402, "You can own up to 10 workspaces.")
    return await _create_workspace(user, body.name.strip(), client_ip(request))


@router.get("/workspaces/{workspace_id}")
async def get_workspace(ctx: WorkspaceCtx = Depends(workspace(Perm.READ))):
    async with db.tenant(ctx.workspace_id) as cur:
        await cur.execute("SELECT * FROM docrhino.workspaces WHERE id = %s", (ctx.workspace_id,))
        ws = await cur.fetchone()
    return _workspace_json(ws, ctx.role)


@router.patch("/workspaces/{workspace_id}")
async def rename_workspace(body: WorkspaceIn, ctx: WorkspaceCtx = Depends(workspace(Perm.SETTINGS))):
    async with db.tenant(ctx.workspace_id) as cur:
        await cur.execute("UPDATE docrhino.workspaces SET name = %s, updated_at = now() WHERE id = %s RETURNING *",
                          (body.name.strip(), ctx.workspace_id))
        ws = await cur.fetchone()
        await audit.record(cur, ctx, "workspace.renamed", target_type="workspace", target_id=ctx.workspace_id,
                           target_label=ws["name"], metadata={"from": ctx.workspace_name})
    return _workspace_json(ws, ctx.role)


@router.delete("/workspaces/{workspace_id}")
async def delete_workspace(confirm: str = Query(..., description="The workspace name, to confirm"),
                           ctx: WorkspaceCtx = Depends(workspace(Perm.DELETE))):
    if confirm.strip() != ctx.workspace_name:
        raise HTTPException(400, "Type the workspace name exactly to confirm.")
    async with db.tenant(ctx.workspace_id) as cur:
        await cur.execute("SELECT storage_path FROM docrhino.documents")
        paths = [r["storage_path"] for r in await cur.fetchall()]
    async with db.system() as cur:   # cascades to every tenant table
        await cur.execute("DELETE FROM docrhino.workspaces WHERE id = %s", (ctx.workspace_id,))
    for i in range(0, len(paths), 500):
        await storage.remove(paths[i:i + 500])
    logger.info("Workspace %s deleted by %s (%d files)", ctx.workspace_id, ctx.principal.label, len(paths))
    return {"status": "deleted"}


# --------------------------------------------------------------------------- members

class RoleIn(BaseModel):
    role: Literal["owner", "admin", "member", "viewer"]


@router.get("/workspaces/{workspace_id}/members")
async def list_members(ctx: WorkspaceCtx = Depends(workspace(Perm.READ))):
    async with db.tenant(ctx.workspace_id) as cur:
        await cur.execute(
            """SELECT m.user_id, m.role, m.created_at, u.email, u.full_name, u.last_seen_at
               FROM docrhino.memberships m JOIN docrhino.users u ON u.id = m.user_id
               ORDER BY array_position(ARRAY['owner','admin','member','viewer'], m.role), m.created_at""")
        rows = await cur.fetchall()
    return [{"user_id": str(r["user_id"]), "email": r["email"], "full_name": r["full_name"], "role": r["role"],
             "joined_at": _iso(r["created_at"]), "last_seen_at": _iso(r["last_seen_at"]),
             "you": str(r["user_id"]) == ctx.principal.user_id} for r in rows]


async def _owner_count(cur) -> int:
    await cur.execute("SELECT count(*) AS n FROM docrhino.memberships WHERE role = 'owner'")
    return (await cur.fetchone())["n"]


@router.patch("/workspaces/{workspace_id}/members/{user_id}")
async def change_role(user_id: str, body: RoleIn, ctx: WorkspaceCtx = Depends(workspace(Perm.MEMBERS_MANAGE))):
    async with db.tenant(ctx.workspace_id) as cur:
        await cur.execute("""SELECT m.role, u.email FROM docrhino.memberships m JOIN docrhino.users u
                             ON u.id = m.user_id WHERE m.user_id = %s FOR UPDATE OF m""", (user_id,))
        target = await cur.fetchone()
        if not target:
            raise HTTPException(404, "Member not found.")
        if not can_assign(ctx.role, target["role"], body.role):
            raise HTTPException(403, "Only owners can change owners and admins.")
        if target["role"] == "owner" and body.role != "owner" and await _owner_count(cur) <= 1:
            raise HTTPException(409, "A workspace needs at least one owner. Make someone else an owner first.")
        await cur.execute("UPDATE docrhino.memberships SET role = %s WHERE user_id = %s", (body.role, user_id))
        await audit.record(cur, ctx, "member.role_changed", target_type="user", target_id=user_id,
                           target_label=target["email"], metadata={"from": target["role"], "to": body.role})
    return {"user_id": user_id, "role": body.role}


@router.delete("/workspaces/{workspace_id}/members/{user_id}")
async def remove_member(user_id: str, ctx: WorkspaceCtx = Depends(workspace(Perm.READ))):
    """Remove someone (needs members:manage), or leave the workspace yourself."""
    leaving = user_id == ctx.principal.user_id
    if not leaving and not ctx.can(Perm.MEMBERS_MANAGE):
        raise HTTPException(403, "You can't remove members from this workspace.")
    async with db.tenant(ctx.workspace_id) as cur:
        await cur.execute("""SELECT m.role, u.email FROM docrhino.memberships m JOIN docrhino.users u
                             ON u.id = m.user_id WHERE m.user_id = %s FOR UPDATE OF m""", (user_id,))
        target = await cur.fetchone()
        if not target:
            raise HTTPException(404, "Member not found.")
        if not leaving and not can_assign(ctx.role, target["role"], "viewer"):
            raise HTTPException(403, "Only owners can remove owners and admins.")
        if target["role"] == "owner" and await _owner_count(cur) <= 1:
            raise HTTPException(409, "The last owner can't leave. Transfer ownership or delete the workspace.")
        await cur.execute("DELETE FROM docrhino.memberships WHERE user_id = %s", (user_id,))
        await audit.record(cur, ctx, "member.left" if leaving else "member.removed", target_type="user",
                           target_id=user_id, target_label=target["email"])
    return {"status": "removed"}


# --------------------------------------------------------------------------- invitations

async def _has_account(cur, email: str) -> bool:
    await cur.execute("SELECT 1 FROM docrhino.users WHERE lower(email) = %s", (email.lower(),))
    return await cur.fetchone() is not None


class InviteIn(BaseModel):
    email: EmailStr
    role: Literal["admin", "member", "viewer"] = "member"


def _invite_json(r) -> dict:
    return {"id": str(r["id"]), "email": r["email"], "role": r["role"], "created_at": _iso(r["created_at"]),
            "expires_at": _iso(r["expires_at"]), "invited_by": r.get("inviter")}


@router.get("/workspaces/{workspace_id}/invitations")
async def list_invitations(ctx: WorkspaceCtx = Depends(workspace(Perm.MEMBERS_MANAGE))):
    async with db.tenant(ctx.workspace_id) as cur:
        await cur.execute(
            """SELECT i.*, coalesce(u.full_name, u.email) AS inviter FROM docrhino.invitations i
               LEFT JOIN docrhino.users u ON u.id = i.invited_by
               WHERE i.accepted_at IS NULL AND i.revoked_at IS NULL AND i.expires_at > now()
               ORDER BY i.created_at DESC""")
        return [_invite_json(r) for r in await cur.fetchall()]


@router.post("/workspaces/{workspace_id}/invitations", status_code=201)
async def invite(body: InviteIn, ctx: WorkspaceCtx = Depends(workspace(Perm.MEMBERS_MANAGE))):
    if body.role == "admin" and ctx.role != "owner":
        raise HTTPException(403, "Only owners can invite admins.")
    email = body.email.lower()
    token = new_invite_token()
    plan = plans.plan_of(ctx.plan)
    async with db.tenant(ctx.workspace_id) as cur:
        use = await plans.usage(cur)
        plans.enforce(use["members"] + use["pending_invites"] < plan.seats,
                      f"The {plan.name} plan includes {plan.seats} seats. Remove a member or pending invite first.")
        await cur.execute(
            """SELECT 1 FROM docrhino.memberships m JOIN docrhino.users u ON u.id = m.user_id
               WHERE lower(u.email) = %s""", (email,))
        if await cur.fetchone():
            raise HTTPException(409, f"{email} is already a member of this workspace.")
        # Re-inviting the same address replaces the old link
        await cur.execute(
            """UPDATE docrhino.invitations SET revoked_at = now()
               WHERE lower(email) = %s AND accepted_at IS NULL AND revoked_at IS NULL""", (email,))
        await cur.execute(
            """INSERT INTO docrhino.invitations (workspace_id, email, role, token_hash, invited_by, expires_at)
               VALUES (%s, %s, %s, %s, %s, %s) RETURNING *""",
            (ctx.workspace_id, email, body.role, sha256_hex(token), ctx.principal.user_id,
             datetime.now(timezone.utc) + INVITE_TTL))
        row = await cur.fetchone()
        await audit.record(cur, ctx, "member.invited", target_type="invitation", target_id=row["id"],
                           target_label=email, metadata={"role": body.role})
    async with db.system() as cur:
        has_account = await _has_account(cur, email)
    link = f"{settings.public_url.rstrip('/')}/invite/{token}"
    emailed = await mailer.send_invitation(email, ctx.workspace_name, ctx.principal.full_name
                                           or ctx.principal.label, body.role, link, has_account)
    return {**_invite_json(row), "link": link, "emailed": emailed, "email_enabled": mailer.enabled()}


@router.delete("/workspaces/{workspace_id}/invitations/{invitation_id}")
async def revoke_invitation(invitation_id: str, ctx: WorkspaceCtx = Depends(workspace(Perm.MEMBERS_MANAGE))):
    async with db.tenant(ctx.workspace_id) as cur:
        await cur.execute(
            """UPDATE docrhino.invitations SET revoked_at = now()
               WHERE id = %s AND accepted_at IS NULL AND revoked_at IS NULL RETURNING email""", (invitation_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "Invitation not found.")
        await audit.record(cur, ctx, "invitation.revoked", target_type="invitation", target_id=invitation_id,
                           target_label=row["email"])
    return {"status": "revoked"}


async def _open_invitation(cur, token: str):
    await cur.execute(
        """SELECT i.*, w.name AS workspace_name, coalesce(u.full_name, u.email) AS inviter
           FROM docrhino.invitations i JOIN docrhino.workspaces w ON w.id = i.workspace_id
           LEFT JOIN docrhino.users u ON u.id = i.invited_by
           WHERE i.token_hash = %s""", (sha256_hex(token),))
    inv = await cur.fetchone()
    if not inv or inv["revoked_at"]:
        raise HTTPException(404, "This invitation link is invalid or was revoked.")
    if inv["accepted_at"]:
        raise HTTPException(410, "This invitation has already been used.")
    if inv["expires_at"] < datetime.now(timezone.utc):
        raise HTTPException(410, "This invitation has expired. Ask for a new one.")
    return inv


@router.get("/invitations/{token}", tags=["Invitations"])
async def preview_invitation(token: str):
    """Public: what an invite link is for (no sign-in needed to look)."""
    async with db.system() as cur:
        inv = await _open_invitation(cur, token)
        has_account = await _has_account(cur, inv["email"])
    return {"workspace": inv["workspace_name"], "role": inv["role"], "email": inv["email"],
            "invited_by": inv["inviter"], "expires_at": _iso(inv["expires_at"]), "has_account": has_account}


class InviteRegistration(BaseModel):
    full_name: str = Field(..., min_length=1, max_length=80)
    password: str = Field(..., min_length=8, max_length=200)


@router.post("/invitations/{token}/register", tags=["Invitations"])
async def register_with_invitation(token: str, body: InviteRegistration, request: Request, response: Response):
    """
    Create the invited person's account and join the workspace in one step.
    The single-use link was emailed to this address, so it proves they own it:
    no separate confirmation email is needed.
    """
    _register_limiter.check(f"register:{client_ip(request)}", "attempts")
    async with db.system() as cur:
        inv = await _open_invitation(cur, token)
        if await _has_account(cur, inv["email"]):
            raise HTTPException(409, "You already have a DocRhino account. Sign in to accept the invitation.")
    email, name = inv["email"].lower(), body.full_name.strip()
    try:
        await gotrue.admin_create_user(email, body.password, name)
        session = await gotrue.sign_in(email, body.password)
    except AuthError as e:
        if e.code in ("email_exists", "user_already_exists"):
            raise HTTPException(409, "You already have a DocRhino account. Sign in to accept the invitation.")
        raise HTTPException(e.status, e.message)
    user = session.get("user") or {}
    principal = Principal(kind="user", id=user["id"], label=email, email=email, full_name=name)
    await _sync_user(SimpleNamespace(id=user["id"], email=email, full_name=name))
    joined = await _join(token, principal, request)
    _set_session(response, session)
    return joined


@router.post("/invitations/{token}/accept", tags=["Invitations"])
async def accept_invitation(token: str, request: Request, user: Principal = Depends(current_user)):
    return await _join(token, user, request)


async def _join(token: str, user: Principal, request: Request) -> dict:
    async with db.system() as cur:
        inv = await _open_invitation(cur, token)
        if inv["email"].lower() != (user.email or "").lower():
            raise HTTPException(403, f"This invitation is for {inv['email']}. Sign in with that address to accept it.")
        await cur.execute(
            """UPDATE docrhino.invitations SET accepted_at = now(), accepted_by = %s
               WHERE id = %s AND accepted_at IS NULL""", (user.id, inv["id"]))
        try:
            await cur.execute(
                """INSERT INTO docrhino.memberships (workspace_id, user_id, role) VALUES (%s, %s, %s)
                   ON CONFLICT (workspace_id, user_id) DO NOTHING""", (inv["workspace_id"], user.id, inv["role"]))
        except pg_errors.ForeignKeyViolation:
            raise HTTPException(404, "This workspace no longer exists.")
        ctx = WorkspaceCtx(user, str(inv["workspace_id"]), inv["workspace_name"], "free", inv["role"],
                           client_ip(request))
        await audit.record(cur, ctx, "member.joined", target_type="user", target_id=user.id,
                           target_label=user.email, metadata={"role": inv["role"]})
    return {"workspace_id": str(inv["workspace_id"]), "workspace": inv["workspace_name"], "role": inv["role"]}


# --------------------------------------------------------------------------- API keys

class ApiKeyIn(BaseModel):
    name: str = Field(..., min_length=1, max_length=60)
    role: Literal["member", "viewer"] = "viewer"


def _key_json(r) -> dict:
    return {"id": str(r["id"]), "name": r["name"], "prefix": r["prefix"], "role": r["role"],
            "created_at": _iso(r["created_at"]), "last_used_at": _iso(r["last_used_at"]),
            "created_by": r.get("creator")}


@router.get("/workspaces/{workspace_id}/api-keys")
async def list_api_keys(ctx: WorkspaceCtx = Depends(workspace(Perm.KEYS_MANAGE))):
    async with db.tenant(ctx.workspace_id) as cur:
        await cur.execute(
            """SELECT k.*, coalesce(u.full_name, u.email) AS creator FROM docrhino.api_keys k
               LEFT JOIN docrhino.users u ON u.id = k.created_by
               WHERE k.revoked_at IS NULL ORDER BY k.created_at DESC""")
        return [_key_json(r) for r in await cur.fetchall()]


@router.post("/workspaces/{workspace_id}/api-keys", status_code=201)
async def create_api_key(body: ApiKeyIn, ctx: WorkspaceCtx = Depends(workspace(Perm.KEYS_MANAGE))):
    key = new_api_key()
    plan = plans.plan_of(ctx.plan)
    async with db.tenant(ctx.workspace_id) as cur:
        use = await plans.usage(cur)
        plans.enforce(use["api_keys"] < plan.api_keys,
                      f"The {plan.name} plan allows {plan.api_keys} active API keys. Revoke one first.")
        await cur.execute(
            """INSERT INTO docrhino.api_keys (workspace_id, name, prefix, key_hash, role, created_by)
               VALUES (%s, %s, %s, %s, %s, %s) RETURNING *""",
            (ctx.workspace_id, body.name.strip(), key[:12], sha256_hex(key), body.role, ctx.principal.user_id))
        row = await cur.fetchone()
        await audit.record(cur, ctx, "api_key.created", target_type="api_key", target_id=row["id"],
                           target_label=row["name"], metadata={"role": body.role})
    # The full key is returned exactly once; only its hash is stored
    return {**_key_json(row), "key": key}


@router.delete("/workspaces/{workspace_id}/api-keys/{key_id}")
async def revoke_api_key(key_id: str, ctx: WorkspaceCtx = Depends(workspace(Perm.KEYS_MANAGE))):
    async with db.tenant(ctx.workspace_id) as cur:
        await cur.execute("""UPDATE docrhino.api_keys SET revoked_at = now()
                             WHERE id = %s AND revoked_at IS NULL RETURNING name""", (key_id,))
        row = await cur.fetchone()
        if not row:
            raise HTTPException(404, "API key not found.")
        await audit.record(cur, ctx, "api_key.revoked", target_type="api_key", target_id=key_id,
                           target_label=row["name"])
    return {"status": "revoked"}


# --------------------------------------------------------------------------- usage & audit

@router.get("/workspaces/{workspace_id}/usage")
async def get_usage(ctx: WorkspaceCtx = Depends(workspace(Perm.READ))):
    async with db.tenant(ctx.workspace_id) as cur:
        use = await plans.usage(cur)
    return {"plan": plans.limits_payload(ctx.plan), "usage": use,
            "period_start": datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0,
                                                               microsecond=0).isoformat()}


@router.get("/workspaces/{workspace_id}/audit-logs")
async def audit_logs(limit: int = Query(50, ge=1, le=200), before: Optional[int] = None,
                     action: Optional[str] = Query(None, max_length=40),
                     ctx: WorkspaceCtx = Depends(workspace(Perm.AUDIT_READ))):
    clauses: List[str] = []
    params: List = []
    if before:
        clauses.append("a.id < %s")
        params.append(before)
    if action:
        clauses.append("a.action LIKE %s")
        params.append(action.replace("%", "") + "%")
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    async with db.tenant(ctx.workspace_id) as cur:
        # The stored label (email / key name) is the immutable record; the current display name is a convenience.
        await cur.execute(f"""SELECT a.*, u.full_name AS actor_name FROM docrhino.audit_logs a
                              LEFT JOIN docrhino.users u ON a.actor_type = 'user' AND u.id = a.actor_id
                              {where} ORDER BY a.id DESC LIMIT %s""",
                          (*params, limit + 1))
        rows = await cur.fetchall()
    items = [{"id": r["id"], "action": r["action"], "actor": r["actor_name"] or r["actor_label"], "actor_label": r["actor_label"], "actor_type": r["actor_type"],
              "target_type": r["target_type"], "target": r["target_label"], "metadata": r["metadata"],
              "ip": r["ip"], "created_at": _iso(r["created_at"])} for r in rows[:limit]]
    return {"items": items, "next_before": items[-1]["id"] if len(rows) > limit else None}
