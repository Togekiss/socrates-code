"""
Selective pre-sync & post-sync import service for creating new backups from existing same-server backups.

Supports selective import of:
- Writers (`writers`, `writer_aliases`)
- Characters & Groups (`character_groups`, `group_names`, `characters`, `character_names`, preserving `char_id` & `parent_pk`)
- Curation (`flagged_messages`, `scene_issues`, `SceneModel.custom_name`, `EventModel` name/`is_curated`/splits/merges)
- RBAC rules (`backup_rbac_entries`)

Never clones `skeletons.sqlite` or `ChannelModel` rows.
"""

from __future__ import annotations

import copy
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union

from sqlalchemy import inspect, or_
from sqlalchemy.orm import joinedload, selectinload

from db.event_service import (
    _ensure_utc,
    _recompute_event_from_scenes,
    sync_event_character_movements,
)
from db.models import (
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
    GroupNameModel,
    IssueReason,
    IssueResolution,
    SceneIssueModel,
    SceneKind,
    SceneModel,
    SceneStatus,
    StorageMode,
    SyncStatus,
    WriterAliasModel,
    WriterModel,
)
from db.scene_service import snowflake_int
from db.session import (
    db_session,
    get_db_schema_version,
    get_engine,
    get_tmp_sqlite_path,
    has_db,
    has_skeleton_db,
    init_db,
    is_sqlite_tmp_cache_enabled,
    require_db,
    skeleton_db_session,
    sync_dirty_sqlite_dbs,
)
from db.skeleton_models import MessageSkeletonModel
from db.snapshots import (
    export_backup_config_snapshot,
    export_character_list_snapshot,
    export_curation_snapshots,
)
from index_events import _smooth_runs
from models.config_schemas import ImportOptionsSchema
from utils import exceptions as exc
from utils import tricks as t
from utils.path_safety import ensure_safe_backup_path, safe_join_within, validate_backup_id

PENDING_CURATION_FILENAME = ".pending_curation_import.json"
_RP_ONLY_REASONS = frozenset(
    {
        IssueReason.SEPARATE_ROSTER.value,
        IssueReason.START_TAG_ROSTER_CHANGE.value,
        IssueReason.START_TAG_SAME_ROSTER.value,
        IssueReason.ROSTER_CHANGE.value,
        IssueReason.TUPPER_END_TAG.value,
    }
)
_SESSION_OR_EVENT_REASONS = frozenset({IssueReason.INACTIVITY_GAP.value})
_MESSAGE_LOOKUP_BATCH_SIZE = 500


def _pending_curation_path(backup_path: str) -> Path:
    return safe_join_within(Path(backup_path), "Info", PENDING_CURATION_FILENAME)


def _coerce_import_options(options: Union[ImportOptionsSchema, Dict[str, Any]]) -> ImportOptionsSchema:
    if isinstance(options, ImportOptionsSchema):
        return options
    if isinstance(options, dict):
        try:
            return ImportOptionsSchema.model_validate(options)
        except Exception as e:
            raise exc.ValidationError(f"Invalid import options: {e}") from e
    raise exc.ValidationError("Invalid import options payload.")


def _resolve_active_sqlite_file(backup_dir: Path) -> Optional[Path]:
    sqlite_file = backup_dir / "backup.sqlite"
    if is_sqlite_tmp_cache_enabled():
        canonical_src = os.path.realpath(os.path.abspath(sqlite_file.as_posix())).replace("\\", "/")
        tmp_cand = Path(get_tmp_sqlite_path(canonical_src))
        if tmp_cand.is_file():
            return tmp_cand
    if sqlite_file.is_file():
        return sqlite_file
    return None


def _find_source_backup_path(source_backup_id: str, data_root: str) -> str:
    safe_source_id = validate_backup_id(source_backup_id)

    if os.environ.get("DATABASE_URL"):
        for entry in t.get_backups_index():
            if str(entry.get("backup_id")) == safe_source_id and entry.get("path"):
                return ensure_safe_backup_path(entry["path"], data_root).as_posix()
        raise exc.NotFoundError(f"Source backup '{safe_source_id}' not found.")

    backups_dir = Path(data_root) / "Backups"
    if not backups_dir.is_dir():
        raise exc.NotFoundError(f"Source backup '{safe_source_id}' not found.")

    # Pass 1: Scan all directories checking active SQLite backup_id first
    dir_entries: List[Tuple[Path, Optional[Dict[str, str]]]] = []
    for child in sorted(backups_dir.iterdir(), key=lambda p: p.name):
        if not child.is_dir():
            continue
        try:
            safe_child = ensure_safe_backup_path(child, data_root)
        except ValueError:
            continue
        active_sqlite = _resolve_active_sqlite_file(safe_child)
        entry = (
            t._read_backup_index_entry_from_sqlite(active_sqlite, safe_child.name)
            if active_sqlite is not None
            else None
        )
        if entry and str(entry.get("backup_id")) == safe_source_id:
            return safe_child.as_posix()
        dir_entries.append((safe_child, entry))

    # Pass 2: Fall back to folder name only when no SQLite matched and the folder
    # itself does not belong to a different SQLite backup_id
    for safe_child, entry in dir_entries:
        if safe_child.name == safe_source_id and (
            entry is None or str(entry.get("backup_id")) == safe_source_id
        ):
            return safe_child.as_posix()

    index_path = backups_dir / "backups_index.json"
    if index_path.is_file():
        try:
            raw = t.load_from_json(index_path.as_posix())
            if isinstance(raw, list):
                for entry in raw:
                    if isinstance(entry, dict) and str(entry.get("backup_id")) == safe_source_id and entry.get("path"):
                        return ensure_safe_backup_path(entry["path"], data_root).as_posix()
        except Exception:
            pass

    raise exc.NotFoundError(f"Source backup '{safe_source_id}' not found.")


