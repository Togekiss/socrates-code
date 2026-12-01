# Security Architecture & Access Control

This document describes the active security controls, authentication lifecycle, 5-tier RBAC model, audit logging, input/execution hardening, and deployment boundaries implemented in Socrates.

---

## 1. Environment & Startup Security Invariants

Socrates distinguishes local development from deployed production using `SOCRATES_ENV` (default `"development"`) and Google Cloud Run's `K_SERVICE` environment variable (`is_production_env()` in [`src/server.py`](../src/server.py)):

- **Production Detection:** `is_production_env()` evaluates `True` whenever `K_SERVICE` is non-empty or `SOCRATES_ENV == "production"`.
- **Fail-Closed `JWT_SECRET` (`resolve_jwt_secret()`, `validate_startup_security()`):**
  - In production, module startup aborts with `RuntimeError` if `JWT_SECRET` is missing, shorter than 32 characters, or matches `KNOWN_WEAK_JWT_SECRETS` (`"dev_secret"`, `"dev-secret-change-me"`, `"your_random_secure_jwt_secret_here"`).
  - In non-production (`development` / `test`), if `JWT_SECRET` is unset or a placeholder, `_get_ephemeral_dev_jwt_secret()` generates a per-process `secrets.token_urlsafe(32)` key and logs a warning.
- **OpenAPI / Swagger Suppression:** When `IS_PRODUCTION` is `True`, FastAPI initializes with `docs_url=None`, `redoc_url=None`, and `openapi_url=None`.

---

## 2. Authentication & Session Lifecycle

### 2.1 Discord OAuth2 PKCE + `state` Flow
1. **Login Initiation (`GET /api/auth/login-url`):**
   - Validates `redirect_uri` via `_validate_redirect_uri()` against `get_allowed_redirect_uris()` (`SOCRATES_ALLOWED_REDIRECT_URIS`, falling back to `DISCORD_REDIRECT_URI`).
   - Generates `state = secrets.token_urlsafe(24)`, `code_verifier = secrets.token_urlsafe(48)`, and an `S256` `code_challenge`.
   - Signs a 10-minute `oauth_preauth` JWT (`typ="oauth_preauth"`, `iss="socrates"`, `state`, `code_verifier`, `exp`) and stores it in the `HttpOnly`, `SameSite=Lax` `__session` cookie.
   - *Design Note:* Firebase Hosting strips every cookie except `__session` when proxying `/api/**` to Cloud Run, so both pre-auth state and the authenticated session token use `__session` (with a `session_token` cookie fallback for direct local access).
2. **Callback Exchange (`POST /api/auth/discord`):**
   - Validates `redirect_uri` and reads the `oauth_preauth` JWT from `__session` (or `session_token`).
   - Verifies `hmac.compare_digest(callback.state, preauth["state"])`, exchanges `code` + `code_verifier` at `https://discord.com/api/v10/oauth2/token`, and fetches `/users/@me` and `/users/@me/guilds` (capturing `owner` and the `permissions` bitmask).
   - Intersects user guilds with live bot guilds (`fetch_live_bot_guilds_async()`). Non-`instance_admin` users with zero guild overlap are rejected with `403`.

### 2.2 Session JWT & Revocation
- **Claims & Cookies:** Authenticated sessions issue an HS256 JWT (12-hour TTL) containing `sub`, `username`, `avatar`, `auth_method` (`"discord"` or `"dev"`), `authorized_guilds`, `jti` (`secrets.token_hex(16)`), `iat`, `iss="socrates"`, `typ="session"`, `csrf` (`secrets.token_urlsafe(24)`), and `exp` (plus `dev_role` for local dev sessions). Both `__session` and `session_token` are set with `httponly=True`, `samesite="lax"`, `secure=(x-forwarded-proto=="https" or is_production_env())`, `max_age=43200`, `path="/"`.
- **Validation (`_decode_session_jwt()`):** Rejects tokens missing `sub`, tokens with `typ != "session"` or `iss != "socrates"`, tokens with `auth_method == "cli"` or spoofed internal flags (`_direct_call`, `_verified_http`), and revoked `jti` values.
- **Logout (`POST /api/auth/logout`):** Extracts `jti` (with `verify_exp=False`), records it in the in-memory `_REVOKED_JTIS` set (pruned by `exp`), clears `__session` and `session_token`, and records an `auth.logout` audit event.

