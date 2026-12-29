"""成就系统的事件钩子：把游戏日志/内存事件转成成就判定所需状态。"""


import os
import re
import sys
import time
import threading
import argparse
from datetime import datetime

from functions.achievement.achievements import (
    LOG_FILE, CHECK_INTERVAL, RETRY_COUNT,
    RARE_ITEM_IDS, TEN_PULL_IDS,
    get_state, check_achievements,
    record_zero_item, poll_inventory_window, detect_owned_items,
    register_inventory_open, achievements,
)
from functions.achievement import log_sink

def _writable_root() -> str:
    """内部writable根相关处理。"""
    try:
        from functions.base.common.path_utils import get_app_root
        return get_app_root()
    except Exception:  # noqa: BLE001
        return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

ACHIEVEMENT_POLL_SEC = 1.0

from functions.base.game.game_log import LogReader, game_log_path

def with_timestamp(message: str) -> str:
    """withtimestamp相关处理。"""
    return log_sink.format_line(message)

_stdout_dead = False


def _write_console(message: str) -> None:
    """把子进程日志写到 stdout；启动器已退出导致管道断开时静默忽略。

    成就监测 / WarpHook 保活子进程的 stdout 由启动器的读取线程接管。启动器
    先退出（无头模式游戏退出后自动退出、用户关闭启动器、重启更新等）时读端
    被关闭，Windows 上再写管道会抛 ``OSError: [Errno 22] Invalid argument``
    （不是 ``BrokenPipeError``）。子进程生命周期本来就允许比启动器长（保活
    子进程要等游戏退出才收尾），不能因为日志写不出去就崩溃，所以这里一旦
    写失败就把 stdout 切到空设备并丢弃后续控制台日志。
    """
    global _stdout_dead
    if _stdout_dead:
        return
    try:
        stream = sys.stdout
        if stream is None:
            _stdout_dead = True
            return
        stream.write(with_timestamp(message) + "\n")
        stream.flush()
    except (OSError, ValueError):
        _stdout_dead = True
        try:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
        except OSError:
            pass
        try:
            devnull_fd = os.open(os.devnull, os.O_WRONLY)
            try:
                os.dup2(devnull_fd, 1)
            finally:
                os.close(devnull_fd)
        except OSError:
            pass

_logged_unlocks: set[str] = set()
_unlock_log_lock = threading.Lock()

def _report_unlocks(log_callback, unlocked, header: str = "") -> list:
    """内部上报unlocks。"""
    if not unlocked:
        return []
    fresh = []
    with _unlock_log_lock:
        for ach in unlocked:
            key = getattr(ach, "id", None) or getattr(ach, "name", "")
            if key and key not in _logged_unlocks:
                _logged_unlocks.add(key)
                fresh.append(ach)
    if not fresh:
        return []
    try:
        from functions.base.player_core.user_system import (record_achievements,
                                                record_plugin_achievements)
        builtin = [getattr(a, "id", "") or "" for a in fresh
                   if not getattr(a, "plugin", False)]
        if builtin:
            record_achievements(builtin)
        for ach in fresh:
            if not getattr(ach, "plugin", False):
                continue
            record_plugin_achievements([getattr(ach, "id", "") or ""],
                                       addon=str(getattr(ach, "addon", "") or ""))
    except Exception as exc:  # noqa: BLE001
        log_callback(f"  [Achievement] 本地记录写入失败（不影响解锁）: {type(exc).__name__}: {exc}")

    _builtin_ids = [i for i in
                    ([getattr(a, "id", "") or "" for a in fresh
                      if not getattr(a, "plugin", False)]) if i]
    if _builtin_ids:
        try:
            import threading as _threading
            from functions.base.player_core import user_system as _us

            def _push() -> None:
                """内部推送相关操作。"""
                for _aid in _builtin_ids:
                    try:
                        _us.push_achievement(_aid)
                    except Exception:  # noqa: BLE001
                        pass

            _threading.Thread(target=_push, name="faust-ach-push", daemon=True).start()
        except Exception:  # noqa: BLE001
            pass
    if header:
        log_callback(header)
    for ach in fresh:
        detail = getattr(ach, "detail", "")
        log_callback(f"  [Achievement] 解锁: {ach.name}"
                     + (f"\n     判定依据: {detail}" if detail else ""))
    return fresh

