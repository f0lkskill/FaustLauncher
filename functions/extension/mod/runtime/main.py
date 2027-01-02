import atexit
import gc
import json
import glob
import shutil
import signal
import subprocess
import sys
import tempfile
import os
import logging
import time
import threading
from datetime import datetime


def _parse_args(argv: list) -> dict:
    """解析运行参数 (兼容 --flag=value / --flag value)。

    package-only / --no-launch / --no-monitor 是给
    yisangmirrorflow 打包工作流用的: 只处理文件, 不碰游戏目录、不启动游戏、
    也不监听游戏进程。--work-dir 让工作目录不再写死 %APPDATA%。
    --no-clean 表示游戏退出时不探测并恢复资源文件（由用户自行清理），
    同时因为不再需要等游戏退出来做清理，加载器启动游戏后直接退出。
    --only-clean 表示不加载 Mod，只把已安装资源清理回原版后启动游戏，
    且不监听退出、不做退出清理（等价于同时带 --no-clean --no-monitor）。
    """
    opts = {
        "no_clean": False,
        "only_clean": False,
        "game_exe": None,
        "game_path": None,
        "work_dir": None,
        "mods_root": None,
        "sound_dir": None,
        "package_only": False,
        "no_launch": False,
        "no_monitor": False,
        "quiet_console": False,
        "threads": None,
    }
    value_flags = {
        "--work-dir": "work_dir", "--workdir": "work_dir", "--mod-dir": "work_dir",
        "--mods-root": "mods_root",
        "--game-path": "game_path", "--sound-dir": "sound_dir",
        "--threads": "threads", "-t": "threads",
    }
    positional = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        matched = False
        for flag, key in value_flags.items():
            if arg == flag:
                if i + 1 < len(argv):
                    opts[key] = argv[i + 1]
                    i += 2
                else:
                    i += 1
                matched = True
                break
            if arg.startswith(flag + "="):
                opts[key] = arg[len(flag) + 1:]
                i += 1
                matched = True
                break
        if matched:
            continue
        if arg == "--package-only":
            opts["package_only"] = True
        elif arg == "--no-launch":
            opts["no_launch"] = True
        elif arg == "--no-monitor":
            opts["no_monitor"] = True
        elif arg == "--quiet-console":
            opts["quiet_console"] = True
        elif arg == "--no-clean":
            opts["no_clean"] = True
        elif arg == "--only-clean":
            opts["only_clean"] = True
        elif not arg.startswith("-"):
            positional.append(arg)
        i += 1
    if positional:
        opts["game_exe"] = positional[0]
    for key in ("threads",):
        if opts[key] is not None:
            try:
                opts[key] = int(opts[key])
            except (TypeError, ValueError):
                opts[key] = None
    return opts


def _resolve_thread_count(opts: dict) -> int:
    if opts.get("threads") is not None and opts["threads"] >= 1:
        return min(32, opts["threads"])
    return max(1, min(5, os.cpu_count() or 1))

# stdout/stderr 兜底(必须在任何 print / logging 之前):
#   · 被启动器/代理拉起且无控制台时 sys.stdout 可能是 None;
#   · 系统区域设置是繁体中文(cp950)/日文(cp932)时, 打印简体中文会
#     UnicodeEncodeError: 'cp950' codec can't encode character ... 直接把加载器打挂。
# 编码保持不变(中文在本地控制台照常显示), 只把放不下的字符退化成 '?'。
for _stdio_name in ("stdout", "stderr"):
    _stdio_stream = getattr(sys, _stdio_name, None)
    if _stdio_stream is None:
        try:
            setattr(sys, _stdio_name, open(os.devnull, "w", encoding="utf-8", errors="replace"))
        except Exception:
            pass
    else:
        try:
            _stdio_stream.reconfigure(errors="replace")   # type: ignore[attr-defined]
        except Exception:
            pass

# DO NOT IMPORT ANY FILES BEFORE THESE TWO LINES
file_dir = os.path.dirname(__file__)
sys.path.append(file_dir)

# 参数必须在使用 get_mod_folder() 的任何模块(progress/patch)被导入前解析完,
# 这样 --work-dir 才能同时决定日志、进度文件、输出目录的位置。
_opts = _parse_args(sys.argv[1:])
# --only-clean: 只清理资源后启动，不加载 Mod，也不监听退出/再做退出清理
if _opts["only_clean"]:
    _opts["no_clean"] = True
    _opts["no_monitor"] = True

if __package__:
    from .modfolder import get_mod_folder, set_mod_folder
