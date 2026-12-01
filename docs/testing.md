# Testing, Verification & Validation Guide

This document explains how to test and validate changes across the Socrates database, CLI pipeline, REST API, and React frontend.

---

## 1. Test Suite Architecture

Socrates features a comprehensive automated test suite located in [`tests/`](../tests), designed to run locally in the terminal sandbox without external database servers or active network access:

```mermaid
flowchart TD
    subgraph Suites ["Automated Test Suites (tests/)"]
        M["test_db_models.py<br/>(Schema v8, Skeletons, WAL & /tmp Sync Tests)"]
        API["test_api_endpoints.py<br/>(REST Routes, Archive, Offline & Maintenance)"]
        CUR["test_curation_endpoints.py<br/>(Curation, Seen Users & Manual Deletes)"]
        IMP["test_import_curation.py<br/>(Selective Pre/Post-Sync Server Import)"]
        PIP["test_pipeline_integration.py<br/>(Offline MockTransport Sync, Refresh & Archive)"]
        SCN["test_scene_curation.py<br/>(Boundary, Session, Event & Skeleton Parity)"]
        UPG["test_upgrade_and_schema_endpoints.py<br/>(Schema Tracking & v1-v7->v8 Upgrade API)"]
        SEC1["test_security_phase1.py<br/>(Auth, PKCE, Dev-Login & BOLA)"]
        SEC2["test_security_phase2.py<br/>(5-Tier RBAC & Bot 429 Backoff)"]
        SEC3["test_security_phase3.py<br/>(Audit Logs, Caps & Pruning)"]
        SEC4["test_security_phase4.py<br/>(Path Safety, Schemas & Scrubbing)"]
        SEC5["test_security_phase5.py<br/>(Headers, Bundle & Dep Floors)"]
    end

    subgraph Harness ["Reversible Test Harness & Isolation"]
        Env["test_env.py<br/>(Locked-Fixture & /tmp Production Staging)"]
        Clean["Backups/Elysium-sql-tests-clean/<br/>(Pristine Seed Copy)"]
        Active["Backups/Elysium-sql-tests/<br/>(Target for Test Mutations)"]
        Reset["reset_test_backup.py<br/>(Disposes WAL Engines & Restores Seed)"]
        SeedTest["seed_test_backup.py<br/>(Schema v8 + Skeleton & Legacy Seeders)"]
    end

    Reset -->|Copies from| Clean
    Reset -->|Overwrites| Active
    SeedTest -->|Seeds backup & skeletons in| Active
    Env -->|Stages isolated /tmp root when prod or locked| Active
    API & CUR & IMP & PIP & SCN & UPG --> Active
```

### 1.1 Test Suite Breakdown

