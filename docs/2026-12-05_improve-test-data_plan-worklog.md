# Implementation Plan: Anonymized Testing & Demo Codex (`testing-codex`)

> **Branch:** `improve_test_dataset_anonymization` | **Started:** `2026-12-05` | **Status:** Active Working Document (do not edit canonical `docs/*.md` until Phase `6`)

## 1. Goals & Architectural Summary

This initiative replaces the oversized, legacy-coupled, privacy-sensitive `Backups/Elysium-sql-tests-clean` fixture with a clean, reproducible, public-demo-ready testing dataset (`testing-codex-seed` / `testing-codex`) generated directly from untouched raw Discord exports (`Backups/Elysium-raw/Data`), plus decoupled test constants and scrubbed `src/` code so nothing sensitive mirrors to the public `socrates-code` repository.

*(See [`docs/audits/2026-12-04_improve-test-data_audit.md`](audits/2026-12-04_improve-test-data_audit.md) for the initial entity inventory, coverage gap analysis, and test-suite coupling audit.)*

1. **New Side-by-Side Folders (`testing-codex` & `testing-codex-seed`):**
   - Create `Backups/testing-codex-seed/` (pristine JSON seed) and `Backups/testing-codex/` (mutable test/demo target) alongside the existing `Backups/Elysium-sql-tests-clean/` and `Backups/Elysium-sql-tests/` folders so the old fixtures remain intact for side-by-side reference during migration (old folders are never deleted by the agent).
   - Seed `backup.sqlite` + `skeletons.sqlite` dynamically from plain raw DCE v10 JSONs so the generated database always reflects the latest database schema.

2. **Untouched Raw Data Source (`Backups/Elysium-raw/Data`) & Base/Update Split Strategy:**
   - All messages in `Backups/Elysium-raw/Data` use raw Discord webhook snowflakes (`smallId=0`) with zero baked `char_id`s or baked overrides.
   - **RP Category (`14# The Twisted Viper Bar`, 459 msgs):** 3 channels (`barside`, `back-of-bar`, `bar-tables`) + 3 threads (`A Toast to Emnity`, `Conversation`, `Full Moon`), split into Base vs. Update so:
     - `Base` (`Data/`) contains multi-scene channels, active threads, and natural human-posted failed tuppers.
     - `Update` (`Update/`) appends 2025/2026 messages to `barside` and `bar-tables`, updates existing threads `A Toast to Emnity` and `Conversation` while parent `back-of-bar` stays quiet, and creates a brand-new thread `Full Moon` (`ThreadCreated`).
   - **Chatroom (`7# Group Chats/1# chatroom.json`):** First 14 days (`2022-07-08`..`2022-07-21`, 1,423 msgs across 11 active days), split into `Base` (`2022-07-08`..`2022-07-17`, 1,048 msgs) and `Update` (`2022-07-20`, 375 msgs) to test incremental chatroom session syncing while cutting size by ~88%.
   - **DMs & Calls (`8# Text and Calls/`):**
     - `1# dm-1.json`: `Base` (`2022-07-11`..`2022-07-13`, 148 msgs) + `Update` (`2022-07-15`, 37 msgs).
     - `2# dm-2.json`: `Base` (`2022-07-13`..`2022-07-15`, 37 msgs) + quiet `Update` (0 new msgs).
     - `7# lets-call.json`: `Base` (`2022-08-20`..`2022-08-27`, 191 msgs) + `Update` (`2022-08-29`..`2022-09-02`, 255 msgs).
   - **Multi-Channel Events (Real Categories — zero `events_category`, zero `NSFW Events`):**
     - **Event 1 (`Base`, `2024-01-01 17:59`–`2024-01-02 07:08`, 4 channels under `Current Event`):** `yule-ballroom-2` (960 msgs, includes real `ChannelPinnedMessage` + `isPinned=True`), `yule-ball-3` (190 msgs), `gryffindor-common-room` (226 msgs), and `great-hall` (239 msgs — Event 1 only).
     - **Event 2 (`Update`, `2024-01-20 19:11`–`2024-01-21 11:52`, 3 active channels under `Current Event` + 2 demoted to `Event Storage`):**
       - Demoted to `Event Storage` with 0 new messages in `Update`: `yule-ball-3` and `great-hall` (demonstrating channel demotion and an Event-1-only channel).
       - Active in `Current Event`: `yule-ballroom-2` (472 msgs), `gryffindor-common-room` (116 msgs) + **the entire `3-1# Oh no, not you.json` thread (all 26 msgs, `2024-01-21`..`2024-03-09`)** proving long-running event threads do not stretch official event duration, plus a **new channel `ballroom`** created in `Update` holding the 406 Event 2 messages originally from `great-hall` (demonstrating an Event-2-only non-overlapping channel).
   - **Schema-Authentic Mocked Edge Cases:** Borrow exact DCE v10 JSON structures from `Backups/Elysium-raw/Data` (`12# Dorm_ ALDEN (MEN)/7# ryus-room.json` for `Reply`, `8# tamas-room.json` for `embed`, `6# EVENT/2# stalls-and-games.json` for `sticker`) to inject 1 `Reply`, 1 `embed`, and 1 `sticker`. For unattributed Tupperbox auto-discovery, omit 1–2 active characters appearing in the raw slices from `Info/character_list.json` so the indexing pipeline discovers and creates them naturally (without mutating message JSONs).

