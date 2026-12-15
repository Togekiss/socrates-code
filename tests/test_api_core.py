import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock
from fastapi import HTTPException
from sqlalchemy import text, inspect
from sqlalchemy.exc import OperationalError

# Ensure src and project root are in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
for p in (SRC_DIR.as_posix(), PROJECT_ROOT.as_posix()):
    if p not in sys.path:
        sys.path.insert(0, p)

from tests.fixture_constants import (
    BASE_CHARACTERS_TOP_COUNT,
    BASE_EVENTS_COUNT,
    BASE_EVENT_SEGMENTS_COUNT,
    BASE_RP_SCENES_COUNT,
    BASE_SESSIONS_COUNT,
    CAT_CURRENT_EVENT_NAME,
    CAT_EVENT_STORAGE_ID,
    CAT_GROUP_CHATS_ID,
    CAT_GROUP_CHATS_NAME,
    CAT_GROUP_CHATS_PATH,
    CAT_RP_BAR_ID,
    CH_DORM_CHAT_NAME,
    CH_STUDENT_UNION_NAME,
    CH_WINTER_GALA_NAME,
    SAMPLE_NPC_CHAR_ID,
    TEST_BACKUP_ID,
    TEST_BACKUP_NAME,
    TEST_SERVER_ID,
    TEST_SERVER_NAME,
)
from tests.test_env import (
    DEFAULT_TEST_CSRF,
    INSTANCE_ADMIN_DISCORD_ID,
    STRONG_TEST_SECRET,
    make_test_client,
    session_cookie,
    skip_in_production_or_missing_fixture,
)
DATA_ROOT = Path(os.environ.get("SOCRATES_DATA_DIR") or PROJECT_ROOT.as_posix())
from tests.reset_test_backup import reset_test_backup
# pyrefly: ignore [missing-import]
import utils.tricks as t
# pyrefly: ignore [missing-import]
from db.session import db_session, init_db, close_all_engines, stamp_schema_version
# pyrefly: ignore [missing-import]
from db.test_backup_service import seed_test_backup
# pyrefly: ignore [missing-import]
from db.models import CharacterGroupModel, GroupNameModel, CharacterModel, BackupModel
# pyrefly: ignore [missing-import]
from db.snapshots import export_character_list_snapshot
# pyrefly: ignore [missing-import]
from models import SceneManager
# pyrefly: ignore [missing-import]
import utils.exceptions as exc
# pyrefly: ignore [missing-import]
from server import (
    db_connection_exception_handler,
    schema_mismatch_exception_handler,
    database_exception_handler,
    get_backup_info,
    get_curation_summary,
    get_my_writer,
    sync_backup,
    reindex_backup,
    SyncBackupRequest,
    ReindexBackupRequest,
    get_characters,
    get_scenes,
    get_sessions,
    get_events,
    get_writers_detailed,
    get_writer_link_suggestions,
    get_groups,
    get_scene_issues,
    get_flagged_messages,
    create_group,
    update_group,
    update_character,
    nest_character,
    unnest_character,
    CreateGroupRequest,
    UpdateGroupRequest,
    UpdateCharacterRequest,
    NestCharacterRequest,
    get_backup_config,
    update_backup_config,
    create_new_backup,
    cancel_backup_action,
    run_script_in_background,
    get_backup_logs,
    clear_backup_logs,
    reset_testing_backup,
    seed_testing_backup,
    run_python_tests,
    get_python_tests_status,
)


@skip_in_production_or_missing_fixture()
class TestBackupInfoEndpoint(unittest.TestCase):
    """Tests the backup metadata endpoint backed by SQLite / snapshot."""
    
    @classmethod
    def setUpClass(cls):
        if not (DATA_ROOT / "Backups" / TEST_BACKUP_NAME / "backup.sqlite").exists():
            seed_test_backup(TEST_BACKUP_ID)
            SceneManager.clear_cache()
            close_all_engines()

    @classmethod
    def tearDownClass(cls):
        SceneManager.clear_cache()
        close_all_engines()

    def test_get_backup_info_codex(self):
        info = get_backup_info(TEST_BACKUP_ID)
        self.assertIsInstance(info, dict)
        self.assertEqual(info["number_of_scenes"], BASE_RP_SCENES_COUNT)
        self.assertEqual(info["number_of_characters"], BASE_CHARACTERS_TOP_COUNT)
        self.assertIn("categories", info)
        self.assertGreater(len(info["categories"]), 0)
        self.assertIn("steps", info)
        self.assertIn("storage_mode", info)
        self.assertIn("sync_status", info)
        self.assertTrue(info["has_data_files"])

        # Verify has_data_files is False when Data/*.json files are absent
        import tempfile
        from unittest.mock import patch
        from db.status_service import init_backup_export
        from models import ServerBackup
        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_b = Path(tmp_dir) / "EmptyBackupless"
            tmp_b.mkdir(parents=True, exist_ok=True)
            try:
                init_backup_export("777000201", tmp_b.as_posix(), ServerBackup("777000201", "EmptyBackupless", ""))
                with patch("server.resolve_authorized_backup", return_value=(tmp_b.as_posix(), {"sub": "1"}, "server_admin", 3, {"server_id": "1"})):
                    empty_info = get_backup_info("777000201")
                self.assertFalse(empty_info["has_data_files"])
            finally:
                close_all_engines()

    def test_sync_and_reindex_endpoints(self):
        from unittest.mock import MagicMock
        bg = MagicMock()
        backup_path = t.get_backup_path(TEST_BACKUP_ID)

        # 1. Incremental sync sets sync_status == 'syncing' and schedules sync_server.py
        res = sync_backup(TEST_BACKUP_ID, SyncBackupRequest(mode="incremental"), bg)
        self.assertEqual(res, {"status": "started", "mode": "incremental"})
        bg.add_task.assert_called_once()
        task_args = bg.add_task.call_args.args
        self.assertEqual(task_args[1], "sync_server.py")
        self.assertEqual(task_args[2], TEST_BACKUP_ID)
        self.assertEqual(task_args[4], [])

        # 2. Duplicate sync or reindex while syncing raises 409
        with self.assertRaises(HTTPException) as ctx_sync:
            sync_backup(TEST_BACKUP_ID, SyncBackupRequest(mode="resume"), bg)
        self.assertEqual(ctx_sync.exception.status_code, 409)
        self.assertEqual(ctx_sync.exception.detail, "Codex sync is already in progress.")

        with self.assertRaises(HTTPException) as ctx_reindex:
            reindex_backup(TEST_BACKUP_ID, ReindexBackupRequest(rescan_json=False), bg)
        self.assertEqual(ctx_reindex.exception.status_code, 409)

        # Restore idle
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter(
                BackupModel.backup_id == TEST_BACKUP_ID
            ).first()
            self.assertIsNotNone(backup)
            self.assertEqual(backup.sync_status, "syncing")
            backup.sync_status = "idle"
            backup.sync_started_at = None
            session.commit()

        # 3. Resume & rescan_discord pass strictly allowlisted CLI flags
        bg_resume = MagicMock()
        res_resume = sync_backup(TEST_BACKUP_ID, SyncBackupRequest(mode="resume"), bg_resume)
        self.assertEqual(res_resume["mode"], "resume")
        self.assertEqual(bg_resume.add_task.call_args.args[4], ["--resume"])
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter_by(backup_id=TEST_BACKUP_ID).one()
            backup.sync_status = "idle"
            session.commit()

        bg_rescan = MagicMock()
        res_rescan = sync_backup(TEST_BACKUP_ID, SyncBackupRequest(mode="rescan_discord"), bg_rescan)
        self.assertEqual(res_rescan["mode"], "rescan_discord")
        self.assertEqual(bg_rescan.add_task.call_args.args[4], ["--rescan-discord"])
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter_by(backup_id=TEST_BACKUP_ID).one()
            backup.sync_status = "idle"
            session.commit()

        # 4. rescan_local_json fails with 400 if storage_mode != 'full'
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter_by(backup_id=TEST_BACKUP_ID).one()
            orig_mode = backup.storage_mode
            backup.storage_mode = "backupless"
            session.commit()

        try:
            with self.assertRaises(HTTPException) as ctx_400:
                sync_backup(TEST_BACKUP_ID, SyncBackupRequest(mode="rescan_local_json"), MagicMock())
            self.assertEqual(ctx_400.exception.status_code, 400)

            # In full mode (testing-codex has Data/*.json), rescan_local_json succeeds
            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                backup = session.query(BackupModel).filter_by(backup_id=TEST_BACKUP_ID).one()
                backup.storage_mode = "full"
                session.commit()

            bg_local = MagicMock()
            res_local = sync_backup(TEST_BACKUP_ID, SyncBackupRequest(mode="rescan_local_json"), bg_local)
            self.assertEqual(res_local, {"status": "started", "mode": "rescan_local_json"})
            self.assertEqual(bg_local.add_task.call_args.args[1], "index_scenes.py")
            self.assertEqual(bg_local.add_task.call_args.args[4], ["--rescan-json"])
        finally:
            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                backup = session.query(BackupModel).filter_by(backup_id=TEST_BACKUP_ID).one()
                backup.storage_mode = orig_mode
                backup.sync_status = "idle"
                backup.sync_started_at = None
                session.commit()

        # 5. Offline reindex schedules index_scenes.py with no --rescan-json flag
        bg_reidx = MagicMock()
        res_reidx = reindex_backup(TEST_BACKUP_ID, ReindexBackupRequest(rescan_json=False), bg_reidx)
        self.assertEqual(res_reidx, {"status": "started", "rescan_json": False})
        self.assertEqual(bg_reidx.add_task.call_args.args[1], "index_scenes.py")
        self.assertEqual(bg_reidx.add_task.call_args.args[4], [])
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter_by(backup_id=TEST_BACKUP_ID).one()
            backup.sync_status = "idle"
            backup.sync_started_at = None
            session.commit()

        # 6. Legacy /rerun/{action} route is removed
        import server as server_mod
        route_paths = {getattr(r, "path", "") for r in server_mod.app.routes}
        self.assertNotIn("/api/codices/{backup_id}/rerun/{action}", route_paths)
        self.assertIn("/api/codices/{backup_id}/sync", route_paths)
        self.assertIn("/api/codices/{backup_id}/reindex", route_paths)
        self.assertIn("/api/codices/{backup_id}/flagged-messages/{message_id}/full-content", route_paths)

    def test_run_script_in_background_failure_marks_step_failed(self):
        from unittest.mock import patch, MagicMock
        backup_path = t.get_backup_path(TEST_BACKUP_ID)

        # Disallowed scripts and disallowed flags must never spawn subprocesses
        with patch("subprocess.Popen") as mock_bad:
            run_script_in_background("assign_ids.py", TEST_BACKUP_ID)
            run_script_in_background("index_scenes.py", TEST_BACKUP_ID, extra_flags=["--evil"])
            mock_bad.assert_not_called()

        # Mock Popen to simulate a failed subprocess with exit code 1 and error output on stderr
        mock_proc = MagicMock()
        mock_proc.returncode = 1
        mock_proc.stderr = ["Traceback (most recent call last):\n", "ModuleNotFoundError: No module named 'src'\n"]
        mock_proc.wait.return_value = 1

        with patch("subprocess.Popen", return_value=mock_proc):
            run_script_in_background("index_scenes.py", TEST_BACKUP_ID, step_name="index_scenes")

        # Verify BackupModel was marked as failed in SQLite
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter(
                BackupModel.backup_id == TEST_BACKUP_ID
            ).first()
            self.assertIsNotNone(backup)
            self.assertEqual(backup.sync_status, "failed")
            self.assertIn("ModuleNotFoundError", str(backup.sync_error))

            # Restore backup sync_status to idle
            backup.sync_status = "idle"
            backup.sync_error = None
            backup.sync_started_at = None
            session.commit()

    def test_cancel_backup_action_clears_running_steps(self):
        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter(
                BackupModel.backup_id == TEST_BACKUP_ID
            ).first()
            self.assertIsNotNone(backup)
            backup.sync_status = "syncing"
            session.commit()

        # Cancel should mark the stuck sync as failed even when no process is active
        res = cancel_backup_action(TEST_BACKUP_ID)
        self.assertEqual(res["status"], "canceled")

        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter(
                BackupModel.backup_id == TEST_BACKUP_ID
            ).first()
            self.assertEqual(backup.sync_status, "failed")

            # Restore backup sync_status to idle
            backup.sync_status = "idle"
            backup.sync_error = None
            backup.sync_started_at = None
            session.commit()

    def test_prelocked_sync_and_reindex_subprocesses_do_not_self_block(self):
        """
        Regression test: POST /reindex and POST /sync pre-set BackupModel.sync_status='syncing'
        in SQLite before spawning index_scenes.py / sync_server.py subprocesses.
        Subprocesses must NOT raise DataNotReadyError or false-positive AlreadyRunningError.
        """
        import httpx
        from unittest.mock import patch, MagicMock
        from db.models import SceneModel, SceneKind, EventModel
        from db.serializers import clear_runtime_step_overrides
        from index_scenes import index_scenes
        from sync_server import sync_server, _acquire_sync_lock, _release_sync_lock
        from models.backup_context import BackupContext
        from tests.test_env import use_socket_free_asyncio

        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        try:
            # 1. Pre-lock via reindex_backup -> sets sync_status='syncing' + runtime Step.INDEX_SCENES='running'
            bg = MagicMock()
            reindex_backup(TEST_BACKUP_ID, ReindexBackupRequest(rescan_json=False), bg)

            # Simulate subprocess environment where in-memory _RUNTIME_STEP_OVERRIDES is empty
            clear_runtime_step_overrides(TEST_BACKUP_ID)

            with BackupContext.activate(backup_id=TEST_BACKUP_ID):
                # Both skeleton offline re-index and full --rescan-json must succeed cleanly
                index_scenes(backup_id=TEST_BACKUP_ID, backup_path=backup_path, rescan_json=False)
                index_scenes(backup_id=TEST_BACKUP_ID, backup_path=backup_path, rescan_json=True)

            info = get_backup_info(TEST_BACKUP_ID)
            self.assertEqual(info["sync_status"], "idle")
            self.assertEqual(info["status"], "success")
            self.assertEqual(info["number_of_scenes"], BASE_RP_SCENES_COUNT)
            self.assertEqual(info["number_of_sessions"], BASE_SESSIONS_COUNT)
            self.assertGreater(info["number_of_events"], 0)

            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                rp_cnt = session.query(SceneModel).filter_by(backup_id=TEST_BACKUP_ID, kind=SceneKind.SCENE.value).count()
                sess_cnt = session.query(SceneModel).filter_by(backup_id=TEST_BACKUP_ID, kind=SceneKind.SESSION.value).count()
                ev_cnt = session.query(EventModel).filter_by(backup_id=TEST_BACKUP_ID).count()
                self.assertEqual(rp_cnt, BASE_RP_SCENES_COUNT)
                self.assertEqual(sess_cnt, BASE_SESSIONS_COUNT)
                self.assertEqual(ev_cnt, BASE_EVENTS_COUNT)

            # 2. Genuine concurrent lock must block, whereas pre-set DB sync_status='syncing' must NOT self-block
            _acquire_sync_lock(backup_path)
            try:
                with self.assertRaises(exc.AlreadyRunningError):
                    with BackupContext.activate(backup_id=TEST_BACKUP_ID):
                        index_scenes(backup_id=TEST_BACKUP_ID, backup_path=backup_path, rescan_json=False)
            finally:
                _release_sync_lock(backup_path)

            def _ok_empty_handler(request: httpx.Request) -> httpx.Response:
                if request.url.path == "/api/v10/users/@me":
                    return httpx.Response(200, json={"id": "999", "username": "bot", "bot": True})
                if request.url.path.endswith("/members"):
                    return httpx.Response(200, json=[])
                if request.url.path.endswith("/threads/active"):
                    return httpx.Response(200, json={"threads": []})
                if request.url.path.endswith("/channels"):
                    return httpx.Response(200, json=[])
                if request.url.path.startswith("/api/v10/guilds/"):
                    return httpx.Response(200, json={"id": TEST_SERVER_ID, "name": TEST_SERVER_NAME, "roles": []})
                return httpx.Response(404, json={"message": "Not Found"})

            sync_backup(TEST_BACKUP_ID, SyncBackupRequest(mode="incremental"), MagicMock())
            clear_runtime_step_overrides(TEST_BACKUP_ID)
            with use_socket_free_asyncio():
                with BackupContext.activate(backup_id=TEST_BACKUP_ID):
                    sync_res = sync_server(
                        backup_id=TEST_BACKUP_ID,
                        backup_path=backup_path,
                        token="test-bot-token",
                        transport=httpx.MockTransport(_ok_empty_handler),
                    )
            self.assertEqual(sync_res["status"], "idle")
            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                b_row = session.query(BackupModel).filter_by(backup_id=TEST_BACKUP_ID).one()
                self.assertEqual(b_row.sync_status, "idle")
        finally:
            clear_runtime_step_overrides(TEST_BACKUP_ID)
            SceneManager.clear_cache()
            close_all_engines()
            seed_test_backup(TEST_BACKUP_ID)
            SceneManager.clear_cache()
            close_all_engines()