class _LogSink:

    """内部日志接收器。"""
    _BOM = b"\xef\xbb\xbf"

    def __init__(self, path: str, truncate: bool = True) -> None:
        """初始化对象状态。"""
        self.path = path
        self._lock = threading.Lock()
        self._fd: int | None = None
        self.failures = 0
        directory = os.path.dirname(path)
        if directory:
            os.makedirs(directory, exist_ok=True)
        if truncate:
            try:
                with open(path, "wb") as fh:
                    fh.write(self._BOM)
            except OSError:
                pass
        self._open()

    def _report_failure(self, message: str) -> None:
        """内部上报failure。"""
        self.failures += 1
        if self.failures <= 3 or self.failures % 100 == 0:
            try:
                print(f"[AchLog] {message}（第 {self.failures} 次；path={self.path}）",
                      file=sys.stderr, flush=True)
            except Exception:  # noqa: BLE001
                pass

    def _open(self) -> None:
        """内部打开相关操作。"""
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        try:
            self._fd = os.open(self.path, flags, 0o666)
            if self._fd is not None and os.fstat(self._fd).st_size == 0:
                os.write(self._fd, self._BOM)
        except OSError as exc:
            self._fd = None
            self._report_failure(f"打开失败: {exc}")

    def write_line(self, message: str, area: str | None = None) -> None:
        """写入行。"""
        text = log_sink.format_line(message, area=area)
        data = b"\n" if not text else (text + "\n").encode("utf-8", "replace")
        with self._lock:
            if self._fd is None:
                self._open()
            if self._fd is None:
                return
            try:
                os.write(self._fd, data)
            except OSError as exc:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None
                self._open()
                if self._fd is not None:
                    try:
                        os.write(self._fd, data)
                    except OSError as exc2:
                        self._fd = None
                        self._report_failure(f"写入失败: {exc2}")
                else:
                    self._report_failure(f"重开仍失败: {exc}")

    def close(self) -> None:
        """关闭相关操作。"""
        with self._lock:
            if self._fd is not None:
                try:
                    os.close(self._fd)
                except OSError:
                    pass
                self._fd = None

def _self_image_paths() -> set[str]:
    """内部self图片paths相关处理。"""
    import sys as _sys
    cand = {getattr(_sys, "executable", "") or "",
            getattr(_sys, "_base_executable", "") or ""}
    try:
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetModuleFileNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                                wintypes.DWORD]
        kernel32.GetModuleFileNameW.restype = wintypes.DWORD
        buf = ctypes.create_unicode_buffer(1024)
        if kernel32.GetModuleFileNameW(None, buf, wintypes.DWORD(len(buf))):
            cand.add(buf.value)
    except Exception:  # noqa: BLE001
        pass
    out: set[str] = set()
    for path in cand:
        if path:
            try:
                out.add(os.path.normcase(os.path.abspath(path)))
            except OSError:
                continue
    return out

def _self_and_ancestors() -> set[int]:
    """内部selfandancestors相关处理。"""
    pids = {os.getpid()}
    try:
        ppid = os.getppid()
    except OSError:
        ppid = 0
    if ppid > 0:
        pids.add(ppid)
    return pids

def _is_self_image(image: str) -> bool:
    """内部判断self图片。"""
    if not image:
        return False
    try:
        image = os.path.normcase(os.path.abspath(image))
    except OSError:
        return False
    return image in _self_image_paths()

def _other_hook_running(pid_file: str = "") -> int:
    """检查 pid 文件指向的监测子进程是否仍真实存活。

    除了比对映像（兼容 venv 的 ``python.exe`` 跳板与真实解释器两个路径），
    还比对文件写入时间与进程创建时间：PID 被系统复用时，新进程创建时间会
    晚于 pid 文件 mtime，此时只删掉失效文件、不把无辜进程当成旧实例杀掉。

    Returns:
        int: 仍存活的旧实例 PID；不存在、已失效或 PID 被复用时返回 0。
    """
    import ctypes
    path = pid_file or _default_pid_file()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
    except OSError:
        return 0
    try:
        pid = int(raw or 0)
    except ValueError:
        _forget_pid_file(path)
        return 0
    if pid <= 0:
        _forget_pid_file(path)
        return 0
    if pid == os.getpid():
        return 0
    try:
        pid_mtime = os.path.getmtime(path)
    except OSError:
        pid_mtime = None
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            if ctypes.get_last_error() != 5:  # 非 ACCESS_DENIED 说明进程已不存在
                _forget_pid_file(path, str(pid))
            return 0
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = ctypes.c_ulong(len(buf))
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                _forget_pid_file(path, str(pid))
                return 0
            image = buf.value
            created = _process_creation_epoch(handle)
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return 0
    if pid in _self_and_ancestors():
        return 0
    if pid_mtime is not None and created is not None and created > pid_mtime + 10.0:
        _forget_pid_file(path, str(pid))
        return 0
    if not _is_self_image(image):
        _forget_pid_file(path, str(pid))
        return 0
    return pid


