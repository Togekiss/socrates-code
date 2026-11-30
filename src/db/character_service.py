import json
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from sqlalchemy import or_, and_, func
from sqlalchemy.orm import joinedload, selectinload

from db.session import db_session, require_db, init_db, has_skeleton_db, skeleton_db_session
from db.models import (
    BackupModel,
    CharacterModel,
    CharacterNameModel,
    CharacterGroupModel,
    GroupNameModel,
    WriterModel,
    WriterAliasModel,
    SceneParticipantModel,
    SceneModel,
    SceneIssueModel,
    FlaggedMessageModel,
    ChannelModel,
)
from db.skeleton_models import MessageSkeletonModel, TUPPER_ID_MAX
from db.serializers import build_character_list_dict
from db.snapshots import export_character_list_snapshot
from utils import exceptions as exc
from utils import tricks as t


def _require_valid_db(backup_id: str, base_path: str) -> None:
    """Ensures a backup database exists and matches CURRENT_SCHEMA_VERSION."""
    require_db(backup_path=base_path, backup_id=backup_id)
    init_db(engine_or_backup_id=backup_id, backup_path=base_path)


def get_character_activity_stats(
    session: Any, backup_id: str
) -> Tuple[Dict[int, Dict[str, Any]], Dict[int, Dict[str, Any]]]:
    """
    Computes activity statistics for all characters in a backup:
    - scene_count: number of distinct scenes/sessions/events participated in
    - last_active_at: ISO string of latest participation timestamp
    - last_channel_name: name of the ChannelModel from the character's most recent scene participation
    Returns a tuple of (stats_by_char_pk, stats_by_char_id).
    """
    stats_by_pk: Dict[int, Dict[str, Any]] = {}
    stats_by_id: Dict[int, Dict[str, Any]] = {}
    try:
        active_ts = func.coalesce(SceneParticipantModel.last_at, SceneModel.end_at)
        subq = (
            session.query(
                SceneParticipantModel.character_pk.label("char_pk"),
                CharacterModel.char_id.label("char_id"),
                active_ts.label("active_at"),
                ChannelModel.name.label("channel_name"),
                func.count(SceneParticipantModel.scene_pk).over(
                    partition_by=SceneParticipantModel.character_pk
                ).label("scene_count"),
                func.row_number().over(
                    partition_by=SceneParticipantModel.character_pk,
                    order_by=(active_ts.desc(), SceneModel.pk.desc())
                ).label("rn")
            )
            .join(CharacterModel, SceneParticipantModel.character_pk == CharacterModel.pk)
            .join(SceneModel, SceneParticipantModel.scene_pk == SceneModel.pk)
            .join(ChannelModel, SceneModel.channel_pk == ChannelModel.pk)
            .filter(SceneModel.backup_id == str(backup_id))
            .subquery()
        )
        rows = (
            session.query(
                subq.c.char_pk,
                subq.c.char_id,
                subq.c.scene_count,
                subq.c.active_at,
                subq.c.channel_name,
            )
            .filter(subq.c.rn == 1)
            .all()
        )
        for r in rows:
            iso_str = r.active_at.isoformat() if hasattr(r.active_at, "isoformat") else (str(r.active_at) if r.active_at else None)
            item = {
                "scene_count": int(r.scene_count) if r.scene_count else 0,
                "last_active_at": iso_str,
                "last_channel_name": str(r.channel_name) if r.channel_name else None,
            }
            stats_by_pk[r.char_pk] = item
            stats_by_id[r.char_id] = item
    except Exception as e:
        t.log("debug", f"Could not load character activity stats for {backup_id}: {e}")

    return stats_by_pk, stats_by_id


def get_character_count(backup_id: str, base_path: str) -> int:
    """Returns the total number of top-level characters in SQLite."""
    _require_valid_db(backup_id, base_path)
    with db_session(backup_id=backup_id, backup_path=base_path) as session:
        return session.query(func.count(CharacterModel.pk)).filter(
            CharacterModel.backup_id == str(backup_id),
            CharacterModel.parent_pk.is_(None)
        ).scalar() or 0


def get_writer_count(backup_id: str, base_path: str) -> int:
    """Returns the total number of writers in SQLite."""
    _require_valid_db(backup_id, base_path)
    with db_session(backup_id=backup_id, backup_path=base_path) as session:
        return session.query(func.count(WriterModel.pk)).filter(
            WriterModel.backup_id == str(backup_id)
        ).scalar() or 0


