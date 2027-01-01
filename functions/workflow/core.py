"""YisangMirrorFlow 的核心逻辑（不依赖 pywebview）。

每个包就是 ``cache/workshop/<包名>`` 下的一个文件夹：
  · 用户把 .zip / .bank / .carra2 / .rebank 放进该文件夹；
  · 解包时把 .zip 内第一个顶层目录的内容解压到包根目录；
  · 打包时把它作为 mod_loader 的 --work-dir；
  · .workflow_job.json 记录 worker 进程与结果，供总览页/子窗口轮询。
"""

from __future__ import annotations

import base64
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime
from pathlib import Path

WORKFLOW_NAME = "YisangMirrorFlow"
VERSION = "0.0.24"

if getattr(sys, "frozen", False):
    # 打包后模块在 _internal 里，用户数据不能写进去；包目录放在 exe 同级，
    # 与启动器其它可写目录保持一致。运行数据沿用旧版 exe 同级的
    # tools/workflow 位置，升级后原有 settings.json 仍可读取。
    try:
        from functions.base.common.path_utils import get_app_root
        PROJECT_ROOT = Path(get_app_root(create=False))
    except Exception:
        PROJECT_ROOT = Path(sys.executable).resolve().parent
    WORKFLOW_DIR = PROJECT_ROOT / "tools" / "workflow"
    WORKER_SCRIPT = None
else:
    WORKFLOW_DIR = Path(__file__).resolve().parent
    PROJECT_ROOT = WORKFLOW_DIR.parent.parent
    WORKER_SCRIPT = WORKFLOW_DIR / "main.py"
#: 工作区统一放在 cache 下，打包版和源码版都不依赖仓库里的旧 mods 目录。
WORKSHOP_DIR = PROJECT_ROOT / "cache" / "workshop"
#: 旧版开发目录（原 tools/workflow/mods），首次创建时把里面的包迁移到 cache/workshop。
LEGACY_MODS_DIR = PROJECT_ROOT / "tools" / "workflow" / "mods"
SETTINGS_FILE = WORKFLOW_DIR / "settings.json"

JOB_NAME = ".workflow_job.json"
# loader 的实时状态（进度 + 线程）统一写在同一个 JSON 里
STATE_NAME = "loader_state.json"
LOG_NAME = "log.txt"
WORKER_LOG_NAME = "workflow.log"
MANIFEST_NAME = "launcher_manifest.json"

# 包类型 / 发布信息的本地文件（均以 . 或固定名存放，不参与打包上传）
KIND_NAME = ".workflow_kind"           # {"kind": "mod"|"addon"}
PUBLISH_STATE_NAME = ".workflow_publish.json"  # {"last_version": "x"}
INFO_MOD_NAME = "mod_info.json"
INFO_PACK_NAME = "pack.json"
INFO_ADDON_NAME = "addon_info.json"
ICON_NAME = "icon.png"
LOAD_EXTS = (".bank", ".carra2", ".rebank")

ADDON_SCR_TEMPLATE = (
    "# 插件代码入口: 在此编写插件的加载逻辑\n"
    "# 可用全局变量: ADDON_ARG (含 AddonManager / AddonName)\n"
    "# 完整示例请参考 addons/example/scr.py\n"
)

ALLOWED_EXTS = (".zip", ".7z", ".rar", ".bank", ".carra2", ".rebank", ".back")
IGNORED_NAMES = {
    JOB_NAME, STATE_NAME, LOG_NAME, WORKER_LOG_NAME,
    MANIFEST_NAME, KIND_NAME, PUBLISH_STATE_NAME,
}
STAGE_TOTAL = 4
STAGE_TITLES = {
    1: "准备打包",
    2: "压缩 lunartime → carra2",
    3: "bank → rebank",
    4: "打包完成",
}


def ensure_dirs() -> None:
    WORKSHOP_DIR.mkdir(parents=True, exist_ok=True)
    # 源码开发时旧工作区在 tools/workflow/mods；一次性迁到 cache/workshop，
    # 之后只使用新目录，打包版也不会再有仓库目录依赖。
    if LEGACY_MODS_DIR.is_dir() and not LEGACY_MODS_DIR.is_symlink():
        for item in list(LEGACY_MODS_DIR.iterdir()):
            target = WORKSHOP_DIR / item.name
            if target.exists():
                continue
            try:
                shutil.move(str(item), str(target))
            except OSError:
                pass
        try:
            LEGACY_MODS_DIR.rmdir()
        except OSError:
            pass


def clean_asset_info_files(root) -> int:
    """删除包根 ``Assets/`` 下所有子目录里的 ``__info`` / ``*_info`` 文件。

    这些是 Unity 资源缓存元数据，不应随 Mod 包发布；打包前静默清理，
    返回删除数量。
    """
    from functions.base.common.asset_info import clean_asset_info_files as _clean
    return _clean(root)


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _read_json(path: Path) -> dict:
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, data: dict) -> bool:
    tmp = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)
        return True
    except OSError:
        return False
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _read_text(path: Path, encoding: str = "utf-8") -> str:
    try:
        return path.read_text(encoding=encoding)
    except OSError:
        return ""


def pid_alive(pid: int) -> bool:
    if not pid:
        return False
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return False


# ---------------------------------------------------------------------------
# 设置 / 游戏路径
# ---------------------------------------------------------------------------

def load_settings() -> dict:
    data = _read_json(SETTINGS_FILE)
    data.setdefault("game_path", "")
    data.setdefault("threads", 0)
    return data


def save_settings(settings: dict) -> None:
    _write_json(SETTINGS_FILE, settings)


def config_game_path() -> str:
    """读取启动器 config/settings.json 里的游戏路径。"""
    data = _read_json(PROJECT_ROOT / "config" / "settings.json")
    value = data.get("game_path")
    if isinstance(value, dict):
        value = value.get("value")
    return normalize_game_path(value)


# 游戏根目录之下的已知子目录链（大小写不敏感）。
# 用户经常把音效目录（原版 bank 所在处）整段填进“游戏路径”，
# 只要尾部能对上这条链的一段，就一路回退到游戏根目录。
_GAME_SUBPATH = ("LimbusCompany_Data", "StreamingAssets", "Assets",
                 "Sound", "FMODBuilds", "Desktop")


def _trim_game_subpath(text: str) -> str:
    parts = [p for p in text.split(os.sep) if p]
    if not parts:
        return text
    drop = 0
    for k in range(len(_GAME_SUBPATH), 1, -1):
        tail = [p.lower() for p in parts[-k:]]
        if len(tail) == k and tail == [c.lower() for c in _GAME_SUBPATH[-k:]]:
            drop = k
            break
    if drop == 0 and parts[-1].lower() == _GAME_SUBPATH[0].lower():
        drop = 1  # 只填到 LimbusCompany_Data 也回退一级
    trimmed = text
    for _ in range(drop):
        parent = os.path.dirname(trimmed)
        if not parent or parent == trimmed:
            break
        trimmed = parent
    return trimmed


