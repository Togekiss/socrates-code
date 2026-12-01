# Database Architecture & Schema Reference

This document provides the definitive architectural specification for the Socrates database layer, located in [`src/db/`](../src/db).

---

## 1. Core Design Principles

The Socrates database uses an embedded SQLite architecture per backup managed by SQLAlchemy 2.0, split across two domain-focused files inside `Backups/<Name>/`: **`backup.sqlite`** (relational curation, metadata, channels, rosters, scenes, and issues) and **`skeletons.sqlite`** (compact `WITHOUT ROWID` structural message index). Its structure is defined by key design principles:

1. **17 Normalized Relational Tables (Schema v8) + 2 Skeleton Tables:** [`src/db/models.py`](../src/db/models.py) organizes backup metadata, configuration & RBAC entries, channel hierarchy, character rosters, scenes, review queues, flagged messages, seen Discord users, and schema version tracking across 17 tables in `backup.sqlite`, while [`src/db/skeleton_models.py`](../src/db/skeleton_models.py) maintains a companion 2-table `skeletons.sqlite` store on a separate `SkeletonBase` with zero circular imports.
2. **Surrogate Keys with Natural Uniqueness:** Every relational entity table in `backup.sqlite` uses an auto-incrementing integer surrogate primary key (`pk`) for internal foreign keys, while preserving Discord natural identifiers (`char_id`, `discord_id`, `message_id`, `event_key`) via composite unique constraints scoped to `backup_id`.
3. **Direct Sync State & Resumable Channel Cursors:** Backup sync lifecycle state (`storage_mode`, `sync_status`, `active_sync_mode`, `channels_total`, `channels_done`) lives directly on `backups`, while per-channel progress (`last_message_id`, `last_synced_at`, `sync_status`, `message_count`, `indexed_kind`, `is_excluded_move`) lives directly on `channels`. Sync commits one channel at a time so interrupted runs pause and resume without re-fetching completed channels.
4. **Three Storage Modes (`backupless`, `full`, `offline`) with Structural Message Skeletons:** `message_skeletons` (`WITHOUT ROWID` in `skeletons.sqlite`) stores only `(channel_discord_id, message_id, author_id, timestamp_unix, flags)` with a 14-bit `SkeletonFlags` bitmask—enabling complete incremental sync, offline re-indexing, scene count calculation, and soft-deletion tracking (`IS_DELETED`) without archiving raw `Data/*.json` files on disk. In `"full"` mode, complete DCE-compatible channel `.json` files are also maintained atomically under `Data/` using flat `<discord_id>.json` paths by default (with optional `--human-friendly-paths` or F2 preservation of existing on-disk legacy paths). Both `"backupless"` and `"full"` backups can perform a one-way archive conversion into `"offline"` (disconnected from Discord, re-indexable strictly from local JSON/skeletons).
5. **Self-Referencing Channel Hierarchy:** Categories, text channels, forums, and threads are modeled in a single `channels` table using a self-referencing `parent_pk` relationship scoped to `backup_id`. Event channels keep their real Discord `GuildCategory` parents and receive deterministic `event-1..N` display slots based on `indexed_kind == "event"`.
6. **Surrogate Scene IDs & Persisted Message Counts:** Scenes use `scenes.pk` (`id = str(pk)`) as their sole canonical identifier (indexed by `ix_scenes_channel_start_msg` on `(channel_pk, start_message_id)`), avoiding brittle renumbering bugs across re-indexes and curation merges/splits. `scenes.message_count` and `scene_participants.message_count` are precomputed and stored at index/curation time so `"backupless"` backups never scan raw JSON files to display counts.
7. **Decoupled Character Hierarchy vs Multi-Writer Groups:**
   - **True Hierarchies:** Supporting tuppers (alter egos, NPCs, familiars) use `characters.parent_pk` + `version_type`.
   - **Multi-Writer Characters:** Characters shared across writers use `character_groups` with `group_names`, eliminating arbitrary parentage and treating co-writers as siblings.
8. **Binary Boundary Resolutions with Timestamp State:** Issue status is derived directly from `resolved_at` (`resolved_at.is_(None)` = unresolved, `resolved_at.isnot(None)` = resolved). User decisions are stored in `resolution` as the final boundary state (`split` vs `merged`). Actions are calculated deterministically via `is_action_performed(kind, resolution)`, and reopening symmetrically undoes any performed action using Snowflake message bounds.
9. **In-Memory Override Overlay & Pure Soft Deletions vs. Category Moves:** Resolved `flagged_messages` (`override`, `ignored`, `kept`, `override_flags`) are overlaid non-destructively in memory on top of `MessageSkeletonModel` rows (`resolve_effective_skeleton`), keeping `skeletons.sqlite` purely faithful to Discord source state. Likewise, `channels.is_deleted` and `SkeletonFlags.IS_DELETED` track actual Discord deletion/`404`, while channels moved out of keep categories or into ignored categories are flagged via `channels.is_excluded_move = True` without conflating exclusion with deletion.
10. **Explicit Cascade & Nullification Rules:**
    - Deleting a writer sets `characters.writer_pk = NULL`.
    - Deleting a group sets `characters.group_pk = NULL`.
    - Deleting a character cascades to aliases (`character_names`), nested children (`parent_pk`), and scene participations (`scene_participants`). Member characters are **never** deleted when writers or groups are removed, and `prune_unused_characters()` explicitly unnests any surviving child characters (`parent_pk = NULL`) before deleting an unreferenced parent (plus removes groups left with zero members).
11. **Boundary Text Excerpts & On-Demand Hydration:** `scenes.start_excerpt` and `scenes.end_excerpt` store 250-character previews (and `flagged_messages.is_excerpt_truncated` tracks truncated content), accelerating scene browsing while allowing targeted full-content hydration on demand in `"backupless"` mode.

---

## 2. Entity-Relationship Diagram (ERD)

```mermaid
erDiagram
    backups ||--o{ backup_category_configs : "configures (keep/ignore/chatroom/event)"
    backups ||--o{ backup_rbac_entries : "authorizes (roles & users)"
    backups ||--o{ channels : "contains"
    backups ||--o{ seen_discord_users : "tracks"
    channels ||--o{ channels : "parent (cat > chan/forum > thread)"

    backups ||--o{ writers : "has"
    writers ||--o{ writer_aliases : "known as"
    writers ||--o{ characters : "writes (SET NULL on delete)"

    backups ||--o{ character_groups : "has"
    character_groups ||--o{ group_names : "known as"
    character_groups ||--o{ characters : "members (SET NULL on delete)"

    characters ||--o{ characters : "nests (parent_pk: alter_ego/npc/familiar)"
    characters ||--o{ character_names : "known as"

    backups ||--o{ events : "has"
    events ||--o{ scenes : "groups (event_pk)"
    channels ||--o{ scenes : "hosts (channel_pk & category_pk)"
    scenes ||--o{ scene_participants : "has"
    characters ||--o{ scene_participants : "appears in"
    scenes ||--o{ scene_issues : "has"

    channels ||--o{ flagged_messages : "detected in"

    channels ||--o{ message_skeletons : "indexed in skeletons.sqlite"
```

