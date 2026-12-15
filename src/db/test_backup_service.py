"""
Runtime helpers for resetting, seeding, and staging isolated test backups.

Kept in `src/db/` with zero imports from `tests/` or `unittest` so production
API endpoints (`/api/admin/test-backup/reset`, `/api/admin/test-backup/seed`,
`/api/admin/tests/run`) never trigger test-harness isolation or inject `unittest`
into `sys.modules`.
"""

from __future__ import annotations

from datetime import datetime, timezone
import gc
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple, Union

from res import constants as c
from utils import exceptions as exc
from utils import tricks as t
from db.models import (
    Base,
    BackupModel,
    ChannelModel,
    EventModel,
    WriterModel,
    WriterAliasModel,
    CharacterGroupModel,
    GroupNameModel,
    CharacterModel,
    CharacterNameModel,
    SceneModel,
    SceneIssueModel,
    SeenDiscordUserModel,
    FlaggedMessageModel,
    SchemaVersionModel,
    CURRENT_SCHEMA_VERSION,
    FlaggedKind,
    FlaggedResolution,
    SceneKind,
    StorageMode,
    SyncStatus,
)
from db.skeleton_models import MessageSkeletonModel, TUPPER_ID_MAX, compute_skeleton_flags
from db.session import (
    close_all_engines,
    close_engine,
    db_session,
    get_engine,
    invalidate_sqlite_tmp_cache,
    is_sqlite_tmp_cache_enabled,
    skeleton_db_session,
    sync_dirty_sqlite_dbs,
)
from db.snapshots import export_backup_info_snapshot, export_character_list_snapshot
from db.config_service import build_category_name_to_id_map, populate_config_models_from_dict
from db.scene_service import resolve_channel_json_candidate
from db.upgrade import parse_datetime
from utils.path_safety import category_matches, expand_category_names

_TEST_FIXTURE_CACHE_LOCK = threading.Lock()
_SEED_SQLITE_CACHE_LOCK = threading.Lock()

TEST_BACKUP_ID = "2026120501"
TEST_BACKUP_NAME = "testing-codex"
TEST_SEED_DIR_NAME = "testing-codex-seed"
TEST_SERVER_ID = "910000000000000001"
TEST_SERVER_NAME = "Hogwarts University"


class UnionFind:
    """Disjoint Set Union helper for writer alias clustering."""

    def __init__(self):
        self.parent: Dict[str, str] = {}

    def find(self, x: str) -> str:
        if self.parent.setdefault(x, x) != x:
            self.parent[x] = self.find(self.parent[x])
        return self.parent[x]

    def union(self, x: str, y: str):
        root_x = self.find(x)
        root_y = self.find(y)
        if root_x != root_y:
            self.parent[root_y] = root_x


