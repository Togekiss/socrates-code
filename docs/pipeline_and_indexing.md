# Extraction Pipeline, Storage Modes & Indexing Engines

This document specifies how Socrates synchronizes Discord servers, stores message history across its three storage modes, resolves Tupperbox characters and curator overrides in memory, and segments narrative scenes, chatroom sessions, and multi-channel events.

---

## 1. Storage Modes (`backupless`, `full`, `offline`)

| Aspect | `backupless` (Default) | `full` | `offline` |
|---|---|---|---|
| **Structural Index (`skeletons.sqlite`)** | Yes (`WITHOUT ROWID`, zero prose) | Yes | Yes |
| **Raw Channel JSON (`Data/*.json`)** | Omitted | Atomic flat `<discord_id>.json` (or `--human-friendly-paths` / legacy) | Preserved locally under `Data/` |
| **Discord API Connectivity** | Live incremental sync, refresh, and `/full-content` hydration | Live incremental sync, refresh, and local/API hydration | Disconnected (all Discord-facing API routes return `400`) |
| **Re-indexing Source** | `skeletons.sqlite` | `skeletons.sqlite` (or `Data/*.json` with `--rescan-json`) | `skeletons.sqlite` (or `Data/*.json` with `--rescan-json`) |
| **Archive Conversion** | One-way to `offline` via `POST /archive` (`--archive`, downloads missing `Data/`) | One-way to `offline` via `POST /archive` (final local snapshot, no Discord calls) | Terminal archival state (`PUT /config` blocks `storageMode` edits) |

- **Storage-Mode Immutability:** `storageMode` is chosen at backup creation (`GlobalConfigSchema` / `BackupModel.storage_mode`). `PUT /api/backups/{id}/config` rejects `storageMode` changes (`400`); transitioning into `"offline"` is exclusively a one-way action via `POST /api/backups/{id}/archive`.
- **Default Flat Paths & Legacy Preservation:** In `"full"` and `"offline"` modes, new channels export to `Data/<channel_discord_id>.json` unless `--human-friendly-paths` is passed, while any channel file already present on disk keeps its recorded `ChannelModel.path`.

---

## 2. Native Discord Extraction & Resumable Sync (`discord_extractor.py` + `backup_server.py`)

```mermaid
flowchart LR
    API["Discord REST API v10"] -->|DiscordExtractor| Sync["Per-Channel Orchestrator<br/>(backup_server.py)"]
    Sync -->|In-Memory IDs & Flags| Skel[("skeletons.sqlite<br/>(WITHOUT ROWID)")]
    Sync -.->|full & --archive| JSON["Data/<discord_id>.json"]
    Skel --> Overlay["In-Memory Override Overlay<br/>(fix_bad_messages.py)"]
    Overlay --> Engines["index_scenes / index_sessions / index_events"]
    Engines --> DB[("backup.sqlite<br/>(Schema v8)")]
```

### 2.1 Authentication, Locks & Telemetry
- **Fail-Fast Token & Intent Validation:** [`DiscordExtractor`](../src/discord_extractor.py) requires a valid Bot token (user tokens are rejected) and verifies `ApplicationFlags.GATEWAY_MESSAGE_CONTENT` (or `GATEWAY_MESSAGE_CONTENT_LIMITED`) before extracting messages. Guild member sync (`seen_discord_users`) uses `GUILD_MEMBERS` when granted and falls back gracefully on `HTTP 403` by harvesting authors from observed messages.
- **Cross-Process `.sync.lock` & Mode-Enforced Resume:** [`backup_server.py`](../src/backup_server.py) acquires an OS-checked `.sync.lock` PID lockfile (`is_sync_lock_held()`) and records `BackupModel.active_sync_mode` (`"incremental"`, `"refresh_discord"`, or `"archive"`). Interrupting a run (`POST /api/backups/{id}/cancel` or `SIGINT`) triggers `_watch_stop` + `stop_event`, cancelling active fetch tasks without partial channel commits and leaving `sync_status = "paused"` with completed channels persisted. Resuming (`--resume`) validates and replays under the recorded `active_sync_mode`.
- **Rate-Limit Buckets & Telemetry:** `AsyncTokenBucket` coordinates global and per-route rate limits with bounded `Retry-After` waits and `429`/5xx retries, emitting cooldown-throttled `[Throttle notice]` warnings and an `API wait summary:` log block on completion, pause, or failure.

