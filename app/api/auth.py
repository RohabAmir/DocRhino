"""
/auth: sign-up, sign-in, refresh, sign-out, password reset.

A backend-for-frontend over Supabase Auth: tokens are kept in HttpOnly,
SameSite=Lax cookies, so page scripts (and any injected script) never see them.
The refresh token cookie is scoped to /auth, so it travels only here.
"""

import logging
import time
from typing import Optional
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, EmailStr, Field

from ..auth.deps import ACCESS_COOKIE, REFRESH_COOKIE, client_ip, current_user, Principal
from ..auth.gotrue import AuthError, gotrue
from ..auth.tokens import InvalidToken, verifier
from ..core.config import settings
from ..core.ratelimit import RateLimiter

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["Auth"])
_limiter = RateLimiter(settings.rate_limit_auth_per_minute)
REFRESH_MAX_AGE = 60 * 60 * 24 * 30


class Credentials(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1, max_length=200)


class SignUp(Credentials):
    password: str = Field(..., min_length=8, max_length=200)
    full_name: str = Field(..., min_length=1, max_length=80)
    next: Optional[str] = Field(None, max_length=300, description="Where to land after confirming email")


def _callback_url(next_path: Optional[str] = None) -> str:
    url = f"{settings.public_url.rstrip('/')}/auth/callback"
    if next_path and next_path.startswith("/") and not next_path.startswith("//"):
        url += "?" + urlencode({"next": next_path})
    return url


class EmailOnly(BaseModel):
    email: EmailStr


class SessionTokens(BaseModel):
    access_token: str
    refresh_token: str = ""


class NewPassword(BaseModel):
    password: str = Field(..., min_length=8, max_length=200)


def _secure() -> bool:
    return settings.is_production or settings.public_url.startswith("https://")


def _set_session(response: Response, session: dict) -> None:
    response.set_cookie(ACCESS_COOKIE, session["access_token"], max_age=int(session.get("expires_in") or 3600),
                        httponly=True, secure=_secure(), samesite="lax", path="/")
    if session.get("refresh_token"):
        response.set_cookie(REFRESH_COOKIE, session["refresh_token"], max_age=REFRESH_MAX_AGE,
                            httponly=True, secure=_secure(), samesite="lax", path="/auth")


def _clear_session(response: Response) -> None:
    response.delete_cookie(ACCESS_COOKIE, path="/")
    response.delete_cookie(REFRESH_COOKIE, path="/auth")


def _limit(request: Request, what: str) -> None:
    _limiter.check(f"{what}:{client_ip(request)}", "attempts")


def _fail(e: AuthError) -> HTTPException:
    return HTTPException(e.status, e.message)


def _user_json(session: dict) -> dict:
    user = session.get("user") or {}
    return {"id": user.get("id"), "email": user.get("email"),
            "full_name": (user.get("user_metadata") or {}).get("full_name")}


@router.get("/config")
async def auth_config():
    """What the sign-in page should offer."""
    return {"google": settings.auth_google_enabled}


@router.post("/signup")
async def sign_up(body: SignUp, request: Request, response: Response):
    _limit(request, "signup")
    try:
        result = await gotrue.sign_up(body.email.lower(), body.password, body.full_name.strip(),
                                      _callback_url(body.next))
    except AuthError as e:
        raise _fail(e)
    if result.get("access_token"):           # email confirmation is off: signed in right away
        _set_session(response, result)
        return {"status": "signed_in", "user": _user_json(result)}
    return {"status": "confirm_email"}


@router.post("/login")
async def sign_in(body: Credentials, request: Request, response: Response):
    _limit(request, "login")
    try:
        session = await gotrue.sign_in(body.email.lower(), body.password)
    except AuthError as e:
        raise _fail(e)
    _set_session(response, session)
    return {"status": "signed_in", "user": _user_json(session)}


@router.post("/refresh")
async def refresh(request: Request, response: Response):
    token = request.cookies.get(REFRESH_COOKIE)
    if not token:
        raise HTTPException(401, "Please sign in.")
    try:
        session = await gotrue.refresh(token)
    except AuthError as e:
        _clear_session(response)
        raise HTTPException(401, e.message)
    _set_session(response, session)
    return {"status": "refreshed"}


@router.post("/logout")
async def sign_out(request: Request, response: Response):
    token = request.cookies.get(ACCESS_COOKIE)
    if token:
        await gotrue.sign_out(token)
    _clear_session(response)
    return {"status": "signed_out"}


@router.post("/forgot")
async def forgot_password(body: EmailOnly, request: Request):
    _limit(request, "forgot")
    try:
        await gotrue.recover(body.email.lower(), _callback_url())
    except AuthError as e:
        if e.status == 429:
            raise _fail(e)
        logger.info("Password recovery request not sent: %s", e.message)
    # Same answer whether or not the address has an account
    return {"status": "sent"}


@router.post("/session")
async def adopt_session(body: SessionTokens, request: Request, response: Response):
    """Store tokens that arrived in an email-link or OAuth redirect (URL fragment)."""
    _limit(request, "session")
    try:
        user = await verifier.verify(body.access_token)
    except InvalidToken:
        raise HTTPException(401, "This link is invalid or has expired.")
    _set_session(response, {"access_token": body.access_token, "refresh_token": body.refresh_token,
                            "expires_in": max(60, int(user.expires_at - time.time()))})
    return {"status": "signed_in", "user": {"id": user.id, "email": user.email, "full_name": user.full_name}}


@router.post("/password")
async def set_password(body: NewPassword, request: Request, user: Principal = Depends(current_user)):
    try:
        await gotrue.update_password(request.cookies.get(ACCESS_COOKIE) or "", body.password)
    except AuthError as e:
        raise _fail(e)
    return {"status": "updated"}


@router.get("/google", include_in_schema=False)
async def google(next: Optional[str] = None):
    if not settings.auth_google_enabled:
        raise HTTPException(404, "Google sign-in is not enabled.")
    return RedirectResponse(f"{settings.auth_base_url}/authorize?" +
                            urlencode({"provider": "google", "redirect_to": _callback_url(next)}))