def normalize_game_path(value) -> str:
    text = str(value or "").strip().strip('"').strip("'")
    if not text:
        return ""
    text = os.path.expandvars(os.path.expanduser(text))
    text = text.replace("/", os.sep)
    if not os.path.isabs(text):
        text = os.path.abspath(text)
    if os.path.isfile(text) or text.lower().endswith(".exe"):
        text = os.path.dirname(text)
    return _trim_game_subpath(os.path.normpath(text))


def resolve_game_path() -> str:
    settings = load_settings()
    path = normalize_game_path(settings.get("game_path"))
    if path:
        return path
    return config_game_path()


def sound_dir_for(game_path: str) -> str:
    if not game_path:
        return ""
    return os.path.join(
        game_path, "LimbusCompany_Data", "StreamingAssets", "Assets",
        "Sound", "FMODBuilds", "Desktop",
    )


def _has_original_banks(path: str) -> bool:
    """目录里确实有原版 FMOD bank 才算数（空的 Desktop 不算就绪）。"""
    if not path or not os.path.isdir(path):
        return False
    return bool(glob.glob(os.path.join(path, "*.bank")))


def find_sound_dir(game_path: str) -> str:
    """从游戏路径推导原版 bank 所在目录；找不到时返回空字符串。

    game_path 允许是游戏根目录，也可以是布局中间的任何一级
    （LimbusCompany_Data、…、Sound、FMODBuilds、Desktop 本身）。
    """
    if not game_path:
        return ""
    parts = [p for p in os.path.normpath(game_path).split(os.sep) if p]
    chain = _GAME_SUBPATH
    for m in range(min(len(chain), len(parts)), -1, -1):
        if m and [p.lower() for p in parts[-m:]] != [c.lower() for c in chain[:m]]:
            continue
        cand = game_path if m == len(chain) else os.path.join(game_path, *chain[m:])
        if _has_original_banks(cand):
            return cand
    # 常见变体：bank 直接放 FMODBuilds、或根目录多套了一层
    for pattern in (
        "LimbusCompany_Data/StreamingAssets/Assets/Sound/FMODBuilds",
        "*/Sound/FMODBuilds/Desktop",
        "*/StreamingAssets/Assets/Sound/FMODBuilds/Desktop",
    ):
        for cand in glob.glob(os.path.join(game_path, pattern)):
            cand = os.path.normpath(cand)
            if _has_original_banks(cand):
                return cand
    return ""


def resolve_sound_dir() -> str:
    return find_sound_dir(resolve_game_path())


def game_info() -> dict:
    path = resolve_game_path()
    sound = find_sound_dir(path)
    return {
        "path": path,
        "path_exists": bool(path and os.path.isdir(path)),
        "sound_dir": sound or sound_dir_for(path),
        "sound_exists": bool(sound),
        "source": "workflow" if load_settings().get("game_path") else "launcher",
    }


def set_game_path(value) -> dict:
    path = normalize_game_path(value)
    settings = load_settings()
    settings["game_path"] = path
    save_settings(settings)
    return game_info()


def resolve_threads() -> int:
    settings = load_settings()
    try:
        threads = int(settings.get("threads") or 0)
    except (TypeError, ValueError):
        threads = 0
    if threads <= 0:
        config = _read_json(PROJECT_ROOT / "config" / "settings.json")
        value = config.get("mod_loader_threads")
        if isinstance(value, dict):
            value = value.get("value")
        try:
            threads = int(value or 0)
        except (TypeError, ValueError):
            threads = 0
    if threads <= 0:
        threads = 5
    return max(1, min(10, threads))


def set_threads(value) -> dict:
    try:
        threads = int(value)
    except (TypeError, ValueError):
        threads = resolve_threads()
    settings = load_settings()
    settings["threads"] = max(1, min(10, threads))
    save_settings(settings)
    return {"threads": settings["threads"]}


# ---------------------------------------------------------------------------
# 包 / 文件
# ---------------------------------------------------------------------------

def safe_package_name(name) -> str:
    text = str(name or "").strip()
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", text)
    text = text.strip(" .")
    if not text:
        text = "新包"
    return text[:60]


def package_dir(name) -> Path:
    return WORKSHOP_DIR / safe_package_name(name)


def _init_package_dir(path: Path, name: str, kind: str) -> None:
    """在 path 处初始化一个包目录（调用方保证目录不存在）。"""
    path.mkdir(parents=True, exist_ok=False)
    try:
        _write_json(path / KIND_NAME, {"kind": kind})
        if kind == "addon":
            # 插件包根目录自带 scr.py，开发者在此基础上写加载逻辑
            (path / "scr.py").write_text(ADDON_SCR_TEMPLATE, encoding="utf-8")
            _write_json(path / INFO_ADDON_NAME, {
                "name": name, "desc": "", "version": "0.0.1",
                "authors": {}, "settings": {"enable": True}, "requires": [],
            })
        else:
            # 创建 Mod 包即写入初始 mod_info.json（后续“信息”里再补全）
            _write_json(path / INFO_MOD_NAME, {
                "name": name, "desc": "", "version": "0.0.1",
                "authors": {}, "settings": {"enable": True}, "requires": [],
                "file_names": [],
            })
    except OSError:
        pass


def create_package(name, kind="mod") -> dict:
    """新建包。kind: "mod"（需打包）或 "addon"（插件包，自带 scr.py，免打包）。"""
    ensure_dirs()
    kind = "addon" if str(kind or "").lower() == "addon" else "mod"
    base = safe_package_name(name)
    candidate = base
    index = 2
    while (WORKSHOP_DIR / candidate).exists():
        candidate = "%s (%d)" % (base, index)
        index += 1
    path = WORKSHOP_DIR / candidate
    _init_package_dir(path, candidate, kind)
    return {"ok": True, "name": candidate, "kind": kind}


def _is_allowed_file(path: Path) -> bool:
    return path.is_file() and path.suffix.lower() in ALLOWED_EXTS


def package_files(name) -> list:
    path = package_dir(name)
    if not path.is_dir():
        return []
    files = []
    for item in path.iterdir():
        if item.name.startswith(".") or item.name in IGNORED_NAMES:
            continue
        if not _is_allowed_file(item):
            continue
        try:
            size = item.stat().st_size
        except OSError:
            size = 0
        files.append({
            "name": item.name,
            "ext": item.suffix.lower(),
            "size": size,
        })
    files.sort(key=lambda f: f["name"].lower())
    return files


