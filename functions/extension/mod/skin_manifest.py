from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from .models import ModManifest, ProjectConfig, SyncRole

# Upstream LimbusSkinManager release whose manifest/planner/patchers were merged.
MANAGER_VERSION = "2.6.4"

_PID_WAV_RE = re.compile(r"(?:^|[_-])(\d{5})(?:[_-]|$)")
_VER_PART_RE = re.compile(r"\d+")


def parse_version_tuple(version_str: str) -> tuple[int, ...]:
    """Parse semantic version string (e.g. '2.5.0', 'v2.4.1') into an integer tuple."""
    nums = [int(x) for x in _VER_PART_RE.findall(str(version_str or ""))[:4]]
    return tuple(nums) if nums else (0,)


def is_version_below(current_version: str, required_version: str) -> bool:
    """Return True if current_version is strictly lower than required_version."""
    req = str(required_version or "").strip()
    if not req:
        return False
    c_parts = list(parse_version_tuple(current_version))
    r_parts = list(parse_version_tuple(req))
    n = max(len(c_parts), len(r_parts))
    c_parts.extend([0] * (n - len(c_parts)))
    r_parts.extend([0] * (n - len(r_parts)))
    return tuple(c_parts) < tuple(r_parts)


def _normalize_gacksung_static_override(val: Any) -> dict[str, Any]:
    if not val:
        return {}
    if isinstance(val, str):
        cleaned = val.strip()
        return {"enabled": True, "image": cleaned} if cleaned else {}
    if isinstance(val, dict):
        if val.get("enabled") is False:
            return {}
        return dict(val)
    return {}

_SHARED_LOCALE_SUBDIRS = {
    "buflist",
    "keywordlist",
    "unitkeyword",
    "unitkeyword_list",
    "characterlist",
}

_KNOWN_V1_FIELDS: set[str] = {
    "schema_version",
    "id",
    "mod_id",
    "name",
    "author",
    "version",
    "enabled",
    "priority",
    "target_personality_id",
    "personality_id",
    "sync_role",
    "optional_sync",
    "partner_mods",
    "sync_targets",
    "vanilla_appearance_id",
    "vanilla_normal_cg_key",
    "force_rgba32_atlas",
    "illust_params",
    "frame_params",
    "spine_targets",
    "gacksung_static_override",
    "min_manager_version",
    "fx_shadow_specs",
    "fx_shadow_sprites",
    "fx_custom_sprites",
    "fx_custom_materials",
    "fx_local_materials",
    "fx_local_textures",
    "fx_clone_materials",
    "fx_clone_nodes",
    "fx_node_overrides",
    "fx_clip_color_overrides",
    "extra_effect_bundle_specs",
    "builtin_effect_patches",
    "skill_names",
    "skill_flavors",
    "unit_keywords",
    "unit_keyword_overrides",
    "character_name_override",
    "appearance_overrides",
    "custom_bundle_name",
    "lethe_bundle_name",
    "extra_effect_bundles",
    "u1_sprites_dir",
    "custom_u3_spine",
    "u3_gacksung_prefab",
    "story_cg_overrides",
    "lethe",
    "capabilities",
    "compat_targets",
    "illust_tier",
    "is_u1_only",
    "u1_only",
    "u1_notice",
    "notes",
    "description",
}

_KNOWN_V2_TOP_FIELDS: set[str] = {
    "schema_version",
    "skin_id",
    "mod_id",
    "enabled",
    "priority",
    "meta",
    "target",
    "compat",
    "visual",
    "combo",
    "locale",
    "voice",
    "fx",
    "private_server",
    "notes",
}

_PARTNER_SYNC_ROLE_VALUES: set[str] = {
    SyncRole.PARTNER_SYNC.value,
    "partner_mirror_only",
}


def _normalize_dict_list(val: Any) -> list[dict[str, Any]]:
    if not isinstance(val, list):
        return []
    return [dict(x) for x in val if isinstance(x, dict)]