@skip_in_production_or_missing_fixture()
class TestCharactersEndpoints(unittest.TestCase):
    """Tests the character retrieval, legacy formatting, and normalization endpoints."""

    @classmethod
    def setUpClass(cls):
        if not (DATA_ROOT / "Backups" / TEST_BACKUP_NAME / "backup.sqlite").exists():
            seed_test_backup(TEST_BACKUP_ID)
            SceneManager.clear_cache()
            close_all_engines()

    @classmethod
    def tearDownClass(cls):
        SceneManager.clear_cache()
        close_all_engines()

    def test_get_characters_legacy_format(self):
        chars = get_characters(TEST_BACKUP_ID, format="legacy")
        self.assertIsInstance(chars, list)
        self.assertEqual(len(chars), BASE_CHARACTERS_TOP_COUNT)

        sample = chars[0]
        for key in ("id", "names", "writer", "tags", "other_versions", "scene_count", "last_active_at", "last_channel_name"):
            self.assertIn(key, sample)

        # Check other_versions has activity stats
        for c in chars:
            for child in c.get("other_versions", []):
                for key in ("id", "names", "scene_count", "last_active_at", "last_channel_name"):
                    self.assertIn(key, child)

    def test_get_characters_normalized_format(self):
        norm = get_characters(TEST_BACKUP_ID, format="normalized")
        self.assertIsInstance(norm, dict)
        self.assertIn("writers", norm)
        self.assertIn("groups", norm)
        self.assertIn("characters", norm)
        self.assertEqual(len(norm["characters"]), BASE_CHARACTERS_TOP_COUNT)
        sample = norm["characters"][0]
        for key in ("char_id", "names", "scene_count", "last_active_at", "last_channel_name"):
            self.assertIn(key, sample)

    def test_get_groups(self):
        groups = get_groups(TEST_BACKUP_ID)
        self.assertIsInstance(groups, list)
        self.assertGreater(len(groups), 0)


@skip_in_production_or_missing_fixture()
class TestScenesEndpoint(unittest.TestCase):
    """Tests scene querying, filtering, and pagination from SQLite."""

    @classmethod
    def setUpClass(cls):
        if not (DATA_ROOT / "Backups" / TEST_BACKUP_NAME / "backup.sqlite").exists():
            seed_test_backup(TEST_BACKUP_ID)
            SceneManager.clear_cache()
            close_all_engines()

    @classmethod
    def tearDownClass(cls):
        SceneManager.clear_cache()
        close_all_engines()

    def test_get_scenes_pagination(self):
        scenes_res = get_scenes(TEST_BACKUP_ID, page=1, per_page=5)
        self.assertIsInstance(scenes_res, dict)
        self.assertEqual(scenes_res["total_items"], BASE_RP_SCENES_COUNT)
        self.assertEqual(scenes_res["current_page"], 1)
        self.assertEqual(len(scenes_res["scenes"]), 5)

        first_scene = scenes_res["scenes"][0]
        for key in ("category", "channel", "type", "status", "start", "end", "characters", "issues"):
            self.assertIn(key, first_scene)

    def test_get_scenes_search_matches_category_and_channel(self):
        all_res = get_scenes(TEST_BACKUP_ID, per_page=50)
        self.assertGreater(len(all_res["scenes"]), 0)
        sample_scene = all_res["scenes"][0]
        category_name = sample_scene["category"]
        self.assertTrue(category_name)

        cat_res = get_scenes(TEST_BACKUP_ID, search=category_name, per_page=50)
        self.assertGreater(cat_res["total_items"], 0)
        for s in cat_res["scenes"]:
            haystack = " ".join([
                s.get("custom_name") or "",
                str(s.get("scene_pk") or s.get("pk") or ""),
                s.get("channel") or "",
                s.get("category") or "",
            ]).lower()
            self.assertIn(category_name.lower(), haystack)

    def test_get_scenes_writer_filter(self):
        writers = get_writers_detailed(TEST_BACKUP_ID)
        self.assertGreater(len(writers), 2)
        target_writer = writers[0]["display_name"]

        filtered = get_scenes(TEST_BACKUP_ID, writers=[target_writer])
        self.assertIsInstance(filtered, dict)
        self.assertGreater(filtered["total_items"], 0)
        self.assertLessEqual(filtered["total_items"], BASE_RP_SCENES_COUNT)

    def test_get_scenes_character_group_filter(self):
        all_scenes = get_scenes(TEST_BACKUP_ID, per_page=50)["scenes"]
        scene_chars = []
        for s in all_scenes:
            for cid in (s.get("characters") or []):
                if cid not in scene_chars:
                    scene_chars.append(cid)
                if len(scene_chars) >= 2:
                    break
            if len(scene_chars) >= 2:
                break
        self.assertGreaterEqual(len(scene_chars), 2)

        member_ids = set(scene_chars[:2])
        expected_pks = {
            s["scene_pk"] for s in all_scenes if set(s.get("characters") or []) & member_ids
        }
        new_group = create_group(
            TEST_BACKUP_ID,
            CreateGroupRequest(names=["TestSuite Scene Filter Group"], member_ids=list(member_ids)),
        )
        gid = new_group["id"]
        try:
            filtered = get_scenes(
                TEST_BACKUP_ID,
                character_groups=[gid],
                character_logic="AND",
            )
            self.assertIsInstance(filtered, dict)
            self.assertEqual(filtered["total_items"], len(expected_pks))
            returned_pks = {s["scene_pk"] for s in filtered["scenes"]}
            self.assertEqual(returned_pks, expected_pks)
        finally:
            backup_path = t.get_backup_path(TEST_BACKUP_ID)
            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                session.query(CharacterModel).filter(CharacterModel.group_pk == gid).update({"group_pk": None})
                session.query(GroupNameModel).filter(GroupNameModel.group_pk == gid).delete()
                session.query(CharacterGroupModel).filter(CharacterGroupModel.pk == gid).delete()
                session.flush()
                export_character_list_snapshot(session, TEST_BACKUP_ID, write_to_disk=True)


