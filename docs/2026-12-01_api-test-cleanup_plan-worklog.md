# Implementation Plan: API Cleanup, Deprecations & Test Suite Modernization

> **Branch:** `test-api-cleanup` | **Started:** `2026-12-01` | **Status:** Active Working Document (do not edit canonical `docs/*.md` until Phase 6)

---

## 1. Goals & Architectural Summary

This initiative cleans up accumulated technical debt across the Socrates REST API (`src/server.py`), frontend API client (`ui/src/api.ts`, `ui/src/types.ts`), and automated Python test suite (`tests/` + `src/db/test_backup_service.py`) following recent architectural reworks (Schema v8, `skeletons.sqlite`, native `DiscordExtractor`, `backupless`/`full`/`offline` modes, selective import, 5-tier RBAC, and audit logging).

1. **API Correctness, Guard Consistency & Frontend Contract Alignment:**
   - Fix concrete bugs identified in the audit:
     - `PUT /api/backups/{id}/writers/{writer_id}` cannot unlink a writer's `discord_user_id` when `null` is sent (`curation_service.update_writer` skips `None` instead of using `req.model_fields_set`).
     - `RunTab.tsx` calls `GET /api/config/global` (`instance_admin`-only) for any `server_admin`, producing `403` errors and spurious `rbac.denied` audit entries.
     - `POST /api/admin/tests/run` lacks `subprocess.run(..., timeout=300)`, allowing a hung test to hold `_TEST_RUN_LOCK` indefinitely.
   - Enforce `check_not_syncing()` (blocking both `"syncing"` and `"paused"`) uniformly across all mutating endpoints (characters, groups, writers, `/upgrade`, and `/reindex`).
   - Require `curator` on `GET /scenes/{id}/merge-neighbors`, call `SceneManager.clear_cache(backup_id)` consistently on scene-issue mutations (`resolve_scene_issue`, `reopen_scene_issue`, `create_manual_scene_split`), replace the legacy disk `backup_config.json` read in `_validate_full_mode_json_files` with `config_service.load_backup_config_dict()`, normalize optional `Query(...)` sentinels on `get_scene_issues`, `get_flagged_messages`, `get_backup_audit_logs`, and `get_global_audit_logs`, and fix TypeScript/API payload mismatches in `ui/src/api.ts` & `ui/src/types.ts`.

2. **Retire Dead Endpoints, Unused Client Methods & `src/deprecated/` Runtime Coupling:**
   - Remove 8 superseded/unused routes (`POST /run`, `GET /logs/stream`, `POST /flagged-messages/{id}/promote`, `GET/DELETE /message-overrides*`, `GET /characters/unassigned-writers`, `GET /writers`), their unused `ui/src/api.ts` / `ui/src/types.ts` counterparts, duplicate `api.fetchEvents`, and the unreachable fallback in `StatusTab.tsx`.
   - Rename `POST /api/admin/test-backup/migrate` -> `POST /api/admin/test-backup/seed` (handler `seed_testing_backup`, audit `admin.test_backup_seed`, `api.seedTestingBackup`, UI button **"Seed Testing Backup"**) to match its actual `seed_test_backup()` behavior, and fix the stale `"not found in backups_index.json"` error message.
   - Sever production runtime coupling to `src/deprecated/migrate.py` by moving the 3 helper functions (`cluster_writers`, `extract_group_names`, `migrate_channels`) into `src/db/test_backup_service.py`, and migrate all tests off the deprecated `src/db/migrate.py` shim so the user can manually delete `src/db/migrate.py` in Phase 5 (per Zero File Deletions policy).

3. **Domain-Organized Test Suite Reorganization, Modernization & Coverage Gaps:**
   - Consolidate duplicated test infrastructure into `tests/test_env.py` (`make_test_client`, `make_jwt`, `session_cookie`, `STRONG_TEST_SECRET`, `INSTANCE_ADMIN_DISCORD_ID`, `MockDiscordGuild`) backed by the single canonical `SocketFreeTestEventLoop`, eliminating 2 duplicate event loops, 4 duplicate cookie helpers, and 6 cross-test private imports from `test_security_phase1.py`.
   - Reorganize `tests/` using `git mv` (user-authorized for Phase 3; always non-chained, never `rm`/`del`) and clean splits into a domain-prefixed suite that supports fast targeted runs (`test_db_*.py`, `test_api_*.py`, `test_pipeline_*.py`, `test_indexing_*.py`, `test_import_*.py`, `test_security_*.py`):
     - **Helpers:** `test_env.py`, `reset_test_backup.py`, `seed_test_backup.py`
     - **DB & Schema:** `test_db_models.py`, `test_db_upgrades.py` (`git mv` from `test_upgrade_and_schema_endpoints.py`)
     - **REST API:** `test_api_core.py` (`git mv` from `test_api_endpoints.py`), `test_api_curation.py` (`git mv` from `test_curation_endpoints.py`), `test_api_maintenance.py` (new split for maintenance endpoints, unresolved manual deletes, and `check_not_syncing` lock guards)
     - **Pipeline, Indexing & Import:** `test_pipeline_sync.py` (`git mv` from `test_pipeline_integration.py`), `test_pipeline_extractor.py` (split from `test_pipeline_integration.py`), `test_indexing_rules.py` (`git mv` from `test_scene_curation.py`), `test_import_curation.py` (absorbing HTTP selective-import tests from `test_api_endpoints.py`)
     - **Security:** `test_security_auth.py` (`git mv` from `test_security_phase1.py`), `test_security_rbac.py` (`git mv` from `test_security_phase2.py`), `test_security_audit.py` (`git mv` from `test_security_phase3.py`), `test_security_hardening.py` (`git mv` from `test_security_phase4.py`), `test_security_headers.py` (`git mv` from `test_security_phase5.py`)
   - Delete obsolete tests (`test_07_inject_category_events`, `test_01_migration_json_to_sqlite`), fix stale v5/v6/v7 labels and legacy flat `backup_config.json` fixtures, relocate misplaced tests, rename `TestPhase*` classes to domain names, and remove brittle `.tsx` raw source-code string grepping in `test_security_headers.py`.
   - Close high-value HTTP/RBAC/audit coverage gaps (`/cancel` active-process signaling, `/admin/tests/run` timeout handling, `GET /logs/raw`, `GET/DELETE /logs/global`, `PUT /config/global`, `GET /servers/{id}/categories`, `POST /characters/merge`, RBAC `403`s on `/sync`/`/reindex`/`/cancel`/`/merge-neighbors` and curation mutations, and `check_not_syncing` `409`s).

