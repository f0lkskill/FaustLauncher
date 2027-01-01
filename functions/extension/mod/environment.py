from __future__ import annotations

import ctypes
import hashlib
import importlib.util
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .models import BundleRecord, LangEnvironmentStatus, ProjectConfig

FALLBACK_UNITY_VERSION = "6000.3.12f1"

_BIN_CATALOG_PATTERN = re.compile(
    rb"([a-z0-9_./-]+_([0-9a-f]{32})\.bundle).{16,28}?\x20\x00\x00\x00([0-9a-f]{32})",
    re.DOTALL,
)


def default_workspace_root() -> Path:
    """Resolve repository/manager root relative to package location or CWD."""
    here = Path(__file__).resolve()
    # src/limbus_skin_manager/core/environment.py -> repo root (4 parents up)
    cand = here.parents[3]
    if (cand / "pyproject.toml").is_file() or (cand / "src").is_dir():
        return cand
    return Path.cwd()


def resolve_locallow_dir() -> Path:
    """Resolve current user's AppData/LocalLow directory cleanly across Windows environments."""
    if os.name == "nt":
        # Respect APPDATA overrides (tests/sandboxes and the rest of the loader
        # use APPDATA/../LocalLow as the cache root).
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata).parent / "LocalLow"
        try:
            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", ctypes.c_uint32),
                    ("Data2", ctypes.c_uint16),
                    ("Data3", ctypes.c_uint16),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            guid = GUID(
                0xA520A1A4,
                0x1780,
                0x4FF6,
                (ctypes.c_ubyte * 8)(0xBD, 0x18, 0x16, 0x73, 0x43, 0xC5, 0xAF, 0x16),
            )
            p_path = ctypes.c_wchar_p()
            hr = ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(p_path))
            if hr == 0 and p_path.value:
                res = Path(p_path.value)
                ctypes.windll.ole32.CoTaskMemFree(p_path)
                return res
        except Exception:
            pass

        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            return Path(local_app).parent / "LocalLow"

    return Path.home() / "AppData" / "LocalLow"