@skip_in_production_or_missing_fixture()
class TestSessionsEndpoint(unittest.TestCase):
    """Tests chat session and event querying, filtering, and pagination from SQLite."""

    @classmethod
    def setUpClass(cls):
        from assign_ids import assign_ids
        from index_scenes import index_scenes
        from models.backup_context import BackupContext

        reset_test_backup()
        seed_test_backup(TEST_BACKUP_ID, include_scenes=False)
        ctx = BackupContext.create(backup_id=TEST_BACKUP_ID)
        with BackupContext.activate(context=ctx):
            assign_ids()
            index_scenes()
        SceneManager.clear_cache()
        close_all_engines()

    @classmethod
    def tearDownClass(cls):
        SceneManager.clear_cache()
        close_all_engines()
        reset_test_backup()

    def test_get_sessions_pagination_and_structure(self):
        sessions_res = get_sessions(TEST_BACKUP_ID, page=1, per_page=10)
        self.assertIsInstance(sessions_res, dict)
        self.assertEqual(sessions_res["total_items"], BASE_SESSIONS_COUNT)
        self.assertEqual(sessions_res["current_page"], 1)
        self.assertEqual(sessions_res["per_page"], 10)
        self.assertEqual(sessions_res["total_pages"], (BASE_SESSIONS_COUNT + 9) // 10)
        self.assertEqual(len(sessions_res["sessions"]), 10)

        first_session = sessions_res["sessions"][0]
        for key in ("category", "channel", "status", "start", "end", "characters", "participants"):
            self.assertIn(key, first_session)
        self.assertEqual(first_session["channel"], CH_DORM_CHAT_NAME)

        participants = first_session["participants"]
        self.assertGreater(len(participants), 0)
        p0 = participants[0]
        self.assertEqual(p0["position"], 0)
        self.assertIn("name", p0)
        self.assertIn("first_message_id", p0)
        self.assertIn("first_timestamp", p0)
        self.assertIn("first_link", p0)
        self.assertIn("last_message_id", p0)
        self.assertIn("last_timestamp", p0)
        self.assertIn("last_link", p0)

    def test_get_sessions_channel_filter(self):
        res = get_sessions(TEST_BACKUP_ID, channels=[CH_DORM_CHAT_NAME])
        self.assertEqual(res["total_items"], BASE_SESSIONS_COUNT)

        res_empty = get_sessions(TEST_BACKUP_ID, channels=["nonexistent"])
        self.assertEqual(res_empty["total_items"], 0)
        self.assertEqual(len(res_empty["sessions"]), 0)

    def test_get_sessions_character_filter(self):
        res = get_sessions(TEST_BACKUP_ID, per_page=5)
        self.assertGreater(len(res["sessions"]), 0)
        char_id = res["sessions"][0]["characters"][0]

        filtered = get_sessions(TEST_BACKUP_ID, characters=[char_id])
        self.assertGreater(filtered["total_items"], 0)
        self.assertLessEqual(filtered["total_items"], BASE_SESSIONS_COUNT)
        for s in filtered["sessions"]:
            self.assertIn(char_id, s["characters"])

    def test_backup_info_number_of_sessions(self):
        info = get_backup_info(TEST_BACKUP_ID)
        self.assertEqual(info.get("number_of_sessions"), BASE_SESSIONS_COUNT)
        self.assertEqual(info.get("number_of_events"), BASE_EVENTS_COUNT)

    def test_get_events_pagination_and_structure(self):
        events_res = get_events(TEST_BACKUP_ID, page=1, per_page=10)
        self.assertIsInstance(events_res, dict)
        self.assertEqual(events_res["total_items"], BASE_EVENTS_COUNT)
        self.assertEqual(events_res["current_page"], 1)
        self.assertEqual(len(events_res["events"]), BASE_EVENTS_COUNT)

        first_event = events_res["events"][0]
        for key in (
            "pk",
            "id",
            "event_key",
            "status",
            "is_curated",
            "start",
            "end",
            "start_timestamp",
            "end_timestamp",
            "message_count",
            "characters",
            "character_movements",
            "channels",
        ):
            self.assertIn(key, first_event)
        self.assertTrue(first_event["start_timestamp"])
        self.assertTrue(first_event["end_timestamp"])
        self.assertEqual(len(first_event["channels"]), BASE_EVENT_SEGMENTS_COUNT)
        for ch in first_event["channels"]:
            self.assertIn("scene_pk", ch)
            self.assertIn("pk", ch)
            self.assertIsInstance(ch.get("threads"), list)

        # Check multi-channel event has channels and movements
        multi_ch_events = [ev for ev in events_res["events"] if len(ev["channels"]) >= 2]
        self.assertGreaterEqual(len(multi_ch_events), 1)

    def test_get_events_filters_and_sorting(self):
        # Filter by channel
        ch_res = get_events(TEST_BACKUP_ID, channels=[CH_WINTER_GALA_NAME])
        self.assertEqual(ch_res["total_items"], 1)

        ch_res_3 = get_events(TEST_BACKUP_ID, channels=[CH_STUDENT_UNION_NAME])
        self.assertEqual(ch_res_3["total_items"], 1)

        # Filter by character
        all_res = get_events(TEST_BACKUP_ID)
        sample_cid = all_res["events"][0]["characters"][0]
        char_res = get_events(TEST_BACKUP_ID, characters=[sample_cid])
        self.assertGreater(char_res["total_items"], 0)
        for ev in char_res["events"]:
            self.assertIn(sample_cid, ev["characters"])

        # Sort order
        asc_res = get_events(TEST_BACKUP_ID, sort="asc")
        desc_res = get_events(TEST_BACKUP_ID, sort="desc")
        self.assertEqual(
            [e["id"] for e in asc_res["events"]],
            list(reversed([e["id"] for e in desc_res["events"]])),
        )

        # Search by category name ("Current Event")
        cat_search = get_events(TEST_BACKUP_ID, search=CAT_CURRENT_EVENT_NAME)
        self.assertEqual(cat_search["total_items"], all_res["total_items"])


@skip_in_production_or_missing_fixture()
class TestCharacterAndGroupMutations(unittest.TestCase):
    """Tests mutating character and group state on the seeded test backup."""

    @classmethod
    def setUpClass(cls):
        if not (DATA_ROOT / "Backups" / TEST_BACKUP_NAME / "backup.sqlite").exists():
            seed_test_backup(TEST_BACKUP_ID)
            SceneManager.clear_cache()
            close_all_engines()

    @classmethod
    def tearDownClass(cls):
        SceneManager.clear_cache()
        close_all_engines()

    def test_character_attribute_update_roundtrip(self):
        chars = get_characters(TEST_BACKUP_ID)
        self.assertGreater(len(chars), 0)
        target_char = chars[0]
        cid = target_char["id"]
        orig_tags = list(target_char["tags"])

        # Mutate tags by toggling origin
        if "canon" in orig_tags:
            test_tags = ["oc" if x == "canon" else x for x in orig_tags]
        else:
            test_tags = ["canon" if x == "oc" else x for x in orig_tags]

        upd_res = update_character(TEST_BACKUP_ID, cid, UpdateCharacterRequest(tags=test_tags))
        self.assertEqual(upd_res["status"], "success")

        # Verify mutation reflected
        updated_chars = {c["id"]: c for c in get_characters(TEST_BACKUP_ID)}
        self.assertEqual(updated_chars[cid]["tags"], test_tags)

        # Revert tags
        rev_res = update_character(TEST_BACKUP_ID, cid, UpdateCharacterRequest(tags=orig_tags))
        self.assertEqual(rev_res["status"], "success")

        # Verify revert
        reverted_chars = {c["id"]: c for c in get_characters(TEST_BACKUP_ID)}
        self.assertEqual(reverted_chars[cid]["tags"], orig_tags)

    def test_character_writer_id_update_and_unassign(self):
        from server import get_writers_detailed
        chars = get_characters(TEST_BACKUP_ID)
        writers_detailed = get_writers_detailed(TEST_BACKUP_ID)
        self.assertGreater(len(chars), 0)
        self.assertGreater(len(writers_detailed), 1)

        target_char = chars[0]
        cid = target_char["id"]
        orig_writer_id = target_char.get("writer_id")
        alt_writer = next((w for w in writers_detailed if w["id"] != orig_writer_id), writers_detailed[0])

        try:
            # Assign by writer_id
            assign_res = update_character(TEST_BACKUP_ID, cid, UpdateCharacterRequest(writer_id=alt_writer["id"]))
            self.assertEqual(assign_res["status"], "success")
            self.assertEqual(assign_res["character"]["writer_id"], alt_writer["id"])

            # Unassign via explicit writer_id=None
            unassign_res = update_character(TEST_BACKUP_ID, cid, UpdateCharacterRequest(writer_id=None))
            self.assertEqual(unassign_res["status"], "success")
            self.assertIsNone(unassign_res["character"]["writer_id"])
            self.assertEqual(unassign_res["character"]["writer"], [])
        finally:
            update_character(TEST_BACKUP_ID, cid, UpdateCharacterRequest(writer_id=orig_writer_id))

    def test_nest_and_unnest_character_roundtrip(self):
        chars = get_characters(TEST_BACKUP_ID)
        self.assertGreater(len(chars), 1)
        c_parent = chars[0]["id"]
        c_child = chars[-1]["id"]

        # Nest child under parent
        nest_res = nest_character(
            TEST_BACKUP_ID,
            NestCharacterRequest(child_id=c_child, parent_id=c_parent, version_type="npc"),
        )
        self.assertEqual(nest_res["status"], "success")

        # Unnest back to root
        unnest_res = unnest_character(TEST_BACKUP_ID, c_child)
        self.assertEqual(unnest_res["status"], "success")

    def test_group_crud_roundtrip(self):
        chars = get_characters(TEST_BACKUP_ID)
        self.assertGreater(len(chars), 2)
        c1 = chars[1]["id"]
        c2 = chars[2]["id"]

        # Create group
        new_group = create_group(
            TEST_BACKUP_ID,
            CreateGroupRequest(names=["TestSuite Alpha Group"], member_ids=[c1]),
        )
        self.assertIn("id", new_group)
        gid = new_group["id"]

        try:
            # Update group
            upd_res = update_group(
                TEST_BACKUP_ID,
                gid,
                UpdateGroupRequest(names=["TestSuite Beta Group"], member_ids=[c1, c2]),
            )
            self.assertEqual(upd_res["status"], "success")

            # Verify in get_groups
            groups = get_groups(TEST_BACKUP_ID)
            matching = [g for g in groups if g["id"] == gid]
            self.assertEqual(len(matching), 1)
            self.assertIn("TestSuite Beta Group", matching[0]["names"])
        finally:
            # Clean up the test group from database and sync snapshot
            backup_path = t.get_backup_path(TEST_BACKUP_ID)
            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                session.query(CharacterModel).filter(CharacterModel.group_pk == gid).update({"group_pk": None})
                session.query(GroupNameModel).filter(GroupNameModel.group_pk == gid).delete()
                session.query(CharacterGroupModel).filter(CharacterGroupModel.pk == gid).delete()
                session.flush()
                export_character_list_snapshot(session, TEST_BACKUP_ID, write_to_disk=True)

    def test_top_level_npc_tags_and_roundtrip(self):
        chars = get_characters(TEST_BACKUP_ID)
        # Character SAMPLE_NPC_CHAR_ID ('Dean Dumbledore') is a known top-level NPC in testing-codex
        npc_char = next((c for c in chars if c["id"] == SAMPLE_NPC_CHAR_ID), None)
        self.assertIsNotNone(npc_char)
        self.assertIn("npc", npc_char["tags"])

        # Check SQLite DB state directly
        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            db_char = session.query(CharacterModel).filter(
                CharacterModel.backup_id == TEST_BACKUP_ID,
                CharacterModel.char_id == SAMPLE_NPC_CHAR_ID
            ).first()
            self.assertIsNotNone(db_char)
            self.assertIsNone(db_char.parent_pk)
            self.assertEqual(db_char.version_type, "npc")

        # Test updating a character on TEST_BACKUP_ID with NPC tag
        chars2 = get_characters(TEST_BACKUP_ID)
        target = chars2[0]
        cid = target["id"]
        orig_tags = list(target["tags"])
        new_tags = list(orig_tags)
        if "npc" not in new_tags:
            new_tags.append("npc")

        try:
            upd_res = update_character(TEST_BACKUP_ID, cid, UpdateCharacterRequest(tags=new_tags))
            self.assertEqual(upd_res["status"], "success")

            backup_path_2 = t.get_backup_path(TEST_BACKUP_ID)
            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path_2) as session:
                mutated = session.query(CharacterModel).filter(
                    CharacterModel.backup_id == TEST_BACKUP_ID,
                    CharacterModel.char_id == cid
                ).first()
                self.assertEqual(mutated.version_type, "npc")
        finally:
            update_character(TEST_BACKUP_ID, cid, UpdateCharacterRequest(tags=orig_tags))


