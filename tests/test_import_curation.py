import json
import os
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
for p in (SRC_DIR.as_posix(), PROJECT_ROOT.as_posix()):
    if p not in sys.path:
        sys.path.insert(0, p)

from tests.fixture_constants import OTHER_SERVER_ID, TEST_SERVER_ID  # noqa: E402
from tests.test_env import (  # noqa: E402
    MockDiscordGuild,
    STRONG_TEST_SECRET,
    make_jwt,
    make_test_client,
    use_socket_free_asyncio,
)
from sync_server import sync_server  # noqa: E402
from db import import_service  # noqa: E402
from db.config_service import save_backup_config_dict  # noqa: E402
from db.models import (  # noqa: E402
    BackupModel,
    BackupRbacEntryModel,
    ChannelModel,
    CharacterGroupModel,
    CharacterModel,
    CharacterNameModel,
    CURRENT_SCHEMA_VERSION,
    EventModel,
    FlaggedKind,
    FlaggedMessageModel,
    FlaggedResolution,
    GroupNameModel,
    IssueKind,
    IssueReason,
    IssueResolution,
    SceneIssueModel,
    SceneKind,
    SceneModel,
    SceneParticipantModel,
    SceneStatus,
    SchemaVersionModel,
    StorageMode,
    SyncStatus,
    WriterAliasModel,
    WriterModel,
)
from db.scene_service import upsert_channel_skeletons  # noqa: E402
from db.session import (  # noqa: E402
    close_all_engines,
    db_session,
    has_skeleton_db,
    init_db,
    skeleton_db_session,
)
from db.skeleton_models import MessageSkeletonModel, SkeletonFlags  # noqa: E402
from fix_bad_messages import build_skeletons_from_messages  # noqa: E402
from models.config_schemas import BackupConfigSchema, ImportOptionsSchema  # noqa: E402
from utils import exceptions as exc  # noqa: E402
import utils.tricks as t  # noqa: E402


def _sf(offset_hours: int, seq: int = 1) -> str:
    base_ms = int(datetime(2024, 1, 1, tzinfo=timezone.utc).timestamp() * 1000) + offset_hours * 3600 * 1000
    discord_ms = base_ms - 1420070400000
    return str((discord_ms << 22) | (seq & 0xFFF))


def _ts(offset_hours: int) -> str:
    return (datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(hours=offset_hours)).isoformat()


def _dt(offset_hours: int) -> datetime:
    return datetime(2024, 1, 1, tzinfo=timezone.utc) + timedelta(hours=offset_hours)


