# Implementation Plan: "Backup" → "Codex" (Plural: "Codices") Rebrand — Tier 1

> **Branch:** `codex-rebrand` | **Started:** `2026-12-02` | **Status:** Active Working Document (do not edit canonical `docs/*.md` until Phase 5)

---

## 1. Goals & Architectural Summary

Rebrand the user-facing concept of a Socrates workspace/package from **Backup** to **Codex** (plural: **Codices**) to reflect the platform's focus on indexing, curation, and discoverability—and to eliminate user confusion around **"Backupless" mode**.

1. **Two-Tier Hybrid Strategy:**
   - **Tier 1 (Active Scope):** User-facing UI copy, browser route (`/codices/new`), operational UI-surfaced error/status messages, and a careful terminology pass across `docs/` and `README.md` in Phase 5 (`initiative-docs`). All backend Python modules, API endpoints, database schemas, storage paths, **audit trails**, and **execution logs** remain untouched.
   - **Tier 2 (Deferred — Reassess After Tier 1):** Optional internal code/API alignment documented in Section 5 as an independent candidate backlog.
2. **Ubiquitous Language & Semantic Rules:**
   Every occurrence of `"backup"` must be triaged into one of four buckets before editing:

   | Category | Meaning | Action in Tier 1 | Examples |
   | :--- | :--- | :--- | :--- |
   | **Domain Container (Noun)** | A Socrates workspace/package containing indexed scenes, characters, writers, events, and metadata. | **Rename to `Codex` / `Codices`** in UI copy, `/codices/new` browser route, and operational UI-surfaced error messages. | *"Create New Codex"*, *"Select a Codex"*, *"Codex not found"*, `/codices/new` |
   | **Raw Discord Export / Storage Modes** | The literal `.json` message history downloaded via DCE, or the storage mode options (`Backupless`, `Full`). | **Keep `"Backupless"` and `"Full"` mode names** (clarifying Backupless copy as omitting raw Discord message backups). Rename **"Archive Backup"** → **"Archive Codex"**. | *"Backupless Mode"*, *"Full"*, *"Index this Codex without storing raw Discord message backups"*, *"Archive Codex"* |
   | **Audit Trails & Execution Logs** | Historical audit log entries, audit action keys/descriptions, and pipeline/console execution logs. | **Do NOT change in Tier 1.** Leave completely untouched. | `AuditLogViewer.tsx`, `LogConsole.tsx`, `src/db/audit_service.py`, `t.log(...)` lines |
   | **Backend / Code Identifiers, Test Fixture Controls & Technical Validators** | Python filenames, class names, DB columns, API paths, disk directories, `sessionStorage` keys, admin test-fixture controls, technical path/schema validators, or verbs. | **Do NOT rename in Tier 1.** Keep exact code names and technical diagnostics untouched. | `src/backup_server.py` (verb), `BackupContext`, `Backups/`, `/api/backups/...`, `socrates_selected_backup`, `AdminTab.tsx` *"Reset/Seed Testing Backup"* (`src/server.py` reset endpoint), `backup_id` / `Backups/<slug>` validators in `src/server.py`, `src/models/config_schemas.py`, `src/utils/path_safety.py` |

   - **Precedent:** Mirrors Discord's own convention already used in Socrates, where the UI says **"Server"** while backend code, APIs, and developer docs reference **`guild`**.
3. **Scope Notes & Invariants:**
   - **No DB Schema Changes:** Tier 1 does not alter `src/db/models.py` or `skeleton_models.py`, so no `src/db/upgrade.py` migration is required in Phase 4 (`N-1`).
   - **No Legacy Route Redirect Needed:** The app is unreleased, so `/backups/new` is replaced directly by `/codices/new` without adding a legacy redirect route.
   - **Irregular Pluralization:** Always use `CODEX_SINGULAR`, `CODEX_PLURAL`, and `pluralizeCodex(count)` (`1` → `'Codex'`, otherwise `'Codices'`) whenever counts are rendered dynamically—never `${term}s` (`"Codexs"`).

---

## 2. Phase Overview