else:
    from modfolder import get_mod_folder, set_mod_folder

if _opts.get("work_dir"):
    _work_dir_abs = set_mod_folder(_opts["work_dir"])
    os.environ["LIMBUS_MODS_DIR"] = _work_dir_abs

import UnityPy.config

# 游戏客户端已升级到 Unity 6000, 新版 UnityPy 需要此兜底版本号才能解析 bundle
UnityPy.config.FALLBACK_UNITY_VERSION = "6000.3.12f1"

if __package__:
    from . import patch, sound, progress
else:
    import patch
    import sound
    import progress

mod_zips_root_path = get_mod_folder()
os.makedirs(mod_zips_root_path, exist_ok=True)
# 旧版把进度/线程/单文件记录分成三个文件；现在统一进 launcher_manifest.json
# 与 loader_state.json，启动时顺手清掉历史残留。
for _legacy in ("loader_progress.txt", "loader_threads.txt", "single_mods.json"):
    try:
        os.remove(os.path.join(mod_zips_root_path, _legacy))
    except OSError:
        pass
# 旧版差分包版本标记已由 launcher_manifest.json 的 built_from 取代
for _legacy_stamp in glob.glob(os.path.join(mod_zips_root_path, "*.rebank.src")):
    try:
        os.remove(_legacy_stamp)
    except OSError:
        pass

# 启动器清单：顶层「文件名 -> 条目」，__loader__ 记录上次应用的文件表。
# 每次启动比对其中的文件表与目录现状，不一致就先恢复资源再重新载入。
MANIFEST_NAME = "launcher_manifest.json"
META_KEY = "__meta__"
LOADER_KEY = "__loader__"
MOD_FILE_SUFFIXES = (".carra", ".carra2", ".bank", ".rebank")


def _single_mod_names(folder: str) -> list:
    """列出目录里会被加载的 Mod 单文件名（只认 Mod 格式）。"""
    try:
        return sorted(
            name for name in os.listdir(folder)
            if os.path.isfile(os.path.join(folder, name))
            and name.lower().endswith(MOD_FILE_SUFFIXES)
        )
    except OSError:
        return []