def get_characters(
    backup_id: str,
    base_path: str,
    format_type: str = "legacy",
    by_writer_name: Optional[str] = None,
    by_writer_id: Optional[int] = None,
) -> Any:
    """
    Retrieves characters for a backup directly from SQLite.
    If format_type == 'legacy', returns hierarchical list matching character_list.json.
    If format_type == 'normalized', returns { writers, groups, characters }.
    Supports optional filtering by writer ID or writer name / alias.
    """
    _require_valid_db(backup_id, base_path)
    with db_session(backup_id=backup_id, backup_path=base_path) as session:
        target_writer_pk = None
        if by_writer_id is not None:
            w_obj = session.query(WriterModel.pk).filter(
                WriterModel.backup_id == str(backup_id),
                WriterModel.pk == by_writer_id
            ).first()
            if not w_obj:
                return [] if format_type == "legacy" else {"writers": [], "groups": [], "characters": []}
            target_writer_pk = w_obj[0]
        elif by_writer_name is not None and by_writer_name.strip():
            w_name = by_writer_name.strip().lower()
            w_obj = session.query(WriterModel.pk).outerjoin(WriterAliasModel).filter(
                WriterModel.backup_id == str(backup_id),
                or_(
                    func.lower(WriterModel.display_name) == w_name,
                    func.lower(WriterAliasModel.alias) == w_name
                )
            ).first()
            if not w_obj:
                return [] if format_type == "legacy" else {"writers": [], "groups": [], "characters": []}
            target_writer_pk = w_obj[0]

        stats_by_pk, stats_by_id = get_character_activity_stats(session, backup_id)

        if format_type in ("normalized", "db"):
            data = build_character_list_dict(session, backup_id)
            for c_entry in data.get("characters", []):
                cid = c_entry.get("char_id")
                st = stats_by_id.get(cid, {"scene_count": 0, "last_active_at": None, "last_channel_name": None})
                c_entry["scene_count"] = st["scene_count"]
                c_entry["last_active_at"] = st["last_active_at"]
                c_entry["last_channel_name"] = st["last_channel_name"]
                for tup in c_entry.get("tuppers", []):
                    t_cid = tup.get("char_id")
                    t_st = stats_by_id.get(t_cid, {"scene_count": 0, "last_active_at": None, "last_channel_name": None})
                    tup["scene_count"] = t_st["scene_count"]
                    tup["last_active_at"] = t_st["last_active_at"]
                    tup["last_channel_name"] = t_st["last_channel_name"]
            if target_writer_pk is not None:
                data["characters"] = [c for c in data.get("characters", []) if c.get("writer_id") == target_writer_pk]
            return data

        query = (
            session.query(CharacterModel)
            .options(
                selectinload(CharacterModel.names),
                joinedload(CharacterModel.writer).selectinload(WriterModel.aliases),
                selectinload(CharacterModel.children).selectinload(CharacterModel.names),
                selectinload(CharacterModel.children).joinedload(CharacterModel.writer).selectinload(WriterModel.aliases),
            )
            .filter(
                CharacterModel.backup_id == str(backup_id),
                CharacterModel.parent_pk.is_(None)
            )
        )

        if target_writer_pk is not None:
            child_pks = session.query(CharacterModel.parent_pk).filter(
                CharacterModel.backup_id == str(backup_id),
                CharacterModel.parent_pk.isnot(None),
                CharacterModel.writer_pk == target_writer_pk
            )
            query = query.filter(
                or_(
                    CharacterModel.writer_pk == target_writer_pk,
                    CharacterModel.pk.in_(child_pks)
                )
            )

        top_characters = query.order_by(CharacterModel.char_id).all()

        results = []
        for c in top_characters:
            names = [n.name for n in sorted(c.names, key=lambda x: x.position)]
            writer_list = []
            if c.writer:
                writer_list.append(c.writer.display_name)
                for a in c.writer.aliases:
                    if a.alias not in writer_list:
                        writer_list.append(a.alias)

            tags = []
            if c.origin: tags.append(c.origin)
            if c.activity: tags.append(c.activity)
            if c.version_type: tags.append(c.version_type)
            if c.group_pk: tags.append("has_other_writers")

            other_versions = []
            for child in sorted(c.children, key=lambda ch: ch.char_id):
                child_names = [n.name for n in sorted(child.names, key=lambda x: x.position)]
                child_writer = []
                if child.writer:
                    child_writer.append(child.writer.display_name)
                    for a in child.writer.aliases:
                        if a.alias not in child_writer:
                            child_writer.append(a.alias)

                child_tags = []
                if child.origin: child_tags.append(child.origin)
                if child.activity: child_tags.append(child.activity)
                if child.version_type: child_tags.append(child.version_type)

                child_st = stats_by_pk.get(child.pk, {"scene_count": 0, "last_active_at": None, "last_channel_name": None})
                other_versions.append({
                    "id": child.char_id,
                    "names": child_names,
                    "writer": child_writer,
                    "writer_id": child.writer_pk,
                    "tags": child_tags,
                    "other_versions": [],
                    "scene_count": child_st["scene_count"],
                    "last_active_at": child_st["last_active_at"],
                    "last_channel_name": child_st["last_channel_name"],
                })

            c_st = stats_by_pk.get(c.pk, {"scene_count": 0, "last_active_at": None, "last_channel_name": None})
            results.append({
                "id": c.char_id,
                "names": names,
                "writer": writer_list,
                "writer_id": c.writer_pk,
                "tags": tags,
                "other_versions": other_versions,
                "scene_count": c_st["scene_count"],
                "last_active_at": c_st["last_active_at"],
                "last_channel_name": c_st["last_channel_name"],
            })

        return results


