import asyncio
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from unittest.mock import patch

# Ensure src and project root are in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
for p in (SRC_DIR.as_posix(), PROJECT_ROOT.as_posix()):
    if p not in sys.path:
        sys.path.insert(0, p)

import httpx  # noqa: E402
from tests.test_env import (  # noqa: E402
    skip_in_production_or_missing_fixture,
    use_socket_free_asyncio,
    virtual_discord_clock,
)

_virtual_clock_cm = None


def setUpModule():
    global _virtual_clock_cm
    _virtual_clock_cm = virtual_discord_clock()
    _virtual_clock_cm.__enter__()


def tearDownModule():
    global _virtual_clock_cm
    if _virtual_clock_cm is not None:
        _virtual_clock_cm.__exit__(None, None, None)
        _virtual_clock_cm = None
from tests.test_pipeline_sync import ElysiumMockDiscordServer  # noqa: E402

DATA_ROOT = Path(os.environ.get("SOCRATES_DATA_DIR") or PROJECT_ROOT.as_posix())

from backup_server import backup_server  # noqa: E402
from db.config_service import load_backup_config_dict, save_backup_config_dict  # noqa: E402
from db.models import (  # noqa: E402
    BackupModel,
    ChannelModel,
    SceneKind,
    SeenDiscordUserModel,
    StorageMode,
)
from db.offline_service import archive_backup_immediate, scan_local_json_folder_to_db  # noqa: E402
from db.session import close_all_engines, db_session  # noqa: E402
from discord_extractor import (  # noqa: E402
    DiscordExtractor,
    _GUILD_ROLES_TTL_CACHE,
    _GUILD_ROLES_TTL_LOCK,
    _parse_cli_args,
    extract_inline_emojis,
    fetch_message_content_sync,
    format_content,
    run_standalone_export,
    serialize_message,
)
from models import SceneManager  # noqa: E402
from models.backup_context import BackupContext  # noqa: E402
import utils.exceptions as exc  # noqa: E402
import utils.tricks as t  # noqa: E402


def _sf(offset_hours: int, seq: int = 1) -> str:
    """Builds a valid chronological Discord Snowflake anchored at 2024-01-01T00:00:00Z."""
    base_ms = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp() * 1000) + offset_hours * 3600 * 1000
    discord_ms = base_ms - 1420070400000
    return str((discord_ms << 22) | (seq & 0xFFF))