def _read_launcher_manifest(folder: str) -> dict:
    """读取启动器清单；缺失或损坏时返回空字典。"""
    try:
        with open(os.path.join(folder, MANIFEST_NAME), "r", encoding="utf-8") as fp:
            data = json.load(fp)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_launcher_manifest(folder: str, data: dict) -> None:
    """原子写回启动器清单。"""
    path = os.path.join(folder, MANIFEST_NAME)
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fp:
            json.dump(data, fp, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
    except OSError as e:
        logging.warning("写入启动器清单失败: %s", e)


def _pack_mods_root() -> str:
    """Launcher ``mods/`` directory that owns pack.json / mod_info.json."""
    return os.path.abspath(os.path.expanduser(_opts.get("mods_root") or ""))


def _pack_selection_signature() -> list:
    """Return stable target/selection identifiers for enabled pack skins."""
    mods_root = _pack_mods_root()
    if not mods_root or not os.path.isdir(mods_root):
        return []
    try:
        _ensure_launcher_imports()
        from functions.extension.mod.pack_apply import build_project_config
        from functions.extension.mod.skin_manifest import discover_mods

        cfg = build_project_config(game_path or mods_root, mods_root)
        return sorted(
            f"{m.dir_name}|{m.mod_id}|{m.target_kind}:{m.personality_id}"
            for m in discover_mods(cfg)
        )
    except Exception:
        logging.exception("计算皮肤资源签名失败")
        return []


def _ensure_launcher_imports() -> None:
    """Expose the launcher source root when running the loader from source."""
    cur = os.path.abspath(file_dir)
    for _ in range(8):
        if os.path.isdir(os.path.join(cur, "functions")):
            if cur not in sys.path:
                sys.path.insert(0, cur)
            return
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent


def _check_single_mod_manifest(folder: str, pack_signature=None) -> bool:
    """比对清单里的 __loader__ 与目录里的 Mod 文件表 / 皮肤选择签名。

    记录缺失、JSON 损坏、文件表或 pack 目标选择不一致时返回 True（表示需要
    先恢复资源再载入），并把当前状态写回清单，避免每次启动都重复恢复。
    """
    current = _single_mod_names(folder)
    pack_sig = sorted(pack_signature or [])
    data = _read_launcher_manifest(folder)
    loader = data.get(LOADER_KEY)
    recorded = loader.get("files") if isinstance(loader, dict) else None
    recorded_sig = loader.get("skin_signature") if isinstance(loader, dict) else None
    if not isinstance(recorded_sig, list):
        recorded_sig = []
    logging.info("[Mod] 投放目录待加载文件 %d 个: %s",
                 len(current), ", ".join(current) if current else "(无)")
    files_changed = not isinstance(recorded, list) or set(recorded) != set(current)
    pack_changed = sorted(str(x) for x in recorded_sig) != pack_sig
    changed = files_changed or pack_changed
    if changed:
        prev = set(recorded) if isinstance(recorded, list) else set()
        added = sorted(set(current) - prev)
        removed = sorted(prev - set(current))
        if files_changed:
            logging.info("[Mod] 文件表变化: 新增 %s；移除 %s",
                         ", ".join(added) if added else "(无)",
                         ", ".join(removed) if removed else "(无)")
        if pack_changed:
            logging.info("[Mod] 皮肤选择签名变化: %d -> %d", len(recorded_sig), len(pack_sig))
        # Preserve pack-route state (skin_targets) when refreshing files/signature.
        loader_state = dict(loader) if isinstance(loader, dict) else {}
        loader_state["files"] = current
        loader_state["skin_signature"] = pack_sig
        loader_state["applied_at"] = datetime.now().isoformat(timespec="seconds")
        data[LOADER_KEY] = loader_state
        data.setdefault(META_KEY, {"version": 3})
        _write_launcher_manifest(folder, data)
    return changed


def _record_skin_targets(folder: str, targets: list) -> None:
    """Record applied pack skin targets while preserving traditional state."""
    data = _read_launcher_manifest(folder)
    loader = data.get(LOADER_KEY)
    loader_state = dict(loader) if isinstance(loader, dict) else {}
    normalized = []
    seen = set()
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
        normalized.append(entry)
        seen.add(target)
    loader_state["skin_targets"] = normalized
    loader_state["applied_at"] = datetime.now().isoformat(timespec="seconds")
    data[LOADER_KEY] = loader_state
    data.setdefault(META_KEY, {"version": 3})
    _write_launcher_manifest(folder, data)


def _run_pack_route() -> list:
    """Apply enabled pack skin resources before the traditional file route."""
    mods_root = _pack_mods_root()
    if not mods_root or not os.path.isdir(mods_root):
        return []
    try:
        _ensure_launcher_imports()
        from functions.extension.mod.pack_apply import apply_pack_route

        result = apply_pack_route(
            game_path,
            mods_root,
            mod_zips_root_path,
            log=lambda msg: logging.info("[Mod] %s", msg),
        )
        for message in result.get("warnings") or []:
            logging.warning("[Mod] %s", message)
        for message in result.get("conflicts") or []:
            logging.warning("[Mod] %s", message)
        if not result.get("ok"):
            logging.warning("皮肤资源路线未完成")
        targets = list(result.get("skin_targets") or [])
        applied = list(result.get("applied_mods") or [])
        logging.info(
            "[Mod] 皮肤资源完成 | 皮肤 %d (%s) | bundle 目标 %d | 语音库 %d",
            len(applied),
            ", ".join(applied) if applied else "无",
            len(result.get("bundle_targets") or []),
            len(result.get("voice_targets") or []) // 2,
        )
        return targets
    except Exception:
        logging.exception("皮肤资源路线失败")
        return []


def _parse_thread_arg(argv: list, flag: str):
    """解析 --threads=5 / --threads 5 / -t=5 / -t 5 四种写法, 返回 int 或 None"""
    for i, arg in enumerate(argv):
        if arg == flag:
            if i + 1 < len(argv):
                try:
                    return int(argv[i + 1])
                except ValueError:
                    return None
        elif arg.startswith(flag + "="):
            try:
                return int(arg[len(flag) + 1:])
            except ValueError:
                return None
    return None

# 游戏退出并完成清理后置位, 主线程据此退出进程 (修复游戏退出后加载器不退出、cmd 窗口残留问题)
game_exited = threading.Event()

# ============ 彩色日志配置 ============
class ColorFormatter(logging.Formatter):
    """自定义彩色日志格式化器 - 仅时间戳有颜色"""

    TIMESTAMP_COLOR = '\033[94m'    # 蓝色时间戳
    WARNING_COLOR = '\033[93m'    # 黄色警告日志
    ERROR_COLOR = '\033[91m'      # 红色错误日志
    RESET_COLOR = '\033[0m'         # 重置
    SUCCESS_COLOR = '\033[92m'    # 绿色成功日志

    def format(self, record):
        original_format = super().format(record)
        end_of_level = original_format.find("] ")

        if record.levelno == logging.ERROR:
            return f"{self.ERROR_COLOR}{original_format}{self.RESET_COLOR}"
        elif record.levelno == logging.WARNING:
            return f"{self.WARNING_COLOR}{original_format}{self.RESET_COLOR}"
        elif record.levelno == 100:
            return f"{self.SUCCESS_COLOR}{original_format}{self.RESET_COLOR}"

        if end_of_level != -1:
            timestamp_part = original_format[:end_of_level + 1]
            message_part = original_format[end_of_level + 1:]
            return f"{self.TIMESTAMP_COLOR}{timestamp_part}{self.RESET_COLOR}{message_part}"

        return original_format


def enable_ansi_support():
    """在 Windows 上启用 ANSI 转义序列支持"""
    if sys.platform.startswith('win'):
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.SetConsoleMode(kernel32.GetStdHandle(-11), 7)


enable_ansi_support()

# ============ 日志配置 ============
if not _opts["package_only"] and not _opts["game_exe"]:
    print("使用方法: main.py <游戏路径>")
    print("        main.py --package-only --work-dir <目录> [--game-path <游戏目录>] [--sound-dir <音效目录>]")
    sys.exit(1)

# 清除现有的 log.txt
log_file_path = os.path.join(mod_zips_root_path, "log.txt")
if os.path.exists(log_file_path):
    try:
        os.remove(log_file_path)
        print(f"已清除日志文件: {log_file_path}")
    except Exception as e:
        print(f"清除日志文件失败: {e}")

color_formatter = ColorFormatter("%(asctime)s [%(levelname)s] %(message)s")

# 显式 UTF-8 + replace: 否则在 cp950/cp932 机器上写中文日志会抛异常丢行
file_handler = logging.FileHandler(log_file_path, encoding="utf-8", errors="replace")
file_handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))