| Suite | File | Scope & Coverage |
|---|---|---|
| **ORM, Schema & WAL** | [`tests/test_db_models.py`](../tests/test_db_models.py) | Verifies Schema v8 table creation (`BackupCategoryConfigModel`, `BackupRbacEntryModel`, `active_sync_mode`, `indexed_kind`, `is_excluded_move`, `StorageMode.OFFLINE`, `ix_scenes_channel_start_msg`), `config_service` & SQLite auto-discovery (`get_backups_index()`), `BackupContext` & `rbac` SQL persistence, `SkeletonBase` / `MessageSkeletonModel` (`WITHOUT ROWID`), 14-bit `SkeletonFlags`, foreign key constraints, `CASCADE` vs `SET NULL`, unique constraints, `SeenDiscordUserModel`, `TestSqliteWalCheckpointing`, `TestSqliteTmpCacheAndSync` (`/tmp` cache & atomic sync for `backup.sqlite` & `skeletons.sqlite`), and `save_json_atomic`. |
| **API Endpoints & Errors** | [`tests/test_api_endpoints.py`](../tests/test_api_endpoints.py) | Tests `get_backup_info` (`storage_mode`, `active_sync_mode`, `has_pending_role_changes`, per-kind counts, `has_data_files`), `/sync`, `/reindex`, `/archive`, `/cancel`, `/maintenance/*` & `check_not_syncing()` paused lock, `PUT /config` mode immutability & mutual exclusion, offline mode guards, character formatting (`legacy` vs `normalized`), character/group mutations, scene/session/event pagination, `is_deleted` & `message_count`, `GET /flagged-messages/{id}/full-content` hydration & RBAC, isolated outdated schema inspection, and `TestErrorHandlingHTTP`. |
| **Curation API** | [`tests/test_curation_endpoints.py`](../tests/test_curation_endpoints.py) | Tests writer CRUD, link suggestions, `seen_discord_users`, batch `accept-all` suggestions & `create-from-discord-users`, unassigned characters, groups, scene issue resolution/reopening, unresolved manual single & bulk deletions (`DELETE /scene-issues/{id}`, `DELETE /flagged-messages/{id}`, `/maintenance/*`), flagged messages, overrides (`override_flags`), "★ By Me", event curation, adjacent merges, and Backupless curation workflows. |
| **Selective Import** | [`tests/test_import_curation.py`](../tests/test_import_curation.py) | Tests `import_service.py` same-server selective pre-sync/post-sync import (writers, characters/groups, RBAC, `.pending_curation_import.json`), `ImportOptionsSchema` (`import_curation` requires `import_characters`), incompatible-issue pre-pruning (`ChannelModel.indexed_kind`), and rollback on sync startup failure. |
| **Pipeline Integration** | [`tests/test_pipeline_integration.py`](../tests/test_pipeline_integration.py) | End-to-end offline `httpx.MockTransport` integration: Schema v8 & `skeletons.sqlite` seeding, fail-fast token checks, `DiscordExtractor` parity (flat `<id>.json` default, `--human-friendly-paths`, real-category `event-1..N` slots, `--discover-all-threads`, 300s role hydration cache), `GUILD_MEMBERS` `403` fallback, 24h lookback & `IS_DELETED` vs `is_excluded_move`, immediate cancel & mode-enforced `--resume`, archive-safe `Full History Refresh` (`overwrite=False`), `--archive` & offline local JSON scan, Rule 4 role transitions, rate-limit/retry telemetry, `assign_ids_in_memory`, `fix_bad_messages`, and event normalization. |
| **Scene & Event Curation** | [`tests/test_scene_curation.py`](../tests/test_scene_curation.py) | Validates two-phase boundary segmentation, chatroom composite activity trend model (including honoring resolved `"merged"` decisions), 1-message session merges, 3-stage event clustering, movement smoothing, and raw JSON vs `skeletons.sqlite` parity across scenes, sessions, events, and message counts. |
| **Upgrade & Schema** | [`tests/test_upgrade_and_schema_endpoints.py`](../tests/test_upgrade_and_schema_endpoints.py) | Tests schema version inspection, v1–v7 $\rightarrow$ v8 upgrade `--dry-run` & backfill (`indexed_kind`, legacy `events_category` real-category reparenting, `skeletons.sqlite`, `seen_discord_users`, `message_count`, `override_flags`), `.bak` safety backups, rollback, and admin upgrade-all endpoint. |
| **Security Phase 1** | [`tests/test_security_phase1.py`](../tests/test_security_phase1.py) | Tests startup `JWT_SECRET` fail-closed guards, OAuth2/PKCE pre-auth, 5-layer `dev-login` quarantine, BOLA/auth enforcement, maintenance/import/archive RBAC boundaries, and `/api/admin/tests/run` lock/scrubbing using a socket-free `TestClient` harness (`_WakeSelector` / `_TestEventLoop`). |
| **Security Phase 2** | [`tests/test_security_phase2.py`](../tests/test_security_phase2.py) | Tests 5-tier Discord-role RBAC resolution, `UsersTab` RBAC endpoints, Participant self-service constraints, Viewer privacy masking, and Discord Bot API single-flight + `429` backoff. |
| **Security Phase 3** | [`tests/test_security_phase3.py`](../tests/test_security_phase3.py) | Tests dedicated `audit.sqlite` / `global_audit.sqlite` recording (including `/full-content` hydration & maintenance cleanup auditing), UTC `Z` formatting, 16 KB JSON caps, retention pruning (`90d`/`365d`/`100k`), `/audit-logs` RBAC, and `unittest` global audit DB isolation. |
| **Security Phase 4** | [`tests/test_security_phase4.py`](../tests/test_security_phase4.py) | Tests `path_safety.py` containment/snowflakes/LIKE escaping/ReDoS bounds, `config_schemas.py` `extra="forbid"`, CSRF middleware, `ALLOWED_STEPS` / `shell=False` + secret scrubbing, and pagination/SSE bounds. |
| **Security Phase 5** | [`tests/test_security_phase5.py`](../tests/test_security_phase5.py) | Tests `/api/*` security & `no-store` headers, `ui/firebase.json` CSP/HSTS headers, `Dockerfile` (`.NET`-free slim image) / `.dockerignore` / `public-ignore.txt`, `requirements.txt` CVE floors, `ui/package.json` hygiene, and `dev-login` stripping in `ui/dist/`. |
| **Test Env Harness** | [`tests/test_env.py`](../tests/test_env.py) | Shared production `/tmp` staging (`stage_tmp_test_data_root()`), Windows locked-fixture auto-isolation (`_is_sqlite_fixture_locked()`), placeholder `JWT_SECRET` bootstrap, and fixture-presence skip decorators. |

