"""Pack skin ``locale/exclusive`` text patches (changes.json-like lifecycle).

This module mirrors LimbusSkinManager's minimal-invasive exclusive locale
strategy and applies the entries directly into the launcher's active game
``Lang/<current>`` files. It is intentionally driven by the same snapshot /
backup / disable-restore flow as root ``changes*.json`` so pack localization
behaves like another text-patch source of the same Mod package.

Supported exclusive tables (same as the reference engine):
``personalityList``, ``skillList``, ``passiveList``,
``battleSpeechBubbleText`` / ``battleSpeechBubbleDlg``,
``illustGetConditionText``, ``personalityVoiceDlg`` and manifest-level
``locale.skill_names`` / ``locale.skill_flavors``.

Global tables (Bufs / BattleKeywords / UnitKeyword / characterList) are not
touched by default.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

from functions.base.common.json_io import read_json, write_json

from .mod_info import load_mod_info
from .skin_manifest import load_manifest

SnapshotFn = Callable[[str], Any]
LogFn = Callable[[str], None]

PATCH_SOURCE_KEY = "__pack_lang__"


def _iter_locale_records(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict) and item.get("id") is not None]
    if isinstance(raw, dict):
        if isinstance(raw.get("dataList"), list):
            return [
                item for item in raw["dataList"]
                if isinstance(item, dict) and item.get("id") is not None
            ]
        records: list[dict[str, Any]] = []
        for key, value in raw.items():
            if isinstance(value, dict):
                rec = dict(value)
                rec.setdefault("id", key)
                records.append(rec)
        return records
    return []


def _collect_dir_entries(
    base: Path | None,
    subdir_names: tuple[str, ...],
    *,
    int_keys: bool,
    log: LogFn | None = None,
) -> dict[Any, dict[str, Any]]:
    entries: dict[Any, dict[str, Any]] = {}
    if base is None or not base.is_dir():
        return entries
    for sub in subdir_names:
        folder = base / sub
        if not folder.is_dir():
            continue
        for jp in sorted(folder.glob("*.json")):
            try:
                raw = read_json(str(jp))
            except Exception as exc:
                if log:
                    log(f"  警告: 解析 pack 语言文件 {jp} 失败: {exc}")
                continue
            for rec in _iter_locale_records(raw):
                raw_id = rec.get("id")
                if raw_id is None:
                    continue
                try:
                    key: Any = int(raw_id) if int_keys else str(raw_id)
                except (TypeError, ValueError):
                    continue
                entries[key] = rec
    return entries


def _merge_skill_rule(merged: dict[Any, Any], source: dict[str, Any]) -> None:
    for raw_id, value in source.items():
        if raw_id is None:
            continue
        try:
            key: Any = int(raw_id)
        except (TypeError, ValueError):
            key = str(raw_id)
        merged[key] = value


def load_pack_lang_plan(mod_dir: str | os.PathLike[str], *, log: LogFn | None = None) -> dict[str, Any]:
    """Collect exclusive locale patches declared by a Mod's pack skins."""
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
    pack_meta = dict(info.raw)
    pack_meta["_pack_dir"] = str(info.source_dir)
    manifests = []
    for manifest_path in info.skin_manifests:
        try:
            m = load_manifest(Path(manifest_path).parent, cfg=None, pack_meta=pack_meta)
        except Exception as exc:
            if log:
                log(f"  警告: 解析皮肤清单 {manifest_path} 失败: {exc}")
            continue
        if m.enabled:
            manifests.append(m)
    # Match reference ordering: lower priority number first, then mod_id;
    # later entries override earlier ones.
    manifests.sort(key=lambda m: (m.priority, m.mod_id))
    for m in manifests:
        base = m.locale_exclusive_dir
        if base is not None and base.is_dir():
            plan["personality"].update(
                _collect_dir_entries(base, ("personalityList",), int_keys=True, log=log)
            )
            plan["skills"].update(
                _collect_dir_entries(base, ("skillList",), int_keys=True, log=log)
            )
            plan["passive"].update(
                _collect_dir_entries(base, ("passiveList",), int_keys=True, log=log)
            )
            plan["bubble"].update(
                _collect_dir_entries(
                    base, ("battleSpeechBubbleText", "battleSpeechBubbleDlg"),
                    int_keys=False, log=log,
                )
            )
            plan["illust_condition"].update(
                _collect_dir_entries(
                    base, ("illustGetConditionText",), int_keys=False, log=log
                )
            )
            plan["voice_dlg"].update(
                _collect_dir_entries(
                    base, ("personalityVoiceDlg",), int_keys=False, log=log
                )
            )
        _merge_skill_rule(plan["skill_names"], m.skill_names or {})
        _merge_skill_rule(plan["skill_flavors"], m.skill_flavors or {})
    return plan


