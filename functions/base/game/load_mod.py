"""Mod 加载入口。"""

import glob
import subprocess
import os
import sys
import threading

from functions.base.config.settings_manager import get_settings_manager
from functions.base.startup.launcher_mode import is_launcher_mode, project_root, STEAM_BINDING_KEY
from functions.extension.mod.mod_utils import ModManager

STEAM_APP_ID = "1973530"
GAME_EXE = "LimbusCompany.exe"
FILE_MODE_FLAG = "--file-mode"

_settings = get_settings_manager()
_MOD_FOLDER = os.path.join(os.getenv("APPDATA", ""), "LimbusCompanyMods")
# 与 mod loader 的 MOD_FILE_SUFFIXES 对齐：只有这些文件会被真正加载。
# .zip 是待转换的源包、.bank.orig 是 rebank 的备份，都不算「已投放的 Mod」。
_MOD_SUFFIXES = (".carra", ".carra2", ".bank", ".rebank")


def _has_loader_mods():
    """内部hasloaderMod相关处理。"""
    try:
        mgr = ModManager()
        for mod_path in mgr.get_mod_path():
            mod_name = os.path.basename(mod_path)
            info = mgr.get_mod_info(mod_name)
            if info.get("settings", {}).get("enable", False):
                # Pack-only skin content and traditional files both run inside
                # the unified loader lifecycle (pack route first, then files).
                if (
                    info.get("skin_manifests")
                    or info.get("file_names")
                    or os.path.isfile(os.path.join(mod_path, "Installer.bat"))
                    or os.path.isfile(os.path.join(mod_path, "Uninstaller.bat"))
                    or os.path.isdir(os.path.join(mod_path, "extra_files"))
                    or any(name.lower().startswith("changes") and name.lower().endswith(".json")
                           for name in os.listdir(mod_path))
                ):
                    return True
    except Exception:
        pass
    try:
        for name in os.listdir(_MOD_FOLDER):
            if name.lower().endswith(_MOD_SUFFIXES):
                return True
    except OSError:
        pass
    return False


def _has_game_residue() -> bool:
    """游戏缓存里是否还留着上一轮 loader 打的补丁（存在 `__original` 备份）。

    loader 打补丁时会把原版 bundle 备份为 `__original`，只有退出时还原才会删除。
    `no_clean` 模式下它会一直留到下次启动；若此时已经没有需要加载的 Mod，
    必须先交给 loader 的 `--only-clean` 还原，否则游戏会带着旧补丁运行。
    路径与 loader 的 bundle_data_paths 保持一致（APPDATA/../LocalLow）。
    """
    appdata = os.getenv("APPDATA", "")
    if not appdata:
        return False
    pattern = os.path.join(appdata, "..", "LocalLow", "Unity", "ProjectMoon_LimbusCompany",
                           "*", "*", "__original")
    try:
        return bool(glob.glob(pattern))
    except OSError:
        return False


def _forget_loader_manifest():
    """仅清理前清除清单里的 loader 已应用状态（`__loader__`）。

    仅清理会把游戏恢复成原版，但 loader 的记录仍停留在上一次应用的文件表。
    若之后启用的恰好是同一套 Mod，清单「未变化」会在 no_clean 下被跳过、补丁不再写入。
    清除 `__loader__` 后 loader 会把它视为已变化、走完整加载流程。
    """
    try:
        from functions.extension.mod.mod_utils import (
            _is_reserved, _manifest_path, _purge_legacy_state_files,
            _read_manifest, _write_manifest,
        )
        _purge_legacy_state_files(_MOD_FOLDER)
        if not os.path.isfile(_manifest_path(_MOD_FOLDER)):
            return
        data = _read_manifest(_MOD_FOLDER)
        entries = {name: info for name, info in data.items()
                   if not _is_reserved(name) and isinstance(info, dict)}
        _write_manifest(_MOD_FOLDER, entries, loader=None)
    except OSError:
        pass


def _game_exe_path() -> str:
    """内部游戏程序路径相关处理。"""
    game_path = _settings.get_setting('game_path') or ''
    return os.path.join(game_path, GAME_EXE) # type: ignore


def _run_game_exe():
    """绕过 Steam 直接拉起游戏 exe（异步，不等它退出）。"""
    game_path = _settings.get_setting('game_path') or ''
    exe = os.path.join(game_path, GAME_EXE) # type: ignore
    if not os.path.isfile(exe):
        print(f"找不到游戏 exe: {exe}")
        return False
    print(f"直接启动游戏进程: {exe}")
    subprocess.Popen([exe], cwd=game_path or None) # type: ignore
    return True


def _launch_via_steam():
    """内部启动viaSteam。"""
    subprocess.Popen(['start', f'steam://rungameid/{STEAM_APP_ID}'], shell=True)
    return True