4. **Explicit Non-Goals (Out of Scope for This Initiative):**
   - **No database schema changes:** `backup.sqlite` stays at Schema v8 (`CURRENT_SCHEMA_VERSION = 8`); no migration of `Backups/Elysium` is needed.
   - **Extracting direct SQLAlchemy queries out of `src/server.py`:** Moving the ~10 read/helper queries in `server.py` into `src/db/` services is deferred to a separate initiative so this cleanup stays low-risk.
   - **Adding a frontend JS test runner (Vitest/Playwright):** Frontend validation remains `npm run build` + `npm run lint`.

---

## 2. Phase Overview

| Phase | Title | Target Files | Status |
|---|---|---|---|
| **Phase 1** | API Bugfixes, Sync Guards & Frontend Contract Alignment | `src/server.py`, `src/db/curation_service.py`, `ui/src/api.ts`, `ui/src/types.ts`, `ui/src/components/RunTab.tsx`, `ui/src/components/ChatSessionsTab.tsx`, `ui/src/components/EventsTab.tsx`, `ui/src/components/BackupForm.tsx`, `tests/test_api_endpoints.py`, `tests/test_curation_endpoints.py` | `done` |
| **Phase 2** | Remove Dead API Endpoints, Unused Client Code & `src/deprecated/` Coupling | `src/server.py`, `src/db/test_backup_service.py`, `ui/src/api.ts`, `ui/src/types.ts`, `ui/src/components/StatusTab.tsx`, `ui/src/components/AdminTab.tsx`, `tests/seed_test_backup.py`, `tests/test_api_endpoints.py`, `tests/test_curation_endpoints.py`, `tests/test_scene_curation.py`, `tests/test_upgrade_and_schema_endpoints.py`, `tests/test_pipeline_integration.py`, `tests/test_security_phase4.py`, `tests/test_security_phase1.py` | `done` |
| **Phase 3** | Test Suite Reorganization, Harness Consolidation & Modernization | `tests/` (all test modules renamed via `git mv` and split/consolidated per Section 1.3) | `done` |
| **Phase 4** | Close API, RBAC & Timeout Test Coverage Gaps | `tests/test_api_core.py`, `tests/test_api_curation.py`, `tests/test_api_maintenance.py`, `tests/test_security_auth.py`, `tests/test_security_rbac.py`, `tests/test_security_audit.py` | `done` |
| **Phase 5** | Manual Live Testing, Manual File Cleanup & Iterative Refinements | Interactive UI + backend verification; user manually deletes `src/db/migrate.py` | `done` |
| **Phase 6** | Full Validation & Canonical Documentation Update | `src/`, `ui/`, `tests/`, `docs/testing.md`, `docs/backend.md`, `docs/frontend.md` | `done` |

---

## 3. Detailed Phase Specifications

### Phase 1: API Bugfixes, Sync Guards & Frontend Contract Alignment

**Goal:** Fix all concrete API/UI defects, enforce `check_not_syncing()` uniformly on mutating routes, harden `/admin/tests/run` with a subprocess timeout, and align `ui/src/api.ts` & `ui/src/types.ts` with actual backend payloads.

#### 1.1 Implementation Tasks
1. **Writer `discord_user_id` unlink bug (`src/server.py`, `src/db/curation_service.py`):**
   - In `update_writer` (`src/server.py`), inspect `"discord_user_id" in req.model_fields_set` and pass an explicit flag or sentinel (e.g., `clear_discord_user_id: bool = False`) to `curation_service.update_writer` so sending `{"discord_user_id": null}` sets `writer.discord_user_id = None`, while omitting the field leaves it unchanged.
2. **`RunTab.tsx` global config RBAC mismatch (`ui/src/components/RunTab.tsx`):**
   - Only call `api.getGlobalConfig()` when `user?.is_instance_admin === true` (not for non-InstanceAdmin `server_admin`s), preventing `403` responses and spurious `rbac.denied` audit entries.
3. **Uniform `check_not_syncing()` & paused guards (`src/server.py`):**
   - Add `check_not_syncing(backup_id)` to:
     - `POST /characters/merge`, `POST /characters/nest`, `POST /characters/{char_id}/unnest`, `PUT /characters/{char_id}`, `PUT /characters/{char_id}/assign-writer`
     - `POST /groups`, `PUT /groups/{group_id}`, `DELETE /groups/{group_id}`
     - `POST /writers`, `PUT /writers/{writer_id}`, `DELETE /writers/{writer_id}`
     - `POST /backups/{backup_id}/upgrade` (before `_release_db_locks()`)
   - Update `POST /backups/{backup_id}/reindex` to reject `"paused"` in addition to `"syncing"` (matching `RunTab.tsx`).
4. **Harden `POST /api/admin/tests/run` (`src/server.py`):**
   - Add `timeout=300` to `subprocess.run(...)` and catch `subprocess.TimeoutExpired`, returning a structured timeout response (or `504`) while releasing `_TEST_RUN_LOCK` in `finally`.
5. **Minor API consistency fixes (`src/server.py`):**
   - Require `curator` role on `GET /scenes/{scene_id}/merge-neighbors` (matching `POST /scenes/{scene_id}/merge`).
   - Call `SceneManager.clear_cache(backup_id)` in `resolve_scene_issue`, `reopen_scene_issue`, and `create_manual_scene_split`.
   - Update `_validate_full_mode_json_files` to read config via `config_service.load_backup_config_dict()` instead of reading `backup_config.json` directly from disk.
   - Normalize optional `Query(...)` sentinels in `get_scene_issues`, `get_flagged_messages`, `get_backup_audit_logs`, and `get_global_audit_logs`.
6. **Frontend API & type contract fixes (`ui/src/api.ts`, `ui/src/types.ts`, `ui/src/components/ChatSessionsTab.tsx`, `ui/src/components/EventsTab.tsx`, `ui/src/components/BackupForm.tsx`):**
   - Fix return types of `createGroup` (`{ id: number; names: string[]; members: number[] }`), `updateWriter` (`WriterDetailed`), `updateCharacter` (`{ status: string; character: Character }`), and `getServerCategories` (`Record<string, string>`), simplifying any now-unnecessary defensive array/object handling in `BackupForm.tsx`.
   - Remove the ignored `types` query parameter from `ChatSessionsTab.tsx` and `EventsTab.tsx`.
   - Remove forbidden secret keys (`data_dir`, `discord_token`, `client_id`, `client_secret`, `redirect_uri`) from `BackupConfig` / `GlobalConfig` in `ui/src/types.ts`.

