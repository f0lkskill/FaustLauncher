"""皮肤 manifest 解析与皮肤发现。

本模块只处理 pack 包内的标准皮肤清单 ``skins/<id>/manifest.json``。
统一 Mod 发现入口来自 :mod:`.mod_info`，这里负责把清单里的目标、资源目录
和文本配置整理成 :class:`SkinManifest`，不会主动遍历未声明的资源目录。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .models import ProjectPaths, SkinManifest
from .mod_info import discover_mods as discover_unified_mods

# 兼容从属同步标记：这类皮肤不作为独立主皮肤加载。
_PARTNER_SYNC_ROLES = {"partner_sync", "partner_mirror_only"}


def _read_json_object(path: Path) -> dict[str, Any]:
    """读取 JSON 对象，文件缺失、损坏或类型不对时返回空字典。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _as_dict(value: Any) -> dict[str, Any]:
    """把可能是任意类型的配置节点安全转换成字典。"""
    return dict(value) if isinstance(value, dict) else {}


def _resolve_resource_dir(
    skin_dir: Path,
    configured: Any,
    default_names: tuple[str, ...],
) -> Path | None:
    """解析资源目录。

    优先使用清单中显式声明的相对目录；没有声明或目录不存在时，再尝试
    约定的默认目录名。返回绝对路径，目录不存在时返回 None。
    """
    # 1. 清单显式声明的目录优先。
    rel = str(configured or "").strip()
    if rel:
        candidate = skin_dir / rel
        if candidate.is_dir():
            return candidate

    # 2. 按约定目录名兜底。
    for name in default_names:
        candidate = skin_dir / name
        if candidate.is_dir():
            return candidate

    return None


def _relative_skin_name(skin_dir: Path, cfg: ProjectPaths | None) -> str:
    """计算皮肤相对启动器 mods 目录的名称，用于日志和选择。"""
    if cfg is not None:
        try:
            return skin_dir.resolve().relative_to(cfg.mods_dir.resolve()).as_posix()
        except ValueError:
            pass
    return skin_dir.name


def load_manifest(
    mod_dir: str | Path,
    cfg: ProjectPaths | None = None,
    *,
    pack_meta: dict[str, Any] | None = None,
) -> SkinManifest:
    """读取并解析单个皮肤目录的 ``manifest.json``。"""
    # 1. 读取清单文件；pack 皮肤只接受标准 manifest.json。
    skin_dir = Path(mod_dir)
    manifest_file = skin_dir / "manifest.json"
    if not manifest_file.is_file():
        raise FileNotFoundError(f"目录缺少皮肤清单: {skin_dir}")

    raw = _read_json_object(manifest_file)
    if not raw:
        raise ValueError(f"皮肤清单不是有效 JSON 对象: {manifest_file}")

    pack_meta = pack_meta or {}

    # 2. 读取清单的各配置分区。
    meta = _as_dict(raw.get("meta"))
    target = _as_dict(raw.get("target"))
    visual = _as_dict(raw.get("visual"))
    locale = _as_dict(raw.get("locale"))
    voice = _as_dict(raw.get("voice"))
    fx = _as_dict(raw.get("fx"))

    # 3. 解析目标类型与人格编号。
    target_kind = str(target.get("kind") or "personality").strip().lower()
    raw_pid = target.get("personality_id")
    if raw_pid is None and target_kind == "abnormality":
        raw_pid = target.get("abnormality_id")
    try:
        personality_id = int(raw_pid or 0)
    except (TypeError, ValueError):
        personality_id = 0

    # 4. 解析基础展示字段与启用状态。
    skin_id = str(
        raw.get("skin_id")
        or raw.get("mod_id")
        or meta.get("skin_id")
        or skin_dir.name
    )
    display_name = str(
        meta.get("display_name")
        or raw.get("name")
        or pack_meta.get("name")
        or skin_dir.name
    )
    try:
        priority = int(raw.get("priority", 100) or 100)
    except (TypeError, ValueError):
        priority = 100
    enabled = bool(raw.get("enabled", True))

    # 5. 解析各资源目录。
    illust_dir = _resolve_resource_dir(
        skin_dir,
        visual.get("illust_dir"),
        ("assets/illust", "illust"),
    )
    sd_dir = _resolve_resource_dir(
        skin_dir,
        visual.get("sd_frames_dir"),
        ("assets/sd_frames", "sd_frames"),
    )
    spine_dir = _resolve_resource_dir(
        skin_dir,
        visual.get("spine_dir"),
        ("assets/spine", "spine"),
    )
    fx_dir = _resolve_resource_dir(
        skin_dir,
        fx.get("dir"),
        ("assets/fx", "fx_sprites"),
    )
    locale_dir = _resolve_resource_dir(
        skin_dir,
        locale.get("exclusive_dir"),
        ("locale/exclusive",),
    )
    voice_dir = _resolve_resource_dir(
        skin_dir,
        voice.get("dir"),
        ("voice", "custom_sounds/Voice"),
    )

    # 6. 解析 Spine 目标与共享特效配置。
    spine_targets: dict[str, str] = {}
    raw_spine_targets = visual.get("spine_targets")
    if isinstance(raw_spine_targets, dict):
        for key, value in raw_spine_targets.items():
            spine_targets[str(key)] = str(value)

    shared_patches = fx.get("shared_bundle_patches")
    if not isinstance(shared_patches, list):
        shared_patches = []

    # 7. 收集警告信息，并在必要时禁用皮肤。
    warnings: list[str] = []
    if target_kind != "personality":
        warnings.append(f"目标类型 {target_kind} 不是标准人格，已跳过")
    if str(raw.get("sync_role") or "").lower() in _PARTNER_SYNC_ROLES:
        warnings.append("从属同步皮肤已跳过")
        enabled = False

    # 8. 构造统一的皮肤对象。
    return SkinManifest(
        dir_name=_relative_skin_name(skin_dir, cfg),
        mod_dir=skin_dir,
        mod_id=skin_id,
        name=display_name,
        enabled=enabled,
        priority=priority,
        target_kind=target_kind,
        personality_id=personality_id,
        description=str(meta.get("description") or raw.get("notes") or ""),
        locale_dir=locale_dir,
        skill_names=dict(locale.get("skill_names") or {}),
        skill_flavors=dict(locale.get("skill_flavors") or {}),
        illust_dir=illust_dir,
        sd_dir=sd_dir,
        spine_dir=spine_dir,
        fx_dir=fx_dir,
        voice_dir=voice_dir,
        spine_targets=spine_targets,
        fx_shared_bundle_patches=[dict(item) for item in shared_patches if isinstance(item, dict)],
        warnings=warnings,
    )


