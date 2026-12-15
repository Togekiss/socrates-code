import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock

# Ensure src and project root are in sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
for p in (SRC_DIR.as_posix(), PROJECT_ROOT.as_posix()):
    if p not in sys.path:
        sys.path.insert(0, p)

from tests.fixture_constants import (
    BASE_EVENTS_COUNT,
    BASE_EVENT_SEGMENTS_COUNT,
    CAT_RP_BAR_ID,
    CH_DORM_CHAT_ID,
    CH_PUB_COUNTER_ID,
    CH_PUB_COUNTER_NAME,
    PUB_COUNTER_FIRST_MSG_ID,
    PUB_COUNTER_MANUAL_FLAGGED_MSG_ID,
    PUB_COUNTER_MANUAL_ISSUE_CANDIDATE_MSG_ID,
    PUB_COUNTER_OVERRIDE_MSG_ID,
    PUB_TABLES_RESOLVED_SPLIT_CANDIDATE_MSG_ID,
    SAMPLE_CHARACTER_ID,
    SAMPLE_CHARACTER_NAME,
    SAMPLE_WRITER_ALIAS,
    SAMPLE_WRITER_DISCORD_ID,
    SAMPLE_WRITER_DISPLAY_NAME,
    TEST_BACKUP_ID,
    TEST_BACKUP_NAME,
    TEST_SEED_DIR_NAME,
    TEST_SERVER_ID,
)
from tests.test_env import skip_in_production_or_missing_fixture
DATA_ROOT = Path(os.environ.get("SOCRATES_DATA_DIR") or PROJECT_ROOT.as_posix())
from tests.reset_test_backup import reset_test_backup

# pyrefly: ignore [missing-import]
import utils.tricks as t
# pyrefly: ignore [missing-import]
from db.models import (
    ChannelModel,
    CharacterModel,
    FlaggedKind,
    FlaggedMessageModel,
    FlaggedResolution,
    SceneIssueModel,
    SceneModel,
    SeenDiscordUserModel,
    WriterAliasModel,
    WriterModel,
)
# pyrefly: ignore [missing-import]
from db.session import db_session, close_all_engines
# pyrefly: ignore [missing-import]
from db.test_backup_service import seed_test_backup
# pyrefly: ignore [missing-import]
from models import SceneManager
# pyrefly: ignore [missing-import]
from server import (
    AssignCharacterWriterRequest,
    CreateGroupRequest,
    CreateWriterRequest,
    ResolveIssueRequest,
    UpdateWriterRequest,
    accept_all_writer_link_suggestions,
    assign_character_writer,
    create_group,
    create_writer,
    create_writers_from_discord_users,
    delete_group,
    delete_writer,
    get_characters,
    get_curation_summary,
    get_flagged_messages,
    get_my_writer,
    get_scene_issues,
    get_scenes,
    get_seen_discord_users,
    get_writer_link_suggestions,
    get_writers_detailed,
    reopen_scene_issue,
    resolve_scene_issue,
    update_writer,
    get_scene_merge_neighbors,
    merge_scene,
    MergeSceneRequest,
)


@skip_in_production_or_missing_fixture()
class TestWritersCuration(unittest.TestCase):
    """Tests writers management and link suggestions endpoints."""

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

    def test_get_writers_detailed(self):
        writers = get_writers_detailed(TEST_BACKUP_ID)
        self.assertIsInstance(writers, list)
        self.assertGreater(len(writers), 0)

        sample = writers[0]
        for key in ("id", "display_name", "discord_user_id", "aliases", "character_count", "characters"):
            self.assertIn(key, sample)

    def test_writer_crud_roundtrip(self):
        # Create writer on seeded test backup
        new_w = create_writer(
            TEST_BACKUP_ID,
            CreateWriterRequest(
                display_name="TestSuite Author X",
                aliases=["AuthorX", "ax_alias"],
                discord_user_id="999888777666",
            ),
        )
        self.assertIn("id", new_w)
        wid = new_w["id"]

        try:
            # Update writer
            upd_w = update_writer(
                TEST_BACKUP_ID,
                wid,
                UpdateWriterRequest(
                    display_name="TestSuite Author Y",
                    aliases=["AuthorY", "ay_alias"],
                    discord_user_id="999888777555",
                ),
            )
            self.assertEqual(upd_w["display_name"], "TestSuite Author Y")
            self.assertIn("AuthorY", upd_w["aliases"])
            self.assertEqual(upd_w["discord_user_id"], "999888777555")

            # Verify in detailed list
            detailed = get_writers_detailed(TEST_BACKUP_ID)
            matching = [w for w in detailed if w["id"] == wid]
            self.assertEqual(len(matching), 1)
            self.assertEqual(matching[0]["display_name"], "TestSuite Author Y")

            # Omitting discord_user_id leaves existing link intact
            upd_omit = update_writer(
                TEST_BACKUP_ID,
                wid,
                UpdateWriterRequest(display_name="TestSuite Author Z"),
            )
            self.assertEqual(upd_omit["display_name"], "TestSuite Author Z")
            self.assertEqual(upd_omit["discord_user_id"], "999888777555")

            # Explicitly sending null unlinks discord_user_id
            upd_unlink = update_writer(
                TEST_BACKUP_ID,
                wid,
                UpdateWriterRequest.model_validate({"discord_user_id": None}),
            )
            self.assertIsNone(upd_unlink["discord_user_id"])
            detailed_unlinked = get_writers_detailed(TEST_BACKUP_ID)
            matching_unlinked = [w for w in detailed_unlinked if w["id"] == wid]
            self.assertEqual(len(matching_unlinked), 1)
            self.assertIsNone(matching_unlinked[0]["discord_user_id"])
        finally:
            # Delete writer
            del_res = delete_writer(TEST_BACKUP_ID, wid)
            self.assertEqual(del_res["status"], "success")

            # Verify writer is gone
            detailed_after = get_writers_detailed(TEST_BACKUP_ID)
            self.assertFalse(any(w["id"] == wid for w in detailed_after))

    def test_writer_link_suggestions(self):
        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        # Temporarily ensure sample writer is unlinked so suggestions can be tested deterministically
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            target_writer = (
                session.query(WriterModel)
                .filter(
                    WriterModel.backup_id == TEST_BACKUP_ID,
                    WriterModel.display_name.in_([SAMPLE_WRITER_DISPLAY_NAME]),
                )
                .first()
            )
            self.assertIsNotNone(target_writer)
            target_name = target_writer.display_name
            orig_discord_id = target_writer.discord_user_id
            target_writer.discord_user_id = None
            session.commit()

        try:
            suggestions = get_writer_link_suggestions(TEST_BACKUP_ID)
            self.assertIsInstance(suggestions, list)
            self.assertGreater(len(suggestions), 0)

            # Check structure
            sample = suggestions[0]
            for key in (
                "writer_pk",
                "display_name",
                "suggested_discord_user_id",
                "confidence",
                "reason",
            ):
                self.assertIn(key, sample)

            # Verify known suggestion
            suggested_names = {s["display_name"] for s in suggestions}
            self.assertTrue(SAMPLE_WRITER_DISPLAY_NAME in suggested_names)
        finally:
            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                session.query(WriterModel).filter(
                    WriterModel.backup_id == TEST_BACKUP_ID,
                    WriterModel.display_name == target_name,
                ).update({"discord_user_id": orig_discord_id})
                session.commit()

    def test_seen_discord_users_accept_all_and_create_writers(self):
        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        synthetic_uids = [
            "888000111222333001",
            "888000111222333002",
            "888000111222333003",
            "888000111222333004",
        ]
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            initial_writer_links = {
                w.pk: w.discord_user_id
                for w in session.query(WriterModel).filter(WriterModel.backup_id == TEST_BACKUP_ID).all()
            }
            target_sample_writer = (
                session.query(WriterModel)
                .filter(
                    WriterModel.backup_id == TEST_BACKUP_ID,
                    WriterModel.display_name == SAMPLE_WRITER_DISPLAY_NAME,
                )
                .first()
            )
            self.assertIsNotNone(target_sample_writer)
            target_sample_writer.discord_user_id = None

            sugg_writer = WriterModel(
                backup_id=TEST_BACKUP_ID,
                display_name="SynthSuggestedWriter",
                discord_user_id=None,
            )
            already_linked_writer = WriterModel(
                backup_id=TEST_BACKUP_ID,
                display_name="SynthLinkedWriter",
                discord_user_id=synthetic_uids[3],
            )
            session.add_all([sugg_writer, already_linked_writer])
            session.flush()
            session.add(WriterAliasModel(writer_pk=sugg_writer.pk, alias="SynthSuggestedWriter"))
            session.add(WriterAliasModel(writer_pk=already_linked_writer.pk, alias="SynthLinkedWriter"))

            session.add_all([
                SeenDiscordUserModel(
                    backup_id=TEST_BACKUP_ID,
                    discord_user_id=synthetic_uids[0],
                    username="synthsugguser",
                    global_name="Synth Sugg Global",
                    nickname="SynthSuggestedWriter",
                    is_current_member=True,
                    message_count=5,
                ),
                SeenDiscordUserModel(
                    backup_id=TEST_BACKUP_ID,
                    discord_user_id=synthetic_uids[1],
                    username="brandnewuser",
                    global_name="Brand New Global",
                    nickname="Brand New Nick",
                    is_current_member=True,
                    message_count=3,
                ),
                SeenDiscordUserModel(
                    backup_id=TEST_BACKUP_ID,
                    discord_user_id=synthetic_uids[2],
                    username="nullnickuser",
                    global_name="Only Global Name",
                    nickname=None,
                    is_current_member=False,
                    message_count=1,
                ),
                SeenDiscordUserModel(
                    backup_id=TEST_BACKUP_ID,
                    discord_user_id=synthetic_uids[3],
                    username="alreadylinkeduser",
                    global_name="Linked Global",
                    nickname=None,
                    is_current_member=True,
                    message_count=2,
                ),
            ])
            session.commit()

        try:
            # 1. Seen Discord users endpoint reports linked and unlinked users
            seen_list = get_seen_discord_users(TEST_BACKUP_ID)
            by_uid = {u["discord_user_id"]: u for u in seen_list}
            self.assertIn(synthetic_uids[0], by_uid)
            self.assertIn(synthetic_uids[1], by_uid)
            self.assertIn(synthetic_uids[3], by_uid)
            self.assertIsNone(by_uid[synthetic_uids[0]]["linked_writer_id"])
            self.assertIsNone(by_uid[synthetic_uids[1]]["linked_writer_id"])
            self.assertEqual(by_uid[synthetic_uids[3]]["linked_writer_name"], "SynthLinkedWriter")

            # Verify suggestions include SynthSuggestedWriter -> synthetic_uids[0] and sample writer
            suggestions_before = get_writer_link_suggestions(TEST_BACKUP_ID)
            sugg_writer_names = {s["display_name"] for s in suggestions_before}
            self.assertIn(SAMPLE_WRITER_DISPLAY_NAME, sugg_writer_names)
            self.assertIn("SynthSuggestedWriter", sugg_writer_names)

            # 2. Create writers from Discord users skips users with active suggestions & linked users
            create_res = create_writers_from_discord_users(TEST_BACKUP_ID)
            self.assertEqual(create_res["status"], "success")
            created_by_uid = {w["discord_user_id"]: w for w in create_res["writers"]}
            self.assertNotIn(synthetic_uids[0], created_by_uid)  # has active suggestion
            self.assertNotIn(synthetic_uids[3], created_by_uid)  # already linked
            self.assertIn(synthetic_uids[1], created_by_uid)
            self.assertIn(synthetic_uids[2], created_by_uid)

            w_new = created_by_uid[synthetic_uids[1]]
            self.assertEqual(w_new["display_name"], "brandnewuser")
            self.assertIn("brandnewuser", w_new["aliases"])
            self.assertIn("Brand New Global", w_new["aliases"])
            self.assertIn("Brand New Nick", w_new["aliases"])

            w_null_nick = created_by_uid[synthetic_uids[2]]
            self.assertEqual(w_null_nick["display_name"], "nullnickuser")
            self.assertEqual(sorted(w_null_nick["aliases"]), ["Only Global Name", "nullnickuser"])

            # 3. Accept all suggestions links remaining suggested writers in batch
            accept_res = accept_all_writer_link_suggestions(TEST_BACKUP_ID)
            self.assertEqual(accept_res["status"], "success")
            self.assertGreaterEqual(accept_res["linked_count"], 2)
            linked_names = {item["display_name"] for item in accept_res["linked"]}
            self.assertIn(SAMPLE_WRITER_DISPLAY_NAME, linked_names)
            self.assertIn("SynthSuggestedWriter", linked_names)

            suggestions_after = get_writer_link_suggestions(TEST_BACKUP_ID)
            self.assertEqual(suggestions_after, [])

            # Repeating create_writers_from_discord_users creates nothing once all seen users are covered
            create_again = create_writers_from_discord_users(TEST_BACKUP_ID)
            self.assertEqual(create_again["created_count"], 0)
        finally:
            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                for w in session.query(WriterModel).filter(WriterModel.backup_id == TEST_BACKUP_ID).all():
                    if w.pk not in initial_writer_links:
                        session.delete(w)
                    else:
                        w.discord_user_id = initial_writer_links[w.pk]
                session.query(SeenDiscordUserModel).filter(
                    SeenDiscordUserModel.backup_id == TEST_BACKUP_ID,
                    SeenDiscordUserModel.discord_user_id.in_(synthetic_uids),
                ).delete(synchronize_session=False)
                session.commit()


@skip_in_production_or_missing_fixture()
class TestCharacterWriterAssignment(unittest.TestCase):
    """Tests assigning a writer to an unassigned character."""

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

    def test_assign_character_writer(self):
        backup_path = t.get_backup_path(TEST_BACKUP_ID)

        # Pick a character in the seeded test backup and temporarily unassign their writer
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            char = session.query(CharacterModel).filter(
                CharacterModel.backup_id == TEST_BACKUP_ID,
                CharacterModel.writer_pk.isnot(None),
            ).first()
            self.assertIsNotNone(char)
            target_cid = char.char_id
            orig_writer_pk = char.writer_pk

            char.writer_pk = None
            session.commit()

        try:
            chars_before = get_characters(TEST_BACKUP_ID)
            unassigned_match = [c for c in chars_before if c["id"] == target_cid]
            self.assertEqual(len(unassigned_match), 1)
            self.assertIsNone(unassigned_match[0].get("writer_id"))

            # Assign writer back
            assign_res = assign_character_writer(
                TEST_BACKUP_ID,
                target_cid,
                AssignCharacterWriterRequest(writer_id=orig_writer_pk),
            )
            self.assertEqual(assign_res["status"], "success")
            self.assertEqual(assign_res["char_id"], target_cid)

            chars_after = get_characters(TEST_BACKUP_ID)
            assigned_match = [c for c in chars_after if c["id"] == target_cid]
            self.assertEqual(len(assigned_match), 1)
            self.assertEqual(assigned_match[0].get("writer_id"), orig_writer_pk)
        finally:
            # Restore writer just in case
            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                session.query(CharacterModel).filter(
                    CharacterModel.backup_id == TEST_BACKUP_ID,
                    CharacterModel.char_id == target_cid,
                ).update({"writer_pk": orig_writer_pk})
                session.commit()


@skip_in_production_or_missing_fixture()
class TestCharacterGroupsCuration(unittest.TestCase):
    """Tests character group creation and deletion."""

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

    def test_group_create_and_delete(self):
        chars = get_characters(TEST_BACKUP_ID)
        self.assertGreater(len(chars), 1)
        c1 = chars[0]["id"]

        # Create group
        new_g = create_group(
            TEST_BACKUP_ID,
            CreateGroupRequest(names=["Group To Delete Test"], member_ids=[c1]),
        )
        gid = new_g["id"]

        # Delete group
        del_res = delete_group(TEST_BACKUP_ID, gid)
        self.assertEqual(del_res["status"], "success")

        # Verify character no longer associated with the deleted group
        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            c_check = session.query(CharacterModel).filter(
                CharacterModel.backup_id == TEST_BACKUP_ID,
                CharacterModel.char_id == c1,
            ).first()
            self.assertIsNone(c_check.group_pk)


