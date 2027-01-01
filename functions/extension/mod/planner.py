"""pack 皮肤资源的执行计划生成器。

计划器把启用皮肤的立绘、Spine 贴图和 SD 帧整理到具体 bundle 上，并给出
冲突或缺失提示。它不直接修改任何文件，实际写入由 :mod:`.pack_apply` 完成。
"""

from __future__ import annotations

from pathlib import Path

from .environment import classify_bundle, index_personalities, parse_catalog
from .models import (
    BundleKey,
    BundlePlan,
    ConflictLevel,
    LoadPlan,
    PlanIssue,
    ProjectPaths,
)
from .skin_manifest import discover_mods


def _collect_pngs(folder: Path | None) -> dict[str, Path]:
    """收集目录下的 PNG 文件，键为不含扩展名的文件名。"""
    if folder is None or not folder.is_dir():
        return {}
    return {item.stem: item for item in sorted(folder.glob("*.png")) if item.is_file()}


class ResourceTargetPlanner:
    """根据 Mod 皮肤清单生成按目标 bundle 分组的计划。"""

    def __init__(self, paths: ProjectPaths) -> None:
        self.paths = paths

    def plan(
        self,
        selected_dir_names: list[str] | None = None,
        **_: object,
    ) -> LoadPlan:
        """生成执行计划。

        Args:
            selected_dir_names: 需要选中的皮肤目录名或皮肤 ID；为空表示全部启用。
        """
        # 1. 收集启用皮肤，并按调用方指定的目录名/ID 过滤。
        skins = discover_mods(self.paths)
        if selected_dir_names:
            wanted = {str(item).strip() for item in selected_dir_names if str(item).strip()}
            skins = [
                item for item in skins
                if item.dir_name in wanted or item.mod_id in wanted
            ]
        plan = LoadPlan(selected=list(skins))
        if not skins:
            plan.issues.append(
                PlanIssue(
                    level=ConflictLevel.ERROR,
                    code="NO_SKIN",
                    message="没有发现可应用的皮肤资源",
                )
            )
            return plan

        # 2. 解析游戏资源索引，准备按人格编号查询 bundle。
        records = parse_catalog(self.paths)
        if not records:
            plan.issues.append(
                PlanIssue(
                    level=ConflictLevel.ERROR,
                    code="NO_CATALOG",
                    message="未找到有效的游戏资源目录索引",
                )
            )
            return plan
        bundles_by_pid = index_personalities(records)

        # 3. 逐个皮肤合并资源到目标 bundle 计划。
        for skin in plan.selected:
            plan.issues.extend(
                PlanIssue(level=ConflictLevel.WARNING, code="SKIN_WARNING", message=text)
                for text in skin.warnings
            )

            # 3.1 检查目标类型与人格编号。
            if skin.target_kind != "personality" or skin.personality_id <= 0:
                plan.issues.append(
                    PlanIssue(
                        level=ConflictLevel.WARNING,
                        code="UNSUPPORTED_TARGET",
                        message=f"皮肤 {skin.name} 的目标类型不受支持，已跳过",
                        mods=[skin.dir_name],
                    )
                )
                continue

            # 3.2 只使用已经缓存到本地的 bundle。
            role_map = bundles_by_pid.get(skin.personality_id, {})
            cached_roles = {
                role: info for role, info in role_map.items()
                if info.cached and info.data_path.is_file()
            }
            if not cached_roles:
                plan.issues.append(
                    PlanIssue(
                        level=ConflictLevel.WARNING,
                        code="BUNDLE_NOT_CACHED",
                        message=f"皮肤 {skin.name} 对应的游戏资源尚未缓存，已跳过",
                        target=str(skin.personality_id),
                        mods=[skin.dir_name],
                    )
                )
                continue

            # 3.3 收集该皮肤各资源目录中的 PNG 文件。
            illusts = _collect_pngs(skin.illust_dir)
            spine_tex = _collect_pngs(skin.spine_dir)
            frames = _collect_pngs(skin.sd_dir)

            # 3.4 按目标 bundle 合并资源，已存在的同名资源保留先加载的。
            for role, record in cached_roles.items():
                key = BundleKey.personality(skin.personality_id, role)
                target = plan.bundles.get(key)
                if target is None:
                    target = BundlePlan(key=key, bundle=record)
                    plan.bundles[key] = target
                if skin.dir_name not in target.sources:
                    target.sources.append(skin.dir_name)

                if role == "main":
                    for name, path in illusts.items():
                        target.illusts.setdefault(name, path)
                    for name, path in spine_tex.items():
                        target.spine_textures.setdefault(name, path)
                if role in ("main", "sd"):
                    for name, path in frames.items():
                        target.sd_frames.setdefault(name, path)

        # 4. 清理空计划并补充无修改提示。
        plan.bundles = {k: v for k, v in plan.bundles.items() if not v.empty}
        if not plan.bundles and not plan.blocked:
            plan.issues.append(
                PlanIssue(
                    level=ConflictLevel.WARNING,
                    code="NOTHING_TO_APPLY",
                    message="没有需要修改的皮肤资源",
                )
            )
        return plan


def plan_summary(plan: LoadPlan) -> dict[str, object]:
    """生成用于日志或测试的计划摘要。"""
    return {
        "skins": [item.dir_name for item in plan.selected],
        "targets": [key.key for key in plan.bundles],
        "issues": [item.message for item in plan.issues],
    }
