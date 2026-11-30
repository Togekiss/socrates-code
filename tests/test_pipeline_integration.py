import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re

# Ensure src and project root are in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
for p in (SRC_DIR.as_posix(), PROJECT_ROOT.as_posix()):
    if p not in sys.path:
        sys.path.insert(0, p)

import httpx
from sqlalchemy import inspect
from tests.test_env import skip_in_production_or_missing_fixture, use_socket_free_asyncio
DATA_ROOT = Path(os.environ.get("SOCRATES_DATA_DIR") or PROJECT_ROOT.as_posix())
# pyrefly: ignore [missing-import]
from db.skeleton_models import MessageSkeletonModel, SkeletonFlags  # noqa: E402
from db.session import (  # noqa: E402
    get_sqlite_path,
    get_skeleton_sqlite_path,
    db_session,
    skeleton_db_session,
    close_all_engines,
)
# pyrefly: ignore [missing-import]
from db.models import (
    BackupModel,
    ChannelModel,
    WriterModel,
    CharacterModel,
    EventModel,
    SceneModel,
    SceneParticipantModel,
    SceneIssueModel,
    FlaggedMessageModel,
    SeenDiscordUserModel,
    SceneKind,
    Step,
    Status,
)
# pyrefly: ignore [missing-import]
from db.migrate import migrate_single_backup
# pyrefly: ignore [missing-import]
from models.backup_context import BackupContext
# pyrefly: ignore [missing-import]
from models import ServerBackup, CharacterList, SceneManager
# pyrefly: ignore [missing-import]
from assign_ids import assign_ids
# pyrefly: ignore [missing-import]
from fix_bad_messages import fix_bad_messages
# pyrefly: ignore [missing-import]
from index_scenes import index_scenes
# pyrefly: ignore [missing-import]
from backup_server import backup_server
from discord_extractor import (  # noqa: E402
    DISCORD_EPOCH_MS,
    DiscordExtractor,
    extract_inline_emojis,
    format_content,
    serialize_message,
)
# pyrefly: ignore [missing-import]
from deprecated.inject_category import inject_category
from tests.reset_test_backup import reset_test_backup
# pyrefly: ignore [missing-import]
import utils.exceptions as exc
import utils.tricks as t


_WEBHOOK_AVATAR_RE = re.compile(r"/avatars/(\d+)/")


def _dce_msg_to_raw_discord(msg: dict) -> dict:
    """Converts a DCE §7 exported message dict into a raw Discord REST API v10 message dict."""
    author = msg.get("author") or {}
    author_id = str(author.get("id") or "100000000000000001")
    is_bot = bool(author.get("isBot", False))
    if is_bot and author_id.isdigit() and int(author_id) < 100000:
        m_av = _WEBHOOK_AVATAR_RE.search(str(author.get("avatarUrl") or ""))
        author_id = m_av.group(1) if m_av else "1020068778626789457"

    raw_author = {
        "id": author_id,
        "username": str(author.get("name") or "Unknown"),
        "discriminator": str(author.get("discriminator") or "0"),
        "global_name": str(author.get("nickname") or author.get("name") or ""),
        "bot": is_bot,
        "avatar": None,
    }
    raw_type = 19 if msg.get("type") == "Reply" else 0
    raw_msg = {
        "id": str(msg["id"]),
        "channel_id": str(msg.get("channelId") or ""),
        "type": raw_type,
        "timestamp": msg.get("timestamp"),
        "edited_timestamp": msg.get("timestampEdited"),
        "pinned": bool(msg.get("isPinned", False)),
        "content": str(msg.get("content") or ""),
        "author": raw_author,
        "attachments": [
            {
                "id": str(a.get("id") or ""),
                "url": str(a.get("url") or ""),
                "filename": str(a.get("fileName") or "file"),
                "size": int(a.get("fileSizeBytes", 0) or 0),
            }
            for a in (msg.get("attachments") or [])
        ],
        "embeds": list(msg.get("embeds") or []),
        "sticker_items": [
            {"id": str(s.get("id") or ""), "name": str(s.get("name") or ""), "format_type": 1}
            for s in (msg.get("stickers") or [])
        ],
        "reactions": [],
        "mentions": [
            {
                "id": str(m.get("id") or "100000000000000002"),
                "username": str(m.get("name") or "user"),
                "discriminator": str(m.get("discriminator") or "0"),
                "global_name": str(m.get("nickname") or m.get("name") or "user"),
                "bot": bool(m.get("isBot", False)),
            }
            for m in (msg.get("mentions") or [])
        ],
    }
    if isinstance(msg.get("reference"), dict):
        ref = msg["reference"]
        raw_msg["message_reference"] = {
            "type": 1 if ref.get("type") == "Forward" else 0,
            "message_id": ref.get("messageId"),
            "channel_id": ref.get("channelId"),
            "guild_id": ref.get("guildId"),
        }
    return raw_msg


class ElysiumMockDiscordServer:
    """
    Reusable offline Discord REST API v10 simulator driven by httpx.MockTransport,
    synthesizing guild, categories, channels, threads, members, and paginated messages
    from `Backups/Elysium-sql-tests-clean/Data` (and optionally `Update`).
    """

    GUILD_ID = "857848490683269161"

    def __init__(
        self,
        clean_backup_root: Path,
        *,
        include_update: bool = True,
        bot_token_mode: str = "valid",
        members_403: bool = False,
        rate_limit_once_429: bool = False,
    ):
        self.clean_root = Path(clean_backup_root)
        self.include_update = include_update
        self.bot_token_mode = bot_token_mode
        self.members_403 = members_403
        self.rate_limit_once_429 = rate_limit_once_429
        self._429_fired = False
        self.fetched_channel_history_ids: list[str] = []
        self.requests_seen: list[str] = []

        self.guild = {
            "id": self.GUILD_ID,
            "name": "(+18) Diabolik: Elysium",
            "icon": "f9774c466fbffcc2b6968b0112d787c5",
            "roles": [
                {"id": self.GUILD_ID, "name": "@everyone", "color": 0, "position": 0},
                {"id": "900000000000000001", "name": "Writer", "color": 0x3498DB, "position": 1},
            ],
        }

        self.messages_by_channel: dict[str, list[dict]] = {}
        self.members: list[dict] = []
        self.channels: list[dict] = []
        self.threads: list[dict] = []
        self._load_fixtures()

    def _load_json_dir_messages(self, base_dir: Path) -> None:
        if not base_dir.exists():
            return
        for jf in sorted(base_dir.rglob("*.json")):
            data = json.loads(jf.read_text(encoding="utf-8"))
            ch = data.get("channel") or {}
            cid = str(ch.get("id") or "")
            if not cid:
                continue
            existing = {str(m["id"]): m for m in self.messages_by_channel.get(cid, [])}
            for m in data.get("messages") or []:
                raw_m = _dce_msg_to_raw_discord(m)
                existing[raw_m["id"]] = raw_m
            ordered = sorted(existing.values(), key=lambda x: int(x["id"]))
            self.messages_by_channel[cid] = ordered

    def _load_fixtures(self) -> None:
        self._load_json_dir_messages(self.clean_root / "Data")
        if self.include_update:
            self._load_json_dir_messages(self.clean_root / "Update")

        # Harvest sample non-bot members from loaded messages
        seen_members: dict[str, dict] = {}
        for msgs in self.messages_by_channel.values():
            for rm in msgs:
                auth = rm.get("author") or {}
                uid = str(auth.get("id") or "")
                if not auth.get("bot") and uid.isdigit() and int(uid) >= 100000 and uid not in seen_members:
                    seen_members[uid] = {
                        "user": dict(auth),
                        "nick": auth.get("global_name") or auth.get("username"),
                        "roles": ["900000000000000001"],
                    }
        self.members = sorted(seen_members.values(), key=lambda m: int(m["user"]["id"]))

        # Build 28 ordered categories so relative positions match Data/ & Update/:
        # 6 -> CURRENT EVENT, 7 -> Group Chats, 14 -> The Twisted Viper Bar, 23 -> NSFW Events, 28 -> EVENT STORAGE
        real_cats = {
            6: ("1008065547155558431", "CURRENT EVENT"),
            7: ("1106268351220678767", "Group Chats"),
            14: ("1019770957172326470", "The Twisted Viper Bar"),
            23: ("1345359342970343486", "NSFW Events"),
            28: ("987749861963214878", "EVENT STORAGE"),
        }
        for pos_idx in range(1, 29):
            if pos_idx in real_cats:
                cid, cname = real_cats[pos_idx]
            else:
                cid, cname = (str(900000000000000100 + pos_idx), "OOC")
            if not self.include_update and pos_idx == 23:
                continue
            self.channels.append({"id": cid, "type": 4, "name": cname, "position": pos_idx - 1})

        def _last_mid(cid: str) -> str | None:
            msgs = self.messages_by_channel.get(cid) or []
            return msgs[-1]["id"] if msgs else None

        # Non-category text channels
        text_specs = [
            ("1008065681998221352", "1008065547155558431", "hotel-lobby", 0),
            ("1008065639467982868", "1008065547155558431", "game-booths", 1),
            ("858215486272962581", "1106268351220678767", "chatroom", 0),
            ("1013915163423932496", "1019770957172326470", "barside", 0),
            ("1019771259896205382", "1019770957172326470", "back-of-bar", 1),
            ("1019771317303644261", "1019770957172326470", "bar-tables", 2),
            ("1008065664034025533", "987749861963214878", "medical-tent", 0),
        ]
        if self.include_update:
            text_specs.append(("1345360008409518121", "1345359342970343486", "room-9", 0))

        for ch_id, p_id, ch_name, pos in text_specs:
            self.channels.append(
                {
                    "id": ch_id,
                    "type": 0,
                    "parent_id": p_id,
                    "name": ch_name,
                    "position": pos,
                    "last_message_id": _last_mid(ch_id),
                }
            )

        # Threads
        thread_specs = [
            ("1132200643776487524", "1008065639467982868", "Tamina Freaky Hours~"),
            ("1141818382782574645", "1019771259896205382", "A Toast to Emnity (Shin/Rin)"),
            ("1158294831097970738", "1019771259896205382", "Conversation"),
            ("1131989202465210569", "1008065664034025533", "Room 4: Ruki, Aoi, Kaoru"),
        ]
        if self.include_update:
            thread_specs.extend(
                [
                    ("1132744421587296397", "1008065639467982868", "Sand Dunes"),
                    ("1285969286808076360", "1019771317303644261", "Full Moon"),
                ]
            )
        for th_id, p_id, th_name in thread_specs:
            self.threads.append(
                {
                    "id": th_id,
                    "type": 11,
                    "parent_id": p_id,
                    "name": th_name,
                    "last_message_id": _last_mid(th_id),
                    "thread_metadata": {"archived": False},
                }
            )

    def make_transport(self) -> httpx.MockTransport:
        def _handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            self.requests_seen.append(f"{request.method} {path}")

            if self.rate_limit_once_429 and path == f"/api/v10/guilds/{self.GUILD_ID}" and not self._429_fired:
                self._429_fired = True
                return httpx.Response(
                    429,
                    json={"message": "You are being rate limited.", "retry_after": 0.01, "global": False},
                    headers={"Retry-After": "0.01"},
                )

            if path == "/api/v10/users/@me":
                if self.bot_token_mode == "unauthorized":
                    return httpx.Response(401, json={"message": "401: Unauthorized"})
                is_bot = self.bot_token_mode == "valid"
                return httpx.Response(200, json={"id": "999999999999999999", "username": "SocratesBot", "bot": is_bot})

            if path == "/api/v10/applications/@me":
                return httpx.Response(200, json={"id": "999999999999999999", "flags": 262144 | 524288})

            if path == f"/api/v10/guilds/{self.GUILD_ID}":
                return httpx.Response(200, json=self.guild)

            if path == f"/api/v10/guilds/{self.GUILD_ID}/channels":
                return httpx.Response(200, json=self.channels)

            if path == f"/api/v10/guilds/{self.GUILD_ID}/threads/active":
                return httpx.Response(200, json={"threads": self.threads, "has_more": False})

            if path == f"/api/v10/guilds/{self.GUILD_ID}/members":
                if self.members_403:
                    return httpx.Response(403, json={"message": "Missing Access"})
                after = int(request.url.params.get("after") or "0")
                limit = int(request.url.params.get("limit") or "1000")
                page = [m for m in self.members if int(m["user"]["id"]) > after][:limit]
                return httpx.Response(200, json=page)

            if path.endswith("/threads/archived/public") or path.endswith("/threads/archived/private"):
                return httpx.Response(200, json={"threads": [], "has_more": False})

            if path.startswith("/api/v10/channels/") and path.endswith("/messages"):
                cid = path.split("/")[4]
                self.fetched_channel_history_ids.append(cid)
                after_raw = request.url.params.get("after")
                limit = int(request.url.params.get("limit") or "100")
                all_msgs = self.messages_by_channel.get(cid, [])
                if after_raw is not None:
                    after = int(after_raw)
                    msgs = [m for m in all_msgs if int(m["id"]) > after]
                    # Discord returns up to `limit` oldest-after-cursor messages in descending order
                    return httpx.Response(200, json=list(reversed(msgs[:limit])))
                # Without `after`, Discord returns the `limit` most recent messages in descending order
                return httpx.Response(200, json=list(reversed(all_msgs[-limit:])))

            parts = [p for p in path.split("/") if p]
            if len(parts) == 6 and parts[0] == "api" and parts[2] == "channels" and parts[4] == "messages":
                cid, mid = parts[3], parts[5]
                for m in self.messages_by_channel.get(cid, []):
                    if str(m["id"]) == mid:
                        return httpx.Response(200, json=m)
                return httpx.Response(404, json={"message": "Unknown Message"})

            return httpx.Response(404, json={"message": "Unknown Message"})

        return httpx.MockTransport(_handler)


@skip_in_production_or_missing_fixture()
class TestPipelineIntegration(unittest.TestCase):
    """
    End-to-end integration test verifying the complete SQLite migration and pipeline execution.
    Tests: JSON -> SQLite migration -> assign_ids -> fix_bad_messages -> index_scenes -> find_character_scenes -> update.
    """

    @classmethod
    def setUpClass(cls):
        reset_test_backup()
        cls.backup_path = (DATA_ROOT / "Backups" / "Elysium-sql-tests").as_posix()
        cls.backup_id = "1791895360"
        cls.backup_name = "Elysium-sql-tests"

    @classmethod
    def tearDownClass(cls):
        # Clear singleton caches and dispose db engines to release Windows file locks
        SceneManager.clear_cache()
        close_all_engines()
        reset_test_backup()

    def test_01_migration_json_to_sqlite(self):
        """Phase 1: Test that migrate_single_backup creates backup.sqlite and populates all tables."""
        t.log("console", "Testing migration from JSON to SQLite...")
        index = t.get_backups_index()
        b = next((b for b in index if str(b["backup_id"]) == str(self.backup_id)), None)
        b["path"] = self.backup_path
        report = migrate_single_backup(b, dry_run=False, skip_snapshots=False)

        db_file = get_sqlite_path(self.backup_path)
        self.assertTrue(Path(db_file).exists(), f"backup.sqlite must exist at {db_file}")

        # Check schema tables
        with db_session(backup_id=self.backup_id, backup_path=self.backup_path) as session:
            inspector = inspect(session.bind)
            tables = set(inspector.get_table_names())
            expected_tables = {
                "backups", "channels", "writers",
                "writer_aliases", "character_groups", "group_names", "characters",
                "character_names", "events", "scenes", "scene_participants", "scene_issues",
                "flagged_messages", "seen_discord_users"
            }
            self.assertTrue(expected_tables.issubset(tables), f"Missing tables: {expected_tables - tables}")

            backup = session.query(BackupModel).filter(BackupModel.backup_id == self.backup_id).first()
            self.assertIsNotNone(backup)
            self.assertEqual(backup.backup_name, self.backup_name)

            channels_count = session.query(ChannelModel).count()
            self.assertGreater(channels_count, 0, "Channels must be migrated")

            chars_count = session.query(CharacterModel).count()
            self.assertGreater(chars_count, 0, "Characters must be migrated")

        t.log("console", "Migration succeeded with full table coverage.")

    def test_02_assign_ids_execution(self):
        """Phase 2: Test assign_ids() using SQLite CharacterList with zero in-loop disk writes."""
        t.log("console", "Testing assign_ids step...")
        ctx = BackupContext.create(
            backup_id=self.backup_id,
            backup_path=self.backup_path,
        )
        ctx.dry_run = False
        ctx.debug_files = True

        with BackupContext.activate(context=ctx):
            assign_ids()

            # Verify step status in SQLite
            backup = ServerBackup.load(scope="base")
            self.assertEqual(backup.steps[Step.ASSIGN_IDS], Status.SUCCESS)

            # Verify character lookups in-memory/SQLite
            char_list = CharacterList.load()
            self.assertGreater(len(char_list.characters), 0)
            ophelia_id = char_list.find_id_by_name("Ophelia")
            self.assertIsNotNone(ophelia_id)

        t.log("console", "assign_ids executed successfully and updated SQLite step status.")

    def test_03_fix_bad_messages_execution(self):
        """Phase 3: Test fix_bad_messages() using SQLite curation_service."""
        t.log("console", "Testing fix_bad_messages step...")
        ctx = BackupContext.create(
            backup_id=self.backup_id,
            backup_path=self.backup_path,
        )
        ctx.dry_run = False
        ctx.debug_files = True

        with BackupContext.activate(context=ctx):
            fix_bad_messages()

            backup = ServerBackup.load(scope="base")
            self.assertEqual(backup.steps[Step.FIX_MESSAGES], Status.SUCCESS)

            # Chatroom channels in c.CHATROOM_CATEGORIES and event channels in Events must be skipped by fix_bad_messages
            with db_session(backup_id=self.backup_id, backup_path=self.backup_path) as session:
                chatroom_chan = session.query(ChannelModel).filter(ChannelModel.discord_id == "858215486272962581").first()
                if chatroom_chan:
                    flagged_count = session.query(FlaggedMessageModel).filter(
                        FlaggedMessageModel.backup_id == str(self.backup_id),
                        FlaggedMessageModel.channel_pk == chatroom_chan.pk
                    ).count()
                    self.assertEqual(flagged_count, 0, "Chatroom channels must have 0 flagged messages")

                event_chan = session.query(ChannelModel).filter(ChannelModel.discord_id == "1008065639467982868").first()
                if event_chan:
                    event_flagged = session.query(FlaggedMessageModel).filter(
                        FlaggedMessageModel.backup_id == str(self.backup_id),
                        FlaggedMessageModel.channel_pk == event_chan.pk
                    ).count()
                    self.assertEqual(event_flagged, 0, "Event channels must have 0 flagged messages")

        t.log("console", "fix_bad_messages executed successfully and updated SQLite step status.")

    def test_04_index_scenes_execution(self):
        """Phase 4: Test index_scenes() saving indexed scenes, chat sessions, and events into SQLite."""
        t.log("console", "Testing index_scenes step...")
        ctx = BackupContext.create(
            backup_id=self.backup_id,
            backup_path=self.backup_path,
        )
        ctx.dry_run = False
        ctx.debug_files = True

        with BackupContext.activate(context=ctx):
            index_scenes()

            backup = ServerBackup.load(scope="base")
            self.assertEqual(backup.steps[Step.INDEX_SCENES], Status.SUCCESS)

            # Verify scenes were persisted directly in SQLite
            with db_session(backup_id=self.backup_id, backup_path=self.backup_path) as session:
                scenes_count = session.query(SceneModel).filter(SceneModel.backup_id == self.backup_id).count()
                self.assertGreater(scenes_count, 0, "Indexed scenes must be stored in SQLite scenes table")

                # Verify RP scenes and chatroom sessions
                rp_scenes_count = session.query(SceneModel).filter(
                    SceneModel.backup_id == self.backup_id,
                    SceneModel.kind == SceneKind.SCENE.value
                ).count()
                self.assertEqual(rp_scenes_count, 13, "Should have 13 RP scenes")

                session_scenes_count = session.query(SceneModel).filter(
                    SceneModel.backup_id == self.backup_id,
                    SceneModel.kind == SceneKind.SESSION.value
                ).count()
                self.assertEqual(session_scenes_count, 121, "Should have 121 chatroom sessions")

                # Verify Events and Event channel/thread scenes
                events_count = session.query(EventModel).filter(
                    EventModel.backup_id == self.backup_id
                ).count()
                self.assertEqual(events_count, 4, "Should have 4 indexed events in SQLite")

                event_scenes_count = session.query(SceneModel).filter(
                    SceneModel.backup_id == self.backup_id,
                    SceneModel.kind == SceneKind.EVENT.value
                ).count()
                self.assertEqual(event_scenes_count, 7, "Should have 7 event scene segments (5 channel segments + 2 threads)")

                # Verify participant details on session scenes
                session_participants = (
                    session.query(SceneParticipantModel)
                    .join(SceneModel, SceneParticipantModel.scene_pk == SceneModel.pk)
                    .filter(SceneModel.backup_id == self.backup_id, SceneModel.kind == SceneKind.SESSION.value)
                    .all()
                )
                self.assertGreater(len(session_participants), 0, "Chat sessions must have participants")
                for p in session_participants[:20]:
                    self.assertIsNotNone(p.first_message_id)
                    self.assertIsNotNone(p.first_at)
                    self.assertIsNotNone(p.last_message_id)
                    self.assertIsNotNone(p.last_at)
                    self.assertGreaterEqual(p.position, 0)

                # Verify zero auto-detected issues for session scenes
                non_rp_issues = (
                    session.query(SceneIssueModel)
                    .join(SceneModel, SceneIssueModel.scene_pk == SceneModel.pk)
                    .filter(
                        SceneModel.backup_id == self.backup_id,
                        SceneModel.kind == SceneKind.SESSION.value
                    )
                    .count()
                )
                self.assertEqual(non_rp_issues, 0, "Chat sessions should not produce auto-detected scene issues")

                # Verify event scenes support auto-detected issues (e.g. inactivity_gap, tupper_end_tag)
                event_issues = (
                    session.query(SceneIssueModel)
                    .join(SceneModel, SceneIssueModel.scene_pk == SceneModel.pk)
                    .filter(
                        SceneModel.backup_id == self.backup_id,
                        SceneModel.kind == SceneKind.EVENT.value
                    )
                    .count()
                )
                self.assertGreaterEqual(event_issues, 0)

                participants_count = session.query(SceneParticipantModel).count()
                self.assertGreater(participants_count, 0, "Scene participants must be stored in SQLite")

        t.log("console", "index_scenes executed successfully and saved scenes and events to SQLite.")

    def test_05_scene_manager_character_filtering(self):
        """Phase 5: Test SceneManager filtering scenes by character IDs directly from SQLite."""
        t.log("console", "Testing SceneManager character scene filtering...")
        ctx = BackupContext.create(
            backup_id=self.backup_id,
            backup_path=self.backup_path,
        )
        ctx.dry_run = False
        ctx.character = "Ophelia"

        with BackupContext.activate(context=ctx):
            manager = SceneManager.get_instance(backup_id=self.backup_id, base_path=self.backup_path)
            char_list = CharacterList.load()
            ophelia_ids = char_list.get_all_character_ids("Ophelia")
            self.assertGreater(len(ophelia_ids), 0)

            filtered = manager.filter_scenes(character_ids=ophelia_ids)
            self.assertIsInstance(filtered, list)
            self.assertGreater(len(filtered), 0, "Should find scenes for Ophelia in SQLite")

        t.log("console", "SceneManager successfully filtered character scenes from SQLite.")

    def test_06_update_with_backup_server(self):
        """Phase 6: Test full update pipeline in 'full' mode using offline MockTransport Discord API."""
        t.log("console", "Testing full update with native DiscordExtractor backup_server()...")

        # Ensure database is migrated
        db_file = get_sqlite_path(self.backup_path)
        if not Path(db_file).exists():
            self.test_01_migration_json_to_sqlite()

        # Capture pre-update updated_at timestamp
        pre_backup = ServerBackup.load(scope="base", backup_id=self.backup_id, backup_path=self.backup_path)
        original_updated_at = pre_backup.updated_at

        mock_discord = ElysiumMockDiscordServer(
            DATA_ROOT / "Backups" / "Elysium-sql-tests-clean",
            include_update=True,
        )

        ctx = BackupContext.create(
            backup_id=self.backup_id,
            backup_path=self.backup_path,
        )
        ctx.dry_run = False
        ctx.debug_files = False

        with use_socket_free_asyncio():
            with BackupContext.activate(context=ctx):
                backup_server(
                    backup_id=self.backup_id,
                    backup_path=self.backup_path,
                    token="test-bot-token",
                    transport=mock_discord.make_transport(),
                )

        # 1. Verify ServerBackup (scope="base") state
        post_backup = ServerBackup.load(scope="base", backup_id=self.backup_id, backup_path=self.backup_path)
        self.assertEqual(post_backup.status, Status.SUCCESS)
        self.assertEqual(post_backup.steps[Step.FIX_MESSAGES], Status.SUCCESS)
        self.assertEqual(post_backup.steps[Step.INDEX_SCENES], Status.SUCCESS)
        self.assertNotEqual(post_backup.updated_at, original_updated_at, "updated_at must be updated after run")

        # 2. Verify SQLite database tables
        with db_session(backup_id=self.backup_id, backup_path=self.backup_path) as session:
            backup = session.query(BackupModel).filter(
                BackupModel.backup_id == str(self.backup_id)
            ).first()
            self.assertIsNotNone(backup)
            self.assertEqual(backup.sync_status, "idle")

            # New thread 'Full Moon' must be saved in channels table
            full_moon_thread = session.query(ChannelModel).filter(
                ChannelModel.backup_id == str(self.backup_id),
                ChannelModel.discord_id == "1285969286808076360"
            ).first()
            self.assertIsNotNone(full_moon_thread, "New thread 'Full Moon' must be saved in ChannelModel")
            self.assertEqual(full_moon_thread.name, "Full Moon")
            self.assertEqual(full_moon_thread.type, "GuildPublicThread")

            # New event channel 'room-9' normalized to 'event-4' under real NSFW Events category
            event4_chan = session.query(ChannelModel).filter(
                ChannelModel.backup_id == str(self.backup_id),
                ChannelModel.discord_id == "1345360008409518121"
            ).first()
            self.assertIsNotNone(event4_chan, "New event channel 'event-4' must be saved in ChannelModel")
            self.assertEqual(event4_chan.name, "event-4")
            nsfw_cat = session.query(ChannelModel).filter(
                ChannelModel.backup_id == str(self.backup_id),
                ChannelModel.discord_id == "1345359342970343486"
            ).one()
            self.assertEqual(event4_chan.parent_pk, nsfw_cat.pk)

            # Existing event channels reparented onto real GuildCategories while preserving event-1..3 names
            cur_ev_cat = session.query(ChannelModel).filter_by(
                backup_id=str(self.backup_id), discord_id="1008065547155558431"
            ).one()
            stor_ev_cat = session.query(ChannelModel).filter_by(
                backup_id=str(self.backup_id), discord_id="987749861963214878"
            ).one()
            ev1 = session.query(ChannelModel).filter_by(
                backup_id=str(self.backup_id), discord_id="1008065639467982868"
            ).one()
            ev2 = session.query(ChannelModel).filter_by(
                backup_id=str(self.backup_id), discord_id="1008065664034025533"
            ).one()
            ev3 = session.query(ChannelModel).filter_by(
                backup_id=str(self.backup_id), discord_id="1008065681998221352"
            ).one()
            self.assertEqual((ev1.name, ev1.parent_pk), ("event-1", cur_ev_cat.pk))
            self.assertEqual((ev2.name, ev2.parent_pk), ("event-2", stor_ev_cat.pk))
            self.assertEqual((ev3.name, ev3.parent_pk), ("event-3", cur_ev_cat.pk))

            # Scenes must be indexed in SQLite: 17 RP scenes (including Full Moon) and 121 chat sessions
            rp_count = session.query(SceneModel).filter(
                SceneModel.backup_id == str(self.backup_id),
                SceneModel.kind == SceneKind.SCENE.value
            ).count()
            self.assertEqual(rp_count, 17, "RP scenes count must be 17 after Full Moon thread is added")

            sessions_count = session.query(SceneModel).filter(
                SceneModel.backup_id == str(self.backup_id),
                SceneModel.kind == SceneKind.SESSION.value
            ).count()
            self.assertEqual(sessions_count, 121, "Chat sessions count must remain 121 after update")

            # Events must be indexed in SQLite (4 base events + new event(s) from Update)
            events_count = session.query(EventModel).filter(
                EventModel.backup_id == str(self.backup_id)
            ).count()
            self.assertGreaterEqual(events_count, 5, "Events count must increase after merging new event channels")

        # 3. Verify Filesystem state: newly added channels/threads get flat <id>.json while legacy files stay in place (F2)
        data_dir = Path(ctx.data_folder)
        full_moon_file = data_dir / "1285969286808076360.json"
        self.assertTrue(full_moon_file.exists(), f"Full Moon thread file must exist at flat path {full_moon_file}")

        event4_file = data_dir / "1345360008409518121.json"
        self.assertTrue(event4_file.exists(), f"Normalized event-4 file must exist at flat path {event4_file}")

        sand_dunes_file = data_dir / "1132744421587296397.json"
        self.assertTrue(sand_dunes_file.exists(), f"Sand Dunes thread file must exist at flat path {sand_dunes_file}")

        self.assertTrue((data_dir / "6# Events" / "1# event-1.json").exists(), "Legacy event-1 JSON must remain in place")
        self.assertTrue((data_dir / "14# The Twisted Viper Bar" / "1# barside.json").exists(), "Legacy barside JSON must remain in place")

        # Update, Data_Old, and Merge folders should be cleaned up
        self.assertFalse(Path(ctx.update_folder).exists(), "Update folder should be cleaned up")
        self.assertFalse(Path(f"{ctx.data_folder}_Old").exists(), "Data_Old folder should be cleaned up")
        self.assertFalse(Path(ctx.merge_folder).exists(), "Merge folder should be cleaned up")

        t.log("console", "Full update with backup_server executed and verified successfully.")

    def test_07_inject_category_events(self):
        """
        Tests injecting a raw event category into an existing backup using inject_category(..., is_event=True).
        Verifies:
          1. Category is normalized into the faux 'Events' category ('event-1..N').
          2. Raw category folder is cleaned up and normalized on disk.
          3. EventModel and SceneModel (kind='event') rows are indexed and saved to SQLite.
        """
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_backup = Path(tmp_dir) / "TestInjectBackup"
            clean_backup = PROJECT_ROOT / "Backups" / "Elysium-sql-tests-clean"
            shutil.copytree(clean_backup, tmp_backup)

            data_dir = tmp_backup / "Data"
            faux_events_dir = data_dir / "6# Events"
            raw_event_storage = data_dir / "28# EVENT STORAGE"
            if faux_events_dir.exists():
                faux_events_dir.rename(raw_event_storage)
                ch1 = raw_event_storage / "1# event-1.json"
                if ch1.exists():
                    ch1.rename(raw_event_storage / "1# hogsmeade.json")
                ch2 = raw_event_storage / "2# event-2.json"
                if ch2.exists():
                    ch2.rename(raw_event_storage / "2# common-room.json")
                ch3 = raw_event_storage / "3# event-3.json"
                if ch3.exists():
                    ch3.rename(raw_event_storage / "3# hagrids-hut.json")

            try:
                migrate_single_backup(
                    backup={
                        "path": tmp_backup.as_posix(),
                        "backup_id": "999999999",
                        "backup_name": "TestInjectBackup",
                        "server_id": "857848490683269161",
                        "server_name": "Diabolik: Elysium",
                    },
                    dry_run=False,
                )

                inject_category(
                    backup_id="999999999",
                    backup_path=tmp_backup.as_posix(),
                    category_name="EVENT STORAGE",
                    is_event=True,
                )

                with db_session(backup_id="999999999", backup_path=tmp_backup.as_posix()) as session:
                    events = session.query(EventModel).filter_by(backup_id="999999999").all()
                    event_scenes = session.query(SceneModel).filter_by(
                        backup_id="999999999", kind=SceneKind.EVENT.value
                    ).all()
                    self.assertGreater(len(events), 0, "EventModel rows must be created")
                    self.assertGreater(len(event_scenes), 0, "SceneModel (kind='event') rows must be created")
                    for ev in events:
                        self.assertGreater(ev.message_count, 0)
                        self.assertIsNotNone(ev.start_at)
                        self.assertIsNotNone(ev.end_at)

                self.assertFalse(raw_event_storage.exists(), "Raw category folder must be cleaned up")
                events_dirs = [d for d in data_dir.iterdir() if d.is_dir() and "events" in d.name.lower()]
                self.assertEqual(len(events_dirs), 1, "Exactly one normalized Events folder must exist")
                norm_files = [f.name for f in events_dirs[0].glob("*.json")]
                self.assertTrue(any("event-1.json" in f for f in norm_files), "event-1.json must exist in normalized folder")

                backup = ServerBackup.load(scope="base", backup_id="999999999", backup_path=tmp_backup.as_posix())
                self.assertEqual(backup.steps[Step.INDEX_SCENES], Status.SUCCESS)

            finally:
                close_all_engines()