def _steam_launch_bound() -> bool:
    """Steam 的启动项是否已经指向本启动器。

    指向了的话，再调 `steam://rungameid` 会让 Steam 按启动项把启动器再拉起一次，
    结果就是两个启动器实例同时改游戏目录，所以这种情况必须自己起 exe。
    """
    try:
        if not _settings.get_setting(STEAM_BINDING_KEY):
            return False
        from functions.base.steam import steam_binding
        return steam_binding.is_bound()
    except Exception:
        return False


def _steam_running_app_ids() -> list[str]:
    """读取 Steam 当前登记的运行中 AppID 列表（读不到返回空列表）。"""
    ids = []
    try:
        import winreg
    except Exception:
        return ids
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for sub in (r"Software\Valve\Steam",
                    r"Software\WOW6432Node\Valve\Steam"):
            try:
                with winreg.OpenKey(root, sub) as key:
                    value, _ = winreg.QueryValueEx(key, "RunningAppID")
            except OSError:
                continue
            text = str(value or "").strip()
            if text and text not in ids:
                ids.append(text)
    return ids


def _steam_pretending_game_running() -> bool:
    """Steam 是否把非游戏进程登记成了 AppID 1973530 的运行中进程。

    当 Steam 登记了 AppID 1973530，但本机并没有真正的 ``LimbusCompany.exe``
    进程时，继续走 ``steam://rungameid/1973530`` 只会卡在 WaitingPrevProcess，
    因此回退到直接启动游戏 exe。读取失败一律按“未异常”处理，避免误判。
    """
    ids = _steam_running_app_ids()
    if STEAM_APP_ID in ids:
        return not _game_is_running()
    return False


def _game_is_running() -> bool:
    """本机是否已有 ``LimbusCompany.exe`` 进程在运行。"""
    try:
        from functions.extension.addon.addon_host import _find_process_pids
        return bool(_find_process_pids(GAME_EXE))
    except Exception:
        return False


def _start_game(launcher_mode: bool) -> bool:
    """内部启动游戏。"""
    if launcher_mode:
        return _run_game_exe()
    if _steam_launch_bound():
        print("Steam 启动项已绑定本启动器, 为免重复拉起启动器, 这里直接启动游戏 exe")
        return _run_game_exe()
    if _steam_pretending_game_running():
        print("检测到 Steam 当前把非游戏进程登记为运行中, 回退为直接启动游戏 exe")
        return _run_game_exe()
    return _launch_via_steam()


def launch_game_process():
    """启动游戏进程。"""
    launcher_mode = is_launcher_mode()

    if not _settings.get_setting("enable_mods"):
        # 只看游戏缓存里是否真的有 __original 备份。投放目录里躺着 Mod 包
        # 不代表游戏资源被改过：包不会被加载，也没有东西需要还原。以前这里
        # 用 _has_loader_mods() 一并判断，投放目录只要还有任何 Mod 包，每次
        # 启动都会跑一遍 --only-clean，看起来就是「永远需要清理资源」。
        if _has_game_residue():
            print("设置项禁用了 mod 加载功能, 但游戏资源仍残留上次的补丁, 先还原再进入游戏...")
            return _start_with_mod_loader(launcher_mode, only_clean=True)
        print("设置项禁用了 mod 加载功能, 直接启动游戏...")
        return _start_game(launcher_mode)

    print("加载 mod 到游戏目录...")
    ModManager().load_all_mods()

    if not _has_loader_mods():
        if _has_game_residue():
            print("没有需要加载的 mod, 但游戏资源仍残留上次的补丁, 先还原再进入游戏...")
            return _start_with_mod_loader(launcher_mode, only_clean=True)
        print("没有检测到需要加载的 mod, 直接启动游戏...")
        return _start_game(launcher_mode)

    _start_with_mod_loader(launcher_mode)

    return True


