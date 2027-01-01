from __future__ import annotations

from pathlib import Path
from typing import Any

from .environment import (
    find_all_personality_bundles,
    find_bundle_by_query,
    is_core_personality_role,
)
from .external_sd import attach_external_sd_bundles
from .models import (
    BundleRecord,
    BundleTargetKey,
    ConflictSeverity,
    ExecutionPlan,
    ModManifest,
    PartnerSDSpec,
    PlanConflict,
    ProjectConfig,
    TargetBundlePlan,
)
from .skin_manifest import MANAGER_VERSION as __version__
from .skin_manifest import collect_mod_voice_wavs, discover_mods, is_version_below


def _collect_image_stems(folder: Path | None) -> dict[str, Path]:
    if folder is None or not folder.is_dir():
        return {}
    return {p.stem: p for p in sorted(folder.glob("*.png"))}


def _collect_spine_assets(folder: Path | None) -> tuple[dict[str, Path], dict[str, Path], dict[str, Path]]:
    if folder is None or not folder.is_dir():
        return {}, {}, {}
    tex = {p.stem: p for p in sorted(folder.glob("*.png"))}
    atlas = {p.name: p for p in sorted(folder.glob("*.atlas"))}
    sjson = {p.stem: p for p in sorted(folder.glob("*.json"))}
    return tex, atlas, sjson