---

## 3. Schema Specification ([`src/db/models.py`](../src/db/models.py) & [`src/db/skeleton_models.py`](../src/db/skeleton_models.py))

### 3.1 Pipeline & Structural Domain

#### `backups`
Represents a configured Discord server backup directory, its configuration flags, and its live sync state.
| Column | Type | Constraints | Description |
|---|---|---|---|
| `backup_id` | `String(64)` | `PRIMARY KEY` | Unique alphanumeric backup identifier (e.g. `1791895360`). |
| `backup_name` | `String(128)` | `NOT NULL` | Authoritative human-readable name of the backup folder. |
| `path` | `String(255)` | `NULLABLE` | Relative backup folder path under `DATA_ROOT` (e.g. `Backups/Elysium`). |
| `server_id` | `String(20)` | `INDEX, NULLABLE` | Remote Discord guild snowflake ID. |
| `server_name` | `String(128)` | `NULLABLE` | Cached remote Discord guild title. |
| `created_at` | `DateTime(tz=True)` | `NULLABLE` | Timestamp when the backup was initialized. |
| `storage_mode` | `String(16)` | `NOT NULL, DEFAULT 'backupless'` | Storage mode (`"backupless"`, `"full"`, or `"offline"`). |
| `keep_mode` | `Boolean` | `NOT NULL, DEFAULT False` | Category filtering mode (`True` = keep list, `False` = ignore list). |
| `log_info` | `Boolean` | `NOT NULL, DEFAULT True` | Verbosity flag for info logs. |
| `log_debug` | `Boolean` | `NOT NULL, DEFAULT True` | Verbosity flag for debug logs. |
| `log_console` | `Boolean` | `NOT NULL, DEFAULT True` | Verbosity flag for console output. |
| `log_file` | `Boolean` | `NOT NULL, DEFAULT True` | Verbosity flag for file logging (`log.txt`). |
| `debug_files` | `Boolean` | `NOT NULL, DEFAULT False` | Exports optional `Info/*.json` debug snapshots when `True`. |
| `sync_status` | `String(16)` | `NOT NULL, DEFAULT 'idle'` | Sync lifecycle status: `idle`, `syncing`, `paused`, `failed`. |
| `active_sync_mode` | `String(24)` | `NULLABLE` | In-flight or paused sync workflow mode (`"incremental"`, `"refresh_discord"`, `"archive"`, or `NULL`), enforced on `--resume`. |
| `sync_started_at` | `DateTime(tz=True)` | `NULLABLE` | Timestamp when the latest sync began (UTC). |
| `last_synced_at` | `DateTime(tz=True)` | `NULLABLE` | Timestamp of last completed sync (UTC). |
| `sync_error` | `Text` | `NULLABLE` | Captured error detail when `sync_status == 'failed'`. |
| `channels_total` | `Integer` | `NOT NULL, DEFAULT 0` | Total syncable channels/threads discovered in the latest run. |
| `channels_done` | `Integer` | `NOT NULL, DEFAULT 0` | Count of channels committed or skipped in the current sync run. |

#### `backup_category_configs`
Normalized category selection and classification entries (`keep`, `ignore`, `chatroom`, `event`) for a backup, stored by Discord category Snowflake ID (or legacy category name fallback prior to Discord promotion).
| Column | Type | Constraints | Description |
|---|---|---|---|
| `pk` | `Integer` | `PRIMARY KEY, AUTOINCREMENT` | Surrogate primary key. |
| `backup_id` | `String(64)` | `FK(backups.backup_id, CASCADE), INDEX, NOT NULL` | Associated backup. |
| `kind` | `String(16)` | `NOT NULL` | `CategoryConfigKind`: `"keep"`, `"ignore"`, `"chatroom"`, `"event"`. |
| `category_ref` | `String(64)` | `NOT NULL` | Discord category Snowflake ID (or legacy category name fallback). |
| *Constraint* | `uq_backup_category_config` | `UNIQUE(backup_id, kind, category_ref)` | Unique category entry per kind and backup. |

#### `backup_rbac_entries`
Normalized per-backup RBAC role and user assignments separating `target_type` (`role` vs. `user`) from `access_level` (`admin`, `curator`, `participant`, `restricted`, `blocked`).
| Column | Type | Constraints | Description |
|---|---|---|---|
| `pk` | `Integer` | `PRIMARY KEY, AUTOINCREMENT` | Surrogate primary key. |
| `backup_id` | `String(64)` | `FK(backups.backup_id, CASCADE), INDEX, NOT NULL` | Associated backup. |
| `target_type` | `String(16)` | `NOT NULL` | `RbacTargetType`: `"role"` or `"user"`. |
| `access_level` | `String(24)` | `NOT NULL` | `RbacAccessLevel`: `"admin"`, `"curator"`, `"participant"`, `"restricted"`, `"blocked"`. |
| `discord_id` | `String(20)` | `NOT NULL` | Discord role or user Snowflake ID. |
| *Constraint* | `uq_backup_rbac_entry` | `UNIQUE(backup_id, target_type, access_level, discord_id)` | Unique RBAC grant per backup. |

