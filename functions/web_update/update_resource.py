"""可选增量资源的下载与更新。

导入本模块时不得访问网络或磁盘，避免拖慢启动或阻塞离线模式。
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

from functions.base.common.deploy import replace_tree
from functions.base.common.json_io import try_read_json, write_json
from functions.base.config.web_config import get_webnote


def _catalog():
    """从云端配置读取资源清单；未配置时返回空表。"""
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
    """校验资源目录名，拒绝路径分隔符和保留名称。"""
    return (
        isinstance(name, str)
        and name not in ("", ".", "..", "resource_info.json")
        and name == name.rstrip(". ")
        and not any(c in name for c in "\0:/\\")
    )


def _remove_resource_tree(path):
    """删除已废弃的资源目录或文件；拒绝删除链接，失败时抛出 OSError。"""
    if not path.exists():
        return
    if path.is_symlink() or getattr(path, "is_junction", lambda: False)():
        raise OSError(f"资源路径是链接，拒绝删除: {path}")
    if path.is_dir():
        shutil.rmtree(path)
    else:
        path.unlink()


def update_resource(dow_root, download_files, res, auto_close=True):
    """把资源下载到独立暂存目录后再替换目标，失败时保留已安装版本。"""
    from functions.web_update.zeroasso_download import download_and_extract_gui

    if not _safe_resource(res):
        raise ValueError("无效的资源名称。")
    root = Path("resources")
    root.mkdir(exist_ok=True)
    from functions.web_update.download_utils import get_download_temp_root
    try:
        # 最多尝试三轮；只有下载成功且暂存目录非空时才替换正式目录。
        for _ in range(3):
            if not dow_root.is_downloading:
                return False
            with TemporaryDirectory(prefix="res_download_", dir=get_download_temp_root()) as tmp:
                ok = download_and_extract_gui(dow_root, tmp, download_files, False)
                if ok and dow_root.is_downloading and any(Path(tmp).iterdir()):
                    replace_tree(tmp, root / res)
                    return True
        return False
    finally:
        if auto_close:
            dow_root.is_downloading = False


def check_resource_update(dow_root):
    """检查并更新可选资源；仅安装成功后写入版本，离线时直接跳过。"""
    try:
        data = _catalog()
        if not data:
            return
        manifest = Path("resources/resource_info.json")
        local = try_read_json(manifest, {})
        if not isinstance(local, dict):
            local = {}

        # 以云端清单为准：云端已不存在的条目，删除本地映射目录并移除
        # resource_info.json 中的对应条目（仅处理本地清单登记过的目录）。
        cloud_names = set(data.keys())
        cleaned = False
        for name in list(local.keys()):
            if name in cloud_names:
                continue
            folder = None
            if _safe_resource(name):
                folder = manifest.parent / name
                try:
                    _remove_resource_tree(folder)
                except OSError as exc:
                    print(f"[Resource] 删除已废弃资源目录失败，保留条目 {name}: {exc}")
                    continue
            local.pop(name, None)
            cleaned = True
            print(f"[Resource] 已清理云端不存在的资源条目: {name}")
        if cleaned:
            write_json(manifest, local, fsync=True)

        for name, info in data.items():
            if not dow_root.is_downloading:
                break
            if not _safe_resource(name) or not isinstance(info, dict):
                continue
            # 禁用的资源不参与启动时的自动更新检查：既不校验版本也不下载，
            # 保留本地已有内容（若已安装）不动，避免把云端下架/停用的资源重新拉回。
            if info.get("disabled"):
                print(f"[Resource] 跳过已禁用的资源: {name}")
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
                {
                    "url": info["url"],
                    "name": info.get("name", name),
                    "temp_filename": f"{name}.zip",
                }
            ]
            if update_resource(dow_root, spec, name, auto_close=False):
                local[name] = {k: v for k, v in info.items() if k != "url"}
                write_json(manifest, local, fsync=True)
    except Exception as exc:
        # 可选资源更新失败不应影响离线启动，保留本地已有版本。
        print(f"[Resource] 资源更新失败，保留本地版本。{exc}")
    finally:
        dow_root.is_downloading = False