def _process_creation_epoch(handle) -> float | None:
    """取进程创建时间（Unix 时间戳秒）；读不到返回 None。

    Args:
        handle: ``OpenProcess`` 返回的、带查询权限的进程句柄。

    Returns:
        float | None: 创建时间戳；失败或时间戳为 0 时返回 None。
    """
    import ctypes
    from ctypes import wintypes
    try:
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetProcessTimes.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
            ctypes.POINTER(wintypes.FILETIME),
        ]
        creation = wintypes.FILETIME()
        dummy = (wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME())
        if not kernel32.GetProcessTimes(handle, ctypes.byref(creation),
                                        ctypes.byref(dummy[0]),
                                        ctypes.byref(dummy[1]),
                                        ctypes.byref(dummy[2])):
            return None
        ticks = (int(creation.dwHighDateTime) << 32) | int(creation.dwLowDateTime)
        if not ticks:
            return None
        return ticks / 10_000_000.0 - 11644473600.0
    except Exception:  # noqa: BLE001
        return None


def _forget_pid_file(pid_file: str, expected_content: str | None = None) -> None:
    """删掉失效的 pid 文件；给了 ``expected_content`` 时只在内容一致时删。

    Args:
        pid_file: pid 文件路径。
        expected_content: 期望的文件文本（已 strip）；不一致说明已被别处改写。
    """
    try:
        if expected_content is not None:
            with open(pid_file, "r", encoding="utf-8") as fh:
                if fh.read().strip() != expected_content:
                    return
        os.remove(pid_file)
    except OSError:
        pass

def _default_pid_file() -> str:
    """内部defaultpid文件相关处理。"""
    return os.path.join(_writable_root(), "cache", "achievement", "hook.pid")

HOOK_MUTEX_NAME = "Local\\FaustLauncher_AchievementHook"
WAIT_OBJECT_0 = 0x00000000
WAIT_ABANDONED = 0x00000080
WAIT_TIMEOUT = 0x00000102
ERROR_ALREADY_EXISTS = 183

_pid_cleanup_registered: set[str] = set()


def _cleanup_own_pid_file(pid_file: str = "") -> None:
    """退出时移除仍记录着本进程 PID 的 pid 文件。

    只在文件内容仍等于当前进程 PID 时才删除，避免误删新实例已经接管写入的
    文件；文件已被别处改写或已不存在时保持原样。

    Args:
        pid_file: pid 文件路径；省略时使用默认的 ``cache/achievement/hook.pid``。
    """
    path = pid_file or _default_pid_file()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            content = fh.read().strip()
    except OSError:
        return
    if content != str(os.getpid()):
        return
    try:
        os.remove(path)
    except OSError:
        pass


def _write_own_pid(pid_file: str = "") -> None:
    """内部写入ownpid。"""
    try:
        path = pid_file or _default_pid_file()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(str(os.getpid()))
    except OSError:
        return
    try:
        import atexit as _atexit
        key = os.path.normcase(os.path.abspath(path))
        if key not in _pid_cleanup_registered:
            _pid_cleanup_registered.add(key)
            _atexit.register(_cleanup_own_pid_file, path)
    except Exception:  # noqa: BLE001
        pass

def _terminate_pid(pid: int, on_log=None) -> bool:
    """内部结束pid。"""
    import ctypes
    from ctypes import wintypes
    log = on_log or (lambda _m: None)
    guard = _self_and_ancestors()
    if pid <= 0 or pid in guard:
        if pid in guard and pid != os.getpid():
            log(f"[AchMonitor] PID {pid} 是本进程的父进程（解释器 launcher）→ 绝不动它")
        return False
    PROCESS_TERMINATE = 0x0001
    PROCESS_QUERY_LIMITED = 0x1000
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                                    ctypes.c_wchar_p,
                                                    ctypes.POINTER(wintypes.DWORD)]
    handle = kernel32.OpenProcess(PROCESS_TERMINATE | PROCESS_QUERY_LIMITED, False, pid)
    if not handle:
        log(f"[AchMonitor] 打不开旧实例 PID {pid}（可能已经退出了）")
        return False
    try:
        buf = ctypes.create_unicode_buffer(1024)
        size = wintypes.DWORD(len(buf))
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            image = buf.value
            if not _is_self_image(image):
                log(f"[AchMonitor] PID {pid} 的映像是 {image}，不是我们拉起的监测进程 → 不动它")
                return False
        ok = bool(kernel32.TerminateProcess(handle, 0))
        log(f"[AchMonitor] 已收掉旧实例 PID {pid}" if ok
            else f"[AchMonitor] 终止 PID {pid} 失败")
        return ok
    except Exception as exc:  # noqa: BLE001
        log(f"[AchMonitor] 终止 PID {pid} 异常: {type(exc).__name__}: {exc}")
        return False
    finally:
        kernel32.CloseHandle(handle)