@skip_in_production_or_missing_fixture()
class TestNativeDiscordExtractorAndSyncModes(unittest.TestCase):
    """
    Phase 2 test suite covering backupless zero-JSON mode, resumable paused sync,
    24h edit lookback + IS_DELETED skeleton preservation, fail-fast bot verification,
    403 members fallback + 429 retry_after handling, and DCE §7 formatting/serialization parity.
    """

    def tearDown(self):
        SceneManager.clear_cache()
        close_all_engines()

    def _create_isolated_backup(
        self,
        tmp_dir: str,
        *,
        storage_mode: str = "backupless",
        backup_id: str = "777000111",
    ) -> tuple[str, str]:
        backup_dir = Path(tmp_dir) / f"backup_{backup_id}"
        backup_dir.mkdir(parents=True, exist_ok=True)
        clean_cfg_path = DATA_ROOT / "Backups" / "Elysium-sql-tests-clean" / "backup_config.json"
        cfg = json.loads(clean_cfg_path.read_text(encoding="utf-8"))
        cfg["admin"]["backupName"] = backup_dir.name
        cfg["admin"]["path"] = backup_dir.as_posix()
        cfg["admin"]["storageMode"] = storage_mode
        (backup_dir / "backup_config.json").write_text(json.dumps(cfg, indent=4), encoding="utf-8")
        return backup_id, backup_dir.as_posix()

    def test_backupless_initial_sync_zero_json_files(self):
        mock_discord = ElysiumMockDiscordServer(
            DATA_ROOT / "Backups" / "Elysium-sql-tests-clean",
            include_update=False,
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid, bpath = self._create_isolated_backup(tmp_dir, storage_mode="backupless", backup_id="777000101")
                ctx = BackupContext.create(backup_id=bid, backup_path=bpath)
                ctx.debug_files = False
                with use_socket_free_asyncio():
                    with BackupContext.activate(context=ctx):
                        res = backup_server(
                            backup_id=bid,
                            backup_path=bpath,
                            token="test-bot-token",
                            transport=mock_discord.make_transport(),
                        )

                self.assertEqual(res["status"], "idle")
                data_dir = Path(bpath) / "Data"
                json_files = list(data_dir.rglob("*.json")) if data_dir.exists() else []
                self.assertEqual(json_files, [], "backupless mode must write ZERO .json files inside Data/")
                self.assertTrue(Path(get_skeleton_sqlite_path(bpath)).exists(), "skeletons.sqlite must exist")

                with db_session(backup_id=bid, backup_path=bpath) as session:
                    b_row = session.query(BackupModel).filter_by(backup_id=bid).first()
                    self.assertIsNotNone(b_row)
                    self.assertEqual(b_row.storage_mode, "backupless")
                    self.assertEqual(b_row.sync_status, "idle")
                    self.assertEqual(
                        session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.SCENE.value).count(),
                        13,
                    )
                    self.assertEqual(
                        session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.SESSION.value).count(),
                        121,
                    )
                    self.assertGreaterEqual(session.query(EventModel).filter_by(backup_id=bid).count(), 4)
                    self.assertGreater(session.query(SeenDiscordUserModel).filter_by(backup_id=bid).count(), 0)

                with skeleton_db_session(backup_id=bid, backup_path=bpath) as skel_session:
                    self.assertGreater(skel_session.query(MessageSkeletonModel).count(), 11000)
            finally:
                close_all_engines()

    def test_resumable_interrupted_sync_and_resume(self):
        mock_discord = ElysiumMockDiscordServer(
            DATA_ROOT / "Backups" / "Elysium-sql-tests-clean",
            include_update=False,
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid, bpath = self._create_isolated_backup(tmp_dir, storage_mode="backupless", backup_id="777000102")
                stop_ev = threading.Event()
                committed_first_run: list[str] = []

                def _on_commit(item, done, total):
                    committed_first_run.append(item.discord_id)
                    if done >= 2:
                        stop_ev.set()

                ctx = BackupContext.create(backup_id=bid, backup_path=bpath)
                ctx.debug_files = False
                with use_socket_free_asyncio():
                    with BackupContext.activate(context=ctx):
                        res1 = backup_server(
                            backup_id=bid,
                            backup_path=bpath,
                            token="test-bot-token",
                            transport=mock_discord.make_transport(),
                            stop_event=stop_ev,
                            on_channel_committed=_on_commit,
                        )

                self.assertEqual(res1["status"], "paused")
                self.assertGreaterEqual(len(committed_first_run), 2)

                with db_session(backup_id=bid, backup_path=bpath) as session:
                    b_row = session.query(BackupModel).filter_by(backup_id=bid).first()
                    self.assertEqual(b_row.sync_status, "paused")
                    synced_ids_before = {
                        ch.discord_id
                        for ch in session.query(ChannelModel).filter_by(backup_id=bid, sync_status="synced").all()
                        if ch.type != "GuildCategory"
                    }
                    self.assertTrue(set(committed_first_run).issubset(synced_ids_before))

                mock_discord.fetched_channel_history_ids.clear()
                with use_socket_free_asyncio():
                    with BackupContext.activate(context=ctx):
                        res2 = backup_server(
                            backup_id=bid,
                            backup_path=bpath,
                            token="test-bot-token",
                            transport=mock_discord.make_transport(),
                            resume=True,
                        )

                self.assertEqual(res2["status"], "idle")
                self.assertEqual(res2["channels_done"], res2["channels_total"])
                for already_synced in synced_ids_before:
                    self.assertNotIn(
                        already_synced,
                        mock_discord.fetched_channel_history_ids,
                        f"Resumed sync must skip already-synced channel {already_synced}",
                    )
            finally:
                close_all_engines()

    def test_24h_lookback_edit_to_end_and_deleted_message_preservation(self):
        now = datetime.now(timezone.utc)
        def _sf_at(dt: datetime, inc: int) -> str:
            ms = int(dt.timestamp() * 1000)
            return str(((ms - DISCORD_EPOCH_MS) << 22) + inc)

        cat_id = "910000000000000001"
        ch_id = "910000000000000002"
        m1_dt = now - timedelta(hours=3)
        m2_dt = now - timedelta(hours=2)
        m3_dt = now - timedelta(hours=1)
        m1_id = _sf_at(m1_dt, 1)
        m2_id = _sf_at(m2_dt, 2)
        m3_id = _sf_at(m3_dt, 3)

        channel_messages = [
            {
                "id": m1_id,
                "channel_id": ch_id,
                "type": 0,
                "timestamp": m1_dt.isoformat(),
                "edited_timestamp": None,
                "pinned": False,
                "content": "Elise stepped quietly into the lantern-lit tavern and ordered spiced wine while scanning the corner booths for familiar faces.",
                "author": {"id": "880000000000000001", "username": "Elise Rosenberg", "bot": True},
                "attachments": [], "embeds": [], "sticker_items": [], "reactions": [], "mentions": [],
            },
            {
                "id": m2_id,
                "channel_id": ch_id,
                "type": 0,
                "timestamp": m2_dt.isoformat(),
                "edited_timestamp": None,
                "pinned": False,
                "content": "Kaizer leaned back against the booth cushions, swirling his glass with an amused smirk at the newcomer.",
                "author": {"id": "880000000000000002", "username": "Kaizer", "bot": True},
                "attachments": [], "embeds": [], "sticker_items": [], "reactions": [], "mentions": [],
            },
            {
                "id": m3_id,
                "channel_id": ch_id,
                "type": 0,
                "timestamp": m3_dt.isoformat(),
                "edited_timestamp": None,
                "pinned": False,
                "content": "Rain tapped steadily against the stained-glass windows outside as the tavern piano shifted into a slower melody.",
                "author": {"id": "880000000000000001", "username": "Elise Rosenberg", "bot": True},
                "attachments": [], "embeds": [], "sticker_items": [], "reactions": [], "mentions": [],
            },
        ]

        guild_id = "910000000000000000"

        def _handler(request: httpx.Request) -> httpx.Response:
            p = request.url.path
            if p == "/api/v10/users/@me":
                return httpx.Response(200, json={"id": "999", "username": "Bot", "bot": True})
            if p == f"/api/v10/guilds/{guild_id}":
                return httpx.Response(200, json={"id": guild_id, "name": "LookbackGuild", "roles": []})
            if p == f"/api/v10/guilds/{guild_id}/channels":
                last_mid = channel_messages[-1]["id"] if channel_messages else None
                return httpx.Response(200, json=[
                    {"id": cat_id, "type": 4, "name": "The Twisted Viper Bar", "position": 0},
                    {"id": ch_id, "type": 0, "parent_id": cat_id, "name": "barside", "position": 0, "last_message_id": last_mid},
                ])
            if p == f"/api/v10/guilds/{guild_id}/threads/active":
                return httpx.Response(200, json={"threads": [], "has_more": False})
            if p.endswith("/threads/archived/public") or p.endswith("/threads/archived/private"):
                return httpx.Response(200, json={"threads": [], "has_more": False})
            if p == f"/api/v10/guilds/{guild_id}/members":
                return httpx.Response(200, json=[])
            if p == f"/api/v10/channels/{ch_id}/messages":
                after_raw = request.url.params.get("after")
                limit = int(request.url.params.get("limit") or "100")
                if after_raw is not None:
                    msgs = [m for m in channel_messages if int(m["id"]) > int(after_raw)]
                    return httpx.Response(200, json=list(reversed(msgs[:limit])))
                return httpx.Response(200, json=list(reversed(channel_messages[-limit:])))
            return httpx.Response(404, json={"message": "Not Found"})

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bdir = Path(tmp_dir) / "lookback_full"
                bdir.mkdir(parents=True, exist_ok=True)
                cfg = {
                    "admin": {
                        "serverName": "LookbackGuild",
                        "serverId": guild_id,
                        "storageMode": "full",
                        "categoriesToKeep": ["The Twisted Viper Bar"],
                        "keepMode": True,
                        "categoriesToIgnore": [],
                        "chatroomCategories": [],
                        "eventCategories": [],
                        "dmCategories": [],
                        "backupName": "lookback_full",
                        "path": bdir.as_posix(),
                    },
                    "user": {},
                }
                (bdir / "backup_config.json").write_text(json.dumps(cfg, indent=4), encoding="utf-8")

                ctx = BackupContext.create(backup_id="777000103", backup_path=bdir.as_posix())
                ctx.debug_files = False
                with use_socket_free_asyncio():
                    with BackupContext.activate(context=ctx):
                        backup_server(
                            backup_id="777000103",
                            backup_path=bdir.as_posix(),
                            token="test-bot-token",
                            transport=httpx.MockTransport(_handler),
                        )

                with db_session(backup_id="777000103", backup_path=bdir.as_posix()) as session:
                    scenes = session.query(SceneModel).filter_by(backup_id="777000103", kind=SceneKind.SCENE.value).all()
                    self.assertEqual(len(scenes), 1)
                    self.assertEqual(scenes[0].status, "open")

                # Mutate channel within 24h lookback window: edit m3 to end with [END] and delete m2
                channel_messages[2]["content"] = (
                    "Rain tapped steadily against the stained-glass windows outside.\n\n[END]"
                )
                channel_messages[2]["edited_timestamp"] = (now - timedelta(minutes=30)).isoformat()
                channel_messages.pop(1)

                with use_socket_free_asyncio():
                    with BackupContext.activate(context=ctx):
                        backup_server(
                            backup_id="777000103",
                            backup_path=bdir.as_posix(),
                            token="test-bot-token",
                            transport=httpx.MockTransport(_handler),
                        )

                with db_session(backup_id="777000103", backup_path=bdir.as_posix()) as session:
                    scenes = session.query(SceneModel).filter_by(backup_id="777000103", kind=SceneKind.SCENE.value).all()
                    self.assertEqual(len(scenes), 1)
                    self.assertEqual(scenes[0].status, "closed", "Edited [END] in 24h lookback must close open scene")
                    self.assertEqual(str(scenes[0].end_message_id), m3_id)

                with skeleton_db_session(backup_id="777000103", backup_path=bdir.as_posix()) as skel_session:
                    m2_row = skel_session.query(MessageSkeletonModel).filter_by(message_id=int(m2_id)).first()
                    self.assertIsNotNone(m2_row, "Deleted message skeleton row must be preserved")
                    self.assertNotEqual(int(m2_row.flags) & int(SkeletonFlags.IS_DELETED), 0)

                json_file = bdir / "Data" / f"{ch_id}.json"
                self.assertTrue(json_file.exists())
                exported = json.loads(json_file.read_text(encoding="utf-8"))
                by_id = {m["id"]: m for m in exported["messages"]}
                self.assertTrue(by_id[m2_id].get("is_deleted"))
                self.assertIn("[END]", by_id[m3_id]["content"])
            finally:
                close_all_engines()

    def test_fail_fast_invalid_bot_token(self):
        for bad_mode in ("user", "unauthorized"):
            mock_discord = ElysiumMockDiscordServer(
                DATA_ROOT / "Backups" / "Elysium-sql-tests-clean",
                include_update=False,
                bot_token_mode=bad_mode,
            )
            with tempfile.TemporaryDirectory() as tmp_dir:
                try:
                    bid, bpath = self._create_isolated_backup(tmp_dir, storage_mode="backupless", backup_id="777000104")
                    ctx = BackupContext.create(backup_id=bid, backup_path=bpath)
                    with use_socket_free_asyncio():
                        with BackupContext.activate(context=ctx):
                            with self.assertRaises(exc.InvalidBotTokenError):
                                backup_server(
                                    backup_id=bid,
                                    backup_path=bpath,
                                    token="UserToken.invalid",
                                    transport=mock_discord.make_transport(),
                                )
                    # Verify /channels was NEVER requested and sync_status was never flipped to syncing
                    self.assertFalse(any("/channels" in r for r in mock_discord.requests_seen))
                    with db_session(backup_id=bid, backup_path=bpath) as session:
                        b_row = session.query(BackupModel).filter_by(backup_id=bid).first()
                        self.assertEqual(b_row.sync_status, "idle")
                finally:
                    close_all_engines()

    def test_guild_members_403_fallback_and_429_rate_limit_retry(self):
        mock_discord = ElysiumMockDiscordServer(
            DATA_ROOT / "Backups" / "Elysium-sql-tests-clean",
            include_update=False,
            members_403=True,
            rate_limit_once_429=True,
        )
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid, bpath = self._create_isolated_backup(tmp_dir, storage_mode="backupless", backup_id="777000105")
                ctx = BackupContext.create(backup_id=bid, backup_path=bpath)
                ctx.debug_files = False
                with use_socket_free_asyncio():
                    with BackupContext.activate(context=ctx):
                        res = backup_server(
                            backup_id=bid,
                            backup_path=bpath,
                            token="test-bot-token",
                            transport=mock_discord.make_transport(),
                        )

                self.assertEqual(res["status"], "idle")
                self.assertTrue(mock_discord._429_fired, "429 response must have been hit and retried")
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    seen_users = session.query(SeenDiscordUserModel).filter_by(backup_id=bid).all()
                    self.assertGreater(len(seen_users), 0, "Channel-harvested seen_discord_users must populate on 403")
                    self.assertTrue(all(not u.is_current_member for u in seen_users))
            finally:
                close_all_engines()

    def test_single_pass_formatter_and_dce_json_serializer_parity(self):
        channels_by_id = {"5550001": {"id": "5550001", "name": "general-rp"}}
        roles_by_id = {"6660001": {"id": "6660001", "name": "Storyteller", "color": 0x1ABC9C, "position": 2}}
        members_by_id = {
            "7770001": {
                "user": {"id": "7770001", "username": "Alice Example", "global_name": "Alice Display", "bot": False},
                "nick": "Alice Nick",
                "roles": ["6660001"],
            }
        }

        # 1. Single-pass formatter: space-free @username, <#id>, <@&id>, <t:ts:F> UTC, custom emoji
        raw_text = "Hi <@!7770001> in <#5550001> for <@&6660001> at <t:1700000000:F> <:wave:8880001>"
        formatted = format_content(
            raw_text,
            channels_by_id=channels_by_id,
            roles_by_id=roles_by_id,
            members_by_id=members_by_id,
        )
        self.assertIn("@AliceExample", formatted)
        self.assertNotIn("@Alice Nick", formatted)
        self.assertIn("#general-rp", formatted)
        self.assertIn("@Storyteller", formatted)
        self.assertIn("14 November 2023 22:13", formatted)
        self.assertIn(":wave:", formatted)

        # 2. inlineEmojis codeblock stripping & escape safety
        emoji_src = "Visible <:grin:12345> ☀️ `ignored <:inCode:99999> 🔥` ```\n<:fenced:77777> ❄️\n``` \\:escaped:"
        emojis = extract_inline_emojis(emoji_src)
        emoji_names = [e["name"] for e in emojis]
        self.assertIn("grin", emoji_names)
        self.assertIn("☀️", emoji_names)
        self.assertNotIn("inCode", emoji_names)
        self.assertNotIn("fenced", emoji_names)
        self.assertNotIn("🔥", emoji_names)
        self.assertNotIn("❄️", emoji_names)

        # 3. DCE §7 serializer: Twitter embed merge, conditional color omission, system notifications
        raw_msg = {
            "id": "9001",
            "type": 0,
            "timestamp": "2024-01-10T12:00:00Z",
            "edited_timestamp": None,
            "pinned": False,
            "content": "Check photos",
            "author": {"id": "7770001", "username": "Alice Example", "bot": False},
            "mentions": [],
            "embeds": [
                {
                    "url": "https://twitter.com/example/status/1",
                    "description": "Tweet caption",
                    "color": None,
                    "image": {"url": "https://pbs.twimg.com/media/1.jpg", "width": 100, "height": 100},
                },
                {
                    "url": "https://twitter.com/example/status/1",
                    "color": None,
                    "image": {"url": "https://pbs.twimg.com/media/2.jpg", "width": 100, "height": 100},
                },
            ],
        }
        ser = serialize_message(
            raw_msg,
            guild_id="857848490683269161",
            channels_by_id=channels_by_id,
            roles_by_id=roles_by_id,
            members_by_id=members_by_id,
        )
        self.assertEqual(ser["author"]["color"], "#1ABC9C")
        self.assertEqual(len(ser["embeds"]), 1, "Twitter consecutive embeds must merge")
        self.assertEqual(len(ser["embeds"][0]["images"]), 2)
        self.assertNotIn("color", ser["embeds"][0], "Embed color must be omitted when null")

        sys_pin = serialize_message(
            {"id": "9002", "type": 6, "timestamp": "2024-01-10T12:01:00Z", "content": "", "author": {"id": "7770001", "username": "Alice Example"}}
        )
        self.assertEqual(sys_pin["type"], "ChannelPinnedMessage")
        self.assertEqual(sys_pin["content"], "Pinned a message.")
        self.assertIsNone(sys_pin["author"]["color"], "User color must remain null when absent")

    def test_prefixed_category_names_match_discord_categories(self):
        """
        Regression test: category selectors storing DCE position prefixes like '14# The Twisted Viper Bar'
        must match raw Discord category names ('The Twisted Viper Bar') during topology filtering and indexing.
        """
        mock_discord = ElysiumMockDiscordServer(DATA_ROOT / "Backups" / "Elysium-sql-tests-clean", include_update=False)
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid, bpath = self._create_isolated_backup(tmp_dir, storage_mode="backupless", backup_id="777000106")
                cfg_path = Path(bpath) / "backup_config.json"
                cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                cfg["admin"]["categoriesToKeep"] = [
                    "14# The Twisted Viper Bar",
                    "7# Group Chats",
                    "6# CURRENT EVENT",
                    "28# EVENT STORAGE",
                ]
                cfg["admin"]["chatroomCategories"] = ["7# Group Chats"]
                cfg["admin"]["eventCategories"] = ["6# CURRENT EVENT", "28# EVENT STORAGE"]
                cfg["admin"]["keepMode"] = True
                cfg_path.write_text(json.dumps(cfg, indent=4), encoding="utf-8")

                ctx = BackupContext.create(backup_id=bid, backup_path=bpath)
                self.assertEqual(ctx.chatroom_categories, ["Group Chats"])
                self.assertIn("The Twisted Viper Bar", ctx.categories_to_keep)

                with use_socket_free_asyncio():
                    with BackupContext.activate(context=ctx):
                        res = backup_server(
                            backup_id=bid,
                            backup_path=bpath,
                            token="test-bot-token",
                            transport=mock_discord.make_transport(),
                        )

                self.assertEqual(res["status"], "idle")
                self.assertGreater(res["channels_total"], 0)
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    rp_cnt = session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.SCENE.value).count()
                    sess_cnt = session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.SESSION.value).count()
                    ev_cnt = session.query(EventModel).filter_by(backup_id=bid).count()
                    self.assertEqual(rp_cnt, 13)
                    self.assertEqual(sess_cnt, 121)
                    self.assertGreater(ev_cnt, 0)
            finally:
                close_all_engines()

    def test_rate_limit_and_retry_summary_telemetry(self):
        """
        Verifies DiscordExtractor tracks proactive bucket waits, 429s, and transient retries,
        emits thresholded [Throttle notice] logs on heavy pauses without per-request spam,
        and backup_server writes 'API wait summary:' to log.txt.
        """
        import asyncio
        from unittest.mock import patch
        from discord_extractor import DiscordExtractor

        call_seq = []

        async def _no_sleep(_seconds: float) -> None:
            return None

        def _throttled_handler(request: httpx.Request) -> httpx.Response:
            path = request.url.path
            call_seq.append(path)
            if path == "/api/v10/users/@me":
                if call_seq.count(path) == 1:
                    return httpx.Response(
                        429,
                        json={"retry_after": 5.5, "global": True},
                        headers={"X-RateLimit-Global": "true", "Retry-After": "5.5"},
                    )
                return httpx.Response(
                    200,
                    json={"id": "999", "username": "bot", "bot": True},
                    headers={
                        "X-RateLimit-Bucket": "b-me",
                        "X-RateLimit-Remaining": "0",
                        "X-RateLimit-Reset-After": "0.25",
                    },
                )
            if path == "/api/v10/guilds/857848490683269161":
                if call_seq.count(path) == 1:
                    return httpx.Response(502, json={"message": "Bad Gateway"})
                return httpx.Response(200, json={"id": "857848490683269161", "name": "Elysium", "roles": []})
            return httpx.Response(404, json={"message": "Not Found"})

        logged_notices = []

        async def _exercise_extractor():
            async with DiscordExtractor(
                token="test-bot-token",
                transport=httpx.MockTransport(_throttled_handler),
                sleep_fn=_no_sleep,
                throttle_notice_single_s=5.0,
                throttle_notice_delta_s=15.0,
                throttle_notice_cooldown_s=15.0,
            ) as ext:
                await ext.verify_bot_token()
                # Reset _bot_verified so a second verify hits the bucket wait (Remaining: 0)
                ext._bot_verified = False
                await ext.verify_bot_token()
                await ext._request_json("GET", "guilds/857848490683269161")
                return ext.get_telemetry(), ext.format_wait_summary()

        with use_socket_free_asyncio():
            with patch("discord_extractor.t.log", side_effect=lambda lvl, msg: logged_notices.append((lvl, msg))):
                stats, summary_line = asyncio.run(_exercise_extractor())

        self.assertEqual(stats["http_429_count"], 1)
        self.assertEqual(stats["global_429_count"], 1)
        self.assertAlmostEqual(stats["http_429_wait_seconds"], 5.5, places=2)
        self.assertGreaterEqual(stats["bucket_waits"], 1)
        self.assertEqual(stats["retry_count"], 1)
        self.assertEqual(stats["requests_total"], 5)
        self.assertIn("API wait summary:", summary_line)
        self.assertIn("1x 429 [1 global]", summary_line)
        self.assertIn("1 retry/ies", summary_line)
        # Only the 5.5s wait triggers [Throttle notice]; routine 0.25s bucket wait & 0.5s retry stay silent
        self.assertEqual(len(logged_notices), 1)
        self.assertEqual(logged_notices[0][0], "warning")
        self.assertIn("[Throttle notice]", logged_notices[0][1])

        # Also verify end-to-end backup_server logs 'Sync complete:' + 'API wait summary:' into log.txt
        mock_discord = ElysiumMockDiscordServer(DATA_ROOT / "Backups" / "Elysium-sql-tests-clean", include_update=False)
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid, bpath = self._create_isolated_backup(tmp_dir, storage_mode="backupless", backup_id="777000107")
                ctx = BackupContext.create(backup_id=bid, backup_path=bpath)
                with use_socket_free_asyncio():
                    with BackupContext.activate(context=ctx):
                        backup_server(
                            backup_id=bid,
                            backup_path=bpath,
                            token="test-bot-token",
                            transport=mock_discord.make_transport(),
                        )
                t.flush_logs()
                log_text = (Path(bpath) / "log.txt").read_text(encoding="utf-8")
                self.assertIn("Sync complete:", log_text)
                self.assertIn("msg(s) in", log_text)
                self.assertIn("API wait summary:", log_text)
            finally:
                close_all_engines()

    def test_full_history_refresh_preserves_deleted_msgs_and_updates_modified(self):
        """
        Verifies Full History Refresh (`rescan_discord=True` on a `full`-mode backup, D3 Archive-Safe Refresh):
        1. Leaves pre-existing Data/*.json untouched if token verification fails before syncing.
        2. Merges archive-safely (`overwrite=False`, `mark_missing_deleted=True`) once rescan succeeds,
           preserving archived deleted messages with `is_deleted=True`, refreshing live messages,
           and never pruning orphan JSON files from `Data/`.
        """
        import utils.exceptions as exc

        mock_discord = ElysiumMockDiscordServer(DATA_ROOT / "Backups" / "Elysium-sql-tests-clean", include_update=False)

        def _bad_token_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(401, json={"message": "401: Unauthorized"})

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid, bpath = self._create_isolated_backup(tmp_dir, storage_mode="full", backup_id="777000108")
                stale_json = Path(bpath) / "Data" / "1013915163423932496.json"
                stale_json.parent.mkdir(parents=True, exist_ok=True)
                stale_json.write_text(
                    json.dumps({
                        "messages": [
                            {"id": "1", "content": "ARCHIVED_DELETED_MSG_PRESERVED", "author": {"id": "1", "name": "Old"}},
                        ]
                    }),
                    encoding="utf-8",
                )
                orphan_json = Path(bpath) / "Data" / "99# DeletedCategory" / "1# orphan.json"
                orphan_json.parent.mkdir(parents=True, exist_ok=True)
                orphan_json.write_text(json.dumps({"messages": []}), encoding="utf-8")

                # 1. Failed token check must leave existing Data/*.json files intact
                ctx = BackupContext.create(backup_id=bid, backup_path=bpath)
                with use_socket_free_asyncio():
                    with BackupContext.activate(context=ctx):
                        with self.assertRaises(exc.InvalidBotTokenError):
                            backup_server(
                                backup_id=bid,
                                backup_path=bpath,
                                token="bad-token",
                                transport=httpx.MockTransport(_bad_token_handler),
                                rescan_discord=True,
                            )
                self.assertTrue(stale_json.exists())
                self.assertTrue(orphan_json.exists())

                # 2. Successful Full History Refresh preserves archived deleted messages & orphan JSONs
                with use_socket_free_asyncio():
                    with BackupContext.activate(context=ctx):
                        res = backup_server(
                            backup_id=bid,
                            backup_path=bpath,
                            token="test-bot-token",
                            transport=mock_discord.make_transport(),
                            rescan_discord=True,
                        )

                self.assertEqual(res["status"], "idle")
                self.assertTrue((Path(bpath) / "Data").is_dir())
                self.assertTrue(orphan_json.exists(), "Archive-safe refresh must never prune orphan JSON files")
                self.assertTrue(stale_json.exists())
                fresh_payload = json.loads(stale_json.read_text(encoding="utf-8"))
                fresh_by_id = {str(m["id"]): m for m in fresh_payload.get("messages", [])}
                self.assertIn("1", fresh_by_id, "Archived message absent from Discord must survive Full History Refresh")
                self.assertTrue(fresh_by_id["1"].get("is_deleted"))
                self.assertGreater(len(fresh_by_id), 1, "Live Discord messages must be merged alongside archive")
            finally:
                close_all_engines()

    def test_gcsfuse_copymode_copystat_safe_bootstrap_and_reset(self):
        """Ensure _ensure_backup_bootstrap and reset_test_backup_dir never invoke chmod/copymode/copystat."""
        import shutil
        from unittest.mock import patch
        from backup_server import _ensure_backup_bootstrap
        from db.test_backup_service import reset_test_backup_dir
        from res import constants as c

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_root = Path(tmp_dir)
            global_cfg = tmp_root / "global_config.json"
            global_cfg.write_text(json.dumps({"admin": {"storageMode": "full"}}), encoding="utf-8")
            backup_dir = tmp_root / "Backups" / "Elysium-full"

            clean_dir = tmp_root / "Backups" / "Elysium-sql-tests-clean"
            clean_dir.mkdir(parents=True, exist_ok=True)
            (clean_dir / "backup_config.json").write_text("{}", encoding="utf-8")

            def _raise_eperm(*args, **kwargs):
                raise PermissionError(1, "Operation not permitted")

            with (
                patch.object(shutil, "copymode", side_effect=_raise_eperm),
                patch.object(shutil, "copystat", side_effect=_raise_eperm),
                patch.object(c, "GLOBAL_CONFIG", global_cfg.as_posix()),
            ):
                b_id, b_path = _ensure_backup_bootstrap(backup_id="777000999", backup_path=backup_dir.as_posix())
                self.assertEqual(b_id, "777000999")
                self.assertEqual(b_path, backup_dir.as_posix())
                self.assertTrue((backup_dir / "backup_config.json").is_file())
                self.assertEqual(
                    json.loads((backup_dir / "backup_config.json").read_text(encoding="utf-8")),
                    {"admin": {"storageMode": "full"}},
                )

                self.assertTrue(reset_test_backup_dir(tmp_root))
                self.assertTrue((tmp_root / "Backups" / "Elysium-sql-tests" / "backup_config.json").is_file())

    def test_scene_persistence_across_channel_reorder_and_deletion(self):
        """Ensure channel reorders and deleted channels never raise IntegrityError when saving scenes."""
        from db.models import ChannelModel, SceneKind, SceneModel, SceneStatus
        from db.scene_service import save_channel_indexed_scenes
        from db.status_service import init_backup_export

        with tempfile.TemporaryDirectory() as tmp_dir:
            bid = "777000998"
            bpath = (Path(tmp_dir) / "reconcile-test").as_posix()
            try:
                init_backup_export(backup_id=bid, backup_path=bpath, backup_name="ReconcileTest")
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    cat = ChannelModel(
                        backup_id=bid,
                        discord_id="1001",
                        type="GuildCategory",
                        parent_pk=None,
                        name="DORM LUNE",
                        position=11,
                        path="11# DORM LUNE",
                        is_deleted=False,
                    )
                    session.add(cat)
                    session.flush()

                    # Deleted channel at same historical position as newly moved active channel
                    ch_deleted = ChannelModel(
                        backup_id=bid,
                        discord_id="2001",
                        type="GuildTextChat",
                        parent_pk=cat.pk,
                        name="old-room",
                        position=2,
                        path="11# DORM LUNE/2# old-room.json",
                        is_deleted=True,
                    )
                    # Active channel now at 11-2
                    ch_active = ChannelModel(
                        backup_id=bid,
                        discord_id="2002",
                        type="GuildTextChat",
                        parent_pk=cat.pk,
                        name="lune-kitchen",
                        position=2,
                        path="11# DORM LUNE/2# lune-kitchen.json",
                        is_deleted=False,
                    )
                    # Active channel moved from 11-3 -> 11-4
                    ch_moved = ChannelModel(
                        backup_id=bid,
                        discord_id="2003",
                        type="GuildTextChat",
                        parent_pk=cat.pk,
                        name="baras-room",
                        position=4,
                        path="11# DORM LUNE/4# baras-room.json",
                        is_deleted=False,
                    )
                    session.add_all([ch_deleted, ch_active, ch_moved])
                    session.flush()

                    now_dt = datetime.now(timezone.utc)
                    session.add_all([
                        SceneModel(
                            backup_id=bid, channel_pk=ch_deleted.pk, category_pk=cat.pk,
                            kind=SceneKind.SCENE.value, status=SceneStatus.CLOSED.value,
                            start_message_id="100", end_message_id="105", start_index=0, end_index=1,
                            message_count=2, start_at=now_dt, end_at=now_dt,
                            start_author_id="1", end_author_id="1",
                        ),
                        SceneModel(
                            backup_id=bid, channel_pk=ch_active.pk, category_pk=cat.pk,
                            kind=SceneKind.SCENE.value, status=SceneStatus.CLOSED.value,
                            start_message_id="200", end_message_id="205", start_index=0, end_index=1,
                            message_count=2, start_at=now_dt, end_at=now_dt,
                            start_author_id="1", end_author_id="1",
                        ),
                        SceneModel(
                            backup_id=bid, channel_pk=ch_active.pk, category_pk=cat.pk,
                            kind=SceneKind.SCENE.value, status=SceneStatus.CLOSED.value,
                            start_message_id="210", end_message_id="215", start_index=2, end_index=3,
                            message_count=2, start_at=now_dt, end_at=now_dt,
                            start_author_id="1", end_author_id="1",
                        ),
                        SceneModel(
                            backup_id=bid, channel_pk=ch_moved.pk, category_pk=cat.pk,
                            kind=SceneKind.SCENE.value, status=SceneStatus.CLOSED.value,
                            start_message_id="300", end_message_id="305", start_index=0, end_index=1,
                            message_count=2, start_at=now_dt, end_at=now_dt,
                            start_author_id="1", end_author_id="1",
                        ),
                    ])
                    session.flush()
                    ch_del_pk = ch_deleted.pk
                    ch_act_pk = ch_active.pk
                    ch_mov_pk = ch_moved.pk

                # Calling save_channel_indexed_scenes directly preserves existing scenes cleanly by PK
                new_scene = {
                    "status": "closed",
                    "start": {"id": "220", "index": 4, "timestamp": "2026-01-01T00:00:00Z", "authorID": "1", "content": "start"},
                    "end": {"id": "225", "index": 5, "timestamp": "2026-01-01T00:01:00Z", "authorID": "1", "content": "end"},
                    "message_count": 2,
                    "character_ids": [],
                    "issues": [],
                }
                save_channel_indexed_scenes(bid, bpath, ch_act_pk, [new_scene], min_affected_message_id=220)

                with db_session(backup_id=bid, backup_path=bpath) as session:
                    act_starts = [
                        s.start_message_id for s in session.query(SceneModel).filter_by(backup_id=bid, channel_pk=ch_act_pk).order_by(SceneModel.start_message_id).all()
                    ]
                    del_starts = [
                        s.start_message_id for s in session.query(SceneModel).filter_by(backup_id=bid, channel_pk=ch_del_pk).all()
                    ]
                    mov_starts = [
                        s.start_message_id for s in session.query(SceneModel).filter_by(backup_id=bid, channel_pk=ch_mov_pk).all()
                    ]
                    self.assertEqual(act_starts, ["200", "210", "220"])
                    self.assertEqual(del_starts, ["100"])
                    self.assertEqual(mov_starts, ["300"])
            finally:
                close_all_engines()

    def test_snowflake_id_category_configs_and_legacy_name_promotion(self):
        """
        Verifies Snowflake ID category matching in topology filtering, backup_server(), and index_scenes(),
        strict keepMode filtering (chatroom/event tags do not bypass keepMode), and automatic promotion
        of legacy category names in backup_category_configs to live Discord Snowflake IDs.
        """
        from db.config_service import load_backup_config_dict, save_backup_config_dict
        from db.models import BackupCategoryConfigModel, CategoryConfigKind
        from utils.path_safety import SNOWFLAKE_RE, category_matches

        # 1. Unit assertions for category_matches
        self.assertFalse(category_matches("1019770957172326470", "The Twisted Viper Bar", set()))
        self.assertTrue(category_matches("1019770957172326470", "Renamed Bar", {"1019770957172326470"}))
        self.assertTrue(category_matches(" 1019770957172326470 ", "Renamed Bar", {"1019770957172326470"}))
        self.assertTrue(category_matches("999", "14# The Twisted Viper Bar", {"The Twisted Viper Bar"}))
        self.assertFalse(category_matches("999", "Other", {"1019770957172326470", "The Twisted Viper Bar"}))

        mock_discord = ElysiumMockDiscordServer(DATA_ROOT / "Backups" / "Elysium-sql-tests-clean", include_update=False)
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                # 2. Pure SQLite config using Snowflake IDs (no backup_config.json on disk)
                bid = "777000109"
                bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
                Path(bpath).mkdir(parents=True, exist_ok=True)
                sql_cfg = {
                    "admin": {
                        "serverName": "(+18) Diabolik: Elysium",
                        "serverId": ElysiumMockDiscordServer.GUILD_ID,
                        "storageMode": "backupless",
                        "keepMode": True,
                        "categoriesToKeep": [
                            "1019770957172326470",  # The Twisted Viper Bar
                            "1106268351220678767",  # Group Chats
                            "1008065547155558431",  # CURRENT EVENT
                            "987749861963214878",   # EVENT STORAGE
                        ],
                        "categoriesToIgnore": [],
                        "chatroomCategories": ["1106268351220678767"],
                        "eventCategories": ["1008065547155558431", "987749861963214878"],
                        "backupName": f"backup_{bid}",
                        "path": bpath,
                        "verbosity": {"info": True, "debug": False, "console": False, "log": False, "debugFiles": False},
                    }
                }
                save_backup_config_dict(
                    backup_id=bid,
                    backup_path=bpath,
                    config_data=sql_cfg,
                    create_db_if_missing=True,
                )
                self.assertFalse((Path(bpath) / "backup_config.json").exists())

                ctx = BackupContext.create(backup_id=bid, backup_path=bpath)
                with use_socket_free_asyncio():
                    with BackupContext.activate(context=ctx):
                        res = backup_server(
                            backup_id=bid,
                            backup_path=bpath,
                            token="test-bot-token",
                            transport=mock_discord.make_transport(),
                        )
                self.assertEqual(res["status"], "idle")

                with db_session(backup_id=bid, backup_path=bpath) as session:
                    self.assertEqual(session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.SCENE.value).count(), 13)
                    self.assertEqual(session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.SESSION.value).count(), 121)
                    self.assertGreaterEqual(session.query(EventModel).filter_by(backup_id=bid).count(), 4)

                # Re-running index_scenes directly with Snowflake IDs in chatroom/event config must preserve counts
                with BackupContext.activate(context=ctx):
                    index_scenes(backup_id=bid, backup_path=bpath, rescan_json=False)
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    self.assertEqual(session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.SCENE.value).count(), 13)
                    self.assertEqual(session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.SESSION.value).count(), 121)
                    self.assertGreaterEqual(session.query(EventModel).filter_by(backup_id=bid).count(), 4)

                # 3. Legacy category names in config are auto-promoted to Snowflake IDs during backup_server()
                bid2, bpath2 = self._create_isolated_backup(tmp_dir, storage_mode="backupless", backup_id="777000110")
                cfg2_path = Path(bpath2) / "backup_config.json"
                cfg2 = json.loads(cfg2_path.read_text(encoding="utf-8"))
                cfg2["admin"]["categoriesToKeep"] = [
                    "14# The Twisted Viper Bar",
                    "Group Chats",
                    "CURRENT EVENT",
                ]
                # Deliberately tag EVENT STORAGE as an event category even though it is NOT in categoriesToKeep:
                # keepMode must strictly exclude EVENT STORAGE while still promoting its name -> Snowflake ID.
                cfg2["admin"]["categoriesToIgnore"] = ["OOC"]
                cfg2["admin"]["chatroomCategories"] = ["7# Group Chats"]
                cfg2["admin"]["eventCategories"] = ["6# CURRENT EVENT", "28# EVENT STORAGE"]
                cfg2["admin"]["keepMode"] = True
                cfg2_path.write_text(json.dumps(cfg2, indent=4), encoding="utf-8")

                ctx2 = BackupContext.create(backup_id=bid2, backup_path=bpath2)
                with use_socket_free_asyncio():
                    with BackupContext.activate(context=ctx2):
                        res2 = backup_server(
                            backup_id=bid2,
                            backup_path=bpath2,
                            token="test-bot-token",
                            transport=mock_discord.make_transport(),
                        )
                self.assertEqual(res2["status"], "idle")

                loaded2 = load_backup_config_dict(backup_id=bid2, backup_path=bpath2)
                self.assertEqual(
                    loaded2["admin"]["categoriesToKeep"],
                    ["1019770957172326470", "1106268351220678767", "1008065547155558431"],
                )
                self.assertEqual(loaded2["admin"]["chatroomCategories"], ["1106268351220678767"])
                self.assertEqual(
                    loaded2["admin"]["eventCategories"],
                    ["1008065547155558431", "987749861963214878"],
                )
                with db_session(backup_id=bid2, backup_path=bpath2) as session:
                    cat_rows = session.query(BackupCategoryConfigModel).filter_by(backup_id=bid2).all()
                    for cr in cat_rows:
                        self.assertRegex(cr.category_ref, SNOWFLAKE_RE)
                    # EVENT STORAGE was NOT in categoriesToKeep, so eventCategories must NOT bypass keepMode
                    self.assertIsNone(
                        session.query(ChannelModel).filter_by(backup_id=bid2, discord_id="1008065664034025533").first()
                    )
            finally:
                close_all_engines()

    def test_unselected_category_preservation_on_incremental_sync_and_rescan_reset(self):
        """
        Verifies:
        1. Incremental sync (rescan_discord=False) skips unselected categories/channels without marking
           them or their threads is_deleted=True, and preserves existing RP scenes and unselected
           event categories' events (e.g. EVENT STORAGE alongside CURRENT EVENT).
        2. Full Discord Rescan (rescan_discord=True) resets strictly to the active keep/ignore config,
           marking unselected categories/channels/threads as is_deleted=True.
        """
        from db.config_service import load_backup_config_dict, save_backup_config_dict

        mock_discord = ElysiumMockDiscordServer(DATA_ROOT / "Backups" / "Elysium-sql-tests-clean", include_update=False)
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "777000112"
                bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
                Path(bpath).mkdir(parents=True, exist_ok=True)
                initial_cfg = {
                    "admin": {
                        "serverName": "(+18) Diabolik: Elysium",
                        "serverId": ElysiumMockDiscordServer.GUILD_ID,
                        "storageMode": "backupless",
                        "keepMode": True,
                        "categoriesToKeep": [
                            "1019770957172326470",  # The Twisted Viper Bar
                            "1106268351220678767",  # Group Chats
                            "1008065547155558431",  # CURRENT EVENT
                            "987749861963214878",   # EVENT STORAGE
                        ],
                        "categoriesToIgnore": [],
                        "chatroomCategories": ["1106268351220678767"],
                        "eventCategories": ["1008065547155558431", "987749861963214878"],
                        "backupName": f"backup_{bid}",
                        "path": bpath,
                        "verbosity": {"info": True, "debug": False, "console": False, "log": False, "debugFiles": False},
                    }
                }
                save_backup_config_dict(
                    backup_id=bid,
                    backup_path=bpath,
                    config_data=initial_cfg,
                    create_db_if_missing=True,
                )

                # 1. Initial full sync of all 4 categories
                with use_socket_free_asyncio():
                    res1 = backup_server(
                        backup_id=bid,
                        backup_path=bpath,
                        token="test-bot-token",
                        transport=mock_discord.make_transport(),
                    )
                self.assertEqual(res1["status"], "idle")

                with db_session(backup_id=bid, backup_path=bpath) as session:
                    self.assertEqual(session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.SCENE.value).count(), 13)
                    self.assertEqual(session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.SESSION.value).count(), 121)
                    initial_ev_cnt = session.query(EventModel).filter_by(backup_id=bid).count()
                    self.assertGreaterEqual(initial_ev_cnt, 4)
                    med_tent = session.query(ChannelModel).filter_by(backup_id=bid, discord_id="1008065664034025533").one()
                    self.assertGreater(
                        session.query(SceneModel).filter_by(backup_id=bid, channel_pk=med_tent.pk, kind=SceneKind.EVENT.value).count(),
                        0,
                    )

                # 2. Unselect The Twisted Viper Bar and EVENT STORAGE in SQLite config
                updated_cfg = load_backup_config_dict(backup_id=bid, backup_path=bpath)
                updated_cfg["admin"]["categoriesToKeep"] = [
                    "1106268351220678767",  # Group Chats
                    "1008065547155558431",  # CURRENT EVENT
                ]
                save_backup_config_dict(backup_id=bid, backup_path=bpath, config_data=updated_cfg)

                # 3. Incremental sync (rescan_discord=False) must skip & preserve unselected categories
                mock_discord.fetched_channel_history_ids.clear()
                with use_socket_free_asyncio():
                    res2 = backup_server(
                        backup_id=bid,
                        backup_path=bpath,
                        token="test-bot-token",
                        transport=mock_discord.make_transport(),
                        rescan_discord=False,
                    )
                self.assertEqual(res2["status"], "idle")

                unselected_ids = {
                    "1019770957172326470",  # The Twisted Viper Bar (cat)
                    "1013915163423932496",  # barside
                    "1019771259896205382",  # back-of-bar
                    "1019771317303644261",  # bar-tables
                    "1141818382782574645",  # A Toast to Emnity thread
                    "1158294831097970738",  # Conversation thread
                    "987749861963214878",   # EVENT STORAGE (cat)
                    "1008065664034025533",  # medical-tent (EVENT STORAGE)
                    "1131989202465210569",  # Room 4 thread (EVENT STORAGE)
                }
                for uid in unselected_ids:
                    self.assertNotIn(uid, mock_discord.fetched_channel_history_ids)

                with db_session(backup_id=bid, backup_path=bpath) as session:
                    self.assertIsNone(
                        session.query(ChannelModel).filter_by(backup_id=bid, discord_id="events_category").first(),
                        "Synthetic events_category must never be created in new backups",
                    )
                    for did in unselected_ids | {"1008065547155558431"}:
                        ch_row = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=did).one()
                        self.assertFalse(ch_row.is_deleted, f"Channel {did} must stay is_deleted=False on incremental sync")

                    self.assertEqual(session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.SCENE.value).count(), 13)
                    self.assertEqual(session.query(EventModel).filter_by(backup_id=bid).count(), initial_ev_cnt)
                    med_tent = session.query(ChannelModel).filter_by(backup_id=bid, discord_id="1008065664034025533").one()
                    self.assertGreater(
                        session.query(SceneModel).filter_by(backup_id=bid, channel_pk=med_tent.pk, kind=SceneKind.EVENT.value).count(),
                        0,
                    )

                # 3b. Genuinely deleting an unselected channel on Discord during incremental sync (rescan_discord=False)
                # must mark that channel is_deleted=True while keeping live unselected sibling channels/threads intact.
                mock_discord.channels = [
                    ch for ch in mock_discord.channels if str(ch.get("id")) != "1019771317303644261"
                ]
                with use_socket_free_asyncio():
                    res2b = backup_server(
                        backup_id=bid,
                        backup_path=bpath,
                        token="test-bot-token",
                        transport=mock_discord.make_transport(),
                        rescan_discord=False,
                    )
                self.assertEqual(res2b["status"], "idle")

                with db_session(backup_id=bid, backup_path=bpath) as session:
                    deleted_bar_tables = session.query(ChannelModel).filter_by(
                        backup_id=bid, discord_id="1019771317303644261"
                    ).one()
                    self.assertTrue(deleted_bar_tables.is_deleted)
                    for still_live_did in (unselected_ids - {"1019771317303644261"}) | {"1008065547155558431"}:
                        ch_row = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=still_live_did).one()
                        self.assertFalse(ch_row.is_deleted, f"Live channel {still_live_did} must stay is_deleted=False")

                # 4. Full History Refresh (rescan_discord=True) keeps live unselected channels is_deleted=False
                #    and preserves unselected RP scenes & events without fetching unselected histories
                mock_discord.fetched_channel_history_ids.clear()
                with use_socket_free_asyncio():
                    res3 = backup_server(
                        backup_id=bid,
                        backup_path=bpath,
                        token="test-bot-token",
                        transport=mock_discord.make_transport(),
                        rescan_discord=True,
                    )
                self.assertEqual(res3["status"], "idle")
                for uid in unselected_ids:
                    self.assertNotIn(uid, mock_discord.fetched_channel_history_ids)

                with db_session(backup_id=bid, backup_path=bpath) as session:
                    deleted_bar_tables = session.query(ChannelModel).filter_by(
                        backup_id=bid, discord_id="1019771317303644261"
                    ).one()
                    self.assertTrue(deleted_bar_tables.is_deleted)
                    for did in (unselected_ids - {"1019771317303644261"}) | {
                        "1106268351220678767",
                        "858215486272962581",
                        "1008065547155558431",
                        "1008065681998221352",
                        "1008065639467982868",
                    }:
                        ch_row = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=did).one()
                        self.assertFalse(ch_row.is_deleted, f"Live channel {did} must remain is_deleted=False on Full History Refresh")
                    self.assertEqual(session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.SCENE.value).count(), 13)
                    med_tent = session.query(ChannelModel).filter_by(backup_id=bid, discord_id="1008065664034025533").one()
                    self.assertGreater(
                        session.query(SceneModel).filter_by(backup_id=bid, channel_pk=med_tent.pk, kind=SceneKind.EVENT.value).count(),
                        0,
                    )

                # 5. Unselecting CURRENT EVENT from categoriesToKeep preserves live category & archived events;
                #    clearing eventCategories reclassifies them out of event role cleanly.
                no_events_cfg = load_backup_config_dict(backup_id=bid, backup_path=bpath)
                no_events_cfg["admin"]["categoriesToKeep"] = ["1106268351220678767"]
                save_backup_config_dict(backup_id=bid, backup_path=bpath, config_data=no_events_cfg)

                with use_socket_free_asyncio():
                    res4 = backup_server(
                        backup_id=bid,
                        backup_path=bpath,
                        token="test-bot-token",
                        transport=mock_discord.make_transport(),
                        rescan_discord=True,
                    )
                self.assertEqual(res4["status"], "idle")

                with db_session(backup_id=bid, backup_path=bpath) as session:
                    ev_cat = session.query(ChannelModel).filter_by(backup_id=bid, discord_id="1008065547155558431").one()
                    self.assertFalse(ev_cat.is_deleted)
                    self.assertEqual(session.query(EventModel).filter_by(backup_id=bid).count(), initial_ev_cnt)

                cleared_ev_cfg = load_backup_config_dict(backup_id=bid, backup_path=bpath)
                cleared_ev_cfg["admin"]["eventCategories"] = []
                save_backup_config_dict(backup_id=bid, backup_path=bpath, config_data=cleared_ev_cfg)
                with use_socket_free_asyncio():
                    res5 = backup_server(
                        backup_id=bid,
                        backup_path=bpath,
                        token="test-bot-token",
                        transport=mock_discord.make_transport(),
                        rescan_discord=False,
                    )
                self.assertEqual(res5["status"], "idle")
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    self.assertEqual(session.query(EventModel).filter_by(backup_id=bid).count(), 0)
                    self.assertEqual(
                        session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.EVENT.value).count(),
                        0,
                    )
            finally:
                close_all_engines()