---

## 2. Reversible Test Ground & Reset Strategy

### The Rule of Test Isolation
- **Never mutate live backups:** Live server backups (such as `Backups/Elysium`) must never be modified by automated tests.
- **Dedicated Test Backup (`Elysium-sql-tests`):** All integration and API tests target `Backups/Elysium-sql-tests` (ID: `1791895360`).
- **Pristine Seed (`Elysium-sql-tests-clean`):** An unmutated baseline copy resides in `Backups/Elysium-sql-tests-clean/`. Contains base RP channels, chatrooms, base event channels (`#hotel-lobby`, `#game-booths`, `#medical-tent`), threads (`Tamina Freaky Hours~`, `Room 4`), and incremental update channels (`#room-9` in `NSFW Events`).
- **Test Isolation for Schema Downgrades:** In `TestOutdatedSchemaEndpoint` (`tests/test_api_endpoints.py`), the test operates strictly on ephemeral `TEST_BACKUP_ID = "1791895360"`. In `setUpClass`, it dynamically deletes `SchemaVersionModel` records and stamps version 3 (`stamp_schema_version(session, 3)`), running tests in an outdated state, and calls `reset_test_backup()` in `tearDownClass` to guarantee clean restoration without polluting live user backups.

### Resetting the Test Backup
Whenever manual or automated tests mutate `Elysium-sql-tests`, run the one-step reset utility:

```cmd
.venv\Scripts\python.exe tests/reset_test_backup.py
```

What `reset_test_backup.py` does:
1. Calls `SceneManager.clear_cache()`, `close_engine(backup_path=target, sync=False, invalidate_cache=True)` (and invalidates `skeletons.sqlite` `/tmp` cache if present), and `close_all_engines()` to release SQLite WAL file locks on Windows.
2. Removes generated SQLite databases (`backup.sqlite`, `skeletons.sqlite`, sidecar `-wal`/`-shm` files, `.sync.lock`) and transient logs.
3. Safely mirrors pristine JSON files from `Elysium-sql-tests-clean` to `Elysium-sql-tests`.