def _acquire_single_instance(pid_file: str = "", on_log=None,
                             timeout: float = 8.0) -> tuple[bool, str]:
    """内部acquiresingleinstance相关处理。"""
    import ctypes
    from ctypes import wintypes
    log = on_log or (lambda _m: None)
    pid_file = pid_file or _default_pid_file()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, ctypes.c_wchar_p]
    handle = kernel32.CreateMutexW(None, False, HOOK_MUTEX_NAME)
    if not handle:
        log("[AchMonitor] 创建单实例互斥体失败 → 按老行为继续（可能并存）")
        return True, "互斥体不可用"
    globals()["_hook_mutex"] = handle

    def _try_take(seconds: float) -> bool:
        """内部trytake相关处理。"""
        rc = kernel32.WaitForSingleObject(handle, int(seconds * 1000))
        return rc in (WAIT_OBJECT_0, WAIT_ABANDONED)

    if _try_take(0):
        stale = _other_hook_running(pid_file)
        if stale:
            log(f"[AchMonitor] 互斥体给了本进程，但 pid 文件里还有一个活着的监测进程 "
                f"PID {stale} → 先收掉它（新实例接管）")
            _terminate_pid(stale, log)
            deadline = time.time() + 3.0
            while time.time() < deadline and _other_hook_running(pid_file):
                time.sleep(0.1)
        _write_own_pid(pid_file)
        return True, (f"本进程是唯一实例（已收掉旧实例 PID {stale}）" if stale
                      else "本进程是唯一实例")

    other = _other_hook_running(pid_file)
    if not other:
        log("[AchMonitor] 互斥体被占用，但 pid 文件里没有可用的 PID"
            "（手工启动 / 记录坏了）→ 等它放开互斥体…")
        deadline = time.time() + max(1.0, timeout)
        while time.time() < deadline:
            if _try_take(1.0):
                _write_own_pid(pid_file)
                return True, "本进程是唯一实例（上一个实例刚好退出）"
        log("[AchMonitor] 等不到互斥体（认不出持有者）→ 本次直接退出，避免两个实例并存")
        return False, "已有实例且拿不到它的 PID"
    log(f"[AchMonitor] 检测到已有监测实例在跑（PID {other}）→ 按“新的接管”策略收掉它")
    if not _terminate_pid(other, log):
        log("[AchMonitor] 收不掉旧实例 → 本次直接退出（避免两个实例并存）")
        return False, f"无法收掉旧实例 PID {other}"
    deadline = time.time() + max(1.0, timeout)
    while time.time() < deadline:
        if _try_take(1.0):
            _write_own_pid(pid_file)
            return True, f"已接管（收掉旧实例 PID {other}）"
    log(f"[AchMonitor] 旧实例 PID {other} 没收干净（{int(timeout)}s 内没放开互斥体）"
        "→ 本次直接退出")
    return False, f"旧实例 PID {other} 未退出"

def _notify_toast(unlocked):
    """内部通知提示。"""
    if not unlocked:
        return
    try:
        from functions.achievement.sound import play_achievement_sound
        play_achievement_sound()
    except Exception:
        pass
    try:
        from functions.achievement.toast import show_toast_async
        for ach in unlocked:
            show_toast_async(ach.name, ach.description,
                             getattr(ach, 'rarity', 'common'),
                             getattr(ach, 'id', '') or '')
    except Exception:
        pass

