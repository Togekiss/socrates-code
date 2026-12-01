# Backend Architecture, Layer Boundaries & API Design

This document describes the Python backend under `src/` and `res/`: module responsibilities, strict layer boundaries, FastAPI REST API conventions, logging/error standards, and backend runtime pitfalls.

---

## 1. Layered Architecture & Boundaries

```mermaid
flowchart TD
    API["API Layer (src/server.py)<br/>Zero SQLAlchemy"] --> DB["DB Service Layer (src/db/)<br/>All ORM Queries & Sessions"]
    API --> Models["Domain Models & Schemas (src/models/)"]
    CLI["CLI Orchestrators & Engines (src/*.py)<br/>Zero SQLAlchemy"] --> Models
    Models --> DB
    DB --> Store[("backup.sqlite + skeletons.sqlite + audit.sqlite")]
```

- **Zero Direct SQL in `src/server.py`:** Route handlers never import SQLAlchemy (`session.query`, `select`, `func`) or open DB sessions directly; they delegate to [`src/db/`](../src/db) services and [`src/models/`](../src/models) domain objects.
- **Zero Direct SQL in CLI Pipeline (`src/*.py`):** Pipeline scripts interact strictly through domain models (`ServerBackup`, `CharacterList`, `SceneManager`, `BackupContext`) and `src/db/` services.
- **Encapsulated Queries & Serialization Split:** SQLAlchemy queries stay inside `src/db/` (plus narrow Participant ownership checks in [`src/rbac.py`](../src/rbac.py)). In-memory runtime dict construction lives in [`src/db/serializers.py`](../src/db/serializers.py), whereas optional disk snapshots gated on `debug_files` live in [`src/db/snapshots.py`](../src/db/snapshots.py).
- **Config Schema Strictness (`src/models/config_schemas.py`):** `GlobalConfigSchema`, `BackupConfigSchema`, `AdminConfigSchema`, `UserConfigSchema`, `StepConfigSchema`, `RbacConfigSchema`, and `ImportOptionsSchema` enforce `ConfigDict(extra="forbid")`, reject forbidden nested keys (`script`, `args`, `shell`, secrets, etc.), validate `chatroomCategories`/`eventCategories` mutual exclusion, and require `import_characters=True` when `import_curation=True`.

---

## 2. Module Map by Role

### 2.1 Core Pipeline & Runtime Scripts (`src/*.py`)
- [`discord_extractor.py`](../src/discord_extractor.py): Native async Discord REST API v10 client (`DiscordExtractor`, `AsyncTokenBucket`), rate-limit/retry telemetry, topology discovery, atomic `"full"` mode JSON archival, and 300s role-cached single-message hydration.
- [`backup_server.py`](../src/backup_server.py): Master resumable sync orchestrator (`.sync.lock`, `active_sync_mode`, topology + per-channel commits, incremental tail segmentation, `--archive`, post-sync curation import finalization, interruptible cancel/pause).
- [`assign_ids.py`](../src/assign_ids.py): In-memory Tupperbox character detection/registration and `seen_discord_users` collection.
- [`fix_bad_messages.py`](../src/fix_bad_messages.py): In-memory skeleton/override overlay (`prepare_channel_skeletons`) and flagged message collection (`collect_channel_flagged_messages`).
- [`index_scenes.py`](../src/index_scenes.py): Two-phase RP scene detector and offline re-indexing CLI entrypoint (`--rescan-json` rebuilds skeletons before running sessions/events).
- [`index_sessions.py`](../src/index_sessions.py): Composite activity-trend chatroom session segmentation engine.
- [`index_events.py`](../src/index_events.py): Three-stage multi-channel event clustering and character movement smoothing engine.
- [`find_character_scenes.py`](../src/find_character_scenes.py): Participant apparition timeline extraction and re-exported tag regex helpers from `db.skeleton_models`.
- [`find_writer_links.py`](../src/find_writer_links.py): Heuristic writer-to-Discord-user link confidence matcher.
- [`rbac.py`](../src/rbac.py): Five-tier Discord role resolution, Participant ownership assertions, and cached Bot API role/member lookups.
- [`server.py`](../src/server.py): FastAPI web server, middleware stack, subprocess runner, and REST API endpoints.
- [`src/deprecated/`](../src/deprecated/_README.md): Retired `.NET` DCE scripts, legacy JSON-merge utilities, and old JSON-to-SQLite `migrate.py`; kept only for historical reference.

