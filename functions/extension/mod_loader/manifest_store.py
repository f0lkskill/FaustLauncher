"""读取与原子写入统一投放清单 ``launcher_manifest.json``。

顶层保存传统 ``file_names`` 投放条目和 ``__meta__``；``__loader__`` 记录
loader 的已应用状态：传统 ``files``、pack 路线的 ``skin_targets`` 目标索引、
可选的 ``skin_signature`` 以及 ``applied_at``。所有写入都保留其他调用方
维护的字段，尤其不会在传统清单写入时抹掉 ``skin_targets``。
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
SKIN_TARGETS_KEY = "skin_targets"
SKIN_SIGNATURE_KEY = "skin_signature"
FILES_KEY = "files"
APPLIED_AT_KEY = "applied_at"

_UNSET = object()


def is_reserved(name: str) -> bool:
    """判断清单顶层键是否为保留键（不是投放文件）。"""
    return name in (META_KEY, LOADER_KEY)


def manifest_path(mod_root: str | os.PathLike[str]) -> str:
    """返回投放目录下清单文件的完整路径。"""
    return os.path.join(os.fspath(mod_root), MANIFEST_NAME)


def read_manifest(mod_root: str | os.PathLike[str]) -> dict[str, Any]:
    """读取清单；缺失、损坏或不是对象时返回空字典。"""
    try:
        with open(manifest_path(mod_root), "r", encoding="utf-8") as fp:
            data = json.load(fp)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _entries(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        name: info for name, info in data.items()
        if not is_reserved(name) and isinstance(info, dict)
    }


def normalize_skin_targets(targets: Any) -> list[dict[str, str]]:
    """规范化 pack 目标索引：只保留目标标识与备份类别标记。"""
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
    """读取 ``__loader__`` 状态；缺失或格式无效时返回空字典。"""
    data = read_manifest(mod_root)
    loader = data.get(LOADER_KEY)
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
    """写入统一投放清单。

    Args:
        mod_root: 投放目录。
        entries: 文件名到条目字典的映射。
        loader: ``__loader__`` 状态。传入 ``None`` 表示使“已应用”状态失效，
            但保留已有的 ``skin_targets`` 目标索引供卸载/重放定位；传入字典
            时与已有 ``__loader__`` 合并，保留未显式覆盖的目标索引。
    """
    path = manifest_path(mod_root)
    existing = read_manifest(mod_root)
    existing_loader = existing.get(LOADER_KEY)
    existing_loader = (
        dict(existing_loader) if isinstance(existing_loader, dict) else {}
    )

    payload: dict[str, Any] = {
        name: info for name, info in (entries or {}).items()
        if not is_reserved(name)
    }
    payload[META_KEY] = {
        "version": MANIFEST_VERSION,
        "written": datetime.datetime.now().isoformat(timespec="seconds"),
    }

    if loader is None:
        kept_targets = existing_loader.get(SKIN_TARGETS_KEY)
        new_loader: dict[str, Any] = {}
        if kept_targets:
            normalized = normalize_skin_targets(kept_targets)
            if normalized:
                new_loader[SKIN_TARGETS_KEY] = normalized
    elif replace_loader:
        new_loader = dict(loader)
    else:
        new_loader = dict(existing_loader)
        new_loader.update(loader)

    if new_loader:
        payload[LOADER_KEY] = new_loader

    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(payload, fp, ensure_ascii=False, indent=2)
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
    """更新 ``__loader__`` 的指定字段，保留传统条目与未指定字段。"""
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
            if applied_at is None else str(applied_at)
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
    """Clear applied state while preserving traditional entries.

    ``skin_targets`` defaults to keeping the existing target index; pass a list
    to replace it (for example after restoring some pack targets) or an empty
    list to clear it.
    """
    data = read_manifest(mod_root)
    entries = _entries(data)
    if skin_targets is _UNSET:
        write_manifest(mod_root, entries, loader=None)
        return
    existing = data.get(LOADER_KEY)
    existing = dict(existing) if isinstance(existing, dict) else {}
    normalized = normalize_skin_targets(skin_targets)
    existing.pop(FILES_KEY, None)
    existing.pop(SKIN_SIGNATURE_KEY, None)
    existing.pop(APPLIED_AT_KEY, None)
    if normalized:
        existing[SKIN_TARGETS_KEY] = normalized
    else:
        existing.pop(SKIN_TARGETS_KEY, None)
    write_manifest(mod_root, entries, loader=existing, replace_loader=True)
