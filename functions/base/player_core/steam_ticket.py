"""通过本机 Steam 客户端获取一次性的 Web API 身份票据。

只用用户合法安装的游戏自带 ``steam_api64.dll`` 与当前已登录的 Steam 会话。
票据仅保留在内存中，不写文件、不打印，调用方用后清零。

**禁止在启动器主进程加载该 DLL**：启动器主进程直接用 ``ctypes.WinDLL``
加载游戏目录的 ``steam_api64.dll`` 并初始化后，Steam 客户端会把
``FaustLauncher.exe`` 登记为 AppID 1973530 的运行中进程，导致
``steam://rungameid/1973530`` 只等待旧进程而不真正拉起游戏。因此正式取票
一律通过 :func:`acquire_steam_ticket` 在独立短命子进程中完成，主进程只接收
票据字节；直接使用 :class:`SteamTicketSession` 仅保留给该子进程自身与工具脚本。
"""
from __future__ import annotations

import contextlib
import ctypes
import hashlib
import os
import subprocess
import sys
import shutil
import tempfile
import time
from pathlib import Path

APP_ID = 1973530
TICKET_IDENTITY = b"limbus_auth"
_TICKET_CALLBACK_ID = 168
_TICKET_BUFFER_SIZE = 2560
_TICKET_DATA_OFFSET = 12
_TICKET_TIMEOUT_SECONDS = 10.0
_POLL_INTERVAL_SECONDS = 0.05
_TICKET_PROCESS_FLAG = "--acquire-steam-ticket"
_TICKET_PROCESS_TIMEOUT_SECONDS = 20.0


class SteamTicketError(RuntimeError):
    """取票失败；消息只含稳定原因码，不含票据内容。"""


class _CallbackMsg(ctypes.Structure):
    _fields_ = [
        ("m_hSteamUser", ctypes.c_int),
        ("m_iCallback", ctypes.c_int),
        ("m_pubParam", ctypes.c_void_p),
        ("m_cubParam", ctypes.c_int),
    ]


def find_steam_api_dll():
    """返回本机游戏安装目录下的 steam_api64.dll；找不到返回 None。"""
    from functions.base.steam.steam_locator import find_steam_game_path

    game_dir = find_steam_game_path()
    if not game_dir:
        return None
    path = Path(game_dir) / "LimbusCompany_Data" / "Plugins" / "x86_64" / "steam_api64.dll"
    if not path.is_file() or path.stat().st_size < 100_000:
        return None
    with open(path, "rb") as handle:
        head = handle.read(2)
    return str(path) if head == b"MZ" else None


