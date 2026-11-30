"""
Offline storage mode service: one-way Backup archiving and local DCE JSON folder scanning.
"""

from __future__ import annotations

import os
import re
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from sqlalchemy import func

from assign_ids import assign_ids_in_memory
from db.config_service import (
    build_category_name_to_id_map,
    load_backup_config_dict,
    upgrade_category_names_to_ids,
)
from db.models import (
    BackupModel,
    ChannelModel,
    EventModel,
    SceneKind,
    SceneModel,
    SeenDiscordUserModel,
    StorageMode,
    SyncStatus,
)
from db.scene_service import upsert_channel_skeletons
from db.serializers import clear_runtime_step_overrides
from db.session import (
    db_session,
    get_skeleton_engine,
    has_db,
    init_db,
    is_sqlite_tmp_cache_enabled,
    require_db,
    sync_dirty_sqlite_dbs,
)
from db.skeleton_models import TUPPER_ID_MAX
from db.snapshots import export_backup_config_snapshot, export_backup_info_snapshot
from fix_bad_messages import build_skeletons_from_messages
from models import CharacterList
from models.backup_context import BackupContext
from utils import exceptions as exc
from utils import tricks as t
from utils.path_safety import (
    CHANNEL_ID_RE,
    safe_join_within,
    strip_category_prefix,
    validate_backup_id,
)

_THREAD_TYPES = frozenset({"GuildPublicThread", "GuildPrivateThread", "GuildNewsThread"})
_POS_PREFIX_RE = re.compile(r"^(?:(\d+)-)?(\d+)#\s*")


def _validate_discord_id(value: Any, field_name: str, *, allow_empty: bool = False) -> Optional[str]:
    if value is None or str(value).strip() == "":
        if allow_empty:
            return None
        raise ValueError(f"Missing {field_name} in DCE JSON header")
    if isinstance(value, bool):
        raise ValueError(f"Invalid {field_name}: boolean is not a Discord ID")
    cleaned = str(value).strip()
    if not CHANNEL_ID_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid {field_name} '{cleaned}': must be 1-20 ASCII digits")
    return cleaned


def _parse_pos_prefix(name_or_stem: str) -> Optional[int]:
    m = _POS_PREFIX_RE.match(str(name_or_stem or "").strip())
    if not m:
        return None
    try:
        return int(m.group(2))
    except (TypeError, ValueError):
        return None


def _synthetic_category_id(seed_name: str) -> str:
    crc = zlib.crc32(str(seed_name).strip().lower().encode("utf-8")) & 0xFFFFFFFF
    return str(100000000000000000 + crc)


def _derive_backup_rel_path(backup_path: str) -> Optional[str]:
    p = Path(backup_path)
    if p.parent.name == "Backups":
        return f"Backups/{p.name}"
    return None


def _scan_safe_dce_json_files(data_root: Path) -> List[Tuple[str, Path, Tuple[str, ...]]]:
    """
    Walks `<backup_path>/Data` safely without following symlinked directories,
    skipping files starting with `_` or ending in `_scenes.json`, and strictly
    enforcing `safe_join_within(data_root, ...)` on every discovered JSON file.
    """
    results: List[Tuple[str, Path, Tuple[str, ...]]] = []
    for dirpath, dirnames, filenames in os.walk(data_root.as_posix(), followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("_"))
        for fname in sorted(filenames):
            if not fname.lower().endswith(".json"):
                continue
            if fname.startswith("_") or fname.endswith("_scenes.json"):
                continue
            full_path = Path(dirpath) / fname
            rel_path = full_path.relative_to(data_root)
            safe_cand = safe_join_within(data_root, *rel_path.parts)
            results.append((rel_path.as_posix(), safe_cand, rel_path.parts))
    return results


