from __future__ import annotations

import copy
import json
from collections import Counter
from pathlib import Path
from typing import Any

from PIL import Image

from .registry import PatchContext
from .sd_frame_builder import apply_image_adjustments


def _premultiply_alpha_rgba(im: Image.Image) -> Image.Image:
    """Premultiply RGB channels by alpha for Unity Spine shaders (_StraightAlphaInput=0)."""
    rgba = im.convert("RGBA")
    rgb = rgba.convert("RGB")
    alpha = rgba.getchannel("A")
    black = Image.new("RGB", rgba.size, (0, 0, 0))
    premult_rgb = Image.composite(rgb, black, alpha)
    r, g, b = premult_rgb.split()
    return Image.merge("RGBA", (r, g, b, alpha))


def _atlas_page_uses_pma(atlas_texts: list[str], tex_stem: str) -> bool:
    target_png = f"{tex_stem.lower()}.png"
    for txt in atlas_texts:
        cur_page_png: str | None = None
        cur_pma = False
        for raw_line in txt.splitlines():
            s = raw_line.strip()
            if not s:
                if cur_page_png == target_png:
                    return cur_pma
                cur_page_png = None
                cur_pma = False
                continue
            low = s.lower()
            if low.endswith(".png") and ":" not in s:
                if cur_page_png == target_png:
                    return cur_pma
                cur_page_png = Path(s).name.lower()
                cur_pma = False
            elif ":" in s and cur_page_png is not None:
                k, v = [p.strip().lower() for p in s.split(":", 1)]
                if k == "pma":
                    cur_pma = v == "true"
        if cur_page_png == target_png:
            return cur_pma
    return False


def _extract_material_straight_alpha_map(env: Any, obj_by_pid: dict[int, Any]) -> dict[int, bool]:
    """Map Texture2D PathID -> whether its referencing Spine Material uses _StraightAlphaInput == 1."""
    tex_straight_map: dict[int, bool] = {}
    for obj in env.objects:
        if obj.type.name != "Material":
            continue
        try:
            mtt = obj.read_typetree()
        except Exception:
            continue
        sp = mtt.get("m_SavedProperties") or {}
        floats = sp.get("m_Floats") or []
        float_items = floats.items() if isinstance(floats, dict) else floats
        straight_val: float | None = None
        for fk, fv in float_items:
            if fk == "_StraightAlphaInput":
                straight_val = float(fv)
                break
        if straight_val is None:
            continue
        tex_envs = sp.get("m_TexEnvs") or []
        tex_items = tex_envs.items() if isinstance(tex_envs, dict) else tex_envs
        for tk, tv in tex_items:
            if tk == "_MainTex" and isinstance(tv, dict):
                tpid = int((tv.get("m_Texture") or {}).get("m_PathID") or 0)
                if tpid:
                    tex_straight_map[tpid] = straight_val >= 0.5
    return tex_straight_map