def _plan_has_entries(plan: dict[str, Any]) -> bool:
    return any(bool(plan.get(k)) for k in (
        "personality", "skills", "passive", "bubble",
        "illust_condition", "voice_dlg", "skill_names", "skill_flavors",
    ))


def has_pack_lang_patches(mod_dir: str | os.PathLike[str]) -> bool:
    return _plan_has_entries(load_pack_lang_plan(mod_dir))


def _resolve_level_rule(rule: Any, level: int, old: str) -> str:
    if isinstance(rule, dict):
        for key in (str(level), level, "default", "*"):
            if key in rule and rule[key] is not None:
                return str(rule[key])
        return old
    if rule is None:
        return old
    return str(rule)


def _apply_generic_doc(
    data: dict[str, Any],
    entries: dict[Any, dict[str, Any]],
    fields: tuple[str, ...],
    *,
    int_keys: bool,
    sync_name_with_title: bool = False,
) -> bool:
    dlist = data.get("dataList")
    if not isinstance(dlist, list):
        return False
    modified = False
    for item in dlist:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        try:
            key: Any = int(item["id"]) if int_keys else str(item["id"])
        except (TypeError, ValueError):
            continue
        src = entries.get(key)
        if src is None:
            continue
        for fname in fields:
            if fname not in src or src[fname] is None:
                continue
            new_val = str(src[fname])
            if new_val == "" and fname not in item:
                continue
            if item.get(fname) != new_val:
                item[fname] = new_val
                modified = True
        if sync_name_with_title and "nameWithTitle" in item:
            if "nameWithTitle" in src and src["nameWithTitle"] is not None:
                nwt = str(src["nameWithTitle"])
            elif "name" in src and src["name"] is not None:
                nwt = str(src["name"])
            else:
                nwt = None
            if nwt is not None and item.get("nameWithTitle") != nwt:
                item["nameWithTitle"] = nwt
                modified = True
    return modified


def _apply_skill_doc(data: dict[str, Any], plan: dict[str, Any]) -> bool:
    dlist = data.get("dataList")
    if not isinstance(dlist, list):
        return False
    skill_entries = plan.get("skills") or {}
    name_rules = plan.get("skill_names") or {}
    flavor_rules = plan.get("skill_flavors") or {}
    modified = False
    for item in dlist:
        if not isinstance(item, dict) or item.get("id") is None:
            continue
        try:
            sid = int(item["id"])
        except (TypeError, ValueError):
            continue
        src = skill_entries.get(sid)
        name_rule = name_rules.get(sid)
        flavor_rule = flavor_rules.get(sid)
        if src is None and name_rule is None and flavor_rule is None:
            continue
        src_levels: dict[int, dict[str, Any]] = {}
        if isinstance(src, dict) and isinstance(src.get("levelList"), list):
            for slv in src["levelList"]:
                if isinstance(slv, dict) and slv.get("level") is not None:
                    try:
                        src_levels[int(slv["level"])] = slv
                    except (TypeError, ValueError):
                        continue
        for lv_obj in item.get("levelList", []) or []:
            if not isinstance(lv_obj, dict):
                continue
            try:
                lvl = int(lv_obj.get("level", 1))
            except (TypeError, ValueError):
                lvl = 1
            src_lv = src_levels.get(lvl)
            if src_lv is not None:
                for fname in ("name", "desc", "abName", "flavor"):
                    if fname not in src_lv or src_lv[fname] is None:
                        continue
                    new_val = str(src_lv[fname])
                    if new_val == "" and fname not in lv_obj:
                        continue
                    if lv_obj.get(fname) != new_val:
                        lv_obj[fname] = new_val
                        modified = True
                if isinstance(src_lv.get("coinlist"), list) and src_lv["coinlist"]:
                    if lv_obj.get("coinlist") != src_lv["coinlist"]:
                        lv_obj["coinlist"] = src_lv["coinlist"]
                        modified = True
            if name_rule is not None:
                old_name = str(lv_obj.get("name", ""))
                new_name = _resolve_level_rule(name_rule, lvl, old_name)
                if new_name != old_name:
                    lv_obj["name"] = new_name
                    modified = True
            if flavor_rule is not None:
                old_flavor = str(lv_obj.get("flavor") or "")
                new_flavor = _resolve_level_rule(flavor_rule, lvl, old_flavor)
                if new_flavor != old_flavor:
                    lv_obj["flavor"] = new_flavor
                    modified = True
    return modified


