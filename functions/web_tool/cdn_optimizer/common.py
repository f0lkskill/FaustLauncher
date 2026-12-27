"""CDN 优选的通用工具：日志、IP 校验、不校验证书的 SSL 上下文与进程清理。"""

from __future__ import annotations

import asyncio
import ipaddress
import ssl
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from .config import _CFST_DIR_CANDIDATES


# ============== 通用工具 ==============

def _now_text() -> str:
    """返回日志使用的本地时间文本。"""
    return datetime.now().strftime("%H:%M:%S")


def _call_callback(callback: Optional[Callable[..., Any]], *args: Any) -> None:
    """安全调用进度或日志回调，避免界面回调异常中断优选任务。"""

    if callback is None:
        return

    try:
        callback(*args)
    except Exception as exc:
        # 前端推送或界面回调失败只记录日志，不能影响测速主流程。
        print(f"[CDN] 回调执行失败: {type(exc).__name__}: {exc}")


def _emit_log(message: str, log_callback: Optional[Callable[[str], None]] = None) -> None:
    """打印带时间戳的日志，并同步通知调用方。"""
    line = f"[{_now_text()}] {message}"
    print(line, flush=True)
    _call_callback(log_callback, line)


def _decode_bytes(raw: bytes) -> str:
    """按常见编码依次尝试解码外部进程输出。"""

    for encoding in ("utf-8", "gbk", "mbcs", "latin-1"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue

    return raw.decode("utf-8", errors="replace")


def _unverified_ssl_context() -> ssl.SSLContext:
    """构造不校验证书的 SSL 上下文（延续项目既有网络策略）。"""
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _is_public_ipv4(value: Any) -> bool:
    """判断文本是否为可用于公网探测的 IPv4 地址。"""

    try:
        address = ipaddress.ip_address(str(value or "").strip())
    except ValueError:
        return False

    return isinstance(address, ipaddress.IPv4Address) and address.is_global


def _is_valid_ip(value: Any) -> bool:
    """判断文本是否为合法的 IPv4 或 IPv6 地址。"""

    try:
        ipaddress.ip_address(str(value or "").strip())
    except ValueError:
        return False

    return True


def _safe_float(value: Any, default: float = 0.0) -> float:
    """把 CSV 单元格安全转为浮点数。"""

    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return default


def _safe_int(value: Any, default: int = 0) -> int:
    """把 CSV 单元格安全转为整数。"""

    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return default


def _resolve_cfst_dir(cfst_dir: Optional[Path | str] = None) -> Path:
    """定位包含 cfst.exe 的工具目录。"""

    if cfst_dir is not None:
        return Path(cfst_dir)

    for candidate in _CFST_DIR_CANDIDATES:
        if (candidate / "cfst.exe").is_file():
            return candidate

    return _CFST_DIR_CANDIDATES[0]


async def _stop_process(process: Optional[asyncio.subprocess.Process]) -> None:
    """结束仍在运行的子进程，先温和终止并等待，超时再强制结束。"""

    if process is None or process.returncode is not None:
        return

    with suppress(ProcessLookupError, OSError):
        process.terminate()

    try:
        await asyncio.wait_for(process.wait(), timeout=2.0)
        return
    except asyncio.TimeoutError:
        pass

    with suppress(ProcessLookupError, OSError):
        process.kill()

    with suppress(asyncio.TimeoutError, OSError):
        await asyncio.wait_for(process.wait(), timeout=2.0)
