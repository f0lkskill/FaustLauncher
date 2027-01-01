from __future__ import annotations

import re
import struct
from collections import Counter
from pathlib import Path
from typing import Any

from PIL import Image, ImageEnhance, ImageFilter

from .atlas_packer import pack_sprite_atlas_with_repack, safe_writable_texture_format

UNITY_PATH_SP_RENDERER = 1257685109
UNITY_PATH_SP_EFFECT = 955408368
SD_EXPANSION_PAD = 256

_STANDARD_SPRITE_CHANNELS = [
    {"stream": 0, "offset": 0, "format": 0, "dimension": 3},
    {"stream": 0, "offset": 0, "format": 0, "dimension": 0},
    {"stream": 0, "offset": 0, "format": 0, "dimension": 0},
    {"stream": 0, "offset": 0, "format": 0, "dimension": 0},
    {"stream": 1, "offset": 0, "format": 0, "dimension": 2},
    {"stream": 0, "offset": 0, "format": 0, "dimension": 0},
    {"stream": 0, "offset": 0, "format": 0, "dimension": 0},
    {"stream": 0, "offset": 0, "format": 0, "dimension": 0},
    {"stream": 0, "offset": 0, "format": 0, "dimension": 0},
    {"stream": 0, "offset": 0, "format": 0, "dimension": 0},
    {"stream": 0, "offset": 0, "format": 0, "dimension": 0},
    {"stream": 0, "offset": 0, "format": 0, "dimension": 0},
    {"stream": 0, "offset": 0, "format": 0, "dimension": 0},
    {"stream": 0, "offset": 0, "format": 0, "dimension": 0},
]


def _natural_sort_key(text: str) -> list[int | str]:
    return [int(tok) if tok.isdigit() else tok.lower() for tok in re.split(r"(\d+)", text)]


def _norm_render_data_key(k: Any) -> tuple[tuple[Any, ...], Any]:
    first = k["first"] if isinstance(k, dict) else k[0]
    second = k["second"] if isinstance(k, dict) else k[1]
    f_tup = tuple(first.values()) if isinstance(first, dict) else tuple(first)
    return (f_tup, second)


def _collect_local_pptrs(val: Any) -> list[int]:
    refs: list[int] = []
    if isinstance(val, dict):
        if "m_PathID" in val and "m_FileID" in val:
            if int(val.get("m_FileID", 0)) == 0 and int(val.get("m_PathID", 0)) != 0:
                refs.append(int(val["m_PathID"]))
        for child in val.values():
            refs.extend(_collect_local_pptrs(child))
    elif isinstance(val, list):
        for item in val:
            refs.extend(_collect_local_pptrs(item))
    return refs


def _detect_bundle_vanilla_appearances(env: Any) -> list[str]:
    found: list[str] = []
    seen_low: set[str] = set()
    for obj in env.objects:
        if obj.type.name != "AssetBundle":
            continue
        ab_tree = obj.read_typetree()
        for cname, _ in ab_tree.get("m_Container") or []:
            low_c = str(cname).lower()
            if "appearance" in low_c and low_c.endswith(".prefab"):
                stem = Path(str(cname)).stem
                if stem.lower() not in seen_low:
                    seen_low.add(stem.lower())
                    found.append(stem)
    return found


def _extract_char_tags_from_atlas_name(pid_str: str, sa_name: str) -> list[str]:
    tags: list[str] = []
    m_tag = re.match(rf"^{re.escape(pid_str)}_(.+?)_(?:SD)?Atlas$", sa_name)
    if not m_tag:
        return tags
    raw_tag = m_tag.group(1)
    if raw_tag:
        tags.append(raw_tag)
        parts = raw_tag.split("_")
        if len(parts) >= 2 and len(parts) % 2 == 0:
            half = len(parts) // 2
            if parts[:half] == parts[half:]:
                dedup_tag = "_".join(parts[:half])
                if dedup_tag and dedup_tag not in tags:
                    tags.append(dedup_tag)
    return tags


def _extract_char_tag_from_appearance_name(pid_str: str, app_name: str) -> str:
    m = re.match(rf"^{re.escape(pid_str)}_(.+?)Appearance$", app_name)
    if not m:
        return ""
    return m.group(1).strip("_")


def _collect_appearance_clip_sources(
    env: Any,
    pid_str: str,
    allow_fallback: bool = True,
) -> dict[int, list[str]]:
    by_pid: dict[int, Any] = {int(o.path_id): o for o in env.objects}

    preferred_go_pids: set[int] = set()
    for obj in env.objects:
        if obj.type.name != "AssetBundle":
            continue
        ab_tree = obj.read_typetree()
        for cname, entry in ab_tree.get("m_Container") or []:
            low_c = str(cname).lower()
            if pid_str in low_c and ("appearance" in low_c or "prefab/sd" in low_c):
                asset_ref = entry.get("asset") or {}
                if int(asset_ref.get("m_FileID", 0)) == 0 and int(asset_ref.get("m_PathID", 0)) != 0:
                    preferred_go_pids.add(int(asset_ref["m_PathID"]))

    primary_apps: list[dict[str, Any]] = []
    fallback_apps: list[dict[str, Any]] = []
    for obj in env.objects:
        if obj.type.name != "MonoBehaviour":
            continue
        try:
            tree = obj.read_typetree()
        except Exception:
            continue
        if not isinstance(tree, dict) or "motionList" not in tree or "_anim" not in tree:
            continue
        go_pid = int((tree.get("m_GameObject") or {}).get("m_PathID", 0))
        go_obj = by_pid.get(go_pid)
        go_name = str(go_obj.read().m_Name) if go_obj is not None and go_obj.type.name == "GameObject" else ""
        if go_pid in preferred_go_pids or pid_str in go_name:
            primary_apps.append(tree)
        else:
            fallback_apps.append(tree)

    targets = primary_apps if primary_apps else (fallback_apps if allow_fallback else [])
    clip_sources: dict[int, list[str]] = {}
    if not targets:
        return clip_sources

    def trace_from_root(root_pid: int, source_label: str) -> None:
        queue: list[int] = [root_pid]
        visited: set[int] = set()
        while queue:
            cur_pid = queue.pop(0)
            if cur_pid in visited or cur_pid == 0:
                continue
            visited.add(cur_pid)
            cur_obj = by_pid.get(cur_pid)
            if cur_obj is None:
                continue
            tname = cur_obj.type.name
            if tname == "AnimationClip":
                clip_sources.setdefault(cur_pid, []).append(source_label)
            elif tname in ("MonoBehaviour", "AnimatorController", "AnimatorOverrideController", "Animator"):
                try:
                    sub_tree = cur_obj.read_typetree()
                except Exception:
                    continue
                for npid in _collect_local_pptrs(sub_tree):
                    if npid not in visited:
                        queue.append(npid)

    for app_tree in targets:
        anim_ref = app_tree.get("_anim") or {}
        if int(anim_ref.get("m_FileID", 0)) == 0 and int(anim_ref.get("m_PathID", 0)) != 0:
            trace_from_root(int(anim_ref["m_PathID"]), "Animator")

        for motion in app_tree.get("motionList") or []:
            for tl_ref in motion.get("timelineAssets") or []:
                if int(tl_ref.get("m_FileID", 0)) != 0 or int(tl_ref.get("m_PathID", 0)) == 0:
                    continue
                tl_pid = int(tl_ref["m_PathID"])
                tl_obj = by_pid.get(tl_pid)
                tl_label = "Timeline"
                if tl_obj is not None:
                    try:
                        tl_label = str(tl_obj.read_typetree().get("m_Name") or tl_label)
                    except Exception:
                        pass
                trace_from_root(tl_pid, tl_label)

    return clip_sources


