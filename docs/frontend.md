# Frontend Architecture & UI Conventions

This document covers the React + TypeScript single-page application under `ui/src/`: entry shell, API client and auth/CSRF integration, sync polling and mutation guards, component organization, styling rules, and frontend pitfalls.

---

## 1. Stack & Directory Organization (`ui/src/`)

Built with React, TypeScript, Vite, Lucide icons, and TanStack Virtualizer:

- **Top-Level Modules & Aliases:**
  - `@/*` path alias configured in `ui/tsconfig.app.json` and `ui/vite.config.ts` pointing to `ui/src/*`.
  - `App.tsx`: Root router/shell, `/codices/new` creation route, Codex catalog/selection, auth & RBAC access guards (`AccessDeniedState`), single global sync poll loop, and `beforeunload` warning.
  - `api.ts`: Strongly typed HTTP fetch client (`api`) targeting `API_BASE = '/api'` (Vite dev proxy locally, Firebase Hosting rewrite in production).
  - `types.ts`: Strict TypeScript domain interfaces matching backend payloads (no unchecked `any`) and shared navigation types (`TabType`).
  - `index.css` & `styles/`: Design-system CSS split into `tokens.css` (dark/light semantic variables, spacing, radius, z-index), `base.css` (reset, typography, scrollbars, animations), and `components.css` (surfaces, buttons, chips, segmented controls, modals).
- **Shared Hooks (`ui/src/hooks/`):**
  - `useBackupStatusGuard.ts`: Computes Codex readiness, schema status, `canRead`, and `canMutate` across archive/curation tabs.
  - `useArchiveRoster.ts`: Shared cached character/writer roster loader for edit/curation modals.
- **Shared Utilities (`ui/src/utils/`):**
  - `rbac.ts`: `ROLE_LEVELS`, `hasMinRole`, `getEffectiveRole`, `getEffectiveRoleLevel`, `formatRoleLabel`, plus XSS-safe `safeDiscordUrl()` and `safeDiscordAvatarUrl()`.
  - `categories.ts`, `characters.ts`, `formatters.ts` (`calcCompletionPct` flooring % and capping at `99%` until `done >= total`), `responsiveText.ts`, `index.ts`.
- **Shared Components (`ui/src/components/`):** Cross-feature building blocks only:
  - `ui/`: Stateless reusable primitives (`Button`, `Badge`/`FilterChip`, `Card`, portal `Modal`, `SegmentedControl`, `CollapsibleFilterBar`, `ChipInput`, `CharacterPicker`, `WriterPicker`, `DualRangeSlider`, `LogConsole`, `Pagination`, `ResponsiveText`).
  - `layout/`: Shell, guards & page framing (`AppShell`, `Sidebar` with RBAC-gated navigation groups, `BackupStatusGuard`, `ListPageLayout`, `pageGuides`, `UnlinkedWriterBanner`, `ErrorBoundary`, `AccessDeniedState`).
  - `shared/`: Domain-agnostic widgets shared across unrelated features (`AuditLogViewer`).
- **Feature Modules (`ui/src/features/`):** Domain-grouped folders co-locating each tab view with its own cards, filters, and portal modals:
  - `landing/`: `StatusTab`, `AuthCallback`, `AiDisclosure`.
  - `backup/`: `RunTab`, `NewBackupTab`, `BackupForm`, `BackupFormModal`, `ArchiveBackupModal`, `BackupCategorySelector`.
  - `writers/`, `characters/`, `scenes/`, `scene-issues/`, `flagged-messages/`, `users/`, `admin/`: Tab views (`*Tab`), virtualized roster (`VirtualScrollList` in `characters/`), domain cards, filters, and portal modals (`CharacterEditModal`, `GroupEditModal`, `AssignWriterModal`, `SceneEditModal`, `EventEditModal`, `ResolveIssueModal`, `PromoteMessageModal`, `ManualSplitModal`, `AddFlaggedMessageModal`, `RbacBucketCard`, etc.).

---

## 2. API Client, Auth & RBAC Contracts

- **Request Hygiene (`api.ts`):**
  - Deduplicates concurrent in-flight `GET` requests by URL via `inFlightGetRequests`.
  - Attaches `X-Requested-With: Socrates-UI` on mutating requests and sends `X-CSRF-Token` sourced from `/api/auth/me` (never hardcoded or persisted outside memory).
- **UI RBAC & Self-Service Gating (`utils/rbac.ts`):**
  - `Sidebar` and `App.tsx` hide or block tabs below the caller's effective Codex role (`viewer < participant < curator < server_admin < instance_admin`), displaying `AccessDeniedState` when unauthorized and an Archived Codex notice when `bot_in_guild` is `false` for `instance_admin`.
  - All external Discord message jump links pass through `safeDiscordUrl()` (`https:` on `discord.com`, `ptb.discord.com`, `canary.discord.com`, `discordapp.com`) and avatars through `safeDiscordAvatarUrl()`.