@skip_in_production_or_missing_fixture()
class TestSceneIssuesReviewQueue(unittest.TestCase):
    """Tests querying, resolving, and reopening scene issues."""

    @classmethod
    def setUpClass(cls):
        if not (DATA_ROOT / "Backups" / TEST_BACKUP_NAME / "backup.sqlite").exists():
            seed_test_backup(TEST_BACKUP_ID)
            SceneManager.clear_cache()
            close_all_engines()

        from datetime import datetime, timezone
        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            count = session.query(SceneIssueModel).filter_by(backup_id=TEST_BACKUP_ID).count()
            if count == 0:
                scenes = session.query(SceneModel).filter_by(backup_id=TEST_BACKUP_ID).order_by(SceneModel.pk).all()
                if len(scenes) >= 2:
                    now = datetime.now(timezone.utc)
                    session.add_all([
                        SceneIssueModel(
                            backup_id=TEST_BACKUP_ID,
                            scene_pk=scenes[0].pk,
                            next_scene_pk=scenes[1].pk,
                            kind="auto_split",
                            reason="separate_roster",
                            candidate_message_id="1018678482202542151",
                            candidate_index=15,
                            candidate_excerpt="Separate roster cut candidate",
                            previous_chars=[1, 2],
                            next_chars=[3, 4],
                            created_at=now,
                        ),
                        SceneIssueModel(
                            backup_id=TEST_BACKUP_ID,
                            scene_pk=scenes[0].pk,
                            next_scene_pk=None,
                            kind="soft_boundary",
                            reason="start_tag_same_roster",
                            candidate_message_id="1020069775495397407",
                            candidate_index=25,
                            candidate_excerpt="Mid scene header candidate",
                            previous_chars=[1, 2],
                            next_chars=[1, 2],
                            created_at=now,
                        ),
                        SceneIssueModel(
                            backup_id=TEST_BACKUP_ID,
                            scene_pk=scenes[1].pk,
                            next_scene_pk=None,
                            kind="soft_boundary",
                            reason="roster_change",
                            candidate_message_id="1037732301469122591",
                            candidate_index=35,
                            candidate_excerpt="Roster change transition point",
                            previous_chars=[1, 3],
                            next_chars=[3, 5],
                            created_at=now,
                        ),
                    ])

    @classmethod
    def tearDownClass(cls):
        SceneManager.clear_cache()
        close_all_engines()

    def test_get_scene_issues_pagination_and_structure(self):
        issues_res = get_scene_issues(TEST_BACKUP_ID, status="all", per_page=2)
        self.assertIsInstance(issues_res, dict)
        self.assertGreater(issues_res["total_items"], 2)
        self.assertEqual(len(issues_res["issues"]), 2)
        self.assertIn("status_counts", issues_res)
        self.assertIn("unresolved", issues_res["status_counts"])
        self.assertIn("resolved", issues_res["status_counts"])
        self.assertIn("all", issues_res["status_counts"])
        self.assertEqual(
            issues_res["status_counts"]["all"],
            issues_res["status_counts"]["unresolved"] + issues_res["status_counts"]["resolved"],
        )
        self.assertIn("scope_counts", issues_res)
        self.assertIn("all", issues_res["scope_counts"])
        self.assertIn("scene", issues_res["scope_counts"])
        self.assertIn("session", issues_res["scope_counts"])
        self.assertIn("event", issues_res["scope_counts"])
        self.assertEqual(
            issues_res["scope_counts"]["all"],
            issues_res["scope_counts"]["scene"] + issues_res["scope_counts"]["session"] + issues_res["scope_counts"]["event"]
        )

        first_issue = issues_res["issues"][0]
        for key in (
            "id",
            "kind",
            "reason",
            "scene_pk",
            "channel_name",
            "channel_discord_id",
            "discord_link",
            "previous_chars",
            "next_chars",
            "previous_char_names",
            "next_char_names",
            "created_at",
        ):
            self.assertIn(key, first_issue)
        self.assertIsInstance(first_issue["previous_char_names"], list)
        self.assertIsInstance(first_issue["next_char_names"], list)

    def test_get_scene_issues_filtering_by_scene_type(self):
        scene_res = get_scene_issues(TEST_BACKUP_ID, status="all", scene_type="scene")
        self.assertIsInstance(scene_res, dict)
        for iss in scene_res["issues"]:
            self.assertEqual(iss["scene_kind"], "scene")

        empty_res = get_scene_issues(TEST_BACKUP_ID, status="all", scene_type="nonexistent_type")
        self.assertEqual(empty_res["total_items"], 0)
        self.assertEqual(len(empty_res["issues"]), 0)
        self.assertEqual(empty_res["status_counts"]["all"], 0)

    def test_resolve_and_reopen_issue_roundtrip(self):
        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            target_row = (
                session.query(SceneIssueModel)
                .filter(
                    SceneIssueModel.backup_id == TEST_BACKUP_ID,
                    SceneIssueModel.resolved_at.is_(None),
                    SceneIssueModel.scene_pk.isnot(None),
                    SceneIssueModel.next_scene_pk.isnot(None),
                )
                .first()
            )
            self.assertIsNotNone(target_row, "Expected at least one unresolved auto_split issue with both scene refs")
            iid = target_row.pk

        # Resolve issue
        res_res = resolve_scene_issue(
            TEST_BACKUP_ID,
            iid,
            ResolveIssueRequest(resolution="merged", note="Verified intentional gap in automated test"),
        )
        self.assertEqual(res_res["status"], "success")
        self.assertIsNotNone(res_res["resolved_at"])
        self.assertEqual(res_res["resolved_note"], "Verified intentional gap in automated test")

        # Reopen issue
        reopen_res = reopen_scene_issue(TEST_BACKUP_ID, iid)
        self.assertEqual(reopen_res["status"], "success")
        self.assertTrue(reopen_res["reopened"])

        # Verify reopened issue is unresolved
        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            issue_check = session.query(SceneIssueModel).filter_by(pk=iid).first()
            self.assertIsNone(issue_check.resolved_at)
            self.assertIsNone(issue_check.resolved_note)

    def test_reason_filter_count_badges(self):
        """Test that filtering scene issues by reason updates status_counts appropriately."""
        all_res = get_scene_issues(TEST_BACKUP_ID, status="all", per_page=100)
        total_all = all_res["status_counts"]["all"]

        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            existing_issue = session.query(SceneIssueModel).filter(
                SceneIssueModel.backup_id == TEST_BACKUP_ID
            ).first()

            if existing_issue:
                reason = existing_issue.reason
                expected_count = session.query(SceneIssueModel).filter(
                    SceneIssueModel.backup_id == TEST_BACKUP_ID,
                    SceneIssueModel.reason == reason,
                ).count()

                reason_res = get_scene_issues(TEST_BACKUP_ID, reason=reason, status="all")
                self.assertEqual(reason_res["status_counts"]["all"], expected_count)
                self.assertLessEqual(reason_res["status_counts"]["all"], total_all)

        non_existent_res = get_scene_issues(TEST_BACKUP_ID, reason="non_existent_reason_xyz")
        self.assertEqual(non_existent_res["status_counts"]["all"], 0)
        self.assertEqual(non_existent_res["status_counts"]["unresolved"], 0)
        self.assertEqual(non_existent_res["status_counts"]["resolved"], 0)


@skip_in_production_or_missing_fixture()
class TestFlaggedMessagesAndOverrides(unittest.TestCase):
    """Tests flagged messages querying, promotion to message overrides, and deletion."""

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

    def test_get_flagged_messages_pagination(self):
        flagged_res = get_flagged_messages(TEST_BACKUP_ID, per_page=10)
        self.assertIsInstance(flagged_res, dict)
        self.assertGreater(flagged_res["total_items"], 0)
        self.assertEqual(len(flagged_res["messages"]), flagged_res["total_items"])
        self.assertIn("scope_counts", flagged_res)
        self.assertIn("all", flagged_res["scope_counts"])
        self.assertIn("scene", flagged_res["scope_counts"])
        self.assertIn("session", flagged_res["scope_counts"])
        self.assertIn("event", flagged_res["scope_counts"])
        self.assertEqual(
            flagged_res["scope_counts"]["all"],
            flagged_res["scope_counts"]["scene"] + flagged_res["scope_counts"]["session"] + flagged_res["scope_counts"]["event"]
        )

        first_msg = flagged_res["messages"][0]
        for key in ("id", "message_id", "kind", "scene_type", "channel_name", "content", "author", "discord_link"):
            self.assertIn(key, first_msg)
        self.assertEqual(first_msg["scene_type"], "scene")

    def test_get_flagged_messages_filtering_by_scene_type(self):
        scene_res = get_flagged_messages(TEST_BACKUP_ID, scene_type="scene")
        self.assertIsInstance(scene_res, dict)
        self.assertGreater(scene_res["total_items"], 0)
        for msg in scene_res["messages"]:
            self.assertEqual(msg["scene_type"], "scene")

        empty_res = get_flagged_messages(TEST_BACKUP_ID, scene_type="session")
        self.assertEqual(empty_res["total_items"], 0)
        self.assertEqual(len(empty_res["messages"]), 0)

    def test_seed_curation_precurated_state(self):
        """Verifies pre-curated overrides, manual flagged, manual scene issue, and resolved split from seed_curation.json."""
        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            overrides = (
                session.query(FlaggedMessageModel)
                .filter_by(backup_id=TEST_BACKUP_ID, resolution=FlaggedResolution.OVERRIDE.value)
                .all()
            )
            self.assertEqual(len(overrides), 2)
            self.assertIn(PUB_COUNTER_OVERRIDE_MSG_ID, {o.message_id for o in overrides})

            manual_flagged = (
                session.query(FlaggedMessageModel)
                .filter_by(backup_id=TEST_BACKUP_ID, message_id=PUB_COUNTER_MANUAL_FLAGGED_MSG_ID)
                .first()
            )
            self.assertIsNotNone(manual_flagged)
            self.assertEqual(manual_flagged.kind, FlaggedKind.MANUAL.value)
            self.assertIsNone(manual_flagged.resolution)

            manual_issue = (
                session.query(SceneIssueModel)
                .filter_by(
                    backup_id=TEST_BACKUP_ID,
                    candidate_message_id=PUB_COUNTER_MANUAL_ISSUE_CANDIDATE_MSG_ID,
                )
                .first()
            )
            self.assertIsNotNone(manual_issue)
            self.assertEqual(manual_issue.kind, "soft_boundary")
            self.assertEqual(manual_issue.reason, "manual")
            self.assertIsNone(manual_issue.resolved_at)

            resolved_split = (
                session.query(SceneIssueModel)
                .filter_by(
                    backup_id=TEST_BACKUP_ID,
                    candidate_message_id=PUB_TABLES_RESOLVED_SPLIT_CANDIDATE_MSG_ID,
                )
                .first()
            )
            self.assertIsNotNone(resolved_split)
            self.assertEqual(resolved_split.resolution, "split")
            self.assertIsNotNone(resolved_split.resolved_at)


@skip_in_production_or_missing_fixture()
class TestByMeFiltering(unittest.TestCase):
    """Tests resolving user's writer profile and filtering scenes/characters 'by me'."""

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

    def test_get_my_writer(self):
        # pyrefly: ignore [missing-import]
        from db.curation_service import get_my_writer as cs_get_my_writer
        writer_sample = cs_get_my_writer(TEST_BACKUP_ID, t.get_backup_path(TEST_BACKUP_ID), SAMPLE_WRITER_DISCORD_ID)
        self.assertIsNotNone(writer_sample)
        self.assertEqual(writer_sample["display_name"], SAMPLE_WRITER_DISPLAY_NAME)
        self.assertIn(SAMPLE_WRITER_ALIAS, writer_sample["aliases"])

    def test_get_scenes_by_me(self):
        # Sample writer's scenes
        scenes_all = get_scenes(TEST_BACKUP_ID, per_page=10)
        self.assertGreater(scenes_all["total_items"], 0)

        # Mock request with sample writer's cookie
        import jwt
        # pyrefly: ignore [missing-import]
        from server import get_auth_config
        jwt_secret = get_auth_config()["jwt_secret"]
        token = jwt.encode(
            {"sub": SAMPLE_WRITER_DISCORD_ID, "username": SAMPLE_WRITER_DISPLAY_NAME, "iss": "socrates", "typ": "session"},
            jwt_secret,
            algorithm="HS256",
        )
        mock_req = MagicMock()
        mock_req.cookies = {"__session": token}

        scenes_by_me = get_scenes(TEST_BACKUP_ID, by_me=True, request=mock_req)
        self.assertGreater(scenes_by_me["total_items"], 0)
        self.assertLess(scenes_by_me["total_items"], scenes_all["total_items"])

        # Also test get_characters by_me
        chars_by_me = get_characters(TEST_BACKUP_ID, by_me=True, request=mock_req)
        self.assertIsInstance(chars_by_me, list)
        self.assertGreater(len(chars_by_me), 0)

    def test_get_curation_summary(self):
        summary = get_curation_summary(TEST_BACKUP_ID)
        self.assertIn("unresolved_issues", summary)
        self.assertIn("unassigned_characters", summary)
        self.assertIn("flagged_messages", summary)
        self.assertIn("unlinked_writers", summary)
        self.assertIn("link_suggestions", summary)
        self.assertIsInstance(summary["unresolved_issues"], int)
        self.assertIsInstance(summary["unassigned_characters"], int)
        self.assertIsInstance(summary["flagged_messages"], int)
        self.assertIsInstance(summary["unlinked_writers"], int)
        self.assertIsInstance(summary["link_suggestions"], int)