def _start_with_mod_loader(launcher_mode: bool = False, only_clean: bool = False):
    """内部启动withModloader。"""
    if only_clean:
        _forget_loader_manifest()
    game_path = _settings.get_setting('game_path') or ''
    extra_mod_loader = _settings.get_setting('extra_mod_loader') or ''
    game_exe = os.path.join(game_path, GAME_EXE) # type: ignore

    thread_count = _settings.get_setting('mod_loader_threads') or 5

    # --launcher-mode 下 Steam 已经被启动项接管，mod loader 不能再让 Steam 启动游戏，
    # 必须自己起 exe，所以加 --file-mode。
    mode_args = [FILE_MODE_FLAG] if launcher_mode else []
    # Mod 分区设置：是否让加载器在游戏退出时跳过资源探测/恢复。
    no_clean = bool(_settings.get_setting('mod_loader_no_clean'))
    clean_args = ['--no-clean'] if no_clean else []
    if only_clean:
        clean_args.append('--only-clean')

    root = project_root()
    runtime_dir = os.path.join(root, "functions", "extension", "mod_loader", "runtime")
    loader_script = os.path.join(runtime_dir, "main.py")
    frozen = bool(getattr(sys, "frozen", False))
    source_available = (not frozen) and os.path.isfile(loader_script)
    # Dependencies are managed by the launcher environment; no separate
    # embedded loader venv is required.
    loader_py = sys.executable

    # launcher-mode 下必须走 venv 直跑的 _internal/main.py。yisangModLoader.exe 是
    # PyInstaller 打包的，main.py 被编进了 PYZ，改 _internal/main.py 对它无效：它不认识
    # --file-mode，仍会回头调 steam://rungameid，而 Steam 启动项此刻正指向启动器，
    # 结果是启动器套启动器，游戏永远起不来。
    # --no-clean / --only-clean 是新版 _internal/main.py 才认识的参数；打包版 exe
    # 里的 PYZ 无法热更新，所以开启这些参数时优先走 venv 直跑源码，保证立即生效。
    external_available = bool(extra_mod_loader and os.path.isfile(extra_mod_loader))
    mods_root = os.path.join(root, "mods")
    pack_available = False
    try:
        from functions.extension.mod import has_enabled_pack_skins
        pack_available = has_enabled_pack_skins(mods_root)
    except Exception:
        pack_available = False
    use_source = source_available and (
        launcher_mode or only_clean or pack_available
        or not external_available or (no_clean and not external_available)
    )
    mods_args = ["--mods-root", mods_root]
    quiet_args = ["--quiet-console"]

    # 清掉上一次留下的 loader_state.json，避免进度窗口把旧的 LAUNCH 状态
    # 当成“本次已启动”而立刻隐藏。
    try:
        from functions.base.common.path_utils import get_mod_root_dir
        state_path = os.path.join(get_mod_root_dir(create=False), "loader_state.json")
        if os.path.isfile(state_path):
            os.remove(state_path)
    except OSError:
        pass

    if use_source:
        print(f"使用内置 mod loader 启动, 线程数: {thread_count}"
              + ("，退出时不恢复资源" if no_clean else "")
              + ("，仅清理不加载 Mod" if only_clean else ""))
        proc = subprocess.Popen(
            [loader_py, loader_script, game_exe, f"--threads={thread_count}",
             *mode_args, *clean_args, *mods_args, *quiet_args],
            creationflags=subprocess.CREATE_NO_WINDOW)
        _open_progress_when_active(proc)
        return

    if external_available:
        print(f"使用外部 mod loader 启动: {extra_mod_loader}, 线程数: {thread_count}")
        flags = subprocess.CREATE_NO_WINDOW if _settings.get_setting("hide_mod_load") else 0
        subprocess.Popen([extra_mod_loader, game_exe, f"--threads={thread_count}", *mode_args, *clean_args, *mods_args], # type: ignore
                         creationflags=flags) # type: ignore
        return

    builtin_exe = os.path.join(root, "resources", "mod_loader", "yisangModLoader.exe")
    if os.path.exists(builtin_exe):
        print(f"使用内置 mod loader 启动: {builtin_exe}")
        flags = subprocess.CREATE_NO_WINDOW if _settings.get_setting("hide_mod_load") else 0
        proc = subprocess.Popen([builtin_exe, game_exe, f"--threads={thread_count}",
                                 *mode_args, *clean_args, *mods_args, *quiet_args], creationflags=flags)
        _open_progress_when_active(proc)
        return

    if source_available:
        proc = subprocess.Popen([loader_py, loader_script, game_exe, f"--threads={thread_count}",
                                 *mode_args, *clean_args, *mods_args, *quiet_args], creationflags=subprocess.CREATE_NO_WINDOW)
        _open_progress_when_active(proc)
        return
    if only_clean:
        print("内置 mod loader 不可用, 无法执行仅清理, 直接启动游戏")
        return _start_game(launcher_mode)
    print("未找到可用的 mod loader, 直接启动游戏")
    return _start_game(launcher_mode)
    _open_progress_when_active(proc)


def _open_progress(loader_pid: int):
    """弹 mod 加载进度窗口。

    进度窗口是个独立进程（开发模式 `pythonw.exe mod_loader_progress.py --pid N`，
    打包后 `FaustLauncher.exe --mod-loader-progress --pid N`），自己建 Tk root 跑
    自己的 mainloop，跟调用方有没有 UI 主循环无关。所以 `--launcher-mode` 下同样
    要弹——用户从 Steam 点启动时，更需要看到加载到哪一步了。
    """
    from functions.pages.tools.mod_loader_progress import open_mod_loader_progress
    open_mod_loader_progress(loader_pid)


def _open_progress_when_active(proc, delay: float = 1.5):
    """确认 loader 没有立即退出后再弹进度窗口。

    mod loader 在“文件列表没变”时会直接退出；如果一启动就弹进度窗口，
    用户会看到窗口闪一下。这里先等一小段时间，进程仍在运行才弹。
    """
    def _wait():
        try:
            proc.wait(timeout=delay)
        except subprocess.TimeoutExpired:
            _open_progress(proc.pid)
        except Exception:
            pass
    threading.Thread(target=_wait, name="mod-loader-progress", daemon=True).start()
