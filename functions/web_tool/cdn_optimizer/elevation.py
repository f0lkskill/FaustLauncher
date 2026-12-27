"""Windows UAC 自动提权：用管理员进程执行 hosts 写入或还原。

普通权限窗口不申请常驻管理员权限，只在点击 hosts 写入/还原时通过
``ShellExecuteW(..., "runas", ...)`` 拉起一次性提权子进程；请求与结果通过
临时目录中的 JSON 文件交换，调用结束后立即清理临时目录。
"""

from __future__ import annotations

import ctypes
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Optional

from .hosts import HostsManager

ELEVATED_FLAG = "--cdn-optimizer-elevated-hosts"
DEV_SCRIPT_FLAG = "--cdn-elevated-hosts"
RESULT_TIMEOUT = 30.0


def _write_result(result_path: Path, result: dict[str, Any]) -> None:
    """原子写入提权操作结果，父进程读取时不会读到半截 JSON。"""

    temp_path = result_path.with_name(result_path.name + ".tmp")
    temp_path.write_text(
        json.dumps(result, ensure_ascii=False),
        encoding="utf-8",
    )
    os.replace(str(temp_path), str(result_path))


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

    temp_dir = Path(tempfile.mkdtemp(prefix="faust-cdn-elev-"))
    request_path = temp_dir / "request.json"
    result_path = temp_dir / "result.json"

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
            shell32 = ctypes.windll.shell32
            shell32.ShellExecuteW.argtypes = [
                ctypes.c_void_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_int,
            ]
            shell32.ShellExecuteW.restype = ctypes.c_void_p
            code = shell32.ShellExecuteW(
                None,
                "runas",
                executable,
                params,
                str(temp_dir),
                0,
            )
            code_value = int(code or 0)
        except OSError as exc:
            return {
                "ok": False,
                "error": f"发起管理员提权失败: {type(exc).__name__}: {exc}",
            }

        if code_value <= 32:
            return {
                "ok": False,
                "error": f"管理员提权失败或已取消 (code={code_value})",
            }

        deadline = time.monotonic() + RESULT_TIMEOUT
        while time.monotonic() < deadline:
            if result_path.is_file():
                try:
                    data = json.loads(result_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    time.sleep(0.1)
                    continue
                if isinstance(data, dict):
                    data["elevated"] = True
                    return data
            time.sleep(0.1)

        return {"ok": False, "error": "等待管理员 hosts 操作结果超时"}
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