console_handler = logging.StreamHandler(stream=sys.stdout)
console_handler.setFormatter(color_formatter)

_log_handlers = [file_handler]
if not _opts["quiet_console"]:
    _log_handlers.append(console_handler)
logging.basicConfig(
    level=logging.INFO,
    handlers=_log_handlers
)

logging.info("[Mod] 加载器启动")

if _opts.get("game_path"):
    game_path = os.path.abspath(os.path.expanduser(_opts["game_path"]))
elif _opts.get("game_exe"):
    game_path = os.path.dirname(os.path.abspath(_opts["game_exe"]))
else:
    game_path = ""

logging.info("[Mod] 工作目录: %s", mod_zips_root_path)
logging.info("[Mod] 游戏目录: %s", game_path or "(未指定)")
logging.info("[Mod] 运行参数: 只打包=%s, 仅清理=%s, 不恢复资源=%s, 静默控制台=%s",
             _opts["package_only"], _opts["only_clean"], _opts["no_clean"], _opts["quiet_console"])

if _opts["package_only"]:
    logging.info("运行模式: 只打包 (package-only), 工作目录: %s", mod_zips_root_path)


def _launch_game(game_path: str, game_exe: str = "") -> None:
    """启动游戏。

    `--file-mode`：启动器是被 Steam 通过启动项拉起来的，这里再让 Steam 启动游戏，
    Steam 会按启动项又拉起一次启动器（套娃），所以必须直接起游戏 exe。
    不带该参数时维持原状，让 Steam 启动游戏。
    """
    game_exe = game_exe or _opts.get("game_exe") or ""
    if "--file-mode" in sys.argv and game_exe:
        logging.info("file-mode: 直接启动游戏 exe: %s", game_exe)
        subprocess.Popen([game_exe], cwd=game_path or None)
        return
    subprocess.Popen(['start', 'steam://rungameid/1973530'], shell=True)


def kill_handler(*args) -> None:
    logging.info("Mod 加载器退出")
    os._exit(0)


def cleanup_assets(announce=True):
    """清理资源文件

    announce=False 用于启动时的遗留清理: 不写 RESTORE 进度标记,
    避免进度窗口在加载阶段就误显示"正在恢复文件"

    data 与音效两条恢复链路互相独立: 任何一条报错都不影响另一条
    （旧版 patch.cleanup_assets 抛异常会直接跳过 sound.restore_sound）
    """
    global game_path
    logging.info("清理资源文件")
    if announce:
        try:
            progress.restore()
        except Exception as e:
            logging.error("写入恢复进度标记失败: %s", e)
    try:
        patch.cleanup_assets()
    except Exception as e:
        logging.error("清理 data 资源文件时出错，错误信息: %s", e)
    try:
        sound.restore_sound(get_mod_folder(), game_path)
    except Exception as e:
        logging.error("清理音效资源文件时出错，错误信息: %s", e)