def _collect_character_family_pks(
    char: CharacterModel,
    include_alter_egos: bool = True,
    include_familiars: bool = True,
    include_npcs: bool = True,
) -> Set[int]:
    """Collects a character's PK plus allowed child version PKs."""
    family_pks: Set[int] = {char.pk}
    for child in char.children:
        vt = child.version_type
        if include_alter_egos and vt == "alter_ego":
            family_pks.add(child.pk)
        elif include_familiars and vt == "familiar":
            family_pks.add(child.pk)
        elif include_npcs and vt == "npc":
            family_pks.add(child.pk)
    return family_pks


def resolve_character_filter_clusters(
    session: Any,
    backup_id: str,
    character_ids: Optional[List[int]] = None,
    character_group_ids: Optional[List[int]] = None,
    include_alter_egos: bool = False,
    include_familiars: bool = False,
    include_npcs: bool = False,
) -> Optional[List[Set[int]]]:
    """
    Resolves selected character IDs and character group PKs into participant PK clusters.
    Each individual character forms one cluster (char + allowed versions), and each group
    forms one cluster containing all of its members (plus their allowed versions).
    Returns None if no character or group filters were provided.
    """
    cid_list = list(character_ids) if character_ids and isinstance(character_ids, (list, tuple, set)) else []
    gid_list = list(character_group_ids) if character_group_ids and isinstance(character_group_ids, (list, tuple, set)) else []
    if not cid_list and not gid_list:
        return None

    resolved_clusters: List[Set[int]] = []

    if cid_list:
        fetched_chars = (
            session.query(CharacterModel)
            .options(selectinload(CharacterModel.children))
            .filter(
                CharacterModel.backup_id == str(backup_id),
                CharacterModel.char_id.in_(cid_list),
            )
            .all()
        )
        chars_by_cid = {c.char_id: c for c in fetched_chars}
        for cid in cid_list:
            char = chars_by_cid.get(cid)
            if char:
                resolved_clusters.append(
                    _collect_character_family_pks(
                        char,
                        include_alter_egos=include_alter_egos,
                        include_familiars=include_familiars,
                        include_npcs=include_npcs,
                    )
                )
            else:
                resolved_clusters.append(set())

    if gid_list:
        fetched_groups = (
            session.query(CharacterGroupModel)
            .options(
                selectinload(CharacterGroupModel.characters).selectinload(CharacterModel.children)
            )
            .filter(
                CharacterGroupModel.backup_id == str(backup_id),
                CharacterGroupModel.pk.in_(gid_list),
            )
            .all()
        )
        groups_by_pk = {g.pk: g for g in fetched_groups}
        for gid in gid_list:
            group = groups_by_pk.get(gid)
            group_pks: Set[int] = set()
            if group:
                for member in group.characters:
                    group_pks.update(
                        _collect_character_family_pks(
                            member,
                            include_alter_egos=include_alter_egos,
                            include_familiars=include_familiars,
                            include_npcs=include_npcs,
                        )
                    )
            resolved_clusters.append(group_pks)

    return resolved_clusters


def save_new_characters(
    backup_id: str,
    base_path: str,
    new_characters: List[Tuple[int, str]],
    write_snapshot: bool = True
) -> None:
    """Batch-inserts newly discovered characters/Tuppers into SQLite."""
    if not new_characters:
        return
    _require_valid_db(backup_id, base_path)

    with db_session(backup_id=backup_id, backup_path=base_path) as session:
        for char_id, name in new_characters:
            existing = session.query(CharacterModel).filter(
                CharacterModel.backup_id == str(backup_id),
                CharacterModel.char_id == char_id
            ).first()
            if not existing:
                char_model = CharacterModel(
                    backup_id=str(backup_id),
                    char_id=char_id,
                    origin="canon",
                    activity="active",
                )
                session.add(char_model)
                session.flush()

                session.add(CharacterNameModel(
                    character_pk=char_model.pk,
                    name=name,
                    position=0
                ))
            else:
                # Add name if not already attached
                name_exists = any(n.name == name for n in existing.names)
                if not name_exists:
                    session.add(CharacterNameModel(
                        character_pk=existing.pk,
                        name=name,
                        position=len(existing.names)
                    ))
        session.flush()

        if write_snapshot:
            export_character_list_snapshot(session, backup_id, write_to_disk=True)