def _resolve_spine_pid_overrides(
    env: Any,
    obj_by_pid: dict[int, Any],
    custom_spine_atlas: dict[str, Path],
    custom_spine_json: dict[str, Path],
    custom_spine_tex: dict[str, Path],
    spine_targets: dict[str, str] | None = None,
) -> tuple[dict[int, Path], dict[int, Path], list[str]]:
    """Disambiguate duplicate Spine TextAsset/Texture2D names via SkeletonDataAsset links."""
    sda_to_kind: dict[int, str] = {}
    skeleton_sets: list[dict[str, Any]] = []
    warnings: list[str] = []

    for obj in env.objects:
        if obj.type.name != "MonoBehaviour":
            continue
        try:
            tt = obj.read_typetree()
        except Exception:
            continue
        if "skeletonDataAsset" in tt:
            sda_pid = int((tt.get("skeletonDataAsset") or {}).get("m_PathID") or 0)
            if sda_pid:
                kind = (
                    "graphic"
                    if ("m_Material" in tt or "startingAnimation" in tt or "m_Color" in tt)
                    else "sd"
                )
                sda_to_kind.setdefault(sda_pid, kind)

    for obj in env.objects:
        if obj.type.name != "MonoBehaviour":
            continue
        try:
            tt = obj.read_typetree()
        except Exception:
            continue
        if "skeletonJSON" not in tt or "atlasAssets" not in tt:
            continue
        json_pid = int((tt.get("skeletonJSON") or {}).get("m_PathID") or 0)
        atlas_pids: list[int] = []
        tex_pids: list[int] = []
        for aa_ref in tt.get("atlasAssets") or []:
            aa_pid = int((aa_ref or {}).get("m_PathID") or 0)
            aa_obj = obj_by_pid.get(aa_pid)
            if aa_obj is None:
                continue
            try:
                att = aa_obj.read_typetree()
            except Exception:
                continue
            af_pid = int((att.get("atlasFile") or {}).get("m_PathID") or 0)
            if af_pid:
                atlas_pids.append(af_pid)
            for mat_ref in att.get("materials") or []:
                mpid = int((mat_ref or {}).get("m_PathID") or 0)
                mobj = obj_by_pid.get(mpid)
                if mobj is None:
                    continue
                try:
                    mtt = mobj.read_typetree()
                except Exception:
                    continue
                tex_envs = (mtt.get("m_SavedProperties") or {}).get("m_TexEnvs") or []
                items = tex_envs.items() if isinstance(tex_envs, dict) else tex_envs
                for k, v in items:
                    if k == "_MainTex" and isinstance(v, dict):
                        tpid = int((v.get("m_Texture") or {}).get("m_PathID") or 0)
                        if tpid:
                            tex_pids.append(tpid)

        j_name = obj_by_pid[json_pid].read().m_Name if json_pid in obj_by_pid else ""
        a_names = {ap: obj_by_pid[ap].read().m_Name for ap in atlas_pids if ap in obj_by_pid}
        t_names = {tp: obj_by_pid[tp].read().m_Name for tp in tex_pids if tp in obj_by_pid}
        skeleton_sets.append(
            {
                "sda_pid": int(obj.path_id),
                "kind": sda_to_kind.get(int(obj.path_id), "unknown"),
                "json_pid": json_pid,
                "json_name": j_name,
                "atlas_names": a_names,
                "tex_names": t_names,
            }
        )

    text_pid_overrides: dict[int, Path] = {}
    tex_pid_overrides: dict[int, Path] = {}
    targets_cfg = spine_targets or {}

    by_stem: dict[str, list[dict[str, Any]]] = {}
    for sset in skeleton_sets:
        stem = sset["json_name"]
        if stem.endswith(".json"):
            stem = stem[:-5]
        if stem:
            by_stem.setdefault(stem, []).append(sset)

    for stem, cands in by_stem.items():
        if len(cands) < 2:
            continue
        has_custom = (
            stem in custom_spine_json
            or f"{stem}.atlas" in custom_spine_atlas
            or any(tn in custom_spine_tex for s in cands for tn in s["tex_names"].values())
        )
        if not has_custom:
            continue

        desired_kind = str(targets_cfg.get(stem, "")).strip().lower()
        chosen: dict[str, Any] | None = None
        if desired_kind:
            matched = [c for c in cands if c["kind"] == desired_kind]
            if len(matched) == 1:
                chosen = matched[0]
        if chosen is None and stem in custom_spine_json:
            try:
                cdata = json.loads(custom_spine_json[stem].read_text(encoding="utf-8"))
                c_anims = set((cdata.get("animations") or {}).keys())
                c_slots = {s.get("name") for s in (cdata.get("slots") or []) if isinstance(s, dict)}
                scored: list[tuple[int, int, int, dict[str, Any]]] = []
                for idx, c in enumerate(cands):
                    jobj = obj_by_pid.get(c["json_pid"])
                    if jobj is None:
                        continue
                    jta = jobj.read()
                    jtxt = (
                        jta.m_Script
                        if isinstance(jta.m_Script, str)
                        else bytes(jta.m_Script).decode("utf-8", errors="ignore")
                    )
                    try:
                        jdata = json.loads(jtxt)
                    except Exception:
                        jdata = {}
                    j_anims = set((jdata.get("animations") or {}).keys())
                    j_slots = {s.get("name") for s in (jdata.get("slots") or []) if isinstance(s, dict)}
                    kind_bonus = 1 if c["kind"] == "sd" else 0
                    score = len(c_anims & j_anims) * 10 + len(c_slots & j_slots)
                    scored.append((score, kind_bonus, -idx, c))
                if scored:
                    scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
                    chosen = scored[0][3]
            except Exception:
                chosen = None
        if chosen is None:
            sd_cands = [c for c in cands if c["kind"] == "sd"]
            if len(sd_cands) == 1:
                chosen = sd_cands[0]
        if chosen is None:
            warnings.append(f"同名 Spine '{stem}' 无法确定目标 SkeletonDataAsset，已跳过防误伤。")
            continue

        if stem in custom_spine_json and chosen["json_pid"]:
            text_pid_overrides[chosen["json_pid"]] = custom_spine_json[stem]
        for apid, aname in chosen["atlas_names"].items():
            if aname in custom_spine_atlas:
                text_pid_overrides[apid] = custom_spine_atlas[aname]
        for tpid, tname in chosen["tex_names"].items():
            if tname in custom_spine_tex:
                tex_pid_overrides[tpid] = custom_spine_tex[tname]

    return text_pid_overrides, tex_pid_overrides, warnings