@skip_in_production_or_missing_fixture()
class TestBackupConfigEndpoints(unittest.TestCase):
    """Tests the backup config saving, loading, and run triggering endpoints."""

    @classmethod
    def setUpClass(cls):
        if not (DATA_ROOT / "Backups" / TEST_BACKUP_NAME / "backup.sqlite").exists():
            seed_test_backup(TEST_BACKUP_ID)
            SceneManager.clear_cache()
            close_all_engines()

    @classmethod
    def tearDownClass(cls):
        SceneManager.clear_cache()
        close_all_engines()
        reset_test_backup()

    def test_update_backup_config(self):
        import copy
        import tempfile
        from unittest.mock import patch
        from db.models import BackupCategoryConfigModel, CategoryConfigKind

        orig_config = get_backup_config(TEST_BACKUP_ID)
        self.assertNotIn("rbac", orig_config)
        modified_config = copy.deepcopy(orig_config)
        modified_config["admin"]["keepMode"] = True
        modified_config["admin"]["categoriesToKeep"] = [CAT_RP_BAR_ID]
        modified_config["admin"]["chatroomCategories"] = [CAT_GROUP_CHATS_ID]
        modified_config["admin"]["eventCategories"] = [CAT_EVENT_STORAGE_ID]
        modified_config["admin"]["verbosity"]["debugFiles"] = False

        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        try:
            # 1. Test updating backup config succeeds and persists to SQLite
            res = update_backup_config(TEST_BACKUP_ID, modified_config)
            self.assertEqual(res["status"], "success")

            # 2. Test reading back modified config from SQLite
            saved = get_backup_config(TEST_BACKUP_ID)
            self.assertNotIn("rbac", saved)
            self.assertTrue(saved["admin"]["keepMode"])
            self.assertEqual(saved["admin"]["categoriesToKeep"], [CAT_RP_BAR_ID])
            self.assertEqual(saved["admin"]["chatroomCategories"], [CAT_GROUP_CHATS_ID])
            self.assertEqual(saved["admin"]["eventCategories"], [CAT_EVENT_STORAGE_ID])
            self.assertFalse(saved["admin"]["verbosity"]["debugFiles"])

            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                b_row = session.query(BackupModel).filter_by(backup_id=TEST_BACKUP_ID).one()
                self.assertTrue(b_row.keep_mode)
                self.assertFalse(b_row.debug_files)
                cat_rows = (
                    session.query(BackupCategoryConfigModel)
                    .filter_by(backup_id=TEST_BACKUP_ID)
                    .all()
                )
                by_kind = {(r.kind, r.category_ref) for r in cat_rows}
                self.assertIn((CategoryConfigKind.KEEP.value, CAT_RP_BAR_ID), by_kind)
                self.assertIn((CategoryConfigKind.CHATROOM.value, CAT_GROUP_CHATS_ID), by_kind)
                self.assertIn((CategoryConfigKind.EVENT.value, CAT_EVENT_STORAGE_ID), by_kind)

            # 3. Verify SQLite config read/write works even when backup_config.json is absent
            with tempfile.TemporaryDirectory() as tmp_dir:
                tmp_backup_dir = Path(tmp_dir) / "Backups" / "NoJsonConfig"
                tmp_backup_dir.mkdir(parents=True, exist_ok=True)
                init_db(backup_id="777000301", backup_path=tmp_backup_dir.as_posix())
                with db_session(backup_id="777000301", backup_path=tmp_backup_dir.as_posix()) as session:
                    session.add(
                        BackupModel(
                            backup_id="777000301",
                            backup_name="NoJsonBackup",
                            server_id=TEST_SERVER_ID,
                            server_name="NoJson Guild",
                            path="Backups/NoJsonConfig",
                        )
                    )
                self.assertFalse((tmp_backup_dir / "backup_config.json").exists())
                with patch(
                    "server.resolve_authorized_backup",
                    return_value=(tmp_backup_dir.as_posix(), {"sub": "1"}, "server_admin", 4, {"server_id": TEST_SERVER_ID}),
                ), patch(
                    "server.get_authorized_backup_path",
                    return_value=tmp_backup_dir.as_posix(),
                ):
                    upd_res = update_backup_config(
                        "777000301",
                        {
                            "admin": {
                                "backupName": "UpdatedNoJson",
                                "keepMode": True,
                                "categoriesToKeep": ["999888777666555444"],
                            }
                        },
                    )
                    self.assertEqual(upd_res["status"], "success")
                    self.assertFalse((tmp_backup_dir / "backup_config.json").exists())
                    loaded_no_json = get_backup_config("777000301")
                    self.assertEqual(loaded_no_json["admin"]["backupName"], "UpdatedNoJson")
                    self.assertTrue(loaded_no_json["admin"]["keepMode"])
                    self.assertEqual(loaded_no_json["admin"]["categoriesToKeep"], ["999888777666555444"])

                    # Verify update_backup_config preserves existing RBAC even if payload contains rbac
                    from db.config_service import load_rbac_config_dict, save_rbac_config_dict
                    save_rbac_config_dict(
                        backup_id="777000301",
                        backup_path=tmp_backup_dir.as_posix(),
                        rbac_data={"adminRoleIds": ["123456789012345678"]},
                    )
                    update_backup_config(
                        "777000301",
                        {
                            "admin": {"backupName": "UpdatedWithRbacKey"},
                            "rbac": {"adminRoleIds": []},
                        },
                    )
                    self.assertEqual(
                        load_rbac_config_dict(backup_id="777000301", backup_path=tmp_backup_dir.as_posix())["adminRoleIds"],
                        ["123456789012345678"],
                    )
                close_all_engines()
        finally:
            # Clean up
            update_backup_config(TEST_BACKUP_ID, orig_config)

    def test_create_new_backup_initializes_sql_and_does_not_touch_global_config(self):
        import asyncio
        import tempfile
        from fastapi import BackgroundTasks
        from unittest.mock import patch
        from db.models import BackupCategoryConfigModel, BackupRbacEntryModel, CategoryConfigKind, SyncStatus
        from tests.test_env import use_socket_free_asyncio

        global_cfg_path = PROJECT_ROOT / "res" / "config.json"
        global_cfg_before = global_cfg_path.read_text(encoding="utf-8") if global_cfg_path.exists() else None
        global_mtime_before = global_cfg_path.stat().st_mtime_ns if global_cfg_path.exists() else None

        payload = {
            "admin": {
                "serverId": TEST_SERVER_ID,
                "serverName": "Create Test Guild",
                "backupName": "My New SQL Backup!",
                "storageMode": "full",
                "keepMode": True,
                "categoriesToKeep": [CAT_RP_BAR_ID],
                "chatroomCategories": [CAT_GROUP_CHATS_ID],
                "eventCategories": [CAT_EVENT_STORAGE_ID],
                "verbosity": {
                    "info": True,
                    "debug": False,
                    "console": True,
                    "log": True,
                    "debugFiles": False,
                },
            },
            "rbac": {
                "adminRoleIds": ["100000000000000001"],
                "curatorRoleIds": ["100000000000000002"],
                "participantRoleIds": [],
                "restrictedUserIds": [],
                "blockedUserIds": [],
            },
        }

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                t.invalidate_backups_index_cache()
                bg = BackgroundTasks()
                with patch.dict(os.environ, {"SOCRATES_DATA_DIR": tmp_dir}, clear=False):
                    with patch("server.run_script_in_background") as mock_bg_run:
                        res = create_new_backup(payload, bg)
                        with use_socket_free_asyncio():
                            asyncio.run(bg())

                self.assertEqual(res["status"], "started")
                created_id = res["backup_id"]
                rel_path = res["path"]
                self.assertTrue(created_id)
                self.assertTrue(rel_path.startswith("Backups/"))
                mock_bg_run.assert_called_once_with("sync_server.py", created_id)

                # Verify res/config.json was NOT touched
                if global_cfg_before is not None:
                    self.assertEqual(global_cfg_path.read_text(encoding="utf-8"), global_cfg_before)
                    self.assertEqual(global_cfg_path.stat().st_mtime_ns, global_mtime_before)

                # Verify backup.sqlite exists and has BackupModel, BackupCategoryConfigModel, and BackupRbacEntryModel
                new_backup_dir = Path(tmp_dir) / rel_path
                self.assertTrue((new_backup_dir / "backup.sqlite").is_file())
                with db_session(backup_id=created_id, backup_path=new_backup_dir.as_posix()) as session:
                    b_row = session.query(BackupModel).filter_by(backup_id=created_id).one()
                    self.assertEqual(b_row.backup_name, "My New SQL Backup!")
                    self.assertEqual(b_row.server_id, TEST_SERVER_ID)
                    self.assertEqual(b_row.storage_mode, "full")
                    self.assertTrue(b_row.keep_mode)
                    self.assertFalse(b_row.log_debug)
                    self.assertEqual(b_row.sync_status, SyncStatus.SYNCING.value)

                    cats = session.query(BackupCategoryConfigModel).filter_by(backup_id=created_id).all()
                    cat_pairs = {(c.kind, c.category_ref) for c in cats}
                    self.assertEqual(
                        cat_pairs,
                        {
                            (CategoryConfigKind.KEEP.value, CAT_RP_BAR_ID),
                            (CategoryConfigKind.CHATROOM.value, CAT_GROUP_CHATS_ID),
                            (CategoryConfigKind.EVENT.value, CAT_EVENT_STORAGE_ID),
                        },
                    )

                    rbac_rows = session.query(BackupRbacEntryModel).filter_by(backup_id=created_id).all()
                    rbac_tuples = {(r.target_type, r.access_level, r.discord_id) for r in rbac_rows}
                    self.assertEqual(
                        rbac_tuples,
                        {
                            ("role", "admin", "100000000000000001"),
                            ("role", "curator", "100000000000000002"),
                        },
                    )

                # Verify t.get_backups_index() immediately discovers the newly created backup
                with patch.dict(os.environ, {"SOCRATES_DATA_DIR": tmp_dir}, clear=False):
                    t.invalidate_backups_index_cache()
                    idx = t.get_backups_index()
                self.assertTrue(any(str(item.get("backup_id")) == created_id for item in idx))
            finally:
                close_all_engines()
                t.invalidate_backups_index_cache()

    def test_update_backup_config_role_mutual_exclusion_and_aliases(self):
        import tempfile
        from unittest.mock import patch
        from db.models import ChannelModel
        from server import app, register_dev_login_route
        from tests.test_env import make_test_client

        with tempfile.TemporaryDirectory() as tmp_dir:
            tmp_backup_dir = Path(tmp_dir) / "Backups" / "OverlapCfg"
            tmp_backup_dir.mkdir(parents=True, exist_ok=True)
            bid = "777000302"
            try:
                init_db(backup_id=bid, backup_path=tmp_backup_dir.as_posix())
                with db_session(backup_id=bid, backup_path=tmp_backup_dir.as_posix()) as session:
                    session.add(
                        BackupModel(
                            backup_id=bid,
                            backup_name="OverlapTest",
                            server_id=TEST_SERVER_ID,
                            server_name="Overlap Guild",
                            path="Backups/OverlapCfg",
                        )
                    )
                    session.flush()
                    session.add(
                        ChannelModel(
                            backup_id=bid,
                            discord_id=CAT_GROUP_CHATS_ID,
                            type="GuildCategory",
                            name=CAT_GROUP_CHATS_NAME,
                            position=7,
                            path=CAT_GROUP_CHATS_PATH,
                        )
                    )

                with patch.dict(
                    os.environ,
                    {
                        "SOCRATES_ENV": "development",
                        "SOCRATES_ENABLE_DEV_LOGIN": "true",
                        "SOCRATES_DEV_ROLE": "instance_admin",
                        "K_SERVICE": "",
                    },
                    clear=False,
                ), patch(
                    "server.resolve_authorized_backup",
                    return_value=(tmp_backup_dir.as_posix(), {"sub": "1"}, "server_admin", 4, {"server_id": TEST_SERVER_ID}),
                ), patch(
                    "server.get_authorized_backup_path",
                    return_value=tmp_backup_dir.as_posix(),
                ):
                    register_dev_login_route(app)
                    with make_test_client(app) as client:
                        login_resp = client.post(
                            "/api/auth/dev-login",
                            headers={"Origin": "http://localhost:5173"},
                        )
                        self.assertEqual(login_resp.status_code, 200)
                        csrf_tok = login_resp.json()["csrf_token"]
                        hdrs = {
                            "Origin": "http://localhost:5173",
                            "X-CSRF-Token": csrf_tok,
                        }

                        # Seed initial chatroom category by Snowflake ID
                        r_seed = client.put(
                            f"/api/codices/{bid}/config",
                            json={"admin": {"chatroomCategories": [CAT_GROUP_CHATS_ID], "eventCategories": []}},
                            headers=hdrs,
                        )
                        self.assertEqual(r_seed.status_code, 200)

                        # 1. Partial PUT with leading-space prefixed category name aliasing existing DB chatroom ID -> 400
                        r_partial = client.put(
                            f"/api/codices/{bid}/config",
                            json={"admin": {"eventCategories": [f"  {CAT_GROUP_CHATS_PATH} "]}},
                            headers=hdrs,
                        )
                        self.assertEqual(r_partial.status_code, 400)
                        self.assertIn("chatroomCategories", r_partial.json()["detail"])

                        # 2. Single PUT with ID-vs-name aliasing across chatroomCategories and eventCategories -> 400
                        r_alias = client.put(
                            f"/api/codices/{bid}/config",
                            json={
                                "admin": {
                                    "chatroomCategories": [CAT_GROUP_CHATS_ID],
                                    "eventCategories": [CAT_GROUP_CHATS_NAME],
                                }
                            },
                            headers=hdrs,
                        )
                        self.assertEqual(r_alias.status_code, 400)

                        # 3. Single PUT with leading-whitespace prefixed duplicate across both fields -> 422
                        r_prefix = client.put(
                            f"/api/codices/{bid}/config",
                            json={
                                "admin": {
                                    "chatroomCategories": [f"  {CAT_GROUP_CHATS_PATH} "],
                                    "eventCategories": [CAT_GROUP_CHATS_NAME.lower()],
                                }
                            },
                            headers=hdrs,
                        )
                        self.assertEqual(r_prefix.status_code, 422)

                        # Verify rejected updates did not alter persisted SQL config
                        saved = get_backup_config(bid)
                        self.assertEqual(saved["admin"]["chatroomCategories"], [CAT_GROUP_CHATS_ID])
                        self.assertEqual(saved["admin"]["eventCategories"], [])
            finally:
                close_all_engines()
                t.invalidate_backups_index_cache()

    def test_get_backup_logs(self):
        logs_res = get_backup_logs(TEST_BACKUP_ID, lines=5)
        self.assertIsInstance(logs_res, dict)
        self.assertIn("lines", logs_res)
        self.assertIsInstance(logs_res["lines"], list)

    def test_clear_backup_logs(self):
        log_path = DATA_ROOT / "Backups" / TEST_BACKUP_NAME / "log.txt"
        had_file = log_path.exists()
        orig_content = log_path.read_text(encoding="utf-8") if had_file else ""
        try:
            log_path.write_text("line1\nline2\n", encoding="utf-8")
            res = clear_backup_logs(TEST_BACKUP_ID)
            self.assertEqual(res, {"status": "cleared"})
            self.assertEqual(log_path.read_text(encoding="utf-8"), "")
        finally:
            if had_file:
                log_path.write_text(orig_content, encoding="utf-8")
            else:
                log_path.write_text("", encoding="utf-8")

    def test_admin_reset_and_seed_testing_backup(self):
        reset_res = reset_testing_backup()
        self.assertEqual(reset_res["status"], "success")
        self.assertFalse((DATA_ROOT / "Backups" / TEST_BACKUP_NAME / "backup.sqlite").exists())

        seed_res = seed_testing_backup()
        self.assertEqual(seed_res["status"], "success")
        self.assertIn("report", seed_res)
        self.assertTrue((DATA_ROOT / "Backups" / TEST_BACKUP_NAME / "backup.sqlite").exists())
        self.assertEqual(seed_res["report"]["characters_count"], BASE_CHARACTERS_TOP_COUNT)
        self.assertEqual(seed_res["report"]["scenes_count"], BASE_RP_SCENES_COUNT)

    def test_admin_run_python_tests(self):
        import time
        from unittest.mock import patch, MagicMock

        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = "\033[92mTest output\033[0m\n"
        mock_proc.stderr = "Ran 37 tests in 1.234s\n\nOK\n"

        with (
            patch("db.test_backup_service.stage_tmp_test_data_root"),
            patch("server._audit"),
            patch("subprocess.run", return_value=mock_proc) as mock_run,
        ):
            res = run_python_tests()
            self.assertEqual(res["status"], "running")

            st = get_python_tests_status()
            for _ in range(200):
                if st.get("status") != "running":
                    break
                time.sleep(0.01)
                st = get_python_tests_status()

            self.assertEqual(mock_run.call_count, 2)
            self.assertEqual(st["status"], "success")
            self.assertEqual(st["returncode"], 0)
            self.assertIn("Test output", st["output"])
            self.assertIn("Ran 37 tests", st["output"])
            self.assertNotIn("\033[92m", st["output"])