def get_character_family_ids(
    backup_id: str,
    base_path: str,
    name: str,
    include_all_writers: bool = False,
    include_alter_egos: bool = True,
    include_familiars: bool = True,
    include_npcs: bool = True
) -> List[int]:
    """
    Resolves the unique char_ids for all versions/family members of a character with the given name.
    """
    _require_valid_db(backup_id, base_path)
    target_name = name.strip().lower()
    matched_ids: List[int] = []

    with db_session(backup_id=backup_id, backup_path=base_path) as session:
        all_chars = (
            session.query(CharacterModel)
            .options(
                selectinload(CharacterModel.names),
                selectinload(CharacterModel.children),
                joinedload(CharacterModel.group).selectinload(CharacterGroupModel.characters),
            )
            .filter(CharacterModel.backup_id == str(backup_id))
            .all()
        )

        groups = (
            session.query(CharacterGroupModel)
            .options(
                selectinload(CharacterGroupModel.names),
                selectinload(CharacterGroupModel.characters),
            )
            .filter(CharacterGroupModel.backup_id == str(backup_id))
            .all()
        )

        matching_groups = []
        for g in groups:
            for gn in g.names:
                if gn.name.strip().lower() == target_name:
                    matching_groups.append(g)
                    break

        if include_all_writers:
            for g in matching_groups:
                for c in g.characters:
                    matched_ids.append(c.char_id)

        for char in all_chars:
            names = [n.name.strip().lower() for n in char.names]
            if target_name in names:
                if char.parent_pk is not None:
                    matched_ids.append(char.char_id)
                else:
                    matched_ids.append(char.char_id)
                    for child in char.children:
                        v_type = child.version_type
                        if include_alter_egos and v_type == "alter_ego":
                            matched_ids.append(child.char_id)
                        elif include_familiars and v_type == "familiar":
                            matched_ids.append(child.char_id)
                        elif include_npcs and v_type == "npc":
                            matched_ids.append(child.char_id)
                    if include_all_writers and char.group_pk is not None and char.group:
                        for sibling in char.group.characters:
                            matched_ids.append(sibling.char_id)

    seen = set()
    result = []
    for cid in matched_ids:
        if cid not in seen:
            seen.add(cid)
            result.append(cid)
    return result


def merge_characters(backup_id: str, base_path: str, source_id: int, target_id: int) -> None:
    """Merges source character into target character, re-linking scenes and children."""
    _require_valid_db(backup_id, base_path)
    with db_session(backup_id=backup_id, backup_path=base_path) as session:
        source = session.query(CharacterModel).filter(
            CharacterModel.backup_id == str(backup_id),
            CharacterModel.char_id == source_id
        ).first()
        target = session.query(CharacterModel).filter(
            CharacterModel.backup_id == str(backup_id),
            CharacterModel.char_id == target_id
        ).first()

        if not source or not target:
            raise ValueError(f"Source ({source_id}) or target ({target_id}) character not found.")

        # Merge names
        target_name_set = {n.name for n in target.names}
        for n in source.names:
            if n.name not in target_name_set:
                session.add(CharacterNameModel(
                    character_pk=target.pk,
                    name=n.name,
                    position=len(target.names)
                ))
                target_name_set.add(n.name)

        # Inherit writer if target has none
        if not target.writer_pk and source.writer_pk:
            target.writer_pk = source.writer_pk

        # Re-point children of source to target
        for child in source.children:
            child.parent_pk = target.pk

        # Re-point scene participations
        source_participations = session.query(SceneParticipantModel).filter(
            SceneParticipantModel.character_pk == source.pk
        ).all()

        for sp in source_participations:
            target_in_scene = session.query(SceneParticipantModel).filter(
                SceneParticipantModel.scene_pk == sp.scene_pk,
                SceneParticipantModel.character_pk == target.pk
            ).first()

            if target_in_scene:
                session.delete(sp)
            else:
                sp.character_pk = target.pk

        # Delete source character
        session.delete(source)
        session.flush()

        # Export updated snapshot
        export_character_list_snapshot(session, backup_id, write_to_disk=True)


def nest_character(backup_id: str, base_path: str, child_id: int, parent_id: int, version_type: str = "npc") -> None:
    """Nests child character under parent character."""
    _require_valid_db(backup_id, base_path)
    with db_session(backup_id=backup_id, backup_path=base_path) as session:
        child = session.query(CharacterModel).filter(
            CharacterModel.backup_id == str(backup_id),
            CharacterModel.char_id == child_id
        ).first()
        parent = session.query(CharacterModel).filter(
            CharacterModel.backup_id == str(backup_id),
            CharacterModel.char_id == parent_id
        ).first()

        if not child or not parent:
            raise ValueError("Child or parent character not found")
        if parent.parent_pk is not None:
            raise ValueError("Cannot nest under a character that is already nested (max 1 level depth)")
        if child.children:
            raise ValueError("Cannot nest a character that has its own children")

        child.parent_pk = parent.pk
        child.version_type = version_type
        child.group_pk = None
        session.flush()

        export_character_list_snapshot(session, backup_id, write_to_disk=True)


