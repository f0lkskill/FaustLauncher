"""游戏资源索引与缓存目录解析。

这里负责把游戏的 Addressables 目录索引（catalog）转换成 bundle 记录，
并根据人格编号或 bundle 名称查询对应的 Unity 缓存文件。所有路径都来自
传入的 :class:`ProjectPaths`，不直接写死用户的游戏目录。
"""

from __future__ import annotations

import os
import re
from pathlib import Path

from .models import BundleInfo, ProjectPaths

_UNITY_FALLBACK = "6000.3.12f1"

# catalog_S1.bin 中每条资源记录包含 bundle 文件名、版本哈希与顶层目录哈希。
_CATALOG_RE = re.compile(
    rb"([a-z0-9_./-]+_([0-9a-f]{32})\.bundle).{16,28}?"
    rb"\x20\x00\x00\x00([0-9a-f]{32})",
    re.DOTALL,
)


def resolve_locallow_dir() -> Path:
    """返回当前用户的 LocalLow 目录。

    优先使用环境变量 ``APPDATA`` 的同级 LocalLow，便于沙箱测试覆盖；
    没有环境变量时再回退到 Windows 已知文件夹。
    """
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata).parent / "LocalLow"
        local = os.environ.get("LOCALAPPDATA")
        if local:
            return Path(local).parent / "LocalLow"
    return Path.home() / "AppData" / "LocalLow"


def _cache_candidates(root: Path, top_hash: str, version_hash: str) -> list[Path]:
    """返回某个资源在 Unity 缓存下可能存在的 ``__data`` 路径。"""
    exact = root / top_hash / version_hash / "__data"
    if exact.is_file():
        return [exact]
    top_dir = root / top_hash
    if not top_dir.is_dir():
        return []
    found = [item / "__data" for item in top_dir.iterdir() if (item / "__data").is_file()]
    found.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return found


def parse_catalog(paths: ProjectPaths) -> list[BundleInfo]:
    """解析 catalog 索引并返回全部 bundle 记录。"""
    # 1. 定位并读取资源目录索引文件。
    catalog = paths.catalog_file
    if not catalog.is_file():
        return []
    raw = catalog.read_bytes()
    strict = catalog.name.lower() == "catalog_s1.bin"

    # 2. 逐条解析 bundle 文件名与版本/顶层哈希。
    records: list[BundleInfo] = []
    seen: set[str] = set()
    for file_bytes, ver_bytes, top_bytes in _CATALOG_RE.findall(raw):
        filename = file_bytes.decode("utf-8", errors="ignore")
        if filename in seen:
            continue
        seen.add(filename)
        version_hash = ver_bytes.decode("ascii")
        top_hash = top_bytes.decode("ascii")

        # 2.1 按严格模式或回退模式定位缓存文件。
        candidates = _cache_candidates(paths.cache_root, top_hash, version_hash)
        if strict:
            data_path = paths.cache_root / top_hash / version_hash / "__data"
            cached = data_path.is_file()
        elif candidates:
            data_path = candidates[0]
            cached = True
            version_hash = data_path.parent.name
        else:
            data_path = paths.cache_root / top_hash / version_hash / "__data"
            cached = False

        # 2.2 记录缓存大小并生成 bundle 信息对象。
        size = data_path.stat().st_size if cached and data_path.is_file() else 0
        records.append(
            BundleInfo(
                filename=filename,
                top_hash=top_hash,
                version_hash=version_hash,
                data_path=data_path,
                cached=cached,
                size=size,
            )
        )
    return records


def classify_bundle(filename: str) -> tuple[int, str] | None:
    """把人格 bundle 文件名归类为 ``(人格编号, 角色)``。

    支持主资源 ``p<id>_assets_all_*``、战斗 SD ``p<id>_sd_assets_all_*``
    以及追加时间线 ``p<id>_additionaltimeline_*``。
    """
    name = str(filename or "").strip()
    match = re.match(r"^p(\d+)_", name)
    if not match:
        return None
    pid = int(match.group(1))
    if "_sd_assets_all_" in name:
        return pid, "sd"
    if "_assets_all_" in name:
        return pid, "main"
    low = name.lower()
    marker = f"p{pid}_additionaltimeline_"
    if not low.startswith(marker):
        return None
    rest = low[len(marker):]
    rest = re.sub(r"_[0-9a-f]{32}\.bundle$", "", rest)
    rest = re.sub(r"\.bundle$", "", rest)
    follow = re.search(rf"characterfollowtimeline_{pid}_(\d+)$", rest)
    if follow:
        return pid, f"additionaltimeline_follow_{follow.group(1)}"
    for prefix in (
        f"assets_timeline_special_{pid}_",
        "assets_timeline_special_",
        "assets_timeline_",
        "assets_",
    ):
        if rest.startswith(prefix):
            rest = rest[len(prefix):]
            break
    cleaned = re.sub(r"[^a-z0-9_]+", "_", rest).strip("_")
    if not cleaned:
        cleaned = "timeline"
    elif len(cleaned) > 40:
        cleaned = cleaned[:32]
    return pid, f"additionaltimeline_{cleaned}"


def index_personalities(records: list[BundleInfo]) -> dict[int, dict[str, BundleInfo]]:
    """把 bundle 记录按人格编号和角色分组。"""
    result: dict[int, dict[str, BundleInfo]] = {}
    for record in records:
        classified = classify_bundle(record.filename)
        if classified is None:
            continue
        pid, role = classified
        result.setdefault(pid, {})[role] = record
    return result


def find_bundle_by_query(records: list[BundleInfo], query: str) -> BundleInfo | None:
    """按名称片段查找共享 bundle，优先精确前缀且已缓存的文件。"""
    q = str(query or "").strip().lower()
    if not q:
        return None
    matches = [item for item in records if q in item.filename.lower()]
    if not matches:
        return None
    cached = [item for item in matches if item.cached]
    pool = cached or matches

    def rank(item: BundleInfo) -> tuple[int, int, str]:
        base = Path(item.filename.lower()).name
        if base == q or base.startswith(f"{q}_assets_all_") or base.startswith(f"{q}_"):
            level = 0
        elif base.startswith(q):
            level = 1
        elif f"/{q}_" in item.filename.lower():
            level = 2
        else:
            level = 3
        return level, len(item.filename), item.filename

    pool.sort(key=rank)
    return pool[0]


def resolve_bundle_data(record: BundleInfo) -> Path | None:
    """返回 bundle 对应的 ``__data``，未缓存时返回 None。"""
    if record.cached and record.data_path.is_file():
        return record.data_path
    return None
