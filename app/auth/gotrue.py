"""
Thin client for Supabase Auth (GoTrue) REST endpoints.

The browser never talks to Supabase Auth directly: it calls our /auth/*
routes, and we keep the tokens in HttpOnly cookies, out of reach of scripts.
"""

import logging
from typing import Any, Dict, Optional

import httpx

from ..core.config import settings

logger = logging.getLogger(__name__)


class AuthError(Exception):
    def __init__(self, message: str, status: int = 400, code: Optional[str] = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code


_FRIENDLY = {
    "invalid_credentials": "Email or password is incorrect.",
    "email_not_confirmed": "Please confirm your email first. Check your inbox for the link.",
    "user_already_exists": "An account with this email already exists. Sign in instead.",
    "email_exists": "An account with this email already exists. Sign in instead.",
    "weak_password": "Choose a stronger password (at least 8 characters).",
    "over_email_send_rate_limit": "Too many emails sent. Please wait a few minutes and try again.",
    "over_request_rate_limit": "Too many attempts. Please wait a minute and try again.",
    "refresh_token_not_found": "Your session has ended. Please sign in again.",
    "refresh_token_already_used": "Your session has ended. Please sign in again.",
    "session_not_found": "Your session has ended. Please sign in again.",
    "same_password": "Your new password must be different from the old one.",
    "signup_disabled": "Sign-ups are currently disabled.",
    "email_address_invalid": "That email address doesn't look valid.",
}


class GoTrue:
    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(base_url=settings.auth_base_url, timeout=15,
                                             headers={"apikey": settings.supabase_anon_key})
        return self._client

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()

    async def _call(self, method: str, path: str, *, token: Optional[str] = None,
                    json: Optional[dict] = None, params: Optional[dict] = None) -> Dict[str, Any]:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            resp = await self.client.request(method, path, json=json, params=params, headers=headers)
        except httpx.HTTPError as e:
            logger.error("Auth service unreachable: %s", e)
            raise AuthError("The sign-in service is unavailable. Please try again.", 503)
        if resp.status_code >= 400:
            try:
                body = resp.json()
            except ValueError:
                body = {}
            code = body.get("error_code") or body.get("code") or body.get("error")
            if resp.status_code == 400 and body.get("error") == "invalid_grant":
                code = code if code in _FRIENDLY else "invalid_credentials"
            message = _FRIENDLY.get(code) or body.get("msg") or body.get("message") \
                or body.get("error_description") or "Authentication failed."
            status = 429 if resp.status_code == 429 else (401 if resp.status_code in (401, 403) else 400)
            raise AuthError(message, status, code)
        return resp.json() if resp.content else {}

    async def sign_up(self, email: str, password: str, full_name: str, redirect_to: str):
        return await self._call("POST", "/signup", params={"redirect_to": redirect_to},
                                json={"email": email, "password": password,
                                      "data": {"full_name": full_name}})

    async def sign_in(self, email: str, password: str):
        return await self._call("POST", "/token", params={"grant_type": "password"},
                                json={"email": email, "password": password})

    async def refresh(self, refresh_token: str):
        return await self._call("POST", "/token", params={"grant_type": "refresh_token"},
                                json={"refresh_token": refresh_token})

    async def sign_out(self, access_token: str) -> None:
        try:
            await self._call("POST", "/logout", token=access_token)
        except AuthError:
            pass  # the session may already be gone; cookies are cleared either way

    async def recover(self, email: str, redirect_to: str) -> None:
        await self._call("POST", "/recover", params={"redirect_to": redirect_to}, json={"email": email})

    async def update_password(self, access_token: str, password: str):
        return await self._call("PUT", "/user", token=access_token, json={"password": password})

    async def settings(self) -> Dict[str, Any]:
        try:
            return await self._call("GET", "/settings")
        except AuthError:
            return {}


gotrue = GoTrue()
