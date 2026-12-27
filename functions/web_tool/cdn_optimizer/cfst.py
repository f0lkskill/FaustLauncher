"""Cloudflare CDN 优选：封装 cfst.exe 的 IP 列表准备、测速与 CSV 解析。"""

from __future__ import annotations

import asyncio
import codecs
import csv
import inspect
import re
import time
from pathlib import Path
from typing import Callable, Optional

from .common import (
    _call_callback,
    _decode_bytes,
    _emit_log,
    _is_valid_ip,
    _resolve_cfst_dir,
    _safe_float,
    _safe_int,
    _stop_process,
)
from .config import CF_DEFAULT_IP_RANGES, CF_TEST_URLS, CREATE_NO_WINDOW
from .models import CfstResult


# ============== Cloudflare CDN 优选（cfst 封装） ==============

_PROGRESS_EVENT_RE = re.compile(
    r"(开始延迟测速|开始下载测速)|(\d+)\s*/\s*(\d+)\s*\[([^\]]*)\]"
)


def _progress_callback_accepts_phase(callback: Optional[Callable[..., None]]) -> bool:
    """判断进度回调是否支持 ``(current, total, phase)`` 三参数。"""

    if callback is None:
        return False
    try:
        signature = inspect.signature(callback)
    except (TypeError, ValueError):
        return True
    parameters = list(signature.parameters.values())
    if any(param.kind == param.VAR_POSITIONAL for param in parameters):
        return True
    positional = [
        param
        for param in parameters
        if param.kind in (param.POSITIONAL_ONLY, param.POSITIONAL_OR_KEYWORD)
    ]
    return len(positional) >= 3