#### `channels`
Normalized representation of Discord categories, channels, forums, and threads with per-channel sync cursors.
| Column | Type | Constraints | Description |
|---|---|---|---|
| `pk` | `Integer` | `PRIMARY KEY, AUTOINCREMENT` | Surrogate primary key. |
| `backup_id` | `String(64)` | `FK(backups.backup_id, CASCADE), INDEX, NOT NULL` | Associated backup. |
| `discord_id` | `String(20)` | `NOT NULL` | Remote Discord channel snowflake ID. |
| `type` | `String(32)` | `NOT NULL` | Discord channel type: `GuildCategory`, `GuildTextChat`, `GuildForum`, `GuildPublicThread`. |
| `parent_pk` | `Integer` | `FK(channels.pk, CASCADE), INDEX, NULLABLE` | Self-reference to parent category (or parent text/forum channel for threads). |
| `name` | `String(64)` | `NOT NULL` | Discord channel or category title. |
| `position` | `Integer` | `NOT NULL` | Relative server sort position. |
| `path` | `String(255)` | `NOT NULL` | Relative channel JSON path under `Data/` (default flat `<discord_id>.json`, or `<pos># <Category>/<pos># <Channel>.json` with `--human-friendly-paths` / legacy preservation). |
| `is_deleted` | `Boolean` | `DEFAULT False, NOT NULL` | Soft-deletion flag set strictly when the channel is absent from Discord topology or inaccessible (`404`). |
| `indexed_kind` | `String(16)` | `NULLABLE` | Latest role indexed for this channel: `"scene"`, `"session"`, `"event"`, or `NULL`. |
| `is_excluded_move` | `Boolean` | `DEFAULT False, NOT NULL` | True when an existing channel was moved out of keep categories or into an ignored category (excluded from new syncs without marking `is_deleted`). |
| `message_count`| `Integer` | `NULLABLE` | Total structural skeletons/messages recorded for this channel. |
| `last_message_id` | `String(20)` | `NULLABLE` | High-water Discord message snowflake cursor for incremental sync. |
| `last_synced_at` | `DateTime(tz=True)` | `NULLABLE` | Timestamp when channel history was last checked/synced (UTC). |
| `sync_status` | `String(16)` | `NOT NULL, DEFAULT 'pending'` | Per-channel sync state: `pending`, `synced`, `error`. |
| `sync_error` | `Text` | `NULLABLE` | Captured channel access error (e.g. HTTP `403`/`404`). |
| *Constraint* | `uq_backup_channel_discord` | `UNIQUE(backup_id, discord_id)` | Channel uniqueness scoped per backup. |

---

### 3.2 Characters, Writers & Groups Domain

#### `writers`
Author profiles representing human roleplayers.
| Column | Type | Constraints | Description |
|---|---|---|---|
| `pk` | `Integer` | `PRIMARY KEY, AUTOINCREMENT` | Surrogate primary key. |
| `backup_id` | `String(64)` | `FK(backups.backup_id, CASCADE), INDEX` | Associated backup. |
| `display_name`| `String(64)` | `NOT NULL` | Canonical public writer name. |
| `discord_user_id`| `String(20)` | `INDEX, NULLABLE` | Linked Discord snowflake user ID (enables "★ By Me" filter). |
| *Constraint* | `uq_backup_writer_discord` | `UNIQUE(backup_id, discord_user_id)` | One linked writer profile per Discord user. |

#### `writer_aliases`
Alternate pen-names, nicknames, or account handles for a writer.
| Column | Type | Constraints | Description |
|---|---|---|---|
| `pk` | `Integer` | `PRIMARY KEY, AUTOINCREMENT` | Surrogate primary key. |
| `writer_pk` | `Integer` | `FK(writers.pk, CASCADE), INDEX` | Owning writer profile. |
| `alias` | `String(64)` | `INDEX, NOT NULL` | Writer handle or alias. |

#### `character_groups`
Multi-writer or multi-alter-ego clusters where characters share an identity without an arbitrary primary author.
| Column | Type | Constraints | Description |
|---|---|---|---|
| `pk` | `Integer` | `PRIMARY KEY, AUTOINCREMENT` | Surrogate primary key. |
| `backup_id` | `String(64)` | `FK(backups.backup_id, CASCADE), INDEX` | Associated backup. |

#### `group_names`
Ordered aliases for a character group (position 0 is the display name).
| Column | Type | Constraints | Description |
|---|---|---|---|
| `pk` | `Integer` | `PRIMARY KEY, AUTOINCREMENT` | Surrogate primary key. |
| `group_pk` | `Integer` | `FK(character_groups.pk, CASCADE), INDEX` | Owning group. |
| `name` | `String(64)` | `INDEX, NOT NULL` | Group alias string. |
| `position` | `Integer` | `DEFAULT 0, NOT NULL` | Ordering index (0 = primary display name). |

#### `characters`
Tupperbox character records identified in chatlogs.
| Column | Type | Constraints | Description |
|---|---|---|---|
| `pk` | `Integer` | `PRIMARY KEY, AUTOINCREMENT` | Surrogate primary key. |
| `backup_id` | `String(64)` | `FK(backups.backup_id, CASCADE), INDEX` | Associated backup. |
| `char_id` | `Integer` | `NOT NULL` | Preserved integer ID embedded in message JSON files. |
| `writer_pk` | `Integer` | `FK(writers.pk, SET NULL), INDEX, NULLABLE` | Assigned author profile (NULL indicates unassigned queue). |
| `group_pk` | `Integer` | `FK(character_groups.pk, SET NULL), INDEX, NULLABLE` | Optional group membership. |
| `parent_pk` | `Integer` | `FK(characters.pk, CASCADE), INDEX, NULLABLE` | Self-reference for supporting tuppers (alter ego, NPC, familiar). |
| `version_type`| `String(32)`| `NULLABLE` | Nesting type: `alter_ego`, `npc`, `familiar`. |
| `origin` | `String(32)`| `NULLABLE` | Canon vs original character: `canon`, `oc`. |
| `activity` | `String(32)`| `NULLABLE` | Activity tag: `active`, `inactive`. |
| *Constraint* | `uq_backup_char_id` | `UNIQUE(backup_id, char_id)` | Unique character ID per backup. |

#### `character_names`
Historical names, prefixes, or bracketed Tupperbox aliases for a character.
| Column | Type | Constraints | Description |
|---|---|---|---|
| `pk` | `Integer` | `PRIMARY KEY, AUTOINCREMENT` | Surrogate primary key. |
| `character_pk`| `Integer`| `FK(characters.pk, CASCADE), INDEX` | Owning character. |
| `name` | `String(64)` | `INDEX, NOT NULL` | Registered Tupperbox name. |
| `position` | `Integer` | `DEFAULT 0, NOT NULL` | Ordering index (0 = primary display name). |

---

### 3.3 Scenes, Events, Curation & Overrides Domain

#### `events`
Multi-channel roleplay event clusters grouping contemporary event channel segments and threads with character movement paths.
| Column | Type | Constraints | Description |
|---|---|---|---|
| `pk` | `Integer` | `PRIMARY KEY, AUTOINCREMENT` | Surrogate primary key. |
| `backup_id` | `String(64)` | `FK(backups.backup_id, CASCADE), INDEX` | Associated backup. |
| `event_key` | `String(32)` | `NOT NULL` | Event identifier string (e.g. `ev-1`, `ev-2`). |
| `name` | `String(128)` | `NULLABLE` | Optional custom curator title for the event. |
| `status` | `String(32)` | `INDEX, NOT NULL, DEFAULT 'open'` | Aggregate event status: `open` or `closed`. |
| `start_at` | `DateTime(tz=True)` | `NOT NULL` | Earliest start timestamp across text channel segments (stored as UTC). |
| `end_at` | `DateTime(tz=True)` | `NOT NULL` | Latest end timestamp across text channel segments (stored as UTC). |
| `message_count` | `Integer` | `NOT NULL, DEFAULT 0` | Total message count across all member segments and threads. |
| `is_curated` | `Boolean` | `NOT NULL, DEFAULT False` | True if manually named, merged, or split by a curator. |
| `character_movements` | `JSON` | `NULLABLE` | Per-character ordered movement hop list across event text channels. |
| *Constraints* | `uq_backup_event_key` | `UNIQUE(backup_id, event_key)` | Unique event key per backup. |
| *Indexes* | `ix_events_backup_start` | Composite index on `(backup_id, start_at)`. |