### Seeding Test Databases (`tests/seed_test_backup.py`)
Test suites seed both current Schema v8 (`backup.sqlite` + `skeletons.sqlite`) and legacy (v5 / v7) fixtures directly without calling legacy migration pipelines:
```python
from tests.seed_test_backup import seed_test_backup, seed_v5_test_backup
seed_test_backup(backup_id="1791895360")
```

### Temp Root Staging, Locked-Fixture Isolation & `.env` Protection
Automated tests run safely alongside a live local server, `.env` secrets, or production GCS FUSE mounts:
- **Temp Root Staging ([`tests/test_env.py`](../tests/test_env.py)):** `stage_tmp_test_data_root()` stages an ephemeral `socrates_test_data_*` root in `/tmp` when running in production (`POST /api/admin/tests/run` or `SOCRATES_ENV=production`) **or** when `_is_sqlite_fixture_locked()` detects via Windows `CreateFileW` that `Backups/Elysium-sql-tests/*.sqlite` is held open by a running `uvicorn` server.
- **`.env` Guard (`src/server.py`, `src/discord_extractor.py`):** Automatic `load_dotenv()` is skipped when `"unittest" in sys.modules` or `SOCRATES_TEST_SUITE == "1"` so local `DISCORD_TOKEN` secrets never leak into offline unit tests.
- **Global Audit Isolation (`src/db/session.py`):** `resolve_global_audit_db_path()` routes `unittest` / `SOCRATES_TEST_SUITE=1` audit writes to an ephemeral temp SQLite file (`_get_unittest_global_audit_db_path()` or `SOCRATES_GLOBAL_AUDIT_DB_PATH`). `POST /api/admin/tests/run` acquires `_TEST_RUN_LOCK`, scrubs `DISCORD_TOKEN`, `DISCORD_CLIENT_SECRET`, `JWT_SECRET`, and `K_SERVICE`, and runs inside the staged `/tmp` root.

### Upgrading Existing Databases to Current Model Schema
When database models in [`src/db/models.py`](../src/db/models.py) are updated:
```cmd
:: 1. Validate upgrade safely in-memory without modifying disk
.venv\Scripts\python.exe src/db/upgrade.py --backup-id <id> --dry-run

:: 2. Execute upgrade with automatic safety backup (.bak)
.venv\Scripts\python.exe src/db/upgrade.py --backup-id <id>

:: 3. Upgrade all backups
.venv\Scripts\python.exe src/db/upgrade.py --all
```
This preserves all manually curated writers, characters, groups, aliases, message overrides, and resolved curation decisions while rebuilding tables cleanly to match the newest SQLAlchemy schema.

---

## 3. Running Backend Tests

You can trigger **Reset Testing Backup**, **Migrate Testing Backup**, and **Run Python Test Suite** directly from the **Admin** tab in the Web UI, or run commands from the repository root using the sandbox terminal (`cmd`):

### Run All Test Suites
```cmd
.venv\Scripts\python.exe -m unittest discover tests
```
> **Sandbox Note:** Endpoint tests in `test_api_endpoints.py` and `test_curation_endpoints.py` call FastAPI route functions and `@app.exception_handler` handlers directly in-process, whereas `test_security_phase1.py`–`test_security_phase5.py` exercise `fastapi.testclient.TestClient` using a custom socket-free `_WakeSelector` / `_TestEventLoop` harness (`tests/test_security_phase1.py`) so ASGI tests run cleanly in restricted Windows sandboxes where `socket.socketpair()` is disabled.