def discover_steam_roots() -> list[Path]:
    """Read Steam install paths from Windows Registry and libraryfolders.vdf."""
    roots: list[Path] = []
    if os.name == "nt":
        try:
            import winreg

            reg_queries = [
                (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
            ]
            for hkey, subkey, val_name in reg_queries:
                try:
                    with winreg.OpenKey(hkey, subkey) as k:
                        val, _ = winreg.QueryValueEx(k, val_name)
                        if val:
                            p = Path(str(val))
                            if p.exists() and p not in roots:
                                roots.append(p)
                except OSError:
                    continue
        except ImportError:
            pass

    discovered: list[Path] = []
    seen: set[str] = set()

    def _add_lib(p: Path) -> None:
        key = str(p).lower()
        if key not in seen and p.exists():
            seen.add(key)
            discovered.append(p)

    for sr in roots:
        _add_lib(sr)
        vdf = sr / "steamapps" / "libraryfolders.vdf"
        if vdf.exists():
            try:
                txt = vdf.read_text(encoding="utf-8", errors="ignore")
                for m in re.finditer(r'"path"\s+"([^"]+)"', txt):
                    lib_path = Path(m.group(1).replace("\\\\", "\\"))
                    _add_lib(lib_path)
            except OSError:
                pass

    return discovered


def is_valid_game_root(game_root: Path) -> bool:
    """
    Verify that game_root is an actual Limbus Company installation rather than a stale
    empty shell directory (e.g. leftover LimbusCompany_Data/Lang after a Steam library move).
    """
    data_dir = game_root / "LimbusCompany_Data"
    if not data_dir.is_dir():
        return False
    return (game_root / "LimbusCompany.exe").is_file() or (data_dir / "globalgamemanagers").is_file()


def auto_detect_game_root() -> Path:
    """Locate Limbus Company installation directory automatically, ignoring stale empty shells."""
    candidates: list[Path] = []
    for lib in discover_steam_roots():
        candidates.append(lib / "steamapps" / "common" / "Limbus Company")

    for drive in ("C:", "D:", "E:", "F:", "G:", "H:"):
        candidates.extend(
            [
                Path(f"{drive}/Program Files (x86)/Steam/steamapps/common/Limbus Company"),
                Path(f"{drive}/Program Files/Steam/steamapps/common/Limbus Company"),
                Path(f"{drive}/SteamLibrary/steamapps/common/Limbus Company"),
                Path(f"{drive}/Steam/steamapps/common/Limbus Company"),
                Path(f"{drive}/Games/Limbus Company"),
            ]
        )

    # Pass 1: Prefer complete installation containing both executable and Unity data header
    for cand in candidates:
        if (cand / "LimbusCompany.exe").is_file() and (cand / "LimbusCompany_Data" / "globalgamemanagers").is_file():
            return cand

    # Pass 2: Accept valid installation containing either executable or globalgamemanagers
    for cand in candidates:
        if is_valid_game_root(cand):
            return cand

    return candidates[0] if candidates else Path("C:/Program Files (x86)/Steam/steamapps/common/Limbus Company")


def load_config(root: Path | None = None) -> ProjectConfig:
    """Load manager configuration from config files and environment overrides."""
    ws_root = Path(root).resolve() if root is not None else default_workspace_root()
    raw: dict[str, Any] = {}
    for cfg_name in ("config.json", "config.local.json"):
        cfg_path = ws_root / cfg_name
        if cfg_path.exists():
            try:
                loaded = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
                if isinstance(loaded, dict):
                    for k, v in loaded.items():
                        if v not in (None, ""):
                            raw[k] = v
            except Exception:
                pass

    locallow = resolve_locallow_dir()
    game_root_str = os.environ.get("LIMBUS_GAME_ROOT") or str(raw.get("game_root") or "").strip()
    catalog_dir_str = os.environ.get("LIMBUS_CATALOG_DIR") or str(raw.get("addressables_catalog_dir") or "").strip()
    cache_root_str = os.environ.get("LIMBUS_CACHE_ROOT") or str(raw.get("unity_cache_root") or "").strip()
    lang_override = os.environ.get("LIMBUS_LANG") or str(raw.get("active_lang_override") or "").strip()

    game_root = Path(game_root_str) if game_root_str else auto_detect_game_root()
    catalog_dir = (
        Path(catalog_dir_str)
        if catalog_dir_str
        else (locallow / "ProjectMoon" / "LimbusCompany" / "com.unity.addressables")
    )
    cache_root = (
        Path(cache_root_str)
        if cache_root_str
        else (locallow / "Unity" / "ProjectMoon_LimbusCompany")
    )

    def _rel(key: str, default: str) -> Path:
        p = Path(str(raw.get(key) or default))
        return p if p.is_absolute() else (ws_root / p)

    return ProjectConfig(
        workspace_root=ws_root,
        game_root=game_root,
        addressables_catalog_dir=catalog_dir,
        unity_cache_root=cache_root,
        active_lang_override=lang_override,
        mods_dir=_rel("mods_dir", "mods"),
        build_dir=_rel("build_dir", ".build"),
        state_dir=_rel("state_dir", ".state"),
    )


def save_game_root_override(workspace_root: Path, new_game_root: str) -> None:
    """Persist custom game_root override atomically in config.local.json."""
    cfg_path = workspace_root / "config.local.json"
    data: dict[str, Any] = {}
    if cfg_path.is_file():
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            pass
    data["game_root"] = new_game_root
    tmp = cfg_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(cfg_path)


def detect_unity_version(cfg: ProjectConfig) -> str:
    """Read exact Unity engine version from globalgamemanagers header."""
    ggm = cfg.game_data_dir / "globalgamemanagers"
    if not ggm.exists():
        return "unknown"
    try:
        with ggm.open("rb") as f:
            header = f.read(128)
        m = re.search(rb"\d{4}\.\d+\.\d+[a-z]\d+", header)
        return m.group(0).decode("ascii") if m else "unknown"
    except Exception:
        return "unknown"


def parse_unity6_catalog_bin(catalog_bin_path: Path, unity_cache_root: Path) -> list[BundleRecord]:
    """Parse Unity 6000.3 binary catalog_S1.bin without external dependencies."""
    if not catalog_bin_path.exists():
        raise FileNotFoundError(f"Binary catalog not found: {catalog_bin_path}")

    raw = catalog_bin_path.read_bytes()
    records: list[BundleRecord] = []
    seen: set[str] = set()
    # Authoritative hot-updated catalog_S1.bin must strictly check exact version_hash
    # so stale obsolete directories are never mistakenly treated as active caches after game updates.
    allow_static_fallback = catalog_bin_path.name.lower() != "catalog_s1.bin"

    for bfile_bytes, ver_hash_bytes, top_hash_bytes in _BIN_CATALOG_PATTERN.findall(raw):
        bname = bfile_bytes.decode("utf-8", errors="ignore")
        if bname in seen:
            continue
        seen.add(bname)

        th = top_hash_bytes.decode("ascii")
        ver_h = ver_hash_bytes.decode("ascii")
        data_file = unity_cache_root / th / ver_h / "__data"
        exists = data_file.is_file()
        if not exists and allow_static_fallback:
            # Fallback ONLY when reading static catalog.bin while LocalLow holds hot-updated version subdir
            top_dir = unity_cache_root / th
            if top_dir.is_dir():
                candidates = [p / "__data" for p in top_dir.iterdir() if p.is_dir() and (p / "__data").is_file()]
                if candidates:
                    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)
                    data_file = candidates[0]
                    ver_h = data_file.parent.name
                    exists = True
        size = data_file.stat().st_size if exists else 0

        records.append(
            BundleRecord(
                bundle_filename=bname,
                top_folder_hash=th,
                version_hash=ver_h,
                data_path=data_file,
                is_cached=exists,
                size_bytes=size,
            )
        )

    return records