#### `scenes`
Detected roleplay scene boundaries, chatroom sessions, and event channel segments with timestamps and excerpts.
| Column | Type | Constraints | Description |
|---|---|---|---|
| `pk` | `Integer` | `PRIMARY KEY, AUTOINCREMENT` | Surrogate primary key and sole canonical scene identifier (`id = str(pk)`). |
| `backup_id` | `String(64)` | `FK(backups.backup_id, CASCADE), INDEX` | Associated backup. |
| `channel_pk` | `Integer` | `FK(channels.pk, CASCADE), INDEX` | Hosting text channel or thread. |
| `category_pk`| `Integer` | `FK(channels.pk, CASCADE), INDEX` | Denormalized category channel for fast category filtering. |
| `event_pk` | `Integer` | `FK(events.pk, SET NULL), INDEX, NULLABLE` | Parent event record when `kind == "event"`. |
| `custom_name` | `String(128)` | `NULLABLE` | Optional curator title (or per-event channel label such as `"Hotel Lobby"` for `event-1`). |
| `kind` | `String(16)` | `INDEX, NOT NULL, DEFAULT 'scene'` | Classification kind: `"scene"` for standard RP scenes, `"session"` for chatroom sessions, `"event"` for event segments. |
| `status` | `String(32)` | `INDEX, NOT NULL` | Scene completion status: `open`, `closed`, `no_end_tag`. |
| `start_message_id`| `String(20)` | `NOT NULL` | Discord snowflake ID of starting message. |
| `end_message_id` | `String(20)` | `NOT NULL` | Discord snowflake ID of concluding message. |
| `start_index` | `Integer` | `NULLABLE, DEFAULT 0` | Optional 0-based ordinal within channel at index time (not required for curation). |
| `end_index` | `Integer` | `NULLABLE, DEFAULT 0` | Optional 0-based ordinal within channel at index time (not required for curation). |
| `message_count` | `Integer` | `NOT NULL, DEFAULT 0` | Persisted valid message count within the scene/session/event segment. |
| `start_at` | `DateTime(tz=True)` | `NOT NULL` | Scene opening timestamp (stored as UTC). |
| `end_at` | `DateTime(tz=True)` | `NOT NULL` | Scene closing timestamp (stored as UTC). |
| `start_author_id` | `String(20)` | `NOT NULL` | Discord snowflake or Tupper ID of opening poster. |
| `end_author_id` | `String(20)` | `NOT NULL` | Discord snowflake or Tupper ID of closing poster. |
| `start_excerpt`| `String(250)` | `NULLABLE` | First 250 characters of starting message text. |
| `end_excerpt` | `String(250)` | `NULLABLE` | Last 250 characters of closing message text. |
| *Indexes* | `ix_scenes_channel_start_msg`, `ix_scenes_backup_start`, `ix_scenes_category_start` | Composite indexes on `(channel_pk, start_message_id)`, `(backup_id, start_at)`, and `(category_pk, start_at)`. |

#### `scene_participants`
Junction table linking scenes to participating characters with ordered bounds and message counts.
| Column | Type | Constraints | Description |
|---|---|---|---|
| `scene_pk` | `Integer` | `FK(scenes.pk, CASCADE), PRIMARY KEY` | Target scene. |
| `character_pk`| `Integer`| `FK(characters.pk, CASCADE), PRIMARY KEY, INDEX` | Participating character. |
| `position` | `Integer` | `DEFAULT 0, NOT NULL` | 0-based chronological apparition position within the scene/session. |
| `message_count` | `Integer` | `DEFAULT 1, NOT NULL` | Number of messages posted by this character in the scene. |
| `first_message_id` | `String(20)` | `NULLABLE` | Discord snowflake ID of participant's first message. |
| `first_at` | `DateTime(tz=True)` | `NULLABLE` | Timestamp of participant's first message. |
| `last_message_id` | `String(20)` | `NULLABLE` | Discord snowflake ID of participant's last message. |
| `last_at` | `DateTime(tz=True)` | `NULLABLE` | Timestamp of participant's last message. |

#### `scene_issues`
Anomalies and review items detected during scene indexing (auto-splits and soft boundaries).
| Column | Type | Constraints | Description |
|---|---|---|---|
| `pk` | `Integer` | `PRIMARY KEY, AUTOINCREMENT` | Surrogate primary key. |
| `backup_id` | `String(64)` | `FK(backups.backup_id, CASCADE), INDEX` | Associated backup. |
| `scene_pk` | `Integer` | `FK(scenes.pk, SET NULL), INDEX, NULLABLE` | Affected scene flagging the issue (SET NULL allows resolved issues to survive scene re-indexing). |
| `next_scene_pk` | `Integer` | `FK(scenes.pk, SET NULL), INDEX, NULLABLE` | Subsequent scene for `auto_split` issues or split `soft_boundary` issues; NULL when merged. |
| `kind` | `String(32)` | `NOT NULL` | High-level issue category: `auto_split`, `soft_boundary`. |
| `reason` | `String(32)` | `NOT NULL` | Detection rule trigger: `separate_roster`, `start_tag_roster_change`, `start_tag_same_roster`, `roster_change`, `inactivity_gap`, `tupper_end_tag`, `manual`. |
| `candidate_message_id` | `String(20)` | `INDEX, NULLABLE` | Discord snowflake of the message triggering the cut point. |
| `candidate_index` | `Integer` | `NULLABLE` | Optional message ordinal of the cut point. |
| `candidate_excerpt` | `String(250)` | `NULLABLE` | First 250 characters of candidate message text. |
| `previous_chars` | `JSON` | `NULLABLE` | Array of character IDs active prior to cut point. |
| `next_chars` | `JSON` | `NULLABLE` | Array of character IDs active at/after cut point. |
| `created_at` | `DateTime(tz=True)` | `NOT NULL` | Detection timestamp. |
| `resolved_at`| `DateTime(tz=True)` | `NULLABLE` | Timestamp when marked resolved by reviewer (NULL = unresolved). |
| `resolved_note`| `Text` | `NULLABLE` | Human explanation entered during resolution. |
| `resolution` | `String(32)` | `INDEX, NULLABLE` | Final boundary decision: `None` (unresolved), `split`, `merged`. |

