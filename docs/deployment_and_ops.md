# Deployment, Environment & Operations

This document is the canonical reference for environment variables, Discord bot/OAuth setup, local development, GCP Cloud Run + Firebase Hosting deployment, and private-to-public repository mirroring.

---

## 1. Environment Variables Reference

All runtime environment variables read by the Python backend and Vite frontend (copy [`.env.example`](../.env.example) to `.env` for local development):

### 1.1 Discord & Security
| Variable | Required | Default | Purpose |
|---|---|---|---|
| `DISCORD_TOKEN` | Yes (for sync/Discord API) | — | Discord Bot token used by `DiscordExtractor`, RBAC guild/role lookups, and `/full-content` hydration. User tokens are rejected. |
| `DISCORD_CLIENT_ID` | Prod OAuth | — | Discord application OAuth2 client ID (`src/server.py`). |
| `DISCORD_CLIENT_SECRET` | Prod OAuth | — | Discord application OAuth2 client secret (`src/server.py`, scrubbed from subprocesses). |
| `DISCORD_REDIRECT_URI` | Prod OAuth | — | Primary OAuth2 callback URL (e.g., `http://localhost:5173/auth/callback` locally). |
| `SOCRATES_ALLOWED_REDIRECT_URIS` | Optional | `DISCORD_REDIRECT_URI` | Comma-separated allowlist of valid OAuth2 `redirect_uri` values. |
| `JWT_SECRET` | **Yes in Prod** | Ephemeral dev key | HS256 signing key & audit IP HMAC key ($\ge 32$ chars, non-placeholder required in production; fails startup otherwise). |
| `SOCRATES_INSTANCE_ADMINS` | Recommended | `""` | Comma-separated Discord User Snowflake IDs granted global `instance_admin` permissions. |
| `CORS_ORIGINS` | Optional | Firebase origins | Comma-separated extra allowed CORS origins (`https://`-only in production). |

### 1.2 Environment Mode & Local Dev Login
| Variable | Required | Default | Purpose |
|---|---|---|---|
| `SOCRATES_ENV` | Recommended | `"development"` | Set `"production"` on deployed servers (enforces `JWT_SECRET`, hides `/docs`, blocks `dev-login`). |
| `K_SERVICE` | Cloud Run auto | — | Automatically set by Google Cloud Run; when non-empty, activates production mode regardless of `SOCRATES_ENV`. |
| `SOCRATES_ENABLE_DEV_LOGIN` | Optional (dev only) | `"false"` | Must be `"true"` alongside `SOCRATES_ENV=development` and non-prod env to mount `/api/auth/dev-login`. |
| `SOCRATES_DEV_ROLE` | Dev login only | `"instance_admin"` | Simulated role (`instance_admin`, `server_admin`, `curator`, `participant`, `viewer`). |
| `SOCRATES_DEV_ID` | Dev login only | `"0"` | Simulated Discord user snowflake for testing linked/unlinked writers locally. |
| `VITE_ENABLE_DEV_LOGIN` | Optional (UI dev) | `""` | Frontend Vite flag (`'true'`) enabling the local Dev Login button only when `import.meta.env.DEV` is true; stripped from `ui/dist/`. |

### 1.3 Storage & SQLite `/tmp` Cache
| Variable | Required | Default | Purpose |
|---|---|---|---|
| `SOCRATES_DATA_DIR` | Cloud Run | Repo root | Overrides base data root (e.g., `/mnt/socrates-data` on Cloud Run GCS FUSE). Also enables the `/tmp` SQLite RAM cache when `DATABASE_URL` is unset. |
| `DATABASE_URL` | Optional | Unset (SQLite) | Central SQLAlchemy database URL (e.g., PostgreSQL) replacing per-backup SQLite files and disabling `/tmp` cache. |
| `SOCRATES_SQLITE_TMP_CACHE` | Optional | Auto (`1` if `SOCRATES_DATA_DIR`) | Explicit override (`1`/`true`/`yes`/`on` or `0`/`false`/`no`/`off`) toggling `/tmp` RAM SQLite caching. |
| `SOCRATES_SQLITE_TMP_DIR` | Optional | `<tempdir>/socrates_sqlite` | Overrides directory used for local `/tmp` SQLite caches. |
| `SOCRATES_SQLITE_SYNC_INTERVAL` | Optional | `5.0` | Minimum debounce interval (seconds) between non-forced `/tmp` → `SOCRATES_DATA_DIR` `sqlite3.Connection.backup()` flushes. |
| `SOCRATES_SQLITE_SYNC_TIMER` | Optional | `"1"` | Controls the background daemon flush timer complementing request-middleware syncs. |

### 1.4 Audit Logs & Test Isolation
| Variable | Required | Default | Purpose |
|---|---|---|---|
| `SOCRATES_GLOBAL_AUDIT_DB_PATH` | Optional | `<DATA_ROOT>/out/global_audit.sqlite` | Overrides global audit database path (used by test runner & isolation). |
| `SOCRATES_TEST_SUITE` | Test runner | Unset | Set to `"1"` during automated tests to skip `.env` loading and redirect global audit writes to a temp DB. |
| `SOCRATES_PRODUCTION_TESTS_ONLY` | Optional | `"false"` | Forces `POST /api/admin/tests/run` to run only production-safe tests (`1`/`true`/`yes`). |

