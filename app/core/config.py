"""
Application settings, loaded from environment variables (and .env locally).
"""

from functools import lru_cache
from typing import List, Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", case_sensitive=False, extra="ignore")

    app_name: str = "DocRhino"
    environment: str = Field(default="development")
    log_level: str = Field(default="INFO")
    # Public base URL of this app, used in invitation and email links
    public_url: str = Field(default="http://localhost:8000")
    # Extra origins allowed to call the API from a browser (comma separated)
    cors_origins: str = Field(default="")
    # Timezone for times shown inside answer messages (IANA name)
    app_timezone: str = Field(default="UTC")

    # ---- Database (Postgres + pgvector; Supabase session pooler in production)
    database_url: str = Field(default="")
    db_pool_min: int = Field(default=1)
    db_pool_max: int = Field(default=10)
    run_migrations: bool = Field(default=True)

    # ---- Supabase (Auth + Storage)
    supabase_url: str = Field(default="")
    supabase_anon_key: str = Field(default="")
    supabase_service_role_key: str = Field(default="")
    # Only for projects still on the legacy HS256 JWT secret; new projects use JWKS
    supabase_jwt_secret: str = Field(default="")
    # Override the Auth base URL (tests point this at a local mock)
    auth_url: str = Field(default="")
    auth_google_enabled: bool = Field(default=False)
    storage_bucket: str = Field(default="docrhino-documents")

    # ---- AI providers
    ai_provider: Literal["openai", "anthropic", "gemini"] = Field(default="gemini")
    embedding_provider: Literal["openai", "gemini"] = Field(default="gemini")
    gemini_api_key: str = Field(default="")
    gemini_embed_model: str = Field(default="gemini-embedding-001")
    gemini_chat_model: str = Field(default="gemini-3.5-flash")
    # Used when the main model is overloaded (503), too slow or out of quota (429); empty disables the fallback
    gemini_fallback_chat_model: str = Field(default="gemini-3.5-flash-lite")
    chat_timeout_seconds: int = Field(default=15)
    openai_api_key: str = Field(default="")
    openai_embed_model: str = Field(default="text-embedding-3-small")
    openai_chat_model: str = Field(default="gpt-4o")
    anthropic_api_key: str = Field(default="")
    anthropic_chat_model: str = Field(default="claude-haiku-5-5")

    # ---- RAG
    default_top_k: int = Field(default=6)
    chunk_size: int = Field(default=400)      # approximate tokens
    chunk_overlap: int = Field(default=60)
    temperature: float = Field(default=0.1)
    embedding_dimensions: int = Field(default=1536)

    # ---- Uploads and ingestion
    max_upload_mb: int = Field(default=50)
    ingest_workers: int = Field(default=2)

    # ---- Abuse protection (per process; use a shared store when scaling out)
    rate_limit_ask_per_minute: int = Field(default=20)
    rate_limit_auth_per_minute: int = Field(default=10)

    # ---- Transactional email: invitations, password resets, sign-up confirmations.
    # Set GMAIL_* (Gmail API over HTTPS; works where SMTP ports are blocked, e.g. Render's
    # free plan), RESEND_API_KEY (https://resend.com) or SMTP_*; with none, invite links are
    # shown in the app and Supabase Auth sends its own reset/confirmation emails.
    gmail_client_id: str = Field(default="")
    gmail_client_secret: str = Field(default="")
    gmail_refresh_token: str = Field(default="")       # OAuth scope: gmail.send
    resend_api_key: str = Field(default="")
    smtp_host: str = Field(default="")
    smtp_port: int = Field(default=587)
    smtp_user: str = Field(default="")
    smtp_password: str = Field(default="")
    # Must be an address on a domain verified with your provider
    email_from: str = Field(default="DocRhino <onboarding@resend.dev>")

    @property
    def is_production(self) -> bool:
        return self.environment.lower() in ("production", "prod")

    @property
    def auth_base_url(self) -> str:
        return (self.auth_url or f"{self.supabase_url.rstrip('/')}/auth/v1").rstrip("/")

    @property
    def cors_origin_list(self) -> List[str]:
        return [o.strip().rstrip("/") for o in self.cors_origins.split(",") if o.strip()]

    @property
    def chat_model(self) -> str:
        return {"openai": self.openai_chat_model, "anthropic": self.anthropic_chat_model,
                "gemini": self.gemini_chat_model}[self.ai_provider]

    @property
    def embed_model(self) -> str:
        return {"openai": self.openai_embed_model, "gemini": self.gemini_embed_model}[self.embedding_provider]


@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