class TestPhase2ExtractorPathsRealEventsAndThreads(unittest.TestCase):
    """
    Phase 2 tests for DiscordExtractor:
    - Flat `Data/<id>.json` default vs `--human-friendly-paths` + F2 legacy path preservation
    - Real GuildCategory parents with `event-1..N` slots across moves and deletions
    - `--discover-all-threads` (`A3` empty selected parent + unselected `<=2` probe vs `>2` archived fallback + 403/5xx safety)
    """

    def tearDown(self):
        SceneManager.clear_cache()
        close_all_engines()

    @skip_in_production_or_missing_fixture()
    def test_flat_vs_human_friendly_paths_and_legacy_f2_preservation(self):
        import asyncio
        mock_discord = ElysiumMockDiscordServer(
            DATA_ROOT / "Backups" / "Elysium-sql-tests-clean",
            include_update=False,
        )

        async def _run_cases(data_dir: Path):
            async with DiscordExtractor(
                token="test-bot-token",
                transport=mock_discord.make_transport(),
            ) as ext:
                keep_cats = {
                    "1019770957172326470",  # The Twisted Viper Bar
                    "1008065547155558431",  # CURRENT EVENT
                    "987749861963214878",   # EVENT STORAGE
                }
                event_cats = ["1008065547155558431", "987749861963214878"]

                # 1. Default flat <id>.json paths (human_friendly_paths=False)
                topo_flat = await ext.fetch_server_topology(
                    mock_discord.GUILD_ID,
                    categories_to_keep=keep_cats,
                    keep_mode=True,
                    event_categories=event_cats,
                    data_dir=data_dir,
                )
                # 2. Human-friendly paths (human_friendly_paths=True)
                topo_hf = await ext.fetch_server_topology(
                    mock_discord.GUILD_ID,
                    categories_to_keep=keep_cats,
                    keep_mode=True,
                    event_categories=event_cats,
                    human_friendly_paths=True,
                    data_dir=data_dir,
                )

                # 3. Legacy F2 preservation when on-disk file exists inside data_dir
                legacy_barside = data_dir / "14# The Twisted Viper Bar" / "1# barside.json"
                legacy_barside.parent.mkdir(parents=True, exist_ok=True)
                legacy_barside.write_text("{}", encoding="utf-8")

                outside_secret = data_dir.parent / "outside_secret.json"
                outside_secret.write_text("{}", encoding="utf-8")

                existing_map = {
                    # Exists on disk inside data_dir (with Windows backslash) -> normalized & preserved
                    "1013915163423932496": {"path": r"14# The Twisted Viper Bar\1# barside.json", "type": "GuildTextChat"},
                    # Missing on disk -> gets flat <id>.json
                    "1019771259896205382": {"path": "14# The Twisted Viper Bar/2# back-of-bar.json", "type": "GuildTextChat"},
                    # Unsafe traversal path -> rejected via safe_join_within -> flat <id>.json
                    "1019771317303644261": {"path": "../outside_secret.json", "type": "GuildTextChat"},
                }
                topo_f2 = await ext.fetch_server_topology(
                    mock_discord.GUILD_ID,
                    categories_to_keep=keep_cats,
                    keep_mode=True,
                    event_categories=event_cats,
                    existing_channels=existing_map,
                    data_dir=data_dir,
                )
                topo_missing_dir = await ext.fetch_server_topology(
                    mock_discord.GUILD_ID,
                    categories_to_keep=keep_cats,
                    keep_mode=True,
                    event_categories=event_cats,
                    existing_channels=existing_map,
                    data_dir=data_dir.parent / "NonExistentData",
                )
                topo_none_dir = await ext.fetch_server_topology(
                    mock_discord.GUILD_ID,
                    categories_to_keep=keep_cats,
                    keep_mode=True,
                    event_categories=event_cats,
                    existing_channels=existing_map,
                    data_dir=None,
                )
                return topo_flat, topo_hf, topo_f2, topo_missing_dir, topo_none_dir

        with tempfile.TemporaryDirectory() as tmp_dir:
            data_dir = Path(tmp_dir) / "Data"
            data_dir.mkdir(parents=True, exist_ok=True)
            with use_socket_free_asyncio():
                topo_flat, topo_hf, topo_f2, topo_missing_dir, topo_none_dir = asyncio.run(_run_cases(data_dir))

        flat_by_id = {it.discord_id: it for it in topo_flat.syncable_items}
        self.assertEqual(flat_by_id["1013915163423932496"].path, "1013915163423932496.json")
        self.assertEqual(flat_by_id["1141818382782574645"].path, "1141818382782574645.json")
        self.assertEqual(flat_by_id["1008065639467982868"].path, "1008065639467982868.json")
        self.assertEqual(flat_by_id["1132200643776487524"].path, "1132200643776487524.json")
        # Categories still carry human-readable metadata path
        cat_paths = {c.id: c.path for c in topo_flat.categories}
        self.assertEqual(cat_paths["1019770957172326470"], "14# The Twisted Viper Bar")
        self.assertEqual(cat_paths["1008065547155558431"], "6# CURRENT EVENT")

        hf_by_id = {it.discord_id: it for it in topo_hf.syncable_items}
        self.assertEqual(hf_by_id["1013915163423932496"].path, "14# The Twisted Viper Bar/1# barside.json")
        self.assertEqual(
            hf_by_id["1141818382782574645"].path,
            "14# The Twisted Viper Bar/Threads/2-1# A Toast to Emnity (Shin_Rin).json",
        )
        self.assertEqual(hf_by_id["1008065639467982868"].path, "6# CURRENT EVENT/2# event-1.json")
        self.assertEqual(
            hf_by_id["1132200643776487524"].path,
            "6# CURRENT EVENT/Threads/2-1# Tamina Freaky Hours~.json",
        )

        f2_by_id = {it.discord_id: it for it in topo_f2.syncable_items}
        self.assertEqual(f2_by_id["1013915163423932496"].path, "14# The Twisted Viper Bar/1# barside.json")
        self.assertEqual(f2_by_id["1019771259896205382"].path, "1019771259896205382.json")
        self.assertEqual(f2_by_id["1019771317303644261"].path, "1019771317303644261.json")
        self.assertEqual(f2_by_id["1008065639467982868"].path, "1008065639467982868.json")

        missing_dir_by_id = {it.discord_id: it for it in topo_missing_dir.syncable_items}
        self.assertEqual(missing_dir_by_id["1013915163423932496"].path, "1013915163423932496.json")

        none_dir_by_id = {it.discord_id: it for it in topo_none_dir.syncable_items}
        self.assertEqual(none_dir_by_id["1013915163423932496"].path, "1013915163423932496.json")

    def test_real_category_events_slot_preservation_across_moves_and_deletions(self):
        import asyncio

        guild_id = "810000000000000001"
        raw_channels = [
            {"id": "10001", "type": 4, "name": "Active Events", "position": 0},
            {"id": "10002", "type": 4, "name": "Event Storage", "position": 1},
            {"id": "10003", "type": 4, "name": "Roleplay", "position": 2},
            # ev_1 moved from Active Events -> Event Storage on Discord
            {"id": "20001", "type": 0, "parent_id": "10002", "name": "summer-gala", "position": 0, "last_message_id": "9001"},
            # ev_3 remains in Active Events
            {"id": "20003", "type": 0, "parent_id": "10001", "name": "autumn-ball", "position": 0, "last_message_id": "9002"},
            # New event channels in Active Events and Event Storage
            {"id": "20004", "type": 0, "parent_id": "10001", "name": "winter-masquerade", "position": 1, "last_message_id": "9003"},
            {"id": "20005", "type": 0, "parent_id": "10002", "name": "archived-hunt", "position": 1, "last_message_id": "9004"},
            # Regular RP channel
            {"id": "20006", "type": 0, "parent_id": "10003", "name": "tavern", "position": 0, "last_message_id": "9005"},
            # Non-event RP and chatroom channels literally named event-99 / event-1
            {"id": "20007", "type": 0, "parent_id": "10003", "name": "event-99", "position": 1, "last_message_id": "9006"},
            {"id": "20008", "type": 0, "parent_id": "10003", "name": "event-1", "position": 2, "last_message_id": "9007"},
        ]
        active_threads = [
            {"id": "30001", "type": 11, "parent_id": "20003", "name": "Side Room A", "last_message_id": "9010", "thread_metadata": {"archived": False}},
            {"id": "30003", "type": 11, "parent_id": "20003", "name": "Side Room C", "last_message_id": "9011", "thread_metadata": {"archived": False}},
        ]

        def _handler(request: httpx.Request) -> httpx.Response:
            p = request.url.path
            if p == "/api/v10/users/@me":
                return httpx.Response(200, json={"id": "999", "username": "Bot", "bot": True})
            if p == f"/api/v10/guilds/{guild_id}":
                return httpx.Response(200, json={"id": guild_id, "name": "EventsGuild", "roles": []})
            if p == f"/api/v10/guilds/{guild_id}/channels":
                return httpx.Response(200, json=raw_channels)
            if p == f"/api/v10/guilds/{guild_id}/threads/active":
                return httpx.Response(200, json={"threads": active_threads, "has_more": False})
            if p.endswith("/threads/archived/public") or p.endswith("/threads/archived/private"):
                return httpx.Response(200, json={"threads": [], "has_more": False})
            return httpx.Response(404, json={"message": "Not Found"})

        existing_channels = {
            "20001": {"name": "event-1", "type": "GuildTextChat", "position": 1},
            # Deleted event-2 slot must reserve slot 2 so new event channels start at event-4
            "20002": {"name": "event-2", "type": "GuildTextChat", "position": 2, "is_deleted": True},
            "20003": {"name": "event-3", "type": "GuildTextChat", "position": 1},
            # Non-event RP/chatroom channels named event-99 / event-1 must NOT affect event slot numbering
            "20007": {"name": "event-99", "type": "GuildTextChat", "position": 2, "indexed_kind": "scene"},
            "20008": {"name": "event-1", "type": "GuildTextChat", "position": 3, "indexed_kind": "session"},
            "30001": {"name": "Side Room A", "type": "GuildPublicThread", "position": 1, "parent_discord_id": "20003"},
            # Deleted thread at position 2 under 20003 must reserve position 2
            "30002": {"name": "Side Room B", "type": "GuildPublicThread", "position": 2, "parent_discord_id": "20003", "is_deleted": True},
        }

        async def _run():
            async with DiscordExtractor(token="test-bot-token", transport=httpx.MockTransport(_handler)) as ext:
                return await ext.fetch_server_topology(
                    guild_id,
                    event_categories=["10001", "10002"],
                    existing_channels=existing_channels,
                )

        with use_socket_free_asyncio():
            topo = asyncio.run(_run())

        cat_ids = [c.id for c in topo.categories]
        self.assertNotIn("events_category", cat_ids)
        self.assertEqual(cat_ids, ["10001", "10002", "10003"])

        items_by_id = {it.discord_id: it for it in topo.syncable_items}
        # Moved event-1 keeps its slot name under its new real category Event Storage (10002)
        self.assertEqual(items_by_id["20001"].name, "event-1")
        self.assertEqual(items_by_id["20001"].category_discord_id, "10002")
        self.assertEqual(items_by_id["20001"].category_name, "Event Storage")
        self.assertTrue(items_by_id["20001"].is_event)

        self.assertEqual(items_by_id["20003"].name, "event-3")
        self.assertEqual(items_by_id["20003"].category_discord_id, "10001")
        self.assertTrue(items_by_id["20003"].is_event)

        # Newly discovered event channels skip deleted slot event-2 and assign event-4, event-5 by int(id)
        self.assertEqual(items_by_id["20004"].name, "event-4")
        self.assertEqual(items_by_id["20004"].category_discord_id, "10001")
        self.assertTrue(items_by_id["20004"].is_event)
        self.assertEqual(items_by_id["20005"].name, "event-5")
        self.assertEqual(items_by_id["20005"].category_discord_id, "10002")
        self.assertTrue(items_by_id["20005"].is_event)

        # Regular and non-event channels named 'event-*' stay unaffected and do not shift event slots
        self.assertEqual(items_by_id["20006"].name, "tavern")
        self.assertFalse(items_by_id["20006"].is_event)
        self.assertEqual(items_by_id["20007"].name, "event-99")
        self.assertFalse(items_by_id["20007"].is_event)
        self.assertEqual(items_by_id["20008"].name, "event-1")
        self.assertFalse(items_by_id["20008"].is_event)

        # Event threads preserve parent slot name + real category metadata + non-colliding thread positions
        th1 = items_by_id["30001"]
        th3 = items_by_id["30003"]
        self.assertTrue(th1.is_thread and th1.is_event)
        self.assertEqual((th1.position, th1.parent_discord_id, th1.parent_name), (1, "20003", "event-3"))
        self.assertEqual((th1.category_discord_id, th1.category_name), ("10001", "Active Events"))
        self.assertTrue(th3.is_thread and th3.is_event)
        self.assertEqual((th3.position, th3.parent_discord_id, th3.parent_name), (3, "20003", "event-3"))
        self.assertEqual((th3.category_discord_id, th3.category_name), ("10001", "Active Events"))

    def test_discover_all_threads_selected_empty_and_unselected_probing(self):
        import asyncio

        guild_id = "820000000000000001"
        raw_channels = [
            {"id": "5001", "type": 4, "name": "SelectedCat", "position": 0},
            {"id": "6001", "type": 4, "name": "UnselectedCat", "position": 1},
            # Selected parent with last_message_id=None that already has thread rows in DB (A3)
            {"id": "5101", "type": 0, "parent_id": "5001", "name": "empty-selected-parent", "position": 0, "last_message_id": None},
            # Unselected live parent with 3 DB threads: 1 active + 2 remaining (<=2 -> probe GET /channels/{id})
            {"id": "6101", "type": 0, "parent_id": "6001", "name": "unsel-small", "position": 0, "last_message_id": "9001"},
            # Unselected live parent with 1 DB thread returning 500 -> transient error must NOT mark missing
            {"id": "6102", "type": 0, "parent_id": "6001", "name": "unsel-500", "position": 1, "last_message_id": "9002"},
            # Unselected live parent with 4 DB threads: 1 active + 3 remaining (>2 -> archived public+private fallback)
            {"id": "6103", "type": 0, "parent_id": "6001", "name": "unsel-large", "position": 2, "last_message_id": "9003"},
            # Unselected live parent with 3 remaining threads where archived/private returns 403 -> must NOT mark missing
            {"id": "6104", "type": 0, "parent_id": "6001", "name": "unsel-large-403", "position": 3, "last_message_id": "9004"},
            # Unselected live parent with only an already-deleted DB thread -> must NOT probe Discord
            {"id": "6105", "type": 0, "parent_id": "6001", "name": "unsel-already-deleted", "position": 4, "last_message_id": "9005"},
        ]
        active_threads = [
            {"id": "6201", "type": 11, "parent_id": "6101", "name": "u-active", "last_message_id": "9101", "thread_metadata": {"archived": False}},
            {"id": "6301", "type": 11, "parent_id": "6103", "name": "l-active", "last_message_id": "9102", "thread_metadata": {"archived": False}},
        ]

        requests_seen: list[str] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            p = request.url.path
            requests_seen.append(p)
            if p == "/api/v10/users/@me":
                return httpx.Response(200, json={"id": "999", "username": "Bot", "bot": True})
            if p == f"/api/v10/guilds/{guild_id}":
                return httpx.Response(200, json={"id": guild_id, "name": "ThreadsGuild", "roles": []})
            if p == f"/api/v10/guilds/{guild_id}/channels":
                return httpx.Response(200, json=raw_channels)
            if p == f"/api/v10/guilds/{guild_id}/threads/active":
                return httpx.Response(200, json={"threads": active_threads, "has_more": False})
            # Selected empty parent archived threads (A3)
            if p == "/api/v10/channels/5101/threads/archived/public":
                return httpx.Response(
                    200,
                    json={
                        "threads": [
                            {"id": "5201", "type": 11, "parent_id": "5101", "name": "sel-archived", "last_message_id": "9100", "thread_metadata": {"archived": True}},
                        ],
                        "has_more": False,
                    },
                )
            if p == "/api/v10/channels/5101/threads/archived/private":
                return httpx.Response(200, json={"threads": [], "has_more": False})
            # Unselected small parent probes (<= 2)
            if p == "/api/v10/channels/6202":
                return httpx.Response(404, json={"message": "Unknown Channel"})
            if p == "/api/v10/channels/6203":
                return httpx.Response(403, json={"message": "Missing Access"})
            if p == "/api/v10/channels/6204":
                return httpx.Response(500, json={"message": "Internal Server Error"})
            # Unselected large parent fallback (> 2)
            if p == "/api/v10/channels/6103/threads/archived/public":
                return httpx.Response(
                    200,
                    json={
                        "threads": [
                            {"id": "6302", "type": 11, "parent_id": "6103", "name": "l-pub", "last_message_id": "9103", "thread_metadata": {"archived": True}},
                        ],
                        "has_more": False,
                    },
                )
            if p == "/api/v10/channels/6103/threads/archived/private":
                return httpx.Response(
                    200,
                    json={
                        "threads": [
                            {"id": "6303", "type": 12, "parent_id": "6103", "name": "l-priv", "last_message_id": "9104", "thread_metadata": {"archived": True}},
                        ],
                        "has_more": False,
                    },
                )
            # Unselected large parent where private archived returns 403
            if p == "/api/v10/channels/6104/threads/archived/public":
                return httpx.Response(200, json={"threads": [], "has_more": False})
            if p == "/api/v10/channels/6104/threads/archived/private":
                return httpx.Response(403, json={"message": "Missing Access"})
            return httpx.Response(404, json={"message": "Not Found"})

        existing_channels = {
            "5201": {"type": "GuildPublicThread", "parent_discord_id": "5101"},
            "5202": {"type": "GuildPublicThread", "parent_discord_id": "5101"},
            "6201": {"type": "GuildPublicThread", "parent_discord_id": "6101"},
            "6202": {"type": "GuildPublicThread", "parent_discord_id": "6101"},
            "6203": {"type": "GuildPrivateThread", "parent_discord_id": "6101"},
            "6204": {"type": "GuildPublicThread", "parent_discord_id": "6102"},
            "6301": {"type": "GuildPublicThread", "parent_discord_id": "6103"},
            "6302": {"type": "GuildPublicThread", "parent_discord_id": "6103"},
            "6303": {"type": "GuildPrivateThread", "parent_discord_id": "6103"},
            "6304": {"type": "GuildPublicThread", "parent_discord_id": "6103"},
            "6401": {"type": "GuildPublicThread", "parent_discord_id": "6104"},
            "6402": {"type": "GuildPublicThread", "parent_discord_id": "6104"},
            "6403": {"type": "GuildPrivateThread", "parent_discord_id": "6104"},
            "6501": {"type": "GuildPublicThread", "parent_discord_id": "6105", "is_deleted": True},
        }

        async def _no_sleep(_seconds: float) -> None:
            return None

        async def _run(discover_flag: bool):
            async with DiscordExtractor(
                token="test-bot-token",
                transport=httpx.MockTransport(_handler),
                sleep_fn=_no_sleep,
            ) as ext:
                return await ext.fetch_server_topology(
                    guild_id,
                    categories_to_keep={"5001"},
                    keep_mode=True,
                    existing_channels=existing_channels,
                    discover_all_threads=discover_flag,
                )

        with use_socket_free_asyncio():
            topo_on = asyncio.run(_run(True))

        # Selected empty parent (A3) discovered 5201 and left deleted 5202 absent
        self.assertIn("5201", topo_on.channels_by_id)
        self.assertNotIn("5202", topo_on.channels_by_id)
        syncable_ids = {it.discord_id for it in topo_on.syncable_items}
        self.assertIn("5201", syncable_ids)

        # Active threads matched with zero individual probe requests
        self.assertIn("6201", topo_on.channels_by_id)
        self.assertIn("6301", topo_on.channels_by_id)
        self.assertNotIn("/api/v10/channels/6201", requests_seen)
        self.assertNotIn("/api/v10/channels/6301", requests_seen)

        # Unselected small parent probed <=2 individually (not archived endpoint)
        self.assertIn("/api/v10/channels/6202", requests_seen)
        self.assertIn("/api/v10/channels/6203", requests_seen)
        self.assertNotIn("/api/v10/channels/6101/threads/archived/public", requests_seen)

        # Unselected large parent used archived fallback (not individual probes)
        self.assertIn("/api/v10/channels/6103/threads/archived/public", requests_seen)
        self.assertIn("/api/v10/channels/6103/threads/archived/private", requests_seen)
        self.assertNotIn("/api/v10/channels/6304", requests_seen)
        self.assertIn("6302", topo_on.channels_by_id)
        self.assertIn("6303", topo_on.channels_by_id)

        # Already-deleted thread 6501 was not probed
        self.assertNotIn("/api/v10/channels/6501", requests_seen)

        # Only genuine 404 probe (6202) and confirmed absent from succeeded archived calls (6304) are missing;
        # 403 (6203), 500 (6204), and 403-blocked archived fallback (6401..6403) are NOT marked deleted.
        self.assertEqual(topo_on.missing_thread_ids, {"6202", "6304"})

        # Now verify discover_all_threads=False skips unselected probing & archived fallback
        requests_seen.clear()
        with use_socket_free_asyncio():
            topo_off = asyncio.run(_run(False))

        self.assertEqual(topo_off.missing_thread_ids, set())
        self.assertIn("5201", topo_off.channels_by_id)  # A3 selected parent still discovered
        self.assertIn("6201", topo_off.channels_by_id)  # Active threads still matched at 0 extra cost
        self.assertIn("6301", topo_off.channels_by_id)
        for un_path in (
            "/api/v10/channels/6202",
            "/api/v10/channels/6203",
            "/api/v10/channels/6204",
            "/api/v10/channels/6103/threads/archived/public",
            "/api/v10/channels/6104/threads/archived/public",
        ):
            self.assertNotIn(un_path, requests_seen)

    @skip_in_production_or_missing_fixture()
    def test_discover_all_threads_backup_server_e2e_and_standalone_cli(self):
        import asyncio
        from db.config_service import load_backup_config_dict, save_backup_config_dict
        from discord_extractor import _parse_cli_args, run_standalone_export

        # 1. CLI flag parsing defaults and overrides
        args_default = _parse_cli_args(["--guild-id", "857848490683269161"])
        self.assertFalse(args_default.human_friendly_paths)
        self.assertTrue(args_default.discover_all_threads)

        args_custom = _parse_cli_args([
            "--guild-id", "857848490683269161",
            "--human-friendly-paths",
            "--no-discover-all-threads",
        ])
        self.assertTrue(args_custom.human_friendly_paths)
        self.assertFalse(args_custom.discover_all_threads)

        args_explicit = _parse_cli_args([
            "--guild-id", "857848490683269161",
            "--discover-all-threads",
        ])
        self.assertTrue(args_explicit.discover_all_threads)

        # 2. End-to-end backup_server(): deleted thread under unselected live parent becomes is_deleted=True,
        # while 403 inaccessible thread under unselected live parent stays is_deleted=False.
        mock_discord = ElysiumMockDiscordServer(
            DATA_ROOT / "Backups" / "Elysium-sql-tests-clean",
            include_update=False,
        )
        base_transport = mock_discord.make_transport()

        # Inject a 403 for one thread when individually probed, and leave the other 404
        forbidden_tid = "1141818382782574645"  # A Toast to Emnity
        deleted_tid = "1158294831097970738"    # Conversation

        def _e2e_handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == f"/api/v10/channels/{forbidden_tid}":
                return httpx.Response(403, json={"message": "Missing Access"})
            return base_transport.handle_request(request)

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "777000201"
                bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
                Path(bpath).mkdir(parents=True, exist_ok=True)
                cfg = {
                    "admin": {
                        "serverName": "(+18) Diabolik: Elysium",
                        "serverId": ElysiumMockDiscordServer.GUILD_ID,
                        "storageMode": "backupless",
                        "keepMode": True,
                        "categoriesToKeep": ["1019770957172326470", "1106268351220678767"],
                        "categoriesToIgnore": [],
                        "chatroomCategories": ["1106268351220678767"],
                        "eventCategories": [],
                        "backupName": f"backup_{bid}",
                        "path": bpath,
                        "verbosity": {"info": True, "debug": False, "console": False, "log": False, "debugFiles": False},
                    }
                }
                save_backup_config_dict(backup_id=bid, backup_path=bpath, config_data=cfg, create_db_if_missing=True)

                with use_socket_free_asyncio():
                    res1 = backup_server(
                        backup_id=bid,
                        backup_path=bpath,
                        token="test-bot-token",
                        transport=httpx.MockTransport(_e2e_handler),
                    )
                self.assertEqual(res1["status"], "idle")

                # Unselect The Twisted Viper Bar and remove both threads from Discord's active threads list
                updated_cfg = load_backup_config_dict(backup_id=bid, backup_path=bpath)
                updated_cfg["admin"]["categoriesToKeep"] = ["1106268351220678767"]
                save_backup_config_dict(backup_id=bid, backup_path=bpath, config_data=updated_cfg)
                mock_discord.threads = [
                    th for th in mock_discord.threads if str(th.get("id")) not in {forbidden_tid, deleted_tid}
                ]

                with use_socket_free_asyncio():
                    res2 = backup_server(
                        backup_id=bid,
                        backup_path=bpath,
                        token="test-bot-token",
                        transport=httpx.MockTransport(_e2e_handler),
                    )
                self.assertEqual(res2["status"], "idle")

                with db_session(backup_id=bid, backup_path=bpath) as session:
                    th_404 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=deleted_tid).one()
                    th_403 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=forbidden_tid).one()
                    self.assertTrue(th_404.is_deleted, "404 thread under unselected live parent must be marked is_deleted=True")
                    self.assertFalse(th_403.is_deleted, "403 thread under unselected live parent must remain is_deleted=False")

                # 3. Standalone CLI export runner writes flat vs human-friendly paths safely
                cli_out_flat = Path(tmp_dir) / "cli_flat"
                cli_out_hf = Path(tmp_dir) / "cli_hf"
                with use_socket_free_asyncio():
                    asyncio.run(
                        run_standalone_export(
                            ElysiumMockDiscordServer.GUILD_ID,
                            output_dir=cli_out_flat,
                            token="test-bot-token",
                            transport=mock_discord.make_transport(),
                            categories_to_keep={"1106268351220678767"},
                            keep_mode=True,
                            human_friendly_paths=False,
                            discover_all_threads=True,
                        )
                    )
                    asyncio.run(
                        run_standalone_export(
                            ElysiumMockDiscordServer.GUILD_ID,
                            output_dir=cli_out_hf,
                            token="test-bot-token",
                            transport=mock_discord.make_transport(),
                            categories_to_keep={"1106268351220678767"},
                            keep_mode=True,
                            human_friendly_paths=True,
                            discover_all_threads=False,
                        )
                    )
                self.assertTrue((cli_out_flat / "858215486272962581.json").is_file())
                self.assertTrue((cli_out_hf / "7# Group Chats" / "1# chatroom.json").is_file())
            finally:
                close_all_engines()

    def test_archived_thread_pagination_stalls_and_active_empty_parent(self):
        import asyncio
        from discord_extractor import run_standalone_export

        guild_id = "830000000000000001"
        raw_channels = [
            {"id": "7001", "type": 4, "name": "SelCat", "position": 0},
            {"id": "8001", "type": 4, "name": "UnselCat", "position": 1},
            # Selected empty parent (last_message_id=None) with NO existing DB rows but with an active thread
            {"id": "7101", "type": 0, "parent_id": "7001", "name": "initial-empty-sel", "position": 0, "last_message_id": None},
            # Unselected >2 DB threads parent with clean 2-page archived/public pagination
            {"id": "8101", "type": 0, "parent_id": "8001", "name": "unsel-multipage", "position": 0, "last_message_id": "9001"},
            # Unselected >2 DB threads parent where page 2 returns empty list with has_more=True
            {"id": "8102", "type": 0, "parent_id": "8001", "name": "unsel-empty-has-more", "position": 1, "last_message_id": "9002"},
            # Unselected >2 DB threads parent where cursor stalls (archive_timestamp unchanged with has_more=True)
            {"id": "8103", "type": 0, "parent_id": "8001", "name": "unsel-stalled-cursor", "position": 2, "last_message_id": "9003"},
            # Unselected >2 DB threads parent where page 2 fails with 500
            {"id": "8104", "type": 0, "parent_id": "8001", "name": "unsel-midpage-500", "position": 3, "last_message_id": "9004"},
        ]
        active_threads = [
            {"id": "7201", "type": 11, "parent_id": "7101", "name": "sel-active-zero-cost", "last_message_id": "9101", "thread_metadata": {"archived": False}},
        ]
        requests_seen: list[tuple[str, Optional[str]]] = []

        def _handler(request: httpx.Request) -> httpx.Response:
            p = request.url.path
            before = request.url.params.get("before")
            requests_seen.append((p, before))
            if p == "/api/v10/users/@me":
                return httpx.Response(200, json={"id": "999", "username": "Bot", "bot": True})
            if p == f"/api/v10/guilds/{guild_id}":
                return httpx.Response(200, json={"id": guild_id, "name": "PaginatedGuild", "roles": []})
            if p == f"/api/v10/guilds/{guild_id}/channels":
                return httpx.Response(200, json=raw_channels)
            if p == f"/api/v10/guilds/{guild_id}/threads/active":
                return httpx.Response(200, json={"threads": active_threads, "has_more": False})
            if p == f"/api/v10/guilds/{guild_id}/members":
                return httpx.Response(200, json=[])
            if p.endswith("/messages"):
                return httpx.Response(200, json=[])

            # 8101: clean 2-page pagination
            if p == "/api/v10/channels/8101/threads/archived/public":
                if before is None:
                    return httpx.Response(
                        200,
                        json={
                            "threads": [
                                {"id": "8201", "type": 11, "parent_id": "8101", "name": "mp-1", "thread_metadata": {"archived": True, "archive_timestamp": "2024-02-01T00:00:00+00:00"}},
                            ],
                            "has_more": True,
                        },
                    )
                if before == "2024-02-01T00:00:00+00:00":
                    return httpx.Response(
                        200,
                        json={
                            "threads": [
                                {"id": "8202", "type": 11, "parent_id": "8101", "name": "mp-2", "thread_metadata": {"archived": True, "archive_timestamp": "2024-01-15T00:00:00+00:00"}},
                            ],
                            "has_more": False,
                        },
                    )
            if p == "/api/v10/channels/8101/threads/archived/private":
                return httpx.Response(200, json={"threads": [], "has_more": False})

            # 8102: page 1 -> page 2 returns [] with has_more=True
            if p == "/api/v10/channels/8102/threads/archived/public":
                if before is None:
                    return httpx.Response(
                        200,
                        json={
                            "threads": [
                                {"id": "8301", "type": 11, "parent_id": "8102", "name": "eh-1", "thread_metadata": {"archived": True, "archive_timestamp": "2024-02-01T00:00:00+00:00"}},
                            ],
                            "has_more": True,
                        },
                    )
                return httpx.Response(200, json={"threads": [], "has_more": True})
            if p == "/api/v10/channels/8102/threads/archived/private":
                return httpx.Response(200, json={"threads": [], "has_more": False})

            # 8103: stalled cursor (archive_timestamp omitted while has_more=True)
            if p == "/api/v10/channels/8103/threads/archived/public":
                return httpx.Response(
                    200,
                    json={
                        "threads": [
                            {"id": "8401", "type": 11, "parent_id": "8103", "name": "sc-1", "thread_metadata": {"archived": True}},
                        ],
                        "has_more": True,
                    },
                )
            if p == "/api/v10/channels/8103/threads/archived/private":
                return httpx.Response(200, json={"threads": [], "has_more": False})

            # 8104: mid-pagination 500 error on page 2
            if p == "/api/v10/channels/8104/threads/archived/public":
                if before is None:
                    return httpx.Response(
                        200,
                        json={
                            "threads": [
                                {"id": "8501", "type": 11, "parent_id": "8104", "name": "err-1", "thread_metadata": {"archived": True, "archive_timestamp": "2024-02-01T00:00:00+00:00"}},
                            ],
                            "has_more": True,
                        },
                    )
                return httpx.Response(500, json={"message": "Internal Server Error"})
            if p == "/api/v10/channels/8104/threads/archived/private":
                return httpx.Response(200, json={"threads": [], "has_more": False})

            return httpx.Response(404, json={"message": "Not Found"})

        existing_channels = {
            # 8101: 8201 (page 1), 8202 (page 2), 8203 (truly absent -> missing_thread_ids)
            "8201": {"type": "GuildPublicThread", "parent_discord_id": "8101"},
            "8202": {"type": "GuildPublicThread", "parent_discord_id": "8101"},
            "8203": {"type": "GuildPublicThread", "parent_discord_id": "8101"},
            # 8102: 8302/8303 must NOT be marked missing when page 2 is empty with has_more=True
            "8301": {"type": "GuildPublicThread", "parent_discord_id": "8102"},
            "8302": {"type": "GuildPublicThread", "parent_discord_id": "8102"},
            "8303": {"type": "GuildPublicThread", "parent_discord_id": "8102"},
            # 8103: 8402/8403 must NOT be marked missing when cursor stalls
            "8401": {"type": "GuildPublicThread", "parent_discord_id": "8103"},
            "8402": {"type": "GuildPublicThread", "parent_discord_id": "8103"},
            "8403": {"type": "GuildPublicThread", "parent_discord_id": "8103"},
            # 8104: 8502/8503 must NOT be marked missing on page 2 HTTP 500
            "8501": {"type": "GuildPublicThread", "parent_discord_id": "8104"},
            "8502": {"type": "GuildPublicThread", "parent_discord_id": "8104"},
            "8503": {"type": "GuildPublicThread", "parent_discord_id": "8104"},
        }

        async def _no_sleep(_seconds: float) -> None:
            return None

        async def _run_topo():
            async with DiscordExtractor(
                token="test-bot-token",
                transport=httpx.MockTransport(_handler),
                sleep_fn=_no_sleep,
            ) as ext:
                return await ext.fetch_server_topology(
                    guild_id,
                    categories_to_keep={"7001"},
                    keep_mode=True,
                    existing_channels=existing_channels,
                    discover_all_threads=True,
                )

        with use_socket_free_asyncio():
            topo = asyncio.run(_run_topo())

        # Selected empty parent with zero existing DB threads retained its zero-cost active thread without archived calls
        self.assertIn("7201", topo.channels_by_id)
        self.assertIn("7201", {it.discord_id for it in topo.syncable_items})
        self.assertNotIn(("/api/v10/channels/7101/threads/archived/public", None), requests_seen)

        # Multi-page 8101 collected both pages with before cursor and detected only truly missing 8203
        self.assertIn(("/api/v10/channels/8101/threads/archived/public", "2024-02-01T00:00:00+00:00"), requests_seen)
        self.assertIn("8201", topo.channels_by_id)
        self.assertIn("8202", topo.channels_by_id)
        self.assertIn("8301", topo.channels_by_id)
        self.assertIn("8401", topo.channels_by_id)
        self.assertIn("8501", topo.channels_by_id)
        self.assertEqual(topo.missing_thread_ids, {"8203"})

        # Exception wrapping checks per AGENTS.md:
        # 1. Invalid guild_id raises exc.GetChannelListError instead of built-in ValueError
        async def _run_bad_guild():
            async with DiscordExtractor(token="test-bot-token", transport=httpx.MockTransport(_handler)) as ext:
                await ext.fetch_server_topology("not-a-snowflake")

        with use_socket_free_asyncio():
            with self.assertRaises(exc.GetChannelListError):
                asyncio.run(_run_bad_guild())

        # 2. run_standalone_export wraps OSError/ValueError into exc.ExportError
        with tempfile.TemporaryDirectory() as tmp_dir:
            blocking_file = Path(tmp_dir) / "not_a_dir"
            blocking_file.write_text("x", encoding="utf-8")
            with use_socket_free_asyncio():
                with self.assertRaises(exc.ExportError):
                    asyncio.run(
                        run_standalone_export(
                            guild_id,
                            output_dir=blocking_file,
                            token="test-bot-token",
                            transport=httpx.MockTransport(_handler),
                            categories_to_keep={"7001"},
                            keep_mode=True,
                        )
                    )


