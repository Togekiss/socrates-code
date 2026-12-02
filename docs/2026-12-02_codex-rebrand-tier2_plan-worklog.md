# Implementation Plan: "Backup" → "Codex" Rebrand — Tier 2

> **Branch:** `codex-rebrand` | **Started:** `2026-12-02` | **Status:** Active Working Document (do not edit canonical `docs/*.md` until Phase `N`)

---

## 1. Goals & Architectural Summary

Following the completed Tier 1 user-facing rebrand (`docs/old_working_files/2026-12-02_codex-rebrand-tier1_plan-worklog.md`), Tier 2 eliminates the remaining high-friction developer, API, and UI-adjacent terminology ambiguities while **preserving** the stable backend domain/storage layer (`BackupContext`, `ServerBackup`, `Backups/`, `backup.sqlite`, and DB schemas).

1. **Eliminate `"backup"` as a Verb (`src/backup_server.py` → `src/sync_server.py`):**
   - Rename `src/backup_server.py` to `src/sync_server.py` and its primary entry point `backup_server(...)` to `sync_server(...)`.
   - Removes the longstanding confusion between `src/backup_server.py` (verb: *sync/back up a Discord server*) and `src/models/server_backup.py` (noun: *a workspace model*), and aligns with the module's actual role (*Unified Resumable Per-Channel Atomic Sync Orchestrator*) and `tests/test_pipeline_sync.py`.
2. **REST API Direct Cutover (`/api/backups/...` → `/api/codices/...`):**
   - Because Socrates is unreleased and has no external API consumers, perform a **direct cutover** of all `/api/backups/...` endpoints in `src/server.py`, `ui/src/api.ts`, and `tests/` to `/api/codices/...` without maintaining deprecated `/api/backups/...` aliases.
   - Keep JSON payload keys (`backup_id`, `backup_name`, `storage_mode`, etc.) and backend Python handler parameter names untouched to avoid unnecessary serialization/schema churn.
3. **Frontend Structure, Components & Types (`ui/src/`):**
   - Rename `ui/src/features/backup/` → `ui/src/features/codex/` and align component/hook filenames (`BackupForm.tsx` → `CodexForm.tsx`, `BackupStatusGuard.tsx` → `CodexStatusGuard.tsx`, `useBackupStatusGuard.ts` → `useCodexStatusGuard.ts`, etc.) and exported TypeScript interfaces in `ui/src/types.ts`.
   - **Boundary:** Stop at filenames, component/hook names, and exported types; do **not** churn local `backupName` / `selectedBackup` variables across 40+ files or rename `socrates_selected_backup` in `sessionStorage`.
4. **User-Visible Audit & Log Display Polish:**
   - Update remaining user-visible `"Backup"` labels in `ui/src/components/shared/AuditLogViewer.tsx` (e.g., `<th>Backup</th>` → `<th>Codex</th>`) and user-facing `t.log(...)` prose rendered in `LogConsole.tsx`.
   - **Invariant:** Do **not** alter stored audit `action` keys (e.g., `backup.archive`), `audit.sqlite` schemas, or `backup_id` column names so historical audit rows remain valid.
5. **Explicit Non-Goals (Permanently Out of Scope for Tier 2):**
   - Backend domain models (`BackupContext`, `ServerBackup`), service parameters (`backup_id`, `backup_path`), disk paths (`Backups/`, `backup.sqlite`, `backup_config.json`), DB schemas (`src/db/models.py`, `src/db/upgrade.py`), and test fixture scripts (`tests/reset_test_backup.py`, `tests/seed_test_backup.py`).
   - **No DB Schema Changes:** No `src/db/upgrade.py` migration is required in Phase 4 (`N-1`).

---

## 2. Phase Overview

