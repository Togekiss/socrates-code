# Socrates Technical Architecture & Developer Reference

Welcome to the **Socrates** canonical documentation. Each document below is the single source of truth for its subsystem—read this overview first, then open only the 1–2 docs relevant to your task.

> [!NOTE]
> **Terminology Convention (`Codex` vs. `backup`):**
> - **UI & Product Concept:** A Socrates workspace is called a **Codex** (plural: **Codices**; route `/codices/new`).
> - **UI, API & Frontend Modules:** The UI, REST endpoints (`/api/codices/...`), and frontend feature/guard modules (`ui/src/features/codex/`, `useCodexStatusGuard`) use **`Codex`** / **`codices`**.
> - **Backend Domain & Storage:** Backend Python domain models, SQLite schemas, and disk folders (`Backups/`) use **`backup`** (`BackupContext`, `backup.sqlite`), mirroring Discord's own UI (**Server**) vs. API (**`guild`**) convention; [`src/sync_server.py`](../src/sync_server.py) handles syncing, whereas **Backupless** mode omits raw Discord message backups on disk.

---

## 1. System Overview

```mermaid
flowchart LR
    Discord[("Discord REST API v10")] -->|DiscordExtractor| Sync["Resumable Sync<br/>(src/sync_server.py)"]
    Sync -->|IDs & 14-bit Flags| SDB[("skeletons.sqlite<br/>(WITHOUT ROWID)")]
    Sync -.->|full & offline modes| Data["Raw Channel JSONs<br/>(Data/<id>.json)"]
    SDB --> Overlay["In-Memory Override Overlay<br/>(fix_bad_messages.py)"]
    Overlay --> Indexer["Scene, Session & Event Engines"]
    Indexer --> DB[("backup.sqlite<br/>(Schema v8, WAL)")]
    DB & SDB --> Services["DB Services & Domain Models"]
    Services --> API["FastAPI REST API<br/>(src/server.py)"]
    Discord -.->|Role-Hydrated Excerpts| API
    API --> UI["React + TypeScript SPA<br/>(ui/src/)"]
```

Socrates is a Discord roleplay chatlog extraction, archival, and scene-indexing platform supporting three storage modes (`backupless`, `full`, `offline`), in-memory Tupperbox character attribution, incremental segmentation across RP scenes, chatroom sessions, and multi-channel events, and an RBAC-protected React curation dashboard.

---

## 2. Where to Look (Task Routing Map)

| If you are working on... | Open | Covers |
|---|---|---|
| **Any cross-cutting change** | [**Architectural Invariants**](invariants.md) | The 12 non-negotiable rules across SQLite, JSON reads, layer boundaries, snowflakes, deletions, locks, and security. |
| **Database schemas, WAL, `/tmp` cache, upgrades** | [**Database Architecture**](database.md) | 17-table `backup.sqlite` (v8) + `skeletons.sqlite` (`WITHOUT ROWID`), ERD, PRAGMAs, `/tmp` RAM cache & GCS sync, `upgrade.py`, DB pitfalls. |
| **Sync, storage modes, scenes/sessions/events, import** | [**Pipeline & Indexing**](pipeline_and_indexing.md) | `backupless`/`full`/`offline` modes, `DiscordExtractor`, 24h lookback, archiving, segmentation rules & thresholds, link heuristics, pipeline pitfalls. |
| **Python services, FastAPI endpoints, logging** | [**Backend & API**](backend.md) | `src/` layer boundaries, module responsibilities by domain, REST endpoint groups, `t.log` & exception rules, backend pitfalls. |
| **React components, CSS, state, modals** | [**Frontend Architecture**](frontend.md) | `ui/src/` layout, `api.ts` CSRF/GET dedup, `App.tsx` polling, `useCodexStatusGuard`, portal/CSS/virtualizer rules, UI pitfalls. |
| **Auth, RBAC, audit logs, hardening** | [**Security Architecture**](security.md) | Startup `JWT_SECRET` guards, OAuth2 PKCE + `__session`, `dev-login`, 5-tier RBAC, `audit.sqlite` / `global_audit.sqlite`, CSRF/CSP/hardening. |
| **Running or writing tests** | [**Testing & Validation**](testing.md) | Backend `unittest` & frontend build/lint commands, `testing-codex` reset/seed workflow, Windows/prod isolation, `MockTransport`. |
| **Env vars, Bot setup, Cloud Run, Firebase, mirroring** | [**Deployment & Operations**](deployment_and_ops.md) | Full env variable reference, Discord Bot intents, local dev startup, Cloud Run + GCS FUSE + Firebase Hosting, `socrates` → `socrates-code` mirror. |
| **JSON export parity & Discord API mirrors** | [**`reference/`**](reference/DCE_specification.md) | [`DCE_specification.md`](reference/DCE_specification.md) (`"full"` mode JSON format spec) and [`discord/`](reference/discord/README.md) (local Discord API docs). |
| **Historical snapshots** *(non-canonical)* | [`audits/`](audits/) & [`old_working_files/`](old_working_files/) | Point-in-time diagnostic audits and archived initiative plans/worklogs (`YYYY-MM-DD_<initiative>_<type>.md`). Never use as live truth. |

