# Testing, Verification & Validation Guide

This document explains how to test and validate changes across the Socrates database, CLI pipeline, REST API, and React frontend.

---

## 1. Test Suite Architecture

Socrates features a comprehensive automated test suite located in [`tests/`](../tests), designed to run locally in the terminal sandbox without external database servers or active network access:

```mermaid
flowchart TD
    subgraph Suites ["Automated Test Suites (tests/)"]
        DBM["test_db_models.py<br/>(Schema v8, Skeletons, WAL, /tmp & Seed Cache)"]
        DBU["test_db_upgrades.py<br/>(Schema Tracking & v1-v7->v8 Upgrade API)"]
        APIC["test_api_core.py<br/>(Core REST Routes, Logs, Archive & Errors)"]
        APICU["test_api_curation.py<br/>(Writers, Characters, Scenes, Events & Issues)"]
        APIM["test_api_maintenance.py<br/>(Maintenance, Manual Deletes & Sync Locks)"]
        IMP["test_import_curation.py<br/>(Selective Pre/Post-Sync Server Import)"]
        PIPS["test_pipeline_sync.py<br/>(MockTransport Sync, Refresh, Roles & Archive)"]
        PIPE["test_pipeline_extractor.py<br/>(DiscordExtractor, Telemetry & Offline Scan)"]
        IDX["test_indexing_rules.py<br/>(Boundary, Session, Event & Skeleton Parity)"]
        SECA["test_security_auth.py<br/>(Auth, PKCE, Dev-Login, BOLA & Test Runner)"]
        SECR["test_security_rbac.py<br/>(5-Tier RBAC & Bot 429 Backoff)"]
        SECAU["test_security_audit.py<br/>(Audit Logs, Caps & Pruning)"]
        SECH["test_security_hardening.py<br/>(Path Safety, Schemas & Scrubbing)"]
        SECHD["test_security_headers.py<br/>(Headers, Bundle & Dep Floors)"]
    end

    subgraph Harness ["Reversible Test Harness & Isolation"]
        Env["test_env.py<br/>(TestClient, Auth, Virtual Clock & /tmp Staging)"]
        Const["fixture_constants.py<br/>(Shared IDs, Names & Counts)"]
        Clean["Backups/testing-codex-seed/<br/>(Pristine Anonymized Seed)"]
        Active["Backups/testing-codex/<br/>(Target for Test Mutations)"]
        Reset["reset_test_backup.py<br/>(Disposes WAL Engines & Restores Seed)"]
        SeedTest["seed_test_backup.py<br/>(Schema v8 + Skeleton & Legacy Seeders)"]
    end

    Reset -->|Copies from| Clean
    Reset -->|Overwrites| Active
    SeedTest -->|Seeds backup & skeletons in| Active
    Env -->|Stages isolated /tmp root when prod or locked| Active
    Const --> APIC & APICU & APIM & IMP & PIPS & IDX & DBU
    APIC & APICU & APIM & IMP & PIPS & IDX & DBU --> Active
```

### 1.1 Test Suite Breakdown