import ctypes
from ctypes import wintypes


def find_process_id(process_name):
    """使用 Windows API 查找进程ID"""
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

    h_snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
    if h_snapshot == -1:
        return None

    class PROCESSENTRY32(ctypes.Structure):
        _fields_ = [
            ('dwSize', wintypes.DWORD),
            ('cntUsage', wintypes.DWORD),
            ('th32ProcessID', wintypes.DWORD),
            ('th32DefaultHeapID', ctypes.POINTER(wintypes.ULONG)),
            ('th32ModuleID', wintypes.DWORD),
            ('cntThreads', wintypes.DWORD),
            ('th32ParentProcessID', wintypes.LONG),
            ('pcPriClassBase', wintypes.LONG),
            ('dwFlags', wintypes.DWORD),
            ('szExeFile', ctypes.c_char * 260)
        ]

    pe32 = PROCESSENTRY32()
    pe32.dwSize = ctypes.sizeof(PROCESSENTRY32)

    if not kernel32.Process32First(h_snapshot, ctypes.byref(pe32)):
        kernel32.CloseHandle(h_snapshot)
        return None

    while True:
        exe_name = pe32.szExeFile.decode('utf-8', errors='ignore').lower()
        if exe_name == process_name.lower():
            pid = pe32.th32ProcessID
            kernel32.CloseHandle(h_snapshot)
            return pid

        if not kernel32.Process32Next(h_snapshot, ctypes.byref(pe32)):
            break

    kernel32.CloseHandle(h_snapshot)
    return None


def wait_for_process_exit(process_id, do_cleanup=True):
    """使用 Windows API 等待进程退出（事件驱动方式）

    do_cleanup=False 时只等待退出、不立即恢复原版文件
    （交给上层判断游戏是否重启，避免游戏重开时 mod 被提前还原）
    """
    kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)

    # 打开进程获取句柄（需要 SYNCHRONIZE 权限）
    SYNCHRONIZE = 0x00100000
    h_process = kernel32.OpenProcess(SYNCHRONIZE, False, process_id)

    if h_process == 0:
        logging.error(f"无法打开进程句柄，PID: {process_id}")
        game_exited.set()
        return

    try:
        # 等待进程退出（无限等待）
        # WaitForSingleObject 返回 0 表示进程已退出
        result = kernel32.WaitForSingleObject(h_process, -1)  # INFINITE = -1

        if result == 0:
            logging.info("游戏进程已退出")
            if do_cleanup:
                cleanup_assets()
                game_exited.set()
        else:
            logging.warning(f"等待进程退出时发生错误，错误码: {result}")
            game_exited.set()
    finally:
        kernel32.CloseHandle(h_process)


# ---- 进程监听 ---------------------------------------------------------------
# 直接检测同名进程并判定：不再要求连续存活，也不再观察退出后的重启窗口。



def _monitor_loop(target_exe_name):
    """监听循环：直接检测同名进程 → 等待其退出 → 按需恢复原版文件。"""
    while True:
        pid = find_process_id(target_exe_name)
        if not pid:
            logging.info("等待游戏进程: %s", target_exe_name)
            time.sleep(2)
            continue

        logging.info("找到游戏进程，PID: %s，开始监听退出", pid)
        wait_for_process_exit(pid, do_cleanup=False)

        if _opts["no_clean"]:
            logging.info("--no-clean: 游戏退出时不探测并恢复资源文件")
        else:
            logging.info("游戏进程已退出，开始恢复原版文件")
            cleanup_assets()
        game_exited.set()
        return


def monitor_game_process(target_exe_name):
    """监听游戏进程（独立线程，事件驱动；内部处理重启与清理）"""
    thread = threading.Thread(target=_monitor_loop, args=(target_exe_name,),
                              daemon=True, name="game-monitor")
    thread.start()


