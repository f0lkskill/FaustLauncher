"""
Generic discovery of external exclusive SD AssetBundles (e.g. s7_260430_produce_assets_all_*.bundle)
referenced via SerializedFile externals (CAB-*) when a personality's main p<pid>_assets_all bundle
does not embed its own <pid>_*_SDAtlas.
"""

from __future__ import annotations

import re
import warnings
from pathlib import Path
from typing import Any, Iterable

from .models import BundleRecord, ProjectConfig

_CAB_NAME_RE = re.compile(r"(CAB-[0-9a-fA-F]{16,})")
_OTHER_PID_ATLAS_RE = re.compile(r"^(1\d{4})_")

# Process-local caches keyed by catalog & file mtime so repeated status/plan calls are instant.
_PRODUCE_CAB_INDEX_CACHE: dict[tuple[str, int, int], dict[str, BundleRecord]] = {}
_EXTERNAL_SD_RESULT_CACHE: dict[tuple[str, int, int, str, int, int, int], BundleRecord | None] = {}


def clear_external_sd_caches() -> None:
    """Clear in-memory CAB/external-SD discovery caches (used by tests or after cache purges)."""
    _PRODUCE_CAB_INDEX_CACHE.clear()
    _EXTERNAL_SD_RESULT_CACHE.clear()


def _is_candidate_external_sd_bundle_name(bundle_filename: str) -> bool:
    low = str(bundle_filename or "").strip().lower()
    if not low or re.match(r"^p\d+_", low):
        return False
    return "_produce_" in low


def _ensure_unitypy_fallback() -> Any:
    import UnityPy

    if not getattr(UnityPy.config, "FALLBACK_UNITY_VERSION", None):
        from .environment import FALLBACK_UNITY_VERSION

        UnityPy.config.FALLBACK_UNITY_VERSION = FALLBACK_UNITY_VERSION
    return UnityPy


def _extract_bundle_cab_names(data_path: Path) -> set[str]:
    UnityPy = _ensure_unitypy_fallback()

    cabs: set[str] = set()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            env = UnityPy.load(data_path.read_bytes())
        for fname in getattr(env.file, "files", {}).keys():
            m = _CAB_NAME_RE.search(str(fname))
            if m and not str(fname).lower().endswith((".ress", ".resource")):
                cabs.add(m.group(1))
    except Exception:
        return set()
    return cabs


def _get_produce_cab_index(
    cfg: ProjectConfig,
    catalog_records: list[BundleRecord],
) -> dict[str, BundleRecord]:
    cat_path = cfg.catalog_bin_path
    try:
        st = cat_path.stat()
        cache_key = (str(cat_path.resolve()), int(st.st_mtime_ns), int(st.st_size))
    except OSError:
        cache_key = (str(cat_path), 0, len(catalog_records))

    cached = _PRODUCE_CAB_INDEX_CACHE.get(cache_key)
    if cached is not None:
        return cached

    cab_index: dict[str, BundleRecord] = {}
    for rec in catalog_records:
        if not rec.is_cached or not rec.data_path.is_file():
            continue
        if not _is_candidate_external_sd_bundle_name(rec.bundle_filename):
            continue
        for cab in _extract_bundle_cab_names(rec.data_path):
            cab_index.setdefault(cab, rec)

    if len(_PRODUCE_CAB_INDEX_CACHE) > 8:
        _PRODUCE_CAB_INDEX_CACHE.clear()
    _PRODUCE_CAB_INDEX_CACHE[cache_key] = cab_index
    return cab_index


def _inspect_main_bundle_for_external_sd(main_data_path: Path, pid_str: str) -> tuple[bool, set[str]]:
    """Return (has_own_pid_atlas, external_cab_names) for a personality's main bundle."""
    try:
        UnityPy = _ensure_unitypy_fallback()
    except Exception:
        return False, set()

    has_own_atlas = False
    ext_cabs: set[str] = set()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            env = UnityPy.load(main_data_path.read_bytes())
        for obj in env.objects:
            if obj.type.name != "SpriteAtlas":
                continue
            try:
                sa_name = str(obj.read_typetree().get("m_Name") or "")
            except Exception:
                continue
            if pid_str in sa_name:
                has_own_atlas = True
                break
        if has_own_atlas:
            return True, set()

        for sf in getattr(env.file, "files", {}).values():
            for ext in getattr(sf, "externals", None) or ():
                ep = str(getattr(ext, "path", "") or getattr(ext, "guid", "") or "")
                m = _CAB_NAME_RE.search(ep)
                if m:
                    ext_cabs.add(m.group(1))
    except Exception:
        return False, set()
    return has_own_atlas, ext_cabs