### 2.2 Database Service Layer (`src/db/`)
- **Session & Storage Mechanics:** `session.py` (WAL PRAGMAs, engine/schema-check caching, `/tmp` RAM SQLite cache & debounced GCS sync, dirty-write WAL checkpointing, audit DB resolvers), `models.py` (17 Schema v8 ORM models), `skeleton_models.py` (standalone `SkeletonBase`, `MessageSkeletonModel`, 14-bit `SkeletonFlags`), `upgrade.py` (non-destructive v1–v7 → v8 rebuild + backfill + rollback).
- **Config, Status & Serialization:** `config_service.py` (SQL backup config, category Snowflake ID promotion, RBAC entries), `status_service.py` (backup lifecycle, lock-backed sync status, channel cursors), `serializers.py` (pure in-memory runtime API views), `snapshots.py` (optional `Info/*.json` debug exporters gated behind `debug_files`).
- **Domain CRUD, Sync Helpers & Testing:** `character_service.py` (characters, groups, nesting, `prune_unused_characters`), `curation_service.py` (writers, link suggestions, `seen_discord_users`, scene issues, flagged messages, manual splits/merges/deletes), `scene_service.py` (paginated SQL queries, skeleton upserts/overlays, role-change cleanup, excerpts/hydration guard), `event_service.py` (multi-channel event persistence, movement smoothing, split/merge), `offline_service.py` (`--archive` conversion & local JSON folder scan), `import_service.py` (selective same-server pre/post-sync import), `audit_models.py` & `audit_service.py` (per-backup/global audit logging & pruning), and `test_backup_service.py` (runtime test-backup reset, SQLite-cached seeding, and `/tmp` staging helpers kept free of `tests/` and `unittest` imports).

### 2.3 Domain Models, Utilities & Resources (`src/models/`, `src/utils/`, `res/`)
- **`src/models/`:** `config_schemas.py`, `server_backup.py`, `character.py` (`CharacterList`, `Character`), `scene_manager.py`, `backup_context.py` (scoped context bound to `res/constants.py`), plus `category.py`, `channel.py`, `thread.py`.
- **`src/utils/`:** `path_safety.py` (backup IDs, snowflakes, path containment, `LIKE` escaping, category prefix matching, ReDoS bounds, `scrub_sensitive_env`), `tricks.py` (atomic JSON writes, `get_backups_index()`, mtime caches, buffered logging `t.log`), `exceptions.py` (typed domain exceptions).
- **`res/`:** `constants.py` (PEP 562 dynamic path/context resolution), `config.json` (read-only global defaults template), `emoji_index.json` (Unicode ↔ Discord shortcode map for `DiscordExtractor`).

---

## 3. REST API Architecture (`src/server.py`)

### 3.1 Middleware, Lifecycle & Global Error Handlers
- **Middleware Stack:** Configures `CORSMiddleware`, `GZipMiddleware(minimum_size=1000)`, and `sqlite_tmp_sync_middleware` (origin/CSRF enforcement, `/api/*` `no-store` & security headers, and debounced `/tmp` SQLite-to-GCS flush in `finally`).
- **Lifecycle & DB Errors:** FastAPI `lifespan` calls `close_all_engines()` on shutdown. Global `@app.exception_handler` callbacks map `DatabaseConnectionError` → `404 database_not_found`, `DatabaseSchemaMismatchError` → `400 schema_mismatch`, and unexpected `SQLAlchemyError` → `500 database_error`. OpenAPI docs are disabled in production.