3. **Natural Issue Detection + `Info/seed_curation.json`:**
   - Drop legacy `Info/bad_messages.json`, `Info/bad_end_messages.json`, and `Info/fixed_messages.json` from `testing-codex-seed`.
   - Update `seed_test_backup()` (`src/db/test_backup_service.py`) to run real `fix_bad_messages()` + `index_scenes()` so `flagged_messages` and `scene_issues` are populated naturally from raw JSONs, then apply an optional `Info/seed_curation.json` holding pre-curated state (1–2 resolved overrides, 1 manual & 1 resolved `SceneIssueModel`, 1 manual `FlaggedMessageModel`, and anonymized writer-to-Discord-ID links).

4. **Two-Stage Anonymization, Theme & `src/` Privacy Scrubbing:**
   - **Theme & Roster ("Harry Potter characters in a Muggle university"):** Use a recognizable HP-at-Muggle-university setting (e.g., *Hogwarts University*, *The Three Broomsticks Pub*, *Campus Group Chats*, *Texts and Calls*, *Current Event*, *Event Storage*) and rebalance `Info/character_list.json` by converting several originally-`oc` slots into recognizable **Canon** HP characters (making `canon` vs. `oc` obvious, fitting `familiar` nesting naturally such as owls/cats, and keeping `has_other_writers`, `alter_ego`, `npc`, `active`/`inactive`, plus 1–2 intentional unused entries).
   - **Phase 2 (Metadata & `src/`):** Deterministically anonymize all server, backup, category, channel, thread, character, writer, user, and webhook IDs/names and avatar URLs; remove hardcoded real Discord User IDs (`DISCORD_USER_ID_LINKS`) and real server names/IDs (`(+18) Diabolik: Elysium`, `el_meu_server`) from `src/db/test_backup_service.py` and `src/utils/tricks.py` (which mirror to public `socrates-code`).
   - **Phase 4 (Message Prose — Separate & Revertible):** Dedicated find-and-replace pass on message `content` (character names, writer names, role mentions) in its own isolated phase/commit so it can be rolled back cleanly if needed.

5. **Centralized Test Constants (`tests/fixture_constants.py`):**
   - Eliminate cascade failures across 12+ test files by storing all fixture IDs, names, and expected baseline/post-update counts in one shared module.

6. **Environment & Operational Notes (Worktree Execution):**
   - **Worktree Git Commands:** `.git` in this worktree points to `D:/usuario/VSCode/socrates/.git/worktrees/improve_test_dataset_anonymization` (outside the sandbox), so `git` commands (`git status`, `git add`, `git commit`) fail inside the sandbox and must run with `BypassSandbox: true` as **separate, non-chained commands** (never `&&` or `;`), always after `.venv\Scripts\python.exe tests/reset_test_backup.py`.
   - **Pre-Phase 1 Setup Check:** Before executing Phase 1, verify `.venv\Scripts\python.exe`, `.env`, and `ui/.env.local` exist in this worktree, and verify `.venv\Scripts\python.exe -m compileall src tests` and `npm.cmd --prefix ui run build` work cleanly.
   - **Zero File Deletions:** Never delete `Backups/Elysium-sql-tests-clean` or `Backups/Elysium-sql-tests`; the user will retire them manually after Phase 5 sign-off.
   - **Strict JSON Inspection Limit:** Never call `read_file` beyond line 100 on any `.json` file (`EndLine: 100`); use Python scripts for JSON inspection/transformation.

---

## 2. Phase Overview

| Phase | Title | Target Files | Status |
|---|---|---|---|
| **Phase 1** | Raw Slice Extraction & Base/Update Construction | `Backups/testing-codex-seed/`, `tests/scripts/build_testing_codex_seed.py` | `done` |
| **Phase 2** | Metadata Anonymization & `src/` Privacy Scrubbing | `Backups/testing-codex-seed/`, `src/db/test_backup_service.py`, `src/utils/tricks.py`, `src/server.py`, `ui/src/features/admin/AdminTab.tsx` | `done` |
| **Phase 3** | Test Harness & 14-Suite Migration | `tests/fixture_constants.py`, `tests/reset_test_backup.py`, `tests/seed_test_backup.py`, `tests/test_env.py`, `tests/test_*.py` | `done` |
| **Phase 4** | Isolated Message Prose Anonymization | `Backups/testing-codex-seed/Data/`, `Backups/testing-codex-seed/Update/`, privacy verification script | `done` |
| **Phase 5** | Manual Live Testing, Demo Codex Review & Iterative Refinements | `Backups/testing-codex/`, interactive UI & backend polish | `done` |
| **Phase 6** | Full Validation & Canonical Documentation Update | `src/`, `ui/`, `tests/`, `docs/*.md` | `done` |

---

## 3. Detailed Phase Specifications

### Phase 1: Raw Slice Extraction & Base/Update Construction

**Goal:** Build a clean, self-consistent raw-JSON baseline + update dataset in `Backups/testing-codex-seed/` from `Backups/Elysium-raw/Data` using a reproducible builder script, without yet renaming entities or scrubbing `src/`.