| Phase | Title | Target Files | Status |
|---|---|---|---|
| **Phase 1** | Backend Verb Cleanup (`backup_server.py` → `sync_server.py`) | `src/sync_server.py` (renamed from `src/backup_server.py`), `src/server.py`, `src/index_scenes.py`, `tests/test_api_core.py`, `tests/test_import_curation.py`, `tests/test_pipeline_extractor.py`, `tests/test_pipeline_sync.py`, `tests/test_security_hardening.py` | `done` |
| **Phase 2** | REST API Cutover (`/api/backups/...` → `/api/codices/...`) | `src/server.py`, `ui/src/api.ts`, `tests/test_api_*.py`, `tests/test_security_*.py`, `tests/test_import_curation.py`, `tests/test_db_upgrades.py` | `done` |
| **Phase 3** | Frontend Structure, Types & Audit/Log Display Polish | `ui/src/features/codex/*` (renamed from `ui/src/features/backup/*`), `ui/src/components/layout/CodexStatusGuard.tsx`, `ui/src/hooks/useCodexStatusGuard.ts`, `ui/src/types.ts`, `ui/src/components/shared/AuditLogViewer.tsx`, `ui/src/**` (imports), `src/sync_server.py` / `src/server.py` (`t.log` prose) | `done` |
| **Phase 4 (`N-1`)** | Manual Live Testing & Iterative Refinements | Interactive UI, DevTools Network tab, `AuditLogViewer`, `LogConsole`, and sync execution (no DB upgrade required) | `done` |
| **Phase 5 (`N`)** | Full Validation & Canonical Documentation Update | `src/`, `ui/`, `tests/`, `docs/*.md`, `README.md` | `done` |

---

## 3. Detailed Phase Specifications

### Phase 1: Backend Verb Cleanup (`backup_server.py` → `sync_server.py`)

**Goal:** Remove `"backup"` as a verb by renaming `src/backup_server.py` to `src/sync_server.py` and `backup_server(...)` to `sync_server(...)`, updating all callers and tests.

#### 1.1 Implementation Tasks
1. **Rename Module & Entry Point (`src/backup_server.py` → `src/sync_server.py`):**
   - Move `src/backup_server.py` → `src/sync_server.py` via `git mv`.
   - Rename `def backup_server(...)` → `def sync_server(...)` and update internal self-references (e.g., error string `"Cannot run sync_server without backup_path or backup_id."`, `if __name__ == "__main__":` call, and CLI description).
2. **Update Backend Callers (`src/server.py`, `src/index_scenes.py`):**
   - Update imports, subprocess script allowlists/invocations (`"sync_server.py"`), and comments/docstrings referencing `backup_server.py`.
3. **Update Tests (`tests/`):**
   - Update imports, monkeypatches, and subprocess script assertions in `tests/test_api_core.py`, `tests/test_import_curation.py`, `tests/test_pipeline_extractor.py`, `tests/test_pipeline_sync.py`, and `tests/test_security_hardening.py`.

#### 1.2 Verification Gate
- `git grep -n backup_server -- src/ tests/` returns 0 matches.
- `.venv\Scripts\python.exe -m compileall src tests`
- `.venv\Scripts\python.exe -m unittest tests/test_api_core.py tests/test_import_curation.py tests/test_pipeline_extractor.py tests/test_pipeline_sync.py tests/test_security_hardening.py` (set `NotificationTimeoutSeconds: 300`; never wrap with shell `timeout`).
- `.venv\Scripts\python.exe tests/reset_test_backup.py`

---

### Phase 2: REST API Cutover (`/api/backups/...` → `/api/codices/...`)

**Goal:** Perform a clean, direct cutover of all `/api/backups/...` HTTP endpoints to `/api/codices/...` across backend, frontend client, and tests.

#### 2.1 Implementation Tasks
1. **Backend Routes (`src/server.py`):**
   - Update all 61 `/api/backups` and `/api/backups/{backup_id}/...` route decorators to `/api/codices` and `/api/codices/{backup_id}/...`.
   - Audit any middleware, RBAC path extractors, or OpenAPI tags in `src/server.py` and `src/rbac.py` that inspect `/api/backups` prefixes.
   - Keep JSON request/response payload keys (`backup_id`, `backup_name`, etc.) and Python handler names unchanged.
