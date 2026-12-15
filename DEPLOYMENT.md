# Deploying DocRhino on Render

DocRhino runs as **one Docker web service on Render** that talks to **one Supabase project** (Postgres + pgvector, Auth, Storage). The service runs its own database migrations and creates its storage bucket on startup. There are no SQL scripts to run by hand.

```
Render web service (Docker) ──▶ Supabase Postgres  (docrhino schema, RLS, pgvector)
          │                 ──▶ Supabase Auth      (sign-up, sign-in, password reset, Google)
          │                 ──▶ Supabase Storage   (private bucket "docrhino-documents")
          └─────────────────▶ Gemini / OpenAI / Anthropic
```

> **Fresh data:** all DocRhino data lives in the new `docrhino` schema and the `docrhino-documents` bucket. Anything from the old NeXchat prototype (`public.rag_chunks`, the `nexchat-uploads` bucket) is not read or shown. You can delete it from the Supabase dashboard whenever you like.

---

## 1. Supabase

You can reuse your existing project or create a new one at [supabase.com](https://supabase.com). The free tier is enough.

### 1a. Database connection string

**Project → Connect → Session pooler**, then copy the URI. It looks like:

```
postgresql://postgres.<project-ref>:<DB-PASSWORD>@aws-0-<region>.pooler.supabase.com:5432/postgres
```

- Use the **Session pooler** (port 5432). It's IPv4-compatible, which Render needs. The direct `db.<ref>.supabase.co` host is IPv6-only on the free plan.
- Replace `[YOUR-PASSWORD]` with your database password. Reset it under **Project Settings → Database** if you don't know it.
- The `pgvector` extension is enabled automatically by the first migration.

### 1b. API keys

**Project Settings → API**: copy the **Project URL**, the **anon** key and the **service_role** key.

> The service-role key is a server-side secret. It only goes into Render's environment, never into the browser or git.

JWT verification uses your project's JWKS automatically. You only need `SUPABASE_JWT_SECRET` if your project still signs tokens with the legacy HS256 secret. It's under **Project Settings → JWT Keys → Legacy JWT secret**. Without it, DocRhino falls back to asking Supabase to validate each token, cached for 60 seconds.

### 1c. Auth settings

**Authentication → URL Configuration**:

| Setting | Value |
|---|---|
| Site URL | `https://<your-service>.onrender.com` (or your custom domain) |
| Redirect URLs | `https://<your-service>.onrender.com/auth/callback`<br>`https://<your-service>.onrender.com/**`<br>`http://localhost:8000/**` (for local development) |

**Authentication → Sign In / Providers → Email**:
- **Confirm email**: on (recommended).
- With email set up in DocRhino (section 1d), DocRhino sends its own branded confirmation, password-reset and invitation emails, and the links point at your own domain. Supabase's built-in sender (a few emails an hour) is then only used for Google sign-in edge cases. If you skip 1d, add custom SMTP under **Authentication → Emails → SMTP Settings** before inviting real users.

### 1d. Email (invitations, password resets, confirmations)

DocRhino emails invitations, so admins don't have to copy and paste links. New teammates click the link, create their password and land in the workspace, with no separate sign-up or confirmation step.

**Option A: Resend (recommended).**
1. Create an account at [resend.com](https://resend.com) and an API key under **API Keys**.
2. **Domains → Add domain**, then add the DNS records it shows at your domain registrar. Wait until it says *Verified*.
3. Set `RESEND_API_KEY` and `EMAIL_FROM=DocRhino <noreply@yourdomain.com>` on Render.

Without a verified domain, Resend only delivers to the address of your own Resend account, so invitations to anyone else fail. The app still shows the invite link in that case, so nothing breaks.

**Option B: Gmail API (no domain needed; works on Render's free plan).**
Render's free web services block the SMTP ports (25, 465, 587), so this sends over HTTPS instead.
1. In [Google Cloud Console](https://console.cloud.google.com/), create a project and enable the **Gmail API**.
2. **OAuth consent screen** → External → **Publish app**. In "Testing" mode the refresh token expires after 7 days.
3. Create an **OAuth client ID** and get a refresh token for the sending Gmail account with the scope `https://www.googleapis.com/auth/gmail.send`.
4. Set `GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET`, `GMAIL_REFRESH_TOKEN` and `EMAIL_FROM=DocRhino <that Gmail address>`.

**Option C: Gmail SMTP (local development or a paid Render plan).**
1. Turn on 2-Step Verification for the Google account, then create an **App password** at [myaccount.google.com/apppasswords](https://myaccount.google.com/apppasswords).
2. Set `SMTP_HOST=smtp.gmail.com`, `SMTP_PORT=587`, `SMTP_USER=<your Gmail address>`, `SMTP_PASSWORD=<the 16-character app password>` and `EMAIL_FROM=DocRhino <your Gmail address>`.

Emails then come from your Gmail address. That's fine to start with; move to Option A when you have a domain.

To check it works: **Settings → Members → Invite people** should say *Invitation sent*, and **Forgot password?** on the sign-in page should deliver a *Reset your DocRhino password* email.

**Optional, Google sign-in:**
1. Enable Google under **Sign In / Providers** using a Google OAuth client.
2. Set its authorised redirect URI to `https://<project-ref>.supabase.co/auth/v1/callback`.
3. Set `AUTH_GOOGLE_ENABLED=true` on Render.

---

## 2. Render

### Option A: Blueprint (recommended)

1. Push this repository to GitHub (already done if you're reading this on `main`).
2. In Render: **New → Blueprint**, connect the repository, and select `render.yaml`.
3. Render lists every variable marked `sync: false`. Fill them in:

| Variable | Value |
|---|---|
| `PUBLIC_URL` | `https://<service-name>.onrender.com`. Must match exactly, because it's used for auth redirects, invite links and CSRF checks. Update it if you add a custom domain. |
| `DATABASE_URL` | Session-pooler URI from step 1a |
| `SUPABASE_URL` / `SUPABASE_ANON_KEY` / `SUPABASE_SERVICE_ROLE_KEY` | From step 1b |
| `SUPABASE_JWT_SECRET` | Optional (see 1b) |
| `GEMINI_API_KEY` | From [Google AI Studio](https://aistudio.google.com/apikey) |
| `OPENAI_API_KEY`, `ANTHROPIC_API_KEY` | Optional; only if you switch `AI_PROVIDER` / `EMBEDDING_PROVIDER` |
| `GMAIL_CLIENT_ID`, `GMAIL_CLIENT_SECRET`, `GMAIL_REFRESH_TOKEN`, `EMAIL_FROM` | Invitation, password-reset and confirmation emails (section 1d). `RESEND_API_KEY` or `SMTP_*` work too; add them in the dashboard |

4. **Apply.** The first build takes about 3–4 minutes. When the deploy log shows `Applied migrations: 001_multitenant` and `Ingestion workers started`, open the URL and sign up.

### Option B: manual web service

**New → Web Service**, then:
- **Runtime:** Docker.
- **Health check path:** `/healthz`.
- **Environment:** add the variables above, plus `ENVIRONMENT=production`.

Render injects `$PORT` automatically.

### Plan notes

- **Free instances sleep after 15 minutes idle.** The first request then takes about 30–60 seconds, and documents queued while asleep are indexed when the service wakes. That's fine for a portfolio demo; use **Starter** for anything people rely on.
- Each instance runs `INGEST_WORKERS` (default 2) indexing workers. Scaling to several instances is safe: jobs are claimed with `FOR UPDATE SKIP LOCKED` and migrations take an advisory lock.
- `DB_POOL_MAX` × number of instances must stay under your Supabase pooler limit. The defaults are fine on the free plan.

---

## 3. Verify the deployment

```bash
curl https://<service>.onrender.com/healthz   # {"status":"ok"}: the process is up
curl https://<service>.onrender.com/readyz    # {"status":"ok","database":true,"storage":true}
```

Then, in the browser:
1. **Sign up** and confirm your email. The first login creates your workspace automatically.
2. **Upload** a document from the dashboard and watch it go *Queued → Reading → Embedding → Ready*.
3. **Ask** a question in **Ask DocRhino** and click a citation.
4. **Settings → Members → Invite people.** The invitee gets an email; they click it, create a password and land in the workspace.
5. **Sign out → Forgot password?** The reset email arrives; its link lets you choose a new password.
6. **Settings → API keys.** Create a key and run the curl example shown on that page.

## 4. Custom domain (optional)

Render → your service → **Settings → Custom Domains**. Add the domain and create the DNS record Render shows you. Then update:
- `PUBLIC_URL` on Render;
- the **Site URL** and **Redirect URLs** in Supabase Auth.

## 5. Operations

| Task | How |
|---|---|
| Logs | Render → **Logs**. Production logs are JSON lines with `request_id`, `user` and `workspace`; every response carries `X-Request-ID`. |
| Database schema changes | Add `migrations/002_*.sql`. It's applied once, in order, on the next deploy. |
| Rotate an AI key | Update the variable on Render; it redeploys automatically. |
| Plan limits | Edit `app/services/plans.py`, or change `workspaces.plan` to `team` / `enterprise` for a workspace in the Supabase SQL editor. |
| Roll back | Render → **Events** → a previous deploy → **Rollback**. Migrations are additive, so older builds keep working. |

## Troubleshooting

| Symptom | Fix |
|---|---|
| Deploy fails with `DATABASE_URL is not set` | Add the variable. Note that `sync: false` values must be entered in the dashboard. |
| `connection refused` / `Network is unreachable` to Postgres | You used the direct `db.<ref>.supabase.co` host. Switch to the **Session pooler** URI. |
| `password authentication failed` | The URI still contains `[YOUR-PASSWORD]`, or the password has special characters that need URL-encoding. |
| Signing in redirects to `localhost` | `PUBLIC_URL` or the Supabase **Site URL** still points at localhost. |
| "Cross-site request blocked." (403) on writes | `PUBLIC_URL` doesn't match the domain in the browser's address bar. |
| Confirmation emails never arrive | Set up email (section 1d). Without it, Supabase's built-in sender allows only a few emails an hour. |
| Invite says "Email couldn't be sent" | Check Render logs for `Email to … failed`. With Resend, `403` means `EMAIL_FROM` isn't on a verified domain. With Gmail, use an App password, not your normal password. |
| Reset or confirmation link says it's invalid | Links work once and expire (reset: 1 hour). Some email scanners open links early; request a new one. |
| `/readyz` shows `"storage": false` | Check `SUPABASE_URL` and `SUPABASE_SERVICE_ROLE_KEY`. |
| Answers are slow or say the model is busy | The primary Gemini model is overloaded. DocRhino falls back to `GEMINI_FALLBACK_CHAT_MODEL` after `CHAT_TIMEOUT_SECONDS`; lower the timeout or switch `GEMINI_CHAT_MODEL`. |