@skip_in_production_or_missing_fixture()
class TestOutdatedSchemaEndpoint(unittest.TestCase):
    """Tests loading backup info and curation summary on a database with an outdated schema."""

    TEST_BACKUP_ID = TEST_BACKUP_ID

    @classmethod
    def setUpClass(cls):
        reset_test_backup()
        seed_test_backup(cls.TEST_BACKUP_ID)
        # Delete existing schema_version records and stamp as 3 to simulate an outdated database
        with db_session(cls.TEST_BACKUP_ID) as session:
            from db.models import SchemaVersionModel
            session.query(SchemaVersionModel).delete()
            stamp_schema_version(session, 3)

    @classmethod
    def tearDownClass(cls):
        try:
            with db_session(cls.TEST_BACKUP_ID) as session:
                from db.models import SchemaVersionModel, CURRENT_SCHEMA_VERSION
                session.query(SchemaVersionModel).delete()
                stamp_schema_version(
                    session,
                    CURRENT_SCHEMA_VERSION,
                    description="Restored after TestOutdatedSchemaEndpoint",
                )
        except Exception:
            pass
        close_all_engines()
        reset_test_backup()

    def test_outdated_schema_v3_loads_successfully(self):
        info = get_backup_info(self.TEST_BACKUP_ID)
        self.assertIsInstance(info, dict)
        self.assertTrue(info.get("is_schema_outdated"))
        self.assertEqual(info.get("schema_version"), 3)
        from db.models import CURRENT_SCHEMA_VERSION
        self.assertEqual(info.get("current_schema_version"), CURRENT_SCHEMA_VERSION)
        self.assertGreater(info.get("number_of_scenes", 0), 0)

    def test_outdated_schema_curation_summary_does_not_fail(self):
        summary = get_curation_summary(self.TEST_BACKUP_ID)
        self.assertIsInstance(summary, dict)
        self.assertIn("unresolved_issues", summary)
        self.assertIn("unassigned_characters", summary)
        self.assertIn("flagged_messages", summary)
        self.assertIn("unlinked_writers", summary)

    def test_outdated_schema_my_writer_does_not_fail(self):
        writer = get_my_writer(self.TEST_BACKUP_ID, user={"sub": "nonexistent_discord_id"})
        self.assertIsNone(writer)


