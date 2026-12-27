"""CDN 优选编排与后台服务：任务线程、状态快照、事件推送与 hosts 操作。"""

from __future__ import annotations

import asyncio
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Optional

from .cfst import CfstRunner
from .cloudfront import CloudFrontOptimizer
from .common import _call_callback, _emit_log, _resolve_cfst_dir
from .config import (
    CF_DOMAINS,
    CF_TEST_URLS,
    CFRONT_ENDPOINTS,
    DOH_SOURCES,
    HOSTS_MARKERS,
)
from .hosts import HostsManager
from .models import OptimizationOutcome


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


def _calculate_progress_parts(
    mode: str,
    stage: str,
    current: int,
    total: int,
    domain: str,
    phase: str = "",
) -> tuple[float, float]:
    """返回 ``(阶段进度百分比, 总体进度百分比)``，统一前后端展示口径。"""

    try:
        run_cf, run_cfront, quick = _normalize_mode(mode)
    except ValueError:
        return 0.0, 0.0

    if run_cf and run_cfront:
        cf_weight, front_weight = 55.0, 45.0
    elif run_cf:
        cf_weight, front_weight = 100.0, 0.0
    else:
        cf_weight, front_weight = 0.0, 100.0

    if stage == "cloudflare":
        fraction = (current / total) if total > 0 else 0.0
        fraction = min(1.0, max(0.0, fraction))
        if phase in ("latency", "download") and not quick:
            # 完整模式的延迟测速结束后还有下载测速，不能提前把阶段打到 100%。
            if phase == "download":
                stage_fraction = 0.6 + fraction * 0.4
            else:
                stage_fraction = fraction * 0.6
        else:
            stage_fraction = fraction
        return round(stage_fraction * 100.0, 1), round(cf_weight * stage_fraction, 1)

    if stage == "cloudfront":
        domains = [
            str(config.get("domain") or "").strip().lower()
            for config in CFRONT_ENDPOINTS.values()
        ]
        endpoint_count = max(1, len(domains))
        domain_key = str(domain or "").strip().lower()
        try:
            endpoint_index = domains.index(domain_key)
        except ValueError:
            endpoint_index = 0
        fraction = (current / total) if total > 0 else 0.0
        fraction = min(1.0, max(0.0, fraction))
        front_progress = (endpoint_index + fraction) / endpoint_count
        front_progress = min(1.0, max(0.0, front_progress))
        return (
            round(front_progress * 100.0, 1),
            round(cf_weight + front_weight * front_progress, 1),
        )

    return 0.0, 0.0


def _calculate_overall_progress(
    mode: str,
    stage: str,
    current: int,
    total: int,
    domain: str,
    phase: str = "",
) -> float:
    """按模式权重折算整个任务的总体进度百分比（0-100）。"""

    return _calculate_progress_parts(mode, stage, current, total, domain, phase)[1]


def _calculate_stage_progress(
    mode: str,
    stage: str,
    current: int,
    total: int,
    domain: str,
    phase: str = "",
) -> float:
    """折算当前阶段自身的进度百分比（0-100）。"""

    return _calculate_progress_parts(mode, stage, current, total, domain, phase)[0]