- **Local Dev Login Stripping:** Dev login UI/client code is gated on `import.meta.env.DEV && import.meta.env.VITE_ENABLE_DEV_LOGIN === 'true'`, so Vite dead-code eliminates it from production `ui/dist/` builds.

---

## 3. Sync Polling, Non-Blocking Reads & Key View Contracts

- **Single Global Status Poller (`App.tsx`):** `App.tsx` guards concurrent Codex loads with `activeBackupIdRef`, runs a single in-flight-guarded `3.0s` `pollBackupStatus()` timer while `sync_status === 'syncing'` or upgrading, attaches `window.beforeunload` protection, refreshes curation summary counts on completion, and accepts optimistic updates from `RunTab`.
- **Non-Blocking Browsing (`useBackupStatusGuard.ts`):**
  - `canRead`: Allows browsing already-committed channels, scenes, sessions, events, and characters while `sync_status` is `'syncing'` or `'paused'` (showing a non-blocking banner via `<BackupStatusGuard>`).
  - `canMutate`: Disables write actions (curation edits, config saves, splits/merges) whenever `sync_status` is `'syncing'` **or** `'paused'` (matching server-side `check_not_syncing()`).
- **Logs (`RunTab.tsx`):** Tails the latest 50 lines via `GET /api/backups/{id}/logs?lines=50` on the global poll tick rather than holding SSE connections open. Also surfaces `server_admin+` maintenance actions (`prune-unused-characters`, bulk unresolved manual deletes) and one-way `ArchiveBackupModal`.
- **Key Component Contracts:**
  - **Cards (`SceneCard`, `SessionCard`, `EventCard`):** Render canonical `scene.id`, persisted `message_count`, `scene.type === 'thread'` badges, and `"Deleted on Discord"` indicators from `is_deleted` / `start_message_deleted` / `end_message_deleted`. `EventCard` renders movement hop chains and 1-per-row channel labels (`Custom Name (#event-1)`).
  - **Unified Characters Roster (`CharactersTab`):** Displays both standalone `CharacterCard` items and expandable `GroupCard` accordions in a single virtualized list.
  - **Curation Summary Badges (`Sidebar`, `StatusTab`):** Driven by a single `GET /api/backups/{id}/curation/summary` call rather than fanning out per-tab counts.

---

## 4. Modularity & Styling Standards

- **Semantic CSS Over Inline Styles:** Visual layout, surfaces, typography, badges, buttons, and modals must use classes in `ui/src/styles/` (`tokens.css`, `base.css`, `components.css`). Inline `style={{ ... }}` is limited strictly to runtime computed values (such as virtualized row `transform: translateY(...)` or dynamic badge colors).
- **Responsibility-Based Splitting:** Keep views, cards, modals, pickers, and hooks in dedicated modules (targeting ~300 lines of code, with a ~500-line soft ceiling).
- **Mandatory Portal Modals:** All modals render via `<Modal>` (`createPortal(..., document.body)`) with a fixed header, scrollable body, and fixed footer.

---

## 5. Known Pitfalls & Quirks

- **CSS `backdrop-filter` Containing-Block Trap on `position: fixed` Modals:** Applying `backdrop-filter`, `transform`, `filter`, or `perspective` on an ancestor element (such as `.glass-panel` on an outer tab container) creates a new containing block that traps `position: fixed` descendants relative to the tall list instead of the viewport. Never wrap top-level list containers in `.glass-panel`, and always render dialogs through `Modal.tsx` (`createPortal(..., document.body)`).
- **TanStack Virtualizer Dynamic Row Heights:** Expandable accordions (`GroupCard`, excerpt accordions, participant timelines) change row heights after mount. Always pass `ref={virtualizer.measureElement}` and `data-index={virtualRow.index}` on the virtual row wrapper so items re-measure and never overlap.
- **Infinite Pagination Loop Prevention:** Paginated lists initialize `hasMore = false` and guard auto-loading when results are empty or `error` is truthy so API failures render an explicit `.banner-danger` instead of looping or masquerading as empty results.
- **Ghost Groups Under `"★ By Me"` / Search:** Group membership loads alongside characters; when `byMe` or search filters are active, `CharactersTab` filters out groups whose members have zero intersection with the filtered character set.
- **Unlinked Writer Trap (`"★ By Me"`):** Authenticated users whose Discord ID is not yet linked to a writer in the active Codex (`myWriter === null`) see `<UnlinkedWriterBanner>` with a shortcut to **Writers** instead of a silent empty list.
- **Discord Snowflake Precision in JavaScript:** 64-bit Discord IDs exceed `Number.MAX_SAFE_INTEGER` ($2^{53} - 1$). Treat all snowflakes strictly as `string` in TypeScript types, API payloads, and URL builders.