| Suite | File | Scope & Coverage |
|---|---|---|
| **ORM, Schema & Cache** | [`tests/test_db_models.py`](../tests/test_db_models.py) | Verifies Schema v8 table creation (`BackupCategoryConfigModel`, `BackupRbacEntryModel`, `active_sync_mode`, `indexed_kind`, `is_excluded_move`, `StorageMode.OFFLINE`, `ix_scenes_channel_start_msg`), `config_service` & SQLite auto-discovery (`get_backups_index()`), `BackupContext` & `rbac` SQL persistence, `SkeletonBase` / `MessageSkeletonModel` (`WITHOUT ROWID`), 14-bit `SkeletonFlags`, foreign key constraints, `SeenDiscordUserModel`, `TestSqliteWalCheckpointing`, `TestSqliteTmpCacheAndSync`, `TestStageTmpTestDataRoot`, `TestSeedTestBackupSqliteCache`, and `save_json_atomic`. |
| **Upgrade & Schema** | [`tests/test_db_upgrades.py`](../tests/test_db_upgrades.py) | Tests schema version inspection, v1–v7 $\rightarrow$ v8 upgrade `--dry-run` & backfill (`indexed_kind`, legacy `events_category` real-category reparenting, `skeletons.sqlite`, `seen_discord_users`, `message_count`, `override_flags`), `.bak` safety backups, rollback, and admin upgrade-all endpoint. |
| **Core API & Errors** | [`tests/test_api_core.py`](../tests/test_api_core.py) | Tests `get_backup_info` (`storage_mode`, `active_sync_mode`, `has_pending_role_changes`, per-kind counts, `has_data_files`), `/sync`, `/reindex`, `/archive`, `/cancel` (including active subprocess signaling), `/logs/raw`, `/logs/global`, `PUT /config/global`, `/servers/{id}/categories`, `PUT /config` mode immutability & mutual exclusion, offline mode guards, scene/session/event pagination, `is_deleted` & `message_count`, isolated outdated schema inspection, and `TestErrorHandlingHTTP`. |
| **Curation API** | [`tests/test_api_curation.py`](../tests/test_api_curation.py) | Tests writer CRUD (including `discord_user_id: null` unlinking), link suggestions, `seen_discord_users`, batch `accept-all` & `create-from-discord-users`, characters/groups/merges, scene/event splits & merges, scene issue resolution/reopening, flagged messages & `/full-content` hydration, overrides (`override_flags`), "★ By Me", Backupless curation workflows, and HTTP `TestClient` `200`/`403`/audit coverage. |
| **Maintenance & Locks** | [`tests/test_api_maintenance.py`](../tests/test_api_maintenance.py) | Tests `server_admin+` maintenance (`/maintenance/prune-unused-characters`, `/maintenance/clear-unresolved-manual-*`), unresolved manual single deletes (`DELETE /scene-issues/{id}`, `DELETE /flagged-messages/{id}`), maintenance RBAC/audit, and `409` `check_not_syncing()` enforcement (`"syncing"` and `"paused"`) across character/group/writer/scene/event/upgrade/reindex routes. |
| **Selective Import** | [`tests/test_import_curation.py`](../tests/test_import_curation.py) | Tests `import_service.py` and HTTP selective pre-sync/post-sync import (writers, characters/groups, RBAC, `.pending_curation_import.json`), `ImportOptionsSchema` (`import_curation` requires `import_characters`), incompatible-issue pre-pruning (`ChannelModel.indexed_kind`), and rollback on sync startup failure. |
| **Pipeline Sync** | [`tests/test_pipeline_sync.py`](../tests/test_pipeline_sync.py) | End-to-end offline `httpx.MockTransport` integration (`DemoMockDiscordServer`): Schema v8 & `skeletons.sqlite` seeding, `24h` lookback & `IS_DELETED` vs `is_excluded_move`, immediate cancel & mode-enforced `--resume`, archive-safe `Full History Refresh` (`overwrite=False`), `--archive` flows, Rule 4 role transitions, `assign_ids_in_memory`, `fix_bad_messages`, and event normalization (`Current Event` / `Event Storage` moves & nested threads). |
| **Extractor & Offline** | [`tests/test_pipeline_extractor.py`](../tests/test_pipeline_extractor.py) | Tests `DiscordExtractor` unit/`MockTransport` behavior: fail-fast token/intent checks, flat `<id>.json` vs `--human-friendly-paths`, real-category `event-1..N` slots, `--discover-all-threads`, `GUILD_MEMBERS` `403` fallback, `429`/`5xx` rate-limit/retry telemetry, 300s role hydration cache, and `offline_service.scan_local_json_folder_to_db`. |
| **Indexing Rules** | [`tests/test_indexing_rules.py`](../tests/test_indexing_rules.py) | Validates two-phase boundary segmentation, chatroom composite activity trend model (including honoring resolved `"merged"` decisions), 1-message session merges, 3-stage event clustering, movement smoothing, and raw JSON vs `skeletons.sqlite` parity across scenes, sessions, events, and message counts. |
| **Auth, BOLA & Runner** | [`tests/test_security_auth.py`](../tests/test_security_auth.py) | Tests startup `JWT_SECRET` fail-closed guards, OAuth2/PKCE pre-auth, 5-layer `dev-login` quarantine & guild deduplication, BOLA/auth enforcement, maintenance/import/archive RBAC boundaries, and `POST /api/admin/tests/run` + `GET /api/admin/tests/status` lock/scrubbing/`400s` timeout handling. |
| **RBAC & Bot Backoff** | [`tests/test_security_rbac.py`](../tests/test_security_rbac.py) | Tests 5-tier Discord-role RBAC resolution (including `/sync`, `/reindex`, `/cancel`, and `/scenes/{id}/merge-neighbors`), `UsersTab` RBAC endpoints, Participant self-service constraints, Viewer privacy masking, and Discord Bot API single-flight + `429` backoff. |
| **Audit Logs & Pruning** | [`tests/test_security_audit.py`](../tests/test_security_audit.py) | Tests dedicated `audit.sqlite` / `global_audit.sqlite` recording (including `/full-content` hydration & maintenance cleanup auditing), UTC `Z` formatting, 16 KB JSON caps, retention pruning (`90d`/`365d`/`100k`), `/audit-logs` RBAC, and `unittest` global audit DB isolation. |
| **Hardening & Schemas** | [`tests/test_security_hardening.py`](../tests/test_security_hardening.py) | Tests `path_safety.py` containment/snowflakes/LIKE escaping/ReDoS bounds, `config_schemas.py` `extra="forbid"`, CSRF middleware, `ALLOWED_STEPS` / `shell=False` + secret scrubbing, and pagination bounds. |
| **Headers & Packaging** | [`tests/test_security_headers.py`](../tests/test_security_headers.py) | Tests `/api/*` security & `no-store` headers, `ui/firebase.json` CSP/HSTS headers, `Dockerfile` (`.NET`-free slim image) / `.dockerignore` / `public-ignore.txt`, `requirements.txt` CVE floors, `ui/package.json` hygiene, and `dev-login` stripping in `ui/dist/`. |
| **Test Env Harness** | [`tests/test_env.py`](../tests/test_env.py) | Shared `make_test_client()`, `make_jwt()`, `session_cookie()`, `SocketFreeTestEventLoop`, `MockDiscordGuild`, `virtual_discord_clock()`, `/tmp` staging (`stage_tmp_test_data_root()`), Windows locked-fixture auto-isolation (`_is_sqlite_fixture_locked()`), placeholder `JWT_SECRET` bootstrap, and SQLite-backed fixture skip decorators (`has_local_live_backup_fixture()`). |