def is_core_personality_role(role: str) -> bool:
    """Return True if a personality bundle role is a required core bundle (main/sd/external_sd)."""
    return role in ("main", "sd", "external_sd")


def classify_personality_bundle_role(bundle_filename: str) -> tuple[int, str] | None:
    """
    Classify a personality Addressables bundle filename into (personality_id, stable_role).
    Supports main, sd, and generic p<pid>_additionaltimeline_* combo/follow-up bundles.
    The returned role is Windows-filename safe (no ':') and invariant across version-hash updates.
    """
    fname = str(bundle_filename or "").strip()
    m = re.match(r"^p(\d+)_", fname)
    if not m:
        return None
    pid = int(m.group(1))
    if "_sd_assets_all_" in fname:
        return pid, "sd"
    if "_assets_all_" in fname:
        return pid, "main"
    low = fname.lower()
    marker = f"p{pid}_additionaltimeline_"
    if low.startswith(marker):
        rest = low[len(marker) :]
        rest = re.sub(r"_[0-9a-f]{32}\.bundle$", "", rest)
        rest = re.sub(r"\.bundle$", "", rest)
        m_follow = re.search(rf"characterfollowtimeline_{pid}_(\d+)$", rest)
        if m_follow:
            return pid, f"additionaltimeline_follow_{m_follow.group(1)}"
        for prefix in (
            f"assets_timeline_special_{pid}_",
            "assets_timeline_special_",
            "assets_timeline_",
            "assets_",
        ):
            if rest.startswith(prefix):
                rest = rest[len(prefix) :]
                break
        cleaned = re.sub(r"[^a-z0-9_]+", "_", rest).strip("_")
        if not cleaned:
            cleaned = hashlib.sha1(low.encode("utf-8")).hexdigest()[:8]
        elif len(cleaned) > 40:
            cleaned = f"{cleaned[:31]}_{hashlib.sha1(cleaned.encode('utf-8')).hexdigest()[:8]}"
        return pid, f"additionaltimeline_{cleaned}"
    return None