class SteamTicketSession:
    """在 ``with`` 块内保持 Steam API 初始化，退出时释放并清零票据。"""

    def __init__(self):
        self._dll = None
        self._tickets = []
        self._appid_dir = None
        self._previous_cwd = None
        self.user_handle = None
        self.pipe_handle = None

    def __enter__(self):
        dll_path = find_steam_api_dll()
        if not dll_path:
            raise SteamTicketError("steam_api_dll_missing")
        os.environ["SteamAppId"] = str(APP_ID)
        os.environ["SteamGameId"] = str(APP_ID)
        self._appid_dir = tempfile.mkdtemp(prefix="faust-steam-")
        appid_file = Path(self._appid_dir) / "steam_appid.txt"
        appid_file.write_text(str(APP_ID), encoding="ascii")
        if appid_file.read_text(encoding="ascii").strip() != str(APP_ID):
            self._cleanup_dir()
            raise SteamTicketError("steam_appid_file_tampered")
        self._previous_cwd = os.getcwd()
        os.chdir(self._appid_dir)
        try:
            self._dll = ctypes.WinDLL(dll_path)
            self._bind()
            err = ctypes.create_string_buffer(1024)
            result = self._dll.SteamAPI_InitFlat(err)
            if result != 0:
                reason = err.value.decode("ascii", "replace")[:120]
                raise SteamTicketError(f"steam_client_not_initialized:{result}:{reason}")
        except Exception:
            self._teardown()
            raise
        return self

    def _bind(self):
        d = self._dll
        d.SteamAPI_InitFlat.argtypes = [ctypes.c_char_p]
        d.SteamAPI_InitFlat.restype = ctypes.c_int
        d.SteamAPI_Shutdown.argtypes = []
        d.SteamAPI_Shutdown.restype = None
        d.SteamAPI_GetHSteamUser.argtypes = []
        d.SteamAPI_GetHSteamUser.restype = ctypes.c_int
        d.SteamAPI_GetHSteamPipe.argtypes = []
        d.SteamAPI_GetHSteamPipe.restype = ctypes.c_int
        d.SteamAPI_ManualDispatch_Init.argtypes = []
        d.SteamAPI_ManualDispatch_Init.restype = None
        d.SteamAPI_ManualDispatch_RunFrame.argtypes = [ctypes.c_int]
        d.SteamAPI_ManualDispatch_RunFrame.restype = None
        d.SteamAPI_ManualDispatch_GetNextCallback.argtypes = [
            ctypes.c_int, ctypes.POINTER(_CallbackMsg), ctypes.POINTER(ctypes.c_int)]
        d.SteamAPI_ManualDispatch_GetNextCallback.restype = ctypes.c_uint8
        d.SteamAPI_ManualDispatch_FreeLastCallback.argtypes = [ctypes.c_int]
        d.SteamAPI_ManualDispatch_FreeLastCallback.restype = None
        d.SteamAPI_SteamUser_v023.argtypes = []
        d.SteamAPI_SteamUser_v023.restype = ctypes.c_void_p
        d.SteamAPI_ISteamUser_BLoggedOn.argtypes = [ctypes.c_void_p]
        d.SteamAPI_ISteamUser_BLoggedOn.restype = ctypes.c_uint8
        d.SteamAPI_ISteamUser_GetAuthTicketForWebApi.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
        d.SteamAPI_ISteamUser_GetAuthTicketForWebApi.restype = ctypes.c_uint32

    def logged_on(self):
        return bool(self._dll.SteamAPI_ISteamUser_BLoggedOn(self._user))

    def acquire_ticket(self):
        """返回票据字节 ``bytearray``；失败抛 :class:`SteamTicketError`。"""
        self.user_handle = self._dll.SteamAPI_GetHSteamUser()
        self.pipe_handle = self._dll.SteamAPI_GetHSteamPipe()
        self._dll.SteamAPI_ManualDispatch_Init()
        self._user = self._dll.SteamAPI_SteamUser_v023()
        if not self._user:
            raise SteamTicketError("steam_user_interface_unavailable")
        if not self.logged_on():
            raise SteamTicketError("steam_not_logged_on")
        handle = self._dll.SteamAPI_ISteamUser_GetAuthTicketForWebApi(self._user, TICKET_IDENTITY)
        if handle == 0:
            raise SteamTicketError("ticket_request_rejected")
        msg = _CallbackMsg()
        msg_size = ctypes.c_int(ctypes.sizeof(_CallbackMsg))
        deadline = time.monotonic() + _TICKET_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            self._dll.SteamAPI_ManualDispatch_RunFrame(self.pipe_handle)
            while self._dll.SteamAPI_ManualDispatch_GetNextCallback(
                    self.pipe_handle, ctypes.byref(msg), ctypes.byref(msg_size)):
                try:
                    if msg.m_iCallback != _TICKET_CALLBACK_ID or not msg.m_pubParam:
                        continue
                    result = ctypes.c_int32.from_address(msg.m_pubParam + 4).value
                    cub_ticket = ctypes.c_int32.from_address(msg.m_pubParam + 8).value
                    if result == 1 and 0 < cub_ticket <= _TICKET_BUFFER_SIZE:
                        raw = bytearray(cub_ticket)
                        ctypes.memmove((ctypes.c_char * cub_ticket).from_buffer(raw),
                                       msg.m_pubParam + _TICKET_DATA_OFFSET, cub_ticket)
                        self._tickets.append(raw)
                        return raw
                finally:
                    self._dll.SteamAPI_ManualDispatch_FreeLastCallback(self.pipe_handle)
            time.sleep(_POLL_INTERVAL_SECONDS)
        raise SteamTicketError("ticket_timeout_or_failed")

    def ticket_fingerprint(self, ticket):
        return hashlib.sha256(bytes(ticket)).hexdigest()[:8]

    def __exit__(self, *exc):
        self._teardown()
        return False

    def _cleanup_dir(self):
        if self._appid_dir:
            shutil.rmtree(self._appid_dir, ignore_errors=True)
            self._appid_dir = None

    def _teardown(self):
        for ticket in self._tickets:
            for index in range(len(ticket)):
                ticket[index] = 0
        self._tickets.clear()
        if self._dll is not None:
            with contextlib.suppress(Exception):
                self._dll.SteamAPI_Shutdown()
            self._dll = None
        if self._previous_cwd:
            with contextlib.suppress(OSError):
                os.chdir(self._previous_cwd)
            self._previous_cwd = None
        self._cleanup_dir()