class _CfstOutputParser:
    """增量解析 cfst 输出。

    cfst 用空格覆盖模拟进度条，整段进度都写在同一行且不换行，必须按
    ``进度 / 总数 [条形]`` 片段增量解析，不能等换行或进程退出后才更新。
    """

    def __init__(
        self,
        log_callback: Optional[Callable[[str], None]],
        progress_callback: Optional[Callable[[int, int, str], None]],
    ) -> None:
        self._log_callback = log_callback
        self._progress_callback = progress_callback
        self._decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self._text = ""
        self._log_buf = ""
        self.phase = "latency"
        self._last_progress: Optional[tuple[str, int, int]] = None
        self._last_progress_at = 0.0

    def feed(self, chunk: bytes) -> None:
        """接收原始输出片段并立即解析其中完整的进度和日志。"""

        self._text += self._decoder.decode(chunk)
        self._process(final=False)

    def finish(self) -> None:
        """进程结束时冲刷残留文本与进度。"""

        self._text += self._decoder.decode(b"", final=True)
        self._process(final=True)
        if self._log_buf:
            self._emit_clean_line(self._log_buf)
            self._log_buf = ""

    def _process(self, final: bool) -> None:
        """处理缓冲区中已经完整的片段，保留尾部半截进度等待下一块数据。"""

        text = self._text
        if not text:
            return

        matches = list(_PROGRESS_EVENT_RE.finditer(text))
        cut = matches[-1].end() if matches else 0
        newline = text.rfind("\n")
        if newline >= cut:
            cut = newline + 1
        if final:
            cut = len(text)
        if cut <= 0:
            return

        segment = text[:cut]
        log_parts: list[str] = []
        position = 0

        for match in _PROGRESS_EVENT_RE.finditer(segment):
            if match.group(1):
                # cfst 的“开始延迟测速 / 开始下载测速”标头决定后续进度所处阶段。
                self.phase = "download" if "下载" in match.group(1) else "latency"
                continue

            current = _safe_int(match.group(2))
            total = _safe_int(match.group(3))
            log_parts.append(segment[position:match.start()])
            log_parts.append("\n")
            position = match.end()

            if total > 0 and 0 <= current <= total:
                self._emit_progress(current, total, self.phase)

        log_parts.append(segment[position:])
        self._feed_log("".join(log_parts))
        self._text = text[cut:]

    def _emit_progress(self, current: int, total: int, phase: str) -> None:
        """去重相同进度；相同数值超过 1 秒再发心跳，避免动画刷屏又保持反馈。"""

        key = (phase, current, total)
        now = time.monotonic()
        if key == self._last_progress and now - self._last_progress_at < 1.0:
            return
        self._last_progress = key
        self._last_progress_at = now
        _call_callback(self._progress_callback, current, total, phase)

    def _feed_log(self, text: str) -> None:
        """按换行切分清洗后的日志文本。"""

        self._log_buf += text
        while "\n" in self._log_buf:
            line, self._log_buf = self._log_buf.split("\n", 1)
            self._emit_clean_line(line)

    def _emit_clean_line(self, raw_line: str) -> None:
        """过滤进度条碎片与交互提示，仅输出 cfst 的数据行。"""

        text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", raw_line)
        text = text.replace("\b", "").strip()
        if not text:
            return

        # 进度条后面残留的“可用: N”与纯条形/百分比碎片不是独立数据行。
        text = re.sub(r"可用\s*[:：]\s*\d+", "", text).strip()
        if not text:
            return
        if re.fullmatch(r"\[?\s*\d{1,3}%\s*\]?", text):
            return
        if "可用" in text or (
            len(text) >= 3
            and re.fullmatch(r"[\s\-_=<>\[\]\\/|.·←→↖↗↘↙█]+", text)
        ):
            return
        if any(
            marker in text
            for marker in (
                "完整测速结果已写入",
                "按下 回车键",
                "Ctrl+C",
                "可使用记事本",
            )
        ):
            return

        _emit_log(f"[CFST] {text}", self._log_callback)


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
                f"[CFST] 测速 {attempt + 1}/{total_urls}: {self.test_url}",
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

                _emit_log(f"[CFST] 测速地址结果无效，切换: {self.test_url}", log_callback)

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
        _emit_log(f"[CFST] 进程启动: {self.cfst_exe.name}", log_callback)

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
        cancelled = False
        timed_out = False
        accepts_phase = _progress_callback_accepts_phase(progress_callback)
        progress_state = {"phase": "", "percent": -1, "logged_at": 0.0}

        def _report_progress(current: int, total: int, phase: str) -> None:
            """转发分阶段真实进度，并持续输出数据日志避免界面长时间无反馈。"""

            if progress_callback is not None:
                if accepts_phase:
                    _call_callback(progress_callback, current, total, phase)
                else:
                    _call_callback(progress_callback, current, total)

            if total <= 0 or current < 0 or current > total:
                return

            percent = int(current * 100 / total)
            now = time.monotonic()
            if phase != progress_state["phase"]:
                progress_state["phase"] = phase
                progress_state["percent"] = -1
                progress_state["logged_at"] = 0.0

            last_percent = int(progress_state["percent"])
            last_logged_at = float(progress_state["logged_at"])
            if (
                last_percent < 0
                or percent != last_percent
                or now - last_logged_at >= 5.0
            ):
                label = "下载测速" if phase == "download" else "延迟测速"
                _emit_log(
                    f"[CFST] {label} {current}/{total} ({percent}%)",
                    log_callback,
                )
                progress_state["percent"] = percent
                progress_state["logged_at"] = now

        parser = _CfstOutputParser(log_callback, _report_progress)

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
                    assert process.stdout is not None
                    chunk = await asyncio.wait_for(
                        process.stdout.read(512),
                        timeout=min(0.25, remaining),
                    )
                except asyncio.TimeoutError:
                    continue

                if not chunk:
                    break

                parser.feed(chunk)
        finally:
            parser.finish()
            if cancelled or timed_out:
                await _stop_process(process)
            else:
                try:
                    await asyncio.wait_for(process.wait(), timeout=2.0)
                except asyncio.TimeoutError:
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
        """兼容旧接口：处理单行输出，隐藏进度条碎片和拟人提示。"""

        text = _decode_bytes(raw_line)
        text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
        text = text.replace("\b", "").strip()

        if not text:
            return

        tokens = list(re.finditer(r"(\d+)\s*/\s*(\d+)\s*\[[^\]]*\]", text))
        if tokens:
            for match in tokens:
                current = _safe_int(match.group(1))
                total = _safe_int(match.group(2))
                if total > 0 and 0 <= current <= total:
                    _call_callback(progress_callback, current, total)
            return

        if re.search(r"\d+\s*/\s*\d+\s*\[", text):
            return

        cleaned = re.sub(r"可用\s*[:：]\s*\d+", "", text).strip()
        if not cleaned:
            return
        text = cleaned

        if "可用" in text or (
            len(text) >= 3
            and re.fullmatch(r"[\s\-_=<>\[\]\\/|.·←→↖↗↘↙█]+", text)
        ):
            return

        if any(
            marker in text
            for marker in (
                "完整测速结果已写入",
                "按下 回车键",
                "Ctrl+C",
                "可使用记事本",
            )
        ):
            return

        _emit_log(f"[CFST] {text}", log_callback)
