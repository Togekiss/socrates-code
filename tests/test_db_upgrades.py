import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

# Ensure src and project root are in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
for p in (SRC_DIR.as_posix(), PROJECT_ROOT.as_posix()):
    if p not in sys.path:
        sys.path.insert(0, p)

from unittest.mock import patch
from sqlalchemy import inspect
from tests.test_env import skip_in_production_or_missing_fixture
from tests.fixture_constants import (
    CAT_CURRENT_EVENT_ID,
    CAT_CURRENT_EVENT_NAME,
    CAT_EVENT_STORAGE_NAME,
    CAT_GROUP_CHATS_ID,
    CAT_GROUP_CHATS_NAME,
    CAT_GROUP_CHATS_PATH,
    CAT_RP_BAR_ID,
    CAT_RP_BAR_NAME,
    CAT_RP_BAR_PATH,
    CAT_TEXT_AND_CALLS_ID,
    CAT_TEXT_AND_CALLS_NAME,
    IGNORED_CATEGORIES_COUNT,
    TEST_BACKUP_ID,
    TEST_BACKUP_NAME,
    TEST_BACKUP_REL_PATH,
    TEST_SEED_DIR_NAME,
    TEST_SERVER_ID,
)
DATA_ROOT = Path(os.environ.get("SOCRATES_DATA_DIR") or PROJECT_ROOT.as_posix())
from tests.reset_test_backup import reset_test_backup
from tests.seed_test_backup import seed_v5_test_backup
from db.test_backup_service import seed_test_backup
from db.models import (
    Base,
    CURRENT_SCHEMA_VERSION,
    BackupCategoryConfigModel,
    BackupModel,
    BackupRbacEntryModel,
    CategoryConfigKind,
    ChannelModel,
    CharacterModel,
    FlaggedMessageModel,
    RbacAccessLevel,
    RbacTargetType,
    SceneIssueModel,
    SceneModel,
    SceneParticipantModel,
    SeenDiscordUserModel,
    WriterModel,
)
from db.skeleton_models import MessageSkeletonModel, SkeletonFlags
from db.session import (
    db_session,
    skeleton_db_session,
    get_db_schema_version,
    get_engine,
    get_sqlite_path,
    get_skeleton_sqlite_path,
    close_all_engines,
)
from db.snapshots import (
    export_backup_config_snapshot,
    export_backup_info_snapshot,
    export_character_list_snapshot,
)
from db.upgrade import upgrade_single_backup
from models.backup_context import BackupContext
from utils import tricks as t


def _get_schema_version(backup_path: str) -> int:
    return get_db_schema_version(get_engine(backup_path=backup_path))
from server import (
    get_backup_info,
    upgrade_backup_database,
    upgrade_all_databases,
)


@skip_in_production_or_missing_fixture()
class TestUpgradeAndSchemaEndpoints(unittest.TestCase):
    """Tests for schema outdated detection and upgrade endpoints."""

    TEST_BACKUP_ID = TEST_BACKUP_ID

    @classmethod
    def setUpClass(cls):
        reset_test_backup()
        seed_test_backup(cls.TEST_BACKUP_ID)

    @classmethod
    def tearDownClass(cls):
        close_all_engines()
        reset_test_backup()

    def test_schema_version_in_get_backup_info(self):
        """Test that get_backup_info returns schema_version and outdated status."""
        info = get_backup_info(self.TEST_BACKUP_ID)
        self.assertIn("schema_version", info)
        self.assertIn("current_schema_version", info)
        self.assertIn("is_schema_outdated", info)
        self.assertEqual(info["current_schema_version"], CURRENT_SCHEMA_VERSION)
        self.assertIsInstance(info["schema_version"], int)
        self.assertIsInstance(info["is_schema_outdated"], bool)
        self.assertEqual(info["is_schema_outdated"], info["schema_version"] < CURRENT_SCHEMA_VERSION)

    def test_upgrade_backup_database_endpoint(self):
        """Test POST /api/codices/{backup_id}/upgrade."""
        res = upgrade_backup_database(self.TEST_BACKUP_ID)
        self.assertEqual(res["status"], "success")
        self.assertIn("Database upgraded successfully", res["message"])
        self.assertIn("report", res)
        self.assertEqual(res["report"]["new_version"], CURRENT_SCHEMA_VERSION)

    def test_upgrade_all_databases_endpoint(self):
        """Test POST /api/admin/upgrade-all."""
        with patch("utils.tricks.get_backups_index") as mock_index:
            mock_index.return_value = [
                {
                    "backup_id": self.TEST_BACKUP_ID,
                    "backup_name": TEST_BACKUP_NAME,
                    "path": TEST_BACKUP_REL_PATH,
                }
            ]
            res = upgrade_all_databases()
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["message"], "All databases upgraded successfully.")