---

## 2. Reversible Test Ground & Reset Strategy

### The Rule of Test Isolation
- **Never mutate live Codices:** Live server Codices (such as `Backups/Elysium`) must never be modified by automated tests.
- **Dedicated Test Backup (`testing-codex`):** All integration and API tests target `Backups/testing-codex` (ID: `2026120501`, server `Hogwarts University`) using shared constants from [`tests/fixture_constants.py`](../tests/fixture_constants.py).
- **Pristine Anonymized Seed (`testing-codex-seed`):** An unmutated baseline copy resides in `Backups/testing-codex-seed/` containing raw DCE v10 `Data/` and `Update/` slices (RP categories/threads, chatrooms, `dmCategories`, real `Current Event` / `Event Storage` categories including `winter-gala-hall`, `gala-lounge`, `student-union`, `main-auditorium`, and `east-quad-hall`), `Info/character_list.json`, `Info/backup_info.json`, `backup_config.json`, and `Info/seed_curation.json` (pre-curated overrides, manual/resolved `scene_issues`, manual `flagged_messages`, and writer-to-Discord-ID links).
- **Test Isolation for Schema Downgrades:** In `TestOutdatedSchemaEndpoint` (`tests/test_api_core.py`), the test operates strictly on ephemeral `TEST_BACKUP_ID = "2026120501"`. In `setUpClass`, it dynamically deletes `SchemaVersionModel` records and stamps version 3 (`stamp_schema_version(session, 3)`), running tests in an outdated state, and calls `reset_test_backup()` in `tearDownClass` to guarantee clean restoration without polluting live user Codices.

### Resetting the Test Backup
Whenever manual or automated tests mutate `testing-codex`, run the one-step reset utility:

```cmd
.venv\Scripts\python.exe tests/reset_test_backup.py
```

