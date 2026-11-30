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

from tests.test_env import skip_in_production_or_missing_fixture
DATA_ROOT = Path(os.environ.get("SOCRATES_DATA_DIR") or PROJECT_ROOT.as_posix())
from tests.reset_test_backup import reset_test_backup
# pyrefly: ignore [missing-import]
import utils.tricks as t
# pyrefly: ignore [missing-import]
from db.session import db_session, init_db, close_all_engines, stamp_schema_version
# pyrefly: ignore [missing-import]
from db.migrate import migrate_for_tests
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
    get_writers,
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
    run_backup,
    cancel_backup_action,
    run_script_in_background,
    get_backup_logs,
    clear_backup_logs,
    reset_testing_backup,
    migrate_testing_backup,
    run_python_tests,
)


@skip_in_production_or_missing_fixture()
class TestBackupInfoEndpoint(unittest.TestCase):
    """Tests the backup metadata endpoint backed by SQLite / snapshot."""
    
    @classmethod
    def setUpClass(cls):
        if not (DATA_ROOT / "Backups" / "Elysium-sql-tests" / "backup.sqlite").exists():
            migrate_for_tests("1791895360")
            SceneManager.clear_cache()
            close_all_engines()

    @classmethod
    def tearDownClass(cls):
        SceneManager.clear_cache()
        close_all_engines()

    def test_get_backup_info_elysium(self):
        info = get_backup_info("1791895360")
        self.assertIsInstance(info, dict)
        self.assertEqual(info["number_of_scenes"], 13)
        self.assertEqual(info["number_of_characters"], 20)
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
        backup_path = t.get_backup_path("1791895360")

        # 1. Incremental sync sets sync_status == 'syncing' and schedules backup_server.py
        res = sync_backup("1791895360", SyncBackupRequest(mode="incremental"), bg)
        self.assertEqual(res, {"status": "started", "mode": "incremental"})
        bg.add_task.assert_called_once()
        task_args = bg.add_task.call_args.args
        self.assertEqual(task_args[1], "backup_server.py")
        self.assertEqual(task_args[2], "1791895360")
        self.assertEqual(task_args[4], [])

        # 2. Duplicate sync or reindex while syncing raises 409
        with self.assertRaises(HTTPException) as ctx_sync:
            sync_backup("1791895360", SyncBackupRequest(mode="resume"), bg)
        self.assertEqual(ctx_sync.exception.status_code, 409)

        with self.assertRaises(HTTPException) as ctx_reindex:
            reindex_backup("1791895360", ReindexBackupRequest(rescan_json=False), bg)
        self.assertEqual(ctx_reindex.exception.status_code, 409)

        # Restore idle
        with db_session(backup_id="1791895360", backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter(
                BackupModel.backup_id == "1791895360"
            ).first()
            self.assertIsNotNone(backup)
            self.assertEqual(backup.sync_status, "syncing")
            backup.sync_status = "idle"
            backup.sync_started_at = None
            session.commit()

        # 3. Resume & rescan_discord pass strictly allowlisted CLI flags
        bg_resume = MagicMock()
        res_resume = sync_backup("1791895360", SyncBackupRequest(mode="resume"), bg_resume)
        self.assertEqual(res_resume["mode"], "resume")
        self.assertEqual(bg_resume.add_task.call_args.args[4], ["--resume"])
        with db_session(backup_id="1791895360", backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter_by(backup_id="1791895360").one()
            backup.sync_status = "idle"
            session.commit()

        bg_rescan = MagicMock()
        res_rescan = sync_backup("1791895360", SyncBackupRequest(mode="rescan_discord"), bg_rescan)
        self.assertEqual(res_rescan["mode"], "rescan_discord")
        self.assertEqual(bg_rescan.add_task.call_args.args[4], ["--rescan-discord"])
        with db_session(backup_id="1791895360", backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter_by(backup_id="1791895360").one()
            backup.sync_status = "idle"
            session.commit()

        # 4. rescan_local_json fails with 400 if storage_mode != 'full'
        with db_session(backup_id="1791895360", backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter_by(backup_id="1791895360").one()
            orig_mode = backup.storage_mode
            backup.storage_mode = "backupless"
            session.commit()

        try:
            with self.assertRaises(HTTPException) as ctx_400:
                sync_backup("1791895360", SyncBackupRequest(mode="rescan_local_json"), MagicMock())
            self.assertEqual(ctx_400.exception.status_code, 400)

            # In full mode (Elysium-sql-tests has Data/*.json), rescan_local_json succeeds
            with db_session(backup_id="1791895360", backup_path=backup_path) as session:
                backup = session.query(BackupModel).filter_by(backup_id="1791895360").one()
                backup.storage_mode = "full"
                session.commit()

            bg_local = MagicMock()
            res_local = sync_backup("1791895360", SyncBackupRequest(mode="rescan_local_json"), bg_local)
            self.assertEqual(res_local, {"status": "started", "mode": "rescan_local_json"})
            self.assertEqual(bg_local.add_task.call_args.args[1], "index_scenes.py")
            self.assertEqual(bg_local.add_task.call_args.args[4], ["--rescan-json"])
        finally:
            with db_session(backup_id="1791895360", backup_path=backup_path) as session:
                backup = session.query(BackupModel).filter_by(backup_id="1791895360").one()
                backup.storage_mode = orig_mode
                backup.sync_status = "idle"
                backup.sync_started_at = None
                session.commit()

        # 5. Offline reindex schedules index_scenes.py with no --rescan-json flag
        bg_reidx = MagicMock()
        res_reidx = reindex_backup("1791895360", ReindexBackupRequest(rescan_json=False), bg_reidx)
        self.assertEqual(res_reidx, {"status": "started", "rescan_json": False})
        self.assertEqual(bg_reidx.add_task.call_args.args[1], "index_scenes.py")
        self.assertEqual(bg_reidx.add_task.call_args.args[4], [])
        with db_session(backup_id="1791895360", backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter_by(backup_id="1791895360").one()
            backup.sync_status = "idle"
            backup.sync_started_at = None
            session.commit()

        # 6. Legacy /rerun/{action} route is removed
        import server as server_mod
        route_paths = {getattr(r, "path", "") for r in server_mod.app.routes}
        self.assertNotIn("/api/backups/{backup_id}/rerun/{action}", route_paths)
        self.assertIn("/api/backups/{backup_id}/sync", route_paths)
        self.assertIn("/api/backups/{backup_id}/reindex", route_paths)
        self.assertIn("/api/backups/{backup_id}/flagged-messages/{message_id}/full-content", route_paths)

    def test_run_script_in_background_failure_marks_step_failed(self):
        from unittest.mock import patch, MagicMock
        backup_path = t.get_backup_path("1791895360")

        # Disallowed scripts and disallowed flags must never spawn subprocesses
        with patch("subprocess.Popen") as mock_bad:
            run_script_in_background("assign_ids.py", "1791895360")
            run_script_in_background("index_scenes.py", "1791895360", extra_flags=["--evil"])
            mock_bad.assert_not_called()

        # Mock Popen to simulate a failed subprocess with exit code 1 and error output on stderr
        mock_proc = MagicMock()
        mock_proc.returncode = 1
        mock_proc.stderr = ["Traceback (most recent call last):\n", "ModuleNotFoundError: No module named 'src'\n"]
        mock_proc.wait.return_value = 1

        with patch("subprocess.Popen", return_value=mock_proc):
            run_script_in_background("index_scenes.py", "1791895360", step_name="index_scenes")

        # Verify BackupModel was marked as failed in SQLite
        with db_session(backup_id="1791895360", backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter(
                BackupModel.backup_id == "1791895360"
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
        backup_path = t.get_backup_path("1791895360")
        with db_session(backup_id="1791895360", backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter(
                BackupModel.backup_id == "1791895360"
            ).first()
            self.assertIsNotNone(backup)
            backup.sync_status = "syncing"
            session.commit()

        # Cancel should mark the stuck sync as failed even when no process is active
        res = cancel_backup_action("1791895360")
        self.assertEqual(res["status"], "canceled")

        with db_session(backup_id="1791895360", backup_path=backup_path) as session:
            backup = session.query(BackupModel).filter(
                BackupModel.backup_id == "1791895360"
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
        in SQLite before spawning index_scenes.py / backup_server.py subprocesses.
        Subprocesses must NOT raise DataNotReadyError or false-positive AlreadyRunningError.
        """
        import httpx
        from unittest.mock import patch, MagicMock
        from db.models import SceneModel, SceneKind, EventModel
        from db.serializers import clear_runtime_step_overrides
        from index_scenes import index_scenes
        from backup_server import backup_server, _acquire_sync_lock, _release_sync_lock
        from models.backup_context import BackupContext
        from tests.test_env import use_socket_free_asyncio

        backup_path = t.get_backup_path("1791895360")
        try:
            # 1. Pre-lock via reindex_backup -> sets sync_status='syncing' + runtime Step.INDEX_SCENES='running'
            bg = MagicMock()
            reindex_backup("1791895360", ReindexBackupRequest(rescan_json=False), bg)

            # Simulate subprocess environment where in-memory _RUNTIME_STEP_OVERRIDES is empty
            clear_runtime_step_overrides("1791895360")

            with BackupContext.activate(backup_id="1791895360"):
                # Both skeleton offline re-index and full --rescan-json must succeed cleanly
                index_scenes(backup_id="1791895360", backup_path=backup_path, rescan_json=False)
                index_scenes(backup_id="1791895360", backup_path=backup_path, rescan_json=True)

            info = get_backup_info("1791895360")
            self.assertEqual(info["sync_status"], "idle")
            self.assertEqual(info["status"], "success")
            self.assertEqual(info["number_of_scenes"], 13)
            self.assertEqual(info["number_of_sessions"], 121)
            self.assertGreater(info["number_of_events"], 0)

            with db_session(backup_id="1791895360", backup_path=backup_path) as session:
                rp_cnt = session.query(SceneModel).filter_by(backup_id="1791895360", kind=SceneKind.SCENE.value).count()
                sess_cnt = session.query(SceneModel).filter_by(backup_id="1791895360", kind=SceneKind.SESSION.value).count()
                ev_cnt = session.query(EventModel).filter_by(backup_id="1791895360").count()
                self.assertEqual(rp_cnt, 13)
                self.assertEqual(sess_cnt, 121)
                self.assertEqual(ev_cnt, 4)

            # 2. Genuine concurrent lock must block, whereas pre-set DB sync_status='syncing' must NOT self-block
            _acquire_sync_lock(backup_path)
            try:
                with self.assertRaises(exc.AlreadyRunningError):
                    with BackupContext.activate(backup_id="1791895360"):
                        index_scenes(backup_id="1791895360", backup_path=backup_path, rescan_json=False)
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
                    return httpx.Response(200, json={"id": "857848490683269161", "name": "Diabolik: Elysium", "roles": []})
                return httpx.Response(404, json={"message": "Not Found"})

            sync_backup("1791895360", SyncBackupRequest(mode="incremental"), MagicMock())
            clear_runtime_step_overrides("1791895360")
            with use_socket_free_asyncio():
                with BackupContext.activate(backup_id="1791895360"):
                    sync_res = backup_server(
                        backup_id="1791895360",
                        backup_path=backup_path,
                        token="test-bot-token",
                        transport=httpx.MockTransport(_ok_empty_handler),
                    )
            self.assertEqual(sync_res["status"], "idle")
            with db_session(backup_id="1791895360", backup_path=backup_path) as session:
                b_row = session.query(BackupModel).filter_by(backup_id="1791895360").one()
                self.assertEqual(b_row.sync_status, "idle")
        finally:
            clear_runtime_step_overrides("1791895360")
            SceneManager.clear_cache()
            close_all_engines()
            migrate_for_tests("1791895360")
            SceneManager.clear_cache()
            close_all_engines()


@skip_in_production_or_missing_fixture()
class TestCharactersEndpoints(unittest.TestCase):
    """Tests the character retrieval, legacy formatting, and normalization endpoints."""

    @classmethod
    def setUpClass(cls):
        if not (DATA_ROOT / "Backups" / "Elysium-sql-tests" / "backup.sqlite").exists():
            migrate_for_tests("1791895360")
            SceneManager.clear_cache()
            close_all_engines()

    @classmethod
    def tearDownClass(cls):
        SceneManager.clear_cache()
        close_all_engines()

    def test_get_characters_legacy_format(self):
        chars = get_characters("1791895360", format="legacy")
        self.assertIsInstance(chars, list)
        self.assertEqual(len(chars), 20)

        sample = chars[0]
        for key in ("id", "names", "writer", "tags", "other_versions", "scene_count", "last_active_at", "last_channel_name"):
            self.assertIn(key, sample)

        # Check other_versions has activity stats
        for c in chars:
            for child in c.get("other_versions", []):
                for key in ("id", "names", "scene_count", "last_active_at", "last_channel_name"):
                    self.assertIn(key, child)

    def test_get_characters_normalized_format(self):
        norm = get_characters("1791895360", format="normalized")
        self.assertIsInstance(norm, dict)
        self.assertIn("writers", norm)
        self.assertIn("groups", norm)
        self.assertIn("characters", norm)
        self.assertEqual(len(norm["characters"]), 20)
        sample = norm["characters"][0]
        for key in ("char_id", "names", "scene_count", "last_active_at", "last_channel_name"):
            self.assertIn(key, sample)

    def test_dev_login_deduplicates_authorized_guilds(self):
        from server import dev_login
        from unittest.mock import MagicMock, patch
        from fastapi import Response, Request

        mock_resp = Response()
        mock_req = MagicMock(spec=Request)
        mock_req.headers = {}
        mock_req.client = MagicMock(host="127.0.0.1")
        with patch.dict(
            os.environ,
            {
                "SOCRATES_ENV": "development",
                "SOCRATES_ENABLE_DEV_LOGIN": "true",
                "SOCRATES_DEV_ROLE": "instance_admin",
                "K_SERVICE": "",
            },
            clear=False,
        ):
            res = dev_login(mock_resp, mock_req)
        self.assertEqual(res["status"], "success")
        guilds = res["user"]["authorized_guilds"]
        guild_ids = [g["id"] for g in guilds]
        self.assertEqual(len(guild_ids), len(set(guild_ids)), "Guild IDs must be deduplicated in dev_login")

    def test_get_writers(self):
        writers = get_writers("1791895360")
        self.assertIsInstance(writers, list)
        self.assertGreater(len(writers), 2)

    def test_get_groups(self):
        groups = get_groups("1791895360")
        self.assertIsInstance(groups, list)
        self.assertGreater(len(groups), 0)


@skip_in_production_or_missing_fixture()
class TestScenesEndpoint(unittest.TestCase):
    """Tests scene querying, filtering, and pagination from SQLite."""

    @classmethod
    def setUpClass(cls):
        if not (DATA_ROOT / "Backups" / "Elysium-sql-tests" / "backup.sqlite").exists():
            migrate_for_tests("1791895360")
            SceneManager.clear_cache()
            close_all_engines()

    @classmethod
    def tearDownClass(cls):
        SceneManager.clear_cache()
        close_all_engines()

    def test_get_scenes_pagination(self):
        scenes_res = get_scenes("1791895360", page=1, per_page=5)
        self.assertIsInstance(scenes_res, dict)
        self.assertEqual(scenes_res["total_items"], 13)
        self.assertEqual(scenes_res["current_page"], 1)
        self.assertEqual(len(scenes_res["scenes"]), 5)

        first_scene = scenes_res["scenes"][0]
        for key in ("category", "channel", "type", "status", "start", "end", "characters", "issues"):
            self.assertIn(key, first_scene)

    def test_get_scenes_search_matches_category_and_channel(self):
        all_res = get_scenes("1791895360", per_page=50)
        self.assertGreater(len(all_res["scenes"]), 0)
        sample_scene = all_res["scenes"][0]
        category_name = sample_scene["category"]
        self.assertTrue(category_name)

        cat_res = get_scenes("1791895360", search=category_name, per_page=50)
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
        writers = get_writers("1791895360")
        self.assertGreater(len(writers), 2)
        target_writer = writers[0]

        filtered = get_scenes("1791895360", writers=[target_writer])
        self.assertIsInstance(filtered, dict)
        self.assertGreater(filtered["total_items"], 0)
        self.assertLessEqual(filtered["total_items"], 13)

    def test_get_scenes_character_group_filter(self):
        all_scenes = get_scenes("1791895360", per_page=50)["scenes"]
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
            "1791895360",
            CreateGroupRequest(names=["TestSuite Scene Filter Group"], member_ids=list(member_ids)),
        )
        gid = new_group["id"]
        try:
            filtered = get_scenes(
                "1791895360",
                character_groups=[gid],
                character_logic="AND",
            )
            self.assertIsInstance(filtered, dict)
            self.assertEqual(filtered["total_items"], len(expected_pks))
            returned_pks = {s["scene_pk"] for s in filtered["scenes"]}
            self.assertEqual(returned_pks, expected_pks)
        finally:
            backup_path = t.get_backup_path("1791895360")
            with db_session(backup_id="1791895360", backup_path=backup_path) as session:
                session.query(CharacterModel).filter(CharacterModel.group_pk == gid).update({"group_pk": None})
                session.query(GroupNameModel).filter(GroupNameModel.group_pk == gid).delete()
                session.query(CharacterGroupModel).filter(CharacterGroupModel.pk == gid).delete()
                session.flush()
                export_character_list_snapshot(session, "1791895360", write_to_disk=True)


@skip_in_production_or_missing_fixture()
class TestSessionsEndpoint(unittest.TestCase):
    """Tests chat session and event querying, filtering, and pagination from SQLite."""

    @classmethod
    def setUpClass(cls):
        reset_test_backup()
        migrate_for_tests("1791895360")
        SceneManager.clear_cache()
        close_all_engines()

        # Ensure chat sessions and events are indexed in Elysium-sql-tests
        from assign_ids import assign_ids
        from index_scenes import index_scenes
        from models.backup_context import BackupContext
        ctx = BackupContext.create(backup_id="1791895360")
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
        sessions_res = get_sessions("1791895360", page=1, per_page=10)
        self.assertIsInstance(sessions_res, dict)
        self.assertEqual(sessions_res["total_items"], 121)
        self.assertEqual(sessions_res["current_page"], 1)
        self.assertEqual(sessions_res["per_page"], 10)
        self.assertEqual(sessions_res["total_pages"], 13)
        self.assertEqual(len(sessions_res["sessions"]), 10)

        first_session = sessions_res["sessions"][0]
        for key in ("category", "channel", "status", "start", "end", "characters", "participants"):
            self.assertIn(key, first_session)
        self.assertEqual(first_session["channel"], "chatroom")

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
        res = get_sessions("1791895360", channels=["chatroom"])
        self.assertEqual(res["total_items"], 121)

        res_empty = get_sessions("1791895360", channels=["nonexistent"])
        self.assertEqual(res_empty["total_items"], 0)
        self.assertEqual(len(res_empty["sessions"]), 0)

    def test_get_sessions_character_filter(self):
        res = get_sessions("1791895360", per_page=5)
        self.assertGreater(len(res["sessions"]), 0)
        char_id = res["sessions"][0]["characters"][0]

        filtered = get_sessions("1791895360", characters=[char_id])
        self.assertGreater(filtered["total_items"], 0)
        self.assertLessEqual(filtered["total_items"], 121)
        for s in filtered["sessions"]:
            self.assertIn(char_id, s["characters"])

    def test_backup_info_number_of_sessions(self):
        info = get_backup_info("1791895360")
        self.assertEqual(info.get("number_of_sessions"), 121)
        self.assertEqual(info.get("number_of_events"), 4)

    def test_get_events_pagination_and_structure(self):
        events_res = get_events("1791895360", page=1, per_page=10)
        self.assertIsInstance(events_res, dict)
        self.assertEqual(events_res["total_items"], 4)
        self.assertEqual(events_res["current_page"], 1)
        self.assertEqual(len(events_res["events"]), 4)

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
        for ch in first_event["channels"]:
            self.assertIn("scene_pk", ch)
            self.assertIn("pk", ch)

        # Check multi-channel event has channels and movements
        multi_ch_events = [ev for ev in events_res["events"] if len(ev["channels"]) >= 2]
        self.assertGreaterEqual(len(multi_ch_events), 1)

        # Check event with threads has indented thread entries under parent channel
        threaded_events = [
            ev for ev in events_res["events"]
            if any(len(ch.get("threads", [])) > 0 for ch in ev["channels"])
        ]
        self.assertGreaterEqual(len(threaded_events), 1)
        th_ev = threaded_events[0]
        all_threads = [th for ch in th_ev["channels"] for th in ch.get("threads", [])]
        self.assertEqual(len(all_threads), 2)
        for th in all_threads:
            self.assertEqual(th["type"], "thread")
            self.assertGreater(len(th["participants"]), 0)

    def test_get_events_filters_and_sorting(self):
        # Filter by channel
        ch_res = get_events("1791895360", channels=["event-1"])
        self.assertEqual(ch_res["total_items"], 2)

        ch_res_3 = get_events("1791895360", channels=["event-3"])
        self.assertEqual(ch_res_3["total_items"], 2)

        # Filter by character
        all_res = get_events("1791895360")
        sample_cid = all_res["events"][0]["characters"][0]
        char_res = get_events("1791895360", characters=[sample_cid])
        self.assertGreater(char_res["total_items"], 0)
        for ev in char_res["events"]:
            self.assertIn(sample_cid, ev["characters"])

        # Sort order
        asc_res = get_events("1791895360", sort="asc")
        desc_res = get_events("1791895360", sort="desc")
        self.assertEqual(
            [e["id"] for e in asc_res["events"]],
            list(reversed([e["id"] for e in desc_res["events"]])),
        )

        # Search by category name ("Events")
        cat_search = get_events("1791895360", search="Events")
        self.assertEqual(cat_search["total_items"], all_res["total_items"])


@skip_in_production_or_missing_fixture()
class TestCharacterAndGroupMutations(unittest.TestCase):
    """Tests mutating character and group state on backup_id='1791895360' (Elysium-sql-tests)."""

    @classmethod
    def setUpClass(cls):
        if not (DATA_ROOT / "Backups" / "Elysium-sql-tests" / "backup.sqlite").exists():
            migrate_for_tests("1791895360")
            SceneManager.clear_cache()
            close_all_engines()

    @classmethod
    def tearDownClass(cls):
        SceneManager.clear_cache()
        close_all_engines()

    def test_character_attribute_update_roundtrip(self):
        chars = get_characters("1791895360")
        self.assertGreater(len(chars), 0)
        target_char = chars[0]
        cid = target_char["id"]
        orig_tags = list(target_char["tags"])

        # Mutate tags by toggling origin
        if "canon" in orig_tags:
            test_tags = ["oc" if x == "canon" else x for x in orig_tags]
        else:
            test_tags = ["canon" if x == "oc" else x for x in orig_tags]

        upd_res = update_character("1791895360", cid, UpdateCharacterRequest(tags=test_tags))
        self.assertEqual(upd_res["status"], "success")

        # Verify mutation reflected
        updated_chars = {c["id"]: c for c in get_characters("1791895360")}
        self.assertEqual(updated_chars[cid]["tags"], test_tags)

        # Revert tags
        rev_res = update_character("1791895360", cid, UpdateCharacterRequest(tags=orig_tags))
        self.assertEqual(rev_res["status"], "success")

        # Verify revert
        reverted_chars = {c["id"]: c for c in get_characters("1791895360")}
        self.assertEqual(reverted_chars[cid]["tags"], orig_tags)

    def test_character_writer_id_update_and_unassign(self):
        from server import get_writers_detailed
        chars = get_characters("1791895360")
        writers_detailed = get_writers_detailed("1791895360")
        self.assertGreater(len(chars), 0)
        self.assertGreater(len(writers_detailed), 1)

        target_char = chars[0]
        cid = target_char["id"]
        orig_writer_id = target_char.get("writer_id")
        alt_writer = next((w for w in writers_detailed if w["id"] != orig_writer_id), writers_detailed[0])

        try:
            # Assign by writer_id
            assign_res = update_character("1791895360", cid, UpdateCharacterRequest(writer_id=alt_writer["id"]))
            self.assertEqual(assign_res["status"], "success")
            self.assertEqual(assign_res["character"]["writer_id"], alt_writer["id"])

            # Unassign via explicit writer_id=None
            unassign_res = update_character("1791895360", cid, UpdateCharacterRequest(writer_id=None))
            self.assertEqual(unassign_res["status"], "success")
            self.assertIsNone(unassign_res["character"]["writer_id"])
            self.assertEqual(unassign_res["character"]["writer"], [])
        finally:
            update_character("1791895360", cid, UpdateCharacterRequest(writer_id=orig_writer_id))

    def test_nest_and_unnest_character_roundtrip(self):
        chars = get_characters("1791895360")
        self.assertGreater(len(chars), 1)
        c_parent = chars[0]["id"]
        c_child = chars[-1]["id"]

        # Nest child under parent
        nest_res = nest_character(
            "1791895360",
            NestCharacterRequest(child_id=c_child, parent_id=c_parent, version_type="npc"),
        )
        self.assertEqual(nest_res["status"], "success")

        # Unnest back to root
        unnest_res = unnest_character("1791895360", c_child)
        self.assertEqual(unnest_res["status"], "success")

    def test_group_crud_roundtrip(self):
        chars = get_characters("1791895360")
        self.assertGreater(len(chars), 2)
        c1 = chars[1]["id"]
        c2 = chars[2]["id"]

        # Create group
        new_group = create_group(
            "1791895360",
            CreateGroupRequest(names=["TestSuite Alpha Group"], member_ids=[c1]),
        )
        self.assertIn("id", new_group)
        gid = new_group["id"]

        try:
            # Update group
            upd_res = update_group(
                "1791895360",
                gid,
                UpdateGroupRequest(names=["TestSuite Beta Group"], member_ids=[c1, c2]),
            )
            self.assertEqual(upd_res["status"], "success")

            # Verify in get_groups
            groups = get_groups("1791895360")
            matching = [g for g in groups if g["id"] == gid]
            self.assertEqual(len(matching), 1)
            self.assertIn("TestSuite Beta Group", matching[0]["names"])
        finally:
            # Clean up the test group from database and sync snapshot
            backup_path = t.get_backup_path("1791895360")
            with db_session(backup_id="1791895360", backup_path=backup_path) as session:
                session.query(CharacterModel).filter(CharacterModel.group_pk == gid).update({"group_pk": None})
                session.query(GroupNameModel).filter(GroupNameModel.group_pk == gid).delete()
                session.query(CharacterGroupModel).filter(CharacterGroupModel.pk == gid).delete()
                session.flush()
                export_character_list_snapshot(session, "1791895360", write_to_disk=True)

    def test_top_level_npc_tags_and_roundtrip(self):
        chars = get_characters("1791895360")
        # Character 18 ('Janitor') is a known top-level NPC in Elysium-sql-tests
        c18 = next((c for c in chars if c["id"] == 18), None)
        self.assertIsNotNone(c18)
        self.assertIn("npc", c18["tags"])

        # Check SQLite DB state directly
        backup_path = t.get_backup_path("1791895360")
        with db_session(backup_id="1791895360", backup_path=backup_path) as session:
            db_char = session.query(CharacterModel).filter(
                CharacterModel.backup_id == "1791895360",
                CharacterModel.char_id == 18
            ).first()
            self.assertIsNotNone(db_char)
            self.assertIsNone(db_char.parent_pk)
            self.assertEqual(db_char.version_type, "npc")

        # Test updating a character on backup_id='1791895360' with NPC tag
        chars2 = get_characters("1791895360")
        target = chars2[0]
        cid = target["id"]
        orig_tags = list(target["tags"])
        new_tags = list(orig_tags)
        if "npc" not in new_tags:
            new_tags.append("npc")

        try:
            upd_res = update_character("1791895360", cid, UpdateCharacterRequest(tags=new_tags))
            self.assertEqual(upd_res["status"], "success")

            backup_path_2 = t.get_backup_path("1791895360")
            with db_session(backup_id="1791895360", backup_path=backup_path_2) as session:
                mutated = session.query(CharacterModel).filter(
                    CharacterModel.backup_id == "1791895360",
                    CharacterModel.char_id == cid
                ).first()
                self.assertEqual(mutated.version_type, "npc")
        finally:
            update_character("1791895360", cid, UpdateCharacterRequest(tags=orig_tags))


@skip_in_production_or_missing_fixture()
class TestBackupConfigEndpoints(unittest.TestCase):
    """Tests the backup config saving, loading, and run triggering endpoints."""

    @classmethod
    def setUpClass(cls):
        if not (DATA_ROOT / "Backups" / "Elysium-sql-tests" / "backup.sqlite").exists():
            migrate_for_tests("1791895360")
            SceneManager.clear_cache()
            close_all_engines()

    @classmethod
    def tearDownClass(cls):
        SceneManager.clear_cache()
        close_all_engines()
        reset_test_backup()

    def test_update_backup_config_and_run(self):
        import copy
        import tempfile
        from unittest.mock import MagicMock, patch
        from db.models import BackupCategoryConfigModel, CategoryConfigKind

        orig_config = get_backup_config("1791895360")
        self.assertNotIn("rbac", orig_config)
        modified_config = copy.deepcopy(orig_config)
        modified_config["admin"]["keepMode"] = True
        modified_config["admin"]["categoriesToKeep"] = ["1019770957172326470"]
        modified_config["admin"]["chatroomCategories"] = ["1106268351220678767"]
        modified_config["admin"]["eventCategories"] = ["1106268351220678999"]
        modified_config["admin"]["verbosity"]["debugFiles"] = False

        backup_path = t.get_backup_path("1791895360")
        try:
            # 1. Test updating backup config succeeds and persists to SQLite
            res = update_backup_config("1791895360", modified_config)
            self.assertEqual(res["status"], "success")

            # 2. Test reading back modified config from SQLite
            saved = get_backup_config("1791895360")
            self.assertNotIn("rbac", saved)
            self.assertTrue(saved["admin"]["keepMode"])
            self.assertEqual(saved["admin"]["categoriesToKeep"], ["1019770957172326470"])
            self.assertEqual(saved["admin"]["chatroomCategories"], ["1106268351220678767"])
            self.assertEqual(saved["admin"]["eventCategories"], ["1106268351220678999"])
            self.assertFalse(saved["admin"]["verbosity"]["debugFiles"])

            with db_session(backup_id="1791895360", backup_path=backup_path) as session:
                b_row = session.query(BackupModel).filter_by(backup_id="1791895360").one()
                self.assertTrue(b_row.keep_mode)
                self.assertFalse(b_row.debug_files)
                cat_rows = (
                    session.query(BackupCategoryConfigModel)
                    .filter_by(backup_id="1791895360")
                    .all()
                )
                by_kind = {(r.kind, r.category_ref) for r in cat_rows}
                self.assertIn((CategoryConfigKind.KEEP.value, "1019770957172326470"), by_kind)
                self.assertIn((CategoryConfigKind.CHATROOM.value, "1106268351220678767"), by_kind)
                self.assertIn((CategoryConfigKind.EVENT.value, "1106268351220678999"), by_kind)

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
                            server_id="857848490683269161",
                            server_name="NoJson Guild",
                            path="Backups/NoJsonConfig",
                        )
                    )
                self.assertFalse((tmp_backup_dir / "backup_config.json").exists())
                with patch(
                    "server.resolve_authorized_backup",
                    return_value=(tmp_backup_dir.as_posix(), {"sub": "1"}, "server_admin", 4, {"server_id": "857848490683269161"}),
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

            # 4. Test run_backup without config passed (uses existing saved config)
            bg = MagicMock()
            res_run = run_backup("1791895360", bg, config=None)
            self.assertEqual(res_run["status"], "started")
            bg.add_task.assert_called_once()

            # 5. Test run_backup with config dict passed (saves config without error and starts)
            bg2 = MagicMock()
            res_run2 = run_backup("1791895360", bg2, config=modified_config)
            self.assertEqual(res_run2["status"], "started")
            bg2.add_task.assert_called_once()
        finally:
            # Clean up
            update_backup_config("1791895360", orig_config)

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
                "serverId": "857848490683269161",
                "serverName": "Create Test Guild",
                "backupName": "My New SQL Backup!",
                "storageMode": "full",
                "keepMode": True,
                "categoriesToKeep": ["1019770957172326470"],
                "chatroomCategories": ["1106268351220678767"],
                "eventCategories": ["1106268351220678999"],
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
                mock_bg_run.assert_called_once_with("backup_server.py", created_id)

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
                    self.assertEqual(b_row.server_id, "857848490683269161")
                    self.assertEqual(b_row.storage_mode, "full")
                    self.assertTrue(b_row.keep_mode)
                    self.assertFalse(b_row.log_debug)
                    self.assertEqual(b_row.sync_status, SyncStatus.SYNCING.value)

                    cats = session.query(BackupCategoryConfigModel).filter_by(backup_id=created_id).all()
                    cat_pairs = {(c.kind, c.category_ref) for c in cats}
                    self.assertEqual(
                        cat_pairs,
                        {
                            (CategoryConfigKind.KEEP.value, "1019770957172326470"),
                            (CategoryConfigKind.CHATROOM.value, "1106268351220678767"),
                            (CategoryConfigKind.EVENT.value, "1106268351220678999"),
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
        from tests.test_security_phase1 import _make_test_client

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
                            server_id="857848490683269161",
                            server_name="Overlap Guild",
                            path="Backups/OverlapCfg",
                        )
                    )
                    session.flush()
                    session.add(
                        ChannelModel(
                            backup_id=bid,
                            discord_id="1106268351220678767",
                            type="GuildCategory",
                            name="Group Chats",
                            position=7,
                            path="7# Group Chats",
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
                    return_value=(tmp_backup_dir.as_posix(), {"sub": "1"}, "server_admin", 4, {"server_id": "857848490683269161"}),
                ), patch(
                    "server.get_authorized_backup_path",
                    return_value=tmp_backup_dir.as_posix(),
                ):
                    register_dev_login_route(app)
                    with _make_test_client(app) as client:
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
                            f"/api/backups/{bid}/config",
                            json={"admin": {"chatroomCategories": ["1106268351220678767"], "eventCategories": []}},
                            headers=hdrs,
                        )
                        self.assertEqual(r_seed.status_code, 200)

                        # 1. Partial PUT with leading-space prefixed category name aliasing existing DB chatroom ID -> 400
                        r_partial = client.put(
                            f"/api/backups/{bid}/config",
                            json={"admin": {"eventCategories": ["  7# Group Chats "]}},
                            headers=hdrs,
                        )
                        self.assertEqual(r_partial.status_code, 400)
                        self.assertIn("chatroomCategories", r_partial.json()["detail"])

                        # 2. Single PUT with ID-vs-name aliasing across chatroomCategories and eventCategories -> 400
                        r_alias = client.put(
                            f"/api/backups/{bid}/config",
                            json={
                                "admin": {
                                    "chatroomCategories": ["1106268351220678767"],
                                    "eventCategories": ["Group Chats"],
                                }
                            },
                            headers=hdrs,
                        )
                        self.assertEqual(r_alias.status_code, 400)

                        # 3. Single PUT with leading-whitespace prefixed duplicate across both fields -> 422
                        r_prefix = client.put(
                            f"/api/backups/{bid}/config",
                            json={
                                "admin": {
                                    "chatroomCategories": ["  7# Group Chats "],
                                    "eventCategories": ["group chats"],
                                }
                            },
                            headers=hdrs,
                        )
                        self.assertEqual(r_prefix.status_code, 422)

                        # Verify rejected updates did not alter persisted SQL config
                        saved = get_backup_config(bid)
                        self.assertEqual(saved["admin"]["chatroomCategories"], ["1106268351220678767"])
                        self.assertEqual(saved["admin"]["eventCategories"], [])
            finally:
                close_all_engines()
                t.invalidate_backups_index_cache()

    def test_get_backup_logs(self):
        logs_res = get_backup_logs("1791895360", lines=5)
        self.assertIsInstance(logs_res, dict)
        self.assertIn("lines", logs_res)
        self.assertIsInstance(logs_res["lines"], list)

    def test_clear_backup_logs(self):
        log_path = DATA_ROOT / "Backups" / "Elysium-sql-tests" / "log.txt"
        had_file = log_path.exists()
        orig_content = log_path.read_text(encoding="utf-8") if had_file else ""
        try:
            log_path.write_text("line1\nline2\n", encoding="utf-8")
            res = clear_backup_logs("1791895360")
            self.assertEqual(res, {"status": "cleared"})
            self.assertEqual(log_path.read_text(encoding="utf-8"), "")
        finally:
            if had_file:
                log_path.write_text(orig_content, encoding="utf-8")
            else:
                log_path.write_text("", encoding="utf-8")

    def test_dev_login_endpoint(self):
        # pyrefly: ignore [missing-import]
        from server import dev_login
        from fastapi import Response
        from unittest.mock import MagicMock, patch
        mock_req = MagicMock()
        mock_req.headers = {}
        mock_req.client = MagicMock(host="127.0.0.1")
        resp = Response()
        with patch.dict(
            os.environ,
            {
                "SOCRATES_ENV": "development",
                "SOCRATES_ENABLE_DEV_LOGIN": "true",
                "SOCRATES_DEV_ROLE": "instance_admin",
                "K_SERVICE": "",
            },
            clear=False,
        ):
            res = dev_login(resp, mock_req)
        self.assertEqual(res["status"], "success")
        self.assertIn("user", res)
        self.assertIn("authorized_guilds", res["user"])

    def test_admin_reset_and_migrate_testing_backup(self):
        reset_res = reset_testing_backup()
        self.assertEqual(reset_res["status"], "success")
        self.assertFalse((DATA_ROOT / "Backups" / "Elysium-sql-tests" / "backup.sqlite").exists())

        mig_res = migrate_testing_backup()
        self.assertEqual(mig_res["status"], "success")
        self.assertIn("report", mig_res)
        self.assertTrue((DATA_ROOT / "Backups" / "Elysium-sql-tests" / "backup.sqlite").exists())
        self.assertEqual(mig_res["report"]["characters_count"], 20)
        self.assertEqual(mig_res["report"]["scenes_count"], 13)

    def test_admin_run_python_tests(self):
        from unittest.mock import patch, MagicMock

        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = "\033[92mTest output\033[0m\n"
        mock_proc.stderr = "Ran 37 tests in 1.234s\n\nOK\n"

        with patch("subprocess.run", return_value=mock_proc) as mock_run:
            res = run_python_tests()
            mock_run.assert_called_once()
            self.assertEqual(res["status"], "success")
            self.assertEqual(res["returncode"], 0)
            self.assertIn("Test output", res["output"])
            self.assertIn("Ran 37 tests", res["output"])
            self.assertNotIn("\033[92m", res["output"])


@skip_in_production_or_missing_fixture()
class TestOutdatedSchemaEndpoint(unittest.TestCase):
    """Tests loading backup info and curation summary on a database with an outdated schema."""

    TEST_BACKUP_ID = "1791895360"

    @classmethod
    def setUpClass(cls):
        reset_test_backup()
        migrate_for_tests(cls.TEST_BACKUP_ID)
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

    TEST_BACKUP_ID = "1791895360"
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
        req = self._mock_request("/api/backups/1791895360/scenes")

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
            ("get_writers", lambda: get_writers(self.TEST_BACKUP_ID)),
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
        migrate_for_tests(self.TEST_BACKUP_ID)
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


class TestPhase4OfflineAndArchiveEndpoints(unittest.TestCase):
    """Tests Phase 4 API guards: PUT /config locks & mode immutability, POST /archive, offline /sync & /reindex & /full-content."""

    GUILD_ID = "857848490683269161"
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

                    with self.assertRaises(HTTPException) as ctx_top:
                        update_backup_config(bid, {"storageMode": "offline"})
                    self.assertEqual(ctx_top.exception.status_code, 400)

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
        from tests.test_security_phase1 import _make_test_client, _make_jwt, STRONG_TEST_SECRET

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
                    cur_tok = _make_jwt({"sub": "9002", "username": "curator", "auth_method": "discord", "authorized_guilds": [{"id": self.GUILD_ID}], "csrf": "c1"})
                    adm_tok = _make_jwt({"sub": "9001", "username": "admin", "auth_method": "discord", "authorized_guilds": [{"id": self.GUILD_ID}], "csrf": "c2"})
                    hdr_cur = {"Origin": "http://localhost:5173", "X-CSRF-Token": "c1"}
                    hdr_adm = {"Origin": "http://localhost:5173", "X-CSRF-Token": "c2"}

                    with _make_test_client(server_mod.app) as client:
                        # 1. Curator cannot archive (403)
                        r_cur = client.post(
                            f"/api/backups/{bid_full}/archive",
                            json={"final_sync": False},
                            cookies={"__session": cur_tok},
                            headers=hdr_cur,
                        )
                        self.assertEqual(r_cur.status_code, 403)

                        # 2. Extra fields rejected (422)
                        r_extra = client.post(
                            f"/api/backups/{bid_full}/archive",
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
                                    f"/api/backups/{bid_full}/archive",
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
                            f"/api/backups/{bid_full}/archive",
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
                            f"/api/backups/{bid_full}/archive",
                            json={"final_sync": False},
                            cookies={"__session": adm_tok},
                            headers=hdr_adm,
                        )
                        self.assertEqual(r_again.status_code, 400)

                        # 6. Offline blocks /sync and /run (400)
                        for sync_mode in ("incremental", "resume", "rescan_discord", "rescan_local_json"):
                            r_sync_off = client.post(
                                f"/api/backups/{bid_full}/sync",
                                json={"mode": sync_mode},
                                cookies={"__session": adm_tok},
                                headers=hdr_adm,
                            )
                            self.assertEqual(r_sync_off.status_code, 400)
                        r_run_off = client.post(
                            f"/api/backups/{bid_full}/run",
                            cookies={"__session": adm_tok},
                            headers=hdr_adm,
                        )
                        self.assertEqual(r_run_off.status_code, 400)

                        # 7. Offline /reindex works (both rescan_json=False and rescan_json=True with Data/*.json)
                        with patch.object(server_mod, "run_script_in_background") as mock_bg:
                            r_reidx_false = client.post(
                                f"/api/backups/{bid_full}/reindex",
                                json={"rescan_json": False},
                                cookies={"__session": adm_tok},
                                headers=hdr_adm,
                            )
                            self.assertEqual(r_reidx_false.status_code, 200)
                            with db_session(backup_id=bid_full, backup_path=dir_full.as_posix()) as session:
                                session.query(BackupModel).filter_by(backup_id=bid_full).one().sync_status = "idle"

                            r_reidx_true = client.post(
                                f"/api/backups/{bid_full}/reindex",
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
                                f"/api/backups/{bid_full}/flagged-messages/900000000000000901/full-content",
                                cookies={"__session": cur_tok},
                            )
                            self.assertEqual(r_fc_hit.status_code, 200)
                            self.assertEqual(r_fc_hit.json()["source"], "local_json")
                            self.assertEqual(r_fc_hit.json()["content"], "Full archived message text!")

                            r_fc_miss = client.get(
                                f"/api/backups/{bid_full}/flagged-messages/900000000000000902/full-content",
                                cookies={"__session": cur_tok},
                            )
                            self.assertEqual(r_fc_miss.status_code, 200)
                            self.assertFalse(r_fc_miss.json()["hydrated"])
                            self.assertEqual(r_fc_miss.json()["content"], "Missing local excerpt...")
                            self.assertTrue(r_fc_miss.json()["is_truncated"])

                        # 9. Backupless + download_jsons=False -> immediate skeleton-only archive
                        r_imm_bl = client.post(
                            f"/api/backups/{bid_bl}/archive",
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
                                    f"/api/backups/{target_bid}/archive",
                                    json=body,
                                    cookies={"__session": adm_tok},
                                    headers=hdr_adm,
                                )
                                self.assertEqual(r_bg.status_code, 200)
                                self.assertEqual(r_bg.json()["status"], "started")
                                self.assertEqual(r_bg.json()["active_sync_mode"], "archive")
                                mock_bg.assert_called_once_with(
                                    "backup_server.py", target_bid, None, ["--archive"]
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
                                f"/api/backups/{bid_bl_bg}/sync",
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
                                f"/api/backups/{bid_bl_bg}/sync",
                                json={"mode": "incremental"},
                                cookies={"__session": adm_tok},
                                headers=hdr_adm,
                            )
                            self.assertEqual(r_res_ref.status_code, 200)
                            self.assertEqual(mock_bg.call_args.args[3], ["--resume", "--rescan-discord"])

                        # 12. Inline /sync and /run config changing storageMode rejected (400)
                        with db_session(backup_id=bid_bl_bg, backup_path=dir_bl_bg.as_posix()) as session:
                            b = session.query(BackupModel).filter_by(backup_id=bid_bl_bg).one()
                            b.sync_status = "idle"
                        r_sync_mode = client.post(
                            f"/api/backups/{bid_bl_bg}/sync",
                            json={"mode": "incremental", "config": {"admin": {"storageMode": "full"}}},
                            cookies={"__session": adm_tok},
                            headers=hdr_adm,
                        )
                        self.assertEqual(r_sync_mode.status_code, 400)
                        r_run_mode = client.post(
                            f"/api/backups/{bid_bl_bg}/run",
                            json={"admin": {"storageMode": "full"}},
                            cookies={"__session": adm_tok},
                            headers=hdr_adm,
                        )
                        self.assertEqual(r_run_mode.status_code, 400)
            finally:
                close_all_engines()
                t.invalidate_backups_index_cache()


class TestPhase5SelectiveImportEndpoints(unittest.TestCase):
    """Tests Phase 5 POST /api/backups selective import guards, RBAC, rollback, and audit logging."""

    GUILD_A = "857848490683269161"
    GUILD_B = "957848490683269999"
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
        from datetime import datetime, timezone
        from db.config_service import save_backup_config_dict
        from db.models import (
            BackupRbacEntryModel,
            ChannelModel,
            CharacterModel,
            CharacterNameModel,
            FlaggedKind,
            FlaggedMessageModel,
            WriterModel,
        )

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
        import tempfile
        from unittest.mock import patch
        import server as server_mod
        from db.audit_models import AuditLog
        from db.models import (
            BackupRbacEntryModel,
            CURRENT_SCHEMA_VERSION,
            CharacterModel,
            FlaggedMessageModel,
            SchemaVersionModel,
            WriterModel,
        )
        from db.session import audit_db_session
        from tests.test_security_phase1 import _make_test_client, _make_jwt, STRONG_TEST_SECRET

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

                inst_tok = _make_jwt(
                    {
                        "sub": self.INST_ADMIN_ID,
                        "username": "InstAdmin",
                        "auth_method": "discord",
                        "authorized_guilds": [],
                        "csrf": "inst-csrf",
                    }
                )
                reg_tok = _make_jwt(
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
                    with _make_test_client(server_mod.app) as client:
                        # 1. import_curation=True without import_characters=True -> 422,
                        #    and path-traversal source_backup_id -> 422
                        r_422 = client.post(
                            "/api/backups",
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
                            "/api/backups",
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
                            "/api/backups",
                            json={"admin": {"serverId": self.GUILD_A, "backupName": "Off", "storageMode": "offline"}},
                            cookies={"__session": inst_tok},
                            headers=hdr_inst,
                        )
                        self.assertEqual(r_offline_mode.status_code, 400)

                        # 3. Non-instance-admin rejected -> 403
                        r_non_admin = client.post(
                            "/api/backups",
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
                                    "/api/backups",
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
                            "/api/backups",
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
                            "/api/backups",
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
                            "/api/backups",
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
                            "/api/backups",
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
                                "/api/backups",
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
                            "/api/backups",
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
                        mock_bg.assert_called_once_with("backup_server.py", new_bid)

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
                            f"/api/backups/{new_bid}/config",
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


class TestPhase6MaintenanceAndDeleteEndpoints(unittest.TestCase):
    """Tests Phase 6 REST API routes, status codes, check_not_syncing (syncing & paused), and audit entries."""

    GUILD_ID = "857848490683269161"
    ADMIN_ROLE = "100000000000000001"
    CURATOR_ROLE = "100000000000000002"
    VIEWER_UID = "9003"

    def test_phase6_endpoints_behavior_sync_guards_and_audit(self):
        import json
        import tempfile
        from datetime import datetime, timezone
        from unittest.mock import patch
        import server as server_mod
        from db.audit_models import AuditLog
        from db.config_service import save_backup_config_dict
        from db.models import (
            CharacterNameModel,
            FlaggedKind,
            FlaggedMessageModel,
            FlaggedResolution,
            IssueKind,
            IssueReason,
            IssueResolution,
            SceneIssueModel,
            SyncStatus,
        )
        from db.session import audit_db_session, skeleton_db_session
        from db.skeleton_models import MessageSkeletonModel, SkeletonFlags
        from tests.test_security_phase1 import STRONG_TEST_SECRET, _make_jwt, _make_test_client

        # Verify all 5 Phase 6 routes are registered
        route_methods = {}
        for r in server_mod.app.routes:
            p = getattr(r, "path", "")
            if p:
                route_methods.setdefault(p, set()).update(getattr(r, "methods", set()) or set())
        self.assertIn("DELETE", route_methods.get("/api/backups/{backup_id}/scene-issues/{issue_id}", set()))
        self.assertIn("DELETE", route_methods.get("/api/backups/{backup_id}/flagged-messages/{message_id}", set()))
        self.assertIn("POST", route_methods.get("/api/backups/{backup_id}/maintenance/prune-unused-characters", set()))
        self.assertIn("POST", route_methods.get("/api/backups/{backup_id}/maintenance/clear-unresolved-manual-issues", set()))
        self.assertIn("POST", route_methods.get("/api/backups/{backup_id}/maintenance/clear-unresolved-manual-flagged", set()))

        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "777000601"
                b_dir = Path(tmp_dir) / "Backups" / f"Backup_{bid}"
                b_dir.mkdir(parents=True, exist_ok=True)
                save_backup_config_dict(
                    backup_id=bid,
                    backup_path=b_dir.as_posix(),
                    config_data={
                        "admin": {
                            "serverId": self.GUILD_ID,
                            "serverName": "Phase6 Guild",
                            "backupName": "Phase6Backup",
                            "storageMode": "backupless",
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
                (Path(tmp_dir) / "Backups" / "backups_index.json").write_text(
                    json.dumps([{
                        "backup_id": bid,
                        "backup_name": "Phase6Backup",
                        "server_id": self.GUILD_ID,
                        "server_name": "Phase6 Guild",
                        "path": f"Backups/Backup_{bid}",
                    }]),
                    encoding="utf-8",
                )
                t.invalidate_backups_index_cache()

                now_utc = datetime.now(timezone.utc)
                with db_session(backup_id=bid, backup_path=b_dir.as_posix()) as session:
                    c_used = CharacterModel(backup_id=bid, char_id=1)
                    c_unused_parent = CharacterModel(backup_id=bid, char_id=2)
                    session.add_all([c_used, c_unused_parent])
                    session.flush()
                    c_surviving_child = CharacterModel(
                        backup_id=bid, char_id=3, parent_pk=c_unused_parent.pk, version_type="alter_ego"
                    )
                    session.add(c_surviving_child)
                    session.flush()
                    session.add_all([
                        CharacterNameModel(character_pk=c_used.pk, name="UsedHero", position=0),
                        CharacterNameModel(character_pk=c_unused_parent.pk, name="UnusedParent", position=0),
                        CharacterNameModel(character_pk=c_surviving_child.pk, name="KeptChild", position=0),
                    ])

                    iss_man1 = SceneIssueModel(
                        backup_id=bid, kind="manual", reason="manual", candidate_message_id="101", created_at=now_utc
                    )
                    iss_man2 = SceneIssueModel(
                        backup_id=bid, kind=IssueKind.SOFT_BOUNDARY.value, reason=IssueReason.MANUAL.value, candidate_message_id="102", created_at=now_utc
                    )
                    iss_auto = SceneIssueModel(
                        backup_id=bid, kind=IssueKind.AUTO_SPLIT.value, reason=IssueReason.SEPARATE_ROSTER.value, candidate_message_id="103", created_at=now_utc
                    )
                    iss_man_res = SceneIssueModel(
                        backup_id=bid, kind=IssueKind.SOFT_BOUNDARY.value, reason=IssueReason.MANUAL.value, candidate_message_id="104", created_at=now_utc, resolved_at=now_utc, resolution=IssueResolution.SPLIT.value
                    )
                    session.add_all([iss_man1, iss_man2, iss_auto, iss_man_res])

                    fm_man1 = FlaggedMessageModel(
                        backup_id=bid, message_id="900000000000000101", kind=FlaggedKind.MANUAL.value, content="M1", author={"id": "5"}, flagged_at=now_utc
                    )
                    fm_man2 = FlaggedMessageModel(
                        backup_id=bid, message_id="900000000000000102", kind=FlaggedKind.MANUAL.value, content="M2", author={"id": "5"}, flagged_at=now_utc
                    )
                    fm_auto = FlaggedMessageModel(
                        backup_id=bid, message_id="900000000000000103", kind=FlaggedKind.FAILED_TUPPER.value, content="A1", author={"id": "5"}, flagged_at=now_utc
                    )
                    fm_man_res = FlaggedMessageModel(
                        backup_id=bid, message_id="900000000000000104", kind=FlaggedKind.MANUAL.value, content="MR", author={"id": "5"}, flagged_at=now_utc, resolution=FlaggedResolution.KEPT.value, resolved_at=now_utc
                    )
                    session.add_all([fm_man1, fm_man2, fm_auto, fm_man_res])
                    session.commit()

                    iss_man1_pk, iss_man2_pk, iss_auto_pk, iss_man_res_pk = (
                        iss_man1.pk, iss_man2.pk, iss_auto.pk, iss_man_res.pk
                    )

                with skeleton_db_session(backup_id=bid, backup_path=b_dir.as_posix()) as sk_s:
                    sk_s.add(MessageSkeletonModel(channel_discord_id=2001, message_id=501, author_id=1, timestamp_unix=1700000001, flags=int(SkeletonFlags.IS_DEFAULT | SkeletonFlags.IS_TUPPER)))
                    sk_s.add(MessageSkeletonModel(channel_discord_id=2001, message_id=502, author_id=3, timestamp_unix=1700000002, flags=int(SkeletonFlags.IS_DEFAULT | SkeletonFlags.IS_TUPPER)))
                    sk_s.commit()

                with patch.dict(
                    os.environ,
                    {
                        "SOCRATES_DATA_DIR": tmp_dir,
                        "JWT_SECRET": STRONG_TEST_SECRET,
                        "SOCRATES_ENV": "test",
                        "DISCORD_TOKEN": "bot-tok",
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
                        {self.ADMIN_ROLE} if uid == "9001" else ({self.CURATOR_ROLE} if uid == "9002" else set())
                    ),
                ):
                    adm_tok = _make_jwt({"sub": "9001", "username": "admin", "auth_method": "discord", "authorized_guilds": [{"id": self.GUILD_ID}], "csrf": "ca"})
                    cur_tok = _make_jwt({"sub": "9002", "username": "curator", "auth_method": "discord", "authorized_guilds": [{"id": self.GUILD_ID}], "csrf": "cc"})
                    hdr_adm = {"Origin": "http://localhost:5173", "X-CSRF-Token": "ca"}
                    hdr_cur = {"Origin": "http://localhost:5173", "X-CSRF-Token": "cc"}

                    with _make_test_client(server_mod.app) as client:
                        # 1. check_not_syncing blocks ALL 5 endpoints during both 'syncing' AND 'paused' (409)
                        for locked in (SyncStatus.SYNCING.value, SyncStatus.PAUSED.value):
                            with db_session(backup_id=bid, backup_path=b_dir.as_posix()) as session:
                                session.query(BackupModel).filter_by(backup_id=bid).one().sync_status = locked
                            self.assertEqual(client.delete(f"/api/backups/{bid}/scene-issues/{iss_man1_pk}", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 409)
                            self.assertEqual(client.delete(f"/api/backups/{bid}/flagged-messages/900000000000000101", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 409)
                            self.assertEqual(client.post(f"/api/backups/{bid}/maintenance/prune-unused-characters", cookies={"__session": adm_tok}, headers=hdr_adm).status_code, 409)
                            self.assertEqual(client.post(f"/api/backups/{bid}/maintenance/clear-unresolved-manual-issues", cookies={"__session": adm_tok}, headers=hdr_adm).status_code, 409)
                            self.assertEqual(client.post(f"/api/backups/{bid}/maintenance/clear-unresolved-manual-flagged", cookies={"__session": adm_tok}, headers=hdr_adm).status_code, 409)

                        with db_session(backup_id=bid, backup_path=b_dir.as_posix()) as session:
                            session.query(BackupModel).filter_by(backup_id=bid).one().sync_status = SyncStatus.IDLE.value

                        # 2. Single DELETE validation errors (400 auto / 400 resolved / 404 missing)
                        self.assertEqual(client.delete(f"/api/backups/{bid}/scene-issues/{iss_auto_pk}", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 400)
                        self.assertEqual(client.delete(f"/api/backups/{bid}/scene-issues/{iss_man_res_pk}", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 400)
                        self.assertEqual(client.delete(f"/api/backups/{bid}/scene-issues/999999", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 404)

                        self.assertEqual(client.delete(f"/api/backups/{bid}/flagged-messages/900000000000000103", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 400)
                        self.assertEqual(client.delete(f"/api/backups/{bid}/flagged-messages/900000000000000104", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 400)
                        self.assertEqual(client.delete(f"/api/backups/{bid}/flagged-messages/900000000000000999", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 404)

                        # 3. Single DELETE succeeds (curator)
                        r_del_iss = client.delete(f"/api/backups/{bid}/scene-issues/{iss_man1_pk}", cookies={"__session": cur_tok}, headers=hdr_cur)
                        self.assertEqual(r_del_iss.status_code, 200)
                        self.assertTrue(r_del_iss.json()["deleted"])

                        r_del_fm = client.delete(f"/api/backups/{bid}/flagged-messages/900000000000000101", cookies={"__session": cur_tok}, headers=hdr_cur)
                        self.assertEqual(r_del_fm.status_code, 200)
                        self.assertTrue(r_del_fm.json()["deleted"])

                        # 4. Bulk maintenance endpoints (admin)
                        r_prune = client.post(f"/api/backups/{bid}/maintenance/prune-unused-characters", cookies={"__session": adm_tok}, headers=hdr_adm)
                        self.assertEqual(r_prune.status_code, 200)
                        self.assertEqual(r_prune.json()["pruned_characters"], 1)
                        self.assertEqual(r_prune.json()["unnested_children"], 1)
                        self.assertEqual(r_prune.json()["preserved_characters"], 2)

                        r_clr_iss = client.post(f"/api/backups/{bid}/maintenance/clear-unresolved-manual-issues", cookies={"__session": adm_tok}, headers=hdr_adm)
                        self.assertEqual(r_clr_iss.status_code, 200)
                        self.assertEqual(r_clr_iss.json(), {"deleted": 1})

                        r_clr_fm = client.post(f"/api/backups/{bid}/maintenance/clear-unresolved-manual-flagged", cookies={"__session": adm_tok}, headers=hdr_adm)
                        self.assertEqual(r_clr_fm.status_code, 200)
                        self.assertEqual(r_clr_fm.json(), {"deleted": 1})

                        with db_session(backup_id=bid, backup_path=b_dir.as_posix()) as session:
                            self.assertIsNone(session.query(SceneIssueModel).filter_by(pk=iss_man2_pk).first())
                            self.assertEqual(session.query(SceneIssueModel).filter_by(backup_id=bid).count(), 2)
                            self.assertEqual(session.query(FlaggedMessageModel).filter_by(backup_id=bid).count(), 2)

                        # 5. Audit logs recorded for all 5 actions
                        with audit_db_session(backup_dir=b_dir.as_posix()) as a_sess:
                            actions = {row.action for row in a_sess.query(AuditLog).all()}
                            for expected_action in (
                                "scene_issue.delete",
                                "flagged_message.delete",
                                "character.prune_unused",
                                "scene_issue.clear_unresolved_manual",
                                "flagged_message.clear_unresolved_manual",
                            ):
                                self.assertIn(expected_action, actions)
            finally:
                close_all_engines()
                t.invalidate_backups_index_cache()


if __name__ == "__main__":
    unittest.main()
