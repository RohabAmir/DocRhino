"""
Verifying Supabase Auth access tokens, and minting/hashing our own secrets.

Supabase signs access tokens either with asymmetric keys published as a JWKS
(current projects) or with a shared HS256 secret (legacy projects). We verify
locally whenever we can, so a request costs no network round trip:

  ES256/RS256 -> public keys from {auth}/.well-known/jwks.json (cached)
  HS256       -> SUPABASE_JWT_SECRET, if configured
  otherwise   -> ask Auth itself (GET /user), cached briefly per token
"""

import asyncio
import hashlib
import logging
import secrets
import time
from dataclasses import dataclass
from typing import Any, Dict, Optional

import httpx
import jwt

from ..core.config import settings

logger = logging.getLogger(__name__)

API_KEY_PREFIX = "drk_"
_JWKS_TTL = 600
_USER_CACHE_TTL = 60


class InvalidToken(Exception):
    def __init__(self, message: str = "Invalid session", expired: bool = False):
        super().__init__(message)
        self.expired = expired


@dataclass
class TokenUser:
    id: str
    email: str
    full_name: Optional[str]
    expires_at: int


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def new_api_key() -> str:
    return API_KEY_PREFIX + secrets.token_urlsafe(30).replace("-", "a").replace("_", "b")


def new_invite_token() -> str:
    return secrets.token_urlsafe(32)


class TokenVerifier:
    def __init__(self) -> None:
        self._jwks: Dict[str, Any] = {}
        self._jwks_at = 0.0
        self._jwks_lock = asyncio.Lock()
        self._user_cache: Dict[str, tuple] = {}

    async def verify(self, token: str) -> TokenUser:
        try:
            header = jwt.get_unverified_header(token)
        except jwt.PyJWTError:
            raise InvalidToken()
        alg = header.get("alg")
        if alg in ("ES256", "RS256", "EdDSA"):
            key = await self._public_key(header.get("kid"))
            claims = self._decode(token, key, [alg])
        elif alg == "HS256" and settings.supabase_jwt_secret:
            claims = self._decode(token, settings.supabase_jwt_secret, ["HS256"])
        elif alg == "HS256":
            claims = await self._remote_claims(token)
        else:
            raise InvalidToken()
        if claims.get("role") != "authenticated" or not claims.get("sub"):
            raise InvalidToken()
        meta = claims.get("user_metadata") or {}
        return TokenUser(
            id=claims["sub"],
            email=(claims.get("email") or "").lower(),
            full_name=(meta.get("full_name") or meta.get("name") or None),
            expires_at=int(claims.get("exp") or 0),
        )

    @staticmethod
    def _decode(token: str, key: Any, algorithms) -> Dict[str, Any]:
        try:
            return jwt.decode(token, key, algorithms=algorithms, audience="authenticated",
                              options={"require": ["exp", "sub"]}, leeway=10)
        except jwt.ExpiredSignatureError:
            raise InvalidToken("Session expired", expired=True)
        except jwt.PyJWTError:
            raise InvalidToken()

    async def _public_key(self, kid: Optional[str]):
        if kid not in self._jwks or time.monotonic() - self._jwks_at > _JWKS_TTL:
            async with self._jwks_lock:
                if kid not in self._jwks or time.monotonic() - self._jwks_at > _JWKS_TTL:
                    await self._refresh_jwks()
        key = self._jwks.get(kid)
        if key is None:
            raise InvalidToken()
        return key

    async def _refresh_jwks(self) -> None:
        url = f"{settings.auth_base_url}/.well-known/jwks.json"
        try:
            async with httpx.AsyncClient(timeout=10) as client:
                resp = await client.get(url, headers={"apikey": settings.supabase_anon_key})
                resp.raise_for_status()
            keys = {}
            for jwk in resp.json().get("keys", []):
                try:
                    keys[jwk.get("kid")] = jwt.PyJWK(jwk).key
                except jwt.PyJWTError:
                    continue
            self._jwks, self._jwks_at = keys, time.monotonic()
        except Exception as e:
            logger.warning("Couldn't fetch JWKS: %s", e)

    async def _remote_claims(self, token: str) -> Dict[str, Any]:
        """Legacy HS256 project without the secret configured: ask Auth (cached)."""
        claims = jwt.decode(token, options={"verify_signature": False})
        if claims.get("exp", 0) < time.time():
            raise InvalidToken("Session expired", expired=True)
        key = sha256_hex(token)
        hit = self._user_cache.get(key)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.get(f"{settings.auth_base_url}/user", headers={
                "apikey": settings.supabase_anon_key, "Authorization": f"Bearer {token}"})
        if resp.status_code != 200:
            raise InvalidToken()
        user = resp.json()
        verified = {**claims, "sub": user["id"], "email": user.get("email"),
                    "user_metadata": user.get("user_metadata") or {}, "role": "authenticated"}
        if len(self._user_cache) > 10_000:
            self._user_cache.clear()
        self._user_cache[key] = (time.monotonic() + _USER_CACHE_TTL, verified)
        return verified


verifier = TokenVerifier()