def _file_counts(files: list) -> dict:
    counts = {".zip": 0, ".7z": 0, ".rar": 0, ".bank": 0, ".carra2": 0, ".rebank": 0, ".back": 0}
    for item in files:
        ext = item.get("ext")
        if ext in counts:
            counts[ext] += 1
    counts["total"] = len(files)
    return counts


def add_files(name, source_paths) -> dict:
    """把文件复制进包；归档（zip/7z/rar）自动解包到包根并删除归档。"""
    pkg = package_dir(name)
    if not pkg.is_dir():
        return {"ok": False, "error": "包不存在", "added": 0, "skipped": [], "unpacked": [], "errors": []}
    job = read_job(name)
    if job["status"] == "running":
        return {"ok": False, "error": "正在打包，暂时不能添加文件", "added": 0,
                "skipped": [], "unpacked": [], "errors": []}

    added = 0
    skipped = []
    unpacked = []
    errors = []
    for src in source_paths or []:
        source = Path(str(src))
        if not _is_allowed_file(source):
            skipped.append(source.name or str(source))
            continue
        try:
            target = pkg / source.name
            if source.resolve() != target.resolve():
                shutil.copy2(source, target)
            added += 1
        except OSError as exc:
            skipped.append("%s (%s)" % (source.name, exc))
            continue
        # 归档自动解包，满足后续打包/识别；成功后移除归档，失败则保留
        if target.suffix.lower() in ARCHIVE_EXTS:
            try:
                detail = _unpack_one_archive(pkg, target)
                files = int(detail.get("files") or 0)
                if files > 0:
                    unpacked.append({"name": target.name, "dir": detail.get("dir"), "files": files})
                    try:
                        target.unlink()
                    except OSError:
                        pass
                else:
                    errors.append("%s (没有可解压的内容)" % target.name)
            except Exception as exc:
                errors.append("%s (%s)" % (target.name, exc))
    normalize_pack_manifest(pkg)
    return {"ok": True, "added": added, "skipped": skipped,
            "unpacked": unpacked, "errors": errors, "error": ""}


def toggle_zip_mark(name, filename) -> dict:
    """标记 .zip 不参与 carra2 打包：x.zip ↔ x.zip.back（.back 后缀打包流程不识别）。"""
    pkg = package_dir(name)
    target = (pkg / os.path.basename(str(filename or ""))).resolve()
    try:
        if pkg.resolve() not in target.parents:
            return {"ok": False, "error": "非法路径"}
        if not target.is_file():
            return {"ok": False, "error": "文件不存在"}
        lower = target.name.lower()
        if lower.endswith(".zip"):
            new_name = target.name + ".back"
        elif lower.endswith(".zip.back"):
            new_name = target.name[:-5]
        else:
            return {"ok": False, "error": "只能标记 .zip 文件"}
        new_path = target.with_name(new_name)
        if new_path.exists():
            return {"ok": False, "error": "目标文件已存在"}
        os.replace(target, new_path)
        return {"ok": True, "name": new_path.name}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def _detect_package_kind(folder: Path) -> str:
    """根据包根内容自动识别类型：插件（addon_info.json / scr.py）或 Mod。

    完整安装包（根目录有 installer.bat 或 Assets）与新版皮肤包
    （根目录有 pack.json）一律视为 Mod。
    """
    try:
        names = {p.name.lower() for p in folder.iterdir() if p.is_file()}
    except OSError:
        names = set()
    if "addon_info.json" in names:
        return "addon"
    if ("mod_info.json" in names) or ("pack.json" in names) \
            or ("installer.bat" in names) or ("uninstaller.bat" in names) \
            or (folder / "Assets").is_dir() or (folder / "assets").is_dir():
        return "mod"
    if (folder / "scr.py").is_file():
        return "addon"
    return "mod"


def _is_empty_manifest_value(value) -> bool:
    """判断清单字段是否视为空值（None/空串/空列表/空字典）。"""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict)):
        return len(value) == 0
    return False


def _authors_to_dict(value) -> dict:
    """把作者字段统一成“名字 → 主页链接”字典。"""
    if isinstance(value, dict):
        return {
            str(key).strip(): str(item or "").strip()
            for key, item in value.items()
            if str(key).strip()
        }
    if isinstance(value, str) and value.strip():
        return {value.strip(): ""}
    if isinstance(value, (list, tuple)):
        result = {}
        for item in value:
            if isinstance(item, dict):
                name = str(item.get("name") or "").strip()
                if name:
                    result[name] = str(item.get("url") or item.get("link") or "").strip()
            elif str(item or "").strip():
                result[str(item).strip()] = ""
        return result
    return {}


def _merge_legacy_pack_data(pack: dict, legacy: dict) -> dict:
    """把旧 mod_info.json 中缺失的信息合并进 pack.json，pack 非空字段优先。"""
    merged = dict(pack) if isinstance(pack, dict) else {}
    legacy = legacy if isinstance(legacy, dict) else {}
    if not legacy:
        return merged

    # 基本信息：pack 已有有效值则保留，缺失时从旧清单补全。
    for legacy_key, pack_key in (
        ("name", "name"),
        ("version", "version"),
        ("description", "description"),
    ):
        if not _is_empty_manifest_value(merged.get(pack_key)):
            continue
        value = legacy.get(legacy_key)
        if not _is_empty_manifest_value(value):
            merged[pack_key] = value
    if _is_empty_manifest_value(merged.get("description")):
        for value in (merged.get("desc"), legacy.get("description"), legacy.get("desc")):
            if not _is_empty_manifest_value(value):
                merged["description"] = value
                break
    if "desc" in merged:
        merged.pop("desc", None)

    # 作者：两边字典合并，同一位作者保留有效主页链接。
    legacy_authors = _authors_to_dict(
        legacy.get("authors") or legacy.get("author"))
    pack_authors = _authors_to_dict(
        merged.get("authors") or merged.get("author"))
    if legacy_authors or pack_authors or "authors" in merged or "authors" in legacy:
        merged_authors = dict(legacy_authors)
        for key, value in pack_authors.items():
            if key not in merged_authors or value:
                merged_authors[key] = value
        merged["authors"] = merged_authors

    # settings 按字段合并，pack 自己的开关优先。
    legacy_settings = legacy.get("settings")
    pack_settings = merged.get("settings")
    if isinstance(legacy_settings, dict) or isinstance(pack_settings, dict):
        settings = {}
        if isinstance(legacy_settings, dict):
            settings.update(legacy_settings)
        if isinstance(pack_settings, dict):
            settings.update(pack_settings)
        merged["settings"] = settings

    # 常见可选元数据在 pack 为空时继承旧清单。
    for key in (
        "requires", "tags", "tags_style", "provides", "permanent",
        "extra_files", "file_names", "icon", "icon_path", "preview",
        "compat_targets",
    ):
        if _is_empty_manifest_value(merged.get(key)) and not _is_empty_manifest_value(legacy.get(key)):
            merged[key] = legacy.get(key)

    # 其余旧清单扩展字段也尽量保留，避免兼容迁移时丢数据。
    handled = {
        "name", "version", "description", "desc", "authors", "author",
        "settings", "requires", "tags", "tags_style", "provides",
        "permanent", "extra_files", "file_names", "single_file",
    }
    for key, value in legacy.items():
        if key in handled or _is_empty_manifest_value(value):
            continue
        if key not in merged or _is_empty_manifest_value(merged.get(key)):
            merged[key] = value

    return merged