### 2.3 5-Layer Local `dev-login` Quarantine
Local developer impersonation (`POST /api/auth/dev-login`) is isolated behind five independent checks:
1. **Conditional Route Mounting:** `register_dev_login_route(app)` only registers `/api/auth/dev-login` (`include_in_schema=False`) when `is_dev_login_enabled()` is `True`.
2. **Strict Positive Env Opt-In:** `is_dev_login_enabled()` requires `not is_production_env()`, `SOCRATES_ENV == "development"`, `SOCRATES_ENABLE_DEV_LOGIN == "true"`, and `SOCRATES_DEV_ROLE` in `VALID_DEV_ROLES` (`{"instance_admin", "server_admin", "curator", "participant", "viewer"}`). `SOCRATES_DEV_ID` controls the simulated Discord snowflake (default `"0"`).
3. **Proxy Header Rejection:** `dev_login()` returns `403` if `X-Forwarded-For` or `Forwarded` headers are present.
4. **Loopback Client Restriction:** `dev_login()` returns `403` unless `request.client.host` is in `{"127.0.0.1", "::1", "localhost", "testclient"}`.
5. **Frontend Production Stripping:** [`ui/src/api.ts`](../ui/src/api.ts) and [`ui/src/App.tsx`](../ui/src/App.tsx) gate `devLogin` behind `import.meta.env.DEV && import.meta.env.VITE_ENABLE_DEV_LOGIN === 'true'`, eliminating the endpoint string from `vite build` output (verified by `test_production_dist_has_no_dev_login_endpoint` in [`tests/test_security_phase5.py`](../tests/test_security_phase5.py)).

---

## 3. 5-Tier RBAC & Tenant Isolation

Authorization is implemented across [`src/rbac.py`](../src/rbac.py), [`src/server.py`](../src/server.py), and [`ui/src/utils/rbac.ts`](../ui/src/utils/rbac.ts).

### 3.1 Role Hierarchy (`ROLE_LEVELS`)
| Role | Level | Scope | How Determined |
|---|---|---|---|
| **`instance_admin`** | 5 | Global (all backups & system admin) | Discord `sub` listed in `SOCRATES_INSTANCE_ADMINS` (or local dev session with `SOCRATES_DEV_ROLE=instance_admin`). |
| **`server_admin`** | 4 | Per-backup / per-guild | Discord guild `owner`, Discord permissions `0x8` (`ADMINISTRATOR`) or `0x20` (`MANAGE_GUILD`), or Discord guild role matching `rbac.adminRoleIds`. |
| **`curator`** | 3 | Per-backup / per-guild | Discord guild member role matching `rbac.curatorRoleIds`. |
| **`participant`** | 2 | Per-backup / per-guild | Discord guild member role matching `rbac.participantRoleIds`. |
| **`viewer`** | 1 | Per-backup / per-guild | Authenticated guild member without higher roles, or any non-admin user listed in `rbac.restrictedUserIds`. |

