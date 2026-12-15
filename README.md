<div align="center">

<img src="static/brand/logo.svg" alt="DocRhino" width="300">

### AI document intelligence for teams

**Upload your team's contracts, handbooks, reports and decks into a private workspace.<br/>Anyone on the team can ask a question in plain English and get an answer that cites the exact page it came from.**

[![CI](https://gh.astrobox.top/RohabAmir/NeXchat/actions/workflows/ci.yml/badge.svg)](.github/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Postgres](https://img.shields.io/badge/Postgres-RLS%20%2B%20pgvector-4169E1?logo=postgresql&logoColor=white)](migrations/001_multitenant.sql)
[![Supabase](https://img.shields.io/badge/Supabase-Auth%20%2B%20Storage-3FCF8E?logo=supabase&logoColor=white)](https://supabase.com/)
[![Render](https://img.shields.io/badge/Deploy-Render-46E3B7?logo=render&logoColor=white)](render.yaml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

<img src="docs/screenshots/01-landing.png" alt="DocRhino landing page" width="100%">

</div>

---

## What it is

DocRhino is a **multi-tenant SaaS** built on retrieval-augmented generation (RAG). Each team gets its own **workspace** with members, roles, documents, API keys, usage limits and an audit trail. Tenant isolation is enforced **in the database** with Postgres row-level security, not just in application code.

| | |
|---|---|
| 🧾 **Answers with receipts** | Every claim is cited to a passage and page; click a citation to read the source. If the answer isn't in the documents, DocRhino says so. |
| 🏢 **Workspaces** | One per team, client or project. Documents, questions, keys and files never cross a workspace boundary. |
| 👥 **Roles & invitations** | Owner, admin, member, viewer. Invitations are emailed; new people create their password from the link and land in the workspace. Single-use, email-bound, 7-day expiry. |
| 📚 **Any format, any length** | PDF, Word, PowerPoint, Excel, Markdown, CSV, HTML, JSON and text. Hundreds of files at once, indexed by a background queue. |
| 🎯 **Scoped questions** | Ask the whole library, or narrow a question to one or more documents. |
| 🔑 **REST API & API keys** | A versioned `/api/v1` with OpenAPI docs. Workspace-scoped keys, stored only as hashes. |
| 📊 **Analytics, usage & audit** | Team activity, answer quality, latency percentiles, plan quotas and a full audit log. |

<table>
<tr>
<td width="50%"><img src="docs/screenshots/04-cited-answer.png" alt="Cited answer scoped to one document"><br><sub><b>Cited answers.</b> Scoped to one contract; each claim links to its passage.</sub></td>
<td width="50%"><img src="docs/screenshots/02-dashboard.png" alt="Workspace dashboard"><br><sub><b>Workspace dashboard.</b> Library, questions, answer quality and latency.</sub></td>
</tr>
<tr>
<td><img src="docs/screenshots/05-team-and-roles.png" alt="Members, invitations and role matrix"><br><sub><b>Team & roles.</b> Members, pending invitations and the permission matrix.</sub></td>
<td><img src="docs/screenshots/06-audit-log-light.png" alt="Audit log in light theme"><br><sub><b>Audit log.</b> Written in the same transaction as the change it records.</sub></td>
</tr>
<tr>
<td><img src="docs/screenshots/03-dashboard-documents.png" alt="Documents table with uploader and actions"><br><sub><b>Shared library.</b> Uploader, size, passages and role-aware actions.</sub></td>
<td><img src="docs/screenshots/07-dashboard-light.png" alt="Dashboard in light theme"><br><sub><b>Light & dark themes</b>, with chart colours validated for colour-blind readers in both.</sub></td>
</tr>
</table>

<sub>Screenshots show synthetic demo data ("Acme Legal").</sub>

---

## Architecture

```mermaid
flowchart LR
  subgraph Browser
    UI[Vanilla JS app<br/>landing · auth · dashboard · chat · settings]
  end
  subgraph Render["Render (Docker)"]
    API[FastAPI<br/>BFF auth · /api/v1]
    W[Ingestion workers<br/>asyncio, SKIP LOCKED queue]
  end
  subgraph Supabase
    AUTH[Auth / GoTrue]
    PG[(Postgres<br/>docrhino schema<br/>RLS + pgvector HNSW)]
    ST[(Storage<br/>private bucket<br/>/workspace/doc/file)]
  end
  LLM[Gemini · OpenAI · Anthropic]

  UI -- HttpOnly cookies --> API
  UI -- signed upload URL --> ST
  API -- password / refresh / JWKS --> AUTH
  API -- SET LOCAL ROLE docrhino_tenant<br/>+ workspace GUC --> PG
  W -- claim job --> PG
  W -- download --> ST
  W & API -- embed / answer --> LLM
```

### Request lifecycle: asking a question

1. **Auth.** The browser sends an HttpOnly `dr_at` cookie, or an API client sends `Authorization: Bearer drk_…`. The JWT is verified against Supabase's JWKS (ES256/RS256), falling back to HS256 or a cached `/user` lookup. API keys are looked up by SHA-256 hash.
2. **Authorization.** `workspace(Perm.ASK)` resolves membership and role, and returns **404, not 403**, to non-members so workspace IDs can't be probed.
3. **Tenant transaction.** `db.tenant(workspace_id)` opens a transaction and runs `SET LOCAL ROLE docrhino_tenant` and `set_config('docrhino.workspace_id', …, true)`. From then on, **RLS policies filter every table**, including the vector search.
4. **Retrieve.** The question is embedded (1536-d). `docrhino.match_chunks()` runs an HNSW cosine search, optionally limited to selected documents, with iterative scans on pgvector ≥ 0.8 so filtered searches still return *k* rows.
5. **Generate.** The LLM answers only from the retrieved passages and cites `[docid#ord]`. Invalid citations are dropped. If the chat model is overloaded or slow, the request falls back to a lighter model.
6. **Account.** The question is logged for analytics, monthly quota is enforced (402), and per-user rate limits apply (429 with `Retry-After`).

### Ingestion pipeline

```
browser ──SHA-256──▶ POST /documents ──▶ (dedupe? quota?) ──▶ row: uploading + signed URL
        ──PUT file──▶ Supabase Storage  /{workspace}/{document}/{name}
        ──▶ POST /complete ──▶ queued ──▶ worker claims (FOR UPDATE SKIP LOCKED, 5-min lease)
        ──▶ extract pages/slides/sheets ──▶ chunk (~300 words, keeps location) ──▶ embed (batched, back-off)
        ──▶ chunks + HNSW ──▶ ready            (failures: retried with back-off, then "failed" + Retry button)
```

- **Durable queue in Postgres.** No Redis or Celery to run. Jobs survive restarts; a crashed worker's lease simply expires.
- **Idempotent.** A partial unique index on `(workspace_id, sha256)` prevents duplicate uploads. Re-indexing replaces a document's chunks in one transaction.
- **Back-pressure.** Provider rate limits keep the lease as a back-off timer instead of failing the document.
- **Hygiene.** Uploads abandoned for 24 hours are swept.

## Multi-tenancy design

| Layer | Isolation mechanism |
|---|---|
| **Database** | Every tenant table has `workspace_id` and a `tenant_isolation` RLS policy (`USING` and `WITH CHECK`) against `docrhino.current_workspace()`. Queries run as the non-owner role `docrhino_tenant`, so policies can't be bypassed. A composite FK `chunks(document_id, workspace_id) → documents(id, workspace_id)` makes cross-tenant chunk rows impossible. |
| **API surface** | All tables live in a private `docrhino` schema that Supabase's auto-generated REST API doesn't expose. Only the FastAPI service talks to Postgres. |
| **Storage** | A private bucket with the path prefix `{workspace_id}/`. Uploads and downloads use short-lived signed URLs minted after the permission check. |
| **API keys** | Bound to one workspace and one role (`member` or `viewer`). Only a SHA-256 hash is stored; the key is shown once. |
| **Errors** | Non-members get 404s; malformed UUIDs are 404s, not 500s. |

The test suite proves this with **raw SQL under the tenant role**: rows from workspace B are invisible from A, and inserting into B from A violates `WITH CHECK`.

### Roles

| Permission | Viewer | Member | Admin | Owner |
|---|:-:|:-:|:-:|:-:|
| Read documents, ask questions | ✓ | ✓ | ✓ | ✓ |
| Upload, re-index, delete documents | | ✓ | ✓ | ✓ |
| Invite people, change roles (admins: members and viewers only) | | | ✓ | ✓ |
| API keys, audit log, rename workspace | | | ✓ | ✓ |
| Delete workspace, promote to owner | | | | ✓ |

A workspace can never lose its last owner (409).

## Tech stack

| Concern | Choice | Why |
|---|---|---|
| API | **FastAPI** + Pydantic v2 | Typed request models, dependency-injected auth, OpenAPI for free |
| Database | **Postgres** (Supabase) via **psycopg 3** async pool | RLS for tenancy, pgvector for search, one system of record. `prepare_threshold=None` makes it PgBouncer/Supavisor safe |
| Vectors | **pgvector HNSW** (cosine, 1536-d) | No separate vector DB to keep in sync with permissions |
| Auth | **Supabase Auth** behind a backend-for-frontend | Tokens never touch JS: HttpOnly + SameSite cookies, silent refresh, Origin checks on writes |
| Storage | **Supabase Storage** with signed URLs | Large files bypass the API server entirely |
| LLMs | **Gemini** (default), OpenAI, Anthropic | Swappable per deployment with `AI_PROVIDER` / `EMBEDDING_PROVIDER`; automatic fallback model |
| Frontend | Vanilla JS + CSS design tokens | No build step; fast first paint, light and dark themes, accessible charts |
| Ops | Docker, **Render** Blueprint, GitHub Actions | Health and readiness probes, JSON logs with request IDs, security headers |
| Email | Resend or any SMTP server | Branded invitation, password-reset and sign-up confirmation emails; without it admins copy invite links |

## Run it locally

**Prerequisites:** Python 3.11, a Supabase project (free tier is fine), and a Gemini API key (free tier) or an OpenAI or Anthropic key.

```bash
git clone https://gh.astrobox.top/RohabAmir/NeXchat.git docrhino && cd docrhino
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
cp .env.example .env        # fill in DATABASE_URL, SUPABASE_*, GEMINI_API_KEY
uvicorn app.main:app --reload
```

Open http://localhost:8000 and create an account. On startup the app:
- runs the SQL migrations (under an advisory lock, so several instances can start at once);
- creates the private storage bucket;
- starts the ingestion workers.

<details>
<summary><b>Fully offline auth for development</b></summary>

`tests/mock_gotrue.py` is a small GoTrue-compatible server that issues ES256 JWTs and serves a JWKS. It's handy for UI work without touching your real auth users:

```bash
python -m tests.mock_gotrue 9999          # starts empty: sign up through the app
AUTH_URL=http://127.0.0.1:9999 uvicorn app.main:app --reload
```
</details>

### Tests

```bash
pytest -q
```

21 integration tests run the real app against a real Postgres with pgvector, an embedded server via `pgserver` locally and a `pgvector/pgvector:pg16` service in CI. Auth is the mock GoTrue; LLMs and storage are faked. Coverage:

- **Tenancy:** cross-tenant 404s everywhere, vector-search isolation, RLS checked with raw SQL, `WITH CHECK`, the composite FK.
- **Auth:** cookie login, refresh and logout, forged JWT rejected, CSRF Origin check.
- **Access control:** the full permission matrix, admin privilege-escalation blocked, last-owner rule, workspace delete requires typing its name.
- **Invitations:** bound to the invited email, single use, expiry.
- **API keys:** workspace scoping, revocation, and their role limits.
- **Documents and accounting:** de-duplication, deletion, audit log and usage.

## Deploy

DocRhino ships as a single Docker image with a [Render Blueprint](render.yaml). See **[DEPLOYMENT.md](DEPLOYMENT.md)** for the step-by-step guide (Supabase setup, Render, custom domain).

## API

Interactive docs live at `/docs`. Every route is under `/api/v1` and works with a session cookie or an API key.

```bash
curl https://<your-app>/api/v1/workspaces/$WS/ask \
  -H "Authorization: Bearer drk_…" -H "Content-Type: application/json" \
  -d '{"question": "Which vendors renew in Q1?", "document_ids": null}'
```

| Method | Route | |
|---|---|---|
| `GET` | `/api/v1/me` | Current user and workspaces (creates the first workspace on first login) |
| `POST` | `/api/v1/workspaces` | Create a workspace |
| `GET` `POST` | `/workspaces/{id}/documents` | List documents, or start an upload (returns a signed URL) |
| `POST` | `/workspaces/{id}/documents/{doc}/complete` · `/retry` | Queue a document for indexing |
| `GET` `DELETE` | `/workspaces/{id}/documents/{doc}` · `/download` | Status, original file, delete |
| `POST` | `/workspaces/{id}/ask` | Cited answer, optionally scoped with `document_ids` |
| `GET` | `/workspaces/{id}/stats` · `/usage` · `/audit-logs` | Dashboard data, quotas, audit trail |
| `*` | `/workspaces/{id}/members` · `/invitations` · `/api-keys` | Team and key management |
| `GET` | `/healthz` · `/readyz` | Liveness, and readiness (database and storage) |

## Project structure

```
app/
├── main.py              # app factory: lifespan (migrate → bucket → workers), middleware, pages, error handlers
├── core/
│   ├── config.py        # typed settings (pydantic-settings)
│   ├── db.py            # psycopg pool, tenant()/system() transactions, migration runner
│   ├── observability.py # request IDs, JSON logs, security headers
│   └── ratelimit.py     # sliding-window limiter
├── auth/
│   ├── tokens.py        # JWT verification (JWKS / HS256 / remote), API-key hashing
│   ├── gotrue.py        # Supabase Auth client
│   ├── deps.py          # Principal, WorkspaceCtx, workspace(perm) dependency, CSRF check
│   └── permissions.py   # roles → permissions matrix
├── api/                 # auth.py · workspaces.py · documents.py
└── services/            # ingest (queue + workers) · rag · chat · embedding · extractor
                         # storage · plans · audit · analytics · mailer
migrations/001_multitenant.sql   # schema, RLS policies, grants, match_chunks()
static/                  # landing, auth, invite, dashboard, chat, settings, shared JS + theme
tests/                   # integration tests + mock GoTrue
```

## Design decisions worth discussing

- **RLS over `WHERE workspace_id = …`.** Application filters are one forgotten clause away from a data leak. With RLS, a missed filter returns nothing instead of someone else's data. The trade-off is that connections must be scoped per transaction (`SET LOCAL`), which also keeps the design compatible with transaction-mode poolers.
- **Postgres as the job queue.** `FOR UPDATE SKIP LOCKED` with leases gives at-least-once processing with no extra infrastructure. That suits this scale; the worker interface would map cleanly onto SQS or Pub/Sub later.
- **Backend-for-frontend auth.** Keeping Supabase tokens in HttpOnly cookies removes the XSS token-theft class entirely. The CSRF check validates `Origin` on cookie-authenticated writes.
- **Direct-to-storage uploads.** Signed URLs keep 50 MB files off the API's memory and request timeouts. The browser hashes files first, so duplicates are caught before any bytes move.
- **Graceful model degradation.** The chat call is time-boxed. When the primary model returns 503 or times out, DocRhino answers with a lighter model rather than leaving the user waiting.
- **Grounding over fluency.** A strict prompt, validated citations and a "not in your documents" path are measured on the dashboard as *answer rate*. That's the metric a team actually cares about.

## License

MIT. See [LICENSE](LICENSE).