def _patch_spine_json_missing_animations(
    orig_raw: Any,
    new_text: str,
    asset_name: str,
) -> tuple[str, str | None]:
    """Ensure custom Spine skeleton JSON preserves all animation keys expected by the original asset."""
    orig_text = (
        orig_raw
        if isinstance(orig_raw, str)
        else bytes(orig_raw).decode("utf-8", errors="ignore")
    )
    if not orig_text.lstrip().startswith("{") or not new_text.lstrip().startswith("{"):
        return new_text, None
    try:
        orig_data = json.loads(orig_text)
        new_data = json.loads(new_text)
    except Exception:
        return new_text, None
    if not isinstance(orig_data, dict) or not isinstance(new_data, dict):
        return new_text, None
    orig_anims = orig_data.get("animations")
    new_anims = new_data.get("animations")
    if not isinstance(orig_anims, dict) or not isinstance(new_anims, dict) or not new_anims:
        return new_text, None

    missing = [k for k in orig_anims if k not in new_anims]
    if not missing:
        return new_text, None

    if "animation" in new_anims:
        fallback_key = "animation"
    elif "idle" in new_anims:
        fallback_key = "idle"
    else:
        fallback_key = next(iter(new_anims.keys()))

    for mk in missing:
        new_anims[mk] = copy.deepcopy(new_anims[fallback_key])

    patched_text = json.dumps(new_data, ensure_ascii=False, separators=(",", ":"))
    warn = (
        f"骨骼 Spine '{asset_name}' 缺失原版必播动画键 {missing}，"
        f"已自动使用 '{fallback_key}' 浅拷贝兜底（防止双形态/逆变切换报错）。"
    )
    return patched_text, warn


def _sanitize_spine40_json(
    script_text: str,
    asset_name: str,
) -> tuple[str, str | None]:
    """
    Sanitize Spine 4.0 skeleton JSON for strict C# Spine.SkeletonJson compatibility.
    In Spine 4.0 C# runtime (used by Limbus Company), slot 'attachment' keyframes read
    frameMap["name"] directly via dictionary indexer (unlike Spine 4.1+ where omitting
    "name" implies null), raising KeyNotFoundException every frame and freezing the UI.
    """
    if not script_text.lstrip().startswith("{"):
        return script_text, None
    try:
        data = json.loads(script_text)
    except Exception:
        return script_text, None
    if not isinstance(data, dict):
        return script_text, None
    anims = data.get("animations")
    if not isinstance(anims, dict):
        return script_text, None

    fixed_frames = 0
    for anim in anims.values():
        if not isinstance(anim, dict):
            continue
        slots = anim.get("slots")
        if not isinstance(slots, dict):
            continue
        for tracks in slots.values():
            if not isinstance(tracks, dict):
                continue
            att_frames = tracks.get("attachment")
            if not isinstance(att_frames, list):
                continue
            for frame in att_frames:
                if isinstance(frame, dict) and "name" not in frame:
                    frame["name"] = None
                    fixed_frames += 1

    if fixed_frames == 0:
        return script_text, None

    patched_text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    warn = (
        f"骨骼 Spine '{asset_name}' 检测到 {fixed_frames} 处 attachment 关键帧缺少 'name' 键"
        f"（Spine 4.0 运行时会抛 KeyNotFoundException 卡死大厅），已自动补齐 \"name\": null。"
    )
    return patched_text, warn


