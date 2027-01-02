"""WarpHook 底层：Win32 调用、共享内存、il2cpp 导出名解析、注入。

这里没有任何业务概念 —— 只负责「找到游戏、把 DLL 塞进去、按名字读写那块内存」。
业务语义在 host.py（钩子表）与 game.py（抽卡）里。
"""

import ctypes
import math
import os
import sys
import threading
import time
from ctypes import wintypes

from . import env

WARP_HOOK_VERSION = env.WARP_HOOK_VERSION

GAME_PROCESS = "LimbusCompany.exe"
GAME_DLL_NAME = "GameAssembly.dll"

# 注入时机：等游戏进程出现 / 等 GameAssembly.dll 加载完，各给一个上限
WAIT_GAME_TIMEOUT = 300.0
WAIT_DLL_TIMEOUT = 120.0
POLL_INTERVAL = 0.5

INJECT_DELAY_SETTING = "注入延时(秒)"
DEFAULT_INJECT_DELAY_SECONDS = 3.0
MAX_INJECT_DELAY_SECONDS = 300.0

# ========== Win32 基础 ==========

_LPVOID = ctypes.c_void_p
_HANDLE = _LPVOID
_LPCWSTR = ctypes.c_wchar_p

FILE_MAP_ALL_ACCESS = 0x000F001F
PAGE_READWRITE = 0x04
INVALID_HANDLE_VALUE = _HANDLE(-1).value
PROCESS_ACCESS = 0x0002 | 0x0400 | 0x0008 | 0x0020 | 0x0010
MEM_COMMIT_RESERVE = 0x3000
MEM_RELEASE = 0x8000
TH32CS_SNAPPROCESS = 0x00000002
TH32CS_SNAPMODULE = 0x00000008
TH32CS_SNAPMODULE32 = 0x00000010

# 每个插件各自 new 一个 CDLL 实例。绝不能用 ctypes.windll.kernel32：
# 那是 ctypes 内部共享的全局实例，argtypes 挂在函数对象上，两个插件各自定义
# 同名结构体（PROCESSENTRY32W）时会互相覆盖，表现为
# "expected LP_PROCESSENTRY32W instance instead of pointer to PROCESSENTRY32W"。
_kernel32 = ctypes.WinDLL("kernel32.dll", use_last_error=True)

_kernel32.CreateFileMappingW.restype = _HANDLE
_kernel32.CreateFileMappingW.argtypes = [_HANDLE, _LPVOID, wintypes.DWORD,
                                         wintypes.DWORD, wintypes.DWORD, _LPCWSTR]
_kernel32.OpenFileMappingW.restype = _HANDLE
_kernel32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, _LPCWSTR]
_kernel32.MapViewOfFile.restype = _LPVOID
_kernel32.MapViewOfFile.argtypes = [_HANDLE, wintypes.DWORD, wintypes.DWORD,
                                    wintypes.DWORD, ctypes.c_size_t]
_kernel32.UnmapViewOfFile.argtypes = [_LPVOID]
_kernel32.CloseHandle.argtypes = [_HANDLE]
_kernel32.OpenProcess.restype = _HANDLE
_kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_kernel32.VirtualAllocEx.restype = _LPVOID
_kernel32.VirtualAllocEx.argtypes = [_HANDLE, _LPVOID, ctypes.c_size_t,
                                     wintypes.DWORD, wintypes.DWORD]
_kernel32.VirtualFreeEx.argtypes = [_HANDLE, _LPVOID, ctypes.c_size_t, wintypes.DWORD]
_kernel32.WriteProcessMemory.argtypes = [_HANDLE, _LPVOID, _LPVOID,
                                         ctypes.c_size_t, ctypes.POINTER(ctypes.c_size_t)]
_kernel32.CreateRemoteThread.restype = _HANDLE
_kernel32.CreateRemoteThread.argtypes = [_HANDLE, _LPVOID, ctypes.c_size_t, _LPVOID,
                                         _LPVOID, wintypes.DWORD, _LPVOID]
_kernel32.WaitForSingleObject.argtypes = [_HANDLE, wintypes.DWORD]
_kernel32.GetExitCodeThread.argtypes = [_HANDLE, ctypes.POINTER(wintypes.DWORD)]
_kernel32.GetModuleHandleW.restype = _HANDLE
_kernel32.GetModuleHandleW.argtypes = [_LPCWSTR]
_kernel32.GetProcAddress.restype = _LPVOID
_kernel32.GetProcAddress.argtypes = [_HANDLE, ctypes.c_char_p]
_kernel32.CreateToolhelp32Snapshot.restype = _HANDLE
_kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", ctypes.c_wchar * 260),
    ]


class MODULEENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("th32ModuleID", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("GlblcntUsage", wintypes.DWORD),
        ("ProccntUsage", wintypes.DWORD),
        ("modBaseAddr", ctypes.POINTER(ctypes.c_byte)),
        ("modBaseSize", wintypes.DWORD),
        ("hModule", wintypes.HMODULE),
        ("szModule", ctypes.c_wchar * 256),
        ("szExePath", ctypes.c_wchar * 260),
    ]