2. **Frontend API Client (`ui/src/api.ts`):**
   - Update all `/api/backups` URL strings to `/api/codices`.
3. **Test Suites (`tests/`):**
   - Update all `/api/backups` endpoint URLs across `tests/test_api_core.py`, `tests/test_api_curation.py`, `tests/test_api_maintenance.py`, `tests/test_db_upgrades.py`, `tests/test_import_curation.py`, `tests/test_security_audit.py`, `tests/test_security_auth.py`, `tests/test_security_hardening.py`, `tests/test_security_headers.py`, and `tests/test_security_rbac.py`.

#### 2.2 Verification Gate
- `git grep -n "/api/backups" -- src/ ui/src/ tests/` returns 0 matches.
- `.venv\Scripts\python.exe -m compileall src tests`
- `.venv\Scripts\python.exe -m unittest tests/test_api_core.py tests/test_api_curation.py tests/test_api_maintenance.py tests/test_security_audit.py tests/test_security_auth.py tests/test_security_hardening.py tests/test_security_headers.py tests/test_security_rbac.py tests/test_import_curation.py tests/test_db_upgrades.py` (`NotificationTimeoutSeconds: 300`).
- `npm.cmd --prefix ui run build` (0 errors) and `npm.cmd --prefix ui run lint` (0 errors).
- `.venv\Scripts\python.exe tests/reset_test_backup.py`

---

### Phase 3: Frontend Structure, Types & Audit/Log Display Polish

**Goal:** Align frontend feature directories, component/hook filenames, and exported TS types with `Codex`, and polish remaining user-visible `"Backup"` labels in `AuditLogViewer` and `LogConsole` output.

#### 3.1 Implementation Tasks
1. **Frontend Directory & File Renames (`ui/src/`):**
   - Move `ui/src/features/backup/` → `ui/src/features/codex/` via `git mv`, renaming:
     - `ArchiveBackupModal.tsx` → `ArchiveCodexModal.tsx`
     - `BackupCategorySelector.tsx` → `CodexCategorySelector.tsx`
     - `BackupForm.tsx` → `CodexForm.tsx`
     - `BackupFormModal.tsx` → `CodexFormModal.tsx`
     - `NewBackupTab.tsx` → `NewCodexTab.tsx`
     - `RunTab.tsx` (kept as `RunTab.tsx` inside `ui/src/features/codex/`)
   - Move `ui/src/components/layout/BackupStatusGuard.tsx` → `ui/src/components/layout/CodexStatusGuard.tsx`.
   - Move `ui/src/hooks/useBackupStatusGuard.ts` → `ui/src/hooks/useCodexStatusGuard.ts`.
   - Rename exported component, hook, and interface names in those files and in `ui/src/types.ts`, updating all imports across `ui/src/`.
   - **Keep untouched:** `socrates_selected_backup` `sessionStorage` key, `AdminTab.tsx` testing-backup fixture controls, and local `backupName` / `selectedBackup` props/state variables outside the renamed files.
2. **User-Visible Audit & Log Display Polish:**
   - `ui/src/components/shared/AuditLogViewer.tsx`: Update `<th>Backup</th>` → `<th>Codex</th>` (and any other user-visible display labels) while keeping `entry.backup_id`, stored `action` strings, and `audit.sqlite` schema untouched.
   - `src/sync_server.py` (and key `src/server.py` / `src/index_scenes.py` pipeline banners): Polish user-facing `t.log(...)` messages shown in `LogConsole.tsx` (e.g., `"# Syncing server backup '{b_id}'... #"` → `"# Syncing Codex '{b_id}'... #"`), preserving technical paths and `"Backupless"` mode names.

#### 3.2 Verification Gate
- `npm.cmd --prefix ui run build` (0 errors).
- `npm.cmd --prefix ui run lint` (0 errors).
- `.venv\Scripts\python.exe -m compileall src tests`
- `.venv\Scripts\python.exe tests/reset_test_backup.py`

---

### Phase 4 (`N-1`): Manual Live Testing & Iterative Refinements

