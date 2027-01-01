"""启动器初始化流程。"""


import sys, os
import subprocess
import traceback
import tkinter as tk

from functions.achievement.hook import (
    run_achievement_hook,
    run_achievement_keepalive,
)
from functions.pages.tools.nyos_prescript import run_prescript_window
from functions.pages.tools.mod_manager_window import run_mod_manager_window
from functions.pages.tools.custom_translation_window import run_custom_translation_window
from functions.pages.tools.cdn_optimizer_window import (
    run_cdn_elevated_hosts,
    run_cdn_optimizer_window,
)
from functions.pages.app.app_core import FaustLauncherCore
from functions.pages.app.app_ui import FaustLauncherUI
from functions.pages.notice.loading_info import create_simple_splash
from functions.base.config.settings_manager import get_settings_manager
from functions.base.ui.sound_utils import play_sound

WEB_UI_FLAG = 'WEB_UI'
TK_UI_FLAG = 'TK_UI'


def _game_path_from_argv():
    """从命令行里找游戏目录。

    Steam 启动项里的 `%command%` 会展开成游戏 exe 的完整路径，所以从 Steam 点
    启动时 argv 里天然带着，比让用户事先配好路径可靠得多。
    """
    from functions.base.steam.steam_locator import GAME_EXE, resolve_game_dir

    for arg in sys.argv[1:]:
        if not arg or arg.startswith("-"):
            continue
        candidate = arg.strip().strip('"')
        if os.path.basename(candidate).lower() != GAME_EXE.lower():
            continue
        found = resolve_game_dir(candidate)
        if found:
            return found
    return ""


def _ensure_game_path():
    """确保设置里的游戏路径可用，不可用时自动查找并写回配置。"""
    from functions.base.steam.steam_locator import resolve_game_dir, find_steam_game_path

    manager = get_settings_manager()
    if resolve_game_dir(manager.get_setting("game_path") or ""):
        return True

    found = _game_path_from_argv()
    if found:
        print(f"[LauncherMode] 从启动参数定位到游戏路径: {found}")
    else:
        found = resolve_game_dir(find_steam_game_path() or "") or ""
        if found:
            print(f"[LauncherMode] 从 Steam 库定位到游戏路径: {found}")

    if not found:
        print("[LauncherMode] 未能自动定位游戏路径, 请先在启动器界面里设置")
        return False

    manager.set_setting("game_path", found)
    try:
        manager.save_settings()
    except Exception as exc:  # noqa: BLE001
        print(f"[LauncherMode] 保存游戏路径失败(继续): {exc}")
    return True


def run_launcher_mode(debug=False):
    """--launcher-mode：不进入 UI，直接跑完整后端启动流程。

    Steam 通过启动项把启动器拉起时走这里：检查/更新汉化 -> 应用到游戏目录 ->
    加载 mod -> 起游戏，最后照常弹出 mod 加载进度窗口。跑完即退出。

    这里第一步就把进程切成**完全静默模式**：本进程不创建任何窗口。后台进程没有
    Tk 主循环，任何 `tk.Tk()` / `Toplevel()` 都只会留下来一个永远无响应的空窗口，
    这正是「从 Steam 点启动后弹窗卡死」的原因。mod 加载进度窗口不受影响——它是
    另一个进程，自己跑自己的 mainloop。
    """
    from functions.base.startup.headless_ui import install as _install_headless_ui
    _install_headless_ui()

    print("[LauncherMode] 以 Steam 启动器模式运行")
    try:
        from functions.base.logging_tools.log_manager import init_logger
        init_logger()
    except Exception as exc:  # noqa: BLE001
        print(f"[LauncherMode] 日志初始化失败(继续): {exc}")

    _ensure_game_path()

    try:
        from functions.pages.app.page_loader import download_and_launch
        download_and_launch(obj=None, need_run_game=True)
    except Exception as exc:  # noqa: BLE001
        traceback.print_exc()
        print(f"[LauncherMode] 启动流程失败: {exc}")


