"""Incremental optional resources. Importing this module must not access the network or disk."""

from __future__ import annotations

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from functions.base.common.deploy import replace_tree
from functions.base.common.json_io import try_read_json, write_json
from functions.base.config.web_config import get_webnote


def _catalog():
    address, _ = get_webnote("res_info")
    if not address:
        return {}
    from functions.webFunc import Note

    note = Note("res_info", address)
    note.fetch_note_info()
    data = json.loads(note.note_content or "{}")
    if not isinstance(data, dict):
        raise ValueError("资源清单格式错误。")
    return data


def _safe_resource(name):
    return (
        isinstance(name, str)
        and name not in ("", ".", "..", "resource_info.json")
        and name == name.rstrip(". ")
        and not any(c in name for c in "\0:/\\")
    )


def update_resource(dow_root, download_files, res, auto_close=True):
    """Download into a fresh staging directory. A failed attempt leaves the installed copy alone."""
    from functions.web_update.zeroasso_download import download_and_extract_gui

    if not _safe_resource(res):
        raise ValueError("无效的资源名称。")
    root = Path("resources")
    root.mkdir(exist_ok=True)
    try:
        for _ in range(3):
            if not dow_root.is_downloading:
                return False
            with TemporaryDirectory(prefix=".download-", dir=root) as tmp:
                ok = download_and_extract_gui(dow_root, tmp, download_files, False)
                if ok and dow_root.is_downloading and any(Path(tmp).iterdir()):
                    replace_tree(tmp, root / res)
                    return True
        return False
    finally:
        if auto_close:
            dow_root.is_downloading = False


def check_resource_update(dow_root):
    """Commit versions only after a successful install. Optional resources never block offline play."""
    try:
        data = _catalog()
        if not data:
            return
        manifest = Path("resources/resource_info.json")
        local = try_read_json(manifest, {})
        if not isinstance(local, dict):
            local = {}
        for name, info in data.items():
            if not dow_root.is_downloading:
                break
            if not _safe_resource(name) or not isinstance(info, dict):
                continue
            if not info.get("url") or "version_info" not in info:
                continue
            installed = local.get(name)
            folder = manifest.parent / name
            if (
                isinstance(installed, dict)
                and installed.get("version_info") == info["version_info"]
                and folder.is_dir()
                and any(folder.iterdir())
            ):
                continue
            spec = [
                {"url": info["url"], "name": info.get("name", name), "temp_filename": f"{name}.zip"}
            ]
            if update_resource(dow_root, spec, name, auto_close=False):
                local[name] = {k: v for k, v in info.items() if k != "url"}
                write_json(manifest, local, fsync=True)
    except Exception as exc:
        print(f"[Resource] 资源更新失败，保留本地版本。{exc}")
    finally:
        dow_root.is_downloading = False