| Phase | Title | Target Files | Status |
|---|---|---|---|
| **Phase 1** | Shared Terminology Utility, Browser Route & App Shell | `ui/src/utils/terminology.ts`, `ui/src/utils/index.ts`, `ui/src/App.tsx`, `ui/src/components/layout/AppShell.tsx`, `ui/src/components/layout/Sidebar.tsx`, `ui/src/components/layout/BackupStatusGuard.tsx`, `ui/src/hooks/useBackupStatusGuard.ts` | `done` |
| **Phase 2** | Feature Views, Contextual Guides & Full UI Sweep | `ui/src/features/backup/*`, `ui/src/features/landing/*`, `ui/src/components/layout/pageGuides.tsx`, `ui/src/features/users/UsersTab.tsx`, `ui/src/features/admin/AdminTab.tsx`, `ui/src/features/{characters,writers,scenes,scene-issues,flagged-messages}/*` | `done` |
| **Phase 3** | User-Facing Error Strings & Regression Tests | `ui/src/**` (error/toast fallbacks, `ErrorBoundary.tsx`), `src/rbac.py`, `src/server.py`, `src/db/offline_service.py`, `tests/test_api_core.py`, `tests/test_security_rbac.py` | `done` |
| **Phase 4 (`N-1`)** | Manual Live Testing & Iterative Refinements | Interactive UI & backend polish (no DB schema upgrade required) | `done` |
| **Phase 5 (`N`)** | Full Validation & Canonical Documentation Update | `src/`, `ui/`, `tests/`, `docs/*.md`, `README.md` | `done` |

---

## 3. Detailed Phase Specifications

### Phase 1: Shared Terminology Utility, Browser Route & App Shell

**Goal:** Establish the `Codex`/`Codices` pluralization helper, switch the user-facing creation route to `/codices/new`, and update top-level shell, navigation, and status-guard copy.

#### 1.1 Implementation Tasks
1. **Shared Terminology Utility (`ui/src/utils/terminology.ts`, `ui/src/utils/index.ts`):**
   - Create `ui/src/utils/terminology.ts` exporting:
     - `CODEX_SINGULAR = 'Codex'`
     - `CODEX_PLURAL = 'Codices'`
     - `pluralizeCodex(count: number): string` (returns `'Codex'` when `count === 1`, `'Codices'` otherwise).
   - Re-export from `ui/src/utils/index.ts`.
2. **Browser Route (`ui/src/App.tsx`, `ui/src/components/layout/Sidebar.tsx`):**
   - Rename `/backups/new` → `/codices/new` in `App.tsx` (`RequireBackup` CTA, `handleNavigateTab`, `onNewBackup`, `<Route path="/codices/new" ... />`) and `Sidebar.tsx` (`handleCreateNewBackup`).
   - Do not add a `/backups/new` legacy redirect (app is not released yet).
3. **App Shell & Navigation Copy (`ui/src/App.tsx`, `ui/src/components/layout/AppShell.tsx`, `ui/src/components/layout/Sidebar.tsx`):**
   - `App.tsx`: Update login gate copy (*"access Codices and curation queues"*), `RequireBackup` empty state (*"No Codex Selected"*, *"-- Choose a Codex --"*, *"Create New Codex"*), `"Archived Codex"` banner, outdated-schema banner (*"Codex database is schema v..."*), `AccessDeniedState` prop (*"Only Instance Administrators can create new Codices."*), and fallback load error (*"Failed to load Codex state."*). Keep `sessionStorage` key `socrates_selected_backup` and internal identifiers unchanged.
   - `AppShell.tsx`: Update mobile topbar selector labels (`'No Codices'`, `'-- Select Codex --'`).
   - `Sidebar.tsx`: Update navigation labels, section headers, tooltips, and the workspace switcher dropdown to say **Codex / Codices** while keeping internal filenames/props unchanged.
4. **Status Guard (`ui/src/components/layout/BackupStatusGuard.tsx`, `ui/src/hooks/useBackupStatusGuard.ts`):**
   - Keep filenames and hook/interface names unchanged in Tier 1.
   - Update all rendered guard banners, loading states (`"Loading Codex status..."`), empty/syncing messages, outdated-schema copy, and fallback error string (`"Failed to load Codex information."`) to reference **Codex**.

#### 1.2 Verification Gate
- `npm.cmd --prefix ui run build` (0 errors).
- `npm.cmd --prefix ui run lint` (0 errors).