def unnest_character(backup_id: str, base_path: str, char_id: int) -> None:
    """Moves nested character to the root level."""
    _require_valid_db(backup_id, base_path)
    with db_session(backup_id=backup_id, backup_path=base_path) as session:
        child = session.query(CharacterModel).filter(
            CharacterModel.backup_id == str(backup_id),
            CharacterModel.char_id == char_id
        ).first()

        if not child:
            raise ValueError("Character not found")
        if child.parent_pk is None:
            raise ValueError("Character is already at root level")

        child.parent_pk = None
        child.version_type = None
        session.flush()

        export_character_list_snapshot(session, backup_id, write_to_disk=True)


def update_character(
    backup_id: str,
    base_path: str,
    char_id: int,
    names: Optional[List[str]] = None,
    tags: Optional[List[str]] = None,
    writer: Optional[List[str]] = None,
    writer_id: Optional[int] = None,
    update_writer_id: bool = False,
) -> Dict[str, Any]:
    """Updates character attributes (names, tags, writer) in SQLite and exports snapshot."""
    _require_valid_db(backup_id, base_path)
    with db_session(backup_id=backup_id, backup_path=base_path) as session:
        char = session.query(CharacterModel).filter(
            CharacterModel.backup_id == str(backup_id),
            CharacterModel.char_id == char_id
        ).first()

        if not char:
            raise ValueError(f"Character {char_id} not found")

        if names is not None:
            session.query(CharacterNameModel).filter(
                CharacterNameModel.character_pk == char.pk
            ).delete()
            for pos, n in enumerate(names):
                session.add(CharacterNameModel(character_pk=char.pk, name=n, position=pos))

        if tags is not None:
            char.origin = "canon" if "canon" in tags else "oc"
            char.activity = "active" if "active" in tags else "inactive"
            vt_match = None
            for vt in ("alter_ego", "npc", "familiar"):
                if vt in tags:
                    vt_match = vt
                    break
            if char.parent_pk is not None:
                char.version_type = vt_match or "alter_ego"
            else:
                char.version_type = vt_match

        if update_writer_id:
            if writer_id is None:
                char.writer_pk = None
            else:
                w_model = session.query(WriterModel).filter(
                    WriterModel.backup_id == str(backup_id),
                    WriterModel.pk == writer_id,
                ).first()
                if not w_model:
                    raise ValueError(f"Writer #{writer_id} not found")
                char.writer_pk = w_model.pk
        elif writer is not None:
            w_list = writer if isinstance(writer, list) else [writer]
            cleaned_w = [w.strip() for w in w_list if w and w.strip()]
            if cleaned_w:
                primary_w = cleaned_w[0]
                w_lower = [w.lower() for w in cleaned_w]

                w_model = session.query(WriterModel).outerjoin(WriterAliasModel).filter(
                    WriterModel.backup_id == str(backup_id),
                    or_(
                        func.lower(WriterModel.display_name).in_(w_lower),
                        func.lower(WriterAliasModel.alias).in_(w_lower)
                    )
                ).first()

                if not w_model:
                    w_model = WriterModel(
                        backup_id=str(backup_id),
                        display_name=primary_w
                    )
                    session.add(w_model)
                    session.flush()
                    for alias_name in cleaned_w:
                        session.add(WriterAliasModel(writer_pk=w_model.pk, alias=alias_name))

                char.writer_pk = w_model.pk
            else:
                char.writer_pk = None

        session.flush()
        export_character_list_snapshot(session, backup_id, write_to_disk=True)

        char_names = [n.name for n in sorted(char.names, key=lambda x: x.position)]
        char_writer = []
        if char.writer:
            char_writer.append(char.writer.display_name)
            for a in char.writer.aliases:
                if a.alias not in char_writer:
                    char_writer.append(a.alias)

        result_tags = []
        if char.origin: result_tags.append(char.origin)
        if char.activity: result_tags.append(char.activity)
        if char.version_type: result_tags.append(char.version_type)
        if char.group_pk: result_tags.append("has_other_writers")

        return {
            "id": char.char_id,
            "names": char_names,
            "writer": char_writer,
            "writer_id": char.writer_pk,
            "tags": result_tags,
            "other_versions": [],
        }


def get_writers(backup_id: str, base_path: str) -> List[str]:
    """Retrieves all distinct writer names and aliases."""
    _require_valid_db(backup_id, base_path)
    with db_session(backup_id=backup_id, backup_path=base_path) as session:
        writers = (
            session.query(WriterModel)
            .options(selectinload(WriterModel.aliases))
            .filter(WriterModel.backup_id == str(backup_id))
            .all()
        )

        distinct_writers = set()
        for w in writers:
            distinct_writers.add(w.display_name)
            for a in w.aliases:
                distinct_writers.add(a.alias)
        return sorted(list(distinct_writers))


