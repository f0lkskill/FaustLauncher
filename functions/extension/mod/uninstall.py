"""pack 路线目标卸载解析与加载状态失效。

清单 ``__loader__.skin_targets`` 只保存稳定目标标识与备份类别。本模块
负责把标识还原成游戏文件路径、生成兼容现有强卸载流程的扫描项，并在
还原后清除对应目标与已应用状态。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from .environment import find_bundle_by_query, index_personalities, parse_catalog
from .manifest_store import invalidate_loader, manifest_path, read_skin_targets
from .pack_apply import build_project_config
from .skin_manifest import load_manifest


def _resolve_personality_target(cfg, target: str) -> Path | None:
    """把 ``personality:<pid>:<role>`` 解析为缓存中的 ``__data``。"""
    parts = target.split(":")
    if len(parts) < 3:
        return None
    try:
        pid = int(parts[1])
    except ValueError:
        return None
    role = ":".join(parts[2:])
    bundles = index_personalities(parse_catalog(cfg))
    record = bundles.get(pid, {}).get(role)
    if record is None or not record.data_path.is_file():
        return None
    return record.data_path


def _resolve_shared_target(cfg, target: str) -> Path | None:
    """把 ``shared:<query>`` 解析为共享 bundle 缓存文件。"""
    query = target.split(":", 1)[1] if ":" in target else ""
    if not query:
        return None
    record = find_bundle_by_query(parse_catalog(cfg), query)
    if record is None or not record.data_path.is_file():
        return None
    return record.data_path


def resolve_skin_target(target: str, cfg) -> tuple[str, str] | None:
    """把清单目标标识解析成 ``(kind, path)``，供强卸载流程使用。"""
    target = str(target or "").strip()
    if not target:
        return None
    if target.startswith("bank:"):
        name = target.split(":", 1)[1].strip()
        if not name:
            return None
        return "rebank", str(cfg.fmod_dir / name)
    if target.startswith("personality:"):
        path = _resolve_personality_target(cfg, target)
        return ("carra2", str(path)) if path is not None else None
    if target.startswith("shared:"):
        path = _resolve_shared_target(cfg, target)
        return ("carra2", str(path)) if path is not None else None
    return None


def _mod_candidates(mod_dir: str, cfg) -> set[str]:
    """计算某个 Mod 可能拥有的皮肤目标标识集合。"""
    from .mod_info import load_mod_info

    info = load_mod_info(mod_dir)
    if info is None or not info.skin_manifests:
        return set()
    candidates: set[str] = set()
    pack_meta = dict(info.raw)
    pack_meta["_pack_dir"] = str(info.source_dir)
    for manifest_path in info.skin_manifests:
        try:
            manifest = load_manifest(Path(manifest_path).parent, cfg=cfg, pack_meta=pack_meta)
        except Exception:
            continue
        if manifest.target_kind == "personality" and manifest.personality_id > 0:
            candidates.add(f"personality:{manifest.personality_id}:")
        for patch in manifest.fx_shared_bundle_patches:
            query = str(patch.get("source_bundle_query") or patch.get("bundle_query") or "").strip()
            if query:
                candidates.add(f"shared:{query}")
    return candidates


def _matches(candidate: str, target: str) -> bool:
    """判断候选标识是否匹配目标标识。"""
    if candidate.endswith(":"):
        return target.startswith(candidate)
    return target == candidate


def collect_pack_scan_items(
    *,
    mod_name: str | None = None,
    mod_root: str,
    game_path: str,
    launcher_mods_dir: str,
    log=None,
) -> list[dict[str, Any]]:
    """根据清单生成强卸载扫描项。"""
    # 1. 读取清单中记录的目标索引，没有记录时直接返回。
    stored = read_skin_targets(mod_root)
    if not stored:
        return []
    cfg = build_project_config(game_path, launcher_mods_dir, mod_root=mod_root)

    # 2. 单 Mod 卸载时，先计算该 Mod 可能拥有的目标范围。
    candidates: set[str] | None = None
    if mod_name:
        folder = os.path.join(launcher_mods_dir, mod_name)
        if not os.path.isdir(folder):
            return []
        candidates = _mod_candidates(folder, cfg)

    # 3. 逐个目标解析为实际游戏路径，并转换成强卸载扫描项。
    items: list[dict[str, Any]] = []
    for entry in stored:
        target = entry["target"]

        # 3.1 按 Mod 归属过滤，避免单 Mod 卸载影响其他皮肤。
        if candidates is not None and not any(_matches(c, target) for c in candidates):
            continue

        # 3.2 把目标标识解析成游戏文件路径。
        resolved = resolve_skin_target(target, cfg)
        if resolved is None:
            continue
        kind, path = resolved

        # 3.3 carra2 目标按现有卸载约定使用 <hash1> 缓存目录。
        if kind == "carra2" and Path(path).name == "__data":
            target_path = str(Path(path).parent.parent)
        else:
            target_path = path

        items.append(
            {
                "name": f"pack:{target}",
                "path": target_path,
                "source": "pack",
                "origin": "pack",
                "skin_target": target,
                "kind": kind,
                "target": target_path,
                "targets": [target_path],
                "exists": os.path.exists(target_path),
            }
        )
    return items


def prune_skin_targets(mod_root: str, restored_targets) -> None:
    """移除已还原目标并失效加载器已应用状态。"""
    # 1. 清单不存在时无需处理。
    if not os.path.isfile(manifest_path(mod_root)):
        return

    # 2. 从目标索引中剔除本次已还原的目标。
    restored = {str(item) for item in (restored_targets or []) if item}
    remaining = [
        entry for entry in read_skin_targets(mod_root)
        if entry["target"] not in restored
    ]

    # 3. 失效已应用状态，保证下次加载会按当前启用集合重新执行。
    invalidate_loader(mod_root, skin_targets=remaining)