def _phase3_sf(offset_hours: int, seq: int = 1) -> str:
    """Builds a valid chronological Discord Snowflake anchored at 2024-01-01T00:00:00Z (>24h ago)."""
    base_ms = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp() * 1000) + offset_hours * 3600 * 1000
    discord_ms = base_ms - 1420070400000
    return str((discord_ms << 22) | (seq & 0xFFF))


def _phase3_ts(offset_hours: int) -> str:
    return (datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(hours=offset_hours)).isoformat()


class _MutablePhase3MockGuild:
    """Lightweight mutable Discord REST mock for Phase 3 sync, move, deletion, and role-change tests."""

    def __init__(self, guild_id: str = "820000000000000001", guild_name: str = "Phase3Guild"):
        self.guild_id = str(guild_id)
        self.guild_name = str(guild_name)
        self.channels: list = []
        self.active_threads: list = []
        self.archived_public: dict = {}
        self.archived_private: dict = {}
        self.messages_by_channel: dict = {}
        self.members: list = []
        self.fetched_history_ids: list = []
        self.after_calls_by_channel: dict = {}
        self.forbidden_channel_ids: set = set()
        self.probe_status_by_channel_id: dict = {}

    def make_transport(self) -> httpx.MockTransport:
        def _handler(request: httpx.Request) -> httpx.Response:
            p = request.url.path
            if p == "/api/v10/users/@me":
                return httpx.Response(200, json={"id": "999000", "username": "Bot", "bot": True})
            if p == f"/api/v10/guilds/{self.guild_id}":
                return httpx.Response(200, json={"id": self.guild_id, "name": self.guild_name, "roles": []})
            if p == f"/api/v10/guilds/{self.guild_id}/channels":
                return httpx.Response(200, json=list(self.channels))
            if p == f"/api/v10/guilds/{self.guild_id}/members":
                after_m = request.url.params.get("after")
                if not after_m:
                    return httpx.Response(200, json=list(self.members))
                return httpx.Response(200, json=[])
            if p == f"/api/v10/guilds/{self.guild_id}/threads/active":
                return httpx.Response(200, json={"threads": list(self.active_threads), "has_more": False})
            if p.endswith("/threads/archived/public"):
                cid = p.split("/")[4]
                return httpx.Response(200, json={"threads": list(self.archived_public.get(cid, [])), "has_more": False})
            if p.endswith("/threads/archived/private"):
                cid = p.split("/")[4]
                return httpx.Response(200, json={"threads": list(self.archived_private.get(cid, [])), "has_more": False})
            if p.startswith("/api/v10/channels/") and p.endswith("/messages"):
                cid = p.split("/")[4]
                self.fetched_history_ids.append(cid)
                if cid in self.probe_status_by_channel_id and request.url.params.get("after") is None:
                    code = int(self.probe_status_by_channel_id[cid])
                    return httpx.Response(code, json={"message": f"Probe HTTP {code}"})
                if cid in self.forbidden_channel_ids and request.url.params.get("after") is not None:
                    return httpx.Response(403, json={"message": "Missing Access"})
                after_val = str(request.url.params.get("after") or "0")
                self.after_calls_by_channel.setdefault(cid, []).append(after_val)
                after_int = int(after_val) if after_val.isdigit() else 0
                raw_msgs = self.messages_by_channel.get(cid, [])
                filtered = [m for m in raw_msgs if int(m["id"]) > after_int]
                filtered.sort(key=lambda m: int(m["id"]), reverse=True)
                return httpx.Response(200, json=filtered)
            return httpx.Response(404, json={"message": "Not Found"})

        return httpx.MockTransport(_handler)


