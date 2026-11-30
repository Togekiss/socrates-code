"""
Unified Resumable Per-Channel Atomic Sync Orchestrator.

Replaces the legacy 8-step DCE/JSON pipeline (`get_server_info` -> `download_channels` ->
`verify_download` -> `update_paths` -> `merge_exports` -> `fix_bad_messages` -> `index_scenes`)
with one streaming per-channel pipeline supporting both `storage_mode == "backupless"`
(zero Data/*.json files) and `storage_mode == "full"` (in-place DCE §7 JSON extension).
"""

from __future__ import annotations

import argparse
import asyncio
import ctypes
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import threading
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Set, Tuple

import httpx
from sqlalchemy import BigInteger, cast, func

import utils.exceptions as exc
import utils.tricks as t
from utils.path_safety import category_matches, expand_category_names, safe_join_within
from assign_ids import assign_ids_in_memory
from db import curation_service, import_service, status_service
from db.config_service import (
    get_category_role_targets,
    load_backup_config_dict,
    save_backup_config_dict,
    upgrade_category_names_to_ids,
)
from db.event_service import save_indexed_events
from db.models import (
    BackupModel,
    ChannelModel,
    FlaggedMessageModel,
    SceneIssueModel,
    SceneKind,
    SceneModel,
    SeenDiscordUserModel,
    StorageMode,
    SyncStatus,
)
from db.scene_service import (
    backup_allows_local_json,
    cleanup_channel_for_role_change,
    collect_channel_role_changes,
    load_channel_skeletons,
    resolve_channel_json_candidate,
    save_channel_indexed_scenes,
    upsert_channel_skeletons,
)
from db.serializers import clear_runtime_step_overrides
from db.session import (
    close_all_engines,
    db_session,
    get_skeleton_engine,
    has_db,
    init_db,
    is_sqlite_tmp_cache_enabled,
    skeleton_db_session,
    sync_dirty_sqlite_dbs,
)
from db.skeleton_models import MessageSkeletonModel, SkeletonFlags, TUPPER_ID_MAX
from db.snapshots import (
    export_backup_config_snapshot,
    export_backup_info_snapshot,
    export_character_list_snapshot,
    export_curation_snapshots,
)
from discord_extractor import (
    ChannelAccessError,
    DiscordExtractor,
    ServerTopology,
    SyncableChannelItem,
    compute_effective_after_snowflake,
    escape_dce_filename,
    extend_channel_json_atomic,
    should_skip_channel_sync,
    sync_full_mode_channel_paths,
)
from fix_bad_messages import (
    build_skeletons_from_messages,
    collect_channel_flagged_messages,
    prepare_channel_skeletons,
)
from index_events import index_event_categories
from index_scenes import find_all_scenes_in_channel, _load_db_excerpts_map
from index_sessions import find_all_sessions_in_channel
from models import CharacterList, ServerBackup

t.set_path()
from res import constants as c

_SYNC_LOCK_GUARD = threading.Lock()
_ACTIVE_SYNC_PATHS: Set[str] = set()


def _canonical_sync_key(backup_path: str) -> str:
    return Path(backup_path).resolve().as_posix()


def _sync_lock_file_path(backup_path: str) -> Path:
    return Path(backup_path).resolve() / ".sync.lock"


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        try:
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return int(kernel32.GetLastError()) == 5
            try:
                exit_code = ctypes.c_ulong()
                if kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                    return exit_code.value == STILL_ACTIVE
                return True
            finally:
                kernel32.CloseHandle(handle)
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _read_lock_pid(lock_path: Path) -> Optional[int]:
    try:
        raw = lock_path.read_text(encoding="utf-8").strip()
        if raw.isdigit():
            return int(raw)
    except OSError:
        pass
    return None


def is_sync_lock_held(backup_path: Optional[str]) -> bool:
    """Returns True if an active in-process or external-process sync lock exists for backup_path."""
    if not backup_path:
        return False
    canon = _canonical_sync_key(backup_path)
    lock_path = _sync_lock_file_path(backup_path)
    with _SYNC_LOCK_GUARD:
        if canon in _ACTIVE_SYNC_PATHS:
            return True
        if lock_path.is_file():
            pid = _read_lock_pid(lock_path)
            if pid is not None and _is_pid_alive(pid):
                return True
    return False