---

### Phase 2: Feature Views, Contextual Guides & Full UI Sweep

**Goal:** Update all user-facing copy across UI feature views and contextual guides, applying `pluralizeCodex(count)` for dynamic counts and verifying no stray domain `"backup"` strings remain.

#### 2.1 Implementation Tasks
1. **Codex Management (`ui/src/features/backup/`):**
   - `NewBackupTab.tsx`: Update page title, subtitle, and CTA buttons (*"New Codex"*).
   - `BackupForm.tsx` & `BackupFormModal.tsx`: Update form labels, section headings, validation messages, and helper text. Keep **`"Backupless"`** and **`"Full"`** mode names intact, and clarify Backupless copy (e.g., *"Index this Codex without storing raw Discord message backups"*).
   - `BackupCategorySelector.tsx`: Update selection prompts and empty-state text.
   - `ArchiveBackupModal.tsx`: Update confirmation copy, warning text, and button labels (**"Archive Codex"**).
   - `RunTab.tsx`: Update pipeline UI labels, status badges, and archive button/copy (*"Archive Codex"*), distinguishing *"Codex indexing"* from *"raw Discord message backup"* steps. **Leave `LogConsole` execution log output untouched.**
2. **Landing, Guides & Permissions (`ui/src/features/landing/`, `ui/src/components/layout/pageGuides.tsx`, `ui/src/features/users/UsersTab.tsx`):**
   - `StatusTab.tsx`: Update dashboard headings, stat cards, and Codex status summaries.
   - `AiDisclosure.tsx`: Update *"the content of the backup itself"* → *"the content of the Codex itself"*.
   - `pageGuides.tsx`: Rewrite contextual help guides and onboarding explanations using **Codex / Codices**.
   - `UsersTab.tsx`: Update permission scope descriptions (e.g., *"Codex-level access"*).
3. **Admin & Curation Tabs (`ui/src/features/admin/AdminTab.tsx` & Curation Features):**
   - `AdminTab.tsx`: **Leave `"Reset Testing Backup"` and `"Seed Testing Backup"` buttons untouched** (they manage the `Elysium-sql-tests` test fixture). Update only any non-test-fixture workspace wording if present.
   - Run a sweep across `ui/src/features/{characters,writers,scenes,scene-issues,flagged-messages}/` and `ui/src/components/` (excluding `AuditLogViewer.tsx` and `LogConsole.tsx`) for stray `"backup"` copy in empty states, modals, tooltips, and count badges, applying `pluralizeCodex(count)` wherever dynamic counts render.
   - **Explicitly Excluded:** `ui/src/components/shared/AuditLogViewer.tsx` and `ui/src/components/ui/LogConsole.tsx`.

#### 2.2 Verification Gate
- `npm.cmd --prefix ui run build` (0 errors).
- `npm.cmd --prefix ui run lint` (0 errors).
- Case-insensitive `backup` audit across `ui/src/`: confirm every remaining match is strictly one of:
  1. A TypeScript symbol, filename, or import.
  2. An API endpoint URL in `ui/src/api.ts`.
  3. The `socrates_selected_backup` `sessionStorage` key.
  4. Intentional `"Backupless"` mode or raw Discord message backup copy.
  5. `AdminTab.tsx` testing-backup fixture controls (`Reset Testing Backup` / `Seed Testing Backup`).
  6. Untouched audit trail (`AuditLogViewer.tsx`) or execution log (`LogConsole.tsx`) code.
- Verify `0 Codices`, `1 Codex`, `2 Codices` pluralization (zero instances of `"Codexs"`).

---

### Phase 3: User-Facing Error Strings & Regression Tests

**Goal:** Align UI-surfaced operational error messages in frontend catch/toast fallbacks and backend HTTP/service responses to use `Codex`, backed by automated regression assertions.

#### 3.1 Implementation Tasks
1. **Frontend Error Handling (`ui/src/`):**
   - Audit client-side validation errors, toast/banner notifications, `ui/src/components/layout/ErrorBoundary.tsx`, and catch-block fallback messages to use **Codex / Codices**.