#### `flagged_messages`
Unified review queue and non-destructive override registry for dialogue attribution, OOC message filtering, and boundary anomalies.
| Column | Type | Constraints | Description |
|---|---|---|---|
| `pk` | `Integer` | `PRIMARY KEY, AUTOINCREMENT` | Surrogate primary key. |
| `backup_id` | `String(64)` | `FK(backups.backup_id, CASCADE), INDEX` | Associated backup. |
| `message_id` | `String(20)` | `NOT NULL` | Discord snowflake ID of flagged message. |
| `channel_pk` | `Integer` | `FK(channels.pk, SET NULL), INDEX, NULLABLE` | Channel where message resides. |
| `kind` | `String(32)` | `NOT NULL` | Flag type: `failed_tupper`, `ooc_boundary`, `ooc_message`, `manual`. |
| `content` | `Text` | `NOT NULL` | Stored excerpt (`250` chars) or full text from message evaluation. |
| `is_excerpt_truncated` | `Boolean` | `NOT NULL, DEFAULT False` | True when `content` was truncated and UI Promote triggers `/full-content` hydration. |
| `author` | `JSON` | `NOT NULL` | Original Discord author payload (`id`, `name`, `nickname`, `avatar_url`). |
| `flagged_at` | `DateTime(tz=True)` | `NOT NULL` | Timestamp when first flagged. |
| `resolution` | `String(32)` | `INDEX, NULLABLE` | Resolution state: `None` (unresolved), `override`, `ignored`, `kept`. |
| `override_content` | `Text` | `NULLABLE` | Patched dialogue content when `resolution == "override"`. |
| `override_author` | `JSON` | `NULLABLE` | Patched Tupper author dict when `resolution == "override"`. |
| `override_flags` | `Integer` | `NULLABLE` | Precomputed 14-bit `SkeletonFlags` bitmask for non-destructive skeleton overlay (`override`). |
| `resolved_at` | `DateTime(tz=True)` | `NULLABLE` | Resolution timestamp (`NULL` if unresolved). |
| `resolved_note` | `Text` | `NULLABLE` | Curator note recorded during resolution. |
| *Constraint* | `uq_backup_flagged_msg` | `UNIQUE(backup_id, message_id)` | Unique flagged message per backup. |

#### `seen_discord_users`
Directory of non-bot human Discord users observed across guild members and message authors, powering writer link suggestions, unlinked-user writer dropdowns, batch writer creation, and RBAC user dropdowns.
> **Logical Relationship Note:** `writers.discord_user_id` and `seen_discord_users.discord_user_id` are joined **logically** at query time (`(backup_id, discord_user_id)`) rather than bound by a SQL `FOREIGN KEY` constraint, allowing curators to manually enter Discord User ID snowflakes for former or non-posting members absent from `seen_discord_users`.
| Column | Type | Constraints | Description |
|---|---|---|---|
| `pk` | `Integer` | `PRIMARY KEY, AUTOINCREMENT` | Surrogate primary key. |
| `backup_id` | `String(64)` | `FK(backups.backup_id, CASCADE), INDEX, NOT NULL` | Associated backup. |
| `discord_user_id` | `String(20)` | `NOT NULL` | Discord user snowflake ID. |
| `username` | `String(128)` | `NOT NULL` | Discord `@username`. |
| `global_name` | `String(128)` | `NULLABLE` | Global Discord display name (if set). |
| `nickname` | `String(128)` | `NULLABLE` | Server-specific member nickname (if set). |
| `is_current_member` | `Boolean` | `NOT NULL, DEFAULT False` | True if present in the latest guild member sync (when Bot has `GUILD_MEMBERS`). |
| `message_count` | `Integer` | `NOT NULL, DEFAULT 0` | Non-tupper message count observed for this user in the backup. |
| `last_seen_at` | `DateTime(tz=True)` | `NULLABLE` | Timestamp of most recent observed message (UTC). |
| *Constraint* | `uq_backup_seen_user` | `UNIQUE(backup_id, discord_user_id)` | Unique Discord user entry per backup. |

#### `schema_version`
Tracks database schema migrations and current schema version.
| Column | Type | Constraints | Description |
|---|---|---|---|
| `version` | `Integer` | `PRIMARY KEY` | Applied schema version number (currently `8`). |
| `applied_at` | `DateTime(tz=True)` | `NOT NULL` | UTC timestamp when version migration was applied. |
| `description` | `String(255)` | `NULLABLE` | Human-readable description of migration changes. |

---

### 3.4 Companion `skeletons.sqlite` Schema ([`src/db/skeleton_models.py`](../src/db/skeleton_models.py))

Located alongside `backup.sqlite` as `<backup_dir>/skeletons.sqlite`, managed on a separate SQLAlchemy `SkeletonBase` so it stays completely independent of `backup.sqlite`'s ORM lifecycle and schema rebuilds:

#### `message_skeletons` (`WITHOUT ROWID`)
Compact structural message index containing zero message prose, enabling sub-second offline re-indexing and edit/delete detection across both `"backupless"` and `"full"` storage modes.
| Column | Type | Constraints | Description |
|---|---|---|---|
| `channel_discord_id` | `BigInteger` | `PRIMARY KEY` | Hosting Discord channel/thread snowflake ID. |
| `message_id` | `BigInteger` | `PRIMARY KEY` | Discord message snowflake ID (sorted ascending inside the B-tree per channel). |
| `author_id` | `BigInteger` | `NOT NULL` | Resolved integer Tupper character ID (`< 10000`) or Discord user ID (`>= 10000`). |
| `timestamp_unix` | `Integer` | `NOT NULL` | Unix epoch seconds (UTC). |
| `flags` | `Integer` | `NOT NULL` | 14-bit `SkeletonFlags` bitmask precomputed from message structure and regex markers. |