def _collect_referenced_spine_bones_by_json_pid(
    env: Any,
    obj_by_pid: dict[int, Any],
) -> dict[int, set[str]]:
    """
    Map Spine skeletonJSON TextAsset PathID -> set of bone names referenced by
    SkeletonUtilityBone / BoneFollower / BoneFollowerGraphic MonoBehaviours in the bundle.
    """
    comp_to_json_pid: dict[int, int] = {}
    sda_to_json_pid: dict[int, int] = {}
    utility_to_comp_pids: dict[int, list[int]] = {}
    bone_ref_entries: list[tuple[str, list[int], int]] = []

    for obj in env.objects:
        if obj.type.name != "MonoBehaviour":
            continue
        try:
            tt = obj.read_typetree()
        except Exception:
            continue
        if not isinstance(tt, dict):
            continue
        pid = int(obj.path_id)
        if "skeletonJSON" in tt and "atlasAssets" in tt:
            jpid = int((tt.get("skeletonJSON") or {}).get("m_PathID") or 0)
            if jpid:
                sda_to_json_pid[pid] = jpid
        elif "skeletonDataAsset" in tt:
            sda_pid = int((tt.get("skeletonDataAsset") or {}).get("m_PathID") or 0)
            if sda_pid:
                comp_to_json_pid[pid] = sda_pid  # resolved via sda_to_json_pid below
        elif "boneRoot" in tt and ("skeletonGraphic" in tt or "skeletonRenderer" in tt):
            c_pids: list[int] = []
            for k in ("skeletonGraphic", "skeletonRenderer", "skeletonComponent"):
                cp = int((tt.get(k) or {}).get("m_PathID") or 0)
                if cp:
                    c_pids.append(cp)
            if c_pids:
                utility_to_comp_pids[pid] = c_pids
        elif "boneName" in tt:
            bname = str(tt.get("boneName") or "").strip()
            if not bname:
                continue
            direct_comps: list[int] = []
            for k in ("skeletonGraphic", "skeletonRenderer"):
                cp = int((tt.get(k) or {}).get("m_PathID") or 0)
                if cp:
                    direct_comps.append(cp)
            h_pid = int((tt.get("hierarchy") or {}).get("m_PathID") or 0)
            if direct_comps or h_pid:
                bone_ref_entries.append((bname, direct_comps, h_pid))

    resolved_comp_to_json: dict[int, int] = {}
    for cpid, sda_pid in comp_to_json_pid.items():
        jpid = sda_to_json_pid.get(sda_pid, 0)
        if jpid:
            resolved_comp_to_json[cpid] = jpid

    by_json_pid: dict[int, set[str]] = {}
    for bname, direct_comps, h_pid in bone_ref_entries:
        target_comps = list(direct_comps)
        if h_pid and h_pid in utility_to_comp_pids:
            target_comps.extend(utility_to_comp_pids[h_pid])
        for cpid in target_comps:
            jpid = resolved_comp_to_json.get(cpid, 0)
            if jpid:
                by_json_pid.setdefault(jpid, set()).add(bname)
    return by_json_pid


def _patch_spine_json_missing_referenced_bones(
    script_text: str,
    required_bones: set[str],
    asset_name: str,
) -> tuple[str, str | None]:
    """Ensure any bone referenced by Prefab SkeletonUtilityBone/BoneFollower exists in Spine JSON bones."""
    if not required_bones or not script_text.lstrip().startswith("{"):
        return script_text, None
    try:
        data = json.loads(script_text)
    except Exception:
        return script_text, None
    if not isinstance(data, dict):
        return script_text, None
    bones = data.get("bones")
    if not isinstance(bones, list) or not bones:
        return script_text, None

    existing = {str(b.get("name")) for b in bones if isinstance(b, dict) and b.get("name")}
    missing = sorted(b for b in required_bones if b and b not in existing)
    if not missing:
        return script_text, None

    root_name = str(bones[0].get("name") or "root") if isinstance(bones[0], dict) else "root"
    for bname in missing:
        bones.append({"name": bname, "parent": root_name})

    patched_text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    warn = (
        f"骨骼 Spine '{asset_name}' 缺失 Prefab 挂载组件引用的兼容骨骼 {missing}，"
        f"已自动挂载零开销占位骨至 '{root_name}'（消除运行时每帧 Bone not found 刷屏报错）。"
    )
    return patched_text, warn


def _extract_spine_json_slot_names(script_text: str) -> set[str] | None:
    """Return all declared slot names from a Spine skeleton JSON, or None if not a Spine JSON."""
    if not script_text.lstrip().startswith("{"):
        return None
    try:
        data = json.loads(script_text)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    slots = data.get("slots")
    if not isinstance(slots, list):
        return None
    names: set[str] = set()
    for item in slots:
        if isinstance(item, dict) and item.get("name"):
            names.add(str(item["name"]))
    return names