#### 1.1 Implementation Tasks
1. **Reproducible Builder Script (`tests/scripts/build_testing_codex_seed.py`):**
   - Extract and split slices from `Backups/Elysium-raw/Data` into `Backups/testing-codex-seed/Data/` and `Backups/testing-codex-seed/Update/` (preserving valid DCE v10 headers, `channel`, `guild`, `dateRange`, and accurate `messageCount`):
     - **RP Category (`14# The Twisted Viper Bar`):** Split before `Full Moon` thread creation so `Data/` holds base messages across `barside`, `back-of-bar`, `bar-tables`, `A Toast to Emnity`, and `Conversation`, while `Update/` appends new messages to `barside` & `bar-tables`, updates threads `A Toast to Emnity` & `Conversation` (leaving parent `back-of-bar` unchanged), and creates `Full Moon` (`ThreadCreated`).
     - **Chatroom (`7# Group Chats/1# chatroom.json`):** Split the first 14 days (`2022-07-08`..`2022-07-21`, 1,423 msgs) into `Base` (`2022-07-08`..`2022-07-17`, 1,048 msgs) in `Data/` and `Update` (`2022-07-20`, 375 msgs) in `Update/`.
     - **DMs & Calls (`8# Text and Calls/`):**
       - `1# dm-1.json`: `Base` (`2022-07-11`..`2022-07-13`, 148 msgs) in `Data/` + `Update` (`2022-07-15`, 37 msgs) in `Update/`.
       - `2# dm-2.json`: `Base` (`2022-07-13`..`2022-07-15`, 37 msgs) in `Data/` + quiet `Update` (0 new msgs) in `Update/`.
       - `7# lets-call.json`: `Base` (`2022-08-20`..`2022-08-27`, 191 msgs) in `Data/` + `Update` (`2022-08-29`..`2022-09-02`, 255 msgs) in `Update/`.
     - **Events (`Event 1` in `Data/`, `Event 2` in `Update/`):**
       - `Data/` (`Current Event` real category): 4 channels (`yule-ballroom-2` [960 msgs w/ pinned], `yule-ball-3` [190 msgs], `gryffindor-common-room` [226 msgs], `great-hall` [239 msgs]) from `2024-01-01T17:59`–`2024-01-02T07:08`.
       - `Update/`: `yule-ball-3` and `great-hall` demoted to `Event Storage` (0 new messages); `yule-ballroom-2` (472 msgs) and `gryffindor-common-room` (116 msgs) + full `3-1# Oh no, not you.json` thread (all 26 msgs, `2024-01-21`..`2024-03-09`) remain in `Current Event`; new `ballroom` channel created in `Current Event` holding the 406 Event 2 messages extracted from `great-hall`.
   - **Inject Schema-Authentic Edge Cases:** Copy exact DCE v10 shapes from `Backups/Elysium-raw/Data` (`Reply` from `12# Dorm_ ALDEN (MEN)/7# ryus-room.json`, `embed` from `12# Dorm_ ALDEN (MEN)/8# tamas-room.json`, `sticker` from `6# EVENT/2# stalls-and-games.json`).
   - **Metadata & Curation Seed (`Info/`):**
     - Trim `Info/character_list.json` (using `Backups/Elysium-raw/Info/character_list.json` or `Elysium-sql-tests-clean/Info/character_list.json` as source) to characters active in the selected slices, **intentionally omitting 1–2 active characters** so the indexing pipeline discovers and creates them naturally (no aliases/tags), plus keeping 2 intentional unused entries (for pruning tests), while preserving `oc`, `canon`, `active`, `inactive`, `alter_ego`, `familiar`, `npc`, and `has_other_writers`.
     - Generate `Info/backup_info.json` (using real categories — **zero** `events_category`), `backup_config.json` (matching real categories + `dmCategories`), and `Info/seed_curation.json` (replacing `bad_messages.json`, `bad_end_messages.json`, and `fixed_messages.json` with pre-curated overrides, manual/resolved `scene_issues`, manual `flagged_messages`, and writer-to-Discord-ID links).
   - *Note:* `test_db_upgrades.py`'s `TestV7ToV8UpgradeAndLegacyEventsBackfill` synthesizes its own isolated v7 SQLite DB and does not require `testing-codex-seed` to retain `events_category`.

#### 1.2 Verification Gate
- Run `.venv\Scripts\python.exe tests/scripts/build_testing_codex_seed.py` and verify output counts (`Data/` + `Update/` message counts, zero `events_category`, zero `smallId`s in raw JSONs, presence of `Reply`/`isPinned`/`embed`/`sticker`/`ThreadCreated`, and 1–2 omitted active characters in `character_list.json`).
- `.venv\Scripts\python.exe -m compileall src tests`