def _parse_dce_json_entry(
    rel_posix: str,
    file_path: Path,
    rel_parts: Tuple[str, ...],
) -> Dict[str, Any]:
    try:
        payload = t.load_from_json(file_path.as_posix())
    except Exception as e:
        raise ValueError(f"Failed to parse JSON '{rel_posix}': {e}") from e

    if not isinstance(payload, dict):
        raise ValueError(f"Expected JSON object in '{rel_posix}'")
    chan = payload.get("channel")
    if not isinstance(chan, dict):
        raise ValueError(f"Missing 'channel' header object in '{rel_posix}'")

    guild = payload.get("guild") if isinstance(payload.get("guild"), dict) else {}
    guild_id = _validate_discord_id(guild.get("id"), "guild.id", allow_empty=True)
    guild_name = str(guild.get("name") or "").strip()

    chan_id = _validate_discord_id(chan.get("id"), "channel.id", allow_empty=False)
    raw_type = str(chan.get("type") or "GuildTextChat").strip() or "GuildTextChat"
    is_thread = raw_type in _THREAD_TYPES
    chan_type = "GuildPublicThread" if is_thread else (
        "GuildForum" if raw_type == "GuildForum" else (
            "GuildTextChat" if raw_type in ("GuildTextChat", "0") else raw_type[:32]
        )
    )
    chan_name = str(chan.get("name") or chan_id).strip()[:64]
    cat_id = _validate_discord_id(chan.get("categoryId"), "channel.categoryId", allow_empty=True)
    cat_name = str(chan.get("category") or "").strip()

    raw_msgs = payload.get("messages")
    messages = raw_msgs if isinstance(raw_msgs, list) else []
    msg_ids = [
        int(m["id"])
        for m in messages
        if isinstance(m, dict) and str(m.get("id") or "").isdigit()
    ]
    last_msg_id = str(max(msg_ids)) if msg_ids else None

    return {
        "rel_posix": rel_posix,
        "rel_parts": rel_parts,
        "guild_id": guild_id,
        "guild_name": guild_name,
        "channel_id": chan_id,
        "channel_type": chan_type,
        "is_thread": is_thread,
        "channel_name": chan_name,
        "category_id": cat_id,
        "category_name": cat_name,
        "pos_hint": _parse_pos_prefix(Path(rel_posix).stem),
        "cat_pos_hint": _parse_pos_prefix(rel_parts[0]) if len(rel_parts) >= 2 else None,
        "messages": messages,
        "message_count": len(messages),
        "last_message_id": last_msg_id,
    }


def _upsert_seen_users_idempotent(
    session: Any,
    backup_id: str,
    seen_users_acc: Dict[str, Dict[str, Any]],
) -> int:
    if not seen_users_acc:
        return 0
    existing = {
        u.discord_user_id: u
        for u in session.query(SeenDiscordUserModel).filter(
            SeenDiscordUserModel.backup_id == str(backup_id)
        ).all()
    }
    for uid_str, info in seen_users_acc.items():
        if not uid_str.isdigit() or int(uid_str) < TUPPER_ID_MAX:
            continue
        uname = str(info.get("username") or f"User #{uid_str}")[:128]
        gname = (str(info.get("global_name") or "").strip()[:128]) or None
        nick = (str(info.get("nickname") or "").strip()[:128]) or None
        msg_cnt = int(info.get("message_count") or 0)
        last_dt = info.get("last_seen_at")

        row = existing.get(uid_str)
        if row is None:
            row = SeenDiscordUserModel(
                backup_id=str(backup_id),
                discord_user_id=uid_str,
                username=uname,
                global_name=gname,
                nickname=nick,
                is_current_member=False,
                message_count=msg_cnt,
                last_seen_at=last_dt,
            )
            session.add(row)
            existing[uid_str] = row
        else:
            if uname and (not row.username or row.username.startswith("User #")):
                row.username = uname
            if gname:
                row.global_name = gname
            if nick:
                row.nickname = nick
            row.message_count = msg_cnt
            if last_dt is not None:
                cur_dt = t.parse_datetime(row.last_seen_at)
                if cur_dt is None or last_dt > cur_dt:
                    row.last_seen_at = last_dt
    session.flush()
    return len(existing)