def _load_doc(path: Path) -> dict[str, Any] | None:
    try:
        data = read_json(str(path))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _apply_file(
    path: Path,
    mutator: Callable[[dict[str, Any]], bool],
    *,
    snapshot: SnapshotFn | None,
    log: LogFn | None,
    changed_files: list[str],
) -> None:
    if not path.is_file():
        return
    data = _load_doc(path)
    if data is None:
        return
    if not mutator(data):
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
    """Apply a Mod's exclusive pack locale patches into one active Lang dir.

    ``snapshot`` is called with the target game file path before each first
    write so the caller can store it in the shared changes backup index.
    """
    lang_path = Path(lang_dir)
    summary: dict[str, Any] = {"files": 0, "changed_files": []}
    if not lang_path.is_dir():
        return summary
    plan = load_pack_lang_plan(mod_dir, log=log)
    if not _plan_has_entries(plan):
        return summary
    changed: list[str] = []

    if plan["personality"]:
        _apply_file(
            lang_path / "Personalities.json",
            lambda d: _apply_generic_doc(
                d, plan["personality"],
                ("title", "name", "nameWithTitle", "desc"),
                int_keys=True, sync_name_with_title=True,
            ),
            snapshot=snapshot, log=log, changed_files=changed,
        )
    if plan["passive"]:
        _apply_file(
            lang_path / "Passives.json",
            lambda d: _apply_generic_doc(
                d, plan["passive"], ("name", "desc", "summary", "flavor"),
                int_keys=True,
            ),
            snapshot=snapshot, log=log, changed_files=changed,
        )
    if plan["skills"] or plan["skill_names"] or plan["skill_flavors"]:
        skill_files: list[Path] = []
        for pat in ("Skills_personality-*.json", "Skills_Ego_Personality-*.json"):
            skill_files.extend(sorted(lang_path.glob(pat)))
        base = lang_path / "Skills.json"
        if base.is_file():
            skill_files.append(base)
        for path in skill_files:
            _apply_file(
                path,
                lambda d: _apply_skill_doc(d, plan),
                snapshot=snapshot, log=log, changed_files=changed,
            )
    if plan["bubble"]:
        _apply_file(
            lang_path / "BattleSpeechBubbleDlg.json",
            lambda d: _apply_generic_doc(
                d, plan["bubble"], ("desc", "dlg"), int_keys=False
            ),
            snapshot=snapshot, log=log, changed_files=changed,
        )
    if plan["illust_condition"]:
        _apply_file(
            lang_path / "Personality_Get_Condition.json",
            lambda d: _apply_generic_doc(
                d, plan["illust_condition"], ("content",), int_keys=False
            ),
            snapshot=snapshot, log=log, changed_files=changed,
        )
    if plan["voice_dlg"]:
        voice_dir = lang_path / "PersonalityVoiceDlg"
        voice_files = sorted(voice_dir.glob("*.json")) if voice_dir.is_dir() else []
        for path in voice_files:
            _apply_file(
                path,
                lambda d: _apply_generic_doc(
                    d, plan["voice_dlg"], ("desc", "dlg"), int_keys=False
                ),
                snapshot=snapshot, log=log, changed_files=changed,
            )

    summary["files"] = len(changed)
    summary["changed_files"] = changed
    return summary