### 3.2 Guild & Per-Backup Resolution
- **Live Guild & Bot Membership:** Non-`instance_admin` callers must belong to the backup's `server_id` (`authorized_guilds`) **and** the bot must currently be in that guild (`live_bot_guilds`, otherwise `403`). `instance_admin` retains access to archived/disconnected backups (`bot_in_guild: false`), and the UI displays an Archived Backup notice banner.
- **Per-Backup `rbac` Config (`backup_rbac_entries` SQL table):** Managed by `server_admin+` via `GET/PUT /api/backups/{backup_id}/rbac` and the `System > Users` tab ([`ui/src/components/UsersTab.tsx`](../ui/src/components/UsersTab.tsx)):
  - `adminRoleIds`, `curatorRoleIds`, `participantRoleIds`: Discord role IDs (`^\d{15,22}$`).
  - `restrictedUserIds`: Discord user IDs clamped to `viewer` (overrides `curator`/`participant` roles, but not `server_admin` or `instance_admin`).
  - `blockedUserIds`: Discord user IDs denied access (`403`) to the backup.
- **Discord Bot API Caching & `429` Backoff:** Bot guild and member role lookups (`src/server.py`, `src/rbac.py`) use per-key `threading.Lock` / async single-flight locks, TTL caches (`600s` for bot guilds, `300s` for guild/member roles), `Retry-After` clamping (`1.0–120.0s`, default `15.0s`), and `5.0s` error backoff with stale-while-error cache fallback.