#### 1.2 Verification Gate
- Expand `tests/test_curation_endpoints.py` to verify unlinking `discord_user_id: null` via `update_writer` (while omitted leaves it intact).
- Expand `tests/test_api_endpoints.py` to verify `409` on syncing/paused backups for newly guarded endpoints and `/reindex` when paused.
- `.venv\Scripts\python.exe -m compileall src tests`
- `.venv\Scripts\python.exe -m unittest tests/test_api_endpoints.py tests/test_curation_endpoints.py` (300s timeout)
- `npm --prefix ui run build` and `npm --prefix ui run lint`
- `.venv\Scripts\python.exe tests/reset_test_backup.py`

---

### Phase 2: Remove Dead API Endpoints, Unused Client Code & `src/deprecated/` Coupling

**Goal:** Delete superseded/dead REST endpoints and frontend client methods, rename `/api/admin/test-backup/migrate` to `/seed`, sever production runtime imports from `src/deprecated/migrate.py`, and remove all test imports of the deprecated `src/db/migrate.py` shim.

#### 2.1 Implementation Tasks
1. **Remove dead endpoints from `src/server.py` and matching client code in `ui/src/api.ts`, `ui/src/types.ts`, `ui/src/components/StatusTab.tsx`:**
   - Remove `POST /api/backups/{backup_id}/run` & `api.runBackup`.
   - Remove `GET /api/backups/{backup_id}/logs/stream`, `_SSE_ACTIVE_STREAMS*` globals, & `api.getLogsStreamUrl`.
   - Remove `POST /api/backups/{backup_id}/flagged-messages/{message_id}/promote`, `GET /api/backups/{backup_id}/message-overrides`, `DELETE /api/backups/{backup_id}/message-overrides/{message_id}`, plus `api.promoteFlaggedMessage`, `api.getMessageOverrides`, `api.deleteMessageOverride`, and `MessageOverride` / `MessageOverridesResponse` types.
   - Remove `GET /api/backups/{backup_id}/characters/unassigned-writers` & `api.getUnassignedCharacters`.
   - Remove `GET /api/backups/{backup_id}/writers`, `api.getWriters`, `Writer` type, and the unreachable `getWriters()` fallback in `StatusTab.tsx`.
   - Remove duplicate `api.fetchEvents` in `ui/src/api.ts`.
2. **Rename `/api/admin/test-backup/migrate` -> `/api/admin/test-backup/seed`:**
   - Rename route & handler (`seed_testing_backup`, audit action `admin.test_backup_seed`) in `src/server.py` and fix the stale `"not found in backups_index.json"` error message.
   - Update `ui/src/api.ts` (`seedTestingBackup`) and `ui/src/components/AdminTab.tsx` button label to **"Seed Testing Backup"**.
3. **Sever `src/deprecated/migrate.py` & `src/db/migrate.py` coupling:**
   - Move `cluster_writers`, `extract_group_names`, and `migrate_channels` into `src/db/test_backup_service.py` (removing the runtime import from `deprecated.migrate`). Update `tests/seed_test_backup.py` to import `cluster_writers` from `db.test_backup_service`.
   - Replace every `from db.migrate import migrate_for_tests` / `migrate_single_backup` in `tests/test_api_endpoints.py`, `tests/test_curation_endpoints.py`, `tests/test_scene_curation.py`, `tests/test_upgrade_and_schema_endpoints.py`, and `tests/test_pipeline_integration.py` with `seed_test_backup` from `db.test_backup_service` / `tests.seed_test_backup`.
   - Leave `src/db/migrate.py` unreferenced and record it in Phase 5 for manual deletion by the user (Zero File Deletions rule).
4. **Update tests affected by removed endpoints:**
   - Remove tests specifically targeting deleted routes (`run_backup` in `test_api_endpoints.py`, SSE stream cap in `test_security_phase4.py`, `test_promote_and_delete_override_roundtrip` and `get_unassigned_characters` in `test_curation_endpoints.py`, `get_writers` in `test_api_endpoints.py`), and update `/api/admin/test-backup/migrate` references to `/seed` in `test_api_endpoints.py` and `test_security_phase1.py`.

#### 2.2 Verification Gate
- Verify zero remaining references to removed routes, `db.migrate`, or `deprecated.migrate` in `src/` (outside `src/deprecated/` and `src/db/migrate.py`) and `tests/`.
- `.venv\Scripts\python.exe -m compileall src tests`
- `.venv\Scripts\python.exe -m unittest discover tests` (300s timeout)
- `npm --prefix ui run build` and `npm --prefix ui run lint`
- `.venv\Scripts\python.exe tests/reset_test_backup.py`

---

### Phase 3: Test Suite Reorganization, Harness Consolidation & Modernization

**Goal:** Reorganize `tests/` into clean, domain-prefixed modules via `git mv` and logical splits (enabling targeted slice runs), consolidate duplicated harnesses and mock Discord servers into `tests/test_env.py`, retire obsolete tests, and modernize stale labels/fixtures.

> **Git Rename Authorization:** The user has explicitly authorized `git mv` for renaming test files in this phase. Run each `git mv` as a separate, non-chained command; never use `rm` or `del`.