def _acquire_sync_lock(backup_path: str) -> None:
    canon = _canonical_sync_key(backup_path)
    lock_path = _sync_lock_file_path(backup_path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _SYNC_LOCK_GUARD:
        if canon in _ACTIVE_SYNC_PATHS:
            raise exc.AlreadyRunningError("The backup sync is already running in another process.")

        for _attempt in range(2):
            if lock_path.is_file():
                existing_pid = _read_lock_pid(lock_path)
                if existing_pid is not None and _is_pid_alive(existing_pid):
                    raise exc.AlreadyRunningError("The backup sync is already running in another process.")
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    raise exc.AlreadyRunningError("The backup sync is already running in another process.")
            try:
                fd = os.open(lock_path.as_posix(), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, str(os.getpid()).encode("ascii"))
                finally:
                    os.close(fd)
                _ACTIVE_SYNC_PATHS.add(canon)
                return
            except FileExistsError:
                existing_pid = _read_lock_pid(lock_path)
                if existing_pid is not None and _is_pid_alive(existing_pid):
                    raise exc.AlreadyRunningError("The backup sync is already running in another process.")
        raise exc.AlreadyRunningError("The backup sync is already running in another process.")


def _release_sync_lock(backup_path: str) -> None:
    canon = _canonical_sync_key(backup_path)
    lock_path = _sync_lock_file_path(backup_path)
    with _SYNC_LOCK_GUARD:
        _ACTIVE_SYNC_PATHS.discard(canon)
        if lock_path.is_file():
            pid = _read_lock_pid(lock_path)
            if pid is None or pid == os.getpid() or not _is_pid_alive(pid):
                try:
                    lock_path.unlink(missing_ok=True)
                except OSError:
                    pass


_EVENT_SLOT_RE = re.compile(r"^event-(\d+)$")
_THREAD_TYPES = frozenset({"GuildPublicThread", "GuildPrivateThread", "GuildNewsThread"})


def _compute_relative_positions_by_id(channels_by_id: Dict[str, Dict[str, Any]]) -> Dict[str, int]:
    """Computes DCE `--relative-positions` 1-based positions across all guild channels."""
    guild_channels = [
        ch
        for ch in channels_by_id.values()
        if isinstance(ch, dict) and int(ch.get("type", 0)) not in (10, 11, 12)
    ]
    sorted_raw = sorted(
        guild_channels,
        key=lambda ch: (
            int(ch["parent_id"]) if ch.get("parent_id") else 0,
            int(ch.get("type", 0)),
            int(ch.get("position", 0)),
        ),
    )
    rel_pos_by_id: Dict[str, int] = {}
    cat_counter = 0
    for ch in sorted_raw:
        cid = str(ch.get("id") or "")
        if not cid:
            continue
        if int(ch.get("type", 0)) == 4:
            cat_counter += 1
            rel_pos_by_id[cid] = cat_counter

    rel_pos = 0
    prev_parent: Optional[str] = None
    for ch in sorted_raw:
        cid = str(ch.get("id") or "")
        p_id = str(ch["parent_id"]) if ch.get("parent_id") else None
        if p_id != prev_parent:
            prev_parent = p_id
            rel_pos = 1
        else:
            rel_pos += 1
        if int(ch.get("type", 0)) == 4 or not cid:
            continue
        rel_pos_by_id[cid] = rel_pos

    return rel_pos_by_id


def _is_event_channel_model(
    ch: ChannelModel,
    *,
    event_cat_targets: Optional[Set[str]] = None,
    pk_to_cat: Optional[Dict[int, ChannelModel]] = None,
) -> bool:
    if getattr(ch, "indexed_kind", None) == SceneKind.EVENT.value:
        return True
    if getattr(ch, "indexed_kind", None) in (SceneKind.SCENE.value, SceneKind.SESSION.value):
        return False
    if pk_to_cat is not None and ch.parent_pk is not None:
        parent_cat = pk_to_cat.get(int(ch.parent_pk))
        if parent_cat is not None and (
            parent_cat.discord_id == "events_category"
            or category_matches(parent_cat.discord_id, parent_cat.name, event_cat_targets or set())
        ):
            return True
    return False


def _next_event_slot_number(
    channels: Iterable[ChannelModel],
    *,
    exclude_discord_id: Optional[str] = None,
    event_cat_targets: Optional[Set[str]] = None,
    pk_to_cat: Optional[Dict[int, ChannelModel]] = None,
) -> int:
    max_slot = 0
    for ch in channels:
        if ch.type == "GuildCategory" or ch.type in _THREAD_TYPES:
            continue
        if exclude_discord_id is not None and str(ch.discord_id) == str(exclude_discord_id):
            continue
        if not _is_event_channel_model(ch, event_cat_targets=event_cat_targets, pk_to_cat=pk_to_cat):
            continue
        m = _EVENT_SLOT_RE.match(str(ch.name or "").strip())
        if m:
            max_slot = max(max_slot, int(m.group(1)))
    return max_slot + 1


def _update_scenes_category_pk(
    session,
    backup_id: str,
    channel_pks: List[int],
    new_category_pk: int,
) -> None:
    if not channel_pks:
        return
    session.query(SceneModel).filter(
        SceneModel.backup_id == str(backup_id),
        SceneModel.channel_pk.in_(channel_pks),
    ).update({"category_pk": int(new_category_pk)}, synchronize_session="fetch")


def _read_backup_config(backup_path: str, backup_id: Optional[str] = None) -> Dict[str, Any]:
    """Loads backup configuration from SQLite v7 (or JSON/defaults fallback)."""
    return load_backup_config_dict(backup_id=backup_id, backup_path=backup_path)


def _resolve_storage_mode(
    backup_path: str,
    existing_mode: Optional[str] = None,
    backup_id: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
) -> str:
    loaded = cfg if isinstance(cfg, dict) else _read_backup_config(backup_path, backup_id=backup_id)
    mode = (loaded.get("admin") or {}).get("storageMode") or loaded.get("storageMode")
    valid_modes = {m.value for m in StorageMode}
    if mode in valid_modes:
        return str(mode)
    if existing_mode in valid_modes:
        return str(existing_mode)
    return StorageMode.BACKUPLESS.value


def _ensure_backup_bootstrap(
    backup_id: Optional[str],
    backup_path: Optional[str],
) -> Tuple[str, str]:
    b_id = str(backup_id or getattr(c, "BACKUP_ID", "") or "").strip()
    b_path = str(backup_path or getattr(c, "BACKUP_BASE", "") or "").strip()
    if not b_path and b_id:
        b_path = t.get_backup_path(b_id)
    if not b_path:
        raise exc.BackupError("Cannot run backup_server without backup_path or backup_id.")

    b_dir = Path(b_path)
    info_dir = b_dir / "Info"
    info_dir.mkdir(parents=True, exist_ok=True)

    cfg_path = b_dir / "backup_config.json"
    has_existing_db = has_db(backup_id=b_id or None, backup_path=b_path)
    if not has_existing_db and not cfg_path.is_file() and Path(c.GLOBAL_CONFIG).is_file():
        shutil.copyfile(c.GLOBAL_CONFIG, cfg_path.as_posix())

    if not b_id:
        rel_path = b_path
        try:
            rel_path = b_dir.relative_to(c.DATA_ROOT).as_posix()
        except ValueError:
            pass
        b_id = t.add_backup_to_index(
            getattr(c, "BACKUP_NAME", b_dir.name) or b_dir.name,
            getattr(c, "SERVER_ID", "") or "",
            getattr(c, "SERVER_NAME", "") or "",
            rel_path,
        )

    return b_id, b_path


def _sync_topology_to_db(
    session,
    backup_id: str,
    topology: ServerTopology,
    *,
    is_resume: bool,
    storage_mode: str,
    rescan_discord: bool = False,
    event_cat_names: Optional[Set[str]] = None,
) -> Tuple[Dict[str, ChannelModel], List[Tuple[str, str]]]:
    """
    Upserts categories, channels, and threads from `topology` into `channels` table.
    Preserves existing `ChannelModel.pk`, skeletons, scenes, and issues.
    - `is_deleted` strictly reflects Discord deletion reality (never set for unselected categories).
    - Updates `name` and `position` for all previously synced live rows even when unselected (A5),
      preserving `event-N` slot names on Event channels.
    - Tracks `is_excluded_move` when a channel moves to a never-synced category (A4).
    - Auto-migrates live legacy `events_category` children onto their real `GuildCategory` rows (F1).
    Returns `(chan_by_discord_id, path_renames)` where `path_renames` lists `(old_path, new_path)`.
    """
    _ = (storage_mode, rescan_discord)
    existing = session.query(ChannelModel).filter(ChannelModel.backup_id == str(backup_id)).all()
    by_discord_id: Dict[str, ChannelModel] = {ch.discord_id: ch for ch in existing}
    seen_ids: Set[str] = set()
    path_renames: List[Tuple[str, str]] = []
    ev_targets = event_cat_names or set()
    rel_pos_by_id = _compute_relative_positions_by_id(topology.channels_by_id)

    thread_pks_by_parent_pk: Dict[int, List[int]] = {}
    for ch in existing:
        if ch.type in _THREAD_TYPES and ch.parent_pk is not None and ch.pk is not None:
            thread_pks_by_parent_pk.setdefault(int(ch.parent_pk), []).append(int(ch.pk))

    def _chan_and_thread_pks(ch_m: ChannelModel) -> List[int]:
        if ch_m.pk is None:
            return []
        return [int(ch_m.pk)] + thread_pks_by_parent_pk.get(int(ch_m.pk), [])

    def _ensure_real_category_row(cat_did: str) -> Optional[ChannelModel]:
        existing_cat = by_discord_id.get(cat_did)
        if existing_cat is not None and existing_cat.type == "GuildCategory":
            return existing_cat
        raw_cat = topology.channels_by_id.get(cat_did)
        if not isinstance(raw_cat, dict) or int(raw_cat.get("type", -1)) != 4:
            return None
        cat_name = str(raw_cat.get("name") or cat_did)[:64]
        cat_pos = int(rel_pos_by_id.get(cat_did, int(raw_cat.get("position") or 0)))
        cat_path = f"{cat_pos}# {escape_dce_filename(cat_name)}"[:255]
        cat_m = ChannelModel(
            backup_id=str(backup_id),
            discord_id=cat_did,
            type="GuildCategory",
            parent_pk=None,
            name=cat_name,
            position=cat_pos,
            path=cat_path,
            is_deleted=False,
            is_excluded_move=False,
            sync_status="synced",
        )
        session.add(cat_m)
        session.flush()
        by_discord_id[cat_did] = cat_m
        existing.append(cat_m)
        return cat_m

    for cat in topology.categories:
        cat_did = str(cat.id)
        seen_ids.add(cat_did)
        cat_m = by_discord_id.get(cat_did)
        if cat_m is None:
            cat_m = ChannelModel(
                backup_id=str(backup_id),
                discord_id=cat_did,
                type="GuildCategory",
                parent_pk=None,
                name=str(cat.name)[:64],
                position=int(cat.position),
                path=str(cat.path)[:255],
                is_deleted=False,
                is_excluded_move=False,
                sync_status="synced",
            )
            session.add(cat_m)
            session.flush()
            by_discord_id[cat_did] = cat_m
            existing.append(cat_m)
        else:
            cat_m.name = str(cat.name)[:64]
            cat_m.position = int(cat.position)
            cat_m.path = str(cat.path)[:255]
            cat_m.is_deleted = False
            cat_m.is_excluded_move = False

        for ch in cat.channels:
            ch_did = str(ch.id)
            seen_ids.add(ch_did)
            raw_ch = topology.channels_by_id.get(ch_did) or {}
            ch_type_int = raw_ch.get("type", 0)
            ch_type_str = "GuildForum" if ch_type_int == 15 else "GuildTextChat"
            ch_m = by_discord_id.get(ch_did)
            if ch_m is None:
                ch_m = ChannelModel(
                    backup_id=str(backup_id),
                    discord_id=ch_did,
                    type=ch_type_str,
                    parent_pk=cat_m.pk,
                    name=str(ch.name)[:64],
                    position=int(ch.position),
                    path=str(ch.path)[:255],
                    is_deleted=False,
                    is_excluded_move=False,
                    sync_status="pending",
                )
                session.add(ch_m)
                session.flush()
                by_discord_id[ch_did] = ch_m
                existing.append(ch_m)
            else:
                if ch_m.path and ch_m.path != str(ch.path)[:255]:
                    path_renames.append((ch_m.path, str(ch.path)[:255]))
                old_parent_pk = ch_m.parent_pk
                ch_m.parent_pk = cat_m.pk
                ch_m.type = ch_type_str
                ch_m.name = str(ch.name)[:64]
                ch_m.position = int(ch.position)
                ch_m.path = str(ch.path)[:255]
                ch_m.is_deleted = False
                ch_m.is_excluded_move = False
                if old_parent_pk != cat_m.pk:
                    _update_scenes_category_pk(session, backup_id, _chan_and_thread_pks(ch_m), cat_m.pk)
                if not is_resume:
                    ch_m.sync_status = "pending"
                    ch_m.sync_error = None

            for th in ch.threads:
                th_did = str(th.id)
                seen_ids.add(th_did)
                th_m = by_discord_id.get(th_did)
                if th_m is None:
                    th_m = ChannelModel(
                        backup_id=str(backup_id),
                        discord_id=th_did,
                        type="GuildPublicThread",
                        parent_pk=ch_m.pk,
                        name=str(th.name)[:64],
                        position=int(th.position),
                        path=str(th.path)[:255],
                        is_deleted=False,
                        is_excluded_move=False,
                        sync_status="pending",
                    )
                    session.add(th_m)
                    session.flush()
                    by_discord_id[th_did] = th_m
                    existing.append(th_m)
                else:
                    if th_m.path and th_m.path != str(th.path)[:255]:
                        path_renames.append((th_m.path, str(th.path)[:255]))
                    th_m.parent_pk = ch_m.pk
                    th_m.type = "GuildPublicThread"
                    th_m.name = str(th.name)[:64]
                    th_m.position = int(th.position)
                    th_m.path = str(th.path)[:255]
                    th_m.is_deleted = False
                    th_m.is_excluded_move = False
                    if not is_resume:
                        th_m.sync_status = "pending"
                        th_m.sync_error = None

    unselected_live_chan_ids: Set[str] = {
        str(raw_id)
        for raw_id, raw_ch in topology.channels_by_id.items()
        if int(raw_ch.get("type", 0)) != 4 and str(raw_id) not in seen_ids
    }
    pk_to_existing: Dict[int, ChannelModel] = {
        int(ch.pk): ch for ch in existing if ch.pk is not None
    }
    events_cat_row: Optional[ChannelModel] = by_discord_id.get("events_category")

    # 1. Unselected GuildCategory rows (A5 + Rule 1)
    for ch in list(existing):
        if ch.discord_id in seen_ids or ch.type != "GuildCategory":
            continue
        if ch.discord_id == "events_category":
            events_cat_row = ch
            continue
        raw_cat = topology.channels_by_id.get(ch.discord_id)
        if isinstance(raw_cat, dict) and int(raw_cat.get("type", -1)) == 4:
            ch.name = str(raw_cat.get("name") or ch.name)[:64]
            ch.position = int(rel_pos_by_id.get(ch.discord_id, int(raw_cat.get("position") or ch.position)))
            ch.is_deleted = False
            ch.is_excluded_move = False
        else:
            ch.is_deleted = True

    # 2. Unselected non-category, non-thread channel rows (A4, A5, F1, Rule 1)
    for ch in list(existing):
        if ch.discord_id in seen_ids or ch.type == "GuildCategory" or ch.type in _THREAD_TYPES:
            continue
        raw_ch = topology.channels_by_id.get(ch.discord_id)
        if not isinstance(raw_ch, dict):
            ch.is_deleted = True
            continue

        ch.is_deleted = False
        ch.position = int(rel_pos_by_id.get(ch.discord_id, int(raw_ch.get("position") or ch.position)))
        dest_cat_did = str(raw_ch.get("parent_id") or "").strip()
        under_legacy_events = bool(events_cat_row is not None and ch.parent_pk == events_cat_row.pk)

        dest_cat: Optional[ChannelModel] = None
        if dest_cat_did:
            cand_cat = by_discord_id.get(dest_cat_did)
            if cand_cat is not None and cand_cat.type == "GuildCategory":
                dest_cat = cand_cat
            elif under_legacy_events:
                # F1: live event channel under legacy events_category migrates to its real GuildCategory
                dest_cat = _ensure_real_category_row(dest_cat_did)

        if dest_cat is not None:
            old_parent_pk = ch.parent_pk
            old_parent_cat = pk_to_existing.get(int(old_parent_pk)) if old_parent_pk is not None else None
            was_in_event_cat = bool(
                old_parent_cat is not None and (
                    old_parent_cat.discord_id == "events_category"
                    or category_matches(old_parent_cat.discord_id, old_parent_cat.name, ev_targets)
                )
            )
            ch.parent_pk = dest_cat.pk
            ch.is_excluded_move = False
            if old_parent_pk != dest_cat.pk:
                _update_scenes_category_pk(session, backup_id, _chan_and_thread_pks(ch), dest_cat.pk)
            if category_matches(dest_cat.discord_id, dest_cat.name, ev_targets):
                latest_pk_to_cat = {
                    int(c.pk): c for c in existing if c.pk is not None and c.type == "GuildCategory"
                }
                cur_name_stripped = str(ch.name or "").strip()
                owned_event_names = {
                    str(other.name or "").strip().lower()
                    for other in existing
                    if other is not ch
                    and other.type != "GuildCategory"
                    and other.type not in _THREAD_TYPES
                    and _is_event_channel_model(other, event_cat_targets=ev_targets, pk_to_cat=latest_pk_to_cat)
                }
                keep_existing_slot = bool(
                    _EVENT_SLOT_RE.match(cur_name_stripped)
                    and getattr(ch, "indexed_kind", None) not in (SceneKind.SCENE.value, SceneKind.SESSION.value)
                    and (was_in_event_cat or getattr(ch, "indexed_kind", None) == SceneKind.EVENT.value)
                    and cur_name_stripped.lower() not in owned_event_names
                )
                if not keep_existing_slot:
                    next_slot = _next_event_slot_number(
                        existing,
                        exclude_discord_id=ch.discord_id,
                        event_cat_targets=ev_targets,
                        pk_to_cat=latest_pk_to_cat,
                    )
                    ch.name = f"event-{next_slot}"[:64]
            else:
                ch.name = str(raw_ch.get("name") or ch.name)[:64]
        else:
            # A4: Destination category was NEVER synced; retain last synced parent_pk and flag excluded move
            ch.is_excluded_move = True
            cur_parent_cat = pk_to_existing.get(int(ch.parent_pk)) if ch.parent_pk is not None else None
            stays_event = bool(
                (cur_parent_cat is not None and (
                    cur_parent_cat.discord_id == "events_category"
                    or category_matches(cur_parent_cat.discord_id, cur_parent_cat.name, ev_targets)
                ))
                or getattr(ch, "indexed_kind", None) == SceneKind.EVENT.value
            )
            if not (stays_event and _EVENT_SLOT_RE.match(str(ch.name or "").strip())):
                ch.name = str(raw_ch.get("name") or ch.name)[:64]

    # 3. Unselected thread rows (A3, A4, A5, Rule 1)
    missing_threads = getattr(topology, "missing_thread_ids", ()) or ()
    for ch in list(existing):
        if ch.discord_id in seen_ids or ch.type not in _THREAD_TYPES:
            continue
        parent_row = pk_to_existing.get(int(ch.parent_pk)) if ch.parent_pk is not None else None
        if ch.discord_id in missing_threads:
            ch.is_deleted = True
            continue
        raw_th = topology.channels_by_id.get(ch.discord_id)
        if isinstance(raw_th, dict):
            ch.name = str(raw_th.get("name") or ch.name)[:64]
            ch.is_deleted = False
            ch.is_excluded_move = bool(getattr(parent_row, "is_excluded_move", False)) if parent_row is not None else False
        elif parent_row is not None and parent_row.discord_id in unselected_live_chan_ids:
            ch.is_excluded_move = bool(getattr(parent_row, "is_excluded_move", False))
        else:
            ch.is_deleted = True

    # 4. Retire legacy events_category once zero child channels remain (F1)
    if events_cat_row is not None and events_cat_row.discord_id not in seen_ids:
        session.flush()
        remaining_children = (
            session.query(ChannelModel)
            .filter(
                ChannelModel.backup_id == str(backup_id),
                ChannelModel.parent_pk == events_cat_row.pk,
            )
            .all()
        )
        if not remaining_children:
            orphan_scenes = (
                session.query(SceneModel)
                .filter(
                    SceneModel.backup_id == str(backup_id),
                    SceneModel.category_pk == events_cat_row.pk,
                )
                .all()
            )
            latest_by_pk = {int(c.pk): c for c in existing if c.pk is not None}
            for sc in orphan_scenes:
                sc_ch = latest_by_pk.get(int(sc.channel_pk)) if sc.channel_pk is not None else None
                if sc_ch is not None:
                    sc_parent = latest_by_pk.get(int(sc_ch.parent_pk)) if sc_ch.parent_pk is not None else None
                    if sc_parent is not None and sc_parent.type == "GuildCategory" and sc_parent.pk != events_cat_row.pk:
                        sc.category_pk = sc_parent.pk
                    elif sc_parent is not None and sc_parent.parent_pk is not None:
                        root_cat = latest_by_pk.get(int(sc_parent.parent_pk))
                        if root_cat is not None and root_cat.pk != events_cat_row.pk:
                            sc.category_pk = root_cat.pk
            session.flush()
            session.query(ChannelModel).filter(ChannelModel.pk == events_cat_row.pk).delete(synchronize_session="fetch")
            by_discord_id.pop("events_category", None)
        else:
            events_cat_row.is_deleted = True

    session.flush()
    return by_discord_id, path_renames


def _upsert_guild_members_to_seen_users(
    session,
    backup_id: str,
    members_by_id: Dict[str, Dict[str, Any]],
) -> None:
    if not members_by_id:
        return
    existing = {
        u.discord_user_id: u
        for u in session.query(SeenDiscordUserModel).filter(
            SeenDiscordUserModel.backup_id == str(backup_id)
        ).all()
    }
    member_uids: Set[str] = set()
    for uid, mem in members_by_id.items():
        usr = mem.get("user") or {}
        if usr.get("bot"):
            continue
        uid_str = str(uid).strip()
        if not uid_str.isdigit() or int(uid_str) < TUPPER_ID_MAX:
            continue
        member_uids.add(uid_str)
        username = str(usr.get("username") or f"User #{uid_str}")[:128]
        global_name = (str(usr.get("global_name") or "").strip()[:128]) or None
        nick = (str(mem.get("nick") or "").strip()[:128]) or None

        row = existing.get(uid_str)
        if row is None:
            session.add(
                SeenDiscordUserModel(
                    backup_id=str(backup_id),
                    discord_user_id=uid_str,
                    username=username,
                    global_name=global_name,
                    nickname=nick,
                    is_current_member=True,
                    message_count=0,
                    last_seen_at=None,
                )
            )
        else:
            row.username = username
            if global_name is not None:
                row.global_name = global_name
            if nick is not None:
                row.nickname = nick
            row.is_current_member = True

    for uid_str, row in existing.items():
        if uid_str not in member_uids:
            row.is_current_member = False
    session.flush()


def _upsert_channel_seen_users(
    session,
    backup_id: str,
    seen_users_delta: Dict[str, Dict[str, Any]],
    *,
    skip_count_increment: bool = False,
) -> None:
    if not seen_users_delta:
        return
    existing = {
        u.discord_user_id: u
        for u in session.query(SeenDiscordUserModel).filter(
            SeenDiscordUserModel.backup_id == str(backup_id),
            SeenDiscordUserModel.discord_user_id.in_(list(seen_users_delta.keys())),
        ).all()
    }
    for uid_str, info in seen_users_delta.items():
        row = existing.get(uid_str)
        uname = str(info.get("username") or f"User #{uid_str}")[:128]
        gname = (str(info.get("global_name") or "").strip()[:128]) or None
        nick = (str(info.get("nickname") or "").strip()[:128]) or None
        delta_cnt = 0 if skip_count_increment else int(info.get("message_count") or 0)
        new_dt = info.get("last_seen_at")

        if row is None:
            row = SeenDiscordUserModel(
                backup_id=str(backup_id),
                discord_user_id=uid_str,
                username=uname,
                global_name=gname,
                nickname=nick,
                is_current_member=False,
                message_count=delta_cnt,
                last_seen_at=new_dt,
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
            if delta_cnt > 0:
                row.message_count = int(row.message_count or 0) + delta_cnt
            if new_dt is not None:
                cur_dt = t.parse_datetime(row.last_seen_at)
                if cur_dt is None or new_dt > cur_dt:
                    row.last_seen_at = new_dt
    session.flush()


def _recompute_seen_user_message_counts(
    backup_id: str,
    backup_path: str,
) -> None:
    """
    Idempotently recomputes `SeenDiscordUserModel.message_count` from `skeletons.sqlite`
    across all channels (selected, unselected, and deleted) during Full History Refresh.
    """
    counts_by_uid: Dict[str, int] = {}
    with skeleton_db_session(backup_id=backup_id, backup_path=backup_path) as skel_session:
        for auth_id, cnt in (
            skel_session.query(
                MessageSkeletonModel.author_id,
                func.count(MessageSkeletonModel.message_id),
            )
            .filter(MessageSkeletonModel.author_id >= TUPPER_ID_MAX)
            .group_by(MessageSkeletonModel.author_id)
            .all()
        ):
            if auth_id is not None:
                counts_by_uid[str(int(auth_id))] = int(cnt or 0)

    with db_session(backup_id=backup_id, backup_path=backup_path) as session:
        seen_rows = (
            session.query(SeenDiscordUserModel)
            .filter(SeenDiscordUserModel.backup_id == str(backup_id))
            .all()
        )
        for row in seen_rows:
            row.message_count = counts_by_uid.get(str(row.discord_user_id), 0)
        session.flush()


def _compute_affected_horizon(
    session,
    backup_id: str,
    base_path: str,
    chan_model: ChannelModel,
    *,
    is_chatroom: bool,
    earliest_touched_id: Optional[int],
    rescan_discord: bool,
) -> Optional[int]:
    """
    Computes `min_affected_message_id` for incremental tail segmentation.
    Returns `None` when the entire channel must be segmented (first sync, rescan, or no frozen closed scene).
    """
    if rescan_discord or earliest_touched_id is None:
        return None

    closed_scenes = (
        session.query(SceneModel)
        .filter(
            SceneModel.backup_id == str(backup_id),
            SceneModel.channel_pk == chan_model.pk,
            SceneModel.event_pk.is_(None),
            SceneModel.status == "closed",
            cast(SceneModel.end_message_id, BigInteger) < int(earliest_touched_id),
        )
        .order_by(cast(SceneModel.end_message_id, BigInteger).desc())
        .all()
    )
    if not closed_scenes:
        return None

    if is_chatroom:
        # Step back to a closed session at least 5 hours before earliest_touched_id so tempo & 1-msg merge match
        touched_dt = t.parse_datetime(
            datetime.fromtimestamp(((int(earliest_touched_id) >> 22) + 1420070400000) / 1000.0, tz=timezone.utc)
        )
        safe_closed = None
        for idx, sc in enumerate(closed_scenes):
            sc_end = t.parse_datetime(sc.end_at)
            if idx >= 1 and sc_end and touched_dt and (touched_dt - sc_end) >= timedelta(hours=5):
                safe_closed = sc
                break
        if safe_closed is None:
            return None
        return int(safe_closed.end_message_id) + 1

    # RP channel: check if earliest_touched skeleton is a short [END] tag that can attach to last_frozen
    last_frozen = closed_scenes[0]
    first_touched_skels = load_channel_skeletons(
        backup_id,
        base_path,
        chan_model.discord_id,
        start_message_id=int(last_frozen.end_message_id) + 1,
        end_message_id=int(earliest_touched_id),
    )
    if first_touched_skels and (int(first_touched_skels[0].flags) & SkeletonFlags.IS_SHORT_END_TAG):
        if len(closed_scenes) >= 2:
            last_frozen = closed_scenes[1]
        else:
            return None

    return int(last_frozen.end_message_id) + 1


def _build_synthetic_channel_dict(
    guild_meta: Dict[str, Any],
    item: SyncableChannelItem,
) -> Dict[str, Any]:
    return {
        "guild": {
            "id": str(guild_meta.get("id") or ""),
            "name": str(guild_meta.get("name") or ""),
            "iconUrl": guild_meta.get("iconUrl") or "",
        },
        "channel": {
            "id": str(item.discord_id),
            "type": str(item.type),
            "categoryId": item.parent_discord_id if item.is_thread else item.category_discord_id,
            "category": item.parent_name if item.is_thread else item.category_name,
            "name": str(item.name),
            "topic": item.topic,
        },
        "messages": [],
    }


def _count_channel_skeletons(backup_id: str, base_path: str, channel_discord_id: str) -> int:
    if not str(channel_discord_id).isdigit():
        return 0
    with skeleton_db_session(backup_id=backup_id, backup_path=base_path) as skel_session:
        return int(
            skel_session.query(func.count(MessageSkeletonModel.message_id))
            .filter(MessageSkeletonModel.channel_discord_id == int(channel_discord_id))
            .scalar()
            or 0
        )


def _collect_and_save_rp_flags(
    backup_id: str,
    backup_path: str,
    chan_pk: int,
    chan_discord_id: str,
    chan_name: str,
    chan_rel_path: Optional[str],
    scenes: List[Dict[str, Any]],
    char_list: CharacterList,
    preserved_flagged_mids: Set[str],
    storage_mode: str,
    *,
    fetched_msgs: Optional[List[Dict[str, Any]]] = None,
    effective_after: int = 0,
    rescan_discord: bool = False,
    is_role_change: bool = False,
) -> None:
    """Collects and persists unresolved auto-detected RP flags for a synced or reclassified channel."""
    if rescan_discord and fetched_msgs is not None:
        flagged_items = collect_channel_flagged_messages(
            raw_messages=fetched_msgs,
            channel_id=chan_discord_id,
            scenes=scenes,
            preserved_msg_ids=preserved_flagged_mids,
        )
        curation_service.save_channel_flagged_messages(
            backup_id=backup_id,
            base_path=backup_path,
            channel_pk=chan_pk,
            flagged_items=flagged_items,
            min_message_id=None,
            debug_files=False,
        )
        return

    if is_role_change:
        if backup_allows_local_json(backup_id, backup_path, storage_mode=storage_mode):
            json_path = resolve_channel_json_candidate(backup_path, str(chan_rel_path or ""))
            if json_path is not None:
                json_data = t.load_from_json(json_path.as_posix())
                raw_msgs = json_data.get("messages", [])
                assign_ids_in_memory(raw_msgs, char_list)
                if char_list._new_characters:
                    char_list.save()
                flagged_items = collect_channel_flagged_messages(
                    raw_messages=raw_msgs,
                    channel_id=chan_discord_id,
                    scenes=scenes,
                    preserved_msg_ids=preserved_flagged_mids,
                )
                curation_service.save_channel_flagged_messages(
                    backup_id=backup_id,
                    base_path=backup_path,
                    channel_pk=chan_pk,
                    flagged_items=flagged_items,
                    min_message_id=None,
                    debug_files=False,
                )
        else:
            if fetched_msgs:
                flagged_items = collect_channel_flagged_messages(
                    raw_messages=fetched_msgs,
                    channel_id=chan_discord_id,
                    scenes=scenes,
                    preserved_msg_ids=preserved_flagged_mids,
                )
                curation_service.save_channel_flagged_messages(
                    backup_id=backup_id,
                    base_path=backup_path,
                    channel_pk=chan_pk,
                    flagged_items=flagged_items,
                    min_message_id=int(effective_after) if int(effective_after) > 0 else None,
                    debug_files=False,
                )
            t.log(
                "info",
                f"  Channel '{chan_name}' reclassified to RP in backupless mode; "
                "run Full History Refresh if historical auto-flagging is desired.",
            )
        return

    if fetched_msgs is not None:
        flagged_items = collect_channel_flagged_messages(
            raw_messages=fetched_msgs,
            channel_id=chan_discord_id,
            scenes=scenes,
            preserved_msg_ids=preserved_flagged_mids,
        )
        curation_service.save_channel_flagged_messages(
            backup_id=backup_id,
            base_path=backup_path,
            channel_pk=chan_pk,
            flagged_items=flagged_items,
            min_message_id=int(effective_after) if int(effective_after) > 0 else None,
            debug_files=False,
        )


def _segment_and_save_channel_from_skeletons(
    backup_id: str,
    backup_path: str,
    *,
    chan_pk: int,
    chan_discord_id: str,
    chan_pos: int,
    chan_type: str,
    chan_name: str,
    guild_meta: Dict[str, Any],
    category_discord_id: str,
    category_name: str,
    desired_kind: str,
    min_affected: Optional[int],
    resolved_decisions: Dict[str, str],
    resolved_flags_map: Dict[str, Any],
    db_excerpts_all: Dict[str, str],
) -> List[Dict[str, Any]]:
    """Segments a channel/thread from `skeletons.sqlite` and persists its scenes/sessions."""
    skels = load_channel_skeletons(
        backup_id,
        backup_path,
        chan_discord_id,
        start_message_id=min_affected,
    )
    prepared = prepare_channel_skeletons(
        skels,
        resolved_flags_map=resolved_flags_map,
        excerpts_map=db_excerpts_all,
    )
    syn_chan = {
        "guild": {
            "id": str(guild_meta.get("id") or ""),
            "name": str(guild_meta.get("name") or ""),
            "iconUrl": guild_meta.get("iconUrl") or "",
        },
        "channel": {
            "id": str(chan_discord_id),
            "type": str(chan_type),
            "categoryId": str(category_discord_id or ""),
            "category": str(category_name or ""),
            "name": str(chan_name),
            "topic": None,
        },
        "messages": prepared,
    }
    id_b = f"{int(chan_pos)}"
    if desired_kind == SceneKind.SESSION.value:
        scenes = find_all_sessions_in_channel(
            channel_data=syn_chan,
            messages=prepared,
            id_builder=id_b,
            resolved_decisions=resolved_decisions,
        )
    else:
        scenes = find_all_scenes_in_channel(
            syn_chan,
            id_builder=id_b,
            resolved_decisions=resolved_decisions,
        )
    save_channel_indexed_scenes(
        backup_id,
        backup_path,
        chan_pk,
        scenes,
        min_affected_message_id=min_affected,
    )
    return scenes


def _collect_archive_backupless_items(
    backup_path: str,
    topology: ServerTopology,
    chan_by_did: Dict[str, ChannelModel],
    event_cat_names: Set[str],
    *,
    is_resume: bool,
) -> List[SyncableChannelItem]:
    """
    Collects all live non-deleted non-category channels for `backupless` `--archive`,
    combining selected `topology.syncable_items` with unselected live DB rows in `ChannelModel`.
    Already `is_deleted=True` channels stay skeleton-only and are excluded.
    """
    data_dir = Path(backup_path) / "Data"
    items: List[SyncableChannelItem] = []
    seen_dids: Set[str] = set()

    for item in topology.syncable_items:
        cm = chan_by_did.get(item.discord_id)
        if cm is None or bool(cm.is_deleted) or cm.type in ("GuildCategory", "GuildForum"):
            continue
        items.append(item)
        seen_dids.add(item.discord_id)

    pk_to_row: Dict[int, ChannelModel] = {
        int(ch.pk): ch for ch in chan_by_did.values() if ch.pk is not None
    }
    for cm in sorted(chan_by_did.values(), key=lambda c_row: (int(c_row.position or 0), str(c_row.discord_id))):
        if cm.type in ("GuildCategory", "GuildForum") or bool(cm.is_deleted):
            continue
        if cm.discord_id in seen_dids:
            continue

        if not is_resume:
            cm.sync_status = "pending"
            cm.sync_error = None

        rel_path = ""
        if cm.path:
            candidate_rel = str(cm.path).strip().replace("\\", "/")
            try:
                safe_join_within(data_dir, candidate_rel)
                rel_path = Path(candidate_rel).as_posix()
            except ValueError:
                rel_path = ""
        if not rel_path:
            rel_path = f"{cm.discord_id}.json"
            cm.path = rel_path

        is_thread = cm.type in _THREAD_TYPES
        parent_row = pk_to_row.get(int(cm.parent_pk)) if cm.parent_pk is not None else None
        if is_thread:
            parent_did = str(parent_row.discord_id) if parent_row is not None else None
            parent_name = str(parent_row.name) if parent_row is not None else None
            cat_row = (
                pk_to_row.get(int(parent_row.parent_pk))
                if (parent_row is not None and parent_row.parent_pk is not None)
                else None
            )
        else:
            cat_row = parent_row
            parent_did = str(cat_row.discord_id) if cat_row is not None else None
            parent_name = str(cat_row.name) if cat_row is not None else None

        cat_did = str(cat_row.discord_id) if cat_row is not None else ""
        cat_name = str(cat_row.name) if cat_row is not None else ""
        is_event = _is_event_channel_model(cm, event_cat_targets=event_cat_names, pk_to_cat=pk_to_row)
        raw_ch = topology.channels_by_id.get(cm.discord_id) or {}
        raw_last_id = raw_ch.get("last_message_id")
        discord_last_msg_id = str(raw_last_id) if raw_last_id else cm.last_message_id

        items.append(
            SyncableChannelItem(
                discord_id=str(cm.discord_id),
                name=str(cm.name or cm.discord_id),
                type=str(cm.type or "GuildTextChat"),
                position=int(cm.position or 0),
                path=rel_path,
                category_discord_id=cat_did,
                category_name=cat_name,
                parent_discord_id=parent_did,
                parent_name=parent_name,
                discord_last_message_id=discord_last_msg_id,
                topic=raw_ch.get("topic"),
                icon=raw_ch.get("icon"),
                is_thread=is_thread,
                is_event=is_event,
                is_forum=False,
            )
        )
        seen_dids.add(cm.discord_id)

    return items


async def _run_sync_async(
    backup_id: str,
    backup_path: str,
    *,
    token: Optional[str] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    resume: bool = False,
    rescan_discord: bool = False,
    human_friendly_paths: bool = False,
    discover_all_threads: bool = True,
    archive: bool = False,
    stop_event: Optional[threading.Event] = None,
    on_channel_committed: Optional[Callable[[SyncableChannelItem, int, int], None]] = None,
) -> Dict[str, Any]:
    had_db_before = has_db(backup_id=backup_id, backup_path=backup_path)
    cfg_file_exists = (Path(backup_path) / "backup_config.json").is_file()
    cfg = _read_backup_config(backup_path, backup_id=backup_id)

    init_db(engine_or_backup_id=backup_id, backup_path=backup_path)
    get_skeleton_engine(backup_id=backup_id, backup_path=backup_path)

    _acquire_sync_lock(backup_path)
    try:
        stop_flag = stop_event or threading.Event()
        admin_cfg = cfg.get("admin") if isinstance(cfg.get("admin"), dict) else {}
        if not had_db_before and not cfg_file_exists:
            ctx_server_id = str(getattr(c, "SERVER_ID", "") or "")
            if ctx_server_id or getattr(c, "CATEGORIES_TO_KEEP", None) or getattr(c, "CATEGORIES_TO_IGNORE", None):
                cfg = {
                    "admin": {
                        "serverId": ctx_server_id,
                        "serverName": str(getattr(c, "SERVER_NAME", "") or ""),
                        "backupName": str(getattr(c, "BACKUP_NAME", "") or backup_id),
                        "storageMode": str(getattr(c, "STORAGE_MODE", StorageMode.BACKUPLESS.value) or StorageMode.BACKUPLESS.value),
                        "keepMode": bool(getattr(c, "KEEP_MODE", False)),
                        "categoriesToIgnore": list(getattr(c, "CATEGORIES_TO_IGNORE", []) or []),
                        "categoriesToKeep": list(getattr(c, "CATEGORIES_TO_KEEP", []) or []),
                        "eventCategories": list(getattr(c, "EVENT_CATEGORIES", []) or []),
                        "chatroomCategories": list(getattr(c, "CHATROOM_CATEGORIES", []) or []),
                        "verbosity": {
                            "info": bool(getattr(c, "INFO", True)),
                            "debug": bool(getattr(c, "DEBUG", True)),
                            "console": bool(getattr(c, "CONSOLE", True)),
                            "log": bool(getattr(c, "LOG", True)),
                            "debugFiles": bool(getattr(c, "DEBUG_FILES", False)),
                        },
                    },
                    "rbac": cfg.get("rbac") or {},
                }
                admin_cfg = cfg["admin"]

        server_id = str(admin_cfg.get("serverId") or getattr(c, "SERVER_ID", "") or "")
        server_name = str(admin_cfg.get("serverName") or getattr(c, "SERVER_NAME", "") or "")
        backup_name = str(admin_cfg.get("backupName") or getattr(c, "BACKUP_NAME", "") or backup_id)
        categories_to_ignore = expand_category_names(admin_cfg.get("categoriesToIgnore") or set())
        categories_to_keep = expand_category_names(admin_cfg.get("categoriesToKeep") or set())
        keep_mode = bool(admin_cfg.get("keepMode", False))
        event_cat_names = expand_category_names(admin_cfg.get("eventCategories") or [])
        chatroom_cat_names = expand_category_names(admin_cfg.get("chatroomCategories") or [])
        debug_files = t.is_debug_files_enabled(backup_id=backup_id, backup_path=backup_path)

        now_utc = datetime.now(timezone.utc)
        preexisting_sync_status = SyncStatus.IDLE.value
        created_b_row = False
        with db_session(backup_id=backup_id, backup_path=backup_path) as session:
            b_row = session.query(BackupModel).filter(BackupModel.backup_id == str(backup_id)).first()
            existing_mode = b_row.storage_mode if b_row else None
            valid_modes = {m.value for m in StorageMode}
            if existing_mode in valid_modes:
                storage_mode = str(existing_mode)
            else:
                storage_mode = _resolve_storage_mode(
                    backup_path,
                    existing_mode=existing_mode,
                    backup_id=backup_id,
                    cfg=cfg,
                )
            if b_row is None:
                b_row = BackupModel(
                    backup_id=str(backup_id),
                    backup_name=backup_name,
                    server_id=server_id or None,
                    server_name=server_name or None,
                    created_at=now_utc,
                    storage_mode=storage_mode,
                    sync_status=SyncStatus.IDLE.value,
                )
                session.add(b_row)
                session.flush()
                created_b_row = True
            else:
                preexisting_sync_status = str(b_row.sync_status or SyncStatus.IDLE.value)
                if b_row.storage_mode not in valid_modes:
                    b_row.storage_mode = storage_mode
                if server_id:
                    b_row.server_id = server_id
                if backup_name:
                    b_row.backup_name = backup_name

            if not server_id and b_row.server_id:
                server_id = b_row.server_id
            was_paused = (preexisting_sync_status == SyncStatus.PAUSED.value)

            existing_chans = session.query(ChannelModel).filter(
                ChannelModel.backup_id == str(backup_id)
            ).all()
            pk_to_did = {ch.pk: str(ch.discord_id) for ch in existing_chans if ch.pk is not None}
            existing_channels_map: Dict[str, Dict[str, Any]] = {}
            for ch in existing_chans:
                existing_channels_map[str(ch.discord_id)] = {
                    "pk": ch.pk,
                    "name": ch.name,
                    "position": ch.position,
                    "path": ch.path,
                    "type": ch.type,
                    "parent_pk": ch.parent_pk,
                    "parent_discord_id": pk_to_did.get(ch.parent_pk) if ch.parent_pk is not None else None,
                    "is_deleted": bool(ch.is_deleted),
                    "indexed_kind": getattr(ch, "indexed_kind", None),
                    "last_message_id": ch.last_message_id,
                    "last_synced_at": ch.last_synced_at,
                    "sync_status": ch.sync_status,
                    "is_event_thread": "Events/Threads/" in str(ch.path or ""),
                }

        if created_b_row:
            save_backup_config_dict(backup_id=backup_id, backup_path=backup_path, config_data=cfg)
            t.invalidate_backups_index_cache()

        requested_mode = (
            "archive"
            if archive
            else ("refresh_discord" if rescan_discord else "incremental")
        )
        stored_active_mode = (
            status_service.get_active_sync_mode(backup_id, backup_path)
            if (resume or was_paused)
            else None
        )
        if resume:
            is_resume = True
            if not rescan_discord and not archive:
                if stored_active_mode == "refresh_discord":
                    rescan_discord = True
                    t.log("info", "  Resuming Full History Refresh (restored active_sync_mode='refresh_discord').")
                elif stored_active_mode == "archive":
                    archive = True
                    t.log("info", "  Resuming Archive Backup (restored active_sync_mode='archive').")
        elif was_paused:
            is_resume = (stored_active_mode == requested_mode)
        else:
            is_resume = False

        if storage_mode == StorageMode.OFFLINE.value:
            raise exc.BackupError(
                "Backup is in 'offline' storage mode; Discord sync and archive operations are disabled."
            )

        archive_backupless = bool(archive and storage_mode == StorageMode.BACKUPLESS.value)

        if not server_id:
            if preexisting_sync_status == SyncStatus.SYNCING.value:
                with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                    b_row = session.query(BackupModel).filter(BackupModel.backup_id == str(backup_id)).first()
                    if b_row is not None:
                        b_row.sync_status = SyncStatus.FAILED.value
                        b_row.sync_error = "Missing serverId in backup configuration/database."
            raise exc.BackupError("Missing serverId in backup configuration/database.")

        sync_wall_start = time.monotonic()
        extractor_ref: Optional[DiscordExtractor] = None
        t.log("info", "  Verifying Discord bot token...")
        try:
            async with DiscordExtractor(token=token, transport=transport) as extractor:
                extractor_ref = extractor
                # 1. Fail-fast Bot token check before starting topology sync
                await extractor.verify_bot_token()

                with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                    b_row = session.query(BackupModel).filter(BackupModel.backup_id == str(backup_id)).first()
                    b_row.sync_status = SyncStatus.SYNCING.value
                    b_row.sync_started_at = datetime.now(timezone.utc)
                    b_row.sync_error = None
                    clear_runtime_step_overrides(str(backup_id), scope="base")
                status_service.set_active_sync_mode(
                    backup_id,
                    backup_path,
                    "archive" if archive else ("refresh_discord" if rescan_discord else "incremental"),
                )

                # 2. Topology + Member Discovery
                t.log("info", f"  Fetching server topology for guild {server_id}...")
                topology = await extractor.fetch_server_topology(
                    server_id,
                    categories_to_ignore=categories_to_ignore,
                    categories_to_keep=categories_to_keep,
                    keep_mode=keep_mode,
                    event_categories=event_cat_names,
                    existing_channels=existing_channels_map,
                    data_dir=(
                        Path(backup_path) / "Data"
                        if (storage_mode == StorageMode.FULL.value or archive_backupless)
                        else None
                    ),
                    human_friendly_paths=human_friendly_paths,
                    discover_all_threads=discover_all_threads,
                )
                t.log(
                    "info",
                    f"  Topology ready: {len(topology.categories)} category(ies), "
                    f"{len(topology.syncable_items)} channel(s)/thread(s) ({storage_mode} mode).",
                )
                members_by_id = await extractor.fetch_guild_members(server_id)
                if members_by_id:
                    t.log("info", f"  Loaded {len(members_by_id)} server member(s).")

                live_cat_name_to_id: Dict[str, str] = {}
                for ch_raw in topology.channels_by_id.values():
                    if int(ch_raw.get("type", -1)) == 4:
                        cname = str(ch_raw.get("name") or "").strip()
                        cid = str(ch_raw.get("id") or "").strip()
                        if cname and cid:
                            live_cat_name_to_id[cname] = cid

                with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                    b_row = session.query(BackupModel).filter(BackupModel.backup_id == str(backup_id)).first()
                    b_row.server_name = topology.guild_meta["name"]
                    if live_cat_name_to_id:
                        promoted_cnt = upgrade_category_names_to_ids(session, backup_id, live_cat_name_to_id)
                        if promoted_cnt > 0:
                            t.log("info", f"  Promoted {promoted_cnt} legacy category config ref(s) to Discord Snowflake IDs.")
                    event_cat_names, chatroom_cat_names = get_category_role_targets(session, backup_id)
                    chan_by_did, path_renames = _sync_topology_to_db(
                        session,
                        backup_id,
                        topology,
                        is_resume=is_resume,
                        storage_mode=storage_mode,
                        rescan_discord=rescan_discord,
                        event_cat_names=event_cat_names,
                    )
                    desired_kind_by_pk, role_changes_by_pk = collect_channel_role_changes(
                        session,
                        backup_id,
                        event_cat_names,
                        chatroom_cat_names,
                    )
                    if members_by_id:
                        _upsert_guild_members_to_seen_users(session, backup_id, members_by_id)

                    if storage_mode == StorageMode.FULL.value and path_renames:
                        sync_full_mode_channel_paths(Path(backup_path) / "Data", path_renames)

                    # Snapshot channel state for worker tasks
                    channel_cursors: Dict[str, Dict[str, Any]] = {}
                    pending_items: List[SyncableChannelItem] = []
                    done_initial = 0
                    items_to_sync = (
                        _collect_archive_backupless_items(
                            backup_path,
                            topology,
                            chan_by_did,
                            event_cat_names,
                            is_resume=is_resume,
                        )
                        if archive_backupless
                        else topology.syncable_items
                    )
                    for item in items_to_sync:
                        cm = chan_by_did.get(item.discord_id)
                        if cm is None:
                            continue
                        if not archive_backupless and bool(getattr(cm, "is_excluded_move", False)):
                            continue
                        channel_cursors[item.discord_id] = {
                            "pk": cm.pk,
                            "last_message_id": cm.last_message_id,
                            "last_synced_at": cm.last_synced_at,
                            "sync_status": cm.sync_status,
                        }
                        if is_resume and cm.sync_status == "synced":
                            done_initial += 1
                        else:
                            pending_items.append(item)

                    b_row.channels_total = len(channel_cursors)
                    b_row.channels_done = done_initial
                    chan_pk_by_did = {
                        str(did): int(cm.pk)
                        for did, cm in chan_by_did.items()
                        if cm.pk is not None
                    }
                    desired_kind_by_did = {
                        did: desired_kind_by_pk[cpk]
                        for did, cpk in chan_pk_by_did.items()
                        if cpk in desired_kind_by_pk
                    }

                # Prune incompatible pending imported curation rows before reading decisions or indexing
                _, has_unlocated_pending = import_service.prune_incompatible_pending_curation_imports(
                    backup_id, backup_path, desired_kind_by_did
                )

                # Load shared curation & character state
                char_list = CharacterList.load(backup_id=backup_id, base_path=backup_path)
                resolved_decisions = curation_service.get_resolved_boundary_decisions(backup_id, backup_path)
                resolved_decisions = import_service.filter_incompatible_pending_decisions(
                    backup_path, desired_kind_by_pk, chan_pk_by_did, resolved_decisions
                )
                resolved_flags_map = curation_service.get_resolved_flags_map(backup_id, backup_path)
                preserved_flagged_mids = curation_service.get_preserved_flagged_message_ids(backup_id, backup_path)
                db_excerpts_all = _load_db_excerpts_map(backup_id, backup_path)

                db_write_lock = asyncio.Lock()
                sem = asyncio.Semaphore(extractor.max_concurrent_channels)
                progress = {"done": done_initial, "total": len(channel_cursors), "skipped": 0, "synced": 0, "errors": 0, "messages": 0}
                synced_channel_pks: Set[int] = set()
                failed_channel_pks: Set[int] = set()
                reindexed_channel_pks: Set[int] = set()

                async def _process_item(item: SyncableChannelItem) -> None:
                    nonlocal has_unlocated_pending
                    if stop_flag.is_set():
                        return

                    cursor = channel_cursors[item.discord_id]
                    stored_last_id = cursor["last_message_id"]
                    stored_last_synced_at = cursor["last_synced_at"]
                    chan_pk = int(cursor["pk"])
                    chan_role_change = role_changes_by_pk.get(chan_pk)
                    desired_kind = desired_kind_by_pk.get(chan_pk, SceneKind.SCENE.value)

                    # 24h quiet-channel skip check (Rule 4 re-indexes locally if role changed)
                    if not rescan_discord and not archive_backupless and should_skip_channel_sync(
                        item.discord_last_message_id, stored_last_id, stored_last_synced_at
                    ):
                        async with db_write_lock:
                            if stop_flag.is_set():
                                return
                            if chan_role_change is not None:
                                old_kind, new_kind = chan_role_change
                                with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                                    cm = session.get(ChannelModel, chan_pk)
                                    if cm is not None:
                                        cleanup_channel_for_role_change(
                                            session,
                                            backup_id,
                                            cm,
                                            old_kind,
                                            new_kind,
                                        )
                                if new_kind in (SceneKind.SCENE.value, SceneKind.SESSION.value):
                                    reindexed_scenes = _segment_and_save_channel_from_skeletons(
                                        backup_id,
                                        backup_path,
                                        chan_pk=chan_pk,
                                        chan_discord_id=item.discord_id,
                                        chan_pos=int(item.position),
                                        chan_type=str(item.type),
                                        chan_name=str(item.name),
                                        guild_meta=topology.guild_meta,
                                        category_discord_id=item.parent_discord_id if item.is_thread else item.category_discord_id,
                                        category_name=item.parent_name if item.is_thread else item.category_name,
                                        desired_kind=new_kind,
                                        min_affected=None,
                                        resolved_decisions=resolved_decisions,
                                        resolved_flags_map=resolved_flags_map,
                                        db_excerpts_all=db_excerpts_all,
                                    )
                                    if new_kind == SceneKind.SCENE.value:
                                        _collect_and_save_rp_flags(
                                            backup_id,
                                            backup_path,
                                            chan_pk,
                                            item.discord_id,
                                            item.name,
                                            item.path,
                                            reindexed_scenes,
                                            char_list,
                                            preserved_flagged_mids,
                                            storage_mode,
                                            is_role_change=True,
                                        )
                                reindexed_channel_pks.add(chan_pk)

                            with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                                cm = session.get(ChannelModel, chan_pk)
                                if cm is not None:
                                    cm.sync_status = "synced"
                                    cm.sync_error = None
                                    cm.last_synced_at = datetime.now(timezone.utc)
                                    if chan_role_change is not None:
                                        if chan_role_change[1] != SceneKind.EVENT.value:
                                            cm.indexed_kind = chan_role_change[1]
                                    elif getattr(cm, "indexed_kind", None) is None and desired_kind != SceneKind.EVENT.value:
                                        cm.indexed_kind = desired_kind
                                b_row = session.query(BackupModel).filter(BackupModel.backup_id == str(backup_id)).first()
                                progress["done"] += 1
                                progress["skipped"] += 1
                                if b_row is not None:
                                    b_row.channels_done = progress["done"]
                            if progress["done"] % 25 == 0 and is_sqlite_tmp_cache_enabled():
                                sync_dirty_sqlite_dbs(force=True)
                            if on_channel_committed is not None:
                                on_channel_committed(item, progress["done"], progress["total"])
                            t.log("info", f"  [{progress['done']}/{progress['total']}] Unchanged (skipped): {item.path}")
                        return

                    effective_after = (
                        "0"
                        if (rescan_discord or archive_backupless)
                        else compute_effective_after_snowflake(stored_last_id, stored_last_synced_at)
                    )

                    # Fetch channel messages from Discord under concurrency semaphore
                    fetched_msgs: List[Dict[str, Any]] = []
                    fetch_error: Optional[str] = None
                    async with sem:
                        if stop_flag.is_set():
                            return
                        try:
                            fetched_msgs = await extractor.fetch_channel_messages(
                                item.discord_id,
                                after_snowflake=effective_after,
                                guild_id=server_id,
                                channels_by_id=topology.channels_by_id,
                                roles_by_id=topology.roles_by_id,
                                members_by_id=members_by_id,
                                serialize=True,
                                raise_on_probe_access_error=bool(archive),
                                stop_event=stop_flag,
                            )
                        except ChannelAccessError as ce:
                            fetch_error = str(ce)

                    if stop_flag.is_set():
                        return

                    async with db_write_lock:
                        if fetch_error is not None:
                            failed_channel_pks.add(chan_pk)
                            with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                                cm = session.get(ChannelModel, chan_pk)
                                if cm is not None:
                                    cm.sync_status = "error"
                                    cm.sync_error = fetch_error
                                b_row = session.query(BackupModel).filter(BackupModel.backup_id == str(backup_id)).first()
                                progress["done"] += 1
                                progress["errors"] += 1
                                if b_row is not None:
                                    b_row.channels_done = progress["done"]
                            if on_channel_committed is not None:
                                on_channel_committed(item, progress["done"], progress["total"])
                            t.log("error", f"  [{progress['done']}/{progress['total']}] Failed {item.path}: {fetch_error}")
                            return

                        # 1. In-memory Tupper ID assignment & seen-user collection
                        prev_last_int = int(stored_last_id) if (stored_last_id and str(stored_last_id).isdigit()) else 0
                        all_seen_acc: Dict[str, Dict[str, Any]] = {}
                        assign_ids_in_memory(fetched_msgs, char_list, seen_users_acc=all_seen_acc)
                        if char_list._new_characters:
                            char_list.save()

                        # Avoid double-counting message_count for lookback messages already <= prev_last_int
                        # while keeping new message counts accurate
                        seen_delta: Dict[str, Dict[str, Any]] = {}
                        if prev_last_int > 0 and not rescan_discord:
                            new_only = [m for m in fetched_msgs if int(m["id"]) > prev_last_int]
                            dummy_seen: Dict[str, Dict[str, Any]] = {}
                            for m in new_only:
                                # Count only newly arrived messages, preserving metadata from all_seen_acc
                                pass
                            # Recompute delta counts cleanly
                            for uid_k, u_info in all_seen_acc.items():
                                seen_delta[uid_k] = dict(u_info)
                                seen_delta[uid_k]["message_count"] = 0
                            for m in new_only:
                                auth = m.get("author") or {}
                                if not auth.get("isBot"):
                                    aid_s = str(auth.get("id") or "")
                                    if aid_s in seen_delta:
                                        seen_delta[aid_s]["message_count"] += 1
                        else:
                            seen_delta = all_seen_acc

                        # 2. Compute immutable 14-bit skeletons & upsert into skeletons.sqlite
                        skeletons = build_skeletons_from_messages(fetched_msgs, item.discord_id)
                        eff_after_for_del: Optional[int] = None
                        if stored_last_id is not None or rescan_discord or archive_backupless:
                            eff_after_for_del = int(effective_after)

                        deleted_ids = upsert_channel_skeletons(
                            backup_id,
                            backup_path,
                            item.discord_id,
                            skeletons,
                            effective_after_id=eff_after_for_del,
                        )

                        # 3. Full / archive-backupless mode: atomically write/extend Data/<item.path>
                        if storage_mode == StorageMode.FULL.value or archive_backupless:
                            chan_meta = {
                                "id": item.discord_id,
                                "type": item.type,
                                "categoryId": item.parent_discord_id if item.is_thread else item.category_discord_id,
                                "category": item.parent_name if item.is_thread else item.category_name,
                                "name": item.name,
                                "topic": item.topic,
                                "icon": item.icon,
                            }
                            extend_channel_json_atomic(
                                Path(backup_path) / "Data" / item.path,
                                guild_meta=topology.guild_meta,
                                channel_meta=chan_meta,
                                new_or_updated_messages=fetched_msgs,
                                deleted_ids=deleted_ids,
                                exported_at=datetime.now(timezone.utc),
                                indent=4,
                                ensure_ascii=True,
                                overwrite=False,
                                mark_missing_deleted=bool(rescan_discord or archive_backupless),
                            )

                        # 4. Segment scenes / sessions & detect flagged messages
                        is_event = bool(
                            item.is_event
                            or desired_kind == SceneKind.EVENT.value
                            or category_matches(item.category_discord_id, item.category_name, event_cat_names)
                            or item.category_discord_id == "events_category"
                        )
                        is_chatroom = (not is_event) and (
                            desired_kind == SceneKind.SESSION.value
                            or category_matches(item.category_discord_id, item.category_name, chatroom_cat_names)
                        )

                        for m in fetched_msgs:
                            mid_s = str(m.get("id") or "")
                            if mid_s:
                                db_excerpts_all[mid_s] = str(m.get("content") or "")

                        if has_unlocated_pending:
                            newly_pruned, has_unlocated_pending = (
                                import_service.prune_incompatible_pending_curation_imports(
                                    backup_id, backup_path, desired_kind_by_did
                                )
                            )
                            for p_mid in newly_pruned:
                                resolved_decisions.pop(p_mid, None)

                        if not is_event:
                            touched_ids = [int(m["id"]) for m in fetched_msgs if str(m.get("id", "")).isdigit()] + list(deleted_ids)
                            earliest_touched = min(touched_ids) if touched_ids else None

                            with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                                cm = session.get(ChannelModel, chan_pk)
                                if chan_role_change is not None and cm is not None:
                                    cleanup_channel_for_role_change(
                                        session,
                                        backup_id,
                                        cm,
                                        chan_role_change[0],
                                        chan_role_change[1],
                                    )
                                    min_affected = None
                                else:
                                    min_affected = _compute_affected_horizon(
                                        session,
                                        backup_id,
                                        backup_path,
                                        cm,
                                        is_chatroom=is_chatroom,
                                        earliest_touched_id=earliest_touched,
                                        rescan_discord=bool(rescan_discord or archive_backupless),
                                    )

                            tail_skeletons = load_channel_skeletons(
                                backup_id,
                                backup_path,
                                item.discord_id,
                                start_message_id=min_affected,
                            )
                            prepared_tail = prepare_channel_skeletons(
                                tail_skeletons,
                                resolved_flags_map=resolved_flags_map,
                                excerpts_map=db_excerpts_all,
                            )

                            syn_chan = _build_synthetic_channel_dict(topology.guild_meta, item)
                            syn_chan["messages"] = prepared_tail

                            if is_chatroom:
                                id_b = f"{item.position}"
                                tail_scenes = find_all_sessions_in_channel(
                                    channel_data=syn_chan,
                                    messages=prepared_tail,
                                    id_builder=id_b,
                                    resolved_decisions=resolved_decisions,
                                )
                            else:
                                id_b = f"{item.position}"
                                tail_scenes = find_all_scenes_in_channel(
                                    syn_chan,
                                    id_builder=id_b,
                                    resolved_decisions=resolved_decisions,
                                )

                            save_channel_indexed_scenes(
                                backup_id,
                                backup_path,
                                chan_pk,
                                tail_scenes,
                                min_affected_message_id=min_affected,
                            )

                            if not is_chatroom:
                                _collect_and_save_rp_flags(
                                    backup_id,
                                    backup_path,
                                    chan_pk,
                                    item.discord_id,
                                    item.name,
                                    item.path,
                                    tail_scenes,
                                    char_list,
                                    preserved_flagged_mids,
                                    storage_mode,
                                    fetched_msgs=fetched_msgs,
                                    effective_after=int(effective_after) if str(effective_after).isdigit() else 0,
                                    rescan_discord=bool(rescan_discord or archive_backupless),
                                    is_role_change=bool(chan_role_change is not None),
                                )

                        # 5. Commit channel cursor, seen users, and BackupModel.channels_done atomically
                        max_fetched_id = max((int(m["id"]) for m in fetched_msgs), default=0)
                        new_last_id = max(
                            prev_last_int,
                            max_fetched_id,
                            int(item.discord_last_message_id) if (item.discord_last_message_id and str(item.discord_last_message_id).isdigit()) else 0,
                        )
                        total_skel_count = _count_channel_skeletons(backup_id, backup_path, item.discord_id)

                        with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                            _upsert_channel_seen_users(
                                session,
                                backup_id,
                                seen_delta,
                                skip_count_increment=bool(rescan_discord or archive_backupless),
                            )
                            cm = session.get(ChannelModel, chan_pk)
                            if cm is not None:
                                if is_event and chan_role_change is not None:
                                    cleanup_channel_for_role_change(
                                        session,
                                        backup_id,
                                        cm,
                                        chan_role_change[0],
                                        chan_role_change[1],
                                    )
                                if new_last_id > 0:
                                    cm.last_message_id = str(new_last_id)
                                cm.last_synced_at = datetime.now(timezone.utc)
                                cm.sync_status = "synced"
                                cm.sync_error = None
                                cm.message_count = total_skel_count
                                if not is_event:
                                    cm.indexed_kind = (
                                        SceneKind.SESSION.value if is_chatroom else SceneKind.SCENE.value
                                    )
                            synced_channel_pks.add(chan_pk)
                            b_row = session.query(BackupModel).filter(BackupModel.backup_id == str(backup_id)).first()
                            progress["done"] += 1
                            progress["synced"] += 1
                            progress["messages"] += len(fetched_msgs)
                            if b_row is not None:
                                b_row.channels_done = progress["done"]

                        if progress["done"] % 25 == 0 and is_sqlite_tmp_cache_enabled():
                            sync_dirty_sqlite_dbs(force=True)

                        if on_channel_committed is not None:
                            on_channel_committed(item, progress["done"], progress["total"])
                        t.log(
                            "info",
                            f"  [{progress['done']}/{progress['total']}] Synced {len(fetched_msgs)} msg(s): {item.path}",
                        )

                # Process pending channels concurrently; cancel in-flight fetches immediately on stop_flag
                tasks = [asyncio.create_task(_process_item(it)) for it in pending_items]
                if tasks:
                    gather_fut = asyncio.gather(*tasks, return_exceptions=True)

                    async def _watch_stop() -> None:
                        while not gather_fut.done():
                            if stop_flag.is_set():
                                for t_obj in tasks:
                                    if not t_obj.done():
                                        t_obj.cancel()
                                return
                            await asyncio.sleep(0.05)

                    watcher = asyncio.create_task(_watch_stop())
                    try:
                        results = await gather_fut
                    finally:
                        if not watcher.done():
                            watcher.cancel()
                            try:
                                await watcher
                            except asyncio.CancelledError:
                                pass
                    for res in results:
                        if isinstance(res, asyncio.CancelledError):
                            if stop_flag.is_set():
                                continue
                            raise res
                        if isinstance(res, BaseException):
                            raise res

            if stop_flag.is_set():
                if rescan_discord or archive_backupless:
                    _recompute_seen_user_message_counts(backup_id, backup_path)
                elapsed_s = max(0.0, time.monotonic() - sync_wall_start)
                with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                    b_row = session.query(BackupModel).filter(BackupModel.backup_id == str(backup_id)).first()
                    if b_row is not None:
                        b_row.sync_status = SyncStatus.PAUSED.value
                        if debug_files:
                            export_character_list_snapshot(
                                session, backup_id, write_to_disk=True, backup_path=backup_path
                            )
                            export_backup_info_snapshot(
                                session, backup_id, scope="base", write_to_disk=True, backup_path=backup_path
                            )
                if is_sqlite_tmp_cache_enabled():
                    sync_dirty_sqlite_dbs(force=True)
                t.log("info", f"  {extractor.format_wait_summary(elapsed_seconds=elapsed_s)}")
                close_all_engines()
                return {
                    "status": SyncStatus.PAUSED.value,
                    "channels_done": progress["done"],
                    "channels_total": progress["total"],
                    "synced": progress["synced"],
                    "skipped": progress["skipped"],
                }

            # 2b. Recompute seen-user counts idempotently after Full History Refresh or Archive Backupless (D3/A10/E4)
            if rescan_discord or archive_backupless:
                _recompute_seen_user_message_counts(backup_id, backup_path)

            # 2c. Rule 4 full-channel re-index for unfetched channels (unselected, deleted, excluded-move, resumed-skipped, 403 failed)
            handled_pks = synced_channel_pks | reindexed_channel_pks
            remaining_role_changes = [
                (ch_pk, kinds)
                for ch_pk, kinds in role_changes_by_pk.items()
                if ch_pk not in handled_pks
            ]
            for ch_pk, (old_kind, new_kind) in remaining_role_changes:
                ch_info: Optional[Dict[str, Any]] = None
                with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                    cm = session.get(ChannelModel, int(ch_pk))
                    if cm is None or cm.type == "GuildCategory":
                        continue
                    cleanup_channel_for_role_change(session, backup_id, cm, old_kind, new_kind)
                    parent_row = session.get(ChannelModel, cm.parent_pk) if cm.parent_pk is not None else None
                    ch_info = {
                        "discord_id": str(cm.discord_id),
                        "pos": int(cm.position or 0),
                        "type": str(cm.type or "GuildTextChat"),
                        "name": str(cm.name or cm.discord_id),
                        "path": str(cm.path or ""),
                        "cat_did": str(parent_row.discord_id) if parent_row is not None else "",
                        "cat_name": str(parent_row.name) if parent_row is not None else "",
                    }
                if ch_info is None:
                    continue
                if new_kind in (SceneKind.SCENE.value, SceneKind.SESSION.value):
                    reindexed_scenes = _segment_and_save_channel_from_skeletons(
                        backup_id,
                        backup_path,
                        chan_pk=int(ch_pk),
                        chan_discord_id=ch_info["discord_id"],
                        chan_pos=ch_info["pos"],
                        chan_type=ch_info["type"],
                        chan_name=ch_info["name"],
                        guild_meta=topology.guild_meta,
                        category_discord_id=ch_info["cat_did"],
                        category_name=ch_info["cat_name"],
                        desired_kind=new_kind,
                        min_affected=None,
                        resolved_decisions=resolved_decisions,
                        resolved_flags_map=resolved_flags_map,
                        db_excerpts_all=db_excerpts_all,
                    )
                    if new_kind == SceneKind.SCENE.value:
                        _collect_and_save_rp_flags(
                            backup_id,
                            backup_path,
                            int(ch_pk),
                            ch_info["discord_id"],
                            ch_info["name"],
                            ch_info["path"],
                            reindexed_scenes,
                            char_list,
                            preserved_flagged_mids,
                            storage_mode,
                            is_role_change=True,
                        )
                    with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                        cm = session.get(ChannelModel, int(ch_pk))
                        if cm is not None:
                            cm.indexed_kind = new_kind

            # 3. Consistent post-channel Events Stage 2 & 3 pass (A1, A2, Rule 6)
            if has_unlocated_pending:
                newly_pruned, has_unlocated_pending = (
                    import_service.prune_incompatible_pending_curation_imports(
                        backup_id, backup_path, desired_kind_by_did
                    )
                )
                for p_mid in newly_pruned:
                    resolved_decisions.pop(p_mid, None)

            sb = ServerBackup.load(scope="base", backup_id=backup_id, backup_path=backup_path)
            event_cats = [
                cat for cat in sb.categories
                if getattr(cat, "id", None) == "events_category"
                or category_matches(cat.id, cat.name, event_cat_names)
            ]

            event_clusters = []
            if event_cats:
                t.log("info", f"  Indexing events across {len(event_cats)} event category(s)...")
                event_clusters = index_event_categories(
                    event_categories=event_cats,
                    data_folder=(Path(backup_path) / "Data").as_posix(),
                    resolved_flags_map=resolved_flags_map,
                    resolved_decisions=resolved_decisions,
                    backup_id=backup_id,
                    backup_path=backup_path,
                    rescan_json=False,
                    excerpts_map=db_excerpts_all,
                )
            save_indexed_events(backup_id, backup_path, event_clusters)
            elapsed_s = max(0.0, time.monotonic() - sync_wall_start)
            t.log(
                "info",
                f"  Sync complete: {progress['synced']} synced, {progress['skipped']} unchanged, "
                f"{progress['errors']} error(s), {len(event_clusters)} event(s) "
                f"({progress['messages']} msg(s) in {elapsed_s:.1f}s).",
            )
            t.log("info", f"  {extractor.format_wait_summary(elapsed_seconds=elapsed_s)}")

            archive_incomplete = bool(archive and (progress["errors"] > 0 or bool(failed_channel_pks)))

            # Persist event indexed_kind before post-sync curation import reconciliation
            with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                event_pks = [
                    ch_pk
                    for ch_pk, d_kind in desired_kind_by_pk.items()
                    if d_kind == SceneKind.EVENT.value
                ]
                if event_pks:
                    session.query(ChannelModel).filter(
                        ChannelModel.pk.in_(event_pks)
                    ).update({"indexed_kind": SceneKind.EVENT.value}, synchronize_session=False)

            if not archive_incomplete:
                import_service.finalize_curation_import_post_sync(backup_id, backup_path)

            # 4. Finalize BackupModel state & optional snapshots
            with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                b_row = session.query(BackupModel).filter(BackupModel.backup_id == str(backup_id)).first()
                if b_row is not None:
                    if archive_incomplete:
                        b_row.sync_status = SyncStatus.FAILED.value
                        b_row.active_sync_mode = "archive"
                        b_row.sync_error = (
                            f"Archive incomplete: {progress['errors']} channel(s) failed to download."
                        )
                    else:
                        if archive:
                            b_row.storage_mode = StorageMode.OFFLINE.value
                        b_row.sync_status = SyncStatus.IDLE.value
                        b_row.active_sync_mode = None
                        b_row.last_synced_at = datetime.now(timezone.utc)
                        b_row.sync_error = None
                        b_row.channels_done = progress["total"]
                if debug_files:
                    export_character_list_snapshot(
                        session, backup_id, write_to_disk=True, backup_path=backup_path
                    )
                    export_backup_info_snapshot(
                        session, backup_id, scope="base", write_to_disk=True, backup_path=backup_path
                    )
                    export_curation_snapshots(session, backup_id, backup_path)
                    if archive and not archive_incomplete:
                        export_backup_config_snapshot(session, backup_id, backup_path, force=True)
            if not archive_incomplete:
                status_service.set_active_sync_mode(backup_id, backup_path, None)

            if is_sqlite_tmp_cache_enabled():
                sync_dirty_sqlite_dbs(force=True)
            if archive and not archive_incomplete:
                t.invalidate_backups_index_cache()

            return {
                "status": SyncStatus.FAILED.value if archive_incomplete else SyncStatus.IDLE.value,
                "channels_done": progress["done"],
                "channels_total": progress["total"],
                "synced": progress["synced"],
                "skipped": progress["skipped"],
                "errors": progress["errors"],
                "events": len(event_clusters),
                "storage_mode": (
                    StorageMode.OFFLINE.value if (archive and not archive_incomplete) else storage_mode
                ),
            }

        except KeyboardInterrupt:
            if rescan_discord or archive_backupless:
                _recompute_seen_user_message_counts(backup_id, backup_path)
            with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                b_row = session.query(BackupModel).filter(BackupModel.backup_id == str(backup_id)).first()
                if b_row is not None:
                    b_row.sync_status = SyncStatus.PAUSED.value
            if is_sqlite_tmp_cache_enabled():
                sync_dirty_sqlite_dbs(force=True)
            t.log("info", "  Sync paused by user interruption.")
            if extractor_ref is not None:
                t.log("info", f"  {extractor_ref.format_wait_summary(elapsed_seconds=time.monotonic() - sync_wall_start)}")
            return {"status": SyncStatus.PAUSED.value}
        except exc.InvalidBotTokenError as e:
            if preexisting_sync_status == SyncStatus.SYNCING.value:
                with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                    b_row = session.query(BackupModel).filter(BackupModel.backup_id == str(backup_id)).first()
                    if b_row is not None:
                        b_row.sync_status = SyncStatus.FAILED.value
                        b_row.sync_error = str(e)
            if is_sqlite_tmp_cache_enabled():
                sync_dirty_sqlite_dbs(force=True)
            raise
        except Exception as e:
            with db_session(backup_id=backup_id, backup_path=backup_path) as session:
                b_row = session.query(BackupModel).filter(BackupModel.backup_id == str(backup_id)).first()
                if b_row is not None:
                    b_row.sync_status = SyncStatus.FAILED.value
                    b_row.sync_error = str(e)
            if is_sqlite_tmp_cache_enabled():
                sync_dirty_sqlite_dbs(force=True)
            if extractor_ref is not None:
                t.log("info", f"  {extractor_ref.format_wait_summary(elapsed_seconds=time.monotonic() - sync_wall_start)}")
            raise
    finally:
        _release_sync_lock(backup_path)


def backup_server(
    *,
    backup_id: Optional[str] = None,
    backup_path: Optional[str] = None,
    token: Optional[str] = None,
    transport: Optional[httpx.AsyncBaseTransport] = None,
    resume: bool = False,
    rescan_discord: bool = False,
    human_friendly_paths: bool = False,
    discover_all_threads: bool = True,
    archive: bool = False,
    stop_event: Optional[threading.Event] = None,
    on_channel_committed: Optional[Callable[[SyncableChannelItem, int, int], None]] = None,
) -> Dict[str, Any]:
    """
    Executes the resumable per-channel atomic sync pipeline for the active or specified backup.
    Supports `"backupless"` and `"full"` live modes as well as `--archive` transitions to `"offline"`.
    """
    start_time = time.time()
    b_id, b_path = _ensure_backup_bootstrap(backup_id, backup_path)
    t.log("base", f"\n# Syncing server backup '{b_id}'... #\n")

    local_stop = stop_event or threading.Event()
    prev_sigint = None
    prev_sigterm = None
    prev_sigbreak = None
    installed_signals = False

    if threading.current_thread() is threading.main_thread():
        def _handle_stop(signum, frame):
            local_stop.set()

        try:
            prev_sigint = signal.getsignal(signal.SIGINT)
            signal.signal(signal.SIGINT, _handle_stop)
            if hasattr(signal, "SIGTERM"):
                prev_sigterm = signal.getsignal(signal.SIGTERM)
                signal.signal(signal.SIGTERM, _handle_stop)
            if hasattr(signal, "SIGBREAK"):
                prev_sigbreak = signal.getsignal(signal.SIGBREAK)
                signal.signal(signal.SIGBREAK, _handle_stop)
            installed_signals = True
        except Exception:
            installed_signals = False

    try:
        result = asyncio.run(
            _run_sync_async(
                b_id,
                b_path,
                token=token,
                transport=transport,
                resume=resume,
                rescan_discord=rescan_discord,
                human_friendly_paths=human_friendly_paths,
                discover_all_threads=discover_all_threads,
                archive=archive,
                stop_event=local_stop,
                on_channel_committed=on_channel_committed,
            )
        )
        return result
    finally:
        if installed_signals:
            try:
                if prev_sigint is not None:
                    signal.signal(signal.SIGINT, prev_sigint)
                if prev_sigterm is not None and hasattr(signal, "SIGTERM"):
                    signal.signal(signal.SIGTERM, prev_sigterm)
                if prev_sigbreak is not None and hasattr(signal, "SIGBREAK"):
                    signal.signal(signal.SIGBREAK, prev_sigbreak)
            except Exception:
                pass
        if is_sqlite_tmp_cache_enabled():
            sync_dirty_sqlite_dbs(force=True)
        t.log("base", f"\n# Sync finished --- {time.time() - start_time:.2f} seconds --- #\n")


def _parse_cli_args(argv: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Socrates unified Discord backup sync orchestrator")
    parser.add_argument("--backup-id", type=str, default=None, help="Backup ID to sync")
    parser.add_argument("--resume", action="store_true", help="Resume an interrupted/paused sync")
    parser.add_argument(
        "--rescan-discord",
        "--rescan",
        dest="rescan_discord",
        action="store_true",
        help="Full Discord history rescan",
    )
    parser.add_argument(
        "--human-friendly-paths",
        action="store_true",
        default=False,
        help="Use human-readable category/channel filenames instead of Discord Snowflake IDs",
    )
    thread_disc_grp = parser.add_mutually_exclusive_group()
    thread_disc_grp.add_argument(
        "--discover-all-threads",
        dest="discover_all_threads",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Discover all archived/private/public threads via Discord endpoints (default: True)",
    )
    thread_disc_grp.add_argument(
        "--no-discover-all-threads",
        dest="discover_all_threads",
        action="store_false",
        default=argparse.SUPPRESS,
        help="Skip full endpoint thread discovery and rely only on active threads",
    )
    parser.set_defaults(discover_all_threads=True)
    parser.add_argument(
        "--archive",
        action="store_true",
        default=False,
        help="Archive backup to offline mode (downloads JSONs for backupless, or final sync for full)",
    )
    return parser.parse_args(argv)


if __name__ == "__main__":
    args = _parse_cli_args(sys.argv[1:])
    try:
        if args.backup_id:
            from models.backup_context import BackupContext
            with BackupContext.activate(backup_id=args.backup_id):
                res = backup_server(
                    backup_id=args.backup_id,
                    resume=args.resume,
                    rescan_discord=args.rescan_discord,
                    human_friendly_paths=args.human_friendly_paths,
                    discover_all_threads=args.discover_all_threads,
                    archive=args.archive,
                )
        else:
            res = backup_server(
                resume=args.resume,
                rescan_discord=args.rescan_discord,
                human_friendly_paths=args.human_friendly_paths,
                discover_all_threads=args.discover_all_threads,
                archive=args.archive,
            )
        if res.get("status") == SyncStatus.PAUSED.value:
            close_all_engines()
            sys.exit(0)
        if res.get("status") == SyncStatus.FAILED.value:
            close_all_engines()
            sys.exit(1)
    except KeyboardInterrupt:
        t.log("error", "\nProcess interrupted by user.\n")
        close_all_engines()
        sys.exit(1)
    except Exception as e:
        t.log("error", f"\n{exc.unwrap(e)}\n")
        close_all_engines()
        sys.exit(1)
