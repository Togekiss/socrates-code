import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

# Ensure src and project root are in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
for p in (SRC_DIR.as_posix(), PROJECT_ROOT.as_posix()):
    if p not in sys.path:
        sys.path.insert(0, p)

from tests.fixture_constants import (  # noqa: E402
    TEST_BACKUP_ID as FIXTURE_TEST_BACKUP_ID,
    TEST_SERVER_ID,
)
from tests.test_env import (  # noqa: E402
    STRONG_TEST_SECRET,
    make_jwt,
    make_test_client,
    session_cookie,
    skip_in_production_or_missing_fixture,
)
from tests.reset_test_backup import reset_test_backup  # noqa: E402
import rbac  # noqa: E402
import server  # noqa: E402
import utils.exceptions as exc_mod  # noqa: E402
import utils.tricks as t  # noqa: E402
from db import audit_service, character_service, curation_service  # noqa: E402
from db.audit_models import AuditLog  # noqa: E402
from db.config_service import save_backup_config_dict  # noqa: E402
from db.models import (  # noqa: E402
    BackupModel,
    ChannelModel,
    CharacterGroupModel,
    CharacterModel,
    CharacterNameModel,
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
    SyncStatus,
    WriterModel,
)
from db.session import (  # noqa: E402
    audit_db_session,
    close_all_engines,
    db_session,
    init_db,
    skeleton_db_session,
)
from db.skeleton_models import MessageSkeletonModel, SkeletonFlags  # noqa: E402
from models import SceneManager  # noqa: E402