def _verify_exclusive_pid_sd_bundle(candidate_path: Path, pid_str: str) -> bool:
    """
    Strict exclusivity guard: candidate external bundle MUST contain at least one SpriteAtlas
    belonging to pid_str, and MUST NOT contain any SpriteAtlas belonging to another 5-digit personality PID.
    """
    try:
        UnityPy = _ensure_unitypy_fallback()
    except Exception:
        return False

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            env = UnityPy.load(candidate_path.read_bytes())
        matched_own = False
        for obj in env.objects:
            if obj.type.name != "SpriteAtlas":
                continue
            try:
                sa_name = str(obj.read_typetree().get("m_Name") or "")
            except Exception:
                continue
            if pid_str in sa_name:
                matched_own = True
            m_other = _OTHER_PID_ATLAS_RE.match(sa_name)
            if m_other and m_other.group(1) != pid_str:
                return False
        return matched_own
    except Exception:
        return False


def discover_external_sd_bundle_for_pid(
    cfg: ProjectConfig,
    personality_id: int,
    main_rec: BundleRecord | None,
    *,
    catalog_records: list[BundleRecord] | None = None,
) -> BundleRecord | None:
    """
    If personality_id's main bundle does not embed its own <pid>_*_SDAtlas, inspect its external
    CAB-* references and locate an exclusive cached *_produce_* bundle carrying that PID's SDAtlas.
    """
    if personality_id <= 0 or main_rec is None or not main_rec.is_cached or not main_rec.data_path.is_file():
        return None

    cat_path = cfg.catalog_bin_path
    if not cat_path.is_file():
        return None

    try:
        cat_st = cat_path.stat()
        main_st = main_rec.data_path.stat()
        res_key = (
            str(cat_path.resolve()),
            int(cat_st.st_mtime_ns),
            int(cat_st.st_size),
            str(main_rec.data_path.resolve()),
            int(main_st.st_mtime_ns),
            int(main_st.st_size),
            int(personality_id),
        )
    except OSError:
        res_key = None

    if res_key is not None and res_key in _EXTERNAL_SD_RESULT_CACHE:
        return _EXTERNAL_SD_RESULT_CACHE[res_key]

    pid_str = str(int(personality_id))
    has_own_atlas, ext_cabs = _inspect_main_bundle_for_external_sd(main_rec.data_path, pid_str)
    found: BundleRecord | None = None

    if not has_own_atlas and ext_cabs:
        records = catalog_records
        if records is None:
            from .environment import parse_unity6_catalog_bin

            records = parse_unity6_catalog_bin(cat_path, cfg.unity_cache_root)
        cab_index = _get_produce_cab_index(cfg, records)
        seen_paths: set[Path] = set()
        for cab in sorted(ext_cabs):
            cand = cab_index.get(cab)
            if cand is None or cand.data_path in seen_paths or not cand.data_path.is_file():
                continue
            seen_paths.add(cand.data_path)
            if _verify_exclusive_pid_sd_bundle(cand.data_path, pid_str):
                found = cand
                break

    if res_key is not None:
        if len(_EXTERNAL_SD_RESULT_CACHE) > 256:
            _EXTERNAL_SD_RESULT_CACHE.clear()
        _EXTERNAL_SD_RESULT_CACHE[res_key] = found
    return found


def attach_external_sd_bundles(
    cfg: ProjectConfig,
    bundles_by_pid: dict[int, dict[str, BundleRecord]],
    pids: Iterable[int],
    *,
    catalog_records: list[BundleRecord] | None = None,
) -> None:
    """Enrich bundles_by_pid in place with 'external_sd' for requested PIDs whose main bundle delegates SD to a produce bundle."""
    records_cache = catalog_records
    for pid in sorted({int(p) for p in pids if int(p) > 0}):
        pid_bundles = bundles_by_pid.get(pid)
        if not pid_bundles:
            continue
        if "sd" in pid_bundles or "external_sd" in pid_bundles:
            continue
        main_rec = pid_bundles.get("main")
        if main_rec is None or not main_rec.is_cached:
            continue
        if records_cache is None and cfg.catalog_bin_path.is_file():
            from .environment import parse_unity6_catalog_bin

            records_cache = parse_unity6_catalog_bin(cfg.catalog_bin_path, cfg.unity_cache_root)
        ext_sd = discover_external_sd_bundle_for_pid(
            cfg,
            pid,
            main_rec,
            catalog_records=records_cache,
        )
        if ext_sd is not None:
            pid_bundles["external_sd"] = ext_sd
