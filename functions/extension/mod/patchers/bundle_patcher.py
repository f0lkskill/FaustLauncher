from __future__ import annotations

import warnings
from pathlib import Path
from typing import Callable

from ..environment import FALLBACK_UNITY_VERSION
from ..models import BundleBuildResult, TargetBundlePlan


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """Write bytes through a sibling temp file and atomic replace."""
    import os

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "wb") as fp:
        fp.write(data)
    os.replace(tmp, path)
from .fx_patcher import AdvancedFXPatchStage, FXShadowPatchStage, SharedFXPatchStage
from .registry import PatchContext, PatchStageRegistry
from .sd_frame_builder import patch_sd_frames_for_pid
from .spine_patcher import SpineAndIllustPatchStage

warnings.filterwarnings("ignore", message=".*No valid Unity version found.*")

UNITY_FALLBACK_VERSION = FALLBACK_UNITY_VERSION


class HostSDPatchStage:
    name = "host_sd"
    order = 30

    def apply(self, ctx: PatchContext) -> bool:
        plan = ctx.plan
        if not plan.custom_frames:
            return False
        replaced, sd_meta, resolve_fn, standalone_by_tex = patch_sd_frames_for_pid(
            ctx.env,
            ctx.obj_by_pid,
            target_pid=plan.personality_id,
            role=plan.role,
            custom_frames=plan.custom_frames,
            frame_params_map=plan.frame_params,
            high_quality_rgba=plan.high_quality_rgba,
            is_partner=False,
        )
        ctx.shared_state["sd_meta_by_name"] = sd_meta
        ctx.shared_state["resolve_edited_sd_frame"] = resolve_fn
        ctx.shared_state["standalone_by_tex_pid"] = standalone_by_tex
        if replaced:
            ctx.replaced_sd_frames.extend(replaced)
            return True
        return False


class PartnerSDPatchStage:
    name = "partner_sd"
    order = 40

    def apply(self, ctx: PatchContext) -> bool:
        plan = ctx.plan
        if not plan.partner_sd_specs:
            return False
        modified = False
        for ppid, pspec in sorted(plan.partner_sd_specs.items()):
            p_replaced, _, _, _ = patch_sd_frames_for_pid(
                ctx.env,
                ctx.obj_by_pid,
                target_pid=ppid,
                role=plan.role,
                custom_frames=pspec.custom_frames,
                frame_params_map=pspec.frame_params,
                high_quality_rgba=bool(pspec.high_quality_rgba or plan.high_quality_rgba),
                is_partner=True,
            )
            if p_replaced:
                ctx.replaced_partner_sd_frames.extend(f"{ppid}:{nm}" for nm in p_replaced)
                modified = True
        return modified


def build_default_stage_registry() -> PatchStageRegistry:
    reg = PatchStageRegistry()
    reg.register(SpineAndIllustPatchStage())
    reg.register(HostSDPatchStage())
    reg.register(PartnerSDPatchStage())
    reg.register(FXShadowPatchStage())
    reg.register(AdvancedFXPatchStage())
    reg.register(SharedFXPatchStage())
    return reg


def build_bundle_to_staging(
    plan: TargetBundlePlan,
    clean_baseline_path: Path,
    staging_out_path: Path,
    registry: PatchStageRegistry | None = None,
    *,
    resolve_external_bundle: Callable[[str], Path | None] | None = None,
) -> BundleBuildResult | None:
    """
    Stateless bundle builder: reads clean_baseline_path, applies all merged TargetBundlePlan
    stages in memory, and writes LZ4-packed bundle to staging_out_path.
    Never modifies live game cache or state ledger.
    """
    import UnityPy

    UnityPy.config.FALLBACK_UNITY_VERSION = UNITY_FALLBACK_VERSION

    env = UnityPy.load(clean_baseline_path.read_bytes())
    obj_by_pid = {int(o.path_id): o for o in env.objects}
    ctx = PatchContext(
        plan=plan,
        env=env,
        obj_by_pid=obj_by_pid,
        resolve_external_bundle=resolve_external_bundle,
    )

    reg = registry or build_default_stage_registry()
    modified = reg.run_all(ctx)
    if not modified:
        return None

    # Mark the output so the existing __original restore path recognises it as
    # loader-modified and restores the backup instead of discarding it.
    try:
        env.file.version_player = "limbus_modded"
    except Exception:
        pass
    packed_bytes = env.file.save(packer="lz4")
    atomic_write_bytes(staging_out_path, packed_bytes)

    return BundleBuildResult(
        personality_id=plan.personality_id,
        role=plan.role,
        bundle_filename=plan.bundle_record.bundle_filename,
        staging_path=staging_out_path,
        target_data_path=plan.bundle_record.data_path,
        target_key=plan.target_key,
        replaced_illusts=ctx.replaced_illusts,
        replaced_sd_frames=ctx.replaced_sd_frames,
        replaced_partner_sd_frames=ctx.replaced_partner_sd_frames,
        replaced_fx_sprites=ctx.replaced_fx_sprites,
        replaced_fx_materials=ctx.replaced_fx_materials,
        replaced_fx_textures=ctx.replaced_fx_textures,
        cloned_fx_materials=ctx.cloned_fx_materials,
        cloned_fx_nodes=ctx.cloned_fx_nodes,
        applied_fx_node_overrides=ctx.applied_fx_node_overrides,
        patched_fx_clips=ctx.patched_fx_clips,
        replaced_spine_textures=ctx.replaced_spine_textures,
        replaced_spine_assets=ctx.replaced_spine_assets,
        warnings=ctx.warnings,
    )