@skip_in_production_or_missing_fixture()
class TestNewSceneIndexingAndSuggestions(unittest.TestCase):
    """Tests new two-phase scene boundary detection, auto_split/split issues, and character suggestions."""

    def setUp(self):
        from datetime import datetime, timezone
        self.datetime = datetime
        self.timezone = timezone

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

    def test_end_and_start_tag_detection(self):
        from find_character_scenes import has_end_tag, has_start_tag

        # End tags
        self.assertTrue(has_end_tag("```End```"))
        self.assertTrue(has_end_tag("```close```"))
        self.assertTrue(has_end_tag("`moved to #lounge`"))
        self.assertTrue(has_end_tag("[end]"))
        self.assertTrue(has_end_tag({"content": "```End```"}))
        self.assertFalse(has_end_tag("Just a normal roleplay post without tags."))

        # Start tags
        self.assertTrue(has_start_tag("```DM with Alice```"))
        self.assertTrue(has_start_tag("[October 12th - Morning]"))
        self.assertTrue(has_start_tag("`continued from #viper-bar`"))
        self.assertTrue(has_start_tag({"content": "[Incoming Call from Bob]"}))
        self.assertFalse(has_start_tag("Hello there!"))

    def test_suggest_character_for_non_tupper_priorities(self):
        from db.curation_service import suggest_character_for_non_tupper
        backup_path = t.get_backup_path(TEST_BACKUP_ID)

        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            # 1. Priority 1 (name_prefix)
            sug_prefix = suggest_character_for_non_tupper(
                session=session,
                backup_id=TEST_BACKUP_ID,
                discord_user_id="111222333444",
                content=f"{SAMPLE_CHARACTER_NAME}: How nice to see you!",
            )
            self.assertIsNotNone(sug_prefix)
            self.assertEqual(sug_prefix["reason"], "name_prefix")
            self.assertIn(SAMPLE_CHARACTER_NAME, sug_prefix["name"])

            # 2. Priority 2 (active_in_scene) & Priority 3 (only_character)
            writer = session.query(WriterModel).filter(
                WriterModel.backup_id == TEST_BACKUP_ID,
                WriterModel.discord_user_id.isnot(None)
            ).first()
            if writer and writer.characters:
                char_ids = [c.char_id for c in writer.characters]
                sug_active = suggest_character_for_non_tupper(
                    session=session,
                    backup_id=TEST_BACKUP_ID,
                    discord_user_id=writer.discord_user_id,
                    content="Hello everyone",
                    scene_tupper_char_ids=[char_ids[0]],
                )
                self.assertIsNotNone(sug_active)
                self.assertIn(sug_active["reason"], ["active_in_scene", "only_character"])
                self.assertEqual(sug_active["char_id"], char_ids[0])

    def test_flagged_messages_suggested_character_enrichment(self):
        res = get_flagged_messages(TEST_BACKUP_ID, per_page=10)
        self.assertIsInstance(res, dict)
        self.assertIn("messages", res)
        for msg in res["messages"]:
            self.assertIn("suggested_character", msg)


    def test_resolved_map_preserves_multiple_issues_across_reindexing(self):
        from datetime import datetime, timezone
        from db.scene_service import save_indexed_scenes
        backup_path = t.get_backup_path(TEST_BACKUP_ID)

        # Create simulated scene with 2 soft_boundarie issues and 1 auto_split issue
        raw_scenes = [
            {
                "channelId": CH_PUB_COUNTER_ID,
                "status": "no_end_tag",
                "start": {"id": "999001", "index": 0, "timestamp": "2026-01-01T12:00:00Z"},
                "end": {"id": "999050", "index": 50, "timestamp": "2026-01-01T13:00:00Z"},
                "characters": [1, 2],
                "issues": [
                    {
                        "kind": "auto_split",
                        "reason": "separate_roster",
                        "candidate_id": "cand_split",
                        "candidate_index": 50,
                        "previous_chars": [1],
                        "next_chars": [2],
                    },
                    {
                        "kind": "soft_boundary",
                        "reason": "start_tag_same_roster",
                        "candidate_id": "cand_A",
                        "candidate_index": 15,
                        "previous_chars": [1],
                        "next_chars": [1, 2],
                    },
                    {
                        "kind": "soft_boundary",
                        "reason": "roster_change",
                        "candidate_id": "cand_B",
                        "candidate_index": 35,
                        "previous_chars": [1],
                        "next_chars": [2],
                    }
                ]
            }
        ]

        try:
            save_indexed_scenes(TEST_BACKUP_ID, backup_path, raw_scenes)

            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                issues = session.query(SceneIssueModel).filter(SceneIssueModel.backup_id == TEST_BACKUP_ID).all()
                cand_a_iss = next(i for i in issues if i.candidate_message_id == "cand_A")
                cand_b_iss = next(i for i in issues if i.candidate_message_id == "cand_B")
                split_iss = next(i for i in issues if i.candidate_message_id == "cand_split")

                # Resolve cand_A, leave cand_B and auto_split unresolved
                cand_a_iss.resolved_at = datetime.now(timezone.utc)
                cand_a_iss.resolution = "merged"
                cand_a_iss.resolved_note = "Resolved candidate A only"
                session.commit()

            # Re-index the same raw scenes
            save_indexed_scenes(TEST_BACKUP_ID, backup_path, raw_scenes)

            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                issues_after = session.query(SceneIssueModel).filter(SceneIssueModel.backup_id == TEST_BACKUP_ID).all()
                cand_a_after = next(i for i in issues_after if i.candidate_message_id == "cand_A")
                cand_b_after = next(i for i in issues_after if i.candidate_message_id == "cand_B")
                split_after = next(i for i in issues_after if i.candidate_message_id == "cand_split")

                # Cand A must be resolved, Cand B must remain unresolved!
                self.assertIsNotNone(cand_a_after.resolved_at)
                self.assertEqual(cand_a_after.resolved_note, "Resolved candidate A only")
                self.assertIsNone(cand_b_after.resolved_at)

                # Auto-split must remain unresolved
                self.assertIsNone(split_after.resolved_at)
        finally:
            # Restore test DB to clean migration state
            SceneManager.clear_cache()
            close_all_engines()
            seed_test_backup(TEST_BACKUP_ID)

    def test_resolve_flagged_message_author_formatting(self):
        from datetime import datetime, timezone
        import server as server_mod
        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        test_msg_id = "777888999111"

        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            session.query(FlaggedMessageModel).filter_by(backup_id=TEST_BACKUP_ID, message_id=test_msg_id).delete()
            session.add(FlaggedMessageModel(
                backup_id=TEST_BACKUP_ID,
                message_id=test_msg_id,
                kind=FlaggedKind.FAILED_TUPPER.value,
                content="Bob: *drinks coffee*",
                author={"id": "999888", "name": "DiscordUser", "discriminator": "0001"},
                flagged_at=datetime.now(timezone.utc),
            ))
            session.commit()

        # Resolve as override with integer character ID and canonical name
        res = server_mod.resolve_flagged_message(
            TEST_BACKUP_ID,
            test_msg_id,
            server_mod.ResolveFlaggedMessageRequest(
                resolution="override",
                override_content="*drinks coffee*",
                override_author={"id": SAMPLE_CHARACTER_ID, "name": SAMPLE_CHARACTER_NAME},
            ),
        )
        self.assertEqual(res["status"], "success")

        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            flagged = session.query(FlaggedMessageModel).filter_by(
                backup_id=TEST_BACKUP_ID, message_id=test_msg_id
            ).first()
            self.assertIsNotNone(flagged)
            self.assertEqual(flagged.resolution, FlaggedResolution.OVERRIDE.value)
            self.assertEqual(flagged.override_content, "*drinks coffee*")
            self.assertEqual(flagged.override_author["id"], str(SAMPLE_CHARACTER_ID))
            self.assertEqual(flagged.override_author["name"], SAMPLE_CHARACTER_NAME)
            self.assertEqual(flagged.override_author["nickname"], SAMPLE_CHARACTER_NAME)
            self.assertTrue(flagged.override_author["isBot"])

            # Clean up
            session.delete(flagged)
            session.commit()

    def test_failed_tupper_word_pattern_detection(self):
        """Tests that messages starting with a word (no spaces) followed by colon are classified as FAILED_TUPPER."""
        from fix_bad_messages import is_failed_tupper, collect_channel_flagged_messages

        # Test standalone is_failed_tupper predicate
        self.assertTrue(is_failed_tupper("Alrick: this is a message with a tupper prefix that failed to trigger"))
        self.assertTrue(is_failed_tupper("eris:this is a tupper prefix that uses the old name of a character"))
        self.assertTrue(is_failed_tupper("AS: this is also a tupper that uses the initials"))
        self.assertFalse(is_failed_tupper("and he said: this is not a tupper proxy"))
        self.assertFalse(is_failed_tupper("https://discord.com/channels/123/456"))
        self.assertFalse(is_failed_tupper("http://example.com"))

        # Test collect_channel_flagged_messages classification without char_name_prefixes
        raw_msgs = [
            {"id": "m1", "type": "Default", "content": "Alrick: this is a message with a tupper prefix", "author": {"id": "999888777666"}},
            {"id": "m2", "type": "Default", "content": "eris:this is a tupper prefix", "author": {"id": "999888777666"}},
            {"id": "m3", "type": "Default", "content": "AS: this is also a tupper", "author": {"id": "999888777666"}},
            {"id": "m4", "type": "Default", "content": "and he said: this is not a tupper proxy", "author": {"id": "999888777666"}},
        ]
        flagged = collect_channel_flagged_messages(
            raw_messages=raw_msgs,
            channel_id="chan1",
            scenes=[],
            preserved_msg_ids=set(),
        )
        kinds = {f["message_id"]: f["kind"] for f in flagged}
        self.assertEqual(kinds["m1"], FlaggedKind.FAILED_TUPPER.value)
        self.assertEqual(kinds["m2"], FlaggedKind.FAILED_TUPPER.value)
        self.assertEqual(kinds["m3"], FlaggedKind.FAILED_TUPPER.value)
        self.assertEqual(kinds["m4"], FlaggedKind.OOC_MESSAGE.value)

    def test_resolve_flagged_message_lifecycle_and_reopen(self):
        """Tests resolving a flagged message as ignored and kept, then reopening it."""
        from datetime import datetime, timezone
        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        test_mid = "999000111222"

        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            session.query(FlaggedMessageModel).filter_by(backup_id=TEST_BACKUP_ID, message_id=test_mid).delete()
            session.add(FlaggedMessageModel(
                backup_id=TEST_BACKUP_ID,
                message_id=test_mid,
                kind=FlaggedKind.OOC_MESSAGE.value,
                content="OOC: brb dinner",
                author={"id": "111", "name": "Player"},
                flagged_at=datetime.now(timezone.utc),
            ))
            session.commit()

        from db import curation_service

        # 1. Resolve as ignored
        res_ignored = curation_service.resolve_flagged_message(
            TEST_BACKUP_ID, backup_path, message_id=test_mid, resolution="ignored", note="OOC banter"
        )
        self.assertEqual(res_ignored["status"], "success")
        self.assertEqual(res_ignored["resolution"], "ignored")

        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            flagged = session.query(FlaggedMessageModel).filter_by(backup_id=TEST_BACKUP_ID, message_id=test_mid).first()
            self.assertEqual(flagged.resolution, "ignored")
            self.assertIsNotNone(flagged.resolved_at)

        # 2. Reopen
        res_reopen = curation_service.reopen_flagged_message(TEST_BACKUP_ID, backup_path, message_id=test_mid)
        self.assertEqual(res_reopen["status"], "success")

        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            flagged = session.query(FlaggedMessageModel).filter_by(backup_id=TEST_BACKUP_ID, message_id=test_mid).first()
            self.assertIsNone(flagged.resolution)
            self.assertIsNone(flagged.resolved_at)

        # 3. Resolve as kept
        res_kept = curation_service.resolve_flagged_message(
            TEST_BACKUP_ID, backup_path, message_id=test_mid, resolution="kept", note="Benign non-tupper"
        )
        self.assertEqual(res_kept["resolution"], "kept")

        # Cleanup
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            session.query(FlaggedMessageModel).filter_by(backup_id=TEST_BACKUP_ID, message_id=test_mid).delete()
            session.commit()

    def test_manual_flagged_message_and_reindexing_persistence(self):
        """Tests that manually added flagged messages persist across save_flagged_messages even when unresolved."""
        from datetime import datetime, timezone
        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        test_manual_mid = "999111222333"

        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            session.query(FlaggedMessageModel).filter_by(backup_id=TEST_BACKUP_ID, message_id=test_manual_mid).delete()
            session.add(FlaggedMessageModel(
                backup_id=TEST_BACKUP_ID,
                message_id=test_manual_mid,
                kind=FlaggedKind.MANUAL.value,
                content="Manual entry from user link",
                author={"id": "222", "name": "ManualAuthor"},
                flagged_at=datetime.now(timezone.utc),
            ))
            session.commit()

        from db import curation_service

        # Run save_flagged_messages with empty items (simulating a re-index scan)
        curation_service.save_flagged_messages(
            backup_id=TEST_BACKUP_ID,
            base_path=backup_path,
            flagged_items=[],
        )

        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            flagged = session.query(FlaggedMessageModel).filter_by(backup_id=TEST_BACKUP_ID, message_id=test_manual_mid).first()
            self.assertIsNotNone(flagged, "Unresolved manual flagged message must survive re-indexing!")
            self.assertEqual(flagged.kind, FlaggedKind.MANUAL.value)

            # Clean up
            session.delete(flagged)
            session.commit()


    def test_manual_scene_split_and_flagged_message_link_validation(self):
        """Tests link validation for manual split and manual flagged message endpoints."""
        from server import create_manual_scene_split, add_manual_flagged_message, ManualSplitRequest, ManualFlaggedMessageRequest
        from fastapi import HTTPException
        from datetime import datetime, timezone
        from db.models import BackupModel

        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            b = session.query(BackupModel).filter_by(backup_id=TEST_BACKUP_ID).first()
            server_id = str(b.server_id)

        # 1. Invalid link format
        with self.assertRaises(HTTPException) as ctx:
            create_manual_scene_split(TEST_BACKUP_ID, ManualSplitRequest(discord_link="https://not-discord.com/bad"))
        self.assertEqual(ctx.exception.status_code, 400)

        # 2. Mismatched server ID
        with self.assertRaises(HTTPException) as ctx:
            create_manual_scene_split(TEST_BACKUP_ID, ManualSplitRequest(discord_link=f"https://discord.com/channels/999999999999/{CH_PUB_COUNTER_ID}/{PUB_COUNTER_FIRST_MSG_ID}"))
        self.assertEqual(ctx.exception.status_code, 400)

        # 3. Message marked as ignored rejects split
        test_mid = PUB_COUNTER_FIRST_MSG_ID
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            session.query(FlaggedMessageModel).filter_by(backup_id=TEST_BACKUP_ID, message_id=test_mid).delete()
            session.add(FlaggedMessageModel(
                backup_id=TEST_BACKUP_ID,
                message_id=test_mid,
                kind=FlaggedKind.OOC_MESSAGE.value,
                content="Ignored message",
                author={"id": "111", "name": "IgnoredAuthor"},
                flagged_at=datetime.now(timezone.utc),
                resolution=FlaggedResolution.IGNORED.value,
                resolved_at=datetime.now(timezone.utc),
            ))
            session.commit()

        try:
            with self.assertRaises(HTTPException) as ctx:
                create_manual_scene_split(
                    TEST_BACKUP_ID,
                    ManualSplitRequest(discord_link=f"https://discord.com/channels/{server_id}/{CH_PUB_COUNTER_ID}/{test_mid}")
                )
            self.assertEqual(ctx.exception.status_code, 400)
            self.assertIn("Ignored (OOC)", str(ctx.exception.detail))
        finally:
            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                session.query(FlaggedMessageModel).filter_by(backup_id=TEST_BACKUP_ID, message_id=test_mid).delete()
                session.commit()

    def test_ignored_boundary_shrinking_and_reopening_lifecycle(self):
        """Tests live boundary shrinking and restoration when ignoring and reopening a scene boundary message."""
        from datetime import datetime, timezone
        from db import curation_service
        from db.models import ChannelModel, IssueKind
        backup_path = t.get_backup_path(TEST_BACKUP_ID)

        # Find pub-counter scenes
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            scene2 = (
                session.query(SceneModel)
                .join(ChannelModel, SceneModel.channel_pk == ChannelModel.pk)
                .filter(SceneModel.backup_id == TEST_BACKUP_ID, ChannelModel.name == CH_PUB_COUNTER_NAME)
                .order_by(SceneModel.start_index)
                .offset(1)
                .first()
            )
            self.assertIsNotNone(scene2)
            orig_s2_mid = str(scene2.start_message_id)
            orig_s2_idx = scene2.start_index
            orig_s2_author = str(scene2.start_author_id)
            orig_s2_at = scene2.start_at
            orig_s2_excerpt = scene2.start_excerpt
            chan_pk = scene2.channel_pk
            sc2_pk = scene2.pk

            # Add flagged message for orig_s2_mid
            session.query(FlaggedMessageModel).filter_by(backup_id=TEST_BACKUP_ID, message_id=orig_s2_mid).delete()
            session.add(FlaggedMessageModel(
                backup_id=TEST_BACKUP_ID,
                message_id=orig_s2_mid,
                channel_pk=chan_pk,
                kind=FlaggedKind.OOC_BOUNDARY.value,
                content="Boundary message",
                author={"id": orig_s2_author, "name": "Author"},
                flagged_at=datetime.now(timezone.utc),
            ))

            # Also create an issue anchoring on scene2 start
            iss = SceneIssueModel(
                backup_id=TEST_BACKUP_ID,
                scene_pk=sc2_pk,
                kind=IssueKind.AUTO_SPLIT.value,
                reason="separate_roster",
                candidate_message_id=orig_s2_mid,
                candidate_index=orig_s2_idx,
                candidate_excerpt="Original issue excerpt",
                created_at=datetime.now(timezone.utc),
            )
            session.add(iss)
            session.commit()
            iss_pk = iss.pk

        try:
            # 1. Resolve as ignored
            curation_service.resolve_flagged_message(
                TEST_BACKUP_ID, backup_path, message_id=orig_s2_mid, resolution="ignored"
            )

            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                sc2_after = session.query(SceneModel).filter_by(backup_id=TEST_BACKUP_ID, pk=sc2_pk).first()
                iss_after = session.query(SceneIssueModel).filter_by(pk=iss_pk).first()

                # Boundary shrunk forward via Snowflake ordering
                self.assertGreater(int(sc2_after.start_message_id), int(orig_s2_mid))
                self.assertNotEqual(sc2_after.start_message_id, orig_s2_mid)

                # Issue anchor must have synchronized to new start without double-shift divergence
                self.assertEqual(iss_after.candidate_message_id, sc2_after.start_message_id)

            # 2. Reopen flagged message
            curation_service.reopen_flagged_message(TEST_BACKUP_ID, backup_path, message_id=orig_s2_mid)

            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                sc2_restored = session.query(SceneModel).filter_by(backup_id=TEST_BACKUP_ID, pk=sc2_pk).first()
                iss_restored = session.query(SceneIssueModel).filter_by(pk=iss_pk).first()

                # Boundary and issue anchor restored!
                self.assertEqual(sc2_restored.start_message_id, orig_s2_mid)
                self.assertEqual(sc2_restored.start_author_id, orig_s2_author)
                self.assertEqual(iss_restored.candidate_message_id, orig_s2_mid)

        finally:
            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                session.query(FlaggedMessageModel).filter_by(backup_id=TEST_BACKUP_ID, message_id=orig_s2_mid).delete()
                session.query(SceneIssueModel).filter_by(pk=iss_pk).delete()
                session.commit()

    def test_manual_session_split_and_reopen_lifecycle(self):
        """Tests splitting a chat session manually via Discord link, verifying participant recomputation, and reopening."""
        from server import create_manual_scene_split, reopen_scene_issue, ManualSplitRequest
        from assign_ids import assign_ids
        from index_scenes import index_scenes
        from models.backup_context import BackupContext
        from db.models import BackupModel, ChannelModel, SceneModel, SceneParticipantModel, SceneIssueModel, SceneKind

        backup_path = t.get_backup_path(TEST_BACKUP_ID)
        ctx = BackupContext.create(backup_id=TEST_BACKUP_ID, backup_path=backup_path)
        with BackupContext.activate(context=ctx):
            assign_ids()
            index_scenes()
        SceneManager.clear_cache(TEST_BACKUP_ID)
        close_all_engines()

        with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
            b = session.query(BackupModel).filter_by(backup_id=TEST_BACKUP_ID).first()
            server_id = str(b.server_id)
            chatroom_chan = session.query(ChannelModel).filter(ChannelModel.discord_id == CH_DORM_CHAT_ID).first()
            self.assertIsNotNone(chatroom_chan)

            # Find a session with more than 10 messages
            session_to_split = (
                session.query(SceneModel)
                .filter(
                    SceneModel.backup_id == TEST_BACKUP_ID,
                    SceneModel.channel_pk == chatroom_chan.pk,
                    SceneModel.kind == SceneKind.SESSION.value,
                    SceneModel.message_count > 10,
                )
                .first()
            )
            self.assertIsNotNone(session_to_split)
            target_scene_pk = session_to_split.pk
            orig_msg_count = session_to_split.message_count
            orig_start_mid = session_to_split.start_message_id
            orig_end_mid = session_to_split.end_message_id

        # Pick a middle message from skeletons.sqlite via Snowflake bounds
        from db.session import skeleton_db_session
        from db.skeleton_models import MessageSkeletonModel
        with skeleton_db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as skel_sess:
            range_skels = (
                skel_sess.query(MessageSkeletonModel)
                .filter(
                    MessageSkeletonModel.channel_discord_id == int(CH_DORM_CHAT_ID),
                    MessageSkeletonModel.message_id >= int(orig_start_mid),
                    MessageSkeletonModel.message_id <= int(orig_end_mid),
                )
                .order_by(MessageSkeletonModel.message_id.asc())
                .all()
            )
            split_mid = str(range_skels[len(range_skels) // 2].message_id)

        link = f"https://discord.com/channels/{server_id}/{CH_DORM_CHAT_ID}/{split_mid}"

        try:
            # 1. Create manual split
            res_split = create_manual_scene_split(TEST_BACKUP_ID, ManualSplitRequest(discord_link=link, note="Manual chat session split"))
            self.assertEqual(res_split["action"], "split")
            self.assertEqual(res_split["status"], "success")
            issue_id = res_split["issue_id"]

            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                s1 = session.query(SceneModel).filter_by(pk=res_split["scene_pk"]).first()
                s2 = session.query(SceneModel).filter_by(pk=res_split["next_scene_pk"]).first()

                self.assertIsNotNone(s1)
                self.assertIsNotNone(s2)
                # Verify kind and Snowflake bounds propagated
                self.assertEqual(s1.kind, SceneKind.SESSION.value)
                self.assertEqual(s2.kind, SceneKind.SESSION.value)
                self.assertEqual(s1.start_message_id, orig_start_mid)
                self.assertLess(int(s1.end_message_id), int(split_mid))
                self.assertEqual(s2.start_message_id, split_mid)
                self.assertEqual(s2.end_message_id, orig_end_mid)
                self.assertEqual(s1.message_count + s2.message_count, orig_msg_count)

                # Verify participants recomputed for both sessions
                p1 = session.query(SceneParticipantModel).filter_by(scene_pk=s1.pk).all()
                p2 = session.query(SceneParticipantModel).filter_by(scene_pk=s2.pk).all()
                self.assertGreater(len(p1), 0)
                self.assertGreater(len(p2), 0)
                for p in p1 + p2:
                    self.assertIsNotNone(p.first_message_id)
                    self.assertIsNotNone(p.first_at)
                    self.assertIsNotNone(p.last_message_id)
                    self.assertIsNotNone(p.last_at)

            # 2. Reopen the issue (undo split)
            res_reopen = reopen_scene_issue(TEST_BACKUP_ID, issue_id)
            self.assertEqual(res_reopen["status"], "success")

            with db_session(backup_id=TEST_BACKUP_ID, backup_path=backup_path) as session:
                restored = session.query(SceneModel).filter_by(pk=target_scene_pk).first()
                self.assertIsNotNone(restored)
                self.assertEqual(restored.kind, SceneKind.SESSION.value)
                self.assertEqual(restored.start_message_id, orig_start_mid)
                self.assertEqual(restored.end_message_id, orig_end_mid)
                self.assertEqual(restored.message_count, orig_msg_count)

        finally:
            # Clean up test DB
            SceneManager.clear_cache(TEST_BACKUP_ID)
            close_all_engines()
            reset_test_backup()
            seed_test_backup(TEST_BACKUP_ID)


@skip_in_production_or_missing_fixture()
class TestEventsEngineAndCuration(unittest.TestCase):
    """Tests the 3-stage Event Detection & Movement Engine and Event Curation endpoints."""

    @classmethod
    def tearDownClass(cls):
        SceneManager.clear_cache()
        close_all_engines()
        reset_test_backup()
        seed_test_backup(TEST_BACKUP_ID)

    def test_event_engine_segmentation_and_movements(self):
        from index_events import detect_event_channel_segments, _smooth_character_runs
        from models.backup_context import BackupContext

        # 1. Verify ping-pong and trailing 1-msg smoothing on character runs
        runs_pingpong = [
            {
                "scene_id": "101",
                "channel_id": "1001",
                "channel_name": "event-1",
                "first_message_id": "10",
                "first_at": "2023-05-05T10:00:00+00:00",
                "last_message_id": "12",
                "last_at": "2023-05-05T10:10:00+00:00",
                "message_count": 3,
            },
            {
                "scene_id": "102",
                "channel_id": "1002",
                "channel_name": "event-2",
                "first_message_id": "13",
                "first_at": "2023-05-05T10:15:00+00:00",
                "last_message_id": "13",
                "last_at": "2023-05-05T10:15:00+00:00",
                "message_count": 1,
            },
            {
                "scene_id": "101",
                "channel_id": "1001",
                "channel_name": "event-1",
                "first_message_id": "14",
                "first_at": "2023-05-05T10:20:00+00:00",
                "last_message_id": "14",
                "last_at": "2023-05-05T10:20:00+00:00",
                "message_count": 1,
            },
            {
                "scene_id": "102",
                "channel_id": "1002",
                "channel_name": "event-2",
                "first_message_id": "15",
                "first_at": "2023-05-05T10:25:00+00:00",
                "last_message_id": "16",
                "last_at": "2023-05-05T10:30:00+00:00",
                "message_count": 2,
            },
        ]
        smoothed = _smooth_character_runs(runs_pingpong)
        self.assertEqual(len(smoothed), 2)
        self.assertEqual(smoothed[0]["channel_name"], "event-1")
        self.assertEqual(smoothed[0]["message_count"], 4)
        self.assertEqual(smoothed[1]["channel_name"], "event-2")
        self.assertEqual(smoothed[1]["message_count"], 3)

        # Verify trailing 1-msg return A(3) -> B(2) -> A(1) collapses to A(3) -> B(2)
        runs_trailing = [
            dict(smoothed[0], message_count=3),
            dict(smoothed[1], message_count=2),
            {
                "scene_id": "101",
                "channel_id": "1001",
                "channel_name": "event-1",
                "first_message_id": "17",
                "first_at": "2023-05-05T10:35:00+00:00",
                "last_message_id": "17",
                "last_at": "2023-05-05T10:35:00+00:00",
                "message_count": 1,
            },
        ]
        smoothed_tail = _smooth_character_runs(runs_trailing)
        self.assertEqual(len(smoothed_tail), 2)
        self.assertEqual(smoothed_tail[0]["channel_name"], "event-1")
        self.assertEqual(smoothed_tail[1]["channel_name"], "event-2")

        # 2. Verify moderator END vs tupper [END], 1-msg setup banner merge, and delayed cleanup END
        ctx = BackupContext.create(backup_id=TEST_BACKUP_ID)
        with BackupContext.activate(context=ctx):
            synthetic_data = {
                "channel": {
                    "id": "900001",
                    "name": "event-1",
                    "categoryId": "events_category",
                    "category": "Events",
                    "type": "GuildTextChat",
                },
                "messages": [
                    # 1-msg setup banner followed 14h later by actual RP (> 12h would split, <= 24h merges)
                    {
                        "id": "100",
                        "timestamp": "2023-06-01T00:00:00+00:00",
                        "content": "**Welcome to the Masquerade Ball!**",
                        "author": {"id": "777888999000111222", "name": "ModUser", "isBot": False},
                    },
                    {
                        "id": "101",
                        "timestamp": "2023-06-01T14:00:00+00:00",
                        "content": "Elise enters the ballroom. [END]",
                        "author": {"id": "1", "name": "Elise", "isBot": True},
                    },
                    {
                        "id": "102",
                        "timestamp": "2023-06-01T15:00:00+00:00",
                        "content": "Alrick greets her.",
                        "author": {"id": "3", "name": "Alrick", "isBot": True},
                    },
                    # Delayed moderator cleanup END 20h later closes the segment instead of starting a new 1-msg segment
                    {
                        "id": "103",
                        "timestamp": "2023-06-02T11:00:00+00:00",
                        "content": "[EVENT END]",
                        "author": {"id": "777888999000111222", "name": "ModUser", "isBot": False},
                    },
                ],
            }
            segs = detect_event_channel_segments(synthetic_data)
            self.assertEqual(len(segs), 1)
            self.assertEqual(segs[0]["status"], "closed")
            self.assertEqual(segs[0]["start"]["id"], "100")
            self.assertEqual(segs[0]["end"]["id"], "103")
            self.assertEqual(segs[0]["message_count"], 4)

    def test_event_curation_update_split_merge_and_persistence(self):
        from assign_ids import assign_ids
        from index_scenes import index_scenes
        from models.backup_context import BackupContext
        from server import (
            get_events,
            update_event,
            split_event,
            merge_events,
            UpdateEventMetadataRequest,
            SplitEventRequest,
            MergeEventsRequest,
        )

        reset_test_backup()
        seed_test_backup(TEST_BACKUP_ID)
        SceneManager.clear_cache()
        close_all_engines()

        ctx = BackupContext.create(backup_id=TEST_BACKUP_ID)
        with BackupContext.activate(context=ctx):
            assign_ids()
            index_scenes()
        SceneManager.clear_cache(TEST_BACKUP_ID)
        close_all_engines()

        # 1. Verify initial event count and channels
        res0 = get_events(TEST_BACKUP_ID, sort="asc")
        self.assertEqual(res0["total_items"], BASE_EVENTS_COUNT)
        ev1 = res0["events"][0]
        self.assertEqual(len(ev1["channels"]), BASE_EVENT_SEGMENTS_COUNT)
        ev1_pk = ev1["pk"]
        ch1_id = ev1["channels"][0]["channel_id"]
        ch2_id = ev1["channels"][1]["channel_id"]

        # 2. Update event name and channel custom names (including scene_pk key used by frontend)
        ch1_scene_pk = ev1["channels"][0]["scene_pk"]
        upd_res = update_event(
            TEST_BACKUP_ID,
            ev1_pk,
            UpdateEventMetadataRequest(
                name="Grand Opening Gala",
                channel_names={str(ch1_scene_pk): "Hotel Lobby", ch2_id: "Medical Tent"},
            ),
        )
        self.assertEqual(upd_res["name"], "Grand Opening Gala")
        self.assertTrue(upd_res["is_curated"])
        ch_by_id = {ch["channel_id"]: ch for ch in upd_res["channels"]}
        self.assertEqual(ch_by_id[ch1_id]["custom_name"], "Hotel Lobby")
        self.assertEqual(ch_by_id[ch2_id]["custom_name"], "Medical Tent")

        # Verify movement hops also reflect custom_name and first_timestamp
        for hops in upd_res["character_movements"].values():
            for hop in hops:
                self.assertIn("first_timestamp", hop)
                if hop["channel_id"] == ch1_id:
                    self.assertEqual(hop["custom_name"], "Hotel Lobby")
                elif hop["channel_id"] == ch2_id:
                    self.assertEqual(hop["custom_name"], "Medical Tent")

        # 3. Split ch2 into its own event using scene_pks (matching frontend payload)
        ch2_scene_pk = ch_by_id[ch2_id]["scene_pk"]
        split_res = split_event(
            TEST_BACKUP_ID,
            ev1_pk,
            SplitEventRequest(scene_pks=[ch2_scene_pk], new_event_name="Medical Tent Aftermath"),
        )
        self.assertEqual(split_res["status"], "success")
        rem_ev = split_res["remaining_event"]
        new_ev = split_res["new_event"]
        self.assertEqual(len(rem_ev["channels"]), BASE_EVENT_SEGMENTS_COUNT - 1)
        self.assertEqual(len(new_ev["channels"]), 1)
        self.assertTrue(rem_ev["is_curated"])
        self.assertTrue(new_ev["is_curated"])
        self.assertEqual(new_ev["name"], "Medical Tent Aftermath")

        res_after_split = get_events(TEST_BACKUP_ID, sort="asc")
        self.assertEqual(res_after_split["total_items"], BASE_EVENTS_COUNT + 1)

        # 4. Re-run index_scenes() and verify curated split & names survive re-indexing!
        with BackupContext.activate(context=ctx):
            index_scenes()
        SceneManager.clear_cache(TEST_BACKUP_ID)

        res_reindexed = get_events(TEST_BACKUP_ID, sort="asc")
        self.assertEqual(res_reindexed["total_items"], BASE_EVENTS_COUNT + 1)
        names_reindexed = {ev["name"] for ev in res_reindexed["events"] if ev.get("name")}
        self.assertIn("Grand Opening Gala", names_reindexed)
        self.assertIn("Medical Tent Aftermath", names_reindexed)

        # Find the two split events by name
        gala_ev = next(ev for ev in res_reindexed["events"] if ev.get("name") == "Grand Opening Gala")
        tent_ev = next(ev for ev in res_reindexed["events"] if ev.get("name") == "Medical Tent Aftermath")
        self.assertEqual(gala_ev["channels"][0]["custom_name"], "Hotel Lobby")
        self.assertEqual(tent_ev["channels"][0]["custom_name"], "Medical Tent")

        # 5. Merge the two events back together (using target_event_pk / source_event_pk matching frontend payload)
        merge_res = merge_events(
            TEST_BACKUP_ID,
            MergeEventsRequest(target_event_pk=gala_ev["pk"], source_event_pk=tent_ev["pk"], name="Reunited Gala"),
        )
        self.assertEqual(merge_res["status"], "success")
        merged_ev = merge_res["event"]
        self.assertEqual(merged_ev["name"], "Reunited Gala")
        self.assertTrue(merged_ev["is_curated"])
        self.assertEqual(len(merged_ev["channels"]), BASE_EVENT_SEGMENTS_COUNT)

        res_after_merge = get_events(TEST_BACKUP_ID, sort="asc")
        self.assertEqual(res_after_merge["total_items"], BASE_EVENTS_COUNT)

        # 6. Re-run index_scenes() and verify merged event survives re-indexing!
        with BackupContext.activate(context=ctx):
            index_scenes()
        SceneManager.clear_cache(TEST_BACKUP_ID)

        res_final = get_events(TEST_BACKUP_ID, sort="asc")
        self.assertEqual(res_final["total_items"], BASE_EVENTS_COUNT)
        self.assertEqual(res_final["events"][0]["name"], "Reunited Gala")
        self.assertTrue(res_final["events"][0]["is_curated"])
    def test_event_issue_flagging_auto_split_and_soft_boundary(self):
        from index_events import detect_event_channel_segments
        from db.models import IssueKind

        synthetic_data = {
            "channel": {
                "id": "900002",
                "name": "event-pool",
                "categoryId": "events_category",
                "category": "Events",
                "type": "GuildTextChat",
            },
            "messages": [
                {
                    "id": "201",
                    "timestamp": "2023-07-01T10:00:00+00:00",
                    "content": "Aria walks near the water.",
                    "author": {"id": "1", "name": "Aria", "isBot": True},
                },
                {
                    "id": "202",
                    "timestamp": "2023-07-01T10:30:00+00:00",
                    "content": "Aria sits on the lounger. [END]",
                    "author": {"id": "1", "name": "Aria", "isBot": True},
                },
                {
                    "id": "203",
                    "timestamp": "2023-07-01T11:00:00+00:00",
                    "content": "Bastian jumps into the pool with a splash!",
                    "author": {"id": "2", "name": "Bastian", "isBot": True},
                },
                {
                    "id": "204",
                    "timestamp": "2023-07-01T11:15:00+00:00",
                    "content": "Bastian swims laps.",
                    "author": {"id": "2", "name": "Bastian", "isBot": True},
                },
                # Inactivity gap >= 36 hours (40 hours later)
                {
                    "id": "205",
                    "timestamp": "2023-07-03T03:15:00+00:00",
                    "content": "Cedric arrives the next evening.",
                    "author": {"id": "3", "name": "Cedric", "isBot": True},
                },
                {
                    "id": "206",
                    "timestamp": "2023-07-03T03:45:00+00:00",
                    "content": "Cedric orders a drink.",
                    "author": {"id": "3", "name": "Cedric", "isBot": True},
                },
            ],
        }

        # 1. Unresolved: flags soft_boundary at msg 202 and auto_split at msg 205
        segs = detect_event_channel_segments(synthetic_data)
        self.assertEqual(len(segs), 2)
        seg1, seg2 = segs[0], segs[1]

        # Segment 1 issues
        issues1 = seg1.get("issues", [])
        self.assertEqual(len(issues1), 2)

        soft_iss = next(iss for iss in issues1 if iss["kind"] == IssueKind.SOFT_BOUNDARY.value)
        self.assertEqual(soft_iss["reason"], "tupper_end_tag")
        self.assertEqual(soft_iss["candidate_id"], "202")
        self.assertIn(1, soft_iss["previous_chars"])
        self.assertIn(2, soft_iss["next_chars"])

        auto_iss = next(iss for iss in issues1 if iss["kind"] == IssueKind.AUTO_SPLIT.value)
        self.assertEqual(auto_iss["reason"], "inactivity_gap")
        self.assertEqual(auto_iss["candidate_id"], "205")
        self.assertIn(1, auto_iss["previous_chars"])
        self.assertIn(2, auto_iss["previous_chars"])
        self.assertIn(3, auto_iss["next_chars"])

        # 2. Resolved decision "merged" suppresses the silence-gap cut
        segs_merged = detect_event_channel_segments(synthetic_data, resolved_decisions={"205": "merged"})
        self.assertEqual(len(segs_merged), 1)
        self.assertIn("205", segs_merged[0].get("resolved_inside", []))

    def test_event_scene_split_and_cross_event_merge(self):
        from db.models import EventModel, SceneModel
        from db.curation_service import _split_scene_at, _merge_scenes
        from assign_ids import assign_ids
        from index_scenes import index_scenes
        from models.backup_context import BackupContext

        reset_test_backup()
        seed_test_backup(TEST_BACKUP_ID)
        SceneManager.clear_cache()
        close_all_engines()

        ctx = BackupContext.create(backup_id=TEST_BACKUP_ID)
        with BackupContext.activate(context=ctx):
            assign_ids()
            index_scenes()
        SceneManager.clear_cache()
        close_all_engines()

        base_path = (DATA_ROOT / "Backups" / TEST_BACKUP_NAME).as_posix()

        with db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as session:
            ev_scene = (
                session.query(SceneModel)
                .filter(
                    SceneModel.backup_id == TEST_BACKUP_ID,
                    SceneModel.kind == "event",
                    SceneModel.event_pk.isnot(None),
                    SceneModel.message_count >= 2,
                )
                .first()
            )
            self.assertIsNotNone(ev_scene)
            orig_ev_pk = ev_scene.event_pk
            orig_ev = session.query(EventModel).filter_by(pk=orig_ev_pk).first()
            orig_key = orig_ev.event_key

            from db.session import skeleton_db_session
            from db.skeleton_models import MessageSkeletonModel
            with skeleton_db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as skel_sess:
                skels = (
                    skel_sess.query(MessageSkeletonModel)
                    .filter(
                        MessageSkeletonModel.channel_discord_id == int(ev_scene.channel.discord_id),
                        MessageSkeletonModel.message_id >= int(ev_scene.start_message_id),
                        MessageSkeletonModel.message_id <= int(ev_scene.end_message_id),
                    )
                    .order_by(MessageSkeletonModel.message_id.asc())
                    .all()
                )
                self.assertGreaterEqual(len(skels), 2)
                split_mid = str(skels[1].message_id)

            # 1. Split scene: scene2 should be assigned to a NEW event (preserving 1 scene per channel)
            s1, s2 = _split_scene_at(
                session,
                TEST_BACKUP_ID,
                base_path,
                ev_scene,
                candidate_message_id=split_mid,
            )

            self.assertEqual(s1.event_pk, orig_ev_pk)
            self.assertIsNotNone(s2.event_pk)
            self.assertNotEqual(s2.event_pk, orig_ev_pk)

            new_ev = session.query(EventModel).filter_by(pk=s2.event_pk).first()
            self.assertIsNotNone(new_ev)
            self.assertTrue(new_ev.event_key.startswith("ev-"))
            self.assertNotEqual(new_ev.event_key, orig_key)
            self.assertTrue(orig_ev.is_curated)
            self.assertTrue(new_ev.is_curated)
            self.assertIsNotNone(s2.pk)
            self.assertEqual(s2.event_pk, new_ev.pk)

            # 2. Merge scene2 back into s1 (cross-event merge)
            new_ev_pk = new_ev.pk
            merged_s1 = _merge_scenes(
                session,
                TEST_BACKUP_ID,
                base_path,
                s1,
                s2,
            )
            self.assertEqual(merged_s1.pk, s1.pk)
            deleted_ev = session.query(EventModel).filter_by(pk=new_ev_pk).first()
            self.assertIsNone(deleted_ev, "Empty event after absorbing all scenes should be deleted")

    def test_merge_events_channel_contiguity_and_validation(self):
        from datetime import datetime, timezone
        from db.models import EventModel, SceneModel, SceneIssueModel, ChannelModel
        from db.event_service import _merge_events_in_session
        from utils import exceptions as exc

        reset_test_backup()
        seed_test_backup(TEST_BACKUP_ID)
        SceneManager.clear_cache()
        close_all_engines()

        base_path = (DATA_ROOT / "Backups" / TEST_BACKUP_NAME).as_posix()

        with db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as session:
            # Create a dedicated test channel so existing channels do not collide
            channel = ChannelModel(
                backup_id=TEST_BACKUP_ID,
                discord_id="999888777",
                name="test-event-channel",
                type="GuildTextChat",
                position=999,
                path="6# Events/999# test-event-channel.json",
            )
            session.add(channel)
            session.flush()

            ev1 = EventModel(
                backup_id=TEST_BACKUP_ID,
                event_key="ev-test-1",
                start_at=datetime(2023, 1, 1, tzinfo=timezone.utc),
                end_at=datetime(2023, 1, 2, tzinfo=timezone.utc),
            )
            ev2 = EventModel(
                backup_id=TEST_BACKUP_ID,
                event_key="ev-test-2",
                start_at=datetime(2023, 1, 3, tzinfo=timezone.utc),
                end_at=datetime(2023, 1, 4, tzinfo=timezone.utc),
            )
            session.add_all([ev1, ev2])
            session.flush()

            sc1 = SceneModel(
                backup_id=TEST_BACKUP_ID,
                channel_pk=channel.pk,
                category_pk=channel.pk,
                event_pk=ev1.pk,
                kind="event",
                status="closed",
                start_message_id="1000",
                end_message_id="1001",
                start_index=0,
                end_index=2,
                start_at=datetime(2023, 1, 1, tzinfo=timezone.utc),
                end_at=datetime(2023, 1, 2, tzinfo=timezone.utc),
                start_author_id="1",
                end_author_id="1",
            )
            sc_intervene = SceneModel(
                backup_id=TEST_BACKUP_ID,
                channel_pk=channel.pk,
                category_pk=channel.pk,
                kind="scene",
                status="closed",
                start_message_id="1002",
                end_message_id="1003",
                start_index=3,
                end_index=5,
                start_at=datetime(2023, 1, 2, 12, 0, tzinfo=timezone.utc),
                end_at=datetime(2023, 1, 2, 18, 0, tzinfo=timezone.utc),
                start_author_id="2",
                end_author_id="2",
            )
            sc2 = SceneModel(
                backup_id=TEST_BACKUP_ID,
                channel_pk=channel.pk,
                category_pk=channel.pk,
                event_pk=ev2.pk,
                kind="event",
                status="closed",
                start_message_id="1004",
                end_message_id="1005",
                start_index=6,
                end_index=8,
                start_at=datetime(2023, 1, 3, tzinfo=timezone.utc),
                end_at=datetime(2023, 1, 4, tzinfo=timezone.utc),
                start_author_id="1",
                end_author_id="1",
            )
            session.add_all([sc1, sc_intervene, sc2])
            session.flush()

            # Merging ev1 and ev2 should fail because sc_intervene sits between sc1 and sc2
            with self.assertRaises(exc.ValidationError) as ctx_err:
                _merge_events_in_session(session, TEST_BACKUP_ID, [ev1.pk, ev2.pk], base_path=base_path)
            self.assertIn("cannot be merged because another scene intervenes between them", str(ctx_err.exception))

            # Delete the intervening scene
            session.delete(sc_intervene)
            session.flush()

            # Now merging ev1 and ev2 should succeed and merge sc1 and sc2 into 1 scene
            res = _merge_events_in_session(session, TEST_BACKUP_ID, [ev1.pk, ev2.pk], base_path=base_path)
            self.assertEqual(res["status"], "success")

            surviving_scenes = session.query(SceneModel).filter_by(event_pk=ev1.pk).all()
            self.assertEqual(len(surviving_scenes), 1)
            self.assertEqual(surviving_scenes[0].start_message_id, "1000")
            self.assertEqual(surviving_scenes[0].end_message_id, "1005")

            iss = session.query(SceneIssueModel).filter_by(candidate_message_id="1004").first()
            self.assertIsNotNone(iss)
            self.assertEqual(iss.resolution, "merged")






@skip_in_production_or_missing_fixture()
class TestSceneCustomNameCuration(unittest.TestCase):
    """Tests setting, updating, clearing, and re-indexing preservation of scene and session custom_name."""

    def setUp(self):
        reset_test_backup()
        seed_test_backup(TEST_BACKUP_ID)
        SceneManager.clear_cache()
        close_all_engines()

    @classmethod
    def tearDownClass(cls):
        SceneManager.clear_cache()
        close_all_engines()
        reset_test_backup()
        seed_test_backup(TEST_BACKUP_ID)

    def test_update_scene_custom_name_endpoint_and_query(self):
        from server import get_scenes, update_scene, UpdateSceneMetadataRequest
        # 1. Fetch scenes to find a target scene
        res = get_scenes(TEST_BACKUP_ID)
        scenes = res.get("scenes", [])
        self.assertTrue(len(scenes) > 0, "Expected at least one scene in test backup")

        target = scenes[0]
        s_pk = target.get("pk") or target.get("scene_pk")
        self.assertIsNotNone(s_pk)
        self.assertEqual(target.get("id"), str(s_pk))
        self.assertNotIn("scene_key", target)

        # 2. Update custom_name by stringified pk
        put_res = update_scene(
            backup_id=TEST_BACKUP_ID,
            scene_id=str(s_pk),
            req=UpdateSceneMetadataRequest(custom_name="The Grand Opening")
        )
        self.assertEqual(put_res["status"], "success")
        self.assertEqual(put_res["custom_name"], "The Grand Opening")
        self.assertEqual(put_res["scene_pk"], s_pk)
        self.assertEqual(put_res["id"], str(s_pk))

        # Verify via get_scenes
        verify_res = get_scenes(TEST_BACKUP_ID)
        matched = [s for s in verify_res["scenes"] if s["scene_pk"] == s_pk]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["custom_name"], "The Grand Opening")
        self.assertEqual(matched[0]["pk"], s_pk)

        # 3. Update custom_name by numeric pk string
        put_pk_res = update_scene(
            backup_id=TEST_BACKUP_ID,
            scene_id=str(s_pk),
            req=UpdateSceneMetadataRequest(custom_name="The Grand Reopening")
        )
        self.assertEqual(put_pk_res["custom_name"], "The Grand Reopening")

        # 4. Clear custom_name with empty string
        clear_res = update_scene(
            backup_id=TEST_BACKUP_ID,
            scene_id=str(s_pk),
            req=UpdateSceneMetadataRequest(custom_name="")
        )
        self.assertIsNone(clear_res["custom_name"])

    def test_update_session_custom_name_endpoint_and_query(self):
        from server import get_sessions, update_scene, UpdateSceneMetadataRequest, get_backup_path
        base_path = get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as session:
            scene = session.query(SceneModel).filter(
                SceneModel.backup_id == TEST_BACKUP_ID,
            ).first()
            self.assertIsNotNone(scene)
            scene.kind = "session"
            session.commit()
            s_pk = scene.pk

        # 1. Fetch sessions (use per_page=500 so all seeded sessions + converted scene appear)
        res = get_sessions(TEST_BACKUP_ID, per_page=500)
        sessions = res.get("sessions", [])
        self.assertTrue(len(sessions) > 0, "Expected at least one session in test backup")

        target = [s for s in sessions if s["scene_pk"] == s_pk][0]
        self.assertEqual(target["pk"], s_pk)

        # 2. Update custom_name
        put_res = update_scene(
            backup_id=TEST_BACKUP_ID,
            scene_id=str(s_pk),
            req=UpdateSceneMetadataRequest(custom_name="Late Night Banter")
        )
        self.assertEqual(put_res["custom_name"], "Late Night Banter")

        # 3. Verify via get_sessions
        verify_res = get_sessions(TEST_BACKUP_ID, per_page=500)
        matched = [s for s in verify_res["sessions"] if s["scene_pk"] == s_pk]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["custom_name"], "Late Night Banter")

    def test_update_scene_not_found(self):
        from server import update_scene, UpdateSceneMetadataRequest
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as ctx:
            update_scene(
                backup_id=TEST_BACKUP_ID,
                scene_id="invalid-key-9999",
                req=UpdateSceneMetadataRequest(custom_name="Does Not Matter")
            )
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertIn("not found", ctx.exception.detail.lower())

    def test_search_scenes_by_custom_name(self):
        from server import get_scenes, update_scene, UpdateSceneMetadataRequest
        # Fetch scenes
        scenes = get_scenes(TEST_BACKUP_ID)["scenes"]
        self.assertTrue(len(scenes) >= 2)
        s_target = scenes[0]
        update_scene(
            backup_id=TEST_BACKUP_ID,
            scene_id=str(s_target["scene_pk"]),
            req=UpdateSceneMetadataRequest(custom_name="Super Secret Rendezvous")
        )

        # Search matching custom_name
        search_res = get_scenes(TEST_BACKUP_ID, search="Secret")
        self.assertEqual(len(search_res["scenes"]), 1)
        self.assertEqual(search_res["scenes"][0]["scene_pk"], s_target["scene_pk"])
        self.assertEqual(search_res["scenes"][0]["custom_name"], "Super Secret Rendezvous")

        # Search with non-matching term
        empty_res = get_scenes(TEST_BACKUP_ID, search="TermThatDoesNotExistAnywhere123")
        self.assertEqual(len(empty_res["scenes"]), 0)
        self.assertEqual(empty_res["total_items"], 0)

    def test_sort_scenes_and_sessions(self):
        from server import get_scenes, get_sessions, get_backup_path
        # Sort scenes asc vs desc
        asc_res = get_scenes(TEST_BACKUP_ID, sort="asc")["scenes"]
        desc_res = get_scenes(TEST_BACKUP_ID, sort="desc")["scenes"]
        self.assertTrue(len(asc_res) >= 2)
        self.assertEqual(len(asc_res), len(desc_res))
        self.assertLessEqual(asc_res[0]["start"]["timestamp"], asc_res[-1]["start"]["timestamp"])
        self.assertGreaterEqual(desc_res[0]["start"]["timestamp"], desc_res[-1]["start"]["timestamp"])
        self.assertEqual(asc_res[0]["scene_pk"], desc_res[-1]["scene_pk"])

        # Convert 2 scenes to session to verify session sorting as well
        base_path = get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as session:
            scs = session.query(SceneModel).filter(SceneModel.backup_id == TEST_BACKUP_ID).limit(2).all()
            for sc in scs:
                sc.kind = "session"
            session.commit()

        sess_desc = get_sessions(TEST_BACKUP_ID, sort="desc")["sessions"]
        self.assertGreaterEqual(len(sess_desc), 2)
        for i in range(len(sess_desc) - 1):
            self.assertGreaterEqual(sess_desc[i]["start"]["timestamp"], sess_desc[i + 1]["start"]["timestamp"])

    def test_scene_custom_name_preserved_across_reindexing(self):
        from server import get_backup_path
        from db.models import ChannelModel
        base_path = get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as session:
            scene = session.query(SceneModel).filter(
                SceneModel.backup_id == TEST_BACKUP_ID,
                SceneModel.kind == "scene",
            ).first()
            self.assertIsNotNone(scene)
            scene.custom_name = "Preserved Scene Title"
            target_chan_pk = scene.channel_pk
            target_start_mid = scene.start_message_id
            target_end_mid = scene.end_message_id
            target_start_idx = scene.start_index
            target_end_idx = scene.end_index
            target_start_at = scene.start_at
            target_end_at = scene.end_at
            target_start_author = scene.start_author_id
            target_end_author = scene.end_author_id
            chan = session.query(ChannelModel).filter_by(pk=target_chan_pk).first()
            chan_discord_id = chan.discord_id
            session.commit()

        # Simulate re-indexing by invoking save_indexed_scenes with matching message boundaries
        dummy_indexed = [{
            "kind": "scene",
            "channelId": chan_discord_id,
            "status": "closed",
            "start": {
                "id": target_start_mid,
                "timestamp": target_start_at.isoformat(),
                "index": target_start_idx,
                "authorID": target_start_author,
                "content": "Start message",
            },
            "end": {
                "id": target_end_mid,
                "timestamp": target_end_at.isoformat(),
                "index": target_end_idx,
                "authorID": target_end_author,
                "content": "End message",
            },
            "characters": [],
        }]

        from db.scene_service import save_indexed_scenes
        save_indexed_scenes(TEST_BACKUP_ID, base_path, dummy_indexed)

        # Check that the custom_name was preserved on the freshly saved scene!
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as session:
            restored = session.query(SceneModel).filter(
                SceneModel.backup_id == TEST_BACKUP_ID,
                SceneModel.kind == "scene",
                SceneModel.start_message_id == target_start_mid,
            ).first()
            self.assertIsNotNone(restored)
            self.assertEqual(restored.custom_name, "Preserved Scene Title")