# 快照句柄是 64 位的，必须显式声明 argtypes，否则 ctypes 按 int(32 位) 传参会
# 抛 OverflowError: int too long to convert。
_kernel32.Process32FirstW.argtypes = [_HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
_kernel32.Process32NextW.argtypes = [_HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
_kernel32.Module32FirstW.argtypes = [_HANDLE, ctypes.POINTER(MODULEENTRY32W)]
_kernel32.Module32NextW.argtypes = [_HANDLE, ctypes.POINTER(MODULEENTRY32W)]


def _valid_snapshot(handle):
    """CreateToolhelp32Snapshot 失败时返回 INVALID_HANDLE_VALUE（按 64 位无符号比较）。"""
    return bool(handle) and (handle & 0xFFFFFFFFFFFFFFFF) != 0xFFFFFFFFFFFFFFFF


_LOGGER = None
_LOG_LOCK = threading.Lock()
_LOG_FAILURE_REPORTED = False


def _start_block(logger):
    """Write one process marker, including when the package is reloaded."""
    import time
    from . import env as _env
    pid = os.getpid()
    marked = getattr(logger, '_warphook_marked_pid', None)
    if marked == pid:
        return
    stamp = time.strftime('%Y-%m-%d %H:%M:%S')
    logger.info("==== WarpHook %s pid=%d 启动于 %s ====",
                getattr(_env, 'WARP_HOOK_VERSION', '?'), pid, stamp)
    logger._warphook_marked_pid = pid


def is_debug_enabled():
    """读取插件设置，默认关闭；设置失效不影响业务线程。"""
    try:
        from . import env
        manager = env.ADDON_MANAGER
        info = manager.get_addon_info(env.ADDON_NAME or 'WarpHook') if manager else None
        return (info or {}).get('settings', {}).get('调试模式', False) is True
    except Exception:
        return False


def injection_delay_seconds():
    """读取实际 DLL 注入前的等待秒数；缺失或非法时回到默认 3 秒。"""
    try:
        from . import env
        manager = env.ADDON_MANAGER
        info = manager.get_addon_info(env.ADDON_NAME or 'WarpHook') if manager else None
        raw = (info or {}).get('settings', {}).get(INJECT_DELAY_SETTING)
        if raw is None or isinstance(raw, bool):
            return DEFAULT_INJECT_DELAY_SECONDS
        value = float(raw)
        if not math.isfinite(value) or not 0.0 <= value <= MAX_INJECT_DELAY_SECONDS:
            return DEFAULT_INJECT_DELAY_SECONDS
        return value
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_INJECT_DELAY_SECONDS
    except Exception:
        return DEFAULT_INJECT_DELAY_SECONDS


def wait_for_injection_delay(stop_event=None, on_wait=None):
    """等待注入延时；返回 ``False`` 表示等待期间被停止事件取消。"""
    delay = injection_delay_seconds()
    if delay <= 0.0:
        return True
    if on_wait is not None:
        try:
            on_wait(delay)
        except Exception:  # noqa: BLE001 - 日志回调不能阻止注入流程
            pass
    if stop_event is not None:
        return not stop_event.wait(delay)
    time.sleep(delay)
    return True


class _ShareDeleteFileHandler(__import__("logging").Handler):
    """Windows log handler whose file can be deleted while the process runs."""

    def __init__(self, path):
        import logging
        super().__init__()
        self.path = str(path)
        self._handle = None
        self._write = None
        self._open()

    def _open(self):
        if os.name != "nt":
            import logging
            self._fallback = logging.FileHandler(self.path, mode="w", encoding="utf-8")
            return
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.argtypes = [
            ctypes.c_wchar_p, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        kernel32.CreateFileW.restype = wintypes.HANDLE
        handle = kernel32.CreateFileW(
            self.path, 0x00000004, 0x00000001 | 0x00000002 | 0x00000004,
            None, 2, 0x00000080, None,
        )
        if handle in (None, wintypes.HANDLE(-1).value):
            raise OSError(ctypes.get_last_error(), "CreateFileW warp.log")
        self._handle = handle
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        self._close = kernel32.CloseHandle
        self._write = kernel32.WriteFile
        self._write.argtypes = [
            wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
        ]
        self._write.restype = wintypes.BOOL

    def emit(self, record):
        try:
            text = self.format(record) + "\r\n"
            if os.name != "nt":
                self._fallback.emit(record)
                return
            data = text.encode("utf-8")
            written = wintypes.DWORD()
            if not self._write(self._handle, data, len(data), ctypes.byref(written), None):
                raise OSError(ctypes.get_last_error(), "WriteFile warp.log")
        except Exception:
            self.handleError(record)

    def close(self):
        try:
            if os.name == "nt" and self._handle:
                self._close(self._handle)
                self._handle = None
            elif os.name != "nt" and getattr(self, "_fallback", None):
                self._fallback.close()
        finally:
            super().close()


def debug_log(message, prefix="[WarpHook]", tag="debug"):
    if is_debug_enabled():
        log(message, prefix=prefix, tag=tag, important=True)


def plugin_log(message, prefix="[WarpHook]", tag="plugin"):
    """插件通过 ``warp.log.write`` 主动写的日志：正常模式也保留。"""
    log(message, prefix=prefix, tag=tag, important=True)


def log(message, prefix="[WarpHook]", tag="host", important=False):
    """即时输出并保存到统一日志 ``warp.log``（时间、PID、线程、类型、插件前缀）。

    ``important=False`` 的日志只在设置里打开「调试模式」后输出；正常模式只
    保留注入成功/失败这类必要提示，以及插件通过 Host/Runtime/Service 主动
    发出的日志（这些调用会传 ``important=True``）。

    WarpHook 的落盘日志只有 ``addons/WarpHook/warp.log`` 这一个文件，按
    **进程**分块：每次启动器/进程首次写日志时清空重建，之后只追加。块首的
    ``==== ... ====`` 行就是这个进程的边界（单独运行脚本更明显）。

    Args:
        message: 日志正文。
        prefix: 插件名前缀，控制台与文件里都保留。
        tag: 日志类型，``event`` / ``host`` 之外也可以是插件名。
        important: True 表示不受「调试模式」限制，始终输出。
    """
    if not important and not is_debug_enabled():
        return
    global _LOGGER, _LOG_FAILURE_REPORTED
    line = f"{prefix} {message}"
    try:
        print(line, flush=True)
    except (OSError, ValueError):
        pass  # 无控制台的发行版仍需继续写文件
    try:
        if _LOGGER is None:
            import logging
            with _LOG_LOCK:
                if _LOGGER is None:
                    logger = logging.getLogger('warphook.runtime')
                    logger.setLevel(logging.INFO)
                    logger.propagate = False
                    if not logger.handlers:
                        path = os.path.join(os.path.dirname(os.path.dirname(__file__)),
                                            'warp.log')
                        # 不轮转：同一个进程只覆盖一次，之后一律追加。
                        handler = _ShareDeleteFileHandler(path)
                        handler.setFormatter(logging.Formatter(
                            '%(asctime)s.%(msecs)03d pid=%(process)d '
                            'thread=%(threadName)s %(message)s',
                            datefmt='%Y-%m-%d %H:%M:%S'))
                        logger.addHandler(handler)
                    _LOGGER = logger
            _start_block(_LOGGER)
        _LOGGER.info("[%s] %s", tag, line)
    except Exception as exc:  # 日志设施失效不能终止插件，但要明确报告一次
        if not _LOG_FAILURE_REPORTED:
            _LOG_FAILURE_REPORTED = True
            try:
                print(f'[WarpHook] 运行日志写入失败：{exc!r}', file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass


def _win_error(stage, pid):
    code = ctypes.get_last_error()
    return f'{stage} 失败 PID={pid} winerror={code}: {ctypes.FormatError(code).strip()}'


# ========== warp.inject：进程与注入 ==========


def find_game_pid(process=GAME_PROCESS):
    """按进程名找游戏 PID；找不到返回 ``None``。

    Args:
        process: 可执行文件名，默认 ``LimbusCompany.exe``。
    """
    snapshot = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not _valid_snapshot(snapshot):
        return None
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not _kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return None
        target = str(process).lower()
        while True:
            if str(entry.szExeFile).lower() == target:
                return int(entry.th32ProcessID)
            if not _kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        _kernel32.CloseHandle(snapshot)
    return None


def has_gameassembly(pid, module=GAME_DLL_NAME):
    """检查目标进程里 ``GameAssembly.dll`` 是否已加载。

    注入必须等它加载完，否则 DLL 里 ``il2cpp_*`` 取不到任何东西。
    """
    snapshot = _kernel32.CreateToolhelp32Snapshot(
        TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, pid)
    if not _valid_snapshot(snapshot):
        return False
    try:
        entry = MODULEENTRY32W()
        entry.dwSize = ctypes.sizeof(MODULEENTRY32W)
        if not _kernel32.Module32FirstW(snapshot, ctypes.byref(entry)):
            return False
        target = str(module).lower()
        while True:
            if str(entry.szModule).lower() == target:
                return True
            if not _kernel32.Module32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        _kernel32.CloseHandle(snapshot)
    return False


def loaded_modules(pid):
    """列出目标进程已加载的模块文件名。

    用于注入前判断游戏里是不是已经有旧版 WarpHook。同名 DLL 再次
    ``LoadLibrary`` 不会重新读文件，只会增加引用计数；必须按模块名
    分辨当前进程实际跑的是哪一份。

    Args:
        pid: 目标进程 PID。

    Returns:
        模块文件名列表（含扩展名）；进程不存在或快照失败时返回空列表。
    """
    snapshot = _kernel32.CreateToolhelp32Snapshot(
        TH32CS_SNAPMODULE | TH32CS_SNAPMODULE32, pid)
    if not _valid_snapshot(snapshot):
        return []
    names = []
    try:
        entry = MODULEENTRY32W()
        entry.dwSize = ctypes.sizeof(MODULEENTRY32W)
        if not _kernel32.Module32FirstW(snapshot, ctypes.byref(entry)):
            return []
        while True:
            names.append(str(entry.szModule))
            if not _kernel32.Module32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        _kernel32.CloseHandle(snapshot)
    return names


def wait_for_game(timeout=WAIT_GAME_TIMEOUT, stop_event=None, process=GAME_PROCESS):
    """等游戏进程出现，返回 PID 或 ``None``（超时/被取消）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return None
        pid = find_game_pid(process)
        if pid is not None:
            return pid
        if stop_event is not None:
            stop_event.wait(POLL_INTERVAL)
        else:
            time.sleep(POLL_INTERVAL)
    return None


def wait_for_gameassembly(pid, timeout=WAIT_DLL_TIMEOUT, stop_event=None,
                          module=GAME_DLL_NAME):
    """等目标进程把 ``GameAssembly.dll`` 加载完，返回是否等到。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if stop_event is not None and stop_event.is_set():
            return False
        if has_gameassembly(pid, module):
            return True
        if stop_event is not None:
            stop_event.wait(POLL_INTERVAL)
        else:
            time.sleep(POLL_INTERVAL)
    return False


def inject_dll(pid, dll_path):
    """把 DLL 注入到 pid（CreateRemoteThread + LoadLibraryW）。

    Args:
        pid: 目标进程 ID。
        dll_path: DLL 的**绝对路径**（相对路径在目标进程里会被解释成对方的工作
            目录，几乎必然加载失败）。

    Returns:
        ``(ok, message)``。常见失败原因：启动器权限不足、杀毒软件拦截。
    """
    dll_path = os.path.abspath(dll_path)
    if not os.path.isfile(dll_path):
        return False, f"找不到 {dll_path}"

    started = time.monotonic()
    proc = _kernel32.OpenProcess(PROCESS_ACCESS, False, pid)
    if not proc:
        return False, _win_error('OpenProcess（检查权限和进程是否仍存活）', pid)

    remote = None
    may_free = True
    try:
        # 按 UTF-16 字节计数，兼容路径中的非 BMP 字符。
        path_bytes = dll_path.encode('utf-16-le') + b'\0\0'
        path_w = ctypes.create_string_buffer(path_bytes)
        size = len(path_bytes)
        remote = _kernel32.VirtualAllocEx(proc, None, size,
                                          MEM_COMMIT_RESERVE, PAGE_READWRITE)
        if not remote:
            return False, _win_error('VirtualAllocEx', pid)

        written = ctypes.c_size_t()
        if not _kernel32.WriteProcessMemory(proc, remote, path_w, size,
                                            ctypes.byref(written)):
            return False, _win_error('WriteProcessMemory', pid)
        if written.value != size:
            return False, f'WriteProcessMemory 不完整 PID={pid} bytes={written.value}/{size}'

        kernel32 = _kernel32.GetModuleHandleW("kernel32.dll")
        load_library = _kernel32.GetProcAddress(kernel32, b"LoadLibraryW")
        if not load_library:
            return False, _win_error('GetProcAddress(LoadLibraryW)', pid)

        thread = _kernel32.CreateRemoteThread(proc, None, 0, load_library,
                                              remote, 0, None)
        if not thread:
            return False, _win_error('CreateRemoteThread', pid)
        may_free = False
        code = wintypes.DWORD()
        try:
            result = _kernel32.WaitForSingleObject(thread, 10000)
            if result != 0:  # WAIT_OBJECT_0 才能读取退出码和释放路径
                detail = ('等待 LoadLibraryW 超时（10 秒）' if result == 258
                          else _win_error(f'WaitForSingleObject result={result:#x}', pid))
                return False, (f'{detail} PID={pid} DLL={dll_path}；加载结果未知，'
                               '远端路径保留至进程退出，避免加载线程访问已释放内存')
            may_free = True
            if not _kernel32.GetExitCodeThread(thread, ctypes.byref(code)):
                return False, _win_error('GetExitCodeThread', pid)
        finally:
            _kernel32.CloseHandle(thread)

        if not code.value:
            return False, f'DLL 加载失败 PID={pid} exit_code=0 DLL={dll_path}（检查依赖 DLL）'
        return True, (f'LoadLibraryW 已完成 PID={pid} DLL={dll_path} '
                      f'exit_code={code.value:#x} elapsed={time.monotonic() - started:.3f}s；'
                      '仍需检查宿主挂钩状态')
    finally:
        if remote and may_free:
            _kernel32.VirtualFreeEx(proc, remote, 0, MEM_RELEASE)
        _kernel32.CloseHandle(proc)


# ========== warp.shm：共享内存 ==========


class SharedMap:
    """一块共享内存的句柄。

    DLL 侧按同样的名字 ``MapViewOfFile`` 打开，把这块内存 cast 成自己的配置
    结构体，就得到了一个跨进程的双向通道：Python 写配置/台词/导出名表，DLL
    读；DLL 写状态/计数/错误码，Python 读。

    典型用法::

        block = WARP.shm.open("Local\\\\My_Plugin", 1024, MyConfig)
        block.cfg.enabled = 1
        block.write_text(MyConfig, "popup_text", "你好", 256)
        block.write_table(368, IL2CPP_EXPORTS, 64)

    Attributes:
        name: 共享内存名字（``Local\\`` 前缀只在本会话内可见，够用）。
        size: 字节数。
        cfg: 映射后按 ``struct_cls`` 解释出来的结构体实例。
    """

    __slots__ = ('name', 'size', 'struct_cls', '_handle', '_view', '_cfg')

    def __init__(self, name, size, struct_cls, handle, view, cfg):
        self.name = name
        self.size = size
        self.struct_cls = struct_cls
        self._handle = handle
        self._view = view
        self._cfg = cfg

    @property
    def alive(self):
        """映射是否仍然有效：卸载流程关闭句柄后不能再解引用 ``cfg``。"""
        return bool(self._cfg is not None and self._view and self._handle)

    @property
    def cfg(self):
        """映射结构体；已关闭时抛可捕获异常，避免访问已解除映射的地址触发进程级 AV。"""
        if not self.alive:
            raise RuntimeError(f"共享内存映射已关闭：{self.name}")
        return self._cfg

    @property
    def address(self):
        """共享内存起始地址（``ctypes.addressof(cfg)``）。"""
        return ctypes.addressof(self.cfg)

    def write_text(self, field, value, size):
        """把 UTF-8 文本写进结构体里定长的 ``c_char * N`` 字段。

        ctypes 读取结构体内的 ``c_char * N`` 字段会直接返回 bytes（不可赋值），
        所以这里按字段偏移往裸内存写：先清零，再 memmove，尾部天然留一个 0。
        超长文案截断到 ``size - 1`` 字节，不会抛异常。
        """
        raw = str(value).encode('utf-8')[:size - 1]
        base = ctypes.addressof(self.cfg) + getattr(self.struct_cls, field).offset
        ctypes.memset(base, 0, size)
        if raw:
            ctypes.memmove(base, raw, len(raw))

    def write_table(self, offset, names, name_max=64):
        """把一串名字（通常是混淆导出名）写进结构体后面的定长槽位。

        Args:
            offset: 相对共享内存起始地址的字节偏移。
            names: 名字序列，空串表示该项跳过（清零即可）。
            name_max: 每个槽位宽度。

        Returns:
            实际写入的非空项数。
        """
        base = ctypes.addressof(self.cfg) + offset
        written = 0
        for index, name in enumerate(names):
            raw = str(name or "").encode("ascii", "ignore")[:name_max - 1]
            slot = base + index * name_max
            ctypes.memset(slot, 0, name_max)
            if raw:
                ctypes.memmove(slot, raw, len(raw))
                written += 1
        return written

    def read_table(self, offset, count, name_max=64):
        """读回槽位里非空的项数（用来确认 DLL 侧拿到了多少项）。"""
        base = ctypes.addressof(self.cfg) + offset
        mapped = 0
        for index in range(count):
            raw = ctypes.string_at(base + index * name_max, name_max)
            if raw.split(b'\0', 1)[0]:
                mapped += 1
        return mapped

    def read_text(self, field, size):
        """读回结构体里的定长文本字段。"""
        base = ctypes.addressof(self.cfg) + getattr(self.struct_cls, field).offset
        raw = ctypes.string_at(base, size)
        return raw.split(b'\0', 1)[0].decode('utf-8', 'replace')

    def close(self):
        """解除映射并关句柄；失败时保留尚未关闭的句柄供重试。"""
        if self._view:
            if not _kernel32.UnmapViewOfFile(self._view):
                error = ctypes.get_last_error()
                raise OSError(error, f"UnmapViewOfFile failed for {self.name}")
            self._view = None
        if self._handle:
            if not _kernel32.CloseHandle(self._handle):
                error = ctypes.get_last_error()
                raise OSError(error, f"CloseHandle failed for {self.name}")
            self._handle = None
        self._cfg = None


# 跨模块代次保存句柄，确保新代卸载可关闭旧代映射。
_maps = getattr(env.ADDON_MANAGER, '_warphook_maps', None) if env.ADDON_MANAGER is not None else None
if _maps is None:
    _maps = {}
    if env.ADDON_MANAGER is not None:
        try:
            setattr(env.ADDON_MANAGER, '_warphook_maps', _maps)
        except Exception:  # noqa: BLE001
            pass

# 同一块映射的问题每个进程只提示一次：宿主不在 / 旧进程没退时，插件的重试
# 循环每秒来一次，刷屏会把真正有用的日志顶掉。
_map_warned = {}


def _warn_once(name, message):
    """同一块共享内存的故障信息只打一次。"""
    if _map_warned.get(name):
        return
    _map_warned[name] = True
    log(message, "[WarpHook.shm]")


class _MEMORY_BASIC_INFORMATION(ctypes.Structure):
    """``VirtualQuery`` 的返回值形状（只用到 RegionSize）。"""

    _fields_ = [
        ("BaseAddress", _LPVOID),
        ("AllocationBase", _LPVOID),
        ("AllocationProtect", wintypes.DWORD),
        ("PartitionId", ctypes.c_uint16),
        ("RegionSize", ctypes.c_size_t),
        ("State", wintypes.DWORD),
        ("Protect", wintypes.DWORD),
        ("Type", wintypes.DWORD),
    ]


def _view_bytes(ptr):
    """映射视图的实际字节数；查不到返回 0。"""
    _kernel32.VirtualQuery.restype = ctypes.c_size_t
    _kernel32.VirtualQuery.argtypes = [
        _LPVOID, ctypes.POINTER(_MEMORY_BASIC_INFORMATION), ctypes.c_size_t]
    info = _MEMORY_BASIC_INFORMATION()
    query = _kernel32.VirtualQuery(ctypes.c_void_p(ptr), ctypes.byref(info),
                                   ctypes.sizeof(info))
    return int(info.RegionSize) if query else 0


def shm_open(name, size, struct_cls, magic_field=None, magic_value=None,
             init=None):
    """建立或打开共享内存，返回 :class:`SharedMap`；失败返回 ``None``。

    Args:
        name: 共享内存名，例如 ``Local\\\\My_Plugin``。
        size: 总字节数（配置结构体 + 各种表）。
        struct_cls: 配置部分的 ctypes 结构体类型。
        magic_field: 可选，结构体里用作「是否已初始化」标记的字段名。
        magic_value: 该标记应有的值；不相等时调用 ``init(cfg)`` 初始化。
        init: 可选的初始化回调。

    Returns:
        :class:`SharedMap` 或 ``None``（建不起来时）。
    """
    cached = _maps.get(name)
    if cached is not None and cached._view and cached._handle:
        return cached
    if cached is not None:
        _maps.pop(name, None)

    handle = _kernel32.OpenFileMappingW(FILE_MAP_ALL_ACCESS, False, name)
    if not handle:
        handle = _kernel32.CreateFileMappingW(
            INVALID_HANDLE_VALUE, None, PAGE_READWRITE, 0, size, name)
    if not handle:
        _warn_once(name, f"创建共享内存失败（错误码 {ctypes.get_last_error()}）")
        return None

    # 整块映射、自己核尺寸：宿主 DLL 要是别的协议版本，它建的那块大小不一样，
    # 直接按 size 映射会失败成一句「映射共享内存失败」，什么都看不出来。
    view = _kernel32.MapViewOfFile(handle, FILE_MAP_ALL_ACCESS, 0, 0, 0)
    if not view:
        _kernel32.CloseHandle(handle)
        _warn_once(name, f"映射共享内存失败（错误码 {ctypes.get_last_error()}）"
                         f"—— 宿主 DLL 是否已在游戏里跑起来？")
        return None
    actual = _view_bytes(view)
    if actual and actual < size:
        _kernel32.UnmapViewOfFile(view)
        _kernel32.CloseHandle(handle)
        _warn_once(name, f"共享内存尺寸不匹配：插件要 {size} 字节，宿主只建了 "
                         f"{actual} 字节 —— 宿主 DLL 与本插件的协议版本不一致"
                         f"（旧游戏进程里跑的还是旧 DLL，重启游戏即可）")
        return None

    cfg = struct_cls.from_address(view)
    if magic_field and magic_value is not None:
        if getattr(cfg, magic_field) != magic_value:
            setattr(cfg, magic_field, magic_value)
            if callable(init):
                try:
                    init(cfg)
                except Exception as exc:  # noqa: BLE001 - 初始化失败也要把句柄交出去
                    log(f"共享内存初始化回调失败: {exc}", "[WarpHook.shm]")

    block = SharedMap(name, size, struct_cls, handle, view, cfg)
    _maps[name] = block
    return block


# ========== warp.il2cpp：混淆导出名解析 ==========


_export_cache = None
_export_cache_identity = None
_export_retry_at = 0.0
_export_refresh_generation = 0
_export_lock = threading.Lock()
_export_log_lock = threading.Lock()
_export_log_times = {}
_EXPORT_RETRY_SECONDS = 3.0
_EXPORT_LOG_SECONDS = 30.0


def _exports_identity():
    """只读取配置和 stat，不探测或扫描其他游戏目录。"""
    from functions.base.config.settings_manager import get_settings_manager

    configured = str(get_settings_manager().get_setting("game_path") or "")
    directory = os.path.abspath(configured) if configured else ""
    table = names_table()
    table = os.path.abspath(table) if table else ""
    identity = [os.path.normcase(directory), os.path.normcase(table)]
    paths = [os.path.join(directory, filename) if directory else ""
             for filename in ("GameAssembly.dll", "UnityPlayer.dll")]
    for path in (*paths, table):
        try:
            stat = os.stat(path) if path else None
        except OSError:
            stat = None
        identity.append(None if stat is None else (
            stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns))
    return directory, tuple(identity)


def _exports_log(message, kind="resolve"):
    """同一身份的重复失败/缺项只定期提示，避免轮询刷屏。"""
    now = time.monotonic()
    key = (_export_cache_identity, kind)
    with _export_log_lock:
        previous = _export_log_times.get(key)
        if previous is not None and now - previous < _EXPORT_LOG_SECONDS:
            return
        for old in list(_export_log_times):
            if old[0] != key[0]:
                del _export_log_times[old]
        _export_log_times[key] = now
    log(message, "[WarpHook.il2cpp]")


def _addon_root():
    """插件根目录（含 ``addon_info.json`` 的那层）。

    拆包之后 ``__file__`` 在 ``warphook/`` 子目录里，直接 ``dirname`` 会指到子包，
    所以统一往上找到 ``addon_info.json`` 为止 —— 宿主 DLL、基准名字表这些跟着
    插件走的资源都在那一层。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    parent = here
    for _ in range(4):
        if os.path.isfile(os.path.join(parent, "addon_info.json")):
            return parent
        parent = os.path.dirname(parent)
    return os.path.dirname(here)


def names_table():
    """返回 WarpHook 自带的那份 il2cpp 基准名字表路径。

    表放在插件根目录（``il2cpp-api-names.txt``），因此 WarpHook 完全自包含。
    文件缺失时返回空串，交给 :func:`functions.base.runtime.il2cpp_exports.resolve`
    用它自己的默认来源（新版启动器内置了同一张表）。
    """
    path = os.path.join(_addon_root(), "il2cpp-api-names.txt")
    return path if os.path.isfile(path) else ""


def resolve_exports(refresh=False):
    """取 ``{il2cpp 标准名: 混淆导出名}``，失败返回空字典。

    当前版本的 GameAssembly.dll 把 ``il2cpp_*`` 导出改名成了随机串，DLL 里按
    标准名 GetProcAddress 会全部落空。启动器的
    :mod:`functions.base.runtime.il2cpp_exports` 能算出并持久化这份映射。这里按配置路径、
    两个 DLL 及基准表路径/stat 身份复用成功映射；失败短暂退避后自动重试，
    路径或文件变化会立即使进程缓存失效。

    Args:
        refresh: 忽略缓存重新计算。

    Returns:
        映射字典；算不出来时是空字典（DLL 会退回按标准名取，老版本游戏仍可用）。
    """
    global _export_cache, _export_cache_identity, _export_retry_at, _export_refresh_generation
    generation = _export_refresh_generation
    with _export_lock:
        try:
            directory, identity = _exports_identity()
        except Exception as exc:  # 配置暂不可读时不能沿用旧游戏的映射
            _export_cache = None
            _export_cache_identity = None
            _export_retry_at = 0.0
            _exports_log(f"读取 il2cpp 游戏路径失败：{exc}")
            return {}
        if identity != _export_cache_identity:
            _export_cache = None
            _export_cache_identity = identity
            _export_retry_at = 0.0
        # 等待同一轮解析的并发 refresh 共享结果；随后显式 refresh 仍会重算。
        reuse = not refresh or generation != _export_refresh_generation
        if reuse:
            if _export_cache is not None:
                return dict(_export_cache)
            if time.monotonic() < _export_retry_at:
                return {}
        _export_cache = None
        try:
            from functions.base.runtime import il2cpp_exports as ix

            if not directory:
                # 首次运行还没设置游戏路径，属于正常状态，不算错误；
                # 配好路径后 identity 变化，这里会自然重试。
                return {}
            result = ix.resolve(directory, refresh=refresh, names_path=names_table())
            # 扫描期间更新/切换文件时，旧结果不可绑定到新身份。
            if _exports_identity()[1] != identity:
                _export_cache_identity = None
                _export_retry_at = 0.0
                _exports_log("il2cpp 解析期间游戏路径、DLL 或基准表已变化，将在下次调用重试")
                return {}
            mapping = dict(result.get("mapping") or {})
            if result.get("ok") and mapping:
                _export_cache = mapping
                _export_retry_at = 0.0
            else:
                _export_retry_at = time.monotonic() + _EXPORT_RETRY_SECONDS
                _exports_log(f"il2cpp 导出映射不可用：{result.get('reason') or '映射为空'}")
        except Exception as exc:  # noqa: BLE001 - 映射失败不影响其他功能
            _export_retry_at = time.monotonic() + _EXPORT_RETRY_SECONDS
            _exports_log(f"读取 il2cpp 导出映射失败：{exc}")
        finally:
            if refresh:
                _export_refresh_generation += 1
        return dict(_export_cache or {})


def export_mapped(names, block, offset, count=None, name_max=64):
    """读回共享内存里已写入的导出名项数，方便插件显示「8/8 已映射」。"""
    if block is None:
        return 0
    return block.read_table(offset, count if count is not None else len(names),
                            name_max)


def ensure_exports(block, names, offset, name_max=64):
    """把 ``{标准名: 混淆名}`` 按 ``names`` 的固定顺序写进共享内存槽位。

    插件只需要声明「C 侧按什么顺序取这 8 个（或 13 个）导出」，解析与填充由这里
    统一完成 —— 顺序决定了 DLL 拿到的是谁的函数指针，所以不能各自实现一遍。

    Args:
        block: :class:`SharedMap`。
        names: 标准导出名序列，顺序必须与 C 侧 ``kExportNames`` 完全一致。
        offset: 名字表相对共享内存起始地址的偏移（通常是 ``config_size``）。
        name_max: 每个槽位宽度。

    Returns:
        实际写入的非空项数；映射不可用时返回 0。
    """
    if block is None or not getattr(block, 'alive', True):
        return 0
    aliases = resolve_exports()
    if not aliases:
        return 0  # 解析层已按身份节流报告原因，轮询不再重复输出
    written = block.write_table(
        offset, [aliases.get(name, '') for name in names], name_max)
    if written < len(names):
        _exports_log(f"导出名只填了 {written}/{len(names)} 项",
                     kind=("partial", tuple(names)))
    return written

def _tick32():
    """GetTickCount64 的低 32 位，与宿主 DLL 的心跳比较同源。"""
    try:
        k32 = ctypes.WinDLL("kernel32.dll")
        k32.GetTickCount64.restype = ctypes.c_ulonglong
        return int(k32.GetTickCount64()) & 0xFFFFFFFF
    except Exception:
        return int(time.monotonic() * 1000) & 0xFFFFFFFF


# ----------------------------------------------------------------------
# 在 Python 侧按读取链读内存
# ----------------------------------------------------------------------
# 钩子里的读取链是 C 侧在命中那一刻跑的。对象槽把「那一刻的对象」留了下来，
# 但要过一会儿再来读（老链路的 cache_self 那几种读法就是这样的），就得在
# Python 里再走一遍同样的链。规则完全一致：每步加偏移、按需解引用、容器取
# 元素，落点按 kind 解释。
#
# 与 C 侧唯一的区别是安全性：C 侧每一步都问 VirtualQuery，这里也一样 ——
# Python 进程读非法地址是直接段错误的，没有异常可捕获，所以校验必须自己做。

class _MEMORY_BASIC_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BaseAddress", ctypes.c_void_p),
        ("AllocationBase", ctypes.c_void_p),
        ("AllocationProtect", wintypes.DWORD),
        ("RegionSize", ctypes.c_size_t),
        ("State", wintypes.DWORD),
        ("Protect", wintypes.DWORD),
        ("Type", wintypes.DWORD),
    ]


_vq_lib = ctypes.WinDLL("kernel32.dll")
_vq = _vq_lib.VirtualQuery
_vq.restype = ctypes.c_size_t
_vq.argtypes = [ctypes.c_void_p,
                             ctypes.POINTER(_MEMORY_BASIC_INFORMATION),
                             ctypes.c_size_t]

_MEM_COMMIT = 0x1000
_PAGE_GUARD = 0x100
_PAGE_NOACCESS = 0x01
_PAGE_READABLE = 0x02 | 0x04 | 0x08 | 0x20 | 0x40 | 0x80

STEP_PLAIN = 0
STEP_DEREF = 1
STEP_LIST = 2
STEP_ARRAY = 3
STEP_LIST_VAL = 4     # List<int> 这类值类型容器：元素是值不是指针
STEP_ARRAY_VAL = 5
STEP_DICT_VALUE = 6     # Dictionary：第 k 个活跃 entry 的 value（引用）
STEP_DICT_VALUE32 = 7   # 同 6，value 是 4B 值类型（int→int 字典）

_STEP_NAMES = {'plain': 0, 'deref': 1, 'list': 2, 'array': 3,
               'list_val': 4, 'array_val': 5, 'dict': 6, 'dict_val': 7}


def can_read(addr, size=8):
    """这段地址能不能读。与 C 侧 `warp_can_read` 同一套判据。"""
    addr = int(addr or 0)
    if addr <= 0 or size <= 0:
        return False
    mbi = _MEMORY_BASIC_INFORMATION()
    cur = addr
    end = addr + size
    while cur < end:
        if not _vq(ctypes.c_void_p(cur), ctypes.byref(mbi), ctypes.sizeof(mbi)):
            return False
        if mbi.State != _MEM_COMMIT:
            return False
        if mbi.Protect & (_PAGE_GUARD | _PAGE_NOACCESS):
            return False
        if not mbi.Protect & _PAGE_READABLE:
            return False
        base = int(mbi.BaseAddress or 0)
        span = base + int(mbi.RegionSize) - cur
        if span <= 0:
            return False
        cur += span
    return True


def _step_code(value):
    if isinstance(value, str):
        return _STEP_NAMES.get(value.lower(), STEP_DEREF)
    if isinstance(value, bool):
        return STEP_DEREF if value else STEP_PLAIN
    try:
        return int(value) & 0x7
    except (TypeError, ValueError):
        return STEP_DEREF


def read_chain(addr, chain, kind='int'):
    """从 addr 出发按链读一个值，读不到返回 None。

    chain 的每一项与 ``Host.hook(reads=...)`` 的写法完全一致：``(偏移, 是否解引用)``
    或 ``{'off': .., 'deref': ..}``；``deref`` 也可以写 ``'list'`` / ``'array'``。
    链长为 0 表示「addr 本身就是值」。
    ``kind`` 还支持三种聚合读法（落点是容器/字符串而不是普通字段）：
    ``'sum'`` = List<int> 求和、``'count'`` = 容器元素个数、
    ``'text'`` = il2cpp 字符串取开头的数字（"86" → 86）。
    """
    steps = []
    for item in list(chain or ()):
        if isinstance(item, dict):
            if 'list' in item or 'array' in item:
                code = STEP_LIST if 'list' in item else STEP_ARRAY
                steps.append((int(item.get('list', item.get('array', 0))), code, None))
            elif 'list_val' in item or 'array_val' in item:
                code = STEP_LIST_VAL if 'list_val' in item else STEP_ARRAY_VAL
                steps.append((int(item.get('list_val', item.get('array_val', 0))),
                              code, None))
            elif 'dict' in item or 'dict_val' in item:
                # Dictionary 步（v6）：'dict': k / 'dict_val': k / 'dict': 'iter'。
                # off 打包与 C 侧 WARP_DICT_PACK 一致：
                # bit0-7 value_off / bit8-15 stride / bit16-30 下标 / bit31 ITER。
                code = STEP_DICT_VALUE if 'dict' in item else STEP_DICT_VALUE32
                key = item.get('dict', item.get('dict_val', 0))
                idx = 0 if key == 'iter' or not isinstance(key, int) else key
                off = ((int(item.get('value_off', 0)) & 0xFF)
                       | ((int(item.get('stride', 0)) & 0xFF) << 8)
                       | ((idx & 0x7FFF) << 16))
                if key == 'iter' or item.get('iter'):
                    off |= 0x80000000
                steps.append((off, code, None))
            else:
                steps.append((int(item.get('off', 0)),
                              _step_code(item.get('deref', True)),
                              item.get('index')))
        else:
            steps.append((int(item[0]), _step_code(item[1] if len(item) > 1 else True),
                          None))
    if not steps:
        # 零跳链：addr 本身就是落点。聚合 kind 在这里也要生效（例如参数
        # 直接就是容器），否则 count/dict_count 会漏成返回裸地址。
        if kind == 'dict_count' and can_read(int(addr), 0x30):
            total = ctypes.c_int32.from_address(int(addr) + 0x20).value
            free = ctypes.c_int32.from_address(int(addr) + 0x28).value
            return int(total - free) if total > free else 0
        if kind == 'count' and can_read(int(addr), 0x20):
            return int(ctypes.c_int32.from_address(int(addr) + 0x18).value)
        return int(addr) if kind != 'float' else _as_float(int(addr))

    cur = int(addr or 0)
    if not can_read(cur, 8):
        return None
    value_mode = False   # 走过值类型容器步后 cur 存的是值本身，不再是地址
    for off, step, index in steps:
        if value_mode:
            return None   # 值后面没有字段可跳
        if step == STEP_LIST_VAL or step == STEP_ARRAY_VAL:
            # 值类型容器：元素是 4B 的值（int/float/enum），读值不留指针
            if not can_read(cur, 0x20):
                return None
            if step == STEP_LIST_VAL:
                arr = ctypes.c_uint64.from_address(cur + 0x10).value
                count = ctypes.c_int32.from_address(cur + 0x18).value
            else:
                arr = cur
                count = ctypes.c_int32.from_address(cur + 0x18).value
            idx = int(index if index is not None else off)
            if not arr or idx < 0 or idx >= count:
                return None
            if not can_read(arr + 0x20 + idx * 4, 4):
                return None
            cur = ctypes.c_int32.from_address(arr + 0x20 + idx * 4).value & 0xFFFFFFFF
            value_mode = True
            continue
        if step == STEP_DICT_VALUE or step == STEP_DICT_VALUE32:
            # Dictionary 步：跳过 Remove 空坑（entry.hashCode < 0）取第 k 个
            # 活跃 entry 的 value。entry 布局 {hashCode,next,TKey,TValue}，
            # stride / value_off 从配置打包位里来（0 = 默认 24 / 16）。
            # 诊断路径的 'iter' 链取第 k 个（默认第 0 个）—— 与 C 侧装载轮
            # 的单轮行为一致；「发 N 个事件」的批量语义只在宿主 DLL 里发生。
            stride = (off >> 8) & 0xFF or 24
            voff = off & 0xFF or 16
            nth = (off >> 16) & 0x7FFF
            if not can_read(cur, 0x30):
                return None
            entries = ctypes.c_uint64.from_address(cur + 0x18).value
            count = ctypes.c_int32.from_address(cur + 0x20).value
            live = count - ctypes.c_int32.from_address(cur + 0x28).value
            if not entries or count <= 0 or count > 0x10000:
                return None
            if not can_read(entries + 0x20, count * stride):
                return None
            cur = None
            seen = 0
            for i in range(count):
                ent = entries + 0x20 + i * stride
                if ctypes.c_int32.from_address(ent).value < 0:
                    continue
                if seen < nth:
                    seen += 1
                    continue
                if step == STEP_DICT_VALUE32:
                    if not can_read(ent + voff, 4):
                        return None
                    cur = ctypes.c_int32.from_address(ent + voff).value & 0xFFFFFFFF
                    value_mode = True
                else:
                    if not can_read(ent + voff, 8):
                        return None
                    cur = ctypes.c_uint64.from_address(ent + voff).value
                    if not cur:
                        continue
                break
            if cur is None:
                return None
            continue
        if step == STEP_LIST or step == STEP_ARRAY:
            if not can_read(cur, 0x20):
                return None
            if step == STEP_LIST:
                arr = ctypes.c_uint64.from_address(cur + 0x10).value
                count = ctypes.c_int32.from_address(cur + 0x18).value
            else:
                arr = cur
                count = ctypes.c_int32.from_address(cur + 0x18).value
            idx = int(index if index is not None else off)
            if not arr or idx < 0 or idx >= count:
                return None
            if not can_read(arr + 0x20 + idx * 8, 8):
                return None
            cur = ctypes.c_uint64.from_address(arr + 0x20 + idx * 8).value
            continue
        cur = cur + off
        if step == STEP_DEREF:
            if not can_read(cur, 8):
                return None
            cur = ctypes.c_uint64.from_address(cur).value
            if not cur:
                return None
    if value_mode:
        # 落点就是值本身（kind 只剩 int/float 有意义）
        return _as_float(cur) if kind == 'float' else cur
    # 聚合读法：落点是 List / il2cpp 字符串，读「内容」而不是字段
    if kind == 'sum':
        if not can_read(cur, 0x20):
            return None
        arr = ctypes.c_uint64.from_address(cur + 0x10).value
        count = ctypes.c_int32.from_address(cur + 0x18).value
        if not arr or count <= 0 or count > 0x10000 or not can_read(arr, 8):
            return None
        if not can_read(arr + 0x20, count * 4):
            return None
        return sum(ctypes.c_int32.from_address(arr + 0x20 + i * 4).value
                   for i in range(count))
    if kind == 'count':
        if not can_read(cur, 0x20):
            return None
        return int(ctypes.c_int32.from_address(cur + 0x18).value)
    if kind == 'dict_count':
        # Dictionary 活跃数 = count(+0x20) - freeCount(+0x28)，与 List/Array
        # 的 count（+0x18）不是一个偏移 —— Remove 不搬数组只改哈希标记。
        # 注意 il2cpp 字段顺序是 count/freeList/freeCount/version：freeCount
        # 在 +0x28，+0x2C 是 version（真机实测纠正）。
        if not can_read(cur, 0x30):
            return None
        total = ctypes.c_int32.from_address(cur + 0x20).value
        free = ctypes.c_int32.from_address(cur + 0x28).value
        return int(total - free) if total > free else 0
    if kind == 'text':
        if not can_read(cur, 8):
            return None
        slen = ctypes.c_int32.from_address(cur + 0x10).value
        if slen <= 0 or slen > 4096 or not can_read(cur + 0x14, slen * 2):
            return None
        raw = ctypes.string_at(cur + 0x14, slen * 2)
        chars = raw.decode('utf-16-le', 'ignore')
        digits = ''.join(ch for ch in chars[:9] if ch.isdigit())
        return int(digits) if digits else None
    if not can_read(cur, 16):
        return None
    if kind == 'float':
        return ctypes.c_float.from_address(cur).value
    if kind == 'bool':
        return 1 if ctypes.c_uint8.from_address(cur).value else 0
    if kind == 'ptr':
        return ctypes.c_uint64.from_address(cur).value
    if kind == 'obscured':
        key = ctypes.c_int32.from_address(cur).value
        hidden = ctypes.c_int32.from_address(cur + 4).value
        return hidden ^ key
    return ctypes.c_int32.from_address(cur).value


def _as_float(bits):
    return ctypes.c_float.from_address(ctypes.addressof(ctypes.c_int32(bits))).value
