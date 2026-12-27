"""零协会 CDN 优选独立实现（单文件模块）。

模块分成几层，全部业务都集中在这一个文件里：
1. 基础配置与数据模型：域名、测速地址、DoH 来源、受管 hosts 标记；
2. Cloudflare CDN 优选：调用 cfst.exe 测延迟与下载速度，解析最优 IP；
3. CloudFront API 优选：多源 DNS 解析候选 IP，HTTPS 探针筛选最优节点；
4. hosts 管理：备份、原子写入受管区块、还原以及当前条目查看；
5. 服务层：后台任务、进度/日志事件、取消、应用与还原操作；
6. 对外接口：供 pywebview 前端直接调用的函数，以及兼容旧版的 CLI。

前端事件约定（由 AppApi 通过 ``window.__onEvent(event, data)`` 推送）：
- ``cdn_optimizer_state``：状态变化或任务结束时的完整状态快照；
- ``cdn_optimizer_progress``：当前阶段、当前进度以及正在探测的域名；
- ``cdn_optimizer_log``：单行日志 ``{"line": "..."}``。
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import ipaddress
import json
import os
import platform
import random
import re
import shutil
import socket
import ssl
import statistics
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional


# ============== 基础配置 ==============

#: 打包版 exe 所在目录，或开发版仓库根目录。
_PROJECT_ROOT = (
    Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False)
    else Path(__file__).resolve().parents[2]
)

#: cfst 工具目录候选：优先随 Python 包放置的目录，再回退到资源目录。
_CFST_DIR_CANDIDATES = (
    Path(__file__).resolve().parent / "cfst",
    _PROJECT_ROOT / "resources" / "llc_babel" / "CFST",
)

#: Cloudflare 下载 CDN 域名；优选得到的同一个 IP 会写入全部域名。
CF_DOMAINS = (
    "download.limbuscompanycdn.org",
    "downloadcommon.limbuscompanycdn.org",
    "downloadfmod.limbuscompanycdn.org",
)

#: 下载测速地址备选；单个地址失败或速度为 0 时按顺序切换。
CF_TEST_URLS = (
    "https://cf.xiu2.xyz/url",
    "https://speed.cloudflare.com/__down?bytes=25000000",
    "https://speed.cloudflare.com/__down?bytes=10000000",
)

#: 当 cfst 自带的 ip.txt 缺失时补写的精简 Cloudflare IP 段。
CF_DEFAULT_IP_RANGES = (
    "173.245.48.0/20",
    "103.21.244.0/22",
    "103.22.200.0/22",
    "103.31.4.0/22",
    "141.101.64.0/18",
    "108.162.192.0/18",
    "190.93.240.0/20",
    "188.114.96.0/20",
    "197.234.240.0/22",
    "198.41.128.0/17",
    "162.158.0.0/15",
    "104.16.0.0/13",
    "104.24.0.0/14",
    "172.64.0.0/13",
    "131.0.72.0/22",
)

#: CloudFront API 端点配置，probe_url 用于 HTTPS 探针的 Host 与请求路径。
CFRONT_ENDPOINTS = {
    "www": {
        "domain": "www.limbuscompanyapi.com",
        "probe_url": "https://www.limbuscompanyapi.com/",
    },
    "notice": {
        "domain": "notice.limbuscompanyapi.com",
        "probe_url": "https://notice.limbuscompanyapi.com/",
    },
}

#: 常用 CloudFront IP 段；DNS 解析全部失败时从中随机抽样作为候选。
CFRONT_IP_RANGES = (
    "13.32.0.0/15",
    "13.224.0.0/14",
    "13.249.0.0/16",
    "18.64.0.0/14",
    "18.244.0.0/15",
    "52.84.0.0/15",
    "52.222.128.0/17",
    "54.182.0.0/16",
    "54.192.0.0/16",
    "54.230.0.0/16",
    "54.233.0.0/16",
    "54.239.128.0/18",
    "54.240.128.0/18",
    "64.252.64.0/18",
    "99.84.0.0/16",
    "99.86.0.0/16",
    "130.176.0.0/16",
    "143.204.0.0/16",
    "204.246.164.0/22",
    "204.246.168.0/22",
    "204.246.172.0/24",
    "204.246.173.0/24",
    "204.246.174.0/23",
    "204.246.176.0/20",
    "205.251.200.0/21",
    "205.251.208.0/20",
    "205.251.249.0/24",
    "205.251.250.0/23",
    "205.251.252.0/23",
    "205.251.254.0/24",
    "216.137.32.0/19",
    "223.71.71.128.0/25",
    "223.71.71.96.0/27",
)

#: DNS 解析来源；系统 DNS 与多个 DoH 并行聚合，单个失败不影响其它来源。
DOH_SOURCES = (
    {"name": "系统 DNS", "type": "system", "url": "", "timeout": 3.0},
    {
        "name": "阿里 DoH",
        "type": "doh",
        "url": "https://dns.alidns.com/resolve",
        "timeout": 3.0,
    },
    {
        "name": "DNSPod DoH",
        "type": "doh",
        "url": "https://doh.pub/dns-query",
        "timeout": 3.0,
    },
    {
        "name": "360 DoH",
        "type": "doh",
        "url": "https://doh.360.cn/resolve",
        "timeout": 3.0,
    },
)

#: 写入系统 hosts 时使用的受管区块标记。
HOSTS_MARKERS = {
    "cf": ("# START-OF-LLC-BABEL-CF", "# END-OF-LLC-BABEL-CF"),
    "amazon": ("# START-OF-LLC-BABEL-AMAZON", "# END-OF-LLC-BABEL-AMAZON"),
}

DEFAULT_MAX_CANDIDATES = 24
DEFAULT_FINALIST_COUNT = 5
DEFAULT_FINAL_ATTEMPTS = 3
DEFAULT_PROBE_TIMEOUT = 4.0
DEFAULT_MAX_CONCURRENCY = 6
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ============== 数据模型 ==============

@dataclass
class CfstResult:
    """CloudflareSpeedTest 最优结果。

    ``download_mbps`` 保留旧字段名，但 cfst 的 CSV 列单位实际为 MB/s。
    """

    ip: str
    avg_latency_ms: float
    download_mbps: float
    loss_rate: float
    region: str = ""
    sent: int = 0
    received: int = 0

    def to_dict(self) -> dict[str, Any]:
        """转为可 JSON 序列化的字典。"""
        return {
            "ip": self.ip,
            "avg_latency_ms": self.avg_latency_ms,
            "download_mbps": self.download_mbps,
            "loss_rate": self.loss_rate,
            "region": self.region,
            "sent": self.sent,
            "received": self.received,
        }


@dataclass
class ProbeResult:
    """CloudFront 单个 IP 的 HTTPS 探针结果。"""

    ip: str
    success: bool
    latency_ms: float
    status_code: Optional[int] = None
    error: Optional[str] = None

    def to_dict(self) -> dict[str, Any]:
        """转为可 JSON 序列化的字典。"""
        return {
            "ip": self.ip,
            "success": self.success,
            "latency_ms": self.latency_ms,
            "status_code": self.status_code,
            "error": self.error,
        }


@dataclass
class CloudFrontSelection:
    """CloudFront 单个端点的优选结果。"""

    domain: str
    ip: str
    median_latency_ms: float
    worst_latency_ms: float
    success_count: int
    endpoint: str = ""
    attempts: int = 0

    def to_dict(self) -> dict[str, Any]:
        """转为可 JSON 序列化的字典。"""
        return {
            "endpoint": self.endpoint,
            "domain": self.domain,
            "ip": self.ip,
            "median_latency_ms": self.median_latency_ms,
            "worst_latency_ms": self.worst_latency_ms,
            "success_count": self.success_count,
            "attempts": self.attempts,
        }


@dataclass
class OptimizationOutcome:
    """一次完整或部分优选的结果集合。"""

    cf_result: Optional[CfstResult] = None
    cloudfront_results: dict[str, CloudFrontSelection] = field(default_factory=dict)
    cancelled: bool = False

    def to_dict(self) -> dict[str, Any]:
        """转为前端可直接消费的结果字典。"""
        return {
            "cf_result": self.cf_result.to_dict() if self.cf_result else None,
            "cloudfront_results": {
                name: selection.to_dict()
                for name, selection in self.cloudfront_results.items()
            },
            "cancelled": self.cancelled,
        }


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


# ============== Cloudflare CDN 优选（cfst 封装） ==============

class CfstRunner:
    """CloudflareSpeedTest 运行器：准备 IP 列表、执行测速并解析结果。"""

    def __init__(
        self,
        cfst_dir: Optional[Path | str] = None,
        ip_file: Optional[Path | str] = None,
        result_file: Optional[Path | str] = None,
        test_urls: Optional[list[str] | tuple[str, ...]] = None,
    ) -> None:
        self.cfst_dir = _resolve_cfst_dir(cfst_dir)
        self.cfst_exe = self.cfst_dir / "cfst.exe"
        self.ip_file = Path(ip_file) if ip_file else self.cfst_dir / "ip.txt"
        self.result_file = (
            Path(result_file) if result_file else self.cfst_dir / "result_cf.csv"
        )
        self.test_urls = list(test_urls or CF_TEST_URLS)
        self.current_url_index = 0

    @property
    def test_url(self) -> str:
        """当前尝试使用的测速地址。"""

        if not self.test_urls:
            return CF_TEST_URLS[0]

        index = min(self.current_url_index, len(self.test_urls) - 1)
        return self.test_urls[index]

    def next_test_url(self) -> bool:
        """切换到下一个测速地址；已到末尾时返回 False。"""

        if self.current_url_index >= len(self.test_urls) - 1:
            return False

        self.current_url_index += 1
        print(f"[CDN] 切换测速地址: {self.test_url}")
        return True

    def ensure_cfst(self) -> bool:
        """确认 cfst.exe 存在，并确保 IP 列表文件可用。"""

        if not self.cfst_exe.is_file():
            print(f"[CDN] 缺少 cfst.exe: {self.cfst_exe}")
            print(
                "[CDN] 可从 https://github.com/XIU2/CloudflareSpeedTest "
                "获取后放到 cfst 目录"
            )
            return False

        if not self.ip_file.is_file():
            self._create_default_ip_list()

        return True

    def _create_default_ip_list(self) -> None:
        """IP 文件缺失时写入内置精简 IP 段。"""
        self.ip_file.parent.mkdir(parents=True, exist_ok=True)
        text = "\n".join(CF_DEFAULT_IP_RANGES) + "\n"
        self.ip_file.write_text(text, encoding="utf-8")
        print(f"[CDN] 已创建默认 Cloudflare IP 列表: {self.ip_file}")

    def build_arguments(
        self,
        out_file: Path,
        quick_mode: bool = False,
        test_url: Optional[str] = None,
    ) -> list[str]:
        """构建 cfst 参数。

        quick_mode 使用 ``-dd`` 关闭下载测速，只比较延迟；完整模式会指定测速
        地址、下载节点数量与单节点测速时长。
        """
        args = [
            "-f",
            str(self.ip_file),
            "-t",
            "1" if quick_mode else "2",
            "-p",
            "1",
            "-o",
            str(out_file),
        ]

        if quick_mode:
            args.append("-dd")
        else:
            args.extend(
                [
                    "-url",
                    test_url or self.test_url,
                    "-dn",
                    "10",
                    "-dt",
                    "3",
                ]
            )

        return args

    def parse_result(self, result_file: Optional[Path] = None) -> Optional[CfstResult]:
        """解析 cfst 输出的 CSV，返回第一条有效 IP 的结果。

        CSV 列顺序为：IP、已发送、已接收、丢包率、平均延迟、下载速度(MB/s)、
        地区码。解析时优先按表头名称定位列，兼容列顺序变化。
        """
        path = Path(result_file) if result_file else self.result_file

        if not path.is_file():
            return None

        try:
            raw = path.read_bytes()
        except OSError as exc:
            print(f"[CDN] 读取 cfst 结果失败: {exc}")
            return None

        text = raw.decode("utf-8-sig", errors="replace")
        rows = list(csv.reader(text.splitlines()))

        if not rows:
            return None

        indexes = self._resolve_columns(rows)
        start_row = 1 if self._looks_like_header(rows[0]) else 0

        for row in rows[start_row:]:
            result = self._parse_row(row, indexes)

            if result is not None:
                return result

        return None

    @staticmethod
    def _looks_like_header(row: list[str]) -> bool:
        """根据首行内容判断是否为结果表头。"""
        joined = ",".join(row).lower()
        return "ip" in joined or "丢包" in joined or "延迟" in joined

    @staticmethod
    def _resolve_columns(rows: list[list[str]]) -> dict[str, int]:
        """根据表头名称确定各字段列索引，失败时回退默认顺序。"""
        indexes = {
            "ip": 0,
            "sent": 1,
            "received": 2,
            "loss": 3,
            "latency": 4,
            "speed": 5,
            "region": 6,
        }

        if not rows or not CfstRunner._looks_like_header(rows[0]):
            return indexes

        for index, raw_name in enumerate(rows[0]):
            name = str(raw_name).strip().lower()

            if name == "ip" or name.startswith("ip"):
                indexes["ip"] = index
            elif "发送" in name:
                indexes["sent"] = index
            elif "接收" in name:
                indexes["received"] = index
            elif "丢包" in name:
                indexes["loss"] = index
            elif "延迟" in name:
                indexes["latency"] = index
            elif "下载" in name or "速度" in name:
                indexes["speed"] = index
            elif "地区" in name:
                indexes["region"] = index

        return indexes

    @staticmethod
    def _parse_row(row: list[str], indexes: dict[str, int]) -> Optional[CfstResult]:
        """把单行 CSV 转为结果对象；非法行返回 None。"""
        max_index = max(indexes.values())

        if len(row) <= max_index:
            return None

        ip = row[indexes["ip"]].strip()

        if not _is_valid_ip(ip):
            return None

        return CfstResult(
            ip=ip,
            avg_latency_ms=_safe_float(row[indexes["latency"]]),
            download_mbps=_safe_float(row[indexes["speed"]]),
            loss_rate=_safe_float(row[indexes["loss"]]),
            region=row[indexes["region"]].strip(),
            sent=_safe_int(row[indexes["sent"]]),
            received=_safe_int(row[indexes["received"]]),
        )

    async def run_async(
        self,
        log_callback: Optional[Callable[[str], None]] = None,
        progress_callback: Optional[Callable[[int, int], None]] = None,
        quick_mode: bool = False,
        timeout: float = 120.0,
        cancel_event: Optional[threading.Event] = None,
    ) -> Optional[CfstResult]:
        """运行 Cloudflare 测速；地址失败或速度过低时自动切换下一个地址。"""

        if not self.ensure_cfst():
            return None

        self.current_url_index = 0
        last_result: Optional[CfstResult] = None
        total_urls = max(1, len(self.test_urls))

        for attempt in range(total_urls):
            if cancel_event is not None and cancel_event.is_set():
                _emit_log("[CFST] 已取消 Cloudflare 测速", log_callback)
                return None

            _emit_log(
                f"[CFST] 第 {attempt + 1}/{total_urls} 次测速: {self.test_url}",
                log_callback,
            )
            result = await self._run_single_with_timeout(
                log_callback=log_callback,
                progress_callback=progress_callback,
                quick_mode=quick_mode,
                timeout=timeout,
                cancel_event=cancel_event,
            )

            if result is not None:
                last_result = result

            if cancel_event is not None and cancel_event.is_set():
                return None

            # 完整模式下载速度为 0 说明该测速地址不可用，需要换下一个地址重试。
            if result is not None and (quick_mode or result.download_mbps > 0.1):
                return result

            if attempt < total_urls - 1:
                if not self.next_test_url():
                    break

                _emit_log("[CFST] 当前测速地址结果异常，尝试下一个地址", log_callback)

        return last_result

    async def _run_single_with_timeout(
        self,
        log_callback: Optional[Callable[[str], None]],
        progress_callback: Optional[Callable[[int, int], None]],
        quick_mode: bool,
        timeout: float,
        cancel_event: Optional[threading.Event],
    ) -> Optional[CfstResult]:
        """给单次 cfst 执行加上总超时。"""

        try:
            return await asyncio.wait_for(
                self._run_single(
                    log_callback=log_callback,
                    progress_callback=progress_callback,
                    quick_mode=quick_mode,
                    cancel_event=cancel_event,
                ),
                timeout=timeout,
            )
        except asyncio.TimeoutError:
            _emit_log(f"[CFST] 测速超时（{timeout:.0f} 秒）", log_callback)
            return None
        except (OSError, ValueError, RuntimeError) as exc:
            _emit_log(
                f"[CFST] 测速失败: {type(exc).__name__}: {exc}",
                log_callback,
            )
            return None

    async def _run_single(
        self,
        log_callback: Optional[Callable[[str], None]],
        progress_callback: Optional[Callable[[int, int], None]],
        quick_mode: bool,
        cancel_event: Optional[threading.Event],
    ) -> Optional[CfstResult]:
        """执行一次 cfst 进程，实时转发日志和进度并解析结果文件。"""
        out_file = self.result_file

        try:
            if out_file.exists():
                out_file.unlink()
        except OSError as exc:
            _emit_log(f"[CFST] 清理旧结果文件失败: {exc}", log_callback)

        args = self.build_arguments(out_file, quick_mode, self.test_url)
        _emit_log(f"[CFST] 启动: {self.cfst_exe} {' '.join(args)}", log_callback)

        process = await asyncio.create_subprocess_exec(
            str(self.cfst_exe),
            *args,
            cwd=str(self.cfst_dir),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW,
        )
        loop = asyncio.get_running_loop()
        deadline = loop.time() + (120.0 if not quick_mode else 90.0)
        buffer = b""
        cancelled = False
        timed_out = False

        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break

                remaining = deadline - loop.time()

                if remaining <= 0:
                    timed_out = True
                    break

                try:
                    chunk = await asyncio.wait_for(
                        process.stdout.read(256),
                        timeout=min(0.25, remaining),
                    )
                except asyncio.TimeoutError:
                    continue

                if not chunk:
                    break

                buffer += chunk
                parts = re.split(rb"[\r\n]+", buffer)
                buffer = parts.pop()

                for raw_line in parts:
                    self._handle_output_line(
                        raw_line,
                        log_callback,
                        progress_callback,
                    )

            if buffer.strip():
                self._handle_output_line(buffer, log_callback, progress_callback)
        finally:
            if cancelled or timed_out or process.returncode is None:
                await _stop_process(process)

        if cancelled:
            _emit_log("[CFST] 已取消当前测速", log_callback)
            return None

        if timed_out:
            _emit_log("[CFST] 进程执行超时，已结束", log_callback)
            return None

        if process.returncode not in (0, None):
            _emit_log(
                f"[CFST] 进程退出码 {process.returncode}，仍尝试读取结果文件",
                log_callback,
            )

        result = self.parse_result(out_file)

        if result is None:
            _emit_log("[CFST] 未解析到有效测速结果", log_callback)

        return result

    @staticmethod
    def _handle_output_line(
        raw_line: bytes,
        log_callback: Optional[Callable[[str], None]],
        progress_callback: Optional[Callable[[int, int], None]],
    ) -> None:
        """把 cfst 一行输出转为日志，并尝试提取进度数字。"""
        text = _decode_bytes(raw_line).strip()

        if not text:
            return

        _emit_log(f"[CFST] {text}", log_callback)
        match = re.search(r"(\d+)\s*/\s*(\d+)", text)

        if not match:
            return

        current = _safe_int(match.group(1))
        total = _safe_int(match.group(2))

        if total > 0 and 0 <= current <= total:
            _call_callback(progress_callback, current, total)


# ============== CloudFront 候选 IP 与 DNS 解析 ==============

def sample_cloudfront_fallback_ips(
    max_total: int = DEFAULT_MAX_CANDIDATES,
    per_range: int = 3,
    ranges: Optional[list[str] | tuple[str, ...]] = None,
    seed: Optional[int] = None,
) -> list[str]:
    """从 CloudFront IP 段随机抽样候选公网 IPv4。

    直接对整数区间采样，避免把 /14 之类大网段展开成几十万个主机地址。
    """
    rng = random.Random(seed)
    result: list[str] = []
    seen: set[str] = set()
    source_ranges = ranges or CFRONT_IP_RANGES

    for cidr in source_ranges:
        try:
            network = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue

        if not isinstance(network, ipaddress.IPv4Network):
            continue

        first = int(network.network_address) + 1
        last = int(network.broadcast_address) - 1

        if last < first:
            continue

        count = min(max(1, per_range), last - first + 1)
        picks: set[int] = set()
        attempts = 0

        while len(picks) < count and attempts < count * 6:
            picks.add(rng.randint(first, last))
            attempts += 1

        for value in picks:
            address = ipaddress.IPv4Address(value)
            text = str(address)

            if not address.is_global or text in seen:
                continue

            seen.add(text)
            result.append(text)

    rng.shuffle(result)
    return result[: max(0, max_total)]


def generate_cfront_fallback_ips(max_total: int = 50) -> list[str]:
    """兼容旧函数名：生成 CloudFront 备选 IP 列表。"""
    return sample_cloudfront_fallback_ips(max_total=max_total, per_range=3)


class DnsResolver:
    """多来源 DNS 解析器：聚合系统 DNS 与多个 DoH 的 A 记录。"""

    def __init__(
        self,
        sources: Optional[list[dict[str, Any]] | tuple[dict[str, Any], ...]] = None,
        max_candidates: int = DEFAULT_MAX_CANDIDATES,
        use_fallback: bool = True,
        fallback_ranges: Optional[list[str] | tuple[str, ...]] = None,
    ) -> None:
        self.sources = [dict(source) for source in (sources or DOH_SOURCES)]
        self.max_candidates = max(1, int(max_candidates))
        self.use_fallback = use_fallback
        self.fallback_ranges = fallback_ranges

    async def resolve(
        self,
        domain: str,
        log_callback: Optional[Callable[[str], None]] = None,
    ) -> list[str]:
        """并行查询所有 DNS 来源，去重后返回候选 IP。"""

        if not domain:
            return []

        tasks = [
            self._resolve_source(source, domain, log_callback)
            for source in self.sources
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        candidates: list[str] = []
        seen: set[str] = set()

        for source, result in zip(self.sources, results):
            name = str(source.get("name") or "DNS")

            if isinstance(result, Exception):
                _emit_log(f"[DNS] {name} 解析异常: {result}", log_callback)
                continue

            ips = [ip for ip in result if _is_public_ipv4(ip)]
            _emit_log(f"[DNS] {name} 返回 {len(ips)} 个 IPv4", log_callback)

            for ip in ips:
                if ip in seen:
                    continue

                seen.add(ip)
                candidates.append(ip)

        if not candidates and self.use_fallback:
            _emit_log(
                f"[DNS] {domain} 解析不到可用 IP，改用内置 CloudFront IP 段抽样",
                log_callback,
            )
            candidates = sample_cloudfront_fallback_ips(
                max_total=self.max_candidates,
                ranges=self.fallback_ranges,
            )

        if len(candidates) > self.max_candidates:
            candidates = candidates[: self.max_candidates]

        return candidates

    async def get_candidates(self, domain: str) -> list[str]:
        """兼容旧接口：返回域名候选 IP。"""
        return await self.resolve(domain)

    async def _resolve_source(
        self,
        source: dict[str, Any],
        domain: str,
        log_callback: Optional[Callable[[str], None]],
    ) -> list[str]:
        """按来源类型分派到系统 DNS 或 DoH。"""
        name = str(source.get("name") or "DNS")
        source_type = str(source.get("type") or "system").lower()
        timeout = _safe_float(source.get("timeout"), 3.0) or 3.0

        if source_type == "system":
            return await self.resolve_system(domain, timeout, log_callback)

        url = str(source.get("url") or "").strip()

        if source_type != "doh" or not url:
            _emit_log(f"[DNS] 忽略无效来源配置: {name}", log_callback)
            return []

        return await self.resolve_doh(
            name=name,
            domain=domain,
            url=url,
            timeout=timeout,
            log_callback=log_callback,
        )

    async def resolve_system(
        self,
        domain: str,
        timeout: float = 3.0,
        log_callback: Optional[Callable[[str], None]] = None,
    ) -> list[str]:
        """使用系统 getaddrinfo 解析 IPv4。"""
        loop = asyncio.get_running_loop()

        def _lookup() -> list[str]:
            """在线程池中执行阻塞的系统 DNS 查询。"""
            infos = socket.getaddrinfo(
                domain,
                443,
                socket.AF_INET,
                socket.SOCK_STREAM,
            )
            return [str(item[4][0]) for item in infos if item[4]]

        try:
            ips = await asyncio.wait_for(
                loop.run_in_executor(None, _lookup),
                timeout=timeout,
            )
        except (asyncio.TimeoutError, OSError, ValueError) as exc:
            _emit_log(f"[DNS] 系统 DNS 解析 {domain} 失败: {exc}", log_callback)
            return []

        return list(dict.fromkeys(ips))

    async def resolve_doh(
        self,
        name: str,
        domain: str,
        url: str,
        timeout: float = 3.0,
        log_callback: Optional[Callable[[str], None]] = None,
    ) -> list[str]:
        """通过 DoH JSON API 解析 A 记录。"""
        query = urllib.parse.urlencode({"name": domain, "type": "A"})
        separator = "&" if "?" in url else "?"
        query_url = f"{url}{separator}{query}"
        loop = asyncio.get_running_loop()

        def _query() -> list[str]:
            """在线程池中发起 DoH GET 请求并解析 JSON。"""
            request = urllib.request.Request(
                query_url,
                headers={
                    "Accept": "application/dns-json",
                    "User-Agent": "LLC-BABEL-Python/2.0",
                },
                method="GET",
            )
            context = _unverified_ssl_context()

            with urllib.request.urlopen(
                request,
                timeout=timeout,
                context=context,
            ) as response:
                payload = json.loads(response.read().decode("utf-8"))

            status = _safe_int(payload.get("Status"), 0)

            if status != 0:
                raise ValueError(f"DoH DNS Status 为 {status}")

            ips: list[str] = []

            for answer in payload.get("Answer") or []:
                if not isinstance(answer, dict):
                    continue

                if answer.get("type") != 1:
                    continue

                value = str(answer.get("data") or "").strip()

                if _is_public_ipv4(value):
                    ips.append(value)

            return ips

        try:
            ips = await asyncio.wait_for(
                loop.run_in_executor(None, _query),
                timeout=timeout + 0.5,
            )
        except (
            asyncio.TimeoutError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            json.JSONDecodeError,
        ) as exc:
            _emit_log(f"[DNS] {name} 解析 {domain} 失败: {exc}", log_callback)
            return []

        return list(dict.fromkeys(ips))


# ============== CloudFront HTTPS 探针与优选器 ==============

class CloudFrontProbe:
    """通过自定义 SNI 直连指定 IP，测量 CloudFront HTTPS 响应延迟。"""

    def __init__(self, timeout: float = DEFAULT_PROBE_TIMEOUT) -> None:
        self.timeout = max(0.5, float(timeout))

    async def probe(self, domain: str, ip: str, probe_url: str) -> ProbeResult:
        """探测单个 IP；网络失败返回 success=False 而不是向上抛异常。"""
        started = time.perf_counter()
        writer: Optional[asyncio.StreamWriter] = None

        try:
            parsed = urllib.parse.urlparse(probe_url)
            host = parsed.hostname or domain

            if not host:
                raise ValueError("探针域名不能为空")

            port = parsed.port or 443
            path = parsed.path or "/"

            if parsed.query:
                path = f"{path}?{parsed.query}"

            # 证书策略与项目保持一致：不校验证书，但 TLS 握手的 SNI 必须是对应域名。
            context = _unverified_ssl_context()
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(
                    ip,
                    port,
                    ssl=context,
                    server_hostname=host,
                ),
                timeout=self.timeout,
            )

            request = (
                f"GET {path} HTTP/1.1\r\n"
                f"Host: {host}\r\n"
                "User-Agent: LLC-BABEL-Python/2.0\r\n"
                "Accept: */*\r\n"
                "Connection: close\r\n\r\n"
            )
            writer.write(request.encode("ascii", errors="ignore"))
            await asyncio.wait_for(writer.drain(), timeout=self.timeout)

            response = bytearray()

            while b"\r\n\r\n" not in response and len(response) < 32768:
                chunk = await asyncio.wait_for(
                    reader.read(4096),
                    timeout=self.timeout,
                )

                if not chunk:
                    break

                response.extend(chunk)

            elapsed_ms = (time.perf_counter() - started) * 1000
            status_line = bytes(response).split(b"\r\n", 1)[0]
            match = re.match(rb"HTTP/\d(?:\.\d)?\s+(\d{3})", status_line)

            if not match:
                return ProbeResult(
                    ip=ip,
                    success=False,
                    latency_ms=elapsed_ms,
                    status_code=None,
                    error="未收到有效 HTTP 状态行",
                )

            status_code = int(match.group(1))
            success = 200 <= status_code < 400
            return ProbeResult(
                ip=ip,
                success=success,
                latency_ms=elapsed_ms,
                status_code=status_code,
                error=None if success else f"HTTP {status_code}",
            )
        except asyncio.TimeoutError:
            return ProbeResult(
                ip=ip,
                success=False,
                latency_ms=(time.perf_counter() - started) * 1000,
                error="Timeout",
            )
        except (OSError, ssl.SSLError, ValueError, UnicodeError) as exc:
            return ProbeResult(
                ip=ip,
                success=False,
                latency_ms=(time.perf_counter() - started) * 1000,
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            if writer is not None:
                writer.close()

                with suppress(OSError, RuntimeError, ssl.SSLError):
                    # 连接关闭失败只影响资源回收，不影响已经得到的探测结果。
                    await writer.wait_closed()


class CloudFrontOptimizer:
    """CloudFront 端点优选器：资格赛筛选延迟，决赛多次探测取中位数。"""

    def __init__(
        self,
        endpoints: Optional[dict[str, dict[str, str]]] = None,
        resolver: Optional[DnsResolver] = None,
        probe: Optional[CloudFrontProbe] = None,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        finalist_count: int = DEFAULT_FINALIST_COUNT,
        final_attempts: int = DEFAULT_FINAL_ATTEMPTS,
        log_callback: Optional[Callable[[str], None]] = None,
    ) -> None:
        self.endpoints = endpoints or CFRONT_ENDPOINTS
        self.resolver = resolver or DnsResolver()
        self.probe = probe or CloudFrontProbe()
        self.max_concurrency = max(1, int(max_concurrency))
        self.finalist_count = max(1, int(finalist_count))
        self.final_attempts = max(1, int(final_attempts))
        self.log_callback = log_callback

    async def optimize_endpoint(
        self,
        name: str,
        domain: str,
        probe_url: str,
        progress_callback: Optional[Callable[[str, int, int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        log_callback: Optional[Callable[[str], None]] = None,
    ) -> Optional[CloudFrontSelection]:
        """优选单个 CloudFront 域名，返回延迟最稳定的 IP。"""
        log = log_callback or self.log_callback
        _emit_log(f"[CloudFront] 开始优选 {name}: {domain}", log)

        candidates = await self.resolver.resolve(domain, log_callback=log)

        if cancel_event is not None and cancel_event.is_set():
            _emit_log(f"[CloudFront] {domain} 优选已取消", log)
            return None

        if not candidates:
            _emit_log(f"[CloudFront] {domain} 没有可用候选 IP", log)
            return None

        _emit_log(
            f"[CloudFront] {domain} 共 {len(candidates)} 个候选 IP，进入资格赛",
            log,
        )
        qualification = await self._run_qualification(
            domain=domain,
            probe_url=probe_url,
            candidates=candidates,
            progress_callback=progress_callback,
            log_callback=log,
            cancel_event=cancel_event,
        )

        if qualification is None:
            return None

        if not qualification:
            _emit_log(
                f"[CloudFront] {domain} 没有 IP 通过资格赛，请检查本地网络",
                log,
            )
            return None

        qualification.sort(key=lambda item: item.latency_ms)
        finalists = qualification[: self.finalist_count]
        _emit_log(
            f"[CloudFront] {domain} 有 {len(finalists)} 个 IP 进入决赛",
            log,
        )
        best = await self._run_finals(
            name=name,
            domain=domain,
            probe_url=probe_url,
            finalists=finalists,
            log_callback=log,
            cancel_event=cancel_event,
        )

        if best is None:
            return None

        _emit_log(
            (
                f"[CloudFront] {domain} 最优 IP: {best.ip}，"
                f"中位延迟 {best.median_latency_ms:.1f}ms，"
                f"最差延迟 {best.worst_latency_ms:.1f}ms，"
                f"成功 {best.success_count}/{best.attempts}"
            ),
            log,
        )
        return best

    async def _run_qualification(
        self,
        domain: str,
        probe_url: str,
        candidates: list[str],
        progress_callback: Optional[Callable[[str, int, int], None]],
        log_callback: Optional[Callable[[str], None]],
        cancel_event: Optional[threading.Event],
    ) -> Optional[list[ProbeResult]]:
        """并发探测全部候选 IP，返回通过的结果；取消时返回 None。"""
        semaphore = asyncio.Semaphore(self.max_concurrency)

        async def _limited_probe(ip: str) -> ProbeResult:
            """限制并发数的单 IP 探针。"""

            async with semaphore:
                return await self.probe.probe(domain, ip, probe_url)

        tasks = [asyncio.create_task(_limited_probe(ip)) for ip in candidates]
        successes: list[ProbeResult] = []
        completed = 0
        cancelled = False

        try:
            for future in asyncio.as_completed(tasks):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break

                result = await future
                completed += 1

                if result.success:
                    successes.append(result)

                _call_callback(progress_callback, domain, completed, len(candidates))

                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
        finally:
            pending = [task for task in tasks if not task.done()]

            if pending:
                for task in pending:
                    task.cancel()

                await asyncio.gather(*pending, return_exceptions=True)

        if cancelled:
            _emit_log(f"[CloudFront] {domain} 资格赛已取消", log_callback)
            return None

        return successes

    async def _run_finals(
        self,
        name: str,
        domain: str,
        probe_url: str,
        finalists: list[ProbeResult],
        log_callback: Optional[Callable[[str], None]],
        cancel_event: Optional[threading.Event],
    ) -> Optional[CloudFrontSelection]:
        """对入围 IP 多次探测，按中位延迟选出最优节点。"""
        required_success = min(2, self.final_attempts)
        final_results: list[CloudFrontSelection] = []

        for candidate in finalists:
            if cancel_event is not None and cancel_event.is_set():
                _emit_log(f"[CloudFront] {domain} 决赛已取消", log_callback)
                return None

            latencies: list[float] = []
            success_count = 0

            for _attempt in range(self.final_attempts):
                if cancel_event is not None and cancel_event.is_set():
                    _emit_log(f"[CloudFront] {domain} 决赛已取消", log_callback)
                    return None

                result = await self.probe.probe(domain, candidate.ip, probe_url)

                if not result.success:
                    continue

                latencies.append(result.latency_ms)
                success_count += 1

            if success_count < required_success or not latencies:
                continue

            final_results.append(
                CloudFrontSelection(
                    domain=domain,
                    ip=candidate.ip,
                    median_latency_ms=statistics.median(latencies),
                    worst_latency_ms=max(latencies),
                    success_count=success_count,
                    endpoint=name,
                    attempts=self.final_attempts,
                )
            )

        if not final_results:
            _emit_log(f"[CloudFront] {domain} 没有 IP 通过决赛", log_callback)
            return None

        final_results.sort(
            key=lambda item: (
                item.median_latency_ms,
                item.worst_latency_ms,
                -item.success_count,
            )
        )
        return final_results[0]

    async def optimize_all(
        self,
        progress_callback: Optional[Callable[[str, int, int], None]] = None,
        cancel_event: Optional[threading.Event] = None,
        log_callback: Optional[Callable[[str], None]] = None,
    ) -> dict[str, CloudFrontSelection]:
        """逐个优选全部 CloudFront 端点。"""
        log = log_callback or self.log_callback
        results: dict[str, CloudFrontSelection] = {}

        for name, config in self.endpoints.items():
            if cancel_event is not None and cancel_event.is_set():
                break

            domain = str(config.get("domain") or "").strip()
            probe_url = str(config.get("probe_url") or "").strip()

            if not domain or not probe_url:
                _emit_log(f"[CloudFront] 端点 {name} 配置不完整，跳过", log)
                continue

            result = await self.optimize_endpoint(
                name=name,
                domain=domain,
                probe_url=probe_url,
                progress_callback=progress_callback,
                cancel_event=cancel_event,
                log_callback=log,
            )

            if result is not None:
                results[name] = result

        return results


# ============== hosts 管理 ==============

def get_hosts_path() -> Path:
    """返回当前系统 hosts 文件路径。"""

    if platform.system() == "Windows":
        system_root = os.environ.get("SystemRoot", "C:\\Windows")
        return Path(system_root) / "System32" / "drivers" / "etc" / "hosts"

    return Path("/etc/hosts")


def get_backup_path(hosts_path: Optional[Path | str] = None) -> Path:
    """返回 hosts 备份文件路径。"""
    path = Path(hosts_path) if hosts_path else get_hosts_path()
    return path.parent / "hosts.llcbabel.bak"


def is_admin() -> bool:
    """判断当前进程是否具备管理员/root 权限。"""

    if platform.system() == "Windows":
        try:
            import ctypes

            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except (AttributeError, OSError):
            return False

    geteuid = getattr(os, "geteuid", None)
    return bool(geteuid and geteuid() == 0)


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    """原子写入文件；失败时清理同目录临时文件，避免半截内容污染目标。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    temp_path = Path(temp_name)

    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())

        try:
            if path.exists():
                shutil.copymode(str(path), str(temp_path))
        except OSError:
            pass

        os.replace(str(temp_path), str(path))
    except BaseException:
        with suppress(OSError):
            temp_path.unlink()

        raise


