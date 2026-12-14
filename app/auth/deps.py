"""
Who is calling, and may they do this here?

    principal = Depends(current_principal)            # any signed-in user or API key
    ctx: WorkspaceCtx = Depends(workspace(Perm.ASK))   # member of {workspace_id} with ASK

Callers authenticate with either
  * the HttpOnly session cookie set by /auth/login (the web app), or
  * ``Authorization: Bearer <Supabase access token>``, or
  * ``Authorization: Bearer drk_...``: a workspace API key.

A workspace the caller doesn't belong to answers 404, not 403, so ids of other
tenants' workspaces can't be probed.
"""

import time
import uuid
from dataclasses import dataclass
from typing import Callable, Dict, Optional

from fastapi import Depends, HTTPException, Request

from ..core.config import settings
from ..core.db import db
from ..core.observability import user_var, workspace_var
from .permissions import Perm, can
from .tokens import API_KEY_PREFIX, InvalidToken, sha256_hex, verifier

ACCESS_COOKIE = "dr_at"
REFRESH_COOKIE = "dr_rt"
_SEEN_TTL = 300


@dataclass
class Principal:
    kind: str                       # "user" | "api_key"
    id: str                         # user id or api key id
    label: str                      # email or key name, for audit logs
    email: Optional[str] = None
    full_name: Optional[str] = None
    key_workspace_id: Optional[str] = None
    key_role: Optional[str] = None

    @property
    def user_id(self) -> Optional[str]:
        return self.id if self.kind == "user" else None

    @property
    def api_key_id(self) -> Optional[str]:
        return self.id if self.kind == "api_key" else None


@dataclass
class WorkspaceCtx:
    principal: Principal
    workspace_id: str
    workspace_name: str
    plan: str
    role: str
    ip: Optional[str] = None

    def can(self, perm: Perm) -> bool:
        return can(self.role, perm)


def _unauthorized(message: str = "Please sign in.", expired: bool = False) -> HTTPException:
    headers = {"WWW-Authenticate": 'Bearer error="invalid_token"' if expired else "Bearer"}
    return HTTPException(401, message, headers=headers)


_seen: Dict[str, float] = {}


async def _sync_user(user) -> None:
    """Mirror the Auth user into docrhino.users (at most every few minutes per user)."""
    now = time.monotonic()
    if _seen.get(user.id, 0) > now:
        return
    async with db.system() as cur:
        await cur.execute(
            """INSERT INTO docrhino.users (id, email, full_name) VALUES (%s, %s, %s)
               ON CONFLICT (id) DO UPDATE SET email = EXCLUDED.email,
                 full_name = COALESCE(EXCLUDED.full_name, docrhino.users.full_name),
                 last_seen_at = now()""",
            (user.id, user.email, user.full_name))
    if len(_seen) > 50_000:
        _seen.clear()
    _seen[user.id] = now + _SEEN_TTL


async def principal_from_token(token: str) -> Principal:
    try:
        user = await verifier.verify(token)
    except InvalidToken as e:
        raise _unauthorized("Your session has expired." if e.expired else "Please sign in.", e.expired)
    await _sync_user(user)
    return Principal(kind="user", id=user.id, label=user.email, email=user.email, full_name=user.full_name)


async def principal_from_api_key(key: str) -> Principal:
    async with db.system() as cur:
        await cur.execute(
            """UPDATE docrhino.api_keys SET last_used_at = now()
               WHERE key_hash = %s AND revoked_at IS NULL
               RETURNING id, workspace_id, name, role""", (sha256_hex(key),))
        row = await cur.fetchone()
    if not row:
        raise _unauthorized("Invalid or revoked API key.")
    return Principal(kind="api_key", id=str(row["id"]), label=f"API key · {row['name']}",
                     key_workspace_id=str(row["workspace_id"]), key_role=row["role"])


def check_same_origin(request: Request) -> None:
    """CSRF defence in depth for cookie sessions (on top of SameSite=Lax):
    state-changing requests must come from our own pages."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return
    origin = request.headers.get("origin")
    if not origin:
        return  # same-origin fetches from older browsers and non-browser clients
    allowed = {settings.public_url.rstrip("/"), f"{request.url.scheme}://{request.url.netloc}",
               *settings.cors_origin_list}
    forwarded_host = request.headers.get("x-forwarded-host")
    if forwarded_host:
        allowed.add(f"https://{forwarded_host}")
    if origin.rstrip("/") not in allowed:
        raise HTTPException(403, "Cross-site request blocked.")


async def optional_principal(request: Request) -> Optional[Principal]:
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if token.startswith(API_KEY_PREFIX):
        principal = await principal_from_api_key(token)
    elif token:
        principal = await principal_from_token(token)
    elif request.cookies.get(ACCESS_COOKIE):
        check_same_origin(request)
        principal = await principal_from_token(request.cookies[ACCESS_COOKIE])
    else:
        return None
    user_var.set(principal.id)
    return principal


async def current_principal(principal: Optional[Principal] = Depends(optional_principal)) -> Principal:
    if principal is None:
        raise _unauthorized()
    return principal


async def current_user(principal: Principal = Depends(current_principal)) -> Principal:
    if principal.kind != "user":
        raise HTTPException(403, "This endpoint needs a signed-in user, not an API key.")
    return principal


def client_ip(request: Request) -> Optional[str]:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    return request.client.host if request.client else None


async def resolve_workspace(principal: Principal, workspace_id: str) -> WorkspaceCtx:
    not_found = HTTPException(404, "Workspace not found.")
    try:
        wid = str(uuid.UUID(workspace_id))
    except ValueError:
        raise not_found
    if principal.kind == "api_key":
        if principal.key_workspace_id != wid:
            raise not_found
        async with db.system() as cur:
            await cur.execute("SELECT name, plan FROM docrhino.workspaces WHERE id = %s", (wid,))
            ws = await cur.fetchone()
        if not ws:
            raise not_found
        return WorkspaceCtx(principal, wid, ws["name"], ws["plan"], principal.key_role)
    async with db.system() as cur:
        await cur.execute(
            """SELECT m.role, w.name, w.plan FROM docrhino.memberships m
               JOIN docrhino.workspaces w ON w.id = m.workspace_id
               WHERE m.workspace_id = %s AND m.user_id = %s""", (wid, principal.id))
        row = await cur.fetchone()
    if not row:
        raise not_found
    return WorkspaceCtx(principal, wid, row["name"], row["plan"], row["role"])


def workspace(perm: Perm) -> Callable:
    """Dependency: the caller's context in {workspace_id}, requiring `perm`."""

    async def dependency(workspace_id: str, request: Request,
                         principal: Principal = Depends(current_principal)) -> WorkspaceCtx:
        ctx = await resolve_workspace(principal, workspace_id)
        workspace_var.set(ctx.workspace_id)
        if not ctx.can(perm):
            raise HTTPException(403, f"Your role ({ctx.role}) can't do this in {ctx.workspace_name}.")
        ctx.ip = client_ip(request)
        return ctx

    return dependency