def run_addon_host(debug=False):
    """``--addon-host``：不建窗口的独立插件宿主（已废弃）。

    启动器已全面使用无头模式，不再拉起独立宿主；这里只为兼容旧版本遗留的
    ``--addon-host`` 进程而保留，且不再输出日志。实现都在
    :mod:`functions.extension.addon.addon_host`。
    """
    from functions.extension.addon.addon_host import run_host

    run_host(debug=bool(debug))


def run_mod_loader_cli():
    """在启动器 exe 内运行统一 Mod 加载器。

    打包版不再依赖独立的 ``resources/mod_loader/yisangModLoader.exe``：
    启动器带上 ``--mod-loader`` 参数启动自身，剥离该参数后直接执行
    ``functions.extension.mod.runtime.main``，复用启动器 _internal 中已收集的
    运行时源码、Python 依赖与 FMOD DLL。开发版仍可直接运行源码脚本。
    """
    import runpy

    sys.argv = [arg for arg in sys.argv if arg != "--mod-loader"]
    runpy.run_module(
        "functions.extension.mod.runtime.main",
        run_name="__main__",
        alter_sys=False,
    )


def run_yisang_workflow(debug: bool = False) -> int:
    """以独立进程运行 YisangMirrorFlow。

    源码运行时 ``open_yisang_workflow`` 直接起 ``functions/workflow/main.py``；
    打包版没有 Python 解释器和 bat，只能让启动器 exe 带 ``--yisang-workflow``
    再进这个分支。worker 打包子进程同样复用 exe 的 ``--yisang-worker``。
    """
    try:
        from functions.workflow import core
        from functions.workflow.overview_api import run_overview
        from functions.workflow.worker import run_worker

        core.ensure_dirs()

        if "--yisang-worker" in sys.argv:
            package_dir = ""
            if "--package-dir" in sys.argv:
                idx = sys.argv.index("--package-dir")
                if idx + 1 < len(sys.argv):
                    package_dir = sys.argv[idx + 1]
            return run_worker(package_dir, debug=debug)
        return run_overview(debug=debug)
    except SystemExit:
        raise
    except BaseException:
        detail = traceback.format_exc()
        try:
            wf_dir = os.path.join(os.path.dirname(os.path.abspath(sys.executable)),
                                  "tools", "workflow")
            os.makedirs(wf_dir, exist_ok=True)
            with open(os.path.join(wf_dir, "last_error.log"), "a",
                      encoding="utf-8") as fh:
                fh.write(detail + "\n")
        except OSError:
            pass
        try:
            from tkinter import messagebox
            messagebox.showerror("YisangMirrorFlow", detail[-3000:])
        except Exception:
            pass
        return 1


LAUNCH_MODE = {
    "--achievement-hook": run_achievement_hook,
    "--achievement-keepalive": run_achievement_keepalive,
    "--nyos-window": run_prescript_window,
    "--mod-manager-window": run_mod_manager_window,
    "--custom-translation-window": run_custom_translation_window,
    "--cdn-optimizer-window": run_cdn_optimizer_window,
    "--cdn-optimizer-elevated-hosts": run_cdn_elevated_hosts,
    "--addon-host": run_addon_host,
    "--launcher-mode": run_launcher_mode,
    "--yisang-workflow": run_yisang_workflow,
    "--yisang-worker": run_yisang_workflow,
}

DEBUG_MODE = '--debug' in sys.argv

def _is_plain_child() -> bool:
    """本进程是不是「stdout 已经被别人接管」的后台子进程。

    成就监测子进程的 stdout 会被主进程整条泵进 logs/achievement_hook.log；
    独立插件宿主的 stdout 由启动器重定向进 logs/addon_host.log。两种情况若再
    套一层 console_log，一行日志里就会出现两层时间戳加一串 ANSI 码（文件里
    就是用户看到的「错误字符」），还会镜像出多余的 logs/*.log。
    """
    return ('--achievement-hook' in sys.argv
            or '--achievement-keepalive' in sys.argv
            or '--addon-host' in sys.argv)