### 2.2 Topology Sync, 24h Lookback & Deletion vs. Exclusion
1. **Topology & Real-Category Event Slots:** `fetch_server_topology()` syncs categories, channels, forums, and threads (`--relative-positions`, `--discover-all-threads` / `--no-discover-all-threads`). Channels in `eventCategories` keep their real Discord `GuildCategory` parent rows in `channels` (`indexed_kind = "event"`) and receive deterministic `event-1..N` display slots ordered by numerical channel snowflake ID (`int(channel_id)`), keeping existing slot assignments stable across runs.
2. **Deletion vs. Category Exclusion:**
   - `ChannelModel.is_deleted = True` is set **strictly** when a channel is absent from Discord topology or returns HTTP `404`.
   - Channels moved out of `categoriesToKeep` or into `categoriesToIgnore` receive `ChannelModel.is_excluded_move = True` without marking `is_deleted`, and unselected categories that still exist on Discord are preserved during incremental runs.
3. **24-Hour Snowflake Lookback & Quiet-Channel Skip:** Quiet channels whose latest Discord message matches `ChannelModel.last_message_id` skip batch HTTP fetches (`should_skip_channel_sync`). Active channels fetch forward from `compute_effective_after_snowflake(last_message_id)` (`min(last_message_id, now - 24h)`), reconciling recent edits and flagging lookback/rescan disappearances with `SkeletonFlags.IS_DELETED`.
4. **Archive-Safe `Full History Refresh` (`--rescan-discord`):** Rescans history from message `"0"` without deleting or pruning `Data/` files. In `"full"` mode, `extend_channel_json_atomic(..., overwrite=False)` non-destructively merges updates into existing JSON files per committed channel, leaving pre-existing archives intact if verification fails.
5. **Rule 4 Role-Change Re-Indexing:** When a channel switches classification role (`scene` ↔ `session` ↔ `event`), `collect_channel_role_changes()` / `cleanup_channel_for_role_change()` removes incompatible scenes/issues and forces full-channel re-indexing.

---

## 3. In-Memory Character Resolution, Overrides & Hydration

- **Tupperbox Resolution (`assign_ids.py`):** `assign_ids_in_memory()` identifies webhook posts sent by Tupperbox characters during sync, assigns compact sequential integer `char_id` values (`< 10000`), registers new characters and aliases in `backup.sqlite`, and aggregates human posters into `seen_discord_users`.
- **Non-Destructive Skeleton Overlay (`fix_bad_messages.py` + `scene_service.py`):** During indexing and count recomputation, `prepare_channel_skeletons()` overlays resolved `FlaggedMessageModel` rows (`override`, `ignored`, `kept`, with precomputed 14-bit `override_flags`) in memory via `resolve_effective_skeleton()`. Neither `skeletons.sqlite` nor `"full"` mode `Data/*.json` files are mutated by curator overrides.
- **Auto-Flagging Scope:** Non-tupper dialogue and OOC boundary anomalies (`failed_tupper`, `ooc_boundary`, `ooc_message`) are auto-flagged only in standard RP channels; channels under `chatroomCategories` and `eventCategories` skip auto-flagging.
- **Excerpt Truncation & Role-Hydrated On-Demand Fetch:** Message previews and `flagged_messages.content` store up to 250 characters (`is_excerpt_truncated` tracks longer posts). In `"backupless"` mode, opening Promote (`GET /api/backups/{id}/flagged-messages/{msg_id}/full-content`) or creating manual splits/flags hydrates the full message via `DiscordExtractor.fetch_message()`, resolving Discord `@role` mentions with a `300s`-cached `fetch_guild_roles()` lookup (or reads local JSON when `backup_allows_local_json()` is true).

---

## 4. Segmentation Engines