### 3.3 Participant Self-Service & Privacy Controls
- **Participant (`role_level == 2`):**
  - `PUT /api/backups/{id}/writers/{writer_id}`: Enforces `assert_participant_writer_update()` (`writer.discord_user_id == caller_id`, cannot modify `discord_user_id`).
  - `PUT /api/backups/{id}/characters/{char_id}`: Enforces `assert_participant_character_update()` (character must belong to caller's linked writer; `writer` reassignment rejected/forced `None`).
  - `POST /api/backups/{id}/characters/nest` and `POST /api/backups/{id}/characters/{char_id}/unnest`: Enforce `assert_participant_characters_ownership()` across all affected character IDs.
- **Privacy Masking (`role_level < 3`):**
  - `_mask_writer_privacy()` in [`src/server.py`](../src/server.py) sets `is_self` and masks `discord_user_id` to `None` for all writers other than the caller's own linked writer.
  - `GET /api/backups/{id}/curation/summary` returns zeroed counts below `curator`.
  - `GET /api/backups/{id}/writers/link-suggestions`, `POST /writers/link-suggestions/accept-all`, `POST /writers/create-from-discord-users`, `GET /seen-discord-users`, `GET /flagged-messages/{msg_id}/full-content`, and all `/scene-issues*`, `/flagged-messages*`, `/message-overrides*` routes (including single unresolved manual `DELETE`s) require `curator` (`3+`); bulk `/maintenance/*` actions and `POST /archive` require `server_admin` (`4+`).
- **Frontend Gating & URL Safety ([`ui/src/utils/rbac.ts`](../ui/src/utils/rbac.ts)):**
  - `App.tsx` and `Sidebar.tsx` hide or block unauthorized navigation (`AccessDeniedState`) using `hasMinRole()`, `getEffectiveRole()`, and `getEffectiveRoleLevel()`.
  - `safeDiscordUrl()` restricts external message links to `https:` on `discord.com`, `ptb.discord.com`, `canary.discord.com`, and `discordapp.com`.
  - `safeDiscordAvatarUrl()` validates user IDs (`^\d+$`) and avatar hashes (`^(a_)?[a-fA-F0-9]{1,64}$`) on `cdn.discordapp.com`.

---

## 4. Dedicated Audit Logging

Audit records are stored outside `backup.sqlite` in dedicated SQLite databases managed by [`src/db/audit_models.py`](../src/db/audit_models.py), [`src/db/audit_service.py`](../src/db/audit_service.py), and [`src/db/session.py`](../src/db/session.py):

- **Stores:**
  - **Per-backup:** `<backup_dir>/audit.sqlite` (queried by `server_admin+` via `GET /api/backups/{backup_id}/audit-logs` in `System > Users`).
  - **Global & Auth:** `<DATA_ROOT>/out/global_audit.sqlite` (queried by `instance_admin` via `GET /api/admin/audit-logs` in `System > Admin & Logs`).
- **Schema (`AuditLog` / `audit_logs`):** `id`, `created_at` (UTC `DateTime(timezone=True)`, serialized via `format_utc_iso()` with trailing `"Z"`), `actor_user_id`, `actor_username`, `actor_role`, `auth_method`, `backup_id`, `action`, `target_type`, `target_id`, `before_json`, `after_json`, `metadata_json`, `request_ip` (keyed HMAC-SHA256 pseudonym `ip:<16-hex>` via `hash_ip_address()` so raw client IPs are not persisted), `user_agent` (capped at 512 chars), and `status` (`"success"`, `"denied"`, `"error"`).
- **Best-Effort & Size Caps:** `record_audit_event()` swallows internal exceptions (logging a warning) so audit failures never mask API responses or security denials. `serialize_capped_json()` caps `before_json`, `after_json`, and `metadata_json` at `MAX_AUDIT_JSON_BYTES = 16384` (16 KB) and truncates list samples above `MAX_AUDIT_LIST_SAMPLE = 50` with `_truncated` markers.
- **Retention Pruning (`prune_audit_logs()`):** Runs at most once per hour per DB key (`PRUNE_INTERVAL_SECONDS = 3600.0`, unless `force_prune=True`), deleting `"denied"` entries older than **90 days**, all entries older than **365 days**, and oldest rows exceeding `DEFAULT_MAX_AUDIT_ROWS = 100_000`.
- **Test Isolation:** `resolve_global_audit_db_path()` routes `unittest` / `SOCRATES_TEST_SUITE=1` audit writes to an ephemeral temp DB (`_get_unittest_global_audit_db_path()` or `SOCRATES_GLOBAL_AUDIT_DB_PATH`) so automated tests never pollute `<DATA_ROOT>/out/global_audit.sqlite`.

---

## 5. Request, Input, Execution & Infrastructure Hardening

### 5.1 CSRF, CORS & HTTP Security Headers
- **CSRF Middleware (`sqlite_tmp_sync_middleware` in [`src/server.py`](../src/server.py)):** On every `POST`, `PUT`, `PATCH`, or `DELETE` request to `/api/*`:
  1. Non-empty `Origin` headers must pass `is_origin_allowed()`.
  2. `X-Requested-With: Socrates-UI` is required on all mutating `/api/*` requests.
  3. For all mutating `/api/*` routes except `/api/auth/discord` and `/api/auth/dev-login`, if a session cookie is present, `X-CSRF-Token` must match the JWT `csrf` claim via `hmac.compare_digest()`.
- **CORS (`build_cors_config()`):** Production restricts `allow_origins` to `PROD_CORS_ORIGINS` (`https://socrates-backend-509220.web.app`, `.firebaseapp.com`) plus validated `https://` entries from `CORS_ORIGINS` (ignoring `*` and non-HTTPS), with `allow_origin_regex=None`.
- **API Headers (`_API_SECURITY_HEADERS`):** Every `/api/*` response (including early `401`/`403`/`500` responses) receives `Cache-Control: no-store, private`, `Pragma: no-cache`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, and `Referrer-Policy: strict-origin-when-cross-origin`.

### 5.2 Input, Path, Subprocess & Query Bounds
- **Path & Identifier Safety ([`src/utils/path_safety.py`](../src/utils/path_safety.py)):** `validate_backup_id()` (`^[A-Za-z0-9_-]{1,64}$`), `validate_snowflake()` (`^\d{15,22}$`), `validate_channel_ids()` (`^\d{1,20}$`, max 100 IDs), `sanitize_backup_slug()`, `safe_join_within()`, `ensure_safe_backup_path()` (containment under `<data_root>/Backups`), `escape_like()` (`\`-escaped `%`/`_` for SQL `LIKE`), and `validate_search_query_safety()` (`MAX_SEARCH_QUERY_LEN = 500`).
- **Strict Config Schemas ([`src/models/config_schemas.py`](../src/models/config_schemas.py)):** `GlobalConfigSchema`, `BackupConfigSchema`, `AdminConfigSchema`, `UserConfigSchema`, `StepConfigSchema`, and `RbacConfigSchema` all enforce `ConfigDict(extra="forbid")` and reject `_FORBIDDEN_NESTED_KEYS` (`script`, `args`, `command`, `shell`, `executable`, `discord_token`, `client_id`, `client_secret`, `redirect_uri`, `jwt_secret`).
- **Subprocess Execution & Env Scrubbing:** `run_script_in_background()` uses `subprocess.Popen([...])` (`shell=False`), restricts `script_name` to `ALLOWED_STEPS` (`backup_server.py`, `index_scenes.py`) and allowed flags, resolves scripts via `safe_join_within()`, and strips `JWT_SECRET`, `DISCORD_CLIENT_SECRET`, and (for offline `index_scenes.py` runs) `DISCORD_TOKEN` via `scrub_sensitive_env()`. `POST /api/admin/tests/run` scrubs `DISCORD_TOKEN`, `DISCORD_CLIENT_SECRET`, `JWT_SECRET`, and `K_SERVICE`.
- **Pagination & SSE Bounds:** `per_page` is capped at `200`, log `lines` at `2000`, `search` at `500` chars, and `/logs/stream` SSE connections at `SSE_MAX_DURATION_SECONDS = 300.0` and `SSE_MAX_CONCURRENT_STREAMS_PER_USER = 5` (`429` when exceeded).

### 5.3 Hosting, Container & Dependency Hygiene
- **Firebase Hosting ([`ui/firebase.json`](../ui/firebase.json)):** Emits strict `Content-Security-Policy` (`default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: https://cdn.discordapp.com; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'none'; form-action 'self'`), `Strict-Transport-Security`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, and `Permissions-Policy`.
- **Container ([`Dockerfile`](../Dockerfile), [`.dockerignore`](../.dockerignore)):** Runs as unprivileged user `socrates` (`UID/GID 10001`, `/usr/sbin/nologin`) with `SOCRATES_ENV=production`. `.dockerignore` excludes `.git`, `.github`, `.venv`, `ui/`, `docs/`, `*.md`, `Backups/`, `out/`, `logs/`, `*.sqlite*`, and `.env*` while retaining `tests/` for `instance_admin` in-container test execution.
- **Public Mirror ([`.github/workflows/public-ignore.txt`](../.github/workflows/public-ignore.txt)):** Excludes `docs/audits/`, `docs/old_working_files/`, `*.sqlite`, `.env*`, `out/`, `logs/`, `Backups/`, `Elysium/`, and `.github/` (see [`deployment_and_ops.md`](deployment_and_ops.md)).
- **Dependency Floors ([`requirements.txt`](../requirements.txt), [`ui/package.json`](../ui/package.json)):** Python dependencies pin CVE floors (`PyJWT>=2.14.0`, `starlette>=1.6.0`, `h11>=0.16.0`, etc.), and `ui/package.json` / `ui/package-lock.json` exclude unused packages and resolve all known `npm audit` advisories.

---

## 6. Known Pitfalls & Quirks

- **Firebase Hosting `__session`-Only Cookie Forwarding:** Firebase Hosting's CDN strips every cookie **except `__session`** before proxying `/api/**` to Cloud Run. Both the short-lived `oauth_preauth` JWT and the 12h session JWT (carrying the `csrf` claim) are stored in `__session` (with `session_token` fallback for direct local access), and `ui/src/api.ts` sends `csrf` in `X-CSRF-Token`.
- **Minting Mock Test JWTs:** Tests simulating authenticated callers must retrieve the active runtime secret via `get_auth_config()["jwt_secret"]` rather than hardcoding an arbitrary string, since local dev/test mode generates an ephemeral per-process secret when `JWT_SECRET` is unset or weak.