def _replace_managed_block(
    lines: list[str],
    start_marker: str,
    end_marker: str,
    entries: list[str],
) -> list[str]:
    """替换或追加一个受管 hosts 区块，同时清理不完整的孤立标记。"""
    result: list[str] = []
    block_written = False
    index = 0

    while index < len(lines):
        stripped = lines[index].strip()

        if stripped == start_marker:
            end_index = -1

            for probe_index in range(index + 1, len(lines)):
                if lines[probe_index].strip() == end_marker:
                    end_index = probe_index
                    break

            if not block_written and end_index >= 0:
                result.append(start_marker)
                result.extend(entries)
                result.append(end_marker)
                block_written = True
                index = end_index + 1
                continue

            # 已有完整区块或重复起始标记：跳过旧区块，最后统一补写完整区块。
            index = end_index + 1 if end_index >= 0 else index + 1
            continue

        if stripped == end_marker:
            index += 1
            continue

        result.append(lines[index])
        index += 1

    if not block_written:
        while result and not result[-1].strip():
            result.pop()

        if result:
            result.append("")

        result.append(start_marker)
        result.extend(entries)
        result.append(end_marker)

    return result


class HostsManager:
    """受管 hosts 区块管理器：备份、写入、还原与条目查看。"""

    def __init__(
        self,
        hosts_path: Optional[Path | str] = None,
        backup_path: Optional[Path | str] = None,
        markers: Optional[dict[str, tuple[str, str]]] = None,
        cf_domains: Optional[list[str] | tuple[str, ...]] = None,
        endpoints: Optional[dict[str, dict[str, str]]] = None,
    ) -> None:
        self.hosts_path = Path(hosts_path) if hosts_path else get_hosts_path()
        self.backup_path = (
            Path(backup_path)
            if backup_path
            else self.hosts_path.parent / "hosts.llcbabel.bak"
        )
        self.markers = dict(markers or HOSTS_MARKERS)
        self.cf_domains = tuple(cf_domains or CF_DOMAINS)
        self.endpoints = dict(endpoints or CFRONT_ENDPOINTS)
        self._last_error = ""

    @property
    def last_error(self) -> str:
        """最近一次操作失败的原因。"""
        return self._last_error

    def _read_lines(self) -> list[str]:
        """读取 hosts 文本；文件不存在时返回空列表。"""

        if not self.hosts_path.exists():
            return []

        raw = self.hosts_path.read_bytes()
        return raw.decode("utf-8-sig", errors="replace").splitlines()

    def read_hosts(self) -> list[str]:
        """兼容旧接口：读取 hosts 行，失败时返回空列表。"""

        try:
            return self._read_lines()
        except OSError as exc:
            self._last_error = f"读取 hosts 失败: {exc}"
            print(f"[CDN] {self._last_error}")
            return []

    @staticmethod
    def extract_managed_block(
        lines: list[str],
        start_marker: str,
        end_marker: str,
    ) -> tuple[int, int]:
        """兼容旧接口：返回受管区块起止行号，未找到返回 (-1, -1)。"""
        start_index = -1
        end_index = -1

        for index, line in enumerate(lines):
            stripped = line.strip()

            if stripped == start_marker:
                start_index = index
            elif stripped == end_marker and start_index >= 0:
                end_index = index
                break

        return start_index, end_index

    @staticmethod
    def update_managed_block(
        lines: list[str],
        start_marker: str,
        end_marker: str,
        entries: list[str],
    ) -> list[str]:
        """兼容旧接口：更新单个受管区块后返回新的行列表。"""
        return _replace_managed_block(lines, start_marker, end_marker, entries)

    def _build_cloudfront_entries(
        self,
        cloudfront_results: Optional[dict[str, Any]],
    ) -> list[str]:
        """把优选结果转换为 hosts 条目，失败域名不会残留旧映射。"""

        if not cloudfront_results:
            return []

        entries: list[str] = []
        used_domains: set[str] = set()

        for name, config in self.endpoints.items():
            domain = str(config.get("domain") or "").strip()

            if not domain or domain in used_domains:
                continue

            value = cloudfront_results.get(name)

            if value is None:
                value = cloudfront_results.get(domain)

            if value is None:
                continue

            if isinstance(value, CloudFrontSelection):
                ip = value.ip
            elif isinstance(value, dict):
                ip = str(value.get("ip") or "").strip()
            else:
                ip = str(getattr(value, "ip", "") or "").strip()

            if not _is_valid_ip(ip):
                continue

            used_domains.add(domain)
            entries.append(f"{ip} {domain}")

        return entries

    def _parse_blocks(self, lines: list[str]) -> dict[str, list[str]]:
        """解析当前 hosts 中各个受管区块的条目。"""
        result = {key: [] for key in self.markers}
        start_to_key = {
            markers[0]: key for key, markers in self.markers.items()
        }
        end_to_key = {
            markers[1]: key for key, markers in self.markers.items()
        }
        active_key: Optional[str] = None

        for line in lines:
            stripped = line.strip()

            if stripped in start_to_key:
                active_key = start_to_key[stripped]
                continue

            if stripped in end_to_key:
                if end_to_key[stripped] == active_key:
                    active_key = None

                continue

            if active_key is not None and stripped:
                result[active_key].append(stripped)

        return result

    def create_backup(self) -> bool:
        """把当前 hosts 复制到备份文件；已有备份时保留最初的干净副本。"""

        if not self.hosts_path.exists():
            self._last_error = ""
            return True

        if self.backup_path.exists():
            self._last_error = ""
            return True

        try:
            shutil.copy2(self.hosts_path, self.backup_path)
            self._last_error = ""
            return True
        except OSError as exc:
            self._last_error = f"创建 hosts 备份失败: {exc}"
            print(f"[CDN] {self._last_error}")
            return False

    def write_hosts(
        self,
        cf_ip: Optional[str] = None,
        cloudfront_results: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """写入受管区块；未成功的域名会被清空以回退系统 DNS。"""

        if cf_ip is not None and not isinstance(cf_ip, str):
            cf_ip = str(getattr(cf_ip, "ip", "") or "")

        cf_ip_text = str(cf_ip or "").strip()

        if cf_ip_text and not _is_valid_ip(cf_ip_text):
            return {
                "ok": False,
                "error": f"Cloudflare IP 无效: {cf_ip_text}",
                "hosts_path": str(self.hosts_path),
            }

        cf_entries = (
            [f"{cf_ip_text} {domain}" for domain in self.cf_domains]
            if cf_ip_text
            else []
        )
        cloudfront_entries = self._build_cloudfront_entries(cloudfront_results)

        try:
            lines = self._read_lines()
        except OSError as exc:
            return {
                "ok": False,
                "error": f"读取 hosts 失败: {exc}",
                "hosts_path": str(self.hosts_path),
            }

        if not self.create_backup():
            return {
                "ok": False,
                "error": self._last_error or "创建 hosts 备份失败",
                "hosts_path": str(self.hosts_path),
                "backup_path": str(self.backup_path),
            }

        cf_start, cf_end = self.markers["cf"]
        amazon_start, amazon_end = self.markers["amazon"]
        lines = _replace_managed_block(lines, cf_start, cf_end, cf_entries)
        lines = _replace_managed_block(
            lines,
            amazon_start,
            amazon_end,
            cloudfront_entries,
        )

        try:
            _atomic_write_bytes(
                self.hosts_path,
                ("\n".join(lines) + "\n").encode("utf-8"),
            )
        except OSError as exc:
            hint = "（请以管理员身份运行）" if isinstance(exc, PermissionError) else ""
            return {
                "ok": False,
                "error": f"写入 hosts 失败{hint}: {exc}",
                "hosts_path": str(self.hosts_path),
                "backup_path": str(self.backup_path),
            }

        return {
            "ok": True,
            "message": "已更新 hosts 文件",
            "hosts_path": str(self.hosts_path),
            "backup_path": str(self.backup_path),
            "cf_entries": cf_entries,
            "cloudfront_entries": cloudfront_entries,
        }

    def restore_backup(self) -> dict[str, Any]:
        """用最近一次备份还原 hosts 文件。"""

        if not self.backup_path.is_file():
            return {
                "ok": False,
                "error": f"备份文件不存在: {self.backup_path}",
                "hosts_path": str(self.hosts_path),
                "backup_path": str(self.backup_path),
            }

        try:
            data = self.backup_path.read_bytes()
            _atomic_write_bytes(self.hosts_path, data)
        except OSError as exc:
            hint = "（请以管理员身份运行）" if isinstance(exc, PermissionError) else ""
            return {
                "ok": False,
                "error": f"还原 hosts 失败{hint}: {exc}",
                "hosts_path": str(self.hosts_path),
                "backup_path": str(self.backup_path),
            }

        return {
            "ok": True,
            "message": "已从备份还原 hosts 文件",
            "hosts_path": str(self.hosts_path),
            "backup_path": str(self.backup_path),
        }

    def inspect(self) -> dict[str, Any]:
        """返回当前 hosts 状态与受管条目，供前端展示。"""
        info: dict[str, Any] = {
            "hosts_path": str(self.hosts_path),
            "backup_path": str(self.backup_path),
            "exists": self.hosts_path.is_file(),
            "backup_exists": self.backup_path.is_file(),
            "is_admin": is_admin(),
            "entries": {key: [] for key in self.markers},
            "error": "",
        }

        try:
            lines = self._read_lines()
        except OSError as exc:
            info["error"] = f"读取 hosts 失败: {exc}"
            return info

        info["entries"] = self._parse_blocks(lines)
        return info

    def show_current(self) -> dict[str, Any]:
        """打印并返回当前受管 hosts 条目。"""
        info = self.inspect()
        print("\n" + "=" * 50)
        print(f"hosts 文件: {info['hosts_path']}")
        print(f"备份文件: {info['backup_path']} ({'存在' if info['backup_exists'] else '不存在'})")

        for key, title in (("cf", "Cloudflare CDN"), ("amazon", "CloudFront API")):
            entries = info["entries"].get(key) or []
            print(f"\n[{title}]")

            if entries:
                for entry in entries:
                    print(f"  {entry}")
            else:
                print("  (无)")

        print("=" * 50)
        return info


# ============== 优选编排、服务层与前端接口 ==============

def _normalize_mode(mode: str, quick: bool = False) -> tuple[bool, bool, bool]:
    """把模式名称规范化为 (跑 Cloudflare, 跑 CloudFront, 快速模式)。"""
    name = str(mode or "full").strip().lower()

    if name == "quick":
        return True, True, True

    if name in ("full", "all"):
        return True, True, bool(quick)

    if name in ("cf", "cf-only", "cloudflare"):
        return True, False, bool(quick)

    if name in ("cfront", "cfront-only", "cloudfront"):
        return False, True, False

    raise ValueError(f"不支持的优选模式: {mode}")


async def run_optimization(
    mode: str = "full",
    quick: bool = False,
    log_callback: Optional[Callable[[str], None]] = None,
    progress_callback: Optional[
        Callable[[str, int, int, str], None]
    ] = None,
    cancel_event: Optional[threading.Event] = None,
    cfst_dir: Optional[Path | str] = None,
) -> OptimizationOutcome:
    """执行一次完整或部分 CDN 优选，失败时保留已完成阶段的结果。"""
    run_cf, run_cfront, quick_mode = _normalize_mode(mode, quick)
    outcome = OptimizationOutcome()
    cancel = cancel_event or threading.Event()

    _emit_log(
        f"开始 CDN 优选（模式: {mode}，快速: {'是' if quick_mode else '否'}）",
        log_callback,
    )

    if run_cf:
        if cancel.is_set():
            outcome.cancelled = True
            return outcome

        _call_callback(progress_callback, "cloudflare", 0, 0, "")
        _emit_log("[阶段] Cloudflare CDN 优选", log_callback)
        runner = CfstRunner(cfst_dir=cfst_dir)

        def _cf_progress(current: int, total: int) -> None:
            """转发 cfst 进度并附带阶段名称。"""
            _call_callback(
                progress_callback,
                "cloudflare",
                current,
                total,
                "",
            )

        cf_result = await runner.run_async(
            log_callback=log_callback,
            progress_callback=_cf_progress,
            quick_mode=quick_mode,
            cancel_event=cancel,
        )

        if cancel.is_set():
            outcome.cf_result = cf_result
            outcome.cancelled = True
            _emit_log("[CDN] Cloudflare 阶段已取消", log_callback)
            return outcome

        outcome.cf_result = cf_result

        if cf_result is not None:
            _emit_log(
                (
                    f"[CDN] Cloudflare 最优 IP: {cf_result.ip}，"
                    f"延迟 {cf_result.avg_latency_ms:.2f}ms，"
                    f"速度 {cf_result.download_mbps:.2f}MB/s"
                ),
                log_callback,
            )
        else:
            _emit_log("[CDN] Cloudflare 未能获得可用 IP", log_callback)

    if run_cfront:
        if cancel.is_set():
            outcome.cancelled = True
            return outcome

        _call_callback(progress_callback, "cloudfront", 0, 0, "")
        _emit_log("[阶段] CloudFront API 优选", log_callback)
        optimizer = CloudFrontOptimizer()

        def _cfront_progress(domain: str, current: int, total: int) -> None:
            """转发 CloudFront 单域名探测进度。"""
            _call_callback(
                progress_callback,
                "cloudfront",
                current,
                total,
                domain,
            )

        cloudfront_results = await optimizer.optimize_all(
            progress_callback=_cfront_progress,
            cancel_event=cancel,
            log_callback=log_callback,
        )
        outcome.cloudfront_results = cloudfront_results

        if cancel.is_set():
            outcome.cancelled = True
            _emit_log("[CDN] CloudFront 阶段已取消", log_callback)
            return outcome

        if cloudfront_results:
            summary = "，".join(
                f"{name}={item.ip}"
                for name, item in cloudfront_results.items()
            )
            _emit_log(f"[CDN] CloudFront 优选完成: {summary}", log_callback)
        else:
            _emit_log("[CDN] CloudFront 未能获得可用节点", log_callback)

    return outcome


class CdnOptimizerService:
    """后台优选服务：管理任务线程、状态快照、日志与 hosts 应用。"""

    def __init__(
        self,
        hosts_path: Optional[Path | str] = None,
        cfst_dir: Optional[Path | str] = None,
    ) -> None:
        self._hosts_path = Path(hosts_path) if hosts_path else None
        self._cfst_dir = Path(cfst_dir) if cfst_dir else None
        self._lock = threading.RLock()
        self._listener: Optional[Callable[[str, Any], None]] = None
        self._cancel_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._logs: deque[str] = deque(maxlen=300)
        self._state: dict[str, Any] = {
            "status": "idle",
            "mode": "",
            "stage": "idle",
            "message": "尚未开始 CDN 优选",
            "error": "",
            "progress": {"current": 0, "total": 0, "domain": ""},
            "cf_result": None,
            "cloudfront_results": {},
            "started_at": None,
            "finished_at": None,
            "cancelled": False,
        }

    def set_event_listener(
        self,
        callback: Optional[Callable[[str, Any], None]],
    ) -> None:
        """设置前端事件回调 ``callback(event_name, payload)``。"""

        with self._lock:
            self._listener = callback

    def _emit_event(self, event: str, payload: Any) -> None:
        """在锁外触发事件回调，避免回调重入导致死锁。"""

        with self._lock:
            listener = self._listener

        if listener is None:
            return

        try:
            listener(event, payload)
        except Exception as exc:
            # 事件推送属于界面层，失败不能中断后台优选线程。
            print(f"[CDN] 推送事件 {event} 失败: {type(exc).__name__}: {exc}")

    def _append_log(self, line: str) -> None:
        """保存并推送一行已经带时间戳的日志。"""
        text = str(line or "")

        if not text:
            return

        with self._lock:
            self._logs.append(text)

        self._emit_event("cdn_optimizer_log", {"line": text})

    def _snapshot_locked(self) -> dict[str, Any]:
        """在已持有锁的前提下复制当前状态。"""
        state = dict(self._state)
        state["progress"] = dict(self._state.get("progress") or {})
        state["cf_result"] = (
            dict(self._state["cf_result"])
            if isinstance(self._state.get("cf_result"), dict)
            else None
        )
        state["cloudfront_results"] = {
            name: dict(value)
            for name, value in (self._state.get("cloudfront_results") or {}).items()
            if isinstance(value, dict)
        }
        state["logs"] = list(self._logs)
        return state

    def _hosts_manager(self) -> HostsManager:
        """创建绑定当前配置路径的 hosts 管理器。"""
        return HostsManager(hosts_path=self._hosts_path)

    def snapshot(self, include_hosts: bool = True) -> dict[str, Any]:
        """返回当前任务状态快照，默认附带 hosts 当前信息。"""

        with self._lock:
            state = self._snapshot_locked()

        if include_hosts:
            try:
                state["hosts"] = self._hosts_manager().inspect()
            except OSError as exc:
                state["hosts"] = {"error": f"读取 hosts 状态失败: {exc}"}

        return state

    def _mark_running(self, mode: str) -> None:
        """初始化一轮新任务的运行状态。"""

        with self._lock:
            self._logs.clear()
            self._state.update(
                {
                    "status": "running",
                    "mode": mode,
                    "stage": "starting",
                    "message": "正在准备 CDN 优选…",
                    "error": "",
                    "progress": {"current": 0, "total": 0, "domain": ""},
                    "cf_result": None,
                    "cloudfront_results": {},
                    "started_at": time.time(),
                    "finished_at": None,
                    "cancelled": False,
                }
            )

        self._emit_event(
            "cdn_optimizer_state",
            self.snapshot(include_hosts=False),
        )

    def _on_progress(
        self,
        stage: str,
        current: int,
        total: int,
        domain: str,
    ) -> None:
        """更新阶段与进度，并向前端推送进度事件。"""

        with self._lock:
            if stage == "cloudflare":
                if total > 0:
                    message = f"正在测速 Cloudflare CDN ({current}/{total})"
                else:
                    message = "正在准备 Cloudflare CDN 测速"
            else:
                if domain and total > 0:
                    message = f"正在探测 {domain} ({current}/{total})"
                elif domain:
                    message = f"正在探测 {domain}"
                else:
                    message = "正在准备 CloudFront API 优选"

            self._state["stage"] = stage
            self._state["message"] = message
            self._state["progress"] = {
                "current": int(current),
                "total": int(total),
                "domain": str(domain or ""),
            }
            payload = {
                "status": self._state["status"],
                "stage": stage,
                "current": int(current),
                "total": int(total),
                "domain": str(domain or ""),
                "message": message,
            }

        self._emit_event("cdn_optimizer_progress", payload)

    def _store_outcome(self, outcome: OptimizationOutcome) -> None:
        """把优选结果序列化进状态快照。"""

        with self._lock:
            self._state["cf_result"] = (
                outcome.cf_result.to_dict() if outcome.cf_result else None
            )
            self._state["cloudfront_results"] = {
                name: item.to_dict()
                for name, item in outcome.cloudfront_results.items()
            }

    def _finish(
        self,
        status: str,
        message: str,
        error: str = "",
        cancelled: bool = False,
    ) -> None:
        """结束当前任务并推送最终状态。"""

        with self._lock:
            self._state["status"] = status
            self._state["stage"] = "done" if status == "done" else status
            self._state["message"] = message
            self._state["error"] = error
            self._state["cancelled"] = bool(cancelled)
            self._state["finished_at"] = time.time()
            self._thread = None

        self._emit_event(
            "cdn_optimizer_state",
            self.snapshot(include_hosts=False),
        )

    def _worker(self, mode: str) -> None:
        """后台线程入口：运行异步优选并统一收尾。"""

        try:
            self._mark_running(mode)
            outcome = asyncio.run(
                run_optimization(
                    mode=mode,
                    log_callback=self._append_log,
                    progress_callback=self._on_progress,
                    cancel_event=self._cancel_event,
                    cfst_dir=self._cfst_dir,
                )
            )
            self._store_outcome(outcome)

            if outcome.cancelled or self._cancel_event.is_set():
                self._finish("cancelled", "CDN 优选已取消", cancelled=True)
            elif outcome.cf_result or outcome.cloudfront_results:
                self._finish("done", "CDN 优选完成，可应用到 hosts")
            else:
                self._finish(
                    "done",
                    "CDN 优选完成，但没有找到可用节点",
                )
        except Exception as exc:
            # 后台线程边界需要兜底记录异常并暴露给前端。
            print(f"[CDN] 后台任务异常: {type(exc).__name__}: {exc}")
            self._finish(
                "error",
                "CDN 优选失败",
                error=f"{type(exc).__name__}: {exc}",
            )
        finally:
            with self._lock:
                self._thread = None

    def start_optimize(self, mode: str = "full") -> dict[str, Any]:
        """启动后台优选任务；已有任务运行时拒绝重复启动。"""

        try:
            _normalize_mode(mode)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}

        with self._lock:
            if self._state["status"] in ("starting", "running") or (
                self._thread is not None and self._thread.is_alive()
            ):
                return {
                    "ok": False,
                    "error": "CDN 优选正在进行中，请等待完成或先取消",
                    "status": self._state["status"],
                }

            self._cancel_event = threading.Event()
            self._state["status"] = "starting"
            self._state["mode"] = str(mode)
            self._state["error"] = ""
            worker = threading.Thread(
                target=self._worker,
                args=(str(mode),),
                name="faust-cdn-optimizer",
                daemon=True,
            )
            self._thread = worker
            worker.start()

        return {"ok": True, "mode": str(mode), "status": "starting"}

    def cancel_optimize(self) -> dict[str, Any]:
        """请求取消当前优选任务。"""

        with self._lock:
            active = self._state["status"] in ("starting", "running") or (
                self._thread is not None and self._thread.is_alive()
            )

            if not active:
                return {"ok": False, "error": "当前没有正在运行的优选任务"}

            self._cancel_event.set()
            self._state["message"] = "正在取消 CDN 优选…"

        return {"ok": True, "message": "已发送取消请求"}

    def get_status(self) -> dict[str, Any]:
        """前端查询：返回任务状态、结果、日志以及 hosts 信息。"""
        return self.snapshot(include_hosts=True)

    def get_logs(self) -> dict[str, Any]:
        """前端查询：仅返回当前日志行。"""

        with self._lock:
            return {"ok": True, "logs": list(self._logs)}

    def _is_busy(self) -> bool:
        """判断当前是否仍有优选任务在运行。"""

        with self._lock:
            return self._state["status"] in ("starting", "running") or (
                self._thread is not None and self._thread.is_alive()
            )

    def apply_hosts(
        self,
        cf_ip: Optional[str] = None,
        cloudfront_results: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """把最近一次（或显式传入）的优选结果写入 hosts。"""

        if self._is_busy():
            return {
                "ok": False,
                "error": "CDN 优选正在进行中，请等待完成后再应用 hosts",
            }

        has_explicit = bool(cf_ip) or bool(cloudfront_results)

        with self._lock:
            state_cf = self._state.get("cf_result")
            state_front = self._state.get("cloudfront_results") or {}

        if has_explicit:
            selected_cf = cf_ip
            selected_front = cloudfront_results
        else:
            selected_cf = state_cf.get("ip") if isinstance(state_cf, dict) else None
            selected_front = state_front

        if not selected_cf and not selected_front:
            return {
                "ok": False,
                "error": "没有可应用的优选结果，请先运行 CDN 优选",
            }

        return self._hosts_manager().write_hosts(
            cf_ip=selected_cf,
            cloudfront_results=selected_front,
        )

    def restore_hosts(self) -> dict[str, Any]:
        """从最近一次备份还原 hosts。"""

        if self._is_busy():
            return {
                "ok": False,
                "error": "CDN 优选正在进行中，请等待完成后再还原 hosts",
            }

        return self._hosts_manager().restore_backup()

    def get_hosts(self) -> dict[str, Any]:
        """前端查询：返回当前受管 hosts 区块与备份状态。"""
        return self._hosts_manager().inspect()

    def get_config(self) -> dict[str, Any]:
        """前端查询：返回前端展示所需的基础配置信息。"""
        manager = self._hosts_manager()
        cfst_dir = _resolve_cfst_dir(self._cfst_dir)
        return {
            "cf_domains": list(CF_DOMAINS),
            "cf_test_urls": list(CF_TEST_URLS),
            "cloudfront_endpoints": {
                name: dict(config)
                for name, config in CFRONT_ENDPOINTS.items()
            },
            "hosts_path": str(manager.hosts_path),
            "backup_path": str(manager.backup_path),
            "cfst_dir": str(cfst_dir),
            "cfst_ready": (cfst_dir / "cfst.exe").is_file(),
            "markers": {
                key: list(value) for key, value in HOSTS_MARKERS.items()
            },
            "modes": ["full", "quick", "cf", "cfront"],
        }


_SERVICE: Optional[CdnOptimizerService] = None
_SERVICE_LOCK = threading.Lock()


def get_cdn_service() -> CdnOptimizerService:
    """返回进程内单例服务，供 AppApi 与模块级接口共用。"""
    global _SERVICE

    with _SERVICE_LOCK:
        if _SERVICE is None:
            _SERVICE = CdnOptimizerService()

        return _SERVICE


def set_cdn_event_listener(
    callback: Optional[Callable[[str, Any], None]],
) -> None:
    """注册前端事件监听回调（由 AppApi 在初始化时调用）。"""
    get_cdn_service().set_event_listener(callback)


def get_cdn_config() -> dict[str, Any]:
    """前端接口：获取 CDN 优选基础配置。"""
    return get_cdn_service().get_config()


def get_cdn_status() -> dict[str, Any]:
    """前端接口：获取任务状态、结果、日志与 hosts 信息。"""
    return get_cdn_service().get_status()


def get_cdn_logs() -> dict[str, Any]:
    """前端接口：获取当前优选日志。"""
    return get_cdn_service().get_logs()


def start_cdn_optimization(mode: str = "full") -> dict[str, Any]:
    """前端接口：后台启动 CDN 优选（full/quick/cf/cfront）。"""
    return get_cdn_service().start_optimize(mode)


def cancel_cdn_optimization() -> dict[str, Any]:
    """前端接口：取消正在运行的 CDN 优选。"""
    return get_cdn_service().cancel_optimize()


def apply_cdn_hosts(
    cf_ip: Optional[str] = None,
    cloudfront_results: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """前端接口：应用最近一次或显式传入的优选结果到 hosts。"""
    return get_cdn_service().apply_hosts(cf_ip, cloudfront_results)


def restore_cdn_hosts() -> dict[str, Any]:
    """前端接口：从备份还原 hosts。"""
    return get_cdn_service().restore_hosts()


def get_cdn_hosts() -> dict[str, Any]:
    """前端接口：读取当前受管 hosts 条目状态。"""
    return get_cdn_service().get_hosts()


# ============== 兼容优化器、交互菜单与 CLI ==============


class BabelOptimizer:
    """兼容旧 wt_main 的优化器门面：串起 cfst、CloudFront 与 hosts 管理。"""

    def __init__(
        self,
        hosts_path: Optional[Path | str] = None,
        cfst_dir: Optional[Path | str] = None,
    ) -> None:
        self.cf_runner = CfstRunner(cfst_dir=cfst_dir)
        self.cfront_optimizer = CloudFrontOptimizer()
        self.hosts_manager = HostsManager(hosts_path=hosts_path)
        self.result = OptimizationOutcome()

    async def run_full_optimization(
        self,
        quick_mode: bool = False,
    ) -> OptimizationOutcome:
        """运行完整优化，把结果保存在 ``self.result`` 并返回。"""
        print("=" * 60)
        print("LLC BABEL Python - 零协会 CDN 优选工具")

        if quick_mode:
            print("[快速模式] 仅测试延迟，不测试下载速度")

        print("=" * 60)

        # 阶段一：Cloudflare CDN 延迟与下载速度测速。
        print("\n" + "-" * 60)
        print("[阶段 1/2] Cloudflare CDN 优选")
        print("-" * 60)
        cf_result = await self.cf_runner.run_async(quick_mode=quick_mode)

        if cf_result:
            self.result.cf_result = cf_result
            print(f"[Cloudflare] 最优 IP: {cf_result.ip}")
            print(f"[Cloudflare] 平均延迟: {cf_result.avg_latency_ms:.2f} ms")

            if not quick_mode:
                print(f"[Cloudflare] 下载速度: {cf_result.download_mbps:.2f} MB/s")

            print(f"[Cloudflare] 丢包率: {cf_result.loss_rate * 100:.2f}%")
        else:
            print("[警告] Cloudflare 测速失败")

        # 阶段二：CloudFront API 多 DNS 聚合与 HTTPS 探针优选。
        print("\n" + "-" * 60)
        print("[阶段 2/2] CloudFront API 优选")
        print("-" * 60)
        cfront_results = await self.cfront_optimizer.optimize_all()
        self.result.cloudfront_results = cfront_results

        # 汇总展示两个阶段的结果，便于 CLI 直接确认。
        print("\n" + "=" * 60)
        print("优化结果汇总")
        print("=" * 60)

        if self.result.cf_result:
            print(f"[Cloudflare CDN] {self.result.cf_result.ip}")

        if self.result.cloudfront_results:
            print("[CloudFront API]")

            for item in self.result.cloudfront_results.values():
                print(
                    f"  {item.domain} -> {item.ip} "
                    f"(中位延迟 {item.median_latency_ms:.1f}ms)"
                )

        return self.result


def interactive_menu() -> None:
    """交互式 CLI 菜单，覆盖完整/快速/单独优选与 hosts 操作。"""
    optimizer = BabelOptimizer()

    while True:
        print("\n" + "=" * 50)
        print("LLC BABEL - 零协会 CDN 优选")
        print("=" * 50)
        print("1. 开始完整优化")
        print("2. 快速优化（仅延迟测试）")
        print("3. 仅优化 Cloudflare CDN")
        print("4. 仅优化 CloudFront API")
        print("5. 查看当前 hosts 配置")
        print("6. 应用优化结果到 hosts")
        print("7. 还原 hosts 备份")
        print("0. 退出")

        choice = input("请选择操作: ").strip()

        if choice == "1":
            asyncio.run(optimizer.run_full_optimization(quick_mode=False))
        elif choice == "2":
            asyncio.run(optimizer.run_full_optimization(quick_mode=True))
        elif choice == "3":
            result = asyncio.run(optimizer.cf_runner.run_async(quick_mode=False))

            if result:
                optimizer.result.cf_result = result
        elif choice == "4":
            optimizer.result.cloudfront_results = asyncio.run(
                optimizer.cfront_optimizer.optimize_all()
            )
        elif choice == "5":
            optimizer.hosts_manager.show_current()
        elif choice == "6":
            if not optimizer.result.cf_result and not optimizer.result.cloudfront_results:
                print("[错误] 没有可用的优化结果，请先运行优化")
                continue

            confirm = input("确认写入 hosts 文件? (y/N): ").strip().lower()

            if confirm == "y":
                cf_ip = (
                    optimizer.result.cf_result.ip
                    if optimizer.result.cf_result
                    else None
                )
                optimizer.hosts_manager.write_hosts(
                    cf_ip=cf_ip,
                    cloudfront_results=optimizer.result.cloudfront_results or None,
                )
        elif choice == "7":
            confirm = input("确认还原 hosts 备份? (y/N): ").strip().lower()

            if confirm == "y":
                optimizer.hosts_manager.restore_backup()
        elif choice == "0":
            print("再见!")
            break
        else:
            print("无效选择，请重试")


def _build_arg_parser() -> argparse.ArgumentParser:
    """构建与旧版兼容的命令行参数解析器。"""
    parser = argparse.ArgumentParser(
        description="LLC BABEL - 边狱公司网络连接优选工具"
    )
    parser.add_argument("--optimize", "-o", action="store_true", help="运行完整优化")
    parser.add_argument(
        "--quick",
        "-q",
        action="store_true",
        help="快速模式：仅测试延迟，不测试下载速度",
    )
    parser.add_argument("--cf-only", action="store_true", help="仅优化 Cloudflare")
    parser.add_argument("--cfront-only", action="store_true", help="仅优化 CloudFront")
    parser.add_argument("--apply", "-a", action="store_true", help="自动应用结果到 hosts")
    parser.add_argument("--restore", "-r", action="store_true", help="还原 hosts 备份")
    parser.add_argument("--show", action="store_true", help="显示当前 hosts 配置")
    parser.add_argument("--interactive", "-i", action="store_true", help="交互式模式（默认）")
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    """CLI 入口：按参数执行优选、应用、还原或显示 hosts。"""
    arguments = list(sys.argv[1:] if argv is None else argv)
    parser = _build_arg_parser()
    args = parser.parse_args(arguments)

    if not arguments or args.interactive:
        interactive_menu()
        return 0

    optimizer = BabelOptimizer()

    if args.restore:
        result = optimizer.hosts_manager.restore_backup()
        print(result.get("message") or result.get("error"))
        return 0 if result.get("ok") else 1

    if args.show:
        optimizer.hosts_manager.show_current()
        return 0

    if args.optimize:
        outcome = asyncio.run(
            optimizer.run_full_optimization(quick_mode=args.quick)
        )

        if args.apply:
            cf_ip = outcome.cf_result.ip if outcome.cf_result else None
            optimizer.hosts_manager.write_hosts(
                cf_ip=cf_ip,
                cloudfront_results=outcome.cloudfront_results or None,
            )

        return 0

    if args.cf_only:
        cf_result = asyncio.run(
            optimizer.cf_runner.run_async(quick_mode=args.quick)
        )

        if cf_result and args.apply:
            optimizer.hosts_manager.write_hosts(cf_ip=cf_result.ip)

        return 0

    if args.cfront_only:
        results = asyncio.run(optimizer.cfront_optimizer.optimize_all())

        if results and args.apply:
            optimizer.hosts_manager.write_hosts(cloudfront_results=results)

        return 0

    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