---

## 2. Discord Bot & OAuth2 Prerequisites

1. **Bot Token Only:** User tokens are rejected fail-fast; use a Discord Bot token under `DISCORD_TOKEN`.
2. **Gateway Intents:**
   - **`MESSAGE_CONTENT` (Required):** Must be enabled in the Discord Developer Portal (`ApplicationFlags.GATEWAY_MESSAGE_CONTENT` or `GATEWAY_MESSAGE_CONTENT_LIMITED`); otherwise sync aborts fail-fast because message bodies arrive empty.
   - **`GUILD_MEMBERS` (Optional):** Enables full guild member discovery (`is_current_member=True` in `seen_discord_users`). If missing (`HTTP 403`), sync falls back cleanly to authors observed in channel histories.
3. **OAuth2 Redirect URIs:** Register your local (`http://localhost:5173/auth/callback`) and production (`https://<host>/auth/callback`) callbacks in the Discord Developer Portal and allowlist them via `DISCORD_REDIRECT_URI` / `SOCRATES_ALLOWED_REDIRECT_URIS`.

---

## 3. Local Development Setup

- **Prerequisites:** Python **3.12+** (with `.venv` + `pip install -r requirements.txt`), Node.js **18+**, and a local `.env` copied from [`.env.example`](../.env.example).
- **Install Frontend Dependencies:** Run [`install_socrates.bat`](../install_socrates.bat) (or `cd ui && npm install`).
- **Run App Servers:** Run [`start_socrates.bat`](../start_socrates.bat), or start separately:
  ```cmd
  :: Terminal 1 (Backend on :8000 — avoid --reload on Windows due to subprocess/lock state)
  .venv\Scripts\uvicorn.exe src.server:app

  :: Terminal 2 (Frontend on :5173, proxies /api -> localhost:8000)
  cd ui && npm run dev
  ```
- **Run CLI Pipeline Manually:** `.venv\Scripts\python.exe src/backup_server.py` (supports `--rescan-discord`, `--archive`, `--resume`, `--human-friendly-paths`, `--no-discover-all-threads`) or `.venv\Scripts\python.exe src/index_scenes.py` (`--rescan-json`).

---

## 4. Production Topology (GCP Cloud Run & Firebase Hosting)

| Layer | Service | Configuration Notes |
|---|---|---|
| **Backend Container** | Google Cloud Run (`socrates-backend`, region `europe-southwest1`) | Built from [`Dockerfile`](../Dockerfile) (`python:3.12-slim-bookworm`, unprivileged user `socrates` UID `10001`, `SOCRATES_ENV=production`, port `8080`). Deployed with **`--max-instances=1`** so single-container `/tmp` SQLite WAL caches do not collide across instances. Excludes `ui/`, `docs/`, `Backups/`, `.env*`, and `*.sqlite*` via [`.dockerignore`](../.dockerignore), while retaining `tests/` for in-container `instance_admin` test execution. |
| **Persistent Storage** | Google Cloud Storage + GCS FUSE (`/mnt/socrates-data`) | Mounted via `SOCRATES_DATA_DIR=/mnt/socrates-data`. SQLite operations execute in `/tmp` RAM and flush atomically back to GCS via `sqlite3.Connection.backup()` (see [`database.md`](database.md)). |
| **Frontend & Proxy** | Firebase Hosting ([`ui/firebase.json`](../ui/firebase.json)) | Serves `ui/dist/`, enforces CSP/HSTS/`DENY`/`nosniff`/`Referrer-Policy`/`Permissions-Policy`, and rewrites `/api/**` to Cloud Run `socrates-backend`. Only the `__session` cookie passes through Firebase's CDN proxy. |
| **Secrets** | Google Secret Manager | Injects `DISCORD_TOKEN`, `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, and `JWT_SECRET` into Cloud Run at runtime. |

---

## 5. Private-to-Public Mirror Workflow (`socrates` → `socrates-code`)

- **Private Repository (`socrates`):** Active development repo holding sample backups (`Backups/`, `Elysium/`), `.env`, historical audits (`docs/audits/`), and archived working notes (`docs/old_working_files/`).
- **Public Mirror (`socrates-code`):** Pushing to `main` triggers [`.github/workflows/publish_public.yaml`](../.github/workflows/publish_public.yaml), which runs `rsync -av --delete` excluding patterns listed in [`.github/workflows/public-ignore.txt`](../.github/workflows/public-ignore.txt) (`docs/audits/`, `docs/old_working_files/`, `Backups/`, `Elysium/`, `*.sqlite`, `.env*`, `out/`, `logs/`, `.github/`, `.git*`, `res/backups_index.json`). `socrates-code` workflows (`deploy-backend.yml` / `deploy-frontend.yml`) then build and deploy to Cloud Run and Firebase Hosting.
- **Edit Boundary:** Never edit source files directly in `socrates-code`; all code and doc edits land in `socrates` first (with only `socrates-code/.github/workflows/` editable directly when workflow changes require it).