What `reset_test_backup.py` does:
1. Calls `SceneManager.clear_cache()`, `close_engine(backup_path=target, sync=False, invalidate_cache=True)` (and invalidates `skeletons.sqlite` `/tmp` cache if present), and `close_all_engines()` to release SQLite WAL file locks on Windows.
2. Creates `Backups/testing-codex` if missing, removes generated SQLite databases (`backup.sqlite`, `skeletons.sqlite`, sidecar `-wal`/`-shm` files, `.sync.lock`) and transient logs.
3. Safely mirrors pristine JSON files from `testing-codex-seed` to `testing-codex` (and removes `Update/`).

### Seeding Test Databases (`tests/seed_test_backup.py`)
Test suites seed both current Schema v8 (`backup.sqlite` + `skeletons.sqlite`) and legacy (v5 / v7) fixtures directly via [`src/db/test_backup_service.py`](../src/db/test_backup_service.py):
```python
from tests.seed_test_backup import seed_test_backup, seed_v5_test_backup
seed_test_backup(backup_id="2026120501")
```
`seed_test_backup()` runs `assign_ids_in_memory()`, natural flagged-message scanning, and `index_scenes()`, then applies `Info/seed_curation.json` (falling back to legacy `fixed_messages.json` / `bad_messages.json` / `bad_end_messages.json` only if present). When `skip_snapshots=True` (the default), it caches the checkpointed `backup.sqlite` + `skeletons.sqlite` snapshot in `%TEMP%/socrates_seed_sqlite_cache` keyed by schema version, options, and a content-based SHA-256 fixture fingerprint so repeat test setups restore DBs in milliseconds without re-running `index_scenes()`.

### Temp Root Staging, Locked-Fixture Isolation & `.env` Protection
Automated tests run safely alongside a live local server, `.env` secrets, or production GCS FUSE mounts:
- **Temp Root Staging ([`tests/test_env.py`](../tests/test_env.py)):** `stage_tmp_test_data_root()` stages an ephemeral `socrates_test_data_*` root in `/tmp` (using an atomically populated, content-fingerprinted `socrates_test_fixture_cache` validated via `.cache_complete`, `backup_config.json`, and `Info/backup_info.json`) when running in production (`POST /api/admin/tests/run` or `SOCRATES_ENV=production`) **or** when `_is_sqlite_fixture_locked()` detects via Windows `CreateFileW` that `Backups/testing-codex/*.sqlite` is held open by a running `uvicorn` server.
- **`.env` Guard (`src/server.py`, `src/discord_extractor.py`):** Automatic `load_dotenv()` is skipped when `"unittest" in sys.modules` or `SOCRATES_TEST_SUITE == "1"` so local `DISCORD_TOKEN` secrets never leak into offline unit tests.
- **Global Audit Isolation (`src/db/session.py`):** `resolve_global_audit_db_path()` routes `unittest` / `SOCRATES_TEST_SUITE=1` audit writes to an ephemeral temp SQLite file (`_get_unittest_global_audit_db_path()` or `SOCRATES_GLOBAL_AUDIT_DB_PATH`). `POST /api/admin/tests/run` acquires `_TEST_RUN_LOCK`, scrubs `DISCORD_TOKEN`, `DISCORD_CLIENT_SECRET`, `JWT_SECRET`, and `K_SERVICE`, returns `202` immediately while running the `test_db_*.py` and `test_security_*.py` smoke slices in a background thread (`GET /api/admin/tests/status` for polling, `PYTHONUNBUFFERED=1`, `400s` per-slice timeout) inside the staged `/tmp` root so it never hits Firebase Hosting's `60s` rewrite timeout.

### Upgrading Existing Databases to Current Model Schema
When database models in [`src/db/models.py`](../src/db/models.py) are updated:
```cmd
:: 1. Validate upgrade safely in-memory without modifying disk
.venv\Scripts\python.exe src/db/upgrade.py --backup-id <id> --dry-run

:: 2. Execute upgrade with automatic safety backup (.bak)
.venv\Scripts\python.exe src/db/upgrade.py --backup-id <id>

:: 3. Upgrade all codices
.venv\Scripts\python.exe src/db/upgrade.py --all
```
This preserves all manually curated writers, characters, groups, aliases, message overrides, and resolved curation decisions while rebuilding tables cleanly to match the newest SQLAlchemy schema.