def _prune_invalid_custom_slot_materials(
    env: Any,
    obj_by_pid: dict[int, Any],
    patched_spine_slots: dict[int, set[str]],
) -> tuple[bool, list[str]]:
    """
    Prune SkeletonRendererCustomMaterials.customSlotMaterials entries whose slotName no longer
    exists in the replaced Spine skeleton JSON (prevents Unity ArgumentNullException in
    SkeletonRendererCustomMaterials.SetCustomSlotMaterials during battle unit initialization).
    """
    if not patched_spine_slots:
        return False, []

    # 1. Resolve SkeletonDataAsset -> skeletonJSON path_id
    sda_to_json_pid: dict[int, int] = {}
    sr_to_json_pid: dict[int, int] = {}
    go_to_json_pid: dict[int, int] = {}
    mb_trees: list[tuple[Any, dict[str, Any]]] = []

    for obj in env.objects:
        if obj.type.name != "MonoBehaviour":
            continue
        try:
            tree = obj.read_typetree()
        except Exception:
            continue
        if not isinstance(tree, dict):
            continue
        if "skeletonJSON" in tree and "atlasAssets" in tree:
            sj_pid = int((tree.get("skeletonJSON") or {}).get("m_PathID", 0))
            if sj_pid != 0:
                sda_to_json_pid[int(obj.path_id)] = sj_pid
        elif "skeletonDataAsset" in tree or "customSlotMaterials" in tree:
            mb_trees.append((obj, tree))

    for obj, tree in mb_trees:
        if "skeletonDataAsset" in tree:
            sda_pid = int((tree.get("skeletonDataAsset") or {}).get("m_PathID", 0))
            sj_pid = sda_to_json_pid.get(sda_pid, 0)
            if sj_pid != 0:
                sr_to_json_pid[int(obj.path_id)] = sj_pid
                go_pid = int((tree.get("m_GameObject") or {}).get("m_PathID", 0))
                if go_pid != 0:
                    go_to_json_pid[go_pid] = sj_pid

    modified = False
    warnings: list[str] = []
    for obj, tree in mb_trees:
        csm = tree.get("customSlotMaterials")
        if not isinstance(csm, list) or not csm:
            continue
        sr_pid = int((tree.get("skeletonRenderer") or {}).get("m_PathID", 0))
        go_pid = int((tree.get("m_GameObject") or {}).get("m_PathID", 0))
        sj_pid = sr_to_json_pid.get(sr_pid) or go_to_json_pid.get(go_pid) or 0
        valid_slots = patched_spine_slots.get(sj_pid)
        if valid_slots is None:
            continue

        kept: list[dict[str, Any]] = []
        removed: list[str] = []
        for entry in csm:
            if not isinstance(entry, dict):
                kept.append(entry)
                continue
            sname = str(entry.get("slotName") or "")
            if sname in valid_slots:
                kept.append(entry)
            else:
                removed.append(sname)

        if removed:
            tree["customSlotMaterials"] = kept
            obj.save_typetree(tree)
            modified = True
            kept_names = [str(e.get("slotName") or "") for e in kept if isinstance(e, dict)]
            warnings.append(
                f"已自动清理 SkeletonRendererCustomMaterials 失效槽位材质映射 {removed}"
                f"（保留有效槽位 {kept_names}），防止战斗加载报错。"
            )

    return modified, warnings