#### `SkeletonFlags` 14-Bit Bitmask
| Bit | Constant | Mask | Meaning |
|---|---|---|---|
| 0 | `IS_DEFAULT` | `1 << 0` (`1`) | Discord message `type == "Default"`. |
| 1 | `IS_TUPPER` | `1 << 1` (`2`) | Author ID resolved to a Tupperbox character (`< 10000`). |
| 2 | `IS_MENTION_ONLY` | `1 << 2` (`4`) | Content matches `MENTION_ONLY_PAT` (standalone `@role`/`@user` pings). |
| 3 | `HAS_ATTACHMENT` | `1 << 3` (`8`) | Message includes one or more attachments. |
| 4 | `IS_BANNER` | `1 << 4` (`16`) | Non-tupper attachment/embed setup post that is not an event end tag. |
| 5 | `HAS_START_TAG` | `1 << 5` (`32`) | Matches `START_HEADER_PAT` (e.g., date/DM/call opening header). |
| 6 | `HAS_END_TAG` | `1 << 6` (`64`) | Matches `END_PAT1` or `END_PAT2` (e.g., `[END]`, `moved to #...`). |
| 7 | `IS_SHORT_END_TAG` | `1 << 7` (`128`) | `HAS_END_TAG` and stripped content length `<= 35` chars (absorbable). |
| 8 | `IS_EVENT_END` | `1 << 8` (`256`) | Moderator/Janitor `EVENT END` or bracketed `END` marker (`is_event_end_tag`). |
| 9 | `IS_MOD_END` | `1 << 9` (`512`) | Short (`<= 80` chars) `MOD_END_PAT` marker. |
| 10 | `HAS_ONLINE_TAG` | `1 << 10` (`1024`) | Matches `ONLINE_TAG_PAT` (e.g., `` `[Online]` `` / `` `[Joined]` ``). |
| 11 | `HAS_OFFLINE_TAG` | `1 << 11` (`2048`) | Matches `OFFLINE_TAG_PAT` (e.g., `` `[Offline]` `` / `` `[Idle]` ``). |
| 12 | `HAS_APOLOGY` | `1 << 12` (`4096`) | Matches conversational apology/return heuristic (`has_apology_continuation`). |
| 13 | `IS_DELETED` | `1 << 13` (`8192`) | Soft-deleted on Discord (absent in 24h lookback/rescan or returned `404` on hydration). |

#### `skeleton_schema_version`
| Column | Type | Constraints | Description |
|---|---|---|---|
| `version` | `Integer` | `PRIMARY KEY` | Skeleton schema version (`CURRENT_SKELETON_SCHEMA_VERSION = 1`). |
| `applied_at` | `DateTime(tz=True)` | `NOT NULL` | UTC timestamp when initialized. |
| `description` | `String(255)` | `NULLABLE` | Description string. |

---

## 4. Connection & Session Architecture ([`src/db/session.py`](../src/db/session.py))

### 4.1 SQLite PRAGMA Configuration
Every SQLite connection established via SQLAlchemy triggers `_set_sqlite_pragmas` on `Engine` `connect`:
```python
@event.listens_for(Engine, "connect")
def _set_sqlite_pragmas(dbapi_connection, connection_record):
    if dbapi_connection.__class__.__module__.startswith("sqlite3"):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA synchronous=NORMAL")
        cursor.execute("PRAGMA busy_timeout=5000")
        cursor.execute("PRAGMA cache_size=-64000")
        cursor.execute("PRAGMA temp_store=MEMORY")
        cursor.close()
        if connection_record is not None:
            connection_record.info["last_total_changes"] = getattr(dbapi_connection, "total_changes", 0)
            connection_record.info["needs_wal_checkpoint"] = False
            connection_record.info["ddl_written"] = False
```
- **`journal_mode=WAL` (Write-Ahead Logging):** Readers and writers never block each other. Polling requests (`GET /api/backups/{id}`) execute concurrently with background indexing without database lock errors.
- **`synchronous=NORMAL`:** Reduces disk sync waits while preserving WAL durability.
- **`foreign_keys=ON`:** Enforces foreign key cascades and constraints on all SQLite connections.
- **`busy_timeout=5000`:** Waits up to 5 seconds on transient lock contention (such as concurrent reads during a WAL checkpoint) instead of failing immediately.
- **`cache_size=-64000` & `temp_store=MEMORY`:** Allocates 64 MB of SQLite page cache per connection and keeps temporary B-trees/sorts in RAM.

### 4.2 Engine Caching, WAL Checkpointing & Shutdown Disposal
- **Engine & Schema-Check Caching:** Engines are cached by normalized SQLite path in `_engine_cache` (or `_central_engine` when `DATABASE_URL` is set). [`init_db()`](../src/db/session.py) records schema verification status per engine in `_initialized_engines` (`True` when schema is current, `False` when an outdated DB is opened read-only with `check_version=False`), eliminating redundant `sqlite_master` / `schema_version` introspection on every API request while invalidating automatically on `stamp_schema_version()` and [`close_all_engines()`](../src/db/session.py).
- **Automatic Dirty-Write WAL Checkpointing:** Because small status writes stay below SQLite's 1000-page auto-checkpoint threshold while pooled connections remain open, `session.py` tracks committed DML (`total_changes`) and DDL (`before_cursor_execute`) per connection via `conn.connection.info` (`Engine` `commit` / `rollback`) and runs `PRAGMA wal_checkpoint(TRUNCATE)` (falling back to `PASSIVE` if locked by an active reader) in the `Pool` `checkin` listener only when a transaction actually committed writes. Read-only queries pay zero checkpoint overhead, and `backup.sqlite` stays self-contained on disk even if `-wal`/`-shm` sidecar files are removed or the `.sqlite` file is uploaded standalone to GCS.
- **Process Disposal:** [`close_all_engines()`](../src/db/session.py) explicitly checkpoints active WALs via [`checkpoint_wal()`](../src/db/session.py), disposes all pooled engines to release Windows `WinError 32` locks, and flushes/closes buffered log handlers via `close_log_handlers()`. It is registered with `atexit` and invoked in the FastAPI `lifespan` shutdown hook and Windows test resets.