@skip_in_production_or_missing_fixture()
class TestSceneMergeAdjacentCuration(unittest.TestCase):
    """Tests merging adjacent scenes/sessions, neighbor boundary checks, issue resolution, and curator warnings."""

    @staticmethod
    def _barside_scenes(session):
        return (
            session.query(SceneModel)
            .join(ChannelModel, SceneModel.channel_pk == ChannelModel.pk)
            .filter(SceneModel.backup_id == TEST_BACKUP_ID, ChannelModel.name == CH_PUB_COUNTER_NAME)
            .order_by(SceneModel.start_index.asc())
            .all()
        )

    def setUp(self):
        from datetime import datetime, timezone
        reset_test_backup()
        seed_test_backup(TEST_BACKUP_ID)
        base_path = t.get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as session:
            barside = self._barside_scenes(session)
            sc1 = barside[0] if len(barside) >= 1 else None
            sc2 = barside[1] if len(barside) >= 2 else None
            if sc1 and sc2:
                session.add(SceneIssueModel(
                    backup_id=TEST_BACKUP_ID,
                    scene_pk=sc1.pk,
                    next_scene_pk=sc2.pk,
                    kind="auto_split",
                    reason="separate_roster",
                    candidate_message_id=str(sc2.start_message_id),
                    candidate_index=sc2.start_index,
                    candidate_excerpt=sc2.start_excerpt,
                    created_at=sc1.start_at or datetime.now(timezone.utc),
                ))
            session.commit()

    def test_merge_neighbors_first_and_last_scenes(self):
        base_path = t.get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as session:
            barside = self._barside_scenes(session)
            sc1 = barside[0]
            last_barside = barside[-1]
            sc1_id = str(sc1.pk)
            sc_last_id = str(last_barside.pk)

        # Scene 1 is first in channel
        res1 = get_scene_merge_neighbors(TEST_BACKUP_ID, sc1_id)
        self.assertEqual(res1["status"], "success")
        self.assertFalse(res1["prev"]["exists"])
        self.assertFalse(res1["prev"]["can_merge"])
        self.assertEqual(res1["prev"]["disabled_reason"], "First scene in channel")
        self.assertTrue(res1["next"]["exists"])
        self.assertTrue(res1["next"]["can_merge"])

        # Last scene in channel
        res_last = get_scene_merge_neighbors(TEST_BACKUP_ID, sc_last_id)
        self.assertEqual(res_last["status"], "success")
        self.assertTrue(res_last["prev"]["exists"])
        self.assertTrue(res_last["prev"]["can_merge"])
        self.assertFalse(res_last["next"]["exists"])
        self.assertFalse(res_last["next"]["can_merge"])
        self.assertEqual(res_last["next"]["disabled_reason"], "Last scene in channel")

        # Merging first scene with 'prev' must fail
        from fastapi import HTTPException
        with self.assertRaises(HTTPException) as ctx_prev:
            merge_scene(TEST_BACKUP_ID, sc1_id, MergeSceneRequest(direction="prev"))
        self.assertEqual(ctx_prev.exception.status_code, 400)

        # Merging last scene with 'next' must fail
        with self.assertRaises(HTTPException) as ctx_next:
            merge_scene(TEST_BACKUP_ID, sc_last_id, MergeSceneRequest(direction="next"))
        self.assertEqual(ctx_next.exception.status_code, 400)

    def test_merge_adjacent_resolves_existing_issue(self):
        base_path = t.get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as session:
            barside = self._barside_scenes(session)
            sc1, sc2 = barside[0], barside[1]
            sc1_id = str(sc1.pk)
            iss = (
                session.query(SceneIssueModel)
                .filter(
                    SceneIssueModel.backup_id == TEST_BACKUP_ID,
                    SceneIssueModel.scene_pk == sc1.pk,
                    SceneIssueModel.next_scene_pk == sc2.pk,
                )
                .first()
            )
            self.assertIsNotNone(iss)
            iss_pk = iss.pk

        # Scene 1 and Scene 2 are separated by existing auto_split issue
        res = merge_scene(TEST_BACKUP_ID, sc1_id, MergeSceneRequest(direction="next"))
        self.assertEqual(res["status"], "success")
        self.assertEqual(res["merged_scene"]["pk"], int(sc1_id))

        with db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as session:
            updated_iss = session.query(SceneIssueModel).filter_by(pk=iss_pk).first()
            self.assertIsNotNone(updated_iss)
            self.assertEqual(updated_iss.resolution, "merged")
            self.assertIsNotNone(updated_iss.resolved_at)
            self.assertEqual(updated_iss.scene_pk, int(sc1_id))
            self.assertIsNone(updated_iss.next_scene_pk)

    def test_merge_adjacent_without_issue_creates_resolved_issue_and_can_undo(self):
        base_path = t.get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as session:
            barside = self._barside_scenes(session)
            sc2, sc3 = barside[1], barside[2]
            # Clear any auto-detected issue between sc2 and sc3 to test the no-issue manual merge path
            session.query(SceneIssueModel).filter(
                SceneIssueModel.backup_id == TEST_BACKUP_ID,
                SceneIssueModel.scene_pk == sc2.pk,
                SceneIssueModel.next_scene_pk == sc3.pk,
            ).delete(synchronize_session=False)
            session.commit()
            sc2_id = str(sc2.pk)
            sc3_start_mid = str(sc3.start_message_id)

        # Merge Scene 2 with next (Scene 3) where no issue currently exists
        res = merge_scene(TEST_BACKUP_ID, sc2_id, MergeSceneRequest(direction="next"))
        self.assertEqual(res["status"], "success")

        # Verify a resolved issue was created connecting them
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as session:
            new_iss = (
                session.query(SceneIssueModel)
                .filter(
                    SceneIssueModel.backup_id == TEST_BACKUP_ID,
                    SceneIssueModel.candidate_message_id == sc3_start_mid,
                )
                .first()
            )
            self.assertIsNotNone(new_iss)
            self.assertEqual(new_iss.resolution, "merged")
            self.assertEqual(new_iss.reason, "manual")
            self.assertIsNotNone(new_iss.resolved_at)
            self.assertEqual(new_iss.scene_pk, int(sc2_id))
            self.assertIsNone(new_iss.next_scene_pk)
            # Verify participants are character char_id (not internal SQLite character_pk)
            self.assertIsInstance(new_iss.previous_chars, list)
            self.assertIsInstance(new_iss.next_chars, list)
            created_iss_pk = new_iss.pk

        # Check get_scene_issues returns resolved issue with correct reason and mapped character names
        issues_resp = get_scene_issues(TEST_BACKUP_ID, status="resolved")
        matching = [i for i in issues_resp["issues"] if i["id"] == created_iss_pk]
        self.assertEqual(len(matching), 1)
        self.assertEqual(matching[0]["reason"], "manual")
        self.assertIsInstance(matching[0]["previous_char_names"], list)
        self.assertIsInstance(matching[0]["next_char_names"], list)

        # Ensure repeated calls do not mutate or shuffle participants across page loads
        issues_resp_second = get_scene_issues(TEST_BACKUP_ID, status="resolved")
        matching_second = [i for i in issues_resp_second["issues"] if i["id"] == created_iss_pk]
        self.assertEqual(matching[0]["previous_char_names"], matching_second[0]["previous_char_names"])
        self.assertEqual(matching[0]["next_char_names"], matching_second[0]["next_char_names"])

        # Test undoing the merge via reopen_scene_issue
        reopen_res = reopen_scene_issue(TEST_BACKUP_ID, created_iss_pk)
        self.assertEqual(reopen_res["status"], "success")
        self.assertTrue(reopen_res.get("reopened") or reopen_res.get("action_performed") is not None)

        with db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as session:
            reopened_iss = session.query(SceneIssueModel).filter_by(pk=created_iss_pk).first()
            self.assertIsNone(reopened_iss.resolved_at)
            self.assertIsNone(reopened_iss.resolution)

    def test_merge_curator_split_requires_confirmation_and_force(self):
        base_path = t.get_backup_path(TEST_BACKUP_ID)
        with db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as session:
            barside = self._barside_scenes(session)
            sc1, sc2 = barside[0], barside[1]
            sc1_id = str(sc1.pk)
            iss = (
                session.query(SceneIssueModel)
                .filter(
                    SceneIssueModel.backup_id == TEST_BACKUP_ID,
                    SceneIssueModel.scene_pk == sc1.pk,
                    SceneIssueModel.next_scene_pk == sc2.pk,
                )
                .first()
            )
            self.assertIsNotNone(iss)
            iss.reason = "manual"
            iss.resolution = "split"
            iss_pk = iss.pk
            session.commit()

        # Check neighbors endpoint detects curator split
        neighbors = get_scene_merge_neighbors(TEST_BACKUP_ID, sc1_id)
        self.assertTrue(neighbors["next"]["is_curator_split"])
        self.assertIsNotNone(neighbors["next"]["warning"])

        # Attempting merge without force returns requires_confirmation
        warn_res = merge_scene(TEST_BACKUP_ID, sc1_id, MergeSceneRequest(direction="next", force=False))
        self.assertEqual(warn_res["status"], "requires_confirmation")
        self.assertIn("separated by a curator", warn_res["warning"])

        # Merging with force=True proceeds successfully
        force_res = merge_scene(TEST_BACKUP_ID, sc1_id, MergeSceneRequest(direction="next", force=True))
        self.assertEqual(force_res["status"], "success")

        with db_session(backup_id=TEST_BACKUP_ID, backup_path=base_path) as session:
            merged_iss = session.query(SceneIssueModel).filter_by(pk=iss_pk).first()
            self.assertEqual(merged_iss.resolution, "merged")


