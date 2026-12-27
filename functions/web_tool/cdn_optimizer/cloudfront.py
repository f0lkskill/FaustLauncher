"""CloudFront API 优选：自定义 SNI 的 HTTPS 探针与资格赛/决赛选优。"""

from __future__ import annotations

import asyncio
import re
import ssl
import statistics
import threading
import time
import urllib.parse
from contextlib import suppress
from typing import Callable, Optional

from .common import _call_callback, _emit_log, _unverified_ssl_context
from .config import (
    CFRONT_ENDPOINTS,
    DEFAULT_FINAL_ATTEMPTS,
    DEFAULT_FINALIST_COUNT,
    DEFAULT_MAX_CONCURRENCY,
    DEFAULT_PROBE_TIMEOUT,
)
from .dns import DnsResolver
from .models import CloudFrontSelection, ProbeResult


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
        _emit_log(f"[CloudFront] 端点 {name}: {domain}", log)
        _call_callback(progress_callback, domain, 0, 100)
        _emit_log(f"[CloudFront] {domain} 解析 DNS", log)

        candidates = await self.resolver.resolve(domain, log_callback=log)

        if cancel_event is not None and cancel_event.is_set():
            _emit_log(f"[CloudFront] {domain} 优选已取消", log)
            return None

        if not candidates:
            _emit_log(f"[CloudFront] {domain} 候选 IP: 0", log)
            return None

        _emit_log(
            f"[CloudFront] {domain} 候选 IP: {len(candidates)}",
            log,
        )

        def _qualification_progress(_domain: str, current: int, total: int) -> None:
            """资格赛占单个端点的前 80%，转换为 0-100 的端点进度。"""
            frac = (current / total) if total > 0 else 0.0
            frac = min(1.0, max(0.0, frac))
            _call_callback(progress_callback, domain, int(frac * 80), 100)

        def _finals_progress(completed: int, total: int) -> None:
            """决赛占单个端点的后 20%，保证进度条在决赛阶段继续推进。"""
            frac = (completed / total) if total > 0 else 0.0
            frac = min(1.0, max(0.0, frac))
            _call_callback(progress_callback, domain, int(80 + frac * 20), 100)

        qualification = await self._run_qualification(
            domain=domain,
            probe_url=probe_url,
            candidates=candidates,
            progress_callback=_qualification_progress,
            log_callback=log,
            cancel_event=cancel_event,
        )

        if qualification is None:
            return None

        if not qualification:
            _emit_log(
                f"[CloudFront] {domain} 通过资格赛 IP: 0",
                log,
            )
            _call_callback(progress_callback, domain, 100, 100)
            return None

        qualification.sort(key=lambda item: item.latency_ms)
        finalists = qualification[: self.finalist_count]
        _emit_log(
            f"[CloudFront] {domain} 通过资格赛 IP: {len(qualification)}，进入决赛: {len(finalists)}",
            log,
        )
        _call_callback(progress_callback, domain, 80, 100)
        best = await self._run_finals(
            name=name,
            domain=domain,
            probe_url=probe_url,
            finalists=finalists,
            progress_callback=_finals_progress,
            log_callback=log,
            cancel_event=cancel_event,
        )
        _call_callback(progress_callback, domain, 100, 100)

        if best is None:
            if cancel_event is not None and cancel_event.is_set():
                return None
            _emit_log(f"[CloudFront] {domain} 通过决赛 IP: 0", log)
            return None

        _emit_log(
            (
                f"[CloudFront] {domain} 最优 IP={best.ip} "
                f"中位延迟={best.median_latency_ms:.1f}ms "
                f"最差延迟={best.worst_latency_ms:.1f}ms "
                f"成功={best.success_count}/{best.attempts}"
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
        log_step = max(1, len(candidates) // 4)

        try:
            for future in asyncio.as_completed(tasks):
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break

                result = await future
                completed += 1

                if result.success:
                    successes.append(result)

                if completed == len(candidates) or completed % log_step == 0:
                    _emit_log(
                        f"[CloudFront] {domain} 资格赛 {completed}/{len(candidates)} 可用={len(successes)}",
                        log_callback,
                    )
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
        progress_callback: Optional[Callable[[int, int], None]],
        log_callback: Optional[Callable[[str], None]],
        cancel_event: Optional[threading.Event],
    ) -> Optional[CloudFrontSelection]:
        """对入围 IP 多次探测，按中位延迟选出最优节点。"""
        required_success = min(2, self.final_attempts)
        final_results: list[CloudFrontSelection] = []
        total_finalists = max(1, len(finalists))
        completed = 0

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

            completed += 1
            median_ms = statistics.median(latencies) if latencies else 0.0
            if success_count >= required_success and latencies:
                final_results.append(
                    CloudFrontSelection(
                        domain=domain,
                        ip=candidate.ip,
                        median_latency_ms=median_ms,
                        worst_latency_ms=max(latencies),
                        success_count=success_count,
                        endpoint=name,
                        attempts=self.final_attempts,
                    )
                )
                _emit_log(
                    f"[CloudFront] {domain} 决赛 {completed}/{total_finalists} "
                    f"IP={candidate.ip} 中位延迟={median_ms:.1f}ms "
                    f"成功={success_count}/{self.final_attempts}",
                    log_callback,
                )
            else:
                _emit_log(
                    f"[CloudFront] {domain} 决赛 {completed}/{total_finalists} "
                    f"IP={candidate.ip} 成功={success_count}/{self.final_attempts}",
                    log_callback,
                )
            _call_callback(progress_callback, completed, total_finalists)

        if not final_results:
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
        result_callback: Optional[Callable[[str, CloudFrontSelection], None]] = None,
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
                _call_callback(result_callback, name, result)

        return results