class TestDiscordExtractorUnitAndTelemetry(unittest.TestCase):
    """Unit & MockTransport tests for token fail-fast, 403/429 handling, telemetry, serialization, and role cache."""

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

    @skip_in_production_or_missing_fixture()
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
                    self.assertFalse(any("/channels" in r for r in mock_discord.requests_seen))
                    with db_session(backup_id=bid, backup_path=bpath) as session:
                        b_row = session.query(BackupModel).filter_by(backup_id=bid).first()
                        self.assertEqual(b_row.sync_status, "idle")
                finally:
                    close_all_engines()

    @skip_in_production_or_missing_fixture()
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

        emoji_src = "Visible <:grin:12345> ☀️ `ignored <:inCode:99999> 🔥` ```\n<:fenced:77777> ❄️\n``` \\:escaped:"
        emojis = extract_inline_emojis(emoji_src)
        emoji_names = [e["name"] for e in emojis]
        self.assertIn("grin", emoji_names)
        self.assertIn("☀️", emoji_names)
        self.assertNotIn("inCode", emoji_names)
        self.assertNotIn("fenced", emoji_names)
        self.assertNotIn("🔥", emoji_names)
        self.assertNotIn("❄️", emoji_names)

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

    @skip_in_production_or_missing_fixture()
    def test_rate_limit_and_retry_summary_telemetry(self):
        call_seq = []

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
                throttle_notice_single_s=5.0,
                throttle_notice_delta_s=15.0,
                throttle_notice_cooldown_s=15.0,
            ) as ext:
                await ext.verify_bot_token()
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
        self.assertEqual(len(logged_notices), 1)
        self.assertEqual(logged_notices[0][0], "warning")
        self.assertIn("[Throttle notice]", logged_notices[0][1])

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

    def test_single_message_role_hydration_and_cache(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "670000802"
                guild_id = "888888888888888881"
                cat_id = "100000000000000001"
                ch1_id = "200000000000000001"
                ch2_id = "200000000000000002"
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
                            "backupName": "RoleCacheTest",
                            "storageMode": "backupless",
                        }
                    },
                    create_db_if_missing=True,
                )
                with db_session(backup_id=bid, backup_path=bpath) as session:
                    cat = ChannelModel(backup_id=bid, discord_id=cat_id, type="GuildCategory", name="Roleplay", position=0, path="Roleplay")
                    session.add(cat)
                    session.flush()
                    session.add_all([
                        ChannelModel(backup_id=bid, discord_id=ch1_id, type="GuildTextChat", parent_pk=cat.pk, name="fast-chan", position=0, path="fast-chan.json"),
                        ChannelModel(backup_id=bid, discord_id=ch2_id, type="GuildTextChat", parent_pk=cat.pk, name="huge-chan", position=1, path="huge-chan.json"),
                        SeenDiscordUserModel(backup_id=bid, discord_user_id=user1, username="alice_user", global_name="AliceDisplay", is_current_member=True, message_count=1),
                    ])

                msg_id = _sf(15, 7)
                single_msg_raw = {
                    "id": msg_id,
                    "channel_id": ch1_id,
                    "type": 0,
                    "timestamp": "2026-06-01T10:15:00+00:00",
                    "content": f"Attention <@&{role_id}> in <#{ch2_id}> and <@{user1}>",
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

                roles_requests = []

                async def handler(request: httpx.Request) -> httpx.Response:
                    path = request.url.path.rstrip("/")
                    if path.endswith("/users/@me"):
                        return httpx.Response(200, json={"id": "999", "username": "Bot", "bot": True})
                    if path.endswith(f"/guilds/{guild_id}/roles"):
                        roles_requests.append(path)
                        return httpx.Response(
                            200,
                            json=[{"id": role_id, "name": "Storyteller", "color": 0x112233, "position": 5}],
                        )
                    if path.endswith(f"/channels/{ch1_id}/messages/{msg_id}"):
                        return httpx.Response(200, json=single_msg_raw)
                    return httpx.Response(404, json={"message": "Not Found"})

                transport = httpx.MockTransport(handler)
                with _GUILD_ROLES_TTL_LOCK:
                    _GUILD_ROLES_TTL_CACHE.clear()
                with patch("utils.tricks.get_backup_path", side_effect=lambda req_id: bpath):
                    content1 = fetch_message_content_sync(
                        bid,
                        ch1_id,
                        msg_id,
                        token="test-bot-token",
                        transport=transport,
                    )
                self.assertIsNotNone(content1)
                self.assertIn("@Storyteller", content1)
                self.assertNotIn("@deleted-role", content1)
                self.assertIn("#huge-chan", content1)
                self.assertIn("@alice_user", content1)
                self.assertEqual(len(roles_requests), 1)

                # Verify the 300s TTL cache activates when transport is None (live mode)
                async def _verify_ttl_cache():
                    async with DiscordExtractor(token="test-bot-token") as ext:
                        req_count = 0

                        async def fake_request_json(method, endpoint, **kwargs):
                            nonlocal req_count
                            req_count += 1
                            return [{"id": role_id, "name": "Storyteller", "color": 0x112233, "position": 5}]

                        with patch.object(ext, "_request_json", side_effect=fake_request_json):
                            r1 = await ext.fetch_guild_roles(guild_id)
                            r2 = await ext.fetch_guild_roles(guild_id)
                        self.assertEqual(r1[role_id]["name"], "Storyteller")
                        self.assertEqual(r1, r2)
                        self.assertEqual(req_count, 1, "Guild roles lookup must be cached for 300s across live calls")

                asyncio.run(_verify_ttl_cache())
            finally:
                close_all_engines()


class TestDiscordExtractorPathsEventsAndThreads(unittest.TestCase):
    """
    Tests for DiscordExtractor topology:
    - Flat `Data/<id>.json` default vs `--human-friendly-paths` + F2 legacy path preservation
    - Real GuildCategory parents with `event-1..N` slots across moves and deletions
    - `--discover-all-threads` (`A3` empty selected parent + unselected `<=2` probe vs `>2` archived fallback + 403/5xx safety)
    """

    def tearDown(self):
        SceneManager.clear_cache()
        close_all_engines()

    @skip_in_production_or_missing_fixture()
    def test_flat_vs_human_friendly_paths_and_legacy_f2_preservation(self):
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
                    "1019770957172326470",
                    "1008065547155558431",
                    "987749861963214878",
                }
                event_cats = ["1008065547155558431", "987749861963214878"]

                topo_flat = await ext.fetch_server_topology(
                    mock_discord.GUILD_ID,
                    categories_to_keep=keep_cats,
                    keep_mode=True,
                    event_categories=event_cats,
                    data_dir=data_dir,
                )
                topo_hf = await ext.fetch_server_topology(
                    mock_discord.GUILD_ID,
                    categories_to_keep=keep_cats,
                    keep_mode=True,
                    event_categories=event_cats,
                    human_friendly_paths=True,
                    data_dir=data_dir,
                )

                legacy_barside = data_dir / "14# The Twisted Viper Bar" / "1# barside.json"
                legacy_barside.parent.mkdir(parents=True, exist_ok=True)
                legacy_barside.write_text("{}", encoding="utf-8")

                outside_secret = data_dir.parent / "outside_secret.json"
                outside_secret.write_text("{}", encoding="utf-8")

                existing_map = {
                    "1013915163423932496": {"path": r"14# The Twisted Viper Bar\1# barside.json", "type": "GuildTextChat"},
                    "1019771259896205382": {"path": "14# The Twisted Viper Bar/2# back-of-bar.json", "type": "GuildTextChat"},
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
        guild_id = "810000000000000001"
        raw_channels = [
            {"id": "10001", "type": 4, "name": "Active Events", "position": 0},
            {"id": "10002", "type": 4, "name": "Event Storage", "position": 1},
            {"id": "10003", "type": 4, "name": "Roleplay", "position": 2},
            {"id": "20001", "type": 0, "parent_id": "10002", "name": "summer-gala", "position": 0, "last_message_id": "9001"},
            {"id": "20003", "type": 0, "parent_id": "10001", "name": "autumn-ball", "position": 0, "last_message_id": "9002"},
            {"id": "20004", "type": 0, "parent_id": "10001", "name": "winter-masquerade", "position": 1, "last_message_id": "9003"},
            {"id": "20005", "type": 0, "parent_id": "10002", "name": "archived-hunt", "position": 1, "last_message_id": "9004"},
            {"id": "20006", "type": 0, "parent_id": "10003", "name": "tavern", "position": 0, "last_message_id": "9005"},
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
            "20002": {"name": "event-2", "type": "GuildTextChat", "position": 2, "is_deleted": True},
            "20003": {"name": "event-3", "type": "GuildTextChat", "position": 1},
            "20007": {"name": "event-99", "type": "GuildTextChat", "position": 2, "indexed_kind": "scene"},
            "20008": {"name": "event-1", "type": "GuildTextChat", "position": 3, "indexed_kind": "session"},
            "30001": {"name": "Side Room A", "type": "GuildPublicThread", "position": 1, "parent_discord_id": "20003"},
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
        self.assertEqual(items_by_id["20001"].name, "event-1")
        self.assertEqual(items_by_id["20001"].category_discord_id, "10002")
        self.assertEqual(items_by_id["20001"].category_name, "Event Storage")
        self.assertTrue(items_by_id["20001"].is_event)

        self.assertEqual(items_by_id["20003"].name, "event-3")
        self.assertEqual(items_by_id["20003"].category_discord_id, "10001")
        self.assertTrue(items_by_id["20003"].is_event)

        self.assertEqual(items_by_id["20004"].name, "event-4")
        self.assertEqual(items_by_id["20004"].category_discord_id, "10001")
        self.assertTrue(items_by_id["20004"].is_event)
        self.assertEqual(items_by_id["20005"].name, "event-5")
        self.assertEqual(items_by_id["20005"].category_discord_id, "10002")
        self.assertTrue(items_by_id["20005"].is_event)

        self.assertEqual(items_by_id["20006"].name, "tavern")
        self.assertFalse(items_by_id["20006"].is_event)
        self.assertEqual(items_by_id["20007"].name, "event-99")
        self.assertFalse(items_by_id["20007"].is_event)
        self.assertEqual(items_by_id["20008"].name, "event-1")
        self.assertFalse(items_by_id["20008"].is_event)

        th1 = items_by_id["30001"]
        th3 = items_by_id["30003"]
        self.assertTrue(th1.is_thread and th1.is_event)
        self.assertEqual((th1.position, th1.parent_discord_id, th1.parent_name), (1, "20003", "event-3"))
        self.assertEqual((th1.category_discord_id, th1.category_name), ("10001", "Active Events"))
        self.assertTrue(th3.is_thread and th3.is_event)
        self.assertEqual((th3.position, th3.parent_discord_id, th3.parent_name), (3, "20003", "event-3"))
        self.assertEqual((th3.category_discord_id, th3.category_name), ("10001", "Active Events"))

    def test_discover_all_threads_selected_empty_and_unselected_probing(self):
        guild_id = "820000000000000001"
        raw_channels = [
            {"id": "5001", "type": 4, "name": "SelectedCat", "position": 0},
            {"id": "6001", "type": 4, "name": "UnselectedCat", "position": 1},
            {"id": "5101", "type": 0, "parent_id": "5001", "name": "empty-selected-parent", "position": 0, "last_message_id": None},
            {"id": "6101", "type": 0, "parent_id": "6001", "name": "unsel-small", "position": 0, "last_message_id": "9001"},
            {"id": "6102", "type": 0, "parent_id": "6001", "name": "unsel-500", "position": 1, "last_message_id": "9002"},
            {"id": "6103", "type": 0, "parent_id": "6001", "name": "unsel-large", "position": 2, "last_message_id": "9003"},
            {"id": "6104", "type": 0, "parent_id": "6001", "name": "unsel-large-403", "position": 3, "last_message_id": "9004"},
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
            if p == "/api/v10/channels/6202":
                return httpx.Response(404, json={"message": "Unknown Channel"})
            if p == "/api/v10/channels/6203":
                return httpx.Response(403, json={"message": "Missing Access"})
            if p == "/api/v10/channels/6204":
                return httpx.Response(500, json={"message": "Internal Server Error"})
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

        self.assertIn("5201", topo_on.channels_by_id)
        self.assertNotIn("5202", topo_on.channels_by_id)
        syncable_ids = {it.discord_id for it in topo_on.syncable_items}
        self.assertIn("5201", syncable_ids)

        self.assertIn("6201", topo_on.channels_by_id)
        self.assertIn("6301", topo_on.channels_by_id)
        self.assertNotIn("/api/v10/channels/6201", requests_seen)
        self.assertNotIn("/api/v10/channels/6301", requests_seen)

        self.assertIn("/api/v10/channels/6202", requests_seen)
        self.assertIn("/api/v10/channels/6203", requests_seen)
        self.assertNotIn("/api/v10/channels/6101/threads/archived/public", requests_seen)

        self.assertIn("/api/v10/channels/6103/threads/archived/public", requests_seen)
        self.assertIn("/api/v10/channels/6103/threads/archived/private", requests_seen)
        self.assertNotIn("/api/v10/channels/6304", requests_seen)
        self.assertIn("6302", topo_on.channels_by_id)
        self.assertIn("6303", topo_on.channels_by_id)

        self.assertNotIn("/api/v10/channels/6501", requests_seen)
        self.assertEqual(topo_on.missing_thread_ids, {"6202", "6304"})

        requests_seen.clear()
        with use_socket_free_asyncio():
            topo_off = asyncio.run(_run(False))

        self.assertEqual(topo_off.missing_thread_ids, set())
        self.assertIn("5201", topo_off.channels_by_id)
        self.assertIn("6201", topo_off.channels_by_id)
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

        mock_discord = ElysiumMockDiscordServer(
            DATA_ROOT / "Backups" / "Elysium-sql-tests-clean",
            include_update=False,
        )
        base_transport = mock_discord.make_transport()

        forbidden_tid = "1141818382782574645"
        deleted_tid = "1158294831097970738"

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
        guild_id = "830000000000000001"
        raw_channels = [
            {"id": "7001", "type": 4, "name": "SelCat", "position": 0},
            {"id": "8001", "type": 4, "name": "UnselCat", "position": 1},
            {"id": "7101", "type": 0, "parent_id": "7001", "name": "initial-empty-sel", "position": 0, "last_message_id": None},
            {"id": "8101", "type": 0, "parent_id": "8001", "name": "unsel-multipage", "position": 0, "last_message_id": "9001"},
            {"id": "8102", "type": 0, "parent_id": "8001", "name": "unsel-empty-has-more", "position": 1, "last_message_id": "9002"},
            {"id": "8103", "type": 0, "parent_id": "8001", "name": "unsel-stalled-cursor", "position": 2, "last_message_id": "9003"},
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
            "8201": {"type": "GuildPublicThread", "parent_discord_id": "8101"},
            "8202": {"type": "GuildPublicThread", "parent_discord_id": "8101"},
            "8203": {"type": "GuildPublicThread", "parent_discord_id": "8101"},
            "8301": {"type": "GuildPublicThread", "parent_discord_id": "8102"},
            "8302": {"type": "GuildPublicThread", "parent_discord_id": "8102"},
            "8303": {"type": "GuildPublicThread", "parent_discord_id": "8102"},
            "8401": {"type": "GuildPublicThread", "parent_discord_id": "8103"},
            "8402": {"type": "GuildPublicThread", "parent_discord_id": "8103"},
            "8403": {"type": "GuildPublicThread", "parent_discord_id": "8103"},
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

        self.assertIn("7201", topo.channels_by_id)
        self.assertIn("7201", {it.discord_id for it in topo.syncable_items})
        self.assertNotIn(("/api/v10/channels/7101/threads/archived/public", None), requests_seen)

        self.assertIn(("/api/v10/channels/8101/threads/archived/public", "2024-02-01T00:00:00+00:00"), requests_seen)
        self.assertIn("8201", topo.channels_by_id)
        self.assertIn("8202", topo.channels_by_id)
        self.assertIn("8301", topo.channels_by_id)
        self.assertIn("8401", topo.channels_by_id)
        self.assertIn("8501", topo.channels_by_id)
        self.assertEqual(topo.missing_thread_ids, {"8203"})

        async def _run_bad_guild():
            async with DiscordExtractor(token="test-bot-token", transport=httpx.MockTransport(_handler)) as ext:
                await ext.fetch_server_topology("not-a-snowflake")

        with use_socket_free_asyncio():
            with self.assertRaises(exc.GetChannelListError):
                asyncio.run(_run_bad_guild())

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


class TestOfflineScannerAndImmediateArchive(unittest.TestCase):
    """Tests offline_service.archive_backup_immediate and offline_service.scan_local_json_folder_to_db."""

    def tearDown(self):
        SceneManager.clear_cache()
        close_all_engines()

    def test_offline_service_archive_immediate_and_scan_local_json_folder_to_db(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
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
                        _dce_msg(_sf(10, 1), 1, "Elise enters the tavern.", "1020068778626789457", "Elise", True),
                        _dce_msg(_sf(10, 2), 2, "OOC comment", "900000000000000001", "PlayerOne", False),
                        _dce_msg(_sf(10, 3), 3, "`end`", "900000000000000001", "PlayerOne", False),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "1# Roleplay" / "2# inn.json").write_text(
                    _dce_doc("400006", "GuildTextChat", None, "Roleplay", "inn", [
                        _dce_msg(_sf(15, 1), 1, "Elise rents a room.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "1# Roleplay" / "Threads" / "1-1# backroom.json").write_text(
                    _dce_doc("400002", "GuildPublicThread", "400001", "tavern", "backroom", [
                        _dce_msg(_sf(11, 1), 1, "Elise checks the backroom.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "2# Group Chats" / "1# ooc-lounge.json").write_text(
                    _dce_doc("400003", "GuildTextChat", "300002", "Group Chats", "ooc-lounge", [
                        _dce_msg(_sf(12, 1), 1, "Hey everyone!", "900000000000000001", "PlayerOne", False),
                        _dce_msg(_sf(12, 2), 2, "Hi PlayerOne!", "900000000000000011", "TupperAlpha", True),
                        _dce_msg(_sf(12, 3), 3, "Welcome to the lounge!", "900000000000000012", "TupperBeta", True),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "3# Events" / "1# gala.json").write_text(
                    _dce_doc("400004", "GuildTextChat", "300003", "Events", "gala", [
                        _dce_msg(_sf(13, 1), 1, "Elise arrives at the gala.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "4# Forums" / "1# lore-forum" / "1-1# lore-post.json").write_text(
                    _dce_doc("400005", "GuildPublicThread", "400099", "lore-forum", "lore-post", [
                        _dce_msg(_sf(14, 1), 1, "Elise reads ancient lore.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "4# Forums" / "2# sib-forum" / "2-1# sib-post-1.json").write_text(
                    _dce_doc("400009", "GuildPublicThread", None, "", "sib-post-1", [
                        _dce_msg(_sf(18, 1), 1, "Elise opens sibling post 1.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "4# Forums" / "2# sib-forum" / "2-2# sib-post-2.json").write_text(
                    _dce_doc("400010", "GuildPublicThread", None, "", "sib-post-2", [
                        _dce_msg(_sf(19, 1), 1, "Elise opens sibling post 2.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "5# FolderOnly" / "1# plaza.json").write_text(
                    _dce_doc("400007", "GuildTextChat", None, "", "plaza", [
                        _dce_msg(_sf(16, 1), 1, "Elise visits the plaza.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "5# FolderOnly" / "2# market.json").write_text(
                    _dce_doc("400008", "GuildTextChat", None, "", "market", [
                        _dce_msg(_sf(17, 1), 1, "Elise visits the market.", "1020068778626789457", "Elise", True),
                    ]),
                    encoding="utf-8",
                )
                (data_dir / "1# Roleplay" / "_scenes.json").write_text("[]", encoding="utf-8")
                (data_dir / "1# Roleplay" / "1# tavern_scenes.json").write_text("[]", encoding="utf-8")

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
                self.assertEqual(scan_res["scenes_count"], 8)
                self.assertEqual(scan_res["sessions_count"], 1)
                self.assertEqual(scan_res["events_count"], 1)

                with db_session(backup_id=bid_scan, backup_path=bpath_scan.as_posix()) as session:
                    b = session.query(BackupModel).filter_by(backup_id=bid_scan).one()
                    self.assertEqual(b.storage_mode, "offline")
                    self.assertIsNone(b.active_sync_mode)
                    self.assertEqual(b.backup_name, "My Offline Archive")
                    self.assertEqual(b.server_id, "857848490683269161")
                    self.assertEqual(b.server_name, "Scanned Offline Guild")
                    self.assertEqual(b.path, "Backups/LocalScan")
                    rp_cats = session.query(ChannelModel).filter_by(backup_id=bid_scan, type="GuildCategory", name="Roleplay").all()
                    self.assertEqual(len(rp_cats), 1)
                    self.assertEqual(rp_cats[0].discord_id, "300001")
                    inn_ch = session.query(ChannelModel).filter_by(backup_id=bid_scan, discord_id="400006").one()
                    self.assertEqual(inn_ch.parent_pk, rp_cats[0].pk)
                    self.assertIsNone(session.query(ChannelModel).filter_by(backup_id=bid_scan, discord_id="0").first())
                    folder_cats = session.query(ChannelModel).filter_by(backup_id=bid_scan, type="GuildCategory", name="FolderOnly").all()
                    self.assertEqual(len(folder_cats), 1)
                    self.assertEqual(folder_cats[0].path, "5# FolderOnly")
                    plaza_ch = session.query(ChannelModel).filter_by(backup_id=bid_scan, discord_id="400007").one()
                    market_ch = session.query(ChannelModel).filter_by(backup_id=bid_scan, discord_id="400008").one()
                    self.assertEqual(plaza_ch.parent_pk, folder_cats[0].pk)
                    self.assertEqual(market_ch.parent_pk, folder_cats[0].pk)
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


if __name__ == "__main__":
    unittest.main()