def cluster_writers(
    characters_data: List[Dict[str, Any]],
    writer_links: Optional[Dict[str, str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Clusters writers across all characters and nested tuppers."""
    uf = UnionFind()
    canonical_display: Dict[str, str] = {}
    cluster_aliases: Dict[str, Set[str]] = {}
    normalized_links: Dict[str, str] = {
        str(k).strip().lower(): str(v).strip()
        for k, v in (writer_links or {}).items()
        if k and v
    }

    def collect_writer_lists(item: Dict[str, Any]):
        w_raw = item.get("writer", [])
        if isinstance(w_raw, str):
            w_raw = [w_raw]
        cleaned = [w.strip() for w in w_raw if w and w.strip()]
        if cleaned:
            root = cleaned[0].lower()
            if root not in canonical_display:
                canonical_display[root] = cleaned[0]
            for w in cleaned[1:]:
                uf.union(root, w.lower())
        for child in item.get("other_versions", []):
            collect_writer_lists(child)

    for item in characters_data:
        collect_writer_lists(item)

    def register_aliases(item: Dict[str, Any]):
        w_raw = item.get("writer", [])
        if isinstance(w_raw, str):
            w_raw = [w_raw]
        for w in w_raw:
            w_strip = w.strip()
            if w_strip:
                root = uf.find(w_strip.lower())
                cluster_aliases.setdefault(root, set()).add(w_strip)
        for child in item.get("other_versions", []):
            register_aliases(child)

    for item in characters_data:
        register_aliases(item)

    writers_by_root: Dict[str, Dict[str, Any]] = {}
    for root, aliases in cluster_aliases.items():
        display_name = canonical_display.get(root) or sorted(aliases)[0]
        matched_discord_id = None
        for a in aliases:
            if a.lower() in normalized_links:
                matched_discord_id = normalized_links[a.lower()]
                break
        writers_by_root[root] = {
            "display_name": display_name,
            "discord_user_id": matched_discord_id,
            "aliases": sorted(list(aliases)),
        }

    return writers_by_root


def extract_group_names(names: List[str]) -> List[str]:
    """Extracts clean group names by filtering out writer qualifiers (e.g. (Alex), Alex!)."""
    cleaned: List[str] = []
    for n in names:
        if re.search(r'\([^)]*\)', n) or re.search(r'^\S+!', n):
            continue
        trimmed = n.strip()
        if trimmed and trimmed not in cleaned:
            cleaned.append(trimmed)
    return cleaned


def migrate_channels(session, backup_id: str, categories_data: List[Dict[str, Any]]) -> Dict[str, ChannelModel]:
    """Inserts categories, channels, and threads hierarchy into ChannelModel."""
    channel_map: Dict[str, ChannelModel] = {}

    for cat_data in categories_data:
        cat_model = ChannelModel(
            backup_id=str(backup_id),
            discord_id=str(cat_data["id"]),
            type="GuildCategory",
            parent_pk=None,
            name=str(cat_data.get("name", "")),
            position=int(cat_data.get("position", 0)),
            path=str(cat_data.get("path", "")),
            is_deleted=bool(cat_data.get("is_deleted", False)),
            message_count=None,
            sync_status="synced",
        )
        session.add(cat_model)
        session.flush()
        channel_map[cat_model.discord_id] = cat_model

        for chan_data in cat_data.get("channels", []):
            chan_model = ChannelModel(
                backup_id=str(backup_id),
                discord_id=str(chan_data["id"]),
                type=str(chan_data.get("type", "GuildTextChat")),
                parent_pk=cat_model.pk,
                name=str(chan_data.get("name", "")),
                position=int(chan_data.get("position", 0)),
                path=str(chan_data.get("path", "")),
                is_deleted=bool(chan_data.get("is_deleted", False)),
                message_count=chan_data.get("number_of_messages"),
                sync_status="synced",
            )
            session.add(chan_model)
            session.flush()
            channel_map[chan_model.discord_id] = chan_model

            for thr_data in chan_data.get("threads", []):
                thr_model = ChannelModel(
                    backup_id=str(backup_id),
                    discord_id=str(thr_data["id"]),
                    type=str(thr_data.get("type", "GuildPublicThread")),
                    parent_pk=chan_model.pk,
                    name=str(thr_data.get("name", "")),
                    position=int(thr_data.get("position", 0)),
                    path=str(thr_data.get("path", "")),
                    is_deleted=bool(thr_data.get("is_deleted", False)),
                    message_count=thr_data.get("number_of_messages"),
                    sync_status="synced",
                )
                session.add(thr_model)
                session.flush()
                channel_map[thr_model.discord_id] = thr_model

    return channel_map


def _resolve_data_root(data_root: Optional[Union[str, Path]] = None) -> Path:
    if data_root is not None:
        return Path(data_root)
    env_root = os.environ.get("SOCRATES_DATA_DIR", "").strip()
    if env_root:
        return Path(env_root)
    return Path(c.DATA_ROOT)


def _compute_dir_fingerprint(root: Path, exclude_runtime_artifacts: bool = False) -> str:
    """Returns a fast SHA-256 fingerprint of relative file paths, sizes, and mtimes under `root`."""
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        if exclude_runtime_artifacts and (
            p.name == ".sync.lock"
            or p.name == "log.txt"
            or p.name.endswith((".sqlite", ".sqlite-wal", ".sqlite-shm", ".bak"))
        ):
            continue
        st = p.stat()
        rel = p.relative_to(root).as_posix()
        h.update(f"{rel}:{st.st_size}:{st.st_mtime_ns}\n".encode("utf-8"))
    return h.hexdigest()


def _compute_dir_content_fingerprint(root: Path) -> str:
    """Returns a content-based SHA-256 fingerprint of fixture files under `root` (immune to mtime changes)."""
    h = hashlib.sha256()
    for p in sorted(root.rglob("*")):
        if not p.is_file():
            continue
        if (
            p.name == ".sync.lock"
            or p.name == "log.txt"
            or p.name.endswith((".sqlite", ".sqlite-wal", ".sqlite-shm", ".bak"))
        ):
            continue
        rel = p.relative_to(root).as_posix()
        file_hash = hashlib.sha256(p.read_bytes()).hexdigest()
        h.update(f"{rel}:{p.stat().st_size}:{file_hash}\n".encode("utf-8"))
    return h.hexdigest()


def stage_tmp_test_data_root(
    source_data_root: Union[str, Path],
    target_data_root: Union[str, Path],
) -> Path:
    """
    Stages isolated `/tmp` test fixtures and `backups_index.json` from `source_data_root`
    into `target_data_root` so test suites never mutate live backups or hit GCS FUSE 429s.
    """
    import tempfile

    src_root = Path(source_data_root)
    dst_root = Path(target_data_root)
    backups_dir = dst_root / "Backups"
    out_dir = dst_root / "out"
    backups_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    src_clean = src_root / "Backups" / TEST_SEED_DIR_NAME
    if src_clean.exists():
        digest = hashlib.sha256(os.path.realpath(src_clean).encode("utf-8")).hexdigest()[:16]
        cache_dir = Path(tempfile.gettempdir()) / "socrates_test_fixture_cache" / f"clean_{digest}"
        src_fingerprint = _compute_dir_fingerprint(src_clean)
        marker_file = cache_dir / ".cache_complete"
        with _TEST_FIXTURE_CACHE_LOCK:
            cache_valid = (
                (cache_dir / "backup_config.json").is_file()
                and (cache_dir / "Info" / "backup_info.json").is_file()
                and marker_file.is_file()
                and marker_file.read_text(encoding="utf-8") == src_fingerprint
            )
            if not cache_valid:
                staging_cache = cache_dir.parent / f"clean_{digest}.tmp_{os.getpid()}_{threading.get_ident()}"
                shutil.rmtree(staging_cache, ignore_errors=True)
                staging_cache.parent.mkdir(parents=True, exist_ok=True)
                shutil.copytree(src_clean, staging_cache)
                (staging_cache / ".cache_complete").write_text(src_fingerprint, encoding="utf-8")
                shutil.rmtree(cache_dir, ignore_errors=True)
                staging_cache.rename(cache_dir)

        dst_clean = backups_dir / TEST_SEED_DIR_NAME
        dst_test = backups_dir / TEST_BACKUP_NAME
        ignore_marker = shutil.ignore_patterns(".cache_complete")
        shutil.copytree(cache_dir, dst_clean, dirs_exist_ok=True, ignore=ignore_marker)
        shutil.copytree(cache_dir, dst_test, dirs_exist_ok=True, ignore=ignore_marker)
        update_dir = dst_test / "Update"
        if update_dir.exists():
            shutil.rmtree(update_dir, ignore_errors=True)

    index_entries = [
        {
            "backup_id": TEST_BACKUP_ID,
            "backup_name": TEST_BACKUP_NAME,
            "server_id": TEST_SERVER_ID,
            "server_name": TEST_SERVER_NAME,
            "path": f"Backups/{TEST_BACKUP_NAME}",
        },
    ]
    (backups_dir / "backups_index.json").write_text(
        json.dumps(index_entries, indent=4),
        encoding="utf-8",
    )
    return dst_root


def reset_test_backup_dir(data_root: Optional[Union[str, Path]] = None) -> bool:
    """
    Resets `<data_root>/Backups/testing-codex` from `Backups/testing-codex-seed`,
    releasing SQLite engines and invalidating any `/tmp` SQLite cache for the target.
    """
    resolved_root = _resolve_data_root(data_root)
    src_copy = resolved_root / "Backups" / TEST_SEED_DIR_NAME
    target = resolved_root / "Backups" / TEST_BACKUP_NAME

    if not src_copy.exists():
        t.global_log("error", f"Error: Source copy does not exist at {src_copy}")
        return False

    try:
        from models import SceneManager

        SceneManager.clear_cache()
        close_engine(backup_path=target.as_posix(), sync=False, invalidate_cache=True)
        invalidate_sqlite_tmp_cache(backup_path=target.as_posix())
        close_all_engines()
        gc.collect()
    except Exception:
        pass

    target.mkdir(parents=True, exist_ok=True)

    # 1. Clean files in target that do not exist in src_copy (e.g. backup.sqlite, skeletons.sqlite, -wal/-shm, generated scenes)
    for root, dirs, files in os.walk(target, topdown=False):
        rel_root = Path(root).relative_to(target)
        src_root = src_copy / rel_root
        for f in files:
            target_file = Path(root) / f
            src_file = src_root / f
            if not src_file.exists():
                try:
                    target_file.unlink()
                except OSError:
                    pass
        for d in dirs:
            target_dir = Path(root) / d
            src_dir = src_root / d
            if not src_dir.exists():
                try:
                    target_dir.rmdir()
                except OSError:
                    pass

    # 2. Copy pristine files from src_copy to target
    for root, _dirs, files in os.walk(src_copy):
        rel_root = Path(root).relative_to(src_copy)
        dest_root = target / rel_root
        dest_root.mkdir(parents=True, exist_ok=True)
        for f in files:
            src_f = Path(root) / f
            dst_f = dest_root / f
            try:
                shutil.copyfile(src_f, dst_f)
            except OSError:
                time.sleep(0.05)
                try:
                    shutil.copyfile(src_f, dst_f)
                except OSError:
                    pass

    # 3. Remove Update/ folder
    update_dir = target / "Update"
    if update_dir.exists():
        try:
            shutil.rmtree(update_dir)
        except OSError:
            pass

    t.invalidate_backups_index_cache()
    t.global_log("info", "Successfully restored Backups/testing-codex from pristine copy.")
    return True


def resolve_info_file(backup_path: Path, filename: str) -> Optional[Path]:
    for cand in (backup_path / "Info" / filename, backup_path / "Info" / "legacy" / filename):
        if cand.is_file():
            return cand
    return None


def _seed_writers_and_characters(
    session,
    backup_id: str,
    character_list: List[Dict[str, Any]],
    writer_links: Optional[Dict[str, str]] = None,
) -> Tuple[Dict[int, int], Dict[str, int], Dict[str, int]]:
    """Seeds writers, aliases, groups, characters, and names into session."""
    counts = {
        "writers_count": 0,
        "writer_aliases_count": 0,
        "character_groups_count": 0,
        "characters_count": 0,
        "tuppers_count": 0,
    }
    writer_clusters = cluster_writers(character_list, writer_links=writer_links)
    alias_to_writer_pk: Dict[str, int] = {}

    for w_data in writer_clusters.values():
        wm = WriterModel(
            backup_id=backup_id,
            display_name=w_data["display_name"],
            discord_user_id=w_data["discord_user_id"],
        )
        session.add(wm)
        session.flush()
        counts["writers_count"] += 1
        for alias_str in w_data["aliases"]:
            session.add(WriterAliasModel(writer_pk=wm.pk, alias=alias_str))
            alias_to_writer_pk[alias_str.lower()] = wm.pk
            counts["writer_aliases_count"] += 1

    def resolve_writer_pk(raw_writer: Any) -> Optional[int]:
        if not raw_writer:
            return None
        if isinstance(raw_writer, str):
            raw_writer = [raw_writer]
        for w in raw_writer:
            if w and w.strip().lower() in alias_to_writer_pk:
                return alias_to_writer_pk[w.strip().lower()]
        return None

    char_id_to_pk: Dict[int, int] = {}
    char_name_to_id: Dict[str, int] = {}

    for item in character_list:
        char_id = int(item["id"])
        tags = item.get("tags", [])
        other_versions = item.get("other_versions", [])
        is_group_parent = "has_other_writers" in tags or any(
            "has_other_writers" in v.get("tags", []) for v in other_versions
        )
        group_pk = None
        if is_group_parent:
            gm = CharacterGroupModel(backup_id=backup_id)
            session.add(gm)
            session.flush()
            group_pk = gm.pk
            counts["character_groups_count"] += 1
            gnames = extract_group_names(item.get("names", [])) or [item["names"][0]]
            for pos, gname in enumerate(gnames):
                session.add(GroupNameModel(group_pk=group_pk, name=gname, position=pos))

        parent_writer_pk = resolve_writer_pk(item.get("writer"))
        top_vtype = (
            "npc" if "npc" in tags
            else "alter_ego" if "alter_ego" in tags
            else "familiar" if "familiar" in tags
            else None
        )
        cm = CharacterModel(
            backup_id=backup_id,
            char_id=char_id,
            writer_pk=parent_writer_pk,
            group_pk=group_pk,
            parent_pk=None,
            version_type=top_vtype,
            origin="canon" if "canon" in tags else "oc",
            activity="active" if "active" in tags else "inactive",
        )
        session.add(cm)
        session.flush()
        char_id_to_pk[char_id] = cm.pk
        counts["characters_count"] += 1

        for pos, name in enumerate(item.get("names", [])):
            session.add(CharacterNameModel(character_pk=cm.pk, name=name, position=pos))
            char_name_to_id.setdefault(str(name).strip().lower(), char_id)

        for v_item in other_versions:
            v_id = int(v_item["id"])
            v_tags = v_item.get("tags", [])
            v_writer_pk = resolve_writer_pk(v_item.get("writer"))
            is_sibling = "has_other_writers" in v_tags and is_group_parent
            v_vtype = (
                "alter_ego" if "alter_ego" in v_tags
                else "npc" if "npc" in v_tags
                else "familiar" if "familiar" in v_tags
                else (None if is_sibling else "alter_ego")
            )
            v_cm = CharacterModel(
                backup_id=backup_id,
                char_id=v_id,
                writer_pk=v_writer_pk,
                group_pk=group_pk if is_sibling else None,
                parent_pk=None if is_sibling else cm.pk,
                version_type=v_vtype,
                origin="canon" if "canon" in v_tags else "oc",
                activity="active" if "active" in v_tags else "inactive",
            )
            session.add(v_cm)
            session.flush()
            char_id_to_pk[v_id] = v_cm.pk
            counts["characters_count" if is_sibling else "tuppers_count"] += 1

            for pos, name in enumerate(v_item.get("names", [])):
                session.add(CharacterNameModel(character_pk=v_cm.pk, name=name, position=pos))
                char_name_to_id.setdefault(str(name).strip().lower(), v_id)

    return char_id_to_pk, char_name_to_id, counts


def _compute_seed_cache_key(
    b_id: str,
    b_name: str,
    server_id: str,
    server_name: str,
    backup_path_field: str,
    resolved_mode: str,
    include_scenes: bool,
    include_skeletons: bool,
    b_path: Path,
) -> str:
    """Computes a deterministic cache key for pre-seeded SQLite test snapshots."""
    payload = {
        "schema_version": CURRENT_SCHEMA_VERSION,
        "backup_id": b_id,
        "backup_name": b_name,
        "server_id": server_id,
        "server_name": server_name,
        "backup_path_field": backup_path_field,
        "storage_mode": resolved_mode,
        "include_scenes": bool(include_scenes),
        "include_skeletons": bool(include_skeletons),
        "fixture_fp": _compute_dir_content_fingerprint(b_path),
    }
    encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:24]


def _try_restore_seeded_sqlite_cache(
    seed_cache_dir: Path,
    b_id: str,
    b_path: Path,
) -> Optional[Dict[str, Any]]:
    """Restores cached backup.sqlite/skeletons.sqlite into `b_path` if a valid snapshot exists."""
    with _SEED_SQLITE_CACHE_LOCK:
        marker = seed_cache_dir / ".seed_complete"
        cached_db = seed_cache_dir / "backup.sqlite"
        metrics_file = seed_cache_dir / "metrics.json"
        if not (marker.is_file() and cached_db.is_file() and metrics_file.is_file()):
            return None
        try:
            metrics = json.loads(metrics_file.read_text(encoding="utf-8"))
        except Exception:
            return None

        try:
            from models import SceneManager

            SceneManager.clear_cache(b_id)
        except Exception:
            pass
        close_engine(backup_id=b_id, backup_path=b_path.as_posix(), sync=False, invalidate_cache=True)
        invalidate_sqlite_tmp_cache(backup_path=b_path.as_posix())
        close_all_engines()
        gc.collect()

        for fname in (
            "backup.sqlite",
            "backup.sqlite-wal",
            "backup.sqlite-shm",
            "skeletons.sqlite",
            "skeletons.sqlite-wal",
            "skeletons.sqlite-shm",
        ):
            try:
                (b_path / fname).unlink(missing_ok=True)
            except OSError:
                pass

        shutil.copy2(cached_db, b_path / "backup.sqlite")
        cached_skel = seed_cache_dir / "skeletons.sqlite"
        if cached_skel.is_file():
            shutil.copy2(cached_skel, b_path / "skeletons.sqlite")

    t.invalidate_backups_index_cache()
    return metrics


def _save_seeded_sqlite_cache(
    seed_cache_dir: Path,
    b_id: str,
    b_path: Path,
    report_metrics: Dict[str, Any],
) -> None:
    """Checkpoints WAL and atomically saves seeded SQLite DBs + metrics into `seed_cache_dir`."""
    close_engine(backup_id=b_id, backup_path=b_path.as_posix(), sync=True, invalidate_cache=False)
    close_all_engines()
    gc.collect()

    src_db = b_path / "backup.sqlite"
    if not src_db.is_file():
        return

    with _SEED_SQLITE_CACHE_LOCK:
        staging_dir = seed_cache_dir.parent / f"{seed_cache_dir.name}.tmp_{os.getpid()}_{threading.get_ident()}"
        shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(src_db, staging_dir / "backup.sqlite")
            src_skel = b_path / "skeletons.sqlite"
            if src_skel.is_file():
                shutil.copy2(src_skel, staging_dir / "skeletons.sqlite")
            (staging_dir / "metrics.json").write_text(
                json.dumps(report_metrics),
                encoding="utf-8",
            )
            (staging_dir / ".seed_complete").write_text("ok", encoding="utf-8")
            shutil.rmtree(seed_cache_dir, ignore_errors=True)
            staging_dir.rename(seed_cache_dir)
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise


def _load_seed_curation(b_path: Path) -> Dict[str, Any]:
    """Loads optional `Info/seed_curation.json` if present."""
    curation_file = resolve_info_file(b_path, "seed_curation.json")
    if not curation_file:
        return {}
    raw = t.load_from_json(curation_file.as_posix())
    return raw if isinstance(raw, dict) else {}


def _populate_skeletons_and_seen_users(
    session,
    backup_id: str,
    backup_path: Path,
    channels: List[ChannelModel],
    character_list: List[Dict[str, Any]],
    *,
    include_skeletons: bool,
    flagged_authors_for_seen: List[Dict[str, Any]],
    now_utc: datetime,
) -> Tuple[int, int]:
    """
    Runs `assign_ids_in_memory(..., seen_users_acc=...)` across `Data/*.json`,
    persists auto-discovered characters, writes `skeletons.sqlite` when enabled,
    and populates `SeenDiscordUserModel`.
    """
    from assign_ids import assign_ids_in_memory
    from fix_bad_messages import build_skeletons_from_messages
    from models.character import Character, CharacterList

    char_objs = [Character.from_dict(d) for d in character_list]
    char_list_obj = CharacterList(char_objs, backup_id=backup_id, base_path=backup_path.as_posix())
    seen_users_acc: Dict[str, Dict[str, Any]] = {}
    skeletons_by_channel: Dict[str, List[MessageSkeletonModel]] = {}
    json_exists_any = False

    for ch in channels:
        if ch.type == "GuildCategory" or not ch.path:
            continue
        f_path = resolve_channel_json_candidate(backup_path.as_posix(), ch.path)
        if f_path is None:
            continue
        json_exists_any = True

        try:
            chan_data = t.load_from_json(f_path.as_posix())
        except Exception as e:
            t.log("debug", f"Skipping unreadable channel JSON '{f_path}': {e}")
            continue

        raw_msgs = chan_data.get("messages", [])
        assign_ids_in_memory(raw_msgs, char_list_obj, seen_users_acc=seen_users_acc)

        max_msg_id = 0
        latest_msg_dt: Optional[datetime] = None
        for m in raw_msgs:
            mid_str = str(m.get("id", "")).strip()
            if mid_str.isdigit():
                mid_int = int(mid_str)
                if mid_int > max_msg_id:
                    max_msg_id = mid_int
            msg_dt = parse_datetime(m.get("timestamp"))
            if msg_dt and (latest_msg_dt is None or msg_dt > latest_msg_dt):
                latest_msg_dt = msg_dt

        if max_msg_id > 0 and not ch.last_message_id:
            ch.last_message_id = str(max_msg_id)
        if latest_msg_dt and not ch.last_synced_at:
            ch.last_synced_at = latest_msg_dt
        if raw_msgs:
            ch.sync_status = "synced"
            if ch.message_count is None:
                ch.message_count = len(raw_msgs)

        if include_skeletons:
            chan_id_str = str(ch.discord_id)
            skeletons_by_channel[chan_id_str] = build_skeletons_from_messages(raw_msgs, chan_id_str)

    # Persist auto-discovered characters from assign_ids_in_memory without mutating Info/character_list.json
    new_chars_count = 0
    for char_id, char_name in char_list_obj._new_characters:
        existing = session.query(CharacterModel).filter(
            CharacterModel.backup_id == str(backup_id),
            CharacterModel.char_id == int(char_id),
        ).first()
        if not existing:
            cm = CharacterModel(
                backup_id=str(backup_id),
                char_id=int(char_id),
                origin="canon",
                activity="active",
            )
            session.add(cm)
            session.flush()
            session.add(CharacterNameModel(
                character_pk=cm.pk,
                name=char_name,
                position=0,
            ))
            new_chars_count += 1

    if include_skeletons and json_exists_any:
        with skeleton_db_session(backup_id=backup_id, backup_path=backup_path.as_posix()) as skel_session:
            for chan_id_str, ch_skels in skeletons_by_channel.items():
                if not chan_id_str.isdigit():
                    continue
                chan_id_int = int(chan_id_str)
                skel_session.query(MessageSkeletonModel).filter(
                    MessageSkeletonModel.channel_discord_id == chan_id_int
                ).delete(synchronize_session=False)
                if ch_skels:
                    skel_session.bulk_save_objects(ch_skels)

    seen_merged: Dict[str, Dict[str, Any]] = dict(seen_users_acc)
    for author_dict in flagged_authors_for_seen:
        raw_aid = str(author_dict.get("id") or "").strip()
        if not raw_aid.isdigit() or int(raw_aid) < TUPPER_ID_MAX or bool(author_dict.get("isBot")):
            continue
        if raw_aid not in seen_merged:
            seen_merged[raw_aid] = {
                "discord_user_id": raw_aid,
                "username": str(author_dict.get("name") or f"User #{raw_aid}"),
                "global_name": None,
                "nickname": str(author_dict["nickname"]) if author_dict.get("nickname") else None,
                "message_count": 1,
                "last_seen_at": now_utc,
            }

    seen_count = 0
    for aid_key, u_info in seen_merged.items():
        session.add(SeenDiscordUserModel(
            backup_id=backup_id,
            discord_user_id=aid_key,
            username=u_info["username"],
            global_name=u_info.get("global_name"),
            nickname=u_info.get("nickname"),
            is_current_member=False,
            message_count=int(u_info.get("message_count") or 0),
            last_seen_at=u_info.get("last_seen_at"),
        ))
        seen_count += 1

    return new_chars_count, seen_count


def _apply_seed_curation_pre_index(
    session,
    backup_id: str,
    seed_curation: Dict[str, Any],
    channel_map: Dict[str, ChannelModel],
    now_utc: datetime,
) -> List[Dict[str, Any]]:
    """Applies pre-curated overrides, manual flagged items, and resolved scene issues before indexing."""
    flagged_authors_for_seen: List[Dict[str, Any]] = []

    for item in seed_curation.get("flagged_overrides", []):
        if not isinstance(item, dict):
            continue
        msg_id = str(item.get("message_id") or "").strip()
        if not msg_id:
            continue
        chan_did = str(item.get("channel_discord_id") or "")
        chan_pk = channel_map[chan_did].pk if chan_did in channel_map else None
        content_val = str(item.get("content") or "")
        author_val = item.get("author") if isinstance(item.get("author"), dict) else {}
        o_aid = int(author_val["id"]) if str(author_val.get("id") or "").isdigit() else None
        o_flags = compute_skeleton_flags(
            {"type": "Default", "content": content_val, "author": author_val},
            author_id=o_aid,
        )
        session.add(FlaggedMessageModel(
            backup_id=backup_id,
            message_id=msg_id,
            channel_pk=chan_pk,
            kind=str(item.get("kind") or FlaggedKind.FAILED_TUPPER.value),
            content=t.format_excerpt(content_val),
            is_excerpt_truncated=bool(item.get("is_excerpt_truncated", False)),
            author=author_val,
            flagged_at=now_utc,
            resolution=str(item.get("resolution") or FlaggedResolution.OVERRIDE.value),
            override_content=content_val,
            override_author=author_val,
            override_flags=o_flags,
            resolved_at=now_utc,
            resolved_note=item.get("resolved_note") or "Seeded from seed_curation.json",
        ))

    for item in seed_curation.get("manual_flagged", []):
        if not isinstance(item, dict):
            continue
        msg_id = str(item.get("message_id") or "").strip()
        if not msg_id:
            continue
        chan_did = str(item.get("channel_discord_id") or "")
        chan_pk = channel_map[chan_did].pk if chan_did in channel_map else None
        author_val = item.get("author") if isinstance(item.get("author"), dict) else {}
        if author_val:
            flagged_authors_for_seen.append(author_val)
        res = item.get("resolution")
        session.add(FlaggedMessageModel(
            backup_id=backup_id,
            message_id=msg_id,
            channel_pk=chan_pk,
            kind=str(item.get("kind") or FlaggedKind.MANUAL.value),
            content=str(item.get("content") or ""),
            is_excerpt_truncated=bool(item.get("is_excerpt_truncated", False)),
            author=author_val,
            flagged_at=now_utc,
            resolution=res,
            resolved_at=now_utc if res else None,
            resolved_note=item.get("resolved_note"),
        ))

    for iss in seed_curation.get("scene_issues", []):
        if not isinstance(iss, dict) or not iss.get("resolution"):
            continue
        session.add(SceneIssueModel(
            backup_id=backup_id,
            scene_pk=None,
            next_scene_pk=None,
            kind=str(iss.get("kind") or "auto_split"),
            reason=str(iss.get("reason") or "separate_roster"),
            candidate_message_id=iss.get("candidate_message_id"),
            candidate_index=iss.get("candidate_index"),
            candidate_excerpt=iss.get("candidate_excerpt"),
            previous_chars=iss.get("previous_chars"),
            next_chars=iss.get("next_chars"),
            created_at=now_utc,
            resolved_at=now_utc,
            resolved_note=iss.get("resolved_note"),
            resolution=str(iss["resolution"]),
        ))

    return flagged_authors_for_seen


def _apply_seed_curation_post_index(
    session,
    backup_id: str,
    seed_curation: Dict[str, Any],
    channel_map: Dict[str, ChannelModel],
    now_utc: datetime,
) -> None:
    """Inserts unresolved manual scene issues linked to their indexed SceneModel rows."""
    for iss in seed_curation.get("scene_issues", []):
        if not isinstance(iss, dict) or iss.get("resolution"):
            continue
        chan_did = str(iss.get("channel_discord_id") or "")
        chan_pk = channel_map[chan_did].pk if chan_did in channel_map else None
        scene_pk = None
        next_scene_pk = None
        if chan_pk is not None and iss.get("scene_start_message_id"):
            sc = session.query(SceneModel).filter(
                SceneModel.backup_id == backup_id,
                SceneModel.channel_pk == chan_pk,
                SceneModel.start_message_id == str(iss["scene_start_message_id"]),
            ).first()
            if sc is not None:
                scene_pk = sc.pk
        if chan_pk is not None and iss.get("next_scene_start_message_id"):
            nsc = session.query(SceneModel).filter(
                SceneModel.backup_id == backup_id,
                SceneModel.channel_pk == chan_pk,
                SceneModel.start_message_id == str(iss["next_scene_start_message_id"]),
            ).first()
            if nsc is not None:
                next_scene_pk = nsc.pk
        session.add(SceneIssueModel(
            backup_id=backup_id,
            scene_pk=scene_pk,
            next_scene_pk=next_scene_pk,
            kind=str(iss.get("kind") or "soft_boundary"),
            reason=str(iss.get("reason") or "manual"),
            candidate_message_id=iss.get("candidate_message_id"),
            candidate_index=iss.get("candidate_index"),
            candidate_excerpt=iss.get("candidate_excerpt"),
            previous_chars=iss.get("previous_chars"),
            next_chars=iss.get("next_chars"),
            created_at=now_utc,
            resolved_at=None,
            resolved_note=iss.get("resolved_note"),
            resolution=None,
        ))


def _run_fix_bad_messages_for_seed(
    backup_id: str,
    backup_path: Path,
    raw_cfg: Dict[str, Any],
    channel_map: Dict[str, ChannelModel],
) -> None:
    """Runs natural `collect_channel_flagged_messages` scan when `include_scenes=False`."""
    from db import curation_service
    from fix_bad_messages import collect_channel_flagged_messages

    admin_cfg = raw_cfg.get("admin") or {}
    event_targets = expand_category_names(admin_cfg.get("eventCategories") or []) | {"events_category"}
    chatroom_targets = expand_category_names(admin_cfg.get("chatroomCategories") or [])
    cat_by_pk = {ch.pk: ch for ch in channel_map.values() if ch.type == "GuildCategory"}
    chan_by_pk = {ch.pk: ch for ch in channel_map.values() if ch.type != "GuildCategory"}

    preserved_msg_ids = curation_service.get_preserved_flagged_message_ids(backup_id, backup_path.as_posix())
    all_flagged: List[Dict[str, Any]] = []

    for ch in channel_map.values():
        if ch.type == "GuildCategory" or not ch.path:
            continue
        parent = cat_by_pk.get(ch.parent_pk)
        if parent is None and ch.parent_pk in chan_by_pk:
            parent = cat_by_pk.get(chan_by_pk[ch.parent_pk].parent_pk)
        cat_did = str(parent.discord_id) if parent else ""
        cat_name = str(parent.name) if parent else ""
        if category_matches(cat_did, cat_name, chatroom_targets) or category_matches(cat_did, cat_name, event_targets):
            continue
        f_path = resolve_channel_json_candidate(backup_path.as_posix(), ch.path)
        if f_path is None:
            continue
        raw_msgs = (t.load_from_json(f_path.as_posix()) or {}).get("messages", [])
        all_flagged.extend(
            collect_channel_flagged_messages(
                raw_messages=raw_msgs,
                channel_id=str(ch.discord_id),
                scenes=[],
                preserved_msg_ids=preserved_msg_ids,
            )
        )

    curation_service.save_flagged_messages(
        backup_id=backup_id,
        base_path=backup_path.as_posix(),
        flagged_items=all_flagged,
        debug_files=False,
    )


def seed_test_backup(
    backup_id: str = TEST_BACKUP_ID,
    backup_path: Optional[str] = None,
    backup: Optional[Dict[str, Any]] = None,
    storage_mode: Optional[str] = None,
    include_scenes: bool = True,
    include_skeletons: bool = True,
    skip_snapshots: bool = True,
    data_root: Optional[Union[str, Path]] = None,
) -> Dict[str, Any]:
    """
    Directly seeds a Schema v8 backup.sqlite + skeletons.sqlite + seen_discord_users + scenes
    for the target backup directory from Info/*.json, Data/*.json, and backup_config.json fixtures.
    """
    resolved_root = _resolve_data_root(data_root)
    if backup is None:
        backup = next((b for b in t.get_backups_index() if str(b["backup_id"]) == str(backup_id)), None)
        if (
            not backup
            and str(backup_id) == TEST_BACKUP_ID
            and (resolved_root / "Backups" / TEST_BACKUP_NAME).exists()
        ):
            backup = {
                "backup_id": TEST_BACKUP_ID,
                "backup_name": TEST_BACKUP_NAME,
                "server_id": TEST_SERVER_ID,
                "server_name": TEST_SERVER_NAME,
                "path": f"Backups/{TEST_BACKUP_NAME}",
            }
        if not backup and not backup_path:
            raise exc.BackupError(f"Backup ID '{backup_id}' not found in index")

    b_id = str(backup_id)
    b_name = str((backup or {}).get("backup_name") or f"Backup {b_id}")
    if backup_path is None:
        backup_path = (resolved_root / backup["path"]).as_posix()
    b_path = Path(backup_path)

    info_file = resolve_info_file(b_path, "backup_info.json")
    if not info_file:
        raise exc.MigrationError(f"Missing backup_info.json in {b_path / 'Info'}")

    backup_info = t.load_from_json(info_file.as_posix())
    char_file = resolve_info_file(b_path, "character_list.json")
    character_list = t.load_from_json(char_file.as_posix()) if char_file else []

    seed_curation = _load_seed_curation(b_path)

    # Legacy Info/*.json fallbacks kept only for seed_v5_test_backup() / pre-curation fixture compatibility
    fixed_file = resolve_info_file(b_path, "fixed_messages.json")
    fixed_messages = t.load_from_json(fixed_file.as_posix()) if fixed_file else {}
    bad_file = resolve_info_file(b_path, "bad_messages.json")
    bad_messages = t.load_from_json(bad_file.as_posix()) if bad_file else {}
    bad_end_file = resolve_info_file(b_path, "bad_end_messages.json")
    bad_end_messages = t.load_from_json(bad_end_file.as_posix()) if bad_end_file else {}
    has_legacy_curated = bool(fixed_file or bad_file or bad_end_file) and not bool(seed_curation)

    cfg_file = (b_path / "backup_config.json") if (b_path / "backup_config.json").is_file() else resolve_info_file(b_path, "backup_config.json")
    raw_cfg = t.load_from_json(cfg_file.as_posix()) if cfg_file else {}
    if not isinstance(raw_cfg, dict):
        raw_cfg = {}

    resolved_mode = storage_mode or (
        StorageMode.FULL.value if (b_path / "Data").is_dir() else StorageMode.BACKUPLESS.value
    )
    server_id = str((backup or {}).get("server_id") or backup_info.get("id") or "")
    server_name = str((backup or {}).get("server_name") or backup_info.get("name") or "")
    backup_path_field = str((backup or {}).get("path") or "")

    seed_cache_dir: Optional[Path] = None
    if skip_snapshots:
        import tempfile

        seed_key = _compute_seed_cache_key(
            b_id=b_id,
            b_name=b_name,
            server_id=server_id,
            server_name=server_name,
            backup_path_field=backup_path_field,
            resolved_mode=resolved_mode,
            include_scenes=include_scenes,
            include_skeletons=include_skeletons,
            b_path=b_path,
        )
        seed_cache_dir = Path(tempfile.gettempdir()) / "socrates_seed_sqlite_cache" / f"seed_{seed_key}"
        cached_metrics = _try_restore_seeded_sqlite_cache(seed_cache_dir, b_id, b_path)
        if cached_metrics is not None:
            return cached_metrics

    close_engine(backup_id=b_id, backup_path=b_path.as_posix(), sync=False, invalidate_cache=True)
    close_all_engines()
    engine = get_engine(backup_id=b_id, backup_path=b_path.as_posix())
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)

    report_metrics: Dict[str, Any] = {
        "backup_id": b_id,
        "backup_name": b_name,
        "categories_count": 0,
        "channels_count": 0,
        "threads_count": 0,
        "writers_count": 0,
        "writer_aliases_count": 0,
        "character_groups_count": 0,
        "characters_count": 0,
        "tuppers_count": 0,
        "scenes_count": 0,
        "sessions_count": 0,
        "events_count": 0,
        "scene_issues_count": 0,
        "flagged_messages_count": 0,
        "seen_discord_users_count": 0,
    }

    now_utc = datetime.now(timezone.utc)
    writer_links = seed_curation.get("writer_discord_links") if isinstance(seed_curation.get("writer_discord_links"), dict) else {}

    with db_session(backup_id=b_id, backup_path=b_path.as_posix()) as session:
        session.add(SchemaVersionModel(
            version=CURRENT_SCHEMA_VERSION,
            applied_at=now_utc,
            description=f"Seeded Schema v{CURRENT_SCHEMA_VERSION} test backup",
        ))

        created_at = parse_datetime(backup_info.get("updated_at") or backup_info.get("exported_at")) or now_utc
        server_id = str((backup or {}).get("server_id") or backup_info.get("id") or "")
        server_name = str((backup or {}).get("server_name") or backup_info.get("name") or "")

        backup_model = BackupModel(
            backup_id=b_id,
            backup_name=b_name,
            server_id=server_id,
            server_name=server_name,
            path=str((backup or {}).get("path") or "") or None,
            created_at=created_at,
            last_synced_at=created_at,
            storage_mode=resolved_mode,
            sync_status=SyncStatus.IDLE.value,
        )
        session.add(backup_model)
        session.flush()

        channel_map = migrate_channels(session, b_id, backup_info.get("categories", []))
        name_to_id_map = build_category_name_to_id_map(channel_map.values())
        populate_config_models_from_dict(
            session,
            backup_model,
            raw_cfg,
            name_to_id_map=name_to_id_map,
        )
        if storage_mode is not None:
            backup_model.storage_mode = resolved_mode
        if backup is not None and backup.get("backup_name"):
            backup_model.backup_name = b_name
        report_metrics["categories_count"] = sum(1 for ch in channel_map.values() if ch.type == "GuildCategory")
        report_metrics["channels_count"] = sum(
            1 for ch in channel_map.values() if ch.type not in ("GuildCategory", "GuildPublicThread")
        )
        report_metrics["threads_count"] = sum(1 for ch in channel_map.values() if ch.type == "GuildPublicThread")
        non_cat_channels = [ch for ch in channel_map.values() if ch.type != "GuildCategory"]
        backup_model.channels_total = len(non_cat_channels)
        backup_model.channels_done = len(non_cat_channels)

        _, _, char_counts = _seed_writers_and_characters(session, b_id, character_list, writer_links=writer_links)
        report_metrics.update(char_counts)

        flagged_authors_for_seen = _apply_seed_curation_pre_index(
            session, b_id, seed_curation, channel_map, now_utc
        )

        # Legacy fallback for seed_v5_test_backup() / pre-curation fixtures when explicitly present
        if isinstance(fixed_messages, dict):
            for msg_id, data in fixed_messages.items():
                content_val = data.get("content", "")
                author_val = data.get("author", {})
                o_aid = int(author_val["id"]) if isinstance(author_val, dict) and str(author_val.get("id") or "").isdigit() else None
                o_flags = compute_skeleton_flags({"type": "Default", "content": content_val, "author": author_val}, author_id=o_aid)
                session.add(FlaggedMessageModel(
                    backup_id=b_id,
                    message_id=str(msg_id),
                    channel_pk=None,
                    kind=FlaggedKind.FAILED_TUPPER.value,
                    content=content_val,
                    is_excerpt_truncated=False,
                    author=author_val,
                    flagged_at=now_utc,
                    resolution=FlaggedResolution.OVERRIDE.value,
                    override_content=content_val,
                    override_author=author_val,
                    override_flags=o_flags,
                    resolved_at=now_utc,
                    resolved_note="Seeded from fixed_messages.json",
                ))

        for src_dict, fkind in (
            (bad_messages, FlaggedKind.FAILED_TUPPER.value),
            (bad_end_messages, FlaggedKind.OOC_BOUNDARY.value),
        ):
            if isinstance(src_dict, dict):
                for msg_id, data in src_dict.items():
                    link = data.get("link", "")
                    resolved_chan_pk = None
                    if link and "/channels/" in link:
                        parts = link.split("/")
                        if len(parts) >= 2 and parts[-2] in channel_map:
                            resolved_chan_pk = channel_map[parts[-2]].pk
                    author_val = data.get("author", {})
                    if isinstance(author_val, dict):
                        flagged_authors_for_seen.append(author_val)
                    session.add(FlaggedMessageModel(
                        backup_id=b_id,
                        message_id=str(msg_id),
                        channel_pk=resolved_chan_pk,
                        kind=fkind,
                        content=data.get("content", ""),
                        is_excerpt_truncated=False,
                        author=author_val,
                        flagged_at=now_utc,
                    ))

        new_chars_count, seen_count = _populate_skeletons_and_seen_users(
            session=session,
            backup_id=b_id,
            backup_path=b_path,
            channels=list(channel_map.values()),
            character_list=character_list,
            include_skeletons=include_skeletons,
            flagged_authors_for_seen=flagged_authors_for_seen,
            now_utc=now_utc,
        )
        report_metrics["characters_count"] += new_chars_count
        report_metrics["seen_discord_users_count"] = seen_count

    t.invalidate_backups_index_cache()

    if (b_path / "Data").is_dir():
        if include_scenes:
            from models.backup_context import BackupContext
            from index_scenes import index_scenes

            ctx = BackupContext.create(backup_id=b_id, backup_path=b_path.as_posix())
            with BackupContext.activate(context=ctx):
                index_scenes(
                    backup_id=b_id,
                    backup_path=b_path.as_posix(),
                    rescan_json=not has_legacy_curated,
                )
        elif not has_legacy_curated:
            with db_session(backup_id=b_id, backup_path=b_path.as_posix()) as session:
                chans = session.query(ChannelModel).filter(ChannelModel.backup_id == b_id).all()
                ch_map_live = {str(ch.discord_id): ch for ch in chans}
                _run_fix_bad_messages_for_seed(b_id, b_path, raw_cfg, ch_map_live)

        with db_session(backup_id=b_id, backup_path=b_path.as_posix()) as session:
            if include_scenes and seed_curation:
                chans = session.query(ChannelModel).filter(ChannelModel.backup_id == b_id).all()
                ch_map_live = {str(ch.discord_id): ch for ch in chans}
                _apply_seed_curation_post_index(session, b_id, seed_curation, ch_map_live, now_utc)
                session.flush()

            report_metrics["characters_count"] = session.query(CharacterModel).filter(
                CharacterModel.backup_id == b_id,
                CharacterModel.parent_pk.is_(None),
            ).count()
            report_metrics["tuppers_count"] = session.query(CharacterModel).filter(
                CharacterModel.backup_id == b_id,
                CharacterModel.parent_pk.isnot(None),
            ).count()
            report_metrics["scenes_count"] = session.query(SceneModel).filter(
                SceneModel.backup_id == b_id,
                SceneModel.kind == SceneKind.SCENE.value,
            ).count()
            report_metrics["sessions_count"] = session.query(SceneModel).filter(
                SceneModel.backup_id == b_id,
                SceneModel.kind == SceneKind.SESSION.value,
            ).count()
            report_metrics["events_count"] = session.query(EventModel).filter(
                EventModel.backup_id == b_id,
            ).count()
            report_metrics["scene_issues_count"] = session.query(SceneIssueModel).filter(
                SceneIssueModel.backup_id == b_id,
            ).count()
            report_metrics["flagged_messages_count"] = session.query(FlaggedMessageModel).filter(
                FlaggedMessageModel.backup_id == b_id,
            ).count()

    if not skip_snapshots:
        with db_session(backup_id=b_id, backup_path=b_path.as_posix()) as session:
            export_backup_info_snapshot(session, b_id)
            export_character_list_snapshot(session, b_id)

    if is_sqlite_tmp_cache_enabled():
        sync_dirty_sqlite_dbs(force=True)

    if seed_cache_dir is not None:
        _save_seeded_sqlite_cache(seed_cache_dir, b_id, b_path, report_metrics)

    t.invalidate_backups_index_cache()
    return report_metrics