2. **Backend Operational Error Details (`src/rbac.py`, `src/server.py`, `src/db/offline_service.py`):**
   - Update operational `HTTPException(detail=...)` and surfaced `ValueError` strings displayed directly in UI toasts or banners:
     - `src/rbac.py` (`L429`, `L433`, `L439`): `"Access denied for this Codex"`, `"Bot is no longer in this Codex's server"`, `"Your access to this Codex is blocked"`.
     - `src/server.py` (`L1748`, `L1936` including `"Use Archive Codex or create a new Codex instead."`, `L2225`, `L2231`, `L2328`, `L2332`, `L2497`).
     - `src/db/offline_service.py` (`L241`, `L245`, `L247`): `"Codex '...' not found in database."`, `"Codex '...' is already in offline storage mode."`, `"Cannot archive Codex '...' while sync is in progress."`.
   - **Explicitly Keep Untouched:**
     - `src/server.py:4847` (`"Failed to reset testing backup: pristine seed copy not found."` — matches `AdminTab` test-fixture controls).
     - Technical `backup_id` / `Backups/<slug>` path and Pydantic/schema validator messages in `src/server.py` (`L664`, `L671`, `L672`, `L1070`, `L1074`, `L1079`, `L2535`, `L2579`, `L2585`, `L2591`), `src/models/config_schemas.py`, and `src/utils/path_safety.py`.
     - Backend execution/console logs (`t.log(...)`) and audit trail entries (`src/db/audit_service.py`).
3. **Regression Tests (`tests/test_api_core.py`, `tests/test_security_rbac.py`):**
   - Add/update assertions verifying the updated `"Codex"` wording on the targeted HTTP error responses (`403` RBAC details, `400`/`409` sync/archive/storage-mode guards).

#### 3.2 Verification Gate
- `.venv\Scripts\python.exe -m compileall src tests`
- `.venv\Scripts\python.exe -m unittest tests/test_api_core.py tests/test_security_rbac.py` (set `NotificationTimeoutSeconds: 300`; never wrap with shell `timeout`)
- `npm.cmd --prefix ui run build` (0 errors)
- `npm.cmd --prefix ui run lint` (0 errors)
- `.venv\Scripts\python.exe tests/reset_test_backup.py`

---

### Phase 4 (`N-1`): Manual Live Testing & Iterative Refinements

**Goal:** Verify live backend + frontend behavior interactively with the user (no DB schema upgrade required), and iterate on copy polish or bug fixes until the user signs off to proceed to Phase 5.

#### Process & Exit Gate
- Spot-check `0 Codices`, `1 Codex`, `2 Codices` across dashboards, selectors, and modals (zero instances of `"Codexs"`).
- Walk through `/codices/new`, `"Backupless"` / `"Full"` storage mode copy, `"Archive Codex"` modal, and common error states (missing/archived Codex, permission denied, sync-in-progress guard, invalid form input) to confirm UI toasts/banners say **Codex**.
- Main agent implements requested fixes directly with the user as reviewer (no implementer/reviewer swarm pair required unless requested).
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
2. **Documentation Terminology Pass (`docs/` & `README.md` — strictly per `docs/README.md` §4):**
   - **Add a Terminology Convention Box** at the top of `docs/README.md` and `README.md`:
     - Document the mapping: **UI / User Concept: `Codex` (plural: `Codices`)** ↔ **Code / API / Storage: `backup` (`BackupContext`, `Backups/`, `/api/backups/...`)**, noting the parallel with Discord's **Server ↔ `guild`** convention.
     - Explicitly note that `src/backup_server.py` uses `backup` as a **verb** (*to back up a Discord server*), not as a noun.
   - **`docs/frontend.md`:** Update UI workflow descriptions, route references (`/codices/new`), and user-facing feature names to **Codex / Codices**, while keeping exact file paths (`ui/src/features/backup/...`) and TypeScript symbol names (`useBackupStatusGuard`, `BackupStatusGuard`) accurate.
   - **`docs/backend.md`, `docs/database.md`, `docs/pipeline_and_indexing.md`, `docs/security.md`, `docs/invariants.md`, `docs/deployment_and_ops.md`, `docs/testing.md`:** Targeted editorial pass using **Codex** for high-level product concepts while keeping literal backticked code, schema, path, and API identifiers intact (e.g., *"Each Codex is stored on disk under `Backups/<name>` and represented in Python by `BackupContext`"*).
   - **Guardrail:** Never replace a backticked filename, class name, table name, column name, or API route with `codex` in Tier 1.