#### 1.3 Implementation Summary (Phase 1)
- Created [`tests/scripts/build_testing_codex_seed.py`](../tests/scripts/build_testing_codex_seed.py) and generated `Backups/testing-codex-seed/` (`Data/`: 3,481 msgs across 4 real categories / 11 channels / 2 threads; `Update/`: 1,707 msgs across 5 real categories / 12 channels / 4 threads; total: 5,188 msgs; zero `events_category`, zero `smallId`s).
- Split RP (`14# The Twisted Viper Bar`), Chatroom (`7# Group Chats/1# chatroom.json`: 1,048 Base + 375 Update), DMs & Calls (`8# Text and Calls/`: `dm-1` 148+37, `dm-2` 37+0, `lets-call` 191+255), and Events (`6# Current Event` Event 1: 960+190+226+239; Event 2: `yule-ballroom-2` 472, `ballroom` 406, `gryffindor-common-room` 116 + `3-1# Oh no, not you.json` 26, plus `yule-ball-3` & `great-hall` demoted to `28# Event Storage` with 0 new msgs).
- Injected schema-authentic `Reply`, `embed`, and `sticker` messages into `Data/14# The Twisted Viper Bar/1# barside.json` (preserving `isPinned` + `ChannelPinnedMessage` in `yule-ballroom-2` and `ThreadCreated` in `back-of-bar`/`bar-tables`).
- Generated `Info/character_list.json` (46 top-level entries preserving all 8 tags, omitting `Severin Abendroth` + `Tupperbox` in `Data/` and `Maca but DL` in `Update/` for natural auto-discovery, and keeping unused `Reiji Sakamaki` + `Hissy` for pruning), `Info/backup_info.json`, `backup_config.json`, and `Info/seed_curation.json` (2 resolved overrides, 1 manual flagged message, 1 manual + 1 resolved `SceneIssueModel`, and 43 `writer_discord_links`).
- *Phase 2 note:* Dry-run seeding showed `src/db/upgrade.py`'s `_populate_skeletons_and_collect_users` treats `"discriminator": "0000"` as `is_bot_flag = True`, which previously left `seen_discord_users` reliant on `bad_messages.json`; Phase 2's `seed_test_backup()` update should use `assign_ids_in_memory(..., seen_users_acc=...)` + `fix_bad_messages()` cleanly.

---

### Phase 2: Metadata Anonymization & `src/` Privacy Scrubbing

**Goal:** Anonymize every real server, backup, category, channel, thread, character, writer, user, and webhook identity in `Backups/testing-codex-seed/` and remove all real user IDs and server names/IDs from `src/` and `ui/`.