def _launch_and_wait():
    """启动游戏并按需监听退出；Mod 加载与跳过加载两条路径共用这段收尾。"""
    if _opts["no_launch"]:
        logging.info("--no-launch: 跳过启动游戏、跳过游戏进程监听")
        progress.stage(6, "已禁用启动游戏")
        logging.shutdown()
        os._exit(0)

    logging.info("启动游戏")
    progress.stage(6, "启动游戏")
    _launch_game(game_path, _opts.get("game_exe") or "")
    progress.launch()

    if _opts["no_monitor"] or _opts["no_clean"]:
        if _opts["no_clean"]:
            logging.info("--no-clean: 已启动游戏，无需监听退出与恢复资源，加载器直接退出")
        else:
            logging.info("--no-monitor: 已启动游戏但跳过进程监听与退出恢复")
        logging.shutdown()
        os._exit(0)

    target_game_exe = os.path.basename(_opts.get("game_exe") or "")
    if not target_game_exe:
        logging.error("找不到目标游戏进程名, 无法监听")
        sys.exit(1)
    monitor_game_process(target_game_exe)

    logging.info("Mod 加载器已就绪")
    while not game_exited.wait(1):
        pass
    logging.info("Mod 加载器退出")
    os._exit(0)


def _prepare_extracted_installer_archives(work_dir: str) -> list:
    """把根目录已解压的 Assets + 两个 BAT 重新压成 zip 供 carra2 转换。"""
    try:
        entries = {}
        for item in os.scandir(work_dir):
            entries[item.name.lower()] = item.name
    except OSError:
        return []

    installer = entries.get("installer.bat")
    uninstaller = entries.get("uninstaller.bat")
    assets = entries.get("assets")
    if not installer or not uninstaller or not assets:
        return []
    assets_path = os.path.join(work_dir, assets)
    if not os.path.isdir(assets_path):
        return []

    base_name = os.path.basename(os.path.normpath(work_dir)) or "mod"
    zip_path = os.path.join(work_dir, base_name + ".zip")
    seq = 2
    while os.path.exists(zip_path):
        zip_path = os.path.join(work_dir, "%s_%d.zip" % (base_name, seq))
        seq += 1

    # 按 lunartime 结构写入带顶层目录的 zip：<包名>/Assets/... + 两个 BAT。
    try:
        from zipfile import ZipFile, ZIP_DEFLATED
        with ZipFile(zip_path, "w", ZIP_DEFLATED) as zf:
            for name in (installer, uninstaller, assets):
                full = os.path.join(work_dir, name)
                if os.path.isfile(full):
                    zf.write(full, "%s/%s" % (base_name, name))
                    continue
                for root, _dirs, files in os.walk(full):
                    for filename in files:
                        file_path = os.path.join(root, filename)
                        rel = os.path.relpath(file_path, work_dir).replace("\\", "/")
                        zf.write(file_path, "%s/%s" % (base_name, rel))
    except Exception:
        try:
            if os.path.isfile(zip_path):
                os.remove(zip_path)
        except OSError:
            pass
        logging.exception("重新打包已解压的安装包内容失败")
        return []

    logging.info("检测到已解压的安装包内容（%s / %s / %s），已重新打包为 %s",
                 installer, uninstaller, assets, os.path.basename(zip_path))
    return [{
        "zip": zip_path,
        "carra2": zip_path.replace(".zip", ".carra2"),
        "sources": [installer, uninstaller, assets],
    }]


def _finalize_extracted_installer_archives(work_dir: str, prepared: list) -> None:
    """carra2 生成成功后清理源 Assets / BAT，保持包目录为成品状态。"""
    for item in prepared:
        carra2 = item.get("carra2") or ""
        if not carra2 or not os.path.isfile(carra2):
            logging.warning("未生成 %s，保留源 Assets / BAT 供排查",
                            os.path.basename(carra2 or "carra2"))
            continue
        for name in item.get("sources") or []:
            path = os.path.join(work_dir, name)
            try:
                if os.path.isdir(path):
                    shutil.rmtree(path)
                elif os.path.isfile(path):
                    os.remove(path)
            except OSError as exc:
                logging.warning("清理安装包源文件 %s 失败: %s", name, exc)
        logging.info("安装包内容已转换为 %s，并清理源 Assets / BAT",
                     os.path.basename(carra2))