def _ensure_pack_minimum_fields(folder: Path) -> None:
    """为已存在的 pack.json 补齐最小可用字段，不覆盖已有有效内容。"""
    pack_path = folder / INFO_PACK_NAME
    if not pack_path.is_file():
        return
    data = _read_json(pack_path)
    if not isinstance(data, dict):
        data = {}
    changed = False

    # 基础标识与展示字段：缺失时给出安全默认值。
    if data.get("schema_version") in (None, ""):
        data["schema_version"] = 2
        changed = True
    if not str(data.get("pack_id") or "").strip():
        data["pack_id"] = folder.name
        changed = True
    if not str(data.get("name") or "").strip():
        data["name"] = folder.name
        changed = True
    if not str(data.get("version") or "").strip():
        data["version"] = "0.0.1"
        changed = True

    # 兼容 desc → description，确保 pack 使用自己的描述字段。
    if not str(data.get("description") or "").strip():
        legacy_desc = str(data.get("desc") or "").strip()
        if legacy_desc:
            data["description"] = legacy_desc
            changed = True
        elif "description" not in data:
            data["description"] = ""
            changed = True
    if "desc" in data:
        data.pop("desc", None)
        changed = True

    # 作者字段：确保 authors 字典和 author 字符串都存在且保持一致。
    authors = _authors_to_dict(data.get("authors"))
    author = str(data.get("author") or "").strip()
    if not authors and author:
        authors = {author: ""}
    if authors:
        joined = "、".join(authors.keys())
        if data.get("authors") != authors:
            data["authors"] = authors
            changed = True
        if str(data.get("author") or "").strip() != joined:
            data["author"] = joined
            changed = True
    else:
        if "authors" not in data:
            data["authors"] = {}
            changed = True
        if "author" not in data:
            data["author"] = ""
            changed = True

    # settings 必须存在且包含 enable 开关。
    settings = data.get("settings")
    if not isinstance(settings, dict):
        settings = {}
        data["settings"] = settings
        changed = True
    if "enable" not in settings:
        settings["enable"] = True
        changed = True

    # 缺少 skins 时按目录中的标准皮肤清单自动补齐声明列表。
    skins = data.get("skins")
    if not isinstance(skins, list) or not skins:
        skins_dir = folder / "skins"
        if skins_dir.is_dir():
            skin_ids = []
            try:
                for child in sorted(skins_dir.iterdir(), key=lambda item: item.name.casefold()):
                    if child.is_dir() and (child / "manifest.json").is_file():
                        skin_ids.append(child.name)
            except OSError:
                skin_ids = []
            if skin_ids:
                data["skins"] = skin_ids
                changed = True

    if changed:
        _write_json(pack_path, data)


def normalize_pack_manifest(target) -> bool:
    """存在 pack.json 时自动删除同目录 mod_info.json，并补齐最小字段。

    ``target`` 可以是包名，也可以是包目录路径。返回是否实际删除了旧清单。
    """
    if isinstance(target, Path):
        folder = target
    else:
        text = str(target)
        if "/" in text or "\\" in text or text in (".", ".."):
            folder = Path(text)
        else:
            folder = package_dir(text)
    pack_path = folder / INFO_PACK_NAME
    if not pack_path.is_file():
        return False
    legacy_path = folder / INFO_MOD_NAME
    pack_data = _read_json(pack_path)
    if not isinstance(pack_data, dict):
        pack_data = {}
    merged_ok = True
    if legacy_path.is_file():
        legacy_data = _read_json(legacy_path)
        if isinstance(legacy_data, dict) and legacy_data:
            merged = _merge_legacy_pack_data(pack_data, legacy_data)
            if merged != pack_data:
                merged_ok = _write_json(pack_path, merged)
    _ensure_pack_minimum_fields(folder)
    removed = False
    if legacy_path.is_file() and merged_ok:
        try:
            legacy_path.unlink()
            removed = True
        except OSError:
            removed = False
    return removed


def mod_manifest_path(name) -> Path:
    """返回 Mod 包当前生效的清单路径：pack.json 优先，否则 mod_info.json。"""
    pkg = package_dir(name)
    pack_path = pkg / INFO_PACK_NAME
    if pack_path.is_file():
        return pack_path
    return pkg / INFO_MOD_NAME


def _copy_import_tree(src: Path, dst: Path) -> list:
    """完整复制导入内容；跳过工作流运行时标记（保留 mod_info/addon_info 等内容）。"""
    errors = []
    for item in src.iterdir():
        # 运行时标记 / 隐藏文件不属于包内容，避免把旧任务状态带进新包
        if item.name in IGNORED_NAMES or item.name.startswith("."):
            continue
        target = dst / item.name
        try:
            if item.is_dir():
                shutil.copytree(item, target, dirs_exist_ok=True)
            elif item.is_file():
                shutil.copy2(item, target)
        except OSError as exc:
            errors.append("%s (%s)" % (item.name, exc))
    return errors


def _package_identity(folder: Path) -> str:
    """读取包内声明的名字（addon_info / pack.json / mod_info），用于识别重复导入。"""
    for filename in (INFO_ADDON_NAME, INFO_PACK_NAME, INFO_MOD_NAME):
        value = str(_read_json(folder / filename).get("name") or "").strip()
        if value:
            return value
    return ""


def _remove_import_variants(base: str, keep: Path, identity: str) -> list:
    """删除同名导入遗留的 ``base (2)``、``base (3)`` 等旧包。"""
    if not identity:
        return []
    pattern = re.compile(r"^%s \(\d+\)$" % re.escape(base))
    removed = []
    try:
        children = list(WORKSHOP_DIR.iterdir())
    except OSError:
        return removed
    for child in children:
        if child == keep or not child.is_dir() or not pattern.match(child.name):
            continue
        if _package_identity(child).casefold() != identity.casefold():
            continue
        if read_job(child.name).get("status") == "running":
            continue
        try:
            shutil.rmtree(child)
            removed.append(child.name)
        except OSError:
            pass
    return removed