def _write_child_output(kind: str, text: str) -> bool:
    """子进程回传 stdout/stderr；打包为无控制台 exe 时 sys.stdout 为 None。

    父进程用管道捕获子进程输出时，系统标准句柄仍然有效，直接写原始句柄
    即可，避免 Windows 窗口程序模式下 ``sys.stdout`` 不存在导致空输出。
    """
    stream = sys.stderr if kind == "stderr" else sys.stdout
    if stream is not None:
        try:
            stream.write(text)
            stream.flush()
            return True
        except Exception:
            pass
    if os.name != "nt":
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetStdHandle.argtypes = [wintypes.DWORD]
        kernel32.GetStdHandle.restype = wintypes.HANDLE
        kernel32.WriteFile.argtypes = [
            wintypes.HANDLE, wintypes.LPCVOID, wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
        ]
        kernel32.WriteFile.restype = wintypes.BOOL

        std_id = -12 if kind == "stderr" else -11
        handle = kernel32.GetStdHandle(wintypes.DWORD(std_id & 0xFFFFFFFF))
        if not handle or handle == wintypes.HANDLE(-1).value:
            return False
        raw = text.encode("utf-8", "replace")
        written = wintypes.DWORD(0)
        ok = kernel32.WriteFile(
            handle, raw, len(raw), ctypes.byref(written), None)
        return bool(ok and written.value == len(raw))
    except Exception:
        return False


def run_ticket_process() -> int:
    """独立取票子进程入口：加载 DLL 取票，仅把票据十六进制写回父进程。"""
    try:
        with SteamTicketSession() as session:
            ticket = session.acquire_ticket()
            if not session.logged_on():
                raise SteamTicketError("steam_not_logged_on")
            _write_child_output(
                "stdout", "TICKET_HEX:" + bytes(ticket).hex() + "\n")
        return 0
    except SteamTicketError as exc:
        _write_child_output("stderr", f"SteamTicketError: {exc}\n")
        return 1
    except Exception:
        _write_child_output(
            "stderr", "SteamTicketError: ticket_process_exception\n")
        return 1


def acquire_steam_ticket(timeout: float | None = None) -> bytearray:
    """在独立短命子进程中取 Steam Web API 票据并返回字节。

    主进程绝不加载 ``steam_api64.dll``：子进程只负责初始化 Steam API、取票
    后退出，等待 Steam 客户端回收其 PID，避免把启动器误登记为运行中的游戏。
    打包后 ``sys.executable`` 是启动器自身，必须走专用参数分支进入取票入口，
    不能套用 ``python -m``。
    """
    timeout = _TICKET_PROCESS_TIMEOUT_SECONDS if timeout is None else float(timeout)
    if timeout <= 0:
        raise SteamTicketError("ticket_process_timeout")
    if not find_steam_api_dll():
        raise SteamTicketError("steam_api_dll_missing")

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    if getattr(sys, "frozen", False):
        cmd = [sys.executable, _TICKET_PROCESS_FLAG]
    else:
        package_root = str(Path(__file__).resolve().parents[3])
        current_pythonpath = env.get("PYTHONPATH", "")
        if package_root not in current_pythonpath.split(os.pathsep):
            env["PYTHONPATH"] = package_root + (
                os.pathsep + current_pythonpath if current_pythonpath else ""
            )
        cmd = [sys.executable, "-m",
               "functions.base.player_core.steam_ticket", _TICKET_PROCESS_FLAG]

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        completed = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            creationflags=creationflags,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise SteamTicketError("ticket_process_timeout") from None
    except OSError:
        raise SteamTicketError("ticket_process_start_failed") from None

    if completed.returncode != 0:
        reason = ""
        for line in reversed((completed.stderr or "").splitlines()):
            if line.strip().startswith("SteamTicketError:"):
                reason = line.split(":", 1)[1].strip()
                break
            if line.strip().startswith("steam_"):
                reason = line.strip()
                break
        raise SteamTicketError(reason or "ticket_process_failed")

    raw_hex = ""
    for line in reversed((completed.stdout or "").splitlines()):
        text = line.strip()
        if text.startswith("TICKET_HEX:"):
            raw_hex = text.split(":", 1)[1].strip()
            break
    if not raw_hex:
        raise SteamTicketError("ticket_process_empty")
    try:
        ticket = bytearray.fromhex(raw_hex)
    except ValueError:
        raise SteamTicketError("ticket_process_invalid") from None
    if not ticket or len(ticket) > _TICKET_BUFFER_SIZE:
        raise SteamTicketError("ticket_process_invalid")
    return ticket


def probe_ticket():
    """只验证能否取到票据，返回脱敏摘要（不返回票据内容）。"""
    ticket = acquire_steam_ticket()
    try:
        return {
            "ok": True,
            "logged_on": True,
            "ticket_len": len(ticket),
            "fingerprint": hashlib.sha256(bytes(ticket)).hexdigest()[:8],
        }
    finally:
        for index in range(len(ticket)):
            ticket[index] = 0


if __name__ == "__main__":
    if _TICKET_PROCESS_FLAG in sys.argv:
        raise SystemExit(run_ticket_process())
    try:
        print(probe_ticket())
    except SteamTicketError as exc:
        raise SystemExit(str(exc)) from None
