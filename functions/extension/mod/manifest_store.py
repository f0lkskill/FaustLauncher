"""统一投放清单 ``launcher_manifest.json`` 的读写。

清单顶层保存传统投放文件条目与 ``__meta__``，``__loader__`` 保存加载器
运行状态：传统文件列表 ``files``、pack 目标索引 ``skin_targets``、选择
签名 ``skin_signature`` 与最近应用时间 ``applied_at``。

本模块保证任何一方写入时都不会误删另一方维护的字段。
"""

from __future__ import annotations

import datetime
import json
import os
from typing import Any

MANIFEST_NAME = "launcher_manifest.json"
MANIFEST_VERSION = 3
META_KEY = "__meta__"
LOADER_KEY = "__loader__"
FILES_KEY = "files"
SKIN_TARGETS_KEY = "skin_targets"
SKIN_SIGNATURE_KEY = "skin_signature"
APPLIED_AT_KEY = "applied_at"

_UNSET = object()


def is_reserved(name: str) -> bool:
    """判断顶层键是否为保留键而非投放文件。"""
    return name in (META_KEY, LOADER_KEY)


def manifest_path(mod_root: str | os.PathLike[str]) -> str:
    """返回投放目录下的清单文件路径。"""
    return os.path.join(os.fspath(mod_root), MANIFEST_NAME)


def read_manifest(mod_root: str | os.PathLike[str]) -> dict[str, Any]:
    """读取清单；文件缺失、损坏或不是对象时返回空字典。"""
    try:
        with open(manifest_path(mod_root), "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _entries(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """提取清单中的传统投放条目。"""
    return {
        name: info
        for name, info in data.items()
        if not is_reserved(name) and isinstance(info, dict)
    }


def normalize_skin_targets(targets: Any) -> list[dict[str, str]]:
    """规范化 pack 目标索引，只保留目标标识与备份类别。"""
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in targets or []:
        if not isinstance(item, dict):
            continue
        target = str(item.get("target") or "").strip()
        if not target or target in seen:
            continue
        entry = {"target": target}
        backup = str(item.get("backup") or "").strip()
        if backup:
            entry["backup"] = backup
        result.append(entry)
        seen.add(target)
    return result


def read_loader(mod_root: str | os.PathLike[str]) -> dict[str, Any]:
    """读取 ``__loader__`` 状态；缺失或格式错误时返回空字典。"""
    loader = read_manifest(mod_root).get(LOADER_KEY)
    return dict(loader) if isinstance(loader, dict) else {}


def read_skin_targets(mod_root: str | os.PathLike[str]) -> list[dict[str, str]]:
    """读取 pack 路线记录的目标索引。"""
    return normalize_skin_targets(read_loader(mod_root).get(SKIN_TARGETS_KEY))


def write_manifest(
    mod_root: str | os.PathLike[str],
    entries: dict[str, dict[str, Any]],
    loader: dict[str, Any] | None = None,
    *,
    replace_loader: bool = False,
) -> None:
    """原子写入统一投放清单。

    Args:
        mod_root: 投放目录。
        entries: 传统投放文件条目。
        loader: ``__loader__`` 状态。传 ``None`` 表示清除已应用状态，但保留
            ``skin_targets`` 目标索引，便于卸载时定位。
        replace_loader: 为 True 时用传入字典完整替换 ``__loader__``，
            否则与现有状态合并并保留未覆盖字段。
    """
    # 1. 读取旧清单，保留其他调用方维护的 __loader__ 字段。
    path = manifest_path(mod_root)
    existing = read_manifest(mod_root)
    old_loader = existing.get(LOADER_KEY)
    old_loader = dict(old_loader) if isinstance(old_loader, dict) else {}

    # 2. 组装顶层传统投放条目与元信息。
    payload: dict[str, Any] = {
        name: info for name, info in (entries or {}).items() if not is_reserved(name)
    }
    payload[META_KEY] = {
        "version": MANIFEST_VERSION,
        "written": datetime.datetime.now().isoformat(timespec="seconds"),
    }

    # 3. 根据调用意图生成新的 __loader__ 状态。
    if loader is None:
        # 3.1 只清除已应用状态，保留 pack 目标索引供卸载定位。
        kept_targets = normalize_skin_targets(old_loader.get(SKIN_TARGETS_KEY))
        new_loader: dict[str, Any] = {}
        if kept_targets:
            new_loader[SKIN_TARGETS_KEY] = kept_targets
    elif replace_loader:
        # 3.2 完整替换 __loader__，用于精确清理指定字段。
        new_loader = dict(loader)
    else:
        # 3.3 合并更新，保留未显式覆盖的字段。
        new_loader = dict(old_loader)
        new_loader.update(loader)

    if new_loader:
        payload[LOADER_KEY] = new_loader

    # 4. 先写临时文件，再原子替换正式清单。
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as exc:
        print(f"写入 mod 清单失败: {exc}", flush=True)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def update_loader(
    mod_root: str | os.PathLike[str],
    *,
    files: Any = _UNSET,
    skin_targets: Any = _UNSET,
    skin_signature: Any = _UNSET,
    applied_at: Any = _UNSET,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """只更新 ``__loader__`` 中指定的字段，其余条目与字段原样保留。"""
    data = read_manifest(mod_root)
    loader = data.get(LOADER_KEY)
    loader = dict(loader) if isinstance(loader, dict) else {}
    if files is not _UNSET:
        loader[FILES_KEY] = [str(item) for item in (files or [])]
    if skin_targets is not _UNSET:
        loader[SKIN_TARGETS_KEY] = normalize_skin_targets(skin_targets)
    if skin_signature is not _UNSET:
        if skin_signature is None:
            loader.pop(SKIN_SIGNATURE_KEY, None)
        else:
            loader[SKIN_SIGNATURE_KEY] = skin_signature
    if applied_at is not _UNSET:
        loader[APPLIED_AT_KEY] = (
            datetime.datetime.now().isoformat(timespec="seconds")
            if applied_at is None
            else str(applied_at)
        )
    if extra:
        loader.update(extra)
    write_manifest(mod_root, _entries(data), loader=loader)
    return loader


def invalidate_loader(
    mod_root: str | os.PathLike[str],
    *,
    skin_targets: Any = _UNSET,
) -> None:
    """清除已应用状态并保留传统投放条目。

    ``skin_targets`` 不传时保留原目标索引；传入列表时用该列表替换目标
    索引，传空列表则清除目标索引。
    """
    data = read_manifest(mod_root)
    entries = _entries(data)
    if skin_targets is _UNSET:
        write_manifest(mod_root, entries, loader=None)
        return
    old_loader = data.get(LOADER_KEY)
    loader = dict(old_loader) if isinstance(old_loader, dict) else {}
    targets = normalize_skin_targets(skin_targets)
    for key in (FILES_KEY, SKIN_SIGNATURE_KEY, APPLIED_AT_KEY):
        loader.pop(key, None)
    if targets:
        loader[SKIN_TARGETS_KEY] = targets
    else:
        loader.pop(SKIN_TARGETS_KEY, None)
    write_manifest(mod_root, entries, loader=loader, replace_loader=True)