def import_package(src_path) -> dict:
    """导入已包装好的包：文件夹或 .zip/.7z/.rar，自动识别 Mod/插件并完整复制。

    同名包会先删除旧目录再写入原名字，不再生成 ``名字 (2)`` 之类的副本；
    历史遗留的同名 ``(n)`` 目录也会在导入时一并清理。
    """
    src = Path(str(src_path or "")).expanduser()
    if not src.exists():
        return {"ok": False, "error": "路径不存在"}
    temp = None
    try:
        is_archive = src.is_file()
        if is_archive:
            if src.suffix.lower() not in ARCHIVE_EXTS:
                return {"ok": False, "error": "只支持导入文件夹或 .zip/.7z/.rar"}
            temp = Path(tempfile.mkdtemp(prefix="wf_import_"))
            _extract_archive(src, temp)
            folder = _content_root(temp)
        else:
            folder = src
        if not folder.is_dir():
            return {"ok": False, "error": "不是有效的包文件夹"}

        # 多文件归档没有单一内容根时，用归档文件名，避免把临时目录名当成包名。
        if is_archive and folder.resolve() == temp.resolve():
            name = src.stem
        else:
            name = folder.name
        name = safe_package_name(name)
        target = WORKSHOP_DIR / name

        try:
            src_resolved = folder.resolve()
            target_resolved = target.resolve()
        except OSError as exc:
            return {"ok": False, "error": str(exc)}
        if src_resolved == target_resolved or target_resolved in src_resolved.parents:
            return {"ok": False, "error": "不能导入工作区里的同名包"}

        kind = _detect_package_kind(folder)
        replaced = False
        if target.exists():
            if read_job(name).get("status") == "running":
                return {"ok": False, "error": "同名包正在打包，不能覆盖"}
            try:
                shutil.rmtree(target)
            except OSError as exc:
                return {"ok": False, "error": "删除旧包失败：%s" % exc}
            replaced = True

        identity = _package_identity(folder)
        _init_package_dir(target, name, kind)
        errors = _copy_import_tree(folder, target)
        normalize_pack_manifest(target)
        removed = _remove_import_variants(name, target, identity)
        return {"ok": True, "name": name, "kind": kind, "errors": errors,
                "replaced": replaced, "removed": removed}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        if temp is not None:
            shutil.rmtree(temp, ignore_errors=True)


def remove_file(name, filename) -> dict:
    pkg = package_dir(name)
    target = (pkg / os.path.basename(str(filename or ""))).resolve()
    try:
        if pkg.resolve() not in target.parents:
            return {"ok": False, "error": "非法路径"}
        if target.is_file():
            target.unlink()
        return {"ok": True}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def delete_package(name) -> dict:
    pkg = package_dir(name)
    job = read_job(name)
    if job["status"] == "running":
        return {"ok": False, "error": "正在打包，不能删除"}
    try:
        if pkg.is_dir():
            shutil.rmtree(pkg)
        return {"ok": True}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


# ---------------------------------------------------------------------------
# 解包（zip / 7z / rar）：自动识别并提取“合适的内容根”
#   · installer 类：归档里含 Installer.bat/Uninstaller.bat 的目录 → 提取该目录到包根
#   · bank 类：归档里的 .bank/.rebank/.carra2 等 → 提取到包根
# ---------------------------------------------------------------------------

ARCHIVE_EXTS = (".zip", ".7z", ".rar")
# 打包流真正需要的音效文件；其它（json/txt/图片等）一律不提取到包根
AUDIO_EXTS = (".bank", ".rebank", ".carra2")


def _find_7z() -> str:
    """定位 7-Zip 可执行文件（解 7z/rar 用）。"""
    candidates = [
        os.environ.get("SEVENZIP_PATH", ""),
        "7z",
        "7za",
        r"C:\Program Files\7-Zip\7z.exe",
        r"C:\Program Files (x86)\7-Zip\7z.exe",
    ]
    for cand in candidates:
        if not cand:
            continue
        if os.path.isabs(cand):
            if os.path.isfile(cand):
                return cand
        else:
            found = shutil.which(cand)
            if found:
                return found
    return ""


def _safe_extract_zip(zip_path: Path, out_dir: Path) -> None:
    """安全解压 zip 到 out_dir（跳过 .. 路径穿越）。"""
    with zipfile.ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            name = str(info.filename or "").replace("\\", "/").lstrip("/")
            parts = [p for p in name.split("/") if p not in ("", ".")]
            if not parts or any(p == ".." for p in parts):
                continue
            target = out_dir.joinpath(*parts)
            try:
                if info.is_dir() or name.endswith("/"):
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst, length=1024 * 1024)
            except (OSError, RuntimeError, NotImplementedError, KeyError, ValueError,
                    zipfile.BadZipFile):
                continue


def _extract_archive(archive: Path, out_dir: Path) -> None:
    """把归档解压到 out_dir（zip 用内置库；7z/rar 调 7-Zip）。"""
    if archive.suffix.lower() == ".zip":
        _safe_extract_zip(archive, out_dir)
        return
    seven = _find_7z()
    if not seven:
        raise RuntimeError("未找到 7-Zip，无法解压 %s（请安装 7-Zip 或设置 SEVENZIP_PATH）"
                           % archive.name)
    cmd = [seven, "x", "-y", "-scsUTF-8", "-o" + str(out_dir), str(archive)]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    proc = subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                          creationflags=flags, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        lines = [ln for ln in (proc.stderr or "").strip().splitlines() if ln.strip()]
        raise RuntimeError("7-Zip 解压失败(%d): %s"
                           % (proc.returncode, lines[-1] if lines else ""))


def _top_entries(base: Path) -> list:
    """顶层条目（跳过 __MACOSX / 隐藏）。"""
    try:
        items = sorted(os.listdir(base))
    except OSError:
        return []
    return [i for i in items if i != "__MACOSX" and not i.startswith(".")]


def _content_root(temp: Path) -> Path:
    """分级判断“内容根”：
    - 归档里只有一个顶层目录 → 去掉这层包裹，取该目录；
      （标准 bat 模组：Installer.bat 会随之落到包根；
       单目录音效包：里面的 bank/json 也会落到包根）
    - 其它情况（根直接文件 / 多混合）→ 取归档根，整体保留到包根。
    这样混合包（根有 bank/json + 子目录 installer）也能完整提取，不会丢内容。"""
    entries = _top_entries(temp)
    if len(entries) == 1 and (temp / entries[0]).is_dir():
        return temp / entries[0]
    return temp