def archive_backup_immediate(backup_id: str, backup_path: str) -> Dict[str, Any]:
    """
    Immediately locks a backup into `StorageMode.OFFLINE` without fetching Discord history.
    Used for `full` (without final sync) and `backupless` (skeleton-only freeze).
    Rejects backups already in `offline` mode or actively syncing.
    """
    safe_id = validate_backup_id(backup_id)
    require_db(backup_path, backup_id=safe_id)

    with db_session(backup_id=safe_id, backup_path=backup_path) as session:
        backup = session.query(BackupModel).filter(BackupModel.backup_id == safe_id).first()
        if backup is None:
            raise ValueError(f"Backup '{safe_id}' not found in database.")

        prev_mode = str(backup.storage_mode or StorageMode.BACKUPLESS.value)
        if prev_mode == StorageMode.OFFLINE.value:
            raise ValueError(f"Backup '{safe_id}' is already in offline storage mode.")
        if str(backup.sync_status or "") == SyncStatus.SYNCING.value:
            raise ValueError(f"Cannot archive backup '{safe_id}' while sync is in progress.")

        backup.storage_mode = StorageMode.OFFLINE.value
        backup.active_sync_mode = None
        if backup.sync_status in (SyncStatus.PAUSED.value, SyncStatus.FAILED.value):
            backup.sync_status = SyncStatus.IDLE.value
            backup.sync_error = None
        session.flush()

        if backup.debug_files:
            export_backup_config_snapshot(session, safe_id, backup_path, force=True)
            export_backup_info_snapshot(
                session, safe_id, scope="base", write_to_disk=True, backup_path=backup_path
            )

    clear_runtime_step_overrides(safe_id)
    if is_sqlite_tmp_cache_enabled():
        sync_dirty_sqlite_dbs(force=True)
    t.invalidate_backups_index_cache()
    t.log("info", f"Archived backup '{safe_id}' immediately ({prev_mode} -> offline).")

    return {
        "backup_id": safe_id,
        "previous_storage_mode": prev_mode,
        "storage_mode": StorageMode.OFFLINE.value,
    }


