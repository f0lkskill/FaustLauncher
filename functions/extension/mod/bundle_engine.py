"""基于 UnityPy 的 bundle 纹理替换引擎。

这里只做 pack 路线需要的通用能力：读取原始 bundle，把计划中的立绘、
Spine PNG 与 SD 战斗帧写入对应的 Texture2D / 图集页，并给输出打上
``limbus_modded`` 标记，使现有恢复器能够识别并还原 ``__original``。
不处理事务日志、状态账本等额外系统。
"""

from __future__ import annotations

import os
import re
import struct
import warnings
from pathlib import Path
from typing import Callable

from .models import BundlePlan

_UNITY_FALLBACK = "6000.3.12f1"
_RGBA32_FORMAT = 4
_PERSONALITY_IN_NAME = re.compile(r"(?<!\d)(\d{5})(?!\d)")


def _configure_unitypy():
    """延迟导入 UnityPy 并设置兜底版本号。"""
    import UnityPy

    UnityPy.config.FALLBACK_UNITY_VERSION = _UNITY_FALLBACK
    return UnityPy


def _write_atomic(path: Path, data: bytes) -> None:
    """先写同目录临时文件，再原子替换目标文件。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as handle:
        handle.write(data)
    os.replace(tmp, path)


def _texture_name(obj) -> str:
    """读取 Texture2D 对象的资源名。"""
    try:
        tree = obj.read_typetree()
        return str(tree.get("m_Name") or "")
    except Exception:
        return ""


def _atlas_target_filter(atlas_name: str, personality_id: int | None, size, frame_size) -> bool:
    """判断一个图集页是否属于当前皮肤的写入范围。

    目标人格编号出现在图集名里时直接命中；图集名明确写着其他人格时跳过，
    避免同一 bundle 里的基础人格图集被误改；图集名没有编号时退回到帧尺寸
    与原精灵矩形完全一致的严格判断。
    """
    name = str(atlas_name or "")
    if personality_id:
        pid = str(int(personality_id))
        if pid in name:
            return True
    ids = set(_PERSONALITY_IN_NAME.findall(name))
    if ids and personality_id and str(int(personality_id)) not in ids:
        return False
    return tuple(size) == tuple(frame_size)


def _shelf_pack(items, width: int, height: int, padding: int = 2):
    """按高度降序做简单货架排布，返回 ``{key: (left, top)}`` 或 None。"""
    ordered = sorted(
        items,
        key=lambda item: (-int(item[2]), -int(item[1]), str(item[0])),
    )
    x = 0
    y = 0
    row_height = 0
    positions: dict[object, tuple[int, int]] = {}
    for key, item_width, item_height in ordered:
        item_width = int(item_width)
        item_height = int(item_height)
        if x and x + item_width + padding > width:
            x = 0
            y += row_height + padding
            row_height = 0
        if x + item_width > width or y + item_height > height:
            return None
        positions[key] = (x, y)
        x += item_width + padding
        row_height = max(row_height, item_height)
    return positions


def _paint_sd_frames(env, plan: BundlePlan, log) -> list[str]:
    """把 SD 逐帧 PNG 重排进人格图集页，并重建对应 Sprite 的四边形网格。

    原版图集采用紧凑网格打包，不同精灵的包围矩形可能互相重叠；直接按原
    矩形覆盖像素会擦坏相邻帧，部分槽位还带打包旋转，且旧轮廓会裁切新图。
    这里把目标图集页上的全部精灵（含未提供作者帧的特效精灵）重新排布成
    互不重叠的矩形，清除打包旋转并重建网格，再整体写回图集页。
    """
    from PIL import Image

    frame_paths = {
        str(name): Path(path)
        for name, path in plan.sd_frames.items()
        if str(name) and Path(path).is_file()
    }
    if not frame_paths:
        return []

    objects = {obj.path_id: obj for obj in env.objects}
    atlases: dict[int, tuple[str, list, object]] = {}
    for obj in env.objects:
        if obj.type.name != "SpriteAtlas":
            continue
        try:
            atlas = obj.read()
        except Exception:
            continue
        atlases[obj.path_id] = (str(atlas.m_Name or ""), list(atlas.m_RenderDataMap), obj)

    personality_id = plan.key.personality_id
    page_records: dict[int, list[dict]] = {}

    for obj in env.objects:
        if obj.type.name != "Sprite":
            continue
        try:
            sprite = obj.read()
        except Exception:
            continue
        atlas_name = ""
        atlas_id = 0
        render_index = -1
        render_data = None
        atlas_ref = getattr(sprite, "m_SpriteAtlas", None)
        if atlas_ref is not None and getattr(atlas_ref, "path_id", 0):
            atlas_entry = atlases.get(atlas_ref.path_id)
            if atlas_entry is not None:
                atlas_name, render_map, _atlas_obj = atlas_entry
                atlas_id = int(atlas_ref.path_id)
                for index, (key, value) in enumerate(render_map):
                    if key == sprite.m_RenderDataKey:
                        render_index = index
                        render_data = value
                        break
        else:
            for tag in getattr(sprite, "m_AtlasTags", None) or []:
                for candidate_id, (candidate_name, render_map, _atlas_obj) in atlases.items():
                    if candidate_name != tag:
                        continue
                    for index, (key, value) in enumerate(render_map):
                        if key == sprite.m_RenderDataKey:
                            atlas_name = candidate_name
                            atlas_id = candidate_id
                            render_index = index
                            render_data = value
                            break
                    if render_data is not None:
                        break
                if render_data is not None:
                    break
        if render_data is None:
            continue
        texture_ptr = getattr(render_data, "texture", None)
        texture_id = int(getattr(texture_ptr, "path_id", 0) or 0)
        if not texture_id or texture_id not in objects:
            continue
        if getattr(getattr(render_data, "alphaTexture", None), "path_id", 0):
            if log and str(sprite.m_Name or "") in frame_paths:
                log(f"SD 帧 {sprite.m_Name} 使用独立透明通道，当前未写入")
            continue

        try:
            rect = render_data.textureRect
            width = max(round(float(rect.width)), 1)
            height = max(round(float(rect.height)), 1)
        except Exception:
            continue

        name = str(sprite.m_Name or "")
        frame = None
        frame_path = frame_paths.get(name)
        if frame_path is not None:
            try:
                with Image.open(frame_path) as opened:
                    candidate = opened.convert("RGBA")
            except Exception as exc:
                if log:
                    log(f"SD 帧 {name} 读取失败: {exc}")
            else:
                if _atlas_target_filter(atlas_name, personality_id,
                                         (width, height), candidate.size):
                    frame = candidate
        page_records.setdefault(texture_id, []).append({
            "obj": obj,
            "sprite": sprite,
            "name": name,
            "frame": frame,
            "width": width,
            "height": height,
            "atlas_id": atlas_id,
            "render_index": render_index,
        })

    target_pages = [
        texture_id for texture_id, records in page_records.items()
        if any(record["frame"] is not None for record in records)
    ]
    atlas_trees: dict[int, tuple[object, dict]] = {}
    atlas_dirty: set[int] = set()
    replaced: list[str] = []

    for texture_id in target_pages:
        records = page_records.get(texture_id) or []
        if not records:
            continue
        texture_obj = objects[texture_id]
        try:
            texture_data = texture_obj.read()
            page_width = int(texture_data.m_Width)
            page_height = int(texture_data.m_Height)
        except Exception as exc:
            if log:
                log(f"SD 图集页读取失败: {exc}")
            continue

        prepared = []
        failed = False
        for record in records:
            image = record["frame"]
            if image is None:
                try:
                    image = record["sprite"].image.convert("RGBA")
                except Exception as exc:
                    if log:
                        log(f"图集精灵 {record['name']} 读取失败: {exc}")
                    failed = True
                    break
            if image.size != (record["width"], record["height"]):
                image = image.resize(
                    (record["width"], record["height"]),
                    Image.Resampling.LANCZOS,
                )
            record = dict(record)
            record["image"] = image
            prepared.append(record)
        if failed or not prepared:
            continue

        pack_items = [
            (int(record["obj"].path_id), record["image"].width, record["image"].height)
            for record in prepared
        ]
        positions = None
        for padding in (2, 1, 0):
            positions = _shelf_pack(pack_items, page_width, page_height, padding=padding)
            if positions is not None:
                break
        if positions is None:
            if log:
                log("SD 图集页重新排布失败，跳过写入")
            continue

        page_image = Image.new("RGBA", (page_width, page_height), (0, 0, 0, 0))
        page_done: list[str] = []
        page_changed: list[dict] = []
        for record in prepared:
            obj = record["obj"]
            sprite = record["sprite"]
            name = record["name"]
            image = record["image"]
            width = record["width"]
            height = record["height"]
            left, top = positions[int(obj.path_id)]
            page_image.paste(image, (left, top))
            rect_y = page_height - top - height

            try:
                from UnityPy.helpers.MeshHelper import MeshHandler

                mesh = MeshHandler(sprite.m_RD, obj.version)
                mesh.process()
                xs, ys, zs = zip(*mesh.m_Vertices)
                if len(set(zs)) != 1:
                    raise ValueError("角色精灵网格包含非平面顶点")
                x0, y0 = min(xs), min(ys)
                ppu = float(sprite.m_PixelsToUnits) or 100.0
            except Exception as exc:
                if log:
                    log(f"图集精灵 {name} 网格解析失败: {exc}")
                continue
            x1 = x0 + width / ppu
            y1 = y0 + height / ppu

            try:
                sprite_tree = obj.read_typetree()
                rd = sprite_tree["m_RD"]
                vertex_data = rd["m_VertexData"]
                channels = vertex_data["m_Channels"]
                layout = [
                    (i, c["format"], c["dimension"], c["stream"], c["offset"])
                    for i, c in enumerate(channels)
                    if c["dimension"]
                ]
                if layout != [(0, 0, 3, 0, 0), (4, 0, 2, 1, 0)]:
                    raise ValueError("精灵顶点布局不受支持")
                xyz = [value for x, y in ((x0, y0), (x0, y1), (x1, y1), (x1, y0))
                       for value in (x, y, 0.0)]
                uvs = [0.0, 0.0, 0.0, 1.0, 1.0, 1.0, 1.0, 0.0]
                vertex_data["m_VertexCount"] = 4
                vertex_data["m_DataSize"] = struct.pack("<20f", *(xyz + uvs))
                submesh = dict(rd["m_SubMeshes"][0])
                submesh.update(
                    firstByte=0,
                    indexCount=6,
                    topology=0,
                    baseVertex=0,
                    firstVertex=0,
                    vertexCount=4,
                    localAABB={
                        "m_Center": {"x": (x0 + x1) / 2.0, "y": (y0 + y1) / 2.0, "z": 0.0},
                        "m_Extent": {"x": (x1 - x0) / 2.0, "y": (y1 - y0) / 2.0, "z": 0.0},
                    },
                )
                rd["m_SubMeshes"] = [submesh]
                rd["m_IndexBuffer"] = list(struct.pack("<6H", 0, 1, 2, 0, 2, 3))
                rd["settingsRaw"] = 2
                obj.save_typetree(sprite_tree)
                record["geometry"] = (x0, y0, ppu, left, rect_y, width, height)
                page_changed.append(record)
                if record["frame"] is not None:
                    page_done.append(name)
            except Exception as exc:
                if log:
                    log(f"图集精灵 {name} 网格重建失败: {exc}")

        if not page_changed:
            continue
        for record in page_changed:
            atlas_id = int(record["atlas_id"])
            render_index = int(record["render_index"])
            if not atlas_id or render_index < 0:
                continue
            try:
                if atlas_id not in atlas_trees:
                    atlas_obj = atlases[atlas_id][2]
                    atlas_trees[atlas_id] = (atlas_obj, atlas_obj.read_typetree())
                _atlas_obj, atlas_tree = atlas_trees[atlas_id]
                entry = atlas_tree["m_RenderDataMap"][render_index][1]
                x0, y0, ppu, left, rect_y, width, height = record["geometry"]
                settings_raw = int(entry.get("settingsRaw", 0))
                entry["settingsRaw"] = (settings_raw & ~(0xF << 2)) | (1 << 1)
                entry["textureRect"] = {
                    "x": float(left),
                    "y": float(rect_y),
                    "width": float(width),
                    "height": float(height),
                }
                entry["uvTransform"] = {
                    "x": ppu,
                    "y": float(left) - x0 * ppu,
                    "z": ppu,
                    "w": float(rect_y) - y0 * ppu,
                }
                atlas_dirty.add(atlas_id)
            except Exception as exc:
                if log:
                    log(f"图集精灵 {record['name']} 布局更新失败: {exc}")
        try:
            texture_data.set_image(page_image, target_format=_RGBA32_FORMAT)
            texture_obj.save_typetree(texture_data)
        except Exception as exc:
            if log:
                log(f"SD 图集页写回失败: {exc}")
            continue
        replaced.extend(page_done)

    for atlas_id in atlas_dirty:
        atlas_obj, atlas_tree = atlas_trees[atlas_id]
        try:
            atlas_obj.save_typetree(atlas_tree)
        except Exception as exc:
            if log:
                log(f"图集渲染数据写回失败: {exc}")
    return replaced

def patch_bundle(
    plan: BundlePlan,
    source_path: Path,
    output_path: Path,
    *,
    log: Callable[[str], None] | None = None,
) -> dict[str, object] | None:
    """把计划应用到单个 bundle，未产生修改时返回 None。"""
    # 校验输入文件并整理需要替换的纹理名称表。
    UnityPy = _configure_unitypy()
    source_path = Path(source_path)
    output_path = Path(output_path)
    if not source_path.is_file():
        return None

    wanted: dict[str, Path] = {}
    for name, path in plan.illusts.items():
        wanted.setdefault(str(name), Path(path))
    for name, path in plan.spine_textures.items():
        wanted.setdefault(str(name), Path(path))
    has_sd_frames = any(Path(path).is_file() for path in plan.sd_frames.values())
    if not wanted and not has_sd_frames:
        return None

    # 加载原始 bundle，逐个匹配 Texture2D 并写入新图像。
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        env = UnityPy.load(source_path.read_bytes())
        replaced: list[str] = []
        from PIL import Image

        for obj in env.objects:
            if obj.type.name != "Texture2D":
                continue

            # 只处理计划中明确列出的纹理名称。
            name = _texture_name(obj)
            png_path = wanted.get(name)
            if png_path is None or not png_path.is_file():
                continue

            # 读取纹理对象并替换像素数据。
            try:
                texture = obj.read()
                with Image.open(png_path) as image:
                    texture.set_image(image.convert("RGBA"))
                obj.save_typetree(texture)
                replaced.append(name)
            except Exception as exc:
                if log:
                    log(f"纹理 {name} 替换失败: {exc}")

        replaced_frames = _paint_sd_frames(env, plan, log)

        # 没有任何纹理被替换时视为未修改。
        if not replaced and not replaced_frames:
            return None

        # 写入现有恢复器可识别的标记并保存 bundle。
        try:
            env.file.version_player = "limbus_modded"  # pyright: ignore[reportAttributeAccessIssue]
        except Exception:
            pass
        payload = env.file.save(packer="lz4")  # pyright: ignore[reportAttributeAccessIssue]

    # 原子写入输出文件并返回结果摘要。
    _write_atomic(output_path, payload)
    return {
        "target": plan.key.key,
        "replaced_textures": replaced,
        "replaced_frames": replaced_frames,
        "output": str(output_path),
    }
