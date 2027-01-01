"""pack 皮肤路线的计划与执行入口。

负责把皮肤资源应用到游戏 Unity 缓存，并遵守现有备份约定：

* 目标 bundle 的原始文件保存在同目录 ``__original``，已存在时绝不覆盖；
* 输出 bundle 写入 ``version_player = "limbus_modded"`` 标记；
* 执行结果返回需要登记到 ``launcher_manifest.json::__loader__.skin_targets``
  的目标列表。

本模块不处理文本汉化，文本由 :mod:`.pack_lang` 走 changes.json 同一流程。
"""

from __future__ import annotations

import os
import shutil
from pathlib import Path
from typing import Callable

from .bundle_engine import patch_bundle
from .environment import resolve_locallow_dir
from .models import LoadPlan, ProjectPaths
from .planner import ResourceTargetPlanner

LogFn = Callable[[str], None]


def build_project_config(
    game_root: str | os.PathLike[str],
    mods_dir: str | os.PathLike[str],
    *,
    mod_root: str | os.PathLike[str] | None = None,
    unity_cache_root: str | os.PathLike[str] | None = None,
    catalog_dir: str | os.PathLike[str] | None = None,
    fmod_dll_dir: str | os.PathLike[str] | None = None,
) -> ProjectPaths:
    """构造一次 pack 加载任务所需的目录配置。"""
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
    mods = Path(mods_dir)
    return ProjectPaths(
        game_root=Path(game_root),
        mods_dir=mods,
        cache_root=cache_root,
        catalog_dir=catalog,
        mod_root=Path(mod_root) if mod_root is not None else mods,
        fmod_dll_override=Path(fmod_dll_dir) if fmod_dll_dir else None,
    )


def plan_pack_route(
    cfg: ProjectPaths,
    selected_dir_names: list[str] | None = None,
) -> LoadPlan:
    """为启用的 pack 皮肤生成执行计划。"""
    return ResourceTargetPlanner(cfg).plan(selected_dir_names)


def _copy_atomic(source: Path, target: Path) -> None:
    """原子复制文件，用于建立备份。"""
    tmp = target.with_name(target.name + ".tmp")
    shutil.copy2(source, tmp)
    os.replace(tmp, target)


def _ensure_original_backup(data_path: Path) -> Path:
    """确保同目录存在 ``__original`` 备份，已有备份不覆盖。"""
    backup = data_path.with_name("__original")
    if not backup.is_file():
        _copy_atomic(data_path, backup)
    return backup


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
) -> dict[str, object]:
    """执行 pack 皮肤路线并返回结果摘要。"""
    # 1. 生成计划并准备统一结果结构。
    cfg = build_project_config(
        game_root,
        mods_dir,
        mod_root=mod_root,
        unity_cache_root=unity_cache_root,
        catalog_dir=catalog_dir,
    )
    plan = plan_pack_route(cfg, selected_dir_names)
    result: dict[str, object] = {
        "ok": not plan.blocked,
        "conflicts": [item.message for item in plan.issues if item.level.value == "error"],
        "warnings": [item.message for item in plan.issues if item.level.value != "error"],
        "bundle_targets": [],
        "voice_targets": [],
        "skin_targets": [],
        "applied_mods": [item.dir_name for item in plan.selected],
    }

    # 2. 计划存在阻塞错误时直接返回，不触碰任何游戏文件。
    if plan.blocked:
        return result

    # 3. 逐个目标处理 bundle：建立备份、生成临时文件、原子替换。
    for key, bundle_plan in plan.bundles.items():
        data_path = Path(bundle_plan.bundle.data_path)
        if not data_path.is_file():
            continue

        # 3.1 准备干净输入与临时输出路径。
        if dry_run:
            clean_source = data_path
            staging = data_path.with_name("__data.packdry")
        else:
            clean_source = _ensure_original_backup(data_path)
            staging = data_path.with_name("__data.packtmp")

        # 3.2 调用 bundle 引擎执行纹理替换。
        try:
            patched = patch_bundle(bundle_plan, clean_source, staging, log=log)
        except Exception as exc:
            result["warnings"].append(f"目标 {key.key} 应用失败: {exc}")
            try:
                staging.unlink()
            except OSError:
                pass
            continue

        # 3.3 没有实际修改时清理临时文件并记录提示。
        if patched is None:
            try:
                staging.unlink()
            except OSError:
                pass
            if bundle_plan.sd_frames:
                result["warnings"].append(f"目标 {key.key} 只包含 SD 帧，当前版本未写入")
            continue

        # 3.4 正式模式替换目标并登记清单目标，演练模式只清理临时文件。
        if not dry_run:
            os.replace(staging, data_path)
            result["bundle_targets"].append(key.key)
            result["skin_targets"].append({"target": key.key, "backup": "original"})
        else:
            try:
                staging.unlink()
            except OSError:
                pass
            result["bundle_targets"].append(key.key)

        if log:
            log(f"完成 bundle: {key.key}")

    return result


def enabled_pack_mod_names(mods_dir: str | os.PathLike[str]) -> list[str]:
    """返回包含启用 pack 皮肤的 Mod 目录名列表。"""
    from .mod_info import discover_mods

    return [info.source_dir.name for info in discover_mods(mods_dir) if info.pack_skin_enabled]