def _upsert_channel_hierarchy_from_entries(
    session: Any,
    backup_id: str,
    entries: List[Dict[str, Any]],
) -> Tuple[int, int, int]:
    existing_rows = (
        session.query(ChannelModel)
        .filter(ChannelModel.backup_id == str(backup_id))
        .all()
    )
    by_discord_id: Dict[str, ChannelModel] = {str(ch.discord_id): ch for ch in existing_rows}

    non_threads = [e for e in entries if not e["is_thread"]]
    threads = [e for e in entries if e["is_thread"]]

    # Seed normalized category name -> ID lookup before scanning non-threads so entries
    # missing categoryId merge into existing DB or explicit-ID categories cleanly.
    cat_by_norm_name: Dict[str, str] = {}
    for ch in existing_rows:
        if ch.type == "GuildCategory":
            norm = (strip_category_prefix(ch.name) or str(ch.name)).strip().lower()
            if norm:
                cat_by_norm_name[norm] = str(ch.discord_id)
    for entry in non_threads:
        if entry["category_id"]:
            folder_cat = (
                entry["rel_parts"][0]
                if len(entry["rel_parts"]) >= 2 and entry["rel_parts"][0].lower() != "threads"
                else ""
            )
            hint_name = entry["category_name"] or folder_cat
            if hint_name:
                norm = (strip_category_prefix(hint_name) or hint_name).strip().lower()
                if norm and norm not in cat_by_norm_name:
                    cat_by_norm_name[norm] = entry["category_id"]

    categories_meta: Dict[str, Dict[str, Any]] = {}
    for idx, entry in enumerate(non_threads, start=1):
        folder_cat = (
            entry["rel_parts"][0]
            if len(entry["rel_parts"]) >= 2 and entry["rel_parts"][0].lower() != "threads"
            else ""
        )
        raw_cat_name = entry["category_name"] or folder_cat or (
            "Uncategorized" if not entry["category_id"] else entry["category_id"]
        )
        stripped_cat_name = strip_category_prefix(raw_cat_name) or raw_cat_name
        norm_cat_name = stripped_cat_name.strip().lower()
        if entry["category_id"]:
            cat_did = entry["category_id"]
        elif norm_cat_name and norm_cat_name in cat_by_norm_name:
            cat_did = cat_by_norm_name[norm_cat_name]
        elif entry["category_name"] or folder_cat:
            cat_did = _synthetic_category_id(stripped_cat_name)
        else:
            cat_did = "0"
        if norm_cat_name and norm_cat_name not in cat_by_norm_name and cat_did != "0":
            cat_by_norm_name[norm_cat_name] = cat_did

        entry["_resolved_cat_did"] = cat_did
        cat_pos = entry["cat_pos_hint"] if entry["cat_pos_hint"] is not None else idx
        cat_path = (
            entry["rel_parts"][0][:255]
            if len(entry["rel_parts"]) >= 2 and entry["rel_parts"][0].lower() != "threads"
            else f"{cat_pos}# {stripped_cat_name}"[:255]
        )
        if cat_did not in categories_meta:
            categories_meta[cat_did] = {
                "discord_id": cat_did,
                "name": stripped_cat_name[:64],
                "position": int(cat_pos),
                "path": cat_path,
            }

    for cat_did, meta in categories_meta.items():
        norm = (strip_category_prefix(meta["name"]) or meta["name"]).strip().lower()
        if norm and norm not in cat_by_norm_name and cat_did != "0":
            cat_by_norm_name[norm] = cat_did

    # Upsert GuildCategory rows
    cat_rows_by_did: Dict[str, ChannelModel] = {}
    for ch in existing_rows:
        if ch.type == "GuildCategory":
            cat_rows_by_did[str(ch.discord_id)] = ch

    def _ensure_category_row(cat_did: str, name: str, pos: int, path: str) -> ChannelModel:
        row = by_discord_id.get(cat_did)
        if row is None or row.type != "GuildCategory":
            row = ChannelModel(
                backup_id=str(backup_id),
                discord_id=str(cat_did),
                type="GuildCategory",
                parent_pk=None,
                name=str(name)[:64],
                position=int(pos),
                path=str(path)[:255],
                is_deleted=False,
                is_excluded_move=False,
                sync_status="synced",
            )
            session.add(row)
            session.flush()
            by_discord_id[str(cat_did)] = row
        else:
            row.name = str(name)[:64]
            row.position = int(pos)
            row.path = str(path)[:255]
            row.is_deleted = False
            row.is_excluded_move = False
            row.sync_status = "synced"
        cat_rows_by_did[str(cat_did)] = row
        norm = (strip_category_prefix(row.name) or str(row.name)).strip().lower()
        if norm:
            cat_by_norm_name[norm] = str(row.discord_id)
        return row

    for cat_did, meta in sorted(categories_meta.items(), key=lambda kv: (kv[1]["position"], kv[0])):
        _ensure_category_row(cat_did, meta["name"], meta["position"], meta["path"])

    # Upsert non-thread channel rows (GuildTextChat / GuildForum / etc.)
    non_thread_rows_by_did: Dict[str, ChannelModel] = {}
    sorted_non_threads = sorted(
        non_threads,
        key=lambda e: (e["pos_hint"] if e["pos_hint"] is not None else 999999, e["rel_posix"]),
    )
    for seq_idx, entry in enumerate(sorted_non_threads, start=1):
        cat_did = entry["_resolved_cat_did"]
        cat_row = cat_rows_by_did[cat_did]
        chan_did = entry["channel_id"]
        chan_pos = int(entry["pos_hint"]) if entry["pos_hint"] is not None else seq_idx
        row = by_discord_id.get(chan_did)
        if row is None:
            row = ChannelModel(
                backup_id=str(backup_id),
                discord_id=chan_did,
                type=entry["channel_type"],
                parent_pk=cat_row.pk,
                name=entry["channel_name"],
                position=chan_pos,
                path=entry["rel_posix"][:255],
                is_deleted=False,
                is_excluded_move=False,
                message_count=entry["message_count"],
                last_message_id=entry["last_message_id"],
                sync_status="synced",
            )
            session.add(row)
            session.flush()
            by_discord_id[chan_did] = row
        else:
            row.type = entry["channel_type"]
            row.parent_pk = cat_row.pk
            row.name = entry["channel_name"]
            row.position = chan_pos
            row.path = entry["rel_posix"][:255]
            row.is_deleted = False
            row.is_excluded_move = False
            row.message_count = entry["message_count"]
            row.last_message_id = entry["last_message_id"]
            row.sync_status = "synced"
        non_thread_rows_by_did[chan_did] = row

    # Upsert threads (attaching to existing channel or creating GuildForum parent if needed)
    sorted_threads = sorted(
        threads,
        key=lambda e: (e["pos_hint"] if e["pos_hint"] is not None else 999999, e["rel_posix"]),
    )
    thread_rows_by_did: Dict[str, ChannelModel] = {}
    fallback_cat_pos = len(cat_rows_by_did) + 1
    for seq_idx, entry in enumerate(sorted_threads, start=1):
        rel_parts = entry["rel_parts"]
        parent_did = entry["category_id"]
        if parent_did:
            effective_parent_did = parent_did
        else:
            if len(rel_parts) >= 2:
                is_threads_subdir = (
                    (len(rel_parts) >= 3 and rel_parts[1].lower() == "threads")
                    or (len(rel_parts) == 2 and rel_parts[0].lower() == "threads")
                )
                if is_threads_subdir and entry["category_name"]:
                    folder_key = f"{'/'.join(rel_parts[:-1])}/{entry['category_name'].strip()}"
                else:
                    folder_key = "/".join(rel_parts[:-1])
            else:
                folder_key = entry["category_name"] or entry["rel_posix"]
            effective_parent_did = _synthetic_category_id(f"forum_{folder_key}")

        parent_row = non_thread_rows_by_did.get(effective_parent_did)
        if parent_row is None:
            existing_parent = by_discord_id.get(effective_parent_did)
            if existing_parent is not None and existing_parent.type != "GuildCategory":
                parent_row = existing_parent
                non_thread_rows_by_did[effective_parent_did] = parent_row

        if parent_row is None:
            cat_folder = rel_parts[0] if (len(rel_parts) >= 2 and rel_parts[0].lower() != "threads") else ""
            cat_norm = (strip_category_prefix(cat_folder) or cat_folder).strip().lower()
            matched_cat_did = cat_by_norm_name.get(cat_norm) if cat_norm else None
            if matched_cat_did and matched_cat_did in cat_rows_by_did:
                target_cat = cat_rows_by_did[matched_cat_did]
            else:
                if cat_folder:
                    cat_name = (strip_category_prefix(cat_folder) or cat_folder)[:64]
                    cat_did_syn = _synthetic_category_id(cat_name)
                    cat_pos_val = entry["cat_pos_hint"] if entry["cat_pos_hint"] is not None else fallback_cat_pos
                    fallback_cat_pos += 1
                    target_cat = _ensure_category_row(cat_did_syn, cat_name, cat_pos_val, cat_folder[:255])
                else:
                    target_cat = cat_rows_by_did.get("0") or _ensure_category_row(
                        "0", "Uncategorized", fallback_cat_pos, "Uncategorized"
                    )

            forum_did = effective_parent_did
            fallback_forum_name = (
                (strip_category_prefix(rel_parts[1]) or rel_parts[1])
                if (len(rel_parts) >= 3 and rel_parts[1].lower() != "threads")
                else ""
            )
            forum_name = (entry["category_name"] or fallback_forum_name or forum_did)[:64]
            forum_pos = 1
            if len(rel_parts) >= 3 and rel_parts[1].lower() != "threads":
                forum_pos = _parse_pos_prefix(rel_parts[1]) or 1
                forum_path = f"{rel_parts[0]}/{rel_parts[1]}"[:255]
            else:
                forum_path = f"{target_cat.path}/{forum_pos}# {forum_name}"[:255]

            parent_row = ChannelModel(
                backup_id=str(backup_id),
                discord_id=str(forum_did),
                type="GuildForum",
                parent_pk=target_cat.pk,
                name=forum_name,
                position=int(forum_pos),
                path=forum_path,
                is_deleted=False,
                is_excluded_move=False,
                sync_status="synced",
            )
            session.add(parent_row)
            session.flush()
            by_discord_id[str(forum_did)] = parent_row
            non_thread_rows_by_did[str(forum_did)] = parent_row

        th_did = entry["channel_id"]
        th_pos = int(entry["pos_hint"]) if entry["pos_hint"] is not None else seq_idx
        th_row = by_discord_id.get(th_did)
        if th_row is None:
            th_row = ChannelModel(
                backup_id=str(backup_id),
                discord_id=th_did,
                type="GuildPublicThread",
                parent_pk=parent_row.pk,
                name=entry["channel_name"],
                position=th_pos,
                path=entry["rel_posix"][:255],
                is_deleted=False,
                is_excluded_move=False,
                message_count=entry["message_count"],
                last_message_id=entry["last_message_id"],
                sync_status="synced",
            )
            session.add(th_row)
            session.flush()
            by_discord_id[th_did] = th_row
        else:
            th_row.type = "GuildPublicThread"
            th_row.parent_pk = parent_row.pk
            th_row.name = entry["channel_name"]
            th_row.position = th_pos
            th_row.path = entry["rel_posix"][:255]
            th_row.is_deleted = False
            th_row.is_excluded_move = False
            th_row.message_count = entry["message_count"]
            th_row.last_message_id = entry["last_message_id"]
            th_row.sync_status = "synced"
        thread_rows_by_did[th_did] = th_row

    session.flush()
    return len(cat_rows_by_did), len(non_thread_rows_by_did), len(thread_rows_by_did)


