"""
DocRhino: AI document intelligence for teams.

Multi-tenant FastAPI application. Routers:
  /auth/*            sign-up, sign-in, sessions (HttpOnly cookies over Supabase Auth)
  /api/v1/*          workspaces, members, invitations, API keys, usage, audit log
  /api/v1/workspaces/{id}/documents|ask|stats   the document intelligence itself
  pages              landing, sign-in, app (dashboard, chat, settings), invites
"""

import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from psycopg import errors as pg_errors

from .api import auth as auth_api
from .api import documents as documents_api
from .api import workspaces as workspaces_api
from .auth.gotrue import gotrue
from .core.config import settings
from .core.db import db
from .core.observability import RequestContextMiddleware, request_id_var, setup_logging
from .services.ingest import worker
from .services.storage import storage

setup_logging()
logger = logging.getLogger("docrhino")

STATIC = Path(__file__).resolve().parents[1] / "static"
VERSION = "2.0.0"


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting DocRhino %s (%s)", VERSION, settings.environment)
    await db.connect()
    if settings.run_migrations:
        applied = await db.migrate()
        if applied:
            logger.info("Applied migrations: %s", ", ".join(applied))
    await db.detect_features()
    await storage.ensure_bucket()
    if settings.ingest_workers > 0:
        worker.start(settings.ingest_workers)
    yield
    logger.info("Shutting down")
    await worker.stop()
    await storage.close()
    await gotrue.close()
    await db.close()


app = FastAPI(
    title="DocRhino API",
    version=VERSION,
    description=(
        "AI document intelligence for teams. Every workspace is an isolated tenant: "
        "upload documents, ask questions, get answers cited to the exact page.\n\n"
        "Authenticate with a workspace API key: `Authorization: Bearer drk_…` "
        "(create one in Settings → API keys)."),
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url=None,
)

app.add_middleware(RequestContextMiddleware)
if settings.cors_origin_list:
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origin_list, allow_credentials=True,
                       allow_methods=["GET", "POST", "PATCH", "DELETE"],
                       allow_headers=["Authorization", "Content-Type", "X-Request-ID"])

app.include_router(auth_api.router)
app.include_router(workspaces_api.router)
app.include_router(documents_api.router)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


# --------------------------------------------------------------------------- errors

@app.exception_handler(pg_errors.InvalidTextRepresentation)
async def bad_identifier(request: Request, exc):
    return JSONResponse(status_code=404, content={"detail": "Not found."})


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    errors = exc.errors()
    first = errors[0] if errors else {}
    field = ".".join(str(p) for p in first.get("loc", [])[1:]) or "request"
    msg = str(first.get("msg", "invalid value")).removeprefix("Value error, ")
    return JSONResponse(status_code=422, content={"detail": f"{field}: {msg}"})


@app.exception_handler(Exception)
async def unhandled(request: Request, exc: Exception):
    logger.exception("Unhandled error on %s %s", request.method, request.url.path)
    return JSONResponse(status_code=500, content={
        "detail": "Something went wrong on our side. Please try again.",
        "request_id": request_id_var.get()})


# --------------------------------------------------------------------------- platform

@app.get("/healthz", tags=["Platform"])
async def healthz():
    """Liveness: the process is up."""
    return {"status": "ok", "version": VERSION}


@app.get("/readyz", tags=["Platform"])
async def readyz():
    """Readiness: dependencies are reachable."""
    db_ok = await db.ping()
    body = {"status": "ok" if db_ok and storage.available else "degraded",
            "database": db_ok, "storage": storage.available}
    return JSONResponse(body, status_code=200 if db_ok else 503)


@app.get("/api/v1/config", tags=["Platform"])
async def public_config():
    """Non-secret model configuration shown in the app."""
    return {
        "version": VERSION,
        "chat_provider": settings.ai_provider,
        "chat_model": settings.chat_model,
        "embedding_provider": settings.embedding_provider,
        "embedding_model": settings.embed_model,
        "embedding_dimensions": settings.embedding_dimensions,
        "top_k": settings.default_top_k,
        "max_upload_mb": settings.max_upload_mb,
        "storage_uploads": storage.available,
    }


# --------------------------------------------------------------------------- pages

def _page(name: str) -> FileResponse:
    # no-cache: browsers revalidate, so deploys show up without a hard refresh
    return FileResponse(STATIC / name, headers={"Cache-Control": "no-cache"})


@app.get("/", include_in_schema=False)
async def landing():
    return _page("landing.html")


@app.get("/login", include_in_schema=False)
@app.get("/signup", include_in_schema=False)
@app.get("/forgot", include_in_schema=False)
@app.get("/reset-password", include_in_schema=False)
@app.get("/auth/callback", include_in_schema=False)
@app.get("/auth/confirm", include_in_schema=False)
async def auth_pages():
    return _page("auth.html")


@app.get("/invite/{token}", include_in_schema=False)
async def invite_page(token: str):
    return _page("invite.html")


@app.get("/app", include_in_schema=False)
async def app_dashboard():
    return _page("dashboard.html")


@app.get("/app/chat", include_in_schema=False)
async def app_chat():
    return _page("chat.html")


@app.get("/app/settings", include_in_schema=False)
async def app_settings():
    return _page("settings.html")


# Old single-tenant URLs
@app.get("/dashboard", include_in_schema=False)
async def old_dashboard():
    return RedirectResponse("/app", 301)


@app.get("/chat", include_in_schema=False)
async def old_chat():
    return RedirectResponse("/app/chat", 301)


@app.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(STATIC / "favicon.ico", media_type="image/x-icon",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.exception_handler(404)
async def not_found(request: Request, exc):
    detail = getattr(exc, "detail", None)
    if request.url.path.startswith(("/api/", "/auth/", "/static/")) or (detail and detail != "Not Found"):
        return JSONResponse(status_code=404, content={"detail": detail or "Not found."})
    return FileResponse(STATIC / "404.html", status_code=404)
