# Socrates, the record keeper of Elysium

## What is Socrates?

A Discord tool specifically made for Elysium, a RP server, with plans to adapt it to work on any roleplaying or collaborative writing server that uses similar tagging systems.

The primary goals of Socrates are:
1. **Archive RP History:** Download channel and thread message histories, restricted to roleplay channels, or run in lightweight **Backupless Mode** with only a structural message index.
2. **Index Tupperbox Characters:** Automatically detect Tupperbox bots, assign an ID to each of them, and save extra data like aliases, linked NPCs, and human writers.
3. **Automated Scene, Session & Event Detection:** Parse channels to find narrative RP scenes (opening/end tags and roster transitions), chatroom sessions, and multi-channel events with character movement tracking.
4. **Interactive Search & Curation:** Use an RBAC-protected web interface to search characters, writers, scenes, sessions, and events, manage character groups, and review/resolve edge cases interactively.
5. **Bonus: Chat Analysis Prepping:** Giving each Tupper a unique ID turns them into individual users to the eyes of tools like [Chat Analytics](https://github.com/mlomb/chat-analytics), that allow you to see cool numbers like which character says 'fuck' more often.

## AI usage disclosure

> **No agent, LLM or any other GenAI tool has access to data downloaded from Discord servers.** They can only see the code and configuration files. No one's messages or writing have been accessed by AI, so there is no risk of roleplays leaking or being used to train LLMs.
> 
> *Really- at some point, my agents thought I was working with Ace Attorney RP servers. That should tell you how blind they are lmao*

I use LLM agents (from a paid subscription, for added privacy) to help me implement features I am not familiar with, debug complex errors, and keep technical documentation updated.

The core logic of this program — what detects characters and distinguishes when scenes, chat sessions, and events start and end — **was designed and tuned by hand**, with pattern-recognition heuristics rather than AI.

---

## Current status

Socrates runs both locally and in hosted cloud infrastructure (GCP Cloud Run + Firebase Hosting), with native Python Discord extraction (`discord_extractor.py`, retiring the external `.NET` DCE binary) and a normalized SQLite architecture (`backup.sqlite` Schema v8 + `skeletons.sqlite` + `audit.sqlite`).

Supported workflows include:
- Three storage modes (`backupless`, `full`, and one-way `offline` archiving) with resumable per-channel sync and 24-hour edit/delete lookback.
- Dedicated engines for narrative RP scenes, chatroom sessions, and multi-channel events, plus non-destructive curator overrides and same-server selective imports.
- Discord OAuth2 PKCE authentication, 5-tier per-Codex RBAC, and dedicated audit logging.

> **Terminology Note:** In the Socrates UI, REST API (`/api/codices/...`), and frontend feature modules (`ui/src/features/codex/`, `useCodexStatusGuard`), each workspace is called a **Codex** (plural: **Codices**, route `/codices/new`). Backend domain models (`BackupContext`, `ServerBackup`), SQLite files (`backup.sqlite`), and storage folders (`Backups/`) retain **`backup`** identifiers (mirroring Discord's **Server** vs. **`guild`** convention).

---

## Current architecture

- **Backend:** Python 3.12+ (FastAPI) running in a Docker container on **Google Cloud Run** (or locally via Uvicorn).
- **Frontend:** Vite + React + TypeScript deployed to **Firebase Hosting** (or locally via `npm run dev`).
- **Data Persistence:**
  - **`backup.sqlite` (Schema v8):** Runtime single source of truth per Codex for configuration, RBAC, channels, characters, writers, groups, scenes, sessions, events, issues, and curation overrides.
  - **`skeletons.sqlite` (`WITHOUT ROWID`):** Compact zero-prose structural message index + 14-bit `SkeletonFlags` enabling fast incremental/offline re-indexing and Backupless mode.
  - **`audit.sqlite` & `global_audit.sqlite`:** Dedicated security and curation audit logs.
  - **Raw Chatlogs (`Data/*.json`, `"full"`/`"offline"` modes only):** Stored locally or on **GCS** via GCS FUSE (`/mnt/socrates-data` using `SOCRATES_DATA_DIR`, backed by a `/tmp` RAM SQLite cache in production).
  - **Optional Debug Snapshots:** Atomic `Info/*.json` exports generated on sync completion when `debugFiles` is enabled.
- **Secrets:** Managed via **Google Secret Manager** in production and `.env` locally.
- **CI/CD:** Private `socrates` mirrors filtered code to [Togekiss/socrates-code](https://github.com/Togekiss/socrates-code), triggering `deploy-backend.yml` (Cloud Run) and `deploy-frontend.yml` (Firebase Hosting).

---

## Documentation

Comprehensive technical documentation lives in [`docs/`](docs/README.md):

- [**Documentation Overview & Task Router (`docs/README.md`)**](docs/README.md): High-level data flow and quick task-to-doc index.
- [**Architectural Invariants (`docs/invariants.md`)**](docs/invariants.md): Non-negotiable system-wide rules and boundaries.
- [**Database Architecture (`docs/database.md`)**](docs/database.md): Schema v8 + `skeletons.sqlite` tables, ERD, WAL config, `/tmp` GCS cache, and schema upgrades.
- [**Pipeline & Indexing (`docs/pipeline_and_indexing.md`)**](docs/pipeline_and_indexing.md): Storage modes, native Discord sync/lookback/archiving, Scene/Session/Event algorithms, and selective import.
- [**Backend & API (`docs/backend.md`)**](docs/backend.md): Layer boundaries, `src/` modules, REST endpoint groups, logging, and error conventions.
- [**Frontend Architecture (`docs/frontend.md`)**](docs/frontend.md): React/TS layout, `api.ts` CSRF/polling, `useCodexStatusGuard`, styling, and UI quirks.
- [**Security Architecture (`docs/security.md`)**](docs/security.md): OAuth2 PKCE + `__session` JWT, `dev-login` quarantine, 5-tier RBAC, audit DBs, and hardening.
- [**Testing & Validation (`docs/testing.md`)**](docs/testing.md): Backend/frontend checks, `Elysium-sql-tests` reset/seeding, isolation, and `MockTransport`.
- [**Deployment & Operations (`docs/deployment_and_ops.md`)**](docs/deployment_and_ops.md): Full env variable reference, Discord Bot setup, local dev, Cloud Run/Firebase, and repo mirroring.

---

## Folder structure

```text
socrates/
├── Backups/                 # Per-Codex folders (backup.sqlite, skeletons.sqlite, audit.sqlite, optional Data/*.json)
├── docs/                    # Canonical docs, reference/ specs, and historical archives
├── out/                     # Global server logs & global_audit.sqlite
├── res/                     # Global config defaults (config.json), emoji_index.json, dynamic path constants
├── src/                     # FastAPI backend, native Discord extractor, indexing engines & db/ services
├── tests/                   # Automated unittest regression suites & test backup reset/seed helpers
└── ui/                      # Frontend web application (Vite + React + TS)
```

---

## How to run locally

### 1. Prerequisites
- **Python 3.12+** with a virtual environment:
  ```cmd
  python -m venv .venv
  .venv\Scripts\pip install -r requirements.txt
  ```
- **Node.js 18+** for the web frontend.
- Configure secrets: copy [`.env.example`](.env.example) to `.env` and fill in your Discord Bot token, OAuth2 credentials, and `JWT_SECRET`. See [`docs/deployment_and_ops.md`](docs/deployment_and_ops.md) for required Discord Bot intents.

### 2. Running the Web UI (Recommended)
1. Install UI dependencies:
   ```cmd
   install_socrates.bat
   ```
2. Start both the FastAPI backend (`localhost:8000`) and the Vite frontend (`localhost:5173`):
   ```cmd
   start_socrates.bat
   ```
3. Open your browser at `http://localhost:5173`.

### 3. Running via CLI
To run pipeline operations manually from the terminal (or trigger them directly from the Web UI's **Run** tab):
```cmd
:: 1. Run resumable backup sync (incremental updates, --rescan-discord, --archive, --resume)
.venv\Scripts\python.exe src/sync_server.py --backup-id <id>

:: 2. Offline re-index scenes, sessions & events from skeletons.sqlite (or --rescan-json in full/offline)
.venv\Scripts\python.exe src/index_scenes.py --backup-id <id>

:: 3. Upgrade an older backup.sqlite schema to Schema v8
.venv\Scripts\python.exe src/db/upgrade.py --backup-id <id>
```

### 4. Running regression tests
All tests run locally in the sandbox without external database servers or network access:
```cmd
:: Run all backend test suites
.venv\Scripts\python.exe -m unittest discover tests

:: Reset test backup to pristine state after manual mutations
.venv\Scripts\python.exe tests/reset_test_backup.py

:: Verify frontend build and linting
cd ui && npm run build && npm run lint
```

---

## How does it work?

Given the use of Tupperbox to send messages as roleplaying characters, native Discord search cannot easily filter or group roleplays by character, writer, or narrative scene.

1. **Extract & Index Structure:** `DiscordExtractor` fetches guild topology, threads, and message histories directly from Discord REST API v10 (with a 24-hour edit/delete lookback window). In-memory Tupper resolution detects Tupperbox characters, records `seen_discord_users`, and stores compact 14-bit `SkeletonFlags` in `skeletons.sqlite` (plus atomic `Data/<id>.json` files when using `"full"` mode).
2. **Detect Scenes, Sessions & Events:** Socrates segments standard RP channels by opening headers, closing tags (`[END]`), and roster changes (`index_scenes.py`), chatrooms by composite activity-tempo trends (`index_sessions.py`), and multi-channel events by cross-channel clustering with character movement tracking (`index_events.py`), overlaying manual curator overrides in memory without mutating raw history.
3. **Query & Curate:** Everything is indexed into `backup.sqlite` with surrogate scene IDs and precomputed message counts, letting the React UI filter by characters, writers (`"★ By Me"`), categories, dates, and issue queues in milliseconds—even in Backupless mode.

---

## Future Ideas / Roadmap

- **Discord Embedded Activity (iframe):** Launch Socrates directly inside Discord as a native App/Activity.
- **In-Universe Timeline Dates:** Parse opening date tags in scene headers for richer timeline filtering.
- **Smarter Curation Suggestions:** Auto-suggest Tupper attribution for flagged non-Tupper messages based on the Discord user's active characters in the scene.
- **Scheduled Syncs:** Optional automated weekly sync jobs.
- **Character Profiles:** Expand character information with flavor text amd custom filters.
- **Character Relationships:** Track relationships between characters.
- **Codex Wiki:** Small customizable wiki to explain the setting, factions, lore, locations.
- **Backup Upload:** Ability to generate Codices from uploaded .JSON files
- **Summaries:** Generate scene summaries with a lightweight local text extractor (NOT GENAI)