@skip_in_production_or_missing_fixture()
class TestBackuplessCurationWorkflows(unittest.TestCase):
    """
    Pure Backupless Curation tests with ZERO .json files in Data/.
    Verifies Snowflake-ordered splits, manual splits, overrides, ignores, reopens,
    kept 0-skeleton-read fast path, event merges, excerpt truncation, and SeenDiscordUser links.
    """

    TEST_BACKUP_ID = TEST_BACKUP_ID

    def tearDown(self):
        SceneManager.clear_cache()
        close_all_engines()

    def _create_backupless_tmp_backup(self, tmpdir: str) -> Path:
        import shutil
        from db.models import BackupModel
        from tests.seed_test_backup import seed_test_backup

        clean_dir = DATA_ROOT / "Backups" / TEST_SEED_DIR_NAME
        tmp_backup = Path(tmpdir) / f"{TEST_BACKUP_NAME}-backupless"
        shutil.copytree(clean_dir, tmp_backup)

        seed_test_backup(
            backup_id=self.TEST_BACKUP_ID,
            backup_path=str(tmp_backup),
            storage_mode="full",
            include_scenes=True,
            include_skeletons=True,
        )
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=str(tmp_backup)) as session:
            b_row = session.query(BackupModel).filter_by(backup_id=self.TEST_BACKUP_ID).one()
            b_row.storage_mode = "backupless"
            session.commit()
        close_all_engines()

        # Remove Data/ completely so zero channel JSON files exist on disk
        data_dir = tmp_backup / "Data"
        if data_dir.exists():
            shutil.rmtree(data_dir)
        self.assertEqual(list(tmp_backup.glob("Data/**/*.json")), [])
        return tmp_backup

    def test_backupless_split_manual_split_override_ignore_reopen_kept_and_event_merge(self):
        import tempfile
        from unittest.mock import patch

        with tempfile.TemporaryDirectory() as tmpdir:
            try:
                tmp_backup = self._create_backupless_tmp_backup(tmpdir)
                with patch.dict(os.environ, {"DISCORD_TOKEN": ""}, clear=False):
                    self._run_backupless_checks(str(tmp_backup))
            finally:
                SceneManager.clear_cache()
                close_all_engines()

    def _run_backupless_checks(self, base_path: str):
        from datetime import datetime, timezone
        from unittest.mock import patch
        from db import curation_service, event_service
        from db.models import BackupModel, ChannelModel, EventModel, SceneKind, SceneParticipantModel, SeenDiscordUserModel
        from db.session import skeleton_db_session
        from db.skeleton_models import MessageSkeletonModel
        from find_writer_links import find_writer_link_suggestions
        from utils.tricks import format_excerpt

        # Verify storage_mode == "backupless" and Data/ has 0 JSONs
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            backup = session.query(BackupModel).filter_by(backup_id=self.TEST_BACKUP_ID).first()
            self.assertEqual(backup.storage_mode, "backupless")
            server_id = str(backup.server_id or self.TEST_BACKUP_ID)

            # 1. Pick an RP scene with >= 4 messages for _split_scene_at + _merge_scenes
            rp_scene = (
                session.query(SceneModel)
                .filter(
                    SceneModel.backup_id == self.TEST_BACKUP_ID,
                    SceneModel.kind == SceneKind.SCENE.value,
                    SceneModel.message_count >= 4,
                )
                .first()
            )
            self.assertIsNotNone(rp_scene)
            orig_count = rp_scene.message_count
            orig_end = rp_scene.end_message_id

            with skeleton_db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as skel_sess:
                skels = (
                    skel_sess.query(MessageSkeletonModel)
                    .filter(
                        MessageSkeletonModel.channel_discord_id == int(rp_scene.channel.discord_id),
                        MessageSkeletonModel.message_id >= int(rp_scene.start_message_id),
                        MessageSkeletonModel.message_id <= int(rp_scene.end_message_id),
                    )
                    .order_by(MessageSkeletonModel.message_id.asc())
                    .all()
                )
                self.assertGreaterEqual(len(skels), 4)
                split_mid = str(skels[2].message_id)
                manual_mid = str(skels[1].message_id)

            s1, s2 = curation_service._split_scene_at(
                session, self.TEST_BACKUP_ID, base_path, rp_scene, candidate_message_id=split_mid
            )
            self.assertEqual(s1.message_count + s2.message_count, orig_count)
            self.assertEqual(s2.start_message_id, split_mid)

            merged = curation_service._merge_scenes(session, self.TEST_BACKUP_ID, base_path, s1, s2)
            self.assertEqual(merged.message_count, orig_count)
            self.assertEqual(merged.end_message_id, orig_end)
            rp_chan_discord = str(merged.channel.discord_id)
            rp_chan_pk = merged.channel_pk
            rp_scene_start_mid = str(merged.start_message_id)
            rp_scene_pk = merged.pk
            session.commit()

        # 2. Manual split via Discord link with 0 JSON files
        link = f"https://discord.com/channels/{server_id}/{rp_chan_discord}/{manual_mid}"
        manual_res = curation_service.create_manual_scene_split(
            self.TEST_BACKUP_ID, base_path, discord_link=link, note="Backupless split"
        )
        self.assertEqual(manual_res["action"], "split")
        manual_issue_id = manual_res["issue_id"]
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            ms1 = session.query(SceneModel).filter_by(pk=manual_res["scene_pk"]).first()
            ms2 = session.query(SceneModel).filter_by(pk=manual_res["next_scene_pk"]).first()
            miss = session.query(SceneIssueModel).filter_by(pk=manual_issue_id).first()
            self.assertEqual(ms1.message_count + ms2.message_count, orig_count)
            self.assertIsNone(miss.candidate_index)
            self.assertEqual(miss.candidate_message_id, manual_mid)

        curation_service.reopen_scene_issue(self.TEST_BACKUP_ID, base_path, manual_issue_id)

        # 3. Override resolution (with content & with override_content=None) + skeleton immutability
        long_text = "x" * 300
        truncated_excerpt = format_excerpt(long_text)
        self.assertIn("[...]", truncated_excerpt)
        self.assertEqual(len(truncated_excerpt), 247)

        with skeleton_db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as skel_sess:
            target_skel = (
                skel_sess.query(MessageSkeletonModel)
                .filter(
                    MessageSkeletonModel.channel_discord_id == int(rp_chan_discord),
                    MessageSkeletonModel.message_id == int(manual_mid),
                )
                .first()
            )
            boundary_skel = (
                skel_sess.query(MessageSkeletonModel)
                .filter(
                    MessageSkeletonModel.channel_discord_id == int(rp_chan_discord),
                    MessageSkeletonModel.message_id == int(rp_scene_start_mid),
                )
                .first()
            )
            orig_target_snapshot = (target_skel.author_id, target_skel.timestamp_unix, target_skel.flags)
            orig_boundary_snapshot = (boundary_skel.author_id, boundary_skel.timestamp_unix, boundary_skel.flags)

        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            session.query(FlaggedMessageModel).filter(
                FlaggedMessageModel.backup_id == self.TEST_BACKUP_ID,
                FlaggedMessageModel.message_id.in_([manual_mid, rp_scene_start_mid]),
            ).delete(synchronize_session=False)
            session.add_all([
                FlaggedMessageModel(
                    backup_id=self.TEST_BACKUP_ID,
                    message_id=manual_mid,
                    channel_pk=rp_chan_pk,
                    kind=FlaggedKind.OOC_MESSAGE.value,
                    content=truncated_excerpt,
                    is_excerpt_truncated=(len(long_text) > 250),
                    author={"id": "555", "name": "Tester"},
                    flagged_at=datetime.now(timezone.utc),
                ),
                FlaggedMessageModel(
                    backup_id=self.TEST_BACKUP_ID,
                    message_id=rp_scene_start_mid,
                    channel_pk=rp_chan_pk,
                    kind=FlaggedKind.OOC_BOUNDARY.value,
                    content="Boundary line",
                    is_excerpt_truncated=False,
                    author={"id": "555", "name": "Tester"},
                    flagged_at=datetime.now(timezone.utc),
                ),
            ])
            session.commit()

        # 3a. Resolve override with new content -> sets override_flags
        curation_service.resolve_flagged_message(
            self.TEST_BACKUP_ID,
            base_path,
            message_id=manual_mid,
            resolution=FlaggedResolution.OVERRIDE.value,
            override_content="OOC chatter [ooc]",
            override_author={"id": "42", "name": "Tester"},
        )
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            fm_ov = session.query(FlaggedMessageModel).filter_by(
                backup_id=self.TEST_BACKUP_ID, message_id=manual_mid
            ).first()
            self.assertEqual(fm_ov.resolution, FlaggedResolution.OVERRIDE.value)
            self.assertIsNotNone(fm_ov.override_flags)
            self.assertTrue(fm_ov.is_excerpt_truncated)

        # 3b. Resolve override with override_content=None -> author-only override, override_flags stays None
        curation_service.reopen_flagged_message(self.TEST_BACKUP_ID, base_path, message_id=manual_mid)
        curation_service.resolve_flagged_message(
            self.TEST_BACKUP_ID,
            base_path,
            message_id=manual_mid,
            resolution=FlaggedResolution.OVERRIDE.value,
            override_content=None,
            override_author={"id": "42", "name": "Tester"},
        )
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            fm_auth = session.query(FlaggedMessageModel).filter_by(
                backup_id=self.TEST_BACKUP_ID, message_id=manual_mid
            ).first()
            self.assertIsNone(fm_auth.override_content)
            self.assertIsNone(fm_auth.override_flags)
            self.assertEqual((fm_auth.override_author or {}).get("id"), "42")

        # 4. Resolve "kept" -> MUST do 0 skeleton reads
        with patch("db.session.get_skeleton_engine", side_effect=AssertionError("kept must not read skeletons.sqlite")), \
             patch("db.session.skeleton_db_session", side_effect=AssertionError("kept must not open skeleton session")):
            curation_service.resolve_flagged_message(
                self.TEST_BACKUP_ID,
                base_path,
                message_id=manual_mid,
                resolution=FlaggedResolution.KEPT.value,
            )

        # 5. Resolve "ignored" on boundary -> shrinks scene via Snowflakes, then reopen restores it
        curation_service.resolve_flagged_message(
            self.TEST_BACKUP_ID,
            base_path,
            message_id=rp_scene_start_mid,
            resolution=FlaggedResolution.IGNORED.value,
        )
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            shrunk = session.query(SceneModel).filter_by(pk=rp_scene_pk).first()
            self.assertGreater(int(shrunk.start_message_id), int(rp_scene_start_mid))
            self.assertEqual(shrunk.message_count, orig_count - 1)

        curation_service.reopen_flagged_message(self.TEST_BACKUP_ID, base_path, message_id=rp_scene_start_mid)
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            restored_sc = session.query(SceneModel).filter_by(pk=rp_scene_pk).first()
            self.assertEqual(restored_sc.start_message_id, rp_scene_start_mid)
            self.assertEqual(restored_sc.message_count, orig_count)

        # Assert message_skeletons rows remained strictly immutable across all curation ops!
        with skeleton_db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as skel_sess:
            target_after = (
                skel_sess.query(MessageSkeletonModel)
                .filter(
                    MessageSkeletonModel.channel_discord_id == int(rp_chan_discord),
                    MessageSkeletonModel.message_id == int(manual_mid),
                )
                .first()
            )
            boundary_after = (
                skel_sess.query(MessageSkeletonModel)
                .filter(
                    MessageSkeletonModel.channel_discord_id == int(rp_chan_discord),
                    MessageSkeletonModel.message_id == int(rp_scene_start_mid),
                )
                .first()
            )
            self.assertEqual((target_after.author_id, target_after.timestamp_unix, target_after.flags), orig_target_snapshot)
            self.assertEqual((boundary_after.author_id, boundary_after.timestamp_unix, boundary_after.flags), orig_boundary_snapshot)

        # 6. Event merge in pure backupless mode
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            ev_chan = ChannelModel(
                backup_id=self.TEST_BACKUP_ID,
                discord_id="888777666",
                name="backupless-ev-chan",
                type="GuildTextChat",
                position=888,
                path="6# Events/888# backupless-ev-chan.json",
            )
            session.add(ev_chan)
            session.flush()
            ev_a = EventModel(
                backup_id=self.TEST_BACKUP_ID,
                event_key="ev-bl-1",
                start_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
                end_at=datetime(2024, 1, 2, tzinfo=timezone.utc),
            )
            ev_b = EventModel(
                backup_id=self.TEST_BACKUP_ID,
                event_key="ev-bl-2",
                start_at=datetime(2024, 1, 3, tzinfo=timezone.utc),
                end_at=datetime(2024, 1, 4, tzinfo=timezone.utc),
            )
            session.add_all([ev_a, ev_b])
            session.flush()
            esc1 = SceneModel(
                backup_id=self.TEST_BACKUP_ID,
                channel_pk=ev_chan.pk,
                category_pk=ev_chan.pk,
                event_pk=ev_a.pk,
                kind=SceneKind.EVENT.value,
                status="closed",
                start_message_id="2000",
                end_message_id="2001",
                message_count=2,
                start_at=datetime(2024, 1, 1, tzinfo=timezone.utc),
                end_at=datetime(2024, 1, 2, tzinfo=timezone.utc),
                start_author_id="1",
                end_author_id="1",
            )
            esc2 = SceneModel(
                backup_id=self.TEST_BACKUP_ID,
                channel_pk=ev_chan.pk,
                category_pk=ev_chan.pk,
                event_pk=ev_b.pk,
                kind=SceneKind.EVENT.value,
                status="closed",
                start_message_id="2002",
                end_message_id="2003",
                message_count=2,
                start_at=datetime(2024, 1, 3, tzinfo=timezone.utc),
                end_at=datetime(2024, 1, 4, tzinfo=timezone.utc),
                start_author_id="1",
                end_author_id="1",
            )
            session.add_all([esc1, esc2])
            session.flush()

            merge_ev_res = event_service._merge_events_in_session(
                session, self.TEST_BACKUP_ID, [ev_a.pk, ev_b.pk], base_path=base_path
            )
            self.assertEqual(merge_ev_res["status"], "success")
            merged_ev_scene = session.query(SceneModel).filter_by(event_pk=ev_a.pk).one()
            self.assertEqual(merged_ev_scene.start_message_id, "2000")
            self.assertEqual(merged_ev_scene.end_message_id, "2003")

            # 7. SeenDiscordUserModel drives writer link suggestions with 0 JSON files
            seen_count = session.query(SeenDiscordUserModel).filter_by(backup_id=self.TEST_BACKUP_ID).count()
            self.assertGreater(seen_count, 0)
            suggestions = find_writer_link_suggestions(self.TEST_BACKUP_ID, base_path)
            self.assertIsInstance(suggestions, list)
            if suggestions:
                self.assertIn("is_current_member", suggestions[0])
                self.assertIn("message_count", suggestions[0])


