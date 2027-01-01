"""pack 皮肤独占文本补丁（locale/exclusive）。

本模块把皮肤包 ``locale/exclusive`` 下的局部文本表合并到当前激活的
游戏 ``Lang/<语言>`` 文件中，行为与根目录 ``changes*.json`` 共用同一套
快照、禁用还原和缓存清理流程。只处理按 ID 匹配的独占文本，不修改全局
Buff、关键词或角色表。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

from functions.base.common.json_io import read_json, write_json

from .mod_info import load_mod_info
from .skin_manifest import load_manifest

PATCH_SOURCE_KEY = "__pack_lang__"

SnapshotFn = Callable[[str], Any]
LogFn = Callable[[str], None]

_TABLE_CONFIG: dict[str, dict[str, Any]] = {
    "personality": {
        "dirs": ("personalityList",),
        "target": "Personalities.json",
        "fields": ("title", "name", "nameWithTitle", "desc"),
        "int_keys": True,
        "sync_title": True,
    },
    "passive": {
        "dirs": ("passiveList",),
        "target": "Passives.json",
        "fields": ("name", "desc", "summary", "flavor"),
        "int_keys": True,
        "sync_title": False,
    },
    "bubble": {
        "dirs": ("battleSpeechBubbleText", "battleSpeechBubbleDlg"),
        "target": "BattleSpeechBubbleDlg.json",
        "fields": ("desc", "dlg"),
        "int_keys": False,
        "sync_title": False,
    },
    "illust_condition": {
        "dirs": ("illustGetConditionText",),
        "target": "Personality_Get_Condition.json",
        "fields": ("content",),
        "int_keys": False,
        "sync_title": False,
    },
}


def _records(raw: Any) -> list[dict[str, Any]]:
    """把不同结构的 locale JSON 统一成带 id 的记录列表。"""
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict) and item.get("id") is not None]
    if not isinstance(raw, dict):
        return []
    if isinstance(raw.get("dataList"), list):
        return [
            item for item in raw["dataList"]
            if isinstance(item, dict) and item.get("id") is not None
        ]
    result: list[dict[str, Any]] = []
    for key, value in raw.items():
        if isinstance(value, dict):
            item = dict(value)
            item.setdefault("id", key)
            result.append(item)
    return result


def _read_table(
    base: Path | None,
    subdirs: tuple[str, ...],
    *,
    int_keys: bool,
    log: LogFn | None,
) -> dict[Any, dict[str, Any]]:
    """读取某个独占表目录下的全部 JSON 记录。"""
    table: dict[Any, dict[str, Any]] = {}
    if base is None or not base.is_dir():
        return table
    for subdir in subdirs:
        folder = base / subdir
        if not folder.is_dir():
            continue
        for file_path in sorted(folder.glob("*.json")):
            try:
                raw = read_json(str(file_path))
            except Exception as exc:
                if log:
                    log(f"  警告: 解析 pack 语言文件 {file_path} 失败: {exc}")
                continue
            for record in _records(raw):
                raw_id = record.get("id")
                try:
                    key: Any = int(raw_id) if int_keys else str(raw_id)
                except (TypeError, ValueError):
                    continue
                table[key] = record
    return table


def _merge_rules(target: dict[Any, Any], source: dict[str, Any]) -> None:
    """合并技能名称/描述规则，后读取的覆盖先读取的。"""
    for raw_id, value in source.items():
        try:
            key: Any = int(raw_id)
        except (TypeError, ValueError):
            key = str(raw_id)
        target[key] = value


def load_pack_lang_plan(
    mod_dir: str | os.PathLike[str],
    *,
    log: LogFn | None = None,
) -> dict[str, Any]:
    """收集一个 Mod 的 pack 独占文本补丁计划。"""
    # 1. 初始化各类独占表的容器。
    plan: dict[str, Any] = {
        "personality": {},
        "skills": {},
        "passive": {},
        "bubble": {},
        "illust_condition": {},
        "voice_dlg": {},
        "skill_names": {},
        "skill_flavors": {},
    }
    info = load_mod_info(mod_dir)
    if info is None or not info.skin_manifests:
        return plan

    # 2. 解析 pack 声明的皮肤清单，只保留启用项。
    pack_meta = dict(info.raw)
    pack_meta["_pack_dir"] = str(info.source_dir)
    manifests = []
    for manifest_path in info.skin_manifests:
        try:
            manifest = load_manifest(Path(manifest_path).parent, pack_meta=pack_meta)
        except Exception as exc:
            if log:
                log(f"  警告: 解析皮肤清单 {manifest_path} 失败: {exc}")
            continue
        if manifest.enabled:
            manifests.append(manifest)
    manifests.sort(key=lambda item: (item.priority, item.mod_id))

    # 3. 逐个皮肤读取 locale/exclusive 目录，后读取的覆盖先读取的。
    for manifest in manifests:
        base = manifest.locale_dir
        if base is None or not base.is_dir():
            continue

        # 3.1 通用 dataList 表。
        for name, config in _TABLE_CONFIG.items():
            plan[name].update(
                _read_table(
                    base,
                    config["dirs"],
                    int_keys=config["int_keys"],
                    log=log,
                )
            )

        # 3.2 技能表与语音台词表。
        plan["skills"].update(
            _read_table(base, ("skillList",), int_keys=True, log=log)
        )
        plan["voice_dlg"].update(
            _read_table(base, ("personalityVoiceDlg",), int_keys=False, log=log)
        )

        # 3.3 清单内声明的技能名称/描述规则。
        _merge_rules(plan["skill_names"], manifest.skill_names or {})
        _merge_rules(plan["skill_flavors"], manifest.skill_flavors or {})
    return plan


def _has_entries(plan: dict[str, Any]) -> bool:
    """判断计划中是否存在任何可应用条目。"""
    return any(bool(plan.get(name)) for name in plan)


def has_pack_lang_patches(mod_dir: str | os.PathLike[str]) -> bool:
    """检查 Mod 是否存在 pack 独占文本补丁。"""
    return _has_entries(load_pack_lang_plan(mod_dir))


def _merge_generic(
    data: dict[str, Any],
    entries: dict[Any, dict[str, Any]],
    fields: tuple[str, ...],
    *,
    int_keys: bool,
    sync_title: bool = False,
) -> bool:
    """按 id 合并通用 dataList 表，返回是否有修改。"""
    data_list = data.get("dataList")
    if not isinstance(data_list, list):
        return False
    changed = False
    for item in data_list:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        try:
            key: Any = int(item["id"]) if int_keys else str(item["id"])
        except (TypeError, ValueError):
            continue
        source = entries.get(key)
        if source is None:
            continue
        for field in fields:
            if field not in source or source[field] is None:
                continue
            value = str(source[field])
            if value == "" and field not in item:
                continue
            if item.get(field) != value:
                item[field] = value
                changed = True
        if sync_title and "nameWithTitle" in item:
            if source.get("nameWithTitle") is not None:
                title = str(source["nameWithTitle"])
            elif source.get("name") is not None:
                title = str(source["name"])
            else:
                title = None
            if title is not None and item.get("nameWithTitle") != title:
                item["nameWithTitle"] = title
                changed = True
    return changed


def _level_value(rule: Any, level: int, fallback: str) -> str:
    """解析按等级配置的文本规则。"""
    if isinstance(rule, dict):
        for key in (str(level), level, "default", "*"):
            if key in rule and rule[key] is not None:
                return str(rule[key])
        return fallback
    return fallback if rule is None else str(rule)


def _merge_skills(data: dict[str, Any], plan: dict[str, Any]) -> bool:
    """按技能 id 与等级合并技能名、描述和台词。"""
    data_list = data.get("dataList")
    if not isinstance(data_list, list):
        return False
    changed = False
    skills = plan.get("skills") or {}
    names = plan.get("skill_names") or {}
    flavors = plan.get("skill_flavors") or {}
    for item in data_list:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        try:
            skill_id = int(item["id"])
        except (TypeError, ValueError):
            continue
        source = skills.get(skill_id)
        name_rule = names.get(skill_id)
        flavor_rule = flavors.get(skill_id)
        if source is None and name_rule is None and flavor_rule is None:
            continue
        source_levels: dict[int, dict[str, Any]] = {}
        if isinstance(source, dict) and isinstance(source.get("levelList"), list):
            for level_item in source["levelList"]:
                if not isinstance(level_item, dict) or level_item.get("level") is None:
                    continue
                try:
                    source_levels[int(level_item["level"])] = level_item
                except (TypeError, ValueError):
                    continue
        for level_item in item.get("levelList") or []:
            if not isinstance(level_item, dict):
                continue
            try:
                level = int(level_item.get("level", 1))
            except (TypeError, ValueError):
                level = 1
            source_level = source_levels.get(level)
            if source_level is not None:
                for field in ("name", "desc", "abName", "flavor"):
                    if field not in source_level or source_level[field] is None:
                        continue
                    value = str(source_level[field])
                    if value == "" and field not in level_item:
                        continue
                    if level_item.get(field) != value:
                        level_item[field] = value
                        changed = True
                if isinstance(source_level.get("coinlist"), list) and source_level["coinlist"]:
                    if level_item.get("coinlist") != source_level["coinlist"]:
                        level_item["coinlist"] = source_level["coinlist"]
                        changed = True
            if name_rule is not None:
                old = str(level_item.get("name", ""))
                new = _level_value(name_rule, level, old)
                if new != old:
                    level_item["name"] = new
                    changed = True
            if flavor_rule is not None:
                old = str(level_item.get("flavor") or "")
                new = _level_value(flavor_rule, level, old)
                if new != old:
                    level_item["flavor"] = new
                    changed = True
    return changed


def _write_patch(
    path: Path,
    mutator: Callable[[dict[str, Any]], bool],
    *,
    snapshot: SnapshotFn | None,
    log: LogFn | None,
    changed_files: list[str],
) -> None:
    """对单个游戏文本文件执行合并、快照和写回。"""
    if not path.is_file():
        return
    try:
        data = read_json(str(path))
    except Exception:
        return
    if not isinstance(data, dict) or not mutator(data):
        return
    try:
        if snapshot is not None:
            snapshot(str(path))
        write_json(str(path), data, indent=4)
        changed_files.append(path.name)
    except Exception as exc:
        if log:
            log(f"  警告: 写入 pack 语言补丁 {path} 失败: {exc}")


def apply_pack_lang(
    mod_dir: str | os.PathLike[str],
    lang_dir: str | os.PathLike[str],
    *,
    snapshot: SnapshotFn | None = None,
    log: LogFn | None = None,
) -> dict[str, Any]:
    """把 Mod 的 pack 独占文本补丁写入当前语言目录。"""
    # 1. 检查语言目录并读取该 Mod 的补丁计划。
    lang_path = Path(lang_dir)
    summary: dict[str, Any] = {"files": 0, "changed_files": []}
    if not lang_path.is_dir():
        return summary
    plan = load_pack_lang_plan(mod_dir, log=log)
    if not _has_entries(plan):
        return summary
    changed: list[str] = []

    # 2. 应用通用 dataList 表（人格、被动、气泡、立绘条件）。
    for name, config in _TABLE_CONFIG.items():
        entries = plan.get(name) or {}
        if not entries:
            continue
        _write_patch(
            lang_path / config["target"],
            lambda data, _entries=entries, _cfg=config: _merge_generic(
                data,
                _entries,
                _cfg["fields"],
                int_keys=_cfg["int_keys"],
                sync_title=_cfg["sync_title"],
            ),
            snapshot=snapshot,
            log=log,
            changed_files=changed,
        )

    # 3. 应用技能表（按技能 ID 与等级匹配）。
    if plan["skills"] or plan["skill_names"] or plan["skill_flavors"]:
        skill_files: list[Path] = []
        for pattern in ("Skills_personality-*.json", "Skills_Ego_Personality-*.json"):
            skill_files.extend(sorted(lang_path.glob(pattern)))
        base = lang_path / "Skills.json"
        if base.is_file():
            skill_files.append(base)
        for path in skill_files:
            _write_patch(
                path,
                lambda data: _merge_skills(data, plan),
                snapshot=snapshot,
                log=log,
                changed_files=changed,
            )

    # 4. 应用语音台词表（遍历 PersonalityVoiceDlg 下的所有 JSON）。
    if plan["voice_dlg"]:
        voice_dir = lang_path / "PersonalityVoiceDlg"
        if voice_dir.is_dir():
            for path in sorted(voice_dir.glob("*.json")):
                _write_patch(
                    path,
                    lambda data: _merge_generic(
                        data,
                        plan["voice_dlg"],
                        ("desc", "dlg"),
                        int_keys=False,
                    ),
                    snapshot=snapshot,
                    log=log,
                    changed_files=changed,
                )

    # 5. 返回修改统计。
    summary["files"] = len(changed)
    summary["changed_files"] = changed
    return summary