class TestPhase3SyncRefreshRolesAndEvents(unittest.TestCase):
    """Comprehensive tests for Phase 3 orchestrator, topology, refresh, and role-change rules."""

    CAT1 = "100000000000000001"
    CAT2 = "100000000000000002"
    CAT3 = "100000000000000003"
    CAT4 = "100000000000000004"
    CH1 = "200000000000000001"
    CH2 = "200000000000000002"
    CH3 = "200000000000000003"
    CH4 = "200000000000000004"
    TH1 = "300000000000000001"

    def tearDown(self):
        SceneManager.clear_cache()
        close_all_engines()

    def _msg(self, mid: str, offset_h: int, content: str, *, uid: str = "500000000000000001", uname: str = "WriterA", is_bot: bool = False) -> dict:
        return {
            "id": str(mid),
            "type": 0,
            "content": content,
            "timestamp": _phase3_ts(offset_h),
            "edited_timestamp": None,
            "pinned": False,
            "tts": False,
            "mention_everyone": False,
            "mentions": [],
            "mention_roles": [],
            "attachments": [],
            "embeds": [],
            "reactions": [],
            "author": {
                "id": str(uid),
                "username": uname,
                "global_name": uname,
                "bot": bool(is_bot),
            },
        }

    def test_cli_flags_archive_stub_and_resume_restores_active_sync_mode(self):
        from backup_server import _parse_cli_args, backup_server
        from db import status_service
        from db.config_service import save_backup_config_dict
        import utils.exceptions as exc

        ns_def = _parse_cli_args([])
        self.assertFalse(ns_def.human_friendly_paths)
        self.assertTrue(ns_def.discover_all_threads)
        self.assertFalse(ns_def.archive)

        ns_flags = _parse_cli_args(["--human-friendly-paths", "--no-discover-all-threads", "--archive"])
        self.assertTrue(ns_flags.human_friendly_paths)
        self.assertFalse(ns_flags.discover_all_threads)
        self.assertTrue(ns_flags.archive)

        srv = _MutablePhase3MockGuild()
        srv.channels = [
            {"id": self.CAT1, "type": 4, "name": "Roleplay", "position": 0},
            {"id": self.CH1, "type": 0, "parent_id": self.CAT1, "name": "chan-a", "position": 0, "last_message_id": _phase3_sf(10)},
            {"id": self.CH2, "type": 0, "parent_id": self.CAT1, "name": "chan-b", "position": 1, "last_message_id": _phase3_sf(11)},
        ]
        srv.messages_by_channel = {
            self.CH1: [self._msg(_phase3_sf(10), 10, "Alpha: hello")],
            self.CH2: [self._msg(_phase3_sf(11), 11, "Beta: world")],
        }

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "777000301"
                bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
                Path(bpath).mkdir(parents=True, exist_ok=True)
                cfg = {
                    "admin": {
                        "serverId": srv.guild_id,
                        "serverName": srv.guild_name,
                        "backupName": "Phase3Resume",
                        "storageMode": "backupless",
                        "keepMode": True,
                        "categoriesToKeep": [self.CAT1],
                        "categoriesToIgnore": [],
                        "chatroomCategories": [],
                        "eventCategories": [],
                        "verbosity": {"info": False, "debug": False, "console": False, "log": False, "debugFiles": False},
                    }
                }
                save_backup_config_dict(backup_id=bid, backup_path=bpath, config_data=cfg, create_db_if_missing=True)

                # 1. Offline mode rejects both sync and --archive cleanly without Discord API calls
                status_service.update_backup_storage_mode(bid, bpath, "offline")
                with use_socket_free_asyncio():
                    with self.assertRaises(exc.BackupError):
                        backup_server(
                            backup_id=bid,
                            backup_path=bpath,
                            token="test-bot-token",
                            transport=srv.make_transport(),
                            archive=True,
                        )
                status_service.update_backup_storage_mode(bid, bpath, "backupless")

                # 2. Pause rescan_discord=True after 1st channel commits
                stop_ev = threading.Event()
                with use_socket_free_asyncio():
                    res_pause = backup_server(
                        backup_id=bid,
                        backup_path=bpath,
                        token="test-bot-token",
                        transport=srv.make_transport(),
                        rescan_discord=True,
                        stop_event=stop_ev,
                        on_channel_committed=lambda _item, done, _tot: stop_ev.set() if done >= 1 else None,
                    )
                self.assertEqual(res_pause["status"], "paused")
                self.assertEqual(status_service.get_active_sync_mode(bid, bpath), "refresh_discord")

                # 3. Resume WITHOUT rescan_discord=True must restore refresh_discord mode seamlessly
                srv.after_calls_by_channel.clear()
                with use_socket_free_asyncio():
                    res_resumed = backup_server(
                        backup_id=bid,
                        backup_path=bpath,
                        token="test-bot-token",
                        transport=srv.make_transport(),
                        resume=True,
                        rescan_discord=False,
                    )
                self.assertEqual(res_resumed["status"], "idle")
                self.assertIsNone(status_service.get_active_sync_mode(bid, bpath))
                remaining_fetched = {cid: calls for cid, calls in srv.after_calls_by_channel.items() if calls}
                self.assertEqual(len(remaining_fetched), 1)
                for calls in remaining_fetched.values():
                    self.assertEqual(calls[0], "0")

                # 4. Manual cancel clears active_sync_mode
                status_service.set_active_sync_mode(bid, bpath, "refresh_discord")
                status_service.fail_running_steps(bid, bpath, error="Sync canceled by user")
                self.assertIsNone(status_service.get_active_sync_mode(bid, bpath))
            finally:
                close_all_engines()

    def test_archive_safe_refresh_preserves_deleted_msgs_and_idempotent_seen_counts(self):
        from backup_server import backup_server
        from db.config_service import save_backup_config_dict

        srv = _MutablePhase3MockGuild()
        m1 = _phase3_sf(1, 1)
        m2 = _phase3_sf(2, 2)
        m_arch = _phase3_sf(3, 3)
        srv.channels = [
            {"id": self.CAT1, "type": 4, "name": "Roleplay", "position": 0},
            {"id": self.CH1, "type": 0, "parent_id": self.CAT1, "name": "tavern", "position": 0, "last_message_id": m2},
        ]
        srv.messages_by_channel = {
            self.CH1: [
                self._msg(m1, 1, "One", uid="600000000000000001", uname="Alice"),
                self._msg(m2, 2, "Two", uid="600000000000000001", uname="Alice"),
            ],
        }
        srv.members = [
            {"user": {"id": "600000000000000001", "username": "Alice", "global_name": "Alice", "bot": False}, "nick": None},
        ]

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "777000302"
                bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
                Path(bpath).mkdir(parents=True, exist_ok=True)
                save_backup_config_dict(
                    backup_id=bid,
                    backup_path=bpath,
                    config_data={
                        "admin": {
                            "serverId": srv.guild_id,
                            "serverName": srv.guild_name,
                            "backupName": "Phase3Refresh",
                            "storageMode": "full",
                            "keepMode": True,
                            "categoriesToKeep": [self.CAT1],
                            "categoriesToIgnore": [],
                            "chatroomCategories": [],
                            "eventCategories": [],
                            "verbosity": {"info": False, "debug": False, "console": False, "log": False, "debugFiles": False},
                        }
                    },
                    create_db_if_missing=True,
                )

                with use_socket_free_asyncio():
                    backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())

                # Inject an archived message AND delete previously-synced m2 on Discord
                chan_json = Path(bpath) / "Data" / f"{self.CH1}.json"
                payload = json.loads(chan_json.read_text(encoding="utf-8"))
                payload["messages"].append(
                    {
                        "id": str(m_arch),
                        "type": "Default",
                        "timestamp": _phase3_ts(3),
                        "content": "Previously archived message",
                        "author": {"id": "600000000000000001", "name": "Alice", "isBot": False},
                    }
                )
                chan_json.write_text(json.dumps(payload), encoding="utf-8")
                srv.messages_by_channel[self.CH1] = [srv.messages_by_channel[self.CH1][0]]

                # Run Full History Refresh TWICE -> archived m_arch & Discord-deleted m2 stay with
                # is_deleted=True in JSON AND SkeletonFlags.IS_DELETED in skeletons.sqlite,
                # while SeenDiscordUserModel.message_count stays exact & idempotent (2, NOT 4 or 6)
                for _ in range(2):
                    with use_socket_free_asyncio():
                        res = backup_server(
                            backup_id=bid,
                            backup_path=bpath,
                            token="test-bot-token",
                            transport=srv.make_transport(),
                            rescan_discord=True,
                        )
                    self.assertEqual(res["status"], "idle")

                refreshed_msgs = {str(m["id"]): m for m in json.loads(chan_json.read_text(encoding="utf-8"))["messages"]}
                self.assertIn(m1, refreshed_msgs)
                self.assertFalse(refreshed_msgs[m1].get("is_deleted", False))
                self.assertIn(m2, refreshed_msgs)
                self.assertTrue(refreshed_msgs[m2].get("is_deleted", False))
                self.assertIn(m_arch, refreshed_msgs)
                self.assertTrue(refreshed_msgs[m_arch].get("is_deleted", False))

                with skeleton_db_session(backup_id=bid, backup_path=bpath) as sk_sess:
                    sk_m1 = sk_sess.query(MessageSkeletonModel).filter_by(channel_discord_id=int(self.CH1), message_id=int(m1)).one()
                    sk_m2 = sk_sess.query(MessageSkeletonModel).filter_by(channel_discord_id=int(self.CH1), message_id=int(m2)).one()
                    self.assertEqual(int(sk_m1.flags) & int(SkeletonFlags.IS_DELETED), 0)
                    self.assertNotEqual(int(sk_m2.flags) & int(SkeletonFlags.IS_DELETED), 0)

                with db_session(backup_id=bid, backup_path=bpath) as session:
                    alice = session.query(SeenDiscordUserModel).filter_by(backup_id=bid, discord_user_id="600000000000000001").one()
                    self.assertEqual(alice.message_count, 2)
            finally:
                close_all_engines()

    def test_excluded_move_unselected_live_updates_and_legacy_events_migration(self):
        from backup_server import backup_server
        from db.config_service import load_backup_config_dict, save_backup_config_dict

        srv = _MutablePhase3MockGuild()
        m1 = _phase3_sf(1)
        m2 = _phase3_sf(2)
        m3 = _phase3_sf(3)
        srv.channels = [
            {"id": self.CAT1, "type": 4, "name": "KeepRP", "position": 0},
            {"id": self.CAT2, "type": 4, "name": "ExtraRP", "position": 1},
            {"id": self.CAT3, "type": 4, "name": "EventFest", "position": 2},
            {"id": self.CAT4, "type": 4, "name": "NeverSyncedCat", "position": 3},
            {"id": self.CH1, "type": 0, "parent_id": self.CAT1, "name": "movable", "position": 0, "last_message_id": m1},
            {"id": self.CH2, "type": 0, "parent_id": self.CAT2, "name": "extra-ch", "position": 0, "last_message_id": m2},
            {"id": self.CH3, "type": 0, "parent_id": self.CAT3, "name": "carnival", "position": 0, "last_message_id": m3},
        ]
        srv.active_threads = [
            {"id": self.TH1, "type": 11, "parent_id": self.CH1, "name": "movable-th", "last_message_id": m1, "thread_metadata": {"archived": False}},
        ]
        srv.messages_by_channel = {
            self.CH1: [self._msg(m1, 1, "Hero: start", uid="1", uname="Hero", is_bot=True)],
            self.CH2: [self._msg(m2, 2, "Extra: line", uid="2", uname="Extra", is_bot=True)],
            self.CH3: [self._msg(m3, 3, "Carnival: line", uid="3", uname="Carnival", is_bot=True)],
            self.TH1: [self._msg(m1, 1, "Thread post", uid="1", uname="Hero", is_bot=True)],
        }

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "777000303"
                bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
                Path(bpath).mkdir(parents=True, exist_ok=True)
                save_backup_config_dict(
                    backup_id=bid,
                    backup_path=bpath,
                    config_data={
                        "admin": {
                            "serverId": srv.guild_id,
                            "serverName": srv.guild_name,
                            "backupName": "Phase3Moves",
                            "storageMode": "backupless",
                            "keepMode": True,
                            "categoriesToKeep": [self.CAT1, self.CAT2, self.CAT3],
                            "categoriesToIgnore": [],
                            "chatroomCategories": [],
                            "eventCategories": [self.CAT3],
                            "verbosity": {"info": False, "debug": False, "console": False, "log": False, "debugFiles": False},
                        }
                    },
                    create_db_if_missing=True,
                )

                with use_socket_free_asyncio():
                    backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())

                # Unselect CAT2 and CAT3; move CH1 into NeverSyncedCat (CAT4); rename/reorder CH2 and CH3
                cfg = load_backup_config_dict(backup_id=bid, backup_path=bpath)
                cfg["admin"]["categoriesToKeep"] = [self.CAT1]
                save_backup_config_dict(backup_id=bid, backup_path=bpath, config_data=cfg)

                for ch in srv.channels:
                    if ch["id"] == self.CH1:
                        ch["parent_id"] = self.CAT4
                    elif ch["id"] == self.CH2:
                        ch["name"] = "extra-renamed"
                        ch["position"] = 5
                    elif ch["id"] == self.CH3:
                        ch["name"] = "carnival-renamed-on-discord"
                        ch["position"] = 4

                srv.fetched_history_ids.clear()
                with use_socket_free_asyncio():
                    backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())

                self.assertNotIn(self.CH1, srv.fetched_history_ids)
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    cat_keep = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CAT1).one()
                    c1 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH1).one()
                    t1 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.TH1).one()
                    c2 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH2).one()
                    c3 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH3).one()
                    self.assertTrue(c1.is_excluded_move)
                    self.assertFalse(c1.is_deleted)
                    self.assertEqual(c1.parent_pk, cat_keep.pk)
                    self.assertTrue(t1.is_excluded_move)
                    # A5: Unselected live rename/position updates (preserving event-1 slot on Event channel)
                    self.assertEqual(c2.name, "extra-renamed")
                    self.assertEqual(c3.name, "event-1")

                # Move CH1 into previously-synced unselected CAT2 -> clears is_excluded_move and updates parent_pk
                for ch in srv.channels:
                    if ch["id"] == self.CH1:
                        ch["parent_id"] = self.CAT2
                with use_socket_free_asyncio():
                    backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    cat_extra = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CAT2).one()
                    c1 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH1).one()
                    t1 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.TH1).one()
                    self.assertFalse(c1.is_excluded_move)
                    self.assertEqual(c1.parent_pk, cat_extra.pk)
                    self.assertFalse(t1.is_excluded_move)

                # F1: Live legacy events_category migration -> real GuildCategory + empty events_category deletion
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    legacy_cat = ChannelModel(
                        backup_id=bid,
                        discord_id="events_category",
                        type="GuildCategory",
                        parent_pk=None,
                        name="Events",
                        position=99,
                        path="Events",
                        is_deleted=False,
                        sync_status="synced",
                    )
                    session.add(legacy_cat)
                    session.flush()
                    c3 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH3).one()
                    c3.parent_pk = legacy_cat.pk
                    session.query(SceneModel).filter_by(backup_id=bid, channel_pk=c3.pk).update(
                        {"category_pk": legacy_cat.pk}, synchronize_session="fetch"
                    )
                with use_socket_free_asyncio():
                    backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    self.assertIsNone(
                        session.query(ChannelModel).filter_by(backup_id=bid, discord_id="events_category").first(),
                        "Empty legacy events_category must be deleted after all live children migrate",
                    )
                    cat_ev = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CAT3).one()
                    c3 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH3).one()
                    self.assertEqual(c3.parent_pk, cat_ev.pk)
                    self.assertEqual(c3.name, "event-1")
                    self.assertGreater(session.query(SceneModel).filter_by(backup_id=bid, channel_pk=c3.pk).count(), 0)
            finally:
                close_all_engines()

    def test_deleted_event_preservation_across_sync_refresh_and_offline_reindex(self):
        from backup_server import backup_server
        from db.config_service import save_backup_config_dict
        from index_scenes import index_scenes

        srv = _MutablePhase3MockGuild()
        m1 = _phase3_sf(1)
        m2 = _phase3_sf(2)
        srv.channels = [
            {"id": self.CAT3, "type": 4, "name": "Festivals", "position": 0},
            {"id": self.CH3, "type": 0, "parent_id": self.CAT3, "name": "opening-night", "position": 0, "last_message_id": m1},
            {"id": self.CH4, "type": 0, "parent_id": self.CAT3, "name": "midnight-ball", "position": 1, "last_message_id": m2},
        ]
        srv.messages_by_channel = {
            self.CH3: [self._msg(m1, 1, "Opening speech", uid="1", uname="Host", is_bot=True)],
            self.CH4: [self._msg(m2, 2, "Dance starts", uid="1", uname="Host", is_bot=True)],
        }

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "777000304"
                bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
                Path(bpath).mkdir(parents=True, exist_ok=True)
                save_backup_config_dict(
                    backup_id=bid,
                    backup_path=bpath,
                    config_data={
                        "admin": {
                            "serverId": srv.guild_id,
                            "serverName": srv.guild_name,
                            "backupName": "Phase3DelEvents",
                            "storageMode": "backupless",
                            "keepMode": True,
                            "categoriesToKeep": [self.CAT3],
                            "categoriesToIgnore": [],
                            "chatroomCategories": [],
                            "eventCategories": [self.CAT3],
                            "verbosity": {"info": False, "debug": False, "console": False, "log": False, "debugFiles": False},
                        }
                    },
                    create_db_if_missing=True,
                )

                with use_socket_free_asyncio():
                    backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())

                # Delete channel CH4 on Discord
                srv.channels = [c for c in srv.channels if c["id"] != self.CH4]

                for op_name in ("sync_updates", "refresh_discord", "offline_reindex"):
                    if op_name == "sync_updates":
                        with use_socket_free_asyncio():
                            backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport(), rescan_discord=False)
                    elif op_name == "refresh_discord":
                        with use_socket_free_asyncio():
                            backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport(), rescan_discord=True)
                    else:
                        ctx = BackupContext.create(backup_id=bid, backup_path=bpath)
                        with BackupContext.activate(context=ctx):
                            index_scenes(backup_id=bid, backup_path=bpath, rescan_json=False)

                    with db_session(backup_id=bid, backup_path=bpath) as session:
                        ch4 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH4).one()
                        self.assertTrue(ch4.is_deleted, f"{op_name}: deleted event channel must remain is_deleted=True")
                        ev_segs = session.query(SceneModel).filter_by(backup_id=bid, channel_pk=ch4.pk, kind=SceneKind.EVENT.value).count()
                        self.assertGreater(ev_segs, 0, f"{op_name}: deleted event channel segments must stay preserved (A1/A2)")
                        self.assertGreaterEqual(session.query(EventModel).filter_by(backup_id=bid).count(), 1)
            finally:
                close_all_engines()

    def test_role_transitions_quiet_unselected_full_autoflag_and_backupless_note(self):
        from backup_server import backup_server
        from db.config_service import load_backup_config_dict, save_backup_config_dict
        from db.models import FlaggedKind, IssueKind, IssueReason, IssueResolution

        def _setup_role_guild(storage_mode: str, bid: str, tmp_dir: str):
            srv = _MutablePhase3MockGuild(guild_name=f"RoleGuild_{storage_mode}")
            m0 = _phase3_sf(1, 1)
            m1 = _phase3_sf(2, 2)
            m2 = _phase3_sf(26, 3)
            m3 = _phase3_sf(27, 4)
            mc1 = _phase3_sf(2, 5)
            mc2 = _phase3_sf(3, 6)
            srv.channels = [
                {"id": self.CAT1, "type": 4, "name": "CatOne", "position": 0},
                {"id": self.CAT2, "type": 4, "name": "CatTwo", "position": 1},
                {"id": self.CH1, "type": 0, "parent_id": self.CAT1, "name": "quiet-rp", "position": 0, "last_message_id": m3},
                {"id": self.CH2, "type": 0, "parent_id": self.CAT2, "name": "lounge", "position": 0, "last_message_id": mc2},
            ]
            srv.messages_by_channel = {
                self.CH1: [
                    self._msg(m0, 1, "Hero enters.", uid="1", uname="Hero", is_bot=True),
                    self._msg(m1, 2, "Hero settles in.", uid="1", uname="Hero", is_bot=True),
                    self._msg(m2, 26, "Hero returns next day.", uid="1", uname="Hero", is_bot=True),
                    self._msg(m3, 27, "Hero continues scene.", uid="1", uname="Hero", is_bot=True),
                ],
                self.CH2: [
                    self._msg(mc1, 2, "Actor enters.", uid="2", uname="Actor", is_bot=True),
                    self._msg(mc2, 3, '"This is an RP line sent without tupper"\nAnd a second line.', uid="500000000000000001", uname="HumanWriter", is_bot=False),
                ],
            }
            bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
            Path(bpath).mkdir(parents=True, exist_ok=True)
            save_backup_config_dict(
                backup_id=bid,
                backup_path=bpath,
                config_data={
                    "admin": {
                        "serverId": srv.guild_id,
                        "serverName": srv.guild_name,
                        "backupName": f"Role_{bid}",
                        "storageMode": storage_mode,
                        "keepMode": True,
                        "categoriesToKeep": [self.CAT1, self.CAT2],
                        "categoriesToIgnore": [],
                        "chatroomCategories": [self.CAT2],
                        "eventCategories": [],
                        "verbosity": {"info": True, "debug": False, "console": False, "log": False, "debugFiles": False},
                    }
                },
                create_db_if_missing=True,
            )
            return srv, bpath, m0, m1, m2, m3

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                # --- Case A: Full mode role transitions + quiet channel re-index + C1/C2/C4 ---
                srv_f, bpath_f, _m0, m1, m2, _m3 = _setup_role_guild("full", "777000305", tmp_dir)
                with use_socket_free_asyncio():
                    backup_server(backup_id="777000305", backup_path=bpath_f, token="test-bot-token", transport=srv_f.make_transport())

                with db_session(backup_id="777000305", backup_path=bpath_f) as session:
                    ch1 = session.query(ChannelModel).filter_by(backup_id="777000305", discord_id=self.CH1).one()
                    ch2 = session.query(ChannelModel).filter_by(backup_id="777000305", discord_id=self.CH2).one()
                    self.assertEqual(ch1.indexed_kind, SceneKind.SCENE.value)
                    self.assertEqual(ch2.indexed_kind, SceneKind.SESSION.value)
                    ch1_scenes = session.query(SceneModel).filter_by(backup_id="777000305", channel_pk=ch1.pk).all()
                    self.assertGreaterEqual(len(ch1_scenes), 1)
                    now_dt = datetime.now(timezone.utc)
                    ch1.last_synced_at = now_dt
                    session.add_all([
                        SceneIssueModel(
                            backup_id="777000305",
                            scene_pk=ch1_scenes[0].pk,
                            next_scene_pk=ch1_scenes[1].pk if len(ch1_scenes) > 1 else None,
                            candidate_message_id=str(m2),
                            kind=IssueKind.AUTO_SPLIT.value,
                            reason=IssueReason.ROSTER_CHANGE.value,
                            resolution=IssueResolution.MERGED.value,
                            created_at=now_dt,
                            resolved_at=now_dt,
                        ),
                        SceneIssueModel(
                            backup_id="777000305",
                            scene_pk=ch1_scenes[0].pk,
                            candidate_message_id=str(m1),
                            kind=IssueKind.AUTO_SPLIT.value,
                            reason=IssueReason.ROSTER_CHANGE.value,
                            resolution=None,
                            created_at=now_dt,
                            resolved_at=None,
                        ),
                        FlaggedMessageModel(
                            backup_id="777000305",
                            channel_pk=ch1.pk,
                            message_id=str(m1),
                            kind=FlaggedKind.FAILED_TUPPER.value,
                            content="auto",
                            author={"id": "1", "name": "Hero"},
                            flagged_at=now_dt,
                            resolved_at=None,
                        ),
                        FlaggedMessageModel(
                            backup_id="777000305",
                            channel_pk=ch1.pk,
                            message_id=str(m2),
                            kind=FlaggedKind.MANUAL.value,
                            content="manual",
                            author={"id": "1", "name": "Hero"},
                            flagged_at=now_dt,
                            resolved_at=None,
                        ),
                    ])

                # Switch CAT1 -> chatroom (leaving ZERO RP categories -> C2 must leave 0 SCENE rows)
                cfg_f = load_backup_config_dict(backup_id="777000305", backup_path=bpath_f)
                cfg_f["admin"]["chatroomCategories"] = [self.CAT1, self.CAT2]
                save_backup_config_dict(backup_id="777000305", backup_path=bpath_f, config_data=cfg_f)

                srv_f.fetched_history_ids.clear()
                with use_socket_free_asyncio():
                    backup_server(backup_id="777000305", backup_path=bpath_f, token="test-bot-token", transport=srv_f.make_transport())

                self.assertNotIn(self.CH1, srv_f.fetched_history_ids)
                with db_session(backup_id="777000305", backup_path=bpath_f) as session:
                    self.assertEqual(session.query(SceneModel).filter_by(backup_id="777000305", kind=SceneKind.SCENE.value).count(), 0)
                    ch1 = session.query(ChannelModel).filter_by(backup_id="777000305", discord_id=self.CH1).one()
                    self.assertEqual(ch1.indexed_kind, SceneKind.SESSION.value)
                    ch1_sessions = session.query(SceneModel).filter_by(backup_id="777000305", channel_pk=ch1.pk, kind=SceneKind.SESSION.value).all()
                    self.assertEqual(len(ch1_sessions), 1, "Resolved 'merged' issue at m2 must keep session merged across 24h gap (C1)")
                    merged_iss = session.query(SceneIssueModel).filter_by(backup_id="777000305", candidate_message_id=str(m2)).one()
                    self.assertEqual(merged_iss.reason, IssueReason.MANUAL.value)
                    self.assertIsNone(session.query(SceneIssueModel).filter_by(backup_id="777000305", candidate_message_id=str(m1)).first())
                    self.assertIsNone(session.query(FlaggedMessageModel).filter_by(backup_id="777000305", channel_pk=ch1.pk, message_id=str(m1)).first())
                    self.assertIsNotNone(session.query(FlaggedMessageModel).filter_by(backup_id="777000305", channel_pk=ch1.pk, message_id=str(m2)).one())

                # Unselect CAT2 and reclassify CAT2 -> RP in full mode -> auto-flags historical msg from Data/<path>
                cfg_f["admin"]["categoriesToKeep"] = [self.CAT1]
                cfg_f["admin"]["chatroomCategories"] = [self.CAT1]
                save_backup_config_dict(backup_id="777000305", backup_path=bpath_f, config_data=cfg_f)
                with use_socket_free_asyncio():
                    backup_server(backup_id="777000305", backup_path=bpath_f, token="test-bot-token", transport=srv_f.make_transport())
                with db_session(backup_id="777000305", backup_path=bpath_f) as session:
                    ch2 = session.query(ChannelModel).filter_by(backup_id="777000305", discord_id=self.CH2).one()
                    self.assertEqual(ch2.indexed_kind, SceneKind.SCENE.value)
                    self.assertGreater(session.query(SceneModel).filter_by(backup_id="777000305", channel_pk=ch2.pk, kind=SceneKind.SCENE.value).count(), 0)
                    self.assertGreater(session.query(FlaggedMessageModel).filter_by(backup_id="777000305", channel_pk=ch2.pk).count(), 0)

                # Switch CAT2 -> Event -> cleans RP scenes and builds Event segments
                cfg_f["admin"]["eventCategories"] = [self.CAT2]
                save_backup_config_dict(backup_id="777000305", backup_path=bpath_f, config_data=cfg_f)
                with use_socket_free_asyncio():
                    backup_server(backup_id="777000305", backup_path=bpath_f, token="test-bot-token", transport=srv_f.make_transport())
                with db_session(backup_id="777000305", backup_path=bpath_f) as session:
                    ch2 = session.query(ChannelModel).filter_by(backup_id="777000305", discord_id=self.CH2).one()
                    self.assertEqual(ch2.indexed_kind, SceneKind.EVENT.value)
                    self.assertEqual(session.query(SceneModel).filter_by(backup_id="777000305", channel_pk=ch2.pk, kind=SceneKind.SCENE.value).count(), 0)
                    self.assertGreater(session.query(SceneModel).filter_by(backup_id="777000305", channel_pk=ch2.pk, kind=SceneKind.EVENT.value).count(), 0)

                # --- Case B: Backupless mode Chatroom -> RP logs Full History Refresh info note ---
                from unittest.mock import patch
                import utils.tricks as t_mod

                srv_b, bpath_b, _bm0, _bm1, _bm2, _bm3 = _setup_role_guild("backupless", "777000306", tmp_dir)
                with use_socket_free_asyncio():
                    backup_server(backup_id="777000306", backup_path=bpath_b, token="test-bot-token", transport=srv_b.make_transport())
                cfg_b = load_backup_config_dict(backup_id="777000306", backup_path=bpath_b)
                cfg_b["admin"]["chatroomCategories"] = []
                save_backup_config_dict(backup_id="777000306", backup_path=bpath_b, config_data=cfg_b)

                logged_msgs = []
                orig_log = t_mod.log

                def _capture_log(level, msg, *args, **kwargs):
                    logged_msgs.append((level, str(msg)))
                    return orig_log(level, msg, *args, **kwargs)

                with patch.object(t_mod, "log", side_effect=_capture_log):
                    with use_socket_free_asyncio():
                        backup_server(backup_id="777000306", backup_path=bpath_b, token="test-bot-token", transport=srv_b.make_transport())
                self.assertTrue(
                    any("run Full History Refresh" in msg for _lvl, msg in logged_msgs),
                    f"Expected backupless Full History Refresh recommendation log, got: {logged_msgs}",
                )
            finally:
                close_all_engines()

    def test_event_to_rp_and_chatroom_and_unselected_event_slot_collision(self):
        from backup_server import backup_server
        from db.config_service import load_backup_config_dict, save_backup_config_dict

        srv = _MutablePhase3MockGuild()
        m1 = _phase3_sf(1, 1)
        m2 = _phase3_sf(2, 2)
        m3 = _phase3_sf(3, 3)
        srv.channels = [
            {"id": self.CAT1, "type": 4, "name": "EvCatOne", "position": 0},
            {"id": self.CAT2, "type": 4, "name": "EvCatTwo", "position": 1},
            {"id": self.CAT3, "type": 4, "name": "NonEvRP", "position": 2},
            {"id": self.CH1, "type": 0, "parent_id": self.CAT1, "name": "summer-gala", "position": 0, "last_message_id": m1},
            {"id": self.CH2, "type": 0, "parent_id": self.CAT2, "name": "autumn-ball", "position": 0, "last_message_id": m2},
            {"id": self.CH3, "type": 0, "parent_id": self.CAT3, "name": "event-1", "position": 0, "last_message_id": m3},
        ]
        srv.messages_by_channel = {
            self.CH1: [self._msg(m1, 1, "Hero: opens summer gala.", uid="1", uname="Hero", is_bot=True)],
            self.CH2: [self._msg(m2, 2, "Hero: opens autumn ball.", uid="1", uname="Hero", is_bot=True)],
            self.CH3: [self._msg(m3, 3, "Hero: non-event channel literally named event-1.", uid="1", uname="Hero", is_bot=True)],
        }

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "777000307"
                bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
                Path(bpath).mkdir(parents=True, exist_ok=True)
                save_backup_config_dict(
                    backup_id=bid,
                    backup_path=bpath,
                    config_data={
                        "admin": {
                            "serverId": srv.guild_id,
                            "serverName": srv.guild_name,
                            "backupName": "EvSlotCollisionAndRoleExit",
                            "storageMode": "backupless",
                            "keepMode": True,
                            "categoriesToKeep": [self.CAT1, self.CAT2, self.CAT3],
                            "categoriesToIgnore": [],
                            "chatroomCategories": [],
                            "eventCategories": [self.CAT1, self.CAT2],
                            "verbosity": {"info": False, "debug": False, "console": False, "log": False, "debugFiles": False},
                        }
                    },
                    create_db_if_missing=True,
                )

                with use_socket_free_asyncio():
                    backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())

                with db_session(backup_id=bid, backup_path=bpath) as session:
                    c1 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH1).one()
                    c2 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH2).one()
                    c3 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH3).one()
                    self.assertEqual(c1.name, "event-1")
                    self.assertEqual(c2.name, "event-2")
                    self.assertEqual(c3.name, "event-1")
                    self.assertEqual(c3.indexed_kind, SceneKind.SCENE.value)

                # 1. Unselect ALL categories, move CH3 (RP literally named "event-1") into unselected EvCatOne (CAT1)
                #    -> CH3 must NOT collide with event-1; it must receive event-3!
                cfg = load_backup_config_dict(backup_id=bid, backup_path=bpath)
                cfg["admin"]["categoriesToKeep"] = []
                save_backup_config_dict(backup_id=bid, backup_path=bpath, config_data=cfg)
                for ch in srv.channels:
                    if ch["id"] == self.CH3:
                        ch["parent_id"] = self.CAT1

                with use_socket_free_asyncio():
                    backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())

                with db_session(backup_id=bid, backup_path=bpath) as session:
                    c1 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH1).one()
                    c2 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH2).one()
                    c3 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH3).one()
                    self.assertEqual(c1.name, "event-1")
                    self.assertEqual(c2.name, "event-2")
                    self.assertEqual(c3.name, "event-3")
                    self.assertEqual(c3.indexed_kind, SceneKind.EVENT.value)

                # 2. Exit Events on Sync Updates (`event -> RP` on unselected CAT1, `event -> chatroom` on quiet selected CAT2)
                cfg["admin"]["categoriesToKeep"] = [self.CAT2]
                cfg["admin"]["eventCategories"] = []
                cfg["admin"]["chatroomCategories"] = [self.CAT2]
                save_backup_config_dict(backup_id=bid, backup_path=bpath, config_data=cfg)

                srv.fetched_history_ids.clear()
                with use_socket_free_asyncio():
                    backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())

                # Quiet CAT2 (CH2) skipped Discord fetch yet switched cleanly event -> chatroom!
                self.assertNotIn(self.CH2, srv.fetched_history_ids)
                self.assertNotIn(self.CH1, srv.fetched_history_ids)
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    self.assertEqual(session.query(EventModel).filter_by(backup_id=bid).count(), 0)
                    self.assertEqual(session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.EVENT.value).count(), 0)
                    c1 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH1).one()
                    c2 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH2).one()
                    self.assertEqual(c1.name, "summer-gala")
                    self.assertEqual(c2.name, "autumn-ball")
                    self.assertEqual(c1.indexed_kind, SceneKind.SCENE.value)
                    self.assertEqual(c2.indexed_kind, SceneKind.SESSION.value)
                    self.assertGreater(session.query(SceneModel).filter_by(backup_id=bid, channel_pk=c1.pk, kind=SceneKind.SCENE.value).count(), 0)
                    self.assertGreater(session.query(SceneModel).filter_by(backup_id=bid, channel_pk=c2.pk, kind=SceneKind.SESSION.value).count(), 0)
            finally:
                close_all_engines()

    def test_channel_access_403_during_role_changes_keeps_local_reindexing_consistent(self):
        from backup_server import backup_server
        from db.config_service import load_backup_config_dict, save_backup_config_dict

        srv = _MutablePhase3MockGuild()
        m1 = _phase3_sf(1, 1)
        m2 = _phase3_sf(2, 2)
        srv.channels = [
            {"id": self.CAT1, "type": 4, "name": "CatLocked", "position": 0},
            {"id": self.CH1, "type": 0, "parent_id": self.CAT1, "name": "locked-ch", "position": 0, "last_message_id": m1},
        ]
        srv.messages_by_channel = {
            self.CH1: [self._msg(m1, 1, "Hero: initial scene.", uid="1", uname="Hero", is_bot=True)],
        }

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "777000308"
                bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
                Path(bpath).mkdir(parents=True, exist_ok=True)
                save_backup_config_dict(
                    backup_id=bid,
                    backup_path=bpath,
                    config_data={
                        "admin": {
                            "serverId": srv.guild_id,
                            "serverName": srv.guild_name,
                            "backupName": "AccessDeniedRoleChanges",
                            "storageMode": "backupless",
                            "keepMode": True,
                            "categoriesToKeep": [self.CAT1],
                            "categoriesToIgnore": [],
                            "chatroomCategories": [],
                            "eventCategories": [],
                            "verbosity": {"info": False, "debug": False, "console": False, "log": False, "debugFiles": False},
                        }
                    },
                    create_db_if_missing=True,
                )

                with use_socket_free_asyncio():
                    backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())

                # Simulate new Discord activity + 403 error on CH1 so fetch fails during every subsequent transition
                for ch in srv.channels:
                    if ch["id"] == self.CH1:
                        ch["last_message_id"] = m2
                srv.messages_by_channel[self.CH1].append(
                    self._msg(m2, 2, "Hero: inaccessible message.", uid="1", uname="Hero", is_bot=True)
                )
                srv.forbidden_channel_ids = {self.CH1}

                # 1. RP -> Event while CH1 returns 403
                cfg = load_backup_config_dict(backup_id=bid, backup_path=bpath)
                cfg["admin"]["eventCategories"] = [self.CAT1]
                save_backup_config_dict(backup_id=bid, backup_path=bpath, config_data=cfg)
                with use_socket_free_asyncio():
                    backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    c1 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH1).one()
                    self.assertEqual(c1.sync_status, "error")
                    self.assertEqual(c1.indexed_kind, SceneKind.EVENT.value)
                    self.assertEqual(session.query(SceneModel).filter_by(backup_id=bid, channel_pk=c1.pk, kind=SceneKind.SCENE.value).count(), 0)
                    self.assertGreater(session.query(SceneModel).filter_by(backup_id=bid, channel_pk=c1.pk, kind=SceneKind.EVENT.value).count(), 0)

                # 2. Event -> RP while CH1 returns 403
                cfg["admin"]["eventCategories"] = []
                save_backup_config_dict(backup_id=bid, backup_path=bpath, config_data=cfg)
                with use_socket_free_asyncio():
                    backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    c1 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH1).one()
                    self.assertEqual(c1.indexed_kind, SceneKind.SCENE.value)
                    self.assertEqual(session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.EVENT.value).count(), 0)
                    self.assertGreater(session.query(SceneModel).filter_by(backup_id=bid, channel_pk=c1.pk, kind=SceneKind.SCENE.value).count(), 0)

                # 3. RP -> Chatroom while CH1 returns 403
                cfg["admin"]["chatroomCategories"] = [self.CAT1]
                save_backup_config_dict(backup_id=bid, backup_path=bpath, config_data=cfg)
                with use_socket_free_asyncio():
                    backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    c1 = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH1).one()
                    self.assertEqual(c1.indexed_kind, SceneKind.SESSION.value)
                    self.assertEqual(session.query(SceneModel).filter_by(backup_id=bid, kind=SceneKind.SCENE.value).count(), 0)
                    self.assertGreater(session.query(SceneModel).filter_by(backup_id=bid, channel_pk=c1.pk, kind=SceneKind.SESSION.value).count(), 0)
            finally:
                close_all_engines()