@skip_in_production_or_missing_fixture()
class TestFlaggedMessageHydration(unittest.TestCase):
    """Tests full-content hydration API, TTL cache, and RBAC/audit."""

    TEST_BACKUP_ID = TEST_BACKUP_ID

    def setUp(self):
        reset_test_backup()
        close_all_engines()
        SceneManager.clear_cache()
        from tests.seed_test_backup import seed_test_backup
        seed_test_backup(self.TEST_BACKUP_ID)
        import server as server_mod
        server_mod._FULL_CONTENT_CACHE.clear()

    def tearDown(self):
        SceneManager.clear_cache()
        close_all_engines()
        reset_test_backup()

    def test_full_content_hydration_full_and_backupless_modes(self):
        import json
        import shutil
        from datetime import datetime, timezone
        from fastapi import HTTPException
        from unittest.mock import patch
        import server as server_mod
        from db.models import BackupModel, ChannelModel
        from db.skeleton_models import MessageSkeletonModel, SkeletonFlags
        from db.session import skeleton_db_session
        from db.audit_models import AuditLog
        from db.session import audit_db_session
        from tests.test_env import INSTANCE_ADMIN_DISCORD_ID, STRONG_TEST_SECRET, make_jwt, make_test_client

        base_path = t.get_backup_path(self.TEST_BACKUP_ID)
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            ch = session.query(ChannelModel).filter(
                ChannelModel.backup_id == self.TEST_BACKUP_ID,
                ChannelModel.type != "GuildCategory",
            ).first()
            self.assertIsNotNone(ch)
            ch_pk = ch.pk
            ch_discord_id = str(ch.discord_id)
            ch_rel_path = str(ch.path)

            fm = FlaggedMessageModel(
                backup_id=self.TEST_BACKUP_ID,
                channel_pk=ch_pk,
                message_id="900000000000000123",
                kind=FlaggedKind.FAILED_TUPPER.value,
                content="Head excerpt\n[...]\nTail excerpt",
                is_excerpt_truncated=True,
                author={"id": "777", "name": "HumanUser"},
                flagged_at=datetime.now(timezone.utc),
            )
            session.add(fm)
            session.flush()
            fm_pk = fm.pk
            session.commit()

        # Ensure skeleton row exists for 404 IS_DELETED test
        with skeleton_db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as skel_sess:
            skel_sess.add(
                MessageSkeletonModel(
                    channel_discord_id=int(ch_discord_id),
                    message_id=900000000000000123,
                    author_id=777,
                    timestamp_unix=1700000000,
                    flags=int(SkeletonFlags.IS_DEFAULT),
                )
            )
            skel_sess.commit()

        # 1. Full mode: write/update local JSON and verify offline hydration
        json_file = Path(base_path) / "Data" / ch_rel_path
        json_file.parent.mkdir(parents=True, exist_ok=True)
        json_file.write_text(
            json.dumps(
                {
                    "channel": {"id": ch_discord_id, "name": "test"},
                    "messages": [
                        {
                            "id": "900000000000000123",
                            "content": "Full untruncated message content from local JSON",
                            "is_deleted": False,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            b = session.query(BackupModel).filter_by(backup_id=self.TEST_BACKUP_ID).one()
            b.storage_mode = "full"
            session.commit()

        res_full_by_pk = server_mod.get_flagged_message_full_content(self.TEST_BACKUP_ID, str(fm_pk))
        self.assertTrue(res_full_by_pk["hydrated"])
        self.assertFalse(res_full_by_pk["is_truncated"])
        self.assertEqual(res_full_by_pk["source"], "local_json")
        self.assertEqual(res_full_by_pk["content"], "Full untruncated message content from local JSON")

        # Verify audit entry was emitted
        with audit_db_session(backup_dir=base_path) as a_sess:
            aud = a_sess.query(AuditLog).filter(AuditLog.action == "flagged_message.hydrate").all()
            self.assertGreaterEqual(len(aud), 1)

        # 2. Switch to backupless mode and remove Data/ JSONs
        data_dir = Path(base_path) / "Data"
        if data_dir.exists():
            shutil.rmtree(data_dir)
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            b = session.query(BackupModel).filter_by(backup_id=self.TEST_BACKUP_ID).one()
            b.storage_mode = "backupless"
            session.commit()

        # 2a. Missing DISCORD_TOKEN -> excerpt_fallback
        with patch.dict(os.environ, {"DISCORD_TOKEN": ""}, clear=False):
            res_no_tok = server_mod.get_flagged_message_full_content(self.TEST_BACKUP_ID, "900000000000000123")
            self.assertFalse(res_no_tok["hydrated"])
            self.assertTrue(res_no_tok["is_truncated"])
            self.assertEqual(res_no_tok["source"], "excerpt_fallback")
            self.assertEqual(res_no_tok["content"], "Head excerpt\n[...]\nTail excerpt")

        # 2b. With DISCORD_TOKEN -> Discord fetch + 5-min TTL cache hit on 2nd call
        fetch_calls = []

        def _fake_fetch(b_id, b_path, cid, mid, tok):
            fetch_calls.append((b_id, cid, mid))
            return {"id": mid, "content": "Hydrated full text from Discord REST API"}

        with patch.dict(os.environ, {"DISCORD_TOKEN": "bot-secret-token"}, clear=False), patch.object(
            server_mod, "_fetch_flagged_message_from_discord", side_effect=_fake_fetch
        ):
            res_api_1 = server_mod.get_flagged_message_full_content(self.TEST_BACKUP_ID, "900000000000000123")
            res_api_2 = server_mod.get_flagged_message_full_content(self.TEST_BACKUP_ID, str(fm_pk))

        self.assertEqual(len(fetch_calls), 1, "Second hydration call must be served from 5-min TTL cache")
        self.assertTrue(res_api_1["hydrated"])
        self.assertEqual(res_api_1["source"], "discord_api")
        self.assertEqual(res_api_1["content"], "Hydrated full text from Discord REST API")
        self.assertEqual(res_api_2["content"], "Hydrated full text from Discord REST API")

        # 2c. Discord 404 -> marks IS_DELETED in skeletons.sqlite and returns deleted_fallback
        server_mod._FULL_CONTENT_CACHE.clear()

        def _fake_404(b_id, b_path, cid, mid, tok):
            with skeleton_db_session(backup_id=b_id, backup_path=b_path) as sk_s:
                row = sk_s.query(MessageSkeletonModel).filter_by(
                    channel_discord_id=int(cid), message_id=int(mid)
                ).one()
                row.flags = int(row.flags or 0) | int(SkeletonFlags.IS_DELETED)
            return None

        with patch.dict(os.environ, {"DISCORD_TOKEN": "bot-secret-token"}, clear=False), patch.object(
            server_mod, "_fetch_flagged_message_from_discord", side_effect=_fake_404
        ):
            res_404 = server_mod.get_flagged_message_full_content(self.TEST_BACKUP_ID, "900000000000000123")

        self.assertFalse(res_404["hydrated"])
        self.assertTrue(res_404["is_deleted"])
        self.assertEqual(res_404["source"], "deleted_fallback")

        # Subsequent call sees IS_DELETED in skeletons.sqlite without calling Discord
        with patch.dict(os.environ, {"DISCORD_TOKEN": "bot-secret-token"}, clear=False), patch.object(
            server_mod, "_fetch_flagged_message_from_discord", side_effect=AssertionError("Must not re-fetch deleted message")
        ):
            res_404_cached = server_mod.get_flagged_message_full_content(self.TEST_BACKUP_ID, "900000000000000123")
        self.assertEqual(res_404_cached["source"], "deleted_fallback")
        self.assertTrue(res_404_cached["is_deleted"])

        # 2d. Missing flagged message -> 404
        with self.assertRaises(HTTPException) as ctx_404:
            server_mod.get_flagged_message_full_content(self.TEST_BACKUP_ID, "999999999999999999")
        self.assertEqual(ctx_404.exception.status_code, 404)

        # 2e. RBAC check via HTTP TestClient: viewer denied (403), instance_admin allowed (200)
        viewer_tok = make_jwt({"sub": "888888888888888888", "username": "viewer", "auth_method": "discord", "authorized_guilds": []})
        admin_tok = make_jwt({"sub": INSTANCE_ADMIN_DISCORD_ID, "username": "admin", "auth_method": "discord", "authorized_guilds": []})
        with patch.dict(
            os.environ,
            {
                "JWT_SECRET": STRONG_TEST_SECRET,
                "SOCRATES_ENV": "test",
                "SOCRATES_INSTANCE_ADMINS": INSTANCE_ADMIN_DISCORD_ID,
            },
            clear=False,
        ):
            client = make_test_client(server_mod.app)
            client.cookies.set("__session", viewer_tok)
            r_denied = client.get(f"/api/codices/{self.TEST_BACKUP_ID}/flagged-messages/{fm_pk}/full-content")
            self.assertIn(r_denied.status_code, (403, 404))

            client.cookies.set("__session", admin_tok)
            r_ok = client.get(f"/api/codices/{self.TEST_BACKUP_ID}/flagged-messages/{fm_pk}/full-content")
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.json()["source"], "deleted_fallback")


@skip_in_production_or_missing_fixture()
class TestStrictStorageModeJsonGuard(unittest.TestCase):
    """Tests Rule E1: Data/*.json readers strictly enforce BackupModel.storage_mode in ('full', 'offline')."""

    TEST_BACKUP_ID = TEST_BACKUP_ID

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

    def test_storage_mode_guards_fetch_excerpt_and_load_skeletons_or_json_fallback(self):
        import json
        from db import curation_service
        from db.models import BackupModel, ChannelModel
        from db.scene_service import fetch_message_excerpt
        from db.skeleton_models import MessageSkeletonModel, SkeletonFlags
        from db.session import skeleton_db_session

        base_path = t.get_backup_path(self.TEST_BACKUP_ID)
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            ch = session.query(ChannelModel).filter(
                ChannelModel.backup_id == self.TEST_BACKUP_ID,
                ChannelModel.type != "GuildCategory",
            ).first()
            self.assertIsNotNone(ch)
            ch_id = str(ch.discord_id)
            ch_rel = str(ch.path)

        msg_id = "987654321098765432"
        # Ensure skeletons.sqlite has ZERO rows for ch_id so _load_skeletons_or_json_fallback exercises JSON fallback
        with skeleton_db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as sk_s:
            sk_s.query(MessageSkeletonModel).filter_by(channel_discord_id=int(ch_id)).delete(synchronize_session=False)
            sk_s.commit()

        # Plant a Data/<ch.path> file with distinctive text
        json_file = Path(base_path) / "Data" / ch_rel
        json_file.parent.mkdir(parents=True, exist_ok=True)
        json_file.write_text(
            json.dumps(
                {
                    "channel": {"id": ch_id, "name": "test"},
                    "messages": [
                        {
                            "id": msg_id,
                            "type": "Default",
                            "timestamp": "2023-11-14T22:15:00+00:00",
                            "content": "LOCAL_JSON_DISK_TEXT",
                            "author": {"id": "777001", "name": "Tester"},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        # 1. 'backupless' mode MUST ignore leftover Data/*.json completely
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            b = session.query(BackupModel).filter_by(backup_id=self.TEST_BACKUP_ID).one()
            b.storage_mode = "backupless"
            session.commit()
            ch_obj = session.query(ChannelModel).filter_by(backup_id=self.TEST_BACKUP_ID, discord_id=ch_id).one()
            ex_backupless = fetch_message_excerpt(self.TEST_BACKUP_ID, base_path, ch_obj, msg_id)
            self.assertNotEqual(ex_backupless, "LOCAL_JSON_DISK_TEXT")
            loaded_bl = curation_service._load_skeletons_or_json_fallback(
                self.TEST_BACKUP_ID, base_path, ch_obj
            )
            self.assertEqual(loaded_bl, [], "backupless must never fall back to reading Data/*.json")

        # 2. 'full' and 'offline' modes MUST permit reading Data/*.json
        for allowed_mode in ("full", "offline"):
            with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
                b = session.query(BackupModel).filter_by(backup_id=self.TEST_BACKUP_ID).one()
                b.storage_mode = allowed_mode
                session.commit()
                ch_obj = session.query(ChannelModel).filter_by(backup_id=self.TEST_BACKUP_ID, discord_id=ch_id).one()
                ex_allowed = fetch_message_excerpt(self.TEST_BACKUP_ID, base_path, ch_obj, msg_id)
                self.assertEqual(ex_allowed, "LOCAL_JSON_DISK_TEXT")
                loaded_ok = curation_service._load_skeletons_or_json_fallback(
                    self.TEST_BACKUP_ID, base_path, ch_obj
                )
                matched_ok = next((r for r in loaded_ok if str(r.message_id) == msg_id), None)
                self.assertIsNotNone(matched_ok)

    def test_indexers_ignore_leftover_json_on_zero_skeletons_and_reject_rescan_in_backupless(self):
        import json
        import utils.exceptions as exc
        from db.models import BackupModel, ChannelModel
        from db.session import skeleton_db_session
        from db.skeleton_models import MessageSkeletonModel
        from index_events import _load_event_item_data, index_event_categories
        from index_scenes import index_scenes, process_channel
        from index_sessions import process_chatroom_channel
        from models import Category, Channel

        base_path = t.get_backup_path(self.TEST_BACKUP_ID)
        with db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as session:
            b = session.query(BackupModel).filter_by(backup_id=self.TEST_BACKUP_ID).one()
            b.storage_mode = "backupless"
            ch = session.query(ChannelModel).filter(
                ChannelModel.backup_id == self.TEST_BACKUP_ID,
                ChannelModel.type != "GuildCategory",
            ).first()
            self.assertIsNotNone(ch)
            ch_did = str(ch.discord_id)
            ch_rel = str(ch.path)
            ch_name = str(ch.name)
            session.commit()

        # Clear skeletons for ch_did so it has 0 skeletons while planting a Data/<ch_rel> JSON on disk
        with skeleton_db_session(backup_id=self.TEST_BACKUP_ID, backup_path=base_path) as sk_s:
            sk_s.query(MessageSkeletonModel).filter_by(channel_discord_id=int(ch_did)).delete(synchronize_session=False)
            sk_s.commit()

        json_file = Path(base_path) / "Data" / ch_rel
        json_file.parent.mkdir(parents=True, exist_ok=True)
        json_file.write_text(
            json.dumps(
                {
                    "guild": {"id": "1", "name": "G"},
                    "channel": {"id": ch_did, "name": ch_name, "type": "GuildTextChat", "category": "RP"},
                    "messages": [
                        {
                            "id": "999999999999999001",
                            "type": "Default",
                            "timestamp": "2024-01-01T00:00:00+00:00",
                            "content": "Should NEVER be read in backupless mode",
                            "author": {"id": "1", "name": "Hero"},
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        ch_obj = Channel(id=ch_did, name=ch_name, position=1, path=ch_rel)
        cat_obj = Category(id=CAT_RP_BAR_ID, name="RP", position=1, path="RP", channels=[ch_obj])

        rp_scenes, rp_flags = process_channel(
            ch_obj,
            "1",
            backup_id=self.TEST_BACKUP_ID,
            backup_path=base_path,
            rescan_json=False,
        )
        self.assertEqual((rp_scenes, rp_flags), ([], []))

        chat_sessions = process_chatroom_channel(
            ch_obj,
            "1",
            backup_id=self.TEST_BACKUP_ID,
            backup_path=base_path,
            rescan_json=False,
        )
        self.assertEqual(chat_sessions, [])

        ev_item_data = _load_event_item_data(
            ch_obj,
            is_thread=False,
            category_name="Events",
            parent_channel=None,
            data_folder=(Path(base_path) / "Data").as_posix(),
            backup_id=self.TEST_BACKUP_ID,
            backup_path=base_path,
            use_skeletons=True,
            has_skels_db=True,
            resolved_flags_map={},
            excerpts_map={},
        )
        self.assertIsNone(ev_item_data)

        with self.assertRaises(exc.IndexScenesError):
            index_scenes(backup_id=self.TEST_BACKUP_ID, backup_path=base_path, rescan_json=True)
        with self.assertRaises(exc.IndexScenesError):
            index_event_categories(
                [cat_obj],
                data_folder=(Path(base_path) / "Data").as_posix(),
                backup_id=self.TEST_BACKUP_ID,
                backup_path=base_path,
                rescan_json=True,
            )

        # Backupless offline re-index (rescan_json=False) when skeletons.sqlite is completely absent
        # must return [] / None cleanly instead of raising IndexScenesError or reading leftover Data/*.json
        from db.session import get_skeleton_sqlite_path

        close_all_engines()
        skel_db_file = Path(get_skeleton_sqlite_path(base_path))
        if skel_db_file.exists():
            os.remove(skel_db_file)

        self.assertEqual(
            index_event_categories(
                [cat_obj],
                data_folder=(Path(base_path) / "Data").as_posix(),
                backup_id=self.TEST_BACKUP_ID,
                backup_path=base_path,
                rescan_json=False,
            ),
            [],
        )
        self.assertIsNone(
            _load_event_item_data(
                ch_obj,
                is_thread=False,
                category_name="Events",
                parent_channel=None,
                data_folder=(Path(base_path) / "Data").as_posix(),
                backup_id=self.TEST_BACKUP_ID,
                backup_path=base_path,
                use_skeletons=False,
                has_skels_db=False,
                resolved_flags_map={},
                excerpts_map={},
                rescan_json=False,
            )
        )
        self.assertEqual(
            process_channel(
                ch_obj,
                "1",
                backup_id=self.TEST_BACKUP_ID,
                backup_path=base_path,
                rescan_json=False,
            ),
            ([], []),
        )
        self.assertEqual(
            process_chatroom_channel(
                ch_obj,
                "1",
                backup_id=self.TEST_BACKUP_ID,
                backup_path=base_path,
                rescan_json=False,
            ),
            [],
        )


class TestCurationMutationsHTTP(unittest.TestCase):
    """HTTP TestClient coverage (200, 403, and audit logging) for core curation mutations."""

    GUILD_ID = TEST_SERVER_ID
    ADMIN_ROLE = "100000000000000001"
    CURATOR_ROLE = "100000000000000002"
    PARTICIPANT_ROLE = "100000000000000003"
    UID_CURATOR = "9102"
    UID_PARTICIPANT = "9103"
    UID_VIEWER = "9104"
    BACKUP_ID = "777000801"

    def setUp(self):
        import json
        import tempfile
        from datetime import datetime, timezone
        from unittest.mock import patch
        import rbac as rbac_mod
        import server as server_mod
        from db.config_service import save_backup_config_dict
        from db.models import (
            BackupModel,
            CharacterNameModel,
            EventModel,
            SceneKind,
            SceneParticipantModel,
            SceneStatus,
        )
        from db.session import init_db, skeleton_db_session
        from db.skeleton_models import MessageSkeletonModel, SkeletonFlags
        from tests.test_env import (
            DEFAULT_TEST_CSRF,
            STRONG_TEST_SECRET,
            make_test_client,
            session_cookie,
        )

        self._tmpdir = tempfile.TemporaryDirectory()
        self.root = Path(self._tmpdir.name)
        (self.root / "out").mkdir(parents=True, exist_ok=True)
        self.b_dir = self.root / "Backups" / f"Backup_{self.BACKUP_ID}"
        self.b_dir.mkdir(parents=True, exist_ok=True)

        save_backup_config_dict(
            backup_id=self.BACKUP_ID,
            backup_path=self.b_dir.as_posix(),
            config_data={
                "admin": {
                    "serverId": self.GUILD_ID,
                    "serverName": "Curation HTTP Guild",
                    "backupName": "CurationHTTP",
                    "storageMode": "backupless",
                },
                "rbac": {
                    "adminRoleIds": [self.ADMIN_ROLE],
                    "curatorRoleIds": [self.CURATOR_ROLE],
                    "participantRoleIds": [self.PARTICIPANT_ROLE],
                    "restrictedUserIds": [],
                    "blockedUserIds": [],
                },
            },
            create_db_if_missing=True,
        )
        self.index_entries = [
            {
                "backup_id": self.BACKUP_ID,
                "backup_name": "CurationHTTP",
                "server_id": self.GUILD_ID,
                "server_name": "Curation HTTP Guild",
                "path": f"Backups/Backup_{self.BACKUP_ID}",
            }
        ]
        (self.root / "Backups" / "backups_index.json").write_text(
            json.dumps(self.index_entries), encoding="utf-8"
        )
        t.invalidate_backups_index_cache()

        init_db(engine_or_backup_id=self.BACKUP_ID, backup_path=self.b_dir.as_posix())
        now_utc = datetime.now(timezone.utc)
        with db_session(backup_id=self.BACKUP_ID, backup_path=self.b_dir.as_posix()) as session:
            w1 = WriterModel(
                backup_id=self.BACKUP_ID,
                display_name="WriterAlpha",
                discord_user_id=self.UID_PARTICIPANT,
            )
            w2 = WriterModel(
                backup_id=self.BACKUP_ID,
                display_name="WriterBeta",
                discord_user_id="200000000000000099",
            )
            session.add_all([w1, w2])
            session.flush()
            session.add(WriterAliasModel(writer_pk=w1.pk, alias="WriterAlpha"))
            session.add(WriterAliasModel(writer_pk=w2.pk, alias="WriterBeta"))
            self.w1_pk = w1.pk
            self.w2_pk = w2.pk

            c1 = CharacterModel(backup_id=self.BACKUP_ID, char_id=101, writer_pk=w1.pk)
            c2 = CharacterModel(backup_id=self.BACKUP_ID, char_id=102, writer_pk=w1.pk)
            session.add_all([c1, c2])
            session.flush()
            session.add_all([
                CharacterNameModel(character_pk=c1.pk, name="HeroAlpha", position=0),
                CharacterNameModel(character_pk=c2.pk, name="HeroBeta", position=0),
            ])

            cat_rp = ChannelModel(
                backup_id=self.BACKUP_ID,
                discord_id="500000000000000001",
                type="GuildCategory",
                name="RP",
                position=0,
                path="500000000000000001",
            )
            cat_ev = ChannelModel(
                backup_id=self.BACKUP_ID,
                discord_id="500000000000000002",
                type="GuildCategory",
                name="Events",
                position=1,
                path="500000000000000002",
            )
            session.add_all([cat_rp, cat_ev])
            session.flush()

            ch_rp = ChannelModel(
                backup_id=self.BACKUP_ID,
                discord_id="600000000000000001",
                type="GuildTextChat",
                parent_pk=cat_rp.pk,
                name="rp-room",
                position=0,
                path="600000000000000001.json",
                indexed_kind="scene",
            )
            ch_ev1 = ChannelModel(
                backup_id=self.BACKUP_ID,
                discord_id="600000000000000002",
                type="GuildTextChat",
                parent_pk=cat_ev.pk,
                name="ev-room-1",
                position=1,
                path="600000000000000002.json",
                indexed_kind="event",
            )
            ch_ev2 = ChannelModel(
                backup_id=self.BACKUP_ID,
                discord_id="600000000000000003",
                type="GuildTextChat",
                parent_pk=cat_ev.pk,
                name="ev-room-2",
                position=2,
                path="600000000000000003.json",
                indexed_kind="event",
            )
            session.add_all([ch_rp, ch_ev1, ch_ev2])
            session.flush()

            ev1 = EventModel(
                backup_id=self.BACKUP_ID,
                event_key="ev-1",
                name="Event One",
                status=SceneStatus.CLOSED.value,
                start_at=now_utc,
                end_at=now_utc,
                message_count=2,
                character_movements={},
            )
            ev2 = EventModel(
                backup_id=self.BACKUP_ID,
                event_key="ev-2",
                name="Event Two",
                status=SceneStatus.CLOSED.value,
                start_at=now_utc,
                end_at=now_utc,
                message_count=2,
                character_movements={},
            )
            session.add_all([ev1, ev2])
            session.flush()
            self.ev1_pk = ev1.pk
            self.ev2_pk = ev2.pk

            s1 = SceneModel(
                backup_id=self.BACKUP_ID,
                channel_pk=ch_rp.pk,
                category_pk=cat_rp.pk,
                kind=SceneKind.SCENE.value,
                status=SceneStatus.CLOSED.value,
                start_message_id="1001",
                end_message_id="1002",
                start_index=0,
                end_index=1,
                message_count=2,
                start_at=now_utc,
                end_at=now_utc,
                start_author_id="101",
                end_author_id="102",
            )
            s2 = SceneModel(
                backup_id=self.BACKUP_ID,
                channel_pk=ch_rp.pk,
                category_pk=cat_rp.pk,
                kind=SceneKind.SCENE.value,
                status=SceneStatus.CLOSED.value,
                start_message_id="1003",
                end_message_id="1004",
                start_index=2,
                end_index=3,
                message_count=2,
                start_at=now_utc,
                end_at=now_utc,
                start_author_id="101",
                end_author_id="101",
            )
            s_ev1 = SceneModel(
                backup_id=self.BACKUP_ID,
                channel_pk=ch_ev1.pk,
                category_pk=cat_ev.pk,
                event_pk=ev1.pk,
                kind=SceneKind.EVENT.value,
                status=SceneStatus.CLOSED.value,
                start_message_id="2001",
                end_message_id="2002",
                start_index=0,
                end_index=1,
                message_count=2,
                start_at=now_utc,
                end_at=now_utc,
                start_author_id="101",
                end_author_id="101",
            )
            s_ev2 = SceneModel(
                backup_id=self.BACKUP_ID,
                channel_pk=ch_ev2.pk,
                category_pk=cat_ev.pk,
                event_pk=ev2.pk,
                kind=SceneKind.EVENT.value,
                status=SceneStatus.CLOSED.value,
                start_message_id="3001",
                end_message_id="3002",
                start_index=0,
                end_index=1,
                message_count=2,
                start_at=now_utc,
                end_at=now_utc,
                start_author_id="101",
                end_author_id="101",
            )
            session.add_all([s1, s2, s_ev1, s_ev2])
            session.flush()
            self.s1_pk = s1.pk
            self.s2_pk = s2.pk
            self.s_ev1_pk = s_ev1.pk
            self.s_ev2_pk = s_ev2.pk

            session.add_all([
                SceneParticipantModel(scene_pk=s1.pk, character_pk=c1.pk),
                SceneParticipantModel(scene_pk=s1.pk, character_pk=c2.pk),
                SceneParticipantModel(scene_pk=s2.pk, character_pk=c1.pk),
                SceneParticipantModel(scene_pk=s_ev1.pk, character_pk=c1.pk),
                SceneParticipantModel(scene_pk=s_ev2.pk, character_pk=c1.pk),
            ])

            fm = FlaggedMessageModel(
                backup_id=self.BACKUP_ID,
                channel_pk=ch_rp.pk,
                message_id="900000000000000501",
                kind=FlaggedKind.FAILED_TUPPER.value,
                content="Unclear tupper",
                author={"id": self.UID_PARTICIPANT, "name": "P"},
                flagged_at=now_utc,
            )
            session.add(fm)
            session.commit()
            self.fm_mid = fm.message_id

        with skeleton_db_session(backup_id=self.BACKUP_ID, backup_path=self.b_dir.as_posix()) as sk_s:
            tupper_flags = int(SkeletonFlags.IS_DEFAULT | SkeletonFlags.IS_TUPPER)
            for ch_did, mids in (
                (600000000000000001, (1001, 1002, 1003, 1004)),
                (600000000000000002, (2001, 2002)),
                (600000000000000003, (3001, 3002)),
            ):
                for idx, mid in enumerate(mids):
                    sk_s.add(
                        MessageSkeletonModel(
                            channel_discord_id=ch_did,
                            message_id=mid,
                            author_id=101,
                            timestamp_unix=1700000000 + idx,
                            flags=tupper_flags,
                        )
                    )
            sk_s.commit()

        server_mod.clear_bot_guilds_cache()
        server_mod.clear_revoked_jtis()
        rbac_mod.clear_rbac_caches()

        self.env_patcher = patch.dict(
            os.environ,
            {
                "SOCRATES_DATA_DIR": self.root.as_posix(),
                "JWT_SECRET": STRONG_TEST_SECRET,
                "SOCRATES_ENV": "development",
                "DISCORD_TOKEN": "bot-tok",
            },
            clear=False,
        )
        self.env_patcher.start()

        roles_map = {
            self.UID_CURATOR: {self.CURATOR_ROLE},
            self.UID_PARTICIPANT: {self.PARTICIPANT_ROLE},
            self.UID_VIEWER: set(),
        }
        self.patches = [
            patch.object(server_mod, "get_data_root", return_value=self.root.as_posix()),
            patch.object(t, "get_backups_index", side_effect=lambda: list(self.index_entries)),
            patch.object(server_mod, "_get_effective_bot_guilds", return_value={self.GUILD_ID}),
            patch.object(
                rbac_mod,
                "fetch_guild_member_roles",
                side_effect=lambda gid, uid, tok: roles_map.get(str(uid), set()),
            ),
        ]
        for p_obj in self.patches:
            p_obj.start()

        self.client = make_test_client(server_mod.app)
        self.cur_cookies = session_cookie(
            self.UID_CURATOR,
            guilds=[{"id": self.GUILD_ID, "permissions": 0}],
            jti="jti-cur-http",
        )
        self.part_cookies = session_cookie(
            self.UID_PARTICIPANT,
            guilds=[{"id": self.GUILD_ID, "permissions": 0}],
            jti="jti-part-http",
        )
        self.view_cookies = session_cookie(
            self.UID_VIEWER,
            guilds=[{"id": self.GUILD_ID, "permissions": 0}],
            jti="jti-view-http",
        )
        self.csrf_headers = {"X-CSRF-Token": DEFAULT_TEST_CSRF}

    def tearDown(self):
        import rbac as rbac_mod
        import server as server_mod

        for p_obj in reversed(self.patches):
            p_obj.stop()
        self.env_patcher.stop()
        SceneManager.clear_cache()
        close_all_engines()
        t.invalidate_backups_index_cache()
        server_mod.clear_bot_guilds_cache()
        server_mod.clear_revoked_jtis()
        rbac_mod.clear_rbac_caches()
        self._tmpdir.cleanup()

    def test_curation_mutations_http_200_403_and_audit(self):
        from db.audit_models import AuditLog
        from db.session import audit_db_session

        # 1. Viewer (403) and Participant (403) denied on all curator-only mutations
        curator_only_requests = [
            ("POST", f"/api/codices/{self.BACKUP_ID}/characters/merge", {"source_id": 102, "target_id": 101}),
            ("PUT", f"/api/codices/{self.BACKUP_ID}/scenes/{self.s1_pk}", {"custom_name": "Denied"}),
            ("POST", f"/api/codices/{self.BACKUP_ID}/scenes/{self.s1_pk}/merge", {"direction": "next"}),
            ("PUT", f"/api/codices/{self.BACKUP_ID}/events/{self.ev1_pk}", {"name": "Denied"}),
            ("POST", f"/api/codices/{self.BACKUP_ID}/events/merge", {"event_pks": [self.ev1_pk, self.ev2_pk]}),
            ("POST", f"/api/codices/{self.BACKUP_ID}/events/{self.ev1_pk}/split", {"scene_ids": [self.s_ev1_pk]}),
            ("PUT", f"/api/codices/{self.BACKUP_ID}/flagged-messages/{self.fm_mid}/resolve", {"resolution": "kept"}),
        ]
        for role_name, cookies in (("viewer", self.view_cookies), ("participant", self.part_cookies)):
            for method, path, payload in curator_only_requests:
                with self.subTest(role=role_name, method=method, path=path):
                    r_403 = self.client.request(
                        method, path, json=payload, cookies=cookies, headers=self.csrf_headers
                    )
                    self.assertEqual(r_403.status_code, 403)

        # Viewer denied (403) on PUT /writers/{id}; Participant denied (403) on other writer or reassigning discord_user_id
        self.assertEqual(
            self.client.put(
                f"/api/codices/{self.BACKUP_ID}/writers/{self.w1_pk}",
                json={"display_name": "ViewerHack"},
                cookies=self.view_cookies,
                headers=self.csrf_headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.put(
                f"/api/codices/{self.BACKUP_ID}/writers/{self.w2_pk}",
                json={"display_name": "OtherWriterHack"},
                cookies=self.part_cookies,
                headers=self.csrf_headers,
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.put(
                f"/api/codices/{self.BACKUP_ID}/writers/{self.w1_pk}",
                json={"discord_user_id": "999999999999999999"},
                cookies=self.part_cookies,
                headers=self.csrf_headers,
            ).status_code,
            403,
        )
        # Participant sending discord_user_id=None on own writer cannot clear discord_user_id
        r_part_null = self.client.put(
            f"/api/codices/{self.BACKUP_ID}/writers/{self.w1_pk}",
            json={"discord_user_id": None},
            cookies=self.part_cookies,
            headers=self.csrf_headers,
        )
        self.assertEqual(r_part_null.status_code, 200)
        self.assertEqual(r_part_null.json()["discord_user_id"], self.UID_PARTICIPANT)

        # 2. Curator executes all 8 mutations -> 200
        r_char_merge = self.client.post(
            f"/api/codices/{self.BACKUP_ID}/characters/merge",
            json={"source_id": 102, "target_id": 101},
            cookies=self.cur_cookies,
            headers=self.csrf_headers,
        )
        self.assertEqual(r_char_merge.status_code, 200)
        self.assertEqual(r_char_merge.json()["status"], "success")

        r_sc_upd = self.client.put(
            f"/api/codices/{self.BACKUP_ID}/scenes/{self.s1_pk}",
            json={"custom_name": "Renamed HTTP Scene"},
            cookies=self.cur_cookies,
            headers=self.csrf_headers,
        )
        self.assertEqual(r_sc_upd.status_code, 200)
        self.assertEqual(r_sc_upd.json()["custom_name"], "Renamed HTTP Scene")

        r_sc_merge = self.client.post(
            f"/api/codices/{self.BACKUP_ID}/scenes/{self.s1_pk}/merge",
            json={"direction": "next", "force": True},
            cookies=self.cur_cookies,
            headers=self.csrf_headers,
        )
        self.assertEqual(r_sc_merge.status_code, 200)
        self.assertEqual(r_sc_merge.json()["status"], "success")

        r_ev_upd = self.client.put(
            f"/api/codices/{self.BACKUP_ID}/events/{self.ev1_pk}",
            json={"name": "Curated Event One"},
            cookies=self.cur_cookies,
            headers=self.csrf_headers,
        )
        self.assertEqual(r_ev_upd.status_code, 200)
        self.assertEqual(r_ev_upd.json()["name"], "Curated Event One")

        r_ev_merge = self.client.post(
            f"/api/codices/{self.BACKUP_ID}/events/merge",
            json={"event_pks": [self.ev1_pk, self.ev2_pk], "name": "Merged HTTP Event"},
            cookies=self.cur_cookies,
            headers=self.csrf_headers,
        )
        self.assertEqual(r_ev_merge.status_code, 200)
        self.assertEqual(r_ev_merge.json()["status"], "success")
        self.assertEqual(r_ev_merge.json()["name"], "Merged HTTP Event")

        r_ev_split = self.client.post(
            f"/api/codices/{self.BACKUP_ID}/events/{self.ev1_pk}/split",
            json={"scene_ids": [self.s_ev2_pk], "new_name": "Split HTTP Event"},
            cookies=self.cur_cookies,
            headers=self.csrf_headers,
        )
        self.assertEqual(r_ev_split.status_code, 200)
        self.assertEqual(r_ev_split.json()["status"], "success")
        self.assertEqual(r_ev_split.json()["new_event"]["name"], "Split HTTP Event")

        r_wr_unlink = self.client.put(
            f"/api/codices/{self.BACKUP_ID}/writers/{self.w1_pk}",
            json={"display_name": "WriterAlphaUpdated", "discord_user_id": None},
            cookies=self.cur_cookies,
            headers=self.csrf_headers,
        )
        self.assertEqual(r_wr_unlink.status_code, 200)
        self.assertEqual(r_wr_unlink.json()["display_name"], "WriterAlphaUpdated")
        self.assertIsNone(r_wr_unlink.json()["discord_user_id"])
        with db_session(backup_id=self.BACKUP_ID, backup_path=self.b_dir.as_posix()) as session:
            w_row = session.query(WriterModel).filter_by(pk=self.w1_pk).one()
            self.assertIsNone(w_row.discord_user_id)

        r_fm_res = self.client.put(
            f"/api/codices/{self.BACKUP_ID}/flagged-messages/{self.fm_mid}/resolve",
            json={"resolution": "kept", "note": "Verified over HTTP"},
            cookies=self.cur_cookies,
            headers=self.csrf_headers,
        )
        self.assertEqual(r_fm_res.status_code, 200)
        self.assertEqual(r_fm_res.json()["resolution"], "kept")

        # 3. Verify all 8 mutation actions + rbac.denied are recorded in audit.sqlite
        with audit_db_session(backup_dir=self.b_dir.as_posix()) as a_sess:
            actions = {row.action for row in a_sess.query(AuditLog).all()}
            for expected_action in (
                "rbac.denied",
                "character.merge",
                "scene.update",
                "scene.merge",
                "event.update",
                "event.merge",
                "event.split",
                "writer.update",
                "flagged_message.resolve",
            ):
                self.assertIn(expected_action, actions)


if __name__ == "__main__":
    unittest.main()
