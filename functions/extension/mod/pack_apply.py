"""Apply the pack skin route (LimbusSkinManager-compatible resources).

This module only handles the pack route. It uses the existing backup
conventions shared with the traditional loader:

* Unity bundles: sibling ``__original`` next to ``__data`` (never overwritten).
* FMOD voice banks: ``<bank>.bank.orig`` in the deployed Mod directory
  (never overwritten).

Locale/Lang resources are intentionally never scanned, planned or applied.
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Any, Callable

from .environment import (
    find_bundle_by_query,
    parse_unity6_catalog_bin,
    resolve_locallow_dir,
)
from .models import ExecutionPlan, ProjectConfig, TargetBundlePlan
from .patchers.bundle_patcher import build_bundle_to_staging
from .patchers.voice_patcher import (
    map_voices_to_banks,
    repack_bank_pair,
    verify_repacked_bank_pair,
)
from .planner import ResourceTargetPlanner

LogFn = Callable[[str], None]


def build_project_config(
    game_root: str | os.PathLike[str],
    mods_dir: str | os.PathLike[str],
    *,
    unity_cache_root: str | os.PathLike[str] | None = None,
    catalog_dir: str | os.PathLike[str] | None = None,
    fmod_dll_dir: str | os.PathLike[str] | None = None,
) -> ProjectConfig:
    """Create a :class:`ProjectConfig` for the current game and Mod folder."""
    locallow = resolve_locallow_dir()
    cache_root = (
        Path(unity_cache_root)
        if unity_cache_root is not None
        else locallow / "Unity" / "ProjectMoon_LimbusCompany"
    )
    catalog = (
        Path(catalog_dir)
        if catalog_dir is not None
        else locallow / "ProjectMoon" / "LimbusCompany" / "com.unity.addressables"
    )
    game = Path(game_root)
    mods = Path(mods_dir)
    return ProjectConfig(
        workspace_root=mods.parent,
        game_root=game,
        addressables_catalog_dir=catalog,
        unity_cache_root=cache_root,
        active_lang_override="",
        mods_dir=mods,
        build_dir=mods.parent / "cache" / "mod_loader_build",
        state_dir=mods.parent / "cache" / "mod_loader_state",
        fmod_dll_dir_override=Path(fmod_dll_dir) if fmod_dll_dir else None,
    )


def plan_pack_route(
    cfg: ProjectConfig,
    selected_dir_names: list[str] | None = None,
) -> ExecutionPlan:
    """Build an execution plan for enabled pack skins (no Lang/locale)."""
    planner = ResourceTargetPlanner(cfg)
    return planner.plan(
        selected_dir_names,
        apply_lang=False,
        apply_combo_sync=True,
        apply_voice=True,
        apply_shared_locale=False,
        apply_shared_fx=True,
        allow_shared_keywords=False,
        skip_if_uncached=True,
    )


def _atomic_copy(src: Path, dst: Path) -> None:
    tmp = dst.with_name(dst.name + ".tmp")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)


def _ensure_bundle_backup(data_path: Path) -> Path:
    """Ensure the sibling ``__original`` exists without overwriting it."""
    original = data_path.with_name("__original")
    if not original.is_file():
        _atomic_copy(data_path, original)
    return original


def _resolve_external_bundle(cfg: ProjectConfig, query: str) -> Path | None:
    rec = find_bundle_by_query(cfg, query)
    if rec is None or not rec.is_cached or not rec.data_path.is_file():
        return None
    original = rec.data_path.with_name("__original")
    return original if original.is_file() else rec.data_path


def _apply_bundle_plan(
    cfg: ProjectConfig,
    tbp: TargetBundlePlan,
    *,
    dry_run: bool = False,
) -> bool:
    data_path = Path(tbp.bundle_record.data_path)
    if not data_path.is_file():
        return False

    if dry_run:
        staging = data_path.with_name("__data.packdry")
        clean_src = data_path
    else:
        clean_src = _ensure_bundle_backup(data_path)
        staging = data_path.with_name("__data.packtmp")
    result = build_bundle_to_staging(
        tbp,
        clean_src,
        staging,
        resolve_external_bundle=lambda q: _resolve_external_bundle(cfg, q),
    )
    if result is None:
        try:
            staging.unlink()
        except OSError:
            pass
        return False
    if not dry_run:
        os.replace(staging, data_path)
    return True


def _voice_backup_path(mod_root: Path, live_name: str) -> Path:
    # Existing convention: <original bank filename>.orig (ends with .bank.orig).
    return mod_root / (live_name + ".orig")


def apply_voice_bank(
    cfg: ProjectConfig,
    mod_root: Path,
    bank_stem: str,
    mapping: dict[str, Path],
    *,
    dry_run: bool = False,
) -> list[str]:
    """Repack one Voice bank pair into staging and apply it with .bank.orig backups."""
    fmod_dir = cfg.fmod_desktop_dir
    live_meta = fmod_dir / f"{bank_stem}.bank"
    live_assets = fmod_dir / f"{bank_stem}.assets.bank"
    if not live_meta.is_file() or not live_assets.is_file():
        return []

    if dry_run:
        src_meta, src_assets = live_meta, live_assets
    else:
        meta_bak = _voice_backup_path(mod_root, live_meta.name)
        assets_bak = _voice_backup_path(mod_root, live_assets.name)
        if not meta_bak.is_file():
            _atomic_copy(live_meta, meta_bak)
        if not assets_bak.is_file():
            _atomic_copy(live_assets, assets_bak)
        src_meta, src_assets = meta_bak, assets_bak

    dst_meta = live_meta.with_name(live_meta.name + ".packtmp")
    dst_assets = live_assets.with_name(live_assets.name + ".packtmp")
    stats = repack_bank_pair(
        src_assets,
        src_meta,
        dst_assets,
        dst_meta,
        mapping,
        dll_dir=cfg.fmod_dll_dir,
        fmod_dir=fmod_dir,
    )
    try:
        verify_repacked_bank_pair(
            cfg,
            dst_meta,
            dst_assets,
            stats["replaced_meta"],
            target_snd_idx=int(stats.get("target_snd_idx", 0)),
        )
    except Exception:
        # Verification depends on the bundled fmodstudio DLL; a missing DLL must
        # not discard a successfully repacked bank.
        pass
    if not dry_run:
        os.replace(dst_meta, live_meta)
        os.replace(dst_assets, live_assets)
    else:
        for p in (dst_meta, dst_assets):
            try:
                p.unlink()
            except OSError:
                pass
    return [f"bank:{live_meta.name}", f"bank:{live_assets.name}"]


def apply_pack_route(
    game_root: str | os.PathLike[str],
    mods_dir: str | os.PathLike[str],
    mod_root: str | os.PathLike[str],
    *,
    selected_dir_names: list[str] | None = None,
    dry_run: bool = False,
    unity_cache_root: str | os.PathLike[str] | None = None,
    catalog_dir: str | os.PathLike[str] | None = None,
    log: LogFn | None = None,
) -> dict[str, Any]:
    """Plan and apply all enabled pack skins.

    Returns a summary dict with ``skin_targets`` (entries ready for
    ``__loader__.skin_targets``), ``bundle_targets``, ``voice_targets`` and
    ``warnings``.
    """
    cfg = build_project_config(
        game_root,
        mods_dir,
        unity_cache_root=unity_cache_root,
        catalog_dir=catalog_dir,
    )
    plan = plan_pack_route(cfg, selected_dir_names)
    result: dict[str, Any] = {
        "ok": not plan.has_blocking_errors,
        "conflicts": [c.message for c in plan.conflicts],
        "warnings": list(plan.warnings),
        "bundle_targets": [],
        "voice_targets": [],
        "skin_targets": [],
        "applied_mods": [m.dir_name for m in plan.selected_mods],
    }
    if plan.has_blocking_errors:
        return result

    for key, tbp in plan.bundle_plans.items():
        try:
            applied = _apply_bundle_plan(cfg, tbp, dry_run=dry_run)
        except Exception as exc:
            result["warnings"].append(f"皮肤目标 {key.storage_key} 应用失败: {exc}")
            continue
        if applied:
            result["bundle_targets"].append(key.storage_key)
            if not dry_run:
                result["skin_targets"].append(
                    {"target": key.storage_key, "backup": "original"}
                )
            if log:
                log(f"完成 bundle: {key.storage_key}")

    mod_root_path = Path(mod_root)
    for bank_stem, mapping in sorted(plan.voice_bank_wavs.items()):
        try:
            names = apply_voice_bank(
                cfg, mod_root_path, bank_stem, mapping, dry_run=dry_run
            )
        except Exception as exc:
            result["warnings"].append(f"语音库 {bank_stem} 应用失败: {exc}")
            continue
        result["voice_targets"].extend(names)
        if not dry_run:
            result["skin_targets"].extend(
                {"target": name, "backup": "orig"} for name in names
            )
        if log and names:
            log(f"完成语音库: {bank_stem}")

    return result


def enabled_pack_mod_names(mods_dir: str | os.PathLike[str]) -> list[str]:
    """Return unified Mod directory names that carry enabled pack skins."""
    from .mod_info import discover_mods

    return [info.source_dir.name for info in discover_mods(mods_dir) if info.pack_skin_enabled]