class LogProcessor:

    """日志Processor类。"""
    def __init__(self, log_callback):
        """初始化对象状态。"""
        self.log_callback = log_callback
        self._battle_end_marker = "StageController:EndStage()"
        self._game_quit_patterns = [
            "Quit Local Save...",
            "[Physics::Module] Cleanup",
            "Input System module state changed to: Shutdown",
            "OnApplicationQuit",
        ]

    @staticmethod
    def _ts() -> str:
        """内部ts相关处理。"""
        return datetime.now().strftime('%H:%M:%S')

    def process_log_line(self, line: str) -> bool:
        """进程日志行相关处理。"""
        s = get_state()
        quit_seen = False

        if "SetLoginInfo : STEAM" in line and not s.steam_logged:
            s.steam_logged = True
            self.log_callback(f"[{self._ts()}] [Login] Steam 登录成功")
            unlocked = check_achievements(self.log_callback)
            if unlocked:
                _report_unlocks(self.log_callback, unlocked)
                _notify_toast(unlocked)

        if "아이템 ID:" in line and "갯수가 0입니다." in line:
            match = re.search(r'아이템 ID:\s*(\d+)', line)
            if match:
                item_id = int(match.group(1))
                if item_id in RARE_ITEM_IDS:
                    record_zero_item(item_id)
                    if item_id in TEN_PULL_IDS:
                        self.log_callback(f"  [Inventory] {RARE_ITEM_IDS[item_id]} = 0 (无此物品)")

        if self._battle_end_marker in line:
            s.battle_count += 1
            self.log_callback(
                f"[{self._ts()}] [Battle] 完成关卡 (总计: {s.battle_count})"
            )
            try:
                from functions.achievement import battle_watch as _bw
                _bw.settle_turn("战斗结束")
                _bw.mark_battle_end()
            except Exception:
                pass
            unlocked = check_achievements(self.log_callback)
            if unlocked:
                _report_unlocks(self.log_callback, unlocked)
                _notify_toast(unlocked)

        if any(p in line for p in self._game_quit_patterns):
            self.log_callback(f"[{self._ts()}] [Exit] 检测到游戏退出信号")
            quit_seen = True

        return quit_seen