def _copy_tree_into(src: Path, dst: Path) -> int:
    """把 src 内容覆盖复制到 dst（保留相对结构），返回文件数。"""
    count = 0
    for root, _dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        target_root = dst if rel == "." else dst / rel
        try:
            target_root.mkdir(parents=True, exist_ok=True)
        except OSError:
            continue
        for f in files:
            try:
                shutil.copy2(os.path.join(root, f), os.path.join(target_root, f))
                count += 1
            except OSError:
                pass
    return count


def _installer_dirs(base: Path) -> list:
    """含 Installer.bat/Uninstaller.bat 的目录（取最外层，避免嵌套重复）。"""
    found = []
    for root, _dirs, files in os.walk(base):
        low = {f.lower() for f in files}
        if "installer.bat" in low or "uninstaller.bat" in low:
            found.append(Path(root))
    result = []
    for d in found:
        if not any(d != o and o in d.parents for o in found):
            result.append(d)
    return result


def _is_under(path: Path, dirs: list) -> bool:
    for d in dirs:
        try:
            path.relative_to(d)
            return True
        except ValueError:
            pass
    return False


def _zip_installer_dir(src_dir: Path, zip_path: Path, top_name: str) -> int:
    """把完整包目录压成 zip（保留顶层目录名，打包流只认 zip）。"""
    try:
        if zip_path.exists():
            zip_path.unlink()
    except OSError:
        pass
    count = 0
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for root, _dirs, files in os.walk(src_dir):
            for f in files:
                full = Path(root) / f
                rel = os.path.relpath(full, src_dir).replace("\\", "/")
                arc = (top_name + "/" + rel) if top_name else rel
                try:
                    zf.write(full, arc)
                    count += 1
                except OSError:
                    pass
    return count


def _unpack_one_archive(pkg: Path, archive: Path) -> dict:
    """把压缩包自动解压到包根，供后续查看、识别或打包使用。"""
    temp = Path(tempfile.mkdtemp(prefix="wf_unpack_"))
    try:
        _extract_archive(archive, temp)
        base = _content_root(temp)
        at_temp = os.path.normcase(str(base)) == os.path.normcase(str(temp))
        installer_dirs = _installer_dirs(base)

        # 单个完整安装包目录：把 Installer.bat / Uninstaller.bat / Assets
        # 等内容直接展开到包根，打包时再重新压成 zip 转 carra2。
        source = base
        kind = "archive"
        if (base / INFO_PACK_NAME).is_file():
            kind = "pack"
        elif len(installer_dirs) == 1:
            source = installer_dirs[0]
            kind = "installer"

        files = _copy_tree_into(source, pkg)

        # 混合归档里安装包目录之外的有效音效文件也放到包根。
        if source != base:
            for root, _dirs, fs in os.walk(base):
                for name in fs:
                    if os.path.splitext(name)[1].lower() not in AUDIO_EXTS:
                        continue
                    full = Path(root) / name
                    if _is_under(full, installer_dirs):
                        continue
                    try:
                        pkg.mkdir(parents=True, exist_ok=True)
                        shutil.copy2(full, pkg / name)
                        files += 1
                    except OSError:
                        pass

        normalize_pack_manifest(pkg)
        label = "(根目录)" if at_temp else base.name
        return {"archive": archive.name, "zip": archive.name,
                "dir": label, "files": files, "failed": 0, "kind": kind}
    finally:
        shutil.rmtree(temp, ignore_errors=True)


def _archive_has_bat(archive: Path) -> bool:
    """归档内是否含 installer.bat / uninstaller.bat（用于识别完整安装包）。"""
    try:
        with zipfile.ZipFile(archive, "r") as zf:
            for name in zf.namelist():
                if os.path.basename(str(name).replace("\\", "/")).lower() in (
                        "installer.bat", "uninstaller.bat"):
                    return True
    except (OSError, zipfile.BadZipFile):
        pass
    return False


def expand_installer_archive(archive, dst) -> dict:
    """把含 installer.bat 的归档按“内容根”展开到 dst（发布前调用）。

    去掉外层包裹目录，让 installer.bat / uninstaller.bat / Assets 直接落到
    发布根目录；不含安装脚本的归档不处理，保持原样。
    """
    archive = Path(str(archive or ""))
    dst = Path(str(dst or ""))
    if not archive.is_file():
        return {"ok": False, "expanded": False, "files": 0, "error": "文件不存在"}
    if not _archive_has_bat(archive):
        return {"ok": True, "expanded": False, "files": 0, "error": ""}
    temp = Path(tempfile.mkdtemp(prefix="wf_expand_"))
    try:
        _extract_archive(archive, temp)
        base = _content_root(temp)
        dirs = _installer_dirs(base)
        src = dirs[0] if dirs else base
        dst.mkdir(parents=True, exist_ok=True)
        count = _copy_tree_into(src, dst)
        return {"ok": True, "expanded": count > 0, "files": count, "error": ""}
    except Exception as exc:
        return {"ok": False, "expanded": False, "files": 0, "error": str(exc)}
    finally:
        shutil.rmtree(temp, ignore_errors=True)


def unpack_zips(name) -> dict:
    """解包包内全部 .zip/.7z/.rar：自动识别 installer 目录 / bank 类内容并提取到包根。

    函数名保留 unpack_zips（前端调用不变），但现在同时支持 7z / rar。
    """
    pkg = package_dir(name)
    if not pkg.is_dir():
        return {"ok": False, "error": "包不存在", "unpacked": 0, "errors": []}
    job = read_job(name)
    if job["status"] == "running":
        return {"ok": False, "error": "正在打包，暂时不能解包", "unpacked": 0, "errors": []}

    archives = sorted(
        [p for p in pkg.iterdir()
         if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in ARCHIVE_EXTS],
        key=lambda p: p.name.lower(),
    )
    if not archives:
        return {"ok": False, "error": "包内没有可解包的归档 (.zip/.7z/.rar)",
                "unpacked": 0, "errors": []}

    unpacked = 0
    extracted_files = 0
    errors = []
    details = []
    for archive in archives:
        try:
            detail = _unpack_one_archive(pkg, archive)
        except Exception as exc:
            errors.append("%s (%s)" % (archive.name, exc))
            continue
        extracted_files += int(detail.get("files") or 0)
        if int(detail.get("files") or 0) > 0:
            unpacked += 1
            details.append(detail)
            # 解包成功即删除原归档
            try:
                archive.unlink()
            except OSError:
                pass
        else:
            errors.append("%s (没有可解压的内容)" % archive.name)

    normalize_pack_manifest(pkg)
    return {
        "ok": True,
        "zip_count": len(archives),
        "archive_count": len(archives),
        "unpacked": unpacked,
        "extracted_files": extracted_files,
        "errors": errors,
        "details": details,
    }


# ---------------------------------------------------------------------------
# 任务状态
# ---------------------------------------------------------------------------