All three engines operate over normalized `MessageSkeletonModel` streams from [`skeletons.sqlite`](database.md#34-companion-skeletonssqlite-schema) overlaid with curator overrides, enabling sub-second offline re-indexing via `POST /api/backups/{id}/reindex` (with optional `rescan_json=True` in `"full"`/`"offline"` modes to rebuild skeletons from `Data/*.json`).

### 4.1 Narrative RP Scenes (`index_scenes.py`)
Evaluated in $O(M)$ linear time over non-chatroom, non-event channels:
- **Threads (`type != "GuildTextChat"`):** Treated as single coherent scenes (`"closed"` if the final `Default` message has `HAS_END_TAG`, otherwise `"open"`), attributing all participating tuppers.
- **Text Channels — Phase 1 (Explicit Boundaries):**
  1. Skips non-`Default` system messages and standalone role pings (`IS_MENTION_ONLY`).
  2. Excludes leading non-tupper attachment setup banners (`IS_BANNER`) prior to any tupper message in a block.
  3. Absorbs short standalone end tags (`IS_SHORT_END_TAG`, `<= 35` chars) at the start of a block onto the preceding closed block.
  4. Closes a candidate scene whenever `HAS_END_TAG` is set (`status = "closed"`); trailing unclosed dialogue becomes `status = "open"`.
- **Text Channels — Phase 2 (Roster & Start-Tag Sub-Segmentation):** Evaluates disjoint/changed prefix (`left_set`) and suffix (`right_set`) tupper ID sets (`author_id < 10000`) at candidate cut $k$:
  - **Auto-Split (`separate_roster`):** `left_set` and `right_set` are disjoint AND (both sides have $\ge 2$ tupper messages OR $k$ has `HAS_START_TAG`).
  - **Auto-Split (`start_tag_roster_change`):** $k$ has `HAS_START_TAG` and `left_set != right_set`.
  - **Soft Boundary Flagging (`soft_boundary`, no auto-split):** Flags `start_tag_same_roster` (`HAS_START_TAG` with `left_set == right_set`) or `roster_change` ($\ge 4$ tupper messages on each side sharing $\ge 1$ anchor character while characters both enter and leave).
- **Binary Resolution & Symmetrical Reopen (`curation_service.py`):** Scene issues store only the final decision (`split` vs `merged`), computing `is_action_performed(kind, resolution)` deterministically and symmetrically undoing merges/splits on reopen via Snowflake bounds. Manual adjacent merges via `SceneEditModal` record reversible resolved issues (`auto_split` / `inactivity_gap` / `merged`), preserving manual split boundaries across re-indexes.

### 4.2 Chatroom Sessions (`index_sessions.py`)
Channels in `admin.chatroomCategories` use a composite activity-trend model (`O(N)`) rather than RP `[START]`/`[END]` tags:
1. **Hard Upper Ceiling (`SESSION_HARD_CEILING_HOURS = 4.5`):** Any gap $\ge 4.5\text{h}$ always starts a new session.
2. **Status Tag Assist (`SESSION_TAG_ASSIST_HOURS = 1`):** Splits on gaps $\ge 1\text{h}$ when the opening message carries `[Online]` / `[Joined]` (`HAS_ONLINE_TAG`) or the prior message ended with `[Offline]` / `[Idle]` (`HAS_OFFLINE_TAG`).
3. **Local Activity Pace Spike (`SESSION_SPIKE_FLOOR_HOURS = 2.0`, `SESSION_SPIKE_RATIO = 80.0`):** Splits when gap $\ge 2.0\text{h}$ and $\ge 80\times$ slower than the rolling median over `SESSION_TEMPO_WINDOW = 10` messages, unless suppressed by an apology marker or same-author activity within 3 hours.
4. **Cold Silence Fallback (`SESSION_SILENCE_HOURS = 2.8`):** Splits on gaps $\ge 2.8\text{h}$ between different authors unless suppressed by `HAS_APOLOGY`.
5. **Apology & Continuation Filter (`HAS_APOLOGY` / `APOLOGY_CONTINUATION_PAT`):** Suppresses false splits on conversational return explanations (*"sorry, back"*, *"fell asleep"*).
6. **1-Message Session Merge & Participant Rules:** `merge_one_message_blocks()` merges single-message blocks into whichever adjacent session has the shorter gap when $< 4.5\text{h}$ (protecting manual split boundaries). Tupper-only participants (`include_non_tuppers=False`) are required; pure OOC chatter blocks with zero tuppers are omitted.

### 4.3 Multi-Channel Events (`index_events.py` + `event_service.py`)
Channels in `admin.eventCategories` use a 3-stage cross-channel engine:
1. **Stage 1 — Per-Channel Segmentation (`find_all_event_segments_in_channel`):** Cuts each `event-k` text channel on moderator `EVENT END` tags (`IS_EVENT_END` / `IS_MOD_END`, ignoring tupper `[END]` tags), inactivity gaps $\ge$ `EVENT_CHANNEL_GAP_HOURS` (`36.0h`), or banner setups after $\ge$ `EVENT_BANNER_GAP_HOURS` (`12.0h`). Merges 1-message setup banners within `EVENT_SETUP_MERGE_HOURS` (`72.0h`) and absorbs trailing moderator cleanup tags.
2. **Stage 2 — Cross-Channel Clustering (`cluster_segments_into_events`):** Groups contemporary text channel segments across `event-1..N` within `EVENT_CLUSTER_PROXIMITY_HOURS` (`18.0h`) start proximity or overlapping time windows sharing characters. Threads attach to overlapping parent-channel events without inflating event `start_at` / `end_at` bounds.
3. **Stage 3 — Character Movement Smoothing (`compute_event_movements`):** Interleaves Tupper messages chronologically across channels, compresses consecutive same-channel runs, smooths 1-message ping-pongs (`A(N) -> B(1) -> A(1) -> B(M)` → `A(N) -> B(M)`) and trailing 1-message returns, and persists curated event/channel names and split/merged event structures across re-indexes.

---

## 5. Selective Cross-Backup Import & Link Heuristics

- **Selective Same-Server Import (`import_service.py`):** `POST /api/backups` accepts `import_options` (`source_backup_id`, `import_writers`, `import_characters`, `import_curation`, `import_rbac`) validated by `ImportOptionsSchema` (`import_curation` requires `import_characters`). Writers, characters/groups, and RBAC copy pre-sync; scene/event curation is staged in `.pending_curation_import.json` (rolled back if sync launch fails), filtered by `prune_incompatible_pending_curation_imports()` against actual post-sync `ChannelModel.indexed_kind`, and applied by `finalize_curation_import_post_sync()`.
- **Writer Link Suggestions (`find_writer_links.py`):** Matches `SeenDiscordUserModel` entries and non-tupper `FlaggedMessageModel.author` metadata against writer names/aliases using numeric float confidence tiers (`0.95` exact match, `0.90` token match, `0.85` token overlap, `0.75` word-bounded substring), pairing cleanly with batch acceptance (`POST /writers/link-suggestions/accept-all`) and batch writer creation (`POST /writers/create-from-discord-users`).

---

## 6. Known Pitfalls & Quirks

- **Catastrophic Regex Backtracking:** Scene/session end-tag regexes (`END_PAT1`, `END_PAT2`) run over long, multi-paragraph RP messages with rich Markdown; they must remain strictly linear-time without nested quantifiers (`.*\n*.*`). `START_HEADER_PAT` normalizes `content[:300]` via `unicodedata.normalize("NFKD", ...)` first so mathematical bold/italic Unicode headers match ASCII patterns.
- **No Role-Ping or Time-Gap Splits in RP Scenes:** RP scenes deliberately **never** split on elapsed time gaps (scenes routinely span weeks of hiatus) or standalone `@role` pings (`MENTION_ONLY_PAT`).
- **Category Prefix Normalization (`^\d+#\s*`):** Legacy folder names/configs include numeric prefixes (`"7# Group Chats"`), whereas Discord API topology and `BackupForm` store unprefixed names (`"Group Chats"`). Always match categories via [`src/utils/path_safety.py`](../src/utils/path_safety.py) (`strip_category_prefix`, `expand_category_names`, `category_name_matches`).
- **Never Delete or Rename `Data/`:** Renaming or deleting `Data/` fails on GCS FUSE and Windows NTFS (`WinError 5`) and breaks archive guarantees. Use `extend_channel_json_atomic(..., overwrite=False)` and SQL deletion flags (`is_deleted`, `SkeletonFlags.IS_DELETED`).
- **1-Scene-Per-Channel Event Contiguity & Silence Suppression:** Merging events sharing a channel requires strict contiguity pre-validation (no intervening DB scene or RP message). Re-indexing checks `resolved_decisions` so user-approved merges suppress both auto-splits and 36-hour event silence cuts cleanly.
- **Pre-Marked `sync_status='syncing'` vs. `.sync.lock`:** `server.py` sets `sync_status = "syncing"` before spawning `backup_server.py` so UI polling updates immediately; `backup_server.py` and `is_backup_syncing()` rely on the OS-checked `.sync.lock` / active process table so they don't self-collide, while `synthesize_legacy_steps()` keeps `canRead` available once committed channels exist.