def _normalize_shared_fx_patch(spec: dict[str, Any]) -> dict[str, Any]:
    """Normalize v1 extra_effect_bundle_specs and Spec v2 fx.shared_bundle_patches to a unified schema."""
    out = dict(spec)
    query = str(out.get("source_bundle_query") or out.get("bundle_query") or "").strip()
    if query:
        out["source_bundle_query"] = query
    raw_scopes = out.get("scope_prefabs")
    if raw_scopes is None:
        raw_scopes = out.get("keep_container_prefabs")
    if isinstance(raw_scopes, list):
        out["scope_prefabs"] = [str(s).strip() for s in raw_scopes if str(s).strip()]
    out["custom_sprites"] = _normalize_dict_list(out.get("custom_sprites") or out.get("fx_custom_sprites"))
    out["custom_materials"] = _normalize_dict_list(out.get("custom_materials") or out.get("fx_custom_materials"))
    out["node_overrides"] = _normalize_dict_list(out.get("node_overrides") or out.get("fx_node_overrides"))
    return out


def _has_dir_files(path: Path | None) -> bool:
    return path is not None and path.is_dir() and any(path.iterdir())


def _has_json_files(path: Path | None) -> bool:
    return path is not None and path.is_dir() and any(path.rglob("*.json"))


def _resolve_first_existing_dir(mod_dir: Path, candidates: tuple[str, ...]) -> Path | None:
    for rel in candidates:
        cand = mod_dir / rel
        if cand.is_dir():
            return cand
    return None


def _detect_shared_locale_presence(
    mod_dir: Path,
    shared_dir: Path | None,
    exclusive_dir: Path | None,
    unit_keywords: dict[str, Any],
) -> bool:
    # Locale/Lang resources are intentionally out of scope for the pack route.
    return False


def count_wavs_for_mod(
    cfg: ProjectConfig | None,
    mod_dir: Path,
    pid: int,
    *,
    voice_dir: Path | None = None,
) -> int:
    """Count distinct WAV stems owned by a mod."""
    seen: set[str] = set()
    cand_dirs: list[Path] = []
    if voice_dir is not None:
        cand_dirs.append(voice_dir)
    for rel in ("voice", "custom_sounds/Voice", "optional_voice/custom_sounds/Voice"):
        p = mod_dir / rel
        if p not in cand_dirs:
            cand_dirs.append(p)
    for cand in cand_dirs:
        if cand.is_dir():
            for p in cand.rglob("*.wav"):
                seen.add(p.stem.lower())
    if cfg is not None:
        opt_voice = cfg.workspace_root / "optional_voice" / "custom_sounds" / "Voice"
        if opt_voice.is_dir():
            for p in opt_voice.rglob("*.wav"):
                stem_l = p.stem.lower()
                found = {int(m.group(1)) for m in _PID_WAV_RE.finditer(stem_l)}
                if pid in found:
                    seen.add(stem_l)
    return len(seen)


def collect_mod_voice_wavs(cfg: ProjectConfig | None, manifest: ModManifest) -> dict[str, Path]:
    """Collect stem->Path WAV map for a specific ModManifest."""
    wavs: dict[str, Path] = {}
    cand_dirs: list[Path] = []
    if manifest.voice_dir is not None:
        cand_dirs.append(manifest.voice_dir)
    for rel in ("voice", "custom_sounds/Voice", "optional_voice/custom_sounds/Voice"):
        p = manifest.mod_dir / rel
        if p not in cand_dirs:
            cand_dirs.append(p)
    for cand in cand_dirs:
        if cand.is_dir():
            for p in sorted(cand.rglob("*.wav")):
                wavs[p.stem.lower()] = p
    if cfg is not None and not manifest.is_optional_sync and manifest.target_personality_id > 0:
        opt_voice = cfg.workspace_root / "optional_voice" / "custom_sounds" / "Voice"
        if opt_voice.is_dir():
            for p in sorted(opt_voice.rglob("*.wav")):
                stem_l = p.stem.lower()
                found = {int(m.group(1)) for m in _PID_WAV_RE.finditer(stem_l)}
                if manifest.target_personality_id in found:
                    wavs.setdefault(stem_l, p)
    return wavs