#### 2.1 Implementation Tasks
1. **Deterministic Anonymizer Mapping & HP Muggle-University Theme (`tests/scripts/build_testing_codex_seed.py` or paired transform):**
   - Apply a **"Harry Potter characters in a Muggle university"** naming scheme across `server_name`, `backup_name`, categories/channels/threads (eliminating `NSFW Events` and sensitive thread titles), and `character_list.json` — rebalancing several originally-`oc` slots into recognizable **Canon** HP characters (e.g., *Harry Potter*, *Hermione Granger*, *Ron Weasley*, *Draco Malfoy*, plus HP-style `familiar` entries like *Hedwig*/*Crookshanks*) while retaining clear `oc`, `alter_ego`, `npc`, `has_other_writers`, and `active`/`inactive` variety.
   - Replace `server_id`, `backup_id`, all category/channel/thread snowflakes, all human author & mention IDs/usernames/nicknames, all webhook snowflake IDs, all writer names, and all `cdn.discordapp.com` avatar URLs (`null` or safe static placeholder) across `Data/`, `Update/`, `Info/`, and `backup_config.json`.
   - Maintain a deterministic mapping table (stored in `tests/fixture_constants.py` / generator config, never real IDs in `src/`) so IDs remain valid 17–19 digit Discord snowflakes where snowflake validation applies.
2. **Scrub `src/` Public-Repo Leaks:**
   - `src/db/test_backup_service.py`: Remove the hardcoded 20-ID / 40-alias `DISCORD_USER_ID_LINKS` dict (read writer-to-Discord-ID links from `Info/seed_curation.json` instead); update `seed_test_backup()` to run `fix_bad_messages()` + `index_scenes()` naturally and apply `Info/seed_curation.json` (keeping legacy `fixed_messages.json` / `bad_messages.json` / `bad_end_messages.json` fallback only if explicitly present for `seed_v5_test_backup()` compatibility); update `stage_tmp_test_data_root()` and `reset_test_backup_dir()` to use `testing-codex` / `testing-codex-seed` without embedding `(+18) Diabolik: Elysium` or `el_meu_server`.
   - `src/utils/tricks.py` & `src/server.py`: Replace `_ELYSIUM_TEST_BACKUP_ID`, `TEST_BACKUP_ID`, and `Backups/Elysium-sql-tests(-clean)` references with the new `testing-codex` / `testing-codex-seed` ID and paths; register `testing-codex` in `Backups/backups_index.json` (keeping `Elysium-sql-tests` untouched until user cleans up manually).
   - `ui/src/features/admin/AdminTab.tsx`: Update the displayed test-backup name from `Elysium-sql-tests` to `testing-codex`.

#### 2.2 Verification Gate
- Run a privacy scan over `Backups/testing-codex-seed/` and `src/` confirming zero matches for real server IDs (`857848490683269161`, `442481942794076161`), real server names (`Diabolik`, `Elysium`, `el_meu_server`), real user IDs (`DISCORD_USER_ID_LINKS`), real writer handles, or `cdn.discordapp.com/avatars/` URLs.
- `.venv\Scripts\python.exe -m compileall src tests`
- `npm.cmd --prefix ui run build`

#### 2.3 Implementation Summary (Phase 2)
- Updated [`tests/scripts/build_testing_codex_seed.py`](../tests/scripts/build_testing_codex_seed.py) with the deterministic **Hogwarts University** metadata mapping (`serverId`: `910000000000000001`, `backupId`: `2026120501`, `serverName`: `Hogwarts University`, 5 categories `9101...`, 12 channels `9102...`, 4 threads `9103...`, 24 human Discord users `9104...`, 13 webhook IDs `9105...` keeping `Tupperbox`, 55 guild roles `9106...`, 46 top-level + 7 `other_versions` sub-entries in `Info/character_list.json` [5 `has_other_writers` variants + `Padfoot` + `Crookshanks`, seeding 51 top-level + 2 nested rows before auto-discovery adds `Tupperbox` + `Severin Night` -> 53 top-level + 2 nested in SQLite], `avatarUrl`/`iconUrl` set to `null`, thread starter IDs replaced with timestamp-aligned snowflakes, and attachment/embed/reference channel IDs & character-named attachment filenames scrubbed).
- Re-ran `.venv\Scripts\python.exe tests/scripts/build_testing_codex_seed.py`, regenerating `Backups/testing-codex-seed/` cleanly (`Data/`: 3,481 msgs, `Update/`: 1,707 msgs, total: 5,188 msgs) with anonymized folder/file paths and zero stale files; registered `testing-codex` (`2026120501`) in [`Backups/backups_index.json`](../Backups/backups_index.json) (keeping `Elysium-sql-tests` untouched) and initialized/seeded `Backups/testing-codex/`.
- Scrubbed public-repo leaks in [`src/db/test_backup_service.py`](../src/db/test_backup_service.py) (removed hardcoded `DISCORD_USER_ID_LINKS`, updated `stage_tmp_test_data_root()` and `reset_test_backup_dir()` to `testing-codex`/`testing-codex-seed`, updated `seed_test_backup()` to run `assign_ids_in_memory(..., seen_users_acc=...)` + natural flagged detection + `index_scenes(..., rescan_json=True)` and apply `Info/seed_curation.json` with legacy `Info/` fallback retained for `seed_v5_test_backup()`), [`src/utils/tricks.py`](../src/utils/tricks.py), [`src/server.py`](../src/server.py), [`src/find_writer_links.py`](../src/find_writer_links.py), [`src/deprecated/migrate.py`](../src/deprecated/migrate.py), [`src/deprecated/inject_category.py`](../src/deprecated/inject_category.py), [`src/deprecated/test_discord.py`](../src/deprecated/test_discord.py), and [`ui/src/features/admin/AdminTab.tsx`](../ui/src/features/admin/AdminTab.tsx).
- Verified: privacy scan over `Backups/testing-codex-seed/` (excluding message `content`) and `src/` returned `0` hits; `.venv\Scripts\python.exe -m compileall -q src tests` passed; `npm.cmd --prefix ui run build` passed; `reset_test_backup_dir()` + `seed_test_backup("2026120501")` succeeded (`28` scenes, `21` sessions, `1` event, `9` flagged messages, `5` scene issues, `18` seen users, `21` linked writers, and natural auto-discovery of `Tupperbox` + `Severin Night`).

---

### Phase 3: Test Harness & 14-Suite Migration

**Goal:** Decouple the test suites from hardcoded fixture values via `tests/fixture_constants.py`, wire `reset_test_backup.py` / `seed_test_backup.py` / mock Discord server to `testing-codex-seed`, and pass all 14 backend test suites.

#### 3.1 Implementation Tasks
1. **Centralized Fixture Constants (`tests/fixture_constants.py`):**
   - Define single-source-of-truth constants for backup/server IDs & names, category/channel/thread IDs & names, anonymized characters/writers/users, and expected baseline & post-update scene/session/event/flagged counts.
2. **Test Harness Updates (`tests/reset_test_backup.py`, `tests/seed_test_backup.py`, `tests/test_env.py`):**
   - Update `seed_v5_test_backup()` in `tests/seed_test_backup.py` to read from `Backups/testing-codex` using `tests/fixture_constants.py` (removing `14# The Twisted Viper Bar` / `1013915163423932496` hardcoding).
   - Update `stage_tmp_test_data_root` tests in `tests/test_db_models.py` and `MockDiscordGuild` / fixtures in `tests/test_env.py`.
   - Refactor `ElysiumMockDiscordServer` in `tests/test_pipeline_sync.py` (rename cleanly, e.g., `DemoMockDiscordServer` with alias if needed) to synthesize guild/categories/channels/threads/members from `Backups/testing-codex-seed` and `tests/fixture_constants.py` (including dynamic channel moves between `Current Event` and `Event Storage` and the new `ballroom` channel in `Update/`).
3. **Update All Dependent Test Suites:**
   - Migrate hardcoded IDs, names, and expected counts across `test_api_core.py`, `test_api_curation.py`, `test_api_maintenance.py`, `test_db_models.py`, `test_db_upgrades.py`, `test_import_curation.py`, `test_indexing_rules.py`, `test_pipeline_extractor.py`, `test_pipeline_sync.py`, `test_security_audit.py`, `test_security_auth.py`, `test_security_hardening.py`, and `test_security_rbac.py` to import from `tests/fixture_constants.py`.
   - Add targeted assertions covering the newly included edge cases: `dmCategories` indexing/handling, pinned event message, long-running event thread duration boundary, Event 1 → Event 2 channel demotion & non-overlapping `ballroom` channel, `Reply` / `embed` / `sticker` skeleton flags, unattributed Tupperbox auto-discovery, and `seed_curation.json` pre-curated state.
   - Keep `test_db_upgrades.py`'s synthetic v7→v8 `events_category` backfill tests intact and self-contained.

#### 3.2 Verification Gate
- `.venv\Scripts\python.exe -m compileall src tests`
- `.venv\Scripts\python.exe -m unittest discover tests` (`NotificationTimeoutSeconds: 300`) — all 14 suites pass with 0 failures/errors.
- `.venv\Scripts\python.exe tests/reset_test_backup.py`

#### 3.3 Implementation Summary (Phase 3)
- Created [`tests/fixture_constants.py`](../tests/fixture_constants.py) as the single source of truth for `testing-codex` (`2026120501`) / `Hogwarts University` (`910000000000000001`), category/channel/thread IDs and names, sample writer/character/NPC/auto-discovered entities, edge-case message anchors, and baseline/post-update expected counts.
- Updated test harness in [`tests/seed_test_backup.py`](../tests/seed_test_backup.py) (`seed_v5_test_backup()` defaults to `TEST_BACKUP_ID`, reads `Info/seed_curation.json` with legacy fallback, and removes hardcoded legacy channel/category IDs) and [`tests/test_env.py`](../tests/test_env.py) (`_is_sqlite_fixture_locked`, `has_local_test_backup_fixture`, `skip_in_production_or_missing_fixture` use `TEST_BACKUP_NAME` / `TEST_SEED_DIR_NAME`; `has_local_live_backup_fixture` preserved for optional local live backups).
- Refactored `ElysiumMockDiscordServer` to `DemoMockDiscordServer` in [`tests/test_pipeline_sync.py`](../tests/test_pipeline_sync.py) to synthesize guild/categories/channels/threads/members from `Backups/testing-codex-seed` (`Data/` + `Update/`, including dynamic moves of `gala-lounge` and `main-auditorium` between `Current Event` and `Event Storage`, new `east-quad-hall`, and `_dce_msg_to_raw_discord` mapping for `Reply` type `19`, `ChannelPinnedMessage` type `6`, `ThreadCreated` type `18`, and webhook fallback).
- Migrated all dependent backend test suites to `tests/fixture_constants.py`: [`tests/test_api_core.py`](../tests/test_api_core.py), [`tests/test_api_curation.py`](../tests/test_api_curation.py), [`tests/test_api_maintenance.py`](../tests/test_api_maintenance.py), [`tests/test_db_models.py`](../tests/test_db_models.py), [`tests/test_db_upgrades.py`](../tests/test_db_upgrades.py) (keeping `TestV7ToV8UpgradeAndLegacyEventsBackfill` intact), [`tests/test_import_curation.py`](../tests/test_import_curation.py), [`tests/test_indexing_rules.py`](../tests/test_indexing_rules.py), [`tests/test_pipeline_extractor.py`](../tests/test_pipeline_extractor.py), [`tests/test_pipeline_sync.py`](../tests/test_pipeline_sync.py), [`tests/test_security_auth.py`](../tests/test_security_auth.py), [`tests/test_security_hardening.py`](../tests/test_security_hardening.py), and [`tests/test_security_rbac.py`](../tests/test_security_rbac.py) (`test_security_audit.py` and `test_security_headers.py` required no fixture changes). Also updated `test_admin_run_python_tests` in `test_api_core.py` for the async/background-thread `run_python_tests()` + `get_python_tests_status()` API, updated `_create_backupless_tmp_backup()` in `test_api_curation.py`, and added targeted edge-case assertions for `dmCategories`, `Full Moon` parent-channel deletion, pinned event message + `Reply`/`embed`/`sticker` skeleton flags, Event 2 `Oh no, not you...` duration boundary & `get_events()` nested thread serialization, Event 1 -> Event 2 channel demotion + `east-quad-hall`, `Harry Potter (Sam Alt)` auto-discovery, and `seed_curation.json` pre-curated state.
- Verified: `.venv\Scripts\python.exe -m compileall -q src tests` passed; `.venv\Scripts\python.exe -m unittest discover tests` ran `273` tests in `61.495s` (`OK`, `skipped=1` for `test_get_backup_path_resolution` in `test_db_models.py` when optional local live backups `Elysium` + `el_meu_server` are absent); `.venv\Scripts\python.exe tests/reset_test_backup.py` restored `Backups/testing-codex` cleanly.

---

### Phase 4: Isolated Message Prose Anonymization

**Goal:** Perform a clean, isolated, easily revertible find-and-replace pass over message `content` in `Backups/testing-codex-seed/` (character names, writer names, and role/user mention strings) so the dataset is completely safe as a public Demo Codex.

#### 4.1 Implementation Tasks
1. **Word-Boundary & Markdown-Safe Prose Scrubbing:**
   - Apply a deterministic, ordered replacement dictionary (longest names/phrases first, case-aware word boundaries) across `content` fields in `Backups/testing-codex-seed/Data/` and `Update/`.
   - Preserve all formatting and structural tokens (` ```End``` `, `*End*`, `((...))`, `//...`, Discord `<@id>` mentions updated in Phase 2, markdown emphasis).
2. **Prose Privacy Verification & Regression Check:**
   - Verify no real character names, writer handles, or server names remain in `Data/` or `Update/` message `content` (except verified false-positive common English words if any are explicitly allowlisted).
   - Re-seed `Backups/testing-codex` and verify that scene/session/event/flagged counts remain identical to Phase 3 (prose replacement must not alter segmentation boundaries or OOC detection).
   - Keep this phase in its own dedicated git commit so `git revert` can roll back prose edits cleanly without touching Phase 1–3.

#### 4.2 Verification Gate
- Run prose privacy audit script over `Backups/testing-codex-seed/`.
- `.venv\Scripts\python.exe -m unittest discover tests` (`NotificationTimeoutSeconds: 300`) — 100% pass with identical counts to Phase 3.
- `.venv\Scripts\python.exe tests/reset_test_backup.py`

#### 4.3 Implementation Summary (Phase 4)
- Added a single-pass, longest-first, case-aware, word-boundary & markdown-safe prose scrubber (`_build_prose_scrubber()` + `_scrub_prose()`) in [`tests/scripts/build_testing_codex_seed.py`](../tests/scripts/build_testing_codex_seed.py) and invoked it on message `content` and embed text fields (`title`, `description`, `author.name`, `footer.text`, `fields[].name`/`value`) inside `_anonymize_message()`.
- Scrubbed real character full names, surnames, nicknames, typos (`Ophhelia`, `Yuuich`, `Kazier`, `Spectr`, `Zepplin`, `Liiiaaaaa`, `Rummiii`), real writer/Discord `@`handles (`@Oracle: [Semi-Hiatus] ...`, `@PRIM / Yui & Mifuyu \`, `@Slothy | Alrick | Lilly`, `@Hamsterin`, `@crown`, `@spacebrawler`, `@alpha melon`, `@Luke ...`, `@𝓝𝓮𝓾𝓷𝓼𝓲`, `@ᗢ .・。`, `@ルキ－Geezer Kei－博士`, `@૮(•͈⌔•͈)ა || Noah ⚜ Leonhart ⁀➴`, `Rei`), in-RP handles (`@Royal_Howls`, `Kumo9`/`kumo`), server/university/location/channel names (`Ryoutei Twilight University`, `Kaminashi City`, `The Twisted Viper Bar`/`Twisted Viper`/`Viper bar`, `#bar-tables`), and Discord message/attachment URL channel IDs (`858215486272962581`, `858215752872099840`, `995184071300886558`), while preserving structural tokens (` ```End``` `, ` ```EVENT END``` `, ` ```END THREAD``` `, `((...))`, `//...`, `tul!edit`, failed-tupper `Name:` prefixes, and markdown emphasis) and avoiding collisions with common English words.
- Re-ran `.venv\Scripts\python.exe tests/scripts/build_testing_codex_seed.py` to regenerate `Backups/testing-codex-seed/` (`1,665` messages modified, `3,964` replacements applied across `5,188` total messages).
- Verified via prose privacy audit over all `29` `Data/`+`Update/` JSONs and `4` `Info/`/config JSONs: `0` forbidden real Discord IDs and `0` real character/writer/server leaks (verified allowlisted non-PII contexts: `"barside"` x2 as physical bar side, `"Akira jacket"` x1 anime reference, `"poisonous pit viper"` x1 metaphor, `"rebellious/holy/competitive/got the spirit"` x5 English noun, `"Wee-yuu-nose-kei"` x2 phonetic joke, and `"crown"` x16 physical prop/noun).
- Verified regression & reset: `.venv\Scripts\python.exe -m compileall -q src tests` passed; `.venv\Scripts\python.exe -m unittest discover tests` ran `273` tests in `64.184s` (`OK`, `skipped=1` optional live-backup `test_get_backup_path_resolution`), preserving identical baseline and post-update scene (`28`/`34`), session (`21`/`23`), event (`1`/`2`), character (`53`/`54` top-level), writer (`30`), and flagged (`9`) counts; `.venv\Scripts\python.exe tests/reset_test_backup.py` restored `Backups/testing-codex` cleanly.

---

### Phase 5 (N-1): Manual Live Testing, Demo Codex Review & Iterative Refinements

**Goal:** Seed `Backups/testing-codex`, start the local backend + frontend, and verify the Demo Codex interactively with the user (reviewing scenes, sessions, events, character list, flagged messages, issue queues, and prose readability) until the user signs off to proceed to Phase 6.

#### Process & Exit Gate
- Main agent implements requested refinements directly with the user as reviewer.
- Run targeted verification + `.venv\Scripts\python.exe tests/reset_test_backup.py` before commits; log refinements in Section 4.
- **Exit Gate:** Proceed to Phase 6 (`initiative-docs`) only when the user explicitly confirms manual testing and refinements are complete (and manually retires/removes old `Backups/Elysium-sql-tests(-clean)` if desired).

#### 5.1 Refinements Applied (`build_testing_codex_seed.py`)
- **Stylized Unicode Display Names (`BOT_NAME_MAP` & `CHAR_SPEC`):** Updated 7 character display names to Hogwarts-themed Unicode variants (`Harry⚡Potter`, `「 ʜᴀʀʀʏ ᴘᴏᴛᴛᴇʀ ↯`, `🐍 𝔇𝔯𝔞𝔠𝔬 𝔐𝔞𝔩𝔣𝔬𝔶`, `[ 𝓡𝓸𝓷 𝓦 ]`, `Fred Weasley ✨`, `✴  🫜  𝐿𝓊𝓃𝒶 𝐿❀𝓋𝑒𝑔❀💗𝒹  🫜  ✴`, `◈ ━ ⸙ 𝙽𝚘𝚛𝚊 𝚃𝚊𝚔𝚊𝚑𝚊𝚜𝚑𝚒 ⸙ ━◈`) while keeping plain aliases in `CHAR_SPEC`.
- **Unified `Amina Yukimitsu` → `Elena Finch`:** Consolidated `Amina Yukimitsu` / `Amina` / `@ELEANOR` under `Elena Finch` / `@ELENA`.
- **PG-13 & Hogwarts-University Prose Polish:** Added content/curation scrubbing rules in `_build_prose_scrubber()` and `_build_seed_curation()` to replace vampire/NSFW/lore terms (`hunter` → `auror`, `demon` → `wizard`, `human` → `person`, `Lycan` → `Animagus`, `founder` → `wizard`, `Diggory Manor` → `dorms`, `m-front-gates` → `gryffindor-dorms`, `Pancake` → `Ginny`, plus explicit/biting phrase softening); regenerated `Backups/testing-codex-seed/` (`1,687` prose messages modified, `4,111` replacements).
- **Public Mirror Exclusion:** Added `tests/scripts/` to `.github/workflows/public-ignore.txt` so `build_testing_codex_seed.py` remains private reference-only in `socrates` without mirroring to `socrates-code`.

---

### Phase 6 (N): Full Validation & Canonical Documentation Update

**Goal:** Run the full validation suite cleanly after the final edit and update canonical documentation in `docs/` (`initiative-docs`).

#### Tasks
1. Full validation suite (`docs/testing.md`): `.venv\Scripts\python.exe -m compileall src tests`, `.venv\Scripts\python.exe -m unittest discover tests` (`NotificationTimeoutSeconds: 300`), `npm.cmd --prefix ui run build`, `npm.cmd --prefix ui run lint`, and `.venv\Scripts\python.exe tests/reset_test_backup.py`.
2. Update canonical `docs/*.md` (`docs/README.md`, `docs/testing.md`, and any owning subsystem docs referencing `Elysium-sql-tests(-clean)` or `bad_messages.json` / `fixed_messages.json` / `bad_end_messages.json` in test seeding) strictly following `docs/README.md` §4 (final shipped state only).

---

## 4. Progress & Revision Log

| Phase | Implementer | Reviewer | Test Run Summary | `reset_test_backup.py` Run? | Commit Hash | Notes |
|---|---|---|---|---|---|---|
| **Plan & Preflight** | Main Agent + User | User Approved | N/A | N/A | — | Working doc created from approved artifact |
| **Phase 1** | `phase1-impl` (`gemini-4-hydrogen-high`) | `phase1-review` (`gemini-4-hydrogen-high`) | `build_testing_codex_seed.py` (`base=3481`, `update=1707`, `total=5188`), `compileall src tests` passed | Yes | `70726e2` | Approved after 1 review cycle (`_build_rp_slices` return type & worklog summary counts fixed) |
| **Phase 2** | `phase2-impl` (`gemini-4-hydrogen-high`) | `phase2-review` (`gemini-4-hydrogen-high`) | Privacy scan (`0` hits), `compileall`, `ui build`/`lint`, `seed_test_backup("2026120501")` passed | Yes | `53069b0` | Approved after 1 review cycle (attachment/embed IDs, docstring handle, worklog count fixed) |
| **Phase 3** | `phase3-impl` (`gemini-4-hydrogen-high`) | `phase3-review` (`gemini-4-hydrogen-high`) | `compileall src tests`, `unittest discover tests` (`273` ran, `1` optional live-backup skip, `0` failures) | Yes | `57eea1d` | Approved after 1 review cycle (worklog alias note & Event 2 nested thread `get_events()` test) |
| **Phase 4** | `phase4-impl` (`gemini-4-hydrogen-high`) | `phase4-review` (`gemini-4-hydrogen-high`) | Prose privacy audit (`0` leaks), `compileall`, `unittest discover tests` (`273` ran, `1` skip, `0` failures) | Yes | `829cb00` | Approved after 1 review cycle (`Rosen` -> `Granger` added for `team Rosen`) |
| **Phase 5** | User + Main Agent | User | `build_testing_codex_seed.py` (`4,111` prose replacements), `unittest discover tests` (`273` ran, `1` skip, `0` failures) | Yes | `467fbf8`, `656a180` | Unicode `BOT_NAME_MAP`/`CHAR_SPEC` variants, `Amina`→`Elena` unification, PG-13/HP prose polish, `tests/scripts/` in `public-ignore.txt`, manual dataset swap (`656a180`) |
| **Phase 6** | Main Agent | — | `compileall`, `unittest discover tests` (`273` ran, `1` skip, `0` failures), `ui build`/`lint`, `reset_test_backup.py` passed | Yes | `785719d` | Canonical `docs/` (`README.md`, `testing.md`, `backend.md`, `database.md`) updated; full mapping snapshot saved to `docs/audits/2026-12-14_testing-codex_anonymization-mapping.md` |
| **Post-Phase 6 Polish** | Main Agent | User | `ui build`/`lint` passed (0 errors) | N/A | `Committed` | Combined Admin UI to **Reset Testing Codex** (reset-then-seed), removed pre-commit `reset_test_backup.py` instructions from `AGENTS.md`, `.agents/skills/`, and `docs/testing.md` |
