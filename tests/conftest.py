"""
Test harness: a real Postgres with pgvector, a mock Supabase Auth, and fakes
for storage, embeddings and the chat model (no network, deterministic).

Postgres comes from TEST_DATABASE_URL (CI: a pgvector service container) or,
locally, an embedded server started with the `pgserver` package.
"""

import asyncio
import hashlib
import math
import os
import re
import socket
import threading
import time
import uuid

import pytest

# ---------------------------------------------------------------- environment first


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _database_url() -> str:
    url = os.environ.get("TEST_DATABASE_URL")
    if url:
        return url
    import pgserver  # local runs only
    data = os.path.join(os.path.dirname(__file__), ".pgdata")
    srv = pgserver.get_server(data, cleanup_mode=None)
    name = f"docrhino_test_{uuid.uuid4().hex[:8]}"
    srv.psql(f"CREATE DATABASE {name};")
    return srv.get_uri(name)


AUTH_PORT = _free_port()
os.environ.update({
    "DATABASE_URL": _database_url(),
    "AUTH_URL": f"http://127.0.0.1:{AUTH_PORT}",
    "SUPABASE_URL": "http://storage.invalid",
    "SUPABASE_ANON_KEY": "anon",
    "SUPABASE_SERVICE_ROLE_KEY": "service",
    "SUPABASE_JWT_SECRET": "",
    "AI_PROVIDER": "gemini",
    "EMBEDDING_PROVIDER": "gemini",
    "GEMINI_API_KEY": "test-key",
    "PUBLIC_URL": "http://testserver",
    "ENVIRONMENT": "test",
    "INGEST_WORKERS": "1",
    "RATE_LIMIT_ASK_PER_MINUTE": "1000",
    "RATE_LIMIT_AUTH_PER_MINUTE": "1000",
    "RESEND_API_KEY": "",
    "SMTP_HOST": "",          # never send real email from tests, whatever .env says
    "SMTP_USER": "",
    "SMTP_PASSWORD": "",
    "GMAIL_CLIENT_ID": "",
    "GMAIL_CLIENT_SECRET": "",
    "GMAIL_REFRESH_TOKEN": "",
})

from tests import mock_gotrue  # noqa: E402


def _run_auth():
    import uvicorn
    uvicorn.run(mock_gotrue.app, host="127.0.0.1", port=AUTH_PORT, log_level="error")


threading.Thread(target=_run_auth, daemon=True).start()
for _ in range(100):
    try:
        socket.create_connection(("127.0.0.1", AUTH_PORT), timeout=0.1).close()
        break
    except OSError:
        time.sleep(0.05)

import httpx  # noqa: E402

from app.main import app  # noqa: E402
from app.services import chat as chat_mod  # noqa: E402
from app.services import embedding as embed_mod  # noqa: E402
from app.services.storage import storage  # noqa: E402

# ---------------------------------------------------------------- fakes


class FakeStorage:
    """In-memory stand-in for Supabase Storage."""

    def __init__(self):
        self.objects = {}
        self.available = True

    async def ensure_bucket(self):
        storage.available = True

    async def create_upload_url(self, path):
        return f"http://fake-storage/{path}"

    async def signed_download_url(self, path, filename, expires_in=300):
        return f"http://fake-storage/{path}?download={filename}"

    async def download_to(self, path, dest):
        if path not in self.objects:
            raise FileNotFoundError(path)
        with open(dest, "wb") as f:
            f.write(self.objects[path])
        return len(self.objects[path])

    async def remove(self, paths):
        for p in paths:
            self.objects.pop(p, None)

    async def close(self):
        pass


fake_storage = FakeStorage()
for name in ("ensure_bucket", "create_upload_url", "signed_download_url", "download_to", "remove", "close"):
    setattr(storage, name, getattr(fake_storage, name))


def fake_vector(text: str, dims: int = 1536):
    """Bag-of-words hashing embedding: shared words -> high cosine similarity."""
    v = [0.0] * dims
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        v[int(hashlib.md5(w.encode()).hexdigest(), 16) % dims] += 1.0
    norm = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / norm for x in v]


async def _embed_texts(texts, task_type="RETRIEVAL_DOCUMENT"):
    return [fake_vector(t) for t in texts]


async def _generate_answer(query, blocks):
    return f"From the documents: {blocks[0]['text'][:60]} [{blocks[0]['chunk_id']}]"


embed_mod.embedding_service.embed_texts = _embed_texts
chat_mod.chat_service.generate_answer = _generate_answer

# ---------------------------------------------------------------- fixtures


@pytest.fixture(scope="session")
async def app_ready():
    async with app.router.lifespan_context(app):
        yield app


class Session:
    """A browser-like client signed in as one user (cookies)."""

    def __init__(self, client: httpx.AsyncClient, email: str):
        self.client = client
        self.email = email
        self.workspace_id = None

    async def get(self, url, **kw):
        return await self.client.get(url, **kw)

    async def post(self, url, **kw):
        return await self.client.post(url, **kw)

    async def patch(self, url, **kw):
        return await self.client.patch(url, **kw)

    async def delete(self, url, **kw):
        return await self.client.delete(url, **kw)

    def ws(self, path: str = "", wid: str = None) -> str:
        return f"/api/v1/workspaces/{wid or self.workspace_id}{path}"

    async def upload(self, filename: str, content: bytes, wid: str = None) -> dict:
        sha = hashlib.sha256(content).hexdigest()
        r = await self.post(self.ws("/documents", wid), json={"filename": filename, "size_bytes": len(content),
                                                              "sha256": sha})
        assert r.status_code in (200, 201), r.text
        body = r.json()
        if body["duplicate"]:
            return body
        path = body["upload_url"].removeprefix("http://fake-storage/")
        fake_storage.objects[path] = content
        r = await self.post(self.ws(f"/documents/{body['document_id']}/complete", wid))
        assert r.status_code == 200, r.text
        return await self.wait_ready(body["document_id"], wid)

    async def wait_ready(self, doc_id: str, wid: str = None) -> dict:
        for _ in range(200):
            r = await self.get(self.ws(f"/documents/{doc_id}", wid))
            doc = r.json()
            if doc["status"] in ("ready", "failed"):
                return doc
            await asyncio.sleep(0.05)
        raise AssertionError(f"document never finished: {doc}")


@pytest.fixture
def make_session(app_ready):
    clients = []

    async def _make(email: str = None, full_name: str = "Test User") -> Session:
        email = email or f"user-{uuid.uuid4().hex[:8]}@example.com"
        client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app_ready), base_url="http://testserver")
        clients.append(client)
        mock_gotrue.create_user(email, "correct-horse-1", full_name)
        r = await client.post("/auth/login", json={"email": email, "password": "correct-horse-1"})
        assert r.status_code == 200, r.text
        s = Session(client, email)
        me = (await s.get("/api/v1/me")).json()
        s.workspace_id = me["workspaces"][0]["id"]
        s.user_id = me["user"]["id"]
        return s

    yield _make
    for c in clients:
        asyncio.get_event_loop().create_task(c.aclose())


@pytest.fixture
def anon(app_ready):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app_ready), base_url="http://testserver")