def _infer_illust_tier(
    illust_dir: Path | None,
    spine_targets: dict[str, str],
    explicit_tier: str = "",
    explicit_u1_only: bool | None = None,
) -> tuple[str, bool, str]:
    tier = explicit_tier.strip().lower()
    if tier in ("u1_only", "u1_and_u3", "none"):
        is_u1 = tier == "u1_only"
        notice = "仅改一破立绘 · 进游戏切回一破查看" if is_u1 else ""
        return tier, is_u1, notice
    if explicit_u1_only is not None:
        is_u1 = bool(explicit_u1_only)
        return ("u1_only" if is_u1 else "u1_and_u3"), is_u1, ("仅改一破立绘 · 进游戏切回一破查看" if is_u1 else "")

    if illust_dir is None or not illust_dir.is_dir():
        return "none", False, ""
    pngs = [p.stem.lower() for p in illust_dir.glob("*.png")]
    if not pngs:
        return "none", False, ""

    has_u1 = any("normal" in s for s in pngs)
    has_u3 = any("gacksung" in s or "awaken" in s for s in pngs)
    has_graphic_spine = any(str(v).lower() == "graphic" for v in spine_targets.values())
    if has_u1 and not has_u3 and not has_graphic_spine:
        return "u1_only", True, "仅改一破立绘 · 进游戏切回一破查看"
    return "u1_and_u3", False, ""


def _resolve_preview_path(mod_dir: Path, preview_rel: str, pack_meta: dict[str, Any] | None) -> Path | None:
    if preview_rel:
        cand = mod_dir / preview_rel
        if cand.is_file():
            return cand
    for name in ("preview.png", "preview.jpg", "preview.webp"):
        cand = mod_dir / name
        if cand.is_file():
            return cand
    if pack_meta and pack_meta.get("_pack_dir"):
        pdir = Path(pack_meta["_pack_dir"])
        p_prev = str(pack_meta.get("preview") or "")
        if p_prev and (pdir / p_prev).is_file():
            return pdir / p_prev
        if (pdir / "preview.png").is_file():
            return pdir / "preview.png"
    return None


def _compute_dir_name(mod_dir: Path, cfg: ProjectConfig | None) -> str:
    if cfg is not None:
        try:
            return mod_dir.resolve().relative_to(cfg.mods_dir.resolve()).as_posix()
        except ValueError:
            pass
    return mod_dir.name