---

## 3. Repository Orientation

```text
socrates/
├── Backups/              # Local Codices (<folder>/backup.sqlite, skeletons.sqlite, audit.sqlite, optional Data/*.json)
│   ├── Elysium/          # Primary local reference dataset
│   ├── testing-codex/       # Mutable anonymized test/demo backup target
│   └── testing-codex-seed/  # Pristine baseline seed copied by tests/reset_test_backup.py
├── docs/                 # Canonical architecture docs + reference/, audits/, old_working_files/
├── out/                  # Global server logs & global_audit.sqlite
├── res/                  # Global config defaults (config.json), emoji_index.json, dynamic path constants
├── src/                  # Python backend: pipeline scripts, models/, db/ services, utils/, rbac.py, server.py, deprecated/
├── tests/                # Automated Python regression suites & test_env / reset / seed helpers
└── ui/                   # Vite + React + TypeScript frontend (ui/src/) & Firebase Hosting config
```

---

## 4. Maintaining These Docs

- **One owner per topic:** Document each mechanism, threshold, or env var in its owning doc above; link to it from elsewhere instead of repeating it.
- **Co-locate pitfalls:** Add non-obvious runtime traps to the owning subsystem doc's `## Known Pitfalls & Quirks` section (and remove traps once fixed or obsolete).
- **No volatile trivia:** Never add exact endpoint/test counts, exhaustive per-function or leaf-`.tsx` file lists, or `#L...` source line anchors.
- **Keep working docs separate:** During multi-phase work, track plans/worklogs in a temporary working doc without touching canonical docs until the work is verified; when retiring working docs or audits, archive them in `old_working_files/` or `audits/` as `YYYY-MM-DD_<initiative>_<type>.md` with the corresponding header below.
- **Add a new doc only for a new subsystem:** Expand existing docs first; only create a new top-level `docs/*.md` file if a distinct new subsystem emerges (and add it to the routing table above).

### Archival Headers

For retired working documents in `docs/old_working_files/`:
```markdown
> [!WARNING]
> **ARCHIVED WORKING DOCUMENT — HISTORICAL REFERENCE ONLY**
> - **Branch:** `<branch-name>`
> - **Valid Period:** `YYYY-MM-DD` to `YYYY-MM-DD`
> - **Status:** Completed & merged into `main`
> - **Current Source of Truth:** See [`docs/README.md`](../README.md) for the canonical documentation.
```

For point-in-time audits in `docs/audits/`:
```markdown
> [!NOTE]
> **HISTORICAL AUDIT SNAPSHOT (`YYYY-MM-DD`)**
> - **Branch:** `<branch-name>`
> - **Context:** Point-in-time assessment; subsequent fixes and final architecture are documented in [`docs/README.md`](../README.md).
```