def validate_import_source(
    source_backup_id: str,
    target_server_id: str,
    data_root: str,
    *,
    target_backup_id: Optional[str] = None,
    target_backup_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Validates that `source_backup_id` inside `data_root` is eligible as a selective import source:
    - Exists inside `<data_root>/Backups` with an initialized `backup.sqlite`
    - Schema version == `CURRENT_SCHEMA_VERSION`
    - `sync_status != "syncing"` (`ConflictError` -> 409)
    - Exact same non-empty `server_id` as `target_server_id` (`ValidationError` -> 400)
    - Not identical to `target_backup_id` / `target_backup_path` (when provided)
    Explicitly permits `StorageMode.OFFLINE.value` archived backups.
    """
    try:
        safe_source_id = validate_backup_id(source_backup_id)
    except ValueError as e:
        raise exc.ValidationError(str(e)) from e

    if target_backup_id is not None and str(target_backup_id).strip():
        if safe_source_id == str(target_backup_id).strip():
            raise exc.ValidationError(
                f"Cannot import backup '{safe_source_id}' into itself."
            )

    clean_target_server_id = str(target_server_id or "").strip()
    if not clean_target_server_id:
        raise exc.ValidationError("Target backup must specify a valid serverId when importing from an existing backup.")

    source_path = _find_source_backup_path(safe_source_id, data_root)
    if target_backup_path is not None and str(target_backup_path).strip():
        canon_src = os.path.realpath(os.path.abspath(str(source_path)))
        canon_tgt = os.path.realpath(os.path.abspath(str(target_backup_path)))
        if canon_src == canon_tgt:
            raise exc.ValidationError(
                f"Cannot import backup '{safe_source_id}' into the same directory."
            )
    if not has_db(backup_path=source_path, backup_id=safe_source_id):
        raise exc.ValidationError(f"Source backup '{safe_source_id}' does not have an initialized backup.sqlite database.")

    engine = get_engine(backup_id=safe_source_id, backup_path=source_path)
    inspector = inspect(engine)
    if not inspector.has_table("backups"):
        raise exc.ValidationError(f"Source backup '{safe_source_id}' database is missing the backups table.")

    schema_ver = get_db_schema_version(engine)
    if schema_ver != CURRENT_SCHEMA_VERSION:
        raise exc.ValidationError(
            f"Source backup '{safe_source_id}' has schema version {schema_ver} "
            f"(expected {CURRENT_SCHEMA_VERSION}). Please upgrade the source backup database before importing."
        )

    with db_session(backup_id=safe_source_id, backup_path=source_path) as session:
        src_backup = (
            session.query(BackupModel)
            .filter(BackupModel.backup_id == safe_source_id)
            .first()
        )
        if src_backup is None:
            raise exc.NotFoundError(f"Source backup '{safe_source_id}' metadata not found in database.")

        sync_status = str(src_backup.sync_status or SyncStatus.IDLE.value)
        if sync_status == SyncStatus.SYNCING.value:
            raise exc.ConflictError(
                f"Cannot import from source backup '{safe_source_id}' while sync is in progress."
            )

        src_server_id = str(src_backup.server_id or "").strip()
        if not src_server_id or src_server_id != clean_target_server_id:
            raise exc.ValidationError(
                f"Source backup '{safe_source_id}' belongs to server '{src_server_id or 'unknown'}', "
                f"which does not match target server '{clean_target_server_id}'."
            )

        src_storage_mode = str(src_backup.storage_mode or StorageMode.BACKUPLESS.value)

    return {
        "source_backup_id": safe_source_id,
        "source_backup_path": source_path,
        "server_id": src_server_id,
        "storage_mode": src_storage_mode,
        "schema_version": int(schema_ver),
    }


def _snapshot_source_data(
    source_id: str,
    source_path: str,
    options: ImportOptionsSchema,
) -> Dict[str, Any]:
    """Reads all selected import entities from source SQLite into detached Python structures."""
    data: Dict[str, Any] = {
        "source_storage_mode": StorageMode.BACKUPLESS.value,
        "writers": [],
        "groups": [],
        "characters": [],
        "flagged_messages": [],
        "scene_issues": [],
        "scene_custom_names": [],
        "curated_events": [],
        "rbac_entries": [],
    }

    issue_skel_channel_lookup: Dict[str, str] = {}

    with db_session(backup_id=source_id, backup_path=source_path) as src:
        src_backup = src.query(BackupModel).filter(BackupModel.backup_id == str(source_id)).first()
        if src_backup is None:
            raise exc.NotFoundError(f"Source backup '{source_id}' not found in database.")
        data["source_storage_mode"] = str(src_backup.storage_mode or StorageMode.BACKUPLESS.value)

        if options.import_writers:
            writers = (
                src.query(WriterModel)
                .options(selectinload(WriterModel.aliases))
                .filter(WriterModel.backup_id == str(source_id))
                .order_by(WriterModel.pk.asc())
                .all()
            )
            for w in writers:
                data["writers"].append(
                    {
                        "src_pk": int(w.pk),
                        "display_name": w.display_name,
                        "discord_user_id": w.discord_user_id,
                        "aliases": [a.alias for a in sorted(w.aliases, key=lambda al: al.pk)],
                    }
                )

        if options.import_characters:
            groups = (
                src.query(CharacterGroupModel)
                .options(selectinload(CharacterGroupModel.names))
                .filter(CharacterGroupModel.backup_id == str(source_id))
                .order_by(CharacterGroupModel.pk.asc())
                .all()
            )
            for g in groups:
                data["groups"].append(
                    {
                        "src_pk": int(g.pk),
                        "names": [
                            (gn.name, int(gn.position))
                            for gn in sorted(g.names, key=lambda n: (n.position, n.pk))
                        ],
                    }
                )

            chars = (
                src.query(CharacterModel)
                .options(selectinload(CharacterModel.names))
                .filter(CharacterModel.backup_id == str(source_id))
                .order_by(CharacterModel.char_id.asc(), CharacterModel.pk.asc())
                .all()
            )
            for c in chars:
                data["characters"].append(
                    {
                        "src_pk": int(c.pk),
                        "char_id": int(c.char_id),
                        "src_writer_pk": int(c.writer_pk) if c.writer_pk is not None else None,
                        "src_group_pk": int(c.group_pk) if c.group_pk is not None else None,
                        "src_parent_pk": int(c.parent_pk) if c.parent_pk is not None else None,
                        "version_type": c.version_type,
                        "origin": c.origin,
                        "activity": c.activity,
                        "names": [
                            (cn.name, int(cn.position))
                            for cn in sorted(c.names, key=lambda n: (n.position, n.pk))
                        ],
                    }
                )

        if options.import_curation:
            flagged_rows = (
                src.query(FlaggedMessageModel)
                .filter(
                    FlaggedMessageModel.backup_id == str(source_id),
                    or_(
                        FlaggedMessageModel.resolved_at.isnot(None),
                        FlaggedMessageModel.kind == FlaggedKind.MANUAL.value,
                    ),
                )
                .order_by(FlaggedMessageModel.pk.asc())
                .all()
            )
            for fm in flagged_rows:
                data["flagged_messages"].append(
                    {
                        "message_id": str(fm.message_id),
                        "kind": fm.kind,
                        "content": fm.content,
                        "is_excerpt_truncated": bool(fm.is_excerpt_truncated),
                        "author": copy.deepcopy(fm.author),
                        "flagged_at": fm.flagged_at,
                        "resolution": fm.resolution,
                        "override_content": fm.override_content,
                        "override_author": copy.deepcopy(fm.override_author),
                        "override_flags": fm.override_flags,
                        "resolved_at": fm.resolved_at,
                        "resolved_note": fm.resolved_note,
                    }
                )

            src_scenes = (
                src.query(SceneModel)
                .options(joinedload(SceneModel.channel))
                .filter(SceneModel.backup_id == str(source_id))
                .order_by(SceneModel.pk.asc())
                .all()
            )
            src_scenes_by_pk: Dict[int, SceneModel] = {int(sc.pk): sc for sc in src_scenes}
            src_chans_by_did: Dict[str, ChannelModel] = {
                str(ch.discord_id): ch
                for ch in src.query(ChannelModel).filter(ChannelModel.backup_id == str(source_id)).all()
            }

            for sc in src_scenes:
                if sc.custom_name and str(sc.custom_name).strip() and sc.channel is not None:
                    data["scene_custom_names"].append(
                        {
                            "channel_discord_id": str(sc.channel.discord_id),
                            "start_message_id": str(sc.start_message_id),
                            "end_message_id": str(sc.end_message_id),
                            "custom_name": str(sc.custom_name),
                            "kind": str(sc.kind),
                        }
                    )

            issue_rows = (
                src.query(SceneIssueModel)
                .filter(
                    SceneIssueModel.backup_id == str(source_id),
                    or_(
                        SceneIssueModel.resolved_at.isnot(None),
                        SceneIssueModel.reason == IssueReason.MANUAL.value,
                        SceneIssueModel.kind == "manual",
                    ),
                )
                .order_by(SceneIssueModel.pk.asc())
                .all()
            )

            unlinked_cand_mids: Set[str] = set()
            for iss in issue_rows:
                if iss.scene_pk is None and iss.next_scene_pk is None and iss.candidate_message_id:
                    unlinked_cand_mids.add(str(iss.candidate_message_id))
            if unlinked_cand_mids:
                issue_skel_channel_lookup = _lookup_skeleton_channels_for_mids(
                    source_id, source_path, unlinked_cand_mids
                )

            for iss in issue_rows:
                ref_scene = (
                    src_scenes_by_pk.get(int(iss.scene_pk))
                    if iss.scene_pk is not None
                    else None
                )
                if ref_scene is None and iss.next_scene_pk is not None:
                    ref_scene = src_scenes_by_pk.get(int(iss.next_scene_pk))

                chan_did: Optional[str] = None
                role_kind: Optional[str] = None
                if ref_scene is not None and ref_scene.channel is not None:
                    chan_did = str(ref_scene.channel.discord_id)
                    role_kind = str(ref_scene.kind or ref_scene.channel.indexed_kind or "") or None
                elif iss.candidate_message_id and str(iss.candidate_message_id) in issue_skel_channel_lookup:
                    chan_did = issue_skel_channel_lookup[str(iss.candidate_message_id)]
                    src_ch = src_chans_by_did.get(chan_did)
                    if src_ch is not None and src_ch.indexed_kind:
                        role_kind = str(src_ch.indexed_kind)

                data["scene_issues"].append(
                    {
                        "kind": iss.kind,
                        "reason": iss.reason,
                        "candidate_message_id": iss.candidate_message_id,
                        "candidate_index": iss.candidate_index,
                        "candidate_excerpt": iss.candidate_excerpt,
                        "previous_chars": copy.deepcopy(iss.previous_chars),
                        "next_chars": copy.deepcopy(iss.next_chars),
                        "created_at": iss.created_at,
                        "resolved_at": iss.resolved_at,
                        "resolved_note": iss.resolved_note,
                        "resolution": iss.resolution,
                        "source_channel_discord_id": chan_did,
                        "source_role_kind": role_kind,
                    }
                )

            events = (
                src.query(EventModel)
                .options(selectinload(EventModel.scenes).joinedload(SceneModel.channel))
                .filter(EventModel.backup_id == str(source_id))
                .order_by(EventModel.start_at.asc(), EventModel.pk.asc())
                .all()
            )
            for ev in events:
                has_curated_name = bool(ev.name and str(ev.name).strip())
                if not ev.is_curated and not has_curated_name:
                    continue
                member_keys = [
                    [
                        str(sc.channel.discord_id),
                        str(sc.start_message_id),
                        str(sc.end_message_id),
                    ]
                    for sc in sorted(ev.scenes, key=lambda s: (snowflake_int(s.start_message_id), s.pk))
                    if sc.channel is not None and sc.start_message_id
                ]
                if not member_keys:
                    continue
                data["curated_events"].append(
                    {
                        "name": ev.name,
                        "is_curated": bool(ev.is_curated),
                        "member_keys": member_keys,
                    }
                )

        if options.import_rbac:
            rbac_rows = (
                src.query(BackupRbacEntryModel)
                .filter(BackupRbacEntryModel.backup_id == str(source_id))
                .order_by(BackupRbacEntryModel.pk.asc())
                .all()
            )
            for r in rbac_rows:
                data["rbac_entries"].append(
                    {
                        "target_type": r.target_type,
                        "access_level": r.access_level,
                        "discord_id": r.discord_id,
                    }
                )

    return data


def _copy_writers(
    dst_session: Any,
    target_id: str,
    writers_data: List[Dict[str, Any]],
) -> Dict[int, int]:
    src_to_dst: Dict[int, int] = {}
    for w_item in writers_data:
        dst_w = WriterModel(
            backup_id=str(target_id),
            display_name=w_item["display_name"],
            discord_user_id=w_item["discord_user_id"],
        )
        dst_session.add(dst_w)
        dst_session.flush()
        src_to_dst[w_item["src_pk"]] = int(dst_w.pk)
        for alias in w_item["aliases"]:
            dst_session.add(WriterAliasModel(writer_pk=dst_w.pk, alias=alias))
    dst_session.flush()
    return src_to_dst


def _copy_characters_and_groups(
    dst_session: Any,
    target_id: str,
    groups_data: List[Dict[str, Any]],
    chars_data: List[Dict[str, Any]],
    *,
    src_writer_pk_to_dst: Dict[int, int],
    link_writers: bool,
) -> Tuple[int, int]:
    src_group_pk_to_dst: Dict[int, int] = {}
    for g_item in groups_data:
        dst_g = CharacterGroupModel(backup_id=str(target_id))
        dst_session.add(dst_g)
        dst_session.flush()
        src_group_pk_to_dst[g_item["src_pk"]] = int(dst_g.pk)
        for g_name, g_pos in g_item["names"]:
            dst_session.add(GroupNameModel(group_pk=dst_g.pk, name=g_name, position=g_pos))

    src_char_pk_to_dst: Dict[int, int] = {}
    dst_char_by_src_pk: Dict[int, CharacterModel] = {}

    # Pass 1: Insert all CharacterModel rows without parent_pk
    for c_item in chars_data:
        src_writer_pk = c_item["src_writer_pk"]
        mapped_writer_pk = (
            src_writer_pk_to_dst.get(src_writer_pk)
            if (link_writers and src_writer_pk is not None)
            else None
        )
        src_group_pk = c_item["src_group_pk"]
        mapped_group_pk = src_group_pk_to_dst.get(src_group_pk) if src_group_pk is not None else None

        dst_c = CharacterModel(
            backup_id=str(target_id),
            char_id=c_item["char_id"],
            writer_pk=mapped_writer_pk,
            group_pk=mapped_group_pk,
            parent_pk=None,
            version_type=c_item["version_type"],
            origin=c_item["origin"],
            activity=c_item["activity"],
        )
        dst_session.add(dst_c)
        dst_session.flush()
        src_pk = c_item["src_pk"]
        src_char_pk_to_dst[src_pk] = int(dst_c.pk)
        dst_char_by_src_pk[src_pk] = dst_c
        for c_name, c_pos in c_item["names"]:
            dst_session.add(CharacterNameModel(character_pk=dst_c.pk, name=c_name, position=c_pos))

    # Pass 2: Remap parent_pk cleanly regardless of parent/child row ordering
    for c_item in chars_data:
        src_parent_pk = c_item["src_parent_pk"]
        if src_parent_pk is not None and src_parent_pk in src_char_pk_to_dst:
            dst_char_by_src_pk[c_item["src_pk"]].parent_pk = src_char_pk_to_dst[src_parent_pk]

    dst_session.flush()
    return len(src_group_pk_to_dst), len(src_char_pk_to_dst)


def _copy_curation_rows(
    dst_session: Any,
    target_id: str,
    target_storage_mode: str,
    flagged_data: List[Dict[str, Any]],
    issues_data: List[Dict[str, Any]],
) -> Tuple[List[str], List[Dict[str, Any]]]:
    imported_flagged_mids: List[str] = []
    seen_mids: Set[str] = set()
    is_backupless = str(target_storage_mode) == StorageMode.BACKUPLESS.value

    for fm in flagged_data:
        mid = str(fm["message_id"])
        if mid in seen_mids:
            continue
        seen_mids.add(mid)

        raw_content = str(fm["content"] or "")
        if is_backupless:
            adapted_content = t.format_excerpt(raw_content)
            is_truncated = bool(fm["is_excerpt_truncated"] or len(raw_content) > 250)
        else:
            adapted_content = raw_content
            is_truncated = bool(fm["is_excerpt_truncated"])

        dst_fm = FlaggedMessageModel(
            backup_id=str(target_id),
            message_id=mid,
            channel_pk=None,
            kind=fm["kind"],
            content=adapted_content,
            is_excerpt_truncated=is_truncated,
            author=fm["author"] if isinstance(fm["author"], dict) else {},
            flagged_at=fm["flagged_at"] or datetime.now(timezone.utc),
            resolution=fm["resolution"],
            override_content=fm["override_content"],
            override_author=fm["override_author"],
            override_flags=fm["override_flags"],
            resolved_at=fm["resolved_at"],
            resolved_note=fm["resolved_note"],
        )
        dst_session.add(dst_fm)
        imported_flagged_mids.append(mid)

    imported_issue_meta: List[Dict[str, Any]] = []
    for iss in issues_data:
        dst_iss = SceneIssueModel(
            backup_id=str(target_id),
            scene_pk=None,
            next_scene_pk=None,
            kind=iss["kind"],
            reason=iss["reason"],
            candidate_message_id=iss["candidate_message_id"],
            candidate_index=iss["candidate_index"],
            candidate_excerpt=iss["candidate_excerpt"],
            previous_chars=iss["previous_chars"],
            next_chars=iss["next_chars"],
            created_at=iss["created_at"] or datetime.now(timezone.utc),
            resolved_at=iss["resolved_at"],
            resolved_note=iss["resolved_note"],
            resolution=iss["resolution"],
        )
        dst_session.add(dst_iss)
        dst_session.flush()
        imported_issue_meta.append(
            {
                "pk": int(dst_iss.pk),
                "candidate_message_id": iss["candidate_message_id"],
                "channel_discord_id": iss["source_channel_discord_id"],
                "role_kind": iss["source_role_kind"],
                "kind": iss["kind"],
                "reason": iss["reason"],
                "resolution": iss["resolution"],
            }
        )

    dst_session.flush()
    return imported_flagged_mids, imported_issue_meta


def _copy_rbac_entries(
    dst_session: Any,
    target_id: str,
    rbac_data: List[Dict[str, Any]],
) -> int:
    existing_keys: Set[Tuple[str, str, str]] = {
        (str(r.target_type), str(r.access_level), str(r.discord_id))
        for r in dst_session.query(BackupRbacEntryModel)
        .filter(BackupRbacEntryModel.backup_id == str(target_id))
        .all()
    }
    inserted = 0
    for item in rbac_data:
        key = (str(item["target_type"]), str(item["access_level"]), str(item["discord_id"]))
        if key in existing_keys:
            continue
        existing_keys.add(key)
        dst_session.add(
            BackupRbacEntryModel(
                backup_id=str(target_id),
                target_type=key[0],
                access_level=key[1],
                discord_id=key[2],
            )
        )
        inserted += 1
    dst_session.flush()
    return inserted


def import_from_backup_pre_sync(
    source_id: str,
    source_path: str,
    target_id: str,
    target_path: str,
    target_storage_mode: str,
    options: Union[ImportOptionsSchema, Dict[str, Any]],
) -> Dict[str, int]:
    """
    Copies selected entities from `source_id` into `target_id` BEFORE initial sync begins.
    Never copies `skeletons.sqlite` or `ChannelModel` rows.
    """
    opts = _coerce_import_options(options)
    clean_source_id = str(source_id or "").strip()
    clean_target_id = str(target_id or "").strip()
    if not clean_source_id or not clean_target_id:
        raise exc.ValidationError("Both source_id and target_id are required for backup import.")
    if clean_source_id == clean_target_id or str(opts.source_backup_id).strip() == clean_target_id:
        raise exc.ValidationError(
            f"Cannot import backup '{clean_source_id}' into itself."
        )
    if source_path and target_path:
        canon_src = os.path.realpath(os.path.abspath(str(source_path)))
        canon_tgt = os.path.realpath(os.path.abspath(str(target_path)))
        if canon_src == canon_tgt:
            raise exc.ValidationError(
                f"Cannot import backup '{clean_source_id}' into the same directory."
            )

    require_db(source_path, backup_id=source_id)
    init_db(engine_or_backup_id=source_id, backup_path=source_path, check_version=True)
    require_db(target_path, backup_id=target_id)
    init_db(engine_or_backup_id=target_id, backup_path=target_path, check_version=True)

    snapshot = _snapshot_source_data(source_id, source_path, opts)

    summary = {
        "writers": 0,
        "character_groups": 0,
        "characters": 0,
        "flagged_messages": 0,
        "scene_issues": 0,
        "scene_custom_names_staged": 0,
        "curated_events_staged": 0,
        "rbac_entries": 0,
    }

    pending_payload: Optional[Dict[str, Any]] = None

    with db_session(backup_id=target_id, backup_path=target_path) as dst:
        dst_backup = dst.query(BackupModel).filter(BackupModel.backup_id == str(target_id)).first()
        if dst_backup is None:
            raise exc.NotFoundError(f"Target backup '{target_id}' not found in database.")

        src_writer_pk_to_dst: Dict[int, int] = {}
        if opts.import_writers:
            src_writer_pk_to_dst = _copy_writers(dst, target_id, snapshot["writers"])
            summary["writers"] = len(src_writer_pk_to_dst)

        if opts.import_characters:
            grp_cnt, char_cnt = _copy_characters_and_groups(
                dst,
                target_id,
                snapshot["groups"],
                snapshot["characters"],
                src_writer_pk_to_dst=src_writer_pk_to_dst,
                link_writers=opts.import_writers,
            )
            summary["character_groups"] = grp_cnt
            summary["characters"] = char_cnt

        if opts.import_curation:
            imported_flagged_mids, imported_issue_meta = _copy_curation_rows(
                dst,
                target_id,
                target_storage_mode,
                snapshot["flagged_messages"],
                snapshot["scene_issues"],
            )
            summary["flagged_messages"] = len(imported_flagged_mids)
            summary["scene_issues"] = len(imported_issue_meta)
            summary["scene_custom_names_staged"] = len(snapshot["scene_custom_names"])
            summary["curated_events_staged"] = len(snapshot["curated_events"])
            pending_payload = {
                "source_backup_id": str(source_id),
                "source_storage_mode": snapshot["source_storage_mode"],
                "scene_custom_names": snapshot["scene_custom_names"],
                "curated_events": snapshot["curated_events"],
                "imported_flagged_mids": imported_flagged_mids,
                "imported_issue_meta": imported_issue_meta,
            }

        if opts.import_rbac:
            summary["rbac_entries"] = _copy_rbac_entries(dst, target_id, snapshot["rbac_entries"])

        if dst_backup.debug_files:
            if opts.import_characters or opts.import_writers:
                export_character_list_snapshot(dst, str(target_id), write_to_disk=True, backup_path=target_path)
            if opts.import_rbac:
                export_backup_config_snapshot(dst, str(target_id), backup_path=target_path, force=True)

    if pending_payload is not None:
        pending_file = _pending_curation_path(target_path)
        pending_file.parent.mkdir(parents=True, exist_ok=True)
        t.save_json_atomic(pending_payload, pending_file.as_posix())

    if is_sqlite_tmp_cache_enabled():
        sync_dirty_sqlite_dbs(force=True)

    return summary


def _is_issue_compatible_with_role(
    source_role: Optional[str],
    target_role: Optional[str],
    issue_kind: Optional[str],
    issue_reason: Optional[str],
    issue_resolution: Optional[str],
) -> bool:
    if not target_role:
        return False

    kind_s = str(issue_kind or "")
    reason_s = str(issue_reason or "")
    res_s = str(issue_resolution or "")

    # Cross-role-universal: manual issues & resolved 'split' decisions always carry over (Audit Rule F6)
    if reason_s == IssueReason.MANUAL.value or kind_s == "manual":
        return True
    if res_s == IssueResolution.SPLIT.value:
        return True

    # Known identical role: carry over role-compatible automatic issues
    if source_role and source_role == target_role:
        if target_role == SceneKind.SCENE.value and reason_s in _SESSION_OR_EVENT_REASONS:
            return False
        if target_role == SceneKind.SESSION.value and reason_s in _RP_ONLY_REASONS:
            return False
        return True

    # Unknown source_role (unlinked issue in source DB): never treat RP-only reasons as
    # compatible with session/event, and block inactivity_gap in scene/session
    if not source_role:
        if target_role == SceneKind.SCENE.value:
            return reason_s in _RP_ONLY_REASONS
        if target_role == SceneKind.EVENT.value:
            return reason_s in _SESSION_OR_EVENT_REASONS
        return False

    # Known cross-role transition (source_role != target_role):
    # Non-split automatic issues tied to a different role's segmentation rules are incompatible
    return False


def prune_incompatible_pending_curation_imports(
    backup_id: str,
    backup_path: str,
    desired_kind_by_did: Dict[str, str],
) -> Tuple[Set[str], bool]:
    """
    Prunes incompatible non-split imported `SceneIssueModel` rows BEFORE segmentation
    and indexing run so they never enter `resolved_by_candidate` or suppress newly detected
    boundary issues. Records `pre_pruned_incompatible_issues` in
    `Info/.pending_curation_import.json` so pause/resume stays idempotent and final
    accounting stays exact.
    Returns `(pruned_candidate_message_ids, has_unlocated_pending_issues)`.
    """
    try:
        pending_file = _pending_curation_path(backup_path)
    except ValueError:
        return set(), False
    if not pending_file.is_file():
        return set(), False

    try:
        staged = t.load_from_json(pending_file.as_posix())
    except Exception:
        return set(), False
    if not isinstance(staged, dict):
        return set(), False

    staged_issue_meta = [m for m in (staged.get("imported_issue_meta") or []) if isinstance(m, dict)]
    if not staged_issue_meta:
        return set(), False

    missing_chan_mids = {
        str(m["candidate_message_id"]).strip()
        for m in staged_issue_meta
        if not str(m.get("channel_discord_id") or "").strip() and m.get("candidate_message_id")
    }
    skel_chan_lookup: Dict[str, str] = {}
    if missing_chan_mids:
        skel_chan_lookup = _lookup_skeleton_channels_for_mids(backup_id, backup_path, missing_chan_mids)

    remaining_meta: List[Dict[str, Any]] = []
    pks_to_prune: List[int] = []
    pruned_mids: Set[str] = set()
    has_unlocated = False
    staged_updated = False
    pruned_count = 0

    for meta in staged_issue_meta:
        chan_did = str(meta.get("channel_discord_id") or "").strip()
        cand_mid = str(meta.get("candidate_message_id") or "").strip()
        if not chan_did and cand_mid and cand_mid in skel_chan_lookup:
            chan_did = skel_chan_lookup[cand_mid]
            meta = dict(meta)
            meta["channel_discord_id"] = chan_did
            staged_updated = True

        if not chan_did:
            has_unlocated = True
            remaining_meta.append(meta)
            continue

        if chan_did in desired_kind_by_did:
            target_role = desired_kind_by_did[chan_did]
            if not _is_issue_compatible_with_role(
                meta.get("role_kind"),
                target_role,
                meta.get("kind"),
                meta.get("reason"),
                meta.get("resolution"),
            ):
                if meta.get("pk") is not None:
                    pks_to_prune.append(int(meta["pk"]))
                if cand_mid:
                    pruned_mids.add(cand_mid)
                pruned_count += 1
                staged_updated = True
                continue

        remaining_meta.append(meta)

    if pks_to_prune:
        require_db(backup_path, backup_id=backup_id)
        init_db(engine_or_backup_id=backup_id, backup_path=backup_path, check_version=True)
        with db_session(backup_id=backup_id, backup_path=backup_path) as session:
            session.query(SceneIssueModel).filter(
                SceneIssueModel.backup_id == str(backup_id),
                SceneIssueModel.pk.in_(pks_to_prune),
            ).delete(synchronize_session=False)

    if staged_updated:
        staged["imported_issue_meta"] = remaining_meta
        if pruned_count > 0:
            staged["pre_pruned_incompatible_issues"] = (
                int(staged.get("pre_pruned_incompatible_issues") or 0) + pruned_count
            )
        t.save_json_atomic(staged, pending_file.as_posix())

    return pruned_mids, has_unlocated


def filter_incompatible_pending_decisions(
    backup_path: str,
    desired_kind_by_pk: Dict[int, str],
    chan_pk_by_did: Dict[str, Union[int, ChannelModel]],
    resolved_decisions: Dict[str, str],
) -> Dict[str, str]:
    """
    Excludes incompatible pending non-split imported boundary decisions during initial sync
    segmentation when `Info/.pending_curation_import.json` is present, leaving DB rows intact
    for `finalize_curation_import_post_sync` to prune and report cleanly.
    """
    if not resolved_decisions:
        return resolved_decisions
    try:
        pending_file = _pending_curation_path(backup_path)
    except ValueError:
        return resolved_decisions
    if not pending_file.is_file():
        return resolved_decisions

    try:
        staged = t.load_from_json(pending_file.as_posix())
    except Exception:
        return resolved_decisions
    if not isinstance(staged, dict):
        return resolved_decisions

    filtered = dict(resolved_decisions)
    for meta in staged.get("imported_issue_meta") or []:
        if not isinstance(meta, dict):
            continue
        cand_mid = str(meta.get("candidate_message_id") or "")
        chan_did = str(meta.get("channel_discord_id") or "")
        if not cand_mid or cand_mid not in filtered or not chan_did:
            continue
        chan_ref = chan_pk_by_did.get(chan_did)
        if chan_ref is None:
            continue
        chan_pk = int(chan_ref) if isinstance(chan_ref, int) else getattr(chan_ref, "pk", None)
        if chan_pk is None:
            continue
        target_role = desired_kind_by_pk.get(int(chan_pk))
        if not _is_issue_compatible_with_role(
            meta.get("role_kind"),
            target_role,
            meta.get("kind"),
            meta.get("reason"),
            meta.get("resolution"),
        ):
            filtered.pop(cand_mid, None)
    return filtered


def _lookup_skeleton_channels_for_mids(
    backup_id: str,
    backup_path: str,
    message_ids: Iterable[str],
) -> Dict[str, str]:
    if not has_skeleton_db(backup_id=backup_id, backup_path=backup_path):
        return {}
    int_mids = sorted({int(m) for m in message_ids if str(m).isdigit()})
    if not int_mids:
        return {}

    result: Dict[str, str] = {}
    with skeleton_db_session(backup_id=backup_id, backup_path=backup_path) as skel_session:
        for i in range(0, len(int_mids), _MESSAGE_LOOKUP_BATCH_SIZE):
            batch = int_mids[i : i + _MESSAGE_LOOKUP_BATCH_SIZE]
            rows = (
                skel_session.query(
                    MessageSkeletonModel.message_id,
                    MessageSkeletonModel.channel_discord_id,
                )
                .filter(MessageSkeletonModel.message_id.in_(batch))
                .all()
            )
            for mid_val, chan_did_val in rows:
                if mid_val is not None and chan_did_val is not None:
                    result[str(int(mid_val))] = str(int(chan_did_val))
    return result


def _link_or_prune_flagged_messages(
    session: Any,
    backup_id: str,
    staged_flagged_mids: Set[str],
    msg_to_channel_did: Dict[str, str],
    chan_by_did: Dict[str, ChannelModel],
) -> Tuple[int, int]:
    match_filters = [FlaggedMessageModel.channel_pk.is_(None)]
    if staged_flagged_mids:
        match_filters.append(FlaggedMessageModel.message_id.in_(staged_flagged_mids))

    candidates = (
        session.query(FlaggedMessageModel)
        .filter(
            FlaggedMessageModel.backup_id == str(backup_id),
            or_(*match_filters),
        )
        .all()
    )
    applied = 0
    skipped = 0
    for fm in candidates:
        chan_did = msg_to_channel_did.get(str(fm.message_id))
        target_chan = chan_by_did.get(chan_did) if chan_did else None
        if target_chan is None:
            session.delete(fm)
            skipped += 1
        else:
            fm.channel_pk = target_chan.pk
            applied += 1
    session.flush()
    return applied, skipped


def _link_or_prune_scene_issues(
    session: Any,
    backup_id: str,
    staged_issue_meta: List[Dict[str, Any]],
    msg_to_channel_did: Dict[str, str],
    chan_by_pk: Dict[int, ChannelModel],
    chan_by_did: Dict[str, ChannelModel],
    scenes_by_pk: Dict[int, SceneModel],
    scenes_by_chan_pk: Dict[int, List[SceneModel]],
) -> Tuple[int, int]:
    meta_by_pk: Dict[int, Dict[str, Any]] = {
        int(m["pk"]): m
        for m in staged_issue_meta
        if isinstance(m, dict) and m.get("pk") is not None
    }
    if not meta_by_pk:
        return 0, 0

    issues = (
        session.query(SceneIssueModel)
        .filter(
            SceneIssueModel.backup_id == str(backup_id),
            SceneIssueModel.pk.in_(list(meta_by_pk.keys())),
        )
        .all()
    )
    found_pks = {int(iss.pk) for iss in issues}
    missing_count = len(meta_by_pk) - len(found_pks)

    applied = 0
    skipped = max(0, missing_count)

    for iss in issues:
        meta = meta_by_pk.get(int(iss.pk), {})
        cand_mid = str(iss.candidate_message_id or "")
        cand_did = msg_to_channel_did.get(cand_mid) if cand_mid else None

        target_chan: Optional[ChannelModel] = None
        if cand_did and cand_did in chan_by_did:
            target_chan = chan_by_did[cand_did]
        elif iss.scene_pk is not None and int(iss.scene_pk) in scenes_by_pk:
            target_chan = chan_by_pk.get(int(scenes_by_pk[int(iss.scene_pk)].channel_pk))
        elif iss.next_scene_pk is not None and int(iss.next_scene_pk) in scenes_by_pk:
            target_chan = chan_by_pk.get(int(scenes_by_pk[int(iss.next_scene_pk)].channel_pk))

        if target_chan is None or not cand_mid or cand_mid not in msg_to_channel_did:
            session.delete(iss)
            skipped += 1
            continue

        chan_scenes = scenes_by_chan_pk.get(int(target_chan.pk), [])
        target_role = target_chan.indexed_kind or (chan_scenes[0].kind if chan_scenes else None)
        source_role = meta.get("role_kind")
        if not _is_issue_compatible_with_role(
            source_role,
            target_role,
            iss.kind,
            iss.reason,
            iss.resolution,
        ):
            session.delete(iss)
            skipped += 1
            continue

        if iss.scene_pk is None and iss.next_scene_pk is None:
            cand_sf = snowflake_int(cand_mid)
            if iss.resolution == IssueResolution.SPLIT.value:
                for idx_s, sc in enumerate(chan_scenes):
                    if str(sc.start_message_id) == cand_mid:
                        prev_sc = chan_scenes[idx_s - 1] if idx_s > 0 else None
                        iss.scene_pk = prev_sc.pk if prev_sc else None
                        iss.next_scene_pk = sc.pk
                        break
            if iss.scene_pk is None and iss.next_scene_pk is None and cand_sf > 0:
                for sc in chan_scenes:
                    if snowflake_int(sc.start_message_id) <= cand_sf <= snowflake_int(sc.end_message_id):
                        iss.scene_pk = sc.pk
                        iss.next_scene_pk = None
                        break

        if iss.scene_pk is None and iss.next_scene_pk is None:
            session.delete(iss)
            skipped += 1
            continue

        if (
            (source_role and target_role and source_role != target_role)
            or (
                not source_role
                and target_role == SceneKind.SESSION.value
                and iss.reason in (_RP_ONLY_REASONS | _SESSION_OR_EVENT_REASONS)
            )
        ):
            if iss.reason in (_RP_ONLY_REASONS | _SESSION_OR_EVENT_REASONS):
                iss.reason = IssueReason.MANUAL.value

        applied += 1

    session.flush()
    return applied, skipped


def _apply_staged_custom_names(
    session: Any,
    staged_custom_names: List[Dict[str, Any]],
    all_scenes: List[SceneModel],
) -> Tuple[int, int, Set[int]]:
    if not staged_custom_names:
        return 0, 0, set()

    by_chan_start: Dict[Tuple[str, str], SceneModel] = {}
    by_chan_end: Dict[Tuple[str, str], SceneModel] = {}
    for sc in all_scenes:
        if sc.channel is None:
            continue
        chan_did = str(sc.channel.discord_id)
        if sc.start_message_id:
            by_chan_start[(chan_did, str(sc.start_message_id))] = sc
        if sc.end_message_id:
            by_chan_end[(chan_did, str(sc.end_message_id))] = sc

    applied = 0
    skipped = 0
    updated_event_pks: Set[int] = set()

    for item in staged_custom_names:
        if not isinstance(item, dict):
            skipped += 1
            continue
        chan_did = str(item.get("channel_discord_id") or "")
        start_mid = str(item.get("start_message_id") or "")
        end_mid = str(item.get("end_message_id") or "")
        c_name = str(item.get("custom_name") or "").strip()
        if not chan_did or not c_name:
            skipped += 1
            continue

        matched_sc = by_chan_start.get((chan_did, start_mid)) if start_mid else None
        if matched_sc is None and end_mid:
            matched_sc = by_chan_end.get((chan_did, end_mid))

        if matched_sc is not None:
            matched_sc.custom_name = c_name
            applied += 1
            if matched_sc.event_pk is not None:
                updated_event_pks.add(int(matched_sc.event_pk))
        else:
            skipped += 1

    session.flush()
    return applied, skipped, updated_event_pks


def _scene_matches_snap(sc: SceneModel, snap: Dict[str, Any]) -> bool:
    chan_did = str(sc.channel.discord_id) if sc.channel else str(sc.channel_pk)
    if sc.start_message_id and (chan_did, str(sc.start_message_id)) in snap["start_keys"]:
        return True
    if sc.end_message_id and (chan_did, str(sc.end_message_id)) in snap["end_keys"]:
        return True
    return False


def _partition_event_movements(
    raw_movements: Optional[Dict[str, Any]],
    partitions: List[List[SceneModel]],
) -> List[Dict[str, List[Dict[str, Any]]]]:
    out: List[Dict[str, List[Dict[str, Any]]]] = [{} for _ in partitions]
    if not isinstance(raw_movements, dict) or not raw_movements:
        return out

    pk_sets = [{int(sc.pk) for sc in part} for part in partitions]
    chan_sets = [
        {str(sc.channel.discord_id) for sc in part if sc.channel is not None}
        for part in partitions
    ]
    pk_by_chan = [
        {
            str(sc.channel.discord_id): int(sc.pk)
            for sc in part
            if sc.channel is not None and sc.channel.type != "GuildPublicThread"
        }
        for part in partitions
    ]

    for cid_str, hops in raw_movements.items():
        if not isinstance(hops, list):
            continue
        for hop in hops:
            if not isinstance(hop, dict):
                continue
            raw_pk = hop.get("scene_pk")
            raw_sid = str(hop.get("scene_id") or "")
            s_pk = (
                int(raw_pk)
                if raw_pk is not None and str(raw_pk).isdigit()
                else (int(raw_sid) if raw_sid.isdigit() else None)
            )
            ch_id = str(hop.get("channel_id") or "")

            target_idx: Optional[int] = None
            if s_pk is not None:
                for idx, pset in enumerate(pk_sets):
                    if s_pk in pset:
                        target_idx = idx
                        break
            if target_idx is None and ch_id:
                for idx, cset in enumerate(chan_sets):
                    if ch_id in cset:
                        target_idx = idx
                        break
            if target_idx is None:
                continue

            h_copy = dict(hop)
            h_copy.pop("scene_key", None)
            resolved_pk = s_pk if (s_pk is not None and s_pk in pk_sets[target_idx]) else pk_by_chan[target_idx].get(ch_id)
            if resolved_pk is not None:
                h_copy["scene_pk"] = int(resolved_pk)
                h_copy["scene_id"] = str(resolved_pk)
            out[target_idx].setdefault(str(cid_str), []).append(h_copy)

    return out


def _merge_event_movements(events: List[EventModel], merged_scenes: List[SceneModel]) -> Dict[str, List[Dict[str, Any]]]:
    combined: Dict[str, List[Dict[str, Any]]] = {}
    for ev in events:
        for cid_str, hops in (ev.character_movements or {}).items():
            if isinstance(hops, list):
                combined.setdefault(str(cid_str), []).extend(dict(h) for h in hops if isinstance(h, dict))

    scene_pk_by_chan_id = {
        str(sc.channel.discord_id): int(sc.pk)
        for sc in merged_scenes
        if sc.channel is not None and sc.channel.type != "GuildPublicThread"
    }
    custom_name_by_chan_id = {
        str(sc.channel.discord_id): sc.custom_name
        for sc in merged_scenes
        if sc.channel is not None and sc.custom_name
    }

    final_movements: Dict[str, List[Dict[str, Any]]] = {}
    for cid_str, hops in combined.items():
        hops.sort(
            key=lambda h: (
                _ensure_utc(t.parse_datetime(h.get("first_at"))) or datetime.min.replace(tzinfo=timezone.utc),
                str(h.get("first_message_id") or ""),
            )
        )
        compressed: List[Dict[str, Any]] = []
        for h in hops:
            ch_id = str(h.get("channel_id") or "")
            h_copy = dict(h)
            h_copy.pop("scene_key", None)
            if ch_id in scene_pk_by_chan_id:
                h_copy["scene_pk"] = scene_pk_by_chan_id[ch_id]
                h_copy["scene_id"] = str(scene_pk_by_chan_id[ch_id])
            if ch_id in custom_name_by_chan_id:
                h_copy["custom_name"] = custom_name_by_chan_id[ch_id]
            h_copy["_first_dt"] = _ensure_utc(t.parse_datetime(h_copy.get("first_at"))) or datetime.min.replace(tzinfo=timezone.utc)
            h_copy["_last_dt"] = _ensure_utc(t.parse_datetime(h_copy.get("last_at"))) or datetime.min.replace(tzinfo=timezone.utc)

            if compressed and compressed[-1].get("channel_id") == ch_id:
                prev = compressed[-1]
                prev["last_message_id"] = h_copy.get("last_message_id") or h_copy.get("first_message_id")
                prev["last_at"] = h_copy.get("last_at")
                prev["_last_dt"] = h_copy["_last_dt"]
                prev["message_count"] = int(prev.get("message_count", 0)) + int(h_copy.get("message_count", 0))
            else:
                compressed.append(h_copy)

        smoothed = _smooth_runs(compressed)
        final_movements[str(cid_str)] = [
            {k: v for k, v in r.items() if not k.startswith("_")}
            for r in smoothed
        ]
    return final_movements


def _apply_staged_curated_events(
    session: Any,
    backup_id: str,
    staged_events: List[Dict[str, Any]],
    updated_event_pks: Set[int],
) -> Tuple[int, int]:
    target_events = (
        session.query(EventModel)
        .options(selectinload(EventModel.scenes).joinedload(SceneModel.channel))
        .filter(EventModel.backup_id == str(backup_id))
        .order_by(EventModel.start_at.asc(), EventModel.pk.asc())
        .all()
    )

    if not staged_events:
        for ev in target_events:
            if int(ev.pk) in updated_event_pks:
                ev.character_movements = sync_event_character_movements(list(ev.scenes), ev.character_movements)
        session.flush()
        return 0, 0

    if not target_events:
        return 0, len(staged_events)

    norm_snaps: List[Dict[str, Any]] = []
    for se in staged_events:
        if not isinstance(se, dict):
            continue
        start_keys: Set[Tuple[str, str]] = set()
        end_keys: Set[Tuple[str, str]] = set()
        for mk in se.get("member_keys") or []:
            if isinstance(mk, (list, tuple)) and len(mk) >= 2 and mk[0] and mk[1]:
                start_keys.add((str(mk[0]), str(mk[1])))
                if len(mk) >= 3 and mk[2]:
                    end_keys.add((str(mk[0]), str(mk[2])))
        if start_keys or end_keys:
            norm_snaps.append(
                {
                    "name": se.get("name"),
                    "is_curated": bool(se.get("is_curated")),
                    "start_keys": start_keys,
                    "end_keys": end_keys,
                }
            )

    if not norm_snaps:
        return 0, len(staged_events)

    curated_snaps = [se for se in norm_snaps if se["is_curated"]]
    clusters_changed = False

    # Step 1: Curated splits
    for ev in list(target_events):
        ev_scenes = sorted(
            list(ev.scenes),
            key=lambda s: (_ensure_utc(s.start_at) or datetime.min.replace(tzinfo=timezone.utc), int(s.pk)),
        )
        overlapping = [se for se in curated_snaps if any(_scene_matches_snap(sc, se) for sc in ev_scenes)]
        if len(overlapping) < 2:
            continue

        partitions: List[List[SceneModel]] = [[] for _ in overlapping]
        unassigned: List[SceneModel] = []
        for sc in ev_scenes:
            placed = False
            for idx, se in enumerate(overlapping):
                if _scene_matches_snap(sc, se):
                    partitions[idx].append(sc)
                    placed = True
                    break
            if not placed:
                unassigned.append(sc)

        non_empty = [idx for idx, plist in enumerate(partitions) if plist]
        if len(non_empty) < 2:
            continue

        clusters_changed = True
        if unassigned:
            partitions[non_empty[0]].extend(unassigned)

        non_empty_parts = [partitions[idx] for idx in non_empty]
        part_movements = _partition_event_movements(ev.character_movements, non_empty_parts)

        # First partition reuses `ev`
        first_se = overlapping[non_empty[0]]
        first_scenes = non_empty_parts[0]
        if first_se.get("name"):
            ev.name = first_se["name"]
        ev.is_curated = True
        ev.character_movements = part_movements[0]
        _recompute_event_from_scenes(ev, first_scenes)
        updated_event_pks.add(int(ev.pk))

        for part_offset, snap_idx in enumerate(non_empty[1:], start=1):
            se = overlapping[snap_idx]
            part_scenes = non_empty_parts[part_offset]
            new_ev = EventModel(
                backup_id=str(backup_id),
                event_key=f"tmp-imp-split-{ev.pk}-{part_offset}",
                name=se.get("name"),
                status=SceneStatus.OPEN.value,
                start_at=ev.start_at,
                end_at=ev.end_at,
                message_count=0,
                is_curated=True,
                character_movements=part_movements[part_offset],
            )
            session.add(new_ev)
            session.flush()
            for sc in part_scenes:
                sc.event = new_ev
                sc.event_pk = new_ev.pk
            _recompute_event_from_scenes(new_ev, part_scenes)
            target_events.append(new_ev)
            updated_event_pks.add(int(new_ev.pk))

    session.flush()

    # Step 2: Curated merges
    for se in curated_snaps:
        matching = [
            ev
            for ev in target_events
            if any(_scene_matches_snap(sc, se) for sc in ev.scenes)
        ]
        if len(matching) < 2:
            continue

        clusters_changed = True
        matching.sort(
            key=lambda e: (_ensure_utc(e.start_at) or datetime.min.replace(tzinfo=timezone.utc), int(e.pk))
        )
        primary = matching[0]
        secondaries = matching[1:]
        merged_scenes = list(primary.scenes)
        for sec in secondaries:
            for sc in list(sec.scenes):
                sc.event = primary
                sc.event_pk = primary.pk
                merged_scenes.append(sc)
        session.flush()

        if se.get("name"):
            primary.name = se["name"]
        primary.is_curated = True
        primary.character_movements = _merge_event_movements(matching, merged_scenes)
        _recompute_event_from_scenes(primary, merged_scenes)
        updated_event_pks.add(int(primary.pk))

        for sec in secondaries:
            updated_event_pks.discard(int(sec.pk))
            target_events.remove(sec)
            session.delete(sec)
        session.flush()

    # Step 3: 1-to-1 name & is_curated restoration
    matched_snap_indices: Set[int] = set()
    for ev in target_events:
        ev_scenes = (
            session.query(SceneModel)
            .options(joinedload(SceneModel.channel))
            .filter(SceneModel.event_pk == ev.pk)
            .all()
        )
        best_idx = -1
        best_overlap = 0
        for idx, se in enumerate(norm_snaps):
            overlap = sum(1 for sc in ev_scenes if _scene_matches_snap(sc, se))
            if overlap > best_overlap:
                best_overlap = overlap
                best_idx = idx
        if best_idx >= 0 and best_overlap > 0:
            matched_snap_indices.add(best_idx)
            best_se = norm_snaps[best_idx]
            if best_se.get("name"):
                ev.name = best_se["name"]
            if best_se.get("is_curated"):
                ev.is_curated = True
            updated_event_pks.add(int(ev.pk))

    # Step 4: Chronological event_key normalization & character_movements sync
    if clusters_changed:
        target_events.sort(
            key=lambda e: (_ensure_utc(e.start_at) or datetime.min.replace(tzinfo=timezone.utc), int(e.pk))
        )
        for ev in target_events:
            ev.event_key = f"tmp-imp-renum-{ev.pk}"
        session.flush()
        for idx, ev in enumerate(target_events, start=1):
            ev.event_key = f"ev-{idx}"
        session.flush()

    for ev in target_events:
        if clusters_changed or int(ev.pk) in updated_event_pks:
            ev_scenes = (
                session.query(SceneModel)
                .options(joinedload(SceneModel.channel))
                .filter(SceneModel.event_pk == ev.pk)
                .all()
            )
            ev.character_movements = sync_event_character_movements(ev_scenes, ev.character_movements)

    session.flush()
    applied = len(matched_snap_indices)
    skipped = len(norm_snaps) - applied
    return applied, skipped


def finalize_curation_import_post_sync(backup_id: str, backup_path: str) -> Dict[str, int]:
    """
    Reconciles staged curation import (`Info/.pending_curation_import.json`) once initial sync
    completes indexing:
    - Links imported `FlaggedMessageModel` rows via `skeletons.sqlite` (pruning excluded/deleted ones)
    - Links/validates imported `SceneIssueModel` rows (pruning excluded/deleted/incompatible ones)
    - Applies staged `scene_custom_names` and `curated_events`
    - Logs summary and removes `Info/.pending_curation_import.json`
    """
    try:
        pending_file = _pending_curation_path(backup_path)
    except ValueError:
        return {}
    if not pending_file.is_file():
        return {}

    staged = t.load_from_json(pending_file.as_posix())
    if not isinstance(staged, dict):
        pending_file.unlink(missing_ok=True)
        return {}

    require_db(backup_path, backup_id=backup_id)
    init_db(engine_or_backup_id=backup_id, backup_path=backup_path, check_version=True)

    staged_flagged_mids = {str(m) for m in (staged.get("imported_flagged_mids") or []) if m}
    staged_issue_meta = [m for m in (staged.get("imported_issue_meta") or []) if isinstance(m, dict)]
    staged_custom_names = [s for s in (staged.get("scene_custom_names") or []) if isinstance(s, dict)]
    staged_events = [e for e in (staged.get("curated_events") or []) if isinstance(e, dict)]
    pre_pruned_issues = int(staged.get("pre_pruned_incompatible_issues") or 0)

    needed_mids = set(staged_flagged_mids)
    for m in staged_issue_meta:
        if m.get("candidate_message_id"):
            needed_mids.add(str(m["candidate_message_id"]))

    msg_to_channel_did = _lookup_skeleton_channels_for_mids(backup_id, backup_path, needed_mids)

    with db_session(backup_id=backup_id, backup_path=backup_path) as session:
        channels = (
            session.query(ChannelModel)
            .filter(ChannelModel.backup_id == str(backup_id))
            .all()
        )
        chan_by_pk: Dict[int, ChannelModel] = {int(ch.pk): ch for ch in channels if ch.pk is not None}
        chan_by_did: Dict[str, ChannelModel] = {str(ch.discord_id): ch for ch in channels}

        all_scenes = (
            session.query(SceneModel)
            .options(joinedload(SceneModel.channel))
            .filter(SceneModel.backup_id == str(backup_id))
            .order_by(SceneModel.start_at.asc(), SceneModel.pk.asc())
            .all()
        )
        scenes_by_pk: Dict[int, SceneModel] = {int(sc.pk): sc for sc in all_scenes}
        scenes_by_chan_pk: Dict[int, List[SceneModel]] = {}
        for sc in all_scenes:
            scenes_by_chan_pk.setdefault(int(sc.channel_pk), []).append(sc)
        for sc_list in scenes_by_chan_pk.values():
            sc_list.sort(key=lambda s: (snowflake_int(s.start_message_id), int(s.pk)))

        flagged_applied, flagged_skipped = _link_or_prune_flagged_messages(
            session,
            backup_id,
            staged_flagged_mids,
            msg_to_channel_did,
            chan_by_did,
        )
        issues_applied, issues_skipped = _link_or_prune_scene_issues(
            session,
            backup_id,
            staged_issue_meta,
            msg_to_channel_did,
            chan_by_pk,
            chan_by_did,
            scenes_by_pk,
            scenes_by_chan_pk,
        )
        custom_names_applied, custom_names_skipped, updated_event_pks = _apply_staged_custom_names(
            session,
            staged_custom_names,
            all_scenes,
        )
        events_applied, events_skipped = _apply_staged_curated_events(
            session,
            backup_id,
            staged_events,
            updated_event_pks,
        )

        b_row = session.query(BackupModel).filter(BackupModel.backup_id == str(backup_id)).first()
        if b_row is not None and b_row.debug_files:
            export_curation_snapshots(session, str(backup_id), backup_path)

    if is_sqlite_tmp_cache_enabled():
        sync_dirty_sqlite_dbs(force=True)

    pending_file.unlink(missing_ok=True)

    issues_skipped += pre_pruned_issues
    total_skipped = flagged_skipped + issues_skipped + custom_names_skipped + events_skipped
    t.log(
        "info",
        f"Imported curation: {flagged_applied} flagged messages, {issues_applied} scene issues, "
        f"{custom_names_applied} custom scene names, {events_applied} events applied; "
        f"{total_skipped} skipped for excluded/deleted/incompatible channels.",
    )

    return {
        "flagged_applied": flagged_applied,
        "flagged_skipped": flagged_skipped,
        "issues_applied": issues_applied,
        "issues_skipped": issues_skipped,
        "custom_names_applied": custom_names_applied,
        "custom_names_skipped": custom_names_skipped,
        "events_applied": events_applied,
        "events_skipped": events_skipped,
        "total_skipped": total_skipped,
    }