---

## 3. Running Backend Tests

You can trigger **Reset Testing Codex** (resets from `testing-codex-seed` and seeds to SQLite) and **Run Python Test Suite** (fast `test_db_*.py` + `test_security_*.py` smoke slices polled via `/api/admin/tests/status`) directly from the **Admin** tab in the Web UI, or run the full suite from the repository root using the sandbox terminal (`cmd`):

### Run All Test Suites
```cmd
.venv\Scripts\python.exe -m unittest discover tests
```
> **Sandbox Note:** Legacy unit tests in `test_api_core.py`, `test_api_curation.py`, and `test_api_maintenance.py` call FastAPI route functions and `@app.exception_handler` callbacks directly in-process, whereas HTTP `TestClient` suites (`test_security_*.py` and HTTP classes in `test_api_*.py`) use `make_test_client()` backed by `SocketFreeTestEventLoop` (`tests/test_env.py`) so ASGI tests run cleanly in restricted Windows sandboxes where `socket.socketpair()` is disabled.

### Run Domain Slices or Individual Suites
```cmd
:: Domain slices
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_db_*.py"
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_api_*.py"
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_pipeline_*.py"
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_security_*.py"

:: Additional individual suites
.venv\Scripts\python.exe -m unittest tests/test_indexing_rules.py tests/test_import_curation.py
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

All live Discord API calls in `DiscordExtractor` and `sync_server.py` accept an injectable `httpx.AsyncBaseTransport` (`transport=MockTransport(...)`) alongside offline token/guild mocks. In [`tests/test_pipeline_sync.py`](../tests/test_pipeline_sync.py) and [`tests/test_pipeline_extractor.py`](../tests/test_pipeline_extractor.py), `httpx.MockTransport` and `virtual_discord_clock()` (`tests/test_env.py`) drive end-to-end sync tests with zero network access or real wall-clock rate-limit sleeps:
- Bot token & `GATEWAY_MESSAGE_CONTENT` intent validation (and fail-fast rejection of user tokens).
- `GUILD_MEMBERS` `403` graceful fallback to channel-harvested `seen_discord_users`.
- Incremental 24-hour lookback, quiet-channel skipping, and `SkeletonFlags.IS_DELETED` tagging when messages disappear.
- Simulated `HTTP 429` rate limits (`Retry-After`) and `5xx` transient retries verifying wait/retry telemetry and `[Throttle notice]` throttling.
- Mid-sync interruption (`stop_event`) immediately cancelling active channel streams, pausing cleanly without partial commits, and resuming only remaining `pending` channels under `active_sync_mode`.
- Archive-safe `Full History Refresh` (`overwrite=False`, preserving existing JSON history), one-way `--archive` conversion into `"offline"`, Rule 4 role-change re-indexing, `--discover-all-threads`, and 300s role-cached single-message hydration.

---

## 6. Known Pitfalls & Quirks

- **Hanging tests:** When running the testing suite as an agent, tests that hang or do not finish cleanly can result in agents waiting an indeterminate amount of time for the tests to complete. Always run tests alongside a 5 minute (300 second) timeout.
- **Windows Sandbox `socket.socketpair()` Restriction:** Standard FastAPI/Starlette `TestClient` requires `socket.socketpair()`, which fails in restricted Windows sandboxes. Direct route-handler tests (`test_api_core.py`, `test_api_curation.py`, `test_api_maintenance.py`) require normalized defaults for FastAPI `Query(...)` sentinels (see [`backend.md`](backend.md)), whereas HTTP `TestClient` tests (`test_security_*.py` and HTTP classes in `test_api_*.py`) use `make_test_client()` backed by `SocketFreeTestEventLoop` in [`tests/test_env.py`](../tests/test_env.py).
- **`.env` Loading Guard (`unittest` / `SOCRATES_TEST_SUITE`):** `load_dotenv()` is automatically skipped in `src/server.py` and `src/discord_extractor.py` when `"unittest" in sys.modules` or `SOCRATES_TEST_SUITE == "1"` so local `DISCORD_TOKEN` secrets never trigger live networking or leak into offline tests.