#### 3.1 Implementation Tasks
1. **Consolidate shared test harness in `tests/test_env.py`:**
   - Add canonical `make_test_client(app)`, `make_jwt(...)`, `session_cookie(...)`, `STRONG_TEST_SECRET`, and `INSTANCE_ADMIN_DISCORD_ID` to `tests/test_env.py`, backed by the existing `SocketFreeTestEventLoop`.
   - Update `has_local_live_backup_fixture()` to check for `backup.sqlite` inside `Backups/Elysium` and `Backups/el_meu_server` (not just directory existence), preventing empty local folders from triggering live-backup tests such as `test_get_backup_path_resolution`.
   - Extract a shared `MockDiscordGuild` helper into `tests/test_env.py` (or `tests/mock_discord.py`) to deduplicate `_MockImportGuild` (`test_import_curation.py`) and `_MutablePhase3MockGuild` (`test_pipeline_integration.py`).
   - Remove the 2 duplicate `_WakeSelector`/`_TestEventLoop` copies in `test_security_phase1.py` and the 4 copy-pasted `_session_cookie`/`_cookie_for` helpers across the security suites; update all test files (including fixing `test_security_phase5.py`'s `sys.path` mutation) to import from `tests.test_env`.
2. **Rename & split test modules into domain-prefixed layout:**
   - Rename via separate `git mv` commands:
     - `tests/test_upgrade_and_schema_endpoints.py` -> `tests/test_db_upgrades.py`
     - `tests/test_api_endpoints.py` -> `tests/test_api_core.py`
     - `tests/test_curation_endpoints.py` -> `tests/test_api_curation.py`
     - `tests/test_pipeline_integration.py` -> `tests/test_pipeline_sync.py`
     - `tests/test_scene_curation.py` -> `tests/test_indexing_rules.py`
     - `tests/test_security_phase1.py` -> `tests/test_security_auth.py`
     - `tests/test_security_phase2.py` -> `tests/test_security_rbac.py`
     - `tests/test_security_phase3.py` -> `tests/test_security_audit.py`
     - `tests/test_security_phase4.py` -> `tests/test_security_hardening.py`
     - `tests/test_security_phase5.py` -> `tests/test_security_headers.py`
   - Create focused splits (keeping each module fast and cohesive):
     - `tests/test_api_maintenance.py`: Move maintenance (`prune-unused-characters`, `clear-unresolved-manual-*`), unresolved manual delete, `check_not_syncing` lock guard, and maintenance RBAC/audit tests from `test_api_core.py`, `test_api_curation.py`, and `test_security_audit.py`.
     - `tests/test_pipeline_extractor.py`: Split `DiscordExtractor` unit/MockTransport tests (token/intent fail-fast, paths, event slots, thread discovery, `GUILD_MEMBERS` 403, 429/5xx telemetry, role hydration cache, `offline_service.scan_local_json_folder_to_db`) out of `test_pipeline_sync.py`.
     - Move HTTP selective-import tests from `test_api_core.py` into `tests/test_import_curation.py`.
3. **Delete obsolete tests, fix stale labels/fixtures & relocate misplaced tests:**
   - Delete `test_07_inject_category_events` (+ `deprecated.inject_category` import) and `test_01_migration_json_to_sqlite` from `tests/test_pipeline_sync.py`.
   - Remove redundant second `assign_ids()` + `index_scenes()` run in `TestSessionsEndpoint.setUpClass` (`tests/test_api_core.py`) and unused `Scope` import (`tests/test_db_models.py`).
   - Update stale v5/v6/v7 docstrings and names (`tests/seed_test_backup.py`, `tests/test_security_audit.py`, `tests/test_db_upgrades.py`).
   - Update legacy flat `backup_config.json` fixtures in `tests/test_security_rbac.py` and `tests/test_security_hardening.py` to seed SQLite config/RBAC (`BackupRbacEntryModel`).
   - Relocate misplaced tests:
     - `test_dev_login_deduplicates_authorized_guilds` & `test_dev_login_endpoint` -> `tests/test_security_auth.py`
     - `test_16_schema_upgrade_v1_to_v2_migration` -> `tests/test_db_upgrades.py`
     - `test_reason_filter_count_badges` -> `tests/test_api_curation.py`
   - Rename all `TestPhase*` classes across `tests/` to clear domain names.
   - Remove brittle `.tsx` raw source-string grepping (`test_rbac_helpers_and_ui_guards_present`) in `tests/test_security_headers.py` while keeping API security headers, `firebase.json` CSP/HSTS, Docker/packaging hygiene, dependency CVE floors, and `ui/dist/` `dev-login` strip checks.
   - **Dataset / Fixture Observation Note:** Record any local dataset/fixture anomalies surfaced during reorganization in `### Dataset / Fixture Issues Observed (For Follow-Up)` for future follow-up runs.

#### 3.2 Verification Gate
- `.venv\Scripts\python.exe -m compileall src tests`
- Verify targeted slice runs all succeed cleanly:
  - `.venv\Scripts\python.exe -m unittest discover -s tests -p "test_db_*.py"`
  - `.venv\Scripts\python.exe -m unittest discover -s tests -p "test_api_*.py"`
  - `.venv\Scripts\python.exe -m unittest discover -s tests -p "test_security_*.py"`
  - `.venv\Scripts\python.exe -m unittest discover -s tests -p "test_pipeline_*.py"`
- Full run: `.venv\Scripts\python.exe -m unittest discover tests` (300s timeout) — verify zero `DeprecationWarning`s from `db.migrate`.
- `.venv\Scripts\python.exe tests/reset_test_backup.py`

---

### Phase 4: Close API, RBAC & Timeout Test Coverage Gaps

**Goal:** Add focused HTTP-level (`TestClient`) tests in the newly organized domain suites for all uncovered routes, RBAC boundaries, sync-lock guards, and timeout/error paths identified in the audit.

#### 4.1 Implementation Tasks
1. **Operational & admin route coverage (`tests/test_api_core.py`, `tests/test_security_auth.py`):**
   - `POST /api/backups/{id}/cancel`: mock an active subprocess handle in `active_processes` and verify signal dispatch + `active_process_canceled=True`.
   - `POST /api/admin/tests/run`: mock `subprocess.run` raising `subprocess.TimeoutExpired` and verify graceful timeout response + `_TEST_RUN_LOCK` release.
   - Happy-path `200` HTTP tests for `GET /api/backups/{id}/logs/raw` (and `404` when absent), `GET /api/logs/global`, `DELETE /api/logs/global` (verifying `log.global_delete` audit), `PUT /api/config/global` (verifying atomic save + `config.global_update` audit), and `GET /api/servers/{id}/categories` (with mocked `get_categories`).
2. **RBAC, sync-lock & `TestClient` mutation coverage (`tests/test_security_rbac.py`, `tests/test_api_curation.py`, `tests/test_api_maintenance.py`):**
   - Assert `403` for Curator/Participant/Viewer on `POST /sync`, `POST /reindex`, `POST /cancel`, and `403` for Viewer/Participant on `GET /scenes/{id}/merge-neighbors`.
   - Add HTTP `TestClient` coverage (200 + 403 + audit) for `POST /api/backups/{id}/characters/merge` and core curation mutations (`PUT /scenes/{id}`, `POST /scenes/{id}/merge`, `PUT /events/{pk}`, `POST /events/merge`, `POST /events/{pk}/split`, `PUT /writers/{id}` including `discord_user_id: null` unlink, `PUT /flagged-messages/{id}/resolve`).
   - Verify `409` `check_not_syncing` enforcement (both `"syncing"` and `"paused"`) across character/group/writer/upgrade/reindex endpoints in `tests/test_api_maintenance.py`.
   - **Dataset / Fixture Observation Note:** Record any newly discovered local dataset/fixture anomalies in `### Dataset / Fixture Issues Observed (For Follow-Up)` for future follow-up runs.

#### 4.2 Verification Gate
- `.venv\Scripts\python.exe -m compileall src tests`
- `.venv\Scripts\python.exe -m unittest discover tests` (300s timeout)
- `.venv\Scripts\python.exe tests/reset_test_backup.py`

---

### Phase 5: Manual Live Testing, Manual File Cleanup & Iterative Refinements

**Goal:** Verify live backend + frontend behavior interactively with the user, have the user manually delete retired file(s), and iterate on any polish until the user signs off to proceed to Phase 6.

#### Process & Exit Gate
- No DB upgrade of `Backups/Elysium` is needed (Schema remains v8).
- User manually deletes now-unused `src/db/migrate.py` (per Zero File Deletions rule).
- Live checks with `uvicorn src.server:app` + `cd ui && npm run dev`:
  - Visit `RunTab` as a non-InstanceAdmin `server_admin` (confirm zero `403`s on `/api/config/global`).
  - Unlink a writer's Discord User ID in `WriterEditModal` and verify it persists as `null`.
  - Test `AdminTab` **"Seed Testing Backup"** (`/api/admin/test-backup/seed`) and **"Run Python Test Suite"**.
  - Spot-check `StatusTab`, `CharactersTab`, `WritersTab`, `FlaggedMessagesTab`, `ChatSessionsTab`, and `EventsTab` to verify zero regressions from dead-endpoint/client cleanup.
- Main agent implements any requested refinements directly, running targeted tests + `tests/reset_test_backup.py` before commits.
- **Exit Gate:** Proceed to Phase 6 (`initiative-docs`) only when the user explicitly confirms manual testing and refinements are complete.

---

### Phase 6: Full Validation & Canonical Documentation Update

**Goal:** Run the full validation suite cleanly after the final code edit and update canonical documentation in `docs/` (`initiative-docs`).

#### Tasks
1. Run full validation suite (`docs/testing.md`):
   - `.venv\Scripts\python.exe -m compileall src tests`
   - `.venv\Scripts\python.exe -m unittest discover tests` (300s timeout)
   - `npm --prefix ui run build`
   - `npm --prefix ui run lint`
   - `.venv\Scripts\python.exe tests/reset_test_backup.py`
2. Update canonical docs (`docs/testing.md`, `docs/backend.md`, `docs/frontend.md`) strictly following `docs/README.md` §4:
   - Remove mentions of deleted endpoints (`/run`, `/logs/stream` SSE, legacy message-override routes, `src/db/migrate.py`) and update **"Migrate Testing Backup"** -> **"Seed Testing Backup"**.
   - Update `docs/testing.md` with the new domain-prefixed test suite layout, targeted slice commands (`test_api_*.py`, `test_security_*.py`, `test_db_*.py`, `test_pipeline_*.py`), and consolidated `tests/test_env.py` harness.

---

## 4. Progress & Revision Log

| Phase | Implementer | Reviewer | Test Run Summary | `reset_test_backup.py` Run? | Commit Hash | Notes |
|---|---|---|---|---|---|---|
| **Plan & Preflight** | Main Agent + User | User Approved | `compileall` + `npm run build` passed | N/A | — | Graduated to active working doc on `test-api-cleanup` |
| **Phase 1** | `phase1-impl` | `phase1-review` (APPROVED) | `compileall` OK; `unittest` (`test_api_endpoints`, `test_curation_endpoints`): 93 OK; `npm run build` + `npm run lint` OK | Yes | Committed (`7e21a42`) | Writer unlink, sync/paused guards, `/admin/tests/run` timeout, `RunTab` RBAC & UI contract fixes |
| **Phase 2** | `phase2-impl` | `phase2-review` (APPROVED) | `compileall`, `npm run build`, `npm run lint` OK; `unittest discover tests`: 263 OK, 1 deferred pre-existing error (`test_get_backup_path_resolution`) | Yes | Committed (`3646a20`) | Removed dead routes/UI client code, `/test-backup/migrate` -> `/seed`, severed `deprecated.migrate` & `db.migrate` test coupling |
| **Phase 3** | `phase3-impl` | `phase3-review` (APPROVED) | `compileall` OK; slices (`db`:48, `api`:90, `security`:61, `pipeline`:38) OK; `unittest discover tests`: 262 OK (1 skipped), 0 `db.migrate` warnings | Yes | Committed (`1421d42`) | Consolidated `tests/test_env.py`, 10 `git mv` renames, splits (`test_api_maintenance.py`, `test_pipeline_extractor.py`), modernized fixtures & logged dataset anomalies |
| **Phase 4** | `phase4-impl` | `phase4-review` (APPROVED) | `compileall` OK; `unittest discover tests`: 270 OK (1 skipped) | Yes | Committed (`8ddb32e`) | Added HTTP `TestClient` tests for `/cancel`, `/tests/run` timeout, `/logs/*`, `/config/global`, `/categories`, RBAC `403`s, curation mutations & `409` sync locks |
| **Phase 5b** | Main Agent | User Requested | `compileall` OK; `test_db_models` (39 OK, 1 skipped); `test_api_*.py` (96 OK in 71.127s vs 144.190s) | Yes | Committed (`b5ca65f`) | Content-fingerprinted SQLite snapshot cache in `seed_test_backup()` (`socrates_seed_sqlite_cache`) |
| **Phase 5c** | Main Agent | User Requested | `compileall` OK; `test_pipeline_*.py` (38 OK in 72.483s); `unittest discover tests`: 272 OK in 152.669s (1 skipped, down from 319.251s) | Yes | Committed (`73e152d`) | Added `time_fn` to `AsyncTokenBucket`/`DiscordExtractor` + `virtual_discord_clock()` in `tests/test_env.py` for pipeline `MockTransport` tests |
| **Phase 6** | Main Agent (`initiative-docs`) | Pending User Commit | `compileall` OK; `unittest discover tests`: 272 OK in 97.093s (1 skipped); `npm run build` + `npm run lint` OK | Yes | Uncommitted | Updated `docs/testing.md`, `docs/backend.md`, and `docs/security.md` with final shipped state |
| **Phase 6a** | Main Agent | User Requested | `compileall` OK; `test_security_auth` + `test_security_audit` (30 OK); `npm run build` + `npm run lint` OK | Yes | Uncommitted | Converted `POST /api/admin/tests/run` to `202` background worker + `GET /api/admin/tests/status` polling in `AdminTab.tsx` to avoid Firebase 60s `502` |

### Phase 1 Implementation Summary
- **Writer `discord_user_id` unlink fix (`src/server.py`, `src/db/curation_service.py`):** Inspected `req.model_fields_set` in `update_writer` and added `clear_discord_user_id: bool = False` to `curation_service.update_writer` so sending `{"discord_user_id": null}` unlinks `writer.discord_user_id = None`, omitting it leaves the link unchanged, and Participant self-edits cannot clear `discord_user_id`.
- **`RunTab.tsx` global config RBAC fix (`ui/src/App.tsx`, `ui/src/components/RunTab.tsx`):** Passed `user` into `RunTab` and gated `api.getGlobalConfig()` strictly on `user?.is_instance_admin === true`.
- **Sync & paused guards (`src/server.py`):** Added `check_not_syncing(backup_id, base_path)` + `ConflictError -> 409` handling to `/characters/merge`, `/characters/nest`, `/characters/{char_id}/unnest`, `PUT /characters/{char_id}`, `PUT /characters/{char_id}/assign-writer`, `/groups` (`POST`/`PUT`/`DELETE`), `/writers` (`POST`/`PUT`/`DELETE`), and `POST /backups/{backup_id}/upgrade` (before `_release_db_locks()`), and updated `POST /backups/{backup_id}/reindex` to reject `"paused"` in addition to `"syncing"`.
- **`POST /api/admin/tests/run` timeout hardening (`src/server.py`):** Added `timeout=300` to `subprocess.run(...)` and handled `subprocess.TimeoutExpired` with `_release_db_locks()`, error audit logging, and a `504` structured JSON response while releasing `_TEST_RUN_LOCK` in `finally`.
- **Minor API consistency fixes (`src/server.py`):** Required `min_role="curator"` on `GET /scenes/{scene_id}/merge-neighbors`; added `SceneManager.clear_cache(backup_id)` to `resolve_scene_issue`, `reopen_scene_issue`, and `create_manual_scene_split`; replaced direct `backup_config.json` reading in `_validate_full_mode_json_files` with `config_service.load_backup_config_dict()`; normalized optional `Query(...)` sentinels in `get_scene_issues`, `get_flagged_messages`, `get_backup_audit_logs`, and `get_global_audit_logs`.
- **Frontend contract alignment (`ui/src/api.ts`, `ui/src/types.ts`, `ui/src/components/BackupForm.tsx`, `ui/src/components/scenes/ScenesFilter.tsx`, `ui/src/components/ChatSessionsTab.tsx`, `ui/src/components/EventsTab.tsx`):** Fixed return types of `createGroup`, `updateWriter`, `updateCharacter`, and `getServerCategories`; simplified `BackupForm.tsx` category mapping; removed the ignored `types` query param from `ChatSessionsTab.tsx` and `EventsTab.tsx` (making `typesFilter`/`setTypesFilter` optional in `ScenesFilter.tsx`); removed secret keys (`data_dir`, `discord_token`, `client_id`, `client_secret`, `redirect_uri`) from `GlobalConfig` in `ui/src/types.ts`.
- **Verification:**
  - `.venv\Scripts\python.exe -m compileall src tests` — exited 0.
  - `.venv\Scripts\python.exe -m unittest tests/test_api_endpoints.py tests/test_curation_endpoints.py` — `Ran 93 tests in 103.229s`, `OK`.
  - `npm.cmd --prefix ui run build` — `✓ built in 3.34s` (0 errors).
  - `npm.cmd --prefix ui run lint` — 0 errors (2 pre-existing TanStack Virtual warnings).

### Phase 2 Implementation Summary
- **Dead API routes & helpers removed (`src/server.py`, `src/db/curation_service.py`, `src/db/character_service.py`, `ui/src/api.ts`, `ui/src/types.ts`, `ui/src/components/StatusTab.tsx`):** Removed `POST /api/backups/{id}/run`, `GET /api/backups/{id}/logs/stream` (+ `_SSE_ACTIVE_STREAMS*`), `POST /flagged-messages/{id}/promote`, `GET/DELETE /message-overrides*`, `GET /characters/unassigned-writers`, `GET /writers`, unused supporting helpers/models, duplicate `api.fetchEvents`, unused client methods/types, and the unreachable `getWriters()` fallback in `StatusTab.tsx`.
- **Test-backup migrate -> seed rename (`src/server.py`, `ui/src/api.ts`, `ui/src/components/AdminTab.tsx`):** Renamed `POST /api/admin/test-backup/migrate` to `POST /api/admin/test-backup/seed` (`seed_testing_backup`, audit action `admin.test_backup_seed`), fixed the stale `"not found in backups_index.json"` message, and updated `api.seedTestingBackup` + `AdminTab.tsx` (**"Seed Testing Backup"**).
- **Severed `deprecated.migrate` & `db.migrate` coupling (`src/db/test_backup_service.py`, `tests/seed_test_backup.py`, `tests/*.py`):** Moved `cluster_writers`, `extract_group_names`, and `migrate_channels` into `src/db/test_backup_service.py`; updated `tests/seed_test_backup.py` and migrated all test imports off `db.migrate` onto `seed_test_backup` while leaving `src/db/migrate.py` untouched on disk for Phase 5 manual deletion.
- **Updated tests (`tests/test_api_endpoints.py`, `tests/test_curation_endpoints.py`, `tests/test_pipeline_integration.py`, `tests/test_scene_curation.py`, `tests/test_upgrade_and_schema_endpoints.py`, `tests/test_security_phase1.py`, `tests/test_security_phase2.py`, `tests/test_security_phase4.py`):** Removed tests for deleted routes and updated `/api/admin/test-backup/migrate` references to `/seed`.

### Phase 3 Implementation Summary
- **Shared harness & fixture consolidation (`tests/test_env.py`, `tests/test_security_*.py`):** Consolidated `make_test_client`, `make_jwt`, `session_cookie`, `STRONG_TEST_SECRET`, `INSTANCE_ADMIN_DISCORD_ID`, `DEFAULT_TEST_CSRF`, and `MockDiscordGuild` in `tests/test_env.py`; updated `has_local_live_backup_fixture()` to require `backup.sqlite` inside `Backups/Elysium` and `Backups/el_meu_server`; removed duplicate `_WakeSelector`/`_TestEventLoop`/`_session_cookie`/`_cookie_for` helpers and `test_security_phase*` imports across all test modules, and removed `TESTS_DIR` `sys.path` mutation in `tests/test_security_headers.py`.
- **Focused splits (`tests/test_api_maintenance.py`, `tests/test_pipeline_extractor.py`, `tests/test_import_curation.py`):** Split maintenance, unresolved manual delete, sync-lock guard, and maintenance RBAC/audit tests into `tests/test_api_maintenance.py`; split `DiscordExtractor` unit/`MockTransport`/telemetry/role-cache and `offline_service.scan_local_json_folder_to_db` tests into `tests/test_pipeline_extractor.py`; moved `TestSelectiveImportEndpoints` into `tests/test_import_curation.py` and switched it to `MockDiscordGuild`.
- **Cleanup, modernization & relocations (`tests/test_pipeline_sync.py`, `tests/test_api_core.py`, `tests/test_api_curation.py`, `tests/test_db_models.py`, `tests/test_db_upgrades.py`, `tests/test_indexing_rules.py`, `tests/test_security_rbac.py`, `tests/test_security_hardening.py`, `tests/test_security_audit.py`, `tests/test_security_headers.py`, `tests/seed_test_backup.py`):** Removed `test_07_inject_category_events` (+ `deprecated.inject_category` import) and `test_01_migration_json_to_sqlite`; eliminated the redundant second `index_scenes()` pass in `TestSessionsEndpoint.setUpClass`; removed unused `Scope` / `Base` imports; updated stale v5/v6/v7 names and docstrings to v8/current; migrated legacy flat `backup_config.json` fixtures in RBAC/hardening tests to SQLite (`BackupRbacEntryModel`); relocated `test_dev_login_*` (`test_security_auth.py`), `test_16_schema_upgrade_v1_to_v2_migration` (`test_db_upgrades.py`), and `test_reason_filter_count_badges` (`test_api_curation.py`); renamed all `TestPhase*` classes to domain names; removed brittle raw `.tsx` source grepping (`test_rbac_helpers_and_ui_guards_present`) in `test_security_headers.py`.
- **Verification (`compileall`, slices, full suite):** `compileall src tests` passed; `test_db_*.py` ran 48 tests OK (`skipped=1` live `el_meu_server` fixture skip); `test_api_*.py` ran 90 tests OK; `test_security_*.py` ran 61 tests OK; `test_pipeline_*.py` ran 38 tests OK; full `unittest discover tests` ran 262 tests OK (`skipped=1`), exit 0, with zero `db.migrate` `DeprecationWarning`s.

### Phase 4 Implementation Summary
- **Operational & admin HTTP route coverage (`tests/test_api_core.py`, `tests/test_security_auth.py`):** Added `TestOperationalAndAdminRoutesHTTP` in `tests/test_api_core.py` covering `POST /api/backups/{id}/cancel` with a mocked `active_processes` handle (verifying signal dispatch and `active_process_canceled=True` audit metadata), `GET /api/backups/{id}/logs/raw` (`200` and `404` when absent), `GET /api/logs/global`, `DELETE /api/logs/global` (`log.global_delete` audit), `PUT /api/config/global` (`t.save_json_atomic` + `config.global_update` audit), and `GET /api/servers/{id}/categories` (mocked `get_categories`). Added `test_run_python_tests_timeout_returns_504_and_releases_lock` in `tests/test_security_auth.py` verifying `504` structured timeout response, ANSI-cleaned partial output, `_TEST_RUN_LOCK` release, and `admin.tests_run` error audit on `subprocess.TimeoutExpired`.
- **RBAC, curation HTTP & sync-lock coverage (`tests/test_security_rbac.py`, `tests/test_api_curation.py`, `tests/test_api_maintenance.py`):** Added `test_sync_reindex_cancel_and_merge_neighbors_rbac` in `tests/test_security_rbac.py` asserting `403` for `curator`/`participant`/`viewer` on `POST /sync`, `POST /reindex`, and `POST /cancel`, plus `403` for `viewer`/`participant` and `200` for `curator` on `GET /scenes/{id}/merge-neighbors`. Added `TestCurationMutationsHTTP` in `tests/test_api_curation.py` exercising `200`, `403`, and `audit.sqlite` recording across `POST /characters/merge`, `PUT /scenes/{id}`, `POST /scenes/{id}/merge`, `PUT /events/{pk}`, `POST /events/merge`, `POST /events/{pk}/split`, `PUT /writers/{id}` (including `discord_user_id: null` unlink and participant clear-protection), and `PUT /flagged-messages/{id}/resolve`. Expanded `TestMaintenanceAndDeleteEndpoints.test_newly_guarded_endpoints_and_reindex_return_409_when_syncing_or_paused` in `tests/test_api_maintenance.py` to also cover `writers/link-suggestions/accept-all`, `writers/create-from-discord-users`, scenes, and events under both `"syncing"` and `"paused"`.
- **Verification (`compileall` + full suite):** `.venv\Scripts\python.exe -m compileall src tests` exited `0`; `.venv\Scripts\python.exe -m unittest discover tests` ran `270 tests in 291.503s` (`OK`, `skipped=1` live `el_meu_server` fixture skip), exit `0`.

### Phase 5 Refinements
- **Hardened `stage_tmp_test_data_root()` fixture cache (`src/db/test_backup_service.py`, `tests/test_db_models.py`):** Fixed the bug where a partial or stale `%TEMP%/socrates_test_fixture_cache/clean_<digest>` directory (e.g., having `Info/` without `backup_config.json` or `Info/backup_info.json`, or stale contents after `Elysium-sql-tests-clean` edits) passed the `(backup_config.json or Info)` check and caused `POST /api/admin/tests/run` ("Run Python Test Suite") to fail with `Missing backup_info.json` / `FileNotFoundError`. Added `_compute_dir_fingerprint()`, atomic staging + `.cache_complete` marker validation, and `TestStageTmpTestDataRoot` regression coverage.
- **Raised `POST /api/admin/tests/run` timeout to 400s (`src/server.py`, `tests/test_security_auth.py`):** Increased `subprocess.run(..., timeout=400)`, timeout message, audit metadata (`timeout: 400`), and `test_run_python_tests_timeout_returns_504_and_releases_lock` to accommodate the expanded 270-test suite.
- **Verification:** `compileall src tests` exit `0`; `unittest tests/test_db_models.py tests/test_security_auth.py` ran 60 tests (`OK`, `skipped=1`); verified real `stage_tmp_test_data_root()` heals the local temp cache (`True True`); `reset_test_backup.py` succeeded.

### Phase 5b: SQLite Snapshot Caching
- **Pre-seeded SQLite snapshot cache (`src/db/test_backup_service.py`):** Added `_compute_dir_content_fingerprint()`, `_compute_seed_cache_key()`, `_try_restore_seeded_sqlite_cache()`, and `_save_seeded_sqlite_cache()` to `seed_test_backup()` (when `skip_snapshots=True`). On cache miss, `seed_test_backup()` checkpoints WAL and atomically saves `backup.sqlite`, `skeletons.sqlite`, `metrics.json`, and `.seed_complete` under `%TEMP%/socrates_seed_sqlite_cache/seed_<key>`; on repeat calls with matching fixture content, it restores the `.sqlite` files directly in milliseconds instead of re-parsing JSONs and re-running `index_scenes()`.
- **Regression test (`tests/test_db_models.py`):** Added `TestSeedTestBackupSqliteCache.test_seed_test_backup_uses_sqlite_snapshot_cache_on_repeat_calls` verifying cache hits skip `index_scenes()` and fixture edits invalidate the cache key.
- **Verification:** `compileall src tests` exit `0`; `unittest tests/test_db_models.py` (`Ran 39 tests in 9.252s`, `OK`, `skipped=1`); `unittest discover -s tests -p "test_api_*.py"` (`Ran 96 tests in 71.127s`, `OK` — down from `144.190s`); `reset_test_backup.py` succeeded.

### Phase 5c: Virtual Discord Clock & Fast Sleep in Pipeline Tests
- **Virtual clock injection (`src/discord_extractor.py`, `tests/test_env.py`):** Added `time_fn` parameter to `AsyncTokenBucket` and `DiscordExtractor` (defaulting to `time.monotonic`) so all rate-limit/retry timestamps use `self._time_fn()`. Added `virtual_discord_clock()` in `tests/test_env.py` to inject a per-extractor virtual clock + zero-delay `asyncio.sleep(0)` (`clock += max(seconds, 1e-6)`) whenever `sleep_fn` and `time_fn` are omitted.
- **Pipeline suite wiring (`tests/test_pipeline_extractor.py`, `tests/test_pipeline_sync.py`):** Enabled `virtual_discord_clock()` via `setUpModule`/`tearDownModule` and removed the `_no_sleep` spin override in `test_rate_limit_and_retry_summary_telemetry`.
- **Verification:** `compileall src tests` exit `0`; `test_pipeline_*.py` (`Ran 38 tests in 72.483s`, `OK`); full `unittest discover tests` (`Ran 272 tests in 152.669s`, `OK`, `skipped=1` — down from `319.251s`); `reset_test_backup.py` succeeded.

### Phase 6a: Asynchronous Test Runner & Status Polling
- **Backend (`src/server.py`):** Converted `POST /api/admin/tests/run` (`status_code=202`) to launch `_execute_python_test_suite_worker()` in a daemon thread and return immediately (`status="running"`), avoiding Firebase Hosting's 60s `502` rewrite timeout. Scoped the UI-triggered runner to the fast DB & security smoke slices (`test_db_*.py`, `test_security_*.py`) with `PYTHONUNBUFFERED=1`, added `GET /api/admin/tests/status` (`require_instance_admin`) backed by `_TEST_RUN_STATE` / `_TEST_RUN_STATE_LOCK`, and released `_TEST_RUN_LOCK` before transitioning `_TEST_RUN_STATE` out of `"running"`.
- **Frontend (`ui/src/types.ts`, `ui/src/api.ts`, `ui/src/components/AdminTab.tsx`):** Updated `AdminTestActionResponse`, added `api.getPythonTestsStatus()`, and updated `AdminTab.tsx` to poll `/api/admin/tests/status` every `2s` (resuming on mount if a run is already in progress) and display the full `unittest` output upon completion.
- **Tests & Verification (`tests/test_security_auth.py`, `tests/test_security_audit.py`):** Updated `/api/admin/tests/run` assertions to `202` + status polling and added `GET /api/admin/tests/status` `401`/`403` coverage. `compileall src tests` exit `0`; `unittest tests/test_security_auth.py tests/test_security_audit.py` (`Ran 30 tests in 4.573s`, `OK`); `npm.cmd --prefix ui run build` (`✓ built in 2.79s`); `npm.cmd --prefix ui run lint` (`0` errors); `reset_test_backup.py` succeeded.

### Dataset / Fixture Issues Observed (For Follow-Up)
- `Backups/el_meu_server/` exists locally as an empty directory (no `backup.sqlite`), causing `has_local_live_backup_fixture()` to return `True` while `t.get_backups_index()` omits `"1789899843"` (`test_db_models.py::test_get_backup_path_resolution`). Guarded via SQLite-file check in Phase 3; local `el_meu_server` backup fixture remains empty on disk.
- `Backups/Elysium-sql-tests-clean/Data/_scenes.json` (legacy list-shaped artifact) caused 12 errors in `test_pipeline_integration.py`; manually removed by the user during Phase 2.
- `Backups/Elysium-sql-tests-clean/Info/character_list.json` only includes the 20 RP characters and omits the 18 `chatroom` Tupper characters (IDs `139`–`156`, such as `Headmaster NPC.` and `Yui Komori`). Running `seed_test_backup("1791895360", include_scenes=True)` indexes scenes before `assign_ids()` creates those characters, leaving `SceneParticipantModel` for session 0 missing positions `0`–`1`. Worked around cleanly in `TestSessionsEndpoint.setUpClass` by passing `include_scenes=False` and running `assign_ids()` + `index_scenes()` once.
