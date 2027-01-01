"""Mod 能力路由表与 pack 路线入口。

传统投放文件、脚本、根目录 changes/extra_files 继续由既有 Mod 流程处理，
pack 皮肤资源走本模块调用的独立路线。本模块只整理路由信息，不修改文件。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .mod_info import discover_mods


def build_route_table(
    mods_dir: str | os.PathLike[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """按能力列出启用 Mod 的路由条目，不包含包格式字段。"""
    table: dict[str, list[dict[str, Any]]] = {
        "pack_skins": [],
        "file_names": [],
        "bat": [],
        "changes": [],
        "extra_files": [],
    }
    for info in discover_mods(mods_dir):
        if not info.enabled:
            continue
        base = {
            "id": info.id,
            "name": info.name,
            "source_dir": str(info.source_dir),
        }
        if info.skin_manifests:
            table["pack_skins"].append(
                {**base, "skin_manifests": [str(item) for item in info.skin_manifests]}
            )
        if info.file_names:
            table["file_names"].append({**base, "files": list(info.file_names)})
        if info.installer or info.uninstaller:
            table["bat"].append(
                {
                    **base,
                    "installer": str(info.installer) if info.installer else None,
                    "uninstaller": str(info.uninstaller) if info.uninstaller else None,
                }
            )
        changes = sorted(
            item.name for item in Path(info.source_dir).glob("changes*.json") if item.is_file()
        )
        if changes:
            table["changes"].append({**base, "changes": changes})
        extra_dir = Path(info.source_dir) / "extra_files"
        if extra_dir.is_dir():
            table["extra_files"].append({**base, "dir": str(extra_dir)})
    return table


def apply_pack_route_for_mods(
    game_root: str | os.PathLike[str],
    mods_dir: str | os.PathLike[str],
    mod_root: str | os.PathLike[str],
    **kwargs: Any,
) -> dict[str, Any]:
    """调用 pack 路线处理全部启用的皮肤资源。"""
    from .pack_apply import apply_pack_route

    return apply_pack_route(game_root, mods_dir, mod_root, **kwargs)