@skip_in_production_or_missing_fixture()
class TestErrorHandlingHTTP(unittest.TestCase):
    """Tests graceful server error handling and exception handler payloads for nonexistent, missing-DB, and outdated-schema backups."""

    TEST_BACKUP_ID = TEST_BACKUP_ID
    MISSING_BACKUP_ID = "999999999999"

    def setUp(self):
        reset_test_backup()
        close_all_engines()

    def tearDown(self):
        close_all_engines()
        reset_test_backup()

    @staticmethod
    def _run_handler(coro):
        try:
            coro.send(None)
        except StopIteration as stop:
            return stop.value
        raise AssertionError("Exception handler unexpectedly yielded")

    @staticmethod
    def _mock_request(path: str = "/api/test"):
        req = MagicMock()
        req.url.path = path
        req.state = MagicMock()
        return req

    def test_exception_handlers_return_explicit_json_codes(self):
        req = self._mock_request(f"/api/codices/{TEST_BACKUP_ID}/scenes")

        resp_404 = self._run_handler(
            db_connection_exception_handler(req, exc.DatabaseConnectionError("No SQLite DB found"))
        )
        self.assertEqual(resp_404.status_code, 404)
        self.assertEqual(json.loads(resp_404.body), {"detail": "No SQLite DB found", "error": "database_not_found"})

        resp_400 = self._run_handler(
            schema_mismatch_exception_handler(req, exc.DatabaseSchemaMismatchError("Schema outdated"))
        )
        self.assertEqual(resp_400.status_code, 400)
        self.assertEqual(json.loads(resp_400.body), {"detail": "Schema outdated", "error": "schema_mismatch"})

        resp_500 = self._run_handler(
            database_exception_handler(req, OperationalError("SELECT 1", {}, Exception("line1\nline2")))
        )
        self.assertEqual(resp_500.status_code, 500)
        payload_500 = json.loads(resp_500.body)
        self.assertEqual(payload_500.get("error"), "database_error")
        self.assertNotIn("\n", payload_500.get("detail", ""))

    def test_missing_database_raises_database_connection_error(self):
        mock_req = self._mock_request()
        fake_user = {"sub": "test_user_123"}
        calls = [
            ("get_backup_info", lambda: get_backup_info(self.TEST_BACKUP_ID)),
            ("get_curation_summary", lambda: get_curation_summary(self.TEST_BACKUP_ID)),
            ("get_my_writer", lambda: get_my_writer(self.TEST_BACKUP_ID, user=fake_user)),
            ("get_characters", lambda: get_characters(self.TEST_BACKUP_ID)),
            ("get_characters_by_me", lambda: get_characters(self.TEST_BACKUP_ID, by_me=True, request=mock_req)),
            ("get_groups", lambda: get_groups(self.TEST_BACKUP_ID)),
            ("get_writers_detailed", lambda: get_writers_detailed(self.TEST_BACKUP_ID)),
            ("get_writer_link_suggestions", lambda: get_writer_link_suggestions(self.TEST_BACKUP_ID)),
            ("get_scenes", lambda: get_scenes(self.TEST_BACKUP_ID)),
            ("get_scenes_by_me", lambda: get_scenes(self.TEST_BACKUP_ID, by_me=True, request=mock_req)),
            ("get_sessions", lambda: get_sessions(self.TEST_BACKUP_ID)),
            ("get_sessions_by_me", lambda: get_sessions(self.TEST_BACKUP_ID, by_me=True, request=mock_req)),
            ("get_events", lambda: get_events(self.TEST_BACKUP_ID)),
            ("get_events_by_me", lambda: get_events(self.TEST_BACKUP_ID, by_me=True, request=mock_req)),
            ("get_scene_issues", lambda: get_scene_issues(self.TEST_BACKUP_ID)),
            ("get_flagged_messages", lambda: get_flagged_messages(self.TEST_BACKUP_ID)),
        ]
        for name, fn in calls:
            with self.subTest(endpoint=name):
                with self.assertRaises(exc.DatabaseConnectionError):
                    fn()

    def test_nonexistent_backup_raises_404_or_missing_db_not_500(self):
        fake_user = {"sub": "test_user_123"}
        calls = [
            ("get_backup_info", lambda: get_backup_info(self.MISSING_BACKUP_ID)),
            ("get_curation_summary", lambda: get_curation_summary(self.MISSING_BACKUP_ID)),
            ("get_my_writer", lambda: get_my_writer(self.MISSING_BACKUP_ID, user=fake_user)),
            ("get_characters", lambda: get_characters(self.MISSING_BACKUP_ID)),
            ("get_scenes", lambda: get_scenes(self.MISSING_BACKUP_ID)),
            ("get_sessions", lambda: get_sessions(self.MISSING_BACKUP_ID)),
            ("get_events", lambda: get_events(self.MISSING_BACKUP_ID)),
            ("get_scene_issues", lambda: get_scene_issues(self.MISSING_BACKUP_ID)),
            ("get_flagged_messages", lambda: get_flagged_messages(self.MISSING_BACKUP_ID)),
        ]
        for name, fn in calls:
            with self.subTest(endpoint=name):
                try:
                    fn()
                    self.fail(f"{name} unexpectedly succeeded for nonexistent backup")
                except HTTPException as http_err:
                    self.assertEqual(http_err.status_code, 404)
                except exc.DatabaseConnectionError:
                    pass

    def test_outdated_schema_does_not_mutate_db_or_return_500(self):
        seed_test_backup(self.TEST_BACKUP_ID)
        with db_session(self.TEST_BACKUP_ID) as session:
            from db.models import SchemaVersionModel
            session.query(SchemaVersionModel).delete()
            stamp_schema_version(session, 4)
            # Simulate an older v4 database that did not yet have the events table
            session.execute(text("DROP TABLE IF EXISTS events"))
            session.commit()
        close_all_engines()

        info_data = get_backup_info(self.TEST_BACKUP_ID)
        self.assertTrue(info_data.get("is_schema_outdated"))
        self.assertEqual(info_data.get("schema_version"), 4)
        self.assertEqual(info_data.get("number_of_events"), 0)

        summary_data = get_curation_summary(self.TEST_BACKUP_ID)
        self.assertIsInstance(summary_data, dict)

        writer_data = get_my_writer(self.TEST_BACKUP_ID, user={"sub": "nonexistent_discord_id"})
        self.assertIsNone(writer_data)

        # Ensure read-only status/summary endpoints did NOT run create_all() to recreate 'events'
        tables = set(inspect(init_db(self.TEST_BACKUP_ID, check_version=False)).get_table_names())
        self.assertNotIn("events", tables)

        # Schema-dependent endpoints should fail explicitly with DatabaseSchemaMismatchError (400), never 500
        mismatch_calls = [
            ("get_scenes", lambda: get_scenes(self.TEST_BACKUP_ID)),
            ("get_sessions", lambda: get_sessions(self.TEST_BACKUP_ID)),
            ("get_events", lambda: get_events(self.TEST_BACKUP_ID)),
            ("get_characters", lambda: get_characters(self.TEST_BACKUP_ID)),
            ("get_groups", lambda: get_groups(self.TEST_BACKUP_ID)),
            ("get_writers_detailed", lambda: get_writers_detailed(self.TEST_BACKUP_ID)),
            ("get_writer_link_suggestions", lambda: get_writer_link_suggestions(self.TEST_BACKUP_ID)),
            ("get_scene_issues", lambda: get_scene_issues(self.TEST_BACKUP_ID)),
            ("get_flagged_messages", lambda: get_flagged_messages(self.TEST_BACKUP_ID)),
        ]
        for name, fn in mismatch_calls:
            with self.subTest(endpoint=name):
                with self.assertRaises(exc.DatabaseSchemaMismatchError):
                    fn()


