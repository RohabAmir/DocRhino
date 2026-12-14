-- DocRhino: multi-tenant schema.
--
-- Applied automatically on startup by app/core/db.py (inside a transaction,
-- under an advisory lock, recorded in docrhino.schema_migrations).
--
-- Tenancy model
--   * Every tenant-owned row carries workspace_id.
--   * The API runs tenant queries as the NOLOGIN role docrhino_tenant with
--     the transaction-local setting docrhino.workspace_id. Row-Level Security
--     policies compare the two, so a query that forgets its WHERE clause still
--     cannot see another workspace's rows.
--   * Everything lives in the "docrhino" schema, which Supabase's REST API
--     does not expose, so the public anon key cannot reach any of it.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE SCHEMA IF NOT EXISTS docrhino;

-- ---------------------------------------------------------------------------
-- Tenant role
-- ---------------------------------------------------------------------------
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'docrhino_tenant') THEN
    CREATE ROLE docrhino_tenant NOLOGIN NOINHERIT;
  END IF;
END $$;
GRANT docrhino_tenant TO CURRENT_USER;
GRANT USAGE ON SCHEMA docrhino TO docrhino_tenant;

-- The workspace the current transaction acts for (NULL outside tenant scope)
CREATE OR REPLACE FUNCTION docrhino.current_workspace() RETURNS uuid
LANGUAGE sql STABLE AS $$
  SELECT nullif(current_setting('docrhino.workspace_id', true), '')::uuid
$$;
GRANT EXECUTE ON FUNCTION docrhino.current_workspace() TO docrhino_tenant;