def _decode_clip_sprite_timelines(
    env: Any,
    char_tags: list[str],
    pid_str: str,
    packed_sprite_pids: set[int],
    reachable_clip_sources: dict[int, list[str]] | None = None,
    partner_sprite_pids: set[int] | None = None,
    partner_char_tags: list[str] | None = None,
    *,
    is_partner: bool = False,
) -> tuple[list[dict[str, Any]], dict[int, int]]:
    """
    Decode SpriteRenderer timelines from AnimationClips.
    When is_partner=True, also scans ALL SpriteRenderer PPtr tracks in host clips
    to discover standalone partner combo sprites (ignoring host's own packed sprites).
    """
    raw_clips: list[dict[str, Any]] = []
    standalone_first_seen: dict[int, int] = {}
    order_counter = 0

    for obj in env.objects:
        if obj.type.name != "AnimationClip":
            continue
        tree = obj.read_typetree()
        cname = str(tree.get("m_Name") or "")
        cpid = int(obj.path_id)
        matches_own_tag = bool(char_tags) and any(cname.startswith(f"{tag}_") for tag in char_tags)
        matches_partner_tag = bool(partner_char_tags) and any(
            cname.startswith(f"{ptag}_") for ptag in partner_char_tags
        )

        if not is_partner:
            if matches_partner_tag and not matches_own_tag:
                continue
            in_appearance = bool(reachable_clip_sources and cpid in reachable_clip_sources)
            if char_tags:
                if not matches_own_tag and not in_appearance:
                    continue
            elif reachable_clip_sources:
                if not in_appearance:
                    continue
            elif pid_str not in cname:
                continue

        mc = tree.get("m_MuscleClip") or {}
        stop_time = float(mc.get("m_StopTime") or 0.0)
        cbc = tree.get("m_ClipBindingConstant") or {}
        bindings = cbc.get("genericBindings") or []
        pptr_map = cbc.get("pptrCurveMapping") or []
        if not bindings or not pptr_map:
            continue

        curve_cursor = 0
        target_cidxs: list[int] = []
        primary_cidx: int | None = None
        fallback_cidx: int | None = None
        all_sprite_cidxs: set[int] = set()
        for b in bindings:
            tid = int(b.get("typeID", 0))
            attr = int(b.get("attribute", 0))
            slots = 4 if (tid == 4 and attr == 2) else (3 if (tid == 4 and attr in (1, 3, 4)) else 1)
            if b.get("isPPtrCurve") and tid == 212:
                bpath = int(b.get("path", 0))
                if is_partner:
                    if bpath != UNITY_PATH_SP_EFFECT:
                        target_cidxs.append(curve_cursor)
                else:
                    if bpath == UNITY_PATH_SP_RENDERER:
                        primary_cidx = curve_cursor
                        all_sprite_cidxs.add(curve_cursor)
                    elif bpath != UNITY_PATH_SP_EFFECT:
                        all_sprite_cidxs.add(curve_cursor)
                        if fallback_cidx is None:
                            fallback_cidx = curve_cursor
            curve_cursor += slots

        if not is_partner:
            use_cidx = primary_cidx if primary_cidx is not None else fallback_cidx
            if use_cidx is None:
                continue
            valid_cidxs = all_sprite_cidxs
        else:
            if not target_cidxs:
                continue
            use_cidx = None
            valid_cidxs = set(target_cidxs)

        sc = ((mc.get("m_Clip") or {}).get("data") or {}).get("m_StreamedClip") or {}
        u32s = sc.get("data") or []
        if not u32s:
            continue
        raw = struct.pack(f"<{len(u32s)}I", *u32s)

        pos = 0
        raw_len = len(raw)
        events: list[tuple[float, int]] = []
        subtrack_sp_pids: set[int] = set()
        clip_standalone: list[int] = []
        hits_partner_sprite = False
        while pos + 8 <= raw_len:
            tval, nkeys = struct.unpack_from("<fI", raw, pos)
            pos += 8
            for _ in range(nkeys):
                if pos + 20 > raw_len:
                    break
                cidx, _c0, _c1, _c2, val = struct.unpack_from("<Iffff", raw, pos)
                pos += 20
                if cidx in valid_cidxs and tval < 1e10:
                    idx = int(round(val))
                    if 0 <= idx < len(pptr_map):
                        sp_pid = int(pptr_map[idx].get("m_PathID", 0))
                        if sp_pid != 0:
                            if partner_sprite_pids and sp_pid in partner_sprite_pids and sp_pid not in packed_sprite_pids:
                                hits_partner_sprite = True
                            if is_partner or cidx == use_cidx:
                                t_clamped = 0.0 if tval < 0.0 else round(float(tval), 4)
                                events.append((t_clamped, sp_pid))
                            else:
                                subtrack_sp_pids.add(sp_pid)
                            if sp_pid not in packed_sprite_pids:
                                clip_standalone.append(sp_pid)

        if not is_partner and hits_partner_sprite and not matches_own_tag:
            continue

        if events or subtrack_sp_pids or clip_standalone:
            for sp_pid in clip_standalone:
                if sp_pid not in standalone_first_seen:
                    standalone_first_seen[sp_pid] = order_counter
                    order_counter += 1
            short_id = cname
            matched_tag = False
            for tag in char_tags:
                if cname.startswith(f"{tag}_"):
                    short_id = cname[len(tag) + 1 :]
                    matched_tag = True
                    break
            if not matched_tag and cname.startswith("Recorded") and reachable_clip_sources:
                srcs = [s for s in reachable_clip_sources.get(cpid, []) if s != "Animator"]
                if srcs:
                    short_id = f"{srcs[0]} ({cname})"
            raw_clips.append(
                {
                    "id": short_id,
                    "clip_name": cname,
                    "stop_time": round(stop_time, 4),
                    "events": events,
                    "subtrack_sp_pids": sorted(subtrack_sp_pids),
                }
            )

    raw_clips.sort(key=lambda c: _natural_sort_key(c["id"]))
    return raw_clips, standalone_first_seen


def _find_default_spriterenderer_pid(env: Any) -> int:
    by_pid: dict[int, Any] = {int(o.path_id): o for o in env.objects}
    for obj in env.objects:
        if obj.type.name != "SpriteRenderer":
            continue
        tree = obj.read_typetree()
        go_pid = int((tree.get("m_GameObject") or {}).get("m_PathID", 0))
        go_obj = by_pid.get(go_pid)
        go_name = str(go_obj.read().m_Name) if go_obj is not None and go_obj.type.name == "GameObject" else ""
        if go_name == "[SpRenderer]":
            return int((tree.get("m_Sprite") or {}).get("m_PathID", 0))
    return 0


def _get_rgba_pixels(im: Image.Image) -> Any:
    return im.get_flattened_data() if hasattr(im, "get_flattened_data") else im.getdata()


