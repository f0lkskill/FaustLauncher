"""通过本机 Steam 客户端获取一次性的 Web API 身份票据。

只用用户合法安装的游戏自带 ``steam_api64.dll`` 与当前已登录的 Steam 会话。
票据仅保留在内存中，不写文件、不打印，调用方用后清零。
"""
from __future__ import annotations

import contextlib
import ctypes
import hashlib
import os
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


def probe_ticket():
    """只验证能否取到票据，返回脱敏摘要（不返回票据内容）。"""
    with SteamTicketSession() as session:
        ticket = session.acquire_ticket()
        return {
            "ok": True,
            "logged_on": session.logged_on(),
            "ticket_len": len(ticket),
            "fingerprint": session.ticket_fingerprint(ticket),
        }


if __name__ == "__main__":
    import json

    try:
        print(json.dumps(probe_ticket()))
    except SteamTicketError as exc:
        raise SystemExit(str(exc)) from None