def get_groups(backup_id: str, base_path: str) -> List[Dict[str, Any]]:
    """Retrieves all character groups for the backup."""
    _require_valid_db(backup_id, base_path)
    with db_session(backup_id=backup_id, backup_path=base_path) as session:
        groups = (
            session.query(CharacterGroupModel)
            .options(
                selectinload(CharacterGroupModel.names),
                selectinload(CharacterGroupModel.characters),
            )
            .filter(CharacterGroupModel.backup_id == str(backup_id))
            .order_by(CharacterGroupModel.pk)
            .all()
        )

        results = []
        for g in groups:
            results.append({
                "id": g.pk,
                "names": [n.name for n in sorted(g.names, key=lambda x: x.position)],
                "members": [c.char_id for c in sorted(g.characters, key=lambda x: x.char_id)],
            })
        return results


def create_group(backup_id: str, base_path: str, names: List[str], member_ids: List[int]) -> Dict[str, Any]:
    """Creates a character group and associates member characters."""
    _require_valid_db(backup_id, base_path)
    with db_session(backup_id=backup_id, backup_path=base_path) as session:
        group = CharacterGroupModel(backup_id=str(backup_id))
        session.add(group)
        session.flush()

        for pos, name in enumerate(names):
            session.add(GroupNameModel(group_pk=group.pk, name=name, position=pos))

        for cid in member_ids:
            char = session.query(CharacterModel).filter(
                CharacterModel.backup_id == str(backup_id),
                CharacterModel.char_id == cid
            ).first()
            if char:
                char.group_pk = group.pk
                char.parent_pk = None

        session.flush()
        export_character_list_snapshot(session, backup_id, write_to_disk=True)
        return {
            "id": group.pk,
            "names": names,
            "members": member_ids,
        }


def update_group(
    backup_id: str,
    base_path: str,
    group_id: int,
    names: Optional[List[str]] = None,
    member_ids: Optional[List[int]] = None
) -> Dict[str, Any]:
    """Updates group names or associated member characters."""
    _require_valid_db(backup_id, base_path)
    with db_session(backup_id=backup_id, backup_path=base_path) as session:
        group = session.query(CharacterGroupModel).filter(
            CharacterGroupModel.pk == group_id,
            CharacterGroupModel.backup_id == str(backup_id)
        ).first()

        if not group:
            raise ValueError(f"Group {group_id} not found.")

        if names is not None:
            session.query(GroupNameModel).filter(GroupNameModel.group_pk == group.pk).delete()
            for pos, name in enumerate(names):
                session.add(GroupNameModel(group_pk=group.pk, name=name, position=pos))

        if member_ids is not None:
            session.query(CharacterModel).filter(
                CharacterModel.group_pk == group.pk
            ).update({"group_pk": None})

            for cid in member_ids:
                char = session.query(CharacterModel).filter(
                    CharacterModel.backup_id == str(backup_id),
                    CharacterModel.char_id == cid
                ).first()
                if char:
                    char.group_pk = group.pk
                    char.parent_pk = None

        session.flush()
        export_character_list_snapshot(session, backup_id, write_to_disk=True)
        return {"status": "success"}


def _parse_non_bool_int(val: Any) -> Optional[int]:
    """Parses an integer or digit string while strictly rejecting Python bool values."""
    if isinstance(val, int) and not isinstance(val, bool):
        return val
    if isinstance(val, str):
        clean = val.strip()
        if clean.isdigit():
            return int(clean)
    return None


def _match_author_payload_to_char_pks(
    author_payload: Any,
    char_by_cid: Dict[int, CharacterModel],
    name_to_pks: Dict[str, Set[int]],
    *,
    allow_name_without_bot_flag: bool = False,
    _depth: int = 0,
) -> Set[int]:
    """Resolves a FlaggedMessage author or override_author JSON payload to matching CharacterModel PKs."""
    matched: Set[int] = set()
    if author_payload is None:
        return matched

    if isinstance(author_payload, int) and not isinstance(author_payload, bool):
        if author_payload in char_by_cid:
            matched.add(int(char_by_cid[author_payload].pk))
        return matched

    if isinstance(author_payload, str):
        clean = author_payload.strip()
        if not clean:
            return matched
        if _depth < 2 and (clean.startswith("{") or clean.startswith("[")):
            try:
                parsed = json.loads(clean)
            except (json.JSONDecodeError, ValueError, TypeError):
                parsed = None
            if isinstance(parsed, (dict, list)):
                return _match_author_payload_to_char_pks(
                    parsed,
                    char_by_cid,
                    name_to_pks,
                    allow_name_without_bot_flag=allow_name_without_bot_flag,
                    _depth=_depth + 1,
                )
        if clean.isdigit() and int(clean) in char_by_cid:
            matched.add(int(char_by_cid[int(clean)].pk))
            return matched
        if allow_name_without_bot_flag:
            matched.update(name_to_pks.get(clean.lower(), set()))
        return matched

    if isinstance(author_payload, list):
        if _depth >= 2:
            return matched
        for item in author_payload:
            matched.update(
                _match_author_payload_to_char_pks(
                    item,
                    char_by_cid,
                    name_to_pks,
                    allow_name_without_bot_flag=allow_name_without_bot_flag,
                    _depth=_depth + 1,
                )
            )
        return matched

    if not isinstance(author_payload, dict):
        return matched

    is_bot = bool(author_payload.get("isBot"))
    char_id_int = _parse_non_bool_int(author_payload.get("char_id"))
    if char_id_int is not None and char_id_int in char_by_cid:
        matched.add(int(char_by_cid[char_id_int].pk))
        return matched

    id_int = _parse_non_bool_int(author_payload.get("id"))
    if id_int is not None and id_int < TUPPER_ID_MAX and id_int in char_by_cid:
        matched.add(int(char_by_cid[id_int].pk))
        return matched

    if (
        id_int is not None
        and id_int >= TUPPER_ID_MAX
        and char_id_int is None
        and not is_bot
        and not allow_name_without_bot_flag
    ):
        return matched

    if allow_name_without_bot_flag or is_bot:
        for key in ("name", "nickname"):
            val = author_payload.get(key)
            if isinstance(val, str):
                clean_name = val.strip().lower()
                if clean_name and clean_name in name_to_pks:
                    matched.update(name_to_pks[clean_name])
    return matched