---

## 4. Progress & Revision Log

| Phase | Implementer | Reviewer | Test Run Summary | `reset_test_backup.py` Run? | Commit Hash | Notes |
|---|---|---|---|---|---|---|
| **Plan & Preflight** | Main Agent + User | User Approved | `compileall` & `ui` build verified | N/A | — | Re-structured from external draft to 5-phase `initiative-plan` template with confirmed decisions |
| **Phase 1** | `phase1-impl` | `phase1-review` (APPROVED) | `npm.cmd --prefix ui run build` & `lint` (0 errors) | Yes | `0fef01a` | Added `terminology.ts`, switched `/backups/new` → `/codices/new`, rebranded shell/sidebar/guard copy |
| **Phase 2** | `phase2-impl` | `phase2-review` (APPROVED) | `npm.cmd --prefix ui run build` & `lint` (0 errors); 0 `"codexs"` matches | Yes | `e89bed2` | Rebranded feature views, guides, permissions, and curation tabs; kept `"Backupless"`/`"Full"` and `AdminTab` test controls |
| **Phase 3** | `phase3-impl` | `phase3-review` (APPROVED) | `compileall` (0), `unittest` (54/55; 1 pre-existing `test_admin_run_python_tests`), `ui` build & lint (0 errors) | Yes | `0687a65` | Aligned operational HTTP/service error strings to Codex and added RBAC/guard regression assertions |
| **Phase 4 (`N-1`)** | User + Main Agent | User | `npm.cmd --prefix ui run build` & `lint` (0 errors) | N/A | `ed8a0ed` | Trimmed over-eager `"Codex"` mentions in guides, forms, AI disclosure, and RBAC descriptions |
| **Phase 5 (`N`)** | Main Agent | Pending User Review | `compileall` (0), `unittest discover` (270/272; 1 skipped, 1 pre-existing `test_admin_run_python_tests`), `ui` build & lint (0 errors) | Yes | Uncommitted | Added Terminology Convention boxes to `docs/README.md` & `README.md`; targeted Codex terminology pass across canonical docs |

### Phase 1 Implementation Summary (Approved)
- **Terminology utility:** Added `ui/src/utils/terminology.ts` exporting `CODEX_SINGULAR = 'Codex'`, `CODEX_PLURAL = 'Codices'`, and `pluralizeCodex(count)`, and re-exported it from `ui/src/utils/index.ts`.
- **Route & app shell:** Replaced `/backups/new` with `/codices/new` across `ui/src/App.tsx` and `ui/src/components/layout/Sidebar.tsx` (without legacy redirect), updated `App.tsx` login/empty-state/archived/outdated-schema/access-denied/load-error copy to **Codex / Codices**, updated `ui/src/components/layout/AppShell.tsx` mobile selector labels (`'No Codices'`, `'-- Select Codex --'`), and updated `Sidebar.tsx` workspace switcher labels/tooltips/CTA. Preserved `socrates_selected_backup` and internal symbol names.
- **Status guard:** Updated `ui/src/components/layout/BackupStatusGuard.tsx` and `ui/src/hooks/useBackupStatusGuard.ts` user-facing loading, schema-outdated, sync/empty, and fallback error messages to reference **Codex**, keeping filenames and hook/interface names unchanged.
- **Verification:** `npm.cmd --prefix ui run build` passed (`✓ built in 2.91s`, 0 errors); `npm.cmd --prefix ui run lint` passed (0 errors, 1 pre-existing warning in `ui/src/features/characters/VirtualScrollList.tsx`).