def _job_age_seconds(started_at: str, default: float = 999.0) -> float:
    try:
        started = datetime.fromisoformat(str(started_at))
        return max(0.0, (datetime.now() - started).total_seconds())
    except (TypeError, ValueError):
        return default


def read_job(name) -> dict:
    pkg = package_dir(name)
    data = _read_json(pkg / JOB_NAME)
    status = str(data.get("status") or "idle")
    try:
        pid = int(data.get("worker_pid") or 0)
    except (TypeError, ValueError):
        pid = 0
    if status == "running":
        if pid:
            if not pid_alive(pid):
                status = "interrupted"
        else:
            # start_package 只写 running/worker_pid=0，真实 pid 由 worker 自己写。
            # worker 启动失败或还没起来时，超时后允许重新开始。
            started_at = str(data.get("started_at") or "")
            if _job_age_seconds(started_at) > 30:
                status = "interrupted"
    return {
        "status": status,
        "worker_pid": pid,
        "started_at": str(data.get("started_at") or ""),
        "finished_at": str(data.get("finished_at") or ""),
        "message": str(data.get("message") or ""),
    }


def write_job(name, **fields) -> None:
    pkg = package_dir(name)
    data = _read_json(pkg / JOB_NAME)
    data.update(fields)
    data["updated_at"] = _now_iso()
    _write_json(pkg / JOB_NAME, data)


def package_kind(name) -> str:
    """读取包类型；没有记录时按是否已有 addon_info.json 推断。"""
    meta = _read_json(package_dir(name) / KIND_NAME)
    kind = str(meta.get("kind") or "").strip().lower()
    if kind in ("mod", "addon"):
        return kind
    return "addon" if (package_dir(name) / INFO_ADDON_NAME).is_file() else "mod"


def package_info(name) -> tuple:
    """返回包类型与统一字段视图；Mod 同时兼容 pack.json 与 mod_info.json。"""
    kind = package_kind(name)
    pkg = package_dir(name)
    if kind == "addon":
        return kind, _read_json(pkg / INFO_ADDON_NAME)
    normalize_pack_manifest(pkg)

    # pack.json 存在时按统一字段读取：description→desc、author/authors→authors。
    if (pkg / INFO_PACK_NAME).is_file():
        try:
            from functions.extension.mod.mod_info import load_mod_info
            info = load_mod_info(pkg)
            if info is not None:
                data = info.as_dict()
                version = str(data.get("version") or "").strip()
                if not version or version == "unknown":
                    data["version"] = "0.0.1"
                return kind, data
        except (OSError, ValueError):
            pass

    info_file = INFO_MOD_NAME if (pkg / INFO_MOD_NAME).is_file() else INFO_PACK_NAME
    return kind, _read_json(pkg / info_file)


def package_icon_path(name) -> Path | None:
    """解析包当前可用的 PNG 图标：Mod 兼容 pack preview，回退根目录 icon.png。"""
    pkg = package_dir(name)
    if package_kind(name) == "mod":
        try:
            from functions.extension.mod.mod_info import load_mod_info
            info = load_mod_info(pkg)
            if info is not None and info.icon_path is not None:
                return info.icon_path
        except (OSError, ValueError):
            pass
    path = pkg / ICON_NAME
    return path if path.is_file() else None


def package_icon_uri(name) -> str:
    try:
        path = package_icon_path(name)
        if path is not None and path.is_file():
            return "data:image/png;base64," + base64.b64encode(path.read_bytes()).decode("ascii")
    except OSError:
        pass
    return ""


def scan_load_files(name) -> list:
    """包根目录下可载入游戏的文件（.bank/.carra2/.rebank）。"""
    result = []
    try:
        for item in package_dir(name).iterdir():
            if item.is_file() and not item.name.startswith(".") and item.suffix.lower() in LOAD_EXTS:
                result.append(item.name)
    except OSError:
        pass
    return sorted(result)


def _refresh_launcher_manifest(pkg: Path, files: list) -> None:
    """把打包后的可载入文件表写回包内的 ``launcher_manifest.json``。

    ``launcher_manifest.json`` 由 mod_loader 维护，``__loader__.files`` 记录
    上次应用的文件表。打包把 ``.zip`` 压成 ``.carra2``、``.bank`` 转成
    ``.rebank`` 后文件表已经变了，不更新的话下次启动会误判“清单变化”并重复
    恢复资源。

    Args:
        pkg: 包目录。
        files: 打包后包根的可载入文件名列表。
    """
    path = pkg / MANIFEST_NAME
    if not path.is_file():
        return
    data = _read_json(path)
    if not isinstance(data, dict):
        return
    loader = data.get("__loader__")
    recorded = loader.get("files") if isinstance(loader, dict) else None
    if isinstance(recorded, list) and set(recorded) == set(files):
        return
    data["__loader__"] = {"files": list(files), "applied_at": _now_iso()}
    data.setdefault("__meta__", {"version": 2})
    _write_json(path, data)


def refresh_mod_manifest(name) -> list:
    """把包内实际可载入文件同步进 ``mod_info.json`` 的单文件清单。

    打包会把 ``.zip`` 压成 ``.carra2``、把 ``.bank`` 转成 ``.rebank``（并删除
    源文件），而 ``file_names`` 只在保存“信息”时扫描过一次。不同步的话，
    发布出去的清单仍是打包前的旧文件表，启动器安装后找不到要投放的文件。

    Args:
        name: 包名。

    Returns:
        list: 同步后的可载入文件名；插件包或清单不可写时为空列表。
    """
    if package_kind(name) != "mod":
        return []
    pkg = package_dir(name)
    normalize_pack_manifest(pkg)
    files = scan_load_files(name)

    # 新版 pack 包只有确实带可载入文件或已有 file_names 时才写回。
    if (pkg / INFO_PACK_NAME).is_file():
        info_path = pkg / INFO_PACK_NAME
        info = _read_json(info_path)
        if not isinstance(info, dict):
            info = {}
        if files or "file_names" in info or "single_file" in info:
            if info.get("file_names") != files or "single_file" in info:
                info["file_names"] = files
                info.pop("single_file", None)
                _write_json(info_path, info)
        _refresh_launcher_manifest(pkg, files)
        return files

    info_path = pkg / INFO_MOD_NAME
    info = _read_json(info_path)
    if not isinstance(info, dict):
        info = {}
    if info.get("file_names") != files or "single_file" in info:
        info["file_names"] = files
        info.pop("single_file", None)
        _write_json(info_path, info)
    _refresh_launcher_manifest(pkg, files)
    return files


def last_published_version(name) -> str:
    return str(_read_json(package_dir(name) / PUBLISH_STATE_NAME).get("last_version") or "")