**Goal:** Verify live backend + frontend behavior interactively with the user (no DB schema upgrade required), and iterate on any regressions or polish until the user signs off to proceed to Phase 5.

#### Process & Exit Gate
- Spot-check browser DevTools Network tab to confirm requests hit `/api/codices/...` cleanly with no 404s.
- Spot-check `AuditLogViewer` (`Codex` column header) and `LogConsole` output during a sync/maintenance run via `sync_server.py`.
- Main agent implements requested fixes directly with the user as reviewer.
- Run targeted verification + `.venv\Scripts\python.exe tests/reset_test_backup.py` before commits; log refinements in Section 4.
- **Exit Gate:** Proceed to Phase 5 (`initiative-docs`) only when the user explicitly confirms manual testing and refinements are complete.

---

### Phase 5 (`N`): Full Validation & Canonical Documentation Update

**Goal:** Run the full validation suite cleanly after the final code edit and update canonical documentation in `docs/` and `README.md` (`initiative-docs`).

#### Tasks
1. **Full Validation Suite (`docs/testing.md`):**
   - `.venv\Scripts\python.exe -m compileall src tests`
   - `.venv\Scripts\python.exe -m unittest discover tests` (`NotificationTimeoutSeconds: 300`)
   - `npm.cmd --prefix ui run build`
   - `npm.cmd --prefix ui run lint`
   - `.venv\Scripts\python.exe tests/reset_test_backup.py`
2. **Canonical Documentation Update (`docs/*.md` & `README.md` — per `docs/README.md` §4):**
   - Update `docs/README.md` and `README.md` Terminology Convention boxes: remove the `src/backup_server.py` verb caveat, update API examples to `/api/codices/...`, and update `src/sync_server.py` references.
   - Update `docs/frontend.md` file paths (`ui/src/features/codex/...`, `CodexStatusGuard.tsx`, `useCodexStatusGuard.ts`) and `/api/codices/...` references.
   - Update `docs/backend.md`, `docs/pipeline_and_indexing.md`, `docs/security.md`, `docs/invariants.md`, `docs/deployment_and_ops.md`, and `docs/testing.md` for `src/sync_server.py` and `/api/codices/...`.

---

## 4. Progress & Revision Log

| Phase | Implementer | Reviewer | Test Run Summary | `reset_test_backup.py` Run? | Commit Hash | Notes |
|---|---|---|---|---|---|---|
| **Plan & Preflight** | Main Agent + User | User Approved | `compileall` & `ui` build verified | N/A | `339738c` | Graduated Tier 2 working doc on `codex-rebrand` |
| **Phase 1** | `phase1-impl` | `phase1-review` (APPROVED) | `compileall` OK; 58/58 (`test_import_curation`, `test_pipeline_extractor`, `test_pipeline_sync`, `test_security_hardening`) + 8/8 edited `test_api_core` targets OK | Yes (`exit 0`) | `eb1e540` | `src/backup_server.py` → `src/sync_server.py` (`sync_server`) |
| **Phase 2** | `phase2-impl` | `phase2-review` (APPROVED) | `compileall` OK; `ui` build & lint OK; 133/133 (9 backend suites) + 43/44 `test_api_core` (pre-existing `test_admin_run_python_tests`) OK | Yes (`exit 0`) | `1b76d56` | `/api/backups/...` → `/api/codices/...` across `server.py`, `ui/src/api.ts`, and 10 test files |
| **Phase 3** | `phase3-impl` | `phase3-review` (APPROVED) | `ui` build & lint OK; `compileall` OK; 53/53 (`test_pipeline_sync`, `test_pipeline_extractor`, `test_import_curation`, `test_security_audit`) OK | Yes (`exit 0`) | `b6dc0e2` | `ui/src/features/codex/*`, `CodexStatusGuard`, `useCodexStatusGuard`, `types.ts`, `AuditLogViewer`, `t.log` prose |
| **Phase 4 (`N-1`)** | Main Agent | User | Live UI & API manual verification | N/A | — | User signed off with zero refinements needed |
| **Phase 5 (`N`)** | Main Agent | — | `compileall` OK; `ui` build & lint OK; `unittest discover tests` 270/272 passed, 1 skipped, 1 known pre-existing failure (`test_admin_run_python_tests`) | Yes (`exit 0`) | `Committed` | Updated `README.md` and 9 canonical `docs/*.md` files (`sync_server.py`, `/api/codices/...`, `ui/src/features/codex/*`, `CodexStatusGuard`, `useCodexStatusGuard`) |

