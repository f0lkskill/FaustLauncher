"""本地资源清单索引。

扫描过程不导入第三方插件，也不发起任何云端请求，确保离线时首屏可用。
"""

from __future__ import annotations

import os
from pathlib import Path

from functions.base.common.json_io import read_json
from functions.extension.mod_loader import (
    load_mod_info,
    mod_manifest_path,
    update_mod_settings,
)

# 资源类型 -> (本地目录名, 传统清单文件名)。
# Mod 同时支持新式 pack.json，实际清单由公共 mod_loader 接口解析。
KINDS = {
    "addon": ("addons", "addon_info.json"),
    "mod": ("mods", "mod_info.json"),
}


def author_names(authors):
    """把不同历史格式的作者字段统一成中文顿号分隔的名字。"""
    if isinstance(authors, dict):
        authors = list(authors)
    if not isinstance(authors, list):
        authors = [authors] if authors else []
    names = []
    for author in authors:
        if isinstance(author, dict):
            names.append(str(author.get("name", "")))
        else:
            names.append(str(author))
    return "、".join(names)


def names(values):
    """把字符串或列表规范成去空白后的字符串列表。"""
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        return []
    return [str(value).strip() for value in values if str(value).strip()]


def profile(kind, key, data):
    """把资源清单整理成桌面端和兼容界面共用的摘要字段。"""
    settings = data.get("settings") or {}
    if not isinstance(settings, dict):
        raise ValueError("资源设置格式错误")

    permanent = kind == "addon" and bool(data.get("permanent"))
    tags = list(dict.fromkeys(names(data.get("tags"))))
    count = data.get("download_count")
    authors = data.get("authors") or data.get("author")

    # 新版作者字段是 {名字: 主页}，只保留 HTTPS 主页链接。
    links = []
    if isinstance(authors, dict):
        for name, url in authors.items():
            links.append(
                {
                    "name": str(name),
                    "url": url if isinstance(url, str) and url.startswith("https://") else "",
                }
            )

    return {
        "kind": kind,
        "key": key,
        "name": str(data.get("name") or key),
        "author": author_names(authors),
        "authors": links,
        "download_count": min(2**63 - 1, max(0, count)) if type(count) is int else 0,
        "tags": tags,
        "is_new": data.get("is_new") is True or "新发布" in tags,
        "version": str(data.get("version") or ""),
        "description": str(data.get("desc") or data.get("description") or "").strip()[:4000],
        "enabled": permanent or bool(settings.get("enable", kind == "addon")),
        "permanent": permanent,
        "requires": names(data.get("requires")),
    }


class Library:
    """扫描本地资源目录，并缓存没有变化的清单元数据。"""

    def __init__(self, root: Path):
        self.root = root.resolve()
        self._cache = {}

    def path(self, kind: str, key: str) -> Path:
        """校验资源类型与目录名，返回安全的清单路径。"""
        if (
            kind not in KINDS
            or not isinstance(key, str)
            or key in {"", ".", ".."}
            or any(c in key for c in ("/", "\\", ":", "\0"))
        ):
            raise ValueError("无效的资源目录。")

        directory, filename = KINDS[kind]
        base = self.root / directory
        folder = base / key
        if kind == "mod":
            path = mod_manifest_path(folder)
            safe = path is not None and path.is_file() and path.resolve() == path
        else:
            path = folder / filename
            safe = path.is_file() and path.resolve() == path
        if key != key.rstrip(". ") or not safe:
            raise ValueError("资源清单不存在，或目录指向了其他位置。")
        return path

    def scan(self) -> list:
        """扫描全部资源；无法读取的条目以错误项返回，不影响其他条目。"""
        fresh = {}
        items = []

        for kind, (directory, filename) in KINDS.items():
            base = self.root / directory
            if not base.is_dir() or base.resolve() != base:
                continue

            manifest_names = (
                ("pack.json", "mod_info.json")
                if kind == "mod"
                else (filename,)
            )
            for entry in sorted(base.iterdir(), key=lambda p: p.name.casefold()):
                try:
                    # 跳过符号链接和目录联接，防止扫描到资源目录之外。
                    if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
                        continue
                    manifest_paths = [
                        entry / name
                        for name in manifest_names
                        if (entry / name).is_file()
                    ]
                    if not manifest_paths:
                        continue

                    path = self.path(kind, entry.name)
                    manifest_stats = tuple(
                        (
                            candidate.name,
                            candidate.stat().st_mtime_ns,
                            candidate.stat().st_size,
                        )
                        for candidate in manifest_paths
                    )
                    stamp = (
                        entry.name,
                        manifest_stats,
                        entry.stat().st_mtime_ns,
                    )
                    item = self._cache.get(stamp)
                    if item is None:
                        if kind == "mod":
                            info_obj = load_mod_info(entry, strict=True)
                            if info_obj is None:
                                continue
                            info = info_obj.as_dict()
                        else:
                            info = read_json(path)
                            if not isinstance(info, dict):
                                raise ValueError("清单不是 JSON 对象")
                        item = profile(kind, entry.name, info)

                        if kind == "mod":
                            icon = info_obj.icon_path
                        else:
                            icon = next(
                                (
                                    candidate
                                    for candidate in (
                                        entry / "icon.png",
                                        entry / "icon.jpg",
                                        entry / "icon.webp",
                                    )
                                    if candidate.is_file()
                                    and candidate.resolve() == candidate
                                    and candidate.stat().st_size <= 4_194_304
                                ),
                                None,
                            )
                        if icon:
                            item["icon"] = os.fspath(icon)

                    fresh[stamp] = item
                    items.append(dict(item))
                except (ValueError, OSError, TypeError) as error:
                    items.append(
                        {
                            "kind": kind,
                            "key": entry.name,
                            "name": entry.name,
                            "error": f"无法读取清单 · {error}",
                            "enabled": False,
                        }
                    )

        self._cache = fresh

        # 建立可用资源名称索引，用于计算每个资源缺少哪些依赖。
        available = {
            (item["kind"], name.casefold())
            for item in items
            if not item.get("error")
            for name in (item["key"], item["name"])
        }
        for item in items:
            item["missing"] = [
                name
                for name in item.get("requires", [])
                if ("addon", name.casefold()) not in available
                and (
                    item["kind"] == "addon"
                    or ("mod", name.casefold()) not in available
                )
            ]
        return items

    def set_enabled(self, kind, key, enabled, addon_api):
        """切换资源启用状态；插件复用兼容界面的依赖提醒与热重载流程。"""
        if type(enabled) is not bool:
            raise ValueError("需要布尔值。")
        self.path(kind, key)

        if kind == "mod":
            try:
                update_mod_settings(
                    self.root / KINDS[kind][0] / key, enabled=enabled
                )
            except (FileNotFoundError, OSError, ValueError) as error:
                raise ValueError("资源清单不存在，或目录指向了其他位置。") from error
            return self.scan()

        path = self.path(kind, key)
        info = read_json(path)
        if not isinstance(info, dict) or not isinstance(info.get("settings", {}), dict):
            raise ValueError("资源清单格式错误。")

        if info.get("permanent") and not enabled:
            raise ValueError("依赖库需要保持启用。")
        # 插件与 Web/Tk 共用同一套依赖通知与热重载逻辑。
        result = addon_api().set_addon_enabled(key, enabled)
        if result.get("error"):
            raise RuntimeError(result["error"])

        return self.scan()