class TestMaintenanceAndDeleteEndpoints(unittest.TestCase):
    """Tests maintenance REST routes, single manual deletes, check_not_syncing (syncing & paused), and audit entries."""

    GUILD_ID = TEST_SERVER_ID
    ADMIN_ROLE = "100000000000000001"
    CURATOR_ROLE = "100000000000000002"
    VIEWER_UID = "9003"

    def test_maintenance_and_delete_endpoints_sync_guards_and_audit(self):
        route_methods = {}
        for r in server.app.routes:
            p = getattr(r, "path", "")
            if p:
                route_methods.setdefault(p, set()).update(getattr(r, "methods", set()) or set())
        self.assertIn("DELETE", route_methods.get("/api/codices/{backup_id}/scene-issues/{issue_id}", set()))
        self.assertIn("DELETE", route_methods.get("/api/codices/{backup_id}/flagged-messages/{message_id}", set()))
        self.assertIn("POST", route_methods.get("/api/codices/{backup_id}/maintenance/prune-unused-characters", set()))
        self.assertIn("POST", route_methods.get("/api/codices/{backup_id}/maintenance/clear-unresolved-manual-issues", set()))
        self.assertIn("POST", route_methods.get("/api/codices/{backup_id}/maintenance/clear-unresolved-manual-flagged", set()))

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
                            "serverName": "Maintenance Guild",
                            "backupName": "MaintenanceBackup",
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
                        "backup_name": "MaintenanceBackup",
                        "server_id": self.GUILD_ID,
                        "server_name": "Maintenance Guild",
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
                    server,
                    "_get_effective_bot_guilds",
                    return_value={self.GUILD_ID},
                ), patch.object(
                    server.rbac,
                    "fetch_guild_member_roles",
                    side_effect=lambda gid, uid, tok, force_refresh=False: (
                        {self.ADMIN_ROLE} if uid == "9001" else ({self.CURATOR_ROLE} if uid == "9002" else set())
                    ),
                ):
                    adm_tok = make_jwt({"sub": "9001", "username": "admin", "auth_method": "discord", "authorized_guilds": [{"id": self.GUILD_ID}], "csrf": "ca"})
                    cur_tok = make_jwt({"sub": "9002", "username": "curator", "auth_method": "discord", "authorized_guilds": [{"id": self.GUILD_ID}], "csrf": "cc"})
                    hdr_adm = {"Origin": "http://localhost:5173", "X-CSRF-Token": "ca"}
                    hdr_cur = {"Origin": "http://localhost:5173", "X-CSRF-Token": "cc"}

                    with make_test_client(server.app) as client:
                        # 1. check_not_syncing blocks ALL 5 endpoints during both 'syncing' AND 'paused' (409)
                        for locked in (SyncStatus.SYNCING.value, SyncStatus.PAUSED.value):
                            with db_session(backup_id=bid, backup_path=b_dir.as_posix()) as session:
                                session.query(BackupModel).filter_by(backup_id=bid).one().sync_status = locked
                            self.assertEqual(client.delete(f"/api/codices/{bid}/scene-issues/{iss_man1_pk}", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 409)
                            self.assertEqual(client.delete(f"/api/codices/{bid}/flagged-messages/900000000000000101", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 409)
                            self.assertEqual(client.post(f"/api/codices/{bid}/maintenance/prune-unused-characters", cookies={"__session": adm_tok}, headers=hdr_adm).status_code, 409)
                            self.assertEqual(client.post(f"/api/codices/{bid}/maintenance/clear-unresolved-manual-issues", cookies={"__session": adm_tok}, headers=hdr_adm).status_code, 409)
                            self.assertEqual(client.post(f"/api/codices/{bid}/maintenance/clear-unresolved-manual-flagged", cookies={"__session": adm_tok}, headers=hdr_adm).status_code, 409)

                        with db_session(backup_id=bid, backup_path=b_dir.as_posix()) as session:
                            session.query(BackupModel).filter_by(backup_id=bid).one().sync_status = SyncStatus.IDLE.value

                        # 2. Single DELETE validation errors (400 auto / 400 resolved / 404 missing)
                        self.assertEqual(client.delete(f"/api/codices/{bid}/scene-issues/{iss_auto_pk}", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 400)
                        self.assertEqual(client.delete(f"/api/codices/{bid}/scene-issues/{iss_man_res_pk}", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 400)
                        self.assertEqual(client.delete(f"/api/codices/{bid}/scene-issues/999999", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 404)

                        self.assertEqual(client.delete(f"/api/codices/{bid}/flagged-messages/900000000000000103", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 400)
                        self.assertEqual(client.delete(f"/api/codices/{bid}/flagged-messages/900000000000000104", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 400)
                        self.assertEqual(client.delete(f"/api/codices/{bid}/flagged-messages/900000000000000999", cookies={"__session": cur_tok}, headers=hdr_cur).status_code, 404)

                        # 3. Single DELETE succeeds (curator)
                        r_del_iss = client.delete(f"/api/codices/{bid}/scene-issues/{iss_man1_pk}", cookies={"__session": cur_tok}, headers=hdr_cur)
                        self.assertEqual(r_del_iss.status_code, 200)
                        self.assertTrue(r_del_iss.json()["deleted"])

                        r_del_fm = client.delete(f"/api/codices/{bid}/flagged-messages/900000000000000101", cookies={"__session": cur_tok}, headers=hdr_cur)
                        self.assertEqual(r_del_fm.status_code, 200)
                        self.assertTrue(r_del_fm.json()["deleted"])

                        # 4. Bulk maintenance endpoints (admin)
                        r_prune = client.post(f"/api/codices/{bid}/maintenance/prune-unused-characters", cookies={"__session": adm_tok}, headers=hdr_adm)
                        self.assertEqual(r_prune.status_code, 200)
                        self.assertEqual(r_prune.json()["pruned_characters"], 1)
                        self.assertEqual(r_prune.json()["unnested_children"], 1)
                        self.assertEqual(r_prune.json()["preserved_characters"], 2)

                        r_clr_iss = client.post(f"/api/codices/{bid}/maintenance/clear-unresolved-manual-issues", cookies={"__session": adm_tok}, headers=hdr_adm)
                        self.assertEqual(r_clr_iss.status_code, 200)
                        self.assertEqual(r_clr_iss.json(), {"deleted": 1})

                        r_clr_fm = client.post(f"/api/codices/{bid}/maintenance/clear-unresolved-manual-flagged", cookies={"__session": adm_tok}, headers=hdr_adm)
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

    def test_newly_guarded_endpoints_and_reindex_return_409_when_syncing_or_paused(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "777000602"
                b_dir = Path(tmp_dir) / "Backups" / f"Backup_{bid}"
                b_dir.mkdir(parents=True, exist_ok=True)
                save_backup_config_dict(
                    backup_id=bid,
                    backup_path=b_dir.as_posix(),
                    config_data={
                        "admin": {
                            "serverId": self.GUILD_ID,
                            "serverName": "Guard Guild",
                            "backupName": "GuardBackup",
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
                        "backup_name": "GuardBackup",
                        "server_id": self.GUILD_ID,
                        "server_name": "Guard Guild",
                        "path": f"Backups/Backup_{bid}",
                    }]),
                    encoding="utf-8",
                )
                t.invalidate_backups_index_cache()

                with db_session(backup_id=bid, backup_path=b_dir.as_posix()) as session:
                    c1 = CharacterModel(backup_id=bid, char_id=1)
                    c2 = CharacterModel(backup_id=bid, char_id=2)
                    grp = CharacterGroupModel(backup_id=bid)
                    w1 = WriterModel(backup_id=bid, display_name="GuardWriter")
                    session.add_all([c1, c2, grp, w1])
                    session.flush()
                    session.add_all([
                        CharacterNameModel(character_pk=c1.pk, name="CharOne", position=0),
                        CharacterNameModel(character_pk=c2.pk, name="CharTwo", position=0),
                        GroupNameModel(group_pk=grp.pk, name="GuardGroup", position=0),
                    ])
                    session.commit()
                    grp_id = grp.pk
                    writer_id = w1.pk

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
                    server,
                    "_get_effective_bot_guilds",
                    return_value={self.GUILD_ID},
                ), patch.object(
                    server.rbac,
                    "fetch_guild_member_roles",
                    side_effect=lambda gid, uid, tok, force_refresh=False: (
                        {self.ADMIN_ROLE} if uid == "9001" else ({self.CURATOR_ROLE} if uid == "9002" else set())
                    ),
                ):
                    adm_tok = make_jwt({"sub": "9001", "username": "admin", "auth_method": "discord", "authorized_guilds": [{"id": self.GUILD_ID}], "csrf": "ca"})
                    cur_tok = make_jwt({"sub": "9002", "username": "curator", "auth_method": "discord", "authorized_guilds": [{"id": self.GUILD_ID}], "csrf": "cc"})
                    hdr_adm = {"Origin": "http://localhost:5173", "X-CSRF-Token": "ca"}
                    hdr_cur = {"Origin": "http://localhost:5173", "X-CSRF-Token": "cc"}

                    with make_test_client(server.app) as client:
                        for locked in (SyncStatus.SYNCING.value, SyncStatus.PAUSED.value):
                            with db_session(backup_id=bid, backup_path=b_dir.as_posix()) as session:
                                session.query(BackupModel).filter_by(backup_id=bid).one().sync_status = locked

                            curator_calls = [
                                ("POST", f"/api/codices/{bid}/characters/merge", {"source_id": 1, "target_id": 2}),
                                ("POST", f"/api/codices/{bid}/characters/nest", {"child_id": 2, "parent_id": 1, "version_type": "npc"}),
                                ("POST", f"/api/codices/{bid}/characters/1/unnest", None),
                                ("PUT", f"/api/codices/{bid}/characters/1", {"names": ["CharOne"]}),
                                ("PUT", f"/api/codices/{bid}/characters/1/assign-writer", {"writer_id": writer_id}),
                                ("POST", f"/api/codices/{bid}/groups", {"names": ["NewGroup"], "member_ids": [1]}),
                                ("PUT", f"/api/codices/{bid}/groups/{grp_id}", {"names": ["RenamedGroup"]}),
                                ("DELETE", f"/api/codices/{bid}/groups/{grp_id}", None),
                                ("POST", f"/api/codices/{bid}/writers", {"display_name": "NewWriter"}),
                                ("PUT", f"/api/codices/{bid}/writers/{writer_id}", {"display_name": "RenamedWriter"}),
                                ("DELETE", f"/api/codices/{bid}/writers/{writer_id}", None),
                                ("POST", f"/api/codices/{bid}/writers/link-suggestions/accept-all", None),
                                ("POST", f"/api/codices/{bid}/writers/create-from-discord-users", None),
                                ("PUT", f"/api/codices/{bid}/scenes/1", {"custom_name": "BlockedScene"}),
                                ("POST", f"/api/codices/{bid}/scenes/1/merge", {"direction": "next"}),
                                ("PUT", f"/api/codices/{bid}/events/1", {"name": "BlockedEvent"}),
                                ("POST", f"/api/codices/{bid}/events/merge", {"event_pks": [1, 2]}),
                                ("POST", f"/api/codices/{bid}/events/1/split", {"scene_ids": [1]}),
                            ]
                            for method, path, payload in curator_calls:
                                kwargs = {"cookies": {"__session": cur_tok}, "headers": hdr_cur}
                                if payload is not None:
                                    kwargs["json"] = payload
                                resp = client.request(method, path, **kwargs)
                                self.assertEqual(
                                    resp.status_code,
                                    409,
                                    f"Expected 409 for {method} {path} when sync_status={locked}, got {resp.status_code}: {resp.text}",
                                )

                            for admin_path, admin_payload in (
                                (f"/api/codices/{bid}/upgrade", None),
                                (f"/api/codices/{bid}/reindex", {"rescan_json": False}),
                            ):
                                kwargs = {"cookies": {"__session": adm_tok}, "headers": hdr_adm}
                                if admin_payload is not None:
                                    kwargs["json"] = admin_payload
                                resp = client.post(admin_path, **kwargs)
                                self.assertEqual(
                                    resp.status_code,
                                    409,
                                    f"Expected 409 for POST {admin_path} when sync_status={locked}, got {resp.status_code}: {resp.text}",
                                )
            finally:
                close_all_engines()
                t.invalidate_backups_index_cache()


class TestMaintenanceCleanup(unittest.TestCase):
    """Tests character pruning (including multi-level unnest safety) and manual curation cleanup."""

    def _create_backup(self, tmp_dir: str, bid: str, *, debug_files: bool = False) -> Path:
        b_dir = Path(tmp_dir) / "Backups" / f"Backup_{bid}"
        b_dir.mkdir(parents=True, exist_ok=True)
        init_db(engine_or_backup_id=bid, backup_path=b_dir.as_posix())
        with db_session(backup_id=bid, backup_path=b_dir.as_posix()) as session:
            session.add(
                BackupModel(
                    backup_id=bid,
                    backup_name=f"Backup_{bid}",
                    server_id=TEST_SERVER_ID,
                    server_name="Test Guild",
                    debug_files=debug_files,
                )
            )
            session.commit()
        return b_dir

    def test_prune_unused_characters_preserves_references_and_unnests_children_safely(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "660000101"
                b_dir = self._create_backup(tmp_dir, bid, debug_files=True)
                b_path = b_dir.as_posix()
                now_utc = datetime.now(timezone.utc)

                with db_session(backup_id=bid, backup_path=b_path) as session:
                    writer = WriterModel(backup_id=bid, display_name="WriterOne", discord_user_id="100000000000000001")
                    session.add(writer)
                    session.flush()

                    grp = CharacterGroupModel(backup_id=bid)
                    session.add(grp)
                    session.flush()
                    session.add(GroupNameModel(group_pk=grp.pk, name="Main Cast", position=0))

                    grp_unused = CharacterGroupModel(backup_id=bid)
                    session.add(grp_unused)
                    session.flush()
                    session.add(GroupNameModel(group_pk=grp_unused.pk, name="Unused Cast", position=0))

                    grp_empty_pre = CharacterGroupModel(backup_id=bid)
                    session.add(grp_empty_pre)
                    session.flush()
                    session.add(GroupNameModel(group_pk=grp_empty_pre.pk, name="Already Empty Cast", position=0))

                    ch_cat = ChannelModel(
                        backup_id=bid,
                        discord_id="1001",
                        type="GuildCategory",
                        name="RP",
                        position=1,
                        path="1001",
                    )
                    session.add(ch_cat)
                    session.flush()

                    ch_room = ChannelModel(
                        backup_id=bid,
                        discord_id="2001",
                        type="GuildTextChat",
                        parent_pk=ch_cat.pk,
                        name="tavern",
                        position=1,
                        path="2001.json",
                    )
                    session.add(ch_room)
                    session.flush()

                    scene = SceneModel(
                        backup_id=bid,
                        channel_pk=ch_room.pk,
                        category_pk=ch_cat.pk,
                        kind=SceneKind.SCENE.value,
                        status=SceneStatus.CLOSED.value,
                        start_message_id="5001",
                        end_message_id="5005",
                        message_count=2,
                        start_at=now_utc,
                        end_at=now_utc,
                        start_author_id="1",
                        end_author_id="1",
                    )
                    session.add(scene)
                    session.flush()

                    def add_char(cid: int, names, parent_pk=None, version_type=None, writer_pk=None, group_pk=None):
                        cm = CharacterModel(
                            backup_id=bid,
                            char_id=cid,
                            parent_pk=parent_pk,
                            version_type=version_type,
                            writer_pk=writer_pk,
                            group_pk=group_pk,
                            origin="canon",
                            activity="active",
                        )
                        session.add(cm)
                        session.flush()
                        for pos, nm in enumerate(names):
                            session.add(CharacterNameModel(character_pk=cm.pk, name=nm, position=pos))
                        return cm

                    c_skel = add_char(1, ["SkeletonHero", "SkelAlias"], writer_pk=writer.pk, group_pk=grp.pk)
                    c_part = add_char(2, ["ParticipantChar"], group_pk=grp.pk)
                    session.add(SceneParticipantModel(scene_pk=scene.pk, character_pk=c_part.pk, position=0, message_count=1))
                    add_char(3, ["OverrideIdChar"])
                    add_char(4, ["OverrideNameChar", "ONameAlias"])
                    add_char(5, ["IssueRefChar"])
                    c_unused_parent = add_char(6, ["UnusedParent"])
                    add_char(7, ["SurvivingChild", "ChildAlias"], parent_pk=c_unused_parent.pk, version_type="alter_ego", writer_pk=writer.pk)
                    c_gp_unused = add_char(8, ["UnusedGrandparent"])
                    c_p_surv = add_char(9, ["SurvivingMidParent"], parent_pk=c_gp_unused.pk, version_type="alter_ego")
                    add_char(10, ["SurvivingGrandchild"], parent_pk=c_p_surv.pk, version_type="npc")
                    c_gp2 = add_char(11, ["UnusedGP2"])
                    c_p2 = add_char(12, ["UnusedP2"], parent_pk=c_gp2.pk, version_type="alter_ego")
                    add_char(13, ["SurvivingLeaf"], parent_pk=c_p2.pk, version_type="familiar")
                    c_gp3 = add_char(14, ["SurvivingGP3"])
                    c_p3 = add_char(15, ["UnusedP3"], parent_pk=c_gp3.pk, version_type="alter_ego")
                    add_char(16, ["SurvivingChildOfUnusedP3"], parent_pk=c_p3.pk, version_type="npc")
                    add_char(17, ["HumanCollisionName"], group_pk=grp_unused.pk)
                    add_char(18, ["UnusedChildOfSurviving"], parent_pk=c_skel.pk, version_type="npc")
                    add_char(19, ["OverrideBothIdsChar"])
                    add_char(20, ["OverridePlainStringChar", "PlainStringAlias"])
                    add_char(21, ["OverrideRawJsonChar"])
                    add_char(22, ["BotAuthorFlagChar"])
                    add_char(23, ["SceneStartOnlyChar"])
                    add_char(24, ["SceneEndOnlyChar"])
                    add_char(25, ["IssueNextOnlyChar"])
                    add_char(26, ["OverrideUserIdAndNameChar"])
                    add_char(27, ["RawJsonIdChar"])

                    scene_boundaries = SceneModel(
                        backup_id=bid,
                        channel_pk=ch_room.pk,
                        category_pk=ch_cat.pk,
                        kind=SceneKind.SCENE.value,
                        status=SceneStatus.CLOSED.value,
                        start_message_id="5010",
                        end_message_id="5015",
                        message_count=2,
                        start_at=now_utc,
                        end_at=now_utc,
                        start_author_id="23",
                        end_author_id="24",
                    )
                    session.add(scene_boundaries)
                    session.flush()

                    session.add(
                        FlaggedMessageModel(
                            backup_id=bid,
                            message_id="6001",
                            channel_pk=ch_room.pk,
                            kind=FlaggedKind.FAILED_TUPPER.value,
                            content="resolved override by id",
                            author={"id": "999888777666555444", "name": "HumanCollisionName", "isBot": False},
                            flagged_at=now_utc,
                            resolution=FlaggedResolution.OVERRIDE.value,
                            override_author={"id": "3", "name": "OverrideIdChar", "isBot": True},
                            resolved_at=now_utc,
                        )
                    )
                    session.add(
                        FlaggedMessageModel(
                            backup_id=bid,
                            message_id="6002",
                            channel_pk=ch_room.pk,
                            kind=FlaggedKind.MANUAL.value,
                            content="manual override by name",
                            author={"id": "999888777666555444", "name": "HumanCollisionName", "isBot": False},
                            flagged_at=now_utc,
                            override_author={"name": "ONameAlias"},
                        )
                    )
                    session.add(
                        FlaggedMessageModel(
                            backup_id=bid,
                            message_id="6003",
                            channel_pk=ch_room.pk,
                            kind=FlaggedKind.FAILED_TUPPER.value,
                            content="override with both user id and char_id",
                            author={"id": "999888777666555444", "name": "HumanCollisionName", "isBot": False},
                            flagged_at=now_utc,
                            resolution=FlaggedResolution.OVERRIDE.value,
                            override_author={
                                "char_id": 19,
                                "id": "999999999999999999",
                                "name": "HumanCollisionName",
                                "isBot": False,
                            },
                            resolved_at=now_utc,
                        )
                    )
                    session.add(
                        FlaggedMessageModel(
                            backup_id=bid,
                            message_id="6004",
                            channel_pk=ch_room.pk,
                            kind=FlaggedKind.MANUAL.value,
                            content="override as plain string",
                            author={"id": "999888777666555444", "name": "HumanCollisionName", "isBot": False},
                            flagged_at=now_utc,
                            override_author="PlainStringAlias",
                        )
                    )
                    session.add(
                        FlaggedMessageModel(
                            backup_id=bid,
                            message_id="6005",
                            channel_pk=ch_room.pk,
                            kind=FlaggedKind.MANUAL.value,
                            content="override as raw json string char_id",
                            author={"id": "999888777666555444", "name": "HumanCollisionName", "isBot": False},
                            flagged_at=now_utc,
                            override_author=json.dumps({"char_id": 21, "name": "OverrideRawJsonChar"}),
                        )
                    )
                    session.add(
                        FlaggedMessageModel(
                            backup_id=bid,
                            message_id="6006",
                            channel_pk=ch_room.pk,
                            kind=FlaggedKind.FAILED_TUPPER.value,
                            content="bot author name reference",
                            author={"id": "888777666555444333", "name": "BotAuthorFlagChar", "isBot": True},
                            flagged_at=now_utc,
                        )
                    )
                    session.add(
                        FlaggedMessageModel(
                            backup_id=bid,
                            message_id="6007",
                            channel_pk=ch_room.pk,
                            kind=FlaggedKind.MANUAL.value,
                            content="override with non-bot user id and name",
                            author={"id": "999888777666555444", "name": "HumanCollisionName", "isBot": False},
                            flagged_at=now_utc,
                            override_author={
                                "id": "999999999999999999",
                                "name": "OverrideUserIdAndNameChar",
                                "isBot": False,
                            },
                        )
                    )
                    session.add(
                        FlaggedMessageModel(
                            backup_id=bid,
                            message_id="6008",
                            channel_pk=ch_room.pk,
                            kind=FlaggedKind.MANUAL.value,
                            content="override as raw json string id",
                            author={"id": "999888777666555444", "name": "HumanCollisionName", "isBot": False},
                            flagged_at=now_utc,
                            override_author=json.dumps({"id": "27", "name": "UnmatchedAlias"}),
                        )
                    )
                    session.add(
                        SceneIssueModel(
                            backup_id=bid,
                            scene_pk=scene.pk,
                            kind=IssueKind.SOFT_BOUNDARY.value,
                            reason=IssueReason.ROSTER_CHANGE.value,
                            candidate_message_id="5003",
                            previous_chars=[5],
                            next_chars=[1],
                            created_at=now_utc,
                        )
                    )
                    session.add(
                        SceneIssueModel(
                            backup_id=bid,
                            scene_pk=scene_boundaries.pk,
                            kind=IssueKind.SOFT_BOUNDARY.value,
                            reason=IssueReason.ROSTER_CHANGE.value,
                            candidate_message_id="5012",
                            previous_chars=None,
                            next_chars=[25],
                            created_at=now_utc,
                        )
                    )
                    session.commit()

                with skeleton_db_session(backup_id=bid, backup_path=b_path) as sk_s:
                    for idx, cid in enumerate((1, 7, 9, 10, 13, 14, 16), start=1):
                        sk_s.add(
                            MessageSkeletonModel(
                                channel_discord_id=2001,
                                message_id=7000 + idx,
                                author_id=cid,
                                timestamp_unix=1700000000 + idx,
                                flags=int(SkeletonFlags.IS_DEFAULT | SkeletonFlags.IS_TUPPER),
                            )
                        )
                    sk_s.commit()

                res = character_service.prune_unused_characters(bid, b_path)
                self.assertEqual(res["pruned_characters"], 7)
                self.assertEqual(res["pruned_groups"], 2)
                self.assertEqual(set(res["pruned_group_names"]), {"Unused Cast", "Already Empty Cast"})
                self.assertEqual(res["unnested_children"], 4)
                self.assertEqual(res["preserved_characters"], 20)
                self.assertEqual(
                    set(res["unnested_names"]),
                    {"SurvivingChild", "SurvivingMidParent", "SurvivingLeaf", "SurvivingChildOfUnusedP3"},
                )

                with db_session(backup_id=bid, backup_path=b_path) as session:
                    chars = session.query(CharacterModel).filter_by(backup_id=bid).all()
                    by_cid = {c.char_id: c for c in chars}
                    self.assertEqual(
                        set(by_cid.keys()),
                        {1, 2, 3, 4, 5, 7, 9, 10, 13, 14, 16, 19, 20, 21, 22, 23, 24, 25, 26, 27},
                    )
                    self.assertEqual([n.name for n in sorted(by_cid[1].names, key=lambda x: x.position)], ["SkeletonHero", "SkelAlias"])
                    self.assertIsNotNone(by_cid[1].writer_pk)
                    self.assertIsNotNone(by_cid[1].group_pk)
                    self.assertIsNotNone(by_cid[2].group_pk)
                    self.assertEqual(session.query(CharacterGroupModel).filter_by(backup_id=bid).count(), 1)
                    self.assertEqual(session.query(GroupNameModel).count(), 1)
                    self.assertEqual(session.query(WriterModel).filter_by(backup_id=bid).count(), 1)

                    for unnested_cid in (7, 9, 13, 16):
                        self.assertIsNone(by_cid[unnested_cid].parent_pk)
                        self.assertIsNone(by_cid[unnested_cid].version_type)
                    self.assertEqual([n.name for n in sorted(by_cid[7].names, key=lambda x: x.position)], ["SurvivingChild", "ChildAlias"])
                    self.assertIsNotNone(by_cid[7].writer_pk)
                    self.assertEqual(by_cid[10].parent_pk, by_cid[9].pk)
                    self.assertEqual(by_cid[10].version_type, "npc")

                snap_file = b_dir / "Info" / "character_list.json"
                self.assertTrue(snap_file.is_file())
                snap_data = json.loads(snap_file.read_text(encoding="utf-8"))
                snap_cids = {c["char_id"] for c in snap_data.get("characters", [])}
                for top_cid in (1, 2, 3, 4, 5, 7, 9, 13, 14, 16, 19, 20, 21, 22, 23, 24, 25, 26, 27):
                    self.assertIn(top_cid, snap_cids)
                for pruned_cid in (6, 8, 11, 12, 15, 17, 18):
                    self.assertNotIn(pruned_cid, snap_cids)

                # Isolated boolean-trap check: stray True must NOT falsely preserve char_id=1
                bid_bool = "660000109"
                b_bool_dir = self._create_backup(tmp_dir, bid_bool, debug_files=True)
                b_bool_path = b_bool_dir.as_posix()
                with db_session(backup_id=bid_bool, backup_path=b_bool_path) as b_sess:
                    c_bool_target = CharacterModel(backup_id=bid_bool, char_id=1, origin="canon", activity="active")
                    c_bool_keep = CharacterModel(backup_id=bid_bool, char_id=2, origin="canon", activity="active")
                    b_sess.add_all([c_bool_target, c_bool_keep])
                    b_sess.flush()
                    b_sess.add(CharacterNameModel(character_pk=c_bool_target.pk, name="BoolTrapOne", position=0))
                    b_sess.add(CharacterNameModel(character_pk=c_bool_keep.pk, name="KeptCharTwo", position=0))
                    b_sess.add(
                        FlaggedMessageModel(
                            backup_id=bid_bool,
                            message_id="9001",
                            kind=FlaggedKind.MANUAL.value,
                            content="stray bool author/override",
                            author=True,
                            override_author=True,
                            flagged_at=now_utc,
                        )
                    )
                    b_sess.add(
                        FlaggedMessageModel(
                            backup_id=bid_bool,
                            message_id="9002",
                            kind=FlaggedKind.MANUAL.value,
                            content="stray bool dict char_id/id",
                            author={"id": True, "isBot": False},
                            override_author={"char_id": True, "id": True},
                            flagged_at=now_utc,
                        )
                    )
                    b_sess.add(
                        SceneIssueModel(
                            backup_id=bid_bool,
                            kind=IssueKind.SOFT_BOUNDARY.value,
                            reason=IssueReason.ROSTER_CHANGE.value,
                            candidate_message_id="9003",
                            previous_chars=[True],
                            next_chars=[True, 2],
                            created_at=now_utc,
                        )
                    )
                    b_sess.commit()

                res_bool = character_service.prune_unused_characters(bid_bool, b_bool_path)
                self.assertEqual(res_bool["pruned_characters"], 1)
                self.assertEqual(res_bool["preserved_characters"], 1)
                with db_session(backup_id=bid_bool, backup_path=b_bool_path) as b_sess:
                    rem_cids = {c.char_id for c in b_sess.query(CharacterModel).filter_by(backup_id=bid_bool).all()}
                    self.assertEqual(rem_cids, {2})
            finally:
                close_all_engines()

    def test_manual_issue_and_flagged_single_and_bulk_delete_validation(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            try:
                bid = "660000102"
                other_bid = "660000103"
                b_dir = self._create_backup(tmp_dir, bid, debug_files=True)
                other_dir = self._create_backup(tmp_dir, other_bid, debug_files=False)
                b_path = b_dir.as_posix()
                now_utc = datetime.now(timezone.utc)

                with db_session(backup_id=bid, backup_path=b_path) as session:
                    iss_manual_kind = SceneIssueModel(backup_id=bid, kind="manual", reason="manual", candidate_message_id="1001", created_at=now_utc)
                    iss_manual_reopened = SceneIssueModel(backup_id=bid, kind=IssueKind.SOFT_BOUNDARY.value, reason=IssueReason.MANUAL.value, candidate_message_id="1002", created_at=now_utc)
                    iss_manual_resolved = SceneIssueModel(backup_id=bid, kind=IssueKind.SOFT_BOUNDARY.value, reason=IssueReason.MANUAL.value, candidate_message_id="1003", created_at=now_utc, resolved_at=now_utc, resolution=IssueResolution.SPLIT.value)
                    iss_normalized_merged = SceneIssueModel(backup_id=bid, kind=IssueKind.AUTO_SPLIT.value, reason=IssueReason.MANUAL.value, candidate_message_id="1004", created_at=now_utc, resolved_at=now_utc, resolution=IssueResolution.MERGED.value)
                    iss_auto_unres = SceneIssueModel(backup_id=bid, kind=IssueKind.AUTO_SPLIT.value, reason=IssueReason.SEPARATE_ROSTER.value, candidate_message_id="1005", created_at=now_utc)
                    iss_auto_res = SceneIssueModel(backup_id=bid, kind=IssueKind.SOFT_BOUNDARY.value, reason=IssueReason.INACTIVITY_GAP.value, candidate_message_id="1006", created_at=now_utc, resolved_at=now_utc, resolution=IssueResolution.MERGED.value)
                    session.add_all([iss_manual_kind, iss_manual_reopened, iss_manual_resolved, iss_normalized_merged, iss_auto_unres, iss_auto_res])

                    fm_manual_1 = FlaggedMessageModel(backup_id=bid, message_id="800000000000000001", kind=FlaggedKind.MANUAL.value, content="Manual 1", author={"id": "555", "name": "User"}, flagged_at=now_utc)
                    fm_manual_2 = FlaggedMessageModel(backup_id=bid, message_id="800000000000000002", kind=FlaggedKind.MANUAL.value, content="Manual 2", author={"id": "555", "name": "User"}, flagged_at=now_utc)
                    fm_manual_resolved = FlaggedMessageModel(backup_id=bid, message_id="800000000000000003", kind=FlaggedKind.MANUAL.value, content="Manual resolved", author={"id": "555", "name": "User"}, flagged_at=now_utc, resolution=FlaggedResolution.KEPT.value, resolved_at=now_utc)
                    fm_auto_unres = FlaggedMessageModel(backup_id=bid, message_id="800000000000000004", kind=FlaggedKind.FAILED_TUPPER.value, content="Auto unres", author={"id": "555", "name": "User"}, flagged_at=now_utc)
                    fm_auto_res = FlaggedMessageModel(backup_id=bid, message_id="800000000000000005", kind=FlaggedKind.OOC_BOUNDARY.value, content="Auto res", author={"id": "555", "name": "User"}, flagged_at=now_utc, resolution=FlaggedResolution.IGNORED.value, resolved_at=now_utc)
                    session.add_all([fm_manual_1, fm_manual_2, fm_manual_resolved, fm_auto_unres, fm_auto_res])
                    session.commit()

                    pk_manual_kind = iss_manual_kind.pk
                    pk_manual_reopened = iss_manual_reopened.pk
                    pk_manual_resolved = iss_manual_resolved.pk
                    pk_normalized_merged = iss_normalized_merged.pk
                    pk_auto_unres = iss_auto_unres.pk
                    pk_fm_manual_2 = fm_manual_2.pk

                with db_session(backup_id=other_bid, backup_path=other_dir.as_posix()) as o_sess:
                    o_iss = SceneIssueModel(pk=999, backup_id=other_bid, kind="manual", reason="manual", candidate_message_id="9999", created_at=now_utc)
                    o_fm = FlaggedMessageModel(backup_id=other_bid, message_id="800000000000000999", kind=FlaggedKind.MANUAL.value, content="Other backup", author={"id": "555", "name": "User"}, flagged_at=now_utc)
                    o_sess.add_all([o_iss, o_fm])
                    o_sess.commit()
                    other_iss_pk = o_iss.pk

                with db_session(backup_id=bid, backup_path=b_path) as session:
                    session.add(BackupModel(backup_id="660000199", backup_name="SameDbOther"))
                    session.flush()
                    session.add(SceneIssueModel(pk=888, backup_id="660000199", kind="manual", reason="manual", candidate_message_id="8888", created_at=now_utc))
                    session.add(FlaggedMessageModel(backup_id="660000199", message_id="800000000000000888", kind=FlaggedKind.MANUAL.value, content="Shared DB other", author={"id": "555", "name": "User"}, flagged_at=now_utc))
                    session.commit()

                with self.assertRaises(exc_mod.ValidationError):
                    curation_service.delete_manual_scene_issue(bid, pk_auto_unres, b_path)
                with self.assertRaises(exc_mod.ValidationError):
                    curation_service.delete_manual_scene_issue(bid, pk_manual_resolved, b_path)
                with self.assertRaises(exc_mod.ValidationError):
                    curation_service.delete_manual_scene_issue(bid, pk_normalized_merged, b_path)
                with self.assertRaises(exc_mod.NotFoundError):
                    curation_service.delete_manual_scene_issue(bid, other_iss_pk, b_path)
                with self.assertRaises(exc_mod.NotFoundError):
                    curation_service.delete_manual_scene_issue(bid, 888, b_path)

                with self.assertRaises(exc_mod.ValidationError):
                    curation_service.delete_manual_flagged_message(bid, "800000000000000004", b_path)
                with self.assertRaises(exc_mod.ValidationError):
                    curation_service.delete_manual_flagged_message(bid, "800000000000000003", b_path)
                with self.assertRaises(exc_mod.NotFoundError):
                    curation_service.delete_manual_flagged_message(bid, "800000000000000999", b_path)
                with self.assertRaises(exc_mod.NotFoundError):
                    curation_service.delete_manual_flagged_message(bid, "800000000000000888", b_path)

                del_iss = curation_service.delete_manual_scene_issue(bid, pk_manual_kind, b_path)
                self.assertTrue(del_iss["deleted"])
                self.assertEqual(del_iss["issue_id"], pk_manual_kind)

                del_fm = curation_service.delete_manual_flagged_message(bid, "800000000000000001", b_path)
                self.assertTrue(del_fm["deleted"])
                self.assertEqual(del_fm["message_id"], "800000000000000001")

                bad_json = json.loads((b_dir / "Info" / "bad_messages.json").read_text(encoding="utf-8"))
                self.assertNotIn("800000000000000001", bad_json)
                self.assertIn("800000000000000002", bad_json)
                self.assertIn("800000000000000004", bad_json)

                del_fm_by_pk = curation_service.delete_manual_flagged_message(bid, pk_fm_manual_2, b_path)
                self.assertTrue(del_fm_by_pk["deleted"])
                self.assertEqual(del_fm_by_pk["message_id"], "800000000000000002")

                with db_session(backup_id=bid, backup_path=b_path) as session:
                    session.add(FlaggedMessageModel(backup_id=bid, message_id="800000000000000010", kind=FlaggedKind.MANUAL.value, content="Bulk 1", author={"id": "555", "name": "User"}, flagged_at=now_utc))
                    session.add(FlaggedMessageModel(backup_id=bid, message_id="800000000000000011", kind=FlaggedKind.MANUAL.value, content="Bulk 2", author={"id": "555", "name": "User"}, flagged_at=now_utc))
                    session.commit()

                bulk_iss = curation_service.clear_unresolved_manual_scene_issues(bid, b_path)
                self.assertEqual(bulk_iss, {"deleted": 1})

                bulk_fm = curation_service.clear_unresolved_manual_flagged_messages(bid, b_path)
                self.assertEqual(bulk_fm, {"deleted": 2})

                with db_session(backup_id=bid, backup_path=b_path) as session:
                    rem_iss_mids = {r.candidate_message_id for r in session.query(SceneIssueModel).filter_by(backup_id=bid).all()}
                    self.assertEqual(rem_iss_mids, {"1003", "1004", "1005", "1006"})
                    self.assertIsNone(session.query(SceneIssueModel).filter_by(pk=pk_manual_reopened).first())

                    rem_fm_mids = {r.message_id for r in session.query(FlaggedMessageModel).filter_by(backup_id=bid).all()}
                    self.assertEqual(rem_fm_mids, {"800000000000000003", "800000000000000004", "800000000000000005"})
                    self.assertEqual(session.query(SceneIssueModel).filter_by(backup_id="660000199").count(), 1)
                    self.assertEqual(session.query(FlaggedMessageModel).filter_by(backup_id="660000199").count(), 1)

                with db_session(backup_id=other_bid, backup_path=other_dir.as_posix()) as o_sess:
                    self.assertEqual(o_sess.query(SceneIssueModel).filter_by(backup_id=other_bid).count(), 1)
                    self.assertEqual(o_sess.query(FlaggedMessageModel).filter_by(backup_id=other_bid).count(), 1)
            finally:
                close_all_engines()


@skip_in_production_or_missing_fixture()
class TestSyncLockGuards(unittest.TestCase):
    """Tests check_not_syncing blocks mutations while allowing read-only queries."""

    TEST_BACKUP_ID = FIXTURE_TEST_BACKUP_ID

    def setUp(self):
        reset_test_backup()
        close_all_engines()
        SceneManager.clear_cache()
        from tests.seed_test_backup import seed_test_backup
        seed_test_backup(self.TEST_BACKUP_ID)

    def tearDown(self):
        SceneManager.clear_cache()
        close_all_engines()
        reset_test_backup()

    def test_check_not_syncing_blocks_mutations_but_allows_reads(self):
        from fastapi import HTTPException

        base_path = t.get_backup_path(self.TEST_BACKUP_ID)
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            backup = session.query(BackupModel).filter_by(backup_id=self.TEST_BACKUP_ID).one()
            backup.sync_status = "syncing"
            scene = session.query(SceneModel).filter_by(backup_id=self.TEST_BACKUP_ID).first()
            issue = session.query(SceneIssueModel).filter_by(backup_id=self.TEST_BACKUP_ID).first()
            fm = session.query(FlaggedMessageModel).filter_by(backup_id=self.TEST_BACKUP_ID).first()
            scene_id = str(scene.pk)
            issue_id = issue.pk
            fm_mid = str(fm.message_id)
            session.commit()

        # Read-only merge-neighbors and scene queries MUST succeed while sync_status == 'syncing'
        neighbors = server.get_scene_merge_neighbors(self.TEST_BACKUP_ID, scene_id)
        self.assertEqual(neighbors["status"], "success")
        scenes_page = server.get_scenes(self.TEST_BACKUP_ID)
        self.assertGreater(scenes_page["total_items"], 0)
        self.assertIn("channel_is_deleted", scenes_page["scenes"][0])

        issues_page = server.get_scene_issues(self.TEST_BACKUP_ID, status="all")
        self.assertGreater(issues_page["total_items"], 0)
        self.assertIn("channel_is_deleted", issues_page["issues"][0])
        self.assertIn("candidate_is_deleted", issues_page["issues"][0])
        self.assertIn("is_deleted", issues_page["issues"][0])

        fm_page = server.get_flagged_messages(self.TEST_BACKUP_ID, status="all")
        self.assertGreater(fm_page["total_items"], 0)
        self.assertIn("channel_is_deleted", fm_page["messages"][0])
        self.assertIn("message_is_deleted", fm_page["messages"][0])

        # Mutating curation endpoints MUST return 409 while sync_status == 'syncing'
        mutating_calls = [
            lambda: server.update_scene(self.TEST_BACKUP_ID, scene_id, server.UpdateSceneMetadataRequest(custom_name="Blocked")),
            lambda: server.merge_scene(self.TEST_BACKUP_ID, scene_id, server.MergeSceneRequest(direction="next")),
            lambda: server.resolve_scene_issue(self.TEST_BACKUP_ID, issue_id, server.ResolveIssueRequest(resolution="split")),
            lambda: server.reopen_scene_issue(self.TEST_BACKUP_ID, issue_id),
            lambda: server.create_manual_scene_split(self.TEST_BACKUP_ID, server.ManualSplitRequest(discord_link="https://discord.com/channels/1/2/3")),
            lambda: server.add_manual_flagged_message(self.TEST_BACKUP_ID, server.ManualFlaggedMessageRequest(discord_link="https://discord.com/channels/1/2/3")),
            lambda: server.resolve_flagged_message(self.TEST_BACKUP_ID, fm_mid, server.ResolveFlaggedMessageRequest(resolution="kept")),
            lambda: server.reopen_flagged_message(self.TEST_BACKUP_ID, fm_mid),
        ]
        for call in mutating_calls:
            with self.assertRaises(HTTPException) as ctx:
                call()
            self.assertEqual(ctx.exception.status_code, 409)

        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            backup = session.query(BackupModel).filter_by(backup_id=self.TEST_BACKUP_ID).one()
            backup.sync_status = "idle"
            session.commit()


class TestMaintenanceRbacAndAudit(unittest.TestCase):
    """Tests RBAC boundaries and audit recording for maintenance and single manual delete routes."""

    ROLE_ADMIN_ID = "100000000000000001"
    ROLE_CURATOR_ID = "100000000000000002"
    ROLE_PARTICIPANT_ID = "100000000000000003"
    UID_ADMIN = "200000000000000001"
    UID_CURATOR = "200000000000000002"
    UID_PARTICIPANT = "200000000000000003"
    UID_VIEWER = "200000000000000005"
    TEST_BACKUP_ID = "9900112255"
    TEST_GUILD_ID = "880011223344556699"

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.data_root = Path(self._tmpdir.name)
        self.backups_dir = self.data_root / "Backups"
        self.backup_dir = self.backups_dir / "MaintenanceAuditBackup"
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        (self.data_root / "out").mkdir(parents=True, exist_ok=True)

        self.index_entries = [
            {
                "backup_id": self.TEST_BACKUP_ID,
                "backup_name": "MaintenanceAuditBackup",
                "server_id": self.TEST_GUILD_ID,
                "server_name": "Audit Test Guild",
                "path": "Backups/MaintenanceAuditBackup",
            }
        ]
        (self.backups_dir / "backups_index.json").write_text(json.dumps(self.index_entries), encoding="utf-8")

        init_db(engine_or_backup_id=self.TEST_BACKUP_ID, backup_path=self.backup_dir.as_posix())
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=self.backup_dir.as_posix()) as session:
            session.add(
                BackupModel(
                    backup_id=self.TEST_BACKUP_ID,
                    backup_name="MaintenanceAuditBackup",
                    server_id=self.TEST_GUILD_ID,
                    server_name="Audit Test Guild",
                )
            )
            c1 = CharacterModel(char_id=101, backup_id=self.TEST_BACKUP_ID, version_type="canon")
            session.add(c1)
            session.flush()
            session.add(CharacterNameModel(character_pk=c1.pk, name="UnusedChar", position=0))

        rbac.save_backup_rbac_config(
            self.backup_dir.as_posix(),
            {
                "adminRoleIds": [self.ROLE_ADMIN_ID],
                "curatorRoleIds": [self.ROLE_CURATOR_ID],
                "participantRoleIds": [self.ROLE_PARTICIPANT_ID],
                "restrictedUserIds": [],
                "blockedUserIds": [],
            },
            guild_id=self.TEST_GUILD_ID,
        )

        self.member_roles_map = {
            self.UID_ADMIN: {self.ROLE_ADMIN_ID},
            self.UID_CURATOR: {self.ROLE_CURATOR_ID},
            self.UID_PARTICIPANT: {self.ROLE_PARTICIPANT_ID},
            self.UID_VIEWER: set(),
        }

        server.clear_bot_guilds_cache()
        server.clear_revoked_jtis()
        rbac.clear_rbac_caches()
        audit_service.clear_prune_throttle()

        self.env_patcher = patch.dict(
            os.environ,
            {
                "SOCRATES_ENV": "development",
                "JWT_SECRET": STRONG_TEST_SECRET,
                "DISCORD_TOKEN": "fake-bot-token",
            },
            clear=False,
        )
        self.env_patcher.start()

        self.patches = [
            patch.object(server, "get_data_root", return_value=self.data_root.as_posix()),
            patch.object(t, "get_backups_index", side_effect=lambda: list(self.index_entries)),
            patch.object(server, "_get_effective_bot_guilds", return_value={self.TEST_GUILD_ID}),
            patch.object(
                rbac,
                "fetch_guild_member_roles",
                side_effect=lambda gid, uid, tok: self.member_roles_map.get(str(uid), set()),
            ),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.env_patcher.stop()
        SceneManager.clear_cache()
        close_all_engines()
        server.clear_bot_guilds_cache()
        server.clear_revoked_jtis()
        rbac.clear_rbac_caches()
        audit_service.clear_prune_throttle()
        self._tmpdir.cleanup()

    def test_maintenance_and_manual_delete_rbac_and_audit(self):
        client = make_test_client(server.app)
        now_utc = datetime.now(timezone.utc)

        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=self.backup_dir.as_posix()) as session:
            iss_1 = SceneIssueModel(
                backup_id=self.TEST_BACKUP_ID,
                kind="manual",
                reason="manual",
                candidate_message_id="77001",
                created_at=now_utc,
            )
            iss_2 = SceneIssueModel(
                backup_id=self.TEST_BACKUP_ID,
                kind="manual",
                reason="manual",
                candidate_message_id="77002",
                created_at=now_utc,
            )
            fm_1 = FlaggedMessageModel(
                backup_id=self.TEST_BACKUP_ID,
                message_id="880000000000077001",
                kind=FlaggedKind.MANUAL.value,
                content="Manual flagged 1",
                author={"id": self.UID_PARTICIPANT, "name": "Part"},
                flagged_at=now_utc,
            )
            fm_2 = FlaggedMessageModel(
                backup_id=self.TEST_BACKUP_ID,
                message_id="880000000000077002",
                kind=FlaggedKind.MANUAL.value,
                content="Manual flagged 2",
                author={"id": self.UID_PARTICIPANT, "name": "Part"},
                flagged_at=now_utc,
            )
            session.add_all([iss_1, iss_2, fm_1, fm_2])
            session.commit()
            iss1_pk, iss2_pk = iss_1.pk, iss_2.pk

        # 1. Viewer & Participant rejected (403) on ALL 5 maintenance/manual-delete endpoints
        for uid, jti, csrf in (
            (self.UID_VIEWER, "j-v6", "c-v6"),
            (self.UID_PARTICIPANT, "j-p6", "c-p6"),
        ):
            client.cookies.clear()
            client.cookies.update(session_cookie(uid, guilds=[{"id": self.TEST_GUILD_ID}], jti=jti, csrf=csrf))
            hdr = {"X-CSRF-Token": csrf}
            self.assertEqual(client.delete(f"/api/codices/{self.TEST_BACKUP_ID}/scene-issues/{iss1_pk}", headers=hdr).status_code, 403)
            self.assertEqual(client.delete(f"/api/codices/{self.TEST_BACKUP_ID}/flagged-messages/880000000000077001", headers=hdr).status_code, 403)
            self.assertEqual(client.post(f"/api/codices/{self.TEST_BACKUP_ID}/maintenance/prune-unused-characters", headers=hdr).status_code, 403)
            self.assertEqual(client.post(f"/api/codices/{self.TEST_BACKUP_ID}/maintenance/clear-unresolved-manual-issues", headers=hdr).status_code, 403)
            self.assertEqual(client.post(f"/api/codices/{self.TEST_BACKUP_ID}/maintenance/clear-unresolved-manual-flagged", headers=hdr).status_code, 403)

        # 2. Curator allowed (200) on single DELETEs, rejected (403) on /maintenance/* endpoints
        client.cookies.clear()
        client.cookies.update(session_cookie(self.UID_CURATOR, guilds=[{"id": self.TEST_GUILD_ID}], jti="j-c6", csrf="c-c6"))
        hdr_cur = {"X-CSRF-Token": "c-c6"}
        self.assertEqual(client.post(f"/api/codices/{self.TEST_BACKUP_ID}/maintenance/prune-unused-characters", headers=hdr_cur).status_code, 403)
        self.assertEqual(client.post(f"/api/codices/{self.TEST_BACKUP_ID}/maintenance/clear-unresolved-manual-issues", headers=hdr_cur).status_code, 403)
        self.assertEqual(client.post(f"/api/codices/{self.TEST_BACKUP_ID}/maintenance/clear-unresolved-manual-flagged", headers=hdr_cur).status_code, 403)

        r_cur_iss = client.delete(f"/api/codices/{self.TEST_BACKUP_ID}/scene-issues/{iss1_pk}", headers=hdr_cur)
        self.assertEqual(r_cur_iss.status_code, 200)
        r_cur_fm = client.delete(f"/api/codices/{self.TEST_BACKUP_ID}/flagged-messages/880000000000077001", headers=hdr_cur)
        self.assertEqual(r_cur_fm.status_code, 200)

        # 3. ServerAdmin allowed (200) on /maintenance/* and single DELETEs
        client.cookies.clear()
        client.cookies.update(session_cookie(self.UID_ADMIN, guilds=[{"id": self.TEST_GUILD_ID}], jti="j-a6", csrf="c-a6"))
        hdr_adm = {"X-CSRF-Token": "c-a6"}
        r_clr_iss = client.post(f"/api/codices/{self.TEST_BACKUP_ID}/maintenance/clear-unresolved-manual-issues", headers=hdr_adm)
        self.assertEqual(r_clr_iss.status_code, 200)
        self.assertEqual(r_clr_iss.json(), {"deleted": 1})

        r_clr_fm = client.post(f"/api/codices/{self.TEST_BACKUP_ID}/maintenance/clear-unresolved-manual-flagged", headers=hdr_adm)
        self.assertEqual(r_clr_fm.status_code, 200)
        self.assertEqual(r_clr_fm.json(), {"deleted": 1})

        r_prune = client.post(f"/api/codices/{self.TEST_BACKUP_ID}/maintenance/prune-unused-characters", headers=hdr_adm)
        self.assertEqual(r_prune.status_code, 200)
        self.assertEqual(r_prune.json()["pruned_characters"], 1)

        # Verify audit log recorded denials + all 5 maintenance/manual-delete actions
        with audit_db_session(self.backup_dir.as_posix()) as a_sess:
            actions = {row.action for row in a_sess.query(AuditLog).all()}
            self.assertIn("rbac.denied", actions)
            self.assertIn("scene_issue.delete", actions)
            self.assertIn("flagged_message.delete", actions)
            self.assertIn("scene_issue.clear_unresolved_manual", actions)
            self.assertIn("flagged_message.clear_unresolved_manual", actions)
            self.assertIn("character.prune_unused", actions)

            del_row = a_sess.query(AuditLog).filter_by(action="scene_issue.delete", target_id=str(iss1_pk)).one()
            self.assertEqual(json.loads(del_row.before_json)["candidate_message_id"], "77001")
            self.assertTrue(json.loads(del_row.after_json)["deleted"])
            with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=self.backup_dir.as_posix()) as sess_chk:
                self.assertIsNone(sess_chk.query(SceneIssueModel).filter_by(pk=iss2_pk).first())


if __name__ == "__main__":
    unittest.main()
