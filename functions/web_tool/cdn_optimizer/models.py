"""CDN 优选的数据模型：测速结果、探针结果、CloudFront 优选与汇总结果。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Optional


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