def _centered_diff_ratio(im1: Image.Image, im2: Image.Image) -> tuple[float, float]:
    from PIL import ImageChops

    w = max(im1.width, im2.width)
    h = max(im1.height, im2.height)
    c1 = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    c2 = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    c1.paste(im1, ((w - im1.width) // 2, h - im1.height))
    c2.paste(im2, ((w - im2.width) // 2, h - im2.height))
    diff = ImageChops.difference(c1, c2)

    union_px = 0
    diff_px = 0
    alpha_diff_px = 0
    for p1, p2, pd in zip(_get_rgba_pixels(c1), _get_rgba_pixels(c2), _get_rgba_pixels(diff)):
        if p1[3] > 16 or p2[3] > 16:
            union_px += 1
            if pd[3] > 24:
                alpha_diff_px += 1
            if pd[0] > 24 or pd[1] > 24 or pd[2] > 24 or pd[3] > 24:
                diff_px += 1
    if union_px == 0:
        return 0.0, 0.0
    return diff_px / union_px, alpha_diff_px / union_px


def _size_diff_ratio(w1: int, h1: int, w2: int, h2: int) -> float:
    return (abs(w1 - w2) / max(w1, w2, 1)) + (abs(h1 - h2) / max(h1, h2, 1))


def _is_pixel_isomorphic_imgs(im1: Image.Image, im2: Image.Image) -> bool:
    w1, h1 = im1.size
    w2, h2 = im2.size
    if abs(w1 - w2) > max(4, 0.03 * max(w1, w2)) or abs(h1 - h2) > max(4, 0.03 * max(h1, h2)):
        return False
    dr, adr = _centered_diff_ratio(im1, im2)
    return dr <= 0.08 and adr <= 0.05


def _strip_phase2_tag(clip_id: str) -> str:
    stripped = re.sub(r"(?:^|_)Phase2(?:_|$)", "_", clip_id).strip("_")
    return stripped or clip_id


def _pick_unused_name(orig_name: str, prefs: list[str], used_names: set[str], fallback_prefix: str = "_v") -> str:
    for sfx in prefs:
        trial = f"{orig_name}{sfx}"
        if trial not in used_names:
            used_names.add(trial)
            return trial
    idx = 2
    while f"{orig_name}{fallback_prefix}{idx}" in used_names:
        idx += 1
    trial = f"{orig_name}{fallback_prefix}{idx}"
    used_names.add(trial)
    return trial


def _extract_sprite_mesh_info(
    sp: Any,
    upright_w: int,
    upright_h: int,
) -> tuple[list[list[float]], list[list[int]], float, float]:
    from UnityPy.helpers.MeshHelper import MeshHandler

    mesh = MeshHandler(sp.m_RD, sp.object_reader.version)
    mesh.process()
    if not mesh.m_Vertices:
        return [], [], round(float(sp.m_Pivot.x), 4), round(float(sp.m_Pivot.y), 4)

    min_x = min(x for x, _y, _z in mesh.m_Vertices)
    min_y = min(y for _x, y, _z in mesh.m_Vertices)
    factor = float(sp.m_PixelsToUnits or 100.0)
    verts_upright = [
        [round((x - min_x) * factor, 2), round(upright_h - (y - min_y) * factor, 2)]
        for x, y, _z in mesh.m_Vertices
    ]
    triangles = [list(tri) for sub in mesh.get_triangles() for tri in sub]
    piv_x = ((-min_x * factor) / upright_w) if upright_w > 0 else float(sp.m_Pivot.x)
    piv_y = ((-min_y * factor) / upright_h) if upright_h > 0 else float(sp.m_Pivot.y)
    return verts_upright, triangles, round(float(piv_x), 4), round(float(piv_y), 4)


def apply_image_adjustments(
    img: Image.Image,
    target_size: tuple[int, int],
    params: dict[str, Any] | None = None,
    pad: int = 0,
) -> Image.Image:
    img = img.convert("RGBA")
    tw, th = target_size
    p = params or {}

    scale = float(p.get("scale", 1.0))
    offset_x = int(round(float(p.get("offset_x", 0.0))))
    offset_y = int(round(float(p.get("offset_y", 0.0))))
    alpha_choke = int(round(float(p.get("alpha_choke", 0))))
    brightness = float(p.get("brightness", 1.0))
    contrast = float(p.get("contrast", 1.0))
    saturation = float(p.get("saturation", 1.0))

    fit_ratio = min(tw / max(1, img.width), th / max(1, img.height))
    final_w = max(1, int(round(img.width * fit_ratio * scale)))
    final_h = max(1, int(round(img.height * fit_ratio * scale)))
    if (final_w, final_h) != img.size:
        img = img.resize((final_w, final_h), Image.Resampling.LANCZOS)

    if abs(brightness - 1.0) > 1e-3 or abs(contrast - 1.0) > 1e-3 or abs(saturation - 1.0) > 1e-3:
        r, g, b, a = img.split()
        rgb = Image.merge("RGB", (r, g, b))
        if abs(brightness - 1.0) > 1e-3:
            rgb = ImageEnhance.Brightness(rgb).enhance(brightness)
        if abs(contrast - 1.0) > 1e-3:
            rgb = ImageEnhance.Contrast(rgb).enhance(contrast)
        if abs(saturation - 1.0) > 1e-3:
            rgb = ImageEnhance.Color(rgb).enhance(saturation)
        r, g, b = rgb.split()
        img = Image.merge("RGBA", (r, g, b, a))

    if alpha_choke > 0:
        steps = min(alpha_choke, 6)
        bordered = Image.new("RGBA", (img.width + 2, img.height + 2), (0, 0, 0, 0))
        bordered.paste(img, (1, 1))
        r, g, b, a = bordered.split()
        for _ in range(steps):
            a = a.filter(ImageFilter.MinFilter(3))
        img = Image.merge("RGBA", (r, g, b, a)).crop((1, 1, img.width + 1, img.height + 1))

    out_w = tw + 2 * pad
    out_h = th + 2 * pad
    paste_x = pad + (tw - final_w) // 2 + offset_x
    paste_y = pad + (th - final_h) // 2 + offset_y
    if pad == 0 and (final_w, final_h) == (tw, th) and paste_x == 0 and paste_y == 0:
        return img

    out = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
    out.paste(img, (paste_x, paste_y), img)
    return out


def _trim_and_align_sd_quad(
    exp_img: Image.Image,
    base_size: tuple[int, int],
    orig_pivot: tuple[float, float],
    pad: int = SD_EXPANSION_PAD,
) -> tuple[Image.Image, int, int, float, float]:
    tw, th = base_size
    anchor_x_top = float(pad) + float(tw) * float(orig_pivot[0])
    anchor_y_top = float(pad) + float(th) * (1.0 - float(orig_pivot[1]))

    bbox = exp_img.getbbox()
    if bbox is None:
        bx0, by0, bx1, by1 = pad, pad, pad + tw, pad + th
    else:
        bx0 = max(0, bbox[0] - 2)
        by0 = max(0, bbox[1] - 2)
        bx1 = min(exp_img.width, bbox[2] + 2)
        by1 = min(exp_img.height, bbox[3] + 2)

    cw = max(4, ((bx1 - bx0 + 3) // 4) * 4)
    ch = max(4, ((by1 - by0 + 3) // 4) * 4)

    trimmed = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    crop_part = exp_img.crop((bx0, by0, bx1, by1))
    trimmed.paste(crop_part, (0, 0))

    pivot_px_x = anchor_x_top - float(bx0)
    pivot_px_y = float(ch) - (anchor_y_top - float(by0))
    return trimmed, cw, ch, pivot_px_x, pivot_px_y


def write_quad_mesh_to_sprite_tree(
    sp_tree: dict[str, Any],
    cw: int,
    ch: int,
    pivot_px_x: float,
    pivot_px_y: float,
) -> float:
    factor = float(sp_tree.get("m_PixelsToUnits") or 100.0)
    x0 = -pivot_px_x / factor
    x1 = (float(cw) - pivot_px_x) / factor
    y0 = -pivot_px_y / factor
    y1 = (float(ch) - pivot_px_y) / factor

    v_bytes = struct.pack(
        "<12f",
        x0, y0, 0.0,
        x0, y1, 0.0,
        x1, y1, 0.0,
        x1, y0, 0.0,
    ) + (b"\x00" * 32)
    idx_list = list(struct.pack("<6H", 0, 1, 2, 0, 2, 3))

    sp_tree["m_IsPolygon"] = False
    sp_tree["m_Rect"] = {"x": 0.0, "y": 0.0, "width": float(cw), "height": float(ch)}
    sp_tree["m_Offset"] = {"x": pivot_px_x - cw * 0.5, "y": pivot_px_y - ch * 0.5}
    sp_tree["m_Pivot"] = {"x": pivot_px_x / cw, "y": pivot_px_y / ch}

    rd = sp_tree["m_RD"]
    rd["textureRect"] = {"x": 0.0, "y": 0.0, "width": float(cw), "height": float(ch)}
    rd["textureRectOffset"] = {"x": 0.0, "y": 0.0}
    rd["settingsRaw"] = 64
    rd["uvTransform"] = {"x": factor, "y": pivot_px_x, "z": factor, "w": pivot_px_y}

    vd = rd["m_VertexData"]
    vd["m_VertexCount"] = 4
    vd["m_Channels"] = [dict(ch_def) for ch_def in _STANDARD_SPRITE_CHANNELS]
    vd["m_DataSize"] = v_bytes

    rd["m_IndexBuffer"] = idx_list
    rd["m_SubMeshes"] = [
        {
            "firstByte": 0,
            "indexCount": 6,
            "topology": 0,
            "baseVertex": 0,
            "firstVertex": 0,
            "vertexCount": 4,
            "localAABB": {
                "m_Center": {"x": (x0 + x1) * 0.5, "y": (y0 + y1) * 0.5, "z": 0.0},
                "m_Extent": {"x": (x1 - x0) * 0.5, "y": (y1 - y0) * 0.5, "z": 0.0},
            },
        }
    ]
    return factor


def _collect_atlas_and_timeline_layout(
    env: Any,
    obj_by_pid: dict[int, Any],
    pid_str: str,
    is_partner: bool = False,
) -> tuple[
    list[dict[str, Any]],
    dict[int, str],
    list[dict[str, Any]],
    dict[int, int],
    set[str],
    dict[str, Any],
]:
    char_tags: list[str] = []
    partner_char_tags: list[str] = []
    packed_sprite_pids: set[int] = set()
    partner_sprite_pids: set[int] = set()
    all_atlas_sprite_pids: set[int] = set()
    all_atlas_tex_pids: set[int] = set()
    atlas_batches: list[dict[str, Any]] = []
    base_common_batches: list[dict[str, Any]] = []

    if not is_partner:
        for app_name in _detect_bundle_vanilla_appearances(env):
            own_app_tag = _extract_char_tag_from_appearance_name(pid_str, app_name)
            if own_app_tag and own_app_tag not in char_tags:
                char_tags.append(own_app_tag)

    for obj in env.objects:
        if obj.type.name != "SpriteAtlas":
            continue
        sa_tree = obj.read_typetree()
        sa_name = str(sa_tree.get("m_Name") or "")

        sa_rd_lookup: dict[tuple[tuple[Any, ...], Any], dict[str, Any]] = {}
        for pair in sa_tree.get("m_RenderDataMap") or []:
            rk = pair["first"] if isinstance(pair, dict) else pair[0]
            rv = pair["second"] if isinstance(pair, dict) else pair[1]
            sa_rd_lookup[_norm_render_data_key(rk)] = rv
            tex_pid = int((rv.get("texture") or {}).get("m_PathID", 0))
            if tex_pid != 0:
                all_atlas_tex_pids.add(tex_pid)

        sa_sp_pids: set[int] = set()
        for sp_pptr in sa_tree.get("m_PackedSprites") or []:
            sp_pid = int(sp_pptr["m_PathID"])
            if sp_pid != 0:
                all_atlas_sprite_pids.add(sp_pid)
                sa_sp_pids.add(sp_pid)

        # Strict PID matching: when is_partner=True, never touch Base_SDAtlas or host's own atlases
        is_target_atlas = (
            sa_name.startswith(f"{pid_str}_")
            if is_partner
            else (pid_str in sa_name)
        )
        if not is_target_atlas:
            if not is_partner and ("base_common" in sa_name.lower() or sa_name.lower() == "base_sdatlas"):
                bc_items: list[tuple[int, Any, dict[str, Any], dict[str, Any]]] = []
                for sp_pptr in sa_tree.get("m_PackedSprites") or []:
                    sp_pid = int(sp_pptr["m_PathID"])
                    sp_obj = obj_by_pid.get(sp_pid)
                    if sp_obj is None:
                        continue
                    sp_tree = sp_obj.read_typetree()
                    sard = sa_rd_lookup.get(_norm_render_data_key(sp_tree["m_RenderDataKey"]))
                    if sard is None:
                        continue
                    bc_items.append((sp_pid, sp_obj, sp_tree, sard))
                if bc_items:
                    base_common_batches.append({"sa_name": sa_name, "items": bc_items})
                continue
            m_other = re.match(r"^(1\d{4})_(.+)$", sa_name)
            if m_other and "base_common" not in sa_name.lower():
                other_pid = m_other.group(1)
                if other_pid != pid_str:
                    partner_sprite_pids.update(sa_sp_pids)
                    for ptag in _extract_char_tags_from_atlas_name(other_pid, sa_name):
                        if ptag not in partner_char_tags:
                            partner_char_tags.append(ptag)
            continue

        for tag in _extract_char_tags_from_atlas_name(pid_str, sa_name):
            if tag not in char_tags:
                char_tags.append(tag)

        items: list[tuple[int, Any, dict[str, Any], dict[str, Any]]] = []
        batch_pids: set[int] = set()
        for sp_pptr in sa_tree.get("m_PackedSprites") or []:
            sp_pid = int(sp_pptr["m_PathID"])
            sp_obj = obj_by_pid.get(sp_pid)
            if sp_obj is None:
                continue
            sp_tree = sp_obj.read_typetree()
            sard = sa_rd_lookup.get(_norm_render_data_key(sp_tree["m_RenderDataKey"]))
            if sard is None:
                continue
            packed_sprite_pids.add(sp_pid)
            batch_pids.add(sp_pid)
            items.append((sp_pid, sp_obj, sp_tree, sard))

        atlas_batches.append(
            {
                "sa_name": sa_name,
                "items": items,
                "batch_pids": batch_pids,
            }
        )

    reachable_clip_sources = _collect_appearance_clip_sources(env, pid_str, allow_fallback=not is_partner)
    raw_clips, standalone_first_seen = _decode_clip_sprite_timelines(
        env,
        char_tags,
        pid_str,
        packed_sprite_pids,
        reachable_clip_sources=reachable_clip_sources,
        partner_sprite_pids=partner_sprite_pids,
        partner_char_tags=partner_char_tags,
        is_partner=is_partner,
    )

    clips_by_sp_pid: dict[int, list[str]] = {}
    for rc in raw_clips:
        cid = str(rc["id"])
        for _, sp_pid in rc["events"]:
            clips_by_sp_pid.setdefault(int(sp_pid), []).append(cid)
        for sp_pid in rc.get("subtrack_sp_pids") or ():
            lst = clips_by_sp_pid.setdefault(int(sp_pid), [])
            if cid not in lst:
                lst.append(cid)

    # Detect paired *_1 alternate-form clip sets (e.g. 10312 Hatred Don: Default/Default_1, S3/S3_1, S4/S4_1).
    # Remains empty for legacy non-paired skins so historical naming stays 100% backward compatible.
    all_clip_ids = {str(rc["id"]) for rc in raw_clips}
    paired_alt1_bases: set[str] = {
        cid[:-2]
        for cid in all_clip_ids
        if cid.endswith("_1")
        and "Timeline" not in cid
        and "Recorded" not in cid
        and cid[:-2] in all_clip_ids
    }

    default_sr_pid = 0 if is_partner else _find_default_spriterenderer_pid(env)

    atlas_is_p2_list: list[bool] = []
    for batch in atlas_batches:
        p2_hits = 0
        non_p2_hits = 0
        for sp_pid in batch["batch_pids"]:
            for cid in clips_by_sp_pid.get(sp_pid, []):
                if "Phase2" in cid:
                    p2_hits += 1
                else:
                    non_p2_hits += 1
        atlas_is_p2_list.append(p2_hits > 0 and non_p2_hits == 0)

    seen_sp_pids: set[int] = set()
    grouped_by_orig: dict[str, list[dict[str, Any]]] = {}
    for atlas_idx, batch in enumerate(atlas_batches):
        atlas_p2 = atlas_is_p2_list[atlas_idx]
        for sp_pid, sp_obj, sp_tree, sard in batch["items"]:
            if sp_pid in seen_sp_pids:
                continue
            seen_sp_pids.add(sp_pid)
            orig_name = str(sp_tree["m_Name"])
            cids = clips_by_sp_pid.get(sp_pid, [])
            unique_cids = sorted(set(cids), key=_natural_sort_key)
            is_p2 = atlas_p2 or (bool(cids) and all("Phase2" in c for c in cids))
            is_right = bool(cids) and all(c.endswith("_Right") or c == "Right" for c in cids)
            base_clips = {_strip_phase2_tag(c) for c in cids}
            if paired_alt1_bases:
                has_alt1 = any(c.endswith("_1") and c[:-2] in paired_alt1_bases for c in unique_cids)
                has_norm = any(c in paired_alt1_bases for c in unique_cids)
                if not unique_cids:
                    alt_form_rank = 3
                elif has_norm and not has_alt1:
                    alt_form_rank = 0
                elif has_alt1 and not has_norm:
                    alt_form_rank = 2
                else:
                    alt_form_rank = 1
                clip_order_key: tuple[Any, ...] = tuple(_natural_sort_key(c) for c in unique_cids)
            else:
                alt_form_rank = 0
                clip_order_key = ()
            rw = int(round(float(sard["textureRect"]["width"])))
            rh = int(round(float(sard["textureRect"]["height"])))
            grouped_by_orig.setdefault(orig_name, []).append(
                {
                    "sp_pid": sp_pid,
                    "sp_obj": sp_obj,
                    "sp_tree": sp_tree,
                    "sard": sard,
                    "sa_name": batch["sa_name"],
                    "orig_name": orig_name,
                    "is_p2": is_p2,
                    "alt_form_rank": alt_form_rank,
                    "clip_order_key": clip_order_key,
                    "clips": unique_cids,
                    "is_right": is_right,
                    "is_default_sr": sp_pid == default_sr_pid,
                    "clip_refs": len(cids),
                    "base_clips": base_clips,
                    "area": rw * rh,
                    "rw": rw,
                    "rh": rh,
                    "is_base_common": False,
                }
            )

    for candidates in grouped_by_orig.values():
        candidates.sort(
            key=lambda c: (
                1 if c["is_p2"] else 0,
                c["alt_form_rank"],
                0 if c["is_default_sr"] else 1,
                1 if c["is_right"] else 0,
                c["clip_order_key"],
                -c["clip_refs"],
                -c["area"],
                c["sp_pid"],
            )
        )

    used_names: set[str] = set()
    group_masters: dict[str, list[dict[str, Any]]] = {}
    for orig_name, candidates in grouped_by_orig.items():
        primary = candidates[0]
        assigned = orig_name
        if assigned in used_names:
            idx = 2
            while f"{orig_name}_{idx}" in used_names:
                idx += 1
            assigned = f"{orig_name}_{idx}"
        used_names.add(assigned)
        primary["unique_name"] = assigned
        primary["primary_frame"] = None
        primary["_pose_sfx"] = ""
        group_masters[orig_name] = [primary]

    img_cache: dict[int, Image.Image] = {}

    def get_cand_image(cand: dict[str, Any]) -> Image.Image:
        sp_id = int(cand["sp_pid"])
        if sp_id not in img_cache:
            img_cache[sp_id] = cand["sp_obj"].read().image.convert("RGBA")
        return img_cache[sp_id]

    def cand_is_isomorphic(a: dict[str, Any], b: dict[str, Any]) -> bool:
        if a["is_p2"] != b["is_p2"]:
            return False
        if paired_alt1_bases and {a["alt_form_rank"], b["alt_form_rank"]} == {0, 2}:
            return False
        w1, h1 = a["rw"], a["rh"]
        w2, h2 = b["rw"], b["rh"]
        if abs(w1 - w2) > max(4, 0.03 * max(w1, w2)) or abs(h1 - h2) > max(4, 0.03 * max(h1, h2)):
            return False
        return _is_pixel_isomorphic_imgs(get_cand_image(a), get_cand_image(b))

    for orig_name, candidates in grouped_by_orig.items():
        if len(candidates) <= 1:
            continue
        masters = group_masters[orig_name]
        primary = masters[0]
        if primary["is_p2"]:
            rest_base = candidates[1:]
            p2_cands: list[dict[str, Any]] = []
        else:
            rest_base = [c for c in candidates[1:] if not c["is_p2"]]
            p2_cands = [c for c in candidates[1:] if c["is_p2"]]

        for cand in rest_base:
            matched_master = next((m for m in masters if cand_is_isomorphic(m, cand)), None)
            if matched_master is not None:
                prefs = ["_r", "_b", "_c", "_d"] if cand["is_right"] else ["_b", "_c", "_d", "_e2"]
                cand["unique_name"] = _pick_unused_name(orig_name, prefs, used_names)
                cand["primary_frame"] = matched_master["unique_name"]
            else:
                prefs = ["_r", "_r_b", "_b", "_c", "_d"] if cand["is_right"] else ["_b", "_c", "_d", "_e2"]
                assigned = _pick_unused_name(orig_name, prefs, used_names)
                cand["unique_name"] = assigned
                cand["primary_frame"] = None
                cand["_pose_sfx"] = assigned[len(orig_name):] if assigned.startswith(orig_name) else ""
                masters.append(cand)

        if not p2_cands:
            continue

        pair_scores: list[tuple[float, float, float, float | None, int, int]] = []
        for pi, p in enumerate(p2_cands):
            same_facing_masters = [(mi, m) for mi, m in enumerate(masters) if m["is_right"] == p["is_right"]]
            same_facing_p2_count = sum(1 for q in p2_cands if q["is_right"] == p["is_right"])
            for mi, m in same_facing_masters:
                bc_p, bc_m = p["base_clips"], m["base_clips"]
                clip_score = (len(bc_p & bc_m) / len(bc_p | bc_m)) if (bc_p and bc_m) else 0.0
                sz_diff = _size_diff_ratio(p["rw"], p["rh"], m["rw"], m["rh"])
                dr: float | None = None
                if (len(same_facing_masters) > 1 or same_facing_p2_count > 1) and sz_diff <= 0.15:
                    dr, _ = _centered_diff_ratio(get_cand_image(p), get_cand_image(m))
                score = clip_score * 10.0 - sz_diff * 5.0 - (dr * 2.0 if dr is not None else 0.0)
                pair_scores.append((score, clip_score, sz_diff, dr, pi, mi))

        pair_scores.sort(key=lambda item: (item[0], -item[4], -item[5]), reverse=True)
        matched_p2: dict[int, tuple[int, float, float, float | None]] = {}
        used_master_indices: set[int] = set()
        for score, clip_score, sz_diff, dr, pi, mi in pair_scores:
            if pi in matched_p2 or mi in used_master_indices:
                continue
            matched_p2[pi] = (mi, clip_score, sz_diff, dr)
            used_master_indices.add(mi)

        for pi, p in enumerate(p2_cands):
            if pi in matched_p2:
                mi, clip_score, sz_diff, dr = matched_p2[pi]
                m = masters[mi]
                sfx = m.get("_pose_sfx", "")
                if sfx == "":
                    prefs = ["_p2", "_p2_b", "_p2_c", "_b", "_c"]
                elif sfx == "_r":
                    prefs = ["_p2_r", "_p2_b", "_p2_c", "_b", "_c"]
                else:
                    prefs = [f"_p2{sfx}", "_p2_b", "_p2_c", "_p2", "_b", "_c"]
                p["unique_name"] = _pick_unused_name(orig_name, prefs, used_names, fallback_prefix="_p2_v")

                same_facing_masters_cnt = sum(1 for mm in masters if mm["is_right"] == p["is_right"])
                same_facing_p2_cnt = sum(1 for q in p2_cands if q["is_right"] == p["is_right"])
                if same_facing_masters_cnt == 1 and same_facing_p2_cnt == 1 and (clip_score > 0 or sz_diff <= 0.20):
                    p["primary_frame"] = m["unique_name"]
                elif clip_score > 0 or (sz_diff <= 0.08 and dr is not None and dr <= 0.35):
                    p["primary_frame"] = m["unique_name"]
                else:
                    p["primary_frame"] = None
            else:
                prefs = ["_p2_r", "_p2_b", "_p2_c", "_b", "_c"] if p["is_right"] else ["_p2", "_p2_b", "_p2_c", "_b", "_c"]
                p["unique_name"] = _pick_unused_name(orig_name, prefs, used_names, fallback_prefix="_p2_v")
                p["primary_frame"] = None

    resolved_entries: list[dict[str, Any]] = []
    sp_pid_to_name: dict[int, str] = {}
    for candidates in grouped_by_orig.values():
        for cand in candidates:
            sp_pid_to_name[cand["sp_pid"]] = cand["unique_name"]
            resolved_entries.append(cand)

    # Allow explicitly clip-referenced Base_Common frames (e.g. 10312 Donquixote_Base_Dead -> dead)
    # when not running as a partner mirror, without exposing unreferenced colliding frames.
    extra_target_atlases: set[str] = set()
    if not is_partner and base_common_batches:
        for batch in base_common_batches:
            sa_name = batch["sa_name"]
            for sp_pid, sp_obj, sp_tree, sard in batch["items"]:
                if sp_pid in seen_sp_pids:
                    continue
                cids = clips_by_sp_pid.get(sp_pid, [])
                if not cids:
                    continue
                seen_sp_pids.add(sp_pid)
                orig_name = str(sp_tree["m_Name"])
                assigned = _pick_unused_name(orig_name, ["", "_base", "_b", "_c"], used_names)
                rw = int(round(float(sard["textureRect"]["width"])))
                rh = int(round(float(sard["textureRect"]["height"])))
                entry = {
                    "sp_pid": sp_pid,
                    "sp_obj": sp_obj,
                    "sp_tree": sp_tree,
                    "sard": sard,
                    "sa_name": sa_name,
                    "orig_name": orig_name,
                    "unique_name": assigned,
                    "primary_frame": None,
                    "is_p2": False,
                    "alt_form_rank": 0,
                    "clip_order_key": tuple(_natural_sort_key(c) for c in sorted(set(cids), key=_natural_sort_key)),
                    "clips": sorted(set(cids), key=_natural_sort_key),
                    "is_right": False,
                    "is_default_sr": sp_pid == default_sr_pid,
                    "clip_refs": len(cids),
                    "base_clips": set(cids),
                    "area": rw * rh,
                    "rw": rw,
                    "rh": rh,
                    "is_base_common": True,
                }
                sp_pid_to_name[sp_pid] = assigned
                resolved_entries.append(entry)
                extra_target_atlases.add(sa_name)

    layout_extra: dict[str, Any] = {
        "all_atlas_sprite_pids": all_atlas_sprite_pids,
        "all_atlas_tex_pids": all_atlas_tex_pids,
        "clips_by_sp_pid": clips_by_sp_pid,
        "extra_target_atlases": extra_target_atlases,
        "paired_alt1_bases": sorted(paired_alt1_bases),
    }
    return resolved_entries, sp_pid_to_name, raw_clips, standalone_first_seen, used_names, layout_extra


def _collect_standalone_sprite_entries(
    obj_by_pid: dict[int, Any],
    standalone_first_seen: dict[int, int],
    used_names: set[str],
    forbidden_sprite_pids: set[int] | None = None,
    forbidden_tex_pids: set[int] | None = None,
    *,
    is_partner: bool = False,
    partner_frame_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    if not standalone_first_seen:
        return []
    grouped_by_orig_name: dict[str, list[tuple[int, Any]]] = {}
    for sp_pid in standalone_first_seen:
        if forbidden_sprite_pids and sp_pid in forbidden_sprite_pids:
            continue
        sp_obj = obj_by_pid.get(sp_pid)
        if sp_obj is None or sp_obj.type.name != "Sprite":
            continue
        sp = sp_obj.read()
        tex_pid = int(sp.m_RD.texture.path_id)
        if tex_pid == 0 or re.search(r"_e\d*$", sp.m_Name):
            continue
        if forbidden_tex_pids and tex_pid in forbidden_tex_pids:
            continue
        # When is_partner=True, never hijack host's own generic/dead standalone sprites
        if is_partner:
            low_name = sp.m_Name.lower()
            if low_name == "dead" or (partner_frame_names is not None and sp.m_Name not in partner_frame_names):
                continue
        grouped_by_orig_name.setdefault(sp.m_Name, []).append((sp_pid, sp))

    suffixes = ["", "_b", "_c", "_d", "_e2"]
    entries: list[dict[str, Any]] = []
    for orig_name, candidates in grouped_by_orig_name.items():
        candidates.sort(
            key=lambda item: (
                standalone_first_seen.get(item[0], 999999),
                -int(round(item[1].m_Rect.width * item[1].m_Rect.height)),
                item[0],
            )
        )
        masters: list[tuple[str, Image.Image | None, int, int]] = []
        for idx, (sp_pid, sp) in enumerate(candidates):
            exp_name: str | None = None
            for sfx in suffixes[idx:] if idx < len(suffixes) else []:
                trial = f"{orig_name}{sfx}"
                if trial not in used_names:
                    exp_name = trial
                    break
            if exp_name is None:
                v = max(2, idx + 1)
                while f"{orig_name}_v{v}" in used_names:
                    v += 1
                exp_name = f"{orig_name}_v{v}"
            used_names.add(exp_name)

            rw = int(round(float(sp.m_Rect.width)))
            rh = int(round(float(sp.m_Rect.height)))
            primary_ref: str | None = None
            cur_im: Image.Image | None = None
            for m_idx, (m_name, m_im, mw, mh) in enumerate(masters):
                if abs(mw - rw) <= max(4, 0.03 * max(mw, rw)) and abs(mh - rh) <= max(4, 0.03 * max(mh, rh)):
                    if m_im is None:
                        m_sp = candidates[m_idx][1]
                        m_im = m_sp.image.convert("RGBA")
                        masters[m_idx] = (m_name, m_im, mw, mh)
                    if cur_im is None:
                        cur_im = sp.image.convert("RGBA")
                    if _is_pixel_isomorphic_imgs(m_im, cur_im):
                        primary_ref = m_name
                        break
            if primary_ref is None:
                masters.append((exp_name, cur_im, rw, rh))

            entries.append(
                {
                    "sp_pid": sp_pid,
                    "sp": sp,
                    "orig_name": orig_name,
                    "unique_name": exp_name,
                    "primary_frame": primary_ref,
                }
            )
    return entries


def _collect_sd_meta_in_memory(
    env: Any,
    obj_by_pid: dict[int, Any],
    pid_str: str,
    role: str,
    is_partner: bool = False,
    custom_frame_names: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    sd_meta: dict[str, dict[str, Any]] = {}
    atlas_entries, _, _, standalone_first_seen, used_names, layout_extra = _collect_atlas_and_timeline_layout(
        env, obj_by_pid, pid_str, is_partner=is_partner
    )

    for entry in atlas_entries:
        sp_read = entry["sp_obj"].read()
        rw, rh = entry["rw"], entry["rh"]
        _, _, piv_x, piv_y = _extract_sprite_mesh_info(sp_read, rw, rh)
        uname = entry["unique_name"]
        sd_meta[uname] = {
            "name": uname,
            "orig_sprite_name": entry["orig_name"],
            "primary_frame": entry["primary_frame"],
            "source_type": "atlas",
            "width": rw,
            "height": rh,
            "pivot_x": piv_x,
            "pivot_y": piv_y,
            "sprite_path_id": entry["sp_pid"],
            "texture_path_id": int(entry["sard"]["texture"]["m_PathID"]),
            "bundle_role": role,
            "sa_name": entry.get("sa_name", ""),
            "is_base_common": bool(entry.get("is_base_common", False)),
            "is_p2": bool(entry.get("is_p2", False)),
            "is_right": bool(entry.get("is_right", False)),
            "clips": list(entry.get("clips") or []),
        }

    for item in _collect_standalone_sprite_entries(
        obj_by_pid,
        standalone_first_seen,
        used_names,
        forbidden_sprite_pids=layout_extra.get("all_atlas_sprite_pids"),
        forbidden_tex_pids=layout_extra.get("all_atlas_tex_pids"),
        is_partner=is_partner,
        partner_frame_names=custom_frame_names,
    ):
        sp = item["sp"]
        exp_name = item["unique_name"]
        tr = sp.m_RD.textureRect
        rw = int(round(float(tr.width)))
        rh = int(round(float(tr.height)))
        if rw <= 0 or rh <= 0:
            rw, rh = sp.image.size
        _, _, piv_x, piv_y = _extract_sprite_mesh_info(sp, rw, rh)
        sd_meta[exp_name] = {
            "name": exp_name,
            "orig_sprite_name": item["orig_name"],
            "primary_frame": item["primary_frame"],
            "source_type": "standalone",
            "width": rw,
            "height": rh,
            "pivot_x": piv_x,
            "pivot_y": piv_y,
            "sprite_path_id": item["sp_pid"],
            "texture_path_id": int(sp.m_RD.texture.path_id),
            "bundle_role": role,
        }

    return sd_meta


def patch_sd_frames_for_pid(
    env: Any,
    obj_by_pid: dict[int, Any],
    target_pid: int,
    role: str,
    custom_frames: dict[str, Path],
    frame_params_map: dict[str, Any],
    high_quality_rgba: bool,
    is_partner: bool = False,
) -> tuple[list[str], dict[str, dict[str, Any]], Any, dict[int, dict[str, Any]]]:
    """Patch standalone SD sprites and SpriteAtlas textures for target_pid with safe hole-reclaiming repacking."""
    target_pid_str = str(target_pid)
    sd_meta_by_name = (
        _collect_sd_meta_in_memory(
            env,
            obj_by_pid,
            target_pid_str,
            role,
            is_partner=is_partner,
            custom_frame_names=set(custom_frames.keys()),
        )
        if custom_frames
        else {}
    )
    resolved_sd_cache: dict[str, Image.Image | None] = {}

    def _resolve_paired_atlas_source(frame_name: str, target_size: tuple[int, int]) -> str | None:
        """
        Mirror source frames across paired same-PID toggle atlases (e.g. 10715 SDAtlas vs OFFSDAtlas)
        when the secondary variant (*_b) has no explicit PNG and differs slightly in pixels (e.g. sunglasses).
        Strictly requires distinct atlas names, same facing, non-Phase2, and matching frame dimensions (<=8%).
        """
        if frame_name in custom_frames:
            return None
        fmeta = sd_meta_by_name.get(frame_name)
        if not fmeta or fmeta.get("source_type") != "atlas" or fmeta.get("is_p2"):
            return None
        orig_name = str(fmeta.get("orig_sprite_name") or "")
        if not orig_name or orig_name == frame_name or orig_name not in custom_frames:
            return None
        ometa = sd_meta_by_name.get(orig_name)
        if not ometa or ometa.get("source_type") != "atlas" or ometa.get("is_p2"):
            return None
        if bool(ometa.get("is_right")) != bool(fmeta.get("is_right")):
            return None
        sa_a = str(ometa.get("sa_name") or "")
        sa_b = str(fmeta.get("sa_name") or "")
        if not sa_a or not sa_b or sa_a == sa_b:
            return None
        ow, oh = int(ometa.get("width") or 0), int(ometa.get("height") or 0)
        tw, th = target_size
        if abs(ow - tw) > max(8, 0.08 * max(ow, tw, 1)) or abs(oh - th) > max(8, 0.08 * max(oh, th, 1)):
            return None
        return orig_name

    def _resolve_frame_pivot(frame_name: str, default_x: float, default_y: float) -> tuple[float, float]:
        fp_entry = frame_params_map.get(frame_name)
        if not isinstance(fp_entry, dict):
            fmeta = sd_meta_by_name.get(frame_name)
            if fmeta:
                paired_src = _resolve_paired_atlas_source(
                    frame_name, (int(fmeta.get("width") or 0), int(fmeta.get("height") or 0))
                )
                if paired_src:
                    fp_entry = frame_params_map.get(paired_src)
        if not isinstance(fp_entry, dict):
            return float(default_x), float(default_y)
        px = float(fp_entry["pivot_x"]) if fp_entry.get("pivot_x") is not None else float(default_x)
        py = float(fp_entry["pivot_y"]) if fp_entry.get("pivot_y") is not None else float(default_y)
        return px, py

    def resolve_edited_sd_frame(frame_name: str, target_size: tuple[int, int]) -> Image.Image | None:
        if frame_name in resolved_sd_cache:
            cached = resolved_sd_cache[frame_name]
            return cached.copy() if cached is not None else None

        tw, th = target_size
        if frame_name in custom_frames:
            with Image.open(custom_frames[frame_name]) as user_im:
                edited = apply_image_adjustments(
                    user_im, (tw, th), frame_params_map.get(frame_name), pad=SD_EXPANSION_PAD
                )
            resolved_sd_cache[frame_name] = edited
            return edited.copy()

        fmeta = sd_meta_by_name.get(frame_name)
        prim_name = fmeta.get("primary_frame") if fmeta else None
        if prim_name and prim_name in custom_frames and prim_name in sd_meta_by_name:
            pmeta = sd_meta_by_name[prim_name]
            pw, ph = int(pmeta["width"]), int(pmeta["height"])
            prim_edited = resolve_edited_sd_frame(prim_name, (pw, ph))
            if prim_edited is not None:
                p_piv_x, p_piv_y = _resolve_frame_pivot(prim_name, float(pmeta["pivot_x"]), float(pmeta["pivot_y"]))
                t_piv_x, t_piv_y = _resolve_frame_pivot(frame_name, float(fmeta["pivot_x"]), float(fmeta["pivot_y"]))
                p_ax = SD_EXPANSION_PAD + p_piv_x * pw
                p_ay = SD_EXPANSION_PAD + (1.0 - p_piv_y) * ph
                t_ax = SD_EXPANSION_PAD + t_piv_x * tw
                t_ay = SD_EXPANSION_PAD + (1.0 - t_piv_y) * th
                out_w = tw + 2 * SD_EXPANSION_PAD
                out_h = th + 2 * SD_EXPANSION_PAD
                derived = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
                paste_x = int(round(t_ax - p_ax))
                paste_y = int(round(t_ay - p_ay))
                derived.paste(prim_edited, (paste_x, paste_y), prim_edited)
                if frame_name in frame_params_map:
                    fp = frame_params_map.get(frame_name) or {}
                    sc = float(fp.get("scale", 1.0))
                    ox = int(round(float(fp.get("offset_x", 0.0))))
                    oy = int(round(float(fp.get("offset_y", 0.0))))
                    if abs(sc - 1.0) > 1e-4 or ox != 0 or oy != 0:
                        sw = max(1, int(round(out_w * sc)))
                        sh = max(1, int(round(out_h * sc)))
                        scaled = derived.resize((sw, sh), Image.Resampling.LANCZOS)
                        adj = Image.new("RGBA", (out_w, out_h), (0, 0, 0, 0))
                        adj.paste(scaled, ((out_w - sw) // 2 + ox, (out_h - sh) // 2 + oy), scaled)
                        derived = adj
                resolved_sd_cache[frame_name] = derived
                return derived.copy()

        paired_src = _resolve_paired_atlas_source(frame_name, (tw, th))
        if paired_src is not None:
            fp_use = frame_params_map.get(frame_name)
            if not isinstance(fp_use, dict):
                fp_use = frame_params_map.get(paired_src)
            with Image.open(custom_frames[paired_src]) as user_im:
                edited = apply_image_adjustments(user_im, (tw, th), fp_use, pad=SD_EXPANSION_PAD)
            resolved_sd_cache[frame_name] = edited
            return edited.copy()

        resolved_sd_cache[frame_name] = None
        return None

    standalone_by_tex_pid: dict[int, dict[str, Any]] = {
        int(f["texture_path_id"]): f
        for f in sd_meta_by_name.values()
        if f.get("source_type") == "standalone" and f.get("bundle_role") == role
    }
    sd_meta_by_sp_pid: dict[int, dict[str, Any]] = {
        int(f["sprite_path_id"]): f
        for f in sd_meta_by_name.values()
        if f.get("sprite_path_id") is not None
    }
    extra_target_atlases: set[str] = {
        str(f["sa_name"])
        for f in sd_meta_by_name.values()
        if f.get("is_base_common") and f.get("sa_name")
    }

    # Optional explicit clip-based frame binding in frame_params (e.g. {"target_clips": ["S3_1"], "orig_sprite_name": "skill3_2"})
    # protects against future PID/layout drift if a mod explicitly declares semantic clip bindings.
    explicit_sp_pid_to_custom_name: dict[int, str] = {}
    if custom_frames and frame_params_map:
        for fname in custom_frames:
            fp = frame_params_map.get(fname)
            if not isinstance(fp, dict):
                continue
            want_clips = fp.get("target_clips")
            if not isinstance(want_clips, list) or not want_clips:
                continue
            want_set = {str(c) for c in want_clips if str(c).strip()}
            if not want_set:
                continue
            want_orig = str(fp.get("orig_sprite_name") or "").strip()
            for sp_pid, fmeta in sd_meta_by_sp_pid.items():
                if sp_pid in explicit_sp_pid_to_custom_name:
                    continue
                if want_orig and fmeta.get("orig_sprite_name") != want_orig:
                    continue
                f_clips = set(fmeta.get("clips") or [])
                if want_set.issubset(f_clips):
                    explicit_sp_pid_to_custom_name[sp_pid] = fname
                    break

    replaced_names: list[str] = []
    if not custom_frames:
        return replaced_names, sd_meta_by_name, resolve_edited_sd_frame, standalone_by_tex_pid

    # 1. Patch standalone sprites
    for obj in env.objects:
        if obj.type.name != "Texture2D":
            continue
        if obj.path_id not in standalone_by_tex_pid:
            continue
        fmeta = standalone_by_tex_pid[obj.path_id]
        fname = fmeta["name"]
        base_sz = (int(fmeta["width"]), int(fmeta["height"]))
        edited_sd = resolve_edited_sd_frame(fname, base_sz)
        if edited_sd is None:
            continue
        piv_x, piv_y = _resolve_frame_pivot(fname, float(fmeta["pivot_x"]), float(fmeta["pivot_y"]))
        trimmed, cw, ch, ppx, ppy = _trim_and_align_sd_quad(
            edited_sd,
            base_sz,
            (piv_x, piv_y),
        )
        tex = obj.read()
        target_fmt = safe_writable_texture_format(int(tex.m_TextureFormat), high_quality_rgba)
        tex.set_image(trimmed, target_format=target_fmt)
        tex.save()

        sp_obj = obj_by_pid.get(int(fmeta["sprite_path_id"]))
        if sp_obj is not None:
            sp_tree = sp_obj.read_typetree()
            write_quad_mesh_to_sprite_tree(sp_tree, cw, ch, ppx, ppy)
            sp_obj.save_typetree(sp_tree)

        replaced_names.append(fname)

    # 2. Patch SpriteAtlas sheets with full hole-reclaiming repack
    for obj in env.objects:
        if obj.type.name != "SpriteAtlas":
            continue
        sa_tree = obj.read_typetree()
        sa_name = str(sa_tree.get("m_Name") or "")
        is_target_atlas = (
            sa_name.startswith(f"{target_pid_str}_")
            if is_partner
            else (target_pid_str in sa_name)
        )
        is_base_common_atlas = (not is_partner) and (sa_name in extra_target_atlases)
        if not is_target_atlas and not is_base_common_atlas:
            continue

        sa_rd_lookup: dict[tuple[tuple[Any, ...], Any], dict[str, Any]] = {}
        all_atlas_tids: list[int] = []
        seen_tids: set[int] = set()
        for pair in sa_tree.get("m_RenderDataMap") or []:
            rk = pair["first"] if isinstance(pair, dict) else pair[0]
            rv = pair["second"] if isinstance(pair, dict) else pair[1]
            sa_rd_lookup[_norm_render_data_key(rk)] = rv
            tid_val = int(rv["texture"]["m_PathID"])
            if tid_val != 0 and tid_val not in seen_tids:
                seen_tids.add(tid_val)
                all_atlas_tids.append(tid_val)

        pending_frames: list[dict[str, Any]] = []
        retained_frames: list[dict[str, Any]] = []

        for sp_pptr in sa_tree.get("m_PackedSprites") or []:
            sp_pid = int(sp_pptr["m_PathID"])
            sp_obj = obj_by_pid.get(sp_pid)
            if sp_obj is None:
                continue
            sp_tree = sp_obj.read_typetree()
            sard = sa_rd_lookup.get(_norm_render_data_key(sp_tree["m_RenderDataKey"]))
            if sard is None:
                continue

            orig_tid = int(sard["texture"]["m_PathID"])
            rx = int(round(float(sard["textureRect"]["x"])))
            ry = int(round(float(sard["textureRect"]["y"])))
            rw = int(round(float(sard["textureRect"]["width"])))
            rh = int(round(float(sard["textureRect"]["height"])))
            sp_meta_entry = sd_meta_by_sp_pid.get(sp_pid)

            # For cross-PID Base_Common atlases, only allow clip-referenced sprites registered in sd_meta_by_sp_pid.
            if is_base_common_atlas and sp_meta_entry is None:
                retained_frames.append(
                    {
                        "name": str(sp_tree["m_Name"]),
                        "sard": sard,
                        "orig_tid": orig_tid,
                        "rx": rx,
                        "ry": ry,
                        "rw": rw,
                        "rh": rh,
                    }
                )
                continue

            sp_name = explicit_sp_pid_to_custom_name.get(
                sp_pid,
                sp_meta_entry["name"] if sp_meta_entry else str(sp_tree["m_Name"]),
            )

            upright_edited = resolve_edited_sd_frame(sp_name, (rw, rh))
            if upright_edited is None:
                retained_frames.append(
                    {
                        "name": sp_name,
                        "sard": sard,
                        "orig_tid": orig_tid,
                        "rx": rx,
                        "ry": ry,
                        "rw": rw,
                        "rh": rh,
                    }
                )
                continue

            sp_read = sp_obj.read()
            _, _, piv_x, piv_y = _extract_sprite_mesh_info(sp_read, rw, rh)
            piv_x, piv_y = _resolve_frame_pivot(sp_name, piv_x, piv_y)
            trimmed, cw, ch, ppx, ppy = _trim_and_align_sd_quad(upright_edited, (rw, rh), (piv_x, piv_y))
            pending_frames.append(
                {
                    "name": sp_name,
                    "sp_obj": sp_obj,
                    "sp_tree": sp_tree,
                    "sard": sard,
                    "trimmed": trimmed,
                    "cw": cw,
                    "ch": ch,
                    "ppx": ppx,
                    "ppy": ppy,
                }
            )

        if not pending_frames:
            continue

        packed_names = pack_sprite_atlas_with_repack(
            env=env,
            obj_by_pid=obj_by_pid,
            sa_obj=obj,
            sa_tree=sa_tree,
            all_atlas_tids=all_atlas_tids,
            pending_frames=pending_frames,
            retained_frames=retained_frames,
            high_quality_rgba=high_quality_rgba,
            write_quad_mesh_fn=write_quad_mesh_to_sprite_tree,
        )
        replaced_names.extend(packed_names)

    return replaced_names, sd_meta_by_name, resolve_edited_sd_frame, standalone_by_tex_pid