def base_load():

    """baseload相关处理。"""
    from functions.base.common.stdio import harden_stdio

    harden_stdio()

    if not _is_plain_child():
        try:
            from functions.base.logging_tools.console_log import install as _install_console_log
            _install_console_log()
        except Exception as _exc:  # noqa: BLE001
            print(f"控制台日志美化不可用(可忽略): {_exc}")

    try:
        if not os.path.isfile(os.path.join("assets", "images", "icon", "icon.png")):
            print(r"[Assets] 没找到 assets/images —— 素材不在仓库里，"
                  r"先拉资源包：tools\run\assets.bat fetch（或把资源包 zip 解压到项目根）")
    except Exception:  # noqa: BLE001
        pass

    _initialize_cache_manager()


def _initialize_cache_manager() -> None:
    """在独立子线程执行缓存检查全流程，避免阻塞启动器主线程初始化。"""
    import threading

    def _run() -> None:
        try:
            from functions.base.logging_tools import logger
            from functions.base.common.cache_manager import get_cache_manager

            manager = get_cache_manager()
            report = manager.startup_cache_cleanup()
            logger.info(
                "[CacheManager] 缓存初始化完成：注册 %d 个业务，"
                "保留 %d 个，删除 %d 个，未处理 %d 个",
                len(manager.registrations),
                len(report.kept), len(report.deleted), len(report.failed))
            try:
                from functions.update.version_staging import (
                    cleanup_staging_on_startup,
                )
                staging_result = cleanup_staging_on_startup()
                logger.info(
                    "[Updater] 版本暂存清理完成: %s (当前 %s, 目标 %s)",
                    staging_result.get("action"),
                    staging_result.get("current_version") or "?",
                    staging_result.get("target_version") or "-")
            except Exception as staging_exc:  # noqa: BLE001
                logger.warn("[Updater] 版本暂存清理失败(忽略): %s: %s",
                            type(staging_exc).__name__, staging_exc)
        except Exception as exc:  # noqa: BLE001
            try:
                from functions.base.logging_tools import logger
                logger.warn("[CacheManager] 缓存初始化未完成(忽略): %s: %s",
                            type(exc).__name__, exc)
            except Exception:  # noqa: BLE001
                pass

    threading.Thread(
        target=_run, daemon=True, name="cache-manager-init").start()

def detect_update_window() -> bool:
    """检测更新窗口。"""
    if "--update-window" in sys.argv:
        from functions.pages.notice.version_update_window import run_update_window
        payload_b64 = None
        if "--update-payload" in sys.argv:
            idx = sys.argv.index("--update-payload")
            if idx + 1 < len(sys.argv):
                payload_b64 = sys.argv[idx + 1]
        run_update_window(payload_b64, debug=DEBUG_MODE)
        return True
    return False

def detect_mod_loader_window() -> bool:
    """检测Modloader窗口。"""
    if "--mod-loader-progress" in sys.argv:
        from functions.pages.tools.mod_loader_progress import run_mod_loader_progress
        loader_pid = 0
        if "--pid" in sys.argv:
            idx = sys.argv.index("--pid")
            if idx + 1 < len(sys.argv):
                try:
                    loader_pid = int(sys.argv[idx + 1])
                except ValueError:
                    loader_pid = 0
        run_mod_loader_progress(loader_pid, debug="--debug" in sys.argv)
        return True
    return False

def _reconcile_steam_binding():
    """启动器初始化时核对 Steam 启动项，不符合当前设置就纠正。

    为什么放在这里而不是「启动游戏」流程里：一旦 Steam 的启动项指向一个已经被
    删掉的旧启动器，用户从 Steam 点游戏只会毫无反应，永远走不到启动游戏那段代码。
    只有「启动器自己被打开」这个时刻是必然发生的，所以检查点只能在这里。
    """
    from functions.base.startup.launcher_mode import is_launcher_mode
    if is_launcher_mode():
        # launcher-mode 是 Steam 按启动项拉起来的：此刻启动项必然指向自己，
        # 再去关 Steam 会把正在拉起的这条链路自己掐断。
        return
    try:
        from functions.base.steam import steam_binding
        result = steam_binding.reconcile()
        if result.get("changed"):
            print(f"[SteamBinding] {result.get('message', '')}")
            if result.get("ok") and result.get("value"):
                print(f"[SteamBinding] 已绑定: {result['value']}")
    except Exception as exc:
        print(f"[SteamBinding] 核对启动项失败(忽略): {exc}")