def load_manifest(
    mod_dir: Path,
    cfg: ProjectConfig | None = None,
    *,
    pack_meta: dict[str, Any] | None = None,
) -> ModManifest:
    """Parse manifest.json (Spec v2) or mod.json (v1 backward compatible)."""
    v2_path = mod_dir / "manifest.json"
    v1_path = mod_dir / "mod.json"
    if v2_path.is_file():
        mj_path = v2_path
    elif v1_path.is_file():
        mj_path = v1_path
    else:
        raise FileNotFoundError(f"Neither manifest.json nor mod.json found in {mod_dir}")

    raw = json.loads(mj_path.read_text(encoding="utf-8-sig"))
    if not isinstance(raw, dict):
        raise ValueError(f"Manifest must be a JSON object: {mj_path}")

    schema_version = int(raw.get("schema_version", 2 if mj_path.name == "manifest.json" else 1))
    is_v2_layout = schema_version >= 2 or ("target" in raw and isinstance(raw.get("target"), dict))

    dir_name = _compute_dir_name(mod_dir, cfg)
    pack_id = str((pack_meta or {}).get("pack_id") or "")
    pack_name = str((pack_meta or {}).get("name") or "")

    if is_v2_layout:
        meta = raw.get("meta") if isinstance(raw.get("meta"), dict) else {}
        target = raw.get("target") if isinstance(raw.get("target"), dict) else {}
        compat = raw.get("compat") if isinstance(raw.get("compat"), dict) else {}
        visual = raw.get("visual") if isinstance(raw.get("visual"), dict) else {}
        combo = raw.get("combo") if isinstance(raw.get("combo"), dict) else {}
        locale = raw.get("locale") if isinstance(raw.get("locale"), dict) else {}
        voice_cfg = raw.get("voice") if isinstance(raw.get("voice"), dict) else {}
        fx_cfg = raw.get("fx") if isinstance(raw.get("fx"), dict) else {}
        priv = raw.get("private_server") if isinstance(raw.get("private_server"), dict) else {}

        target_kind = str(target.get("kind") or "personality").strip().lower()
        raw_pid = target.get("personality_id", raw.get("target_personality_id", raw.get("personality_id")))
        if raw_pid is None:
            if target_kind == "abnormality":
                pid = int(target.get("abnormality_id") or 0)
            elif target_kind == "shared_fx":
                pid = 0
            else:
                raise ValueError(f"Missing target.personality_id in {mj_path}")
        else:
            pid = int(raw_pid)

        mod_id = str(raw.get("skin_id") or raw.get("mod_id") or meta.get("skin_id") or mod_dir.name)
        name = str(meta.get("display_name") or raw.get("name") or mod_dir.name)
        author = str(meta.get("author") or (pack_meta or {}).get("author") or raw.get("author") or "")
        version = str(meta.get("version") or (pack_meta or {}).get("version") or raw.get("version") or "1.0.0")
        char_label = str(meta.get("character_label") or "")
        description = str(meta.get("description") or raw.get("notes") or "")
        enabled = bool(raw.get("enabled", True))
        priority = int(raw.get("priority", 100))

        illust_dir = _resolve_first_existing_dir(mod_dir, ("assets/illust", "illust"))
        sd_frames_dir = _resolve_first_existing_dir(mod_dir, ("assets/sd_frames", "sd_frames"))
        spine_dir = _resolve_first_existing_dir(mod_dir, ("assets/spine", "spine"))
        fx_rel = str(fx_cfg.get("dir") or "").strip()
        fx_dir = (mod_dir / fx_rel) if (fx_rel and (mod_dir / fx_rel).is_dir()) else _resolve_first_existing_dir(mod_dir, ("assets/fx", "fx_sprites"))

        excl_rel = str(locale.get("exclusive_dir") or "").strip()
        locale_exclusive_dir = (
            (mod_dir / excl_rel)
            if (excl_rel and (mod_dir / excl_rel).is_dir())
            else _resolve_first_existing_dir(mod_dir, ("locale/exclusive", "locale_patches", "custom_limbus_locale/EN"))
        )
        locale_shared_optional_dir = None
        v_rel = str(voice_cfg.get("dir") or "").strip()
        voice_dir = (
            (mod_dir / v_rel)
            if (v_rel and (mod_dir / v_rel).is_dir())
            else _resolve_first_existing_dir(mod_dir, ("voice", "custom_sounds/Voice", "optional_voice/custom_sounds/Voice"))
        )

        partners = [str(x).strip() for x in (combo.get("partners") or raw.get("partner_mods") or []) if str(x).strip()]
        mirror_hosts = [int(x) for x in (combo.get("mirror_into_hosts") or []) if int(x) > 0]
        sync_targets = [int(x) for x in (raw.get("sync_targets") or mirror_hosts) if int(x) > 0]

        sync_role_raw = str(raw.get("sync_role") or combo.get("sync_role") or "").strip().lower()
        opt_sync = bool(raw.get("optional_sync", False)) or (sync_role_raw in _PARTNER_SYNC_ROLE_VALUES)
        sync_role = SyncRole.PARTNER_SYNC if opt_sync else SyncRole.NONE

        force_rgba32_atlas = bool(visual.get("force_rgba32_atlas", False))
        illust_params = dict(visual.get("illust_params") or {})
        frame_params = dict(visual.get("frame_params") or {})
        spine_targets = {str(k): str(v) for k, v in (visual.get("spine_targets") or {}).items()} if isinstance(visual.get("spine_targets"), dict) else {}
        gacksung_static_override = _normalize_gacksung_static_override(
            visual.get("gacksung_static_override") or raw.get("gacksung_static_override")
        )
        min_manager_version = str(
            compat.get("min_manager_version") or (pack_meta or {}).get("min_manager_version") or raw.get("min_manager_version") or ""
        ).strip()

        raw_fx = fx_cfg.get("shadow_specs")
        fx_shadow_specs = _normalize_dict_list(raw_fx)
        fx_custom_sprites = _normalize_dict_list(fx_cfg.get("custom_sprites"))
        fx_custom_materials = _normalize_dict_list(fx_cfg.get("custom_materials"))
        fx_local_materials = _normalize_dict_list(fx_cfg.get("local_materials"))
        fx_local_textures = _normalize_dict_list(fx_cfg.get("local_textures"))
        fx_clone_materials = _normalize_dict_list(fx_cfg.get("clone_materials"))
        fx_clone_nodes = _normalize_dict_list(fx_cfg.get("clone_nodes"))
        fx_node_overrides = _normalize_dict_list(fx_cfg.get("node_overrides"))
        fx_clip_color_overrides = _normalize_dict_list(fx_cfg.get("clip_color_overrides"))
        raw_shared_fx = fx_cfg.get("shared_bundle_patches")
        fx_shared_bundle_patches = [
            _normalize_shared_fx_patch(x) for x in _normalize_dict_list(raw_shared_fx)
        ]
        extra_fx_specs = list(fx_shared_bundle_patches)

        skill_names = dict(locale.get("skill_names") or {})
        skill_flavors = dict(locale.get("skill_flavors") or {})
        unit_keywords: dict[str, str] = {}

        compat_targets = [str(x) for x in (compat.get("targets") or (pack_meta or {}).get("compat_targets") or [])]
        capabilities = compat.get("capabilities") if isinstance(compat.get("capabilities"), (list, dict)) else []

        vanilla_app_id = str(priv.get("vanilla_appearance_id") or "")
        vanilla_cg_key = str(priv.get("vanilla_normal_cg_key") or "")
        preview_path = _resolve_preview_path(mod_dir, str(meta.get("preview") or ""), pack_meta)

        explicit_tier = str(meta.get("illust_tier") or "")
        explicit_u1 = meta.get("is_u1_only") if "is_u1_only" in meta else None
        illust_tier, is_u1_only, u1_notice = _infer_illust_tier(
            illust_dir, spine_targets, explicit_tier=explicit_tier, explicit_u1_only=explicit_u1
        )
        if meta.get("u1_notice"):
            u1_notice = str(meta["u1_notice"])

        unknown_fields = sorted(k for k in raw.keys() if k not in _KNOWN_V2_TOP_FIELDS)
    else:
        # Legacy v1 mod.json
        target_kind = "personality"
        raw_pid = raw.get("target_personality_id", raw.get("personality_id"))
        if raw_pid is None:
            raise ValueError(f"Missing target_personality_id in {mj_path}")
        pid = int(raw_pid)

        mod_id = str(raw.get("mod_id") or raw.get("id") or mod_dir.name)
        name = str(raw.get("name") or mod_dir.name)
        author = str(raw.get("author") or "")
        version = str(raw.get("version") or "1.0.0")
        char_label = ""
        description = str(raw.get("notes") or raw.get("description") or "")
        enabled = bool(raw.get("enabled", True))
        priority = int(raw.get("priority", 100))

        illust_dir = _resolve_first_existing_dir(mod_dir, ("illust", "assets/illust"))
        sd_frames_dir = _resolve_first_existing_dir(mod_dir, ("sd_frames", "assets/sd_frames"))
        spine_dir = _resolve_first_existing_dir(mod_dir, ("spine", "assets/spine"))
        fx_dir = _resolve_first_existing_dir(mod_dir, ("fx_sprites", "assets/fx"))
        locale_exclusive_dir = _resolve_first_existing_dir(mod_dir, ("locale/exclusive", "locale_patches", "custom_limbus_locale/EN"))
        locale_shared_optional_dir = None
        voice_dir = _resolve_first_existing_dir(mod_dir, ("voice", "custom_sounds/Voice", "optional_voice/custom_sounds/Voice"))

        partners = [str(x).strip() for x in (raw.get("partner_mods") or []) if str(x).strip()]
        mirror_hosts = []
        sync_targets = [int(x) for x in (raw.get("sync_targets") or []) if int(x) > 0]

        has_own_assets_tmp = _has_dir_files(illust_dir) or _has_dir_files(sd_frames_dir) or _has_dir_files(spine_dir)
        has_own_text_tmp = False
        sync_role_raw = str(raw.get("sync_role") or "").strip().lower()
        if "optional_sync" in raw:
            opt_sync = bool(raw["optional_sync"])
        elif sync_role_raw in _PARTNER_SYNC_ROLE_VALUES:
            opt_sync = True
        else:
            opt_sync = bool(partners) and not (has_own_assets_tmp or has_own_text_tmp)
        sync_role = SyncRole.PARTNER_SYNC if (sync_role_raw in _PARTNER_SYNC_ROLE_VALUES or opt_sync) else SyncRole.NONE

        force_rgba32_atlas = bool(raw.get("force_rgba32_atlas", False))
        illust_params = dict(raw.get("illust_params") or {})
        frame_params = dict(raw.get("frame_params") or {})
        spine_targets = {str(k): str(v) for k, v in (raw.get("spine_targets") or {}).items()} if isinstance(raw.get("spine_targets"), dict) else {}
        gacksung_static_override = _normalize_gacksung_static_override(raw.get("gacksung_static_override"))
        min_manager_version = str(raw.get("min_manager_version") or "").strip()

        raw_fx = raw.get("fx_shadow_specs")
        if not isinstance(raw_fx, list):
            raw_fx = raw.get("fx_shadow_sprites")
        fx_shadow_specs = _normalize_dict_list(raw_fx)
        fx_custom_sprites = _normalize_dict_list(raw.get("fx_custom_sprites"))
        fx_custom_materials = _normalize_dict_list(raw.get("fx_custom_materials"))
        fx_local_materials = _normalize_dict_list(raw.get("fx_local_materials"))
        fx_local_textures = _normalize_dict_list(raw.get("fx_local_textures"))
        fx_clone_materials = _normalize_dict_list(raw.get("fx_clone_materials"))
        fx_clone_nodes = _normalize_dict_list(raw.get("fx_clone_nodes"))
        fx_node_overrides = _normalize_dict_list(raw.get("fx_node_overrides"))
        fx_clip_color_overrides = _normalize_dict_list(raw.get("fx_clip_color_overrides"))
        raw_extra_fx = raw.get("extra_effect_bundle_specs")
        extra_fx_specs = [_normalize_shared_fx_patch(x) for x in _normalize_dict_list(raw_extra_fx)]
        fx_shared_bundle_patches = list(extra_fx_specs)

        skill_names = dict(raw.get("skill_names") or {})
        skill_flavors = dict(raw.get("skill_flavors") or {})
        unit_keywords: dict[str, str] = {}
        compat_targets = [str(c) for c in (raw.get("compat_targets") or [])]
        capabilities = raw.get("capabilities") if isinstance(raw.get("capabilities"), (list, dict)) else []

        priv = {}
        vanilla_app_id = str(raw.get("vanilla_appearance_id") or "")
        vanilla_cg_key = str(raw.get("vanilla_normal_cg_key") or "")
        preview_path = _resolve_preview_path(mod_dir, "", pack_meta)

        explicit_tier = str(raw.get("illust_tier") or "")
        explicit_u1 = raw.get("is_u1_only", raw.get("u1_only")) if ("is_u1_only" in raw or "u1_only" in raw) else None
        illust_tier, is_u1_only, u1_notice = _infer_illust_tier(
            illust_dir,
            spine_targets,
            explicit_tier=explicit_tier,
            explicit_u1_only=bool(explicit_u1) if explicit_u1 is not None else None,
        )
        if raw.get("u1_notice"):
            u1_notice = str(raw["u1_notice"])

        unknown_fields = sorted(k for k in raw.keys() if k not in _KNOWN_V1_FIELDS)

    has_illust = _has_dir_files(illust_dir)
    has_sd = _has_dir_files(sd_frames_dir)
    has_spine = _has_dir_files(spine_dir)
    has_shared_optional_locale = False
    has_lang = False

    warnings: list[str] = []
    if unknown_fields:
        warnings.append(f"未知扩展字段已保留忽略：{', '.join(unknown_fields)}")
    if target_kind == "abnormality":
        warnings.append("目标类型为私服异想体（abnormality），不可安装到 PC Steam 官服客户端")
    if unit_keywords or priv.get("unit_keyword_overrides") or raw.get("unit_keyword_overrides"):
        warnings.append("包含全局词条字段（unit_keywords），官服最小侵入模式将默认跳过修改以防污染同阵营角色")
    if (raw.get("extra_effect_bundles") or priv.get("extra_effect_bundles")) and not fx_shared_bundle_patches:
        warnings.append("检测到私服预编译特效包字段（extra_effect_bundles），官服将安全跳过。")
    if min_manager_version and is_version_below(MANAGER_VERSION, min_manager_version):
        warnings.append(
            f"该皮肤声明需要 LimbusSkinManager v{min_manager_version} 及以上版本（当前兼容 v{MANAGER_VERSION}）。"
        )

    voice_count = 0 if opt_sync else count_wavs_for_mod(cfg, mod_dir, pid, voice_dir=voice_dir)

    return ModManifest(
        dir_name=dir_name,
        mod_dir=mod_dir,
        mod_id=mod_id,
        name=name,
        author=author,
        version=version,
        enabled=enabled,
        priority=priority,
        target_personality_id=pid,
        schema_version=schema_version,
        target_kind=target_kind,
        character_label=char_label,
        description=description,
        illust_tier=illust_tier,
        preview_path=preview_path,
        pack_id=pack_id,
        pack_name=pack_name,
        sync_role=sync_role,
        optional_sync=opt_sync,
        partner_mods=partners,
        combo_mirror_hosts=mirror_hosts,
        sync_targets=sync_targets,
        vanilla_appearance_id=vanilla_app_id,
        vanilla_normal_cg_key=vanilla_cg_key,
        force_rgba32_atlas=force_rgba32_atlas,
        illust_params=illust_params,
        frame_params=frame_params,
        spine_targets=spine_targets,
        gacksung_static_override=gacksung_static_override,
        min_manager_version=min_manager_version,
        fx_shadow_specs=fx_shadow_specs,
        fx_custom_sprites=fx_custom_sprites,
        fx_custom_materials=fx_custom_materials,
        fx_local_materials=fx_local_materials,
        fx_local_textures=fx_local_textures,
        fx_clone_materials=fx_clone_materials,
        fx_clone_nodes=fx_clone_nodes,
        fx_node_overrides=fx_node_overrides,
        fx_clip_color_overrides=fx_clip_color_overrides,
        fx_shared_bundle_patches=fx_shared_bundle_patches,
        extra_effect_bundle_specs=extra_fx_specs,
        skill_names=skill_names,
        skill_flavors=skill_flavors,
        unit_keywords=unit_keywords,
        capabilities=capabilities,
        compat_targets=compat_targets,
        private_server=priv,
        illust_dir=illust_dir,
        sd_frames_dir=sd_frames_dir,
        spine_dir=spine_dir,
        fx_dir=fx_dir,
        locale_exclusive_dir=locale_exclusive_dir,
        locale_shared_optional_dir=locale_shared_optional_dir,
        voice_dir=voice_dir,
        has_shared_optional_locale=has_shared_optional_locale,
        is_u1_only=is_u1_only,
        u1_notice=u1_notice,
        has_illust=has_illust,
        has_sd_frames=has_sd,
        has_spine=has_spine,
        has_lang=has_lang,
        voice_count=voice_count,
        notes=description,
        unknown_fields=unknown_fields,
        warnings=warnings,
        raw_manifest=raw,
    )


