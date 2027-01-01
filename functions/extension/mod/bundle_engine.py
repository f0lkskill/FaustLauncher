"""基于 UnityPy 的 bundle 纹理替换引擎。

这里只做 pack 路线需要的通用能力：读取原始 bundle，把计划中的立绘、
Spine PNG 与 SD 战斗帧写入对应的 Texture2D / 图集页，并给输出打上
``limbus_modded`` 标记，使现有恢复器能够识别并还原 ``__original``。
不处理事务日志、状态账本等额外系统。
"""

from __future__ import annotations

import os
import re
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


def _paint_sd_frames(env, plan: BundlePlan, log) -> list[str]:
    """把 SD 逐帧 PNG 画进人格图集页对应的 Sprite 矩形。"""
    from PIL import Image

    frame_paths = {
        str(name): Path(path)
        for name, path in plan.sd_frames.items()
        if str(name) and Path(path).is_file()
    }
    if not frame_paths:
        return []

    objects = {obj.path_id: obj for obj in env.objects}
    atlases: dict[int, tuple[str, list]] = {}
    for obj in env.objects:
        if obj.type.name != "SpriteAtlas":
            continue
        try:
            atlas = obj.read()
        except Exception:
            continue
        atlases[obj.path_id] = (str(atlas.m_Name or ""), list(atlas.m_RenderDataMap))

    textures: dict[int, tuple[object, object, object]] = {}
    painted_textures: set[int] = set()
    replaced: list[str] = []
    personality_id = plan.key.personality_id

    for obj in env.objects:
        if obj.type.name != "Sprite":
            continue
        try:
            sprite = obj.read()
        except Exception:
            continue
        name = str(sprite.m_Name or "")
        frame_path = frame_paths.get(name)
        if frame_path is None:
            continue

        atlas_name = ""
        render_data = None
        atlas_ref = getattr(sprite, "m_SpriteAtlas", None)
        if atlas_ref is not None and getattr(atlas_ref, "path_id", 0):
            atlas_entry = atlases.get(atlas_ref.path_id)
            if atlas_entry is not None:
                atlas_name, render_map = atlas_entry
                for key, value in render_map:
                    if key == sprite.m_RenderDataKey:
                        render_data = value
                        break
        else:
            for tag in getattr(sprite, "m_AtlasTags", None) or []:
                for candidate_name, render_map in atlases.values():
                    if candidate_name != tag:
                        continue
                    for key, value in render_map:
                        if key == sprite.m_RenderDataKey:
                            atlas_name = candidate_name
                            render_data = value
                            break
                    if render_data is not None:
                        break
                if render_data is not None:
                    break
        if render_data is None:
            render_data = getattr(sprite, "m_RD", None)
        if render_data is None:
            continue
        if getattr(getattr(render_data, "alphaTexture", None), "path_id", 0):
            if log:
                log(f"SD 帧 {name} 使用独立透明通道，当前未写入")
            continue

        try:
            rect = render_data.textureRect
            width = max(round(float(rect.width)), 1)
            height = max(round(float(rect.height)), 1)
            with Image.open(frame_path) as opened:
                frame = opened.convert("RGBA")
        except Exception as exc:
            if log:
                log(f"SD 帧 {name} 读取失败: {exc}")
            continue
        if not _atlas_target_filter(atlas_name, personality_id,
                                     (width, height), frame.size):
            continue

        texture_ptr = getattr(render_data, "texture", None)
        texture_id = getattr(texture_ptr, "path_id", 0)
        if not texture_id or texture_id not in objects:
            continue
        if texture_id not in textures:
            texture_obj = objects[texture_id]
            try:
                texture_data = texture_obj.read()
                atlas_image = texture_data.image.convert("RGBA")
            except Exception as exc:
                if log:
                    log(f"图集纹理 {name} 解码失败: {exc}")
                continue
            textures[texture_id] = (texture_obj, texture_data, atlas_image)
        texture_obj, texture_data, atlas_image = textures[texture_id]

        if frame.size != (width, height):
            frame = frame.resize((width, height), Image.Resampling.LANCZOS)
        left = max(round(float(rect.x)), 0)
        # Unity 的 textureRect 以左下角为原点，PIL 图像以左上角为原点。
        top = atlas_image.height - round(float(rect.y)) - height
        atlas_image.paste(frame, (left, max(top, 0)))
        painted_textures.add(texture_id)
        replaced.append(name)

    for texture_id in painted_textures:
        texture_obj, texture_data, atlas_image = textures[texture_id]
        try:
            texture_data.set_image(atlas_image, target_format=_RGBA32_FORMAT)
            texture_obj.save_typetree(texture_data)
        except Exception as exc:
            if log:
                log(f"图集纹理写回失败: {exc}")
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