def _start_steam_binding_reconcile():
    """后台线程做核对：不一致时要先关 Steam 再写再起，不能卡住启动画面。"""
    import threading
    threading.Thread(target=_reconcile_steam_binding, daemon=True,
                     name="steam-binding-reconcile").start()


def _kill_other_faust_instances() -> list[int]:
    """兜底清理无法唤回/已挂起的其它 FaustLauncher 实例。

    正常多开时先由 :func:`_handle_existing_launcher_instance` 聚焦已有窗口；
    只有旧界面无响应或无法激活时才调用这里强杀。打包版按镜像名匹配
    ``FaustLauncher.exe``，开发版按项目根目录 / 同一 Python 目录下的
    ``main.py`` 匹配，避免误杀其它项目的同名脚本进程。
    """
    if os.name != "nt":
        return []

    frozen = bool(getattr(sys, "frozen", False))
    env = dict(os.environ)
    env["FAUST_SELF_PID"] = str(os.getpid())
    env["FAUST_PARENT_PID"] = str(os.getppid())
    env["FAUST_FROZEN"] = "1" if frozen else "0"
    env["FAUST_TARGET_NAME"] = os.path.basename(os.path.abspath(sys.executable))
    env["FAUST_PY_DIR"] = os.path.dirname(os.path.abspath(sys.executable))
    env["FAUST_ROOT"] = (
        os.path.dirname(os.path.abspath(sys.executable))
        if frozen
        else os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
    )

    script = r"""
$ErrorActionPreference='SilentlyContinue';
$me=[int]$env:FAUST_SELF_PID;
$parent=[int]$env:FAUST_PARENT_PID;
Get-CimInstance Win32_Process | Where-Object {
  $_.ProcessId -ne $me -and $_.ProcessId -ne $parent -and (
    ($env:FAUST_FROZEN -eq '1' -and $_.Name -ieq $env:FAUST_TARGET_NAME) -or
    ($env:FAUST_FROZEN -ne '1' -and $_.Name -match '^pythonw?\.exe$' -and $_.CommandLine -and (
      $_.CommandLine.IndexOf($env:FAUST_ROOT,[StringComparison]::OrdinalIgnoreCase) -ge 0 -or
      ($_.ExecutablePath -and
        ((Split-Path -Path $_.ExecutablePath -Parent) -ieq $env:FAUST_PY_DIR) -and
        $_.CommandLine -match '(?i)(^|\W)main\.py(\W|$)')
    ))
  )
} | ForEach-Object {
  $proc = Get-Process -Id $_.ProcessId;
  if ($proc) {
    try { Stop-Process -Id $proc.Id -Force -ErrorAction Stop } catch {}
    try { $proc.WaitForExit(3000) | Out-Null } catch {}
    [int]$proc.Id
  }
}
"""
    try:
        proc = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=8,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"[Launcher] 查询其它 FaustLauncher 实例失败(忽略): {type(exc).__name__}: {exc}")
        return []

    excluded = {os.getpid(), os.getppid()}
    pids = [int(line.strip()) for line in (proc.stdout or "").splitlines()
            if line.strip().isdigit() and int(line.strip()) not in excluded]
    if pids:
        print("[Launcher] 已尝试结束其它 FaustLauncher 实例: "
              + ", ".join(str(pid) for pid in pids))
    return pids


def _handle_existing_launcher_instance() -> bool:
    """进入主界面前先尝试唤回已有启动器。

    已有窗口能正常显示/聚焦时返回 True，由新进程退出；只有窗口已挂起/无法
    激活时才把清理其它 FaustLauncher 实例作为兜底。
    """
    try:
        from functions.pages.app.app_web import check_single_instance
        if check_single_instance():
            return True
    except Exception as exc:  # noqa: BLE001
        print(f"[Launcher] 唤回已有启动器失败(忽略): {type(exc).__name__}: {exc}")
    _kill_other_faust_instances()
    return False