class ResourceTargetPlanner:
    """
    Compiles user-selected mods into merged per-target ExecutionPlan keyed by BundleTargetKey.
    - Supports both v2 combo.mirror_into_hosts (zero dummy *_sync dirs) and v1 optional_sync.
    - Merges orthogonal asset slots into a single build per physical target.
    - Plans shared FX bundle slots (BundleTargetKey.for_shared) into deferred_shared_fx_plans
      for future zero-rework Saber / shared-FX activation.
    """

    def __init__(self, cfg: ProjectConfig) -> None:
        self.cfg = cfg

    def plan(
        self,
        selected_dir_names: list[str] | None = None,
        *,
        apply_lang: bool = True,
        apply_combo_sync: bool = True,
        apply_voice: bool = True,
        apply_shared_locale: bool = False,
        apply_shared_fx: bool = True,
        allow_shared_keywords: bool = False,
        skip_if_uncached: bool = True,
    ) -> ExecutionPlan:
        all_enabled = discover_mods(self.cfg, include_disabled=False)

        if selected_dir_names is None:
            chosen_core = [m for m in all_enabled if not m.is_optional_sync]
            chosen_sync = [m for m in all_enabled if m.is_optional_sync] if apply_combo_sync else []
        else:
            chosen_set = {x.strip() for x in selected_dir_names if x.strip()}
            chosen_core = []
            chosen_sync = []
            for m in all_enabled:
                if m.dir_name in chosen_set or m.mod_id in chosen_set:
                    if m.is_optional_sync:
                        if apply_combo_sync:
                            chosen_sync.append(m)
                    else:
                        chosen_core.append(m)
                elif m.is_optional_sync and apply_combo_sync:
                    # v1 fallback: auto-include optional_sync whose partner_mods intersect selected core mods
                    partner_refs = set(m.partner_mods)
                    if any((c.dir_name in partner_refs or c.mod_id in partner_refs or Path(c.dir_name).name in partner_refs) for c in all_enabled if (c.dir_name in chosen_set or c.mod_id in chosen_set)):
                        chosen_sync.append(m)

        selected_core_lookup: dict[str, ModManifest] = {}
        for c in chosen_core:
            selected_core_lookup[c.dir_name] = c
            selected_core_lookup[c.mod_id] = c
            selected_core_lookup[Path(c.dir_name).name] = c

        selected_mods = list(chosen_core) + list(chosen_sync)
        plan = ExecutionPlan(selected_mods=selected_mods, apply_shared_locale=apply_shared_locale)

        if not selected_mods:
            plan.conflicts.append(
                PlanConflict(
                    severity=ConflictSeverity.ERROR,
                    code="NO_MODS_SELECTED",
                    message="未选中任何可用的皮肤 Mod。",
                )
            )
            return plan

        for m in selected_mods:
            plan.warnings.extend(m.warnings)
            if m.min_manager_version and is_version_below(__version__, m.min_manager_version):
                plan.conflicts.append(
                    PlanConflict(
                        severity=ConflictSeverity.ERROR,
                        code="MANAGER_VERSION_TOO_OLD",
                        target=f"min_manager_version:{m.min_manager_version}",
                        mods=[m.dir_name],
                        message=(
                            f"[{m.name}] 需要 LimbusSkinManager v{m.min_manager_version} 或更高版本"
                            f"（当前为 v{__version__}），请先升级管理器后再应用，避免新特效或立绘特性静默失效。"
                        ),
                    )
                )
            if m.target_kind != "personality":
                plan.conflicts.append(
                    PlanConflict(
                        severity=ConflictSeverity.ERROR,
                        code="UNSUPPORTED_TARGET_KIND",
                        target=f"{m.target_kind}:{m.target_personality_id}",
                        mods=[m.dir_name],
                        message=f"[{m.name}] 目标类型为 '{m.target_kind}'（私服或特殊格式），不可安装至 PC Steam 官服客户端。",
                    )
                )

        if plan.has_blocking_errors:
            return plan

        bundles_by_pid = find_all_personality_bundles(self.cfg)
        if not bundles_by_pid:
            plan.conflicts.append(
                PlanConflict(
                    severity=ConflictSeverity.ERROR,
                    code="CATALOG_MISSING",
                    message=f"未找到有效 Addressables 目录索引：{self.cfg.catalog_bin_path}",
                )
            )
            return plan

        needed_pids: set[int] = set()
        for m in selected_mods:
            if m.target_personality_id > 0:
                needed_pids.add(m.target_personality_id)
            for hpid in m.combo_mirror_hosts:
                if hpid > 0:
                    needed_pids.add(hpid)
        if needed_pids:
            attach_external_sd_bundles(self.cfg, bundles_by_pid, needed_pids)

        def get_target_plan(
            target_key: BundleTargetKey,
            rec: BundleRecord,
            bucket: dict[BundleTargetKey, TargetBundlePlan] | None = None,
        ) -> TargetBundlePlan:
            store = plan.bundle_plans if bucket is None else bucket
            if target_key not in store:
                store[target_key] = TargetBundlePlan(
                    target_key=target_key,
                    bundle_record=rec,
                )
            return store[target_key]

        def claim_slot(tbp: TargetBundlePlan, slot_key: str, owner_dir: str) -> bool:
            prev_owner = tbp.slot_owners.get(slot_key)
            if prev_owner is not None and prev_owner != owner_dir:
                plan.conflicts.append(
                    PlanConflict(
                        severity=ConflictSeverity.ERROR,
                        code="SLOT_CONFLICT",
                        target=f"{tbp.target_key.storage_key}:{slot_key}",
                        mods=[prev_owner, owner_dir],
                        message=(
                            f"目标 {tbp.target_key.storage_key} 的槽位 [{slot_key}] "
                            f"同时被 [{prev_owner}] 与 [{owner_dir}] 占用，请取消其中一个勾选。"
                        ),
                    )
                )
                return False
            tbp.slot_owners[slot_key] = owner_dir
            if owner_dir not in tbp.source_mods:
                tbp.source_mods.append(owner_dir)
            return True

        def attach_partner_frames(
            host_pid: int,
            partner_manifest: ModManifest,
            trigger_mod: ModManifest,
            *,
            warn_if_host_uncached: bool,
        ) -> None:
            pframes = _collect_image_stems(partner_manifest.sd_frames_dir)
            if not pframes:
                return
            host_bundles = bundles_by_pid.get(host_pid)
            if not host_bundles:
                if warn_if_host_uncached:
                    plan.warnings.append(f"连携宿主 {host_pid} 未在 catalog 中找到，已自动跳过同步。")
                return
            host_core = {r: rec for r, rec in host_bundles.items() if is_core_personality_role(r)}
            uncached_host = [r.bundle_filename for r in host_core.values() if not r.is_cached]
            if uncached_host:
                if warn_if_host_uncached:
                    plan.warnings.append(
                        f"连携宿主 {host_pid} 尚未在游戏内缓存（{', '.join(uncached_host)}），"
                        f"已跳过 {partner_manifest.name} 对其的连携画面镜像（不影响主皮肤使用）。"
                    )
                return

            ppid = partner_manifest.target_personality_id
            for role, rec in host_bundles.items():
                if not rec.is_cached:
                    continue
                tkey = BundleTargetKey.for_personality(host_pid, role)
                tbp = get_target_plan(tkey, rec)
                slot_key = f"partner_sd:{ppid}"
                existing = tbp.partner_sd_specs.get(ppid)
                if existing is not None:
                    if existing.source_mod == partner_manifest.dir_name:
                        if trigger_mod.dir_name not in tbp.source_mods:
                            tbp.source_mods.append(trigger_mod.dir_name)
                        continue
                    if not claim_slot(tbp, slot_key, partner_manifest.dir_name):
                        continue
                else:
                    tbp.slot_owners[slot_key] = partner_manifest.dir_name
                    if trigger_mod.dir_name not in tbp.source_mods:
                        tbp.source_mods.append(trigger_mod.dir_name)

                tbp.partner_sd_specs[ppid] = PartnerSDSpec(
                    source_mod=partner_manifest.dir_name,
                    partner_pid=ppid,
                    custom_frames=pframes,
                    frame_params=dict(partner_manifest.frame_params),
                    high_quality_rgba=partner_manifest.force_rgba32_atlas,
                )
                tbp.high_quality_rgba = tbp.high_quality_rgba or partner_manifest.force_rgba32_atlas

        ready_mods: list[ModManifest] = []

        for m in selected_mods:
            pid = m.target_personality_id
            pid_bundles = bundles_by_pid.get(pid)
            if not pid_bundles:
                msg = f"在 catalog_S1.bin 中未找到人格 {pid} 对应的资源包。"
                if skip_if_uncached or m.is_optional_sync:
                    plan.skipped_uncached_mods.append((m.dir_name, pid, msg))
                    continue
                plan.conflicts.append(
                    PlanConflict(
                        severity=ConflictSeverity.ERROR,
                        code="BUNDLE_NOT_IN_CATALOG",
                        target=str(pid),
                        mods=[m.dir_name],
                        message=msg,
                    )
                )
                continue

            core_pid_bundles = {r: rec for r, rec in pid_bundles.items() if is_core_personality_role(r)}
            extra_timeline_bundles = {
                r: rec for r, rec in pid_bundles.items() if not is_core_personality_role(r)
            }
            uncached = [rec.bundle_filename for rec in core_pid_bundles.values() if not rec.is_cached]
            if uncached:
                msg = f"人格 {pid} 尚未在游戏内缓存 ({', '.join(uncached)})"
                if skip_if_uncached or m.is_optional_sync:
                    plan.skipped_uncached_mods.append((m.dir_name, pid, msg))
                    continue
                plan.conflicts.append(
                    PlanConflict(
                        severity=ConflictSeverity.ERROR,
                        code="BUNDLE_NOT_CACHED",
                        target=str(pid),
                        mods=[m.dir_name],
                        message=msg,
                    )
                )
                continue

            ready_mods.append(m)

            # Own visual assets (core mods)
            if not m.is_optional_sync:
                custom_illusts = _collect_image_stems(m.illust_dir)
                custom_frames = _collect_image_stems(m.sd_frames_dir)
                sp_tex, sp_atlas, sp_json = _collect_spine_assets(m.spine_dir)

                has_sd_bundle = "sd" in core_pid_bundles
                has_external_sd_bundle = "external_sd" in core_pid_bundles
                for role, rec in core_pid_bundles.items():
                    if role == "external_sd":
                        # Exclusive external produce SD bundle only carries combat SD atlases;
                        # illust / Spine / FX stay in the personality's main bundle.
                        if custom_frames:
                            tkey = BundleTargetKey.for_personality(pid, role)
                            tbp = get_target_plan(tkey, rec)
                            if claim_slot(tbp, "host_sd_frames", m.dir_name):
                                tbp.custom_frames.update(custom_frames)
                                tbp.frame_params.update(m.frame_params)
                                tbp.high_quality_rgba = tbp.high_quality_rgba or m.force_rgba32_atlas
                        continue

                    is_combat_fx_role = (role == "sd") if has_sd_bundle else (role == "main")

                    def _filter_role_fx(items: list[Any] | dict[str, Any]) -> list[dict[str, Any]]:
                        if not isinstance(items, list):
                            return []
                        out: list[dict[str, Any]] = []
                        for it in items:
                            if not isinstance(it, dict):
                                continue
                            br = str(it.get("bundle_role") or "").strip().lower()
                            if br:
                                if br == role.lower():
                                    out.append(it)
                            elif is_combat_fx_role:
                                out.append(it)
                        return out

                    tkey = BundleTargetKey.for_personality(pid, role)
                    tbp = get_target_plan(tkey, rec)
                    if custom_illusts and claim_slot(tbp, "host_illust", m.dir_name):
                        tbp.custom_illusts.update(custom_illusts)
                        tbp.illust_params.update(m.illust_params)
                    if (
                        role == "main"
                        and m.gacksung_static_override
                        and claim_slot(tbp, "host_gacksung_static", m.dir_name)
                    ):
                        tbp.gacksung_static_override = dict(m.gacksung_static_override)
                        tbp.gacksung_static_mod_dir = m.mod_dir
                    if custom_frames and not (role == "main" and has_external_sd_bundle) and claim_slot(tbp, "host_sd_frames", m.dir_name):
                        tbp.custom_frames.update(custom_frames)
                        tbp.frame_params.update(m.frame_params)
                        tbp.high_quality_rgba = tbp.high_quality_rgba or m.force_rgba32_atlas
                    if (sp_tex or sp_atlas or sp_json) and claim_slot(tbp, "host_spine", m.dir_name):
                        tbp.custom_spine_tex.update(sp_tex)
                        tbp.custom_spine_atlas.update(sp_atlas)
                        tbp.custom_spine_json.update(sp_json)
                        tbp.spine_targets.update(m.spine_targets)

                    role_shadow = _filter_role_fx(m.fx_shadow_specs)
                    if role_shadow and claim_slot(tbp, "host_fx", m.dir_name):
                        by_ext = {int(s["ext_sprite_pid"]): s for s in tbp.fx_shadow_specs if "ext_sprite_pid" in s}
                        for spec in role_shadow:
                            if "ext_sprite_pid" in spec:
                                by_ext[int(spec["ext_sprite_pid"])] = spec
                        tbp.fx_shadow_specs = list(by_ext.values())

                    role_custom_sprites = _filter_role_fx(m.fx_custom_sprites)
                    role_custom_materials = _filter_role_fx(m.fx_custom_materials)
                    role_local_materials = _filter_role_fx(m.fx_local_materials)
                    role_local_textures = _filter_role_fx(m.fx_local_textures)
                    role_clone_materials = _filter_role_fx(m.fx_clone_materials)
                    role_clone_nodes = _filter_role_fx(m.fx_clone_nodes)
                    role_node_overrides = _filter_role_fx(m.fx_node_overrides)
                    role_clip_color_overrides = _filter_role_fx(m.fx_clip_color_overrides)
                    if (
                        role_custom_sprites
                        or role_custom_materials
                        or role_local_materials
                        or role_local_textures
                        or role_clone_materials
                        or role_clone_nodes
                        or role_node_overrides
                        or role_clip_color_overrides
                    ) and claim_slot(tbp, "host_fx", m.dir_name):
                        fx_dir_str = str(m.fx_dir) if m.fx_dir is not None else ""
                        for sp in role_custom_sprites:
                            tbp.fx_custom_sprites.append({**sp, "_fx_dir": fx_dir_str})
                        seen_missing_ext_deps: set[str] = set()
                        for mat in role_custom_materials:
                            tbp.fx_custom_materials.append({**mat, "_fx_dir": fx_dir_str})
                            mat_q = str(mat.get("source_bundle_query") or "shaderv2").strip()
                            if mat_q and mat_q.lower() not in seen_missing_ext_deps:
                                mrec = find_bundle_by_query(self.cfg, mat_q)
                                if mrec is None or not mrec.is_cached:
                                    seen_missing_ext_deps.add(mat_q.lower())
                                    plan.conflicts.append(
                                        PlanConflict(
                                            severity=ConflictSeverity.ERROR,
                                            code="EXTERNAL_MAT_DEP_UNCACHED",
                                            target=f"{tkey.storage_key}:{mat_q}",
                                            mods=[m.dir_name],
                                            message=(
                                                f"[{m.name}] 所需的公共材质依赖包 '{mat_q}' 尚未在本地游戏缓存中下载。"
                                                "请先启动《边狱公司》，在设置中点击【全部下载资源】或进入任意一场战斗后再关闭游戏重试"
                                                "（也可先取消勾选该皮肤以应用其他皮肤）。"
                                            ),
                                        )
                                    )
                        for lmat in role_local_materials:
                            tbp.fx_local_materials.append(dict(lmat))
                        for ltex in role_local_textures:
                            tbp.fx_local_textures.append({**ltex, "_fx_dir": fx_dir_str})
                        for cmat in role_clone_materials:
                            tbp.fx_clone_materials.append({**cmat, "_fx_dir": fx_dir_str})
                            cmat_q = str(cmat.get("source_bundle_query") or "").strip()
                            if cmat_q and cmat_q.lower() not in seen_missing_ext_deps:
                                cmrec = find_bundle_by_query(self.cfg, cmat_q)
                                if cmrec is None or not cmrec.is_cached:
                                    seen_missing_ext_deps.add(cmat_q.lower())
                                    plan.conflicts.append(
                                        PlanConflict(
                                            severity=ConflictSeverity.ERROR,
                                            code="EXTERNAL_MAT_DEP_UNCACHED",
                                            target=f"{tkey.storage_key}:{cmat_q}",
                                            mods=[m.dir_name],
                                            message=(
                                                f"[{m.name}] 所需的公共材质依赖包 '{cmat_q}' 尚未在本地游戏缓存中下载。"
                                                "请先启动《边狱公司》，在设置中点击【全部下载资源】或进入任意一场战斗后再关闭游戏重试"
                                                "（也可先取消勾选该皮肤以应用其他皮肤）。"
                                            ),
                                        )
                                    )
                        for cnode in role_clone_nodes:
                            tbp.fx_clone_nodes.append({**cnode, "_fx_dir": fx_dir_str})
                        for ov in role_node_overrides:
                            tbp.fx_node_overrides.append({**ov, "_fx_dir": fx_dir_str})
                        for clip_ov in role_clip_color_overrides:
                            tbp.fx_clip_color_overrides.append(dict(clip_ov))

                # Generic p<pid>_additionaltimeline_* follow-up bundles (SD-only, best-effort for cached ones)
                if custom_frames and extra_timeline_bundles:
                    uncached_extra: list[str] = []
                    for extra_role, extra_rec in sorted(extra_timeline_bundles.items()):
                        if not extra_rec.is_cached:
                            uncached_extra.append(extra_rec.bundle_filename)
                            continue
                        tkey = BundleTargetKey.for_personality(pid, extra_role)
                        tbp = get_target_plan(tkey, extra_rec)
                        if claim_slot(tbp, "host_sd_frames", m.dir_name):
                            tbp.custom_frames.update(custom_frames)
                            tbp.frame_params.update(m.frame_params)
                            tbp.high_quality_rgba = tbp.high_quality_rgba or m.force_rgba32_atlas
                    if uncached_extra:
                        plan.warnings.append(
                            f"[{m.name}] 有 {len(uncached_extra)}/{len(extra_timeline_bundles)} 个连携演出包尚未在本地缓存，"
                            "已暂跳过（不影响主皮肤；进游戏触发对应队友连携后再点应用即可同步）。"
                        )

            # 1) Spec v2 combo.mirror_into_hosts (direct host mirror without dummy *_sync dirs)
            if apply_combo_sync and not m.is_optional_sync and m.combo_mirror_hosts:
                for host_pid in m.combo_mirror_hosts:
                    if host_pid > 0 and host_pid != pid:
                        attach_partner_frames(host_pid, m, m, warn_if_host_uncached=True)

            # 2) v1/v2 partner_mods & optional_sync dirs backward compatibility
            if apply_combo_sync and m.partner_mods:
                for pentry in m.partner_mods:
                    pname = Path(pentry.strip()).name
                    pmanifest = selected_core_lookup.get(pentry.strip()) or selected_core_lookup.get(pname)
                    if pmanifest is None:
                        continue
                    ppid = pmanifest.target_personality_id
                    if ppid <= 0 or ppid == pid:
                        continue
                    attach_partner_frames(pid, pmanifest, m, warn_if_host_uncached=False)

            # 3) Shared FX bundle planning (whitelist-isolated scope_prefabs)
            if m.fx_shared_bundle_patches:
                fx_dir_str = str(m.fx_dir) if m.fx_dir is not None else ""
                for raw_fx_spec in m.fx_shared_bundle_patches:
                    if not isinstance(raw_fx_spec, dict):
                        continue
                    query = str(raw_fx_spec.get("source_bundle_query") or raw_fx_spec.get("bundle_query") or "").strip()
                    if not query:
                        continue
                    raw_scopes = raw_fx_spec.get("scope_prefabs") or raw_fx_spec.get("keep_container_prefabs") or []
                    scopes = [str(s).strip() for s in raw_scopes if str(s).strip()]
                    if not scopes or any(s == "*" for s in scopes):
                        plan.warnings.append(
                            f"[{m.name}] 共享特效包 [{query}] 缺少明确的 scope_prefabs 白名单（禁止通配符 *），已按安全红线跳过。"
                        )
                        continue

                    enriched_spec: dict[str, Any] = {
                        **raw_fx_spec,
                        "source_bundle_query": query,
                        "scope_prefabs": scopes,
                        "_fx_dir": fx_dir_str,
                        "_source_mod": m.dir_name,
                    }

                    s_rec = find_bundle_by_query(self.cfg, query)
                    is_ready = apply_shared_fx and s_rec is not None and s_rec.is_cached

                    # Verify read-only external material dependencies (e.g. shaderv2)
                    mat_specs = list(enriched_spec.get("custom_materials") or enriched_spec.get("fx_custom_materials") or [])
                    missing_mat_deps: list[str] = []
                    if is_ready and mat_specs:
                        for ms in mat_specs:
                            if not isinstance(ms, dict):
                                continue
                            dep_q = str(ms.get("source_bundle_query") or "shaderv2").strip()
                            if dep_q:
                                dep_rec = find_bundle_by_query(self.cfg, dep_q)
                                if dep_rec is None or not dep_rec.is_cached:
                                    if dep_q not in missing_mat_deps:
                                        missing_mat_deps.append(dep_q)

                    skey = BundleTargetKey.for_shared(query)
                    if is_ready and not missing_mat_deps:
                        assert s_rec is not None
                        stbp = get_target_plan(skey, s_rec, bucket=plan.bundle_plans)
                        for prefab in scopes:
                            slot_name = f"shared_fx_prefab:{prefab}"
                            if claim_slot(stbp, slot_name, m.dir_name):
                                stbp.shared_fx_patches.setdefault(prefab, []).append(enriched_spec)
                    else:
                        placeholder_rec = s_rec or BundleRecord(
                            bundle_filename=f"{query} (uncached)",
                            top_folder_hash="",
                            version_hash="",
                            data_path=Path(""),
                            is_cached=False,
                            size_bytes=0,
                        )
                        stbp = get_target_plan(skey, placeholder_rec, bucket=plan.deferred_shared_fx_plans)
                        for prefab in scopes:
                            slot_name = f"shared_fx_prefab:{prefab}"
                            if claim_slot(stbp, slot_name, m.dir_name):
                                stbp.shared_fx_patches.setdefault(prefab, []).append(enriched_spec)

                        if not apply_shared_fx:
                            plan.warnings.append(f"[{m.name}] 已手动关闭共享特效包修改，跳过 [{query}]。")
                        elif missing_mat_deps:
                            msg = (
                                f"[{m.name}] 共享特效包 [{query}] 所需的只读材质源包尚未缓存"
                                f"（{', '.join(missing_mat_deps)}），已暂缓共享特效注入（不影响主皮肤使用）。"
                            )
                            if skip_if_uncached:
                                plan.warnings.append(msg)
                            else:
                                plan.conflicts.append(
                                    PlanConflict(
                                        severity=ConflictSeverity.ERROR,
                                        code="SHARED_FX_DEP_UNCACHED",
                                        target=skey.storage_key,
                                        mods=[m.dir_name],
                                        message=msg,
                                    )
                                )
                        else:
                            msg = (
                                f"[{m.name}] 共享特效包 [{query}] 尚未在游戏内缓存，"
                                "已暂缓共享特效注入（进游戏触发一次对应关卡/技能缓存后再点应用即可生效，不影响主皮肤使用）。"
                            )
                            if skip_if_uncached:
                                plan.warnings.append(msg)
                            else:
                                plan.conflicts.append(
                                    PlanConflict(
                                        severity=ConflictSeverity.ERROR,
                                        code="SHARED_BUNDLE_NOT_CACHED",
                                        target=skey.storage_key,
                                        mods=[m.dir_name],
                                        message=msg,
                                    )
                                )

        # Remove empty TargetBundlePlans
        plan.bundle_plans = {k: v for k, v in plan.bundle_plans.items() if not v.is_empty}

        if not ready_mods and plan.skipped_uncached_mods:
            plan.conflicts.append(
                PlanConflict(
                    severity=ConflictSeverity.ERROR,
                    code="ALL_MODS_UNCACHED",
                    message="所有已选皮肤对应的人格均尚未在游戏内缓存，请先进入游戏图鉴/编队查看后再重试。",
                )
            )
            return plan

        # Locale/Lang resources are intentionally not planned, scanned or recorded.

        # Voice WAV mapping
        plan.apply_voice = bool(apply_voice)
        if apply_voice and ready_mods:
            all_wavs: dict[str, Path] = {}
            voice_pids: set[int] = set()
            mod_voice_keys: list[tuple[str, int, set[str]]] = []
            for m in ready_mods:
                if m.is_optional_sync:
                    continue
                m_wavs = collect_mod_voice_wavs(self.cfg, m)
                if m_wavs:
                    all_wavs.update(m_wavs)
                    voice_pids.add(m.target_personality_id)
                    mod_voice_keys.append((m.dir_name, m.target_personality_id, set(m_wavs.keys())))
            plan.voice_pids = sorted(voice_pids)
            plan.requested_voice_wav_count = len(all_wavs)
            if all_wavs:
                if not self.cfg.fmod_desktop_dir.is_dir():
                    plan.unmatched_voice_wavs = sorted(all_wavs.keys())
                    plan.warnings.append(
                        f"未检测到游戏 FMOD 语音目录（FMODBuilds/Desktop），已跳过全部 {len(all_wavs)} 条官服语音；"
                        "请检查游戏安装路径并在 Steam 验证游戏文件完整性。"
                    )
                else:
                    voice_bank_files = list(self.cfg.fmod_desktop_dir.glob("Voice_*.assets.bank"))
                    if not voice_bank_files:
                        plan.unmatched_voice_wavs = sorted(all_wavs.keys())
                        plan.warnings.append(
                            f"游戏 FMOD 目录中未找到任何 Voice_*.assets.bank，已跳过全部 {len(all_wavs)} 条官服语音；"
                            "请先在 Steam 验证游戏文件完整性。"
                        )
                    else:
                        from .patchers.voice_patcher import map_voices_to_banks

                        bank_map, unmatched = map_voices_to_banks(
                            self.cfg.fmod_desktop_dir,
                            all_wavs,
                            dll_dir=self.cfg.fmod_dll_dir,
                        )
                        plan.voice_bank_wavs = bank_map
                        plan.unmatched_voice_wavs = unmatched
                        if unmatched:
                            unmatched_set = set(unmatched)
                            major_skipped_mods: list[str] = []
                            minor_skipped_mods: list[str] = []
                            for m_dir, _m_pid, keys in mod_voice_keys:
                                miss_cnt = len(keys & unmatched_set)
                                if miss_cnt == len(keys) or miss_cnt >= 5:
                                    major_skipped_mods.append(f"{m_dir}({miss_cnt}/{len(keys)})")
                                elif miss_cnt > 0:
                                    minor_skipped_mods.append(f"{m_dir}({miss_cnt}/{len(keys)})")
                            if major_skipped_mods:
                                bank_diag_hints: list[str] = []
                                try:
                                    from .patchers.voice_patcher import inspect_fmod_environment

                                    fmod_info = inspect_fmod_environment(self.cfg)
                                    bad_banks = list(fmod_info.get("invalid_fadpcm_banks") or [])
                                    missing_pairs = list(fmod_info.get("missing_pair_banks") or [])
                                    missing_gaps = list(fmod_info.get("missing_season_gaps") or [])
                                    if bad_banks:
                                        bank_diag_hints.append(
                                            f"检测到非原版格式（Vorbis/异常）语音库：{', '.join(bad_banks)}"
                                        )
                                    missing_all = missing_pairs + [g for g in missing_gaps if g not in missing_pairs]
                                    if missing_all:
                                        bank_diag_hints.append(
                                            f"检测到目录缺失官方语音库（当前共 {fmod_info.get('voice_bank_count', 0)} 个）：{', '.join(missing_all)}"
                                        )
                                except Exception:
                                    pass
                                diag_suffix = (" " + "；".join(bank_diag_hints) + "；") if bank_diag_hints else " "
                                plan.warnings.append(
                                    f"以下皮肤的官服语音大量/全部未命中而被跳过：{', '.join(major_skipped_mods)}。"
                                    f"{diag_suffix}"
                                    "对应赛季的 Voice_*.assets.bank 可能缺失或曾被第三方语音包（如 Vorbis 语音 Mod/中配包）修改或损坏；"
                                    "请先点击【一键还原原版】，删除 FMODBuilds/Desktop 中异常的 .bank/.assets.bank 后在 Steam 执行【验证游戏文件的完整性】再重新应用！"
                                )
                            elif minor_skipped_mods:
                                plan.warnings.append(
                                    f"有 {len(unmatched)} 条官服语音未在原版语音库中匹配（{', '.join(minor_skipped_mods)}），已自动跳过。"
                                )

        return plan
