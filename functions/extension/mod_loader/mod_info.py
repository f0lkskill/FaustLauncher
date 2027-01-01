"""Discover Mod folders and normalize their manifest data.

The loader exposes one metadata shape to the rest of FaustLauncher. A folder may
provide the existing ``mod_info.json``, a LimbusSkinManager ``pack.json``, or
both. Resource loading remains a later concern; this module only resolves source
metadata and paths.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from functions.base.common.path_utils import get_app_root


@dataclass(frozen=True)
class ModInfo:
    """Normalized metadata and source paths for one Mod directory."""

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
        return bool(self.settings.get("enable", True))

    @property
    def has_skin_manifest(self) -> bool:
        return bool(self.skin_manifests)

    @property
    def has_pack_manifest(self) -> bool:
        return (self.source_dir / "pack.json").is_file()

    @property
    def pack_skin_enabled(self) -> bool:
        return self.enabled and bool(self.skin_manifests)

    @property
    def has_loadable_content(self) -> bool:
        return bool(
            self.skin_manifests
            or self.file_names
            or self.installer
            or self.uninstaller
            or any(self.source_dir.glob("changes*.json"))
            or (self.source_dir / "extra_files").is_dir()
        )

    def as_dict(self) -> dict[str, Any]:
        """Return a compatibility dictionary for existing UI/API consumers."""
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
                "skin_manifests": [str(p) for p in self.skin_manifests],
            }
        )
        result.pop("single_file", None)
        return result


def _read_object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, UnicodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _authors(value: Any) -> dict[str, str]:
    if isinstance(value, dict):
        return {str(k): str(v or "") for k, v in value.items() if str(k).strip()}
    if isinstance(value, str) and value.strip():
        return {value.strip(): ""}
    return {}


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if isinstance(item, (str, os.PathLike)) and str(item).strip()]


def _merge_manifests(
    pack: dict[str, Any], legacy: dict[str, Any], *, pack_present: bool
) -> dict[str, Any]:
    """Merge manifests while retaining unknown fields from both sources.

    pack.json wins for non-empty shared values; legacy metadata supplies fields
    absent from pack.json. ``single_file`` is intentionally discarded.
    """
    merged = dict(legacy)
    merged.update({k: v for k, v in pack.items() if v not in (None, "")})
    merged.pop("single_file", None)

    pack_settings = pack.get("settings")
    legacy_settings = legacy.get("settings")
    settings: dict[str, Any] = {}
    if isinstance(legacy_settings, dict):
        settings.update(legacy_settings)
    if isinstance(pack_settings, dict):
        settings.update(pack_settings)
    # New pack manifests are enabled by default. Existing mod_info manifests
    # retain the loader's previous disabled-by-default behavior when settings
    # are absent.
    settings.setdefault("enable", bool(pack_present))
    merged["settings"] = settings

    if not isinstance(merged.get("file_names"), list):
        merged["file_names"] = []
    if not isinstance(merged.get("requires"), list):
        merged["requires"] = []
    if not isinstance(merged.get("extra_files"), list):
        merged["extra_files"] = []
    return merged


def _skin_manifest_paths(folder: Path, pack: dict[str, Any]) -> tuple[Path, ...]:
    """Return declared skin manifests without traversing locale/resource trees."""
    skins = pack.get("skins")
    if not isinstance(skins, list):
        return ()
    found: list[Path] = []
    skins_root = folder / "skins"
    for item in skins:
        skin_id = str(item or "").strip()
        if not skin_id or Path(skin_id).name != skin_id:
            continue
        manifest = skins_root / skin_id / "manifest.json"
        if manifest.is_file():
            found.append(manifest)
    return tuple(found)


def load_mod_info(source_dir: str | os.PathLike[str]) -> ModInfo | None:
    folder = Path(source_dir).resolve()
    pack_path = folder / "pack.json"
    legacy_path = folder / "mod_info.json"
    if not folder.is_dir() or not (pack_path.is_file() or legacy_path.is_file()):
        return None

    pack = _read_object(pack_path) if pack_path.is_file() else {}
    legacy = _read_object(legacy_path) if legacy_path.is_file() else {}
    raw = _merge_manifests(pack, legacy, pack_present=pack_path.is_file())
    directory_name = folder.name

    # LimbusSkinManager uses singular author and description; the normalized
    # object follows the launcher's authors/desc convention.
    authors_source = (
        pack.get("authors") or pack.get("author")
        or legacy.get("authors") or legacy.get("author")
    )
    authors = _authors(authors_source)
    description = str(
        pack.get("desc") or pack.get("description")
        or legacy.get("desc") or legacy.get("description") or ""
    )
    settings = raw.get("settings")
    if not isinstance(settings, dict):
        settings = {"enable": True}
    else:
        settings = dict(settings)
        settings.setdefault("enable", True)

    skin_manifests = _skin_manifest_paths(folder, pack) if pack_path.is_file() else ()
    pack_id = str(pack.get("pack_id") or "").strip()
    mod_id = str(
        pack_id or pack.get("id") or pack.get("mod_id")
        or legacy.get("id") or legacy.get("mod_id") or directory_name
    )
    file_names = _string_list(raw.get("file_names"))

    return ModInfo(
        id=mod_id,
        name=str(raw.get("name") or directory_name),
        desc=description,
        version=str(raw.get("version") or "unknown"),
        authors=authors,
        settings=settings,
        requires=_string_list(raw.get("requires")),
        file_names=file_names,
        extra_files=_string_list(raw.get("extra_files")),
        source_dir=folder,
        raw=raw,
        skin_manifests=skin_manifests,
        installer=(folder / "Installer.bat") if (folder / "Installer.bat").is_file() else None,
        uninstaller=(folder / "Uninstaller.bat") if (folder / "Uninstaller.bat").is_file() else None,
    )


def discover_mods(mods_dir: str | os.PathLike[str] | None = None) -> list[ModInfo]:
    root = Path(mods_dir) if mods_dir is not None else Path(get_app_root(create=False)) / "mods"
    try:
        entries = sorted(root.iterdir(), key=lambda p: p.name.casefold())
    except OSError:
        return []
    result: list[ModInfo] = []
    for folder in entries:
        if not folder.is_dir():
            continue
        info = load_mod_info(folder)
        if info is not None:
            result.append(info)
    return result


def has_enabled_pack_skins(mods_dir: str | os.PathLike[str] | None = None) -> bool:
    return any(info.pack_skin_enabled for info in discover_mods(mods_dir))