class TestOfflineAndArchiveEndpoints(unittest.TestCase):
    """Tests API guards: PUT /config locks & mode immutability, POST /archive, offline /sync & /reindex & /full-content."""

    GUILD_ID = TEST_SERVER_ID
    ADMIN_ROLE = "100000000000000001"
    CURATOR_ROLE = "100000000000000002"

    def _setup_backup(self, tmp_dir: str, bid: str, storage_mode: str = "backupless", with_data_json: bool = False) -> Path:
        from datetime import datetime, timezone
        from db.config_service import save_backup_config_dict
        from db.models import ChannelModel, FlaggedKind, FlaggedMessageModel

        now_utc = datetime.now(timezone.utc)
        b_dir = Path(tmp_dir) / "Backups" / f"Backup_{bid}"
        b_dir.mkdir(parents=True, exist_ok=True)
        save_backup_config_dict(
            backup_id=bid,
            backup_path=b_dir.as_posix(),
            config_data={
                "admin": {
                    "serverId": self.GUILD_ID,
                    "serverName": "Phase4 API Guild",
                    "backupName": f"Phase4_{bid}",
                    "storageMode": storage_mode,
                    "keepMode": True,
                    "categoriesToKeep": ["1001"],
                },
                "rbac": {
                    "adminRoleIds": [self.ADMIN_ROLE],
                    "curatorRoleIds": [self.CURATOR_ROLE],
                    "participantRoleIds": [],
                    "restrictedUserIds": [],
                    "blockedUserIds": [],
                },
            },
            create_db_if_missing=True,
        )
        with db_session(backup_id=bid, backup_path=b_dir.as_posix()) as session:
            cat = ChannelModel(
                backup_id=bid,
                discord_id="1001",
                type="GuildCategory",
                name="Roleplay",
                position=1,
                path="1# Roleplay",
                is_deleted=False,
            )
            session.add(cat)
            session.flush()
            ch = ChannelModel(
                backup_id=bid,
                discord_id="2001",
                type="GuildTextChat",
                parent_pk=cat.pk,
                name="tavern",
                position=1,
                path="2001.json",
                is_deleted=False,
            )
            session.add(ch)
            session.flush()
            session.add(
                FlaggedMessageModel(
                    backup_id=bid,
                    message_id="900000000000000901",
                    channel_pk=ch.pk,
                    kind=FlaggedKind.FAILED_TUPPER.value,
                    content="Excerpt text...",
                    is_excerpt_truncated=True,
                    author={"id": "555", "name": "User", "isBot": False},
                    flagged_at=now_utc,
                )
            )
            session.add(
                FlaggedMessageModel(
                    backup_id=bid,
                    message_id="900000000000000902",
                    channel_pk=ch.pk,
                    kind=FlaggedKind.FAILED_TUPPER.value,
                    content="Missing local excerpt...",
                    is_excerpt_truncated=True,
                    author={"id": "555", "name": "User", "isBot": False},
                    flagged_at=now_utc,
                )
            )
        if with_data_json:
            data_dir = b_dir / "Data"
            data_dir.mkdir(parents=True, exist_ok=True)
            (data_dir / "2001.json").write_text(
                json.dumps({
                    "guild": {"id": self.GUILD_ID, "name": "Phase4 API Guild"},
                    "channel": {"id": "2001", "type": "GuildTextChat", "categoryId": "1001", "category": "Roleplay", "name": "tavern"},
                    "messages": [
                        {"id": "900000000000000901", "content": "Full archived message text!", "is_deleted": False}
                    ],
                }),
                encoding="utf-8",
            )
        t.invalidate_backups_index_cache()
        return b_dir

    def test_put_config_rejects_storage_mode_change_and_syncing_paused_while_allowing_failed_reset(self):
        import tempfile
        from unittest.mock import patch
        from db.models import SyncStatus

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "777000501"
                b_dir = self._setup_backup(tmp_dir, bid, storage_mode="backupless")
                with patch(
                    "server.resolve_authorized_backup",
                    return_value=(b_dir.as_posix(), {"sub": "1"}, "server_admin", 4, {"server_id": self.GUILD_ID}),
                ), patch(
                    "server.get_authorized_backup_path",
                    return_value=b_dir.as_posix(),
                ):
                    # 1. Reject changing storageMode (400)
                    with self.assertRaises(HTTPException) as ctx_mode:
                        update_backup_config(bid, {"admin": {"storageMode": "full"}})
                    self.assertEqual(ctx_mode.exception.status_code, 400)
                    self.assertEqual(
                        ctx_mode.exception.detail,
                        "Storage mode cannot be changed on an existing Codex. Use Archive Codex or create a new Codex instead.",
                    )

                    with self.assertRaises(HTTPException) as ctx_top:
                        update_backup_config(bid, {"storageMode": "offline"})
                    self.assertEqual(ctx_top.exception.status_code, 400)
                    self.assertEqual(
                        ctx_top.exception.detail,
                        "Storage mode cannot be changed on an existing Codex. Use Archive Codex or create a new Codex instead.",
                    )

                    # Reject creating a new Discord Codex with storageMode == 'offline' (400)
                    from fastapi import BackgroundTasks
                    with self.assertRaises(HTTPException) as ctx_new_offline:
                        create_new_backup(
                            {"admin": {"serverId": self.GUILD_ID, "storageMode": "offline"}},
                            BackgroundTasks(),
                        )
                    self.assertEqual(ctx_new_offline.exception.status_code, 400)
                    self.assertEqual(
                        ctx_new_offline.exception.detail,
                        "New Discord Codices only support 'backupless' or 'full' storage modes.",
                    )

                    # 2. Unchanged storageMode succeeds (200)
                    res_same = update_backup_config(
                        bid, {"admin": {"storageMode": "backupless", "backupName": "SameModeName"}}
                    )
                    self.assertEqual(res_same["status"], "success")

                    # 3. Syncing and Paused reject edits (409)
                    for locked_status in (SyncStatus.SYNCING.value, SyncStatus.PAUSED.value):
                        with db_session(backup_id=bid, backup_path=b_dir.as_posix()) as session:
                            b = session.query(BackupModel).filter_by(backup_id=bid).one()
                            b.sync_status = locked_status
                        with self.assertRaises(HTTPException) as ctx_lock:
                            update_backup_config(bid, {"admin": {"backupName": "BlockedEdit"}})
                        self.assertEqual(ctx_lock.exception.status_code, 409)
                        self.assertIn("Finish or cancel the current sync", ctx_lock.exception.detail)

                    # 4. Failed allows edit and resets sync_status='idle', active_sync_mode=None, sync_error=None
                    with db_session(backup_id=bid, backup_path=b_dir.as_posix()) as session:
                        b = session.query(BackupModel).filter_by(backup_id=bid).one()
                        b.sync_status = SyncStatus.FAILED.value
                        b.active_sync_mode = "refresh_discord"
                        b.sync_error = "Previous transient error"

                    res_failed = update_backup_config(
                        bid, {"admin": {"backupName": "RecoveredFromFailed"}}
                    )
                    self.assertEqual(res_failed["status"], "success")
                    with db_session(backup_id=bid, backup_path=b_dir.as_posix()) as session:
                        b = session.query(BackupModel).filter_by(backup_id=bid).one()
                        self.assertEqual(b.sync_status, SyncStatus.IDLE.value)
                        self.assertIsNone(b.active_sync_mode)
                        self.assertIsNone(b.sync_error)
                        self.assertEqual(b.backup_name, "RecoveredFromFailed")
            finally:
                close_all_engines()
                t.invalidate_backups_index_cache()

    def test_archive_endpoint_rbac_immediate_background_and_offline_guards(self):
        import tempfile
        from unittest.mock import patch
        import server as server_mod
        from db.audit_models import AuditLog
        from db.session import audit_db_session
        from tests.test_env import STRONG_TEST_SECRET, make_jwt, make_test_client

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid_full = "777000502"
                bid_bl = "777000503"
                bid_bl_bg = "777000504"
                bid_full_bg = "777000505"
                dir_full = self._setup_backup(tmp_dir, bid_full, storage_mode="full", with_data_json=True)
                dir_bl = self._setup_backup(tmp_dir, bid_bl, storage_mode="backupless", with_data_json=False)
                dir_bl_bg = self._setup_backup(tmp_dir, bid_bl_bg, storage_mode="backupless", with_data_json=False)
                dir_full_bg = self._setup_backup(tmp_dir, bid_full_bg, storage_mode="full", with_data_json=True)

                with patch.dict(
                    os.environ,
                    {
                        "SOCRATES_DATA_DIR": tmp_dir,
                        "JWT_SECRET": STRONG_TEST_SECRET,
                        "SOCRATES_ENV": "test",
                        "DISCORD_TOKEN": "bot-token-should-never-be-called",
                    },
                    clear=False,
                ), patch.object(
                    server_mod,
                    "_get_effective_bot_guilds",
                    return_value={self.GUILD_ID},
                ), patch.object(
                    server_mod.rbac,
                    "fetch_guild_member_roles",
                    side_effect=lambda gid, uid, tok, force_refresh=False: (
                        {self.ADMIN_ROLE} if uid == "9001" else {self.CURATOR_ROLE}
                    ),
                ):
                    cur_tok = make_jwt({"sub": "9002", "username": "curator", "auth_method": "discord", "authorized_guilds": [{"id": self.GUILD_ID}], "csrf": "c1"})
                    adm_tok = make_jwt({"sub": "9001", "username": "admin", "auth_method": "discord", "authorized_guilds": [{"id": self.GUILD_ID}], "csrf": "c2"})
                    hdr_cur = {"Origin": "http://localhost:5173", "X-CSRF-Token": "c1"}
                    hdr_adm = {"Origin": "http://localhost:5173", "X-CSRF-Token": "c2"}

                    with make_test_client(server_mod.app) as client:
                        # 1. Curator cannot archive (403)
                        r_cur = client.post(
                            f"/api/codices/{bid_full}/archive",
                            json={"final_sync": False},
                            cookies={"__session": cur_tok},
                            headers=hdr_cur,
                        )
                        self.assertEqual(r_cur.status_code, 403)

                        # 2. Extra fields rejected (422)
                        r_extra = client.post(
                            f"/api/codices/{bid_full}/archive",
                            json={"extra_field": True},
                            cookies={"__session": adm_tok},
                            headers=hdr_adm,
                        )
                        self.assertEqual(r_extra.status_code, 422)

                        # 3. Syncing and Paused block /archive (409)
                        for blocked_status in ("syncing", "paused"):
                            with db_session(backup_id=bid_full, backup_path=dir_full.as_posix()) as session:
                                b = session.query(BackupModel).filter_by(backup_id=bid_full).one()
                                b.sync_status = blocked_status
                            for body in ({"final_sync": False}, {"final_sync": True}):
                                r_409 = client.post(
                                    f"/api/codices/{bid_full}/archive",
                                    json=body,
                                    cookies={"__session": adm_tok},
                                    headers=hdr_adm,
                                )
                                self.assertEqual(r_409.status_code, 409)
                        with db_session(backup_id=bid_full, backup_path=dir_full.as_posix()) as session:
                            b = session.query(BackupModel).filter_by(backup_id=bid_full).one()
                            b.sync_status = "idle"

                        # 4. Full + final_sync=False -> immediate offline + backup.archive audit
                        r_imm_full = client.post(
                            f"/api/codices/{bid_full}/archive",
                            json={"final_sync": False},
                            cookies={"__session": adm_tok},
                            headers=hdr_adm,
                        )
                        self.assertEqual(r_imm_full.status_code, 200)
                        self.assertEqual(r_imm_full.json()["storage_mode"], "offline")
                        with audit_db_session(backup_dir=dir_full.as_posix()) as a_sess:
                            auds = a_sess.query(AuditLog).filter_by(action="backup.archive").all()
                            self.assertEqual(len(auds), 1)

                        # 5. Archiving already-offline backup returns 400
                        r_again = client.post(
                            f"/api/codices/{bid_full}/archive",
                            json={"final_sync": False},
                            cookies={"__session": adm_tok},
                            headers=hdr_adm,
                        )
                        self.assertEqual(r_again.status_code, 400)
                        self.assertEqual(
                            r_again.json()["detail"],
                            "Codex is already in offline storage mode.",
                        )

                        # 6. Offline blocks /sync (400)
                        for sync_mode in ("incremental", "resume", "rescan_discord", "rescan_local_json"):
                            r_sync_off = client.post(
                                f"/api/codices/{bid_full}/sync",
                                json={"mode": sync_mode},
                                cookies={"__session": adm_tok},
                                headers=hdr_adm,
                            )
                            self.assertEqual(r_sync_off.status_code, 400)
                            self.assertEqual(
                                r_sync_off.json()["detail"],
                                "Cannot sync an offline/archived Codex. Use Offline Re-index instead.",
                            )

                        # Direct offline_service ValueError wording checks
                        import db.offline_service as offline_service
                        with self.assertRaises(ValueError) as ctx_off_mode:
                            offline_service.archive_backup_immediate(bid_full, dir_full.as_posix())
                        self.assertEqual(
                            str(ctx_off_mode.exception),
                            f"Codex '{bid_full}' is already in offline storage mode.",
                        )
                        with db_session(backup_id=bid_bl_bg, backup_path=dir_bl_bg.as_posix()) as session:
                            b_sync = session.query(BackupModel).filter_by(backup_id=bid_bl_bg).one()
                            b_sync.sync_status = "syncing"
                        try:
                            with self.assertRaises(ValueError) as ctx_off_sync:
                                offline_service.archive_backup_immediate(bid_bl_bg, dir_bl_bg.as_posix())
                            self.assertEqual(
                                str(ctx_off_sync.exception),
                                f"Cannot archive Codex '{bid_bl_bg}' while sync is in progress.",
                            )
                        finally:
                            with db_session(backup_id=bid_bl_bg, backup_path=dir_bl_bg.as_posix()) as session:
                                session.query(BackupModel).filter_by(backup_id=bid_bl_bg).one().sync_status = "idle"

                        # 7. Offline /reindex works (both rescan_json=False and rescan_json=True with Data/*.json)
                        with patch.object(server_mod, "run_script_in_background") as mock_bg:
                            r_reidx_false = client.post(
                                f"/api/codices/{bid_full}/reindex",
                                json={"rescan_json": False},
                                cookies={"__session": adm_tok},
                                headers=hdr_adm,
                            )
                            self.assertEqual(r_reidx_false.status_code, 200)
                            with db_session(backup_id=bid_full, backup_path=dir_full.as_posix()) as session:
                                session.query(BackupModel).filter_by(backup_id=bid_full).one().sync_status = "idle"

                            r_reidx_true = client.post(
                                f"/api/codices/{bid_full}/reindex",
                                json={"rescan_json": True},
                                cookies={"__session": adm_tok},
                                headers=hdr_adm,
                            )
                            self.assertEqual(r_reidx_true.status_code, 200)
                            self.assertEqual(mock_bg.call_args_list[-1].args[3], ["--rescan-json"])
                            with db_session(backup_id=bid_full, backup_path=dir_full.as_posix()) as session:
                                session.query(BackupModel).filter_by(backup_id=bid_full).one().sync_status = "idle"

                        # 8. Offline /full-content reads local Data/<path> and NEVER calls Discord when missing
                        with patch.object(
                            server_mod,
                            "_fetch_flagged_message_from_discord",
                            side_effect=AssertionError("Offline mode must never call Discord API"),
                        ):
                            r_fc_hit = client.get(
                                f"/api/codices/{bid_full}/flagged-messages/900000000000000901/full-content",
                                cookies={"__session": cur_tok},
                            )
                            self.assertEqual(r_fc_hit.status_code, 200)
                            self.assertEqual(r_fc_hit.json()["source"], "local_json")
                            self.assertEqual(r_fc_hit.json()["content"], "Full archived message text!")

                            r_fc_miss = client.get(
                                f"/api/codices/{bid_full}/flagged-messages/900000000000000902/full-content",
                                cookies={"__session": cur_tok},
                            )
                            self.assertEqual(r_fc_miss.status_code, 200)
                            self.assertFalse(r_fc_miss.json()["hydrated"])
                            self.assertEqual(r_fc_miss.json()["content"], "Missing local excerpt...")
                            self.assertTrue(r_fc_miss.json()["is_truncated"])

                        # 9. Backupless + download_jsons=False -> immediate skeleton-only archive
                        r_imm_bl = client.post(
                            f"/api/codices/{bid_bl}/archive",
                            json={"download_jsons": False},
                            cookies={"__session": adm_tok},
                            headers=hdr_adm,
                        )
                        self.assertEqual(r_imm_bl.status_code, 200)
                        self.assertEqual(r_imm_bl.json()["storage_mode"], "offline")

                        # 10. Backupless + download_jsons=True and Full + final_sync=True -> background --archive
                        for target_bid, target_dir, body in (
                            (bid_bl_bg, dir_bl_bg, {"download_jsons": True}),
                            (bid_full_bg, dir_full_bg, {"final_sync": True}),
                        ):
                            with patch.object(server_mod, "run_script_in_background") as mock_bg:
                                r_bg = client.post(
                                    f"/api/codices/{target_bid}/archive",
                                    json=body,
                                    cookies={"__session": adm_tok},
                                    headers=hdr_adm,
                                )
                                self.assertEqual(r_bg.status_code, 200)
                                self.assertEqual(r_bg.json()["status"], "started")
                                self.assertEqual(r_bg.json()["active_sync_mode"], "archive")
                                mock_bg.assert_called_once_with(
                                    "sync_server.py", target_bid, None, ["--archive"]
                                )
                            with db_session(backup_id=target_bid, backup_path=target_dir.as_posix()) as session:
                                b = session.query(BackupModel).filter_by(backup_id=target_bid).one()
                                self.assertEqual(b.sync_status, "syncing")
                                self.assertEqual(b.active_sync_mode, "archive")

                        # 11. /sync mode="resume" and mode="incremental" while paused dispatch active_sync_mode flags
                        with db_session(backup_id=bid_bl_bg, backup_path=dir_bl_bg.as_posix()) as session:
                            b = session.query(BackupModel).filter_by(backup_id=bid_bl_bg).one()
                            b.sync_status = "paused"
                            b.active_sync_mode = "archive"
                        with patch.object(server_mod, "run_script_in_background") as mock_bg:
                            r_res_arch = client.post(
                                f"/api/codices/{bid_bl_bg}/sync",
                                json={"mode": "resume"},
                                cookies={"__session": adm_tok},
                                headers=hdr_adm,
                            )
                            self.assertEqual(r_res_arch.status_code, 200)
                            self.assertEqual(mock_bg.call_args.args[3], ["--resume", "--archive"])

                        with db_session(backup_id=bid_bl_bg, backup_path=dir_bl_bg.as_posix()) as session:
                            b = session.query(BackupModel).filter_by(backup_id=bid_bl_bg).one()
                            b.sync_status = "paused"
                            b.active_sync_mode = "refresh_discord"
                        with patch.object(server_mod, "run_script_in_background") as mock_bg:
                            r_res_ref = client.post(
                                f"/api/codices/{bid_bl_bg}/sync",
                                json={"mode": "incremental"},
                                cookies={"__session": adm_tok},
                                headers=hdr_adm,
                            )
                            self.assertEqual(r_res_ref.status_code, 200)
                            self.assertEqual(mock_bg.call_args.args[3], ["--resume", "--rescan-discord"])

                        # 12. Inline /sync config changing storageMode rejected (400)
                        with db_session(backup_id=bid_bl_bg, backup_path=dir_bl_bg.as_posix()) as session:
                            b = session.query(BackupModel).filter_by(backup_id=bid_bl_bg).one()
                            b.sync_status = "idle"
                        r_sync_mode = client.post(
                            f"/api/codices/{bid_bl_bg}/sync",
                            json={"mode": "incremental", "config": {"admin": {"storageMode": "full"}}},
                            cookies={"__session": adm_tok},
                            headers=hdr_adm,
                        )
                        self.assertEqual(r_sync_mode.status_code, 400)
            finally:
                close_all_engines()
                t.invalidate_backups_index_cache()


