# Deploying to Render

This repo ships **two** Python web services. Each one is a separate Render
service (different "Root Directory", different build/start commands, different
env vars). Both use **gunicorn** as the production WSGI server.

The application code is unchanged from local dev — `python <script>.py`
still works for the Flask dev server, and `gunicorn <module>:app` runs the
same Flask `app` object in production. Each service's startup work (DB pool
open, schema creation, seed) happens at module import time, so gunicorn
workers initialize correctly without any extra hook.

---

## Service 1 — Mock FieldPulse (`mockfieldpulse/`)

The mock CRM backed by Postgres. Render's managed Postgres provides a
`DATABASE_URL` with `?sslmode=require`; psycopg honors that automatically.

| Setting | Value |
|---|---|
| **Root Directory** | `/` *(repo root — `mock_fieldpulse.py` is here)* |
| **Runtime** | Python 3 |
| **Build Command** | `pip install -r requirements.txt` |
| **Start Command** | `gunicorn mock_fieldpulse:app --bind 0.0.0.0:$PORT` |
| **Health Check Path** | `/health` |

### Environment variables

| Name | Notes |
|---|---|
| `DATABASE_URL` | Provided by the Render Postgres add-on. Comes with `?sslmode=require` baked in. |

That's the only required env var — the API key (`x-api-key`) check in the
mock just verifies the header is present (any non-empty value works), and
the seed data is hardcoded in `_seed_data()`.

---

## Service 2 — Voice Intake Orchestrator (`voice-intake/`)

The Flask app that ties Deepgram + Anthropic + the mock together. Calls the
mock service over HTTPS once deployed.

| Setting | Value |
|---|---|
| **Root Directory** | `voice-intake` |
| **Runtime** | Python 3 |
| **Build Command** | `pip install -r requirements.txt` |
| **Start Command** | `gunicorn orchestrator:app --bind 0.0.0.0:$PORT` |
| **Health Check Path** | `/health` |

> **Health Check Path (recommended, F-82, 2026-11-08):** check that the orchestrator's Render service really
> has Health Check Path = `/health` (Settings → Health Checks). `/health` now runs `SELECT 1` through the DB
> pool (public, answers within ~5 s, 503 when the DB/pool is stuck), so Render restarts a stuck instance
> instead of every DB route failing with `PoolTimeout` until someone restarts it by hand. Production setting:
> Nick changes it, not an agent.

### Environment variables

| Name | Notes |
|---|---|
| `ANTHROPIC_API_KEY` | Claude API key for the extractor. |
| `DEEPGRAM_API_KEY` | Deepgram API key for `transcriber.py`. |
| `FIELDPULSE_BASE_URL` | **Set this to the deployed mock's Render URL** (e.g. `https://mock-fieldpulse.onrender.com`). Locally it defaults to `http://localhost:5000`. |
| `FIELDPULSE_API_KEY` | Any non-empty string; the mock just checks for the header's presence. Default `dev-test-key-12345` works. |
| `FIELDPULSE_READ_BASE_URL` | *Optional.* Real FieldPulse base URL (`https://ywe3crmpll.execute-api.us-east-2.amazonaws.com/stage`, see `docs/FIELDPULSE_API.md` §1). Used **only** by `customer_source.py` to list customers for the picker, GET only. Unset = the picker reads the mock (`FIELDPULSE_BASE_URL`). Set it together with the key below, or the picker returns a 500 config error. **Orchestrator only; never set it on the worker.** Run `probe_fieldpulse_customers.py` once before relying on it. |
| `FIELDPULSE_READ_API_KEY` | *Optional.* Mike's real FieldPulse API key for the read above. Secret. Never put it in `FIELDPULSE_API_KEY` (that one is for writes to the mock). |
| `ADMIN_USER_IDS` | **Set before deploying S1 (2026-11-14).** Comma-separated Clerk user ids (`user_...`) of the admins (Nick, Mike): only they may Delete consultations / vendor documents and Send/Retry to FieldPulse. Unset/empty = nobody is admin: those actions answer 403 `admin_not_configured` (fail closed, one startup warning). Orchestrator only. |
| `CORS_ALLOWED_ORIGINS` | *Optional, recommended (S2).* Comma-separated exact browser origins allowed to call the API, e.g. `https://threeday-voice-intake-1.onrender.com` (https, no path, no trailing slash). Absent = any origin (`*`) + a startup warning; present but empty or with no valid origin = no browser origin allowed. Server-to-server calls (`/inbound/cart`, `/health`) are unaffected. |
| `INTAKE_API_KEY` | The shared secret the React app sends as `x-intake-key`. Pick a real value here when going to production; locally defaults to `dev-intake-key`. |
| `SENTRY_DSN` | *Optional.* Sentry DSN of project `voice-intake-backend` (Sentry → Project Settings → Client Keys). Unset = Sentry off. Same value on the orchestrator and the worker. See "Sentry" below. |
| `SENTRY_ENVIRONMENT` | *Optional.* Default `production` on Render (Render sets `RENDER`), `development` elsewhere. |
| `SENTRY_RELEASE` | *Optional.* Default `RENDER_GIT_COMMIT` (Render sets it), so no need to set it on Render. |

