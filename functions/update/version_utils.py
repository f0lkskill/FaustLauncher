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

def download_new_version(dow_root, download_files:list):
    """下载new版本相关处理。"""
    import os
    from time import sleep
    print("正在更新启动器版本...")
    os.makedirs(f"cache/new_version", exist_ok=True)
    
    download_gui = dow_root
    download_gui.root.deiconify()
    
    download_thread = Thread(target=download_and_extract_gui, args=(download_gui,f"cache/new_version", download_files, False))
    download_thread.start()
    
    while download_thread.is_alive():
        sleep(1)
    
    target_exe = os.path.abspath("cache/new_version/FaustLauncher/FaustLauncher.exe")
    if not os.path.exists(target_exe):
        print(f"更新下载失败，未找到新版本可执行文件: {target_exe}")
        download_gui.current_file_var.set("更新失败，请稍后重试")
        download_gui.root.after(3000, download_gui.root.destroy)
        return

    new_root = os.path.abspath("cache/new_version/FaustLauncher")
    _web_candidates = (
        os.path.join(new_root, "_internal", "web", "app", "index.html"),
        os.path.join(new_root, "web", "app", "index.html"),
    )
    if not any(os.path.isfile(p) for p in _web_candidates):
        print("更新包不完整, 未找到前端页面:\n  " + "\n  ".join(_web_candidates))
        download_gui.current_file_var.set("更新包不完整，已取消更新")
        try:
            messagebox.showerror(
                "更新失败",
                "下载到的更新包不完整（缺少前端页面），已取消本次更新。\n\n"
                "当前版本仍可正常使用。请稍后重试，或到发布页手动下载完整安装包。")
        except Exception:
            pass
        download_gui.root.after(3000, download_gui.root.destroy)
        return
    
    print("新版本下载完成，正在准备安装...")
    
    from functions.update.sync_setting import sync_settings
    sync_settings()
    print("设置项同步完成...")
    
    new_version_dir = os.path.abspath("cache/new_version/FaustLauncher")
    updater_vbs_path = os.path.join(new_version_dir, "updater.vbs")
    
    if os.path.exists(updater_vbs_path):
        print(f"正在启动更新器: {updater_vbs_path}")
        from functions.update.updater_launcher import launch_updater
        ok, elevated, error = launch_updater(
            updater_vbs_path,
            new_version_dir,
            os.getpid(),
            install_root=os.path.abspath(os.path.join(new_version_dir, "..", "..", "..")),
            logger=print,
        )
        if not ok:
            print(f"启动更新器失败: {error}")
            download_gui.current_file_var.set("启动更新器失败，请检查管理员权限")
            try:
                messagebox.showerror("更新失败", error)
            except Exception:
                pass
            download_gui.root.after(3000, download_gui.root.destroy)
            return
        print("[Update] 更新器已启动" + ("（管理员权限）" if elevated else ""))
    else:
        print(f"未找到更新器: {updater_vbs_path}，无法继续安装新版本。")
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

    Thread(target=download_new_version, args=(gui_dow, download_files)).start()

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
