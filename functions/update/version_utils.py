"""版本信息读写辅助。"""

from functions.webFunc import *
from json import loads
from functions.base.config.settings_manager import get_settings_manager
from functions.base.config.web_config import get_webnote
from threading import Thread
from tkinter import messagebox
from functions.web_update.zeroasso_download import download_and_extract_gui
from functions.base.config.version_compare import is_newer_version

settings_manager = get_settings_manager()

def download_new_version(dow_root, download_files:list, version_name=None):
    """下载/复用新版本包并通过更新器安装（Tk 界面路径）。"""
    import os
    print("正在更新启动器版本...")
    download_gui = dow_root
    download_gui.root.deiconify()
    download_gui.is_downloading = True
    download_files = download_files or []
    url = str((download_files[0] if download_files else {}).get("url") or "")
    if not version_name:
        temp_name = str((download_files[0] if download_files else {}).get(
            "temp_filename") or "latest")
        version_name = os.path.splitext(os.path.basename(temp_name))[0] or "latest"

    from functions.update.version_staging import (
        UpdateError, get_install_root, install_version,
    )

    def _status(text):
        try:
            download_gui.current_file_var.set(text)
        except Exception:
            pass

    try:
        install_version(
            version_name,
            url,
            install_root=get_install_root(),
            gui=download_gui,
            on_status=_status,
            logger=print,
        )
    except UpdateError as exc:
        print(f"[Update] 更新失败: {exc}")
        try:
            download_gui.current_file_var.set(str(exc))
        except Exception:
            pass
        try:
            messagebox.showerror("更新失败", str(exc))
        except Exception:
            pass
        try:
            download_gui.root.after(3000, download_gui.root.destroy)
        except Exception:
            pass
        return
    except Exception as exc:
        print(f"[Update] 更新准备异常: {type(exc).__name__}: {exc}")
        try:
            download_gui.current_file_var.set("更新失败，请稍后重试")
        except Exception:
            pass
        try:
            messagebox.showerror("更新失败", f"{type(exc).__name__}: {exc}")
        except Exception:
            pass
        try:
            download_gui.root.after(3000, download_gui.root.destroy)
        except Exception:
            pass
        return

    os._exit(0)

def _start_update_download(root, latest_entry, version_name):
    """内部启动更新下载。"""
    from functions.web_update.zeroasso_download import DownloadGUI
    gui_dow = DownloadGUI(root, 'cache/', False, download_func=download_and_extract_gui)

    download_files = [{
        "url": latest_entry['url'],
        "name": f"FaustLauncher_{version_name} 安装包",
        "temp_filename": f"FaustLauncher_{version_name.replace('.','_')}.zip"
    }]

    Thread(target=download_new_version, args=(gui_dow, download_files, version_name)).start()

def _on_update_choice(root, latest_entry, version_name, action):
    """内部响应更新choice。"""
    if action != 'update':
        print(f"[Update] 用户选择: {action or '未选择(窗口直接关闭或超时)'}")
        return
    if root is not None:
        try:
            root.after(0, _start_update_download, root, latest_entry, version_name)
            return
        except Exception:
            pass
    Thread(target=_start_update_download, args=(root, latest_entry, version_name)).start()

def check_version_update(root):

    """检查版本更新。"""
    current_version: str = settings_manager.get_setting("version_info") # type: ignore

    need_update = False
    version_note = Note("version_info", get_webnote('version_info')[0])
    try:
        version_note.fetch_note_info(allow_refresh=True)
        version_info = version_note.note_content
        if not version_info.strip():
            print("获取版本信息失败 (webnote 不可用或未配置)")
            return need_update, {}, current_version, None
        version_info = loads(version_info) # type: ignore
        if not isinstance(version_info, dict):
            raise ValueError("云端版本信息格式错误")
        versions = version_info.get('versions') or {}
        if not isinstance(versions, dict):
            versions = {}
        latest_release = str(version_info.get('latest_release_version') or '').strip()
        if not latest_release:
            print("云端版本信息未填写最新版本 (latest_release_version 为空), 跳过更新检查")
            return need_update, {}, current_version, None
        from functions.base.config.version_compare import (
            is_newer_version, lookup_version_entry,
        )
        latest_entry = lookup_version_entry(versions, latest_release)
        has_update = is_newer_version(latest_release, current_version)
    except Exception as exc:
        print(f"[Update] 读取或解析版本信息失败: {type(exc).__name__}: {exc}")
        try:
            from functions.pages.notice.version_notify import remember_version_info
            remember_version_info({
                "current": current_version,
                "latest": "",
                "has_update": False,
                "entry": {},
                "error": f"{type(exc).__name__}: {exc}",
            })
        except Exception:
            pass
        return need_update, {}, current_version, None

    try:
        from functions.pages.notice.version_notify import remember_version_info
        remember_version_info({
            "current": current_version,
            "latest": latest_release,
            "has_update": has_update,
            "entry": latest_entry,
            "error": None,
        })
    except Exception as _e:
        print(f"[Update] 记录内存版本信息失败: {_e}")

    if has_update:
        print(f"[Update] 检测到启动器新版本: {latest_release}，当前版本: {current_version}")
        latest_info = {'version_name': latest_release,
                       'description': latest_entry.get('description', ''),
                       'date': latest_entry.get('data') or latest_entry.get('date'),
                       'bilibili_url': latest_entry.get('url', '')}
        from functions.pages.notice.version_notify import notify_version
        if notify_version(current_version, latest_info, info='发现新版本',
                          has_new_version=True, forced=True, root=root):
            return (need_update, latest_entry,
                    latest_release, current_version)
        from functions.pages.notice.version_update_window import open_version_update_window
        ok = open_version_update_window(
            current_version,
            latest_info,
            info='版本更新', ask_update=True,
            on_result=lambda action: _on_update_choice(
                root, latest_entry, latest_release, action))
        if ok is None:
            choice = messagebox.askyesno(
                "版本更新", f"检测到启动器新版本: {latest_release}\n当前版本: {current_version}\n是否更新？")
            if choice:
                _start_update_download(root, latest_entry, latest_release)
                need_update = True
    else:
        if latest_release == current_version:
            print(f"当前启动器版本 {current_version} 已是最新版本，无需更新。")
        else:
            print(f"[Update] 云端最新版本 {latest_release} 不高于当前版本 "
                  f"{current_version}，跳过更新检查。")

    return need_update, latest_entry, latest_release, current_version