> **Rate limits + upload limits (security chunk B = S3 + S4, 2026-11-14): nothing new to set.**
> No new env var, no new dependency. The orchestrator's rate limiter (`ratelimit.py`) uses the
> SAME `REDIS_URL` as the queue (Render Key Value, internal URL) with its own 0.5 s timeouts; if
> Redis is down it lets every request through (one warning a minute). Limits per signed-in user
> per route per clock hour (IP when there is no user): uploads/submits 60, FieldPulse Send/Retry
> + cart match/link 60, deletes 120; `/inbound/cart` 300 per IP (the secret/config check runs
> first, so only right-secret requests count; 401/503 never turn into 429). Over → 429 `{"error":"rate_limited","retry_after":s}` + `Retry-After`; the app
> shows "Too many requests. Wait ... and try again." Reads, polling and `/health` are never
> limited. Client IP = the LAST `X-Forwarded-For` entry (ProxyFix `x_for=1`, one proxy hop =
> Render's); UNVERIFIED on Render whether that hop is the real client or a Cloudflare edge, which
> only matters for `/inbound/cart` (generous limit). Upload limits: presigned PUT URLs expire in
> 15 min (the app asks right before it uploads); audio Content-Type must be on the allowlist in
> `orchestrator.AUDIO_CONTENT_TYPES` (recorder types + .m4a/.mp3/.wav/.aac/.ogg/.webm/... from
> the file picker; a file with an empty/generic type is labelled from its extension by the app;
> anything else → 400 before any upload); on submit the object must exist, be
> non-empty, carry an allowed type (audio) / `application/pdf` (documents) and be ≤ 500 MB
> (audio) / ≤ 20 MB (PDF), else 413/400, the object is deleted (best effort) and no row is made.
> Deploy orchestrator + static site together (the app sends the audio `size` so a >500 MB file
> is refused before uploading; an old app still works, it is just refused on submit instead).
> **After deploying, before the demo:** record a short test consultation and upload one PDF on
> the deployed app (both must reach "queued"), because the Content-Type check relies on R2
> returning the signed Content-Type on HEAD (true for S3; not tested against real R2 here).

> **Schema (automatic, additive):** on boot, `jobs.py` runs
> `ALTER TABLE consultation_jobs ADD COLUMN IF NOT EXISTS customer JSONB` and
> `CREATE TABLE IF NOT EXISTS customer_links (...)` (real FieldPulse id -> mock customer id).
> Existing rows are untouched (`customer` is NULL for them). No manual migration step.

> **Schema (stage 2, automatic, additive):** `jobs.py` also runs
> `ALTER TABLE consultation_jobs ADD COLUMN IF NOT EXISTS transcript TEXT` (pasted transcripts) and
> `CREATE TABLE IF NOT EXISTS fieldpulse_writes (...)` (one row per job + FieldPulse write step),
> under the same advisory lock. Old rows are untouched.

### Ferguson cart inbox (stage E2) — ORCHESTRATOR ONLY

Production settings: the owner (Nick) sets these on Render; agents only document them.
Until `INBOUND_EMAIL_SECRET` is set, `POST /inbound/cart` answers 503 and accepts nothing (the rest of the app
is unaffected). The Cloudflare Email Worker (stage E5) must send the same value.

| Name | Notes |
|---|---|
| `INBOUND_EMAIL_SECRET` | Shared secret our Cloudflare Email Worker sends as `X-Inbound-Secret`. Long random value (e.g. `openssl rand -hex 32`). Secret. Unset = inbound cart email disabled (503). |
| `INBOUND_EMAIL_DOMAIN` | *Optional.* Default `voiceconsult.app`. The domain of the cart addresses (`<alias>@<domain>`); mail to any other domain is dropped. |
| `INBOUND_AUTHSERV_ID` | *Optional.* Default `mx.cloudflare.net`. The authserv-id of the `Authentication-Results` header our receiver adds; only the topmost header with this id is trusted. **UNVERIFIED**: confirm against a real Cloudflare-received message in E5. |

Also needs: the R2 bucket (raw emails go under `ferguson-carts/`) and `CLERK_SECRET_KEY` (already set; used to read
each user's first name and verified emails). No CORS change: the Worker calls server-to-server.

**Cloudflare Email Worker (stage E5):** `mockfieldpulse/email-worker/` (`voiceconsult-cart-email`). Step-by-step
setup (secret, Email Routing, deploy, catch-all, first real test, troubleshooting) is in
`mockfieldpulse/email-worker/README.md`. Its `INBOUND_EMAIL_SECRET` (Worker secret) must equal the Render one.

---

## Service 3 — Consultation worker (`voice-intake/`, RQ)

Runs `worker.process_consultation_job` for each queued job (transcribe or paste → extract → save →
FieldPulse sync). Start command: `rq worker consultations` (Root Directory `voice-intake`). It needs the
same `DATABASE_URL`, `REDIS_URL`, `ANTHROPIC_API_KEY`, `DEEPGRAM_API_KEY` and `R2_*` as the orchestrator.
Sentry: the same optional `SENTRY_DSN` / `SENTRY_ENVIRONMENT` / `SENTRY_RELEASE` as the orchestrator
(events are tagged `component=worker`). The start command does **not** change.

### FieldPulse write variables — WORKER ONLY

Only the worker calls `fieldpulse_sync.py`. **Do not put any of these on the orchestrator**, and never put
`FIELDPULSE_READ_*` on the worker.

| Name | Notes |
|---|---|
| `FIELDPULSE_WRITE_MODE` | `dry_run` (default when unset, and for any unknown value: records the requests, sends nothing) · `off` · `test_customer_only` · `live`. **Stage 2: leave unset or `dry_run`.** Changing it is a production change: Nick's go only. |
| `FIELDPULSE_CART_WRITE_MODE` | Optional, **worker only**, Ferguson carts only (2026-11-17). Same values as `FIELDPULSE_WRITE_MODE`; overrides it for cart estimates + material lists (`sync_cart`). Unset/empty = carts follow `FIELDPULSE_WRITE_MODE` exactly; unknown value = `dry_run` + a warning. Consultations and vendor lists never read it. To put carts live while the rest stays on `test_customer_only`: deploy, then set `FIELDPULSE_CART_WRITE_MODE=live` on the worker (Nick's go, 2026-11-17). |
| `FIELDPULSE_WRITE_BASE_URL` | Real FieldPulse base URL (doc §1). Not needed for dry_run. Never the mock URL. |
| `FIELDPULSE_WRITE_API_KEY` | Mike's FieldPulse key for writes. Secret. Not needed for dry_run. |
| `FIELDPULSE_TEST_CUSTOMER_ID` | Integer id of the test customer. `test_customer_only` sends for this customer and nothing else. |
| `FIELDPULSE_TIMEZONE` | Optional, default `America/Chicago`. Used for task times. |
| `FIELDPULSE_COMMENT_COMMENTABLE_TYPE` | Optional, default `customer`. **UNVERIFIED**; stage 4 confirms. |
| `FIELDPULSE_AI_JOB_TAG_ID` | Optional job tag id for tasks. Unset = no tag. |
| `ADMIN_BASE_URL` | Optional. The React app's public URL (e.g. `https://<app>.onrender.com`, no trailing slash). Adds `Full transcript and details: <url>/#admin/<job_id>` to each comment (the admin panel, stage 3). Unset = no link. |

### Admin panel (stage 3): nothing new to configure

The admin panel lives in the React app (Home → "Admin: all consultations", or `<app url>/#admin`,
`<app url>/#admin/<job_id>`), behind the same Clerk sign-in, and reads only our Postgres through
`GET /admin/consultations[...]` on the orchestrator. No new env vars, no schema change (the manual-send log
is stored inside `consultation_jobs.result`), and no static-site rewrite rule (it uses a `#` URL).
"Send to FieldPulse" only enqueues `worker.send_consultation_to_fieldpulse` on the same `consultations`
queue; **deploy the worker together with the orchestrator** so the worker has that function (an old worker
would fail the queued job and nothing would be sent). The worker's `FIELDPULSE_WRITE_MODE` still decides
everything: in `dry_run` a manual send records "Not sent: write mode is dry_run". "Play / download audio"
uses a 15-minute presigned R2 GET (`storage.generate_download_url`); a browser plays it by navigation, so the
R2 CORS lockdown doesn't affect it.

The worker keeps `FIELDPULSE_BASE_URL` only because the deprecated mock code still imports it; the live
flow no longer writes to the mock (stage 6 removes it).

### Sentry (errors + tracing)

`observability.py` sets it up for both services (`component` tag = `orchestrator` / `worker`). With
`SENTRY_DSN` unset nothing is initialised. Settings: 100% of transactions traced, no PII
(`send_default_pii=False`), no request bodies, no stack-frame local variables (they hold transcripts and
customer records), no profiling, no Sentry logs, no AI prompts. URLs lose their query strings, request
headers are an allowlist (no `Authorization`/cookies), and log lines become breadcrumbs as their template
only (no interpolated values). The worker needs no special start command: `worker.py` initialises Sentry
inside each RQ work-horse and flushes before it exits.

Frontend (static site, `3day-app`): optional build-time env vars `VITE_SENTRY_DSN` (project
`voice-intake-frontend`; unset = Sentry off) and `SENTRY_AUTH_TOKEN` (Sentry auth token with
`project:releases` scope: uploads hidden source maps to `nd-tv/voice-intake-frontend`, then deletes the
`.map` files; unset = no source maps are built at all). `VITE_SENTRY_ENVIRONMENT` / `SENTRY_RELEASE` are
optional (release defaults to `RENDER_GIT_COMMIT`). The frontend sends `sentry-trace` / `baggage` headers
to the API only, so **deploy the orchestrator (which allows those headers in CORS) before setting
`VITE_SENTRY_DSN` on the static site**; an old orchestrator would fail the browser preflight.

> **Deploy the mock first**, copy its `https://...onrender.com` URL into the
> orchestrator's `FIELDPULSE_BASE_URL`, then deploy the orchestrator.

---

## Local development (unchanged)

Both services still run with the Flask dev server exactly as before. The
`$PORT` env var falls back to the original local defaults (`5000` for the
mock, `5100` for the orchestrator).

```bash
# Terminal 1 — mock CRM
cd mockfieldpulse
venv/bin/python mock_fieldpulse.py

# Terminal 2 — orchestrator
cd mockfieldpulse/voice-intake
venv/bin/python orchestrator.py
```

To smoke-test the production server locally before pushing, swap `python …`
for `gunicorn …` with the same `--bind` flag Render uses:

```bash
# Mock under gunicorn (production-equivalent)
cd mockfieldpulse
venv/bin/gunicorn mock_fieldpulse:app --bind 0.0.0.0:5000

# Orchestrator under gunicorn
cd mockfieldpulse/voice-intake
venv/bin/gunicorn orchestrator:app --bind 0.0.0.0:5100
```

---

## What was changed for Render-readiness

* Added `requirements.txt` to **mockfieldpulse/** and **voice-intake/**, each
  pinned to the versions currently in that service's venv.
* Added `gunicorn==23.0.0` to both files (and to both venvs).
* Moved the mock's connection-pool open + `init_db()` out of
  `if __name__ == "__main__":` into a module-level `_bootstrap()` call, so
  gunicorn workers run it on import.
* Both services' `app.run()` now reads `PORT` from the environment, with
  the original ports as the local-dev defaults. (Under gunicorn, `app.run()`
  is never called — gunicorn binds via `--bind 0.0.0.0:$PORT`.)
* No routes, request/response shapes, auth, or business logic changed.