### Run Individual Test Suites
```cmd
:: 1. Database models & schema
.venv\Scripts\python.exe -m unittest tests/test_db_models.py

:: 2. Core API endpoints
.venv\Scripts\python.exe -m unittest tests/test_api_endpoints.py

:: 3. Curation & review queues
.venv\Scripts\python.exe -m unittest tests/test_curation_endpoints.py

:: 4. CLI pipeline integration
.venv\Scripts\python.exe -m unittest tests/test_pipeline_integration.py

:: 5. Scene, session & event detection rules
.venv\Scripts\python.exe -m unittest tests/test_scene_curation.py

:: 6. Database upgrade & schema endpoints
.venv\Scripts\python.exe -m unittest tests/test_upgrade_and_schema_endpoints.py

:: 7. Selective backup import
.venv\Scripts\python.exe -m unittest tests/test_import_curation.py

:: 8. Security suites (Auth, RBAC, Audit, Injection/CSRF, Headers/Bundle)
.venv\Scripts\python.exe -m unittest tests/test_security_phase1.py tests/test_security_phase2.py tests/test_security_phase3.py tests/test_security_phase4.py tests/test_security_phase5.py
```

### Syntax & Compilation Check
```cmd
.venv\Scripts\python.exe -m compileall src tests
```

---

## 4. Frontend Verification & Validation

Frontend checks must be run from the `ui/` directory:

### 1. TypeScript Compilation & Production Build
Ensures all types in [`ui/src/types.ts`](../ui/src/types.ts) and API client methods in [`ui/src/api.ts`](../ui/src/api.ts) match:
```cmd
cd ui && npm run build
```
*Expected result:* `✓ built in <time> (0 errors)`

### 2. ESLint Static Analysis
Verifies React hook dependencies, JSX syntax, and style hygiene:
```cmd
cd ui && npm run lint
```
*Expected result:* 0 errors across all frontend files.

---

## 5. Offline `httpx.MockTransport` Testing for `DiscordExtractor` & Sync Pipelines

All live Discord API calls in `DiscordExtractor` and `backup_server.py` accept an injectable `httpx.AsyncBaseTransport` (`transport=MockTransport(...)`) alongside offline token/guild mocks. In [`tests/test_pipeline_integration.py`](../tests/test_pipeline_integration.py), `httpx.MockTransport` drives end-to-end sync tests with zero network access:
- Bot token & `GATEWAY_MESSAGE_CONTENT` intent validation (and fail-fast rejection of user tokens).
- `GUILD_MEMBERS` `403` graceful fallback to channel-harvested `seen_discord_users`.
- Incremental 24-hour lookback, quiet-channel skipping, and `SkeletonFlags.IS_DELETED` tagging when messages disappear.
- Simulated `HTTP 429` rate limits (`Retry-After`) and `5xx` transient retries verifying wait/retry telemetry and `[Throttle notice]` throttling.
- Mid-sync interruption (`stop_event`) immediately cancelling active channel streams, pausing cleanly without partial commits, and resuming only remaining `pending` channels under `active_sync_mode`.
- Archive-safe `Full History Refresh` (`overwrite=False`, preserving existing JSON history), one-way `--archive` conversion into `"offline"`, Rule 4 role-change re-indexing, `--discover-all-threads`, and 300s role-cached single-message hydration.

---

## 6. Known Pitfalls & Quirks

- **Hanging tests:** When running the testing suite as an agent, tests that hang or do not finish cleanly can result in agents waiting an indeterminate amount of time for the tests to complete. Always run tests alongside a 5 minute (300 second) timeout.
- **Windows Sandbox `socket.socketpair()` Restriction:** Standard FastAPI/Starlette `TestClient` requires `socket.socketpair()`, which fails in restricted Windows sandboxes. `test_api_endpoints.py` and `test_curation_endpoints.py` call route handlers directly in-process (requiring normalized defaults for FastAPI `Query(...)` sentinels; see [`backend.md`](backend.md)), whereas `test_security_phase1.py`–`test_security_phase5.py` use a custom socket-free `_WakeSelector` / `_TestEventLoop` harness.
- **`.env` Loading Guard (`unittest` / `SOCRATES_TEST_SUITE`):** `load_dotenv()` is automatically skipped in `src/server.py` and `src/discord_extractor.py` when `"unittest" in sys.modules` or `SOCRATES_TEST_SUITE == "1"` so local `DISCORD_TOKEN` secrets never trigger live networking or leak into offline tests.