def _collect_referenced_character_pks(
    session: Any,
    backup_id: str,
    base_path: str,
    all_chars: List[CharacterModel],
) -> Set[int]:
    """
    Collects all CharacterModel.pk values actively referenced across skeletons.sqlite,
    SceneParticipantModel, FlaggedMessageModel (author & override_author), SceneIssueModel
    (previous_chars / next_chars), and SceneModel boundary authors.
    """
    char_by_cid: Dict[int, CharacterModel] = {int(ch.char_id): ch for ch in all_chars}
    char_pks_set: Set[int] = {int(ch.pk) for ch in all_chars}
    name_to_pks: Dict[str, Set[int]] = {}
    for ch in all_chars:
        for n in ch.names:
            clean = str(n.name or "").strip().lower()
            if clean:
                name_to_pks.setdefault(clean, set()).add(int(ch.pk))

    preserved_pks: Set[int] = set()

    if has_skeleton_db(base_path, backup_id=backup_id):
        with skeleton_db_session(backup_id=backup_id, backup_path=base_path) as skel_session:
            for (aid,) in skel_session.query(MessageSkeletonModel.author_id).distinct().all():
                if aid is not None:
                    aid_int = int(aid)
                    if aid_int in char_by_cid:
                        preserved_pks.add(int(char_by_cid[aid_int].pk))

    part_rows = (
        session.query(SceneParticipantModel.character_pk)
        .join(SceneModel, SceneParticipantModel.scene_pk == SceneModel.pk)
        .filter(SceneModel.backup_id == str(backup_id))
        .distinct()
        .all()
    )
    for (cpk,) in part_rows:
        if cpk is not None and int(cpk) in char_pks_set:
            preserved_pks.add(int(cpk))

    flagged_rows = (
        session.query(FlaggedMessageModel.author, FlaggedMessageModel.override_author)
        .filter(FlaggedMessageModel.backup_id == str(backup_id))
        .all()
    )
    for author_val, override_val in flagged_rows:
        preserved_pks.update(
            _match_author_payload_to_char_pks(
                override_val,
                char_by_cid,
                name_to_pks,
                allow_name_without_bot_flag=True,
            )
        )
        preserved_pks.update(
            _match_author_payload_to_char_pks(
                author_val,
                char_by_cid,
                name_to_pks,
                allow_name_without_bot_flag=False,
            )
        )

    issue_rows = (
        session.query(SceneIssueModel.previous_chars, SceneIssueModel.next_chars)
        .filter(SceneIssueModel.backup_id == str(backup_id))
        .all()
    )
    for prev_chars, next_chars in issue_rows:
        for seq in (prev_chars, next_chars):
            if not isinstance(seq, list):
                continue
            for item in seq:
                if isinstance(item, int) and not isinstance(item, bool) and item in char_by_cid:
                    preserved_pks.add(int(char_by_cid[item].pk))
                elif isinstance(item, str):
                    clean_item = item.strip()
                    if clean_item.isdigit() and int(clean_item) in char_by_cid:
                        preserved_pks.add(int(char_by_cid[int(clean_item)].pk))
                    elif clean_item.lower() in name_to_pks:
                        preserved_pks.update(name_to_pks[clean_item.lower()])

    scene_author_rows = (
        session.query(SceneModel.start_author_id, SceneModel.end_author_id)
        .filter(SceneModel.backup_id == str(backup_id))
        .all()
    )
    for start_aid, end_aid in scene_author_rows:
        for raw_aid in (start_aid, end_aid):
            aid_str = str(raw_aid or "").strip()
            if aid_str.isdigit() and int(aid_str) in char_by_cid:
                preserved_pks.add(int(char_by_cid[int(aid_str)].pk))

    return preserved_pks


def _char_display_label(char: CharacterModel) -> str:
    sorted_names = sorted(char.names, key=lambda n: n.position)
    if sorted_names and sorted_names[0].name:
        return str(sorted_names[0].name)
    return f"Character #{char.char_id}"