def scan_local_json_folder_to_db(
    backup_id: str,
    backup_path: str,
    backup_name: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Scans `<backup_path>/Data/**/*.json` for DCE-compatible exports (skipping `_*` and `*_scenes.json`),
    initializes `backup.sqlite` + `skeletons.sqlite` in `StorageMode.OFFLINE`, populates channels,
    skeletons, characters, and seen users, and runs `index_scenes(..., rescan_json=True)`.
    """
    safe_id = validate_backup_id(backup_id)
    b_dir = Path(backup_path)
    data_root = b_dir / "Data"
    if not data_root.is_dir():
        raise ValueError(f"Data directory not found at '{data_root}'")

    discovered_files = _scan_safe_dce_json_files(data_root)
    if not discovered_files:
        raise ValueError(f"No DCE channel JSON files found under '{data_root}'")

    parsed_entries: List[Dict[str, Any]] = [
        _parse_dce_json_entry(rel_posix, file_path, rel_parts)
        for rel_posix, file_path, rel_parts in discovered_files
    ]

    guild_id = next((e["guild_id"] for e in parsed_entries if e["guild_id"]), None)
    guild_name = next((e["guild_name"] for e in parsed_entries if e["guild_name"]), None)

    init_db(engine_or_backup_id=safe_id, backup_path=b_dir.as_posix())
    get_skeleton_engine(backup_id=safe_id, backup_path=b_dir.as_posix())

    now_utc = datetime.now(timezone.utc)
    rel_backup_path = _derive_backup_rel_path(b_dir.as_posix())

    with db_session(backup_id=safe_id, backup_path=b_dir.as_posix()) as session:
        backup = session.query(BackupModel).filter(BackupModel.backup_id == safe_id).first()
        resolved_bname = (
            str(backup_name).strip()
            if backup_name and str(backup_name).strip()
            else (
                (backup.backup_name if backup and backup.backup_name else None)
                or guild_name
                or b_dir.name
                or safe_id
            )
        )
        if backup is None:
            backup = BackupModel(
                backup_id=safe_id,
                backup_name=resolved_bname[:128],
                server_id=guild_id,
                server_name=guild_name[:128] if guild_name else None,
                path=rel_backup_path,
                created_at=now_utc,
                storage_mode=StorageMode.OFFLINE.value,
                sync_status=SyncStatus.IDLE.value,
                active_sync_mode=None,
                last_synced_at=now_utc,
            )
            session.add(backup)
            session.flush()
        else:
            if backup_name and str(backup_name).strip():
                backup.backup_name = str(backup_name).strip()[:128]
            elif not backup.backup_name:
                backup.backup_name = resolved_bname[:128]
            if guild_id and not backup.server_id:
                backup.server_id = guild_id
            if guild_name and not backup.server_name:
                backup.server_name = guild_name[:128]
            if rel_backup_path and not backup.path:
                backup.path = rel_backup_path
            backup.storage_mode = StorageMode.OFFLINE.value
            backup.active_sync_mode = None
            backup.sync_status = SyncStatus.IDLE.value
            backup.sync_error = None
            backup.last_synced_at = now_utc

        cats_cnt, chans_cnt, threads_cnt = _upsert_channel_hierarchy_from_entries(
            session, safe_id, parsed_entries
        )
        backup.channels_total = chans_cnt + threads_cnt
        backup.channels_done = chans_cnt + threads_cnt
        session.flush()

        name_to_id = build_category_name_to_id_map(
            session.query(ChannelModel).filter(ChannelModel.backup_id == safe_id).all()
        )
        if name_to_id:
            upgrade_category_names_to_ids(session, safe_id, name_to_id)

        preserved_backup_name = backup.backup_name
        preserved_server_id = backup.server_id
        preserved_server_name = backup.server_name
        preserved_path = backup.path

    # Import backup_config.json into SQLite if present and SQLite config tables are empty
    load_backup_config_dict(backup_id=safe_id, backup_path=b_dir.as_posix())
    with db_session(backup_id=safe_id, backup_path=b_dir.as_posix()) as session:
        b_row = session.query(BackupModel).filter(BackupModel.backup_id == safe_id).first()
        if b_row is not None:
            if preserved_backup_name:
                b_row.backup_name = preserved_backup_name
            if preserved_server_id:
                b_row.server_id = preserved_server_id
            if preserved_server_name:
                b_row.server_name = preserved_server_name
            if preserved_path:
                b_row.path = preserved_path
            b_row.storage_mode = StorageMode.OFFLINE.value
            b_row.active_sync_mode = None
            name_to_id = build_category_name_to_id_map(
                session.query(ChannelModel).filter(ChannelModel.backup_id == safe_id).all()
            )
            if name_to_id:
                upgrade_category_names_to_ids(session, safe_id, name_to_id)

    # Register Tuppers, skeletons, and seen users before indexing
    char_list = CharacterList.load(backup_id=safe_id, base_path=b_dir.as_posix())
    seen_users_acc: Dict[str, Dict[str, Any]] = {}
    for entry in parsed_entries:
        msgs = entry["messages"]
        assign_ids_in_memory(msgs, char_list, seen_users_acc=seen_users_acc)
        skels = build_skeletons_from_messages(msgs, entry["channel_id"])
        upsert_channel_skeletons(
            safe_id,
            b_dir.as_posix(),
            entry["channel_id"],
            skels,
            effective_after_id=0,
        )
    if char_list._new_characters:
        char_list.save()

    with db_session(backup_id=safe_id, backup_path=b_dir.as_posix()) as session:
        seen_cnt = _upsert_seen_users_idempotent(session, safe_id, seen_users_acc)

    from index_scenes import index_scenes

    ctx = BackupContext.create(backup_id=safe_id, backup_path=b_dir.as_posix())
    with BackupContext.activate(context=ctx):
        index_scenes(backup_id=safe_id, backup_path=b_dir.as_posix(), rescan_json=True)

    with db_session(backup_id=safe_id, backup_path=b_dir.as_posix()) as session:
        scenes_cnt = int(
            session.query(func.count(SceneModel.pk))
            .filter(SceneModel.backup_id == safe_id, SceneModel.kind == SceneKind.SCENE.value)
            .scalar()
            or 0
        )
        sessions_cnt = int(
            session.query(func.count(SceneModel.pk))
            .filter(SceneModel.backup_id == safe_id, SceneModel.kind == SceneKind.SESSION.value)
            .scalar()
            or 0
        )
        events_cnt = int(
            session.query(func.count(EventModel.pk))
            .filter(EventModel.backup_id == safe_id)
            .scalar()
            or 0
        )
        b_row = session.query(BackupModel).filter(BackupModel.backup_id == safe_id).first()
        if b_row is not None and b_row.debug_files:
            export_backup_config_snapshot(session, safe_id, b_dir.as_posix(), force=True)
            export_backup_info_snapshot(
                session, safe_id, scope="base", write_to_disk=True, backup_path=b_dir.as_posix()
            )

    if is_sqlite_tmp_cache_enabled():
        sync_dirty_sqlite_dbs(force=True)
    t.invalidate_backups_index_cache()
    t.log(
        "info",
        f"Scanned local JSON archive '{safe_id}': {len(parsed_entries)} file(s), "
        f"{cats_cnt} category(ies), {chans_cnt} channel(s), {threads_cnt} thread(s), "
        f"{scenes_cnt} scene(s), {sessions_cnt} session(s), {events_cnt} event(s).",
    )

    return {
        "backup_id": safe_id,
        "backup_path": b_dir.as_posix(),
        "storage_mode": StorageMode.OFFLINE.value,
        "server_id": guild_id,
        "server_name": guild_name,
        "files_scanned": len(parsed_entries),
        "categories_count": cats_cnt,
        "channels_count": chans_cnt,
        "threads_count": threads_cnt,
        "seen_users_count": seen_cnt,
        "scenes_count": scenes_cnt,
        "sessions_count": sessions_cnt,
        "events_count": events_cnt,
    }