### Phase 1 Implementation Summary
- **Renamed module & entrypoint:** Moved `src/backup_server.py` → `src/sync_server.py` (`git mv`), renamed `backup_server(...)` → `sync_server(...)`, updated `_ensure_backup_bootstrap` error string (`"Cannot run sync_server without backup_path or backup_id."`), CLI description (`"Socrates unified Discord sync orchestrator"`), and `__main__` calls while leaving `backup_id`, `backup_path`, `BackupContext`, and `backup.sqlite` untouched.
- **Updated backend callers:** Updated `src/index_scenes.py` (`from sync_server import is_sync_lock_held`) and `src/server.py` (`ALLOWED_STEPS["sync_server.py"]` and `run_script_in_background("sync_server.py", ...)` call sites).
- **Updated tests:** Updated imports, calls, monkeypatches, and script assertions across `tests/test_api_core.py`, `tests/test_import_curation.py`, `tests/test_pipeline_extractor.py`, `tests/test_pipeline_sync.py`, and `tests/test_security_hardening.py`.
- **Verification:** `git grep -n backup_server -- src/ tests/` returned 0 matches; `compileall src tests` passed; `test_import_curation.py` + `test_pipeline_sync.py` + `test_security_hardening.py` passed (47/47), `test_pipeline_extractor.py` passed (11/11), and all edited tests in `test_api_core.py` passed (8/8). Note: running all 5 files together hits a pre-existing failure in `tests/test_api_core.py::TestBackupConfigEndpoints::test_admin_run_python_tests` (stale synchronous `subprocess.run` mock against `2a0bd4f`'s background worker thread), whose unmocked daemon thread caused a transient `WinError 32` cleanup lock in `test_guild_members_403_fallback_and_429_rate_limit_retry` when run in the same process. `tests/reset_test_backup.py` succeeded.

### Phase 2 Implementation Summary
- **Backend route cutover (`src/server.py`):** Replaced all 61 `/api/backups` route decorators (including `/api/backups`, `/api/backups-paths`, and `/api/backups/{backup_id}/...`) with `/api/codices` (`/api/codices`, `/api/codices-paths`, `/api/codices/{backup_id}/...`). Audited `src/server.py` middleware/CSRF/headers and `src/rbac.py` (no `/api/backups` prefix checks present). Preserved JSON payload keys (`backup_id`, `backup_name`, etc.), Python handler names, and `/api/admin/test-backup/*` fixture routes.
- **Frontend API client (`ui/src/api.ts`):** Updated all 61 `${API_BASE}/backups` endpoint URLs to `${API_BASE}/codices`, leaving `ui/src/features/backup/`, component/hook names, and TS types untouched for Phase 3.
- **Test suites (`tests/`):** Updated all `/api/backups` endpoint URLs across all 10 test files (`test_api_core.py`, `test_api_curation.py`, `test_api_maintenance.py`, `test_db_upgrades.py`, `test_import_curation.py`, `test_security_audit.py`, `test_security_auth.py`, `test_security_hardening.py`, `test_security_headers.py`, `test_security_rbac.py`).
- **Verification:** `git grep -n "/api/backups" -- src/ ui/src/ tests/` and `git grep -n "/backups" -- src/ ui/src/ tests/` returned 0 matches; `compileall src tests` passed; `npm.cmd --prefix ui run build` passed (`0 errors`); `npm.cmd --prefix ui run lint` passed (`0 errors`, 1 pre-existing warning in `VirtualScrollList.tsx`); 9-file backend suite (`test_api_curation.py`, `test_api_maintenance.py`, `test_security_audit.py`, `test_security_auth.py`, `test_security_hardening.py`, `test_security_headers.py`, `test_security_rbac.py`, `test_import_curation.py`, `test_db_upgrades.py`) passed (`133 tests in 76.331s` — `OK`); `tests/test_api_core.py` ran `44 tests in 23.498s` with 43/44 passing and only the known pre-existing `TestBackupConfigEndpoints.test_admin_run_python_tests` failure; `tests/reset_test_backup.py` exited 0.

### Phase 3 Implementation Summary
- **Frontend directory, file & symbol renames (`ui/src/`):**
  - Moved `ui/src/features/backup/` → `ui/src/features/codex/` via `git mv`, renaming `ArchiveBackupModal.tsx` → `ArchiveCodexModal.tsx` (`ArchiveCodexModal`, `ArchiveCodexModalProps`), `BackupCategorySelector.tsx` → `CodexCategorySelector.tsx` (`CodexCategorySelector`), `BackupForm.tsx` → `CodexForm.tsx` (`CodexForm`), `BackupFormModal.tsx` → `CodexFormModal.tsx` (`CodexFormModal`, `CodexStorageModeModalSection`, `CodexStorageModeModalSectionProps`), and `NewBackupTab.tsx` → `NewCodexTab.tsx` (`NewCodexTab`), while keeping `RunTab.tsx` in `ui/src/features/codex/`.
  - Moved `ui/src/components/layout/BackupStatusGuard.tsx` → `ui/src/components/layout/CodexStatusGuard.tsx` (`CodexStatusGuard`) and `ui/src/hooks/useBackupStatusGuard.ts` → `ui/src/hooks/useCodexStatusGuard.ts` (`useCodexStatusGuard`, `CodexStatusGuardState`).
  - Renamed exported TypeScript domain types in `ui/src/types.ts` (`CodexRole`, `CodexStepStatus`, `CodexChannelSummary`, `CodexCategory`, `CodexInfo`, `ArchiveCodexOptions`, `ArchiveCodexResponse`, `CodexConfig`, `CodexAuditLogEntry`, `CodexAuditLogsResponse`, `TabType` `'new_codex'`) and updated all imports/usages across `ui/src/` (`App.tsx`, `api.ts`, `AppShell.tsx`, `Sidebar.tsx`, `StatusTab.tsx`, `utils/categories.ts`, `utils/rbac.ts`, and all 7 curation/scene tabs) while preserving `socrates_selected_backup`, `AdminTab.tsx` fixture controls, JSON payload keys (`backup_id`, `backup_name`, `storage_mode`), and local `backupName` / `selectedBackup` variables outside the renamed files.
- **User-visible audit & log display polish:**
  - Updated `ui/src/components/shared/AuditLogViewer.tsx` (`<th>Backup</th>` → `<th>Codex</th>`) without altering `entry.backup_id`, stored `action` strings, or `audit.sqlite` schema.
  - Polished user-facing log prose in `src/sync_server.py` (`"# Syncing Codex '{b_id}'... #"`, `"  Resuming Archive Codex (restored active_sync_mode='archive')."`), `src/index_scenes.py` (`"  The current status of the Codex is ..."`, `"  Codex is ready."`), and `src/server.py` (`t.global_log` cancel/sync/reindex/archive/create/upgrade banners and `"Database upgraded successfully for Codex {backup_id}."`), preserving `"Backupless"` mode names and disk/DB paths.
- **Verification:** `npm.cmd --prefix ui run build` passed (`✓ built in 3.93s`, 0 errors); `npm.cmd --prefix ui run lint` passed (0 errors, 1 pre-existing warning in `VirtualScrollList.tsx`); `.venv\Scripts\python.exe -m compileall src tests` exited 0; `.venv\Scripts\python.exe -m unittest tests/test_pipeline_sync.py tests/test_pipeline_extractor.py tests/test_import_curation.py` passed (`Ran 45 tests in 42.355s` — `OK`); `.venv\Scripts\python.exe tests/reset_test_backup.py` exited 0.
