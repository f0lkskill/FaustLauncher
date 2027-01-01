"""皮肤 manifest 解析与 Mod 发现。

统一发现入口来自 :mod:`.mod_info`，本模块只负责读取 pack.json 声明的
``skins/<id>/manifest.json``，把它转换成 :class:`SkinManifest` 供计划器
和文本补丁模块使用。不会递归扫描 locale 或资源目录。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import ProjectPaths, SkinManifest
from .mod_info import discover_mods as discover_unified_mods

_PARTNER_SYNC_ROLES = {"partner_sync", "partner_mirror_only"}


def _read_json(path: Path) -> dict[str, Any]:
    """读取 JSON 对象，损坏或非对象时返回空字典。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _pick_dir(base: Path, rel: str, fallbacks: tuple[str, ...]) -> Path | None:
    """优先使用显式相对目录，否则尝试约定目录。"""
    rel = str(rel or "").strip()
    if rel:
        candidate = base / rel
        if candidate.is_dir():
            return candidate
    for name in fallbacks:
        candidate = base / name
        if candidate.is_dir():
            return candidate
    return None


def _dir_name(mod_dir: Path, cfg: ProjectPaths | None) -> str:
    """计算 Mod 相对名称，优先相对启动器 mods 目录。"""
    if cfg is not None:
        try:
            return mod_dir.resolve().relative_to(cfg.mods_dir.resolve()).as_posix()
        except ValueError:
            pass
    return mod_dir.name


def load_manifest(
    mod_dir: str | Path,
    cfg: ProjectPaths | None = None,
    *,
    pack_meta: dict[str, Any] | None = None,
) -> SkinManifest:
    """解析单个皮肤目录下的 manifest.json 或旧版 mod.json。"""
    folder = Path(mod_dir)
    v2 = folder / "manifest.json"
    v1 = folder / "mod.json"
    manifest_file = v2 if v2.is_file() else v1
    if not manifest_file.is_file():
        raise FileNotFoundError(f"目录缺少皮肤清单: {folder}")
    raw = _read_json(manifest_file)
    if not raw:
        raise ValueError(f"皮肤清单不是有效 JSON 对象: {manifest_file}")
    pack_meta = pack_meta or {}
    is_v2 = manifest_file == v2 or isinstance(raw.get("target"), dict)

    meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
    target = raw.get("target") if isinstance(raw.get("target"), dict) else {}
    visual = raw.get("visual") if isinstance(raw.get("visual"), dict) else {}
    locale = raw.get("locale") if isinstance(raw.get("locale"), dict) else {}
    voice = raw.get("voice") if isinstance(raw.get("voice"), dict) else {}
    fx = raw.get("fx") if isinstance(raw.get("fx"), dict) else {}

    if is_v2:
        kind = str(target.get("kind") or "personality").strip().lower()
        raw_pid = target.get("personality_id", raw.get("personality_id"))
        if raw_pid is None and kind == "abnormality":
            raw_pid = target.get("abnormality_id")
        pid = int(raw_pid or 0)
    else:
        kind = "personality"
        pid = int(raw.get("target_personality_id", raw.get("personality_id", 0)) or 0)

    skin_id = str(
        raw.get("skin_id")
        or raw.get("mod_id")
        or meta.get("skin_id")
        or folder.name
    )
    display_name = str(
        meta.get("display_name")
        or raw.get("name")
        or pack_meta.get("name")
        or folder.name
    )
    priority = int(raw.get("priority", 100) or 100)
    enabled = bool(raw.get("enabled", True))

    illust_dir = _pick_dir(folder, str(visual.get("illust_dir") or ""), ("assets/illust", "illust"))
    sd_dir = _pick_dir(folder, str(visual.get("sd_frames_dir") or ""), ("assets/sd_frames", "sd_frames"))
    spine_dir = _pick_dir(folder, str(visual.get("spine_dir") or ""), ("assets/spine", "spine"))
    fx_dir = _pick_dir(folder, str(fx.get("dir") or ""), ("assets/fx", "fx_sprites"))
    locale_dir = _pick_dir(
        folder,
        str(locale.get("exclusive_dir") or ""),
        ("locale/exclusive", "locale_patches", "custom_limbus_locale/EN"),
    )
    voice_dir = _pick_dir(
        folder,
        str(voice.get("dir") or ""),
        ("voice", "custom_sounds/Voice", "optional_voice/custom_sounds/Voice"),
    )
    spine_targets = (
        {str(k): str(v) for k, v in (visual.get("spine_targets") or {}).items()}
        if isinstance(visual.get("spine_targets"), dict)
        else {}
    )
    shared_patches = fx.get("shared_bundle_patches")
    if not isinstance(shared_patches, list):
        shared_patches = raw.get("extra_effect_bundle_specs")
    if not isinstance(shared_patches, list):
        shared_patches = []

    warnings: list[str] = []
    if kind != "personality":
        warnings.append(f"目标类型 {kind} 不是标准人格，已跳过")
    if str(raw.get("sync_role") or "").lower() in _PARTNER_SYNC_ROLES:
        warnings.append("从属同步皮肤已跳过")
        enabled = False

    return SkinManifest(
        dir_name=_dir_name(folder, cfg),
        mod_dir=folder,
        mod_id=skin_id,
        name=display_name,
        enabled=enabled,
        priority=priority,
        target_kind=kind,
        personality_id=pid,
        description=str(meta.get("description") or raw.get("notes") or ""),
        locale_dir=locale_dir,
        skill_names=dict(locale.get("skill_names") or raw.get("skill_names") or {}),
        skill_flavors=dict(locale.get("skill_flavors") or raw.get("skill_flavors") or {}),
        illust_dir=illust_dir,
        sd_dir=sd_dir,
        spine_dir=spine_dir,
        fx_dir=fx_dir,
        voice_dir=voice_dir,
        spine_targets=spine_targets,
        fx_shared_bundle_patches=[dict(x) for x in shared_patches if isinstance(x, dict)],
        warnings=warnings,
    )


def discover_mods(cfg: ProjectPaths, include_disabled: bool = False) -> list[SkinManifest]:
    """从统一 Mod 发现结果中收集启用的皮肤清单。"""
    result: list[SkinManifest] = []
    seen: set[Path] = set()
    for info in discover_unified_mods(cfg.mods_dir):
        if not info.skin_manifests:
            continue
        if not include_disabled and not info.enabled:
            continue
        pack_meta = dict(info.raw)
        pack_meta.setdefault("_pack_dir", str(info.source_dir))
        pack_meta.setdefault("pack_id", info.id)
        pack_meta.setdefault("name", info.name)
        for manifest_path in info.skin_manifests:
            skin_dir = Path(manifest_path).parent
            try:
                manifest = load_manifest(skin_dir, cfg=cfg, pack_meta=pack_meta)
            except (OSError, ValueError):
                continue
            if not include_disabled and not (manifest.enabled and info.enabled):
                continue
            resolved = skin_dir.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            result.append(manifest)
    result.sort(key=lambda item: (item.priority, item.mod_id, item.dir_name))
    return result


def collect_mod_voice_wavs(cfg: ProjectPaths | None, manifest: SkinManifest) -> dict[str, Path]:
    """收集皮肤语音目录中的 WAV 文件（按小写文件名去重）。"""
    wavs: dict[str, Path] = {}
    if manifest.voice_dir is None or not manifest.voice_dir.is_dir():
        return wavs
    for path in sorted(manifest.voice_dir.rglob("*.wav")):
        wavs[path.stem.lower()] = path
    return wavs