def discover_mods(
    cfg: ProjectPaths,
    include_disabled: bool = False,
) -> list[SkinManifest]:
    """从统一 Mod 发现结果中收集所有皮肤清单。"""
    skins: list[SkinManifest] = []
    seen_dirs: set[Path] = set()

    # 1. 遍历统一发现得到的 Mod，只读取 pack.json 声明的皮肤清单。
    for info in discover_unified_mods(cfg.mods_dir):
        if not info.skin_manifests:
            continue
        if not include_disabled and not info.enabled:
            continue

        # 2. 组装 pack 级元信息，供皮肤解析时补全名称等信息。
        pack_meta = dict(info.raw)
        pack_meta.setdefault("_pack_dir", str(info.source_dir))
        pack_meta.setdefault("pack_id", info.id)
        pack_meta.setdefault("name", info.name)

        # 3. 逐个解析声明的皮肤 manifest。
        for manifest_path in info.skin_manifests:
            skin_dir = Path(manifest_path).parent
            try:
                manifest = load_manifest(skin_dir, cfg=cfg, pack_meta=pack_meta)
            except (OSError, ValueError):
                continue

            # 4. 过滤禁用项并去重。
            if not include_disabled and not (manifest.enabled and info.enabled):
                continue
            resolved = skin_dir.resolve()
            if resolved in seen_dirs:
                continue
            seen_dirs.add(resolved)
            skins.append(manifest)

    # 5. 按优先级与稳定 ID 排序，保证同目标应用顺序可复现。
    skins.sort(key=lambda item: (item.priority, item.mod_id, item.dir_name))
    return skins


def collect_mod_voice_wavs(
    cfg: ProjectPaths | None,
    manifest: SkinManifest,
) -> dict[str, Path]:
    """收集皮肤语音目录中的 WAV 文件（按小写文件名去重）。"""
    wavs: dict[str, Path] = {}
    if manifest.voice_dir is None or not manifest.voice_dir.is_dir():
        return wavs

    # 递归扫描语音目录，同名文件后出现的覆盖先出现的。
    for path in sorted(manifest.voice_dir.rglob("*.wav")):
        wavs[path.stem.lower()] = path
    return wavs
