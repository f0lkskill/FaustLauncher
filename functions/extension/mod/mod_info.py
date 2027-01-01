"""Mod 目录发现与统一元数据对象。

一个 Mod 目录可以提供旧版 ``mod_info.json``、新版 ``pack.json``，或两者
同时存在。本模块把两种清单合并成统一的 :class:`ModInfo`，供启动器界面、
文件投放和 pack 资源加载共同使用。本模块只解析元数据，不执行资源修补。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from functions.base.common.json_io import read_json, write_json
from functions.base.common.path_utils import get_app_root

_ICON_MAX_BYTES = 4 * 1024 * 1024


@dataclass(frozen=True)
class ModInfo:
    """单个 Mod 目录的标准化信息。"""

    id: str
    name: str
    desc: str
    version: str
    authors: dict[str, str]
    settings: dict[str, Any]
    requires: list[Any]
    file_names: list[str]
    extra_files: list[str]
    source_dir: Path
    raw: dict[str, Any]
    skin_manifests: tuple[Path, ...]
    installer: Path | None
    uninstaller: Path | None

    @property
    def enabled(self) -> bool:
        """Mod 是否启用，缺省视为启用。"""
        return bool(self.settings.get("enable", True))

    @property
    def has_skin_manifest(self) -> bool:
        """是否存在 pack 皮肤清单。"""
        return bool(self.skin_manifests)

    @property
    def has_pack_manifest(self) -> bool:
        """是否存在 pack.json。"""
        return (self.source_dir / "pack.json").is_file()

    @property
    def pack_skin_enabled(self) -> bool:
        """是否启用了 pack 皮肤路线。"""
        return self.enabled and bool(self.skin_manifests)

    @property
    def icon_path(self) -> Path | None:
        """图标路径：优先清单配置的 PNG，否则根目录 icon.png。"""
        return resolve_mod_icon(self.source_dir, self.raw)

    @property
    def has_loadable_content(self) -> bool:
        """是否声明了任何可加载内容。"""
        return bool(
            self.skin_manifests
            or self.file_names
            or self.installer
            or self.uninstaller
            or any(self.source_dir.glob("changes*.json"))
            or (self.source_dir / "extra_files").is_dir()
        )

    def as_dict(self) -> dict[str, Any]:
        """转换成兼容旧界面/接口的字典。"""
        result = dict(self.raw)
        result.update(
            {
                "id": self.id,
                "name": self.name,
                "desc": self.desc,
                "description": self.desc,
                "version": self.version,
                "authors": dict(self.authors),
                "settings": dict(self.settings),
                "requires": list(self.requires),
                "file_names": list(self.file_names),
                "extra_files": list(self.extra_files),
                "source_dir": str(self.source_dir),
                "skin_manifests": [str(item) for item in self.skin_manifests],
            }
        )
        result.pop("single_file", None)
        return result


def _safe_png_icon(source_dir: Path, value: Any) -> Path | None:
    """校验清单配置的图标路径必须是目录内的 PNG 文件。"""
    raw = str(value or "").strip()
    if not raw:
        return None
    candidate = Path(raw)
    if candidate.is_absolute():
        return None
    try:
        base = source_dir.resolve()
        resolved = (source_dir / candidate).resolve()
        resolved.relative_to(base)
    except (OSError, ValueError):
        return None
    if resolved.suffix.lower() != ".png" or not resolved.is_file():
        return None
    try:
        if resolved.stat().st_size > _ICON_MAX_BYTES:
            return None
    except OSError:
        return None
    return resolved


def resolve_mod_icon(
    source_dir: str | os.PathLike[str],
    raw: dict[str, Any] | None = None,
) -> Path | None:
    """解析 Mod 图标，只支持 PNG，优先清单配置，失败回退根目录 icon.png。"""
    folder = Path(source_dir)
    raw = raw if isinstance(raw, dict) else {}
    for key in ("icon", "icon_path", "preview"):
        candidate = _safe_png_icon(folder, raw.get(key))
        if candidate is not None:
            return candidate
    return _safe_png_icon(folder, "icon.png")


def mod_manifest_path(source_dir: str | os.PathLike[str]) -> Path | None:
    """返回负责保存该 Mod 配置的清单文件，pack.json 优先。"""
    folder = Path(source_dir)
    for name in ("pack.json", "mod_info.json"):
        path = folder / name
        if path.is_file():
            return path
    return None


def _read_object(path: Path, *, strict: bool = False) -> dict[str, Any]:
    """读取 JSON 对象，严格模式下格式错误直接抛异常。"""
    try:
        value = read_json(str(path))
    except (OSError, ValueError, UnicodeError) as exc:
        if strict:
            raise ValueError(f"{path.name} 解析失败: {exc}") from exc
        return {}
    if not isinstance(value, dict):
        if strict:
            raise ValueError(f"{path.name} 必须是 JSON 对象")
        return {}
    return value


def _normalize_authors(value: Any) -> dict[str, str]:
    """把不同格式的作者字段统一成字典。"""
    if isinstance(value, dict):
        return {str(key): str(item or "") for key, item in value.items() if str(key).strip()}
    if isinstance(value, str) and value.strip():
        return {value.strip(): ""}
    return {}


def _string_list(value: Any) -> list[str]:
    """过滤出非空字符串列表。"""
    if not isinstance(value, (list, tuple)):
        return []
    return [
        str(item)
        for item in value
        if isinstance(item, (str, os.PathLike)) and str(item).strip()
    ]


def _merge_manifests(pack: dict[str, Any], legacy: dict[str, Any]) -> dict[str, Any]:
    """合并两份清单，pack 非空字段优先，旧字段补缺并保留未知字段。"""
    merged = dict(legacy)
    merged.update({key: value for key, value in pack.items() if value not in (None, "")})
    merged.pop("single_file", None)

    settings: dict[str, Any] = {}
    if isinstance(legacy.get("settings"), dict):
        settings.update(legacy["settings"])
    if isinstance(pack.get("settings"), dict):
        settings.update(pack["settings"])
    settings.setdefault("enable", True)
    merged["settings"] = settings

    for key in ("file_names", "requires", "extra_files"):
        if not isinstance(merged.get(key), list):
            merged[key] = []
    return merged


def _declared_skin_manifests(folder: Path, pack: dict[str, Any]) -> tuple[Path, ...]:
    """只解析 pack.json.skins 声明的皮肤清单，不遍历资源目录。"""
    skins = pack.get("skins")
    if not isinstance(skins, list):
        return ()
    found: list[Path] = []
    for item in skins:
        skin_id = str(item or "").strip()
        if not skin_id or Path(skin_id).name != skin_id:
            continue
        manifest = folder / "skins" / skin_id / "manifest.json"
        if manifest.is_file():
            found.append(manifest)
    return tuple(found)


def load_mod_info(
    source_dir: str | os.PathLike[str],
    *,
    strict: bool = False,
) -> ModInfo | None:
    """加载并标准化单个 Mod 目录的信息，目录无清单时返回 None。"""
    # 1. 检查目录并读取两份可能存在的清单。
    folder = Path(source_dir).resolve()
    pack_path = folder / "pack.json"
    legacy_path = folder / "mod_info.json"
    if not folder.is_dir() or not (pack_path.is_file() or legacy_path.is_file()):
        return None

    pack = _read_object(pack_path, strict=strict) if pack_path.is_file() else {}
    legacy = _read_object(legacy_path, strict=strict) if legacy_path.is_file() else {}

    # 2. 合并字段：pack 非空值优先，旧字段负责补缺。
    raw = _merge_manifests(pack, legacy)

    # 3. 归一化作者、描述与启用设置。
    authors = _normalize_authors(
        pack.get("authors")
        or pack.get("author")
        or legacy.get("authors")
        or legacy.get("author")
    )
    description = str(
        pack.get("desc")
        or pack.get("description")
        or legacy.get("desc")
        or legacy.get("description")
        or ""
    )
    settings = raw.get("settings")
    settings = dict(settings) if isinstance(settings, dict) else {}
    settings.setdefault("enable", True)

    # 4. 生成稳定 ID，并解析 pack 声明的皮肤清单路径。
    pack_id = str(pack.get("pack_id") or "").strip()
    mod_id = str(
        pack_id
        or pack.get("id")
        or pack.get("mod_id")
        or legacy.get("id")
        or legacy.get("mod_id")
        or folder.name
    )
    skin_manifests = _declared_skin_manifests(folder, pack) if pack_path.is_file() else ()

    # 5. 组装统一对象，bat 入口按约定文件名自动识别。
    return ModInfo(
        id=mod_id,
        name=str(raw.get("name") or folder.name),
        desc=description,
        version=str(raw.get("version") or "unknown"),
        authors=authors,
        settings=settings,
        requires=_string_list(raw.get("requires")),
        file_names=_string_list(raw.get("file_names")),
        extra_files=_string_list(raw.get("extra_files")),
        source_dir=folder,
        raw=raw,
        skin_manifests=skin_manifests,
        installer=(folder / "Installer.bat") if (folder / "Installer.bat").is_file() else None,
        uninstaller=(folder / "Uninstaller.bat") if (folder / "Uninstaller.bat").is_file() else None,
    )


def update_mod_settings(
    source_dir: str | os.PathLike[str],
    updates: dict[str, Any] | None = None,
    *,
    enabled: bool | None = None,
) -> ModInfo:
    """把设置写回 Mod 实际拥有的清单，并清理已废弃的 single_file 字段。"""
    # 1. 定位需要写回的清单文件。
    folder = Path(source_dir).resolve()
    path = mod_manifest_path(folder)
    if path is None:
        raise FileNotFoundError("Mod 清单不存在（pack.json 或 mod_info.json）")
    data = _read_object(path, strict=True)

    # 2. 合并新的 settings 字段，并同步启用开关。
    settings = data.get("settings")
    settings = dict(settings) if isinstance(settings, dict) else {}
    if updates is not None:
        if not isinstance(updates, dict):
            raise ValueError("settings 必须是 JSON 对象")
        settings.update(updates)
    if enabled is not None:
        settings["enable"] = bool(enabled)

    # 3. 写回清单并清除已废弃字段。
    data["settings"] = settings
    data.pop("single_file", None)
    write_json(str(path), data, indent=4)

    # 4. 重新读取，返回标准化后的对象。
    info = load_mod_info(folder)
    if info is None:
        raise ValueError("Mod 清单不存在（pack.json 或 mod_info.json）")
    return info


def discover_mods(mods_dir: str | os.PathLike[str] | None = None) -> list[ModInfo]:
    """扫描 mods 目录，返回全部带清单的 Mod。"""
    # 1. 确定扫描根目录并读取排序后的目录项。
    root = Path(mods_dir) if mods_dir is not None else Path(get_app_root(create=False)) / "mods"
    try:
        entries = sorted(root.iterdir(), key=lambda item: item.name.casefold())
    except OSError:
        return []

    # 2. 逐个目录解析清单，忽略没有清单的普通文件夹。
    result: list[ModInfo] = []
    for folder in entries:
        if not folder.is_dir():
            continue
        info = load_mod_info(folder)
        if info is not None:
            result.append(info)
    return result


def has_enabled_pack_skins(mods_dir: str | os.PathLike[str] | None = None) -> bool:
    """判断是否存在启用的 pack 皮肤资源。"""
    return any(info.pack_skin_enabled for info in discover_mods(mods_dir))