def find_personality_bundles(cfg: ProjectConfig, personality_id: int) -> dict[str, BundleRecord]:
    """Locate main, sd, and additionaltimeline BundleRecord entries for a personality ID."""
    if not cfg.catalog_bin_path.exists():
        return {}
    records = parse_unity6_catalog_bin(cfg.catalog_bin_path, cfg.unity_cache_root)
    result: dict[str, BundleRecord] = {}
    for rec in records:
        parsed = classify_personality_bundle_role(rec.bundle_filename)
        if parsed is not None and parsed[0] == personality_id:
            result[parsed[1]] = rec
    if "main" in result and "sd" not in result and result["main"].is_cached:
        from .external_sd import discover_external_sd_bundle_for_pid

        ext_sd = discover_external_sd_bundle_for_pid(
            cfg,
            personality_id,
            result["main"],
            catalog_records=records,
        )
        if ext_sd is not None:
            result["external_sd"] = ext_sd
    return result


def find_all_personality_bundles(cfg: ProjectConfig) -> dict[int, dict[str, BundleRecord]]:
    """Index all p<pid>_ main/sd/additionaltimeline bundles from catalog_S1.bin in one pass."""
    if not cfg.catalog_bin_path.exists():
        return {}
    records = parse_unity6_catalog_bin(cfg.catalog_bin_path, cfg.unity_cache_root)
    by_pid: dict[int, dict[str, BundleRecord]] = {}
    for rec in records:
        parsed = classify_personality_bundle_role(rec.bundle_filename)
        if parsed is None:
            continue
        pid, role = parsed
        by_pid.setdefault(pid, {})[role] = rec
    return by_pid


def match_bundle_record_by_query(records: list[BundleRecord], bundle_query: str) -> BundleRecord | None:
    """Match a shared/effect BundleRecord with prefix-priority and cached preference."""
    q = str(bundle_query or "").strip().lower()
    if not q or not records:
        return None
    matches = [rec for rec in records if q in rec.bundle_filename.lower()]
    if not matches:
        return None
    cached_matches = [rec for rec in matches if rec.is_cached]
    pool = cached_matches if cached_matches else matches

    def _rank(rec: BundleRecord) -> tuple[int, int, str]:
        fname = rec.bundle_filename.lower()
        base = Path(fname).name
        if base == q or base.startswith(f"{q}_assets_all_") or base.startswith(f"{q}_"):
            tier = 0
        elif base.startswith(q):
            tier = 1
        elif f"/{q}_" in fname:
            tier = 2
        else:
            tier = 3
        return (tier, len(rec.bundle_filename), rec.bundle_filename)

    pool.sort(key=_rank)
    return pool[0]


def find_bundle_by_query(cfg: ProjectConfig, bundle_query: str) -> BundleRecord | None:
    """Locate a shared/effect BundleRecord by query (prefers exact/prefix match and cached files)."""
    q = str(bundle_query or "").strip().lower()
    if not q or not cfg.catalog_bin_path.exists():
        return None
    records = parse_unity6_catalog_bin(cfg.catalog_bin_path, cfg.unity_cache_root)
    return match_bundle_record_by_query(records, q)