def _msg(
    mid: str,
    offset_h: int,
    content: str,
    *,
    uid: str = "500000000000000001",
    uname: str = "HumanUser",
    is_bot: bool = False,
) -> dict:
    return {
        "id": str(mid),
        "type": 0,
        "content": content,
        "timestamp": _ts(offset_h),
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


@contextmanager
def _temp_dir():
    with tempfile.TemporaryDirectory() as tmp_dir:
        try:
            yield tmp_dir
        finally:
            close_all_engines()


def _create_empty_backup(
    root: str,
    bid: str,
    folder: str,
    server_id: str,
    *,
    storage_mode: str = "backupless",
    keep_mode: bool = False,
    categories_to_keep: list | None = None,
    chatroom_categories: list | None = None,
    event_categories: list | None = None,
    debug_files: bool = False,
) -> str:
    bpath = (Path(root) / "Backups" / folder).as_posix()
    Path(bpath).mkdir(parents=True, exist_ok=True)
    (Path(bpath) / "Info").mkdir(parents=True, exist_ok=True)
    save_backup_config_dict(
        backup_id=bid,
        backup_path=bpath,
        config_data={
            "admin": {
                "serverId": server_id,
                "serverName": "ImportTestGuild",
                "backupName": folder,
                "path": f"Backups/{folder}",
                "storageMode": storage_mode,
                "keepMode": keep_mode,
                "categoriesToKeep": categories_to_keep or [],
                "categoriesToIgnore": [],
                "chatroomCategories": chatroom_categories or [],
                "eventCategories": event_categories or [],
                "verbosity": {
                    "info": False,
                    "debug": False,
                    "console": False,
                    "log": False,
                    "debugFiles": debug_files,
                },
            },
            "rbac": {},
        },
        create_db_if_missing=True,
    )
    return bpath


class TestSelectiveImportService(unittest.TestCase):
    GUILD_ID = TEST_SERVER_ID
    CAT_RP = "100000000000000001"
    CAT_EXCL = "100000000000000002"
    CAT_EV = "100000000000000003"
    CH_RP = "200000000000000001"
    CH_DEL = "200000000000000002"
    CH_EXCL = "200000000000000003"
    CH_EV1 = "200000000000000004"
    CH_EV2 = "200000000000000005"
    CH_EV3 = "200000000000000006"

    def tearDown(self):
        close_all_engines()
        t.invalidate_backups_index_cache()

    def test_import_options_schema_validation_and_source_guards(self):
        # 1. import_curation=True without import_characters=True MUST be rejected,
        #    and path-traversal / invalid source_backup_id MUST be rejected
        with self.assertRaises(Exception):
            ImportOptionsSchema(source_backup_id="1001", import_curation=True, import_characters=False)
        with self.assertRaises(Exception):
            ImportOptionsSchema(source_backup_id="../evil", import_characters=True)
        with self.assertRaises(Exception):
            BackupConfigSchema(
                import_options={
                    "source_backup_id": "1001",
                    "import_curation": True,
                    "import_characters": False,
                }
            )

        # Valid combinations accepted
        for opts in (
            {"source_backup_id": "1001", "import_characters": True},
            {"source_backup_id": "1001", "import_writers": True},
            {"source_backup_id": "1001", "import_characters": True, "import_curation": True},
            {"source_backup_id": "1001", "import_rbac": True},
            {
                "source_backup_id": "1001",
                "import_characters": True,
                "import_writers": True,
                "import_curation": True,
                "import_rbac": True,
            },
        ):
            parsed = BackupConfigSchema(import_options=opts)
            self.assertEqual(parsed.import_options.source_backup_id, "1001")

        # 2. validate_import_source & self-import / shadowing guards
        with _temp_dir() as tmp_dir:
            # Path-traversal / invalid source_backup_id -> ValidationError
            with self.assertRaises(exc.ValidationError):
                import_service.validate_import_source("../evil", self.GUILD_ID, tmp_dir)

            # Missing backup -> NotFoundError
            with self.assertRaises(exc.NotFoundError):
                import_service.validate_import_source("999999", self.GUILD_ID, tmp_dir)

            # Empty directory missing backup.sqlite -> ValidationError
            no_db_dir = Path(tmp_dir) / "Backups" / "555001"
            no_db_dir.mkdir(parents=True, exist_ok=True)
            with self.assertRaises(exc.ValidationError):
                import_service.validate_import_source("555001", self.GUILD_ID, tmp_dir)

            # Valid offline archived source (with an empty shadowing folder named src_bid!)
            src_bid = "555002"
            shadow_dir = Path(tmp_dir) / "Backups" / src_bid
            shadow_dir.mkdir(parents=True, exist_ok=True)
            src_path = _create_empty_backup(
                tmp_dir, src_bid, "SrcOffline", self.GUILD_ID, storage_mode="offline"
            )
            meta = import_service.validate_import_source(src_bid, self.GUILD_ID, tmp_dir)
            self.assertEqual(meta["storage_mode"], "offline")
            self.assertEqual(meta["server_id"], self.GUILD_ID)
            self.assertEqual(os.path.realpath(meta["source_backup_path"]), os.path.realpath(src_path))

            # Self-import guards -> ValidationError / BackupError
            with self.assertRaises((ValueError, exc.BackupError)):
                import_service.validate_import_source(
                    src_bid, self.GUILD_ID, tmp_dir, target_backup_id=src_bid
                )
            with self.assertRaises((ValueError, exc.BackupError)):
                import_service.validate_import_source(
                    src_bid, self.GUILD_ID, tmp_dir, target_backup_path=src_path
                )
            tgt_other_path = _create_empty_backup(
                tmp_dir, "555003", "OtherTarget", self.GUILD_ID, storage_mode="full"
            )
            with self.assertRaises((ValueError, exc.BackupError)):
                import_service.import_from_backup_pre_sync(
                    src_bid,
                    src_path,
                    src_bid,
                    tgt_other_path,
                    "full",
                    ImportOptionsSchema(source_backup_id=src_bid, import_characters=True),
                )
            with self.assertRaises((ValueError, exc.BackupError)):
                import_service.import_from_backup_pre_sync(
                    src_bid,
                    src_path,
                    "555003",
                    src_path,
                    "full",
                    ImportOptionsSchema(source_backup_id=src_bid, import_characters=True),
                )

            # Server ID mismatch -> ValidationError
            with self.assertRaises(exc.ValidationError):
                import_service.validate_import_source(src_bid, "999888777666555444", tmp_dir)

            # Empty target server_id -> ValidationError
            with self.assertRaises(exc.ValidationError):
                import_service.validate_import_source(src_bid, "", tmp_dir)

            # Syncing source -> ConflictError
            with db_session(backup_id=src_bid, backup_path=src_path) as session:
                session.query(BackupModel).filter_by(backup_id=src_bid).one().sync_status = SyncStatus.SYNCING.value
            with self.assertRaises(exc.ConflictError):
                import_service.validate_import_source(src_bid, self.GUILD_ID, tmp_dir)

            # Outdated schema (< CURRENT_SCHEMA_VERSION) -> ValidationError
            with db_session(backup_id=src_bid, backup_path=src_path) as session:
                session.query(BackupModel).filter_by(backup_id=src_bid).one().sync_status = SyncStatus.IDLE.value
                sv = session.query(SchemaVersionModel).order_by(SchemaVersionModel.version.desc()).first()
                sv.version = CURRENT_SCHEMA_VERSION - 1
            close_all_engines()
            with self.assertRaises(exc.ValidationError):
                import_service.validate_import_source(src_bid, self.GUILD_ID, tmp_dir)

    def test_checkbox_combinations_pre_sync_and_hierarchy(self):
        with _temp_dir() as tmp_dir:
            src_bid = "600001"
            src_path = _create_empty_backup(tmp_dir, src_bid, "SourceCombos", self.GUILD_ID, storage_mode="full")

            with db_session(backup_id=src_bid, backup_path=src_path) as session:
                cat = ChannelModel(
                    backup_id=src_bid, discord_id=self.CAT_RP, type="GuildCategory", name="RP", position=0, path="RP"
                )
                session.add(cat)
                session.flush()
                ch = ChannelModel(
                    backup_id=src_bid, discord_id=self.CH_RP, type="GuildTextChat", parent_pk=cat.pk, name="tavern", position=0, path="tavern.json", is_deleted=True
                )
                session.add(ch)

                w1 = WriterModel(backup_id=src_bid, display_name="WriterOne", discord_user_id="700000000000000001")
                session.add(w1)
                session.flush()
                session.add(WriterAliasModel(writer_pk=w1.pk, alias="W1Alias"))

                g1 = CharacterGroupModel(backup_id=src_bid)
                session.add(g1)
                session.flush()
                session.add(GroupNameModel(group_pk=g1.pk, name="TwinGroup", position=0))

                # Insert child BEFORE parent in PK order to verify two-pass parent_pk remapping!
                c_child = CharacterModel(
                    backup_id=src_bid, char_id=12, writer_pk=w1.pk, group_pk=g1.pk, version_type="alter_ego", origin="oc", activity="active"
                )
                c_parent = CharacterModel(
                    backup_id=src_bid, char_id=3, writer_pk=w1.pk, group_pk=g1.pk, origin="oc", activity="active"
                )
                session.add_all([c_child, c_parent])
                session.flush()
                c_child.parent_pk = c_parent.pk
                session.add(CharacterNameModel(character_pk=c_child.pk, name="ShadowHero", position=0))
                session.add(CharacterNameModel(character_pk=c_parent.pk, name="Hero", position=0))

                session.add(
                    BackupRbacEntryModel(
                        backup_id=src_bid, target_type="role", access_level="curator", discord_id="800000000000000001"
                    )
                )

            # Seed skeletons.sqlite in source to verify it is NEVER cloned
            with skeleton_db_session(backup_id=src_bid, backup_path=src_path) as sk:
                sk.add(
                    MessageSkeletonModel(
                        message_id=int(_sf(1)),
                        channel_discord_id=int(self.CH_RP),
                        author_id=3,
                        timestamp_unix=int(_dt(1).timestamp()),
                        flags=0,
                    )
                )

            # 1. Writers only
            t_w_bid = "600002"
            t_w_path = _create_empty_backup(tmp_dir, t_w_bid, "TargetWritersOnly", self.GUILD_ID)
            res_w = import_service.import_from_backup_pre_sync(
                src_bid, src_path, t_w_bid, t_w_path, "backupless",
                ImportOptionsSchema(source_backup_id=src_bid, import_writers=True),
            )
            self.assertEqual(res_w["writers"], 1)
            self.assertEqual(res_w["characters"], 0)
            self.assertFalse(has_skeleton_db(backup_id=t_w_bid, backup_path=t_w_path))
            with db_session(backup_id=t_w_bid, backup_path=t_w_path) as session:
                self.assertEqual(session.query(WriterModel).filter_by(backup_id=t_w_bid).count(), 1)
                self.assertEqual(session.query(CharacterModel).filter_by(backup_id=t_w_bid).count(), 0)
                self.assertEqual(session.query(ChannelModel).filter_by(backup_id=t_w_bid).count(), 0)

            # 2. Characters only (writer_pk MUST be None, parent_pk & char_id & group_pk preserved)
            t_c_bid = "600003"
            t_c_path = _create_empty_backup(tmp_dir, t_c_bid, "TargetCharsOnly", self.GUILD_ID)
            res_c = import_service.import_from_backup_pre_sync(
                src_bid, src_path, t_c_bid, t_c_path, "backupless",
                ImportOptionsSchema(source_backup_id=src_bid, import_characters=True, import_writers=False),
            )
            self.assertEqual(res_c["characters"], 2)
            self.assertEqual(res_c["character_groups"], 1)
            self.assertFalse(has_skeleton_db(backup_id=t_c_bid, backup_path=t_c_path))
            with db_session(backup_id=t_c_bid, backup_path=t_c_path) as session:
                self.assertEqual(session.query(WriterModel).filter_by(backup_id=t_c_bid).count(), 0)
                parent_row = session.query(CharacterModel).filter_by(backup_id=t_c_bid, char_id=3).one()
                child_row = session.query(CharacterModel).filter_by(backup_id=t_c_bid, char_id=12).one()
                self.assertIsNone(parent_row.writer_pk)
                self.assertIsNone(child_row.writer_pk)
                self.assertEqual(child_row.parent_pk, parent_row.pk)
                self.assertEqual(child_row.version_type, "alter_ego")
                self.assertIsNotNone(parent_row.group_pk)

            # 3. RBAC only (upsert avoids duplicating existing creator entries)
            t_r_bid = "600004"
            t_r_path = _create_empty_backup(tmp_dir, t_r_bid, "TargetRbacOnly", self.GUILD_ID)
            with db_session(backup_id=t_r_bid, backup_path=t_r_path) as session:
                session.add(
                    BackupRbacEntryModel(
                        backup_id=t_r_bid, target_type="role", access_level="curator", discord_id="800000000000000001"
                    )
                )
                session.add(
                    BackupRbacEntryModel(
                        backup_id=t_r_bid, target_type="role", access_level="admin", discord_id="800000000000000099"
                    )
                )
            res_r = import_service.import_from_backup_pre_sync(
                src_bid, src_path, t_r_bid, t_r_path, "backupless",
                ImportOptionsSchema(source_backup_id=src_bid, import_rbac=True),
            )
            self.assertEqual(res_r["rbac_entries"], 0)
            with db_session(backup_id=t_r_bid, backup_path=t_r_path) as session:
                self.assertEqual(session.query(BackupRbacEntryModel).filter_by(backup_id=t_r_bid).count(), 2)

            # 4. All 4 enabled -> writers linked, characters + groups, RBAC, curation staged
            t_all_bid = "600005"
            t_all_path = _create_empty_backup(tmp_dir, t_all_bid, "TargetAllFour", self.GUILD_ID, debug_files=True)
            res_all = import_service.import_from_backup_pre_sync(
                src_bid, src_path, t_all_bid, t_all_path, "backupless",
                ImportOptionsSchema(
                    source_backup_id=src_bid,
                    import_characters=True,
                    import_writers=True,
                    import_curation=True,
                    import_rbac=True,
                ),
            )
            self.assertEqual(res_all["writers"], 1)
            self.assertEqual(res_all["characters"], 2)
            self.assertEqual(res_all["rbac_entries"], 1)
            self.assertTrue((Path(t_all_path) / "Info" / ".pending_curation_import.json").is_file())
            self.assertTrue((Path(t_all_path) / "Info" / "character_list.json").is_file())
            with db_session(backup_id=t_all_bid, backup_path=t_all_path) as session:
                parent_row = session.query(CharacterModel).filter_by(backup_id=t_all_bid, char_id=3).one()
                self.assertIsNotNone(parent_row.writer_pk)
                self.assertEqual(session.query(ChannelModel).filter_by(backup_id=t_all_bid).count(), 0)

    def test_end_to_end_offline_to_full_import_reuses_ids_curations_events_and_prunes_missing(self):
        """
        Imports all 4 categories from an OFFLINE archived backup into a new FULL backup:
        - Preserves char_id=10 (Hero), char_id=11 (Shadow, child), char_id=50 (Dormant);
          initial sync assigns 10/11 to matching tuppers and 51 to brand-new tupper.
        - Links FlaggedMessageModel (override, ignored, manual) via skeletons.sqlite and deletes
          excluded/deleted channel flags & issues.
        - Restores SceneModel.custom_name via (channel_did, start_mid) and end_mid fallback.
        - Restores curated split EventModels (names + is_curated + movements).
        - Deletes Info/.pending_curation_import.json after sync finishes.
        """
        m_rp_1 = _sf(1, 1)   # Hero (soon deleted on Discord for end_mid fallback test)
        m_rp_2 = _sf(2, 1)   # Hero
        m_rp_3 = _sf(3, 1)   # Non-tupper promoted to Hero (override)
        m_rp_4 = _sf(4, 1)   # OOC message resolved as ignored
        m_rp_5 = _sf(5, 1)   # Manual flagged message (unresolved)
        m_rp_6 = _sf(6, 1)   # Shadow + manual split boundary
        m_rp_7 = _sf(7, 1)   # NewTupper (char_id should become 51!)

        m_del_1 = _sf(10, 1)
        m_excl_1 = _sf(11, 1)
        m_ev1 = _sf(20, 1)
        m_ev2 = _sf(21, 1)
        m_ev3 = _sf(22, 1)

        with _temp_dir() as tmp_dir:
            src_bid = "700001"
            src_path = _create_empty_backup(
                tmp_dir,
                src_bid,
                "OfflineArchiveSrc",
                self.GUILD_ID,
                storage_mode="offline",
                event_categories=[self.CAT_EV],
            )

            with db_session(backup_id=src_bid, backup_path=src_path) as session:
                c_rp = ChannelModel(backup_id=src_bid, discord_id=self.CAT_RP, type="GuildCategory", name="RP", position=0, path="RP")
                c_excl = ChannelModel(backup_id=src_bid, discord_id=self.CAT_EXCL, type="GuildCategory", name="Excl", position=1, path="Excl")
                c_ev = ChannelModel(backup_id=src_bid, discord_id=self.CAT_EV, type="GuildCategory", name="Events", position=2, path="Events")
                session.add_all([c_rp, c_excl, c_ev])
                session.flush()

                ch_rp = ChannelModel(backup_id=src_bid, discord_id=self.CH_RP, type="GuildTextChat", parent_pk=c_rp.pk, name="tavern", position=0, path="tavern.json", indexed_kind="scene")
                ch_del = ChannelModel(backup_id=src_bid, discord_id=self.CH_DEL, type="GuildTextChat", parent_pk=c_rp.pk, name="gone", position=1, path="gone.json", is_deleted=True, indexed_kind="scene")
                ch_excl = ChannelModel(backup_id=src_bid, discord_id=self.CH_EXCL, type="GuildTextChat", parent_pk=c_excl.pk, name="ignored", position=0, path="ignored.json", indexed_kind="scene")
                ch_ev1 = ChannelModel(backup_id=src_bid, discord_id=self.CH_EV1, type="GuildTextChat", parent_pk=c_ev.pk, name="event-1", position=0, path="ev1.json", indexed_kind="event")
                ch_ev2 = ChannelModel(backup_id=src_bid, discord_id=self.CH_EV2, type="GuildTextChat", parent_pk=c_ev.pk, name="event-2", position=1, path="ev2.json", indexed_kind="event")
                session.add_all([ch_rp, ch_del, ch_excl, ch_ev1, ch_ev2])
                session.flush()

                w1 = WriterModel(backup_id=src_bid, display_name="Alice", discord_user_id="500000000000000010")
                session.add(w1)
                session.flush()
                session.add(WriterAliasModel(writer_pk=w1.pk, alias="Ali"))

                grp = CharacterGroupModel(backup_id=src_bid)
                session.add(grp)
                session.flush()
                session.add(GroupNameModel(group_pk=grp.pk, name="MainCast", position=0))

                ch_hero = CharacterModel(backup_id=src_bid, char_id=10, writer_pk=w1.pk, group_pk=grp.pk)
                ch_dormant = CharacterModel(backup_id=src_bid, char_id=50, writer_pk=w1.pk)
                session.add_all([ch_hero, ch_dormant])
                session.flush()
                ch_shadow = CharacterModel(backup_id=src_bid, char_id=11, writer_pk=w1.pk, parent_pk=ch_hero.pk, version_type="alter_ego")
                session.add(ch_shadow)
                session.flush()
                session.add_all([
                    CharacterNameModel(character_pk=ch_hero.pk, name="Hero", position=0),
                    CharacterNameModel(character_pk=ch_shadow.pk, name="Shadow", position=0),
                    CharacterNameModel(character_pk=ch_dormant.pk, name="Dormant", position=0),
                ])

                # RP scene in CH_RP with custom_name
                sc_rp = SceneModel(
                    backup_id=src_bid, channel_pk=ch_rp.pk, category_pk=c_rp.pk,
                    custom_name="Tavern Opening", kind="scene", status="closed",
                    start_message_id=m_rp_1, end_message_id=m_rp_5,
                    message_count=5, start_at=_dt(1), end_at=_dt(5),
                    start_author_id="10", end_author_id="10",
                )
                sc_rp2 = SceneModel(
                    backup_id=src_bid, channel_pk=ch_rp.pk, category_pk=c_rp.pk,
                    custom_name="Shadow Arrival", kind="scene", status="open",
                    start_message_id=m_rp_6, end_message_id=m_rp_7,
                    message_count=2, start_at=_dt(6), end_at=_dt(7),
                    start_author_id="11", end_author_id="11",
                )
                # Scene in excluded channel (custom_name should be skipped)
                sc_excl = SceneModel(
                    backup_id=src_bid, channel_pk=ch_excl.pk, category_pk=c_excl.pk,
                    custom_name="Excluded Scene Name", kind="scene", status="open",
                    start_message_id=m_excl_1, end_message_id=m_excl_1,
                    message_count=1, start_at=_dt(11), end_at=_dt(11),
                    start_author_id="10", end_author_id="10",
                )
                session.add_all([sc_rp, sc_rp2, sc_excl])
                session.flush()

                # Two curated split EventModels (in source, ch_ev1 and ch_ev2 were split into 2 curated events!)
                ev_a = EventModel(
                    backup_id=src_bid, event_key="ev-1", name="Opening Gala", status="open",
                    start_at=_dt(20), end_at=_dt(20), message_count=1, is_curated=True,
                )
                ev_b = EventModel(
                    backup_id=src_bid, event_key="ev-2", name="Midnight Raid", status="open",
                    start_at=_dt(21), end_at=_dt(21), message_count=1, is_curated=True,
                )
                session.add_all([ev_a, ev_b])
                session.flush()
                sc_ev1 = SceneModel(
                    backup_id=src_bid, channel_pk=ch_ev1.pk, category_pk=c_ev.pk, event_pk=ev_a.pk,
                    custom_name="Gala Hall", kind="event", status="open",
                    start_message_id=m_ev1, end_message_id=m_ev1,
                    message_count=1, start_at=_dt(20), end_at=_dt(20),
                    start_author_id="10", end_author_id="10",
                )
                sc_ev2 = SceneModel(
                    backup_id=src_bid, channel_pk=ch_ev2.pk, category_pk=c_ev.pk, event_pk=ev_b.pk,
                    custom_name="Dungeon Breach", kind="event", status="open",
                    start_message_id=m_ev2, end_message_id=m_ev2,
                    message_count=1, start_at=_dt(21), end_at=_dt(21),
                    start_author_id="11", end_author_id="11",
                )
                session.add_all([sc_ev1, sc_ev2])
                session.flush()

                # Flagged messages: resolved override, resolved ignored, unresolved manual, unresolved auto (NOT imported!), deleted/excluded resolved (pruned post-sync!)
                session.add_all([
                    FlaggedMessageModel(
                        backup_id=src_bid, message_id=m_rp_3, channel_pk=ch_rp.pk,
                        kind=FlaggedKind.FAILED_TUPPER.value, content="Hero: Forgot brackets!",
                        author={"id": "500000000000000010", "name": "Alice", "isBot": False},
                        flagged_at=_dt(3), resolution=FlaggedResolution.OVERRIDE.value,
                        override_content="Forgot brackets!",
                        override_author={"id": "10", "name": "Hero", "isBot": True},
                        resolved_at=_dt(3), resolved_note="Promoted to Hero",
                    ),
                    FlaggedMessageModel(
                        backup_id=src_bid, message_id=m_rp_4, channel_pk=ch_rp.pk,
                        kind=FlaggedKind.OOC_MESSAGE.value, content="((brb coffee))",
                        author={"id": "500000000000000010", "name": "Alice", "isBot": False},
                        flagged_at=_dt(4), resolution=FlaggedResolution.IGNORED.value,
                        resolved_at=_dt(4), resolved_note="OOC ignored",
                    ),
                    FlaggedMessageModel(
                        backup_id=src_bid, message_id=m_rp_5, channel_pk=ch_rp.pk,
                        kind=FlaggedKind.MANUAL.value, content="Manual review note",
                        author={"id": "10", "name": "Hero", "isBot": True},
                        flagged_at=_dt(5), resolved_note="Check later",
                    ),
                    FlaggedMessageModel(
                        backup_id=src_bid, message_id=m_rp_7, channel_pk=ch_rp.pk,
                        kind=FlaggedKind.OOC_MESSAGE.value, content="unresolved auto should NOT be copied",
                        author={"id": "500000000000000010", "name": "Alice", "isBot": False},
                        flagged_at=_dt(7),
                    ),
                    FlaggedMessageModel(
                        backup_id=src_bid, message_id=m_del_1, channel_pk=ch_del.pk,
                        kind=FlaggedKind.MANUAL.value, content="From deleted channel",
                        author={"id": "10", "name": "Hero", "isBot": True},
                        flagged_at=_dt(10),
                    ),
                    FlaggedMessageModel(
                        backup_id=src_bid, message_id=m_excl_1, channel_pk=ch_excl.pk,
                        kind=FlaggedKind.OOC_MESSAGE.value, content="From excluded channel",
                        author={"id": "10", "name": "Hero", "isBot": True},
                        flagged_at=_dt(11), resolution=FlaggedResolution.KEPT.value,
                        resolved_at=_dt(11),
                    ),
                ])

                # SceneIssues: resolved manual split at m_rp_6, unresolved auto (NOT imported), deleted/excluded resolved (pruned)
                session.add_all([
                    SceneIssueModel(
                        backup_id=src_bid, scene_pk=sc_rp.pk, next_scene_pk=sc_rp2.pk,
                        kind=IssueKind.SOFT_BOUNDARY.value, reason=IssueReason.MANUAL.value,
                        candidate_message_id=m_rp_6, created_at=_dt(6),
                        resolved_at=_dt(6), resolution=IssueResolution.SPLIT.value,
                        resolved_note="Split Shadow scene",
                    ),
                    SceneIssueModel(
                        backup_id=src_bid, scene_pk=sc_rp.pk, next_scene_pk=None,
                        kind=IssueKind.SOFT_BOUNDARY.value, reason=IssueReason.START_TAG_SAME_ROSTER.value,
                        candidate_message_id=m_rp_2, created_at=_dt(2),
                    ),
                    SceneIssueModel(
                        backup_id=src_bid, scene_pk=sc_excl.pk, next_scene_pk=None,
                        kind=IssueKind.SOFT_BOUNDARY.value, reason=IssueReason.MANUAL.value,
                        candidate_message_id=m_excl_1, created_at=_dt(11),
                        resolved_at=_dt(11), resolution=IssueResolution.SPLIT.value,
                    ),
                ])

                session.add(
                    BackupRbacEntryModel(
                        backup_id=src_bid, target_type="user", access_level="curator", discord_id="500000000000000010"
                    )
                )

            # Setup Mock Discord guild for target initial sync:
            # - CH_DEL deleted on Discord
            # - CAT_EXCL excluded by keepMode=True
            # - m_rp_1 deleted on Discord (so Tavern Opening starts at m_rp_2, ends at m_rp_5 -> matches end_mid fallback!)
            srv = MockDiscordGuild(guild_id=self.GUILD_ID)
            srv.channels = [
                {"id": self.CAT_RP, "type": 4, "name": "RP", "position": 0},
                {"id": self.CAT_EXCL, "type": 4, "name": "Excl", "position": 1},
                {"id": self.CAT_EV, "type": 4, "name": "Events", "position": 2},
                {"id": self.CH_RP, "type": 0, "parent_id": self.CAT_RP, "name": "tavern", "position": 0, "last_message_id": m_rp_7},
                {"id": self.CH_EXCL, "type": 0, "parent_id": self.CAT_EXCL, "name": "ignored", "position": 0, "last_message_id": m_excl_1},
                {"id": self.CH_EV1, "type": 0, "parent_id": self.CAT_EV, "name": "alpha", "position": 0, "last_message_id": m_ev1},
                {"id": self.CH_EV2, "type": 0, "parent_id": self.CAT_EV, "name": "beta", "position": 1, "last_message_id": m_ev2},
            ]
            srv.messages_by_channel = {
                self.CH_RP: [
                    _msg(m_rp_2, 2, "Hero speaks in tavern", uid="101", uname="Hero", is_bot=True),
                    _msg(m_rp_3, 3, "Hero: Forgot brackets!", uid="500000000000000010", uname="Alice", is_bot=False),
                    _msg(m_rp_4, 4, "((brb coffee))", uid="500000000000000010", uname="Alice", is_bot=False),
                    _msg(m_rp_5, 5, "Hero finishes round [END]", uid="101", uname="Hero", is_bot=True),
                    _msg(m_rp_6, 6, "Shadow enters", uid="102", uname="Shadow", is_bot=True),
                    _msg(m_rp_7, 7, "BrandNewTupper arrives", uid="103", uname="BrandNewTupper", is_bot=True),
                ],
                self.CH_EXCL: [
                    _msg(m_excl_1, 11, "Hero in excluded", uid="101", uname="Hero", is_bot=True),
                ],
                self.CH_EV1: [
                    _msg(m_ev1, 20, "Hero at Gala", uid="101", uname="Hero", is_bot=True),
                ],
                self.CH_EV2: [
                    _msg(m_ev2, 21, "Shadow at Midnight Raid", uid="102", uname="Shadow", is_bot=True),
                ],
            }

            tgt_bid = "700002"
            tgt_path = _create_empty_backup(
                tmp_dir,
                tgt_bid,
                "FullTarget",
                self.GUILD_ID,
                storage_mode="full",
                keep_mode=True,
                categories_to_keep=[self.CAT_RP, self.CAT_EV],
                event_categories=[self.CAT_EV],
            )

            pre_summary = import_service.import_from_backup_pre_sync(
                src_bid,
                src_path,
                tgt_bid,
                tgt_path,
                "full",
                ImportOptionsSchema(
                    source_backup_id=src_bid,
                    import_characters=True,
                    import_writers=True,
                    import_curation=True,
                    import_rbac=True,
                ),
            )
            self.assertEqual(pre_summary["flagged_messages"], 5)  # excludes unresolved auto m_rp_7
            self.assertEqual(pre_summary["scene_issues"], 2)      # excludes unresolved auto m_rp_2
            self.assertTrue((Path(tgt_path) / "Info" / ".pending_curation_import.json").is_file())

            with use_socket_free_asyncio():
                sync_res = sync_server(
                    backup_id=tgt_bid,
                    backup_path=tgt_path,
                    token="test-bot-token",
                    transport=srv.make_transport(),
                )
            self.assertEqual(sync_res["status"], "idle")

            # Pending file MUST be removed post-sync
            self.assertFalse((Path(tgt_path) / "Info" / ".pending_curation_import.json").exists())

            with db_session(backup_id=tgt_bid, backup_path=tgt_path) as session:
                # 1. Channels: only live selected channels exist; excluded/deleted stay absent!
                chans = {c.discord_id: c for c in session.query(ChannelModel).filter_by(backup_id=tgt_bid).all()}
                self.assertIn(self.CH_RP, chans)
                self.assertIn(self.CH_EV1, chans)
                self.assertIn(self.CH_EV2, chans)
                self.assertNotIn(self.CH_DEL, chans)
                self.assertNotIn(self.CH_EXCL, chans)

                # 2. Characters: exact char_ids reused (10, 11, 50 preserved) + new tupper gets 51!
                chars = session.query(CharacterModel).filter_by(backup_id=tgt_bid).all()
                cid_by_name = {}
                char_by_cid = {c.char_id: c for c in chars}
                for c in chars:
                    for n in c.names:
                        cid_by_name[n.name] = c.char_id
                self.assertEqual(cid_by_name["Hero"], 10)
                self.assertEqual(cid_by_name["Shadow"], 11)
                self.assertEqual(cid_by_name["Dormant"], 50)
                self.assertEqual(cid_by_name["BrandNewTupper"], 51)
                self.assertEqual(char_by_cid[11].parent_pk, char_by_cid[10].pk)

                # 3. Flagged messages: excluded & deleted pruned; remaining linked to CH_RP
                fms = {f.message_id: f for f in session.query(FlaggedMessageModel).filter_by(backup_id=tgt_bid).all()}
                self.assertIn(m_rp_3, fms)
                self.assertIn(m_rp_4, fms)
                self.assertIn(m_rp_5, fms)
                self.assertNotIn(m_del_1, fms)
                self.assertNotIn(m_excl_1, fms)
                self.assertEqual(fms[m_rp_3].channel_pk, chans[self.CH_RP].pk)
                self.assertEqual(fms[m_rp_5].channel_pk, chans[self.CH_RP].pk)

                # 4. RP scenes: custom names restored (including end_mid fallback on Tavern Opening!)
                rp_scenes = (
                    session.query(SceneModel)
                    .filter_by(backup_id=tgt_bid, channel_pk=chans[self.CH_RP].pk)
                    .order_by(SceneModel.start_at.asc())
                    .all()
                )
                self.assertEqual(len(rp_scenes), 2)
                self.assertEqual(rp_scenes[0].custom_name, "Tavern Opening")
                self.assertEqual(rp_scenes[1].custom_name, "Shadow Arrival")
                # Promoted m_rp_3 counted Hero as participant in scene 0
                s0_char_pks = {p.character_pk for p in rp_scenes[0].participants}
                self.assertIn(char_by_cid[10].pk, s0_char_pks)

                # 5. SceneIssues: manual split m_rp_6 linked; excluded m_excl_1 pruned
                issues = session.query(SceneIssueModel).filter_by(backup_id=tgt_bid).all()
                self.assertEqual(len(issues), 1)
                self.assertEqual(issues[0].candidate_message_id, m_rp_6)
                self.assertEqual(issues[0].scene_pk, rp_scenes[0].pk)
                self.assertEqual(issues[0].next_scene_pk, rp_scenes[1].pk)

                # 6. Curated split EventModels restored with names, is_curated, & scene custom names
                evs = (
                    session.query(EventModel)
                    .filter_by(backup_id=tgt_bid)
                    .order_by(EventModel.start_at.asc())
                    .all()
                )
                self.assertEqual(len(evs), 2)
                self.assertEqual(evs[0].name, "Opening Gala")
                self.assertTrue(evs[0].is_curated)
                self.assertEqual(evs[1].name, "Midnight Raid")
                self.assertTrue(evs[1].is_curated)
                self.assertEqual(evs[0].scenes[0].custom_name, "Gala Hall")
                self.assertEqual(evs[1].scenes[0].custom_name, "Dungeon Breach")

                # 7. RBAC imported
                rbac_rows = session.query(BackupRbacEntryModel).filter_by(backup_id=tgt_bid).all()
                self.assertEqual(len(rbac_rows), 1)
                self.assertEqual(rbac_rows[0].discord_id, "500000000000000010")

    def test_full_to_backupless_excerpt_truncation_role_change_and_pause_resume(self):
        """
        Tests:
        - full -> backupless FlaggedMessageModel excerpt truncation (format_excerpt + is_excerpt_truncated=True)
        - Role change RP -> chatroom:
          - Incompatible RP-only non-split issue (roster_change + merged) is dropped (and does NOT suppress 6h chatroom gap!)
          - Resolved 'split' issue carries over across RP -> chatroom and links cleanly
        - Pause mid-sync keeps .pending_curation_import.json; --resume completes finalization cleanly!
        """
        m1 = _sf(1, 1)
        m2 = _sf(7, 1)   # 6h after m1 (chatroom gap > 5h!)
        m3 = _sf(8, 1)   # split boundary
        m_long = _sf(9, 1)
        m_ev = _sf(20, 1)
        long_text = "A" * 320

        with _temp_dir() as tmp_dir:
            src_bid = "710001"
            src_path = _create_empty_backup(tmp_dir, src_bid, "FullSource", self.GUILD_ID, storage_mode="full")

            with db_session(backup_id=src_bid, backup_path=src_path) as session:
                c_rp = ChannelModel(backup_id=src_bid, discord_id=self.CAT_RP, type="GuildCategory", name="RP", position=0, path="RP")
                session.add(c_rp)
                session.flush()
                ch_rp = ChannelModel(
                    backup_id=src_bid, discord_id=self.CH_RP, type="GuildTextChat", parent_pk=c_rp.pk,
                    name="general", position=0, path="general.json", indexed_kind="scene",
                )
                session.add(ch_rp)
                session.flush()

                ch_hero = CharacterModel(backup_id=src_bid, char_id=1)
                session.add(ch_hero)
                session.flush()
                session.add(CharacterNameModel(character_pk=ch_hero.pk, name="Hero", position=0))

                sc1 = SceneModel(
                    backup_id=src_bid, channel_pk=ch_rp.pk, category_pk=c_rp.pk,
                    kind="scene", status="closed",
                    start_message_id=m1, end_message_id=m2,
                    message_count=2, start_at=_dt(1), end_at=_dt(7),
                    start_author_id="1", end_author_id="1",
                )
                sc2 = SceneModel(
                    backup_id=src_bid, channel_pk=ch_rp.pk, category_pk=c_rp.pk,
                    kind="scene", status="open",
                    start_message_id=m3, end_message_id=m_long,
                    message_count=2, start_at=_dt(8), end_at=_dt(9),
                    start_author_id="1", end_author_id="1",
                )
                session.add_all([sc1, sc2])
                session.flush()

                # Long FlaggedMessageModel (>250 chars, untruncated in full mode)
                session.add(
                    FlaggedMessageModel(
                        backup_id=src_bid, message_id=m_long, channel_pk=ch_rp.pk,
                        kind=FlaggedKind.MANUAL.value, content=long_text, is_excerpt_truncated=False,
                        author={"id": "1", "name": "Hero", "isBot": True},
                        flagged_at=_dt(9),
                    )
                )

                # 1. RP-only auto_split (roster_change, merged) at m2 -> incompatible in chatroom!
                # 2. Resolved split at m3 -> compatible across RP -> chatroom!
                session.add_all([
                    SceneIssueModel(
                        backup_id=src_bid, scene_pk=sc1.pk, next_scene_pk=None,
                        kind=IssueKind.AUTO_SPLIT.value, reason=IssueReason.ROSTER_CHANGE.value,
                        candidate_message_id=m2, created_at=_dt(7),
                        resolved_at=_dt(7), resolution=IssueResolution.MERGED.value,
                    ),
                    SceneIssueModel(
                        backup_id=src_bid, scene_pk=sc1.pk, next_scene_pk=sc2.pk,
                        kind=IssueKind.SOFT_BOUNDARY.value, reason=IssueReason.START_TAG_SAME_ROSTER.value,
                        candidate_message_id=m3, created_at=_dt(8),
                        resolved_at=_dt(8), resolution=IssueResolution.SPLIT.value,
                    ),
                ])

            srv = MockDiscordGuild(guild_id=self.GUILD_ID)
            srv.channels = [
                {"id": self.CAT_RP, "type": 4, "name": "ChatNow", "position": 0},
                {"id": self.CAT_EV, "type": 4, "name": "Events", "position": 1},
                {"id": self.CH_RP, "type": 0, "parent_id": self.CAT_RP, "name": "general", "position": 0, "last_message_id": m_long},
                {"id": self.CH_EV1, "type": 0, "parent_id": self.CAT_EV, "name": "ev", "position": 0, "last_message_id": m_ev},
            ]
            srv.messages_by_channel = {
                self.CH_RP: [
                    _msg(m1, 1, "Hero morning", uid="101", uname="Hero", is_bot=True),
                    _msg(m2, 7, "Hero 6h later", uid="101", uname="Hero", is_bot=True),
                    _msg(m3, 8, "Hero forced split", uid="101", uname="Hero", is_bot=True),
                    _msg(m_long, 9, long_text, uid="101", uname="Hero", is_bot=True),
                ],
                self.CH_EV1: [
                    _msg(m_ev, 20, "Hero event", uid="101", uname="Hero", is_bot=True),
                ],
            }

            # Target classifies CAT_RP as chatroomCategories -> "session", and uses "backupless"
            tgt_bid = "710002"
            tgt_path = _create_empty_backup(
                tmp_dir,
                tgt_bid,
                "BackuplessTarget",
                self.GUILD_ID,
                storage_mode="backupless",
                chatroom_categories=[self.CAT_RP],
                event_categories=[self.CAT_EV],
            )
            import_service.import_from_backup_pre_sync(
                src_bid,
                src_path,
                tgt_bid,
                tgt_path,
                "backupless",
                ImportOptionsSchema(
                    source_backup_id=src_bid,
                    import_characters=True,
                    import_curation=True,
                ),
            )

            # Verify excerpt truncated pre-sync for backupless target
            with db_session(backup_id=tgt_bid, backup_path=tgt_path) as session:
                fm = session.query(FlaggedMessageModel).filter_by(backup_id=tgt_bid, message_id=m_long).one()
                self.assertTrue(fm.is_excerpt_truncated)
                self.assertLessEqual(len(fm.content), 250)
                self.assertIn("[...]", fm.content)

            # Pause after 1st channel commits -> .pending_curation_import.json MUST remain!
            stop_ev = threading.Event()
            with use_socket_free_asyncio():
                pause_res = sync_server(
                    backup_id=tgt_bid,
                    backup_path=tgt_path,
                    token="test-bot-token",
                    transport=srv.make_transport(),
                    stop_event=stop_ev,
                    on_channel_committed=lambda _it, done, _tot: stop_ev.set() if done >= 1 else None,
                )
            self.assertEqual(pause_res["status"], "paused")
            self.assertTrue((Path(tgt_path) / "Info" / ".pending_curation_import.json").is_file())

            # Resume -> completes remaining channel and runs finalize_curation_import_post_sync!
            with use_socket_free_asyncio():
                done_res = sync_server(
                    backup_id=tgt_bid,
                    backup_path=tgt_path,
                    token="test-bot-token",
                    transport=srv.make_transport(),
                    resume=True,
                )
            self.assertEqual(done_res["status"], "idle")
            self.assertFalse((Path(tgt_path) / "Info" / ".pending_curation_import.json").exists())

            with db_session(backup_id=tgt_bid, backup_path=tgt_path) as session:
                ch_row = session.query(ChannelModel).filter_by(backup_id=tgt_bid, discord_id=self.CH_RP).one()
                sessions = (
                    session.query(SceneModel)
                    .filter_by(backup_id=tgt_bid, channel_pk=ch_row.pk)
                    .order_by(SceneModel.start_at.asc())
                    .all()
                )
                # 3 sessions: [m1], [m2] (6h gap NOT suppressed by dropped RP roster_change!), [m3..m_long] (resolved split kept!)
                self.assertEqual(len(sessions), 3)
                self.assertEqual(sessions[0].start_message_id, m1)
                self.assertEqual(sessions[1].start_message_id, m2)
                self.assertEqual(sessions[2].start_message_id, m3)

                issues = session.query(SceneIssueModel).filter_by(backup_id=tgt_bid).all()
                self.assertEqual(len(issues), 1)
                self.assertEqual(issues[0].candidate_message_id, m3)
                self.assertEqual(issues[0].scene_pk, sessions[1].pk)
                self.assertEqual(issues[0].next_scene_pk, sessions[2].pk)

                fm = session.query(FlaggedMessageModel).filter_by(backup_id=tgt_bid, message_id=m_long).one()
                self.assertEqual(fm.channel_pk, ch_row.pk)

    def test_curated_event_merge_and_rp_to_event_incompatible_issue_pruned(self):
        """
        Tests:
        - Curated event MERGE in source restores merged EventModel + name + is_curated in target
        - RP -> event transition drops incompatible RP-only non-split issue (roster_change + merged)
          BEFORE indexing so it does NOT suppress a newly detected compatible `inactivity_gap` (>= 36h)!
        """
        m_ev1 = _sf(1, 1)
        m_ev2 = _sf(30, 1)   # >24h later -> auto-clustered into separate event unless merged!
        m_rp1 = _sf(70, 1)
        m_rp2 = _sf(110, 1)  # 40h later (>= 36h EVENT_CHANNEL_GAP_HOURS) in channel reclassified RP -> event

        with _temp_dir() as tmp_dir:
            src_bid = "720001"
            src_path = _create_empty_backup(
                tmp_dir,
                src_bid,
                "MergeSource",
                self.GUILD_ID,
                storage_mode="full",
                event_categories=[self.CAT_EV],
            )
            with db_session(backup_id=src_bid, backup_path=src_path) as session:
                c_rp = ChannelModel(backup_id=src_bid, discord_id=self.CAT_RP, type="GuildCategory", name="RP", position=0, path="RP")
                c_ev = ChannelModel(backup_id=src_bid, discord_id=self.CAT_EV, type="GuildCategory", name="Events", position=1, path="Events")
                session.add_all([c_rp, c_ev])
                session.flush()

                ch_rp = ChannelModel(backup_id=src_bid, discord_id=self.CH_RP, type="GuildTextChat", parent_pk=c_rp.pk, name="arena", position=0, path="arena.json", indexed_kind="scene")
                ch_ev1 = ChannelModel(backup_id=src_bid, discord_id=self.CH_EV1, type="GuildTextChat", parent_pk=c_ev.pk, name="event-1", position=0, path="ev1.json", indexed_kind="event")
                ch_ev2 = ChannelModel(backup_id=src_bid, discord_id=self.CH_EV2, type="GuildTextChat", parent_pk=c_ev.pk, name="event-2", position=1, path="ev2.json", indexed_kind="event")
                session.add_all([ch_rp, ch_ev1, ch_ev2])
                session.flush()

                ch_hero = CharacterModel(backup_id=src_bid, char_id=1)
                session.add(ch_hero)
                session.flush()
                session.add(CharacterNameModel(character_pk=ch_hero.pk, name="Hero", position=0))

                # Curated merged event spanning CH_EV1 and CH_EV2 (>24h apart)
                ev_merged = EventModel(
                    backup_id=src_bid, event_key="ev-1", name="Two-Day Tournament",
                    status="open", start_at=_dt(1), end_at=_dt(30), message_count=2, is_curated=True,
                )
                session.add(ev_merged)
                session.flush()
                sc_ev1 = SceneModel(
                    backup_id=src_bid, channel_pk=ch_ev1.pk, category_pk=c_ev.pk, event_pk=ev_merged.pk,
                    kind="event", status="open", start_message_id=m_ev1, end_message_id=m_ev1,
                    message_count=1, start_at=_dt(1), end_at=_dt(1), start_author_id="1", end_author_id="1",
                )
                sc_ev2 = SceneModel(
                    backup_id=src_bid, channel_pk=ch_ev2.pk, category_pk=c_ev.pk, event_pk=ev_merged.pk,
                    kind="event", status="open", start_message_id=m_ev2, end_message_id=m_ev2,
                    message_count=1, start_at=_dt(30), end_at=_dt(30), start_author_id="1", end_author_id="1",
                )
                sc_rp = SceneModel(
                    backup_id=src_bid, channel_pk=ch_rp.pk, category_pk=c_rp.pk,
                    kind="scene", status="open", start_message_id=m_rp1, end_message_id=m_rp2,
                    message_count=2, start_at=_dt(70), end_at=_dt(110), start_author_id="1", end_author_id="1",
                )
                session.add_all([sc_ev1, sc_ev2, sc_rp])
                session.flush()

                # RP-only merged issue at m_rp2 -> incompatible when CAT_RP becomes an Event category!
                session.add(
                    SceneIssueModel(
                        backup_id=src_bid, scene_pk=sc_rp.pk, next_scene_pk=None,
                        kind=IssueKind.AUTO_SPLIT.value, reason=IssueReason.ROSTER_CHANGE.value,
                        candidate_message_id=m_rp2, created_at=_dt(110),
                        resolved_at=_dt(110), resolution=IssueResolution.MERGED.value,
                    )
                )

            srv = MockDiscordGuild(guild_id=self.GUILD_ID)
            srv.channels = [
                {"id": self.CAT_RP, "type": 4, "name": "ArenaEvents", "position": 0},
                {"id": self.CAT_EV, "type": 4, "name": "Events", "position": 1},
                {"id": self.CH_RP, "type": 0, "parent_id": self.CAT_RP, "name": "arena", "position": 0, "last_message_id": m_rp2},
                {"id": self.CH_EV1, "type": 0, "parent_id": self.CAT_EV, "name": "day1", "position": 0, "last_message_id": m_ev1},
                {"id": self.CH_EV2, "type": 0, "parent_id": self.CAT_EV, "name": "day2", "position": 1, "last_message_id": m_ev2},
            ]
            srv.messages_by_channel = {
                self.CH_EV1: [_msg(m_ev1, 1, "Hero Day 1", uid="101", uname="Hero", is_bot=True)],
                self.CH_EV2: [_msg(m_ev2, 30, "Hero Day 2", uid="101", uname="Hero", is_bot=True)],
                self.CH_RP: [
                    _msg(m_rp1, 70, "Hero Arena 1", uid="101", uname="Hero", is_bot=True),
                    _msg(m_rp2, 110, "Hero Arena 2", uid="101", uname="Hero", is_bot=True),
                ],
            }

            tgt_bid = "720002"
            tgt_path = _create_empty_backup(
                tmp_dir,
                tgt_bid,
                "MergeTarget",
                self.GUILD_ID,
                storage_mode="full",
                event_categories=[self.CAT_RP, self.CAT_EV],
            )
            import_service.import_from_backup_pre_sync(
                src_bid, src_path, tgt_bid, tgt_path, "full",
                ImportOptionsSchema(source_backup_id=src_bid, import_characters=True, import_curation=True),
            )

            with use_socket_free_asyncio():
                res = sync_server(
                    backup_id=tgt_bid,
                    backup_path=tgt_path,
                    token="test-bot-token",
                    transport=srv.make_transport(),
                )
            self.assertEqual(res["status"], "idle")

            with db_session(backup_id=tgt_bid, backup_path=tgt_path) as session:
                evs = session.query(EventModel).filter_by(backup_id=tgt_bid).order_by(EventModel.start_at.asc()).all()
                merged_ev = next((e for e in evs if e.name == "Two-Day Tournament"), None)
                self.assertIsNotNone(merged_ev)
                self.assertTrue(merged_ev.is_curated)
                ev_chan_dids = {sc.channel.discord_id for sc in merged_ev.scenes}
                self.assertEqual(ev_chan_dids, {self.CH_EV1, self.CH_EV2})

                # Incompatible RP roster_change merged issue at m_rp2 was pruned BEFORE indexing,
                # so Event indexing cleanly emitted and persisted the fresh unresolved `inactivity_gap`!
                remaining_m_rp2 = session.query(SceneIssueModel).filter_by(
                    backup_id=tgt_bid, candidate_message_id=m_rp2
                ).all()
                self.assertFalse(any(iss.reason == IssueReason.ROSTER_CHANGE.value for iss in remaining_m_rp2))
                inactivity_issues = [
                    iss for iss in remaining_m_rp2
                    if iss.reason == IssueReason.INACTIVITY_GAP.value and iss.resolved_at is None
                ]
                self.assertEqual(len(inactivity_issues), 1)
                self.assertEqual(inactivity_issues[0].kind, IssueKind.AUTO_SPLIT.value)

    def test_event_to_rp_unlinked_source_role_none_and_first_scene_split_preserved(self):
        """
        Tests:
        - Event -> RP transition drops incompatible imported `inactivity_gap` + `merged` issue
          BEFORE RP indexing so it does NOT suppress a newly detected RP `roster_change` issue.
        - `source_role=None` (unlinked issue in source DB) with RP-only `roster_change` + `merged`
          is rejected when target channel role is `session`, without suppressing a 6h session gap.
        - First-scene resolved RP `split` issue (`scene_pk=None, next_scene_pk=<rp_scene.pk>`)
          preserves `next_scene_pk` across `save_indexed_events()` at end of sync.
        - `_is_issue_compatible_with_role` handles `source_role=None` consistently across
          `scene`, `session`, and `event`.
        """
        # Direct unit checks for _is_issue_compatible_with_role when source_role is None
        self.assertFalse(
            import_service._is_issue_compatible_with_role(
                None, "session", IssueKind.SOFT_BOUNDARY.value, IssueReason.ROSTER_CHANGE.value, IssueResolution.MERGED.value
            )
        )
        self.assertFalse(
            import_service._is_issue_compatible_with_role(
                None, "event", IssueKind.SOFT_BOUNDARY.value, IssueReason.TUPPER_END_TAG.value, IssueResolution.MERGED.value
            )
        )
        self.assertFalse(
            import_service._is_issue_compatible_with_role(
                None, "scene", IssueKind.AUTO_SPLIT.value, IssueReason.INACTIVITY_GAP.value, IssueResolution.MERGED.value
            )
        )
        self.assertFalse(
            import_service._is_issue_compatible_with_role(
                None, "session", IssueKind.AUTO_SPLIT.value, IssueReason.INACTIVITY_GAP.value, IssueResolution.MERGED.value
            )
        )
        self.assertTrue(
            import_service._is_issue_compatible_with_role(
                None, "session", IssueKind.SOFT_BOUNDARY.value, IssueReason.ROSTER_CHANGE.value, IssueResolution.SPLIT.value
            )
        )
        self.assertTrue(
            import_service._is_issue_compatible_with_role(
                None, "event", IssueKind.SOFT_BOUNDARY.value, IssueReason.MANUAL.value, IssueResolution.MERGED.value
            )
        )

        # RP channel messages: first-scene resolved split at m_rp0, plus 4+4 roster_change at m_rc
        m_rp0 = _sf(1, 1)
        m_rp1 = _sf(2, 1)
        m_rp2 = _sf(3, 1)
        m_rp3 = _sf(4, 1)
        m_rc = _sf(45, 1)   # >=36h after m_rp3 (previously event inactivity_gap) AND Bob arrives for 4+4 roster_change!
        m_rp5 = _sf(46, 1)
        m_rp6 = _sf(47, 1)
        m_rp7 = _sf(48, 1)

        # Session channel messages: 6h gap at m_chat2 where source had unlinked (source_role=None) RP-only roster_change
        m_chat1 = _sf(60, 1)
        m_chat2 = _sf(66, 1)

        # Event channel message so save_indexed_events runs with active events
        m_ev = _sf(80, 1)

        with _temp_dir() as tmp_dir:
            src_bid = "730001"
            src_path = _create_empty_backup(
                tmp_dir,
                src_bid,
                "EventToRpSrc",
                self.GUILD_ID,
                storage_mode="full",
                event_categories=[self.CAT_RP, self.CAT_EV],
            )
            with db_session(backup_id=src_bid, backup_path=src_path) as session:
                c_ev_src = ChannelModel(backup_id=src_bid, discord_id=self.CAT_RP, type="GuildCategory", name="OldEv", position=0, path="OldEv")
                c_real_ev = ChannelModel(backup_id=src_bid, discord_id=self.CAT_EV, type="GuildCategory", name="RealEv", position=1, path="RealEv")
                session.add_all([c_ev_src, c_real_ev])
                session.flush()

                ch_rp = ChannelModel(
                    backup_id=src_bid, discord_id=self.CH_RP, type="GuildTextChat", parent_pk=c_ev_src.pk,
                    name="event-1", position=0, path="oldev.json", indexed_kind="event",
                )
                ch_ev = ChannelModel(
                    backup_id=src_bid, discord_id=self.CH_EV1, type="GuildTextChat", parent_pk=c_real_ev.pk,
                    name="event-2", position=0, path="realev.json", indexed_kind="event",
                )
                session.add_all([ch_rp, ch_ev])
                session.flush()

                c_hero = CharacterModel(backup_id=src_bid, char_id=1)
                c_alice = CharacterModel(backup_id=src_bid, char_id=2)
                c_bob = CharacterModel(backup_id=src_bid, char_id=3)
                session.add_all([c_hero, c_alice, c_bob])
                session.flush()
                session.add_all([
                    CharacterNameModel(character_pk=c_hero.pk, name="Hero", position=0),
                    CharacterNameModel(character_pk=c_alice.pk, name="Alice", position=0),
                    CharacterNameModel(character_pk=c_bob.pk, name="Bob", position=0),
                ])

                ev_src = EventModel(
                    backup_id=src_bid, event_key="ev-1", name="Old Event",
                    status="open", start_at=_dt(1), end_at=_dt(48), message_count=8, is_curated=False,
                )
                session.add(ev_src)
                session.flush()
                sc_ev_src = SceneModel(
                    backup_id=src_bid, channel_pk=ch_rp.pk, category_pk=c_ev_src.pk, event_pk=ev_src.pk,
                    kind="event", status="open", start_message_id=m_rp0, end_message_id=m_rp7,
                    message_count=8, start_at=_dt(1), end_at=_dt(48), start_author_id="1", end_author_id="1",
                )
                session.add(sc_ev_src)
                session.flush()

                session.add_all([
                    # 1. Event inactivity_gap + merged at m_rc -> incompatible when CAT_RP becomes RP!
                    SceneIssueModel(
                        backup_id=src_bid, scene_pk=sc_ev_src.pk, next_scene_pk=None,
                        kind=IssueKind.AUTO_SPLIT.value, reason=IssueReason.INACTIVITY_GAP.value,
                        candidate_message_id=m_rc, created_at=_dt(45),
                        resolved_at=_dt(45), resolution=IssueResolution.MERGED.value,
                    ),
                    # 2. First-scene resolved 'split' at m_rp0 -> must preserve next_scene_pk across save_indexed_events!
                    SceneIssueModel(
                        backup_id=src_bid, scene_pk=None, next_scene_pk=sc_ev_src.pk,
                        kind=IssueKind.SOFT_BOUNDARY.value, reason=IssueReason.MANUAL.value,
                        candidate_message_id=m_rp0, created_at=_dt(1),
                        resolved_at=_dt(1), resolution=IssueResolution.SPLIT.value,
                    ),
                    # 3. Unlinked (scene_pk=None, next_scene_pk=None, source_role=None) RP-only issue at m_chat2 ->
                    #    must be rejected when target channel is "session"!
                    SceneIssueModel(
                        backup_id=src_bid, scene_pk=None, next_scene_pk=None,
                        kind=IssueKind.SOFT_BOUNDARY.value, reason=IssueReason.ROSTER_CHANGE.value,
                        candidate_message_id=m_chat2, created_at=_dt(66),
                        resolved_at=_dt(66), resolution=IssueResolution.MERGED.value,
                    ),
                ])

            # Seed source skeleton for m_chat2 WITHOUT a ChannelModel (so source_role is None, channel_did is known)
            upsert_channel_skeletons(
                src_bid,
                src_path,
                self.CH_EXCL,
                build_skeletons_from_messages(
                    [_msg(m_chat2, 66, "Hero in chat", uid="101", uname="Hero", is_bot=True)],
                    self.CH_EXCL,
                ),
            )

            srv = MockDiscordGuild(guild_id=self.GUILD_ID)
            srv.channels = [
                {"id": self.CAT_RP, "type": 4, "name": "RPNow", "position": 0},
                {"id": self.CAT_EXCL, "type": 4, "name": "ChatNow", "position": 1},
                {"id": self.CAT_EV, "type": 4, "name": "Events", "position": 2},
                {"id": self.CH_RP, "type": 0, "parent_id": self.CAT_RP, "name": "rp-room", "position": 0, "last_message_id": m_rp7},
                {"id": self.CH_EXCL, "type": 0, "parent_id": self.CAT_EXCL, "name": "chat-room", "position": 0, "last_message_id": m_chat2},
                {"id": self.CH_EV1, "type": 0, "parent_id": self.CAT_EV, "name": "ev-room", "position": 0, "last_message_id": m_ev},
            ]
            srv.messages_by_channel = {
                self.CH_RP: [
                    _msg(m_rp0, 1, "Hero 1", uid="101", uname="Hero", is_bot=True),
                    _msg(m_rp1, 2, "Alice 1", uid="102", uname="Alice", is_bot=True),
                    _msg(m_rp2, 3, "Hero 2", uid="101", uname="Hero", is_bot=True),
                    _msg(m_rp3, 4, "Alice 2", uid="102", uname="Alice", is_bot=True),
                    _msg(m_rc, 45, "Bob arrives", uid="103", uname="Bob", is_bot=True),
                    _msg(m_rp5, 46, "Hero 3", uid="101", uname="Hero", is_bot=True),
                    _msg(m_rp6, 47, "Bob 2", uid="103", uname="Bob", is_bot=True),
                    _msg(m_rp7, 48, "Hero 4", uid="101", uname="Hero", is_bot=True),
                ],
                self.CH_EXCL: [
                    _msg(m_chat1, 60, "Hero chat 1", uid="101", uname="Hero", is_bot=True),
                    _msg(m_chat2, 66, "Hero chat 2", uid="101", uname="Hero", is_bot=True),
                ],
                self.CH_EV1: [
                    _msg(m_ev, 80, "Hero ev", uid="101", uname="Hero", is_bot=True),
                ],
            }

            tgt_bid = "730002"
            tgt_path = _create_empty_backup(
                tmp_dir,
                tgt_bid,
                "EventToRpTgt",
                self.GUILD_ID,
                storage_mode="full",
                chatroom_categories=[self.CAT_EXCL],
                event_categories=[self.CAT_EV],
            )
            import_service.import_from_backup_pre_sync(
                src_bid,
                src_path,
                tgt_bid,
                tgt_path,
                "full",
                ImportOptionsSchema(source_backup_id=src_bid, import_characters=True, import_curation=True),
            )

            with use_socket_free_asyncio():
                res = sync_server(
                    backup_id=tgt_bid,
                    backup_path=tgt_path,
                    token="test-bot-token",
                    transport=srv.make_transport(),
                )
            self.assertEqual(res["status"], "idle")

            with db_session(backup_id=tgt_bid, backup_path=tgt_path) as session:
                ch_rp_row = session.query(ChannelModel).filter_by(backup_id=tgt_bid, discord_id=self.CH_RP).one()
                ch_chat_row = session.query(ChannelModel).filter_by(backup_id=tgt_bid, discord_id=self.CH_EXCL).one()

                # 1. RP channel: incompatible inactivity_gap pruned; fresh RP roster_change detected at m_rc!
                rp_scenes = (
                    session.query(SceneModel)
                    .filter_by(backup_id=tgt_bid, channel_pk=ch_rp_row.pk)
                    .order_by(SceneModel.start_at.asc())
                    .all()
                )
                self.assertEqual(len(rp_scenes), 1)
                self.assertEqual(rp_scenes[0].kind, SceneKind.SCENE.value)

                m_rc_issues = session.query(SceneIssueModel).filter_by(
                    backup_id=tgt_bid, candidate_message_id=m_rc
                ).all()
                self.assertFalse(any(i.reason == IssueReason.INACTIVITY_GAP.value for i in m_rc_issues))
                self.assertTrue(
                    any(
                        i.reason == IssueReason.ROSTER_CHANGE.value and i.resolved_at is None and i.scene_pk == rp_scenes[0].pk
                        for i in m_rc_issues
                    )
                )

                # 2. First-scene resolved RP 'split' at m_rp0 MUST still have next_scene_pk == rp_scenes[0].pk
                #    after save_indexed_events() ran!
                first_split_iss = session.query(SceneIssueModel).filter_by(
                    backup_id=tgt_bid, candidate_message_id=m_rp0
                ).one()
                self.assertIsNone(first_split_iss.scene_pk)
                self.assertEqual(first_split_iss.next_scene_pk, rp_scenes[0].pk)

                # 3. Chatroom channel: source_role=None RP-only roster_change at m_chat2 was rejected,
                #    leaving 2 separate sessions across the 6h gap and 0 SceneIssueModel at m_chat2!
                chat_sessions = (
                    session.query(SceneModel)
                    .filter_by(backup_id=tgt_bid, channel_pk=ch_chat_row.pk)
                    .order_by(SceneModel.start_at.asc())
                    .all()
                )
                self.assertEqual(len(chat_sessions), 2)
                self.assertEqual(chat_sessions[0].kind, SceneKind.SESSION.value)
                self.assertEqual(
                    session.query(SceneIssueModel).filter_by(backup_id=tgt_bid, candidate_message_id=m_chat2).count(),
                    0,
                )


class TestSelectiveImportEndpoints(unittest.TestCase):
    """Tests POST /api/codices selective import guards, RBAC, rollback, and audit logging."""

    GUILD_A = TEST_SERVER_ID
    GUILD_B = OTHER_SERVER_ID
    INST_ADMIN_ID = "100000000000000099"

    def _seed_source_backup(
        self,
        tmp_dir: str,
        bid: str,
        *,
        server_id: str,
        storage_mode: str = "offline",
        sync_status: str = "idle",
    ) -> Path:
        now_utc = datetime.now(timezone.utc)
        b_dir = Path(tmp_dir) / "Backups" / f"Src_{bid}"
        b_dir.mkdir(parents=True, exist_ok=True)
        save_backup_config_dict(
            backup_id=bid,
            backup_path=b_dir.as_posix(),
            config_data={
                "admin": {
                    "serverId": server_id,
                    "serverName": "Source Guild",
                    "backupName": f"Src_{bid}",
                    "storageMode": storage_mode,
                    "path": f"Backups/Src_{bid}",
                },
                "rbac": {
                    "adminRoleIds": ["100000000000000001"],
                    "blockedUserIds": ["900000000000000777"],
                },
            },
            create_db_if_missing=True,
        )
        with db_session(backup_id=bid, backup_path=b_dir.as_posix()) as session:
            b = session.query(BackupModel).filter_by(backup_id=bid).one()
            b.sync_status = sync_status

            w = WriterModel(backup_id=bid, display_name="WriterSrc", discord_user_id="500000000000000001")
            session.add(w)
            session.flush()
            c = CharacterModel(backup_id=bid, char_id=7, writer_pk=w.pk)
            session.add(c)
            session.flush()
            session.add(CharacterNameModel(character_pk=c.pk, name="HeroSrc", position=0))

            cat = ChannelModel(
                backup_id=bid, discord_id="1001", type="GuildCategory", name="RP", position=0, path="RP"
            )
            session.add(cat)
            session.flush()
            ch = ChannelModel(
                backup_id=bid, discord_id="2001", type="GuildTextChat", parent_pk=cat.pk, name="tavern", position=0, path="2001.json"
            )
            session.add(ch)
            session.flush()
            session.add(
                FlaggedMessageModel(
                    backup_id=bid,
                    message_id="900000000000000901",
                    channel_pk=ch.pk,
                    kind=FlaggedKind.MANUAL.value,
                    content="Manual flagged msg",
                    author={"id": "7", "name": "HeroSrc", "isBot": True},
                    flagged_at=now_utc,
                )
            )
            session.add(
                BackupRbacEntryModel(
                    backup_id=bid,
                    target_type="user",
                    access_level="curator",
                    discord_id="500000000000000001",
                )
            )
        t.invalidate_backups_index_cache()
        return b_dir

    def test_create_backup_import_guards_rbac_rollback_and_audit(self):
        import server as server_mod
        from db.audit_models import AuditLog
        from db.session import audit_db_session

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                src_ok = "888000101"
                src_other_guild = "888000102"
                src_syncing = "888000103"
                src_outdated = "888000104"

                self._seed_source_backup(tmp_dir, src_ok, server_id=self.GUILD_A, storage_mode="offline")
                self._seed_source_backup(tmp_dir, src_other_guild, server_id=self.GUILD_B, storage_mode="full")
                self._seed_source_backup(tmp_dir, src_syncing, server_id=self.GUILD_A, storage_mode="full", sync_status="syncing")
                dir_outdated = self._seed_source_backup(tmp_dir, src_outdated, server_id=self.GUILD_A, storage_mode="full")
                with db_session(backup_id=src_outdated, backup_path=dir_outdated.as_posix()) as session:
                    sv = session.query(SchemaVersionModel).order_by(SchemaVersionModel.version.desc()).first()
                    sv.version = CURRENT_SCHEMA_VERSION - 1
                close_all_engines()

                inst_tok = make_jwt(
                    {
                        "sub": self.INST_ADMIN_ID,
                        "username": "InstAdmin",
                        "auth_method": "discord",
                        "authorized_guilds": [],
                        "csrf": "inst-csrf",
                    }
                )
                reg_tok = make_jwt(
                    {
                        "sub": "900000000000000777",
                        "username": "BlockedOrNonAdmin",
                        "auth_method": "discord",
                        "authorized_guilds": [{"id": self.GUILD_A}],
                        "csrf": "reg-csrf",
                    }
                )
                hdr_inst = {"Origin": "http://localhost:5173", "X-CSRF-Token": "inst-csrf"}
                hdr_reg = {"Origin": "http://localhost:5173", "X-CSRF-Token": "reg-csrf"}

                base_payload = {
                    "admin": {
                        "serverId": self.GUILD_A,
                        "serverName": "Source Guild",
                        "backupName": "Imported Target",
                        "storageMode": "full",
                    },
                }

                with patch.dict(
                    os.environ,
                    {
                        "SOCRATES_DATA_DIR": tmp_dir,
                        "JWT_SECRET": STRONG_TEST_SECRET,
                        "SOCRATES_ENV": "test",
                        "SOCRATES_INSTANCE_ADMINS": self.INST_ADMIN_ID,
                    },
                    clear=False,
                ), patch.object(
                    server_mod, "_get_effective_bot_guilds", return_value={self.GUILD_A}
                ), patch.object(
                    server_mod, "run_script_in_background"
                ) as mock_bg:
                    t.invalidate_backups_index_cache()
                    with make_test_client(server_mod.app) as client:
                        # 1. import_curation=True without import_characters=True -> 422,
                        #    and path-traversal source_backup_id -> 422
                        r_422 = client.post(
                            "/api/codices",
                            json={
                                **base_payload,
                                "import_options": {
                                    "source_backup_id": src_ok,
                                    "import_curation": True,
                                    "import_characters": False,
                                },
                            },
                            cookies={"__session": inst_tok},
                            headers=hdr_inst,
                        )
                        self.assertEqual(r_422.status_code, 422)

                        r_trav = client.post(
                            "/api/codices",
                            json={
                                **base_payload,
                                "import_options": {
                                    "source_backup_id": "../evil",
                                    "import_characters": True,
                                },
                            },
                            cookies={"__session": inst_tok},
                            headers=hdr_inst,
                        )
                        self.assertEqual(r_trav.status_code, 422)

                        # 2. storageMode="offline" rejected for new Discord backup -> 400
                        r_offline_mode = client.post(
                            "/api/codices",
                            json={"admin": {"serverId": self.GUILD_A, "backupName": "Off", "storageMode": "offline"}},
                            cookies={"__session": inst_tok},
                            headers=hdr_inst,
                        )
                        self.assertEqual(r_offline_mode.status_code, 400)

                        # 3. Non-instance-admin rejected -> 403
                        r_non_admin = client.post(
                            "/api/codices",
                            json={
                                **base_payload,
                                "import_options": {"source_backup_id": src_ok, "import_characters": True},
                            },
                            cookies={"__session": reg_tok},
                            headers=hdr_reg,
                        )
                        self.assertEqual(r_non_admin.status_code, 403)

                        # 4. Non-admin without read access on source_backup_id (even if create guard bypassed) -> 403
                        with patch.object(
                            server_mod,
                            "_ensure_instance_admin",
                            return_value={
                                "sub": "900000000000000777",
                                "username": "BlockedUser",
                                "auth_method": "discord",
                                "authorized_guilds": [{"id": self.GUILD_A}],
                            },
                        ):
                            server_mod.app.dependency_overrides[server_mod.require_instance_admin] = (
                                lambda: {
                                    "sub": "900000000000000777",
                                    "username": "BlockedUser",
                                    "auth_method": "discord",
                                    "authorized_guilds": [{"id": self.GUILD_A}],
                                }
                            )
                            try:
                                r_src_rbac = client.post(
                                    "/api/codices",
                                    json={
                                        **base_payload,
                                        "import_options": {"source_backup_id": src_ok, "import_characters": True},
                                    },
                                    cookies={"__session": reg_tok},
                                    headers=hdr_reg,
                                )
                                self.assertEqual(r_src_rbac.status_code, 403)
                            finally:
                                server_mod.app.dependency_overrides.pop(server_mod.require_instance_admin, None)

                        # 5. Missing source -> 404
                        r_404 = client.post(
                            "/api/codices",
                            json={
                                **base_payload,
                                "import_options": {"source_backup_id": "999999999", "import_characters": True},
                            },
                            cookies={"__session": inst_tok},
                            headers=hdr_inst,
                        )
                        self.assertEqual(r_404.status_code, 404)

                        # 6. server_id mismatch -> 400
                        r_mismatch = client.post(
                            "/api/codices",
                            json={
                                **base_payload,
                                "import_options": {"source_backup_id": src_other_guild, "import_characters": True},
                            },
                            cookies={"__session": inst_tok},
                            headers=hdr_inst,
                        )
                        self.assertEqual(r_mismatch.status_code, 400)

                        # 7. Source syncing -> 409
                        r_syncing = client.post(
                            "/api/codices",
                            json={
                                **base_payload,
                                "import_options": {"source_backup_id": src_syncing, "import_characters": True},
                            },
                            cookies={"__session": inst_tok},
                            headers=hdr_inst,
                        )
                        self.assertEqual(r_syncing.status_code, 409)

                        # 8. Outdated source schema (< 8) -> 400
                        r_outdated = client.post(
                            "/api/codices",
                            json={
                                **base_payload,
                                "import_options": {"source_backup_id": src_outdated, "import_characters": True},
                            },
                            cookies={"__session": inst_tok},
                            headers=hdr_inst,
                        )
                        self.assertEqual(r_outdated.status_code, 400)

                        # Verify zero zombie directories were created by rejected calls
                        existing_dirs = sorted(p.name for p in (Path(tmp_dir) / "Backups").iterdir())
                        self.assertEqual(
                            existing_dirs,
                            sorted([f"Src_{src_ok}", f"Src_{src_other_guild}", f"Src_{src_syncing}", f"Src_{src_outdated}"]),
                        )

                        # 9. Rollback on pre-sync import error leaves zero zombie folders
                        with patch.object(
                            server_mod.import_service,
                            "import_from_backup_pre_sync",
                            side_effect=RuntimeError("Simulated import failure"),
                        ):
                            r_fail = client.post(
                                "/api/codices",
                                json={
                                    **base_payload,
                                    "import_options": {"source_backup_id": src_ok, "import_characters": True},
                                },
                                cookies={"__session": inst_tok},
                                headers=hdr_inst,
                            )
                            self.assertEqual(r_fail.status_code, 500)
                        existing_after_fail = sorted(p.name for p in (Path(tmp_dir) / "Backups").iterdir())
                        self.assertEqual(existing_after_fail, existing_dirs)
                        mock_bg.assert_not_called()

                        # 10. Successful import from OFFLINE source -> pre-sync DB + .pending_curation_import.json + audit log
                        r_ok = client.post(
                            "/api/codices",
                            json={
                                "admin": {
                                    **base_payload["admin"],
                                    "verbosity": {"debugFiles": True},
                                },
                                "import_options": {
                                    "source_backup_id": src_ok,
                                    "import_characters": True,
                                    "import_writers": True,
                                    "import_curation": True,
                                    "import_rbac": True,
                                },
                            },
                            cookies={"__session": inst_tok},
                            headers=hdr_inst,
                        )
                        self.assertEqual(r_ok.status_code, 200)
                        body = r_ok.json()
                        new_bid = body["backup_id"]
                        new_dir = Path(tmp_dir) / body["path"]
                        self.assertIn("import_summary", body)
                        self.assertEqual(body["import_summary"]["characters"], 1)
                        self.assertEqual(body["import_summary"]["writers"], 1)
                        self.assertEqual(body["import_summary"]["flagged_messages"], 1)
                        self.assertEqual(body["import_summary"]["rbac_entries"], 3)
                        self.assertTrue((new_dir / "Info" / ".pending_curation_import.json").is_file())
                        self.assertTrue((new_dir / "Info" / "backup_config.json").is_file())
                        info_cfg_json = json.loads((new_dir / "Info" / "backup_config.json").read_text(encoding="utf-8"))
                        self.assertNotIn("import_options", info_cfg_json)
                        self.assertNotIn("import_options", info_cfg_json.get("admin", {}))
                        mock_bg.assert_called_once_with("sync_server.py", new_bid)

                        with db_session(backup_id=new_bid, backup_path=new_dir.as_posix()) as session:
                            b_persisted = session.query(BackupModel).filter_by(backup_id=new_bid).one()
                            self.assertFalse(hasattr(b_persisted, "import_options"))
                            self.assertTrue(b_persisted.debug_files)
                            self.assertEqual(session.query(CharacterModel).filter_by(backup_id=new_bid).count(), 1)
                            self.assertEqual(session.query(WriterModel).filter_by(backup_id=new_bid).count(), 1)
                            self.assertEqual(session.query(FlaggedMessageModel).filter_by(backup_id=new_bid).count(), 1)
                            self.assertEqual(session.query(BackupRbacEntryModel).filter_by(backup_id=new_bid).count(), 3)

                        # Audit log backup.create records import_options metadata
                        with audit_db_session(backup_dir=new_dir.as_posix()) as a_sess:
                            aud = a_sess.query(AuditLog).filter_by(action="backup.create", target_id=new_bid).one()
                            after_data = json.loads(aud.after_json)
                            meta_data = json.loads(aud.metadata_json)
                            self.assertEqual(after_data["import_options"]["source_backup_id"], src_ok)
                            self.assertTrue(after_data["import_options"]["import_curation"])
                            self.assertEqual(meta_data["import_options"]["counts"]["characters"], 1)

                        # 11. PUT /config never chokes if import_options is included in payload
                        with db_session(backup_id=new_bid, backup_path=new_dir.as_posix()) as session:
                            session.query(BackupModel).filter_by(backup_id=new_bid).one().sync_status = "idle"
                        r_cfg = client.put(
                            f"/api/codices/{new_bid}/config",
                            json={
                                "admin": {"backupName": "Updated After Import"},
                                "import_options": {"source_backup_id": src_ok, "import_characters": True},
                            },
                            cookies={"__session": inst_tok},
                            headers=hdr_inst,
                        )
                        self.assertEqual(r_cfg.status_code, 200)
            finally:
                close_all_engines()
                t.invalidate_backups_index_cache()


if __name__ == "__main__":
    unittest.main()
