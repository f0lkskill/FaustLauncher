"""系统 hosts 受管区块管理：备份、原子写入、还原与条目查看。"""

from __future__ import annotations

import os
import platform
import shutil
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Any, Optional

from .common import _is_valid_ip
from .config import CF_DOMAINS, CFRONT_ENDPOINTS, HOSTS_MARKERS
from .models import CloudFrontSelection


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
