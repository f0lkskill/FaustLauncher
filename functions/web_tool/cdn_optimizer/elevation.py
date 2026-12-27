"""Windows UAC 自动提权：用管理员进程执行 hosts 写入或还原。

普通权限窗口不申请常驻管理员权限，只在点击 hosts 写入/还原时通过
``ShellExecuteExW(..., "runas", ...)`` 拉起一次性提权子进程；请求与结果通过
临时目录中的 JSON 文件交换，调用结束后立即清理临时目录。
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from .hosts import HostsManager

ELEVATED_FLAG = "--cdn-optimizer-elevated-hosts"
DEV_SCRIPT_FLAG = "--cdn-elevated-hosts"
RESULT_TIMEOUT = 120.0

_SEE_MASK_NOCLOSEPROCESS = 0x00000040
_COINIT_APARTMENTTHREADED = 0x2
_WAIT_OBJECT_0 = 0x00000000


class _SHELLEXECUTEINFOW(ctypes.Structure):
    """SHELLEXECUTEINFOW 结构，用于拿到提权子进程句柄避免盲等。"""

    _fields_ = [
        ("cbSize", wt.DWORD),
        ("fMask", wt.ULONG),
        ("hwnd", wt.HWND),
        ("lpVerb", ctypes.c_wchar_p),
        ("lpFile", ctypes.c_wchar_p),
        ("lpParameters", ctypes.c_wchar_p),
        ("lpDirectory", ctypes.c_wchar_p),
        ("nShow", ctypes.c_int),
        ("hInstApp", ctypes.c_void_p),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", ctypes.c_wchar_p),
        ("hkeyClass", ctypes.c_void_p),
        ("dwHotKey", wt.DWORD),
        ("hIconOrMonitor", ctypes.c_void_p),
        ("hProcess", ctypes.c_void_p),
    ]


def _write_result(result_path: Path, result: dict[str, Any]) -> None:
    """原子写入提权操作结果，父进程读取时不会读到半截 JSON。"""

    temp_path = result_path.with_name(result_path.name + ".tmp")
    temp_path.write_text(
        json.dumps(result, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(str(temp_path), str(result_path))


def _read_result(result_path: Path) -> Optional[dict[str, Any]]:
    """读取结果 JSON；文件尚未出现或仍在写入时返回 None。"""

    try:
        if not result_path.is_file():
            return None
        data = json.loads(result_path.read_text(encoding="utf-8"))
    except PermissionError as exc:
        # 提权进程写出的文件若 ACL 不兼容，直接报权限错误而不是等到超时。
        return {
            "ok": False,
            "error": f"无法读取管理员 hosts 操作结果（权限不足）: {exc}",
        }
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def run_elevated_hosts_operation(
    request_path: str | Path,
    result_path: str | Path,
) -> int:
    """提权子进程入口：读取请求、执行 hosts 操作并写回结果。"""

    result: dict[str, Any]
    try:
        request = json.loads(Path(request_path).read_text(encoding="utf-8"))
        manager = HostsManager(hosts_path=request.get("hosts_path"))
        operation = str(request.get("operation") or "")

        if operation == "apply":
            result = manager.write_hosts(
                cf_ip=request.get("cf_ip"),
                cloudfront_results=request.get("cloudfront_results"),
            )
        elif operation == "restore":
            result = manager.restore_backup()
        else:
            result = {"ok": False, "error": f"未知 hosts 操作: {operation}"}
    except Exception as exc:
        result = {
            "ok": False,
            "error": f"提权执行 hosts 操作失败: {type(exc).__name__}: {exc}",
        }

    try:
        _write_result(Path(result_path), result)
    except OSError:
        return 2

    return 0 if result.get("ok") else 1


def _elevated_command(
    request_path: Path,
    result_path: Path,
) -> tuple[str, list[str]]:
    """构造提权子进程的命令行（打包版走启动器路由，开发版走独立脚本）。"""

    if getattr(sys, "frozen", False):
        return (
            os.path.abspath(sys.executable),
            [ELEVATED_FLAG, str(request_path), str(result_path)],
        )

    project_root = Path(__file__).resolve().parents[3]
    script = project_root / "functions" / "pages" / "tools" / "cdn_optimizer_window.py"
    python_exe = os.path.abspath(sys.executable)
    pythonw = os.path.join(os.path.dirname(python_exe), "pythonw.exe")
    if os.path.isfile(pythonw):
        python_exe = pythonw
    return python_exe, [
        str(script),
        DEV_SCRIPT_FLAG,
        str(request_path),
        str(result_path),
    ]


def _exchange_root() -> Path:
    """选择提权父子进程都可访问的交换目录。

    不能用 ``tempfile.mkdtemp``：新版 Python 在 Windows 上会按 0700 创建
    受限 DACL，提权进程写出的 ``result.json`` 可能只允许管理员组访问，普通
    权限父进程读不到结果就会表现为一直等到超时。这里用普通 ``os.mkdir``
    继承公共目录 ACL，保证父子两个令牌都能读写。
    """

    candidates: list[Path] = []
    public_dir = os.environ.get("PUBLIC") or r"C:\Users\Public"
    if os.path.isdir(public_dir):
        candidates.append(Path(public_dir))
    temp_dir = tempfile.gettempdir()
    if temp_dir and Path(temp_dir).is_dir():
        candidates.append(Path(temp_dir))

    last_error: Optional[OSError] = None
    for root in candidates:
        for _attempt in range(5):
            path = root / f"faust-cdn-elev-{uuid.uuid4().hex[:12]}"
            try:
                os.mkdir(path)
                return path
            except FileExistsError:
                continue
            except OSError as exc:
                last_error = exc
                break
    raise last_error or OSError("无法创建提权交换目录")


def _wait_result(result_path: Path, process_handle: int | None) -> dict[str, Any]:
    """等待提权子进程写回结果；子进程提前退出时立即报错而不是空等。"""

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wt.DWORD]
    kernel32.WaitForSingleObject.restype = wt.DWORD
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.DWORD)]
    kernel32.GetExitCodeProcess.restype = wt.BOOL

    deadline = time.monotonic() + RESULT_TIMEOUT
    while time.monotonic() < deadline:
        data = _read_result(result_path)
        if data is not None:
            data["elevated"] = True
            return data

        if process_handle:
            wait_code = kernel32.WaitForSingleObject(process_handle, 100)
            if wait_code == _WAIT_OBJECT_0:
                # 某些 Windows/Python 启动链会先退出外层进程再由子进程写结果，
                # 进程句柄信号后给结果文件留出短暂落盘时间。
                grace_deadline = time.monotonic() + 3.0
                while time.monotonic() < grace_deadline:
                    data = _read_result(result_path)
                    if data is not None:
                        data["elevated"] = True
                        return data
                    time.sleep(0.05)
                exit_code = wt.DWORD(0)
                kernel32.GetExitCodeProcess(process_handle, ctypes.byref(exit_code))
                return {
                    "ok": False,
                    "error": (
                        "管理员 hosts 操作进程已退出"
                        f" (exit={int(exit_code.value)})，未返回结果"
                    ),
                }
        else:
            time.sleep(0.1)

    return {"ok": False, "error": "等待管理员 hosts 操作结果超时"}


def run_hosts_operation_elevated(
    operation: str,
    *,
    cf_ip: Optional[str] = None,
    cloudfront_results: Optional[dict[str, Any]] = None,
    hosts_path: Optional[str] = None,
) -> dict[str, Any]:
    """申请管理员权限执行 hosts 操作，返回子进程写回的结果字典。"""

    if os.name != "nt":
        return {"ok": False, "error": "自动提权仅支持 Windows"}

    temp_dir = _exchange_root()
    request_path = temp_dir / "request.json"
    result_path = temp_dir / "result.json"
    process_handle: int | None = None
    com_initialized = False

    try:
        request = {
            "operation": operation,
            "cf_ip": cf_ip,
            "cloudfront_results": cloudfront_results or {},
            "hosts_path": hosts_path,
        }
        request_path.write_text(
            json.dumps(request, ensure_ascii=False),
            encoding="utf-8",
        )

        executable, arguments = _elevated_command(request_path, result_path)
        params = subprocess.list2cmdline(arguments)

        try:
            ole32 = ctypes.WinDLL("ole32")
            ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wt.DWORD]
            ole32.CoInitializeEx.restype = ctypes.c_long
            co_result = ole32.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
            com_initialized = co_result in (0, 1)

            shell32 = ctypes.WinDLL("shell32", use_last_error=True)
            shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
            shell32.ShellExecuteExW.restype = wt.BOOL

            info = _SHELLEXECUTEINFOW()
            info.cbSize = ctypes.sizeof(info)
            info.fMask = _SEE_MASK_NOCLOSEPROCESS
            info.hwnd = None
            info.lpVerb = "runas"
            info.lpFile = executable
            info.lpParameters = params
            info.lpDirectory = str(temp_dir)
            info.nShow = 0
            ok = shell32.ShellExecuteExW(ctypes.byref(info))
            if not ok:
                error_code = ctypes.get_last_error()
                if error_code in (5, 1223):
                    return {"ok": False, "error": "管理员授权已取消或拒绝"}
                try:
                    detail = ctypes.FormatError(error_code).strip()
                except (ValueError, OSError):
                    detail = str(error_code)
                return {
                    "ok": False,
                    "error": f"发起管理员提权失败: {detail} (code={error_code})",
                }
            process_handle = int(info.hProcess) if info.hProcess else None
        except OSError as exc:
            return {
                "ok": False,
                "error": f"发起管理员提权失败: {type(exc).__name__}: {exc}",
            }

        return _wait_result(result_path, process_handle)
    finally:
        kernel32 = None
        try:
            kernel32 = ctypes.WinDLL("kernel32")
        except OSError:
            kernel32 = None
        if process_handle:
            if kernel32 is not None:
                try:
                    # 结果文件出现时子进程可能还在收尾退出，先等它结束再删交换目录。
                    kernel32.WaitForSingleObject(
                        ctypes.c_void_p(process_handle),
                        2000,
                    )
                except OSError:
                    pass
            try:
                kernel32.CloseHandle(ctypes.c_void_p(process_handle))
            except (AttributeError, OSError):
                pass
        if com_initialized:
            try:
                ctypes.WinDLL("ole32").CoUninitialize()
            except OSError:
                pass
        for _attempt in range(5):
            try:
                shutil.rmtree(temp_dir)
                break
            except OSError:
                time.sleep(0.1)