def run_package_only(work_dir: str, thread_count: int) -> None:
    """只打包: zip -> carra2, bank -> rebank。

    不读取/修改游戏缓存, 不备份原版文件, 不启动游戏, 也不监听游戏进程。
    bank 转换需要原版 bank 作对照, 来源可以是 --game-path 指向的游戏目录,
    也可以直接用 --sound-dir 指向 FMODBuilds/Desktop。
    """
    logging.info("开始只打包流程: %s", work_dir)
    progress.stage(1, "准备打包")

    # 已解压的完整安装包内容（Assets + Installer.bat + Uninstaller.bat）
    # 先重新压成 zip，再走统一的 lunartime zip -> carra2 转换。
    prepared_installers = _prepare_extracted_installer_archives(work_dir)

    zip_count = len(glob.glob(os.path.join(work_dir, "*.zip")))
    if zip_count:
        logging.info("发现 %d 个 lunartime .zip, 开始压缩为 carra2", zip_count)
        progress.stage(2, "压缩 lunartime → carra2")
        patch.detect_lunartique_mods(work_dir, thread_count)
        # detect_lunartique_mods 内部会吞掉单个 zip 的异常, 只留日志;
        # 这里按"还有没有 zip 剩下"判定失败, 避免工作流把失败显示成完成。
        leftovers = sorted(glob.glob(os.path.join(work_dir, "*.zip")))
        if leftovers:
            for item in prepared_installers:
                try:
                    if os.path.isfile(item["zip"]):
                        os.remove(item["zip"])
                except OSError:
                    pass
            raise RuntimeError("有 %d 个 zip 压缩失败: %s"
                               % (len(leftovers),
                                  ", ".join(os.path.basename(p) for p in leftovers)))
        _finalize_extracted_installer_archives(work_dir, prepared_installers)
    else:
        logging.info("未发现 .zip, 跳过 carra2 压缩")

    bank_count = len(glob.glob(os.path.join(work_dir, "*.bank")))
    if bank_count:
        logging.info("发现 %d 个 .bank, 开始转换为 rebank", bank_count)
        progress.stage(3, "bank → rebank")
        sound.package_sounds(work_dir, game_path=game_path,
                             max_threads=thread_count,
                             sound_dir=_opts.get("sound_dir"))
    else:
        logging.info("未发现 .bank, 跳过 rebank 转换")

    rebank_count = len(glob.glob(os.path.join(work_dir, "*.rebank")))
    carra_count = len(glob.glob(os.path.join(work_dir, "*.carra*")))
    logging.info("输出统计: carra2=%d, rebank=%d", carra_count, rebank_count)
    progress.stage(4, "打包完成")
    logging.info("打包完成, 输出目录: %s", work_dir)


