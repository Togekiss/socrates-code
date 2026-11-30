import os
from datetime import datetime, timezone
import math
from typing import Any, Dict, List, Optional, Set, Tuple
from sqlalchemy import BigInteger, and_, cast, func, or_
from sqlalchemy.orm import selectinload, joinedload

from db.session import db_session, require_db, init_db, skeleton_db_session, has_skeleton_db
from db.models import (
    BackupModel,
    ChannelModel,
    CharacterModel,
    CharacterNameModel,
    EventModel,
    FlaggedMessageModel,
    FlaggedResolution,
    SceneIssueModel,
    SceneKind,
    SceneModel,
    SceneParticipantModel,
    SceneStatus,
    WriterAliasModel,
    WriterModel,
)
from db.skeleton_models import MessageSkeletonModel, SkeletonFlags, TUPPER_ID_MAX
from db.scene_service import (
    snowflake_int,
    resolve_effective_skeleton,
    load_channel_skeletons,
    backup_allows_local_json,
    resolve_channel_json_candidate,
    is_unlinked_issue_compatible_with_kind,
)
from find_character_scenes import EXCERPT_MAX_LEN
from index_events import compute_event_movements, _smooth_runs
from utils import exceptions as exc
import utils.tricks as t

_parse_dt = t.parse_datetime


def _is_sa_session(obj: Any) -> bool:
    return hasattr(obj, "query") and hasattr(obj, "add") and hasattr(obj, "flush")


def _seg_key(s: Dict[str, Any]) -> Tuple[str, str]:
    chan_id = str(s.get("channelId") or s.get("channel", {}).get("id", ""))
    start_mid = str(s.get("start", {}).get("id", ""))
    return (chan_id, start_mid)


def _recompute_cluster_metadata(
    cl: Dict[str, Any],
    ev_idx: int,
    custom_name_by_chan_start: Dict[Tuple[str, str], str],
    custom_name_by_chan_end: Dict[Tuple[str, str], str],
) -> Dict[str, Any]:
    scenes = list(cl.get("scenes", []))
    scenes.sort(
        key=lambda s: (
            s.get("start", {}).get("timestamp", ""),
            int(s.get("start", {}).get("id", 0)) if str(s.get("start", {}).get("id", "")).isdigit() else 0,
        )
    )
    ev_key = f"ev-{ev_idx}"
    cl["id"] = ev_key

    custom_name_by_seg_id: Dict[str, Optional[str]] = {}
    custom_name_by_channel_id: Dict[str, Optional[str]] = {}
    old_id_to_new_id: Dict[str, str] = {}
    for s_idx, s in enumerate(scenes, start=1):
        old_id = str(s.get("id") or s.get("pk") or s.get("scene_pk") or "")
        s.pop("scene_key", None)
        s_pk = s.get("pk") or s.get("scene_pk")
        new_id = str(s_pk) if s_pk is not None else f"{ev_key}-{s_idx}"
        if old_id:
            old_id_to_new_id[old_id] = new_id
        s["id"] = new_id
        s["index"] = s_idx
        chan_id = str(s.get("channelId") or s.get("channel", {}).get("id", ""))
        start_mid = str(s.get("start", {}).get("id", ""))
        end_mid = str(s.get("end", {}).get("id", ""))
        c_name = (
            custom_name_by_chan_start.get((chan_id, start_mid))
            or custom_name_by_chan_end.get((chan_id, end_mid))
            or s.get("custom_name")
        )
        s["custom_name"] = c_name
        custom_name_by_seg_id[new_id] = c_name
        if chan_id and c_name:
            custom_name_by_channel_id[chan_id] = c_name

    cl["scenes"] = scenes

    text_scenes = [s for s in scenes if s.get("type") != "thread"]
    bound_scenes = text_scenes if text_scenes else scenes

    if bound_scenes:
        start_timestamps = [s.get("start", {}).get("timestamp", "") for s in bound_scenes if s.get("start", {}).get("timestamp")]
        end_timestamps = [s.get("end", {}).get("timestamp", "") for s in bound_scenes if s.get("end", {}).get("timestamp")]
        cl["start_at"] = min(start_timestamps) if start_timestamps else cl.get("start_at", "")
        cl["end_at"] = max(end_timestamps) if end_timestamps else cl.get("end_at", "")
        # Aggregate status: closed if any member text segment is closed, else open
        if any(s.get("status") == SceneStatus.CLOSED.value for s in bound_scenes):
            cl["status"] = SceneStatus.CLOSED.value
        else:
            cl["status"] = SceneStatus.OPEN.value
    else:
        cl["status"] = cl.get("status", SceneStatus.CLOSED.value)

    cl["message_count"] = sum(
        int(s.get("message_count") or max(0, int(s.get("end", {}).get("index", 0)) - int(s.get("start", {}).get("index", 0)) + 1))
        for s in scenes
    )

    if any("_tupper_msgs" in s for s in scenes):
        movements = compute_event_movements(cl)
    else:
        movements = cl.get("character_movements", {}) or {}

    for cid_str, hops in movements.items():
        for hop in hops:
            hop.pop("scene_key", None)
            raw_s_id = str(hop.get("scene_pk") or hop.get("scene_id") or "")
            s_id = old_id_to_new_id.get(raw_s_id, raw_s_id)
            if s_id:
                hop["scene_id"] = s_id
            ch_id = str(hop.get("channel_id") or "")
            if s_id and s_id in custom_name_by_seg_id:
                hop["custom_name"] = custom_name_by_seg_id[s_id]
            elif ch_id and ch_id in custom_name_by_channel_id:
                hop["custom_name"] = custom_name_by_channel_id[ch_id]

    cl["character_movements"] = movements
    return cl


def _reconcile_curated_clusters(
    event_clusters: List[Dict[str, Any]],
    snap_events: List[Dict[str, Any]],
    custom_name_by_chan_start: Dict[Tuple[str, str], str],
    custom_name_by_chan_end: Dict[Tuple[str, str], str],
) -> List[Dict[str, Any]]:
    if not event_clusters:
        return []

    curated_snaps = [se for se in snap_events if se.get("is_curated") and se.get("member_keys")]

    # Step 1: Handle curated splits (when one auto-detected cluster was previously split into >= 2 curated events)
    split_adjusted: List[Dict[str, Any]] = []
    for cl in event_clusters:
        scenes = cl.get("scenes", [])
        cl_keys = {_seg_key(s) for s in scenes}
        overlapping_curated = [se for se in curated_snaps if se["member_keys"] & cl_keys]

        if len(overlapping_curated) >= 2:
            # Partition scenes across the overlapping curated events
            partitions: Dict[int, List[Dict[str, Any]]] = {i: [] for i in range(len(overlapping_curated))}
            unassigned: List[Dict[str, Any]] = []
            for s in scenes:
                sk = _seg_key(s)
                placed = False
                for idx, se in enumerate(overlapping_curated):
                    if sk in se["member_keys"]:
                        partitions[idx].append(s)
                        placed = True
                        break
                if not placed:
                    unassigned.append(s)

            non_empty_indices = [idx for idx, plist in partitions.items() if plist]
            if len(non_empty_indices) >= 2:
                # Attach any unassigned scenes (e.g. newly added thread) to the first non-empty partition
                if unassigned:
                    partitions[non_empty_indices[0]].extend(unassigned)
                for idx in non_empty_indices:
                    se = overlapping_curated[idx]
                    new_cl = dict(cl)
                    new_cl["scenes"] = partitions[idx]
                    new_cl["name"] = se.get("name")
                    new_cl["is_curated"] = True
                    split_adjusted.append(new_cl)
                continue

        split_adjusted.append(dict(cl))

    # Step 2: Handle curated merges (when one curated event spans scenes across >= 2 clusters)
    clusters = split_adjusted
    for se in curated_snaps:
        target_keys = se["member_keys"]
        matching_indices = []
        for idx, cl in enumerate(clusters):
            cl_keys = {_seg_key(s) for s in cl.get("scenes", [])}
            if cl_keys & target_keys:
                matching_indices.append(idx)

        if len(matching_indices) >= 2:
            primary_idx = matching_indices[0]
            merged_scenes: List[Dict[str, Any]] = []
            merged_movements: Dict[str, List[Dict[str, Any]]] = {}
            for idx in matching_indices:
                merged_scenes.extend(clusters[idx].get("scenes", []))
                for cid_str, hops in (clusters[idx].get("character_movements") or {}).items():
                    merged_movements.setdefault(cid_str, []).extend(hops)

            primary_cl = dict(clusters[primary_idx])
            primary_cl["scenes"] = merged_scenes
            primary_cl["name"] = se.get("name") or primary_cl.get("name")
            primary_cl["is_curated"] = True
            primary_cl["character_movements"] = merged_movements

            new_clusters = []
            for idx, cl in enumerate(clusters):
                if idx == primary_idx:
                    new_clusters.append(primary_cl)
                elif idx not in matching_indices:
                    new_clusters.append(cl)
            clusters = new_clusters

    # Step 3: Restore name & is_curated for 1-to-1 matching clusters
    for cl in clusters:
        cl_keys = {_seg_key(s) for s in cl.get("scenes", [])}
        best_snap = None
        best_overlap = 0
        for se in snap_events:
            overlap = len(se["member_keys"] & cl_keys)
            if overlap > best_overlap:
                best_overlap = overlap
                best_snap = se
        if best_snap and best_overlap > 0:
            if not cl.get("name") and best_snap.get("name"):
                cl["name"] = best_snap["name"]
            if best_snap.get("is_curated"):
                cl["is_curated"] = True

    # Sort clusters chronologically and recompute metadata/keys
    clusters.sort(
        key=lambda c: min(
            (s.get("start", {}).get("timestamp", "") for s in c.get("scenes", [])),
            default=c.get("start_at", ""),
        )
    )

    final_clusters = []
    for idx, cl in enumerate(clusters, start=1):
        if not cl.get("scenes"):
            continue
        final_clusters.append(
            _recompute_cluster_metadata(cl, idx, custom_name_by_chan_start, custom_name_by_chan_end)
        )
    return final_clusters


