# DiscordChatExporter Compatibility & Export Format Specification

> [!NOTE]
> **Historical Reference:** The external `.NET` DiscordChatExporter (DCE) binary and `DCE/` CLI scripts have been retired and replaced by [`src/discord_extractor.py`](../../src/discord_extractor.py). This specification is retained as the format parity reference for `"full"` storage mode `Data/*.json` exports, relative channel positioning, markdown formatting, and `inlineEmojis` rules.

> [!IMPORTANT]
> **Intentional Divergences in `DiscordExtractor`:**
> - **Bot Tokens Only:** Unlike Section 1 below (which documents DCE's user-token auto-detection), `DiscordExtractor` enforces a Bot token + `GATEWAY_MESSAGE_CONTENT` intent fail-fast and rejects user tokens.
> - **Default Flat Paths & Storage Modes:** `"backupless"` mode writes [`skeletons.sqlite`](../database.md) with zero `Data/*.json` files. In `"full"` mode, new exports default to flat `Data/<channel_discord_id>.json` (`--human-friendly-paths` opts back into `<pos># <Category>/<pos># <Channel>.json`, while existing on-disk paths are preserved).
> - **Rate Limits & Telemetry:** Section 1's advisory-sleep sketch applies to legacy DCE; `DiscordExtractor` uses adaptive global/per-route token buckets (`AsyncTokenBucket`) with retry telemetry.

This document specifies the original DiscordChatExporter (DCE) CLI behavior used as the format baseline for [`DiscordExtractor`](../../src/discord_extractor.py):

1. **Channel listing**:
   ```
   channels -g <server_id> --include-threads all --include-categories --relative-positions --show-positions
   ```
2. **JSON export**:
   ```
   export --parallel <group_size> -c <id> -f Json \
     -o "<folder>/%P# %T/%p# %C.json" \
     --threads-output "<folder>/%N# %M/Threads/%P-%p# %C.json" \
     --locale en-GB --utc [--after <date>] \
     --fuck-russia --include-threads all --relative-positions --skip-reaction-details
   ```

Options irrelevant to these flags (HTML/CSV/PlainText writers, `--media`, `--partition`, `--filter`, `--reverse`, `--before`, reaction user fetching) are omitted. Note that `--fuck-russia` simply suppresses the startup banner.

---

## 1. Discord API Client, Auth, Rate Limits & Retries

### Base URL & Authentication
- **Base API URL**: `https://discord.com/api/v10/`
- **Token kind detection** (performed lazily once per client and cached):
  1. Send `GET users/@me` with header `Authorization: <token>` (User token format).
  2. If status is **not** `401 Unauthorized`, token kind is `User`.
  3. Otherwise, send `GET users/@me` with header `Authorization: Bot <token>`.
  4. If status is **not** `401 Unauthorized`, token kind is `Bot`.
  5. Otherwise, fail fatally (invalid token).
- Use the resolved `Authorization` header (`Bot <token>` or `<token>`) for all subsequent requests.

### Retries & Resilience
Wrap HTTP requests in retry logic (up to **8 retries**):
- **Retryable conditions**:
  - HTTP status `429` (Too Many Requests), `408` (Request Timeout), or `>= 500` (5xx).
  - Network/socket/timeout/TLS exceptions.
- **Retry delay**:
  - If the `Retry-After` response header is present (seconds delta), wait `retry_after + 1.0` seconds.
  - Otherwise, wait `2^attempt_index + 1` seconds (`attempt_index` starting at `0`: 2s, 3s, 5s, 9s, ...).

### Advisory Rate Limits
Enabled by default (`--respect-rate-limits=true`). After each HTTP response (before returning it):
- Read headers `X-RateLimit-Remaining` (int) and `X-RateLimit-Reset-After` (float seconds).
- If `remaining <= 0` and `reset_after` is present:
  ```python
  delay = max(0.0, min(reset_after + 1.0, 60.0))
  sleep(delay)
  ```

### Strict vs Optional Requests
- **Strict requests** (guilds, guild channels, guild roles, channel lookup, active guild threads, message batch listing):
  - `401`: fatal error (stop entire command).
  - `403` / `404`: non-fatal channel-level error (skip/record error for that channel).
  - Any other non-2xx: fatal error.
- **Optional requests** (user lookup, member lookup, parent channel lookup, single-message lookup, first/last message probe, user thread search, bot archived threads):
  - Any non-2xx status returns `None` instead of raising.

### Bot `MESSAGE_CONTENT` Intent Check
When fetching a batch of messages, if **every** message in the batch is empty (`not content.strip()` and no attachments, embeds, stickers, or poll) and the token kind is `Bot`:
- Call `GET applications/@me`.
- Check `flags` integer bitmask: at least one of `262144` (`GATEWAY_MESSAGE_CONTENT`) or `524288` (`GATEWAY_MESSAGE_CONTENT_LIMITED`) must be set. Otherwise abort fatally.

---

## 2. Snowflakes & Date Conversion

Discord epoch is `1420070400000` ms (`2015-01-01T00:00:00Z`).

- **Snowflake -> UTC datetime**:
  ```python
  unix_ms = (int(snowflake) >> 22) + 1420070400000
  dt = datetime.fromtimestamp(unix_ms / 1000.0, tz=timezone.utc)
  ```
- **Datetime -> Snowflake** (used for `--after <date>`):
  ```python
  unix_ms = int(dt.timestamp() * 1000)
  snowflake = (unix_ms - 1420070400000) << 22
  ```
- **Parsing `--after <value>`**:
  - If `<value>` is an unsigned integer string, use it directly as a snowflake ID.
  - Otherwise, parse as a date/datetime (assuming local timezone if no offset is specified, or using its explicit offset/UTC `Z`) and convert via `Datetime -> Snowflake`.

---

## 3. Channel Types, Guilds & Relative Positioning

### Channel Types (`type` integer in Discord API)
| Value | Name | Flags |
|---|---|---|
| `0` | `GuildTextChat` | Text |
| `1` | `DirectTextChat` | DM |
| `2` | `GuildVoiceChat` | `is_voice = True` |
| `3` | `DirectGroupTextChat` | DM |
| `4` | `GuildCategory` | `is_category = True` |
| `5` | `GuildNews` | Announcement |
| `10` | `GuildNewsThread` | `is_thread = True` |
| `11` | `GuildPublicThread` | `is_thread = True` |
| `12` | `GuildPrivateThread` | `is_thread = True` |
| `13` | `GuildStageVoice` | `is_voice = True` |
| `14` | `GuildDirectory` | Directory |
| `15` | `GuildForum` | Forum (not directly exportable) |

Common derived properties on a `Channel`:
- `is_empty`: `last_message_id is None`
- `is_archived`: `bool((thread_metadata or {}).get("archived", False))`
- `name`: `json["name"]` (if non-whitespace), else comma-joined recipient display names sorted by user ID (for DMs), else `str(id)`.
- `topic`: `json.get("topic")` (nullable string).
- `icon_url`: if `json.get("icon")` is non-empty, `https://cdn.discordapp.com/channel-icons/{id}/{hash}.{"gif" if hash.startswith("a_") else "png"}?size=512`, else `None`.
- `hierarchical_name`: `" / ".join([*ancestors_top_down_names, self.name])` (e.g., `"Category / channel-name"` or `"Category / parent / thread-name"`).
- `may_have_messages_after(target_id)`: `not is_empty and target_id < last_message_id`

### Guild Metadata
- Endpoint: `GET guilds/{guild_id}`
- Fields:
  - `id`: string snowflake
  - `name`: `json["name"]`
  - `icon_url`: if `json.get("icon")` is non-empty:
    `https://cdn.discordapp.com/icons/{id}/{hash}.{"gif" if hash.startswith("a_") else "png"}?size=512`
    Otherwise fallback: `https://cdn.discordapp.com/embed/avatars/0.png`

### Fetching Guild Channels with `--relative-positions`
Endpoint: `GET guilds/{guild_id}/channels` (returns a JSON list).

Because Discord assigns `position` independently per channel type (text vs voice vs category), DCE normalizes positions when `relative_positions=True`:
1. Sort the raw channel array by key:
   ```python
   (
       int(ch["parent_id"]) if ch.get("parent_id") else 0,  # null/no parent comes first
       int(ch["type"]),
       int(ch["position"]),
   )
   ```
   *(Note: if `relative_positions=False`, sorting is `(int(ch["position"]), int(ch["id"]))` instead.)*
2. Build `parents_by_id` from all items in the sorted array where `type == 4` (`GuildCategory`), assigning each category a 1-based position `i + 1` in that sorted order.
3. Iterate through the sorted array to construct `Channel` objects:
   - Resolve `parent = parents_by_id.get(ch.get("parent_id"))`.
   - Maintain `position = 0` and `previous_parent = None`:
     - If `parent != previous_parent`: set `previous_parent = parent`, `position = 1`.
     - Else: `position += 1`.
   - Assign `channel.position = position`.
   *(Quirk from DCE: because `previous_parent` starts as `None`, all top-level items with `parent is None`—uncategorized channels and categories—share the initial `1, 2, 3...` counter, and then `position` resets to `1` at the start of each category.)*

---

## 4. Thread Discovery (`--include-threads all` + `--relative-positions`)

Given a list of candidate parent channels (either all guild channels for `channels`, or the resolved `-c` channels for `export`):

1. **Filter eligible parent channels**: keep channels where:
   - `not channel.is_category` (`type != 4`)
   - `not channel.is_voice` (`type not in (2, 13)`)
   - `not channel.is_empty` (`last_message_id is not None`)
   *(Note: `--after` is NOT used to skip parent channels, because a thread may have messages newer than the parent channel's `last_message_id`.)*
2. Deduplicate discovered threads by `thread.id` (`seen_thread_ids`).
3. **If token kind is `User`**:
   For each eligible `channel`, run two loops: `is_archived = False` then `is_archived = True`:
   - Maintain `offset = 0`.
   - Loop:
     - Call optional `GET channels/{channel.id}/threads/search` with query parameters:
       - `sort_by=id` (because `relative_positions=True`; otherwise `last_message_time`)
       - `sort_order=desc`
       - `archived=false` or `true`
       - `offset={offset}`
     - If response is `None`, break.
     - For each `thread_json` in `response["threads"]`:
       - Parse `thread` with `parent=channel` and `position=offset` (0-based).
       - **Early stop for `--after`** (if `after` is set): if `not thread.may_have_messages_after(after)`, break out of both the thread loop and the pagination loop.
       - If `thread.id` not in `seen_thread_ids`, add and yield `thread`.
       - `offset += 1`
     - If not `response["has_more"]`, break.
4. **If token kind is `Bot`**:
   Collect raw `thread_json` items across:
   - **Active threads**: once per unique `guild_id`, call strict `GET guilds/{guild_id}/threads/active` and collect `response["threads"]`.
   - **Archived threads** (`--include-threads all`): for each eligible `channel` and each `archive_type` in `("public", "private")`:
     - `current_before = None` (ISO-8601 string)
     - Loop:
       - Call optional `GET channels/{channel.id}/threads/archived/{archive_type}` (include `?before={current_before}` if not `None`).
       - If response is `None`, break.
       - Collect all items in `response["threads"]`; update `current_before = thread_json["thread_metadata"]["archive_timestamp"]` for each item.
       - If not `response["has_more"]`, break.
   - **Sort & assign relative positions** (`relative_positions=True`):
     - Sort all collected `thread_json` items by `(int(t["parent_id"]), int(t["id"]))`.
     - Walk sorted items, resetting `thread_position = 1` whenever `parent` changes (else `thread_position += 1`).
     - Keep only threads whose `parent` is in the eligible `filtered_channels` set, deduplicate by `thread.id`, and set `thread.position = thread_position`.

---

## 5. Command 1: `channels`

CLI shape:
```
channels -g <guild_id> --include-threads all --include-categories --relative-positions --show-positions
```

### Execution & Output Format
1. Fetch `unsorted_channels = get_guild_channels(guild_id, relative_positions=True)`.
2. `categories = sorted([c for c in unsorted_channels if c.is_category], key=lambda c: c.position)`.
3. `channels = sorted([c for c in unsorted_channels if not c.is_category], key=lambda c: (c.parent.position if c.parent else -1, c.position))` (voice channels are included by default).
4. Compute column widths from `channels` (not `categories` or `threads`):
   - `channel_id_max_len = max((len(str(c.id)) for c in channels), default=0)`
   - `max_pos_len = max((len(str(c.position)) for c in channels if c.position is not None), default=0)`
5. Fetch threads: `get_guild_threads(guild_id, include_archived=True, relative_positions=True)` and sort ascending by `t.position`.
6. Print to stdout (note: uncategorized channels with `parent is None` are not printed because iteration is over `categories`):
   ```python
   indent = "   "  # 3 spaces because --include-categories is set
   for category in categories:
       cat_id = str(category.id).ljust(channel_id_max_len)
       cat_pos = (f"{category.position}#").ljust(max_pos_len + 2)
       print(f"{cat_id} \\ {cat_pos}{category.name}")

       for ch in [c for c in channels if c.parent and c.parent.id == category.id]:
           ch_id = str(ch.id).ljust(channel_id_max_len)
           ch_pos = (f"{ch.position}#").ljust(max_pos_len + 2)
           print(f"{indent}{ch_id} | {ch_pos}{ch.hierarchical_name}")

           ch_threads = [t for t in threads if t.parent and t.parent.id == ch.id]
           thread_id_max_len = max((len(str(t.id)) for t in ch_threads), default=0)
           for th in ch_threads:
               th_id = str(th.id).ljust(thread_id_max_len)
               th_pos = (f"{th.position}#").ljust(max_pos_len + 2)
               status = "Archived" if th.is_archived else "Active"
               print(f"{indent} * {th_id} | {th_pos}Thread / {th.name} | {status}")
   ```

---

## 6. Command 2: `export`

CLI shape:
```
export --parallel <group_size> -c <id> -f Json \
  -o "<folder>/%P# %T/%p# %C.json" \
  --threads-output "<folder>/%N# %M/Threads/%P-%p# %C.json" \
  --locale en-GB --utc [--after <date>] \
  --fuck-russia --include-threads all --relative-positions --skip-reaction-details
```

### Channel Resolution & Thread Unwrapping
1. For each `-c <id>` provided:
   - Fetch `ch = GET channels/{id}` (and recursively fetch `parent_id` via optional `GET channels/{parent_id}` if present).
   - Because `ch.is_category` or `relative_positions=True`:
     - Fetch `guild_channels = get_guild_channels(ch.guild_id, relative_positions=True)` (cache per `guild_id`).
     - If `ch.is_category`: add all `gc` in `guild_channels` where `gc.parent and gc.parent.id == ch.id`.
     - Else: find `gc` in `guild_channels` where `gc.id == ch.id` and add `gc` (this ensures `position` and `parent.position` reflect `--relative-positions` even when exporting channel-by-channel!).
2. **Thread unwrapping** (`--include-threads all`):
   - Call `get_channel_threads(channels, include_archived=True, before=None, after=after, relative_positions=True)` and append all returned threads to the export list.
   - Remove all `GuildForum` channels (`type == 15`) from the export list (their constituent threads are exported instead).
3. Export the resulting list of channels/threads with concurrency capped at `max(1, parallel_limit)`.
   - If a single channel fails with a non-fatal error (e.g., `403`/`404`), record the error and continue exporting the others; fail the overall run only if **all** channels fail.

### Output Path Templates & Escaping
- Select template: `threads_output` if `channel.is_thread` else `output`.
- Replace every `%<char>` token in the template. **Each substituted token value** is escaped with `escape_file_name`:
  - Replace all OS-invalid filename characters (`< > : " / \ | ? *` and ASCII control characters `\x00`–`\x1f`) with `_`.
  - Strip trailing `.` and space characters (Windows compatibility).
- Supported tokens:
  - `%g`: `str(guild.id)`
  - `%G`: `guild.name`
  - `%t`: `str(channel.parent.id)` if `channel.parent` else `""` (category ID for channel; parent channel ID for thread)
  - `%T`: `channel.parent.name` if `channel.parent` else `""` (category name for channel; parent channel name for thread)
  - `%m`: for thread: `str(channel.parent.parent.id)` or `""`; for channel: `str(channel.parent.id)` or `""` (always category ID)
  - `%M`: for thread: `channel.parent.parent.name` or `""`; for channel: `channel.parent.name` or `""` (always category name)
  - `%c`: `str(channel.id)`
  - `%C`: `channel.name`
  - `%p`: `str(channel.position)` if `channel.position is not None` else `"0"`
  - `%P`: `str(channel.parent.position)` if `channel.parent and channel.parent.position is not None` else `"0"`
  - `%N`: for thread: `str(channel.parent.parent.position)` or `"0"`; for channel: `str(channel.parent.position)` or `"0"` (always category position)
  - `%a`: `after_dt.strftime("%Y-%m-%d")` if `after` else `""`
  - `%b`: `before_dt.strftime("%Y-%m-%d")` if `before` else `""`
  - `%d`: current local date `YYYY-MM-DD`
  - `%%`: `"%"`

Create parent directories before opening the output file.

### Per-Channel Export Lifecycle
1. Fetch `guild = GET guilds/{channel.guild_id}`.
2. Preload context caches for that channel export:
   - `channels_by_id`: all channels from `get_guild_channels(guild.id, relative_positions=True)`.
   - `roles_by_id`: all roles from `GET guilds/{guild.id}/roles`.
3. **Important**: Even if the channel is empty (`channel.is_empty`) or has no messages after `--after` (`after is not None and not channel.may_have_messages_after(after)`), **still create the output `.json` file** with `"messages": []` and `"messageCount": 0` (treat as a warning, not a failure).

### Message Fetching (Chronological Order)
Discord's `GET channels/{id}/messages` does not accept `after` and `before` simultaneously, and returns each batch newest-to-oldest. DCE fetches chronologically as follows:
1. **Probe terminal (`omega`) message**:
   - Call optional `GET channels/{channel_id}/messages?limit=1` (gets latest message).
   - If `omega is None` or (`after` is set and `omega.timestamp < after_dt`): yield 0 messages (file still gets empty `messages: []`, `messageCount: 0`).
2. **Forward pagination**:
   - `current_boundary = after if after is not None else 0`
   - Loop:
     - Fetch strict `GET channels/{channel_id}/messages?limit=100&after={current_boundary}`.
     - Reverse the returned array so messages are **oldest-to-newest**.
     - If batch is empty, break.
     - Run the Bot `MESSAGE_CONTENT` check if all messages in the batch are empty.
     - For each `msg` in batch:
       - If `int(msg.id) > int(omega.id)`: stop completely.
       - **Thread starter resolution**: if `msg.type == 21` (`ThreadStarterMessage`) and `msg.message_reference` has `channel_id` and `message_id`:
         - Call optional `GET channels/{ref_channel_id}/messages?around={ref_message_id}&limit=1`.
         - Find the item whose `id == ref_message_id`; if found, **replace** `msg` with that resolved message.
       - Emit `msg`.
     - Set `current_boundary = batch[-1].id`.

### Member, Role, Channel & Color Resolution
- Before writing a message, populate the member cache for all referenced users on that message:
  - `msg.author`
  - every user in `msg.mentions`
  - `msg.referenced_message.author` (if present)
  - `msg.interaction.user` (if present)
- Additionally, during markdown formatting, any `<@id>` / `<@!id>` mention populates that `id` (with `fallback_user=None`), and any `<#id>` / `<#!id>` mention not already in `channels_by_id` triggers an optional `GET channels/{id}` (cached even if `None`, e.g. for threads or deleted channels).
- **Member lookup (`populate_member(user_id, fallback_user=None)`)** (cached per export by `user_id`, including `None`):
  1. Call optional `GET guilds/{guild_id}/members/{user_id}`.
  2. If `None` (user left the guild):
     - If `fallback_user` was provided, build a dummy member from `fallback_user` (`nick=None`, `avatar=None`, `roles=[]`).
     - Else call optional `GET users/{user_id}` and build a dummy member if found (otherwise cache `None`).
- **User roles**: map `member.role_ids` via `roles_by_id`, discard missing roles, sort by `role.position` **descending**.
- **User color**: first non-null `color` among the user's sorted roles. (A Discord role `color == 0` is treated as `None`/no color.) Format as uppercase `"#RRGGBB"`.

### CDN URL Formulas & User Defaults
- **User**:
  - `name`: `json["username"]`
  - `discriminator`: `int(json["discriminator"])` if non-empty and `!= 0`, else `None`. Formatted as `f"{discriminator:04d}"` if present, else `"0000"`.
  - `display_name`: `json.get("global_name")` (if non-whitespace) else `username`.
  - `nickname` in JSON output: `member.nick` (if non-whitespace) else `user.display_name`.
  - `avatar_url`:
    - If `member` has `avatar` hash: `https://cdn.discordapp.com/guilds/{guild_id}/users/{user_id}/avatars/{hash}.{"gif" if hash.startswith("a_") else "png"}?size=512`
    - Else if `user` has `avatar` hash: `https://cdn.discordapp.com/avatars/{user_id}/{hash}.{"gif" if hash.startswith("a_") else "png"}?size=512`
    - Else fallback index: `(discriminator % 5)` if `discriminator is not None` else `((int(user_id) >> 22) % 6)`, URL: `https://cdn.discordapp.com/embed/avatars/{index}.png`.
- **Custom Emoji**:
  - `https://cdn.discordapp.com/emojis/{emoji_id}.{"gif" if is_animated else "png"}`
- **Standard Emoji (Twemoji SVG)**:
  - Convert Unicode string to codepoints. If **none** of the codepoints is `0x200D` (ZWJ), strip all `0xFE0F` (variation selector-16) codepoints; if `0x200D` is present, keep `0xFE0F`.
  - Join lowercase hex codepoints (no leading zeros) with `-`:
    `https://cdn.jsdelivr.net/gh/twitter/twemoji@latest/assets/svg/{codepoints}.svg`
- **Sticker**:
  - `format_type`: `1` -> `Png` (`.png`), `2` -> `Apng` (`.png`), `3` -> `Lottie` (`.json`), `4` -> `Gif` (`.gif`).
  - URL: `https://cdn.discordapp.com/stickers/{sticker_id}.{ext}`

### Embed Merging (Twitter Multi-Image Workaround)
When parsing `message.embeds`, Discord sometimes splits multi-image Twitter embeds into consecutive embed objects:
- If an embed has `url` containing `://twitter.com/` (case-insensitive), merge any immediately following embeds that have the exact same `url`, no `timestamp`, no `author`, no `color`, blank `description`, empty `fields`, `len(images) == 1` (`image` property present), and no `footer` into the first embed's `images` list.

### System Notification Fallback Content
Messages with `type` in `{1, 2, 3, 4, 5, 6, 7, 18, 46}` (`is_system_notification`) ignore markdown formatting and output literal fallback text for `"content"`:
- `1` (`RecipientAdd`): `"Added {mentions[0].display_name} to the group."` (or `"Added a recipient."` if no mentions)
- `2` (`RecipientRemove`): `"Left the group."` if `mentions[0].id == author.id`, else `"Removed {mentions[0].display_name} from the group."` (or `"Removed a recipient."` if no mentions)
- `3` (`Call`): `f"Started a call that lasted {round_minutes:,} minutes."` (`call.ended_timestamp - msg.timestamp` total minutes formatted with `n0`, or `"0"` if null)
- `4` (`ChannelNameChange`): `f"Changed the channel name: {content}"` if `content.strip()` else `"Changed the channel name."`
- `5` (`ChannelIconChange`): `"Changed the channel icon."`
- `6` (`ChannelPinnedMessage`): `"Pinned a message."`
- `7` (`GuildMemberJoin`): `"Joined the server."`
- `18` (`ThreadCreated`): `"Started a thread."`
- `46` (`PollResult`): inspect first embed with `type == "poll_result"`: if found and `poll_question_text` field non-whitespace, `f"{author.display_name}'s poll {question} has closed."`; if question blank, `f"{author.display_name}'s poll has closed."`; if no poll_result embed, `"A poll has closed."`

### Markdown Formatting & Inline Emojis in JSON
JSON exports apply two distinct markdown passes:

1. **Text field formatting** (applied to `message.content`, `forwardedMessage.content`, `embed.title`, `embed.description`, `embedField.name`, `embedField.value`):
   Uses DCE's **minimal** sequential regex matcher (first-earliest-match-wins; bold/italic/code-blocks/links/standard-emojis are NOT modified):
   - `@everyone` -> `@everyone`
   - `@here` -> `@here`
   - `<@!?(\d+)>` -> `f"@{display_name}"` where `display_name = member.nick or member.user.display_name` (or `"Unknown"` if unresolvable)
   - `<#!?(\d+)>` -> `f"#{channel.name}"` (or `"#deleted-channel"`), plus `" [voice]"` if `channel.is_voice`
   - `<@&(\d+)>` -> `f"@{role.name}"` (or `"@deleted-role"`)
   - `<(a)?:(.+?):(\d+?)>` -> `f":{name}:"`
   - `<t:(-?\d+)(?::(\w))?>` -> UTC date formatted with `en-GB` rules below (or `"Invalid date"` on overflow/unknown style):

   | Style | Output (`--utc --locale en-GB`) | Example (`2024-03-05 14:07:09 UTC`) |
   |---|---|---|
   | `t` | `HH:mm` | `14:07` |
   | `T` | `HH:mm:ss` | `14:07:09` |
   | `d` | `dd/MM/yyyy` | `05/03/2024` |
   | `D` | `dd MMMM yyyy` | `05 March 2024` |
   | `f` | `dd MMMM yyyy HH:mm` | `05 March 2024 14:07` |
   | `F` | `dd MMMM yyyy HH:mm:ss` | `05 March 2024 14:07:09` |
   | `r`, `R`, omitted | `dd/MM/yyyy HH:mm` (`.NET "g"`) | `05/03/2024 14:07` |
   | anything else | `"Invalid date"` | `Invalid date` |

2. **`inlineEmojis` extraction** (applied to raw `message.content` and raw `embed.description`):
   Uses DCE's **full** markdown parser (max recursion depth 32) so that emojis inside code blocks (`` `...` `` / ```` ```...``` ````), backslash-escaped symbols, or ignored symbols (`\u26A7\u2640\u2642\u2695\u267E\u00A9\u00AE\u2122`) are **not** extracted as emojis, while:
   - Custom emojis `<(a)?:(.+?):(\d+?)>` -> `Emoji(id, name, is_animated)`
   - Unicode standard emojis (matched longest-first from DCE's `EmojiIndex`, e.g., ZWJ/skin-tone sequences before base emojis) -> `Emoji(None, unicode_str, False)` with `code = EmojiIndex[unicode_str]`
   - Shortcode standard emojis `:([\w_]+):` (if in `EmojiIndex`) -> `Emoji(None, unicode_str, False)` with `code = shortcode`
   Deduplicate extracted emojis by `emoji.name` preserving first occurrence.

   *(Note: If exact parity on standard emoji `code` names and `:shortcode:` matching is required, copy the static dictionary from `DiscordChatExporter.Core/Discord/Data/EmojiIndex.cs`, or substitute a compatible Discord shortcode mapping.)*

---

## 7. Exact JSON Output Schema

Serialize with **2-space indentation** and **un-escaped Unicode/HTML characters** (`json.dump(..., indent=2, ensure_ascii=False)`).

### Timestamps in JSON
Because `--utc` is passed, all JSON timestamp fields are UTC (`+00:00`) formatted in ISO-8601 extended format matching `.NET Utf8JsonWriter`:
- `"2021-07-14T21:00:00+00:00"` (omit fractional seconds when zero; include up to 7 digits trimming trailing zeros when non-zero, e.g. `2021-07-14T21:00:00.123+00:00`).
- `null` when absent.

### Root Object
```json
{
  "guild": {
    "id": "123456789012345678",
    "name": "Server Name",
    "iconUrl": "https://cdn.discordapp.com/icons/.../....png?size=512"
  },
  "channel": {
    "id": "123456789012345678",
    "type": "GuildTextChat",
    "categoryId": "123456789012345678",
    "category": "Category Name",
    "name": "channel-name",
    "topic": "Channel topic or null",
    "iconUrl": "..."
  },
  "dateRange": {
    "after": "2024-01-01T00:00:00+00:00",
    "before": null
  },
  "exportedAt": "2026-11-19T13:30:00.1234567+00:00",
  "messages": [ ... ],
  "messageCount": 0
}
```
Notes on `channel`:
- `type`: string enum name from the Channel Types table (e.g. `"GuildTextChat"`, `"GuildPublicThread"`).
- `categoryId` / `category`: direct `parent.id` and `parent.name` (for threads, this is the parent channel, not the category); `null` if no parent.
- `iconUrl`: **omitted** completely if null/whitespace (not written as `null`).

### `User` Object
```json
{
  "id": "123456789012345678",
  "name": "username",
  "discriminator": "0000",
  "nickname": "Server Nick or Global Display Name",
  "color": "#58B9FF",
  "isBot": false,
  "roles": [
    {
      "id": "123456789012345678",
      "name": "Role Name",
      "color": "#58B9FF",
      "position": 5
    }
  ],
  "avatarUrl": "https://cdn.discordapp.com/..."
}
```
- `color`: uppercase `"#RRGGBB"` or `null` (written explicitly as `null` when absent).
- `roles`: present on `message.author`, `message.mentions[]`, `message.interaction.user`; **omitted** on `reactions[].users[]` (though `users` is always `[]` with `--skip-reaction-details`).

### `Message` Object
```json
{
  "id": "123456789012345678",
  "type": "Default",
  "timestamp": "2024-01-01T12:00:00+00:00",
  "timestampEdited": null,
  "callEndedTimestamp": null,
  "isPinned": false,
  "content": "Formatted message content",
  "author": { ... },
  "attachments": [
    {
      "id": "123456789012345678",
      "url": "https://cdn.discordapp.com/attachments/...",
      "fileName": "file.png",
      "fileSizeBytes": 12345
    }
  ],
  "embeds": [ ... ],
  "stickers": [
    {
      "id": "123456789012345678",
      "name": "Sticker Name",
      "format": "Png",
      "sourceUrl": "https://cdn.discordapp.com/stickers/123456789012345678.png"
    }
  ],
  "reactions": [
    {
      "emoji": {
        "id": null,
        "name": "👍",
        "code": "thumbsup",
        "isAnimated": false,
        "imageUrl": "https://cdn.jsdelivr.net/gh/twitter/twemoji@latest/assets/svg/1f44d.svg"
      },
      "count": 3,
      "users": []
    }
  ],
  "mentions": [ ... ],
  "reference": {
    "type": "Default",
    "messageId": "123456789012345678",
    "channelId": "123456789012345678",
    "guildId": "123456789012345678"
  },
  "forwardedMessage": {
    "timestamp": "2024-01-01T10:00:00+00:00",
    "timestampEdited": null,
    "content": "Formatted forwarded content",
    "attachments": [ ... ],
    "embeds": [ ... ],
    "stickers": [ ... ]
  },
  "interaction": {
    "id": "123456789012345678",
    "name": "command_name",
    "user": { ... }
  },
  "inlineEmojis": [ ... ]
}
```
Conditional fields on `Message`:
- `type`: `"Default"`, `"RecipientAdd"`, `"RecipientRemove"`, `"Call"`, `"ChannelNameChange"`, `"ChannelIconChange"`, `"ChannelPinnedMessage"`, `"GuildMemberJoin"`, `"ThreadCreated"`, `"Reply"`, `"ThreadStarterMessage"`, `"PollResult"`. (If Discord returns an integer not in this set, DCE emits `str(int_value)`.)
- `reference`: **omitted** if `message_reference` is null. `reference.type` is `"Default"` (`0`) or `"Forward"` (`1`).
- `forwardedMessage`: **omitted** if `message_snapshots` is absent/empty (only first snapshot is used).
- `interaction`: **omitted** if `interaction` is null.
- `reactions[].users`: always `[]` because `--skip-reaction-details` is set.
- `emoji.id`: string snowflake for custom emojis, `null` for standard emojis (and `emoji.name` defaults to `"Unknown Emoji"` if null/empty in API response).

### `Embed` Object
```json
{
  "title": "",
  "url": null,
  "timestamp": null,
  "description": "",
  "color": "#58B9FF",
  "author": {
    "name": "Author Name",
    "url": null,
    "iconUrl": "https://...",
    "iconCanonicalUrl": "https://..."
  },
  "thumbnail": {
    "url": "https://...",
    "canonicalUrl": "https://...",
    "width": 120,
    "height": 120
  },
  "image": { ... },
  "video": { ... },
  "footer": {
    "text": "Footer text",
    "iconUrl": "https://...",
    "iconCanonicalUrl": "https://..."
  },
  "images": [ ... ],
  "fields": [
    {
      "name": "Formatted field name",
      "value": "Formatted field value",
      "isInline": true
    }
  ],
  "inlineEmojis": [ ... ]
}
```
Conditional fields on `Embed`:
- `title` and `description`: empty string `""` if null (not `null`).
- `color`: **omitted** if null (unlike `User.color` and `Role.color`, which write `null`).
- `author`, `thumbnail`, `image`, `video`, `footer`: each key is **omitted** if null.
  - Inside `author` / `footer`: `iconUrl` (`proxy_icon_url ?? icon_url`) and `iconCanonicalUrl` (`icon_url`) are **omitted** if `icon_url` is null/whitespace.
  - Inside `thumbnail` / `image` / `images[]` / `video`: `url` (`proxy_url ?? url`) and `canonicalUrl` (`url`) are **omitted** if `url` is null/whitespace; `width` and `height` are always written (number or `null`).
- `images`: array of embed images (contains `[image]` or merged Twitter images; `image` field above is `images[0]` when non-empty).
- `inlineEmojis`: extracted from raw `embed.description` (empty `[]` if `description` is blank).