def discover_mods(cfg: ProjectConfig, include_disabled: bool = False) -> list[ModManifest]:
    """Build skin manifests from the unified ``mods/`` discovery result.

    Only ``skins/<id>/manifest.json`` entries declared by ``pack.json.skins`` are
    considered (resolved by :mod:`.mod_info`); locale/resource trees are never
    traversed. A disabled unified Mod disables all of its skin manifests.
    """
    from .mod_info import discover_mods as discover_unified_mods

    if not cfg.mods_dir.is_dir():
        return []

    items: list[ModManifest] = []
    seen_dirs: set[Path] = set()

    for info in discover_unified_mods(cfg.mods_dir):
        if not info.skin_manifests:
            continue
        if not include_disabled and not info.enabled:
            continue
        pmeta = dict(info.raw)
        pmeta["_pack_dir"] = str(info.source_dir)
        pmeta["pack_id"] = info.id
        pmeta["name"] = info.name
        pmeta["author"] = next(iter(info.authors), "")
        pmeta["version"] = info.version
        for manifest_path in info.skin_manifests:
            skin_dir = manifest_path.parent
            try:
                m = load_manifest(skin_dir, cfg=cfg, pack_meta=pmeta)
            except Exception:
                continue
            if m.mod_dir.resolve() in seen_dirs:
                continue
            seen_dirs.add(m.mod_dir.resolve())
            if include_disabled or (m.enabled and info.enabled):
                items.append(m)

    items.sort(key=lambda m: (m.is_optional_sync, m.priority, m.dir_name))
    return items