def _has_installer_content(name) -> bool:
    """包内是否含完整安装包内容：installer.bat/Assets（直接存在或压在同名 zip 里）。

    这类 Mod 不需要 carra2/rebank，发布前会把 zip 展开到根目录。
    """
    pkg = package_dir(name)
    try:
        for _root, _dirs, files in os.walk(pkg):
            low = {f.lower() for f in files}
            if "installer.bat" in low or "uninstaller.bat" in low:
                return True
    except OSError:
        pass
    try:
        for item in pkg.iterdir():
            if not item.is_file():
                continue
            lower = item.name.lower()
            if lower.endswith(".zip") or lower.endswith(".zip.back"):
                if _archive_has_bat(item):
                    return True
    except OSError:
        pass
    return False


def publish_missing(name) -> list:
    """发布前必填检查：名称/版本/描述/至少一作者/图标。

    不再要求 Mod 必须有可载入文件或打包成功；包内有什么就发布什么。
    """
    kind, info = package_info(name)
    missing = []
    if not str(info.get("name") or "").strip():
        missing.append("名称")
    if not str(info.get("version") or "").strip():
        missing.append("版本号")
    if not str(info.get("desc") or "").strip():
        missing.append("描述")
    authors = info.get("authors") or {}
    if isinstance(authors, dict):
        has_author = any(str(k).strip() for k in authors)
    elif isinstance(authors, list):
        has_author = any(str(x).strip() for x in authors if isinstance(x, str))
    else:
        has_author = False
    if not has_author:
        missing.append("至少一位作者")
    if package_icon_path(name) is None:
        missing.append("图标")
    # 不再限制“必须有可载入文件”：bundle、源压缩包或任何包内文件都允许直接发布。
    return missing


def package_summary(name) -> dict:
    files = package_files(name)
    counts = _file_counts(files)
    job = read_job(name)
    kind, info = package_info(name)
    missing = publish_missing(name)
    installer = kind == "mod" and _has_installer_content(name)
    can_start = job["status"] != "running" and (counts["total"] > 0 or installer)
    # 发布不再要求打包成功：失败的包也可以按当前包内文件直接发布。
    # 唯一限制是打包任务仍在运行时不要发布，避免读到写一半的文件。
    publish_ready = job["status"] != "running"
    has_pack = kind == "mod" and (package_dir(name) / INFO_PACK_NAME).is_file()
    manifest_name = (
        INFO_ADDON_NAME if kind == "addon"
        else (INFO_PACK_NAME if has_pack else INFO_MOD_NAME)
    )
    return {
        "name": name,
        "path": str(package_dir(name)),
        "files": files,
        "counts": counts,
        "job": job,
        "can_start": can_start,
        "kind": kind,
        "has_pack": has_pack,
        "manifest": manifest_name,
        "info": {
            "name": str(info.get("name") or ""),
            "version": str(info.get("version") or ""),
            "desc": str(info.get("desc") or ""),
        },
        "icon": package_icon_uri(name),
        "load_files": scan_load_files(name),
        "installer": installer,
        "last_version": last_published_version(name),
        "publish_missing": missing,
        "publish_ready": publish_ready,
    }


def list_packages() -> list:
    ensure_dirs()
    result = []
    for item in WORKSHOP_DIR.iterdir():
        if item.is_dir() and not item.name.startswith("."):
            result.append(package_summary(item.name))
    result.sort(key=lambda p: p["name"].lower())
    return result


def overview_state() -> dict:
    return {
        "ok": True,
        "name": WORKFLOW_NAME,
        "version": VERSION,
        "packages": list_packages(),
        "game": game_info(),
        "threads": resolve_threads(),
        "workshop_dir": str(WORKSHOP_DIR),
    }


# ---------------------------------------------------------------------------
# 启动 / 打开
# ---------------------------------------------------------------------------

def start_package(name) -> dict:
    pkg = package_dir(name)
    if not pkg.is_dir():
        return {"ok": False, "error": "包不存在"}
    job = read_job(name)
    if job["status"] == "running":
        return {"ok": False, "error": "正在打包，请等待完成"}

    # 打包前清掉 Assets 下的 Unity 缓存元数据，避免它们进入发布包。
    clean_asset_info_files(pkg)

    files = package_files(name)
    counts = _file_counts(files)
    installer = _has_installer_content(name)
    if not counts["total"] and not installer:
        return {"ok": False, "error": "包内还没有文件"}

    if counts[".bank"]:
        sound_dir = resolve_sound_dir()
        if not sound_dir:
            current = resolve_game_path() or "未设置"
            return {"ok": False, "error": "包里有 .bank，但在 \"%s\" 下找不到原版 FMOD bank；"
                                          "请设置游戏根目录（也可直接填 …\\Sound\\FMODBuilds\\Desktop）"
                     % current}

    ensure_dirs()
    write_job(
        name,
        status="running",
        worker_pid=0,
        started_at=_now_iso(),
        finished_at="",
        message="",
    )

    if getattr(sys, "frozen", False):
        # 打包版没有 main.py 文件，worker 也走同一个 exe 的原生参数入口。
        cmd = [sys.executable, "--yisang-worker", "--package-dir", str(pkg)]
    else:
        cmd = [
            sys.executable,
            str(WORKER_SCRIPT),
            "--worker",
            "--package-dir",
            str(pkg),
        ]
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(PROJECT_ROOT),
            creationflags=creationflags,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as exc:
        write_job(
            name,
            status="failed",
            finished_at=_now_iso(),
            message="无法启动打包进程: %s" % exc,
        )
        return {"ok": False, "error": "无法启动打包进程: %s" % exc}

    # 注意: 启动器 venv 的 python.exe 是转发器, Popen 的 pid 不等于 worker
    # 里 os.getpid() 到的真实 Python。这里不能把 proc.pid 写进 job, 否则
    # worker 会把自己当成"另一个正在运行的 worker"而退出。真实 pid 由
    # worker.run_worker 自己写入。
    return {"ok": True}


def open_path(path) -> dict:
    target = str(path or "")
    if not target or not os.path.exists(target):
        return {"ok": False, "error": "路径不存在"}
    try:
        os.startfile(target)
        return {"ok": True}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}


def open_package(name) -> dict:
    return open_path(package_dir(name))


def open_mods_dir() -> dict:
    ensure_dirs()
    return open_path(WORKSHOP_DIR)


def append_worker_log(name, text: str) -> None:
    try:
        pkg = package_dir(name)
        pkg.mkdir(parents=True, exist_ok=True)
        with open(pkg / WORKER_LOG_NAME, "a", encoding="utf-8") as fh:
            fh.write("[%s] %s\n" % (_now_iso(), text))
    except OSError:
        pass
