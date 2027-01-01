"""Route dispatcher for unified Mod objects.

The loader keeps two explicit resource routes with a fixed order:

1. ``pack`` route: ``pack.json`` skin manifests (locale/Lang excluded).
2. ``traditional`` route: ``file_names`` (``.carra2`` / ``.rebank`` / ``.bank``),
   ``Installer.bat`` / ``Uninstaller.bat`` and root-level ``changes*.json`` /
   ``extra_files/`` handled by the existing Mod pipeline.

This module only computes route membership from unified :class:`ModInfo`
objects; the existing traditional handlers and :mod:`.pack_apply` execute the
actual work.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .mod_info import ModInfo, discover_mods


def build_route_table(mods_dir: str | os.PathLike[str] | None = None) -> dict[str, list[dict[str, Any]]]:
    """Return enabled Mods grouped by capability without format fields."""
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
        entry = {
            "id": info.id,
            "name": info.name,
            "source_dir": str(info.source_dir),
        }
        if info.skin_manifests:
            table["pack_skins"].append(
                {**entry, "skin_manifests": [str(p) for p in info.skin_manifests]}
            )
        if info.file_names:
            table["file_names"].append({**entry, "files": list(info.file_names)})
        if info.installer or info.uninstaller:
            table["bat"].append(
                {
                    **entry,
                    "installer": str(info.installer) if info.installer else None,
                    "uninstaller": str(info.uninstaller) if info.uninstaller else None,
                }
            )
        changes = sorted(
            p.name for p in Path(info.source_dir).glob("changes*.json") if p.is_file()
        )
        if changes:
            table["changes"].append({**entry, "changes": changes})
        if (Path(info.source_dir) / "extra_files").is_dir():
            table["extra_files"].append({**entry, "dir": str(Path(info.source_dir) / "extra_files")})
    return table


def apply_pack_route_for_mods(
    game_root: str | os.PathLike[str],
    mods_dir: str | os.PathLike[str],
    mod_root: str | os.PathLike[str],
    **kwargs: Any,
) -> dict[str, Any]:
    """Invoke the pack route using enabled pack-capable unified Mods."""
    from .pack_apply import apply_pack_route

    # planner resolves enabled pack skins itself; selected=None means all enabled.
    return apply_pack_route(game_root, mods_dir, mod_root, **kwargs)