class TestPhase4ArchiveAndOfflineScanner(unittest.TestCase):
    """Tests Phase 4 --archive flows (backupless/full -> offline), offline rejection, and local DCE JSON scanner."""

    CAT1 = "100000000000000011"
    CAT2 = "100000000000000012"
    CAT_EV = "100000000000000013"
    CAT_CHAT = "100000000000000014"
    CH1 = "200000000000000011"
    CH2 = "200000000000000012"
    CH_UNSEL = "200000000000000013"
    CH_DEL = "200000000000000014"
    TH_UNSEL = "300000000000000011"

    def _msg(self, mid: str, day: int, content: str, uid: str = "500000000000000001", uname: str = "WriterA", is_bot: bool = False) -> dict:
        ts = (datetime(2024, 2, 1, 12, 0, tzinfo=timezone.utc) + timedelta(days=day)).isoformat()
        return {
            "id": str(mid),
            "type": 0,
            "content": content,
            "timestamp": ts,
            "edited_timestamp": None,
            "pinned": False,
            "mentions": [],
            "attachments": [],
            "embeds": [],
            "author": {
                "id": str(uid),
                "username": uname,
                "global_name": uname,
                "bot": bool(is_bot),
            },
        }

    def test_archive_backupless_downloads_all_live_selected_and_unselected_and_supports_pause_resume_and_403(self):
        from backup_server import backup_server
        from db import status_service
        from db.config_service import load_backup_config_dict, save_backup_config_dict
        from db.models import StorageMode

        srv = _MutablePhase3MockGuild()
        m1 = _phase3_sf(1, 1)
        m2 = _phase3_sf(2, 2)
        m3 = _phase3_sf(3, 3)
        m4 = _phase3_sf(4, 4)
        m_th = _phase3_sf(5, 5)
        srv.channels = [
            {"id": self.CAT1, "type": 4, "name": "RP Primary", "position": 0},
            {"id": self.CAT2, "type": 4, "name": "RP Secondary", "position": 1},
            {"id": self.CH1, "type": 0, "parent_id": self.CAT1, "name": "ch-sel", "position": 0, "last_message_id": m1},
            {"id": self.CH2, "type": 0, "parent_id": self.CAT1, "name": "ch-sel-2", "position": 1, "last_message_id": m2},
            {"id": self.CH_UNSEL, "type": 0, "parent_id": self.CAT2, "name": "ch-unsel", "position": 0, "last_message_id": m3},
            {"id": self.CH_DEL, "type": 0, "parent_id": self.CAT1, "name": "ch-del", "position": 2, "last_message_id": m4},
        ]
        srv.active_threads = [
            {"id": self.TH_UNSEL, "type": 11, "parent_id": self.CH_UNSEL, "name": "unsel-thread", "last_message_id": m_th, "thread_metadata": {"archived": False}},
        ]
        srv.messages_by_channel = {
            self.CH1: [self._msg(m1, 1, "Hero: scene in selected 1", uid="1", uname="Hero", is_bot=True)],
            self.CH2: [self._msg(m2, 2, "Hero: scene in selected 2", uid="1", uname="Hero", is_bot=True)],
            self.CH_UNSEL: [self._msg(m3, 3, "Hero: scene in unselected", uid="1", uname="Hero", is_bot=True)],
            self.CH_DEL: [self._msg(m4, 4, "Hero: soon deleted", uid="1", uname="Hero", is_bot=True)],
            self.TH_UNSEL: [self._msg(m_th, 5, "Hero: thread under unselected", uid="1", uname="Hero", is_bot=True)],
        }

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "777000401"
                bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
                Path(bpath).mkdir(parents=True, exist_ok=True)
                save_backup_config_dict(
                    backup_id=bid,
                    backup_path=bpath,
                    config_data={
                        "admin": {
                            "serverId": srv.guild_id,
                            "serverName": srv.guild_name,
                            "backupName": "ArchiveBackupless",
                            "storageMode": "backupless",
                            "keepMode": True,
                            "categoriesToKeep": [self.CAT1, self.CAT2],
                            "categoriesToIgnore": [],
                            "chatroomCategories": [],
                            "eventCategories": [],
                            "verbosity": {"info": False, "debug": False, "console": False, "log": False, "debugFiles": False},
                        }
                    },
                    create_db_if_missing=True,
                )

                # Initial backupless sync across both categories
                with use_socket_free_asyncio():
                    backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())
                self.assertFalse((Path(bpath) / "Data").exists())

                # Unselect CAT2 in keepMode and delete CH_DEL on Discord
                cfg = load_backup_config_dict(backup_id=bid, backup_path=bpath)
                cfg["admin"]["categoriesToKeep"] = [self.CAT1]
                save_backup_config_dict(backup_id=bid, backup_path=bpath, config_data=cfg)
                srv.channels = [ch for ch in srv.channels if ch["id"] != self.CH_DEL]

                # Archive attempt 1: CH2 returns 403 -> must fail cleanly, keep storage_mode="backupless", active_sync_mode="archive"
                srv.forbidden_channel_ids = {self.CH2}
                with use_socket_free_asyncio():
                    res_err = backup_server(
                        backup_id=bid,
                        backup_path=bpath,
                        token="test-bot-token",
                        transport=srv.make_transport(),
                        archive=True,
                    )
                self.assertEqual(res_err["status"], "failed")
                self.assertEqual(res_err["storage_mode"], "backupless")
                self.assertEqual(status_service.get_active_sync_mode(bid, bpath), "archive")
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    b_row = session.query(BackupModel).filter_by(backup_id=bid).one()
                    self.assertEqual(b_row.storage_mode, StorageMode.BACKUPLESS.value)
                    self.assertEqual(b_row.sync_status, "failed")
                    ch2_row = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH2).one()
                    self.assertEqual(ch2_row.sync_status, "error")

                # Fix 403, then pause after 1st remaining channel commits, then resume via resume=True alone
                srv.forbidden_channel_ids.clear()
                stop_ev = threading.Event()
                # Reset CH2/CH_UNSEL pending via pause on fresh archive
                with use_socket_free_asyncio():
                    res_pause = backup_server(
                        backup_id=bid,
                        backup_path=bpath,
                        token="test-bot-token",
                        transport=srv.make_transport(),
                        archive=True,
                        stop_event=stop_ev,
                        on_channel_committed=lambda _item, done, _tot: stop_ev.set() if done >= 1 else None,
                    )
                self.assertEqual(res_pause["status"], "paused")
                self.assertEqual(status_service.get_active_sync_mode(bid, bpath), "archive")
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    b_row = session.query(BackupModel).filter_by(backup_id=bid).one()
                    self.assertEqual(b_row.storage_mode, StorageMode.BACKUPLESS.value)

                # Resume without passing archive=True -> restores active_sync_mode="archive" & finishes!
                srv.after_calls_by_channel.clear()
                with use_socket_free_asyncio():
                    res_done = backup_server(
                        backup_id=bid,
                        backup_path=bpath,
                        token="test-bot-token",
                        transport=srv.make_transport(),
                        resume=True,
                    )
                self.assertEqual(res_done["status"], "idle")
                self.assertEqual(res_done["storage_mode"], "offline")
                self.assertIsNone(status_service.get_active_sync_mode(bid, bpath))

                # Selected + unselected live channels/threads must have Data/*.json, deleted channel must NOT!
                data_dir = Path(bpath) / "Data"
                for live_id in (self.CH1, self.CH2, self.CH_UNSEL, self.TH_UNSEL):
                    json_file = data_dir / f"{live_id}.json"
                    self.assertTrue(json_file.is_file(), f"Missing archived JSON for live channel {live_id}")
                    payload = json.loads(json_file.read_text(encoding="utf-8"))
                    self.assertEqual(len(payload.get("messages", [])), 1)
                self.assertFalse((data_dir / f"{self.CH_DEL}.json").exists(), "Deleted channel must stay skeleton-only")

                # Subsequent sync on offline backup must reject cleanly with zero Discord calls
                srv.fetched_history_ids.clear()
                with use_socket_free_asyncio():
                    with self.assertRaises(exc.BackupError):
                        backup_server(
                            backup_id=bid,
                            backup_path=bpath,
                            token="test-bot-token",
                            transport=srv.make_transport(),
                        )
                self.assertEqual(srv.fetched_history_ids, [])
            finally:
                close_all_engines()

    def test_archive_full_final_sync_commits_offline_only_on_clean_completion(self):
        from backup_server import backup_server
        from db import status_service
        from db.config_service import save_backup_config_dict

        srv = _MutablePhase3MockGuild()
        m1 = _phase3_sf(1, 1)
        m2 = _phase3_sf(2, 2)
        srv.channels = [
            {"id": self.CAT1, "type": 4, "name": "FullCat", "position": 0},
            {"id": self.CH1, "type": 0, "parent_id": self.CAT1, "name": "full-ch", "position": 0, "last_message_id": m1},
        ]
        srv.messages_by_channel = {
            self.CH1: [self._msg(m1, 1, "Hero: initial full msg", uid="1", uname="Hero", is_bot=True)],
        }

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "777000402"
                bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
                Path(bpath).mkdir(parents=True, exist_ok=True)
                save_backup_config_dict(
                    backup_id=bid,
                    backup_path=bpath,
                    config_data={
                        "admin": {
                            "serverId": srv.guild_id,
                            "serverName": srv.guild_name,
                            "backupName": "ArchiveFull",
                            "storageMode": "full",
                            "keepMode": True,
                            "categoriesToKeep": [self.CAT1],
                            "categoriesToIgnore": [],
                            "chatroomCategories": [],
                            "eventCategories": [],
                            "verbosity": {"info": False, "debug": False, "console": False, "log": False, "debugFiles": False},
                        }
                    },
                    create_db_if_missing=True,
                )

                with use_socket_free_asyncio():
                    backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())

                # Add a new Discord message, simulate 403 first -> stays "full"
                srv.channels[1]["last_message_id"] = m2
                srv.messages_by_channel[self.CH1].append(
                    self._msg(m2, 2, "Hero: final update msg", uid="1", uname="Hero", is_bot=True)
                )
                srv.forbidden_channel_ids = {self.CH1}
                with use_socket_free_asyncio():
                    res_fail = backup_server(
                        backup_id=bid,
                        backup_path=bpath,
                        token="test-bot-token",
                        transport=srv.make_transport(),
                        archive=True,
                    )
                self.assertEqual(res_fail["status"], "failed")
                self.assertEqual(res_fail["storage_mode"], "full")
                self.assertEqual(status_service.get_active_sync_mode(bid, bpath), "archive")

                # Fix 403 and resume -> downloads m2 and commits "offline"
                srv.forbidden_channel_ids.clear()
                with use_socket_free_asyncio():
                    res_ok = backup_server(
                        backup_id=bid,
                        backup_path=bpath,
                        token="test-bot-token",
                        transport=srv.make_transport(),
                        resume=True,
                    )
                self.assertEqual(res_ok["status"], "idle")
                self.assertEqual(res_ok["storage_mode"], "offline")
                self.assertIsNone(status_service.get_active_sync_mode(bid, bpath))
                payload = json.loads((Path(bpath) / "Data" / f"{self.CH1}.json").read_text(encoding="utf-8"))
                self.assertEqual(len(payload["messages"]), 2)
            finally:
                close_all_engines()

    def test_offline_service_archive_immediate_and_scan_local_json_folder_to_db(self):
        from db.offline_service import archive_backup_immediate, scan_local_json_folder_to_db
        from db.config_service import save_backup_config_dict
        from db.models import StorageMode

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                # 1. Test archive_backup_immediate
                bid_imm = "777000403"
                bpath_imm = (Path(tmp_dir) / "Backups" / "ImmArchive").as_posix()
                Path(bpath_imm).mkdir(parents=True, exist_ok=True)
                save_backup_config_dict(
                    backup_id=bid_imm,
                    backup_path=bpath_imm,
                    config_data={"admin": {"serverId": "857848490683269161", "storageMode": "full"}},
                    create_db_if_missing=True,
                )
                with db_session(backup_id=bid_imm, backup_path=bpath_imm) as session:
                    b = session.query(BackupModel).filter_by(backup_id=bid_imm).one()
                    b.active_sync_mode = "incremental"
                    b.sync_status = "paused"

                imm_res = archive_backup_immediate(bid_imm, bpath_imm)
                self.assertEqual(imm_res["previous_storage_mode"], "full")
                self.assertEqual(imm_res["storage_mode"], "offline")
                with db_session(backup_id=bid_imm, backup_path=bpath_imm) as session:
                    b = session.query(BackupModel).filter_by(backup_id=bid_imm).one()
                    self.assertEqual(b.storage_mode, StorageMode.OFFLINE.value)
                    self.assertIsNone(b.active_sync_mode)
                    self.assertEqual(b.sync_status, "idle")
                with self.assertRaises(ValueError):
                    archive_backup_immediate(bid_imm, bpath_imm)

                # 2. Test scan_local_json_folder_to_db (E5) with RP, Chatroom, Event, Forum+Thread,
                #    missing categoryId / category / parent_did hierarchy edge cases, and _scenes skip
                bid_scan = "777000404"
                bpath_scan = Path(tmp_dir) / "Backups" / "LocalScan"
                data_dir = bpath_scan / "Data"
                (data_dir / "1# Roleplay" / "Threads").mkdir(parents=True, exist_ok=True)
                (data_dir / "2# Group Chats").mkdir(parents=True, exist_ok=True)
                (data_dir / "3# Events").mkdir(parents=True, exist_ok=True)
                (data_dir / "4# Forums" / "1# lore-forum").mkdir(parents=True, exist_ok=True)
                (data_dir / "4# Forums" / "2# sib-forum").mkdir(parents=True, exist_ok=True)
                (data_dir / "5# FolderOnly").mkdir(parents=True, exist_ok=True)

                def _dce_doc(cid: str, ctype: str, cat_id, cat_name: str, cname: str, msgs: list) -> str:
                    return json.dumps({
                        "guild": {"id": "857848490683269161", "name": "Scanned Offline Guild"},
                        "channel": {"id": cid, "type": ctype, "categoryId": cat_id, "category": cat_name, "name": cname, "topic": None},
                        "messages": msgs,
                    })

                def _dce_msg(mid: str, day: int, content: str, uid: str, uname: str, is_bot: bool) -> dict:
                    return {
                        "id": mid,
                        "type": "Default",
                        "timestamp": (datetime(2024, 3, 1, 10, 0, tzinfo=timezone.utc) + timedelta(hours=day)).isoformat(),
                        "content": content,
                        "author": {"id": uid, "name": uname, "nickname": uname, "isBot": is_bot},
                        "mentions": [],
                    }

                (data_dir / "1# Roleplay" / "1# tavern.json").write_text(
                    _dce_doc("400001", "GuildTextChat", "300001", "Roleplay", "tavern", [
                        _dce_msg(_phase3_sf(10, 1), 1, "Elise enters the tavern.", "1020068778626789457", "Elise", True),
                        _dce_msg(_phase3_sf(10, 2), 2, "OOC comment", "900000000000000001", "PlayerOne", False),
                        _dce_msg(_phase3_sf(10, 3), 3, "`end`", "900000000000000001", "PlayerOne", False),
                    ]),
                    encoding="utf-8",
                )
                # Sibling non-thread missing categoryId but naming "Roleplay" -> must merge into 300001
                (data_dir / "1# Roleplay" / "2# inn.json").write_text(
                    _dce_doc("400006", "GuildTextChat", None, "Roleplay", "inn", [
                        _dce_msg(_phase3_sf(15, 1), 1, "Elise rents a room.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "1# Roleplay" / "Threads" / "1-1# backroom.json").write_text(
                    _dce_doc("400002", "GuildPublicThread", "400001", "tavern", "backroom", [
                        _dce_msg(_phase3_sf(11, 1), 1, "Elise checks the backroom.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "2# Group Chats" / "1# ooc-lounge.json").write_text(
                    _dce_doc("400003", "GuildTextChat", "300002", "Group Chats", "ooc-lounge", [
                        _dce_msg(_phase3_sf(12, 1), 1, "Hey everyone!", "900000000000000001", "PlayerOne", False),
                        _dce_msg(_phase3_sf(12, 2), 2, "Hi PlayerOne!", "900000000000000011", "TupperAlpha", True),
                        _dce_msg(_phase3_sf(12, 3), 3, "Welcome to the lounge!", "900000000000000012", "TupperBeta", True),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "3# Events" / "1# gala.json").write_text(
                    _dce_doc("400004", "GuildTextChat", "300003", "Events", "gala", [
                        _dce_msg(_phase3_sf(13, 1), 1, "Elise arrives at the gala.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "4# Forums" / "1# lore-forum" / "1-1# lore-post.json").write_text(
                    _dce_doc("400005", "GuildPublicThread", "400099", "lore-forum", "lore-post", [
                        _dce_msg(_phase3_sf(14, 1), 1, "Elise reads ancient lore.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                # Sibling forum threads both missing parent_did -> must share ONE GuildForum parent
                (data_dir / "4# Forums" / "2# sib-forum" / "2-1# sib-post-1.json").write_text(
                    _dce_doc("400009", "GuildPublicThread", None, "", "sib-post-1", [
                        _dce_msg(_phase3_sf(18, 1), 1, "Elise opens sibling post 1.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "4# Forums" / "2# sib-forum" / "2-2# sib-post-2.json").write_text(
                    _dce_doc("400010", "GuildPublicThread", None, "", "sib-post-2", [
                        _dce_msg(_phase3_sf(19, 1), 1, "Elise opens sibling post 2.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                # Non-threads missing both categoryId and category -> must synthesize one "FolderOnly" category from rel_parts[0]
                (data_dir / "5# FolderOnly" / "1# plaza.json").write_text(
                    _dce_doc("400007", "GuildTextChat", None, "", "plaza", [
                        _dce_msg(_phase3_sf(16, 1), 1, "Elise visits the plaza.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "5# FolderOnly" / "2# market.json").write_text(
                    _dce_doc("400008", "GuildTextChat", None, "", "market", [
                        _dce_msg(_phase3_sf(17, 1), 1, "Elise visits the market.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                # Files that MUST be skipped cleanly
                (data_dir / "1# Roleplay" / "_scenes.json").write_text("[]", encoding="utf-8")
                (data_dir / "1# Roleplay" / "1# tavern_scenes.json").write_text("[]", encoding="utf-8")

                # Pre-configure chatroom/event categories AND stale metadata via backup_config.json
                # (Fix 5 must preserve caller backup_name, scanned server_id/server_name, and rel path)
                (bpath_scan / "backup_config.json").write_text(
                    json.dumps({
                        "admin": {
                            "backupName": "StaleJsonBackupName",
                            "serverId": "111111111111111111",
                            "serverName": "StaleJsonServerName",
                            "path": "Backups/StalePath",
                            "storageMode": "full",
                            "chatroomCategories": ["300002"],
                            "eventCategories": ["300003"],
                        }
                    }),
                    encoding="utf-8",
                )

                scan_res = scan_local_json_folder_to_db(bid_scan, bpath_scan.as_posix(), backup_name="My Offline Archive")
                self.assertEqual(scan_res["storage_mode"], "offline")
                self.assertEqual(scan_res["files_scanned"], 10)
                self.assertEqual(scan_res["scenes_count"], 8)  # tavern + inn + backroom + lore-post + 2 sib-posts + plaza + market
                self.assertEqual(scan_res["sessions_count"], 1)  # ooc-lounge
                self.assertEqual(scan_res["events_count"], 1)  # gala

                with db_session(backup_id=bid_scan, backup_path=bpath_scan.as_posix()) as session:
                    b = session.query(BackupModel).filter_by(backup_id=bid_scan).one()
                    self.assertEqual(b.storage_mode, "offline")
                    self.assertIsNone(b.active_sync_mode)
                    self.assertEqual(b.backup_name, "My Offline Archive")
                    self.assertEqual(b.server_id, "857848490683269161")
                    self.assertEqual(b.server_name, "Scanned Offline Guild")
                    self.assertEqual(b.path, "Backups/LocalScan")
                    # Roleplay must not be duplicated; inn merges under 300001
                    rp_cats = session.query(ChannelModel).filter_by(backup_id=bid_scan, type="GuildCategory", name="Roleplay").all()
                    self.assertEqual(len(rp_cats), 1)
                    self.assertEqual(rp_cats[0].discord_id, "300001")
                    inn_ch = session.query(ChannelModel).filter_by(backup_id=bid_scan, discord_id="400006").one()
                    self.assertEqual(inn_ch.parent_pk, rp_cats[0].pk)
                    # FolderOnly synthesized from rel_parts[0], no Uncategorized ("0") category
                    self.assertIsNone(session.query(ChannelModel).filter_by(backup_id=bid_scan, discord_id="0").first())
                    folder_cats = session.query(ChannelModel).filter_by(backup_id=bid_scan, type="GuildCategory", name="FolderOnly").all()
                    self.assertEqual(len(folder_cats), 1)
                    self.assertEqual(folder_cats[0].path, "5# FolderOnly")
                    plaza_ch = session.query(ChannelModel).filter_by(backup_id=bid_scan, discord_id="400007").one()
                    market_ch = session.query(ChannelModel).filter_by(backup_id=bid_scan, discord_id="400008").one()
                    self.assertEqual(plaza_ch.parent_pk, folder_cats[0].pk)
                    self.assertEqual(market_ch.parent_pk, folder_cats[0].pk)
                    # Sibling forum threads missing parent_did share one GuildForum parent
                    sib1 = session.query(ChannelModel).filter_by(backup_id=bid_scan, discord_id="400009").one()
                    sib2 = session.query(ChannelModel).filter_by(backup_id=bid_scan, discord_id="400010").one()
                    self.assertEqual(sib1.parent_pk, sib2.parent_pk)
                    sib_forum = session.query(ChannelModel).filter_by(pk=sib1.parent_pk).one()
                    self.assertEqual(sib_forum.type, "GuildForum")
                    self.assertEqual(sib_forum.name, "sib-forum")
                    self.assertEqual(sib_forum.path, "4# Forums/2# sib-forum")
                    forum = session.query(ChannelModel).filter_by(backup_id=bid_scan, discord_id="400099").one()
                    self.assertEqual(forum.type, "GuildForum")
                    th = session.query(ChannelModel).filter_by(backup_id=bid_scan, discord_id="400005").one()
                    self.assertEqual(th.type, "GuildPublicThread")
                    self.assertEqual(th.parent_pk, forum.pk)
                    tav = session.query(ChannelModel).filter_by(backup_id=bid_scan, discord_id="400001").one()
                    self.assertEqual(tav.path, "1# Roleplay/1# tavern.json")
                    self.assertEqual(tav.indexed_kind, SceneKind.SCENE.value)
                    chat = session.query(ChannelModel).filter_by(backup_id=bid_scan, discord_id="400003").one()
                    self.assertEqual(chat.indexed_kind, SceneKind.SESSION.value)
                    ev_ch = session.query(ChannelModel).filter_by(backup_id=bid_scan, discord_id="400004").one()
                    self.assertEqual(ev_ch.indexed_kind, SceneKind.EVENT.value)
                    seen = session.query(SeenDiscordUserModel).filter_by(backup_id=bid_scan, discord_user_id="900000000000000001").one()
                    self.assertEqual(seen.message_count, 3)

                # Invalid Discord ID in DCE JSON must be rejected with ValueError
                bad_dir = Path(tmp_dir) / "Backups" / "BadIdScan"
                (bad_dir / "Data").mkdir(parents=True, exist_ok=True)
                (bad_dir / "Data" / "bad.json").write_text(
                    _dce_doc("../evil", "GuildTextChat", "300001", "Cat", "bad", []),
                    encoding="utf-8",
                )
                with self.assertRaises(ValueError):
                    scan_local_json_folder_to_db("777000405", bad_dir.as_posix())
            finally:
                close_all_engines()

    def test_archive_full_403_404_on_probe_stays_full_and_marks_error(self):
        from backup_server import backup_server
        from db import status_service
        from db.config_service import save_backup_config_dict

        for probe_code in (403, 404):
            srv = _MutablePhase3MockGuild()
            m1 = _phase3_sf(1, 1)
            m2 = _phase3_sf(2, 2)
            srv.channels = [
                {"id": self.CAT1, "type": 4, "name": "FullCat", "position": 0},
                {"id": self.CH1, "type": 0, "parent_id": self.CAT1, "name": "full-probe-err", "position": 0, "last_message_id": m1},
            ]
            srv.messages_by_channel = {
                self.CH1: [self._msg(m1, 1, "Hero: initial full msg", uid="1", uname="Hero", is_bot=True)],
            }
            with tempfile.TemporaryDirectory() as tmp_dir:
                try:
                    bid = f"7770004{probe_code}"
                    bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
                    Path(bpath).mkdir(parents=True, exist_ok=True)
                    save_backup_config_dict(
                        backup_id=bid,
                        backup_path=bpath,
                        config_data={
                            "admin": {
                                "serverId": srv.guild_id,
                                "serverName": srv.guild_name,
                                "backupName": f"ArchiveFullProbe{probe_code}",
                                "storageMode": "full",
                                "keepMode": True,
                                "categoriesToKeep": [self.CAT1],
                                "categoriesToIgnore": [],
                                "chatroomCategories": [],
                                "eventCategories": [],
                                "verbosity": {"info": False, "debug": False, "console": False, "log": False, "debugFiles": False},
                            }
                        },
                        create_db_if_missing=True,
                    )
                    with use_socket_free_asyncio():
                        backup_server(backup_id=bid, backup_path=bpath, token="test-bot-token", transport=srv.make_transport())

                    # New message arrives and ?limit=1 probe itself returns 403/404 during full --archive
                    srv.channels[1]["last_message_id"] = m2
                    srv.messages_by_channel[self.CH1].append(
                        self._msg(m2, 2, "Hero: unreachable update", uid="1", uname="Hero", is_bot=True)
                    )
                    srv.probe_status_by_channel_id = {self.CH1: probe_code}

                    with use_socket_free_asyncio():
                        res = backup_server(
                            backup_id=bid,
                            backup_path=bpath,
                            token="test-bot-token",
                            transport=srv.make_transport(),
                            archive=True,
                        )

                    self.assertEqual(res["status"], "failed")
                    self.assertEqual(res["errors"], 1)
                    self.assertEqual(res["storage_mode"], "full")
                    self.assertEqual(status_service.get_active_sync_mode(bid, bpath), "archive")
                    with db_session(backup_id=bid, backup_path=bpath) as session:
                        b_row = session.query(BackupModel).filter_by(backup_id=bid).one()
                        self.assertEqual(b_row.storage_mode, "full")
                        self.assertEqual(b_row.sync_status, "failed")
                        ch_row = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH1).one()
                        self.assertEqual(ch_row.sync_status, "error")
                        self.assertIn(str(probe_code), str(ch_row.sync_error or ""))
                finally:
                    close_all_engines()

    def test_fetch_message_excerpt_offline_never_calls_discord_when_json_missing(self):
        from unittest.mock import patch
        import db.scene_service as scene_service
        from db.config_service import save_backup_config_dict

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "777000406"
                bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
                Path(bpath).mkdir(parents=True, exist_ok=True)
                save_backup_config_dict(
                    backup_id=bid,
                    backup_path=bpath,
                    config_data={
                        "admin": {
                            "serverId": "857848490683269161",
                            "backupName": "OfflineExcerptGuard",
                            "storageMode": "offline",
                        }
                    },
                    create_db_if_missing=True,
                )
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    cat = ChannelModel(
                        backup_id=bid,
                        discord_id=self.CAT1,
                        type="GuildCategory",
                        name="RP",
                        position=0,
                        path="1# RP",
                    )
                    session.add(cat)
                    session.flush()
                    ch = ChannelModel(
                        backup_id=bid,
                        discord_id=self.CH1,
                        type="GuildTextChat",
                        parent_pk=cat.pk,
                        name="deleted-or-freeze",
                        position=0,
                        path=f"{self.CH1}.json",
                        is_deleted=True,
                    )
                    session.add(ch)
                    session.flush()
                    ch_pk = ch.pk

                called = []

                def _fail_if_called(b_id, c_id, m_id):
                    called.append((b_id, c_id, m_id))
                    return "SHOULD_NOT_BE_CALLED"

                with patch.object(scene_service, "_EXTENSIBLE_EXCERPT_PROVIDER", side_effect=_fail_if_called):
                    with db_session(backup_id=bid, backup_path=bpath) as session:
                        ch_row = session.get(ChannelModel, ch_pk)
                        # Missing Data/<path> without session= arg (resolves via object_session / DB)
                        self.assertIsNone(
                            scene_service.fetch_message_excerpt(bid, bpath, ch_row, "9990001")
                        )
                        # Missing Data/<path> with explicit session= arg
                        self.assertIsNone(
                            scene_service.fetch_message_excerpt(bid, bpath, ch_row, "9990001", session=session)
                        )
                        # Cached flagged_content_map still resolves without calling Discord
                        self.assertEqual(
                            scene_service.fetch_message_excerpt(
                                bid,
                                bpath,
                                ch_row,
                                "9990002",
                                flagged_content_map={"9990002": "Cached excerpt"},
                            ),
                            "Cached excerpt",
                        )
                self.assertEqual(called, [])
            finally:
                close_all_engines()

    def test_paused_incremental_sync_does_not_skip_synced_channels_on_direct_archive_or_rescan(self):
        from backup_server import backup_server
        from db import status_service
        from db.config_service import save_backup_config_dict

        for target_op in ("archive", "rescan_discord"):
            srv = _MutablePhase3MockGuild()
            m1 = _phase3_sf(1, 1)
            m2 = _phase3_sf(2, 2)
            srv.channels = [
                {"id": self.CAT1, "type": 4, "name": "Roleplay", "position": 0},
                {"id": self.CH1, "type": 0, "parent_id": self.CAT1, "name": "chan-1", "position": 0, "last_message_id": m1},
                {"id": self.CH2, "type": 0, "parent_id": self.CAT1, "name": "chan-2", "position": 1, "last_message_id": m2},
            ]
            srv.messages_by_channel = {
                self.CH1: [self._msg(m1, 1, "Hero: msg one", uid="1", uname="Hero", is_bot=True)],
                self.CH2: [self._msg(m2, 2, "Hero: msg two", uid="1", uname="Hero", is_bot=True)],
            }
            with tempfile.TemporaryDirectory() as tmp_dir:
                try:
                    bid = "777000407" if target_op == "archive" else "777000408"
                    bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
                    Path(bpath).mkdir(parents=True, exist_ok=True)
                    save_backup_config_dict(
                        backup_id=bid,
                        backup_path=bpath,
                        config_data={
                            "admin": {
                                "serverId": srv.guild_id,
                                "serverName": srv.guild_name,
                                "backupName": f"PausedIncrTo_{target_op}",
                                "storageMode": "backupless",
                                "keepMode": True,
                                "categoriesToKeep": [self.CAT1],
                                "categoriesToIgnore": [],
                                "chatroomCategories": [],
                                "eventCategories": [],
                                "verbosity": {"info": False, "debug": False, "console": False, "log": False, "debugFiles": False},
                            }
                        },
                        create_db_if_missing=True,
                    )

                    # Pause mid-incremental sync after 1st channel commits
                    stop_ev = threading.Event()
                    with use_socket_free_asyncio():
                        res_pause = backup_server(
                            backup_id=bid,
                            backup_path=bpath,
                            token="test-bot-token",
                            transport=srv.make_transport(),
                            stop_event=stop_ev,
                            on_channel_committed=lambda _item, done, _tot: stop_ev.set() if done >= 1 else None,
                        )
                    self.assertEqual(res_pause["status"], "paused")
                    self.assertEqual(status_service.get_active_sync_mode(bid, bpath), "incremental")
                    with db_session(backup_id=bid, backup_path=bpath) as session:
                        synced_chs = session.query(ChannelModel).filter_by(
                            backup_id=bid, sync_status="synced"
                        ).filter(ChannelModel.type != "GuildCategory").all()
                        self.assertEqual(len(synced_chs), 1)

                    srv.after_calls_by_channel.clear()
                    with use_socket_free_asyncio():
                        res_next = backup_server(
                            backup_id=bid,
                            backup_path=bpath,
                            token="test-bot-token",
                            transport=srv.make_transport(),
                            archive=(target_op == "archive"),
                            rescan_discord=(target_op == "rescan_discord"),
                        )

                    self.assertEqual(res_next["status"], "idle")
                    self.assertEqual(res_next["skipped"], 0)
                    self.assertEqual(res_next["synced"], 2)
                    self.assertIn(self.CH1, srv.after_calls_by_channel)
                    self.assertIn(self.CH2, srv.after_calls_by_channel)
                    if target_op == "archive":
                        self.assertEqual(res_next["storage_mode"], "offline")
                        for cid in (self.CH1, self.CH2):
                            jf = Path(bpath) / "Data" / f"{cid}.json"
                            self.assertTrue(jf.is_file(), f"Synced channel {cid} must not be skipped on direct archive=True")
                            self.assertEqual(len(json.loads(jf.read_text(encoding="utf-8"))["messages"]), 1)
                finally:
                    close_all_engines()

    def test_immediate_cancel_drops_inflight_channel_and_single_message_resolves_roles(self):
        import asyncio
        import threading
        import time
        import httpx
        from backup_server import backup_server
        from db.config_service import save_backup_config_dict
        from db.models import BackupModel, ChannelModel
        from db.session import close_all_engines, db_session
        from discord_extractor import (
            _GUILD_ROLES_TTL_CACHE,
            _GUILD_ROLES_TTL_LOCK,
            fetch_message_content_sync,
        )

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "670000801"
                guild_id = "888888888888888881"
                user1 = "910000000000000001"
                role_id = "888777666555444333"
                bpath = (Path(tmp_dir) / f"backup_{bid}").as_posix()
                Path(bpath).mkdir(parents=True, exist_ok=True)
                save_backup_config_dict(
                    backup_id=bid,
                    backup_path=bpath,
                    config_data={
                        "admin": {
                            "serverId": guild_id,
                            "serverName": "MockGuild",
                            "backupName": "Phase8Fixes",
                            "storageMode": "backupless",
                            "keepMode": True,
                            "categoriesToKeep": [self.CAT1],
                            "categoriesToIgnore": [],
                            "chatroomCategories": [],
                            "eventCategories": [],
                            "verbosity": {"info": False, "debug": False, "console": False, "log": False, "debugFiles": False},
                        }
                    },
                )

                ch1_done = threading.Event()
                ch2_started = threading.Event()
                m1 = _phase3_sf(1, 1)
                m_omega = _phase3_sf(10, 99)
                ch1_msgs = [
                    {
                        "id": m1,
                        "channel_id": self.CH1,
                        "type": 0,
                        "timestamp": "2026-06-01T10:00:00+00:00",
                        "content": "First channel message",
                        "author": {"id": user1, "username": "alice_user", "global_name": "AliceDisplay", "bot": False},
                        "mentions": [],
                        "mention_roles": [],
                        "attachments": [],
                        "embeds": [],
                    }
                ]
                ch2_omega = [
                    {
                        "id": m_omega,
                        "channel_id": self.CH2,
                        "type": 0,
                        "timestamp": "2026-06-01T10:10:00+00:00",
                        "content": "Omega message",
                        "author": {"id": user1, "username": "alice_user", "global_name": "AliceDisplay", "bot": False},
                        "mentions": [],
                        "mention_roles": [],
                        "attachments": [],
                        "embeds": [],
                    }
                ]
                ch2_page1 = [dict(ch2_omega[0])]
                single_msg_raw = {
                    "id": _phase3_sf(15, 7),
                    "channel_id": self.CH1,
                    "type": 0,
                    "timestamp": "2026-06-01T10:15:00+00:00",
                    "content": f"Attention <@&{role_id}> in <#{self.CH2}> and <@{user1}>",
                    "author": {
                        "id": user1,
                        "username": "alice_user",
                        "global_name": "AliceDisplay",
                        "bot": False,
                    },
                    "mentions": [],
                    "mention_roles": [role_id],
                    "attachments": [],
                    "embeds": [],
                }

                async def handler(request: httpx.Request) -> httpx.Response:
                    path = request.url.path.rstrip("/")
                    if path.endswith("/users/@me"):
                        return httpx.Response(200, json={"id": "999", "username": "Bot", "bot": True})
                    if path.endswith(f"/guilds/{guild_id}"):
                        return httpx.Response(
                            200,
                            json={
                                "id": guild_id,
                                "name": "MockGuild",
                                "roles": [{"id": role_id, "name": "Storyteller", "color": 0x112233, "position": 5}],
                            },
                        )
                    if path.endswith(f"/guilds/{guild_id}/roles"):
                        return httpx.Response(
                            200,
                            json=[{"id": role_id, "name": "Storyteller", "color": 0x112233, "position": 5}],
                        )
                    if path.endswith(f"/guilds/{guild_id}/channels"):
                        return httpx.Response(
                            200,
                            json=[
                                {"id": self.CAT1, "type": 4, "name": "Roleplay", "position": 0},
                                {
                                    "id": self.CH1,
                                    "type": 0,
                                    "parent_id": self.CAT1,
                                    "name": "fast-chan",
                                    "position": 0,
                                    "last_message_id": m1,
                                },
                                {
                                    "id": self.CH2,
                                    "type": 0,
                                    "parent_id": self.CAT1,
                                    "name": "huge-chan",
                                    "position": 1,
                                    "last_message_id": m_omega,
                                },
                            ],
                        )
                    if path.endswith(f"/guilds/{guild_id}/threads/active"):
                        return httpx.Response(200, json={"threads": []})
                    if path.endswith(f"/guilds/{guild_id}/members"):
                        return httpx.Response(
                            200,
                            json=[
                                {
                                    "user": {
                                        "id": user1,
                                        "username": "alice_user",
                                        "global_name": "AliceDisplay",
                                        "bot": False,
                                    },
                                    "nick": "AliceNick",
                                    "roles": [role_id],
                                }
                            ],
                        )
                    if path.endswith(f"/channels/{self.CH1}/messages/{single_msg_raw['id']}"):
                        return httpx.Response(200, json=single_msg_raw)
                    if path.endswith(f"/channels/{self.CH1}/messages"):
                        return httpx.Response(200, json=ch1_msgs)
                    if path.endswith(f"/channels/{self.CH2}/messages"):
                        if request.url.params.get("limit") == "1":
                            ch2_started.set()
                            return httpx.Response(200, json=ch2_omega)
                        ch1_done.wait(timeout=2.0)
                        await asyncio.sleep(5.0)
                        return httpx.Response(200, json=ch2_page1)
                    return httpx.Response(200, json=[])

                transport = httpx.MockTransport(handler)
                stop_ev = threading.Event()
                result_box: Dict[str, Any] = {}

                def _on_commit(item, _done, _total):
                    if item.discord_id == self.CH1:
                        ch1_done.set()

                def _run():
                    with use_socket_free_asyncio():
                        result_box["res"] = backup_server(
                            backup_id=bid,
                            backup_path=bpath,
                            token="test-bot-token",
                            transport=transport,
                            stop_event=stop_ev,
                            on_channel_committed=_on_commit,
                        )

                th = threading.Thread(target=_run, daemon=True)
                th.start()
                self.assertTrue(ch1_done.wait(timeout=10.0))
                self.assertTrue(ch2_started.wait(timeout=10.0))
                t0 = time.monotonic()
                stop_ev.set()
                th.join(timeout=5.0)
                elapsed = time.monotonic() - t0
                self.assertFalse(th.is_alive(), "backup_server must pause immediately instead of waiting on slow channel pages")
                self.assertLess(elapsed, 2.5)
                self.assertEqual(result_box["res"]["status"], "paused")

                with db_session(backup_id=bid, backup_path=bpath) as session:
                    b_row = session.query(BackupModel).filter_by(backup_id=bid).first()
                    self.assertEqual(b_row.sync_status, "paused")
                    ch1_row = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH1).first()
                    ch2_row = session.query(ChannelModel).filter_by(backup_id=bid, discord_id=self.CH2).first()
                    self.assertEqual(ch1_row.sync_status, "synced")
                    self.assertEqual(ch2_row.sync_status, "pending")
                    self.assertIsNone(ch2_row.last_message_id)

                # Single-message role, channel & member resolution without explicit topology dicts
                with _GUILD_ROLES_TTL_LOCK:
                    _GUILD_ROLES_TTL_CACHE.clear()
                orig_get_backup_path = t.get_backup_path
                t.get_backup_path = lambda req_id: bpath if str(req_id) == bid else orig_get_backup_path(req_id)
                try:
                    content = fetch_message_content_sync(
                        bid,
                        self.CH1,
                        single_msg_raw["id"],
                        token="test-bot-token",
                        transport=transport,
                    )
                    self.assertIsNotNone(content)
                    self.assertIn("@Storyteller", content)
                    self.assertNotIn("@deleted-role", content)
                    self.assertIn("#huge-chan", content)
                    self.assertIn("@alice_user", content)
                finally:
                    t.get_backup_path = orig_get_backup_path
            finally:
                close_all_engines()


if __name__ == "__main__":
    unittest.main()
