from __future__ import annotations

import copy
from typing import Any

from PIL import Image
from PIL.Image import Transpose


class ShelfRegion:
    """4px-aligned shelf bin packer for Unity sprite atlases."""

    def __init__(self, x0: int, y0: int, x1: int, y1: int) -> None:
        self.x0 = ((x0 + 3) // 4) * 4
        self.y0 = ((y0 + 3) // 4) * 4
        self.x1 = (x1 // 4) * 4
        self.y1 = (y1 // 4) * 4
        self.cur_y = self.y0
        self.shelves: list[list[int]] = []

    def allocate(self, w: int, h: int, gap: int = 4) -> tuple[int, int] | None:
        pw = ((w + gap + 3) // 4) * 4
        ph = ((h + gap + 3) // 4) * 4
        if self.x0 + w > self.x1 or self.y0 + h > self.y1:
            return None
        for sh in self.shelves:
            sy, sh_h, nx = sh
            if h <= sh_h and nx + w <= self.x1:
                sh[2] = min(self.x1, nx + pw)
                return (nx, sy)
        if self.cur_y + h <= self.y1:
            sy = self.cur_y
            self.shelves.append([sy, ph, min(self.x1, self.x0 + pw)])
            self.cur_y = min(self.y1, self.cur_y + ph)
            return (self.x0, sy)
        return None


def _allocate_unused_pid(used_pids: set[int], seed: int) -> int:
    candidate = 10_000_000_000 + (abs(int(seed)) % 8_000_000_000_000)
    while candidate in used_pids or candidate == 0:
        candidate += 1
    used_pids.add(candidate)
    return candidate


def _clone_serialized_object(sf: Any, src_or: Any, new_pid: int) -> Any:
    from UnityPy.streams import EndianBinaryReader

    new_or = copy.copy(src_or)
    new_or.path_id = new_pid
    raw = bytes(src_or.get_raw_data())
    new_or.reader = EndianBinaryReader(raw, endian=src_or.reader.endian)
    new_or.byte_start = 0
    new_or.byte_size = len(raw)
    new_or.data = b""
    sf.objects[new_pid] = new_or
    return new_or


def _create_spillover_atlas_texture(
    env: Any,
    obj_by_pid: dict[int, Any],
    template_tid: int,
    sa_name: str,
    page_index: int,
) -> tuple[int, Any, Any]:
    """Clone an existing atlas Texture2D as an overflow page (AssetBundle preload updated in batch)."""
    src_or = obj_by_pid[template_tid]
    sf = src_or.assets_file
    used_pids = {int(pid) for pid in sf.objects.keys()}
    new_tid = _allocate_unused_pid(used_pids, template_tid * 7 + page_index * 31)
    new_or = _clone_serialized_object(sf, src_or, new_tid)
    new_tex = new_or.read()
    new_tex.m_Name = f"{sa_name}_spillover_{page_index}"
    sd = getattr(new_tex, "m_StreamData", None)
    if sd is not None:
        sd.offset = 0
        sd.size = 0
        sd.path = ""
    obj_by_pid[new_tid] = new_or
    return new_tid, new_or, new_tex


def _register_preload_pids_batch(
    sf_to_tids: dict[Any, list[int]],
    *,
    anchor_tids: set[int] | None = None,
    sa_pid: int = 0,
) -> None:
    """Insert spillover Texture2D PIDs into every m_Container preload slice referencing the SpriteAtlas or its pages."""
    from UnityPy.streams import EndianBinaryReader

    watch_pids: set[int] = {int(t) for t in (anchor_tids or set()) if int(t) != 0}
    if sa_pid:
        watch_pids.add(int(sa_pid))

    for sf, new_tids in sf_to_tids.items():
        if not new_tids:
            continue
        for ab_obj in sf.objects.values():
            if ab_obj.type.name != "AssetBundle":
                continue
            ab_tree = ab_obj.read_typetree()
            preload = ab_tree.get("m_PreloadTable")
            if not isinstance(preload, list):
                continue
            containers = ab_tree.get("m_Container") or []

            slice_to_cidxs: dict[tuple[int, int], list[int]] = {}
            for cidx, item in enumerate(containers):
                meta = item[1] if isinstance(item, (list, tuple)) and len(item) >= 2 else None
                if not isinstance(meta, dict):
                    continue
                p_start = int(meta.get("preloadIndex", 0))
                p_size = int(meta.get("preloadSize", 0))
                slice_to_cidxs.setdefault((p_start, p_size), []).append(cidx)

            slice_insertions: list[tuple[int, list[int], list[dict[str, int]]]] = []
            if watch_pids:
                for (p_start, p_size), cidxs in slice_to_cidxs.items():
                    p_end = p_start + p_size
                    slice_local_pids = {
                        int(preload[i].get("m_PathID", 0))
                        for i in range(max(0, p_start), min(len(preload), p_end))
                        if isinstance(preload[i], dict) and int(preload[i].get("m_FileID", 0)) == 0
                    }
                    if not (slice_local_pids & watch_pids):
                        continue
                    needed = [
                        {"m_FileID": 0, "m_PathID": int(tid)}
                        for tid in new_tids
                        if int(tid) not in slice_local_pids
                    ]
                    if needed:
                        slice_insertions.append((p_end, cidxs, needed))

            changed = False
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
                changed = True
            else:
                existing = {
                    int(p.get("m_PathID", 0))
                    for p in preload
                    if isinstance(p, dict) and int(p.get("m_FileID", 0)) == 0
                }
                for tid in new_tids:
                    if int(tid) not in existing:
                        preload.append({"m_FileID": 0, "m_PathID": int(tid)})
                        existing.add(int(tid))
                        changed = True

            if changed:
                ab_obj.save_typetree(ab_tree)
                raw = bytes(ab_obj.data)
                ab_obj.reader = EndianBinaryReader(raw, endian=ab_obj.reader.endian)
                ab_obj.byte_start = 0
                ab_obj.byte_size = len(raw)


def safe_writable_texture_format(raw_fmt_int: int, high_quality_rgba: bool) -> Any:
    """Resolve a UnityPy-writable TextureFormat, downgrading read-only Crunched formats safely."""
    from UnityPy.enums import TextureFormat

    if high_quality_rgba:
        return TextureFormat.RGBA32
    fmt = TextureFormat(int(raw_fmt_int))
    if fmt == TextureFormat.DXT5Crunched:
        return TextureFormat.DXT5
    if fmt == TextureFormat.DXT1Crunched:
        return TextureFormat.DXT1
    if fmt.name.endswith("Crunched"):
        return TextureFormat.RGBA32
    return fmt


def pack_sprite_atlas_with_repack(
    *,
    env: Any,
    obj_by_pid: dict[int, Any],
    sa_obj: Any,
    sa_tree: dict[str, Any],
    all_atlas_tids: list[int],
    pending_frames: list[dict[str, Any]],
    retained_frames: list[dict[str, Any]],
    high_quality_rgba: bool,
    write_quad_mesh_fn: Any,
) -> list[str]:
    """
    Pack replaced frames and retained vanilla frames onto fresh empty atlas canvases,
    reclaiming 100% of holes left by replaced frames and spawning spillover pages
    if 4096x4096 capacity is exceeded.

    retained_frames items require:
      - name: str
      - sard: dict
      - orig_tid: int
      - rx, ry, rw, rh: int
    """
    from UnityPy.export.Texture2DConverter import get_image_from_texture2d

    sa_name = str(sa_tree.get("m_Name") or "SpriteAtlas")

    tex_readers: dict[int, Any] = {}
    orig_sizes: dict[int, tuple[int, int]] = {}
    orig_unflipped_cache: dict[int, Image.Image] = {}

    for tid in all_atlas_tids:
        tobj = obj_by_pid[tid].read()
        tex_readers[tid] = tobj
        orig_sizes[tid] = (int(tobj.m_Width), int(tobj.m_Height))

    def get_orig_unflipped(tid: int) -> Image.Image:
        if tid not in orig_unflipped_cache:
            orig_unflipped_cache[tid] = get_image_from_texture2d(tex_readers[tid], False).convert("RGBA")
        return orig_unflipped_cache[tid]

    # Extract retained vanilla frame crops in unflipped atlas space so old holes are reclaimed
    pack_items: list[dict[str, Any]] = []
    for rf in retained_frames:
        orig_tid = int(rf["orig_tid"])
        rx, ry, rw, rh = int(rf["rx"]), int(rf["ry"]), int(rf["rw"]), int(rf["rh"])
        src_atlas = get_orig_unflipped(orig_tid)
        # Clamp within source bounds safely
        x0 = max(0, rx)
        y0 = max(0, ry)
        x1 = min(src_atlas.width, rx + rw)
        y1 = min(src_atlas.height, ry + rh)
        if x1 <= x0 or y1 <= y0:
            continue
        crop_unflipped = src_atlas.crop((x0, y0, x1, y1))
        pack_items.append(
            {
                "kind": "retained",
                "name": rf["name"],
                "sard": rf["sard"],
                "old_rx": float(rx),
                "old_ry": float(ry),
                "cw": crop_unflipped.width,
                "ch": crop_unflipped.height,
                "unflipped": crop_unflipped,
            }
        )

    for pf in pending_frames:
        pack_items.append(
            {
                "kind": "pending",
                "name": pf["name"],
                "sp_obj": pf["sp_obj"],
                "sp_tree": pf["sp_tree"],
                "sard": pf["sard"],
                "cw": int(pf["cw"]),
                "ch": int(pf["ch"]),
                "ppx": float(pf["ppx"]),
                "ppy": float(pf["ppy"]),
                "unflipped": pf["trimmed"].transpose(Transpose.FLIP_TOP_BOTTOM),
            }
        )

    if not pack_items:
        return []

    # Validate individual sprite dimension against Unity max 4096
    for it in pack_items:
        if it["cw"] > 4096 or it["ch"] > 4096:
            raise RuntimeError(
                f"单帧尺寸超出 Unity 图集上限 4096x4096: {it['name']} ({it['cw']}x{it['ch']})"
            )

    ordered_tids = sorted(
        all_atlas_tids,
        key=lambda t: (orig_sizes[t][0] * orig_sizes[t][1], t),
    )

    bins_state: dict[int, dict[str, Any]] = {}

    def ensure_bin(tid: int, init_w: int = 2048, init_h: int = 2048) -> dict[str, Any]:
        if tid in bins_state:
            return bins_state[tid]
        ow, oh = orig_sizes.get(tid, (init_w, init_h))
        bw = min(4096, max(2048, ow))
        bh = min(4096, max(2048, oh))
        canvas = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        st = {
            "tid": tid,
            "canvas": canvas,
            "regions": [ShelfRegion(0, 0, bw, bh)],
            "dirty": False,
            "is_spillover": tid not in tex_readers,
        }
        bins_state[tid] = st
        return st

    def expand_bin(st: dict[str, Any]) -> bool:
        cur_w, cur_h = st["canvas"].size
        if cur_h < 4096:
            new_w, new_h = cur_w, 4096
            new_c = Image.new("RGBA", (new_w, new_h), (0, 0, 0, 0))
            new_c.paste(st["canvas"], (0, 0))
            st["canvas"] = new_c
            st["regions"].append(ShelfRegion(0, cur_h + 4, new_w, new_h))
            return True
        if cur_w < 4096:
            new_w, new_h = 4096, 4096
            new_c = Image.new("RGBA", (new_w, new_h), (0, 0, 0, 0))
            new_c.paste(st["canvas"], (0, 0))
            st["canvas"] = new_c
            st["regions"].append(ShelfRegion(cur_w + 4, 0, new_w, new_h))
            return True
        return False

    pack_items.sort(key=lambda it: (-it["ch"], -it["cw"], it["name"]))
    spillover_idx = 0
    spillover_tids_by_sf: dict[Any, list[int]] = {}
    replaced_names: list[str] = []

    for item in pack_items:
        cw, ch = item["cw"], item["ch"]
        placed_tid: int | None = None
        placed_xy: tuple[int, int] | None = None

        for tid in ordered_tids:
            st = ensure_bin(tid)
            for reg in st["regions"]:
                xy = reg.allocate(cw, ch, gap=4)
                if xy is not None:
                    placed_tid = tid
                    placed_xy = xy
                    break
            if placed_xy is not None:
                break

        if placed_xy is None:
            for tid in ordered_tids:
                st = ensure_bin(tid)
                while expand_bin(st):
                    xy = st["regions"][-1].allocate(cw, ch, gap=4)
                    if xy is not None:
                        placed_tid = tid
                        placed_xy = xy
                        break
                if placed_xy is not None:
                    break

        if placed_xy is None:
            # Allocate a brand-new spillover Texture2D page instead of crashing with Atlas bin overflow
            spillover_idx += 1
            tmpl_tid = ordered_tids[0]
            new_tid, new_or, new_tex = _create_spillover_atlas_texture(
                env, obj_by_pid, tmpl_tid, sa_name, spillover_idx
            )
            spillover_tids_by_sf.setdefault(new_or.assets_file, []).append(new_tid)
            tex_readers[new_tid] = new_tex
            orig_sizes[new_tid] = (2048, 2048)
            ordered_tids.append(new_tid)
            st = ensure_bin(new_tid, 2048, 2048)
            xy = st["regions"][0].allocate(cw, ch, gap=4)
            if xy is None:
                while expand_bin(st):
                    xy = st["regions"][-1].allocate(cw, ch, gap=4)
                    if xy is not None:
                        break
            if xy is None:
                raise RuntimeError(f"Atlas bin overflow while packing {item['name']} ({cw}x{ch}) even on spillover page")
            placed_tid = new_tid
            placed_xy = xy

        rx, ry = placed_xy
        assert placed_tid is not None
        st = bins_state[placed_tid]
        st["canvas"].paste(item["unflipped"], (rx, ry))
        st["dirty"] = True

        sard = item["sard"]
        sard["texture"] = {"m_FileID": 0, "m_PathID": placed_tid}

        if item["kind"] == "pending":
            sp_tree = item["sp_tree"]
            ppx, ppy = item["ppx"], item["ppy"]
            factor = write_quad_mesh_fn(sp_tree, cw, ch, ppx, ppy)
            item["sp_obj"].save_typetree(sp_tree)

            sard["textureRect"] = {
                "x": float(rx),
                "y": float(ry),
                "width": float(cw),
                "height": float(ch),
            }
            sard["textureRectOffset"] = {"x": 0.0, "y": 0.0}
            sard["atlasRectOffset"] = {
                "x": float(rx) + (ppx - cw * 0.5),
                "y": float(ry) + (ppy - ch * 0.5),
            }
            sard["uvTransform"] = {
                "x": factor,
                "y": float(rx) + ppx,
                "z": factor,
                "w": float(ry) + ppy,
            }
            sard["settingsRaw"] = 65
            replaced_names.append(item["name"])
        else:
            # Retained frame: translate its textureRect, atlasRectOffset, and uvTransform by delta
            dx = float(rx) - float(item["old_rx"])
            dy = float(ry) - float(item["old_ry"])
            tr = sard["textureRect"]
            tr["x"] = float(rx)
            tr["y"] = float(ry)
            aro = sard.get("atlasRectOffset")
            if isinstance(aro, dict):
                aro["x"] = float(aro.get("x", 0.0)) + dx
                aro["y"] = float(aro.get("y", 0.0)) + dy
            uvt = sard.get("uvTransform")
            if isinstance(uvt, dict):
                uvt["y"] = float(uvt.get("y", 0.0)) + dx
                uvt["w"] = float(uvt.get("w", 0.0)) + dy

    _register_preload_pids_batch(
        spillover_tids_by_sf,
        anchor_tids=set(all_atlas_tids),
        sa_pid=int(sa_obj.path_id),
    )
    sa_obj.save_typetree(sa_tree)

    for tid, st in bins_state.items():
        if not st["dirty"]:
            continue
        tobj = tex_readers[tid]
        upright_atlas = st["canvas"].transpose(Transpose.FLIP_TOP_BOTTOM)
        target_fmt = safe_writable_texture_format(int(tobj.m_TextureFormat), high_quality_rgba)
        tobj.set_image(upright_atlas, target_format=target_fmt)
        tobj.save()

    return replaced_names