class TestOperationalAndAdminRoutesHTTP(unittest.TestCase):
    """HTTP TestClient coverage for /cancel active process, /logs/raw, /logs/global, /config/global, and /categories."""

    GUILD_ID = TEST_SERVER_ID
    ADMIN_ROLE = "100000000000000001"
    BACKUP_ID = "777000701"
    UID_SERVER_ADMIN = "9001"

    def setUp(self):
        import tempfile
        from unittest.mock import patch
        import rbac as rbac_mod
        import server as server_mod
        from db.config_service import save_backup_config_dict

        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        (self.root / "res").mkdir(parents=True, exist_ok=True)
        (self.root / "out").mkdir(parents=True, exist_ok=True)
        (self.root / "res" / "config.json").write_text(
            json.dumps({"admin": {"verbosity": {"info": False, "debug": False}}}),
            encoding="utf-8",
        )

        self.b_dir = self.root / "Backups" / f"Backup_{self.BACKUP_ID}"
        self.b_dir.mkdir(parents=True, exist_ok=True)
        save_backup_config_dict(
            backup_id=self.BACKUP_ID,
            backup_path=self.b_dir.as_posix(),
            config_data={
                "admin": {
                    "serverId": self.GUILD_ID,
                    "serverName": "Ops Guild",
                    "backupName": "OpsBackup",
                    "storageMode": "backupless",
                },
                "rbac": {
                    "adminRoleIds": [self.ADMIN_ROLE],
                    "curatorRoleIds": [],
                    "participantRoleIds": [],
                    "restrictedUserIds": [],
                    "blockedUserIds": [],
                },
            },
            create_db_if_missing=True,
        )
        self.index_entries = [
            {
                "backup_id": self.BACKUP_ID,
                "backup_name": "OpsBackup",
                "server_id": self.GUILD_ID,
                "server_name": "Ops Guild",
                "path": f"Backups/Backup_{self.BACKUP_ID}",
            }
        ]
        (self.root / "Backups" / "backups_index.json").write_text(
            json.dumps(self.index_entries), encoding="utf-8"
        )
        t.invalidate_backups_index_cache()
        server_mod.clear_bot_guilds_cache()
        server_mod.clear_revoked_jtis()
        rbac_mod.clear_rbac_caches()

        self.env_patcher = patch.dict(
            os.environ,
            {
                "SOCRATES_DATA_DIR": self.root.as_posix(),
                "JWT_SECRET": STRONG_TEST_SECRET,
                "SOCRATES_ENV": "development",
                "SOCRATES_INSTANCE_ADMINS": INSTANCE_ADMIN_DISCORD_ID,
                "DISCORD_TOKEN": "bot-tok",
            },
            clear=False,
        )
        self.env_patcher.start()
        self.patches = [
            patch.object(server_mod, "get_data_root", return_value=self.root.as_posix()),
            patch.object(server_mod, "get_project_root", return_value=self.root.as_posix()),
            patch.object(t, "get_backups_index", side_effect=lambda: list(self.index_entries)),
            patch.object(server_mod, "_get_effective_bot_guilds", return_value={self.GUILD_ID}),
            patch.object(
                rbac_mod,
                "fetch_guild_member_roles",
                side_effect=lambda gid, uid, tok: {self.ADMIN_ROLE} if str(uid) == self.UID_SERVER_ADMIN else set(),
            ),
        ]
        for p_obj in self.patches:
            p_obj.start()

        self.client = make_test_client(server_mod.app)
        self.srv_admin_cookies = session_cookie(
            self.UID_SERVER_ADMIN,
            guilds=[{"id": self.GUILD_ID, "permissions": 0}],
            jti="jti-ops-srv",
        )
        self.inst_admin_cookies = session_cookie(
            INSTANCE_ADMIN_DISCORD_ID,
            guilds=[],
            jti="jti-ops-inst",
        )
        self.csrf_headers = {"X-CSRF-Token": DEFAULT_TEST_CSRF}

    def tearDown(self):
        import rbac as rbac_mod
        import server as server_mod

        with server_mod.active_processes_lock:
            server_mod.active_processes.pop(self.BACKUP_ID, None)
        t.close_log_handlers((self.b_dir / "log.txt").as_posix())
        t.close_log_handlers((self.root / "out" / "log.txt").as_posix())
        for p_obj in reversed(self.patches):
            p_obj.stop()
        self.env_patcher.stop()
        close_all_engines()
        t.invalidate_backups_index_cache()
        server_mod.clear_bot_guilds_cache()
        server_mod.clear_revoked_jtis()
        rbac_mod.clear_rbac_caches()
        self._tmpdir.cleanup()

    def test_cancel_active_process_dispatches_signal_and_audits(self):
        import signal
        import server as server_mod
        from db.audit_models import AuditLog
        from db.session import audit_db_session

        mock_proc = MagicMock()
        with server_mod.active_processes_lock:
            server_mod.active_processes[self.BACKUP_ID] = mock_proc

        resp = self.client.post(
            f"/api/codices/{self.BACKUP_ID}/cancel",
            cookies=self.srv_admin_cookies,
            headers=self.csrf_headers,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), {"status": "canceled"})

        expected_sig = signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT
        mock_proc.send_signal.assert_called_once_with(expected_sig)

        with audit_db_session(backup_dir=self.b_dir.as_posix()) as a_sess:
            cancel_logs = (
                a_sess.query(AuditLog)
                .filter(AuditLog.action == "pipeline.cancel")
                .all()
            )
            self.assertEqual(len(cancel_logs), 1)
            meta = json.loads(cancel_logs[0].metadata_json or "{}")
            self.assertTrue(meta.get("active_process_canceled"))

    def test_get_backup_logs_raw_200_and_404_when_absent(self):
        log_path = self.b_dir / "log.txt"
        t.close_log_handlers(log_path.as_posix())
        if log_path.exists():
            os.remove(log_path)

        r_missing = self.client.get(
            f"/api/codices/{self.BACKUP_ID}/logs/raw",
            cookies=self.srv_admin_cookies,
        )
        self.assertEqual(r_missing.status_code, 404)

        log_path.write_text("2026-12-01 INFO raw log line\n", encoding="utf-8")
        r_ok = self.client.get(
            f"/api/codices/{self.BACKUP_ID}/logs/raw",
            cookies=self.srv_admin_cookies,
        )
        self.assertEqual(r_ok.status_code, 200)
        self.assertIn("text/plain", r_ok.headers.get("content-type", ""))
        self.assertIn("raw log line", r_ok.text)

    def test_global_logs_get_and_delete_with_audit(self):
        from db.audit_models import AuditLog
        from db.session import get_global_audit_db_session

        global_log = self.root / "out" / "log.txt"
        global_log.write_text(
            "2026-12-01 INFO global line 1\n2026-12-01 INFO global line 2\n",
            encoding="utf-8",
        )

        r_get = self.client.get(
            "/api/logs/global",
            params={"lines": 10},
            cookies=self.inst_admin_cookies,
        )
        self.assertEqual(r_get.status_code, 200)
        self.assertEqual(
            r_get.json(),
            {"logs": ["2026-12-01 INFO global line 1", "2026-12-01 INFO global line 2"]},
        )

        r_del = self.client.delete(
            "/api/logs/global",
            cookies=self.inst_admin_cookies,
            headers=self.csrf_headers,
        )
        self.assertEqual(r_del.status_code, 200)
        self.assertEqual(r_del.json(), {"status": "cleared"})
        self.assertEqual(global_log.read_text(encoding="utf-8"), "")

        ga_sess = get_global_audit_db_session()
        try:
            del_logs = (
                ga_sess.query(AuditLog)
                .filter(AuditLog.action == "log.global_delete")
                .all()
            )
            self.assertEqual(len(del_logs), 1)
            self.assertEqual(del_logs[0].target_id, "global")
        finally:
            ga_sess.close()

    def test_put_global_config_atomic_save_and_audit(self):
        from unittest.mock import patch
        from db.audit_models import AuditLog
        from db.session import get_global_audit_db_session

        payload = {
            "timezone": "Europe/Madrid",
            "SceneBreakThreshold": 3600,
            "admin": {"verbosity": {"info": True, "debug": False}},
        }
        with patch.object(t, "save_json_atomic", wraps=t.save_json_atomic) as spy_save:
            r_put = self.client.put(
                "/api/config/global",
                json=payload,
                cookies=self.inst_admin_cookies,
                headers=self.csrf_headers,
            )
        self.assertEqual(r_put.status_code, 200)
        self.assertEqual(r_put.json(), {"status": "success"})
        spy_save.assert_called_once()
        saved_path = spy_save.call_args.args[1]
        self.assertEqual(Path(saved_path).resolve(), (self.root / "res" / "config.json").resolve())

        on_disk = json.loads((self.root / "res" / "config.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["timezone"], "Europe/Madrid")
        self.assertEqual(on_disk["SceneBreakThreshold"], 3600)
        self.assertTrue(on_disk["admin"]["verbosity"]["info"])

        ga_sess = get_global_audit_db_session()
        try:
            cfg_logs = (
                ga_sess.query(AuditLog)
                .filter(AuditLog.action == "config.global_update")
                .all()
            )
            self.assertEqual(len(cfg_logs), 1)
            after_obj = json.loads(cfg_logs[0].after_json or "{}")
            self.assertEqual(after_obj.get("timezone"), "Europe/Madrid")
        finally:
            ga_sess.close()

    def test_get_server_categories_returns_200_with_mocked_extractor(self):
        from unittest.mock import patch
        import discord_extractor

        mock_cats = {"111222333444555666": "RP Category", "222333444555666777": "Chatrooms"}
        with patch.object(discord_extractor, "get_categories", return_value=mock_cats) as mock_get:
            r_srv = self.client.get(
                f"/api/servers/{self.GUILD_ID}/categories",
                cookies=self.srv_admin_cookies,
            )
            self.assertEqual(r_srv.status_code, 200)
            self.assertEqual(r_srv.json(), mock_cats)

            r_inst = self.client.get(
                f"/api/servers/{self.GUILD_ID}/categories",
                cookies=self.inst_admin_cookies,
            )
            self.assertEqual(r_inst.status_code, 200)
            self.assertEqual(r_inst.json(), mock_cats)
            self.assertEqual(mock_get.call_count, 2)

            r_bad_id = self.client.get(
                "/api/servers/not-a-snowflake/categories",
                cookies=self.inst_admin_cookies,
            )
            self.assertEqual(r_bad_id.status_code, 400)


if __name__ == "__main__":
    unittest.main()
