"""
Postgres access: one async connection pool and two kinds of transaction.

    async with db.tenant(workspace_id) as cur:   # most API work
    async with db.system() as cur:               # auth resolution, the worker, migrations

A tenant transaction switches to the NOLOGIN role ``docrhino_tenant`` and sets
the transaction-local ``docrhino.workspace_id``. Row-Level Security then limits
every statement to that one workspace, so tenant isolation is enforced by the
database itself, not only by WHERE clauses in application code.
"""

import logging
import pathlib
import uuid
from contextlib import asynccontextmanager
from typing import AsyncIterator, Optional

from psycopg import AsyncConnection, AsyncCursor
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool

from .config import settings

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = pathlib.Path(__file__).resolve().parents[2] / "migrations"
_MIGRATION_LOCK = 7_402_118  # pg_advisory_lock key: one migrator at a time across instances


def vector_literal(values) -> str:
    """pgvector text form: '[0.1,0.2,...]'."""
    return "[" + ",".join(f"{float(v):.7g}" for v in values) + "]"


class Database:
    def __init__(self) -> None:
        self.pool: Optional[AsyncConnectionPool] = None
        self.iterative_scan = False  # pgvector >= 0.8 filtered HNSW scans

    async def connect(self) -> None:
        if not settings.database_url:
            raise RuntimeError("DATABASE_URL is not set. See .env.example.")

        async def configure(conn: AsyncConnection) -> None:
            await conn.execute("SET search_path TO docrhino, public, extensions")
            await conn.commit()

        self.pool = AsyncConnectionPool(
            settings.database_url,
            min_size=settings.db_pool_min,
            max_size=settings.db_pool_max,
            # prepare_threshold=None keeps us compatible with PgBouncer/Supavisor
            kwargs={"autocommit": False, "prepare_threshold": None, "row_factory": dict_row},
            configure=configure,
            open=False,
            name="docrhino",
        )
        await self.pool.open(wait=True, timeout=30)
        logger.info("Database pool ready")

    async def detect_features(self) -> None:
        async with self.system() as cur:
            await cur.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'")
            row = await cur.fetchone()
        version = tuple(int(x) for x in (row["extversion"] if row else "0.0").split(".")[:2])
        self.iterative_scan = version >= (0, 8)
        logger.info("pgvector %s (filtered HNSW iterative scans: %s)",
                    row["extversion"] if row else "missing", "on" if self.iterative_scan else "off")

    async def close(self) -> None:
        if self.pool:
            await self.pool.close()

    @asynccontextmanager
    async def system(self) -> AsyncIterator[AsyncCursor]:
        """A transaction as the schema owner (bypasses RLS). Keep its use narrow."""
        async with self.pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    yield cur

    @asynccontextmanager
    async def tenant(self, workspace_id) -> AsyncIterator[AsyncCursor]:
        """A transaction confined by RLS to one workspace."""
        wid = str(uuid.UUID(str(workspace_id)))  # validates the id
        async with self.pool.connection() as conn:
            async with conn.transaction():
                async with conn.cursor() as cur:
                    await cur.execute("SET LOCAL ROLE docrhino_tenant")
                    await cur.execute("SELECT set_config('docrhino.workspace_id', %s, true)", (wid,))
                    if self.iterative_scan:
                        # Keep filtered HNSW searches from returning too few rows
                        await cur.execute("SET LOCAL hnsw.iterative_scan = relaxed_order")
                    await cur.execute("SET LOCAL hnsw.ef_search = 100")
                    yield cur

    async def ping(self) -> bool:
        try:
            async with self.pool.connection(timeout=5) as conn:
                await conn.execute("SELECT 1")
            return True
        except Exception as e:  # pragma: no cover - reported by /readyz
            logger.warning("Database ping failed: %s", e)
            return False

    async def migrate(self) -> list:
        """Apply migrations/NNN_*.sql in order; returns the versions applied now."""
        applied_now = []
        async with self.pool.connection() as conn:
            await conn.execute("SELECT pg_advisory_lock(%s)", (_MIGRATION_LOCK,))
            await conn.commit()
            try:
                await conn.execute("CREATE SCHEMA IF NOT EXISTS docrhino")
                await conn.execute(
                    "CREATE TABLE IF NOT EXISTS docrhino.schema_migrations ("
                    " version text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
                await conn.commit()
                cur = await conn.execute("SELECT version FROM docrhino.schema_migrations")
                done = {r["version"] for r in await cur.fetchall()}
                await conn.commit()
                for path in sorted(MIGRATIONS_DIR.glob("*.sql")):
                    version = path.stem
                    if version in done:
                        continue
                    logger.info("Applying migration %s", version)
                    async with conn.transaction():
                        await conn.execute(path.read_text())
                        await conn.execute(
                            "INSERT INTO docrhino.schema_migrations (version) VALUES (%s)", (version,))
                    applied_now.append(version)
            finally:
                await conn.execute("SELECT pg_advisory_unlock(%s)", (_MIGRATION_LOCK,))
                await conn.commit()
        return applied_now


db = Database()