def detect_acquire_steam_ticket() -> bool:
    """检测取票子进程入口（打包版专用参数）。

    取票子进程必须走独立短命进程：主进程绝不加载 ``steam_api64.dll``，
    否则 Steam 会把启动器登记为运行中的游戏，导致 ``steam://rungameid``
    等待旧进程而不真正拉起游戏。这里必须在 :func:`base_load` 与单实例
    检查之前分流，否则子进程会按普通启动器启动、被单实例逻辑以 0 退出，
    给父进程空输出。
    """
    if "--acquire-steam-ticket" not in sys.argv:
        return False
    from functions.base.player_core.steam_ticket import run_ticket_process

    raise SystemExit(run_ticket_process())


def detect_ui_mode() -> bool:
    """检测界面mode。"""
    from functions.base.config.settings_manager import get_settings_manager
    if "--tk-ui" in sys.argv:
        pass
    elif "--web-ui" in sys.argv or get_settings_manager().get_setting("ui_mode") != 0:
        if _handle_existing_launcher_instance():
            os._exit(0)
        from functions.pages.app.app_web import run_web_ui
        run_web_ui(debug="--debug" in sys.argv)
        return True
    return False

def launch_app():

    """启动app。"""
    detect_acquire_steam_ticket()

    if "--mod-loader" in sys.argv:
        run_mod_loader_cli()
        return

    base_load()

    for arg in sys.argv:
        if LAUNCH_MODE.get(arg):
            LAUNCH_MODE.get(arg)(debug = DEBUG_MODE) # type: ignore
            return

    if detect_update_window():
        return

    if detect_mod_loader_window():
        return

    if "--custom-translation-window" in sys.argv:
        run_custom_translation_window(debug="--debug" in sys.argv)
        return

    if getattr(sys, "frozen", False):
        _project_root = os.path.dirname(os.path.abspath(sys.executable))
    else:
        _project_root = os.path.abspath(
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", ".."))
    _old_updater = os.path.join(_project_root, "updater.vbs")
    if os.path.exists(_old_updater):
        try:
            os.remove(_old_updater)
        except OSError:
            pass

    # 本地没有登录态文件时，先用 Steam 身份找回旧账号，避免复制启动器
    # 到别的机器后直接注册一个新空号。
    try:
        from functions.base.player_core.user_system import (
            ensure_local_identity, reconcile_steam_identity)
        ensure_local_identity()
        # 用户换了 Steam 账号时，上面的找回会因为有本地进度而直接跳过，
        # 这里按记住的 SteamID 再核对一次并重新触发绑定。
        reconcile_steam_identity()
    except Exception as exc:  # noqa: BLE001 - 找回失败不影响正常启动
        print(f"[User] Steam 身份找回失败(忽略): {type(exc).__name__}: {exc}")

    # Steam 启动项核对放在这里：update 窗口 / mod loader 进度窗口
    # 都已经 return 了，剩下的是用户真的打开了启动器这条路径。
    _start_steam_binding_reconcile()

    # 上次更新器写回失败（已自动回滚）时，在正常启动界面前弹出简明错误提示和原始
    # 错误信息；只提示一次。辅助窗口/--launcher-mode 等路径在上面已经 return。
    try:
        from functions.update.version_staging import report_pending_update_failure
        report_pending_update_failure()
    except Exception as _uf_err:  # noqa: BLE001 - 提示失败不影响启动
        print(f"[Update] 弹出上次更新失败提示异常(忽略): "
              f"{type(_uf_err).__name__}: {_uf_err}")

    if detect_ui_mode():
        return

    initialize_tk()

def initialize_tk():

    """initializetk相关处理。"""
    if _handle_existing_launcher_instance():
        os._exit(0)

    from functions.base.logging_tools.log_manager import init_logger
    init_logger()

    root = tk.Tk()
    root.withdraw()

    splash, splash_root = create_simple_splash(root)

    settings_manager = get_settings_manager()

    core = FaustLauncherCore(DEBUG_MODE)

    def on_app_initialized():
        """响应appinitialized。"""
        root.update_idletasks()
        root.update()
        root.after(4000, lambda: root.deiconify())

        ws_path = settings_manager.get_setting("welcome_sound")
        root.after(4000, lambda: play_sound(ws_path))

        core.terminal_redirector.enable_type = True  # type: ignore
        root.after(4500, core.check_settings)

    app = FaustLauncherUI(root, core, on_initialized=on_app_initialized)
    app.initialize_pages()

    root.mainloop()
