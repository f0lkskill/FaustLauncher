"""基于 UnityPy 的 bundle 纹理替换引擎。

这里只做 pack 路线需要的通用能力：读取原始 bundle，把计划中的立绘和
Spine PNG 写入对应名称的 Texture2D，并给输出打上 ``limbus_modded`` 标记，
使现有恢复器能够识别并还原 ``__original``。不处理事务日志、状态账本等
额外系统。
"""

from __future__ import annotations

import os
import warnings
from pathlib import Path
from typing import Callable

from .models import BundlePlan

_UNITY_FALLBACK = "6000.3.12f1"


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


def patch_bundle(
    plan: BundlePlan,
    source_path: Path,
    output_path: Path,
    *,
    log: Callable[[str], None] | None = None,
) -> dict[str, object] | None:
    """把计划应用到单个 bundle，未产生修改时返回 None。"""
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
    if not wanted:
        return None

    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        env = UnityPy.load(source_path.read_bytes())
        replaced: list[str] = []
        from PIL import Image

        for obj in env.objects:
            if obj.type.name != "Texture2D":
                continue
            name = _texture_name(obj)
            png_path = wanted.get(name)
            if png_path is None or not png_path.is_file():
                continue
            try:
                texture = obj.read()
                with Image.open(png_path) as image:
                    texture.set_image(image.convert("RGBA"))
                obj.save_typetree(texture)
                replaced.append(name)
            except Exception as exc:
                if log:
                    log(f"纹理 {name} 替换失败: {exc}")
        if not replaced:
            return None
        try:
            env.file.version_player = "limbus_modded"
        except Exception:
            pass
        payload = env.file.save(packer="lz4")
    _write_atomic(output_path, payload)
    return {
        "target": plan.key.key,
        "replaced_textures": replaced,
        "output": str(output_path),
    }