-- ---------------------------------------------------------------------------
-- Identity (mirrors Supabase Auth users we have seen)
-- ---------------------------------------------------------------------------
CREATE TABLE docrhino.users (
  id           uuid PRIMARY KEY,               -- Supabase Auth user id (JWT sub)
  email        text NOT NULL,
  full_name    text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX users_email_idx ON docrhino.users (lower(email));

-- ---------------------------------------------------------------------------
-- Workspaces and membership
-- ---------------------------------------------------------------------------
CREATE TABLE docrhino.workspaces (
  id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  name        text NOT NULL CHECK (length(name) BETWEEN 1 AND 80),
  plan        text NOT NULL DEFAULT 'free' CHECK (plan IN ('free', 'team', 'enterprise')),
  created_by  uuid REFERENCES docrhino.users (id) ON DELETE SET NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE docrhino.memberships (
  workspace_id uuid NOT NULL REFERENCES docrhino.workspaces (id) ON DELETE CASCADE,
  user_id      uuid NOT NULL REFERENCES docrhino.users (id) ON DELETE CASCADE,
  role         text NOT NULL CHECK (role IN ('owner', 'admin', 'member', 'viewer')),
  created_at   timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (workspace_id, user_id)
);
CREATE INDEX memberships_user_idx ON docrhino.memberships (user_id);

CREATE TABLE docrhino.invitations (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id uuid NOT NULL REFERENCES docrhino.workspaces (id) ON DELETE CASCADE,
  email        text NOT NULL,
  role         text NOT NULL CHECK (role IN ('admin', 'member', 'viewer')),
  token_hash   text NOT NULL UNIQUE,            -- sha256 of the link token; the token itself is never stored
  invited_by   uuid REFERENCES docrhino.users (id) ON DELETE SET NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  expires_at   timestamptz NOT NULL,
  accepted_at  timestamptz,
  accepted_by  uuid REFERENCES docrhino.users (id) ON DELETE SET NULL,
  revoked_at   timestamptz
);
CREATE INDEX invitations_ws_idx ON docrhino.invitations (workspace_id, created_at DESC);
-- One open invitation per address per workspace
CREATE UNIQUE INDEX invitations_open_idx ON docrhino.invitations (workspace_id, lower(email))
  WHERE accepted_at IS NULL AND revoked_at IS NULL;

CREATE TABLE docrhino.api_keys (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id uuid NOT NULL REFERENCES docrhino.workspaces (id) ON DELETE CASCADE,
  name         text NOT NULL CHECK (length(name) BETWEEN 1 AND 60),
  prefix       text NOT NULL,                  -- first characters, shown in the UI
  key_hash     text NOT NULL UNIQUE,           -- sha256 of the full key
  role         text NOT NULL CHECK (role IN ('member', 'viewer')),
  created_by   uuid REFERENCES docrhino.users (id) ON DELETE SET NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  last_used_at timestamptz,
  revoked_at   timestamptz
);
CREATE INDEX api_keys_ws_idx ON docrhino.api_keys (workspace_id);

-- ---------------------------------------------------------------------------
-- Documents, chunks and the vector index
-- ---------------------------------------------------------------------------
CREATE TABLE docrhino.documents (
  id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  workspace_id   uuid NOT NULL REFERENCES docrhino.workspaces (id) ON DELETE CASCADE,
  name           text NOT NULL,
  ext            text NOT NULL DEFAULT '',
  mime           text,
  size_bytes     bigint NOT NULL CHECK (size_bytes > 0),
  sha256         text,
  storage_path   text NOT NULL,
  -- uploading -> queued -> processing -> ready | failed
  status         text NOT NULL DEFAULT 'uploading'
                 CHECK (status IN ('uploading', 'queued', 'processing', 'ready', 'failed')),
  stage          text,
  progress       real NOT NULL DEFAULT 0,
  attempts       int NOT NULL DEFAULT 0,
  locked_at      timestamptz,                  -- worker heartbeat while processing
  error          text,
  chunk_count    int NOT NULL DEFAULT 0,
  word_count     int NOT NULL DEFAULT 0,
  location_kind  text,                         -- page | slide | sheet
  location_count int,
  uploaded_by    uuid REFERENCES docrhino.users (id) ON DELETE SET NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  updated_at     timestamptz NOT NULL DEFAULT now(),
  indexed_at     timestamptz,
  UNIQUE (id, workspace_id)
);
CREATE INDEX documents_ws_idx ON docrhino.documents (workspace_id, created_at DESC);
CREATE INDEX documents_queue_idx ON docrhino.documents (created_at) WHERE status IN ('queued', 'processing');
-- Content-addressed de-duplication within a workspace
CREATE UNIQUE INDEX documents_sha_idx ON docrhino.documents (workspace_id, sha256)
  WHERE sha256 IS NOT NULL AND status <> 'failed';

CREATE TABLE docrhino.chunks (
  id           bigserial PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES docrhino.workspaces (id) ON DELETE CASCADE,
  document_id  uuid NOT NULL,
  ord          int NOT NULL,
  location     text,                           -- "p. 4", "slides 2–3", "sheet Q1"
  content      text NOT NULL,
  embedding    vector(1536) NOT NULL,
  created_at   timestamptz NOT NULL DEFAULT now(),
  UNIQUE (document_id, ord),
  -- A chunk can only point at a document of its own workspace
  FOREIGN KEY (document_id, workspace_id)
    REFERENCES docrhino.documents (id, workspace_id) ON DELETE CASCADE
);
CREATE INDEX chunks_ws_idx ON docrhino.chunks (workspace_id);
CREATE INDEX chunks_embedding_idx ON docrhino.chunks USING hnsw (embedding vector_cosine_ops);

-- ---------------------------------------------------------------------------
-- Question log and audit trail
-- ---------------------------------------------------------------------------
CREATE TABLE docrhino.queries (
  id             bigserial PRIMARY KEY,
  workspace_id   uuid NOT NULL REFERENCES docrhino.workspaces (id) ON DELETE CASCADE,
  user_id        uuid REFERENCES docrhino.users (id) ON DELETE SET NULL,
  api_key_id     uuid REFERENCES docrhino.api_keys (id) ON DELETE SET NULL,
  question       text NOT NULL,
  answered       boolean NOT NULL,
  latency_ms     int,
  top_similarity real,
  cited_docs     text[] NOT NULL DEFAULT '{}',
  created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX queries_ws_idx ON docrhino.queries (workspace_id, created_at DESC);

CREATE TABLE docrhino.audit_logs (
  id           bigserial PRIMARY KEY,
  workspace_id uuid NOT NULL REFERENCES docrhino.workspaces (id) ON DELETE CASCADE,
  actor_id     uuid,                           -- user id or api key id
  actor_type   text NOT NULL CHECK (actor_type IN ('user', 'api_key', 'system')),
  actor_label  text,
  action       text NOT NULL,                  -- e.g. document.deleted
  target_type  text,
  target_id    text,
  target_label text,
  metadata     jsonb NOT NULL DEFAULT '{}',
  ip           text,
  created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX audit_ws_idx ON docrhino.audit_logs (workspace_id, created_at DESC);

-- ---------------------------------------------------------------------------
-- Row-Level Security: tenant role sees exactly one workspace
-- ---------------------------------------------------------------------------
ALTER TABLE docrhino.workspaces  ENABLE ROW LEVEL SECURITY;
ALTER TABLE docrhino.memberships ENABLE ROW LEVEL SECURITY;
ALTER TABLE docrhino.invitations ENABLE ROW LEVEL SECURITY;
ALTER TABLE docrhino.api_keys    ENABLE ROW LEVEL SECURITY;
ALTER TABLE docrhino.documents   ENABLE ROW LEVEL SECURITY;
ALTER TABLE docrhino.chunks      ENABLE ROW LEVEL SECURITY;
ALTER TABLE docrhino.queries     ENABLE ROW LEVEL SECURITY;
ALTER TABLE docrhino.audit_logs  ENABLE ROW LEVEL SECURITY;
ALTER TABLE docrhino.users       ENABLE ROW LEVEL SECURITY;

CREATE POLICY tenant_isolation ON docrhino.workspaces TO docrhino_tenant
  USING (id = docrhino.current_workspace()) WITH CHECK (id = docrhino.current_workspace());
CREATE POLICY tenant_isolation ON docrhino.memberships TO docrhino_tenant
  USING (workspace_id = docrhino.current_workspace()) WITH CHECK (workspace_id = docrhino.current_workspace());
CREATE POLICY tenant_isolation ON docrhino.invitations TO docrhino_tenant
  USING (workspace_id = docrhino.current_workspace()) WITH CHECK (workspace_id = docrhino.current_workspace());
CREATE POLICY tenant_isolation ON docrhino.api_keys TO docrhino_tenant
  USING (workspace_id = docrhino.current_workspace()) WITH CHECK (workspace_id = docrhino.current_workspace());
CREATE POLICY tenant_isolation ON docrhino.documents TO docrhino_tenant
  USING (workspace_id = docrhino.current_workspace()) WITH CHECK (workspace_id = docrhino.current_workspace());
CREATE POLICY tenant_isolation ON docrhino.chunks TO docrhino_tenant
  USING (workspace_id = docrhino.current_workspace()) WITH CHECK (workspace_id = docrhino.current_workspace());
CREATE POLICY tenant_isolation ON docrhino.queries TO docrhino_tenant
  USING (workspace_id = docrhino.current_workspace()) WITH CHECK (workspace_id = docrhino.current_workspace());
CREATE POLICY tenant_isolation ON docrhino.audit_logs TO docrhino_tenant
  USING (workspace_id = docrhino.current_workspace()) WITH CHECK (workspace_id = docrhino.current_workspace());
-- Profiles are readable only for people who belong to the current workspace
CREATE POLICY workspace_members ON docrhino.users FOR SELECT TO docrhino_tenant
  USING (EXISTS (SELECT 1 FROM docrhino.memberships m
                 WHERE m.user_id = users.id AND m.workspace_id = docrhino.current_workspace()));

GRANT SELECT, UPDATE ON docrhino.workspaces TO docrhino_tenant;
GRANT SELECT, INSERT, UPDATE, DELETE ON docrhino.memberships, docrhino.invitations, docrhino.api_keys,
  docrhino.documents, docrhino.chunks TO docrhino_tenant;
GRANT SELECT, INSERT ON docrhino.queries, docrhino.audit_logs TO docrhino_tenant;
GRANT SELECT ON docrhino.users TO docrhino_tenant;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA docrhino TO docrhino_tenant;

-- ---------------------------------------------------------------------------
-- Retrieval: nearest passages inside the current workspace (RLS applies)
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION docrhino.match_chunks(
  query_embedding vector(1536),
  match_count int DEFAULT 6,
  document_ids uuid[] DEFAULT NULL
)
RETURNS TABLE (chunk_pk bigint, document_id uuid, ord int, location text, content text,
               document_name text, similarity float)
LANGUAGE sql STABLE SECURITY INVOKER AS $$
  SELECT c.id, c.document_id, c.ord, c.location, c.content, d.name,
         1 - (c.embedding <=> query_embedding) AS similarity
  FROM docrhino.chunks c
  JOIN docrhino.documents d ON d.id = c.document_id
  WHERE c.workspace_id = docrhino.current_workspace()
    AND (document_ids IS NULL OR c.document_id = ANY (document_ids))
  ORDER BY c.embedding <=> query_embedding
  LIMIT match_count
$$;
GRANT EXECUTE ON FUNCTION docrhino.match_chunks(vector, int, uuid[]) TO docrhino_tenant;
