"""CloudFront 候选 IP 生成与多来源 DNS 解析（系统 DNS + DoH）。"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import random
import socket
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional

from .common import (
    _emit_log,
    _is_public_ipv4,
    _safe_float,
    _safe_int,
    _unverified_ssl_context,
)
from .config import CFRONT_IP_RANGES, DEFAULT_MAX_CANDIDATES, DOH_SOURCES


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
        available: list[str] = []
        unavailable: list[str] = []

        for source, result in zip(self.sources, results):
            name = str(source.get("name") or "DNS")
            ips = [] if isinstance(result, Exception) else [
                ip for ip in result if _is_public_ipv4(ip) # type: ignore
            ]

            if ips:
                available.append(f"{name}={len(ips)}")
            else:
                unavailable.append(name)

            for ip in ips:
                if ip in seen:
                    continue

                seen.add(ip)
                candidates.append(ip)

        if available:
            _emit_log(f"[DNS] {domain} 可用来源: " + ", ".join(available), log_callback)
        if unavailable:
            _emit_log(f"[DNS] {domain} 未返回来源: " + ", ".join(unavailable), log_callback)

        if not candidates and self.use_fallback:
            fallback = sample_cloudfront_fallback_ips(
                max_total=self.max_candidates,
                ranges=self.fallback_ranges,
            )
            _emit_log(
                f"[DNS] {domain} 使用内置候选 IP 段: {len(fallback)} 个",
                log_callback,
            )
            candidates = fallback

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
        except (asyncio.TimeoutError, OSError, ValueError):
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
        ):
            return []

        return list(dict.fromkeys(ips))