def prune_unused_characters(backup_id: str, base_path: str) -> Dict[str, Any]:
    """
    Deletes characters not actively referenced in skeletons.sqlite or curation tables.
    Safely unnests surviving children (`parent_pk = None`, `version_type = None`) and flushes
    before deleting unused parents to prevent `ondelete="CASCADE"` from removing active children.
    """
    _require_valid_db(backup_id, base_path)
    try:
        with db_session(backup_id=backup_id, backup_path=base_path) as session:
            backup = (
                session.query(BackupModel)
                .filter(BackupModel.backup_id == str(backup_id))
                .first()
            )
            if not backup:
                raise exc.NotFoundError(f"Backup '{backup_id}' not found.")

            all_chars = (
                session.query(CharacterModel)
                .options(selectinload(CharacterModel.names))
                .filter(CharacterModel.backup_id == str(backup_id))
                .order_by(CharacterModel.char_id.asc(), CharacterModel.pk.asc())
                .all()
            )

            preserved_pks = _collect_referenced_character_pks(
                session, str(backup_id), base_path, all_chars
            )
            unused_chars = [ch for ch in all_chars if int(ch.pk) not in preserved_pks]
            unused_pks = {int(ch.pk) for ch in unused_chars}

            # Unnest surviving children whose immediate parent_pk is about to be deleted
            to_unnest = [
                ch
                for ch in all_chars
                if int(ch.pk) in preserved_pks
                and ch.parent_pk is not None
                and int(ch.parent_pk) in unused_pks
            ]
            pruned_names = [_char_display_label(ch) for ch in unused_chars]
            unnested_names = [_char_display_label(ch) for ch in to_unnest]

            for ch in to_unnest:
                ch.parent_pk = None
                ch.version_type = None
            if to_unnest:
                session.flush()

            # Expire ORM state before bulk deletes so relationship cascade cannot touch unnested children
            session.expire_all()

            if unused_pks:
                unused_list = sorted(unused_pks)
                for idx in range(0, len(unused_list), 500):
                    batch = unused_list[idx : idx + 500]
                    session.query(CharacterNameModel).filter(
                        CharacterNameModel.character_pk.in_(batch)
                    ).delete(synchronize_session=False)
                    session.query(SceneParticipantModel).filter(
                        SceneParticipantModel.character_pk.in_(batch)
                    ).delete(synchronize_session=False)
                    session.query(CharacterModel).filter(
                        CharacterModel.backup_id == str(backup_id),
                        CharacterModel.pk.in_(batch),
                    ).delete(synchronize_session=False)
                session.flush()

            # Prune character groups that now have zero remaining members
            active_group_pks = {
                int(gp_pk)
                for (gp_pk,) in (
                    session.query(CharacterModel.group_pk)
                    .filter(
                        CharacterModel.backup_id == str(backup_id),
                        CharacterModel.group_pk.isnot(None),
                    )
                    .distinct()
                    .all()
                )
                if gp_pk is not None
            }
            all_groups = (
                session.query(CharacterGroupModel)
                .options(selectinload(CharacterGroupModel.names))
                .filter(CharacterGroupModel.backup_id == str(backup_id))
                .order_by(CharacterGroupModel.pk.asc())
                .all()
            )
            empty_groups = [grp for grp in all_groups if int(grp.pk) not in active_group_pks]
            pruned_group_names = []
            for grp in empty_groups:
                sorted_gnames = sorted(grp.names, key=lambda n: n.position)
                if sorted_gnames and sorted_gnames[0].name:
                    pruned_group_names.append(str(sorted_gnames[0].name))
                else:
                    pruned_group_names.append(f"Group #{grp.pk}")
            if empty_groups:
                empty_group_pks = sorted(int(grp.pk) for grp in empty_groups)
                session.expire_all()
                for idx in range(0, len(empty_group_pks), 500):
                    batch = empty_group_pks[idx : idx + 500]
                    session.query(GroupNameModel).filter(
                        GroupNameModel.group_pk.in_(batch)
                    ).delete(synchronize_session=False)
                    session.query(CharacterGroupModel).filter(
                        CharacterGroupModel.backup_id == str(backup_id),
                        CharacterGroupModel.pk.in_(batch),
                    ).delete(synchronize_session=False)
                session.flush()

            export_character_list_snapshot(
                session,
                str(backup_id),
                write_to_disk=True,
                backup_path=base_path,
            )

        try:
            from models import SceneManager
            SceneManager.clear_cache(backup_id)
        except Exception:
            pass

        return {
            "pruned_characters": len(unused_chars),
            "pruned_groups": len(empty_groups),
            "unnested_children": len(to_unnest),
            "preserved_characters": len(preserved_pks),
            "pruned_names": pruned_names,
            "pruned_group_names": pruned_group_names,
            "unnested_names": unnested_names,
        }
    except exc.BackupError:
        raise
    except Exception as e:
        raise exc.DatabaseError(f"Failed to prune unused characters: {e}") from e