async def run_optimization(
    mode: str = "full",
    quick: bool = False,
    log_callback: Optional[Callable[[str], None]] = None,
    progress_callback: Optional[
        Callable[[str, int, int, str], None]
    ] = None,
    cancel_event: Optional[threading.Event] = None,
    cfst_dir: Optional[Path | str] = None,
    partial_callback: Optional[Callable[[OptimizationOutcome], None]] = None,
) -> OptimizationOutcome:
    """执行一次完整或部分 CDN 优选，失败时保留已完成阶段的结果。"""
    run_cf, run_cfront, quick_mode = _normalize_mode(mode, quick)
    outcome = OptimizationOutcome()
    cancel = cancel_event or threading.Event()

    _emit_log(
        f"CDN 优选开始: mode={mode} quick={1 if quick_mode else 0}",
        log_callback,
    )

    if run_cf:
        if cancel.is_set():
            outcome.cancelled = True
            return outcome

        _call_callback(progress_callback, "cloudflare", 0, 0, "", "latency")
        _emit_log("[阶段] Cloudflare", log_callback)
        runner = CfstRunner(cfst_dir=cfst_dir)

        def _cf_progress(
            current: int,
            total: int,
            phase: str = "latency",
        ) -> None:
            """转发 cfst 分阶段进度并附带阶段名称。"""
            _call_callback(
                progress_callback,
                "cloudflare",
                current,
                total,
                "",
                phase,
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
            _call_callback(partial_callback, outcome)
            _emit_log("[CDN] Cloudflare 阶段已取消", log_callback)
            return outcome

        outcome.cf_result = cf_result

        if cf_result is not None:
            _emit_log(
                (
                    f"[Cloudflare] 最优 IP={cf_result.ip} "
                    f"平均延迟={cf_result.avg_latency_ms:.2f}ms "
                    f"下载速度={cf_result.download_mbps:.2f}MB/s "
                    f"丢包率={cf_result.loss_rate * 100:.2f}%"
                ),
                log_callback,
            )
        else:
            _emit_log("[Cloudflare] 可用节点: 0", log_callback)
        # Cloudflare 阶段一完成就写入服务状态，CloudFront 探测期间前端仍能显示结果。
        _call_callback(partial_callback, outcome)
        _call_callback(progress_callback, "cloudflare", 100, 100, "", "done")

    if run_cfront:
        if cancel.is_set():
            outcome.cancelled = True
            return outcome

        _call_callback(progress_callback, "cloudfront", 0, 0, "", "")
        _emit_log("[阶段] CloudFront", log_callback)
        optimizer = CloudFrontOptimizer()

        def _cfront_progress(domain: str, current: int, total: int) -> None:
            """转发 CloudFront 单域名探测进度。"""
            _call_callback(
                progress_callback,
                "cloudfront",
                current,
                total,
                domain,
                "",
            )

        def _on_cloudfront_result(name: str, item: Any) -> None:
            """单个 CloudFront 端点完成后立即回写服务状态与前端。"""
            outcome.cloudfront_results[name] = item
            _call_callback(partial_callback, outcome)

        cloudfront_results = await optimizer.optimize_all(
            progress_callback=_cfront_progress,
            cancel_event=cancel,
            log_callback=log_callback,
            result_callback=_on_cloudfront_result,
        )
        outcome.cloudfront_results = cloudfront_results

        if cancel.is_set():
            outcome.cancelled = True
            _call_callback(partial_callback, outcome)
            _emit_log("[CDN] CloudFront 阶段已取消", log_callback)
            return outcome

        if cloudfront_results:
            summary = ", ".join(
                f"{name}={item.ip}"
                for name, item in cloudfront_results.items()
            )
            _emit_log(f"[CloudFront] 优选结果: {summary}", log_callback)
        else:
            _emit_log("[CloudFront] 可用节点: 0", log_callback)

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
            "message": "空闲",
            "error": "",
            "progress": {
                "current": 0,
                "total": 0,
                "domain": "",
                "phase": "",
                "stage_progress": 0.0,
                "overall": 0.0,
            },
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
                    "message": "准备任务",
                    "error": "",
                    "progress": {
                        "current": 0,
                        "total": 0,
                        "domain": "",
                        "phase": "",
                        "stage_progress": 0.0,
                        "overall": 0.0,
                    },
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
        phase: str = "",
    ) -> None:
        """更新阶段与进度，并向前端推送进度事件。"""

        with self._lock:
            mode = str(self._state.get("mode") or "full")
            if stage == "cloudflare":
                if phase == "latency":
                    if total > 0:
                        message = f"Cloudflare 延迟测速 {current}/{total}"
                    else:
                        message = "Cloudflare 延迟测速准备"
                elif phase == "download":
                    message = f"Cloudflare 下载测速 {current}/{total}"
                elif phase == "done":
                    message = "Cloudflare 测速完成"
                elif total > 0:
                    message = f"Cloudflare 测速 {current}/{total}"
                else:
                    message = "Cloudflare 测速准备"
            else:
                if domain and total > 0:
                    if total == 100:
                        message = f"{domain} 探测 {current}%"
                    else:
                        message = f"{domain} 探测 {current}/{total}"
                elif domain:
                    message = f"{domain} 解析 DNS"
                else:
                    message = "CloudFront API 准备"

            stage_progress = _calculate_stage_progress(
                mode,
                stage,
                int(current),
                int(total),
                str(domain or ""),
                phase,
            )
            overall = _calculate_overall_progress(
                mode,
                stage,
                int(current),
                int(total),
                str(domain or ""),
                phase,
            )
            progress = {
                "current": int(current),
                "total": int(total),
                "domain": str(domain or ""),
                "phase": str(phase or ""),
                "stage_progress": stage_progress,
                "overall": overall,
            }
            self._state["stage"] = stage
            self._state["message"] = message
            self._state["progress"] = progress
            payload = {
                "status": self._state["status"],
                "stage": stage,
                "current": progress["current"],
                "total": progress["total"],
                "domain": progress["domain"],
                "phase": progress["phase"],
                "stage_progress": stage_progress,
                "overall": overall,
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

    def _on_partial_outcome(self, outcome: OptimizationOutcome) -> None:
        """阶段或端点完成时立即更新状态并推送，避免前端长时间停留在旧结果。"""

        self._store_outcome(outcome)
        self._emit_event(
            "cdn_optimizer_state",
            self.snapshot(include_hosts=False),
        )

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
            if status == "done":
                progress = dict(self._state.get("progress") or {})
                progress["overall"] = 100.0
                progress["stage_progress"] = 100.0
                self._state["progress"] = progress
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
                    partial_callback=self._on_partial_outcome,
                )
            )
            self._store_outcome(outcome)

            if outcome.cancelled or self._cancel_event.is_set():
                self._finish("cancelled", "优选已取消", cancelled=True)
            elif outcome.cf_result or outcome.cloudfront_results:
                self._finish("done", "优选完成")
            else:
                self._finish("done", "优选完成，无可用节点")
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
                    "error": "CDN 优选进行中，需等待完成或取消",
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
            self._state["message"] = "正在取消任务"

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
                "error": "CDN 优选进行中，无法应用 hosts",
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
                "error": "没有可应用的优选结果",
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
                "error": "CDN 优选进行中，无法还原 hosts",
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