### Phase 2 Implementation Summary (Approved)
- **Codex management (`ui/src/features/backup/`):** Updated `NewBackupTab.tsx` (*"New Codex"*, server prompt, dynamic `pluralizeCodex(existingBackups.length)` subtitle), `BackupForm.tsx` (*"Codex Name"*, *"Match Codex name"*, path conflict warning, `"Backupless"` vs. `"Full"` mode descriptions clarifying Backupless omits raw Discord message backups, selective import copy using `pluralizeCodex`, *"Configure Codex"*, *"Create New Codex"*), `BackupFormModal.tsx` (`"Full"` / `"Backupless"` / `"Offline / Archived"` descriptions, *"Archive Codex"* CTA/tooltip, *"Configure Codex"* title), `ArchiveBackupModal.tsx` (*"Archive Codex"* modal title/CTAs/warnings, raw Discord message backup copy), and `RunTab.tsx` (empty state, `"Full"` storage badge, *"Edit Codex configuration"*, *"Codex & Curation Maintenance"*, maintenance confirmation modals, and pipeline tooltips/descriptions distinguishing Codex indexing from raw Discord message backup files while leaving `LogConsole` output untouched).
- **Landing, guides & permissions:** Updated `StatusTab.tsx` (*"Please select a Codex"*, *"Error Loading Codex"*, *"Loading Codex status..."*, `"Full"` mode badge, *"Codex Overview"*), `AiDisclosure.tsx` (*"the content of the Codex itself"*), `pageGuides.tsx` (updated contextual guides to **Codex / Codices** and clarified *"raw Discord message backups on disk"*), and `UsersTab.tsx` (*"Codex-level access"* scope descriptions, *"Codex Audit Log"* wrapper title/description).
- **Admin & curation sweep:** Updated `AdminTab.tsx` Global Audit Log wrapper description (*"cross-Codex security denials"*) while keeping **`"Reset Testing Backup"`** and **`"Seed Testing Backup"`** fixture controls untouched; updated `AddFlaggedMessageModal.tsx`, `FlaggedMessagesTab.tsx`, and `SceneIssuesTab.tsx` empty-state/helper copy to **Codex**. `AuditLogViewer.tsx` and `LogConsole.tsx` left untouched.
- **Verification:** `npm.cmd --prefix ui run build` exited 0 (`✓ built in 2.76s`, 0 errors); `npm.cmd --prefix ui run lint` exited 0 (0 errors, 1 pre-existing warning in `ui/src/features/characters/VirtualScrollList.tsx`); `git grep -ni "codexs" -- ui/src` returned 0 matches; case-insensitive `backup` audit across `ui/src/` confirmed all remaining matches are symbols/filenames/imports, `api.ts` endpoints, `socrates_selected_backup`, intentional `Backupless` / raw Discord message backup copy, `AdminTab.tsx` testing-backup fixture controls, or untouched `AuditLogViewer.tsx`/`LogConsole.tsx` code.

### Phase 3 Implementation Summary (Approved)
- **Frontend error handling audit (`ui/src/`):** Audited `ui/src/components/layout/ErrorBoundary.tsx`, validation errors, banners, and catch-block fallback messages across `ui/src/`. Confirmed all user-facing fallbacks and validation copy already use **Codex / Codices** (from Phases 1–2) and `ErrorBoundary.tsx` contains no `"backup"` copy; left `AuditLogViewer.tsx`, `LogConsole.tsx`, `AdminTab.tsx` fixture buttons, `Backupless` / raw Discord message backup copy, internal console logs, and `api.ts` URLs untouched.
- **Backend operational error details:**
  - `src/rbac.py`: Updated `resolve_backup_role()` 403 `HTTPException` details to `"Access denied for this Codex"`, `"Bot is no longer in this Codex's server"`, and `"Your access to this Codex is blocked"`.
  - `src/server.py`: Updated UI-surfaced `HTTPException` details (`get_backup_info`, `_assert_storage_mode_unchanged`, `sync_backup`, `archive_backup`, `create_new_backup`) to use **Codex / Codices**, including `"Use Archive Codex or create a new Codex instead."` and `"New Discord Codices only support 'backupless' or 'full' storage modes."`. Kept `src/server.py:4847`, technical `backup_id` / `Backups/<slug>` path and Pydantic/schema validators, `t.log(...)` lines, and `src/db/audit_service.py` untouched.
  - `src/db/offline_service.py`: Updated `archive_backup_immediate()` `ValueError` messages to `"Codex '...' not found in database."`, `"Codex '...' is already in offline storage mode."`, and `"Cannot archive Codex '...' while sync is in progress."`.