class AchievementHook:

    """成就钩子类。"""
    def __init__(self, log_path: str, log_callback):
        """初始化对象状态。"""
        self.log_path = log_path
        self.log_callback = log_callback
        self.log_reader = LogReader(log_path, retries=RETRY_COUNT)
        self.log_processor = LogProcessor(log_callback)
        self.running = True
        self.monitor_thread: threading.Thread | None = None
        self.battle_watch = None

    def start_monitoring(self):
        """启动monitoring。"""
        self._seed_official_achievements()
        self.monitor_thread = threading.Thread(
            target=self._monitor_logs,
            daemon=False,
        )
        self.monitor_thread.start()
        self.battle_watch = None
        try:
            from functions.achievement import battle_watch as bw
            self.battle_watch = bw.start_battle_watch(self.log_callback)
        except Exception as exc:  # noqa: BLE001
            self.log_callback(f"[AchMonitor] 战斗事件观测不可用（仅日志成就生效）: {exc}")

    def _prepare_tail(self):
        """内部准备tail。"""
        log_path = self.log_path
        try:
            base_size = os.path.getsize(log_path)
        except OSError:
            base_size = 0
        self.log_reader.sync_to_end()
        self.log_callback(f"[AchMonitor] 已同步日志偏移 ({base_size} B), 开始实时监控")

    def _monitor_logs(self):
        """内部monitorlogs相关处理。"""
        self._prepare_tail()

        while self.running:
            try:
                new_lines = self.log_reader.read_new_lines()
                if new_lines:
                    for line in new_lines:
                        quit_seen = self.log_processor.process_log_line(line)
                        if quit_seen:
                            self.log_callback("[AchMonitor] 检测到游戏退出信号, 结束监控")
                            self.running = False
                            break

                if self.running:
                    zero_ids = poll_inventory_window()
                    if zero_ids is not None:
                        self._settle_inventory_browse(zero_ids)
                    self._check_memory_achievements()
                    self._check_battle_achievements()
                    _report_unlocks(self.log_callback,
                                    [a for a in achievements if a.unlocked])

                time.sleep(CHECK_INTERVAL)
            except Exception as e:
                self.log_callback(f"[AchievementHook] 监控错误: {e}")
                time.sleep(1)

    def _seed_official_achievements(self):
        """初始化时读取一次官方脑啡肽与章节进度，补齐两个线上成就。"""
        try:
            from functions.achievement.official_seed import seed_official_achievements
            unlocked = seed_official_achievements()
        except Exception as exc:  # noqa: BLE001
            self.log_callback(
                "[Achievement] 官方数据初始化失败（不影响其它成就）: "
                f"{type(exc).__name__}: {exc}")
            return
        if not unlocked:
            return
        self.log_callback(
            "[Achievement] 初始化读取官方数据，解锁: "
            + "、".join(str(getattr(a, "name", "")) for a in unlocked))
        _report_unlocks(self.log_callback, unlocked)
        _notify_toast(unlocked)

    def _check_memory_achievements(self):
        """内部检查内存achievements。"""
        unlocked = []
        for ach in achievements:
            if ach.unlocked or not getattr(ach, "memory_driven", False):
                continue
            try:
                if ach.check():  # type: ignore[attr-defined]
                    unlocked.append(ach)
            except Exception:
                pass
        if unlocked:
            _report_unlocks(self.log_callback, unlocked)
            _notify_toast(unlocked)

    def _check_battle_achievements(self):
        """内部检查战斗achievements。"""
        unlocked = []
        for ach in achievements:
            if ach.unlocked or not getattr(ach, "battle_driven", False):
                continue
            if getattr(ach, "wip", False):
                continue
            try:
                if ach.check():  # type: ignore[attr-defined]
                    unlocked.append(ach)
            except Exception:
                pass
        if unlocked:
            _report_unlocks(self.log_callback, unlocked)
            _notify_toast(unlocked)

    def _settle_inventory_browse(self, zero_ids: set[int]):
        """内部settleinventorybrowse相关处理。"""
        try:
            newly = detect_owned_items(zero_ids)
            register_inventory_open()
            if newly:
                for item_id, item_name in newly:
                    self.log_callback(f"  [Item] {item_name} (ID:{item_id})")
            unlocked = check_achievements(self.log_callback)
            if unlocked:
                _report_unlocks(self.log_callback, unlocked, "==== 成就解锁 ====")
                _notify_toast(unlocked)
        except Exception as e:
            self.log_callback(f"[AchievementHook] 浏览结算错误: {e}")

    def stop_monitoring(self):
        """停止monitoring。"""
        self.running = False
        if self.monitor_thread:
            self.monitor_thread.join(timeout=5)
        try:
            from functions.achievement import battle_watch as bw
            bw.stop_battle_watch()
        except Exception:
            pass

    def get_status(self) -> dict:
        """获取状态。"""
        s = get_state()
        return {
            "running": self.running,
            "log_path": self.log_path,
            "achievements_total": len(achievements),
            "achievements_unlocked": sum(1 for a in achievements if a.unlocked),
            "battle_count": s.battle_count,
            "owned_items_count": len(s.owned_items),
            "steam_logged": s.steam_logged,
            "death_detected": s.death_detected,
        }

def _hook_boot_path() -> str:
    """内部钩子boot路径相关处理。"""
    base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(base, "cache", "achievement", "hook_boot.log")

def _boot(message: str) -> None:
    """内部boot相关处理。"""
    line = f"[{time.strftime('%H:%M:%S')}] pid={os.getpid()} {message}"
    try:
        path = _hook_boot_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "a", encoding="utf-8", errors="replace") as fh:
            fh.write(line + "\n")
    except OSError:
        pass
    if log_sink.write(f"pid={os.getpid()} {message}", "AchLog"):
        return
    try:
        print(line, file=sys.stderr, flush=True)
    except Exception:  # noqa: BLE001
        pass

def _install_child_diagnostics() -> None:
    """内部安装childdiagnostics。"""
    import threading as _threading
    import traceback as _tb

    # 异常钩子必须独立于 faulthandler 安装：后者失败（例如 fatal 日志被占用）
    # 时也要把未捕获异常写进 hook_boot.log，而不是只往已断开的 stderr 打。
    def _dump_hook(exc_type, exc, tb):
        """内部转储钩子相关处理。"""
        try:
            _boot("未捕获异常:\n" + "".join(
                _tb.format_exception(exc_type, exc, tb)))
        except Exception:  # noqa: BLE001
            pass

    def _thread_hook(args):
        """内部线程钩子相关处理。"""
        try:
            _boot(f"线程 {getattr(args.thread, 'name', '?')} 未捕获异常:\n"
                  + "".join(_tb.format_exception(args.exc_type, args.exc_value,
                                                 args.exc_traceback)))
        except Exception:  # noqa: BLE001
            pass

    try:
        sys.excepthook = _dump_hook
        _threading.excepthook = _thread_hook
    except Exception as exc:  # noqa: BLE001
        _boot(f"异常钩子安装失败: {type(exc).__name__}: {exc}")
    try:
        import faulthandler
        path = os.path.join(os.path.dirname(_hook_boot_path()), "hook_fatal.log")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _fatal_fh = open(path, "a", encoding="utf-8", errors="replace")
        faulthandler.enable(file=_fatal_fh, all_threads=True)
        globals()["_fatal_handle"] = _fatal_fh
    except Exception as exc:  # noqa: BLE001
        _boot(f"崩溃转储初始化失败: {type(exc).__name__}: {exc}")
    try:
        _boot(f"启动成就子进程 argv={sys.argv!r} exe={sys.executable}")
    except Exception:  # noqa: BLE001
        pass