class LangDetector:
    """Detect active custom localization pack (e.g., LLC_zh-CN) and its version metadata."""

    @staticmethod
    def _read_version_metadata(lang_dir: Path) -> tuple[str, str]:
        # Official LLC_zh-CN metadata lives at Info/version.json (e.g. {"version": 2026111901, "notice": ""})
        rel_json_candidates = (
            Path("Info/version.json"),
            Path("Info.json"),
            Path("info.json"),
            Path("version.json"),
            Path("manifest.json"),
        )
        for rel in rel_json_candidates:
            fp = lang_dir / rel
            if fp.is_file():
                try:
                    data = json.loads(fp.read_text(encoding="utf-8-sig"))
                    if isinstance(data, dict):
                        for key in ("version", "ver", "tag_name", "release_version", "notice"):
                            val = str(data.get(key) or "").strip()
                            if val:
                                return val, rel.as_posix()
                except Exception:
                    pass

        for fname in ("version.txt", "VERSION", "ver.txt"):
            fp = lang_dir / fname
            if fp.is_file():
                try:
                    txt = fp.read_text(encoding="utf-8-sig").strip().splitlines()
                    if txt and txt[0].strip():
                        return txt[0].strip()[:64], fname
                except Exception:
                    pass

        # Fallback: compute Personalities.json timestamp & entry count
        pfile = lang_dir / "Personalities.json"
        if pfile.is_file():
            try:
                mtime = datetime.fromtimestamp(pfile.stat().st_mtime, tz=timezone.utc).strftime("%Y-%m-%d")
                raw = json.loads(pfile.read_text(encoding="utf-8-sig"))
                count = len(raw.get("dataList") or []) if isinstance(raw, dict) else 0
                return f"mtime:{mtime} ({count} personalities)", "Personalities.json"
            except Exception:
                pass
        return "unknown", ""

    @classmethod
    def detect(cls, cfg: ProjectConfig) -> LangEnvironmentStatus:
        lang_name = ""
        target: Path | None = None
        warnings: list[str] = []

        if cfg.active_lang_override:
            lang_name = cfg.active_lang_override
            cand = cfg.lang_root_dir / lang_name
            target = cand if cand.is_dir() else None
            if target is None:
                warnings.append(f"指定的语言目录不存在：{cand}")
        else:
            cfg_file = cfg.lang_root_dir / "config.json"
            if cfg_file.is_file():
                try:
                    data = json.loads(cfg_file.read_text(encoding="utf-8-sig"))
                    lang_name = str(data.get("lang", "")).strip()
                    if lang_name:
                        cand = cfg.lang_root_dir / lang_name
                        if cand.is_dir():
                            target = cand
                        else:
                            warnings.append(f"Lang/config.json 指向的目录不存在：{lang_name}")
                except Exception as exc:
                    warnings.append(f"读取 Lang/config.json 失败：{exc}")

        if target is None:
            return LangEnvironmentStatus(
                active_lang=lang_name,
                lang_dir=None,
                is_detected=False,
                version="",
                version_source="",
                warnings=warnings,
            )

        version, ver_src = cls._read_version_metadata(target)
        if not (target / "Personalities.json").is_file():
            warnings.append("汉化目录缺少 Personalities.json，部分文本可能未安装完整。")

        return LangEnvironmentStatus(
            active_lang=lang_name,
            lang_dir=target,
            is_detected=True,
            version=version,
            version_source=ver_src,
            warnings=warnings,
        )


def check_python_deps() -> dict[str, str]:
    """Check runtime availability of required Python binary packages."""
    pkgs = ("lz4", "PIL", "UnityPy", "etcpak", "astc_encoder", "texture2ddecoder")
    return {
        pkg: ("installed" if importlib.util.find_spec(pkg) is not None else "missing")
        for pkg in pkgs
    }


def is_game_running_fallback(process_name: str = "LimbusCompany.exe") -> bool:
    """Unified game-process check: prefers zombie-safe Win32 watcher, falls back to tasklist."""
    if os.name != "nt":
        return False
    try:
        from ..runtime.process_watch import is_game_running

        return is_game_running(process_name)
    except Exception:
        pass
    try:
        out = subprocess.check_output(
            ["tasklist", "/FI", f"IMAGENAME eq {process_name}", "/NH"],
            text=True,
            errors="ignore",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return process_name.lower() in out.lower()
    except Exception:
        return False
