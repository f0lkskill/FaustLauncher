from __future__ import annotations

import copy
import hashlib
import math
import struct
import zlib
from collections import deque
from pathlib import Path
from typing import Any, Callable

from .atlas_packer import _allocate_unused_pid, _clone_serialized_object
from .registry import PatchContext
from .sd_frame_builder import SD_EXPANSION_PAD, write_quad_mesh_to_sprite_tree


def _save_typetree_and_sync_reader(obj: Any, tree: dict[str, Any]) -> None:
    """Save typetree and refresh obj.reader so subsequent read_typetree() calls in the same pass never revert edits."""
    from UnityPy.streams import EndianBinaryReader

    obj.save_typetree(tree)
    raw = bytes(obj.data)
    obj.reader = EndianBinaryReader(raw, endian=obj.reader.endian)
    obj.byte_start = 0
    obj.byte_size = len(raw)


def _crop_centered_fx_frame(
    edited_padded: Any,
    base_size: tuple[int, int],
    target_canvas_size: tuple[int, int],
    pad: int = SD_EXPANSION_PAD,
) -> Any:
    from PIL import Image

    cx = float(pad) + float(base_size[0]) * 0.5
    cy = float(pad) + float(base_size[1]) * 0.5
    half_w = float(target_canvas_size[0]) * 0.5
    half_h = float(target_canvas_size[1]) * 0.5

    bbox = edited_padded.getbbox()
    if bbox is not None:
        half_w = max(half_w, cx - float(bbox[0]) + 2.0, float(bbox[2]) - cx + 2.0)
        half_h = max(half_h, cy - float(bbox[1]) + 2.0, float(bbox[3]) - cy + 2.0)

    cw = max(4, ((int(math.ceil(half_w * 2.0)) + 3) // 4) * 4)
    ch = max(4, ((int(math.ceil(half_h * 2.0)) + 3) // 4) * 4)

    out = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    src_x0 = int(round(cx - cw * 0.5))
    src_y0 = int(round(cy - ch * 0.5))
    ix0, iy0 = max(0, src_x0), max(0, src_y0)
    ix1, iy1 = min(edited_padded.width, src_x0 + cw), min(edited_padded.height, src_y0 + ch)
    if ix1 > ix0 and iy1 > iy0:
        out.paste(edited_padded.crop((ix0, iy0, ix1, iy1)), (ix0 - src_x0, iy0 - src_y0))
    return out


def _find_standalone_sprite_tex_template(
    env: Any,
    avoid_tex_pids: set[int],
    *,
    allow_any_sprite_fallback: bool = False,
) -> tuple[Any, Any] | None:
    objs_by_sf: dict[int, dict[int, Any]] = {}
    fallback: tuple[Any, Any] | None = None
    any_sprite_fallback: tuple[Any, Any] | None = None

    for obj in env.objects:
        if obj.type.name != "Sprite":
            continue
        sf = obj.assets_file
        sf_objs = objs_by_sf.setdefault(id(sf), {int(o.path_id): o for o in sf.objects.values()})
        sp_tree = obj.read_typetree()
        atlas_pid = int((sp_tree.get("m_SpriteAtlas") or {}).get("m_PathID", 0))
        tex_pptr = (sp_tree.get("m_RD") or {}).get("texture") or {}
        if atlas_pid == 0 and int(tex_pptr.get("m_FileID", 0)) == 0:
            tex_pid = int(tex_pptr.get("m_PathID", 0))
            tex_or = sf_objs.get(tex_pid)
            if tex_or is not None:
                if tex_pid not in avoid_tex_pids:
                    return (obj, tex_or)
                if fallback is None:
                    fallback = (obj, tex_or)
        elif allow_any_sprite_fallback and any_sprite_fallback is None:
            tex_or = next(
                (
                    o
                    for o in sf_objs.values()
                    if o.type.name == "Texture2D" and int(o.path_id) not in avoid_tex_pids
                ),
                None,
            ) or next((o for o in sf_objs.values() if o.type.name == "Texture2D"), None)
            if tex_or is not None:
                any_sprite_fallback = (obj, tex_or)

    return fallback or any_sprite_fallback


def _resolve_fx_file(rel_file: str, fx_dir: Path | None) -> Path | None:
    cleaned = str(rel_file or "").strip()
    if not cleaned:
        return None
    p = Path(cleaned)
    if p.is_absolute():
        return p if p.is_file() else None
    if fx_dir is not None:
        cand = fx_dir / p
        if cand.is_file():
            return cand
        cand2 = fx_dir / p.name
        if cand2.is_file():
            return cand2
    return None


def _build_hierarchy_maps(
    env: Any,
) -> tuple[
    dict[int, Any],
    dict[int, str],
    dict[int, list[int]],
    dict[int, int],
    dict[int, int],
    dict[int, int],
    dict[int, list[int]],
    dict[int, str],
    dict[int, int],
    dict[int, int],
]:
    """Build GameObject/Transform hierarchy maps and component->root lookups."""
    by_pid: dict[int, Any] = {int(o.path_id): o for o in env.objects}
    go_name: dict[int, str] = {}
    go_comps: dict[int, list[int]] = {}
    comp_to_go: dict[int, int] = {}
    tr_to_go: dict[int, int] = {}
    go_to_tr: dict[int, int] = {}
    tr_parent: dict[int, int] = {}
    tr_children: dict[int, list[int]] = {}

    for o in env.objects:
        t = o.type.name
        if t == "GameObject":
            tr = o.read_typetree()
            gp = int(o.path_id)
            go_name[gp] = str(tr.get("m_Name") or "")
            comps: list[int] = []
            for c in tr.get("m_Component") or []:
                cpid = int((c.get("component") or {}).get("m_PathID", 0))
                if cpid:
                    comps.append(cpid)
                    comp_to_go[cpid] = gp
            go_comps[gp] = comps
        elif t in ("Transform", "RectTransform"):
            tr = o.read_typetree()
            tp = int(o.path_id)
            gp = int((tr.get("m_GameObject") or {}).get("m_PathID", 0))
            tr_to_go[tp] = gp
            if gp:
                go_to_tr[gp] = tp
            parent_tp = int((tr.get("m_Father") or {}).get("m_PathID", 0))
            tr_parent[tp] = parent_tp
            if parent_tp:
                tr_children.setdefault(parent_tp, []).append(tp)
            for ch in tr.get("m_Children") or []:
                ch_pid = int((ch or {}).get("m_PathID", 0))
                if ch_pid:
                    ch_list = tr_children.setdefault(tp, [])
                    if ch_pid not in ch_list:
                        ch_list.append(ch_pid)
                    tr_parent.setdefault(ch_pid, tp)

    path_by_gp: dict[int, str] = {}
    root_by_gp: dict[int, int] = {}
    for gp in go_name:
        parts: list[str] = []
        tp = go_to_tr.get(gp, 0)
        root_gp = gp
        seen: set[int] = set()
        if tp == 0:
            parts.append(go_name.get(gp, ""))
        else:
            while tp and tp not in seen:
                seen.add(tp)
                cur_gp = tr_to_go.get(tp, 0)
                if cur_gp:
                    root_gp = cur_gp
                    parts.append(go_name.get(cur_gp, ""))
                tp = tr_parent.get(tp, 0)
        path_by_gp[gp] = "/".join(reversed(parts))
        root_by_gp[gp] = root_gp

    return (
        by_pid,
        go_name,
        go_comps,
        comp_to_go,
        tr_to_go,
        go_to_tr,
        tr_children,
        path_by_gp,
        root_by_gp,
        tr_parent,
    )


def _match_container_name_to_scope(container_name: str, scope_norms: list[str]) -> bool:
    low_c = str(container_name).replace("\\", "/").strip().lower()
    fname_low = Path(low_c).name.lower()
    stem_low = Path(low_c).stem.lower()
    for sc in scope_norms:
        if low_c == sc or fname_low == sc or low_c.endswith("/" + sc):
            return True
        if not sc.endswith(".prefab"):
            if fname_low == f"{sc}.prefab" or stem_low == sc:
                return True
    return False


def _resolve_scoped_prefab_targets(
    env: Any,
    scope_prefabs: list[str],
) -> tuple[set[int], set[int], set[int]]:
    """
    Resolve exact whitelist scope_prefabs from AssetBundle.m_Container into:
      (allowed_root_go_pids, allowed_go_pids, allowed_comp_pids)
    Strictly isolates shared bundles so non-whitelisted prefabs (e.g. Fx_Mon_*, GoldenShield*)
    are physically untouched.
    """
    scope_norms = [str(s).replace("\\", "/").strip().strip("/").lower() for s in scope_prefabs if str(s).strip()]
    if not scope_norms or any(s == "*" for s in scope_norms):
        return set(), set(), set()

    (
        _by_pid,
        go_name,
        go_comps,
        _comp_to_go,
        tr_to_go,
        go_to_tr,
        tr_children,
        _path_by_gp,
        _root_by_gp,
        _tr_parent,
    ) = _build_hierarchy_maps(env)

    allowed_root_go_pids: set[int] = set()
    for obj in env.objects:
        if obj.type.name != "AssetBundle":
            continue
        ab_tree = obj.read_typetree()
        for entry in ab_tree.get("m_Container") or []:
            if not isinstance(entry, (list, tuple)) or len(entry) < 2:
                continue
            cname, cmeta = entry[0], entry[1]
            if not isinstance(cmeta, dict):
                continue
            if not _match_container_name_to_scope(str(cname), scope_norms):
                continue
            asset_ref = cmeta.get("asset") or {}
            if int(asset_ref.get("m_FileID", 0)) == 0:
                apid = int(asset_ref.get("m_PathID", 0))
                if apid and apid in go_name:
                    allowed_root_go_pids.add(apid)

    if not allowed_root_go_pids:
        return set(), set(), set()

    allowed_go_pids: set[int] = set()
    allowed_comp_pids: set[int] = set()
    q: deque[int] = deque(allowed_root_go_pids)
    visited_trs: set[int] = set()

    while q:
        gp = q.popleft()
        if gp in allowed_go_pids:
            continue
        allowed_go_pids.add(gp)
        for cpid in go_comps.get(gp, []):
            allowed_comp_pids.add(cpid)
        tp = go_to_tr.get(gp, 0)
        if tp and tp not in visited_trs:
            visited_trs.add(tp)
            allowed_comp_pids.add(tp)
            for child_tp in tr_children.get(tp, []):
                child_gp = tr_to_go.get(child_tp, 0)
                if child_gp and child_gp not in allowed_go_pids:
                    q.append(child_gp)

    return allowed_root_go_pids, allowed_go_pids, allowed_comp_pids


def _sync_ab_preload_table_scoped(
    target_sf: Any,
    *,
    ext_to_local_pid: dict[int, int] | None = None,
    extra_deps_by_local_pid: dict[int, list[tuple[int, int]]] | None = None,
    fallback_extra_pptr_list: list[tuple[int, int]] | None = None,
    extra_pptrs_by_container_asset_pid: dict[int, list[tuple[int, int]]] | None = None,
    scoped_root_pids: set[int] | None = None,
) -> None:
    """
    Sync AssetBundle.m_PreloadTable for newly cloned local FX assets.
    - When scoped_root_pids is None (personality main bundle): repoints external PPtrs in place
      and appends new local dependency PPtrs into affected container slices.
    - When scoped_root_pids is a non-empty set (shared FX bundle whitelist mode): NEVER alters
      external PPtrs or slice contents belonging to non-whitelisted containers. Appends local
      assets + retained deps ONLY to whitelisted container slices (cloning the slice to the tail
      first if it was shared/overlapping with any non-whitelisted container).
    """
    ext_map = ext_to_local_pid or {}
    deps_map = extra_deps_by_local_pid or {}
    fallback_list = fallback_extra_pptr_list or []
    by_root_map = extra_pptrs_by_container_asset_pid or {}

    for obj in target_sf.objects.values():
        if obj.type.name != "AssetBundle":
            continue
        ab_tree = obj.read_typetree()
        preload = ab_tree.get("m_PreloadTable")
        if not isinstance(preload, list):
            continue
        containers = ab_tree.get("m_Container") or []
        ab_changed = False

        if scoped_root_pids is not None:
            # Strict whitelist isolation mode for shared bundles:
            # Identify every preload index range referenced by any NON-whitelisted container.
            non_scoped_ranges: list[tuple[int, int]] = []
            scoped_cidxs_by_slice: dict[tuple[int, int], list[int]] = {}
            for cidx, item in enumerate(containers):
                meta = item[1] if isinstance(item, (list, tuple)) and len(item) >= 2 else None
                if not isinstance(meta, dict):
                    continue
                p_start = int(meta.get("preloadIndex", 0))
                p_size = int(meta.get("preloadSize", 0))
                casset = meta.get("asset") or {}
                apid = int(casset.get("m_PathID", 0)) if int(casset.get("m_FileID", 0)) == 0 else 0
                if apid in scoped_root_pids:
                    scoped_cidxs_by_slice.setdefault((p_start, p_size), []).append(cidx)
                else:
                    if p_size > 0:
                        non_scoped_ranges.append((p_start, p_start + p_size))

            def _overlaps_non_scoped(s0: int, s1: int) -> bool:
                if s1 <= s0:
                    return False
                for ns0, ns1 in non_scoped_ranges:
                    if s0 < ns1 and ns0 < s1:
                        return True
                return False

            in_place_insertions: list[tuple[int, list[int], list[dict[str, int]]]] = []
            tail_clones: list[tuple[list[int], int, int, list[dict[str, int]]]] = []

            for (p_start, p_size), cidxs in scoped_cidxs_by_slice.items():
                p_end = p_start + p_size
                existing_slice_set = {
                    (int(preload[i].get("m_FileID", 0)), int(preload[i].get("m_PathID", 0)))
                    for i in range(max(0, p_start), min(len(preload), p_end))
                }
                needed: list[dict[str, int]] = []
                seen_needed: set[tuple[int, int]] = set()
                for cidx in cidxs:
                    cmeta = containers[cidx][1]
                    casset = cmeta.get("asset") or {}
                    apid = int(casset.get("m_PathID", 0)) if int(casset.get("m_FileID", 0)) == 0 else 0
                    for dep_fid, dep_pid in by_root_map.get(apid, []):
                        key = (int(dep_fid), int(dep_pid))
                        if key not in existing_slice_set and key not in seen_needed:
                            seen_needed.add(key)
                            needed.append({"m_FileID": key[0], "m_PathID": key[1]})
                if not needed:
                    continue
                if _overlaps_non_scoped(p_start, p_end):
                    tail_clones.append((cidxs, p_start, p_size, needed))
                else:
                    in_place_insertions.append((p_end, cidxs, needed))

            # Apply in-place insertions from highest index to lowest so earlier indices stay valid
            if in_place_insertions:
                in_place_insertions.sort(key=lambda x: x[0], reverse=True)
                for insert_pos, owner_cidxs, to_insert in in_place_insertions:
                    owner_set = set(owner_cidxs)
                    preload[insert_pos:insert_pos] = to_insert
                    delta = len(to_insert)
                    for cidx, item in enumerate(containers):
                        meta = item[1] if isinstance(item, (list, tuple)) and len(item) >= 2 else None
                        if not isinstance(meta, dict):
                            continue
                        p_start = int(meta.get("preloadIndex", 0))
                        p_size = int(meta.get("preloadSize", 0))
                        if cidx in owner_set:
                            meta["preloadSize"] = p_size + delta
                        elif p_start >= insert_pos:
                            meta["preloadIndex"] = p_start + delta
                ab_changed = True

            # Append cloned slices at tail for any whitelisted container that previously shared
            # a slice with a non-whitelisted container (non-whitelisted containers remain 100% untouched)
            if tail_clones:
                for owner_cidxs, _orig_start, _orig_size, to_insert in tail_clones:
                    # Re-read current preloadIndex/preloadSize in case earlier in-place insertions shifted it
                    ref_meta = containers[owner_cidxs[0]][1]
                    cur_s = int(ref_meta.get("preloadIndex", 0))
                    cur_n = int(ref_meta.get("preloadSize", 0))
                    cloned_slice = [dict(p) for p in preload[cur_s : cur_s + cur_n]]
                    new_start = len(preload)
                    preload.extend(cloned_slice)
                    preload.extend(to_insert)
                    new_size = len(cloned_slice) + len(to_insert)
                    for cidx in owner_cidxs:
                        containers[cidx][1]["preloadIndex"] = new_start
                        containers[cidx][1]["preloadSize"] = new_size
                ab_changed = True

            if ab_changed:
                _save_typetree_and_sync_reader(obj, ab_tree)
            continue

        # Standard non-scoped mode (personality main bundle)
        replaced_at_indices: dict[int, int] = {}
        for idx, pptr in enumerate(preload):
            fid = int(pptr.get("m_FileID", 0))
            ppid = int(pptr.get("m_PathID", 0))
            if fid != 0 and ppid in ext_map:
                new_pid = int(ext_map[ppid])
                pptr["m_FileID"] = 0
                pptr["m_PathID"] = new_pid
                replaced_at_indices[idx] = new_pid
                ab_changed = True

        slice_to_cidxs: dict[tuple[int, int], list[int]] = {}
        for cidx, item in enumerate(containers):
            meta = item[1] if isinstance(item, (list, tuple)) and len(item) >= 2 else None
            if not isinstance(meta, dict):
                continue
            p_start = int(meta.get("preloadIndex", 0))
            p_size = int(meta.get("preloadSize", 0))
            slice_to_cidxs.setdefault((p_start, p_size), []).append(cidx)

        slice_insertions: list[tuple[int, list[int], list[dict[str, int]]]] = []
        matched_root_pids: set[int] = set()
        for (p_start, p_size), cidxs in slice_to_cidxs.items():
            p_end = p_start + p_size
            existing_slice_set = {
                (int(preload[i].get("m_FileID", 0)), int(preload[i].get("m_PathID", 0)))
                for i in range(max(0, p_start), min(len(preload), p_end))
            }
            needed = []
            seen_needed = set()
            for r_idx, new_pid in replaced_at_indices.items():
                if p_start <= r_idx < p_end:
                    for dep_fid, dep_pid in deps_map.get(new_pid, []):
                        key = (int(dep_fid), int(dep_pid))
                        if key not in existing_slice_set and key not in seen_needed:
                            seen_needed.add(key)
                            needed.append({"m_FileID": key[0], "m_PathID": key[1]})
            if by_root_map:
                for cidx in cidxs:
                    cmeta = containers[cidx][1]
                    casset = cmeta.get("asset") or {}
                    if int(casset.get("m_FileID", 0)) == 0:
                        apid = int(casset.get("m_PathID", 0))
                        if apid in by_root_map:
                            matched_root_pids.add(apid)
                        for dep_fid, dep_pid in by_root_map.get(apid, []):
                            key = (int(dep_fid), int(dep_pid))
                            if key not in existing_slice_set and key not in seen_needed:
                                seen_needed.add(key)
                                needed.append({"m_FileID": key[0], "m_PathID": key[1]})
            if needed:
                slice_insertions.append((p_end, cidxs, needed))

        # Collect any by_root_map entries whose root prefab is indirectly referenced (not in top-level m_Container)
        unmatched_root_pptrs: list[tuple[int, int]] = []
        if by_root_map:
            for rpid, rdeps in by_root_map.items():
                if rpid not in matched_root_pids:
                    unmatched_root_pptrs.extend(rdeps)

        fallback_to_apply = unmatched_root_pptrs if slice_insertions else (fallback_list or unmatched_root_pptrs)
        if fallback_to_apply and containers:
            best_cidx = 0
            best_size = -1
            for cidx, item in enumerate(containers):
                meta = item[1] if isinstance(item, (list, tuple)) and len(item) >= 2 else None
                if not isinstance(meta, dict):
                    continue
                ps = int(meta.get("preloadSize", 0))
                if ps > best_size:
                    best_size = ps
                    best_cidx = cidx
            bmeta = containers[best_cidx][1]
            p_start = int(bmeta.get("preloadIndex", 0))
            p_size = int(bmeta.get("preloadSize", 0))
            p_end = p_start + p_size
            existing_slice_set = {
                (int(preload[i].get("m_FileID", 0)), int(preload[i].get("m_PathID", 0)))
                for i in range(max(0, p_start), min(len(preload), p_end))
            }
            existing_ins = next((ins for ins in slice_insertions if ins[0] == p_end), None)
            if existing_ins is not None:
                for it in existing_ins[2]:
                    existing_slice_set.add((int(it["m_FileID"]), int(it["m_PathID"])))
            needed = []
            seen_needed = set()
            for dep_fid, dep_pid in fallback_to_apply:
                key = (int(dep_fid), int(dep_pid))
                if key not in existing_slice_set and key not in seen_needed:
                    seen_needed.add(key)
                    needed.append({"m_FileID": key[0], "m_PathID": key[1]})
            if needed:
                if existing_ins is not None:
                    existing_ins[2].extend(needed)
                else:
                    cidxs = slice_to_cidxs.get((p_start, p_size), [best_cidx])
                    slice_insertions.append((p_end, cidxs, needed))

        if slice_insertions:
            slice_insertions.sort(key=lambda x: x[0], reverse=True)
            for insert_pos, owner_cidxs, to_insert in slice_insertions:
                owner_set = set(owner_cidxs)
                preload[insert_pos:insert_pos] = to_insert
                delta = len(to_insert)
                for cidx, item in enumerate(containers):
                    meta = item[1] if isinstance(item, (list, tuple)) and len(item) >= 2 else None
                    if not isinstance(meta, dict):
                        continue
                    p_start = int(meta.get("preloadIndex", 0))
                    p_size = int(meta.get("preloadSize", 0))
                    if cidx in owner_set:
                        meta["preloadSize"] = p_size + delta
                    elif p_start >= insert_pos:
                        meta["preloadIndex"] = p_start + delta
            ab_changed = True

        if ab_changed:
            _save_typetree_and_sync_reader(obj, ab_tree)


def _create_local_fx_texture_and_sprite(
    target_sf: Any,
    obj_by_pid: dict[int, Any],
    tmpl_sp_or: Any,
    tmpl_tex_or: Any,
    used_pids: set[int],
    src_path: Path,
    asset_name: str,
    seed: int,
    ppu: float = 1.0,
    pivot: tuple[float, float] = (0.5, 0.5),
    create_sprite: bool = True,
) -> tuple[int, int]:
    """Clone a local RGBA32 Clamp/Bilinear Texture2D (and optional standalone Sprite) inside target_sf."""
    from PIL import Image
    from UnityPy.enums import TextureFormat

    with Image.open(src_path) as im:
        fx_img = im.convert("RGBA")
    cw, ch = fx_img.size

    new_tex_pid = _allocate_unused_pid(used_pids, seed * 5 + 23)
    nt_or = _clone_serialized_object(target_sf, tmpl_tex_or, new_tex_pid)
    nt_obj = nt_or.read()
    nt_obj.m_Name = asset_name
    sd = getattr(nt_obj, "m_StreamData", None)
    if sd is not None:
        sd.offset = 0
        sd.size = 0
        sd.path = ""
    ts = getattr(nt_obj, "m_TextureSettings", None)
    if ts is not None:
        for attr, val in (("m_FilterMode", 1), ("m_WrapU", 1), ("m_WrapV", 1), ("m_WrapW", 1)):
            if hasattr(ts, attr):
                setattr(ts, attr, val)
    nt_obj.set_image(fx_img, target_format=TextureFormat.RGBA32)
    nt_obj.save()
    obj_by_pid[new_tex_pid] = nt_or

    if not create_sprite:
        return new_tex_pid, 0

    new_sp_pid = _allocate_unused_pid(used_pids, seed * 5 + 31)
    ns_or = _clone_serialized_object(target_sf, tmpl_sp_or, new_sp_pid)
    ns_tree = ns_or.read_typetree()
    ns_tree["m_Name"] = asset_name
    ns_tree["m_PixelsToUnits"] = float(ppu)
    ns_tree["m_SpriteAtlas"] = {"m_FileID": 0, "m_PathID": 0}
    if "m_AtlasName" in ns_tree:
        ns_tree["m_AtlasName"] = ""
    if "m_PackingTag" in ns_tree:
        ns_tree["m_PackingTag"] = ""
    if "m_Border" in ns_tree:
        ns_tree["m_Border"] = {"x": 0.0, "y": 0.0, "z": 0.0, "w": 0.0}
    rd = ns_tree["m_RD"]
    rd["texture"] = {"m_FileID": 0, "m_PathID": new_tex_pid}
    if "alphaTexture" in rd:
        rd["alphaTexture"] = {"m_FileID": 0, "m_PathID": 0}
    if "secondaryTextures" in rd:
        rd["secondaryTextures"] = []
    write_quad_mesh_to_sprite_tree(ns_tree, cw, ch, float(cw) * float(pivot[0]), float(ch) * float(pivot[1]))
    _save_typetree_and_sync_reader(ns_or, ns_tree)
    obj_by_pid[new_sp_pid] = ns_or
    return new_tex_pid, new_sp_pid


def _euler_deg_to_unity_quat(rx_deg: float, ry_deg: float, rz_deg: float) -> dict[str, float]:
    """Convert Unity Inspector Euler angles (degrees, intrinsic Z->X->Y order) to Quaternion dict."""
    hx = math.radians(rx_deg) * 0.5
    hy = math.radians(ry_deg) * 0.5
    hz = math.radians(rz_deg) * 0.5
    cx, sx = math.cos(hx), math.sin(hx)
    cy, sy = math.cos(hy), math.sin(hy)
    cz, sz = math.cos(hz), math.sin(hz)
    return {
        "x": float(cy * sx * cz + sy * cx * sz),
        "y": float(sy * cx * cz - cy * sx * sz),
        "z": float(cy * cx * sz - sy * sx * cz),
        "w": float(cy * cx * cz + sy * sx * sz),
    }


def _build_unity_anim_curve(points: list[list[float]]) -> dict[str, Any]:
    """Build a Unity AnimationCurve typetree with smooth piecewise-linear tangents."""
    pts = [(float(p[0]), float(p[1])) for p in points]
    pts.sort(key=lambda kv: kv[0])
    keys: list[dict[str, Any]] = []
    n = len(pts)
    for i, (t, v) in enumerate(pts):
        in_slope = 0.0
        out_slope = 0.0
        if i > 0:
            dt = t - pts[i - 1][0]
            if abs(dt) > 1e-6:
                in_slope = (v - pts[i - 1][1]) / dt
        if i + 1 < n:
            dt = pts[i + 1][0] - t
            if abs(dt) > 1e-6:
                out_slope = (pts[i + 1][1] - v) / dt
        keys.append(
            {
                "time": t,
                "value": v,
                "inSlope": float(in_slope),
                "outSlope": float(out_slope),
                "weightedMode": 0,
                "inWeight": 0.3333333432674408,
                "outWeight": 0.3333333432674408,
            }
        )
    return {
        "m_Curve": keys,
        "m_PreInfinity": 2,
        "m_PostInfinity": 2,
        "m_RotationOrder": 4,
    }


def _apply_unity_gradient_keys(
    grad: dict[str, Any],
    color_keys: list[list[float]] | None = None,
    alpha_keys: list[list[float]] | None = None,
) -> None:
    """Populate a Unity Gradient typetree (up to 8 color keys and 8 alpha keys)."""
    if color_keys:
        cks = color_keys[:8]
        grad["m_NumColorKeys"] = len(cks)
        for idx in range(8):
            kname = f"key{idx}"
            ctname = f"ctime{idx}"
            if idx < len(cks):
                t, r, g, b = float(cks[idx][0]), float(cks[idx][1]), float(cks[idx][2]), float(cks[idx][3])
                old_a = float((grad.get(kname) or {}).get("a", 1.0))
                grad[kname] = {"r": r, "g": g, "b": b, "a": old_a}
                grad[ctname] = max(0, min(65535, int(round(t * 65535.0))))
            else:
                grad[ctname] = 0
                if idx >= int(grad.get("m_NumAlphaKeys", 2)):
                    grad[kname] = {"r": 0.0, "g": 0.0, "b": 0.0, "a": 0.0}
    if alpha_keys:
        aks = alpha_keys[:8]
        grad["m_NumAlphaKeys"] = len(aks)
        for idx in range(8):
            kname = f"key{idx}"
            atname = f"atime{idx}"
            if idx < len(aks):
                t, a = float(aks[idx][0]), float(aks[idx][1])
                cur = dict(grad.get(kname) or {"r": 1.0, "g": 1.0, "b": 1.0, "a": 1.0})
                cur["a"] = a
                grad[kname] = cur
                grad[atname] = max(0, min(65535, int(round(t * 65535.0))))
            else:
                grad[atname] = 0
    grad["m_Mode"] = 0
    grad["m_ColorSpace"] = 0


def _find_external_file_id_by_cab(sf: Any, cab_substring: str) -> int:
    """Return 1-based m_FileID for an external matching cab_substring inside a SerializedFile, or 0."""
    target_low = cab_substring.lower()
    for idx, ext in enumerate(getattr(sf, "externals", None) or [], start=1):
        if target_low in str(getattr(ext, "path", "")).lower():
            return idx
    return 0


def _remap_material_tree_file_ids(val: Any, new_ext_fid: int) -> None:
    """Recursively repoint local PPtrs (m_FileID == 0, m_PathID != 0) from source bundle to new_ext_fid."""
    if isinstance(val, dict):
        if "m_FileID" in val and "m_PathID" in val and len(val) == 2:
            if int(val.get("m_FileID", 0)) == 0 and int(val.get("m_PathID", 0)) != 0:
                val["m_FileID"] = int(new_ext_fid)
            return
        for child in val.values():
            _remap_material_tree_file_ids(child, new_ext_fid)
    elif isinstance(val, (list, tuple)):
        for item in val:
            _remap_material_tree_file_ids(item, new_ext_fid)


def _patch_fx_uv_shadow_sprites(
    env: Any,
    specs: list[dict[str, Any]],
    sd_meta_by_name: dict[str, dict[str, Any]],
    resolve_edited_sd_frame: Any,
    custom_frames: dict[str, Path],
    avoid_tex_pids: set[int],
    obj_by_pid: dict[int, Any] | None = None,
) -> list[str]:
    from UnityPy.enums import TextureFormat

    if not specs or not custom_frames:
        return []

    spec_by_ext_sp = {int(s["ext_sprite_pid"]): s for s in specs}
    ps_hits: list[tuple[Any, dict[str, Any]]] = []
    referenced_ext_sps: set[int] = set()
    for obj in env.objects:
        if obj.type.name != "ParticleSystem":
            continue
        ps_tree = obj.read_typetree()
        uv = ps_tree.get("UVModule") or {}
        if not uv.get("enabled"):
            continue
        matched = False
        for entry in uv.get("sprites") or []:
            sp_ref = entry.get("sprite") or {}
            sp_pid = int(sp_ref.get("m_PathID", 0))
            if int(sp_ref.get("m_FileID", 0)) != 0 and sp_pid in spec_by_ext_sp:
                referenced_ext_sps.add(sp_pid)
                matched = True
        if matched:
            ps_hits.append((obj, ps_tree))

    if not referenced_ext_sps:
        return []

    tmpl = _find_standalone_sprite_tex_template(env, avoid_tex_pids)
    if tmpl is None:
        return []
    tmpl_sp_or, tmpl_tex_or = tmpl
    target_sf = tmpl_sp_or.assets_file
    used_pids = {int(pid) for pid in target_sf.objects.keys()}

    ext_sp_to_new: dict[int, int] = {}
    ext_tex_to_new: dict[int, int] = {}
    replaced_names: list[str] = []

    for ext_sp_pid in sorted(referenced_ext_sps):
        spec = spec_by_ext_sp[ext_sp_pid]
        fname = str(spec["frame"])
        if fname not in custom_frames or fname not in sd_meta_by_name:
            continue
        fmeta = sd_meta_by_name[fname]
        base_sz = (int(fmeta["width"]), int(fmeta["height"]))
        edited_padded = resolve_edited_sd_frame(fname, base_sz)
        if edited_padded is None:
            continue

        csz = tuple(int(v) for v in spec["canvas_size"])
        fx_img = _crop_centered_fx_frame(edited_padded, base_sz, (csz[0], csz[1]))
        cw, ch = fx_img.size

        new_tex_pid = _allocate_unused_pid(used_pids, ext_sp_pid * 3 + 11)
        new_sp_pid = _allocate_unused_pid(used_pids, ext_sp_pid * 3 + 17)
        asset_name = str(spec.get("name") or f"FX_Mod_{fname}")

        nt_or = _clone_serialized_object(target_sf, tmpl_tex_or, new_tex_pid)
        nt_obj = nt_or.read()
        nt_obj.m_Name = asset_name
        nt_obj.set_image(fx_img, target_format=TextureFormat.RGBA32)
        nt_obj.save()

        ns_or = _clone_serialized_object(target_sf, tmpl_sp_or, new_sp_pid)
        ns_tree = ns_or.read_typetree()
        ns_tree["m_Name"] = asset_name
        ns_tree["m_PixelsToUnits"] = 100.0
        ns_tree["m_SpriteAtlas"] = {"m_FileID": 0, "m_PathID": 0}
        ns_tree["m_RD"]["texture"] = {"m_FileID": 0, "m_PathID": new_tex_pid}
        write_quad_mesh_to_sprite_tree(ns_tree, cw, ch, float(cw) * 0.5, float(ch) * 0.5)
        _save_typetree_and_sync_reader(ns_or, ns_tree)

        if obj_by_pid is not None:
            obj_by_pid[new_tex_pid] = nt_or
            obj_by_pid[new_sp_pid] = ns_or

        ext_sp_to_new[ext_sp_pid] = new_sp_pid
        ext_tex_pid = int(spec.get("ext_tex_pid") or 0)
        if ext_tex_pid:
            ext_tex_to_new[ext_tex_pid] = new_tex_pid
        replaced_names.append(f"{asset_name}({fname})")

    if not ext_sp_to_new:
        return []

    for ps_obj, ps_tree in ps_hits:
        changed = False
        for entry in (ps_tree.get("UVModule") or {}).get("sprites") or []:
            sp_ref = entry.get("sprite") or {}
            sp_pid = int(sp_ref.get("m_PathID", 0))
            if int(sp_ref.get("m_FileID", 0)) != 0 and sp_pid in ext_sp_to_new:
                entry["sprite"] = {"m_FileID": 0, "m_PathID": ext_sp_to_new[sp_pid]}
                changed = True
        if changed:
            _save_typetree_and_sync_reader(ps_obj, ps_tree)

    for obj in target_sf.objects.values():
        if obj.type.name != "AssetBundle":
            continue
        ab_tree = obj.read_typetree()
        ab_changed = False
        for pptr in ab_tree.get("m_PreloadTable") or []:
            if int(pptr.get("m_FileID", 0)) == 0:
                continue
            ppid = int(pptr.get("m_PathID", 0))
            if ppid in ext_sp_to_new:
                pptr["m_FileID"] = 0
                pptr["m_PathID"] = ext_sp_to_new[ppid]
                ab_changed = True
            elif ppid in ext_tex_to_new:
                pptr["m_FileID"] = 0
                pptr["m_PathID"] = ext_tex_to_new[ppid]
                ab_changed = True
        if ab_changed:
            _save_typetree_and_sync_reader(obj, ab_tree)

    return replaced_names


def _patch_fx_custom_sprites(
    env: Any,
    obj_by_pid: dict[int, Any],
    specs: list[dict[str, Any]],
    *,
    default_fx_dir: Path | None = None,
    avoid_tex_pids: set[int] | None = None,
    allowed_comp_pids: set[int] | None = None,
    scoped_root_pids: set[int] | None = None,
    warnings_out: list[str] | None = None,
) -> list[str]:
    """
    Clone custom PNGs as local RGBA32 standalone Sprites and repoint external FX refs.
    When allowed_comp_pids / scoped_root_pids are supplied, strictly limits edits and preload
    additions to components inside whitelisted prefabs.
    """
    if not specs:
        return []

    spec_by_ext_sp: dict[int, dict[str, Any]] = {}
    for s in specs:
        if not isinstance(s, dict):
            continue
        ext_sp = int(s.get("ext_sprite_pid") or 0)
        rel_file = str(s.get("file") or "").strip()
        if ext_sp == 0 or not rel_file:
            continue
        spec_fx_dir = Path(s["_fx_dir"]) if s.get("_fx_dir") else default_fx_dir
        src_path = _resolve_fx_file(rel_file, spec_fx_dir)
        if src_path is not None:
            spec_by_ext_sp[ext_sp] = {**s, "_resolved_path": src_path}
        elif warnings_out is not None:
            warnings_out.append(f"自定义 FX 贴图缺失，已跳过：{rel_file}")

    if not spec_by_ext_sp:
        return []

    _, _, _, comp_to_go, _, _, _, _, root_by_gp, _ = _build_hierarchy_maps(env)

    ps_hits: list[tuple[Any, dict[str, Any], int]] = []
    sr_hits: list[tuple[Any, dict[str, Any], int]] = []
    referenced_ext_sps: set[int] = set()
    ext_sp_roots: dict[int, set[int]] = {}

    for obj in env.objects:
        cpid = int(obj.path_id)
        if allowed_comp_pids is not None and cpid not in allowed_comp_pids:
            continue
        tname = obj.type.name
        if tname == "ParticleSystem":
            ps_tree = obj.read_typetree()
            uv = ps_tree.get("UVModule") or {}
            if not uv.get("enabled"):
                continue
            gp = int((ps_tree.get("m_GameObject") or {}).get("m_PathID", 0)) or comp_to_go.get(cpid, 0)
            rgp = root_by_gp.get(gp, gp)
            matched = False
            for entry in uv.get("sprites") or []:
                sp_ref = entry.get("sprite") or {}
                sp_pid = int(sp_ref.get("m_PathID", 0))
                if int(sp_ref.get("m_FileID", 0)) != 0 and sp_pid in spec_by_ext_sp:
                    referenced_ext_sps.add(sp_pid)
                    ext_sp_roots.setdefault(sp_pid, set()).add(rgp)
                    matched = True
            if matched:
                ps_hits.append((obj, ps_tree, rgp))
        elif tname == "SpriteRenderer":
            sr_tree = obj.read_typetree()
            sp_ref = sr_tree.get("m_Sprite") or {}
            sp_pid = int(sp_ref.get("m_PathID", 0))
            if int(sp_ref.get("m_FileID", 0)) != 0 and sp_pid in spec_by_ext_sp:
                gp = int((sr_tree.get("m_GameObject") or {}).get("m_PathID", 0)) or comp_to_go.get(cpid, 0)
                rgp = root_by_gp.get(gp, gp)
                referenced_ext_sps.add(sp_pid)
                ext_sp_roots.setdefault(sp_pid, set()).add(rgp)
                sr_hits.append((obj, sr_tree, rgp))

    if not referenced_ext_sps:
        return []

    tmpl = _find_standalone_sprite_tex_template(
        env,
        avoid_tex_pids or set(),
        allow_any_sprite_fallback=True,
    )
    if tmpl is None:
        if warnings_out is not None:
            warnings_out.append("目标包内未找到可用 Sprite/Texture2D 模板对象，无法注入自定义 FX Sprite。")
        return []

    tmpl_sp_or, tmpl_tex_or = tmpl
    target_sf = tmpl_sp_or.assets_file
    used_pids = {int(pid) for pid in target_sf.objects.keys()}

    ext_sp_to_new: dict[int, int] = {}
    extra_deps_by_sp: dict[int, list[tuple[int, int]]] = {}
    extra_pptrs_by_root: dict[int, list[tuple[int, int]]] = {}
    replaced_names: list[str] = []

    for ext_sp_pid in sorted(referenced_ext_sps):
        spec = spec_by_ext_sp[ext_sp_pid]
        src_path = Path(spec["_resolved_path"])
        ppu = float(spec.get("pixels_to_units") or 1.0)
        piv_raw = spec.get("pivot") or [0.5, 0.5]
        piv_x = float(piv_raw[0]) if isinstance(piv_raw, (list, tuple)) and len(piv_raw) >= 2 else 0.5
        piv_y = float(piv_raw[1]) if isinstance(piv_raw, (list, tuple)) and len(piv_raw) >= 2 else 0.5
        asset_name = str(spec.get("name") or src_path.stem)

        new_tex_pid, new_sp_pid = _create_local_fx_texture_and_sprite(
            target_sf,
            obj_by_pid,
            tmpl_sp_or,
            tmpl_tex_or,
            used_pids,
            src_path,
            asset_name=asset_name,
            seed=ext_sp_pid,
            ppu=ppu,
            pivot=(piv_x, piv_y),
            create_sprite=True,
        )
        ext_sp_to_new[ext_sp_pid] = new_sp_pid
        extra_deps_by_sp[new_sp_pid] = [(0, new_tex_pid)]
        for rgp in ext_sp_roots.get(ext_sp_pid, set()):
            if rgp:
                extra_pptrs_by_root.setdefault(rgp, []).extend([(0, new_sp_pid), (0, new_tex_pid)])
        replaced_names.append(f"{asset_name}({src_path.name})")

    if not ext_sp_to_new:
        return []

    for ps_obj, ps_tree, _rgp in ps_hits:
        changed = False
        for entry in (ps_tree.get("UVModule") or {}).get("sprites") or []:
            sp_ref = entry.get("sprite") or {}
            sp_pid = int(sp_ref.get("m_PathID", 0))
            if int(sp_ref.get("m_FileID", 0)) != 0 and sp_pid in ext_sp_to_new:
                entry["sprite"] = {"m_FileID": 0, "m_PathID": ext_sp_to_new[sp_pid]}
                changed = True
        if changed:
            _save_typetree_and_sync_reader(ps_obj, ps_tree)

    for sr_obj, sr_tree, _rgp in sr_hits:
        sp_ref = sr_tree.get("m_Sprite") or {}
        sp_pid = int(sp_ref.get("m_PathID", 0))
        if int(sp_ref.get("m_FileID", 0)) != 0 and sp_pid in ext_sp_to_new:
            sr_tree["m_Sprite"] = {"m_FileID": 0, "m_PathID": ext_sp_to_new[sp_pid]}
            _save_typetree_and_sync_reader(sr_obj, sr_tree)

    _sync_ab_preload_table_scoped(
        target_sf,
        ext_to_local_pid={} if scoped_root_pids is not None else ext_sp_to_new,
        extra_deps_by_local_pid=extra_deps_by_sp,
        extra_pptrs_by_container_asset_pid=extra_pptrs_by_root,
        scoped_root_pids=scoped_root_pids,
    )
    return replaced_names


def _patch_fx_custom_materials(
    env: Any,
    obj_by_pid: dict[int, Any],
    mat_specs: list[dict[str, Any]],
    resolve_external_bundle: Callable[[str], Path | None] | None,
    *,
    default_fx_dir: Path | None = None,
    allowed_comp_pids: set[int] | None = None,
    scoped_root_pids: set[int] | None = None,
    warnings_out: list[str] | None = None,
) -> list[str]:
    """
    Clone external Materials (e.g. from read-only shaderv2) locally into env with custom
    Texture2D slots and property overrides. Strictly isolated to allowed_comp_pids when provided.
    """
    import UnityPy

    if not mat_specs:
        return []

    spec_by_ext_mat: dict[int, dict[str, Any]] = {}
    for s in mat_specs:
        if not isinstance(s, dict):
            continue
        ext_mpid = int(s.get("ext_material_pid") or 0)
        if ext_mpid != 0:
            spec_by_ext_mat[ext_mpid] = s
    if not spec_by_ext_mat:
        return []

    _, _, _, comp_to_go, _, _, _, _, root_by_gp, _ = _build_hierarchy_maps(env)

    renderer_hits: list[tuple[Any, dict[str, Any], int]] = []
    referenced_ext_mats: set[int] = set()
    ext_mat_roots: dict[int, set[int]] = {}
    target_sf: Any = None

    for obj in env.objects:
        cpid = int(obj.path_id)
        if allowed_comp_pids is not None and cpid not in allowed_comp_pids:
            continue
        if obj.type.name not in ("ParticleSystemRenderer", "MeshRenderer", "SpriteRenderer", "TrailRenderer"):
            continue
        rt = obj.read_typetree()
        mats = rt.get("m_Materials") or []
        gp = int((rt.get("m_GameObject") or {}).get("m_PathID", 0)) or comp_to_go.get(cpid, 0)
        rgp = root_by_gp.get(gp, gp)
        hit = False
        for mref in mats:
            mpid = int((mref or {}).get("m_PathID", 0))
            if int((mref or {}).get("m_FileID", 0)) != 0 and mpid in spec_by_ext_mat:
                referenced_ext_mats.add(mpid)
                ext_mat_roots.setdefault(mpid, set()).add(rgp)
                hit = True
        if hit:
            renderer_hits.append((obj, rt, rgp))
            if target_sf is None:
                target_sf = obj.assets_file

    if not referenced_ext_mats or target_sf is None:
        return []

    tmpl_mat_or = next((o for o in target_sf.objects.values() if o.type.name == "Material"), None)
    tmpl_tex_or = next((o for o in target_sf.objects.values() if o.type.name == "Texture2D"), None)
    tmpl_sp_or = next((o for o in target_sf.objects.values() if o.type.name == "Sprite"), None)
    if tmpl_mat_or is None or tmpl_tex_or is None:
        if warnings_out is not None:
            warnings_out.append("目标包缺少本地 Material/Texture2D 模板对象，已跳过自定义材质克隆。")
        return []

    src_env_cache: dict[str, tuple[Any, dict[int, Any], str]] = {}

    def _get_source_env(query: str) -> tuple[Any, dict[int, Any], str]:
        qlow = query.lower()
        if qlow not in src_env_cache:
            if resolve_external_bundle is None:
                raise FileNotFoundError(f"未配置外部依赖包解析器，无法读取源材质包 '{query}'。")
            src_path = resolve_external_bundle(query)
            if src_path is None or not src_path.is_file():
                raise FileNotFoundError(f"未在本地缓存中找到外部材质依赖包 '{query}'。")
            if not getattr(UnityPy.config, "FALLBACK_UNITY_VERSION", None):
                from ..environment import FALLBACK_UNITY_VERSION

                UnityPy.config.FALLBACK_UNITY_VERSION = FALLBACK_UNITY_VERSION
            senv = UnityPy.load(src_path.read_bytes())
            sby = {int(o.path_id): o for o in senv.objects}
            cab_name = next((fn.split(".", 1)[0] for fn in senv.file.files.keys() if fn.startswith("CAB-")), "")
            src_env_cache[qlow] = (senv, sby, cab_name)
        return src_env_cache[qlow]

    used_pids = {int(pid) for pid in target_sf.objects.keys()}
    ext_mat_to_new: dict[int, int] = {}
    extra_deps_by_mat: dict[int, list[tuple[int, int]]] = {}
    extra_pptrs_by_root: dict[int, list[tuple[int, int]]] = {}
    replaced: list[str] = []

    for ext_mpid in sorted(referenced_ext_mats):
        spec = spec_by_ext_mat[ext_mpid]
        src_query = str(spec.get("source_bundle_query") or "shaderv2")
        spec_fx_dir = Path(spec["_fx_dir"]) if spec.get("_fx_dir") else default_fx_dir

        _senv, sby, src_cab = _get_source_env(src_query)
        src_mat_or = sby.get(ext_mpid)
        if src_mat_or is None or src_mat_or.type.name != "Material":
            if warnings_out is not None:
                warnings_out.append(f"外部包 '{src_query}' 中未找到材质 PathID={ext_mpid}，已跳过。")
            continue

        ext_fid = _find_external_file_id_by_cab(target_sf, src_cab)
        if ext_fid <= 0:
            raise RuntimeError(f"目标包 externals 中未找到外部材质源 CAB '{src_cab}'（query={src_query}）。")

        mat_tree = copy.deepcopy(src_mat_or.read_typetree())
        _remap_material_tree_file_ids(mat_tree, ext_fid)

        new_mat_name = str(spec.get("name") or f"{mat_tree.get('m_Name', 'CustomMat')}_Mod")
        mat_tree["m_Name"] = new_mat_name

        dep_pptrs: list[tuple[int, int]] = []
        sh_ref = mat_tree.get("m_Shader") or {}
        if int(sh_ref.get("m_PathID", 0)) != 0:
            dep_pptrs.append((int(sh_ref.get("m_FileID", 0)), int(sh_ref.get("m_PathID", 0))))

        saved_props = mat_tree.get("m_SavedProperties") or {}
        tex_envs = saved_props.get("m_TexEnvs")
        if tex_envs is None:
            tex_envs = []
            saved_props["m_TexEnvs"] = tex_envs

        tex_slots = spec.get("tex_slots") or {}
        for slot_name, tex_spec in tex_slots.items():
            if not isinstance(tex_spec, dict) or not tex_spec.get("file"):
                continue
            rel_f = str(tex_spec["file"]).strip()
            src_p = _resolve_fx_file(rel_f, spec_fx_dir)
            if src_p is None:
                raise FileNotFoundError(f"自定义材质贴图缺失：{rel_f}")
            tex_asset_name = str(tex_spec.get("name") or src_p.stem)
            seed_val = int(hashlib.sha256(f"{ext_mpid}:{slot_name}:{src_p.name}".encode("utf-8")).hexdigest()[:12], 16)
            new_tex_pid, _ = _create_local_fx_texture_and_sprite(
                target_sf,
                obj_by_pid,
                tmpl_sp_or,
                tmpl_tex_or,
                used_pids,
                src_p,
                asset_name=tex_asset_name,
                seed=seed_val,
                create_sprite=False,
            )
            dep_pptrs.append((0, new_tex_pid))

            if isinstance(tex_envs, dict):
                if slot_name in tex_envs and isinstance(tex_envs[slot_name], dict):
                    tex_envs[slot_name]["m_Texture"] = {"m_FileID": 0, "m_PathID": new_tex_pid}
                else:
                    tex_envs[slot_name] = {
                        "m_Texture": {"m_FileID": 0, "m_PathID": new_tex_pid},
                        "m_Scale": {"x": 1.0, "y": 1.0},
                        "m_Offset": {"x": 0.0, "y": 0.0},
                    }
            else:
                found_slot = False
                for idx_item, pair in enumerate(tex_envs):
                    k, v = pair[0], pair[1]
                    if k == slot_name and isinstance(v, dict):
                        v["m_Texture"] = {"m_FileID": 0, "m_PathID": new_tex_pid}
                        found_slot = True
                        break
                if not found_slot:
                    new_entry = {
                        "m_Texture": {"m_FileID": 0, "m_PathID": new_tex_pid},
                        "m_Scale": {"x": 1.0, "y": 1.0},
                        "m_Offset": {"x": 0.0, "y": 0.0},
                    }
                    tex_envs.append((slot_name, new_entry))

        for _k, v in (tex_envs.items() if isinstance(tex_envs, dict) else tex_envs):
            if isinstance(v, dict):
                mt = v.get("m_Texture") or {}
                mfid, mpid = int(mt.get("m_FileID", 0)), int(mt.get("m_PathID", 0))
                if mpid != 0:
                    dep_pptrs.append((mfid, mpid))

        color_ovs = spec.get("color_overrides") or {}
        if color_ovs:
            colors = saved_props.get("m_Colors")
            if colors is None:
                colors = []
                saved_props["m_Colors"] = colors
            for cname, cvals in color_ovs.items():
                cdict = {"r": float(cvals[0]), "g": float(cvals[1]), "b": float(cvals[2]), "a": float(cvals[3])}
                if isinstance(colors, dict):
                    colors[cname] = cdict
                else:
                    updated_c = False
                    for ci, pair in enumerate(colors):
                        if pair[0] == cname:
                            colors[ci] = (cname, cdict) if isinstance(pair, tuple) else [cname, cdict]
                            updated_c = True
                            break
                    if not updated_c:
                        colors.append((cname, cdict))

        float_ovs = spec.get("float_overrides") or {}
        if float_ovs:
            floats = saved_props.get("m_Floats")
            if floats is None:
                floats = []
                saved_props["m_Floats"] = floats
            for fname, fval in float_ovs.items():
                fv = float(fval)
                if isinstance(floats, dict):
                    floats[fname] = fv
                else:
                    updated_f = False
                    for fi, pair in enumerate(floats):
                        if pair[0] == fname:
                            floats[fi] = (fname, fv) if isinstance(pair, tuple) else [fname, fv]
                            updated_f = True
                            break
                    if not updated_f:
                        floats.append((fname, fv))

        mat_tree["m_SavedProperties"] = saved_props

        new_mat_pid = _allocate_unused_pid(used_pids, ext_mpid * 7 + 41)
        nm_or = _clone_serialized_object(target_sf, tmpl_mat_or, new_mat_pid)
        _save_typetree_and_sync_reader(nm_or, mat_tree)
        obj_by_pid[new_mat_pid] = nm_or

        ext_mat_to_new[ext_mpid] = new_mat_pid
        extra_deps_by_mat[new_mat_pid] = dep_pptrs
        for rgp in ext_mat_roots.get(ext_mpid, set()):
            if rgp:
                extra_pptrs_by_root.setdefault(rgp, []).append((0, new_mat_pid))
                extra_pptrs_by_root[rgp].extend(dep_pptrs)
        replaced.append(new_mat_name)

    if not ext_mat_to_new:
        return []

    for r_obj, rt, _rgp in renderer_hits:
        changed = False
        for mref in rt.get("m_Materials") or []:
            mpid = int((mref or {}).get("m_PathID", 0))
            if int((mref or {}).get("m_FileID", 0)) != 0 and mpid in ext_mat_to_new:
                mref["m_FileID"] = 0
                mref["m_PathID"] = ext_mat_to_new[mpid]
                changed = True
        if changed:
            _save_typetree_and_sync_reader(r_obj, rt)

    _sync_ab_preload_table_scoped(
        target_sf,
        ext_to_local_pid={} if scoped_root_pids is not None else ext_mat_to_new,
        extra_deps_by_local_pid=extra_deps_by_mat,
        extra_pptrs_by_container_asset_pid=extra_pptrs_by_root,
        scoped_root_pids=scoped_root_pids,
    )
    return replaced


def _patch_fx_node_overrides(
    env: Any,
    obj_by_pid: dict[int, Any],
    overrides: list[dict[str, Any]],
    *,
    default_fx_dir: Path | None = None,
    avoid_tex_pids: set[int] | None = None,
    allowed_go_pids: set[int] | None = None,
    scoped_root_pids: set[int] | None = None,
    warnings_out: list[str] | None = None,
) -> list[str]:
    """
    Patch specific FX GameObject Transform / ParticleSystem / ParticleSystemRenderer / ZigzagTrail
    nodes (including per-node local uv_sprite & multi-frame uv_sprites).
    Strictly restricted to allowed_go_pids when provided.
    """
    if not overrides:
        return []

    (
        by_pid,
        go_name,
        go_comps,
        _comp_to_go,
        _tr_to_go,
        go_to_tr,
        _tr_children,
        path_by_gp,
        root_by_gp,
        _tr_parent,
    ) = _build_hierarchy_maps(env)

    mat_pid_by_name: dict[str, int] = {}
    for o in env.objects:
        if o.type.name == "Material":
            try:
                mt = o.read_typetree()
                mn = str(mt.get("m_Name") or "").strip().lower()
                if mn:
                    mat_pid_by_name[mn] = int(o.path_id)
            except Exception:
                continue

    tmpl: tuple[Any, Any] | None = None
    target_sf: Any = None
    used_pids: set[int] = set()
    created_sprite_cache: dict[tuple[str, str], tuple[int, int]] = {}
    new_node_preload_pptrs: list[tuple[int, int]] = []
    extra_pptrs_by_root: dict[int, list[tuple[int, int]]] = {}
    applied: list[str] = []

    def _set_minmax_scalar(curve_obj: dict[str, Any], val: Any) -> None:
        if isinstance(val, (list, tuple)) and len(val) >= 2:
            curve_obj["minMaxState"] = 3
            curve_obj["minScalar"] = float(val[0])
            curve_obj["scalar"] = float(val[1])
        else:
            curve_obj["minMaxState"] = 0
            curve_obj["scalar"] = float(val)

    def _ensure_local_uv_sprite(sp_cfg: dict[str, Any], seed_prefix: str, fx_dir: Path | None) -> tuple[int, int] | None:
        nonlocal tmpl, target_sf, used_pids
        rel_f = str(sp_cfg.get("file") or "").strip()
        if not rel_f:
            return None
        src_p = _resolve_fx_file(rel_f, fx_dir)
        if src_p is None:
            if warnings_out is not None:
                warnings_out.append(f"节点覆写引用 FX 贴图缺失，已跳过：{rel_f}")
            return None
        asset_name = str(sp_cfg.get("name") or src_p.stem)
        cache_key = (str(src_p.resolve()).lower(), asset_name)
        if cache_key in created_sprite_cache:
            return created_sprite_cache[cache_key]
        if tmpl is None:
            tmpl = _find_standalone_sprite_tex_template(
                env,
                avoid_tex_pids or set(),
                allow_any_sprite_fallback=True,
            )
            if tmpl is not None:
                target_sf = tmpl[0].assets_file
                used_pids = {int(pid) for pid in target_sf.objects.keys()}
        if tmpl is None or target_sf is None:
            if warnings_out is not None:
                warnings_out.append(f"目标包缺少 Sprite/Texture2D 模板，无法创建节点精灵：{asset_name}")
            return None
        piv_raw = sp_cfg.get("pivot") or [0.5, 0.5]
        seed_val = int(hashlib.sha256(f"{seed_prefix}:{src_p.name}:{asset_name}".encode("utf-8")).hexdigest()[:12], 16)
        nt_pid, ns_pid = _create_local_fx_texture_and_sprite(
            target_sf,
            obj_by_pid,
            tmpl[0],
            tmpl[1],
            used_pids,
            src_p,
            asset_name=asset_name,
            seed=seed_val,
            ppu=float(sp_cfg.get("pixels_to_units") or 1.0),
            pivot=(float(piv_raw[0]), float(piv_raw[1])),
            create_sprite=True,
        )
        created_sprite_cache[cache_key] = (nt_pid, ns_pid)
        return nt_pid, ns_pid

    for ov in overrides:
        if not isinstance(ov, dict):
            continue
        suffix = str(ov.get("path_suffix") or "").strip().strip("/")
        if not suffix:
            continue
        suffix_low = suffix.lower()
        ov_fx_dir = Path(ov["_fx_dir"]) if ov.get("_fx_dir") else default_fx_dir

        matched_gps = [
            gp
            for gp, fp in path_by_gp.items()
            if (allowed_go_pids is None or gp in allowed_go_pids)
            and (fp.lower() == suffix_low or fp.lower().endswith("/" + suffix_low))
        ]
        if not matched_gps:
            continue

        for gp in matched_gps:
            root_gp = root_by_gp.get(gp, gp)
            if "active" in ov and gp in by_pid:
                go_obj = by_pid[gp]
                go_tree = go_obj.read_typetree()
                act_val = bool(ov["active"])
                go_tree["m_IsActive"] = act_val
                _save_typetree_and_sync_reader(go_obj, go_tree)
                if not act_val:
                    for cpid in go_comps.get(gp, []):
                        co = by_pid.get(cpid)
                        if co is not None and co.type.name == "MonoBehaviour":
                            try:
                                mbt = co.read_typetree()
                                if "m_Enabled" in mbt:
                                    mbt["m_Enabled"] = 0
                                    _save_typetree_and_sync_reader(co, mbt)
                            except Exception:
                                pass

            zz_cfg = ov.get("zigzag_trail")
            if isinstance(zz_cfg, dict):
                for cpid in go_comps.get(gp, []):
                    co = by_pid.get(cpid)
                    if co is None or co.type.name != "MonoBehaviour":
                        continue
                    try:
                        mbt = co.read_typetree()
                    except Exception:
                        continue
                    mb_changed = False
                    if "_straightDirection" in mbt:
                        for fk in (
                            "_ratePerSecond",
                            "_duration",
                            "_widthMin",
                            "_widthMax",
                            "_trailTimeMin",
                            "_trailTimeMax",
                            "_speedMin",
                            "_speedMax",
                            "_straightDistanceMin",
                            "_straightDistanceMax",
                            "_targetDistanceMin",
                            "_targetDistanceMax",
                            "_diagonalAngle",
                            "_diagonalDistanceMin",
                            "_diagonalDistanceMax",
                            "_diagonalTravelLimitMin",
                            "_diagonalTravelLimitMax",
                        ):
                            if fk in zz_cfg:
                                mbt[fk] = float(zz_cfg[fk])
                                mb_changed = True
                        for ik in ("_isInfinite", "_playOnEnable", "_followBattleBackground", "_diagonalAxisMode"):
                            if ik in zz_cfg:
                                mbt[ik] = int(zz_cfg[ik])
                                mb_changed = True
                        for vk in ("_straightDirection", "_spawnRangeMin", "_spawnRangeMax"):
                            if vk in zz_cfg:
                                v = zz_cfg[vk]
                                mbt[vk] = {"x": float(v[0]), "y": float(v[1]), "z": float(v[2])}
                                mb_changed = True
                    elif "_colorOverTrail" in mbt:
                        if "renderer_width" in zz_cfg:
                            mbt["_width"] = float(zz_cfg["renderer_width"])
                            mb_changed = True
                        if "renderer_duration" in zz_cfg:
                            mbt["_duration"] = float(zz_cfg["renderer_duration"])
                            mb_changed = True
                        if "renderer_order" in zz_cfg:
                            mbt["_orderInLayer"] = int(zz_cfg["renderer_order"])
                            mb_changed = True
                        if "color_keys" in zz_cfg or "alpha_keys" in zz_cfg:
                            _apply_unity_gradient_keys(
                                mbt["_colorOverTrail"],
                                color_keys=zz_cfg.get("color_keys"),
                                alpha_keys=zz_cfg.get("alpha_keys"),
                            )
                            mb_changed = True
                    if mb_changed:
                        _save_typetree_and_sync_reader(co, mbt)

            tp = go_to_tr.get(gp, 0)
            if tp in by_pid and any(k in ov for k in ("local_position", "local_euler", "local_scale")):
                tr_obj = by_pid[tp]
                tr_tree = tr_obj.read_typetree()
                if "local_position" in ov:
                    lp = ov["local_position"]
                    tr_tree["m_LocalPosition"] = {"x": float(lp[0]), "y": float(lp[1]), "z": float(lp[2])}
                if "local_euler" in ov:
                    le = ov["local_euler"]
                    tr_tree["m_LocalRotation"] = _euler_deg_to_unity_quat(float(le[0]), float(le[1]), float(le[2]))
                if "local_scale" in ov:
                    ls = ov["local_scale"]
                    tr_tree["m_LocalScale"] = {"x": float(ls[0]), "y": float(ls[1]), "z": float(ls[2])}
                _save_typetree_and_sync_reader(tr_obj, tr_tree)

            ps_obj = None
            psr_obj = None
            for cpid in go_comps.get(gp, []):
                co = by_pid.get(cpid)
                if co is None:
                    continue
                if co.type.name == "ParticleSystem":
                    ps_obj = co
                elif co.type.name == "ParticleSystemRenderer":
                    psr_obj = co

            if psr_obj is not None and any(
                k in ov
                for k in (
                    "renderer_enabled",
                    "renderer_max_particle_size",
                    "renderer_pivot",
                    "renderer_flip",
                    "renderer_velocity_scale",
                    "renderer_length_scale",
                    "renderer_camera_velocity_scale",
                    "renderer_render_alignment",
                    "renderer_material_pid",
                    "renderer_material_name",
                    "renderer_trail_material_pid",
                    "renderer_trail_material_name",
                    "renderer_render_mode",
                    "renderer_mesh_pid",
                    "renderer_sorting_layer_id",
                    "renderer_sorting_order",
                    "renderer_use_custom_vertex_streams",
                    "renderer_vertex_streams",
                )
            ):
                rt = psr_obj.read_typetree()
                if "renderer_enabled" in ov:
                    rt["m_Enabled"] = bool(ov["renderer_enabled"])
                if "renderer_max_particle_size" in ov:
                    rt["m_MaxParticleSize"] = float(ov["renderer_max_particle_size"])
                if "renderer_pivot" in ov:
                    rp = ov["renderer_pivot"]
                    rt["m_Pivot"] = {"x": float(rp[0]), "y": float(rp[1]), "z": float(rp[2])}
                if "renderer_flip" in ov:
                    rf = ov["renderer_flip"]
                    rt["m_Flip"] = {"x": float(rf[0]), "y": float(rf[1]), "z": float(rf[2])}
                if "renderer_velocity_scale" in ov:
                    rt["m_VelocityScale"] = float(ov["renderer_velocity_scale"])
                if "renderer_length_scale" in ov:
                    rt["m_LengthScale"] = float(ov["renderer_length_scale"])
                if "renderer_camera_velocity_scale" in ov:
                    rt["m_CameraVelocityScale"] = float(ov["renderer_camera_velocity_scale"])
                if "renderer_render_alignment" in ov:
                    rt["m_RenderAlignment"] = int(ov["renderer_render_alignment"])
                if "renderer_render_mode" in ov:
                    rt["m_RenderMode"] = int(ov["renderer_render_mode"])
                if "renderer_mesh_pid" in ov:
                    mesh_pid = int(ov["renderer_mesh_pid"])
                    rt["m_Mesh"] = {"m_FileID": 0, "m_PathID": mesh_pid}
                    if mesh_pid != 0:
                        if target_sf is None:
                            target_sf = psr_obj.assets_file
                        new_node_preload_pptrs.append((0, mesh_pid))
                        extra_pptrs_by_root.setdefault(root_gp, []).append((0, mesh_pid))
                if "renderer_sorting_layer_id" in ov:
                    rt["m_SortingLayerID"] = int(ov["renderer_sorting_layer_id"])
                if "renderer_sorting_order" in ov:
                    rt["m_SortingOrder"] = int(ov["renderer_sorting_order"])
                if "renderer_use_custom_vertex_streams" in ov:
                    rt["m_UseCustomVertexStreams"] = bool(ov["renderer_use_custom_vertex_streams"])
                if "renderer_vertex_streams" in ov:
                    rt["m_VertexStreams"] = [int(v) for v in ov["renderer_vertex_streams"]]

                def _register_mat_preload(mpid_val: int) -> None:
                    nonlocal target_sf
                    if target_sf is None:
                        target_sf = psr_obj.assets_file
                    mat_deps: list[tuple[int, int]] = [(0, mpid_val)]
                    mat_obj = by_pid.get(mpid_val)
                    if mat_obj is not None and mat_obj.type.name == "Material":
                        mt = mat_obj.read_typetree()
                        sh = mt.get("m_Shader") or {}
                        if int(sh.get("m_PathID", 0)) != 0:
                            mat_deps.append((int(sh.get("m_FileID", 0)), int(sh.get("m_PathID", 0))))
                        sp_props = mt.get("m_SavedProperties") or {}
                        t_envs = sp_props.get("m_TexEnvs") or []
                        for _tk, tv in (t_envs.items() if isinstance(t_envs, dict) else t_envs):
                            if isinstance(tv, dict):
                                tre = tv.get("m_Texture") or {}
                                if int(tre.get("m_PathID", 0)) != 0:
                                    mat_deps.append((int(tre.get("m_FileID", 0)), int(tre.get("m_PathID", 0))))
                    new_node_preload_pptrs.extend(mat_deps)
                    extra_pptrs_by_root.setdefault(root_gp, []).extend(mat_deps)

                resolved_mpid = 0
                if "renderer_material_pid" in ov:
                    resolved_mpid = int(ov["renderer_material_pid"])
                elif "renderer_material_name" in ov:
                    mname_key = str(ov["renderer_material_name"] or "").strip().lower()
                    resolved_mpid = mat_pid_by_name.get(mname_key, 0)
                if resolved_mpid != 0:
                    mats = list(rt.get("m_Materials") or [])
                    if mats:
                        mats[0] = {"m_FileID": 0, "m_PathID": resolved_mpid}
                    else:
                        mats = [{"m_FileID": 0, "m_PathID": resolved_mpid}]
                    rt["m_Materials"] = mats
                    _register_mat_preload(resolved_mpid)

                resolved_trail_mpid = 0
                if "renderer_trail_material_pid" in ov:
                    resolved_trail_mpid = int(ov["renderer_trail_material_pid"])
                elif "renderer_trail_material_name" in ov:
                    tmname_key = str(ov["renderer_trail_material_name"] or "").strip().lower()
                    resolved_trail_mpid = mat_pid_by_name.get(tmname_key, 0)
                if resolved_trail_mpid != 0:
                    mats = list(rt.get("m_Materials") or [])
                    if not mats:
                        mats = [{"m_FileID": 0, "m_PathID": 0}, {"m_FileID": 0, "m_PathID": resolved_trail_mpid}]
                    elif len(mats) == 1:
                        mats.append({"m_FileID": 0, "m_PathID": resolved_trail_mpid})
                    else:
                        mats[1] = {"m_FileID": 0, "m_PathID": resolved_trail_mpid}
                    rt["m_Materials"] = mats
                    _register_mat_preload(resolved_trail_mpid)

                _save_typetree_and_sync_reader(psr_obj, rt)

            if ps_obj is not None:
                pt = ps_obj.read_typetree()
                ps_changed = False
                im = pt.get("InitialModule") or {}

                if "ps_duration" in ov:
                    pt["lengthInSec"] = float(ov["ps_duration"])
                    ps_changed = True
                if "ps_looping" in ov:
                    pt["looping"] = bool(ov["ps_looping"])
                    ps_changed = True
                if "ps_prewarm" in ov:
                    pt["prewarm"] = bool(ov["ps_prewarm"])
                    ps_changed = True
                if "ps_play_on_awake" in ov:
                    pt["playOnAwake"] = bool(ov["ps_play_on_awake"])
                    ps_changed = True
                if "ps_move_with_transform" in ov:
                    pt["moveWithTransform"] = int(ov["ps_move_with_transform"])
                    ps_changed = True
                if "ps_scaling_mode" in ov:
                    pt["scalingMode"] = int(ov["ps_scaling_mode"])
                    ps_changed = True
                if "start_delay" in ov and isinstance(pt.get("startDelay"), dict):
                    _set_minmax_scalar(pt["startDelay"], ov["start_delay"])
                    ps_changed = True
                if "sub_module_enabled" in ov and isinstance(pt.get("SubModule"), dict):
                    pt["SubModule"]["enabled"] = bool(ov["sub_module_enabled"])
                    ps_changed = True
                if "uv_enabled" in ov and isinstance(pt.get("UVModule"), dict):
                    pt["UVModule"]["enabled"] = bool(ov["uv_enabled"])
                    ps_changed = True
                if "ps_max_particles" in ov:
                    im["maxNumParticles"] = int(ov["ps_max_particles"])
                    ps_changed = True
                if "start_lifetime" in ov:
                    _set_minmax_scalar(im["startLifetime"], ov["start_lifetime"])
                    ps_changed = True
                if "start_speed" in ov:
                    _set_minmax_scalar(im["startSpeed"], ov["start_speed"])
                    ps_changed = True
                if "size3D" in ov:
                    im["size3D"] = bool(ov["size3D"])
                    ps_changed = True
                if "start_size" in ov:
                    _set_minmax_scalar(im["startSize"], ov["start_size"])
                    ps_changed = True
                if "start_size_y" in ov:
                    _set_minmax_scalar(im["startSizeY"], ov["start_size_y"])
                    ps_changed = True
                if "start_size_z" in ov:
                    _set_minmax_scalar(im["startSizeZ"], ov["start_size_z"])
                    ps_changed = True
                if "start_rotation" in ov:
                    _set_minmax_scalar(im["startRotation"], ov["start_rotation"])
                    ps_changed = True
                if "start_color" in ov:
                    sc = ov["start_color"]
                    im["startColor"]["minMaxState"] = 0
                    im["startColor"]["maxColor"] = {
                        "r": float(sc[0]),
                        "g": float(sc[1]),
                        "b": float(sc[2]),
                        "a": float(sc[3]),
                    }
                    im["startColor"]["minColor"] = dict(im["startColor"]["maxColor"])
                    ps_changed = True
                if "start_color_random" in ov:
                    scr = ov["start_color_random"]
                    if isinstance(scr, (list, tuple)) and len(scr) >= 2:
                        c0, c1 = scr[0], scr[1]
                        im["startColor"]["minMaxState"] = 2
                        im["startColor"]["minColor"] = {
                            "r": float(c0[0]),
                            "g": float(c0[1]),
                            "b": float(c0[2]),
                            "a": float(c0[3]),
                        }
                        im["startColor"]["maxColor"] = {
                            "r": float(c1[0]),
                            "g": float(c1[1]),
                            "b": float(c1[2]),
                            "a": float(c1[3]),
                        }
                        ps_changed = True
                scg = ov.get("start_color_gradient")
                if isinstance(scg, dict):
                    im["startColor"]["minMaxState"] = 4 if scg.get("random", True) else 1
                    _apply_unity_gradient_keys(
                        im["startColor"]["maxGradient"],
                        color_keys=scg.get("color_keys"),
                        alpha_keys=scg.get("alpha_keys"),
                    )
                    ps_changed = True

                em_cfg = ov.get("emission")
                if isinstance(em_cfg, dict):
                    em = pt.get("EmissionModule") or {}
                    if "enabled" in em_cfg:
                        em["enabled"] = bool(em_cfg["enabled"])
                    if "rate_over_time" in em_cfg:
                        _set_minmax_scalar(em["rateOverTime"], em_cfg["rate_over_time"])
                    if "bursts" in em_cfg:
                        new_bursts = []
                        for b in em_cfg["bursts"] or []:
                            new_bursts.append(
                                {
                                    "time": float(b.get("time", 0.0)),
                                    "countCurve": {
                                        "minMaxState": 0,
                                        "scalar": float(b.get("count", 1.0)),
                                        "minScalar": float(b.get("count", 1.0)),
                                        "maxCurve": {"m_Curve": [], "m_PreInfinity": 2, "m_PostInfinity": 2, "m_RotationOrder": 4},
                                        "minCurve": {"m_Curve": [], "m_PreInfinity": 2, "m_PostInfinity": 2, "m_RotationOrder": 4},
                                    },
                                    "cycleCount": int(b.get("cycle_count", 1)),
                                    "repeatInterval": float(b.get("repeat_interval", 0.01)),
                                    "probability": float(b.get("probability", 1.0)),
                                }
                            )
                        em["m_Bursts"] = new_bursts
                        if "m_BurstCount" in em:
                            em["m_BurstCount"] = len(new_bursts)
                    pt["EmissionModule"] = em
                    ps_changed = True

                sh_cfg = ov.get("shape")
                if isinstance(sh_cfg, dict):
                    sh = pt.get("ShapeModule") or {}
                    if "enabled" in sh_cfg:
                        sh["enabled"] = bool(sh_cfg["enabled"])
                    if "type" in sh_cfg:
                        sh["type"] = int(sh_cfg["type"])
                    if "position" in sh_cfg:
                        sp = sh_cfg["position"]
                        sh["m_Position"] = {"x": float(sp[0]), "y": float(sp[1]), "z": float(sp[2])}
                    if "rotation" in sh_cfg:
                        sr = sh_cfg["rotation"]
                        sh["m_Rotation"] = {"x": float(sr[0]), "y": float(sr[1]), "z": float(sr[2])}
                    if "scale" in sh_cfg:
                        ss = sh_cfg["scale"]
                        sh["m_Scale"] = {"x": float(ss[0]), "y": float(ss[1]), "z": float(ss[2])}
                    if "radius" in sh_cfg and isinstance(sh.get("radius"), dict):
                        sh["radius"]["value"] = float(sh_cfg["radius"])
                    if "radius_thickness" in sh_cfg:
                        sh["radiusThickness"] = float(sh_cfg["radius_thickness"])
                    if "angle" in sh_cfg:
                        sh["angle"] = float(sh_cfg["angle"])
                    if "arc" in sh_cfg and isinstance(sh.get("arc"), dict):
                        sh["arc"]["value"] = float(sh_cfg["arc"])
                    if "arc_mode" in sh_cfg and isinstance(sh.get("arc"), dict):
                        sh["arc"]["mode"] = int(sh_cfg["arc_mode"])
                    if "align_to_direction" in sh_cfg:
                        sh["alignToDirection"] = bool(sh_cfg["align_to_direction"])
                    pt["ShapeModule"] = sh
                    ps_changed = True

                sm_cfg = ov.get("size_module")
                if isinstance(sm_cfg, dict):
                    sm = pt.get("SizeModule") or {}
                    sm["enabled"] = bool(sm_cfg.get("enabled", True))
                    if "separate_axes" in sm_cfg:
                        sm["separateAxes"] = bool(sm_cfg["separate_axes"])
                    for field_key, cfg_key in (("curve", "curve_x"), ("y", "curve_y"), ("z", "curve_z")):
                        if cfg_key in sm_cfg and sm_cfg[cfg_key]:
                            sm[field_key]["minMaxState"] = 1
                            sm[field_key]["scalar"] = float(sm_cfg.get(f"{cfg_key}_scalar", 1.0))
                            sm[field_key]["maxCurve"] = _build_unity_anim_curve(sm_cfg[cfg_key])
                    pt["SizeModule"] = sm
                    ps_changed = True

                cm_cfg = ov.get("color_module")
                if isinstance(cm_cfg, dict):
                    cm = pt.get("ColorModule") or {}
                    cm["enabled"] = bool(cm_cfg.get("enabled", True))
                    if cm_cfg.get("color_keys") is not None or cm_cfg.get("alpha_keys") is not None:
                        cm["gradient"]["minMaxState"] = 1
                        _apply_unity_gradient_keys(
                            cm["gradient"]["maxGradient"],
                            color_keys=cm_cfg.get("color_keys"),
                            alpha_keys=cm_cfg.get("alpha_keys"),
                        )
                    pt["ColorModule"] = cm
                    ps_changed = True

                rm_cfg = ov.get("rotation_module")
                if isinstance(rm_cfg, dict):
                    rm = pt.get("RotationModule") or {}
                    if "enabled" in rm_cfg:
                        rm["enabled"] = bool(rm_cfg["enabled"])
                    if "separate_axes" in rm_cfg:
                        rm["separateAxes"] = bool(rm_cfg["separate_axes"])
                    if "curve_points" in rm_cfg and rm_cfg["curve_points"] and isinstance(rm.get("curve"), dict):
                        rm["curve"]["minMaxState"] = 1
                        rm["curve"]["scalar"] = float(rm_cfg.get("curve_scalar", 1.0))
                        rm["curve"]["maxCurve"] = _build_unity_anim_curve(rm_cfg["curve_points"])
                    elif "curve" in rm_cfg and isinstance(rm.get("curve"), dict):
                        _set_minmax_scalar(rm["curve"], rm_cfg["curve"])
                    pt["RotationModule"] = rm
                    ps_changed = True

                nm_cfg = ov.get("noise_module")
                if isinstance(nm_cfg, dict):
                    nm = pt.get("NoiseModule") or {}
                    if "enabled" in nm_cfg:
                        nm["enabled"] = bool(nm_cfg["enabled"])
                    if "strength" in nm_cfg and isinstance(nm.get("strength"), dict):
                        _set_minmax_scalar(nm["strength"], nm_cfg["strength"])
                    if "frequency" in nm_cfg:
                        nm["frequency"] = float(nm_cfg["frequency"])
                    if "scroll_speed" in nm_cfg and isinstance(nm.get("scrollSpeed"), dict):
                        _set_minmax_scalar(nm["scrollSpeed"], nm_cfg["scroll_speed"])
                    pt["NoiseModule"] = nm
                    ps_changed = True

                vm_cfg = ov.get("velocity_module")
                if isinstance(vm_cfg, dict):
                    vm = pt.get("VelocityModule") or {}
                    vm["enabled"] = bool(vm_cfg.get("enabled", True))
                    for k_cfg, k_tree in (
                        ("x", "x"),
                        ("y", "y"),
                        ("z", "z"),
                        ("orbital_x", "orbitalX"),
                        ("orbital_y", "orbitalY"),
                        ("orbital_z", "orbitalZ"),
                        ("orbital_offset_x", "orbitalOffsetX"),
                        ("orbital_offset_y", "orbitalOffsetY"),
                        ("orbital_offset_z", "orbitalOffsetZ"),
                        ("radial", "radial"),
                        ("speed_modifier", "speedModifier"),
                    ):
                        if k_cfg in vm_cfg and isinstance(vm.get(k_tree), dict):
                            _set_minmax_scalar(vm[k_tree], vm_cfg[k_cfg])
                    if "in_world_space" in vm_cfg:
                        vm["inWorldSpace"] = bool(vm_cfg["in_world_space"])
                    pt["VelocityModule"] = vm
                    ps_changed = True

                tm_cfg = ov.get("trail_module")
                if isinstance(tm_cfg, dict):
                    tm = pt.get("TrailModule") or {}
                    tm["enabled"] = bool(tm_cfg.get("enabled", True))
                    if "mode" in tm_cfg:
                        tm["mode"] = int(tm_cfg["mode"])
                    if "ratio" in tm_cfg:
                        tm["ratio"] = float(tm_cfg["ratio"])
                    if "lifetime" in tm_cfg and isinstance(tm.get("lifetime"), dict):
                        _set_minmax_scalar(tm["lifetime"], tm_cfg["lifetime"])
                    if "min_vertex_distance" in tm_cfg:
                        tm["minVertexDistance"] = float(tm_cfg["min_vertex_distance"])
                    if "texture_mode" in tm_cfg:
                        tm["textureMode"] = int(tm_cfg["texture_mode"])
                    if "world_space" in tm_cfg:
                        tm["worldSpace"] = bool(tm_cfg["world_space"])
                    if "die_with_particles" in tm_cfg:
                        tm["dieWithParticles"] = bool(tm_cfg["die_with_particles"])
                    if "size_affects_width" in tm_cfg:
                        tm["sizeAffectsWidth"] = bool(tm_cfg["size_affects_width"])
                    if "size_affects_lifetime" in tm_cfg:
                        tm["sizeAffectsLifetime"] = bool(tm_cfg["size_affects_lifetime"])
                    if "inherit_particle_color" in tm_cfg:
                        tm["inheritParticleColor"] = bool(tm_cfg["inherit_particle_color"])
                    if "width_curve" in tm_cfg and tm_cfg["width_curve"] and isinstance(tm.get("widthOverTrail"), dict):
                        tm["widthOverTrail"]["minMaxState"] = 1
                        tm["widthOverTrail"]["scalar"] = float(tm_cfg.get("width_scalar", 1.0))
                        tm["widthOverTrail"]["maxCurve"] = _build_unity_anim_curve(tm_cfg["width_curve"])
                    elif "width_over_trail" in tm_cfg and isinstance(tm.get("widthOverTrail"), dict):
                        _set_minmax_scalar(tm["widthOverTrail"], tm_cfg["width_over_trail"])
                    for k_cfg, k_tree in (("color_over_trail", "colorOverTrail"), ("color_over_lifetime", "colorOverLifetime")):
                        g_cfg = tm_cfg.get(k_cfg)
                        if isinstance(g_cfg, dict) and isinstance(tm.get(k_tree), dict):
                            tm[k_tree]["minMaxState"] = 1
                            _apply_unity_gradient_keys(
                                tm[k_tree]["maxGradient"],
                                color_keys=g_cfg.get("color_keys"),
                                alpha_keys=g_cfg.get("alpha_keys"),
                            )
                    pt["TrailModule"] = tm
                    ps_changed = True

                cd_full = ov.get("custom_data")
                if isinstance(cd_full, dict):
                    cd = pt.get("CustomDataModule") or {}
                    cd["enabled"] = bool(cd_full.get("enabled", True))
                    if "mode0" in cd_full:
                        cd["mode0"] = int(cd_full["mode0"])
                    if "vector_component_count0" in cd_full:
                        cd["vectorComponentCount0"] = int(cd_full["vector_component_count0"])
                    for k_cfg, k_tree in (("v00", "vector0_0"), ("v01", "vector0_1"), ("v02", "vector0_2"), ("v03", "vector0_3")):
                        if k_cfg in cd_full and isinstance(cd.get(k_tree), dict):
                            _set_minmax_scalar(cd[k_tree], cd_full[k_cfg])
                    pt["CustomDataModule"] = cd
                    ps_changed = True

                cd_v02 = ov.get("custom_data_v02")
                if isinstance(cd_v02, dict):
                    cd = pt.get("CustomDataModule") or {}
                    cd["enabled"] = True
                    v02 = cd.get("vector0_2")
                    if isinstance(v02, dict):
                        if "curve" in cd_v02 and cd_v02["curve"]:
                            v02["minMaxState"] = 1
                            v02["scalar"] = float(cd_v02.get("scalar", 1.0))
                            v02["maxCurve"] = _build_unity_anim_curve(cd_v02["curve"])
                        elif "scalar" in cd_v02:
                            v02["minMaxState"] = 0
                            v02["scalar"] = float(cd_v02["scalar"])
                    pt["CustomDataModule"] = cd
                    ps_changed = True

                uv_sp_list = ov.get("uv_sprites")
                if isinstance(uv_sp_list, list) and uv_sp_list:
                    sp_entries: list[dict[str, Any]] = []
                    for idx_sp, sp_cfg in enumerate(uv_sp_list):
                        if not isinstance(sp_cfg, dict):
                            continue
                        res = _ensure_local_uv_sprite(sp_cfg, f"multi:{idx_sp}", ov_fx_dir)
                        if res is not None:
                            nt_pid, ns_pid = res
                            sp_entries.append({"sprite": {"m_FileID": 0, "m_PathID": ns_pid}})
                            new_node_preload_pptrs.extend([(0, ns_pid), (0, nt_pid)])
                            extra_pptrs_by_root.setdefault(root_gp, []).extend([(0, ns_pid), (0, nt_pid)])
                    if sp_entries:
                        uv = pt.get("UVModule") or {}
                        uv["enabled"] = True
                        uv["mode"] = 1
                        uv["sprites"] = sp_entries
                        if ov.get("uv_random_pick"):
                            _set_minmax_scalar(uv["frameOverTime"], [0.0, 0.9999])
                            _set_minmax_scalar(uv["startFrame"], 0.0)
                        pt["UVModule"] = uv
                        ps_changed = True

                uv_sp_cfg = ov.get("uv_sprite")
                if isinstance(uv_sp_cfg, dict) and uv_sp_cfg.get("file"):
                    res = _ensure_local_uv_sprite(uv_sp_cfg, suffix, ov_fx_dir)
                    if res is not None:
                        nt_pid, ns_pid = res
                        uv = pt.get("UVModule") or {}
                        uv["enabled"] = True
                        uv["mode"] = 1
                        uv["sprites"] = [{"sprite": {"m_FileID": 0, "m_PathID": ns_pid}}]
                        _set_minmax_scalar(uv["frameOverTime"], 0.0)
                        _set_minmax_scalar(uv["startFrame"], 0.0)
                        pt["UVModule"] = uv
                        new_node_preload_pptrs.extend([(0, ns_pid), (0, nt_pid)])
                        extra_pptrs_by_root.setdefault(root_gp, []).extend([(0, ns_pid), (0, nt_pid)])
                        ps_changed = True

                if ps_changed:
                    _save_typetree_and_sync_reader(ps_obj, pt)

            applied.append(suffix)

    if (new_node_preload_pptrs or extra_pptrs_by_root) and target_sf is not None:
        _sync_ab_preload_table_scoped(
            target_sf,
            ext_to_local_pid={},
            fallback_extra_pptr_list=None if scoped_root_pids is not None else new_node_preload_pptrs,
            extra_pptrs_by_container_asset_pid=extra_pptrs_by_root,
            scoped_root_pids=scoped_root_pids,
        )

    return applied


def _patch_fx_local_materials(
    env: Any,
    mat_specs: list[dict[str, Any]],
    *,
    warnings_out: list[str] | None = None,
) -> list[str]:
    """Patch color/float properties on local Materials inside env in-place (synced reader)."""
    if not mat_specs:
        return []

    by_name: dict[str, dict[str, Any]] = {}
    by_pid: dict[int, dict[str, Any]] = {}
    for s in mat_specs:
        if not isinstance(s, dict):
            continue
        raw_pid = s.get("path_id")
        if raw_pid not in (None, "", 0):
            by_pid[int(raw_pid)] = s
        raw_name = str(s.get("name") or "").strip().lower()
        if raw_name:
            by_name[raw_name] = s

    if not by_pid and not by_name:
        return []

    patched: list[str] = []
    for obj in env.objects:
        if obj.type.name != "Material":
            continue
        spec = by_pid.get(int(obj.path_id))
        mat_tree = None
        if spec is None and by_name:
            mat_tree = obj.read_typetree()
            mname = str(mat_tree.get("m_Name") or "").strip().lower()
            spec = by_name.get(mname)
        if spec is None:
            continue
        if mat_tree is None:
            mat_tree = obj.read_typetree()

        saved_props = mat_tree.get("m_SavedProperties") or {}
        changed = False

        color_ovs = spec.get("color_overrides") or {}
        if isinstance(color_ovs, dict) and color_ovs:
            colors = saved_props.get("m_Colors")
            if colors is None:
                colors = []
                saved_props["m_Colors"] = colors
            for cname, cvals in color_ovs.items():
                if not isinstance(cvals, (list, tuple)) or len(cvals) < 3:
                    continue
                alpha = float(cvals[3]) if len(cvals) >= 4 else 1.0
                cdict = {
                    "r": float(cvals[0]),
                    "g": float(cvals[1]),
                    "b": float(cvals[2]),
                    "a": alpha,
                }
                if isinstance(colors, dict):
                    colors[cname] = cdict
                else:
                    updated_c = False
                    for ci, pair in enumerate(colors):
                        if pair[0] == cname:
                            colors[ci] = (cname, cdict) if isinstance(pair, tuple) else [cname, cdict]
                            updated_c = True
                            break
                    if not updated_c:
                        colors.append((cname, cdict))
                changed = True

        float_ovs = spec.get("float_overrides") or {}
        if isinstance(float_ovs, dict) and float_ovs:
            floats = saved_props.get("m_Floats")
            if floats is None:
                floats = []
                saved_props["m_Floats"] = floats
            for fname, fval in float_ovs.items():
                fv = float(fval)
                if isinstance(floats, dict):
                    floats[fname] = fv
                else:
                    updated_f = False
                    for fi, pair in enumerate(floats):
                        if pair[0] == fname:
                            floats[fi] = (fname, fv) if isinstance(pair, tuple) else [fname, fv]
                            updated_f = True
                            break
                    if not updated_f:
                        floats.append((fname, fv))
                changed = True

        if changed:
            mat_tree["m_SavedProperties"] = saved_props
            _save_typetree_and_sync_reader(obj, mat_tree)
            patched.append(str(mat_tree.get("m_Name") or obj.path_id))

    return patched


def _patch_fx_local_textures(
    env: Any,
    tex_specs: list[dict[str, Any]],
    *,
    default_fx_dir: Path | None = None,
    skip_pids: set[int] | None = None,
    warnings_out: list[str] | None = None,
) -> list[str]:
    """Replace local Texture2D assets in-place (e.g. FX SpriteAtlas pages) with lossless RGBA32/DXT5 PNGs."""
    from PIL import Image
    from UnityPy.enums import TextureFormat

    if not tex_specs:
        return []

    ignored_pids = skip_pids or set()
    patched: list[str] = []

    for obj in env.objects:
        if obj.type.name != "Texture2D":
            continue
        opid = int(obj.path_id)
        if opid in ignored_pids:
            continue

        tex = None
        matched_spec: dict[str, Any] | None = None
        for s in tex_specs:
            if not isinstance(s, dict) or not str(s.get("file") or "").strip():
                continue
            raw_pid = s.get("path_id")
            if raw_pid not in (None, "", 0) and int(raw_pid) == opid:
                matched_spec = s
                break
            if tex is None:
                tex = obj.read()
            tname_low = str(getattr(tex, "m_Name", "") or "").strip().lower()
            raw_name = str(s.get("name") or "").strip().lower()
            if raw_name and tname_low == raw_name:
                matched_spec = s
                break
            raw_contains = str(s.get("name_contains") or "").strip().lower()
            if raw_contains and raw_contains in tname_low:
                matched_spec = s
                break

        if matched_spec is None:
            continue
        if tex is None:
            tex = obj.read()

        rel_f = str(matched_spec["file"]).strip()
        spec_fx_dir = Path(matched_spec["_fx_dir"]) if matched_spec.get("_fx_dir") else default_fx_dir
        src_p = _resolve_fx_file(rel_f, spec_fx_dir)
        if src_p is None:
            raise FileNotFoundError(f"本地 FX 贴图文件缺失：{rel_f}")

        with Image.open(src_p) as im:
            img = im.convert("RGBA")

        fmt_name = str(matched_spec.get("format") or "RGBA32").strip().upper()
        target_fmt = getattr(TextureFormat, fmt_name, None)
        if target_fmt is None:
            if warnings_out is not None:
                warnings_out.append(f"未知的本地 FX 贴图格式 '{fmt_name}'，已自动回退为 RGBA32。")
            target_fmt = TextureFormat.RGBA32

        sd = getattr(tex, "m_StreamData", None)
        if sd is not None:
            sd.offset = 0
            sd.size = 0
            sd.path = ""

        tex.set_image(img, target_format=target_fmt)
        tex.save()
        patched.append(str(getattr(tex, "m_Name", "") or opid))

    return patched


def _patch_fx_local_material_clones(
    env: Any,
    obj_by_pid: dict[int, Any],
    clone_specs: list[dict[str, Any]],
    *,
    default_fx_dir: Path | None = None,
    avoid_tex_pids: set[int] | None = None,
    warnings_out: list[str] | None = None,
) -> tuple[list[str], set[int]]:
    """Clone local Material assets inside env with custom RGBA32 textures, blend modes, colors, floats, and keywords."""
    if not clone_specs:
        return [], set()

    avoid = avoid_tex_pids or set()
    by_pid: dict[int, Any] = {int(o.path_id): o for o in env.objects}
    mat_by_name: dict[str, Any] = {}
    target_sf: Any = None
    tmpl_tex_or: Any = None
    for o in env.objects:
        if o.type.name == "Material":
            try:
                mt = o.read_typetree()
            except Exception:
                continue
            mn = str(mt.get("m_Name") or "").strip().lower()
            if mn:
                mat_by_name[mn] = o
            if target_sf is None:
                target_sf = o.assets_file
        elif o.type.name == "Texture2D":
            if tmpl_tex_or is None and int(o.path_id) not in avoid:
                tmpl_tex_or = o

    if target_sf is None or tmpl_tex_or is None:
        if warnings_out is not None:
            warnings_out.append("目标包缺少本地 Material 或 Texture2D 模板，已跳过 fx.clone_materials。")
        return [], set()

    used_pids = {int(pid) for pid in target_sf.objects.keys()}
    tex_cache: dict[tuple[str, str], int] = {}
    created_names: list[str] = []
    created_tex_pids: set[int] = set()
    preload_pptrs: list[tuple[int, int]] = []

    for idx_spec, spec in enumerate(clone_specs):
        if not isinstance(spec, dict):
            continue
        src_mat = None
        if spec.get("source_path_id") not in (None, "", 0):
            src_mat = by_pid.get(int(spec["source_path_id"]))
        if src_mat is None and spec.get("source_name"):
            src_mat = mat_by_name.get(str(spec["source_name"]).strip().lower())
        if src_mat is None or src_mat.type.name != "Material":
            if warnings_out is not None:
                warnings_out.append(
                    f"未找到克隆材质源模板（source_path_id={spec.get('source_path_id')}, "
                    f"source_name={spec.get('source_name')}），已跳过 {spec.get('name') or idx_spec}。"
                )
            continue

        spec_fx_dir = Path(spec["_fx_dir"]) if spec.get("_fx_dir") else default_fx_dir
        new_name = str(spec.get("name") or f"CustomLocalMat_{idx_spec}").strip()
        seed_mat = int(hashlib.sha256(f"local_mat_clone:{new_name}:{idx_spec}".encode("utf-8")).hexdigest()[:12], 16)
        new_mat_pid = _allocate_unused_pid(used_pids, seed_mat)
        nm_or = _clone_serialized_object(target_sf, src_mat, new_mat_pid)
        mat_tree = copy.deepcopy(src_mat.read_typetree())
        mat_tree["m_Name"] = new_name

        if "render_queue" in spec:
            mat_tree["m_CustomRenderQueue"] = int(spec["render_queue"])

        kw_remove = {str(k) for k in (spec.get("keywords_remove") or [])}
        kw_add = [str(k) for k in (spec.get("keywords_add") or [])]
        if kw_remove or kw_add:
            cur_kws = [k for k in (mat_tree.get("m_ValidKeywords") or []) if k not in kw_remove]
            for k in kw_add:
                if k not in cur_kws:
                    cur_kws.append(k)
            mat_tree["m_ValidKeywords"] = cur_kws

        saved_props = mat_tree.get("m_SavedProperties") or {}

        tex_ovs = spec.get("tex_overrides") or {}
        if isinstance(tex_ovs, dict) and tex_ovs:
            tex_envs = saved_props.get("m_TexEnvs")
            if tex_envs is None:
                tex_envs = []
                saved_props["m_TexEnvs"] = tex_envs
            for slot_name, tcfg in tex_ovs.items():
                if not isinstance(tcfg, dict) or not tcfg.get("file"):
                    continue
                rel_f = str(tcfg["file"]).strip()
                src_p = _resolve_fx_file(rel_f, spec_fx_dir)
                if src_p is None:
                    raise FileNotFoundError(f"克隆材质贴图文件缺失：{rel_f}")
                t_asset_name = str(tcfg.get("name") or src_p.stem)
                ckey = (str(src_p.resolve()).lower(), t_asset_name)
                if ckey in tex_cache:
                    nt_pid = tex_cache[ckey]
                else:
                    t_seed = int(
                        hashlib.sha256(f"local_mat_tex:{t_asset_name}:{src_p.name}".encode("utf-8")).hexdigest()[:12],
                        16,
                    )
                    nt_pid, _ = _create_local_fx_texture_and_sprite(
                        target_sf,
                        obj_by_pid,
                        None,
                        tmpl_tex_or,
                        used_pids,
                        src_p,
                        asset_name=t_asset_name,
                        seed=t_seed,
                        create_sprite=False,
                    )
                    tex_cache[ckey] = nt_pid
                    created_tex_pids.add(nt_pid)
                preload_pptrs.append((0, nt_pid))
                sc_xy = tcfg.get("scale") or [1.0, 1.0]
                of_xy = tcfg.get("offset") or [0.0, 0.0]
                new_tex_entry = {
                    "m_Texture": {"m_FileID": 0, "m_PathID": nt_pid},
                    "m_Scale": {"x": float(sc_xy[0]), "y": float(sc_xy[1])},
                    "m_Offset": {"x": float(of_xy[0]), "y": float(of_xy[1])},
                }
                if isinstance(tex_envs, dict):
                    tex_envs[slot_name] = new_tex_entry
                else:
                    found_s = False
                    for ti, pair in enumerate(tex_envs):
                        if pair[0] == slot_name:
                            tex_envs[ti] = (slot_name, new_tex_entry) if isinstance(pair, tuple) else [slot_name, new_tex_entry]
                            found_s = True
                            break
                    if not found_s:
                        tex_envs.append((slot_name, new_tex_entry))

        color_ovs = spec.get("color_overrides") or {}
        if isinstance(color_ovs, dict) and color_ovs:
            colors = saved_props.get("m_Colors")
            if colors is None:
                colors = []
                saved_props["m_Colors"] = colors
            for cname, cvals in color_ovs.items():
                if not isinstance(cvals, (list, tuple)) or len(cvals) < 3:
                    continue
                alpha = float(cvals[3]) if len(cvals) >= 4 else 1.0
                cdict = {"r": float(cvals[0]), "g": float(cvals[1]), "b": float(cvals[2]), "a": alpha}
                if isinstance(colors, dict):
                    colors[cname] = cdict
                else:
                    updated_c = False
                    for ci, pair in enumerate(colors):
                        if pair[0] == cname:
                            colors[ci] = (cname, cdict) if isinstance(pair, tuple) else [cname, cdict]
                            updated_c = True
                            break
                    if not updated_c:
                        colors.append((cname, cdict))

        float_ovs = spec.get("float_overrides") or {}
        if isinstance(float_ovs, dict) and float_ovs:
            floats = saved_props.get("m_Floats")
            if floats is None:
                floats = []
                saved_props["m_Floats"] = floats
            for fname, fval in float_ovs.items():
                fv = float(fval)
                if isinstance(floats, dict):
                    floats[fname] = fv
                else:
                    updated_f = False
                    for fi, pair in enumerate(floats):
                        if pair[0] == fname:
                            floats[fi] = (fname, fv) if isinstance(pair, tuple) else [fname, fv]
                            updated_f = True
                            break
                    if not updated_f:
                        floats.append((fname, fv))

        mat_tree["m_SavedProperties"] = saved_props
        _save_typetree_and_sync_reader(nm_or, mat_tree)
        obj_by_pid[new_mat_pid] = nm_or
        by_pid[new_mat_pid] = nm_or
        mat_by_name[new_name.lower()] = nm_or
        preload_pptrs.append((0, new_mat_pid))
        sh = mat_tree.get("m_Shader") or {}
        if int(sh.get("m_PathID", 0)) != 0:
            preload_pptrs.append((int(sh.get("m_FileID", 0)), int(sh.get("m_PathID", 0))))
        created_names.append(new_name)

    if preload_pptrs:
        _sync_ab_preload_table_scoped(target_sf, ext_to_local_pid={}, fallback_extra_pptr_list=preload_pptrs)

    return created_names, created_tex_pids


def _patch_fx_clone_nodes(
    env: Any,
    obj_by_pid: dict[int, Any],
    clone_specs: list[dict[str, Any]],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Clone template ParticleSystem GameObject trees and attach them under matching parent FX nodes."""
    if not clone_specs:
        return [], []

    (
        by_pid,
        go_name,
        go_comps,
        _comp_to_go,
        _tr_to_go,
        go_to_tr,
        _tr_children,
        path_by_gp,
        root_by_gp,
        _tr_parent,
    ) = _build_hierarchy_maps(env)

    target_sf: Any = None
    for o in env.objects:
        if o.type.name == "GameObject":
            target_sf = o.assets_file
            break
    if target_sf is None:
        return [], []

    used_pids = {int(pid) for pid in target_sf.objects.keys()}
    created_paths: list[str] = []
    follow_overrides: list[dict[str, Any]] = []
    all_new_pptrs: list[tuple[int, int]] = []
    extra_pptrs_by_root: dict[int, list[tuple[int, int]]] = {}

    for idx_spec, spec in enumerate(clone_specs):
        if not isinstance(spec, dict):
            continue
        parent_suffix = str(spec.get("parent_suffix") or "").strip().strip("/")
        tmpl_suffix = str(spec.get("template_suffix") or "").strip().strip("/")
        node_name = str(spec.get("name") or f"CustomFxNode_{idx_spec}").strip()
        if not parent_suffix or not tmpl_suffix or not node_name:
            continue

        ps_low = parent_suffix.lower()
        ts_low = tmpl_suffix.lower()
        parent_gps = [
            gp for gp, fp in path_by_gp.items() if fp.lower() == ps_low or fp.lower().endswith("/" + ps_low)
        ]
        tmpl_gp = next(
            (gp for gp, fp in path_by_gp.items() if fp.lower() == ts_low or fp.lower().endswith("/" + ts_low)),
            None,
        )
        if not parent_gps or tmpl_gp is None:
            continue

        tmpl_go_or = by_pid.get(tmpl_gp)
        tmpl_tr_or = by_pid.get(go_to_tr.get(tmpl_gp, 0))
        tmpl_ps_or = None
        tmpl_psr_or = None
        for cpid in go_comps.get(tmpl_gp, []):
            co = by_pid.get(cpid)
            if co is None:
                continue
            if co.type.name == "ParticleSystem":
                tmpl_ps_or = co
            elif co.type.name == "ParticleSystemRenderer":
                tmpl_psr_or = co
        if tmpl_go_or is None or tmpl_tr_or is None or tmpl_ps_or is None or tmpl_psr_or is None:
            continue

        for p_idx, parent_gp in enumerate(parent_gps):
            parent_tr_pid = go_to_tr.get(parent_gp, 0)
            parent_tr_or = by_pid.get(parent_tr_pid)
            parent_go_or = by_pid.get(parent_gp)
            if parent_tr_or is None or parent_go_or is None:
                continue

            parent_fp = path_by_gp[parent_gp]
            root_gp = root_by_gp.get(parent_gp, parent_gp)
            seed_base = int(
                hashlib.sha256(f"fx_clone_node:{parent_fp}/{node_name}:{idx_spec}:{p_idx}".encode("utf-8")).hexdigest()[:12],
                16,
            )
            new_go_pid = _allocate_unused_pid(used_pids, seed_base * 7 + 11)
            new_tr_pid = _allocate_unused_pid(used_pids, seed_base * 7 + 17)
            new_ps_pid = _allocate_unused_pid(used_pids, seed_base * 7 + 23)
            new_psr_pid = _allocate_unused_pid(used_pids, seed_base * 7 + 29)

            new_go_or = _clone_serialized_object(target_sf, tmpl_go_or, new_go_pid)
            new_tr_or = _clone_serialized_object(target_sf, tmpl_tr_or, new_tr_pid)
            new_ps_or = _clone_serialized_object(target_sf, tmpl_ps_or, new_ps_pid)
            new_psr_or = _clone_serialized_object(target_sf, tmpl_psr_or, new_psr_pid)

            parent_go_tree = parent_go_or.read_typetree()
            go_tree = copy.deepcopy(tmpl_go_or.read_typetree())
            go_tree["m_Name"] = node_name
            go_tree["m_IsActive"] = bool(spec.get("active", True))
            go_tree["m_Layer"] = int(spec.get("layer", parent_go_tree.get("m_Layer", 11)))
            go_tree["m_Component"] = [
                {"component": {"m_FileID": 0, "m_PathID": new_tr_pid}},
                {"component": {"m_FileID": 0, "m_PathID": new_ps_pid}},
                {"component": {"m_FileID": 0, "m_PathID": new_psr_pid}},
            ]
            _save_typetree_and_sync_reader(new_go_or, go_tree)

            tr_tree = copy.deepcopy(tmpl_tr_or.read_typetree())
            tr_tree["m_GameObject"] = {"m_FileID": 0, "m_PathID": new_go_pid}
            tr_tree["m_Father"] = {"m_FileID": 0, "m_PathID": parent_tr_pid}
            tr_tree["m_Children"] = []
            lp = spec.get("local_position") or [0.0, 0.0, 0.0]
            le = spec.get("local_euler") or [0.0, 0.0, 0.0]
            ls = spec.get("local_scale") or [1.0, 1.0, 1.0]
            tr_tree["m_LocalPosition"] = {"x": float(lp[0]), "y": float(lp[1]), "z": float(lp[2])}
            tr_tree["m_LocalRotation"] = _euler_deg_to_unity_quat(float(le[0]), float(le[1]), float(le[2]))
            tr_tree["m_LocalScale"] = {"x": float(ls[0]), "y": float(ls[1]), "z": float(ls[2])}
            _save_typetree_and_sync_reader(new_tr_or, tr_tree)

            parent_tr_tree = parent_tr_or.read_typetree()
            children = list(parent_tr_tree.get("m_Children") or [])
            children.append({"m_FileID": 0, "m_PathID": new_tr_pid})
            parent_tr_tree["m_Children"] = children
            _save_typetree_and_sync_reader(parent_tr_or, parent_tr_tree)

            ps_tree = copy.deepcopy(tmpl_ps_or.read_typetree())
            ps_tree["m_GameObject"] = {"m_FileID": 0, "m_PathID": new_go_pid}
            keep_mods_raw = spec.get("keep_template_modules", False)
            if keep_mods_raw is not True:
                keep_mod_set = (
                    {str(m) for m in keep_mods_raw}
                    if isinstance(keep_mods_raw, (list, tuple, set))
                    else set()
                )
                for mod_key in (
                    "SubModule",
                    "VelocityModule",
                    "ClampVelocityModule",
                    "ForceModule",
                    "NoiseModule",
                    "ShapeModule",
                    "ColorBySpeedModule",
                    "SizeBySpeedModule",
                    "RotationBySpeedModule",
                    "TrailModule",
                ):
                    if mod_key in keep_mod_set:
                        continue
                    if isinstance(ps_tree.get(mod_key), dict):
                        ps_tree[mod_key]["enabled"] = False
            if isinstance(ps_tree.get("UVModule"), dict) and spec.get("disable_template_uv", True):
                ps_tree["UVModule"]["enabled"] = False
            _save_typetree_and_sync_reader(new_ps_or, ps_tree)

            psr_tree = copy.deepcopy(tmpl_psr_or.read_typetree())
            psr_tree["m_GameObject"] = {"m_FileID": 0, "m_PathID": new_go_pid}
            if not spec.get("keep_template_pivot", False):
                psr_tree["m_Pivot"] = {"x": 0.0, "y": 0.0, "z": 0.0}
                psr_tree["m_Flip"] = {"x": 0.0, "y": 0.0, "z": 0.0}
            _save_typetree_and_sync_reader(new_psr_or, psr_tree)

            for npid, nor in (
                (new_go_pid, new_go_or),
                (new_tr_pid, new_tr_or),
                (new_ps_pid, new_ps_or),
                (new_psr_pid, new_psr_or),
            ):
                obj_by_pid[npid] = nor
                by_pid[npid] = nor

            node_pptrs = [(0, new_go_pid), (0, new_tr_pid), (0, new_ps_pid), (0, new_psr_pid)]
            all_new_pptrs.extend(node_pptrs)
            extra_pptrs_by_root.setdefault(root_gp, []).extend(node_pptrs)

            new_full_path = f"{parent_fp}/{node_name}"
            created_paths.append(new_full_path)

            ov_cfg = spec.get("override")
            if isinstance(ov_cfg, dict) and ov_cfg:
                ov_copy = copy.deepcopy(ov_cfg)
                ov_copy["path_suffix"] = new_full_path
                if spec.get("_fx_dir") and not ov_copy.get("_fx_dir"):
                    ov_copy["_fx_dir"] = spec["_fx_dir"]
                follow_overrides.append(ov_copy)

    if all_new_pptrs:
        _sync_ab_preload_table_scoped(
            target_sf,
            ext_to_local_pid={},
            fallback_extra_pptr_list=all_new_pptrs,
            extra_pptrs_by_container_asset_pid=extra_pptrs_by_root,
        )

    return created_paths, follow_overrides


class FXShadowPatchStage:
    """Patch UVModule shadow sprites using resolved host SD frames."""

    name = "fx_shadow"
    order = 50

    def apply(self, ctx: PatchContext) -> bool:
        plan = ctx.plan
        if not plan.custom_frames or not plan.fx_shadow_specs:
            return False
        resolve_fn = ctx.shared_state.get("resolve_edited_sd_frame")
        sd_meta = ctx.shared_state.get("sd_meta_by_name")
        standalone_by_tex = ctx.shared_state.get("standalone_by_tex_pid") or {}
        if resolve_fn is None or sd_meta is None:
            return False

        fx_replaced = _patch_fx_uv_shadow_sprites(
            ctx.env,
            plan.fx_shadow_specs,
            sd_meta,
            resolve_fn,
            plan.custom_frames,
            set(standalone_by_tex.keys()),
            obj_by_pid=ctx.obj_by_pid,
        )
        if fx_replaced:
            ctx.replaced_fx_sprites.extend(fx_replaced)
            return True
        return False


def _patch_fx_animation_clip_colors(
    env: Any,
    specs: list[dict[str, Any]],
) -> list[str]:
    """Recolor material color curves inside AnimationClips (both ConstantClip and StreamedClip)."""
    if not specs:
        return []

    by_clip: dict[str, list[dict[str, Any]]] = {}
    for spec in specs:
        cname = str(spec.get("clip_name") or "").strip()
        ovs = spec.get("overrides")
        if cname and isinstance(ovs, list) and ovs:
            by_clip.setdefault(cname, []).extend(ovs)
    if not by_clip:
        return []

    patched_clips: list[str] = []
    for obj in env.objects:
        if obj.type.name != "AnimationClip":
            continue
        tree = obj.read_typetree()
        cname = str(tree.get("m_Name") or "")
        ovs = by_clip.get(cname)
        if not ovs:
            continue

        # Build lookup: (path_crc, attr_crc) -> (channel_idx, spec_entry)
        target_map: dict[tuple[int, int], tuple[int, dict[str, Any]]] = {}
        for ov in ovs:
            path_str = str(ov.get("path") or "")
            prop = str(ov.get("property") or "").strip()
            if not prop:
                continue
            p_crc = (zlib.crc32(path_str.encode("utf-8")) & 0xFFFFFFFF) if path_str else 0
            h28 = zlib.crc32(prop.encode("utf-8")) & 0x0FFFFFFF
            for ch in range(4):
                target_map[(p_crc, h28 | (ch << 28))] = (ch, ov)
                target_map[(p_crc, h28 | ((ch + 4) << 28))] = (ch, ov)

        mc = ((tree.get("m_MuscleClip") or {}).get("m_Clip") or {}).get("data")
        gb = (tree.get("m_ClipBindingConstant") or {}).get("genericBindings") or []
        if not isinstance(mc, dict) or not gb:
            continue

        s_clip = mc.get("m_StreamedClip") or {}
        d_clip = mc.get("m_DenseClip") or {}
        c_clip = mc.get("m_ConstantClip") or {}
        s_cnt = int(s_clip.get("curveCount") or 0)
        d_cnt = int(d_clip.get("m_CurveCount") or 0)
        c_data = list(c_clip.get("data") or [])
        s_u32 = list(s_clip.get("data") or [])

        # Map each curve slot -> (channel_idx, ov) if targeted
        const_updates: dict[int, float] = {}
        stream_updates: dict[int, tuple[int, dict[str, Any]]] = {}
        slot_idx = 0
        for b in gb:
            attr = int(b.get("attribute") or 0)
            p_crc = int(b.get("path") or 0)
            n_ch = 3 if attr in (1, 3, 4) else (4 if attr == 2 else 1)
            if n_ch == 1:
                hit = target_map.get((p_crc, attr))
                if hit is not None:
                    ch_i, ov = hit
                    if slot_idx < s_cnt:
                        stream_updates[slot_idx] = (ch_i, ov)
                    elif slot_idx >= s_cnt + d_cnt:
                        ci = slot_idx - s_cnt - d_cnt
                        col = ov.get("color")
                        if isinstance(col, (list, tuple)) and ch_i < len(col):
                            const_updates[ci] = float(col[ch_i])
                        elif isinstance(ov.get("keyframes"), list) and ov["keyframes"]:
                            kf_col = ov["keyframes"][-1][1]
                            if isinstance(kf_col, (list, tuple)) and ch_i < len(kf_col):
                                const_updates[ci] = float(kf_col[ch_i])
            slot_idx += n_ch

        changed = False
        if const_updates:
            for ci, val in const_updates.items():
                if 0 <= ci < len(c_data):
                    c_data[ci] = float(val)
                    changed = True
            c_clip["data"] = c_data

        if stream_updates and s_u32:
            raw = struct.pack(f"<{len(s_u32)}I", *s_u32)
            frames: list[tuple[float, list[list[Any]]]] = []
            pos = 0
            while pos + 8 <= len(raw):
                t_val, cnt = struct.unpack_from("<fI", raw, pos)
                pos += 8
                entries: list[list[Any]] = []
                for _ in range(cnt):
                    if pos + 20 > len(raw):
                        break
                    c_idx, c0, c1, c2, c3 = struct.unpack_from("<Iffff", raw, pos)
                    pos += 20
                    entries.append([c_idx, c0, c1, c2, c3])
                frames.append((t_val, entries))

            # Collect frame indices per targeted stream curve
            curve_occ: dict[int, list[tuple[int, float, list[Any]]]] = {}
            for fi, (t_val, entries) in enumerate(frames):
                for ent in entries:
                    if ent[0] in stream_updates:
                        curve_occ.setdefault(ent[0], []).append((fi, t_val, ent))

            stream_changed = False
            for c_idx, occs in curve_occ.items():
                ch_i, ov = stream_updates[c_idx]
                real_occs = [(fi, t_val, ent) for fi, t_val, ent in occs if abs(t_val) < 1e10]
                if not real_occs:
                    continue
                kfs = ov.get("keyframes")
                flat_col = ov.get("color")
                vals: list[float] = []
                for k_i, (_, t_val, _) in enumerate(real_occs):
                    v_out: float | None = None
                    if isinstance(kfs, list) and kfs:
                        best = min(kfs, key=lambda item: abs(float(item[0]) - float(t_val)))
                        if isinstance(best[1], (list, tuple)) and ch_i < len(best[1]):
                            v_out = float(best[1][ch_i])
                    elif isinstance(flat_col, (list, tuple)) and ch_i < len(flat_col):
                        v_out = float(flat_col[ch_i])
                    if v_out is None:
                        v_out = float(real_occs[k_i][2][4])
                    vals.append(v_out)

                # Update real frames with exact smooth Hermite coefficients
                for k_i, (_, t_val, ent) in enumerate(real_occs):
                    v0 = vals[k_i]
                    if k_i + 1 < len(real_occs):
                        dt = float(real_occs[k_i + 1][1]) - float(t_val)
                        dv = vals[k_i + 1] - v0
                        if dt > 1e-6:
                            ent[1] = float(-2.0 * dv / (dt * dt * dt))
                            ent[2] = float(3.0 * dv / (dt * dt))
                            ent[3] = 0.0
                            ent[4] = float(v0)
                        else:
                            ent[1], ent[2], ent[3], ent[4] = 0.0, 0.0, 0.0, float(v0)
                    else:
                        ent[1], ent[2], ent[3], ent[4] = 0.0, 0.0, 0.0, float(v0)
                # Update sentinel frames (-inf / +inf)
                for _, t_val, ent in occs:
                    if t_val <= -1e10:
                        ent[1], ent[2], ent[3], ent[4] = 0.0, 0.0, 0.0, float(vals[0])
                    elif t_val >= 1e10:
                        ent[1], ent[2], ent[3], ent[4] = 0.0, 0.0, 0.0, float(vals[-1])
                stream_changed = True
                changed = True

            if stream_changed:
                out_chunks: list[bytes] = []
                for t_val, entries in frames:
                    out_chunks.append(struct.pack("<fI", float(t_val), len(entries)))
                    for c_idx, c0, c1, c2, c3 in entries:
                        out_chunks.append(struct.pack("<Iffff", int(c_idx), float(c0), float(c1), float(c2), float(c3)))
                out_raw = b"".join(out_chunks)
                s_clip["data"] = list(struct.unpack(f"<{len(out_raw) // 4}I", out_raw))

        if changed:
            _save_typetree_and_sync_reader(obj, tree)
            patched_clips.append(cname)

    return patched_clips


class AdvancedFXPatchStage:
    """Apply personality-level advanced FX (custom_sprites, custom_materials, clone_materials, clone_nodes, node_overrides, local_materials, local_textures, clip_color_overrides)."""

    name = "advanced_fx"
    order = 55

    def apply(self, ctx: PatchContext) -> bool:
        plan = ctx.plan
        if not (
            plan.fx_custom_sprites
            or plan.fx_custom_materials
            or plan.fx_clone_materials
            or plan.fx_clone_nodes
            or plan.fx_local_materials
            or plan.fx_local_textures
            or plan.fx_node_overrides
            or plan.fx_clip_color_overrides
        ):
            return False

        standalone_by_tex = ctx.shared_state.get("standalone_by_tex_pid") or {}
        avoid_tids = set(standalone_by_tex.keys())
        pre_existing_tex_pids = (
            {int(o.path_id) for o in ctx.env.objects if o.type.name == "Texture2D"}
            if plan.fx_local_textures
            else set()
        )
        modified = False

        if plan.fx_custom_sprites:
            sp_rep = _patch_fx_custom_sprites(
                ctx.env,
                ctx.obj_by_pid,
                plan.fx_custom_sprites,
                avoid_tex_pids=avoid_tids,
                warnings_out=ctx.warnings,
            )
            if sp_rep:
                ctx.replaced_fx_sprites.extend(sp_rep)
                modified = True

        if plan.fx_custom_materials:
            mat_rep = _patch_fx_custom_materials(
                ctx.env,
                ctx.obj_by_pid,
                plan.fx_custom_materials,
                ctx.resolve_external_bundle,
                warnings_out=ctx.warnings,
            )
            if mat_rep:
                ctx.replaced_fx_materials.extend(mat_rep)
                modified = True

        cloned_mat_tex_pids: set[int] = set()
        if plan.fx_clone_materials:
            cm_local_names, cloned_mat_tex_pids = _patch_fx_local_material_clones(
                ctx.env,
                ctx.obj_by_pid,
                plan.fx_clone_materials,
                avoid_tex_pids=avoid_tids,
                warnings_out=ctx.warnings,
            )
            if cm_local_names:
                ctx.cloned_fx_materials.extend(cm_local_names)
                modified = True

        cloned_node_follow_ovs: list[dict[str, Any]] = []
        if plan.fx_clone_nodes:
            cn_paths, cloned_node_follow_ovs = _patch_fx_clone_nodes(
                ctx.env,
                ctx.obj_by_pid,
                plan.fx_clone_nodes,
            )
            if cn_paths:
                ctx.cloned_fx_nodes.extend(cn_paths)
                modified = True

        effective_node_overrides = [*plan.fx_node_overrides, *cloned_node_follow_ovs]
        if effective_node_overrides:
            ov_rep = _patch_fx_node_overrides(
                ctx.env,
                ctx.obj_by_pid,
                effective_node_overrides,
                avoid_tex_pids=avoid_tids | cloned_mat_tex_pids,
                warnings_out=ctx.warnings,
            )
            if ov_rep:
                ctx.applied_fx_node_overrides.extend(ov_rep)
                modified = True

        if plan.fx_local_materials:
            lm_rep = _patch_fx_local_materials(
                ctx.env,
                plan.fx_local_materials,
                warnings_out=ctx.warnings,
            )
            if lm_rep:
                ctx.replaced_fx_materials.extend(lm_rep)
                modified = True

        if plan.fx_local_textures:
            newly_cloned_tex_pids = (
                {int(o.path_id) for o in ctx.env.objects if o.type.name == "Texture2D"}
                - pre_existing_tex_pids
            ) | cloned_mat_tex_pids
            lt_rep = _patch_fx_local_textures(
                ctx.env,
                plan.fx_local_textures,
                skip_pids=newly_cloned_tex_pids,
                warnings_out=ctx.warnings,
            )
            if lt_rep:
                ctx.replaced_fx_textures.extend(lt_rep)
                modified = True

        if plan.fx_clip_color_overrides:
            clip_rep = _patch_fx_animation_clip_colors(
                ctx.env,
                plan.fx_clip_color_overrides,
            )
            if clip_rep:
                ctx.patched_fx_clips.extend(clip_rep)
                modified = True

        return modified


class SharedFXPatchStage:
    """
    Apply whitelist-isolated shared bundle FX patches (e.g. s8_a1c10p3_buf, s8_a1c10p3_battleeffect).
    Strictly honors scope_prefabs so non-whitelisted prefabs (Fx_Mon_*, GoldenShield*) stay 100% untouched.
    """

    name = "shared_fx"
    order = 60

    def apply(self, ctx: PatchContext) -> bool:
        plan = ctx.plan
        if not plan.shared_fx_patches:
            return False

        # Group by unique patch spec object so multi-prefab patches run once per spec group
        grouped_specs: dict[int, tuple[dict[str, Any], list[str]]] = {}
        for prefab_key, spec_list in plan.shared_fx_patches.items():
            for spec in spec_list:
                if not isinstance(spec, dict):
                    continue
                sid = id(spec)
                if sid not in grouped_specs:
                    grouped_specs[sid] = (spec, [])
                if prefab_key not in grouped_specs[sid][1]:
                    grouped_specs[sid][1].append(prefab_key)

        modified = False
        qlabel = plan.target_key.bundle_query or plan.bundle_record.bundle_filename

        for spec, claimed_prefabs in grouped_specs.values():
            raw_scopes = spec.get("scope_prefabs") or spec.get("keep_container_prefabs") or claimed_prefabs
            scopes = [str(s).strip() for s in raw_scopes if str(s).strip()]
            if not scopes or any(s == "*" for s in scopes):
                ctx.warnings.append(
                    f"共享特效包 [{qlabel}] 补丁缺少明确的 scope_prefabs 白名单（禁止通配符 *），已按安全红线跳过。"
                )
                continue

            allowed_roots, allowed_gos, allowed_comps = _resolve_scoped_prefab_targets(ctx.env, scopes)
            if not allowed_roots:
                ctx.warnings.append(
                    f"共享特效包 [{qlabel}] 中未匹配到白名单 Prefab（{', '.join(scopes[:3])}...），已安全跳过。"
                )
                continue

            spec_fx_dir = Path(spec["_fx_dir"]) if spec.get("_fx_dir") else None
            sp_specs = list(spec.get("custom_sprites") or spec.get("fx_custom_sprites") or [])
            mat_specs = list(spec.get("custom_materials") or spec.get("fx_custom_materials") or [])
            node_ovs = list(spec.get("node_overrides") or spec.get("fx_node_overrides") or [])

            if sp_specs:
                sp_rep = _patch_fx_custom_sprites(
                    ctx.env,
                    ctx.obj_by_pid,
                    sp_specs,
                    default_fx_dir=spec_fx_dir,
                    allowed_comp_pids=allowed_comps,
                    scoped_root_pids=allowed_roots,
                    warnings_out=ctx.warnings,
                )
                if sp_rep:
                    ctx.replaced_fx_sprites.extend(f"{qlabel}:{x}" for x in sp_rep)
                    modified = True

            if mat_specs:
                mat_rep = _patch_fx_custom_materials(
                    ctx.env,
                    ctx.obj_by_pid,
                    mat_specs,
                    ctx.resolve_external_bundle,
                    default_fx_dir=spec_fx_dir,
                    allowed_comp_pids=allowed_comps,
                    scoped_root_pids=allowed_roots,
                    warnings_out=ctx.warnings,
                )
                if mat_rep:
                    ctx.replaced_fx_materials.extend(f"{qlabel}:{x}" for x in mat_rep)
                    modified = True

            if node_ovs:
                ov_rep = _patch_fx_node_overrides(
                    ctx.env,
                    ctx.obj_by_pid,
                    node_ovs,
                    default_fx_dir=spec_fx_dir,
                    allowed_go_pids=allowed_gos,
                    scoped_root_pids=allowed_roots,
                    warnings_out=ctx.warnings,
                )
                if ov_rep:
                    ctx.applied_fx_node_overrides.extend(f"{qlabel}:{x}" for x in ov_rep)
                    modified = True

        return modified


# Backward-compatible alias for any external callers referencing the old stage name
ExtraEffectHookStage = SharedFXPatchStage