### 4.3 Local `/tmp` RAM SQLite Cache & Debounced GCS Sync
When running on Cloud Run with GCS FUSE (where direct SQLite writes trigger GCS's 1-write/sec/object `429` limit and uncached random reads stall), [`src/db/session.py`](../src/db/session.py) transparently routes SQLite I/O through a local `/tmp` RAM-backed cache while keeping local development unchanged:
- **Activation Guard (`is_sqlite_tmp_cache_enabled()`):** Enabled automatically when `SOCRATES_DATA_DIR` is set (or `SOCRATES_SQLITE_TMP_CACHE` is truthy: `1`/`true`/`yes`/`on`), and disabled when `DATABASE_URL` is set or `SOCRATES_SQLITE_TMP_CACHE` is explicitly falsy (`0`/`false`/`no`/`off`).
- **Deterministic Shared Path (`get_tmp_sqlite_path()`):** Maps each canonical `os.path.realpath()` source `.sqlite` path to `<tempdir>/socrates_sqlite/<backup_folder>_<sha256(source_path)[:16]>/<filename>` (overridable via `SOCRATES_SQLITE_TMP_DIR`). Both `src/server.py` and pipeline subprocesses resolve to the exact same `/tmp` paths for both `backup.sqlite` and `skeletons.sqlite`, enabling native POSIX WAL concurrency within a single Cloud Run container (`--max-instances=1`). Both databases go through `_prepare_tmp_sqlite_path()`, `mark_sqlite_dirty()`, and `sync_dirty_sqlite_dbs()` seamlessly.
- **Copy-on-Load & Stale Refresh (`_prepare_tmp_sqlite_path()`):** Copies the source `.sqlite` (and checkpoints any non-empty `-wal` sidecar) into `/tmp` on first engine load, recording `(mtime_ns, size)` in `<filename>.source_meta.json`. External replacements on GCS FUSE are detected via `(mtime_ns, size)` mismatch and trigger a clean reload. `has_db()` and `has_skeleton_db()` check both the source path and the `/tmp` path so newly initialized databases are visible before their first sync.
- **Dirty Write Tracking & Crash-Consistent Sync (`sync_dirty_sqlite_dbs()`, `sync_sqlite_db()`):** `_mark_wal_checkpoint_on_commit` calls `mark_sqlite_dirty()` whenever a transaction commits DML or DDL changes on either DB. Syncing materializes a standalone SQLite database via `sqlite3.Connection.backup()` into a unique staging file and atomically replaces the target `.sqlite` file (with cross-device `EXDEV` staging fallback), debounced per target by `SOCRATES_SQLITE_SYNC_INTERVAL` (default `5.0s`) unless `force=True`, and calls `t.flush_logs()` on sync. `backup_server.py` also forces a `/tmp` sync after every 25 committed channels.
- **Sync Triggers & Cache Invalidation:**
  - `sqlite_tmp_sync_middleware` in [`src/server.py`](../src/server.py) calls `sync_dirty_sqlite_dbs(force=False)` in `finally` on HTTP requests (ensuring writes flush under Cloud Run `--cpu-throttling`, alongside a daemon `threading.Timer` controlled by `SOCRATES_SQLITE_SYNC_TIMER`).
  - `run_script_in_background()` forces `sync_dirty_sqlite_dbs(force=True)` before spawning subprocesses and in its `finally` block after completion.
  - `close_engine(..., sync=..., invalidate_cache=...)` and `invalidate_sqlite_tmp_cache()` allow rollbacks and test resets to dispose and purge `/tmp` state for both `backup.sqlite` and `skeletons.sqlite` without syncing broken or deleted files back to GCS.

### 4.4 Database Guards & Transactional Context Managers
All services enforce [`require_db(backup_path=..., backup_id=...)`](../src/db/session.py) before opening sessions (raising `DatabaseConnectionError` if missing) and wrap queries in `db_session` (or `skeleton_db_session` for `skeletons.sqlite`):
```python
with db_session(backup_id=backup_id, backup_path=backup_path) as session:
    # Automatic commit on block exit
    # Automatic rollback on exception
    # Guarantees session.close()
```

### 4.5 Centralized PostgreSQL / Cloud SQL Compatibility
If the environment variable `DATABASE_URL` is set (e.g. `postgresql+psycopg2://user:pass@host/socrates`), `get_engine()` and `get_skeleton_engine()` automatically bind to the centralized database instance (`_central_engine`) instead of per-backup SQLite files. The schema models and column types remain portable between SQLite and PostgreSQL.

### 4.6 Dedicated Audit Databases
Security, auth, RBAC, and curation audit events are stored **outside** `backup.sqlite` on a separate `AuditBase` (`audit_logs` in `<backup_dir>/audit.sqlite` and `<DATA_ROOT>/out/global_audit.sqlite`) via [`src/db/audit_models.py`](../src/db/audit_models.py) and [`src/db/audit_service.py`](../src/db/audit_service.py) so audit history stays intact across `upgrade.py` rebuilds and `reset_test_backup.py` resets without SQLite write-lock contention. See [`security.md`](security.md) for the `AuditLog` schema, payload caps, retention pruning, and test isolation.

---

## 5. Runtime Source of Truth, Serializers & Debug Snapshots

Socrates separates **in-memory ORM serialization** ([`src/db/serializers.py`](../src/db/serializers.py)) from **atomic disk snapshot exports** ([`src/db/snapshots.py`](../src/db/snapshots.py)):

| Aspect | Runtime Source of Truth | In-Memory Serializers | Debug Disk Snapshots |
|---|---|---|---|
| **Location / Module** | `Backups/<id>/backup.sqlite` + `skeletons.sqlite` | `src/db/serializers.py` | `src/db/snapshots.py` $\rightarrow$ `Backups/<id>/Info/*.json` |
| **Authority & Usage** | **Absolute.** All CLI scripts, domain models, and API endpoints read and write SQLite. | Runtime dict construction (`build_backup_info_dict`, `build_character_list_dict`, `synthesize_legacy_steps`) for API/services. | **Secondary.** Optional human-readable JSON exports for inspection and debugging. |
| **Write / Execution Policy** | Real-time ACID transactions (`session.commit()`). | Pure in-memory reads; zero disk writes and zero `debugFiles` checks. | Exported **only on sync completion/pause/error** and **only when `is_debug_files_enabled()` (`debugFiles`) is `True`**; returns `{}` immediately when disabled without querying the DB. |
| **Write Mechanism** | SQLAlchemy `db_session` / `skeleton_db_session` + WAL checkin checkpoint. | N/A | Atomic writes via [`save_json_atomic()`](../src/utils/tricks.py). |

Backup registry discovery (`get_backups_index()`) scans direct child directories `Backups/<folder>/backup.sqlite` (or queries `BackupModel` when `DATABASE_URL` is set) with an `mtime_ns`-keyed in-memory cache in [`src/utils/tricks.py`](../src/utils/tricks.py), while `is_debug_files_enabled()` reads `BackupModel.debug_files` from SQLite (or active `BackupContext`). When `debug_files` is enabled, `export_backup_config_snapshot()` in [`src/db/snapshots.py`](../src/db/snapshots.py) also exports `Info/backup_config.json` directly from the SQL models.

---

## 6. Schema Versioning & Changelog

### 6.1 Version Management Architecture
Socrates databases manage schema state via `schema_version` and [`src/db/upgrade.py`](../src/db/upgrade.py):
- **`CURRENT_SCHEMA_VERSION` ([`src/db/models.py`](../src/db/models.py)):** Integer constant representing the active code schema version (`8`).
- **Schema Verification & Outdated DB Tolerance:** [`init_db()`](../src/db/session.py) inspects `schema_version`. By default (`check_version=True`), outdated schemas raise `DatabaseSchemaMismatchError` (mapped by `src/server.py` to HTTP `400 schema_mismatch`). With `check_version=False`, `init_db()` returns the engine **without** running `Base.metadata.create_all()` so legacy databases are never partially mutated during inspection. `build_backup_info_dict(..., is_schema_outdated=...)` checks table/column existence via `inspect()` only when outdated, allowing read-only overview routes (`GET /api/backups/{id}`, `/curation/summary`, `/me/writer`) to report `is_schema_outdated` and power the UI upgrade banner cleanly.
- **Safe Rebuild & Skeleton Backfill Pipeline:** `upgrade.py` creates a `.bak` safety copy of `backup.sqlite`, drops and recreates tables cleanly via SQLAlchemy `Base.metadata`, repopulates rows in topological dependency order with primary key remapping, backfills Schema v8 fields (`channels.indexed_kind`, legacy `events_category` real-category reparenting from `Data/*.json` headers in `"full"` mode, and `skeletons.sqlite` when `Data/*.json` files exist) plus `seen_discord_users`, `scenes.message_count`, `scene_participants.message_count`, and `flagged_messages.override_flags`, and optionally re-indexes scenes. On success, it forces `sync_sqlite_db(..., force=True)` (on both `backup.sqlite` and `skeletons.sqlite`) and removes `.bak`; on failure, it disposes and invalidates any `/tmp` cache without syncing (`close_engine(..., sync=False, invalidate_cache=True)`), restores `backup.sqlite` from `.bak`, cleans up `.bak`, and raises `DatabaseUpgradeError`. Exposed via `POST /api/backups/{id}/upgrade` and `POST /api/admin/upgrade-all` (as well as `--dry-run`).

### 6.2 Schema Changelog

#### Version 8 (Current)
- **Surrogate Scene Identity & Lookup Index:** Dropped `scenes.scene_key` (`uq_backup_scene_key`), establishing `scenes.pk` (`id = str(pk)`) as the sole scene identifier and adding composite index `ix_scenes_channel_start_msg` on `(channel_pk, start_message_id)`.
- **Offline Mode & Sync State Tracking:** Added `StorageMode.OFFLINE` (`"offline"`) and `backups.active_sync_mode` (`"incremental"`, `"refresh_discord"`, `"archive"`, or `NULL`) for mode-enforced `--resume` and one-way server archiving.
- **Per-Channel Indexing Kind & Category Exclusion Distinction:** Added `channels.indexed_kind` (`"scene"`, `"session"`, `"event"`, or `NULL`) and `channels.is_excluded_move` (`Boolean`), separating category exclusions from Discord deletions (`channels.is_deleted`) and allowing event channels to stay under their real `GuildCategory` parents instead of a synthetic `"events_category"` row.

#### Version 7
- **Normalized SQL Backup Config & RBAC (`backup_category_configs`, `backup_rbac_entries`):** Expanded schema from 15 to **17 tables** (`src/db/config_service.py`), retiring `Backups/<folder>/backup_config.json` and `Backups/backups_index.json` as live sources of truth. Added config/verbosity columns (`path`, `keep_mode`, `log_info`, `log_debug`, `log_console`, `log_file`, `debug_files`) to `backups`, `BackupCategoryConfigModel` (`kind`: `keep`, `ignore`, `chatroom`, `event`; `category_ref`: Discord category Snowflake ID with legacy name fallback and auto-promotion), and `BackupRbacEntryModel` (separating `target_type`: `role`/`user` from `access_level`: `admin`/`curator`/`participant`/`restricted`/`blocked`).
- **Auto-Discovery Registry & Unselected Category Preservation:** `get_backups_index()` auto-discovers `Backups/<folder>/backup.sqlite` with an `mtime_ns`-keyed in-memory cache. During incremental syncs (`not rescan_discord`), existing channels and events from unselected categories that still exist on Discord are preserved (`is_deleted = False`) rather than deleted.
- **Debug Config Snapshot:** Added `export_backup_config_snapshot()` writing `Info/backup_config.json` when `debug_files` is enabled.

#### Earlier Versions (v1 – v6 Summary)
| Version | Major Changes |
|---|---|
| **v6** | Retired `exports` and `backup_steps` tables; moved sync status onto `backups` and hierarchy directly under `channels`; added companion `skeletons.sqlite` (`WITHOUT ROWID` + 14-bit `SkeletonFlags`), persisted `message_count`, `override_flags`, `is_excerpt_truncated`, and `seen_discord_users`. |
| **v5** | Introduced `events` (`EventModel`), `scenes.event_pk`, `scenes.custom_name`, and `SceneKind.EVENT = "event"` for multi-channel event clustering and movement paths. |
| **v4** | Added `scenes.kind` (`"scene"` / `"session"`) and ordered `scene_participants` apparition bounds (`position`, `first_*`, `last_*`). |
| **v3** | Retired `message_overrides` and unified message curation into `flagged_messages` with in-place resolution, reopen support, and in-memory preprocessing. |
| **v2** | Renamed `possible_split` → `soft_boundary`; introduced binary `split`/`merged` decisions, symmetrical reopen undo, channel-scoped relink, and unified `/resolve`. |
| **v1** | Initial 15-table normalized schema migrated from legacy JSON files (`schema_version`, typed `scene_issues` columns). |

---

## 7. Known Pitfalls & Quirks

- **GCS FUSE `429` Rate Limits & Stale File Handles:** GCS FUSE enforces ~1 write/overwrite/delete per second per object and is not a POSIX cluster filesystem. Always keep Cloud Run at `--max-instances=1` with `SOCRATES_DATA_DIR` set so SQLite executes in `/tmp` RAM and flushes atomically via `sqlite3.Connection.backup()` (request middleware avoids Cloud Run `--cpu-throttling` stranding background timer writes). Any direct disk/GCS restore (`upgrade.py` rollback, `reset_test_backup.py`) must call `close_engine(..., sync=False, invalidate_cache=True)` first so stale `/tmp` caches aren't synced back.
- **Windows WAL Locking (`WinError 32`) & Uncheckpointed `-wal` State:** Open pooled connections hold Windows file locks on `.sqlite` / `-wal` / `-shm` and keep small writes below SQLite's 1000-page auto-checkpoint threshold inside `-wal`. `session.py` tracks write transactions via `conn.connection.info` (avoiding direct attribute assignment on `_ConnectionFairy`), runs `PRAGMA wal_checkpoint(TRUNCATE)` on write-dirty pool check-ins, and calls `close_all_engines()` via FastAPI `lifespan`, `atexit`, and test resets.
- **Cascade Trap on `CharacterModel.parent_pk`:** `parent_pk` declares `ON DELETE CASCADE`, so deleting an unreferenced parent directly via ORM deletes surviving child tuppers still linked to scenes. [`prune_unused_characters()`](../src/db/character_service.py) must unnest surviving children (`parent_pk = NULL`) before deleting unreferenced parents and remove empty groups.
- **Outdated-Schema Inspection Without Partial Mutation:** Opening an old DB with `Base.metadata.create_all()` would silently create half-migrated tables, whereas strict queries crash the UI status check. [`init_db(..., check_version=False)`](../src/db/session.py) inspects `schema_version` without running DDL, and `build_backup_info_dict(..., is_schema_outdated=...)` checks tables via `inspect()` so overview endpoints can still trigger the upgrade UI.