def sync_event_character_movements(
    scenes: List[SceneModel],
    raw_movements: Optional[Dict[str, Any]],
    *,
    temp_id_to_pk: Optional[Dict[str, int]] = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Resolves scene_pk / scene_id / custom_name on EventModel.character_movements hops."""
    if not isinstance(raw_movements, dict) or not raw_movements:
        return {}

    custom_by_pk = {sc.pk: sc.custom_name for sc in scenes}
    scenes_by_chan_did: Dict[str, List[SceneModel]] = {}
    text_pk_by_chan_did: Dict[str, int] = {}
    custom_by_chan_did: Dict[str, Optional[str]] = {}
    for sc in scenes:
        c_did = sc.channel.discord_id if sc.channel else ""
        if not c_did:
            continue
        scenes_by_chan_did.setdefault(c_did, []).append(sc)
        if not sc.channel or sc.channel.type != "GuildPublicThread":
            text_pk_by_chan_did.setdefault(c_did, sc.pk)
        if sc.custom_name:
            custom_by_chan_did[c_did] = sc.custom_name

    updated: Dict[str, List[Dict[str, Any]]] = {}
    for cid_str, hops in raw_movements.items():
        if not isinstance(hops, list):
            continue
        hop_list: List[Dict[str, Any]] = []
        for hop in hops:
            if not isinstance(hop, dict):
                continue
            h_copy = dict(hop)
            h_copy.pop("scene_key", None)
            ch_id = str(h_copy.get("channel_id") or "")
            raw_pk = h_copy.get("scene_pk")
            raw_sid = str(h_copy.get("scene_id") or "")
            resolved_pk: Optional[int] = None

            if temp_id_to_pk and raw_sid in temp_id_to_pk:
                resolved_pk = temp_id_to_pk[raw_sid]
            elif raw_pk is not None and str(raw_pk).isdigit() and int(raw_pk) in custom_by_pk:
                resolved_pk = int(raw_pk)
            elif raw_sid.isdigit() and int(raw_sid) in custom_by_pk:
                resolved_pk = int(raw_sid)
            elif ch_id in scenes_by_chan_did:
                cands = scenes_by_chan_did[ch_id]
                f_sf = snowflake_int(h_copy.get("first_message_id"))
                matched_sc = None
                if f_sf > 0:
                    for sc in cands:
                        if snowflake_int(sc.start_message_id) <= f_sf <= snowflake_int(sc.end_message_id):
                            matched_sc = sc
                            break
                if matched_sc is not None:
                    resolved_pk = matched_sc.pk
                elif ch_id in text_pk_by_chan_did:
                    resolved_pk = text_pk_by_chan_did[ch_id]
                else:
                    resolved_pk = cands[0].pk

            if resolved_pk is not None:
                h_copy["scene_pk"] = int(resolved_pk)
                h_copy["scene_id"] = str(resolved_pk)
                if resolved_pk in custom_by_pk:
                    h_copy["custom_name"] = custom_by_pk[resolved_pk]
            elif ch_id in custom_by_chan_did:
                h_copy["custom_name"] = custom_by_chan_did[ch_id]
            hop_list.append(h_copy)
        updated[str(cid_str)] = hop_list
    return updated


def _save_indexed_events_in_session(
    session,
    backup_id: str,
    event_clusters: List[Dict[str, Any]],
) -> None:
    # 1. Snapshot existing event scenes and events to preserve curation across re-indexing
    existing_event_scenes = (
        session.query(SceneModel)
        .options(joinedload(SceneModel.channel))
        .filter(
            SceneModel.backup_id == str(backup_id),
            SceneModel.kind == SceneKind.EVENT.value,
        )
        .all()
    )

    custom_name_by_chan_start: Dict[Tuple[str, str], str] = {}
    custom_name_by_chan_end: Dict[Tuple[str, str], str] = {}
    start_excerpt_cache: Dict[Tuple[str, str], str] = {}
    end_excerpt_cache: Dict[Tuple[str, str], str] = {}
    scenes_by_event_pk: Dict[int, List[SceneModel]] = {}

    for sc in existing_event_scenes:
        chan_discord_id = sc.channel.discord_id if sc.channel else str(sc.channel_pk)
        if sc.custom_name:
            if sc.start_message_id:
                custom_name_by_chan_start[(chan_discord_id, str(sc.start_message_id))] = sc.custom_name
            if sc.end_message_id:
                custom_name_by_chan_end[(chan_discord_id, str(sc.end_message_id))] = sc.custom_name
        if sc.start_excerpt and sc.start_message_id:
            start_excerpt_cache[(chan_discord_id, str(sc.start_message_id))] = str(sc.start_excerpt)
        if sc.end_excerpt and sc.end_message_id:
            end_excerpt_cache[(chan_discord_id, str(sc.end_message_id))] = str(sc.end_excerpt)
        if sc.event_pk is not None:
            scenes_by_event_pk.setdefault(sc.event_pk, []).append(sc)

    existing_events = (
        session.query(EventModel)
        .filter(EventModel.backup_id == str(backup_id))
        .order_by(EventModel.start_at.asc(), EventModel.pk.asc())
        .all()
    )

    snap_events: List[Dict[str, Any]] = []
    for ev in existing_events:
        ev_scenes = scenes_by_event_pk.get(ev.pk, [])
        member_keys = {
            (sc.channel.discord_id if sc.channel else str(sc.channel_pk), str(sc.start_message_id))
            for sc in ev_scenes
        }
        snap_events.append({
            "pk": ev.pk,
            "event_key": ev.event_key,
            "name": ev.name,
            "is_curated": bool(ev.is_curated),
            "member_keys": member_keys,
        })

    # 2. Reconcile clusters with snapshotted curated state
    reconciled_clusters = _reconcile_curated_clusters(
        event_clusters=event_clusters or [],
        snap_events=snap_events,
        custom_name_by_chan_start=custom_name_by_chan_start,
        custom_name_by_chan_end=custom_name_by_chan_end,
    )

    # 3. Preserve resolved issues on event scenes, then delete existing event participants, unresolved issues, scenes, and events
    event_scene_pk_to_chan_pk = {sc.pk: sc.channel_pk for sc in existing_event_scenes}
    event_scene_pks_subquery = session.query(SceneModel.pk).filter(
        SceneModel.backup_id == str(backup_id),
        SceneModel.kind == SceneKind.EVENT.value,
    )

    resolved_event_issues = (
        session.query(SceneIssueModel)
        .filter(
            SceneIssueModel.backup_id == str(backup_id),
            SceneIssueModel.resolved_at.isnot(None),
            or_(
                SceneIssueModel.scene_pk.in_(event_scene_pks_subquery),
                SceneIssueModel.next_scene_pk.in_(event_scene_pks_subquery),
                and_(
                    SceneIssueModel.scene_pk.is_(None),
                    SceneIssueModel.next_scene_pk.is_(None),
                ),
            ),
        )
        .all()
    )
    prev_event_issue_pks: Set[int] = set()
    resolved_issues_by_chan: Dict[int, List[SceneIssueModel]] = {}
    for r_iss in resolved_event_issues:
        if r_iss.scene_pk is not None:
            prev_event_issue_pks.add(r_iss.pk)
            c_pk = event_scene_pk_to_chan_pk.get(r_iss.scene_pk)
            if c_pk is not None:
                resolved_issues_by_chan.setdefault(c_pk, []).append(r_iss)
        r_iss.scene_pk = None
        r_iss.next_scene_pk = None

    issue_excerpt_cache: Dict[str, str] = {}
    for cand_mid, cand_exc in session.query(
        SceneIssueModel.candidate_message_id, SceneIssueModel.candidate_excerpt
    ).filter(
        SceneIssueModel.backup_id == str(backup_id),
        SceneIssueModel.scene_pk.in_(event_scene_pks_subquery),
        SceneIssueModel.candidate_excerpt.isnot(None),
    ).all():
        if cand_mid and cand_exc:
            issue_excerpt_cache[str(cand_mid)] = str(cand_exc)

    session.query(SceneIssueModel).filter(
        SceneIssueModel.backup_id == str(backup_id),
        SceneIssueModel.resolved_at.is_(None),
        SceneIssueModel.scene_pk.in_(event_scene_pks_subquery),
    ).delete(synchronize_session=False)

    session.query(SceneParticipantModel).filter(
        SceneParticipantModel.scene_pk.in_(event_scene_pks_subquery)
    ).delete(synchronize_session=False)

    session.query(SceneModel).filter(
        SceneModel.backup_id == str(backup_id),
        SceneModel.kind == SceneKind.EVENT.value,
    ).delete(synchronize_session="fetch")

    session.query(EventModel).filter(
        EventModel.backup_id == str(backup_id)
    ).delete(synchronize_session="fetch")
    session.flush()

    if not reconciled_clusters:
        return

    # 4. Lookup channels and characters (Schema v6: direct backup_id FK)
    channels = (
        session.query(ChannelModel)
        .filter(ChannelModel.backup_id == str(backup_id))
        .all()
    )
    chan_by_discord_id = {ch.discord_id: ch for ch in channels}
    chan_by_pk = {ch.pk: ch for ch in channels}

    chars = (
        session.query(CharacterModel)
        .filter(CharacterModel.backup_id == str(backup_id))
        .all()
    )
    char_id_to_pk = {c.char_id: c.pk for c in chars}

    # Build lookup of surviving resolved issues by candidate message ID
    resolved_by_candidate: Dict[str, SceneIssueModel] = {
        str(iss.candidate_message_id): iss
        for iss in resolved_event_issues
        if iss.candidate_message_id
        and is_unlinked_issue_compatible_with_kind(iss, SceneKind.EVENT.value)
    }

    # 5. Insert EventModel, SceneModel, and SceneParticipantModel rows
    channel_scenes_map: Dict[int, List[Tuple[SceneModel, Dict[str, Any]]]] = {}

    for cl in reconciled_clusters:
        start_dt = _parse_dt(cl.get("start_at")) or datetime.now(timezone.utc)
        end_dt = _parse_dt(cl.get("end_at")) or datetime.now(timezone.utc)

        ev_model = EventModel(
            backup_id=str(backup_id),
            event_key=str(cl["id"]),
            name=cl.get("name"),
            status=str(cl.get("status", SceneStatus.CLOSED.value)),
            start_at=start_dt,
            end_at=end_dt,
            message_count=int(cl.get("message_count", 0)),
            is_curated=bool(cl.get("is_curated", False)),
            character_movements={},
        )
        session.add(ev_model)
        session.flush()

        ev_created_scenes: List[SceneModel] = []
        temp_id_to_pk: Dict[str, int] = {}

        for s in cl.get("scenes", []):
            chan_discord_id = str(s.get("channelId") or s.get("channel", {}).get("id", ""))
            chan_model = chan_by_discord_id.get(chan_discord_id)
            if not chan_model:
                continue

            if chan_model.type == "GuildPublicThread" and chan_model.parent_pk:
                parent_chan = chan_by_pk.get(chan_model.parent_pk)
                cat_chan = chan_by_pk.get(parent_chan.parent_pk) if parent_chan and parent_chan.parent_pk else parent_chan
                category_pk = cat_chan.pk if cat_chan else chan_model.pk
            else:
                cat_chan = chan_by_pk.get(chan_model.parent_pk) if chan_model.parent_pk else chan_model
                category_pk = cat_chan.pk if cat_chan else chan_model.pk

            s_start_at = _parse_dt(s.get("start", {}).get("timestamp")) or start_dt
            s_end_at = _parse_dt(s.get("end", {}).get("timestamp")) or end_dt
            start_msg_id = str(s.get("start", {}).get("id", ""))
            end_msg_id = str(s.get("end", {}).get("id", ""))
            start_message = str(s.get("start", {}).get("content", "") or "")
            start_excerpt = (
                t.format_excerpt(start_message)
                if start_message
                else start_excerpt_cache.get((chan_discord_id, start_msg_id), "")
            )
            end_message = str(s.get("end", {}).get("content", "") or "")
            end_excerpt = (
                t.format_excerpt(end_message)
                if end_message
                else end_excerpt_cache.get((chan_discord_id, end_msg_id), "")
            )

            start_idx = int(s.get("start", {}).get("index", 0))
            msg_count = int(s.get("message_count", 0))
            end_idx = int(s.get("end", {}).get("index", max(0, start_idx + msg_count - 1)))
            if msg_count > 0:
                end_idx = start_idx + msg_count - 1
            persisted_msg_count = msg_count if msg_count > 0 else max(0, end_idx - start_idx + 1)

            scene_model = SceneModel(
                backup_id=str(backup_id),
                channel_pk=chan_model.pk,
                category_pk=category_pk,
                event_pk=ev_model.pk,
                custom_name=s.get("custom_name"),
                kind=SceneKind.EVENT.value,
                status=str(s.get("status", SceneStatus.CLOSED.value)),
                start_message_id=start_msg_id,
                end_message_id=end_msg_id,
                start_index=start_idx,
                end_index=end_idx,
                message_count=persisted_msg_count,
                start_at=s_start_at,
                end_at=s_end_at,
                start_author_id=str(s.get("start", {}).get("authorID") or s.get("start", {}).get("author", {}).get("id", "")),
                end_author_id=str(s.get("end", {}).get("authorID") or s.get("end", {}).get("author", {}).get("id", "")),
                start_excerpt=start_excerpt,
                end_excerpt=end_excerpt,
            )
            session.add(scene_model)
            session.flush()
            ev_created_scenes.append(scene_model)
            if s.get("id"):
                temp_id_to_pk[str(s["id"])] = scene_model.pk
            channel_scenes_map.setdefault(chan_model.pk, []).append((scene_model, s))

            seen_char_pks = set()
            p_details = s.get("participant_details")
            if p_details:
                for p_info in p_details:
                    cid = p_info.get("char_id")
                    if cid in char_id_to_pk:
                        char_pk = char_id_to_pk[cid]
                        if char_pk not in seen_char_pks:
                            seen_char_pks.add(char_pk)
                            session.add(SceneParticipantModel(
                                scene_pk=scene_model.pk,
                                character_pk=char_pk,
                                position=int(p_info.get("position", 0)),
                                message_count=int(p_info.get("message_count") or 1),
                                first_message_id=str(p_info.get("first_message_id")) if p_info.get("first_message_id") else None,
                                first_at=_parse_dt(p_info.get("first_at")),
                                last_message_id=str(p_info.get("last_message_id")) if p_info.get("last_message_id") else None,
                                last_at=_parse_dt(p_info.get("last_at")),
                            ))
            else:
                for pos, participant_id in enumerate(s.get("characters", [])):
                    try:
                        p_int = int(participant_id)
                    except (ValueError, TypeError):
                        continue
                    if p_int in char_id_to_pk:
                        char_pk = char_id_to_pk[p_int]
                        if char_pk not in seen_char_pks:
                            seen_char_pks.add(char_pk)
                            session.add(SceneParticipantModel(
                                scene_pk=scene_model.pk,
                                character_pk=char_pk,
                                position=pos,
                            ))

        ev_model.character_movements = sync_event_character_movements(
            ev_created_scenes,
            cl.get("character_movements", {}),
            temp_id_to_pk=temp_id_to_pk,
        )

    session.flush()

    # Persist newly detected auto_split and soft_boundary issues for event scenes
    from db.models import IssueKind
    for c_pk, chan_scenes in channel_scenes_map.items():
        chan_scenes.sort(key=lambda x: (snowflake_int(x[0].start_message_id), x[0].start_at))
        for idx_sc, (scene_model, s) in enumerate(chan_scenes):
            next_scene_model = chan_scenes[idx_sc + 1][0] if idx_sc + 1 < len(chan_scenes) else None
            next_scene_pk = next_scene_model.pk if next_scene_model else None

            for iss in s.get("issues", []):
                ikind = iss.get("kind")
                if ikind == "possible_split":
                    ikind = IssueKind.SOFT_BOUNDARY.value

                if ikind in (IssueKind.AUTO_SPLIT.value, IssueKind.SOFT_BOUNDARY.value):
                    cand_id = iss.get("candidate_id")
                    cand_id_str = str(cand_id) if cand_id else None
                    cand_idx = iss.get("candidate_index")

                    if not cand_id_str or cand_id_str in resolved_by_candidate:
                        continue

                    cand_excerpt = iss.get("candidate_excerpt") or issue_excerpt_cache.get(cand_id_str)
                    if cand_excerpt:
                        cand_excerpt = (
                            str(cand_excerpt)
                            if len(str(cand_excerpt)) <= EXCERPT_MAX_LEN
                            else str(cand_excerpt)[:EXCERPT_MAX_LEN - 3] + "..."
                        )
                    prev_chars = iss.get("previous_chars") or []
                    nxt_chars = iss.get("next_chars") or []
                    reason = iss.get("reason") or ""

                    session.add(SceneIssueModel(
                        backup_id=str(backup_id),
                        scene_pk=scene_model.pk,
                        next_scene_pk=next_scene_pk if ikind == IssueKind.AUTO_SPLIT.value else None,
                        kind=ikind,
                        reason=reason,
                        candidate_message_id=cand_id_str,
                        candidate_index=int(cand_idx) if cand_idx is not None else None,
                        candidate_excerpt=cand_excerpt,
                        previous_chars=prev_chars,
                        next_chars=nxt_chars,
                        created_at=scene_model.start_at,
                        resolved_at=None,
                        resolved_note=None,
                        resolution=None,
                    ))

    session.flush()

    # 6. Relink any preserved resolved issues using resolved_by_candidate
    applied_cand_ids = set()
    for c_pk, chan_scenes in channel_scenes_map.items():
        for sc_idx, (sc_model, s_dict) in enumerate(chan_scenes):
            # Role 'start': forced cut on split decision
            res_start = s_dict.get("resolved_start")
            if res_start and str(res_start) in resolved_by_candidate:
                r_iss = resolved_by_candidate[str(res_start)]
                prev_sc = chan_scenes[sc_idx - 1][0] if sc_idx > 0 else None
                r_iss.scene_pk = prev_sc.pk if prev_sc else None
                r_iss.next_scene_pk = sc_model.pk
                applied_cand_ids.add(str(res_start))

            # Role 'inside': candidate(s) inside this scene suppressed by a 'merged' decision
            res_inside = s_dict.get("resolved_inside", [])
            for cand_id in res_inside:
                cand_id_str = str(cand_id)
                if cand_id_str in resolved_by_candidate:
                    r_iss = resolved_by_candidate[cand_id_str]
                    r_iss.scene_pk = sc_model.pk
                    r_iss.next_scene_pk = None
                    applied_cand_ids.add(cand_id_str)

    # Fallback re-linking for any resolved event issues not explicitly matched by tags
    for r_iss in resolved_event_issues:
        if r_iss.pk not in prev_event_issue_pks:
            continue
        cand_mid = str(r_iss.candidate_message_id or "")
        if cand_mid in applied_cand_ids:
            continue
        cand_sf = snowflake_int(cand_mid)
        for c_pk, chan_scenes in channel_scenes_map.items():
            for idx_s, (n_sc, _) in enumerate(chan_scenes):
                if cand_mid and str(n_sc.start_message_id) == cand_mid and idx_s > 0:
                    r_iss.scene_pk = chan_scenes[idx_s - 1][0].pk
                    r_iss.next_scene_pk = n_sc.pk
                    applied_cand_ids.add(cand_mid)
                    break
                elif cand_sf > 0 and snowflake_int(n_sc.start_message_id) <= cand_sf <= snowflake_int(n_sc.end_message_id):
                    r_iss.scene_pk = n_sc.pk
                    r_iss.next_scene_pk = None
                    if cand_mid:
                        applied_cand_ids.add(cand_mid)
                    break
            if cand_mid in applied_cand_ids:
                break

    session.flush()


def save_indexed_events(
    session_or_backup_id: Any = None,
    backup_id_or_base_path: Any = None,
    event_clusters: Optional[List[Dict[str, Any]]] = None,
    *,
    backup_id: Optional[str] = None,
    base_path: Optional[str] = None,
) -> None:
    """
    Persists indexed events, event channel segments, and participants into SQLite.
    Supports both:
      - save_indexed_events(session, backup_id, event_clusters)
      - save_indexed_events(backup_id, base_path, event_clusters)
    """
    if _is_sa_session(session_or_backup_id):
        session = session_or_backup_id
        b_id = str(backup_id or backup_id_or_base_path)
        _save_indexed_events_in_session(session, b_id, event_clusters or [])
        return

    b_id = str(backup_id or session_or_backup_id)
    b_path = str(base_path or backup_id_or_base_path)
    require_db(b_path, backup_id=b_id)
    init_db(engine_or_backup_id=b_id, backup_path=b_path)

    with db_session(backup_id=b_id, backup_path=b_path) as session:
        _save_indexed_events_in_session(session, b_id, event_clusters or [])


def _format_scene_entry(
    s: SceneModel,
    server_id: str,
    threads: Optional[List[Dict[str, Any]]] = None,
    deleted_boundary_keys: Optional[Set[Tuple[str, str]]] = None,
) -> Dict[str, Any]:
    channel = s.channel
    chan_discord_id = channel.discord_id if channel else ""
    chan_name = channel.name if channel else ""
    channel_is_deleted = bool(channel and channel.is_deleted)
    start_message_deleted = bool(
        deleted_boundary_keys and (chan_discord_id, str(s.start_message_id)) in deleted_boundary_keys
    )
    end_message_deleted = bool(
        deleted_boundary_keys and (chan_discord_id, str(s.end_message_id)) in deleted_boundary_keys
    )
    is_deleted = bool(channel_is_deleted or start_message_deleted or end_message_deleted)

    start_link = f"https://discord.com/channels/{server_id}/{chan_discord_id}/{s.start_message_id}" if server_id and chan_discord_id and s.start_message_id else ""
    end_link = f"https://discord.com/channels/{server_id}/{chan_discord_id}/{s.end_message_id}" if server_id and chan_discord_id and s.end_message_id else ""

    sorted_participants = sorted(
        s.participants,
        key=lambda p: (
            p.first_at or datetime.max.replace(tzinfo=timezone.utc),
            p.position if p.position is not None else 0,
            p.character_pk,
        ),
    )

    participants_list = []
    for pos_idx, p in enumerate(sorted_participants):
        if not p.character:
            continue
        cid = p.character.char_id
        c_names = sorted(p.character.names, key=lambda n: n.position)
        cname = c_names[0].name if c_names else f"Character #{cid}"
        f_mid = p.first_message_id
        l_mid = p.last_message_id
        f_iso = p.first_at.isoformat() if p.first_at else None
        l_iso = p.last_at.isoformat() if p.last_at else None
        f_link = f"https://discord.com/channels/{server_id}/{chan_discord_id}/{f_mid}" if server_id and chan_discord_id and f_mid else ""
        l_link = f"https://discord.com/channels/{server_id}/{chan_discord_id}/{l_mid}" if server_id and chan_discord_id and l_mid else ""

        participants_list.append({
            "id": cid,
            "char_id": cid,
            "name": cname,
            "position": p.position if p.position is not None else pos_idx,
            "message_count": int(p.message_count or 1),
            "first_message_id": f_mid,
            "first_at": f_iso,
            "first_timestamp": f_iso,
            "first_link": f_link,
            "last_message_id": l_mid,
            "last_at": l_iso,
            "last_timestamp": l_iso,
            "last_link": l_link,
        })

    entry: Dict[str, Any] = {
        "id": str(s.pk),
        "pk": s.pk,
        "scene_pk": s.pk,
        "type": "thread" if (s.channel and s.channel.type == "GuildPublicThread") else "channel",
        "channel_id": chan_discord_id,
        "channel_name": chan_name,
        "custom_name": s.custom_name,
        "status": s.status,
        "message_count": s.message_count,
        "channel_is_deleted": channel_is_deleted,
        "start_message_deleted": start_message_deleted,
        "end_message_deleted": end_message_deleted,
        "is_deleted": is_deleted,
        "start": {
            "id": s.start_message_id,
            "message_id": s.start_message_id,
            "timestamp": s.start_at.isoformat() if s.start_at else "",
            "link": start_link,
        },
        "end": {
            "id": s.end_message_id,
            "message_id": s.end_message_id,
            "timestamp": s.end_at.isoformat() if s.end_at else "",
            "link": end_link,
        },
        "participants": participants_list,
    }
    if threads is not None:
        entry["threads"] = threads
    return entry


def format_event_model(
    session,
    ev: EventModel,
    server_id: str,
    deleted_boundary_keys: Optional[Set[Tuple[str, str]]] = None,
) -> Dict[str, Any]:
    ev_scenes = sorted(
        ev.scenes,
        key=lambda s: (
            s.channel.position if s.channel and s.channel.position is not None else 999,
            s.start_at or datetime.min.replace(tzinfo=timezone.utc),
            s.pk or 0,
        ),
    )

    text_scenes: List[SceneModel] = []
    thread_scenes: List[SceneModel] = []
    custom_name_by_pk: Dict[int, Optional[str]] = {}
    custom_name_by_channel_id: Dict[str, Optional[str]] = {}
    pk_by_channel_id: Dict[str, int] = {}

    for s in ev_scenes:
        custom_name_by_pk[s.pk] = s.custom_name
        if s.channel and s.custom_name:
            custom_name_by_channel_id[s.channel.discord_id] = s.custom_name
        if s.channel and s.channel.type == "GuildPublicThread":
            thread_scenes.append(s)
        else:
            if s.channel:
                pk_by_channel_id.setdefault(s.channel.discord_id, s.pk)
            text_scenes.append(s)

    # Group threads by parent channel_pk
    threads_by_parent_pk: Dict[int, List[SceneModel]] = {}
    for th in thread_scenes:
        parent_pk = th.channel.parent_pk if th.channel and th.channel.parent_pk else -1
        threads_by_parent_pk.setdefault(parent_pk, []).append(th)

    # Group text_scenes by channel_pk
    attached_parent_pks: Set[int] = set()
    channels_formatted: List[Dict[str, Any]] = []

    for s in text_scenes:
        ch_pk = s.channel_pk
        th_entries = []
        if ch_pk not in attached_parent_pks and ch_pk in threads_by_parent_pk:
            attached_parent_pks.add(ch_pk)
            for th_s in threads_by_parent_pk[ch_pk]:
                th_entries.append(_format_scene_entry(th_s, server_id, deleted_boundary_keys=deleted_boundary_keys))
        channels_formatted.append(_format_scene_entry(s, server_id, threads=th_entries, deleted_boundary_keys=deleted_boundary_keys))

    # Any threads whose parent channel had no text scene in this event (e.g. parent channel only had a banner)
    for parent_pk, orphan_threads in threads_by_parent_pk.items():
        if parent_pk in attached_parent_pks:
            continue
        parent_chan = session.get(ChannelModel, parent_pk) if parent_pk > 0 else None
        th_entries = [_format_scene_entry(th_s, server_id, deleted_boundary_keys=deleted_boundary_keys) for th_s in orphan_threads]
        if parent_chan and th_entries:
            first_th = orphan_threads[0]
            last_th = orphan_threads[-1]
            p_discord_id = parent_chan.discord_id
            f_link = th_entries[0]["start"]["link"]
            l_link = th_entries[-1]["end"]["link"]
            channels_formatted.append({
                "id": f"{ev.event_key}-parent-{parent_chan.position}",
                "pk": first_th.pk,
                "scene_pk": first_th.pk,
                "type": "channel",
                "channel_id": p_discord_id,
                "channel_name": parent_chan.name,
                "custom_name": custom_name_by_channel_id.get(p_discord_id),
                "status": first_th.status,
                "message_count": 0,
                "channel_is_deleted": bool(parent_chan.is_deleted),
                "is_deleted": bool(parent_chan.is_deleted or any(t_e.get("is_deleted") for t_e in th_entries)),
                "start": {
                    "id": first_th.start_message_id,
                    "message_id": first_th.start_message_id,
                    "timestamp": first_th.start_at.isoformat() if first_th.start_at else "",
                    "link": f_link,
                },
                "end": {
                    "id": last_th.end_message_id,
                    "message_id": last_th.end_message_id,
                    "timestamp": last_th.end_at.isoformat() if last_th.end_at else "",
                    "link": l_link,
                },
                "participants": [],
                "threads": th_entries,
            })

    # Condensed participants across all scenes in the event ordered by earliest first_at
    agg_participants: Dict[int, Dict[str, Any]] = {}
    for s in ev_scenes:
        chan_discord_id = s.channel.discord_id if s.channel else ""
        for p in s.participants:
            if not p.character:
                continue
            cid = p.character.char_id
            c_names = sorted(p.character.names, key=lambda n: n.position)
            cname = c_names[0].name if c_names else f"Character #{cid}"
            f_at = p.first_at
            l_at = p.last_at
            f_mid = p.first_message_id
            l_mid = p.last_message_id
            f_link = f"https://discord.com/channels/{server_id}/{chan_discord_id}/{f_mid}" if server_id and chan_discord_id and f_mid else ""
            l_link = f"https://discord.com/channels/{server_id}/{chan_discord_id}/{l_mid}" if server_id and chan_discord_id and l_mid else ""

            if cid not in agg_participants:
                agg_participants[cid] = {
                    "id": cid,
                    "char_id": cid,
                    "name": cname,
                    "_first_dt": f_at or datetime.max.replace(tzinfo=timezone.utc),
                    "_last_dt": l_at or datetime.min.replace(tzinfo=timezone.utc),
                    "first_at": f_at.isoformat() if f_at else None,
                    "first_timestamp": f_at.isoformat() if f_at else None,
                    "first_message_id": f_mid,
                    "first_link": f_link,
                    "last_at": l_at.isoformat() if l_at else None,
                    "last_timestamp": l_at.isoformat() if l_at else None,
                    "last_message_id": l_mid,
                    "last_link": l_link,
                }
            else:
                cur = agg_participants[cid]
                if f_at and f_at < cur["_first_dt"]:
                    cur["_first_dt"] = f_at
                    cur["first_at"] = f_at.isoformat()
                    cur["first_timestamp"] = f_at.isoformat()
                    cur["first_message_id"] = f_mid
                    cur["first_link"] = f_link
                if l_at and l_at >= cur["_last_dt"]:
                    cur["_last_dt"] = l_at
                    cur["last_at"] = l_at.isoformat()
                    cur["last_timestamp"] = l_at.isoformat()
                    cur["last_message_id"] = l_mid
                    cur["last_link"] = l_link

    sorted_agg_parts = sorted(
        agg_participants.values(),
        key=lambda item: (item["_first_dt"], item["id"]),
    )
    participants_condensed = []
    for pos_idx, item in enumerate(sorted_agg_parts):
        clean_item = {k: v for k, v in item.items() if not k.startswith("_")}
        clean_item["position"] = pos_idx
        participants_condensed.append(clean_item)

    # Enrich character_movements with scene_pk, custom_name and first_link
    raw_movements = ev.character_movements or {}
    formatted_movements: Dict[str, List[Dict[str, Any]]] = {}
    for cid_str, hops in raw_movements.items():
        enriched_hops = []
        for hop in hops:
            ch_id = str(hop.get("channel_id") or "")
            raw_pk = hop.get("scene_pk")
            raw_sid = str(hop.get("scene_id") or "")
            if raw_pk is not None and str(raw_pk).isdigit():
                s_pk: Optional[int] = int(raw_pk)
            elif raw_sid.isdigit():
                s_pk = int(raw_sid)
            else:
                s_pk = pk_by_channel_id.get(ch_id)
            s_id = str(s_pk) if s_pk is not None else raw_sid
            f_mid = str(hop.get("first_message_id") or "")
            c_name = (
                custom_name_by_pk.get(s_pk)
                if s_pk in custom_name_by_pk
                else (custom_name_by_channel_id.get(ch_id) or hop.get("custom_name"))
            )
            f_link = (
                f"https://discord.com/channels/{server_id}/{ch_id}/{f_mid}"
                if server_id and ch_id and f_mid
                else (hop.get("first_link") or "")
            )
            enriched_hops.append({
                "scene_pk": s_pk,
                "scene_id": s_id,
                "channel_id": ch_id,
                "channel_name": hop.get("channel_name", ""),
                "custom_name": c_name,
                "first_message_id": f_mid,
                "first_link": f_link,
                "first_at": hop.get("first_at"),
                "first_timestamp": hop.get("first_at") or hop.get("first_timestamp"),
                "last_message_id": hop.get("last_message_id"),
                "last_at": hop.get("last_at"),
                "last_timestamp": hop.get("last_at") or hop.get("last_timestamp"),
                "message_count": int(hop.get("message_count", 0)),
            })
        formatted_movements[str(cid_str)] = enriched_hops

    start_iso = ev.start_at.isoformat() if ev.start_at else ""
    end_iso = ev.end_at.isoformat() if ev.end_at else ""
    first_ch = channels_formatted[0] if channels_formatted else None
    last_ch = channels_formatted[-1] if channels_formatted else None

    return {
        "id": ev.event_key,
        "event_key": ev.event_key,
        "pk": ev.pk,
        "name": ev.name,
        "status": ev.status,
        "start_at": start_iso,
        "end_at": end_iso,
        "start_timestamp": start_iso,
        "end_timestamp": end_iso,
        "start": {
            "timestamp": start_iso,
            "message_id": first_ch["start"].get("message_id") if first_ch else None,
            "link": first_ch["start"].get("link", "") if first_ch else "",
        },
        "end": {
            "timestamp": end_iso,
            "message_id": last_ch["end"].get("message_id") if last_ch else None,
            "link": last_ch["end"].get("link", "") if last_ch else "",
        },
        "message_count": ev.message_count,
        "is_deleted": any(
            ch.get("is_deleted") or any(th.get("is_deleted") for th in ch.get("threads", []))
            for ch in channels_formatted
        ),
        "is_curated": bool(ev.is_curated),
        "characters": [p["id"] for p in participants_condensed],
        "participants": participants_condensed,
        "character_movements": formatted_movements,
        "channels": channels_formatted,
    }


def _query_events_in_session(
    session,
    backup_id: str,
    channels: Optional[List[str]] = None,
    statuses: Optional[List[str]] = None,
    status: str = "all",
    character_ids: Optional[List[int]] = None,
    characters: Optional[List[int]] = None,
    character_group_ids: Optional[List[int]] = None,
    character_logic: str = "AND",
    character_name: Optional[str] = None,
    writer_names: Optional[List[str]] = None,
    writers: Optional[List[str]] = None,
    writer_logic: str = "AND",
    include_alter_egos: bool = True,
    include_familiars: bool = True,
    include_npcs: bool = True,
    before: Optional[str] = None,
    after: Optional[str] = None,
    start_date: Optional[str] = None,
    end_date: Optional[str] = None,
    search: Optional[str] = None,
    sort: str = "asc",
    page: Optional[int] = 1,
    per_page: int = 50,
    **kwargs,
) -> Any:
    from utils.path_safety import escape_like, validate_search_query_safety

    if page is not None:
        page = max(1, int(page)) if isinstance(page, int) else 1
    per_page = max(1, min(int(per_page) if isinstance(per_page, int) else 50, 200))

    backup = session.query(BackupModel).filter_by(backup_id=str(backup_id)).first()
    server_id = backup.server_id if backup and backup.server_id else ""

    query = session.query(EventModel).filter(EventModel.backup_id == str(backup_id))

    # Filter by status
    if statuses and isinstance(statuses, (list, tuple, set)):
        query = query.filter(EventModel.status.in_(statuses))
    elif status and status != "all":
        query = query.filter(EventModel.status == status)

    # Filter by channels
    if channels and isinstance(channels, (list, tuple, set)):
        chan_subquery = session.query(ChannelModel.pk).filter(ChannelModel.name.in_(channels))
        query = query.filter(EventModel.scenes.any(SceneModel.channel_pk.in_(chan_subquery)))

    # Filter by dates
    eff_before = before or end_date
    eff_after = after or start_date
    if eff_before:
        before_dt = _parse_dt(eff_before)
        if before_dt:
            query = query.filter(EventModel.start_at < before_dt)
    if eff_after:
        after_dt = _parse_dt(eff_after)
        if after_dt:
            query = query.filter(EventModel.start_at > after_dt)

    # Filter by search query
    if search and isinstance(search, str) and search.strip():
        validate_search_query_safety(search)
        s_term = escape_like(search.strip().lower())
        like_pattern = f"%{s_term}%"
        matching_chan_pks = session.query(ChannelModel.pk).filter(
            func.lower(ChannelModel.name).like(like_pattern, escape="\\")
        )
        query = query.filter(
            or_(
                func.lower(EventModel.name).like(like_pattern, escape="\\"),
                func.lower(EventModel.event_key).like(like_pattern, escape="\\"),
                EventModel.scenes.any(func.lower(SceneModel.custom_name).like(like_pattern, escape="\\")),
                EventModel.scenes.any(SceneModel.channel_pk.in_(matching_chan_pks)),
                EventModel.scenes.any(SceneModel.category_pk.in_(matching_chan_pks)),
            )
        )

    # Filter by characters
    eff_char_ids = list(character_ids or characters or [])
    if character_name and isinstance(character_name, str) and character_name.strip():
        cname_lower = character_name.strip().lower()
        matched_chars = (
            session.query(CharacterModel)
            .join(CharacterNameModel, CharacterModel.pk == CharacterNameModel.character_pk)
            .filter(
                CharacterModel.backup_id == str(backup_id),
                func.lower(CharacterNameModel.name) == cname_lower,
            )
            .all()
        )
        for mc in matched_chars:
            if mc.char_id not in eff_char_ids:
                eff_char_ids.append(mc.char_id)

    from db.character_service import resolve_character_filter_clusters
    resolved_clusters = resolve_character_filter_clusters(
        session=session,
        backup_id=backup_id,
        character_ids=eff_char_ids,
        character_group_ids=character_group_ids,
        include_alter_egos=include_alter_egos,
        include_familiars=include_familiars,
        include_npcs=include_npcs,
    )
    if resolved_clusters is not None:
        empty_res = {
            "total_items": 0,
            "current_page": page or 1,
            "per_page": per_page,
            "total_pages": 0,
            "events": [],
        } if page is not None else []

        if character_logic == "AND":
            for cluster in resolved_clusters:
                if cluster:
                    query = query.filter(
                        EventModel.scenes.any(
                            SceneModel.participants.any(SceneParticipantModel.character_pk.in_(cluster))
                        )
                    )
                else:
                    return empty_res
        else:
            all_target_pks = set().union(*resolved_clusters)
            if all_target_pks:
                query = query.filter(
                    EventModel.scenes.any(
                        SceneModel.participants.any(SceneParticipantModel.character_pk.in_(all_target_pks))
                    )
                )
            else:
                return empty_res

    # Filter by writers
    eff_writers = writer_names or writers
    if eff_writers and isinstance(eff_writers, (list, tuple, set)):
        w_lower = [w.strip().lower() for w in eff_writers if isinstance(w, str) and w.strip()]
        if w_lower:
            matched_writers = (
                session.query(WriterModel)
                .outerjoin(WriterAliasModel)
                .options(selectinload(WriterModel.characters).selectinload(CharacterModel.children))
                .filter(
                    WriterModel.backup_id == str(backup_id),
                    or_(
                        func.lower(WriterModel.display_name).in_(w_lower),
                        func.lower(WriterAliasModel.alias).in_(w_lower),
                    ),
                )
                .all()
            )

            empty_res = {
                "total_items": 0,
                "current_page": page or 1,
                "per_page": per_page,
                "total_pages": 0,
                "events": [],
            } if page is not None else []

            if not matched_writers:
                return empty_res

            if writer_logic == "AND":
                for w in matched_writers:
                    w_pks = set()
                    for c in w.characters:
                        w_pks.add(c.pk)
                        for child in c.children:
                            w_pks.add(child.pk)
                    if w_pks:
                        query = query.filter(
                            EventModel.scenes.any(
                                SceneModel.participants.any(SceneParticipantModel.character_pk.in_(w_pks))
                            )
                        )
                    else:
                        return empty_res
            else:
                all_w_char_pks = set()
                for w in matched_writers:
                    for c in w.characters:
                        all_w_char_pks.add(c.pk)
                        for child in c.children:
                            all_w_char_pks.add(child.pk)
                if all_w_char_pks:
                    query = query.filter(
                        EventModel.scenes.any(
                            SceneModel.participants.any(SceneParticipantModel.character_pk.in_(all_w_char_pks))
                        )
                    )
                else:
                    return empty_res

    total_items = query.count()

    if str(sort).lower() in ("desc", "start_desc", "newest"):
        query = query.order_by(EventModel.start_at.desc(), EventModel.pk.desc())
    else:
        query = query.order_by(EventModel.start_at.asc(), EventModel.pk.asc())

    query = query.options(
        selectinload(EventModel.scenes).selectinload(SceneModel.channel),
        selectinload(EventModel.scenes)
        .selectinload(SceneModel.participants)
        .selectinload(SceneParticipantModel.character)
        .selectinload(CharacterModel.names),
    )

    if page is not None:
        total_pages = math.ceil(total_items / per_page) if per_page > 0 else 1
        page = max(1, min(page, max(1, total_pages)))
        offset = (page - 1) * per_page
        events_raw = query.offset(offset).limit(per_page).all()
    else:
        events_raw = query.all()

    deleted_boundary_keys: Set[Tuple[str, str]] = set()
    if events_raw:
        b_path_resolved = None
        if (
            hasattr(session, "bind")
            and session.bind
            and getattr(session.bind.dialect, "name", None) == "sqlite"
            and hasattr(session.bind, "url")
            and session.bind.url
            and session.bind.url.database
            and session.bind.url.database != ":memory:"
            and os.path.exists(session.bind.url.database)
        ):
            from pathlib import Path
            b_path_resolved = Path(session.bind.url.database).parent.as_posix()
        if b_path_resolved is None:
            try:
                b_path_resolved = t.get_backup_path(backup_id)
            except Exception:
                b_path_resolved = None

        if b_path_resolved is not None and has_skeleton_db(b_path_resolved, backup_id=backup_id):
            chan_ids_chk = set()
            msg_ids_chk = set()
            for ev in events_raw:
                for sc in ev.scenes:
                    if sc.channel and str(sc.channel.discord_id).isdigit():
                        cid_int = int(sc.channel.discord_id)
                        if sc.start_message_id and str(sc.start_message_id).isdigit():
                            chan_ids_chk.add(cid_int)
                            msg_ids_chk.add(int(sc.start_message_id))
                        if sc.end_message_id and str(sc.end_message_id).isdigit():
                            chan_ids_chk.add(cid_int)
                            msg_ids_chk.add(int(sc.end_message_id))
            if chan_ids_chk and msg_ids_chk:
                try:
                    with skeleton_db_session(backup_id=backup_id, backup_path=b_path_resolved) as skel_session:
                        rows = (
                            skel_session.query(
                                MessageSkeletonModel.channel_discord_id,
                                MessageSkeletonModel.message_id,
                                MessageSkeletonModel.flags,
                            )
                            .filter(
                                MessageSkeletonModel.channel_discord_id.in_(chan_ids_chk),
                                MessageSkeletonModel.message_id.in_(msg_ids_chk),
                            )
                            .all()
                        )
                        for ch_id, m_id, fl in rows:
                            if int(fl or 0) & SkeletonFlags.IS_DELETED:
                                deleted_boundary_keys.add((str(ch_id), str(m_id)))
                except Exception:
                    pass

    formatted_events = [
        format_event_model(session, ev, server_id, deleted_boundary_keys=deleted_boundary_keys)
        for ev in events_raw
    ]

    if page is not None:
        return {
            "total_items": total_items,
            "current_page": page,
            "per_page": per_page,
            "total_pages": total_pages,
            "events": formatted_events,
        }

    return formatted_events


def query_events(
    session_or_backup_id: Any = None,
    backup_id_or_base_path: Any = None,
    *,
    backup_id: Optional[str] = None,
    base_path: Optional[str] = None,
    **kwargs,
) -> Any:
    """
    Queries events from SQLite with pagination and filters.
    Supports both:
      - query_events(session, backup_id, ...)
      - query_events(backup_id, base_path, ...)
    """
    if _is_sa_session(session_or_backup_id):
        session = session_or_backup_id
        b_id = str(backup_id or backup_id_or_base_path)
        return _query_events_in_session(session, b_id, **kwargs)

    b_id = str(backup_id or session_or_backup_id)
    b_path = str(base_path or backup_id_or_base_path)
    require_db(b_path, backup_id=b_id)
    init_db(engine_or_backup_id=b_id, backup_path=b_path)

    with db_session(backup_id=b_id, backup_path=b_path) as session:
        return _query_events_in_session(session, b_id, **kwargs)


# --- EVENT CURATION OPERATIONS ---


def _update_event_metadata_in_session(
    session,
    backup_id: str,
    event_pk: int,
    name: Optional[str] = None,
    channel_names: Optional[Dict[str, Optional[str]]] = None,
) -> Dict[str, Any]:
    ev = (
        session.query(EventModel)
        .filter(
            EventModel.backup_id == str(backup_id),
            EventModel.pk == int(event_pk),
        )
        .first()
    )
    if not ev:
        raise exc.NotFoundError(f"Event #{event_pk} not found.")

    ev.name = name.strip() if isinstance(name, str) and name.strip() else None
    ev.is_curated = True

    if isinstance(channel_names, dict):
        norm_names = {str(k): v for k, v in channel_names.items()}
        for sc in ev.scenes:
            matched_key = None
            if str(sc.pk) in norm_names:
                matched_key = str(sc.pk)
            elif sc.channel and str(sc.channel.discord_id) in norm_names:
                matched_key = str(sc.channel.discord_id)
            elif sc.channel and sc.channel.name in norm_names:
                matched_key = sc.channel.name

            if matched_key is not None:
                raw_val = norm_names[matched_key]
                sc.custom_name = raw_val.strip() if isinstance(raw_val, str) and raw_val.strip() else None

    # Sync custom_name and scene_pk into character_movements JSON
    if ev.character_movements:
        ev.character_movements = sync_event_character_movements(list(ev.scenes), ev.character_movements)

    session.flush()
    backup = session.query(BackupModel).filter_by(backup_id=str(backup_id)).first()
    server_id = backup.server_id if backup and backup.server_id else ""
    formatted = format_event_model(session, ev, server_id)
    res = dict(formatted)
    res["status"] = "success"
    res["event"] = formatted
    return res


def update_event_metadata(
    session_or_backup_id: Any,
    backup_id_or_base_path: Any,
    event_pk: int,
    name: Optional[str] = None,
    channel_names: Optional[Dict[str, Optional[str]]] = None,
) -> Dict[str, Any]:
    if _is_sa_session(session_or_backup_id):
        return _update_event_metadata_in_session(
            session_or_backup_id,
            str(backup_id_or_base_path),
            event_pk,
            name=name,
            channel_names=channel_names,
        )

    b_id = str(session_or_backup_id)
    b_path = str(backup_id_or_base_path)
    require_db(b_path, backup_id=b_id)
    init_db(engine_or_backup_id=b_id, backup_path=b_path)
    with db_session(backup_id=b_id, backup_path=b_path) as session:
        return _update_event_metadata_in_session(
            session,
            b_id,
            event_pk,
            name=name,
            channel_names=channel_names,
        )


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _recompute_event_from_scenes(ev: EventModel, scenes: List[SceneModel]) -> None:
    text_scenes = [s for s in scenes if not s.channel or s.channel.type != "GuildPublicThread"]
    bound_scenes = text_scenes if text_scenes else scenes
    if bound_scenes:
        ev.start_at = min(_ensure_utc(s.start_at) for s in bound_scenes if s.start_at)
        ev.end_at = max(_ensure_utc(s.end_at) for s in bound_scenes if s.end_at)
        if any(s.status == SceneStatus.CLOSED.value for s in bound_scenes):
            ev.status = SceneStatus.CLOSED.value
        else:
            ev.status = SceneStatus.OPEN.value
    ev.message_count = sum(s.message_count for s in scenes)


def _merge_events_in_session(
    session,
    backup_id: str,
    event_pks: List[int],
    target_name: Optional[str] = None,
    base_path: Optional[str] = None,
) -> Dict[str, Any]:
    from pathlib import Path
    from index_events import is_tupper_Id

    if not base_path:
        db_file = None
        if (
            hasattr(session, "bind")
            and session.bind
            and getattr(session.bind.dialect, "name", None) == "sqlite"
            and hasattr(session.bind, "url")
            and session.bind.url
            and session.bind.url.database
            and session.bind.url.database != ":memory:"
            and os.path.exists(session.bind.url.database)
        ):
            db_file = session.bind.url.database
        if db_file:
            base_path = Path(db_file).parent.as_posix()
        else:
            try:
                base_path = t.get_backup_path(backup_id)
            except Exception:
                base_path = ""

    if not event_pks or len(set(event_pks)) < 2:
        raise exc.ValidationError("At least 2 distinct event IDs are required to merge.")

    events = (
        session.query(EventModel)
        .filter(
            EventModel.backup_id == str(backup_id),
            EventModel.pk.in_([int(x) for x in event_pks]),
        )
        .all()
    )
    if len(events) < 2:
        raise exc.NotFoundError("Could not find at least 2 matching events to merge.")

    events.sort(key=lambda e: (e.start_at or datetime.min.replace(tzinfo=timezone.utc), e.pk))
    primary_event = events[0]
    secondary_events = events[1:]

    if target_name is not None and str(target_name).strip():
        primary_event.name = str(target_name).strip()
    elif not primary_event.name:
        for sec in secondary_events:
            if sec.name:
                primary_event.name = sec.name
                break

    # Step A: Validate channel contiguity across all merging events BEFORE mutating or deleting anything
    all_candidate_scenes = list(primary_event.scenes)
    for sec in secondary_events:
        all_candidate_scenes.extend(list(sec.scenes))

    scenes_by_chan_check: Dict[int, List[SceneModel]] = {}
    for sc in all_candidate_scenes:
        scenes_by_chan_check.setdefault(sc.channel_pk, []).append(sc)

    # Load resolved FlaggedMessageModel overlays once for gap checks
    resolved_flags_rows = session.query(FlaggedMessageModel).filter(
        FlaggedMessageModel.backup_id == str(backup_id),
        FlaggedMessageModel.resolved_at.isnot(None),
    ).all()
    resolved_flags_map = {
        str(f.message_id): {
            "resolution": f.resolution,
            "override_content": f.override_content,
            "override_author": f.override_author,
            "override_flags": f.override_flags,
        }
        for f in resolved_flags_rows
    }

    for chan_pk, ch_scenes in scenes_by_chan_check.items():
        if len(ch_scenes) <= 1:
            continue

        ch_scenes.sort(key=lambda s: (snowflake_int(s.start_message_id), s.start_at or datetime.min.replace(tzinfo=timezone.utc)))
        chan_model = ch_scenes[0].channel
        chan_name = chan_model.name if chan_model else f"channel-{chan_pk}"

        for i in range(len(ch_scenes) - 1):
            s1_chk = ch_scenes[i]
            s2_chk = ch_scenes[i + 1]

            s1_end_sf = snowflake_int(s1_chk.end_message_id)
            s2_start_sf = snowflake_int(s2_chk.start_message_id)

            # 1. s2.start_message_id > s1.end_message_id
            if s2_start_sf <= s1_end_sf:
                raise exc.ValidationError(
                    f"Cannot merge events: Channel '#{chan_name}' has scenes that cannot be merged because another scene intervenes between them."
                )

            # 2. No intervening scene in that channel exists between s1 and s2 in the database
            intervening = (
                session.query(SceneModel)
                .filter(
                    SceneModel.backup_id == str(backup_id),
                    SceneModel.channel_pk == chan_pk,
                    cast(SceneModel.start_message_id, BigInteger) > s1_end_sf,
                    cast(SceneModel.start_message_id, BigInteger) < s2_start_sf,
                )
                .first()
            )
            if intervening:
                raise exc.ValidationError(
                    f"Cannot merge events: Channel '#{chan_name}' has scenes that cannot be merged because another scene intervenes between them."
                )

            # 3. No intervening roleplay/tupper message exists between s1 and s2 via skeletons.sqlite + overlay
            gap_skeletons = []
            if chan_model and base_path and has_skeleton_db(base_path, backup_id=backup_id):
                gap_skeletons = load_channel_skeletons(
                    backup_id,
                    base_path,
                    chan_model.discord_id,
                    start_message_id=str(s1_end_sf + 1),
                    end_message_id=str(max(0, s2_start_sf - 1)),
                )
            elif (
                chan_model
                and chan_model.path
                and base_path
                and backup_allows_local_json(backup_id, base_path, session=session)
            ):
                fp = resolve_channel_json_candidate(base_path, chan_model.path)
                if fp is not None:
                    channel_data = t.load_from_json(fp.as_posix())
                    for m in channel_data.get("messages", []):
                        m_sf = snowflake_int(m.get("id"))
                        if s1_end_sf < m_sf < s2_start_sf:
                            if m.get("type", "Default") == "Default" and is_tupper_Id(t.get_author_id(m)):
                                raise exc.ValidationError(
                                    f"Cannot merge events: Channel '#{chan_name}' has scenes that cannot be merged because another scene intervenes between them."
                                )

            for sk in gap_skeletons:
                eff = resolve_effective_skeleton(sk, resolved_flags_map=resolved_flags_map)
                if eff and eff["is_valid"] and eff["author_id"] < TUPPER_ID_MAX:
                    raise exc.ValidationError(
                        f"Cannot merge events: Channel '#{chan_name}' has scenes that cannot be merged because another scene intervenes between them."
                    )

    # Step B: Validation passed! Reassign scenes from secondary events to primary_event and collect movements
    combined_movements: Dict[str, List[Dict[str, Any]]] = {}
    for cid_str, hops in (primary_event.character_movements or {}).items():
        combined_movements.setdefault(str(cid_str), []).extend([dict(h) for h in hops])

    for sec in secondary_events:
        for sc in list(sec.scenes):
            sc.event = primary_event
            sc.event_pk = primary_event.pk
        for cid_str, hops in (sec.character_movements or {}).items():
            combined_movements.setdefault(str(cid_str), []).extend([dict(h) for h in hops])

    session.flush()

    # Delete secondary events
    for sec in secondary_events:
        session.query(EventModel).filter(EventModel.pk == sec.pk).delete(synchronize_session="fetch")
    session.flush()

    # Step C: Merge contiguous channel scenes within primary_event
    from db.curation_service import _merge_scenes

    all_scenes_current = (
        session.query(SceneModel)
        .options(joinedload(SceneModel.channel))
        .filter(SceneModel.event_pk == primary_event.pk, SceneModel.backup_id == str(backup_id))
        .all()
    )
    scenes_by_chan: Dict[int, List[SceneModel]] = {}
    for sc in all_scenes_current:
        scenes_by_chan.setdefault(sc.channel_pk, []).append(sc)

    for chan_pk, ch_scenes in scenes_by_chan.items():
        if len(ch_scenes) <= 1:
            continue

        ch_scenes.sort(key=lambda s: (snowflake_int(s.start_message_id), s.start_at or datetime.min.replace(tzinfo=timezone.utc)))

        while len(ch_scenes) > 1:
            s1 = ch_scenes[0]
            s2 = ch_scenes[1]

            s2_start_mid = str(s2.start_message_id)
            s2_start_idx = s2.start_index
            s2_start_excerpt = s2.start_excerpt
            s1_participants = list(s1.participants)
            s2_participants = list(s2.participants)

            # Resolve character char_id (Tupperbox/Discord ID) for participants, not character_pk
            all_ev_pks = {p.character_pk for p in s1_participants} | {p.character_pk for p in s2_participants}
            ev_pk_to_cid = {}
            if all_ev_pks:
                ev_char_rows = session.query(CharacterModel.pk, CharacterModel.char_id).filter(CharacterModel.pk.in_(all_ev_pks)).all()
                ev_pk_to_cid = {r.pk: r.char_id for r in ev_char_rows}
            ev_prev_cids = sorted(list({ev_pk_to_cid[p.character_pk] for p in s1_participants if p.character_pk in ev_pk_to_cid}))
            ev_next_cids = sorted(list({ev_pk_to_cid[p.character_pk] for p in s2_participants if p.character_pk in ev_pk_to_cid}))

            merged_s1 = _merge_scenes(session, backup_id, base_path, s1, s2)

            existing_issue = (
                session.query(SceneIssueModel)
                .filter(
                    SceneIssueModel.backup_id == str(backup_id),
                    or_(
                        (SceneIssueModel.scene_pk == merged_s1.pk) & (SceneIssueModel.candidate_message_id == s2_start_mid),
                        SceneIssueModel.candidate_message_id == s2_start_mid,
                    ),
                )
                .first()
            )
            resolved_note = f"Merged during event merge: {primary_event.name or primary_event.event_key}"
            if existing_issue:
                existing_issue.resolution = "merged"
                existing_issue.resolved_at = datetime.now(timezone.utc)
                existing_issue.resolved_note = resolved_note
                existing_issue.scene_pk = merged_s1.pk
                existing_issue.next_scene_pk = None
            else:
                from db.models import IssueKind
                session.add(SceneIssueModel(
                    backup_id=str(backup_id),
                    scene_pk=merged_s1.pk,
                    next_scene_pk=None,
                    kind=IssueKind.AUTO_SPLIT.value,
                    reason="inactivity_gap",
                    candidate_message_id=s2_start_mid,
                    candidate_index=s2_start_idx,
                    candidate_excerpt=s2_start_excerpt,
                    previous_chars=ev_prev_cids,
                    next_chars=ev_next_cids,
                    created_at=merged_s1.start_at,
                    resolved_at=datetime.now(timezone.utc),
                    resolved_note=resolved_note,
                    resolution="merged",
                ))

            ch_scenes = [merged_s1] + ch_scenes[2:]

    # Fetch surviving scenes
    surviving_scenes = (
        session.query(SceneModel)
        .options(joinedload(SceneModel.channel))
        .filter(SceneModel.event_pk == primary_event.pk, SceneModel.backup_id == str(backup_id))
        .order_by(SceneModel.start_at.asc(), SceneModel.pk.asc())
        .all()
    )

    scene_pk_by_chan_id = {
        sc.channel.discord_id: sc.pk
        for sc in surviving_scenes
        if sc.channel and sc.channel.type != "GuildPublicThread"
    }
    custom_name_by_chan_id = {
        sc.channel.discord_id: sc.custom_name
        for sc in surviving_scenes
        if sc.channel and sc.custom_name
    }

    # Merge and smooth character movements per character
    merged_movements_final: Dict[str, List[Dict[str, Any]]] = {}
    for cid_str, hops in combined_movements.items():
        hops.sort(key=lambda h: (_parse_dt(h.get("first_at")) or datetime.min.replace(tzinfo=timezone.utc), str(h.get("first_message_id") or "")))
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
            h_copy["_first_dt"] = _parse_dt(h_copy.get("first_at")) or datetime.min.replace(tzinfo=timezone.utc)
            h_copy["_last_dt"] = _parse_dt(h_copy.get("last_at")) or datetime.min.replace(tzinfo=timezone.utc)

            if compressed and compressed[-1]["channel_id"] == ch_id:
                prev = compressed[-1]
                prev["last_message_id"] = h_copy.get("last_message_id") or h_copy.get("first_message_id")
                prev["last_at"] = h_copy.get("last_at")
                prev["_last_dt"] = h_copy["_last_dt"]
                prev["message_count"] = int(prev.get("message_count", 0)) + int(h_copy.get("message_count", 0))
            else:
                compressed.append(h_copy)

        smoothed = _smooth_runs(compressed)
        merged_movements_final[str(cid_str)] = [
            {k: v for k, v in r.items() if not k.startswith("_")}
            for r in smoothed
        ]

    primary_event.is_curated = True
    primary_event.character_movements = merged_movements_final
    _recompute_event_from_scenes(primary_event, surviving_scenes)
    session.flush()
    session.refresh(primary_event)

    backup = session.query(BackupModel).filter_by(backup_id=str(backup_id)).first()
    server_id = backup.server_id if backup and backup.server_id else ""
    formatted = format_event_model(session, primary_event, server_id)
    res = dict(formatted)
    res["status"] = "success"
    res["event"] = formatted
    return res


def merge_events(
    session_or_backup_id: Any,
    backup_id_or_base_path: Any = None,
    event_pks_or_req: Any = None,
    target_name: Optional[str] = None,
    *,
    backup_id: Optional[str] = None,
    base_path: Optional[str] = None,
    event_pks: Optional[List[int]] = None,
) -> Dict[str, Any]:
    if _is_sa_session(session_or_backup_id):
        session = session_or_backup_id
        b_id = str(backup_id or backup_id_or_base_path)
        pks = event_pks
        t_name = target_name
        if pks is None and isinstance(event_pks_or_req, list):
            pks = event_pks_or_req
        elif pks is None and hasattr(event_pks_or_req, "event_pks"):
            pks = list(event_pks_or_req.event_pks or [])
            if not pks and getattr(event_pks_or_req, "target_event_pk", None) and getattr(event_pks_or_req, "source_event_pk", None):
                pks = [event_pks_or_req.target_event_pk, event_pks_or_req.source_event_pk]
            t_name = getattr(event_pks_or_req, "name", None) or getattr(event_pks_or_req, "merged_name", None)
        return _merge_events_in_session(
            session,
            b_id,
            pks or [],
            target_name=t_name,
            base_path=base_path,
        )

    b_id = str(backup_id or session_or_backup_id)
    b_path = str(base_path or backup_id_or_base_path)
    pks = event_pks
    t_name = target_name

    # Handle if second arg is a request object: merge_events(backup_id, req)
    if hasattr(backup_id_or_base_path, "event_pks") or hasattr(backup_id_or_base_path, "target_event_pk"):
        req = backup_id_or_base_path
        if hasattr(req, "event_pks") and req.event_pks:
            pks = list(req.event_pks)
        elif getattr(req, "target_event_pk", None) and getattr(req, "source_event_pk", None):
            pks = [req.target_event_pk, req.source_event_pk]
        t_name = getattr(req, "name", None) or getattr(req, "merged_name", None)
        b_path = base_path or t.get_backup_path(b_id)
    elif hasattr(event_pks_or_req, "event_pks") or hasattr(event_pks_or_req, "target_event_pk"):
        req = event_pks_or_req
        if hasattr(req, "event_pks") and req.event_pks:
            pks = list(req.event_pks)
        elif getattr(req, "target_event_pk", None) and getattr(req, "source_event_pk", None):
            pks = [req.target_event_pk, req.source_event_pk]
        t_name = getattr(req, "name", None) or getattr(req, "merged_name", None)
    elif isinstance(event_pks_or_req, list):
        pks = event_pks_or_req

    require_db(b_path, backup_id=b_id)
    init_db(engine_or_backup_id=b_id, backup_path=b_path)
    with db_session(backup_id=b_id, backup_path=b_path) as session:
        return _merge_events_in_session(
            session,
            b_id,
            pks or [],
            target_name=t_name,
            base_path=b_path,
        )


def _split_event_in_session(
    session,
    backup_id: str,
    event_pk: int,
    scene_ids_to_extract: List[str],
    new_event_name: Optional[str] = None,
) -> Dict[str, Any]:
    ev = (
        session.query(EventModel)
        .filter(
            EventModel.backup_id == str(backup_id),
            EventModel.pk == int(event_pk),
        )
        .first()
    )
    if not ev:
        raise exc.NotFoundError(f"Event #{event_pk} not found.")

    if not scene_ids_to_extract:
        raise exc.ValidationError("No scenes/channels specified for splitting.")

    target_set = {str(x) for x in scene_ids_to_extract}
    all_scenes = list(ev.scenes)

    extracted_scenes: List[SceneModel] = []
    for sc in all_scenes:
        if (
            str(sc.pk) in target_set
            or (sc.channel and sc.channel.discord_id in target_set)
            or (sc.channel and sc.channel.name in target_set)
        ):
            extracted_scenes.append(sc)

    # Also include threads whose parent channel was extracted (unless remaining scenes still have that parent channel)
    extracted_chan_pks = {sc.channel_pk for sc in extracted_scenes}
    remaining_chan_pks = {sc.channel_pk for sc in all_scenes if sc not in extracted_scenes}
    for sc in all_scenes:
        if sc not in extracted_scenes and sc.channel and sc.channel.type == "GuildPublicThread":
            if sc.channel.parent_pk in extracted_chan_pks and sc.channel.parent_pk not in remaining_chan_pks:
                extracted_scenes.append(sc)

    if not extracted_scenes or len(extracted_scenes) >= len(all_scenes):
        raise exc.ValidationError("Must select a non-empty proper subset of scenes/channels to split.")

    remaining_scenes = [sc for sc in all_scenes if sc not in extracted_scenes]

    # Determine next available event_key
    existing_keys = [
        r[0]
        for r in session.query(EventModel.event_key).filter(EventModel.backup_id == str(backup_id)).all()
    ]
    max_num = 0
    for k in existing_keys:
        if k and k.startswith("ev-") and k[3:].isdigit():
            max_num = max(max_num, int(k[3:]))
    new_event_key = f"ev-{max_num + 1}"

    extracted_pks = {sc.pk for sc in extracted_scenes}
    extracted_chan_ids = {sc.channel.discord_id for sc in extracted_scenes if sc.channel}
    remaining_pks = {sc.pk for sc in remaining_scenes}
    remaining_chan_ids = {sc.channel.discord_id for sc in remaining_scenes if sc.channel}

    new_ev = EventModel(
        backup_id=str(backup_id),
        event_key=new_event_key,
        name=new_event_name.strip() if isinstance(new_event_name, str) and new_event_name.strip() else None,
        status=SceneStatus.OPEN.value,
        start_at=ev.start_at,
        end_at=ev.end_at,
        message_count=0,
        is_curated=True,
        character_movements={},
    )
    session.add(new_ev)
    session.flush()

    for sc in extracted_scenes:
        sc.event = new_ev
        sc.event_pk = new_ev.pk
    ev.is_curated = True
    session.flush()

    remaining_scenes.sort(key=lambda s: (s.start_at or datetime.min.replace(tzinfo=timezone.utc), s.pk))
    extracted_scenes.sort(key=lambda s: (s.start_at or datetime.min.replace(tzinfo=timezone.utc), s.pk))

    pk_by_chan_rem = {
        sc.channel.discord_id: sc.pk
        for sc in remaining_scenes
        if sc.channel and sc.channel.type != "GuildPublicThread"
    }
    pk_by_chan_ext = {
        sc.channel.discord_id: sc.pk
        for sc in extracted_scenes
        if sc.channel and sc.channel.type != "GuildPublicThread"
    }

    # Partition character_movements between original and new event
    orig_movements: Dict[str, List[Dict[str, Any]]] = {}
    new_movements: Dict[str, List[Dict[str, Any]]] = {}

    for cid_str, hops in (ev.character_movements or {}).items():
        rem_hops = []
        ext_hops = []
        for hop in hops:
            raw_pk = hop.get("scene_pk")
            raw_sid = str(hop.get("scene_id") or "")
            s_pk = int(raw_pk) if raw_pk is not None and str(raw_pk).isdigit() else (int(raw_sid) if raw_sid.isdigit() else None)
            ch_id = str(hop.get("channel_id") or "")
            if s_pk in extracted_pks or (s_pk not in remaining_pks and ch_id in extracted_chan_ids):
                h_copy = dict(hop)
                h_copy.pop("scene_key", None)
                target_pk = s_pk if s_pk in extracted_pks else pk_by_chan_ext.get(ch_id)
                if target_pk is not None:
                    h_copy["scene_pk"] = int(target_pk)
                    h_copy["scene_id"] = str(target_pk)
                ext_hops.append(h_copy)
            elif s_pk in remaining_pks or ch_id in remaining_chan_ids:
                h_copy = dict(hop)
                h_copy.pop("scene_key", None)
                target_pk = s_pk if s_pk in remaining_pks else pk_by_chan_rem.get(ch_id)
                if target_pk is not None:
                    h_copy["scene_pk"] = int(target_pk)
                    h_copy["scene_id"] = str(target_pk)
                rem_hops.append(h_copy)

        if rem_hops:
            orig_movements[str(cid_str)] = rem_hops
        if ext_hops:
            new_movements[str(cid_str)] = ext_hops

    ev.character_movements = orig_movements
    new_ev.character_movements = new_movements

    _recompute_event_from_scenes(ev, remaining_scenes)
    _recompute_event_from_scenes(new_ev, extracted_scenes)
    session.flush()
    session.refresh(ev)
    session.refresh(new_ev)

    backup = session.query(BackupModel).filter_by(backup_id=str(backup_id)).first()
    server_id = backup.server_id if backup and backup.server_id else ""
    fmt_orig = format_event_model(session, ev, server_id)
    fmt_new = format_event_model(session, new_ev, server_id)

    res = dict(fmt_new)
    res["status"] = "success"
    res["original_event"] = fmt_orig
    res["remaining_event"] = fmt_orig
    res["new_event"] = fmt_new
    res["event"] = fmt_new
    return res


def split_event(
    session_or_backup_id: Any,
    backup_id_or_base_path: Any,
    event_pk: int,
    scene_ids_to_extract: List[str],
    new_event_name: Optional[str] = None,
) -> Dict[str, Any]:
    if _is_sa_session(session_or_backup_id):
        return _split_event_in_session(
            session_or_backup_id,
            str(backup_id_or_base_path),
            event_pk,
            scene_ids_to_extract,
            new_event_name=new_event_name,
        )

    b_id = str(session_or_backup_id)
    b_path = str(backup_id_or_base_path)
    require_db(b_path, backup_id=b_id)
    init_db(engine_or_backup_id=b_id, backup_path=b_path)
    with db_session(backup_id=b_id, backup_path=b_path) as session:
        return _split_event_in_session(
            session,
            b_id,
            event_pk,
            scene_ids_to_extract,
            new_event_name=new_event_name,
        )