_hook_instance: AchievementHook | None = None

def run_achievement_hook(debug = False):
    """执行成就钩子。"""
    global _hook_instance
    _install_child_diagnostics()
    _boot("进入成就监测主流程")

    parser = argparse.ArgumentParser(description="Limbus Company 成就追踪器")
    parser.add_argument(
        "--log",
        default=LOG_FILE,
        help=f"游戏日志文件路径 (默认: {LOG_FILE})",
    )
    parser.add_argument(
        "--output",
        default=None,
        help="成就日志输出文件路径 (stdout 默认)",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=CHECK_INTERVAL,
        help=f"检查间隔秒数 (默认: {CHECK_INTERVAL})",
    )
    args, _ = parser.parse_known_args()

    pid_file = _default_pid_file()
    sole, sole_note = _acquire_single_instance(pid_file, on_log=_boot)
    _boot(f"单实例检查：{sole_note}")
    if not sole:
        raise SystemExit(0)
    if args.output:
        import atexit as _atexit
        already_truncated = bool(os.environ.get("FAUST_ACH_TRUNCATED"))
        sink = _LogSink(args.output, truncate=not already_truncated)

        def _write(msg: str, area: str | None = None):
            """内部写入相关操作。"""
            sink.write_line(msg, area)

        log_callback = _write
        log_sink.install(_write)
        log_callback(f"[AchMonitor] 单实例：{sole_note}")

        def _cleanup():
            """内部清理相关操作。"""
            log_sink.clear()
            sink.close()
        _atexit.register(_cleanup)
        _boot(f"成就日志 sink 就绪: {args.output}（已独占）")
    else:
        log_callback = _write_console
        _boot("未指定 --output，日志走 stdout")

    if not os.path.isabs(args.log):
        log_path = game_log_path(args.log)
    else:
        log_path = args.log

    if not os.path.exists(log_path):
        log_callback(f"[AchMonitor] 等待日志文件: {log_path}")
        for _ in range(300):
            if os.path.exists(log_path):
                break
            time.sleep(0.1)

    from functions.base.logging_tools.terminal_banner import get_banner_with_random_style
    try:
        log_callback(f"{get_banner_with_random_style('Limbus Company')}")
    except Exception as exc:  # noqa: BLE001
        _boot(f"横幅渲染失败（不影响监测）: {type(exc).__name__}: {exc}")
    log_callback(f"监控日志: {log_path}")
    _logged_unlocks.update(
        getattr(a, "id", None) or getattr(a, "name", "") for a in achievements if a.unlocked)
    log_callback("")
    log_callback("开始监控...")
    log_callback("-" * 60)
    log_callback("[AchMonitor] 日志: logs/achievement_hook.log 一份到底"
                 "（成就生命周期 + 子进程 stdout/stderr + 战斗观测事件流）；"
                 "状态 cache/achievement/battle_watch_status.json；"
                 "离线自查 python -m functions.achievement.battle_watch --probe/--status")

    _hook_instance = AchievementHook(log_path, log_callback)
    _boot("AchievementHook 构造完成")
    _hook_instance.start_monitoring()
    _boot("监控线程与战斗观测已启动")

    input_ctrl = None
    try:
        from functions.achievement.input_hook import start_input_monitoring
        input_ctrl = start_input_monitoring()
        log_callback("[AchMonitor] 输入统计已启用 (P键/鼠标点击)")
    except Exception:
        input_ctrl = None
        log_callback("[AchMonitor] 输入统计不可用, 跳过按键/点击成就")

    toast_ctrl = None
    try:
        from functions.achievement.toast import ToastController
        toast_ctrl = ToastController()
    except Exception:
        toast_ctrl = None
        log_callback("[AchMonitor] GUI 弹窗不可用, 仅输出日志")

    poll_stop = threading.Event()

    def _poll_loop():
        """内部pollloop相关处理。"""
        while _hook_instance is not None and _hook_instance.running and not poll_stop.is_set():
            try:
                _check_input_achievements(log_callback)
            except Exception as exc:  # noqa: BLE001
                log_callback(f"[AchMonitor] 成就轮询异常: {type(exc).__name__}: {exc}")
            poll_stop.wait(ACHIEVEMENT_POLL_SEC)

    poll_thread = threading.Thread(target=_poll_loop, name="achievement-poll", daemon=True)
    poll_thread.start()

    try:
        while _hook_instance.running:
            if toast_ctrl is not None:
                if toast_ctrl.has_work():
                    toast_ctrl.pump()
                    time.sleep(1 / 60)
                else:
                    time.sleep(0.05)
            else:
                time.sleep(0.2)
    except KeyboardInterrupt:
        log_callback("\n[AchMonitor] 收到停止信号，正在关闭...")
    finally:
        poll_stop.set()
        if input_ctrl is not None:
            try:
                from functions.achievement.input_hook import stop_input_monitoring
                stop_input_monitoring()
            except Exception:
                pass
        if toast_ctrl is not None:
            try:
                toast_ctrl.destroy()
            except Exception:
                pass
        if _hook_instance:
            _hook_instance.stop_monitoring()
        log_callback("[AchMonitor] 已停止")
        _cleanup_own_pid_file(pid_file)


