"""Local manifest index. No imports of third-party add-ons or cloud requests on scan."""

from __future__ import annotations

import os
from pathlib import Path

from functions.base.common.json_io import read_json, write_json

KINDS = {"addon": ("addons", "addon_info.json"), "mod": ("mods", "mod_info.json")}


def author_names(authors):
    if isinstance(authors, dict):
        authors = list(authors)
    if not isinstance(authors, list):
        authors = [authors] if authors else []
    return "、".join(str(a.get("name", "") if isinstance(a, dict) else a) for a in authors)


def names(values):
    if isinstance(values, str):
        values = [values]
    return [str(v).strip() for v in values if str(v).strip()] if isinstance(values, list) else []


def profile(kind, key, data):
    settings = data.get("settings") or {}
    if not isinstance(settings, dict):
        raise ValueError("资源设置格式错误")
    permanent = kind == "addon" and bool(data.get("permanent"))
    tags = list(dict.fromkeys(names(data.get("tags"))))
    count = data.get("download_count")
    authors = data.get("authors") or data.get("author")
    links = (
        [
            {
                "name": str(name),
                "url": url if isinstance(url, str) and url.startswith("https://") else "",
            }
            for name, url in authors.items()
        ]
        if isinstance(authors, dict)
        else []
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
    def __init__(self, root: Path):
        self.root = root.resolve()
        self._cache = {}

    def path(self, kind: str, key: str) -> Path:
        if (
            kind not in KINDS
            or not isinstance(key, str)
            or key in {"", ".", ".."}
            or any(c in key for c in ("/", "\\", ":", "\0"))
        ):
            raise ValueError("无效的资源目录。")
        directory, filename = KINDS[kind]
        base = self.root / directory
        path = base / key / filename
        if key != key.rstrip(". ") or not path.is_file() or path.resolve() != path:
            raise ValueError("资源清单不存在，或目录指向了其他位置。")
        return path

    def scan(self) -> list:
        fresh = {}
        items = []
        for kind, (directory, filename) in KINDS.items():
            base = self.root / directory
            if not base.is_dir() or base.resolve() != base:
                continue
            for entry in sorted(base.iterdir(), key=lambda p: p.name.casefold()):
                try:
                    if entry.is_symlink() or getattr(entry, "is_junction", lambda: False)():
                        continue
                    if not (entry / filename).is_file():
                        continue
                    path = self.path(kind, entry.name)
                    st = path.stat()
                    stamp = (path, st.st_mtime_ns, st.st_size, st.st_ino, entry.stat().st_mtime_ns)
                    item = self._cache.get(stamp)
                    if item is None:
                        info = read_json(path)
                        if not isinstance(info, dict):
                            raise ValueError("清单不是 JSON 对象")
                        item = profile(kind, entry.name, info)
                        icon = next(
                            (
                                p
                                for p in (entry / "icon.png", entry / "icon.jpg", entry / "icon.webp")
                                if p.is_file() and p.resolve() == p and p.stat().st_size <= 4_194_304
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
        available = {
            (i["kind"], name.casefold())
            for i in items
            if not i.get("error")
            for name in (i["key"], i["name"])
        }
        for item in items:
            item["missing"] = [
                name
                for name in item.get("requires", [])
                if ("addon", name.casefold()) not in available
                and (item["kind"] == "addon" or ("mod", name.casefold()) not in available)
            ]
        return items

    def set_enabled(self, kind, key, enabled, addon_api):
        path = self.path(kind, key)
        if type(enabled) is not bool:
            raise ValueError("需要布尔值。")
        info = read_json(path)
        if not isinstance(info, dict) or not isinstance(info.get("settings", {}), dict):
            raise ValueError("资源清单格式错误。")
        if kind == "addon":
            if info.get("permanent") and not enabled:
                raise ValueError("依赖库需要保持启用。")
            # Use the same dependency notifications and hot reload as Web/Tk.
            result = addon_api().set_addon_enabled(key, enabled)
            if result.get("error"):
                raise RuntimeError(result["error"])
        else:
            info.setdefault("settings", {})["enable"] = enabled
            write_json(path, info, indent=4, fsync=True)
        return self.scan()
