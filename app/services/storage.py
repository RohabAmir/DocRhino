"""
Document storage on Supabase Storage (private bucket, REST API).

Objects live at  {workspace_id}/{document_id}/{safe file name}.
The browser uploads straight to storage through a short-lived signed URL, so
large files never pass through the API server; downloads use signed URLs too.
"""

import logging
import os
import re
from typing import List, Optional
from urllib.parse import quote

import httpx

from ..core.config import settings

logger = logging.getLogger(__name__)

_BLOCK = 1 << 20


def safe_filename(filename: str) -> str:
    stem, ext = os.path.splitext(os.path.basename(filename))
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", stem).strip("-.")[:100] or "document"
    return stem + re.sub(r"[^A-Za-z0-9.]", "", ext)[:10].lower()


def object_path(workspace_id: str, document_id: str, filename: str) -> str:
    return f"{workspace_id}/{document_id}/{safe_filename(filename)}"


class StorageError(Exception):
    pass


class SupabaseStorage:
    def __init__(self) -> None:
        self.bucket = settings.storage_bucket
        self.base = f"{settings.supabase_url.rstrip('/')}/storage/v1"
        self.available = False
        self._client: Optional[httpx.AsyncClient] = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            key = settings.supabase_service_role_key
            self._client = httpx.AsyncClient(
                base_url=self.base, timeout=httpx.Timeout(30.0, read=300.0),
                headers={"Authorization": f"Bearer {key}", "apikey": key})
        return self._client

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()

    def _obj(self, path: str) -> str:
        return f"{self.bucket}/{quote(path)}"

    async def ensure_bucket(self) -> None:
        """Create the private bucket on first run."""
        try:
            resp = await self.client.get(f"/bucket/{self.bucket}")
            if resp.status_code != 200:
                resp = await self.client.post("/bucket", json={
                    "id": self.bucket, "name": self.bucket, "public": False,
                    "file_size_limit": settings.max_upload_mb * 1024 * 1024})
                resp.raise_for_status()
                logger.info("Created private storage bucket '%s'", self.bucket)
            self.available = True
        except Exception as e:
            logger.error("Storage bucket '%s' unavailable: %s", self.bucket, e)
            self.available = False

    async def create_upload_url(self, path: str) -> str:
        resp = await self.client.post(f"/object/upload/sign/{self._obj(path)}", json={})
        if resp.status_code >= 400:
            raise StorageError(f"sign upload failed: {resp.status_code} {resp.text[:200]}")
        return f"{self.base}{resp.json()['url']}"

    async def signed_download_url(self, path: str, filename: str, expires_in: int = 300) -> str:
        resp = await self.client.post(f"/object/sign/{self._obj(path)}", json={"expiresIn": expires_in})
        if resp.status_code >= 400:
            raise StorageError(f"sign download failed: {resp.status_code}")
        url = resp.json().get("signedURL") or resp.json().get("signedUrl")
        return f"{self.base}{url}&download={quote(filename)}"

    async def download_to(self, path: str, dest: str) -> int:
        size = 0
        async with self.client.stream("GET", f"/object/{self._obj(path)}") as resp:
            if resp.status_code in (400, 404):
                raise FileNotFoundError(path)
            resp.raise_for_status()
            with open(dest, "wb") as out:
                async for block in resp.aiter_bytes(_BLOCK):
                    size += len(block)
                    out.write(block)
        return size

    async def remove(self, paths: List[str]) -> None:
        """Best effort: a leftover object costs storage, never correctness."""
        if not paths:
            return
        try:
            resp = await self.client.request("DELETE", f"/object/{self.bucket}", json={"prefixes": paths})
            resp.raise_for_status()
        except Exception as e:
            logger.warning("Couldn't delete %d storage object(s): %s", len(paths), e)


storage = SupabaseStorage()