@skip_in_production_or_missing_fixture()
class TestSchemaV5AndV6ToCurrentUpgrade(unittest.TestCase):
    """Tests legacy Schema v5/v6 -> current Schema (v8) + skeletons.sqlite upgrade and rollback."""

    TEST_BACKUP_ID = TEST_BACKUP_ID

    def tearDown(self):
        close_all_engines()

    def test_16_schema_upgrade_v1_to_v2_migration(self):
        """Tests that populate_schema migrates v1 values ('accepted', 'possible_split', drops details) to current schema."""
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session
        from db.upgrade import populate_schema

        mem_engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(bind=mem_engine)

        extracted_v1 = {
            "backups": [{"backup_id": "test_v1", "backup_name": "Test V1"}],
            "exports": [{"pk": 1, "backup_id": "test_v1", "scope": "base"}],
            "channels": [{"pk": 1, "export_pk": 1, "discord_id": "111", "type": "GuildTextChat", "name": "c1", "position": 0, "path": "c1.json"}],
            "scenes": [
                {
                    "pk": 1,
                    "backup_id": "test_v1",
                    "scene_key": "1-1",
                    "channel_pk": 1,
                    "category_pk": 1,
                    "status": "closed",
                    "start_message_id": "m1",
                    "end_message_id": "m2",
                    "start_index": 0,
                    "end_index": 10,
                    "start_at": "2026-01-01T10:00:00Z",
                    "end_at": "2026-01-01T11:00:00Z",
                    "start_author_id": "1",
                    "end_author_id": "2",
                }
            ],
            "scene_issues": [
                {
                    "backup_id": "test_v1",
                    "scene_pk": 1,
                    "next_scene_pk": None,
                    "kind": "possible_split",
                    "reason": "start_tag_same_roster",
                    "candidate_message_id": "m5",
                    "candidate_index": 5,
                    "details": {"some_legacy": "data"},
                    "created_at": "2026-01-01T10:30:00Z",
                    "resolved_at": "2026-01-01T12:00:00Z",
                    "resolution": "accepted",
                },
                {
                    "backup_id": "test_v1",
                    "scene_pk": 1,
                    "next_scene_pk": None,
                    "kind": "auto_split",
                    "reason": "separate_roster",
                    "candidate_message_id": "m8",
                    "candidate_index": 8,
                    "details": {"another": "legacy"},
                    "created_at": "2026-01-01T10:45:00Z",
                    "resolved_at": "2026-01-01T12:00:00Z",
                    "resolution": "accepted",
                },
            ],
        }

        metrics = populate_schema(mem_engine, extracted_v1, "test_v1", 1, target_schema_version=CURRENT_SCHEMA_VERSION)
        self.assertEqual(get_db_schema_version(mem_engine), CURRENT_SCHEMA_VERSION)
        self.assertEqual(metrics["scene_issues"], 2)

        with Session(mem_engine) as mem_session:
            issues = mem_session.query(SceneIssueModel).order_by(SceneIssueModel.pk).all()
            self.assertEqual(len(issues), 2)

            iss1 = issues[0]
            self.assertEqual(iss1.kind, "soft_boundary")
            self.assertEqual(iss1.resolution, "merged")
            self.assertFalse(hasattr(iss1, "details") and getattr(iss1, "details") is not None)

            iss2 = issues[1]
            self.assertEqual(iss2.kind, "auto_split")
            self.assertEqual(iss2.resolution, "split")

        mem_engine.dispose()

    def test_v5_to_current_upgrade_preserves_data_and_builds_skeletons(self):
        import sqlite3
        clean_dir = DATA_ROOT / "Backups" / TEST_SEED_DIR_NAME
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_backup = Path(tmpdir) / "testing-codex-v5"
            shutil.copytree(clean_dir, tmp_backup)

            try:
                seed_v5_test_backup(backup_id=self.TEST_BACKUP_ID, backup_path=str(tmp_backup))
                backup_sqlite = Path(get_sqlite_path(str(tmp_backup)))
                skeleton_sqlite = Path(get_skeleton_sqlite_path(str(tmp_backup)))
                self.assertTrue(backup_sqlite.exists())
                self.assertFalse(skeleton_sqlite.exists())
                self.assertEqual(_get_schema_version(str(tmp_backup)), 5)

                conn = sqlite3.connect(backup_sqlite.as_posix())
                try:
                    v5_writers = conn.execute("SELECT COUNT(*) FROM writers").fetchone()[0]
                    v5_chars = conn.execute("SELECT COUNT(*) FROM characters").fetchone()[0]
                    v5_scenes = conn.execute("SELECT COUNT(*) FROM scenes").fetchone()[0]
                    v5_resolved_issues = conn.execute(
                        "SELECT COUNT(*) FROM scene_issues WHERE resolved_at IS NOT NULL"
                    ).fetchone()[0]
                    v5_overrides = conn.execute(
                        "SELECT COUNT(*) FROM flagged_messages WHERE resolution = 'override'"
                    ).fetchone()[0]
                finally:
                    conn.close()

                close_all_engines()
                report = upgrade_single_backup(
                    {
                        "backup_id": self.TEST_BACKUP_ID,
                        "backup_name": "testing-codex-v5",
                        "path": str(tmp_backup),
                    }
                )
                self.assertEqual(report["old_version"], 5)
                self.assertEqual(report["new_version"], CURRENT_SCHEMA_VERSION)
                self.assertFalse(report["dry_run"])
                self.assertEqual(_get_schema_version(str(tmp_backup)), CURRENT_SCHEMA_VERSION)
                self.assertTrue(skeleton_sqlite.exists(), "Upgrade must create skeletons.sqlite when Data/*.json exist")

                with db_session(backup_path=str(tmp_backup)) as session:
                    tables = set(inspect(session.bind).get_table_names())
                    self.assertNotIn("exports", tables)
                    self.assertNotIn("backup_steps", tables)
                    self.assertIn("seen_discord_users", tables)
                    self.assertIn("backup_category_configs", tables)
                    self.assertIn("backup_rbac_entries", tables)

                    backup = session.query(BackupModel).filter(
                        BackupModel.backup_id == self.TEST_BACKUP_ID
                    ).first()
                    self.assertIsNotNone(backup)
                    self.assertEqual(backup.storage_mode, "full")
                    self.assertEqual(backup.sync_status, "idle")
                    self.assertIsNotNone(backup.last_synced_at)
                    self.assertEqual(backup.path, TEST_BACKUP_REL_PATH)
                    self.assertTrue(backup.keep_mode)
                    self.assertTrue(backup.log_info)
                    self.assertTrue(backup.log_debug)
                    self.assertTrue(backup.log_console)
                    self.assertTrue(backup.log_file)
                    self.assertFalse(backup.debug_files)

                    cat_rows = session.query(BackupCategoryConfigModel).filter(
                        BackupCategoryConfigModel.backup_id == self.TEST_BACKUP_ID
                    ).all()
                    keep_refs = [r.category_ref for r in cat_rows if r.kind == CategoryConfigKind.KEEP.value]
                    ignore_refs = [r.category_ref for r in cat_rows if r.kind == CategoryConfigKind.IGNORE.value]
                    chatroom_refs = [r.category_ref for r in cat_rows if r.kind == CategoryConfigKind.CHATROOM.value]
                    event_refs = [r.category_ref for r in cat_rows if r.kind == CategoryConfigKind.EVENT.value]

                    self.assertIn(CAT_RP_BAR_ID, keep_refs)
                    self.assertIn(CAT_GROUP_CHATS_ID, keep_refs)
                    self.assertIn(CAT_TEXT_AND_CALLS_ID, keep_refs)
                    self.assertIn(CAT_CURRENT_EVENT_ID, keep_refs)
                    self.assertNotIn(CAT_RP_BAR_NAME, keep_refs)
                    self.assertNotIn(CAT_GROUP_CHATS_NAME, keep_refs)
                    self.assertIn(CAT_EVENT_STORAGE_NAME, keep_refs)
                    self.assertEqual(chatroom_refs, [CAT_GROUP_CHATS_ID])
                    self.assertEqual(event_refs, [CAT_CURRENT_EVENT_ID, CAT_EVENT_STORAGE_NAME])
                    self.assertEqual(len(ignore_refs), IGNORED_CATEGORIES_COUNT)
                    self.assertEqual(report["metrics"]["category_configs_count"], len(cat_rows))
                    self.assertEqual(report["metrics"]["rbac_entries_count"], 0)
                    self.assertFalse((tmp_backup / "Info" / "backup_config.json").exists())

                    channels = session.query(ChannelModel).filter(
                        ChannelModel.backup_id == self.TEST_BACKUP_ID
                    ).all()
                    self.assertGreater(len(channels), 0)

                    self.assertEqual(session.query(WriterModel).count(), v5_writers)
                    self.assertEqual(session.query(CharacterModel).count(), v5_chars)
                    self.assertEqual(session.query(SceneModel).count(), v5_scenes)
                    self.assertEqual(
                        session.query(SceneIssueModel).filter(SceneIssueModel.resolved_at.isnot(None)).count(),
                        v5_resolved_issues,
                    )
                    overrides = session.query(FlaggedMessageModel).filter(
                        FlaggedMessageModel.resolution == "override"
                    ).all()
                    self.assertEqual(len(overrides), v5_overrides)
                    self.assertTrue(any(o.override_flags is not None for o in overrides))

                    scene_counts = [s.message_count for s in session.query(SceneModel).all()]
                    self.assertTrue(all(c >= 0 for c in scene_counts))
                    self.assertTrue(any(c > 0 for c in scene_counts))
                    part_counts = [p.message_count for p in session.query(SceneParticipantModel).all()]
                    self.assertTrue(any(c >= 1 for c in part_counts))

                    seen_users = session.query(SeenDiscordUserModel).filter(
                        SeenDiscordUserModel.backup_id == self.TEST_BACKUP_ID
                    ).all()
                    self.assertGreater(len(seen_users), 0)

                with skeleton_db_session(backup_path=str(tmp_backup)) as skel_session:
                    skels = skel_session.query(MessageSkeletonModel).all()
                    self.assertGreater(len(skels), 0)
                    self.assertTrue(any((s.flags & int(SkeletonFlags.IS_TUPPER)) != 0 and s.author_id < 10000 for s in skels))
            finally:
                close_all_engines()

    def test_v5_to_current_upgrade_rollback_restores_bak_on_failure(self):
        clean_dir = DATA_ROOT / "Backups" / TEST_SEED_DIR_NAME
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_backup = Path(tmpdir) / "testing-codex-v5-rollback"
            shutil.copytree(clean_dir, tmp_backup)
            try:
                seed_v5_test_backup(backup_id=self.TEST_BACKUP_ID, backup_path=str(tmp_backup))
                backup_sqlite = Path(get_sqlite_path(str(tmp_backup)))
                skeleton_sqlite = Path(get_skeleton_sqlite_path(str(tmp_backup)))
                close_all_engines()

                from utils import exceptions as exc
                with patch("db.upgrade._populate_skeletons_and_collect_users", side_effect=RuntimeError("simulated upgrade failure")):
                    with self.assertRaises(exc.DatabaseUpgradeError):
                        upgrade_single_backup(
                            {
                                "backup_id": self.TEST_BACKUP_ID,
                                "backup_name": "testing-codex-v5-rollback",
                                "path": str(tmp_backup),
                            }
                        )

                close_all_engines()
                self.assertEqual(_get_schema_version(str(tmp_backup)), 5)
                self.assertFalse(skeleton_sqlite.exists(), "Partial skeletons.sqlite must be removed on rollback")
                self.assertTrue(backup_sqlite.exists())
            finally:
                close_all_engines()

    def test_v6_to_current_and_idempotent_upgrade_preserves_custom_configs_and_rbac(self):
        import json
        import sqlite3
        from datetime import datetime, timezone

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_backup = Path(tmpdir) / "Backups" / "V6UpgradeBackup"
            tmp_backup.mkdir(parents=True, exist_ok=True)
            b_id = "66778899"
            sqlite_file = Path(get_sqlite_path(str(tmp_backup)))
            now_iso = datetime.now(timezone.utc).isoformat()

            # Write a backup_config.json with debugFiles=True, RBAC, and no storageMode key
            t.save_json_atomic(
                {
                    "admin": {
                        "serverName": "V6 Guild",
                        "serverId": TEST_SERVER_ID,
                        "categoriesToKeep": [CAT_RP_BAR_PATH, CAT_CURRENT_EVENT_NAME],
                        "keepMode": True,
                        "categoriesToIgnore": ["1# Staff Only"],
                        "chatroomCategories": [CAT_GROUP_CHATS_NAME],
                        "eventCategories": [CAT_CURRENT_EVENT_NAME],
                        "backupName": "V6UpgradeBackup",
                        "verbosity": {
                            "info": True,
                            "debug": False,
                            "console": True,
                            "log": True,
                            "debugFiles": True,
                        },
                    },
                    "rbac": {
                        "adminRoleIds": ["100000000000000001"],
                        "curatorRoleIds": ["100000000000000002"],
                        "participantRoleIds": [],
                        "restrictedUserIds": ["200000000000000001"],
                        "blockedUserIds": [],
                    },
                },
                (tmp_backup / "backup_config.json").as_posix(),
            )

            # Create a genuine Schema v6 SQLite database
            conn = sqlite3.connect(sqlite_file.as_posix())
            try:
                conn.executescript(
                    """
                    PRAGMA foreign_keys=ON;
                    CREATE TABLE backups (
                        backup_id VARCHAR(64) PRIMARY KEY,
                        backup_name VARCHAR(128) NOT NULL,
                        server_id VARCHAR(20),
                        server_name VARCHAR(128),
                        created_at DATETIME,
                        storage_mode VARCHAR(16) NOT NULL DEFAULT 'backupless',
                        sync_status VARCHAR(16) NOT NULL DEFAULT 'idle',
                        sync_started_at DATETIME,
                        last_synced_at DATETIME,
                        sync_error TEXT,
                        channels_total INTEGER NOT NULL DEFAULT 0,
                        channels_done INTEGER NOT NULL DEFAULT 0
                    );
                    CREATE TABLE channels (
                        pk INTEGER PRIMARY KEY AUTOINCREMENT,
                        backup_id VARCHAR(64) NOT NULL REFERENCES backups(backup_id) ON DELETE CASCADE,
                        discord_id VARCHAR(20) NOT NULL,
                        type VARCHAR(32) NOT NULL,
                        parent_pk INTEGER REFERENCES channels(pk) ON DELETE CASCADE,
                        name VARCHAR(64) NOT NULL,
                        position INTEGER NOT NULL,
                        path VARCHAR(255) NOT NULL,
                        is_deleted BOOLEAN NOT NULL DEFAULT 0,
                        message_count INTEGER,
                        last_message_id VARCHAR(20),
                        last_synced_at DATETIME,
                        sync_status VARCHAR(16) NOT NULL DEFAULT 'pending',
                        sync_error TEXT,
                        UNIQUE(backup_id, discord_id)
                    );
                    CREATE TABLE schema_version (
                        version INTEGER PRIMARY KEY,
                        applied_at DATETIME NOT NULL,
                        description VARCHAR(255)
                    );
                    """
                )
                conn.execute(
                    "INSERT INTO schema_version (version, applied_at, description) VALUES (?, ?, ?)",
                    (6, now_iso, "Seeded Schema v6 fixture"),
                )
                conn.execute(
                    "INSERT INTO backups (backup_id, backup_name, server_id, server_name, storage_mode, sync_status) VALUES (?, ?, ?, ?, ?, ?)",
                    (b_id, "V6UpgradeBackup", TEST_SERVER_ID, "V6 Guild", "backupless", "idle"),
                )
                conn.execute(
                    "INSERT INTO channels (backup_id, discord_id, type, parent_pk, name, position, path) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (b_id, CAT_RP_BAR_ID, "GuildCategory", None, CAT_RP_BAR_NAME, 14, CAT_RP_BAR_PATH),
                )
                conn.execute(
                    "INSERT INTO channels (backup_id, discord_id, type, parent_pk, name, position, path) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (b_id, CAT_GROUP_CHATS_ID, "GuildCategory", None, CAT_GROUP_CHATS_NAME, 7, CAT_GROUP_CHATS_PATH),
                )
                conn.commit()
            finally:
                conn.close()

            try:
                # Pre-v7 DB without debug_files column must fall back cleanly to backup_config.json
                self.assertTrue(t.is_debug_files_enabled(backup_id=None, backup_path=str(tmp_backup)))
                close_all_engines()

                report_v7 = upgrade_single_backup(
                    {"backup_id": b_id, "backup_name": "V6UpgradeBackup", "path": str(tmp_backup)}
                )
                self.assertEqual(report_v7["old_version"], 6)
                self.assertEqual(report_v7["new_version"], CURRENT_SCHEMA_VERSION)
                self.assertEqual(report_v7["metrics"]["category_configs_count"], 5)
                self.assertEqual(report_v7["metrics"]["rbac_entries_count"], 3)

                info_cfg_file = tmp_backup / "Info" / "backup_config.json"
                self.assertTrue(info_cfg_file.is_file(), "debug_files=True must export Info/backup_config.json on upgrade")

                with db_session(backup_id=b_id, backup_path=str(tmp_backup)) as session:
                    backup = session.query(BackupModel).filter_by(backup_id=b_id).first()
                    self.assertIsNotNone(backup)
                    self.assertEqual(backup.storage_mode, "backupless")
                    self.assertEqual(backup.path, "Backups/V6UpgradeBackup")
                    self.assertTrue(backup.keep_mode)
                    self.assertFalse(backup.log_debug)
                    self.assertTrue(backup.debug_files)

                    cats = session.query(BackupCategoryConfigModel).filter_by(backup_id=b_id).all()
                    keep_refs = {c.category_ref for c in cats if c.kind == CategoryConfigKind.KEEP.value}
                    chat_refs = {c.category_ref for c in cats if c.kind == CategoryConfigKind.CHATROOM.value}
                    self.assertEqual(keep_refs, {CAT_RP_BAR_ID, CAT_CURRENT_EVENT_NAME})
                    self.assertEqual(chat_refs, {CAT_GROUP_CHATS_ID})

                    # Mutate SQL directly to simulate custom v7 config/RBAC + a legacy name row before v7->v7 rebuild
                    backup.keep_mode = False
                    backup.log_debug = True
                    backup.path = "Backups/CustomPath"
                    session.add(
                        BackupCategoryConfigModel(
                            backup_id=b_id,
                            kind=CategoryConfigKind.KEEP.value,
                            category_ref=CAT_GROUP_CHATS_NAME,
                        )
                    )
                    session.add(
                        BackupCategoryConfigModel(
                            backup_id=b_id,
                            kind=CategoryConfigKind.IGNORE.value,
                            category_ref="Custom Unresolved",
                        )
                    )
                    session.add(
                        BackupRbacEntryModel(
                            backup_id=b_id,
                            target_type=RbacTargetType.USER.value,
                            access_level=RbacAccessLevel.BLOCKED.value,
                            discord_id="999000111222333444",
                        )
                    )

                info_cfg_file.unlink()
                close_all_engines()

                report_v7_idem = upgrade_single_backup(
                    {"backup_id": b_id, "backup_name": "V6UpgradeBackup", "path": str(tmp_backup)}
                )
                self.assertEqual(report_v7_idem["old_version"], CURRENT_SCHEMA_VERSION)
                self.assertEqual(report_v7_idem["new_version"], CURRENT_SCHEMA_VERSION)
                self.assertEqual(report_v7_idem["metrics"]["category_configs_count"], 7)
                self.assertEqual(report_v7_idem["metrics"]["rbac_entries_count"], 4)
                self.assertTrue(info_cfg_file.is_file())

                snap_data = json.loads(info_cfg_file.read_text(encoding="utf-8"))
                self.assertFalse(snap_data["admin"]["keepMode"])
                self.assertTrue(snap_data["admin"]["verbosity"]["debug"])
                self.assertEqual(snap_data["admin"]["path"], "Backups/CustomPath")
                self.assertIn(CAT_GROUP_CHATS_ID, snap_data["admin"]["categoriesToKeep"])
                self.assertNotIn(CAT_GROUP_CHATS_NAME, snap_data["admin"]["categoriesToKeep"])
                self.assertIn("Custom Unresolved", snap_data["admin"]["categoriesToIgnore"])
                self.assertEqual(snap_data["rbac"]["blockedUserIds"], ["999000111222333444"])

                # Clearing all config/RBAC rows in v7 and rebuilding v7->v7 must not resurrect stale backup_config.json
                with db_session(backup_id=b_id, backup_path=str(tmp_backup)) as session:
                    session.query(BackupCategoryConfigModel).filter_by(backup_id=b_id).delete()
                    session.query(BackupRbacEntryModel).filter_by(backup_id=b_id).delete()
                    b_row = session.query(BackupModel).filter_by(backup_id=b_id).first()
                    b_row.keep_mode = False
                    b_row.debug_files = False
                close_all_engines()

                report_v7_empty = upgrade_single_backup(
                    {"backup_id": b_id, "backup_name": "V6UpgradeBackup", "path": str(tmp_backup)}
                )
                self.assertEqual(report_v7_empty["metrics"]["category_configs_count"], 0)
                self.assertEqual(report_v7_empty["metrics"]["rbac_entries_count"], 0)
                with db_session(backup_id=b_id, backup_path=str(tmp_backup)) as session:
                    b_row = session.query(BackupModel).filter_by(backup_id=b_id).first()
                    self.assertFalse(b_row.keep_mode)
                    self.assertFalse(b_row.debug_files)
            finally:
                close_all_engines()

    def test_export_backup_config_snapshot_and_is_debug_files_enabled(self):
        import json
        from db.session import init_db

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_backup = Path(tmpdir) / "Backups" / "SnapshotDebugTest"
            tmp_backup.mkdir(parents=True, exist_ok=True)
            b_id = "snap_dbg_1"
            b_path = tmp_backup.as_posix()

            # Write a conflicting disk backup_config.json (debugFiles=True) to prove SQLite wins when DB exists
            t.save_json_atomic(
                {"admin": {"serverName": "Disk", "verbosity": {"debugFiles": True}}},
                (tmp_backup / "backup_config.json").as_posix(),
            )

            try:
                engine = init_db(backup_id=b_id, backup_path=b_path)
                with db_session(backup_id=b_id, backup_path=b_path) as session:
                    session.add(
                        BackupModel(
                            backup_id=b_id,
                            backup_name="SnapshotDebugTest",
                            server_id=TEST_SERVER_ID,
                            server_name="Test Guild",
                            path="Backups/SnapshotDebugTest",
                            keep_mode=True,
                            debug_files=False,
                        )
                    )
                    session.add(
                        BackupCategoryConfigModel(
                            backup_id=b_id,
                            kind=CategoryConfigKind.KEEP.value,
                            category_ref=CAT_RP_BAR_ID,
                        )
                    )
                    session.add(
                        BackupRbacEntryModel(
                            backup_id=b_id,
                            target_type=RbacTargetType.ROLE.value,
                            access_level=RbacAccessLevel.ADMIN.value,
                            discord_id="100000000000000001",
                        )
                    )

                self.assertFalse(t.is_debug_files_enabled(backup_id=b_id, backup_path=b_path))
                with db_session(backup_id=b_id, backup_path=b_path) as session:
                    self.assertIsNone(export_backup_config_snapshot(session, b_id, backup_path=b_path))
                    self.assertEqual(export_backup_info_snapshot(session, b_id, backup_path=b_path), {})
                    self.assertEqual(export_character_list_snapshot(session, b_id, backup_path=b_path), {})
                self.assertFalse((tmp_backup / "Info" / "backup_config.json").exists())

                # Enable debug_files in SQLite while disk backup_config.json has debugFiles=False
                t.save_json_atomic(
                    {"admin": {"serverName": "Disk", "verbosity": {"debugFiles": False}}},
                    (tmp_backup / "backup_config.json").as_posix(),
                )
                with db_session(backup_id=b_id, backup_path=b_path) as session:
                    b_row = session.query(BackupModel).filter_by(backup_id=b_id).first()
                    b_row.debug_files = True

                self.assertTrue(t.is_debug_files_enabled(backup_id=b_id, backup_path=b_path))
                with db_session(backup_id=b_id, backup_path=b_path) as session:
                    written = export_backup_config_snapshot(session, b_id, backup_path=b_path)
                    self.assertIsNotNone(written)
                    self.assertTrue(Path(written).is_file())
                    exported = json.loads(Path(written).read_text(encoding="utf-8"))
                    self.assertEqual(exported["admin"]["categoriesToKeep"], [CAT_RP_BAR_ID])
                    self.assertEqual(exported["rbac"]["adminRoleIds"], ["100000000000000001"])
                    self.assertTrue(exported["admin"]["verbosity"]["debugFiles"])

                    # Active BackupContext in-memory override must take precedence
                    ctx = BackupContext.create(backup_id=b_id, backup_path=b_path)
                    ctx.debug_files = False
                    with BackupContext.activate(context=ctx):
                        self.assertFalse(t.is_debug_files_enabled(backup_id=b_id, backup_path=b_path))
                        self.assertIsNone(export_backup_config_snapshot(session, b_id, backup_path=b_path))

                self.assertIsNotNone(engine)
            finally:
                close_all_engines()