def _patch_gacksung_static_override(
    env: Any,
    obj_by_pid: dict[int, Any],
    pid: int,
    mod_dir: Path | None,
    override_cfg: Any,
) -> tuple[bool, list[str], str | None]:
    """Convert `<pid>_gacksung.prefab` (U3 dynamic Spine illustration) into a static illustration safely.

    Replaces `Pivot/BG` Texture2D with the provided custom image, sets `SkeletonGraphic.m_Color.a = 0.0`
    (preserving the component so game scripts never hit NullReferenceException), and optionally disables
    foreground sprite layers (`Front*`, `Shot`, `front_ring`) and `FXMASK` particle hierarchies.
    """
    from UnityPy.enums import TextureFormat

    if not override_cfg:
        return False, [], None

    if isinstance(override_cfg, str):
        cfg_dict: dict[str, Any] = {"image": override_cfg}
    elif isinstance(override_cfg, dict):
        cfg_dict = override_cfg
    else:
        return False, [], None

    if cfg_dict.get("enabled") is False:
        return False, [], None

    raw_img_rel = str(cfg_dict.get("image") or "").strip()
    img_path: Path | None = None
    if raw_img_rel:
        cand = Path(raw_img_rel)
        if cand.is_absolute():
            img_path = cand if cand.is_file() else None
        elif mod_dir is not None:
            for probe in (
                mod_dir / cand,
                mod_dir / "assets" / "illust" / cand.name,
                mod_dir / "illust" / cand.name,
            ):
                if probe.is_file():
                    img_path = probe
                    break
    elif mod_dir is not None:
        for rel_dir in ("assets/illust", "illust"):
            for name_cand in (f"{pid}_gacksung.png", f"{pid}_gacksung_static.png"):
                probe = mod_dir / rel_dir / name_cand
                if probe.is_file():
                    img_path = probe
                    break
            if img_path is not None:
                break

    if img_path is None or not img_path.is_file():
        return (
            False,
            [f"gacksung_static_override: 静态图文件不存在 ({raw_img_rel or f'assets/illust/{pid}_gacksung.png'})"],
            None,
        )

    hide_foreground = bool(cfg_dict.get("hide_foreground", True))
    hide_fx = bool(cfg_dict.get("hide_fx", True))
    extra_hide_nodes = {
        str(x).strip().lower()
        for x in (cfg_dict.get("hide_nodes") or [])
        if str(x).strip()
    }
    img_params = cfg_dict.get("params") if isinstance(cfg_dict.get("params"), dict) else None

    root_go_pid = 0
    pid_prefix = f"{pid}_gacksung".lower()
    for obj in env.objects:
        if obj.type.name != "AssetBundle":
            continue
        ab_tree = obj.read_typetree()
        for cname, cmeta in ab_tree.get("m_Container") or []:
            low = str(cname).lower()
            if pid_prefix in low and low.endswith(".prefab"):
                root_go_pid = int((cmeta.get("asset") or {}).get("m_PathID") or 0)
                if root_go_pid:
                    break
        if root_go_pid:
            break

    if not root_go_pid:
        for obj in env.objects:
            if obj.type.name != "GameObject":
                continue
            gt = obj.read_typetree()
            if str(gt.get("m_Name") or "").lower() == pid_prefix:
                root_go_pid = int(obj.path_id)
                break

    if not root_go_pid or root_go_pid not in obj_by_pid:
        return False, [f"gacksung_static_override: 未在主包找到 {pid}_gacksung.prefab"], None

    go_to_path: dict[int, str] = {}
    go_to_name: dict[int, str] = {}
    go_to_components: dict[int, list[int]] = {}

    def _walk_go(go_pid: int, parent_path: str) -> None:
        gobj = obj_by_pid.get(go_pid)
        if gobj is None or gobj.type.name != "GameObject":
            return
        gt = gobj.read_typetree()
        gname = str(gt.get("m_Name") or "")
        cur_path = f"{parent_path}/{gname}" if parent_path else gname
        go_to_path[go_pid] = cur_path
        go_to_name[go_pid] = gname
        comp_pids: list[int] = []
        tr_pid = 0
        for comp_entry in gt.get("m_Component") or []:
            cptr = comp_entry.get("component") if isinstance(comp_entry, dict) else None
            cpid = int((cptr or {}).get("m_PathID") or 0)
            if not cpid:
                continue
            comp_pids.append(cpid)
            cobj = obj_by_pid.get(cpid)
            if cobj is not None and cobj.type.name in ("Transform", "RectTransform"):
                tr_pid = cpid
        go_to_components[go_pid] = comp_pids
        if tr_pid and tr_pid in obj_by_pid:
            try:
                trt = obj_by_pid[tr_pid].read_typetree()
            except Exception:
                return
            for ch in trt.get("m_Children") or []:
                ch_tr_pid = int((ch or {}).get("m_PathID") or 0)
                ch_tr = obj_by_pid.get(ch_tr_pid)
                if ch_tr is None:
                    continue
                try:
                    ch_trt = ch_tr.read_typetree()
                except Exception:
                    continue
                ch_go_pid = int((ch_trt.get("m_GameObject") or {}).get("m_PathID") or 0)
                if ch_go_pid and ch_go_pid not in go_to_path:
                    _walk_go(ch_go_pid, cur_path)

    _walk_go(root_go_pid, "")

    warnings_out: list[str] = []
    modified = False
    replaced_bg_tex_name: str | None = None
    hidden_skeletons = 0
    default_fg_names = {"front", "front1", "front2", "front3", "shot", "front_ring", "foreground"}

    for go_pid, gpath in go_to_path.items():
        gname = go_to_name[go_pid]
        low_name = gname.lower()
        comp_pids = go_to_components.get(go_pid, [])

        if low_name == "bg" or gpath.lower().endswith("/pivot/bg"):
            for cpid in comp_pids:
                cobj = obj_by_pid.get(cpid)
                if cobj is None or cobj.type.name != "MonoBehaviour":
                    continue
                try:
                    ctt = cobj.read_typetree()
                except Exception:
                    continue
                if "m_Sprite" not in ctt:
                    continue
                sp_pid = int((ctt.get("m_Sprite") or {}).get("m_PathID") or 0)
                sp_obj = obj_by_pid.get(sp_pid)
                if sp_obj is None or sp_obj.type.name != "Sprite":
                    continue
                sp_tt = sp_obj.read_typetree()
                tex_pid = int(((sp_tt.get("m_RD") or {}).get("texture") or {}).get("m_PathID") or 0)
                tex_obj = obj_by_pid.get(tex_pid)
                if tex_obj is None or tex_obj.type.name != "Texture2D":
                    continue
                tex = tex_obj.read()
                if str(tex.m_Name).startswith("sactx-"):
                    warnings_out.append(
                        f"gacksung_static_override: BG Sprite 指向合图集 {tex.m_Name}，已跳过直接覆盖"
                    )
                    continue
                with Image.open(img_path) as raw_im:
                    adjusted = apply_image_adjustments(
                        raw_im,
                        (int(tex.m_Width), int(tex.m_Height)),
                        img_params,
                    )
                sd = getattr(tex, "m_StreamData", None)
                if sd is not None:
                    sd.offset = 0
                    sd.size = 0
                    sd.path = ""
                tex.set_image(adjusted, target_format=TextureFormat.RGBA32)
                tex.save()
                gobj = obj_by_pid[go_pid]
                gt = gobj.read_typetree()
                if not gt.get("m_IsActive", 1):
                    gt["m_IsActive"] = 1
                    gobj.save_typetree(gt)
                if isinstance(ctt.get("m_Color"), dict):
                    ctt["m_Color"] = {"r": 1.0, "g": 1.0, "b": 1.0, "a": 1.0}
                    cobj.save_typetree(ctt)
                replaced_bg_tex_name = str(tex.m_Name or f"{pid}_gacksung_bg")
                modified = True

        for cpid in comp_pids:
            cobj = obj_by_pid.get(cpid)
            if cobj is None or cobj.type.name != "MonoBehaviour":
                continue
            try:
                ctt = cobj.read_typetree()
            except Exception:
                continue
            if "skeletonDataAsset" in ctt and isinstance(ctt.get("m_Color"), dict):
                ctt["m_Color"]["a"] = 0.0
                cobj.save_typetree(ctt)
                hidden_skeletons += 1
                modified = True

        should_disable = False
        if hide_fx and (low_name == "fxmask" or low_name.startswith("fx_illust")):
            should_disable = True
        if hide_foreground and low_name in default_fg_names:
            should_disable = True
        if low_name in extra_hide_nodes:
            should_disable = True

        if should_disable and go_pid != root_go_pid:
            gobj = obj_by_pid[go_pid]
            gt = gobj.read_typetree()
            if gt.get("m_IsActive", 1):
                gt["m_IsActive"] = 0
                gobj.save_typetree(gt)
                modified = True

    if not replaced_bg_tex_name:
        warnings_out.append(f"gacksung_static_override: 在 {pid}_gacksung.prefab 中未找到可替换的 BG Texture2D")
    if hidden_skeletons == 0:
        warnings_out.append(f"gacksung_static_override: 在 {pid}_gacksung.prefab 中未找到 SkeletonGraphic 组件")

    return modified, warnings_out, replaced_bg_tex_name