- **Regression tests (`tests/test_api_core.py`, `tests/test_security_rbac.py`):** Added assertions verifying the updated `"Codex"` / `"Codices"` wording for `403` RBAC denials (`Access denied for this Codex`, `Bot is no longer in this Codex's server`, `Your access to this Codex is blocked`), `400`/`409` sync/archive/storage-mode/create-offline HTTP guards, and `offline_service.archive_backup_immediate` `ValueError` messages.
- **Verification Gate:**
  - `.venv\Scripts\python.exe -m compileall src tests`: exited 0.
  - `.venv\Scripts\python.exe -m unittest tests/test_api_core.py tests/test_security_rbac.py`: ran 55 tests in 12.210s — 54 passed (including all new/updated Phase 3 regression assertions); 1 pre-existing failure in `TestBackupConfigEndpoints.test_admin_run_python_tests` (`mock_run.assert_called_once()` fails because `POST /api/admin/tests/run` starts a background `threading.Thread` and returns `202` immediately).
  - `npm.cmd --prefix ui run build`: exited 0 (`✓ built in 2.85s`, 0 errors).
  - `npm.cmd --prefix ui run lint`: exited 0 (0 errors, 1 pre-existing warning in `ui/src/features/characters/VirtualScrollList.tsx`).
  - `.venv\Scripts\python.exe tests/reset_test_backup.py`: exited 0 (`Successfully restored Backups/Elysium-sql-tests from pristine copy.`).

### Phase 4 (`N-1`) Manual Testing Refinements
- **`ui/src/components/layout/pageGuides.tsx`:** Removed redundant `"in this Codex"` / `"within this Codex"` / `"across the Codex"`-style qualifiers in Characters, Writers, Scenes, Chat Sessions, and Events guides (and changed Scenes wording to *"discovered in standard RP channels"*).
- **`ui/src/features/backup/BackupForm.tsx` & `NewBackupTab.tsx`:** Simplified `Backupless` / `Full` storage mode descriptions, removed the redundant storage-mode permanence footnote and Codex-count subtitles, updated `"Fresh Sync & Reconciliation"` wording to *"JSON Channel records and indexes"*, and removed the now-unused `pluralizeCodex` import in `BackupForm.tsx` (and `NewBackupTab.tsx`).
- **`ui/src/features/landing/AiDisclosure.tsx`:** Changed *"the content of the Codex itself"* → *"the content of any Codex itself"* and polished grammar in the formulas paragraph.
- **`ui/src/features/users/UsersTab.tsx`:** Simplified role/permission copy (*"Full control over this Codex"*, *'read-only "Viewer" access'*, *"Map Discord server roles to Socrates permission tiers for this Codex."*).

---

## 5. Tier 2 Backlog (Deferred — Reassess After Tier 1)

Once Tier 1 has shipped and settled, evaluate whether the remaining developer/agent translation tax justifies any of the following internal refactors. Each item is independent and can be cherry-picked:

1. **Frontend Code Alignment (`ui/src/`):**
   - Rename `ui/src/features/backup/` → `ui/src/features/codex/` and component files (`BackupForm.tsx` → `CodexForm.tsx`, `BackupStatusGuard.tsx` → `CodexStatusGuard.tsx`).
   - Rename TypeScript interfaces in `ui/src/types.ts` (keeping `api.ts` payload mapping thin).
2. **API Layer Aliasing (`src/server.py` & `ui/src/api.ts`):**
   - Introduce `/api/codices/...` routes alongside deprecated `/api/backups/...` aliases if external/API ergonomics become important.
3. **Backend Domain Nouns Only (`src/models/` & `src/db/`):**
   - Rename noun-based domain models (`BackupContext` → `CodexContext`, `ServerBackup` → `ServerCodex`).
   - **Explicitly keep verb-based & raw-export names untouched:** e.g., `src/backup_server.py` (verb: *to back up a server*), `backupless` flags, and DCE export helpers.
4. **Storage & Database Schema (Highest Risk — Likely Permanently Skip):**
   - Renaming physical `Backups/` directories (local + GCS FUSE) and SQLite columns/tables in `src/db/models.py` / `src/db/upgrade.py`. High migration risk with near-zero user benefit; only consider if a major v2 storage migration is already planned.