class TestV7ToV8UpgradeAndLegacyEventsBackfill(unittest.TestCase):
    """Tests non-destructive v7 -> v8 upgrades, scene_key removal, hop remapping, and legacy events_category backfill."""

    @staticmethod
    def _create_v7_db(sqlite_file: Path, backup_id: str, storage_mode: str = "full") -> None:
        import sqlite3
        from datetime import datetime, timezone

        now_iso = datetime.now(timezone.utc).isoformat()
        conn = sqlite3.connect(sqlite_file.as_posix())
        try:
            conn.executescript(
                """
                PRAGMA foreign_keys=ON;
                CREATE TABLE schema_version (
                    version INTEGER PRIMARY KEY,
                    description VARCHAR(255),
                    applied_at DATETIME NOT NULL
                );
                CREATE TABLE backups (
                    backup_id VARCHAR(64) PRIMARY KEY,
                    backup_name VARCHAR(128) NOT NULL,
                    server_id VARCHAR(20),
                    server_name VARCHAR(128),
                    path VARCHAR(255),
                    created_at DATETIME,
                    storage_mode VARCHAR(16) NOT NULL DEFAULT 'backupless',
                    keep_mode BOOLEAN NOT NULL DEFAULT 0,
                    log_info BOOLEAN NOT NULL DEFAULT 1,
                    log_debug BOOLEAN NOT NULL DEFAULT 1,
                    log_console BOOLEAN NOT NULL DEFAULT 1,
                    log_file BOOLEAN NOT NULL DEFAULT 1,
                    debug_files BOOLEAN NOT NULL DEFAULT 0,
                    sync_status VARCHAR(16) NOT NULL DEFAULT 'idle',
                    sync_started_at DATETIME,
                    last_synced_at DATETIME,
                    sync_error TEXT,
                    channels_total INTEGER NOT NULL DEFAULT 0,
                    channels_done INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE backup_category_configs (
                    pk INTEGER PRIMARY KEY AUTOINCREMENT,
                    backup_id VARCHAR(64) NOT NULL REFERENCES backups(backup_id) ON DELETE CASCADE,
                    kind VARCHAR(16) NOT NULL,
                    category_ref VARCHAR(64) NOT NULL,
                    UNIQUE(backup_id, kind, category_ref)
                );
                CREATE TABLE channels (
                    pk INTEGER PRIMARY KEY AUTOINCREMENT,
                    backup_id VARCHAR(64) NOT NULL REFERENCES backups(backup_id) ON DELETE CASCADE,
                    discord_id VARCHAR(20) NOT NULL,
                    type VARCHAR(32) NOT NULL,
                    parent_pk INTEGER REFERENCES channels(pk) ON DELETE CASCADE,
                    name VARCHAR(64) NOT NULL,
                    position INTEGER NOT NULL,
                    path VARCHAR(255) NOT NULL,
                    is_deleted BOOLEAN NOT NULL DEFAULT 0,
                    message_count INTEGER,
                    last_message_id VARCHAR(20),
                    last_synced_at DATETIME,
                    sync_status VARCHAR(16) NOT NULL DEFAULT 'pending',
                    sync_error TEXT,
                    UNIQUE(backup_id, discord_id)
                );
                CREATE TABLE characters (
                    pk INTEGER PRIMARY KEY AUTOINCREMENT,
                    backup_id VARCHAR(64) NOT NULL REFERENCES backups(backup_id) ON DELETE CASCADE,
                    char_id INTEGER NOT NULL,
                    writer_pk INTEGER,
                    group_pk INTEGER,
                    parent_pk INTEGER,
                    version_type VARCHAR(32),
                    origin VARCHAR(32),
                    activity VARCHAR(32),
                    UNIQUE(backup_id, char_id)
                );
                CREATE TABLE events (
                    pk INTEGER PRIMARY KEY AUTOINCREMENT,
                    backup_id VARCHAR(64) NOT NULL REFERENCES backups(backup_id) ON DELETE CASCADE,
                    event_key VARCHAR(32) NOT NULL,
                    name VARCHAR(128),
                    status VARCHAR(32) NOT NULL DEFAULT 'open',
                    start_at DATETIME NOT NULL,
                    end_at DATETIME NOT NULL,
                    message_count INTEGER NOT NULL DEFAULT 0,
                    is_curated BOOLEAN NOT NULL DEFAULT 0,
                    character_movements JSON,
                    UNIQUE(backup_id, event_key)
                );
                CREATE TABLE scenes (
                    pk INTEGER PRIMARY KEY AUTOINCREMENT,
                    backup_id VARCHAR(64) NOT NULL REFERENCES backups(backup_id) ON DELETE CASCADE,
                    scene_key VARCHAR(32) NOT NULL,
                    channel_pk INTEGER NOT NULL REFERENCES channels(pk) ON DELETE CASCADE,
                    category_pk INTEGER NOT NULL REFERENCES channels(pk) ON DELETE CASCADE,
                    event_pk INTEGER REFERENCES events(pk) ON DELETE SET NULL,
                    custom_name VARCHAR(128),
                    kind VARCHAR(16) NOT NULL DEFAULT 'scene',
                    status VARCHAR(32) NOT NULL,
                    start_message_id VARCHAR(20) NOT NULL,
                    end_message_id VARCHAR(20) NOT NULL,
                    start_index INTEGER DEFAULT 0,
                    end_index INTEGER DEFAULT 0,
                    message_count INTEGER NOT NULL DEFAULT 0,
                    start_at DATETIME NOT NULL,
                    end_at DATETIME NOT NULL,
                    start_author_id VARCHAR(20) NOT NULL,
                    end_author_id VARCHAR(20) NOT NULL,
                    start_excerpt VARCHAR(250),
                    end_excerpt VARCHAR(250),
                    UNIQUE(backup_id, scene_key)
                );
                CREATE TABLE scene_participants (
                    scene_pk INTEGER NOT NULL REFERENCES scenes(pk) ON DELETE CASCADE,
                    character_pk INTEGER NOT NULL REFERENCES characters(pk) ON DELETE CASCADE,
                    position INTEGER NOT NULL DEFAULT 0,
                    message_count INTEGER NOT NULL DEFAULT 1,
                    first_message_id VARCHAR(20),
                    first_at DATETIME,
                    last_message_id VARCHAR(20),
                    last_at DATETIME,
                    PRIMARY KEY (scene_pk, character_pk)
                );
                CREATE TABLE scene_issues (
                    pk INTEGER PRIMARY KEY AUTOINCREMENT,
                    backup_id VARCHAR(64) NOT NULL REFERENCES backups(backup_id) ON DELETE CASCADE,
                    scene_pk INTEGER REFERENCES scenes(pk) ON DELETE SET NULL,
                    next_scene_pk INTEGER REFERENCES scenes(pk) ON DELETE SET NULL,
                    kind VARCHAR(32) NOT NULL,
                    reason VARCHAR(32) NOT NULL,
                    candidate_message_id VARCHAR(20),
                    candidate_index INTEGER,
                    candidate_excerpt VARCHAR(250),
                    previous_chars JSON,
                    next_chars JSON,
                    created_at DATETIME NOT NULL,
                    resolved_at DATETIME,
                    resolved_note TEXT,
                    resolution VARCHAR(32)
                );
                """
            )
            conn.execute(
                "INSERT INTO schema_version (version, description, applied_at) VALUES (7, 'Seeded Schema v7', ?)",
                (now_iso,),
            )
            conn.execute(
                """
                INSERT INTO backups (
                    backup_id, backup_name, server_id, server_name, path, created_at, storage_mode,
                    keep_mode, log_info, log_debug, log_console, log_file, debug_files, sync_status
                ) VALUES (?, 'V7UpgradeBackup', '857848490683269161', 'V7 Guild', ?, ?, ?, 0, 1, 0, 1, 1, 0, 'idle')
                """,
                (backup_id, f"Backups/{backup_id}", now_iso, storage_mode),
            )
            conn.commit()
        finally:
            conn.close()

    def test_v7_to_v8_upgrade_drops_scene_key_remaps_movements_and_backfills_legacy_events(self):
        import json
        import sqlite3
        from datetime import datetime, timezone
        from db.models import EventModel, SceneKind, StorageMode

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_backup = Path(tmpdir) / "Backups" / "V7ToV8"
            tmp_backup.mkdir(parents=True, exist_ok=True)
            b_id = "v7_to_v8_1"
            sqlite_file = Path(get_sqlite_path(str(tmp_backup)))
            now_iso = datetime.now(timezone.utc).isoformat()

            self._create_v7_db(sqlite_file, b_id, storage_mode="full")

            # Write Data JSON fixture for deleted event-1 channel under legacy events_category
            ev_json_rel = "6# Events/1# event-1.json"
            ev_json_path = tmp_backup / "Data" / ev_json_rel
            ev_json_path.parent.mkdir(parents=True, exist_ok=True)
            t.save_json_atomic(
                {
                    "guild": {"id": "857848490683269161", "name": "V7 Guild"},
                    "channel": {
                        "id": "1008065639467982868",
                        "type": "GuildTextChat",
                        "categoryId": "777000111222",
                        "category": "Archived Events",
                        "name": "actual-discord-name",
                        "position": 1,
                    },
                    "messages": [],
                },
                ev_json_path.as_posix(),
            )

            conn = sqlite3.connect(sqlite_file.as_posix())
            try:
                conn.execute("PRAGMA foreign_keys=OFF")
                conn.execute(
                    "INSERT INTO backup_category_configs (backup_id, kind, category_ref) VALUES (?, 'chatroom', 'cat_chat_id')",
                    (b_id,),
                )
                # Categories: RP (pk=1), Chat (pk=2), legacy events_category (pk=3)
                conn.executemany(
                    "INSERT INTO channels (pk, backup_id, discord_id, type, parent_pk, name, position, path, is_deleted) VALUES (?, ?, ?, 'GuildCategory', NULL, ?, ?, ?, ?)",
                    [
                        (1, b_id, "cat_rp_id", "Roleplay", 1, "1# Roleplay", 0),
                        (2, b_id, "cat_chat_id", "Group Chats", 2, "2# Group Chats", 0),
                        (3, b_id, "events_category", "Events", 999, "Events", 1),
                    ],
                )
                # Insert Private/News threads BEFORE their parent text channel (pk=6) to verify topological ordering
                conn.executemany(
                    "INSERT INTO channels (pk, backup_id, discord_id, type, parent_pk, name, position, path, is_deleted, message_count) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [
                        (8, b_id, "thr_priv_1", "GuildPrivateThread", 6, "secret-thread", 1, "2# Group Chats/secret-thread.json", 0, 2),
                        (9, b_id, "thr_news_1", "GuildNewsThread", 6, "news-thread", 2, "2# Group Chats/news-thread.json", 0, 3),
                        (11, b_id, "ch_orphan_parent", "GuildTextChat", None, "orphan-forum", 3, "orphan-forum.json", 0, 1),
                        (12, b_id, "thr_orphan_child", "GuildPublicThread", 11, "orphan-thread", 1, "orphan-thread.json", 0, 1),
                        (4, b_id, "ch_barside", "GuildTextChat", 1, "barside", 1, "1# Roleplay/1# barside.json", 0, 15),
                        (5, b_id, "ch_rp_empty", "GuildTextChat", 1, "empty-rp", 2, "1# Roleplay/2# empty-rp.json", 0, 0),
                        (6, b_id, "ch_chat_empty", "GuildTextChat", 2, "ooc-lounge", 1, "2# Group Chats/1# ooc-lounge.json", 0, 4),
                        (7, b_id, "1008065639467982868", "GuildTextChat", 3, "event-1", 1, ev_json_rel, 1, 20),
                    ],
                )
                conn.execute(
                    "INSERT INTO characters (pk, backup_id, char_id) VALUES (10, ?, 501)",
                    (b_id,),
                )
                movements = {
                    "501": [
                        {
                            "scene_id": "6-1-1",
                            "scene_key": "6-1-1",
                            "channel_id": "1008065639467982868",
                            "channel_name": "event-1",
                            "first_message_id": "2001",
                            "first_at": now_iso,
                            "last_message_id": "2010",
                            "last_at": now_iso,
                            "message_count": 10,
                        },
                        {
                            "scene_id": "legacy-unknown",
                            "channel_id": "1008065639467982868",
                            "channel_name": "event-1",
                            "first_message_id": "2012",
                            "first_at": now_iso,
                            "last_message_id": "2020",
                            "last_at": now_iso,
                            "message_count": 10,
                        },
                    ]
                }
                conn.execute(
                    "INSERT INTO events (pk, backup_id, event_key, name, status, start_at, end_at, message_count, is_curated, character_movements) VALUES (20, ?, 'ev-1', 'Summer Festival', 'closed', ?, ?, 20, 1, ?)",
                    (b_id, now_iso, now_iso, json.dumps(movements)),
                )
                conn.executemany(
                    """
                    INSERT INTO scenes (
                        pk, backup_id, scene_key, channel_pk, category_pk, event_pk, custom_name, kind, status,
                        start_message_id, end_message_id, start_index, end_index, message_count,
                        start_at, end_at, start_author_id, end_author_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'closed', ?, ?, 0, 14, 10, ?, ?, '1', '1')
                    """,
                    [
                        (30, b_id, "1-1-1", 4, 1, None, "Tavern Night", "scene", "1001", "1015", now_iso, now_iso),
                        (31, b_id, "6-1-1", 7, 3, 20, "Beach Opening", "event", "2001", "2010", now_iso, now_iso),
                        (32, b_id, "6-1-2", 7, 3, 20, "Beach Finale", "event", "2011", "2020", now_iso, now_iso),
                    ],
                )
                conn.execute(
                    "INSERT INTO scene_participants (scene_pk, character_pk, position, message_count) VALUES (30, 10, 0, 15)",
                )
                conn.execute(
                    "INSERT INTO scene_issues (pk, backup_id, scene_pk, kind, reason, created_at) VALUES (40, ?, 30, 'soft_boundary', 'roster_change', ?)",
                    (b_id, now_iso),
                )
                conn.commit()
            finally:
                conn.close()

            try:
                report = upgrade_single_backup(
                    {"backup_id": b_id, "backup_name": "V7ToV8", "path": str(tmp_backup)}
                )
                self.assertEqual(report["old_version"], 7)
                self.assertEqual(report["new_version"], CURRENT_SCHEMA_VERSION)

                # Verify upgraded SQLite schema has no scene_key, has ix_scenes_channel_start_msg, and new columns
                eng = get_engine(backup_path=str(tmp_backup))
                insp = inspect(eng)
                self.assertNotIn("scene_key", {c["name"] for c in insp.get_columns("scenes")})
                self.assertIn("ix_scenes_channel_start_msg", {i["name"] for i in insp.get_indexes("scenes")})
                self.assertIn("active_sync_mode", {c["name"] for c in insp.get_columns("backups")})
                self.assertIn("indexed_kind", {c["name"] for c in insp.get_columns("channels")})
                self.assertIn("is_excluded_move", {c["name"] for c in insp.get_columns("channels")})

                with db_session(backup_id=b_id, backup_path=str(tmp_backup)) as session:
                    # Legacy events_category must be deleted once empty; real category created with is_deleted=True
                    old_ev_cat = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="events_category").first()
                    self.assertIsNone(old_ev_cat)

                    real_ev_cat = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="777000111222").first()
                    self.assertIsNotNone(real_ev_cat)
                    self.assertEqual(real_ev_cat.name, "Archived Events")
                    self.assertTrue(real_ev_cat.is_deleted)

                    # Reparented channel preserves event-1 name, gets indexed_kind='event', points to real_ev_cat
                    ev_ch = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="1008065639467982868").first()
                    self.assertEqual(ev_ch.name, "event-1")
                    self.assertEqual(ev_ch.parent_pk, real_ev_cat.pk)
                    self.assertEqual(ev_ch.indexed_kind, SceneKind.EVENT.value)

                    # Other channels + Private/News threads receive accurate parent_pk and indexed_kind backfills
                    ch_barside = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="ch_barside").first()
                    ch_rp_empty = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="ch_rp_empty").first()
                    ch_chat_empty = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="ch_chat_empty").first()
                    thr_priv = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="thr_priv_1").first()
                    thr_news = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="thr_news_1").first()
                    thr_orphan = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="thr_orphan_child").first()
                    ch_orphan = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="ch_orphan_parent").first()
                    self.assertEqual(ch_barside.indexed_kind, SceneKind.SCENE.value)
                    self.assertEqual(ch_rp_empty.indexed_kind, SceneKind.SCENE.value)
                    self.assertEqual(ch_chat_empty.indexed_kind, SceneKind.SESSION.value)
                    self.assertEqual(thr_priv.parent_pk, ch_chat_empty.pk)
                    self.assertEqual(thr_priv.indexed_kind, SceneKind.SESSION.value)
                    self.assertEqual(thr_news.parent_pk, ch_chat_empty.pk)
                    self.assertEqual(thr_news.indexed_kind, SceneKind.SESSION.value)
                    self.assertEqual(thr_orphan.parent_pk, ch_orphan.pk)
                    self.assertEqual(thr_orphan.indexed_kind, SceneKind.SCENE.value)

                    # Event scenes updated to real_ev_cat.pk; multi-scene movements on same channel resolve to distinct PKs
                    ev_scene_1 = session.query(SceneModel).filter_by(backup_id=b_id, channel_pk=ev_ch.pk, custom_name="Beach Opening").first()
                    ev_scene_2 = session.query(SceneModel).filter_by(backup_id=b_id, channel_pk=ev_ch.pk, custom_name="Beach Finale").first()
                    self.assertIsNotNone(ev_scene_1)
                    self.assertIsNotNone(ev_scene_2)
                    self.assertEqual(ev_scene_1.category_pk, real_ev_cat.pk)
                    self.assertEqual(ev_scene_2.category_pk, real_ev_cat.pk)

                    ev_row = session.query(EventModel).filter_by(backup_id=b_id, event_key="ev-1").first()
                    self.assertIsNotNone(ev_row)
                    hops = ev_row.character_movements["501"]
                    self.assertEqual(len(hops), 2)
                    self.assertEqual(hops[0]["scene_pk"], ev_scene_1.pk)
                    self.assertEqual(hops[0]["scene_id"], str(ev_scene_1.pk))
                    self.assertEqual(hops[1]["scene_pk"], ev_scene_2.pk)
                    self.assertEqual(hops[1]["scene_id"], str(ev_scene_2.pk))
                    self.assertNotIn("scene_key", hops[0])
                    self.assertNotIn("scene_key", hops[1])

                    # Scene participants & issues preserved cleanly
                    rp_scene = session.query(SceneModel).filter_by(backup_id=b_id, channel_pk=ch_barside.pk).first()
                    self.assertEqual(rp_scene.custom_name, "Tavern Night")
                    self.assertEqual(len(rp_scene.participants), 1)
                    iss = session.query(SceneIssueModel).filter_by(backup_id=b_id, scene_pk=rp_scene.pk).first()
                    self.assertIsNotNone(iss)

                    # Mutate v8 fields and verify v8 -> v8 rebuild preserves them cleanly
                    backup = session.query(BackupModel).filter_by(backup_id=b_id).first()
                    backup.storage_mode = StorageMode.OFFLINE.value
                    backup.active_sync_mode = "incremental"
                    ch_barside.is_excluded_move = True
                    ch_rp_empty.indexed_kind = None
                close_all_engines()

                report_v8 = upgrade_single_backup(
                    {"backup_id": b_id, "backup_name": "V7ToV8", "path": str(tmp_backup)}
                )
                self.assertEqual(report_v8["old_version"], CURRENT_SCHEMA_VERSION)
                self.assertEqual(report_v8["new_version"], CURRENT_SCHEMA_VERSION)

                with db_session(backup_id=b_id, backup_path=str(tmp_backup)) as session:
                    backup = session.query(BackupModel).filter_by(backup_id=b_id).first()
                    self.assertEqual(backup.storage_mode, "offline")
                    self.assertEqual(backup.active_sync_mode, "incremental")
                    ch_barside = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="ch_barside").first()
                    ch_rp_empty = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="ch_rp_empty").first()
                    self.assertTrue(ch_barside.is_excluded_move)
                    self.assertIsNone(ch_rp_empty.indexed_kind)
                    ev_row = session.query(EventModel).filter_by(backup_id=b_id, event_key="ev-1").first()
                    ev_scene = session.query(SceneModel).filter_by(backup_id=b_id, custom_name="Beach Opening").first()
                    self.assertEqual(ev_row.character_movements["501"][0]["scene_pk"], ev_scene.pk)
            finally:
                close_all_engines()

    def test_v7_to_v8_keeps_events_category_when_orphan_without_json_remains(self):
        import sqlite3

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_backup = Path(tmpdir) / "Backups" / "V7OrphanEvent"
            tmp_backup.mkdir(parents=True, exist_ok=True)
            b_id = "v7_orphan_ev"
            sqlite_file = Path(get_sqlite_path(str(tmp_backup)))

            self._create_v7_db(sqlite_file, b_id, storage_mode="backupless")

            conn = sqlite3.connect(sqlite_file.as_posix())
            try:
                conn.execute(
                    "INSERT INTO channels (pk, backup_id, discord_id, type, parent_pk, name, position, path, is_deleted) VALUES (1, ?, 'events_category', 'GuildCategory', NULL, 'Events', 999, 'Events', 1)",
                    (b_id,),
                )
                conn.execute(
                    "INSERT INTO channels (pk, backup_id, discord_id, type, parent_pk, name, position, path, is_deleted) VALUES (2, ?, 'orphan_ev_1', 'GuildTextChat', 1, 'event-2', 1, 'Events/event-2.json', 1)",
                    (b_id,),
                )
                conn.commit()
            finally:
                conn.close()

            try:
                upgrade_single_backup(
                    {"backup_id": b_id, "backup_name": "V7OrphanEvent", "path": str(tmp_backup)}
                )
                with db_session(backup_id=b_id, backup_path=str(tmp_backup)) as session:
                    ev_cat = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="events_category").first()
                    self.assertIsNotNone(ev_cat, "events_category should be retained while orphaned child remains")
                    orphan = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="orphan_ev_1").first()
                    self.assertEqual(orphan.parent_pk, ev_cat.pk)
                    self.assertEqual(orphan.indexed_kind, "event")
            finally:
                close_all_engines()

    def test_resolve_channel_json_path_and_invalid_category_id_guard(self):
        import sqlite3
        from db.upgrade import _resolve_channel_json_path

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_backup = Path(tmpdir) / "Backups" / "TraversalGuard"
            tmp_backup.mkdir(parents=True, exist_ok=True)
            data_dir = tmp_backup / "Data"
            info_dir = tmp_backup / "Info"
            data_dir.mkdir(parents=True, exist_ok=True)
            info_dir.mkdir(parents=True, exist_ok=True)

            t.save_json_atomic({"secret": True}, (tmp_backup / "backup_config.json").as_posix())
            t.save_json_atomic({"info": True}, (info_dir / "backup_info.json").as_posix())
            valid_rel = "6# Events/1# event-1.json"
            valid_file = data_dir / valid_rel
            valid_file.parent.mkdir(parents=True, exist_ok=True)
            t.save_json_atomic(
                {
                    "channel": {
                        "id": "1008065639467982868",
                        "categoryId": "not-a-snowflake!",
                        "category": "Ignored Bad Category",
                    },
                    "messages": [],
                },
                valid_file.as_posix(),
            )

            self.assertEqual(_resolve_channel_json_path(tmp_backup.as_posix(), valid_rel), valid_file.resolve())
            for unsafe_rel in (
                "../backup_config.json",
                "Info/backup_info.json",
                "backup_config.json",
                "6# Events/../../backup_config.json",
                "/backup_config.json",
                "\\backup_config.json",
                "../Info/backup_info.json",
                "C:/Windows/System32/evil.json",
                valid_file.as_posix(),
            ):
                self.assertIsNone(
                    _resolve_channel_json_path(tmp_backup.as_posix(), unsafe_rel),
                    f"Expected None for unsafe/non-Data path {unsafe_rel!r}",
                )

            # Oversized (>20 chars) categoryId in valid JSON must also be rejected cleanly
            bad_len_rel = "6# Events/2# event-2.json"
            bad_len_file = data_dir / bad_len_rel
            t.save_json_atomic(
                {"channel": {"id": "1008065639467982869", "categoryId": "1" * 21, "category": "TooLong"}},
                bad_len_file.as_posix(),
            )

            b_id = "v7_bad_cat_id"
            sqlite_file = Path(get_sqlite_path(str(tmp_backup)))
            self._create_v7_db(sqlite_file, b_id, storage_mode="full")
            conn = sqlite3.connect(sqlite_file.as_posix())
            try:
                conn.execute(
                    "INSERT INTO channels (pk, backup_id, discord_id, type, parent_pk, name, position, path, is_deleted) VALUES (1, ?, 'events_category', 'GuildCategory', NULL, 'Events', 999, 'Events', 1)",
                    (b_id,),
                )
                conn.executemany(
                    "INSERT INTO channels (pk, backup_id, discord_id, type, parent_pk, name, position, path, is_deleted) VALUES (?, ?, ?, 'GuildTextChat', 1, ?, ?, ?, 1)",
                    [
                        (2, b_id, "1008065639467982868", "event-1", 1, valid_rel),
                        (3, b_id, "1008065639467982869", "event-2", 2, bad_len_rel),
                    ],
                )
                conn.commit()
            finally:
                conn.close()

            try:
                upgrade_single_backup(
                    {"backup_id": b_id, "backup_name": "TraversalGuard", "path": str(tmp_backup)}
                )
                with db_session(backup_id=b_id, backup_path=str(tmp_backup)) as session:
                    ev_cat = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="events_category").first()
                    self.assertIsNotNone(ev_cat, "Invalid categoryId must not trigger reparenting or delete events_category")
                    self.assertIsNone(
                        session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="not-a-snowflake!").first()
                    )
                    self.assertIsNone(
                        session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="1" * 21).first()
                    )
                    ch1 = session.query(ChannelModel).filter_by(backup_id=b_id, discord_id="1008065639467982868").first()
                    self.assertEqual(ch1.parent_pk, ev_cat.pk)
                    self.assertEqual(ch1.indexed_kind, "event")
            finally:
                close_all_engines()


if __name__ == "__main__":
    unittest.main()