class SpineAndIllustPatchStage:
    """Patch Spine skeletons/atlases/textures and Illustration Texture2Ds safely."""

    name = "spine_and_illust"
    order = 10

    def apply(self, ctx: PatchContext) -> bool:
        from UnityPy.enums import TextureFormat

        plan = ctx.plan
        has_spine = bool(plan.custom_spine_tex or plan.custom_spine_atlas or plan.custom_spine_json)
        has_gacksung_static = bool(plan.gacksung_static_override)
        if not plan.custom_illusts and not has_spine and not has_gacksung_static:
            return False

        modified = False
        bundle_atlas_texts: dict[str, str] = {}
        text_name_counts: Counter[str] = Counter()
        tex_name_counts: Counter[str] = Counter()
        spine_text_pid_overrides: dict[int, Path] = {}
        spine_tex_pid_overrides: dict[int, Path] = {}
        tex_straight_map: dict[int, bool] = {}

        if has_spine:
            tex_straight_map = _extract_material_straight_alpha_map(ctx.env, ctx.obj_by_pid)
            for obj in ctx.env.objects:
                if obj.type.name == "TextAsset":
                    ta = obj.read()
                    text_name_counts[ta.m_Name] += 1
                    if ta.m_Name.endswith(".atlas"):
                        if ta.m_Name in plan.custom_spine_atlas:
                            bundle_atlas_texts[ta.m_Name] = plan.custom_spine_atlas[ta.m_Name].read_text(encoding="utf-8")
                        else:
                            bundle_atlas_texts[ta.m_Name] = (
                                ta.m_Script
                                if isinstance(ta.m_Script, str)
                                else bytes(ta.m_Script).decode("utf-8", errors="ignore")
                            )
                elif obj.type.name == "Texture2D":
                    tex_name_counts[obj.read().m_Name] += 1
            for aname, apath in plan.custom_spine_atlas.items():
                bundle_atlas_texts.setdefault(aname, apath.read_text(encoding="utf-8"))
            spine_text_pid_overrides, spine_tex_pid_overrides, sp_warns = _resolve_spine_pid_overrides(
                ctx.env,
                ctx.obj_by_pid,
                plan.custom_spine_atlas,
                plan.custom_spine_json,
                plan.custom_spine_tex,
                spine_targets=plan.spine_targets or None,
            )
            ctx.warnings.extend(sp_warns)

        effective_atlas_texts = list(bundle_atlas_texts.values())

        patched_spine_slots: dict[int, set[str]] = {}
        referenced_bones_by_json_pid: dict[int, set[str]] = (
            _collect_referenced_spine_bones_by_json_pid(ctx.env, ctx.obj_by_pid)
            if plan.custom_spine_json
            else {}
        )
        if plan.custom_spine_atlas or plan.custom_spine_json:
            for obj in ctx.env.objects:
                if obj.type.name != "TextAsset":
                    continue
                ta = obj.read()
                tname = ta.m_Name
                obj_pid = int(obj.path_id)
                src_text_path: Path | None = spine_text_pid_overrides.get(obj_pid)
                if src_text_path is None:
                    if tname in plan.custom_spine_atlas and text_name_counts[tname] == 1:
                        src_text_path = plan.custom_spine_atlas[tname]
                    elif tname in plan.custom_spine_json and text_name_counts[tname] == 1:
                        src_text_path = plan.custom_spine_json[tname]
                    elif tname.endswith(".json") and tname[:-5] in plan.custom_spine_json and text_name_counts[tname] == 1:
                        src_text_path = plan.custom_spine_json[tname[:-5]]

                if src_text_path is None:
                    continue
                new_script = src_text_path.read_text(encoding="utf-8")
                is_atlas_asset = tname.endswith(".atlas") or src_text_path.name.lower().endswith(".atlas.txt") or src_text_path.name.lower().endswith(".atlas")
                if not is_atlas_asset:
                    new_script, anim_warn = _patch_spine_json_missing_animations(ta.m_Script, new_script, tname)
                    if anim_warn:
                        ctx.warnings.append(anim_warn)
                    new_script, sp40_warn = _sanitize_spine40_json(new_script, tname)
                    if sp40_warn:
                        ctx.warnings.append(sp40_warn)
                    req_bones = referenced_bones_by_json_pid.get(obj_pid)
                    if req_bones:
                        new_script, bone_warn = _patch_spine_json_missing_referenced_bones(new_script, req_bones, tname)
                        if bone_warn:
                            ctx.warnings.append(bone_warn)
                    slot_names = _extract_spine_json_slot_names(new_script)
                    if slot_names is not None:
                        patched_spine_slots[obj_pid] = slot_names
                ta.m_Script = new_script
                ta.save()
                modified = True
                ctx.replaced_spine_assets.append(src_text_path.name)

        if patched_spine_slots:
            pruned, prune_warns = _prune_invalid_custom_slot_materials(ctx.env, ctx.obj_by_pid, patched_spine_slots)
            if pruned:
                modified = True
            ctx.warnings.extend(prune_warns)

        if plan.custom_illusts or plan.custom_spine_tex:
            for obj in ctx.env.objects:
                if obj.type.name != "Texture2D":
                    continue
                tex = obj.read()
                tname = tex.m_Name
                obj_pid = int(obj.path_id)
                if tname in plan.custom_illusts:
                    with Image.open(plan.custom_illusts[tname]) as raw_im:
                        adjusted = apply_image_adjustments(
                            raw_im,
                            (tex.m_Width, tex.m_Height),
                            plan.illust_params.get(tname),
                        )
                    tex.set_image(adjusted, target_format=TextureFormat.RGBA32)
                    tex.save()
                    modified = True
                    ctx.replaced_illusts.append(tname)
                elif obj_pid in spine_tex_pid_overrides or (tname in plan.custom_spine_tex and tex_name_counts[tname] == 1):
                    src_spine_tex = spine_tex_pid_overrides.get(obj_pid) or plan.custom_spine_tex[tname]
                    with Image.open(src_spine_tex) as spine_im:
                        raw_im = spine_im.convert("RGBA")
                    if tname in plan.illust_params:
                        raw_im = apply_image_adjustments(raw_im, raw_im.size, plan.illust_params.get(tname))
                    # Align premultiply with both .atlas pma:true and Spine Material _StraightAlphaInput == 0.0
                    uses_pma = _atlas_page_uses_pma(effective_atlas_texts, tname)
                    mat_straight = tex_straight_map.get(obj_pid)
                    if uses_pma or (mat_straight is False):
                        raw_im = _premultiply_alpha_rgba(raw_im)
                    tex.set_image(raw_im, target_format=TextureFormat.RGBA32)
                    tex.save()
                    modified = True
                    ctx.replaced_spine_textures.append(tname)

        if has_gacksung_static:
            gs_mod, gs_warns, gs_bg = _patch_gacksung_static_override(
                ctx.env,
                ctx.obj_by_pid,
                plan.personality_id,
                plan.gacksung_static_mod_dir,
                plan.gacksung_static_override,
            )
            ctx.warnings.extend(gs_warns)
            if gs_mod:
                modified = True
                if gs_bg:
                    ctx.replaced_illusts.append(f"{gs_bg}(gacksung_static)")

        return modified