### 3.2 Endpoint Domains (All Under `/api/*`)
- **Health & Auth:** `/api/health`, Discord OAuth2 PKCE + `__session` flow (`/api/auth/login-url`, `/discord`, `/logout`, `/me`), and 5-layer-quarantined local `/api/auth/dev-login`. See [`security.md`](security.md).
- **Config, Backups & Selective Import:** Live guild category discovery (`/api/servers/{id}/categories`), global & per-backup config (`PUT /config` rejects `storageMode` edits with `400`, blocks `syncing`/`paused` edits with `409`, enforces mutual exclusion, resets `"failed"` → `"idle"`), backup catalog & creation with optional `import_options`.
- **Execution & Maintenance:** `/sync`, `/reindex`, `/archive` (one-way `server_admin+`), `/cancel` (`POST`), plus `server_admin+` maintenance (`/maintenance/prune-unused-characters`, `/maintenance/clear-unresolved-manual-issues`, `/maintenance/clear-unresolved-manual-flagged`). Offline backups block Discord-facing endpoints (`/sync`, `/full-content`) with `400`. Write routes call `check_not_syncing()` (returning `409` for both `"syncing"` and `"paused"`).
- **Content, Curation & Hydration:** Characters & groups (`/characters/*`, `/groups/*`), paginated scenes & sessions (`/scenes*`, `/sessions`), multi-channel events (`/events*`), writers & `seen_discord_users` & suggestions, scene issues & flagged messages (including single unresolved manual `DELETE`s and `/flagged-messages/{id}/full-content` hydration), and single-query `/curation/summary`.
- **RBAC, Audit, Logs & Admin:** Per-backup Discord roles & RBAC (`/discord-roles`, `/rbac`), per-backup & global audit logs, tailed/raw/cleared logs (`/logs`, `/logs/raw`) via `t.flush_logs()` / `t.close_log_handlers()`, schema upgrades (`/upgrade`, `/admin/upgrade-all`), and isolated `Elysium-sql-tests` reset/seed/test-run endpoints (`/api/admin/test-backup/reset`, `/api/admin/test-backup/seed`, `/api/admin/tests/run`, `/api/admin/tests/status`).

---

## 4. Logging & Error Handling Conventions

- **No `print()` Calls in Python:** Use `from utils.tricks import t` and call `t.log("level", "...")` (or `t.global_log(...)` for server-wide logs).
  - Levels: `"base"` (always printed + logged), `"info"` (`c.INFO`), `"debug"` (`c.DEBUG`), `"console"` (`c.CONSOLE`), `"error"` (always printed + immediate `MemoryHandler` flush), `"consolelog"` / custom tags (file-only when `c.LOG` is enabled).
  - File loggers use `MemoryHandler` (capacity 64, flush on `ERROR`) backed by `FileHandler(..., delay=True)`. Call `t.flush_logs()` before reading logs and `t.close_log_handlers()` before truncating log files.
- **Exception Discipline:**
  - Utility and service helpers catch built-in exceptions and raise typed custom errors from [`src/utils/exceptions.py`](../src/utils/exceptions.py) with contextual messages (`raise ... from e`).
  - Wrap top-level CLI entry points in high-level `try...except` blocks; log errors **only where caught**, never at the throw site, and exit non-zero (`sys.exit(1)`) on fatal errors so background task monitors detect failures accurately.

---

## 5. Known Pitfalls & Quirks

- **FastAPI `Query(...)` Sentinels in Direct Python Calls:** Calling `@app.*` handler functions directly in unit tests passes FastAPI `Query(...)` default objects when optional parameters are omitted. Normalize optional query parameters at the top of route handlers (`if not isinstance(page, int): page = 1`).
- **Broad `except Exception` Swallowing DB Errors:** Route handlers using `try...except Exception` must explicitly re-raise `(HTTPException, exc.DatabaseConnectionError, exc.DatabaseSchemaMismatchError)` first so FastAPI returns `404`/`400` rather than masking missing or outdated schemas as `500`. Always pass keyword arguments to `require_db(backup_path=..., backup_id=...)` (`backup_path` is the first positional argument).
- **Subprocess `PYTHONPATH` & `cwd`:** Background steps spawned via `run_script_in_background()` (`shell=False`, `ALLOWED_STEPS`, `scrub_sensitive_env()`) run in fresh interpreters and require `cwd=project_root` plus both `project_root` and `src/` on `PYTHONPATH` alongside fallback `try/except ModuleNotFoundError` imports.
- **Log Polling vs. `GZipMiddleware`:** FastAPI's `GZipMiddleware` buffers streaming responses, preventing real-time SSE flushing. `RunTab` intentionally tails `GET /api/backups/{id}/logs?lines=50` on the global `3.0s` poll tick.
- **Discord Bot API `429` Stampede:** Concurrent frontend mounts can trigger `429` bursts against `/guilds/{id}/roles` or `/members/{id}`. `server.py` and `rbac.py` guard Discord Bot HTTP calls with per-key locks, `600s`/`300s` TTL caches, bounded `Retry-After` backoff (`1.0–120.0s`), and stale-while-error fallback.