# ============ 主程序 ============
if __name__ == "__main__":
    if _opts["package_only"]:
        try:
            signal.signal(signal.SIGINT, kill_handler)
            signal.signal(signal.SIGTERM, kill_handler)
            run_package_only(mod_zips_root_path, _resolve_thread_count(_opts))
            logging.info("打包进程退出")
            logging.shutdown()
            raise SystemExit(0)
        except SystemExit:
            raise
        except Exception as e:
            logging.exception("打包失败: %s", e)
            progress.error("打包失败: %s" % e)
            logging.shutdown()
            sys.exit(1)

    try:
        progress.reset()
        if _opts["only_clean"]:
            logging.info("--only-clean: 不加载 Mod，只清理资源后启动游戏")
            cleanup_assets(announce=False)
            _launch_and_wait()

        pack_signature = _pack_selection_signature()
        manifest_changed = _check_single_mod_manifest(mod_zips_root_path, pack_signature)
        if _opts["no_clean"] and not manifest_changed:
            # --no-clean 下资源不会被退出清理还原，清单没变就说明游戏目录里
            # 已经是这一套 Mod 的补丁状态，没必要再解包/修补一次。
            logging.info("单文件 Mod 清单未变化：跳过 Mod 加载，直接启动游戏")
            _launch_and_wait()
        if manifest_changed:
            logging.info("单文件 Mod 文件表变化：先恢复资源，再重新载入")
        cleanup_assets(announce=False)
        if _opts["no_clean"]:
            logging.info("--no-clean: 不注册退出清理，游戏退出后资源不会被自动恢复")
        else:
            atexit.register(cleanup_assets)
        signal.signal(signal.SIGINT, kill_handler)
        signal.signal(signal.SIGTERM, kill_handler)

        # 先执行 pack 皮肤资源路线（清理之后、传统 carra2/rebank 线程之前），
        # 再执行传统 .carra2 / .rebank / .bank 路线。
        progress.stage(3, "应用皮肤资源")
        pack_targets = _run_pack_route()
        _record_skin_targets(mod_zips_root_path, pack_targets)

        progress.stage(2, "检测模组")
        
        # 获取线程数参数 (兼容 --threads=5 / --threads 5 / -t=5 / -t 5)
        # 未指定时的默认值：与启动器设置默认值(5)对齐，方便直接用 qs.bat/命令行启动也能并行
        thread_count = _resolve_thread_count(_opts)
        
        logging.info("[Mod] 并发线程: %d | 退出清理: %s", thread_count,
                     "关闭 (--no-clean)" if _opts["no_clean"] else "开启")
        
        # 并行执行carra2处理（压缩/提取）和rebank处理（音效）
        tmp_asset_root = tempfile.mkdtemp()
        
        # 创建线程执行carra2处理
        def carra2_work():
            try:
                progress.thread_start("carra2-main", "压缩与提取 carra2 资源")
                logging.info("开始 carra2 处理流程")
                patch.detect_lunartique_mods(mod_zips_root_path, thread_count)
                logging.info("carra2 压缩完成")
                progress.thread_update("carra2-main", "提取资源")
                patch.extract_assets(tmp_asset_root, mod_zips_root_path, thread_count)
                logging.info("carra2 提取完成")
                progress.thread_complete("carra2-main", "carra2 全部完成")
            except Exception as e:
                logging.error(f"carra2处理失败: {e}")
                progress.thread_error("carra2-main", str(e))
                raise
        
        # 创建线程执行rebank处理（音效）
        rebank_errors = []
        def rebank_work():
            try:
                progress.thread_start("rebank-main", "处理音效差分")
                logging.info("[Mod] 开始 rebank 音效处理流程")
                stats = sound.replace_sound(mod_zips_root_path, game_path, thread_count) or {}
                failed = list(stats.get("failed") or [])
                skipped = list(stats.get("skipped") or [])
                applied = int(stats.get("applied") or 0)
                if stats.get("error") or failed:
                    detail = (stats.get("error")
                              or f"目标 bank {len(failed) + applied} 个，成功 {applied}，"
                                 f"失败 {len(failed)}，跳过 {len(skipped)}")
                    rebank_errors.append(detail)
                    logging.error("[Mod] rebank 音效处理未全部完成: %s", detail)
                    if failed:
                        logging.error("[Mod] 应用失败 bank: %s", ", ".join(failed))
                    if skipped:
                        logging.warning("[Mod] 跳过文件: %s", ", ".join(skipped))
                    progress.thread_error("rebank-main", detail)
                elif skipped:
                    logging.warning("[Mod] rebank 音效处理完成，但跳过 %d 个文件: %s",
                                    len(skipped), ", ".join(skipped))
                    progress.thread_complete("rebank-main", "rebank 完成（部分跳过）")
                else:
                    logging.info("[Mod] rebank 音效处理完成: 成功应用 %d 个 bank", applied)
                    progress.thread_complete("rebank-main", "rebank 全部完成")
            except Exception as e:
                rebank_errors.append(str(e))
                logging.error("[Mod] rebank 音效处理失败: %s", e)
                progress.thread_error("rebank-main", str(e))
        
        # 启动 carra2（压缩+解压资源和 rebank（音效差分）两个线程并行处理
        carra2_thread = threading.Thread(target=carra2_work, name="carra2-processing")
        rebank_thread = threading.Thread(target=rebank_work, name="rebank-processing")
        
        carra2_thread.start()
        rebank_thread.start()
        
        # patch 只需要 carra2 解压出的资源，carra2 一完成即可立即开始修补，无需等 rebank
        # 因此先只等 carra2 完成，随后进入 data 修补，与 rebank 线程并行
        carra2_thread.join()
        logging.info("carra2 解压完成，开始修补游戏资源（与 rebank 并行）")
        logging.info("备份数据并修补游戏资源")
        progress.stage(4, "备份并修补游戏资源")
        patch.patch_assets(tmp_asset_root, max_threads=thread_count)
        patch.shutil.rmtree(tmp_asset_root)
        # 补丁阶段留下的 UnityPy 引用环只能靠循环 GC 回收，这里主动清一次，
        # 确保进游戏前不残留任何文件句柄/大块内存
        gc.collect()
        
        # data 修补完成后，等 rebank 音效处理也结束
        rebank_thread.join()
        logging.info("[Mod] carra2 / data 修补完成")
        if rebank_errors:
            logging.warning("[Mod] rebank 音效处理存在失败（详见上方日志）: %s",
                            "; ".join(rebank_errors))
        else:
            logging.info("[Mod] rebank 音效处理全部完成")
        logging.info(
            "[Mod] 加载完成 | 皮肤目标 %d | 文件 %d | 音效状态 %s",
            len(pack_targets),
            len(_single_mod_names(mod_zips_root_path)),
            "失败" if rebank_errors else "成功",
        )

        _launch_and_wait()

    except Exception as e:
        logging.error("Error: %s", e)
        progress.error("加载失败: %s" % e)
        sys.exit(1)