def run_achievement_keepalive(debug=False):
    """关闭成就观测时，只保活 WarpHook 宿主注入的子进程入口。

    成就监测与 WarpHook 注入曾经绑在一起：设置里关掉「成就监测与战斗观测」
    后，启动器不再拉起子进程，也就没人把 ``warp_host.dll`` 送进游戏，
    所有依赖 ``warp`` 命名空间的插件会一起失效。这个入口复用同一套子进程
    与单实例机制，但只做宿主保活，不读游戏日志、不跑成就判定。

    Args:
        debug: 由 ``--debug`` 透传，保持与其它子进程入口的参数一致。

    Returns:
        None: 进程在游戏退出或注入失败后自然结束。
    """
    del debug  # 保活链路没有额外调试分支，保留参数只为统一入口签名。

    _install_child_diagnostics()
    _boot("进入 WarpHook 保活主流程")

    pid_file = _default_pid_file()
    sole, sole_note = _acquire_single_instance(pid_file, on_log=_boot)
    _boot(f"单实例检查：{sole_note}")
    if not sole:
        raise SystemExit(0)

    from functions.achievement.warp_source import run_host_keepalive

    def log_callback(message: str) -> None:
        """把保活日志写进 stdout，由启动器统一泵进成就日志。

        启动器先退出时 stdout 管道已断，这里必须静默失败，否则收尾日志抛出
        OSError 后又会被下面 except 里的 log_callback 再次抛出，子进程直接带
        着未捕获异常退出。
        """
        _write_console(message)

    try:
        code = run_host_keepalive(log=log_callback)
    except Exception as exc:  # noqa: BLE001 —— 保活失败不能拖垮启动器
        log_callback(
            f"[AchMonitor] WarpHook 保活异常: {type(exc).__name__}: {exc}")
        code = 1
    finally:
        _cleanup_own_pid_file(pid_file)
    raise SystemExit(code)


def _check_input_achievements(log_callback=None):
    """内部检查输入achievements。"""
    try:
        get_state()
        unlocked = check_achievements(log_callback or (lambda m: None))
        if unlocked:
            _report_unlocks(log_callback or (lambda m: None), unlocked)
            _notify_toast(unlocked)
    except Exception:
        pass

def start_achievement_monitoring(log_path: str = LOG_FILE) -> AchievementHook:
    """启动成就monitoring。"""
    global _hook_instance

    def log_callback(msg: str):
        """日志回调相关处理。"""
        print(with_timestamp(msg))

    try:
        from functions.achievement.input_hook import start_input_monitoring
        start_input_monitoring()
    except Exception:
        pass

    _hook_instance = AchievementHook(log_path, log_callback)
    _hook_instance.start_monitoring()
    return _hook_instance

def stop_achievement_monitoring():
    """停止成就monitoring。"""
    global _hook_instance
    if _hook_instance:
        _hook_instance.stop_monitoring()

def get_hook(log_path: str = LOG_FILE) -> AchievementHook | None:
    """获取钩子。"""
    return _hook_instance
