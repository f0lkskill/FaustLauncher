"""共享旧配置文件的设置读写适配。

桌面端提交的整批修改会先全部校验，再一次性写入，写入失败时整批回滚。
"""

from __future__ import annotations

import math
from pathlib import Path

from functions.base.config.settings_manager import SettingsManager
from functions.base.steam.steam_locator import resolve_game_dir_ex

# 这些选项只作用于旧的内嵌浏览器界面，桌面端原样保留，不暴露为可修改项。
LEGACY_ONLY = frozenset(
    {
        "bg_gaussian_blur_factor",
        "bg_color",
        "glass_enabled",
        "hw_accel",
        "frame_limit",
        "glass_factor",
        "control_opacity_factor",
        "page_layout",
        "enable_terminal_typing_effect",
        "click_sound",
        "welcome_sound",
    }
)

# 角色相关设置统一展示在桌面端的“外观”页。
CHARACTER_FIELDS = {
    "char_enabled",
    "char_appear_interval",
    "char_speech_interval",
    "char_stay_interval",
}

PAGES = ("通用", "启动", "美化", "云端")
TYPES = {"boolean", "integer", "float", "string", "combobox", "range2"}


def game_folder(value: str) -> str:
    """校验并规范化用户选择的游戏目录。"""
    if not isinstance(value, str) or not value.strip().strip('"').strip():
        raise ValueError("请先选择游戏安装目录。")

    folder, error = resolve_game_dir_ex(str(Path(value.strip().strip('"')).absolute()))
    if not folder:
        raise ValueError(
            {
                "not_dir": "找不到该目录，请检查路径或磁盘连接。",
                "ambiguous": "找到多份游戏，请直接选择要使用的安装目录。",
            }.get(error, "未找到 LimbusCompany.exe，请选择它所在的目录。")
        )
    return folder


def _validate(key: str, value, field: dict):
    """按设置项声明校验单个值，返回规范化后的结果。"""
    kind = field["type"]
    label = field.get("name") or key

    if key == "game_path":
        return game_folder(value)

    if kind == "boolean" and type(value) is bool:
        return value

    if (
        kind == "string"
        and isinstance(value, str)
        and len(value) <= 4096
        and "\0" not in value
    ):
        return value

    if (
        kind == "combobox"
        and type(value) is int
        and 0 <= value < len(field.get("options", []))
    ):
        return value

    if kind == "range2" and isinstance(value, list) and len(value) == 2:
        if (
            all(type(n) is int for n in value)
            and field["min"] <= value[0] <= value[1] <= field["max"]
        ):
            return list(value)

    if kind in {"float", "integer"} and type(value) in {int, float}:
        if kind == "integer" and type(value) is not int:
            raise ValueError(f"{label} 需要整数。")
        if (
            math.isfinite(value)
            and field.get("min", -math.inf) <= value <= field.get("max", math.inf)
        ):
            return value

    raise ValueError(f"{label} 的值无效，请检查类型或取值范围。")


class Preferences:
    """桌面设置模型：字段筛选、校验与整批提交。"""

    def __init__(self, manager: SettingsManager):
        self.manager = manager

    def fields(self) -> dict:
        """返回桌面端允许展示和修改的设置项。"""
        return {
            key: field
            for key, field in self.manager.get_all_settings().items()
            if isinstance(field, dict)
            and key not in LEGACY_ONLY
            and field.get("type") in TYPES
            and (field.get("page") in PAGES or key in CHARACTER_FIELDS)
        }

    def schema(self) -> list:
        """把内部设置定义转换成前端渲染用的列表。"""
        result = []
        for key, field in self.fields().items():
            row = {
                "key": key,
                "page": "外观" if key in CHARACTER_FIELDS else field["page"],
                "value": field.get("value", field.get("default")),
            }
            for name in (
                "type",
                "name",
                "description",
                "options",
                "min",
                "max",
                "step",
                "default",
            ):
                if name in field:
                    row[name] = field[name]
            result.append(row)
        return result

    def commit(self, changes: dict):
        """校验并整批保存设置，返回实际写入的键值映射。"""
        if not isinstance(changes, dict) or not changes:
            raise ValueError("没有可保存的设置。")

        fields = self.fields()
        if changes.keys() - fields.keys():
            raise ValueError("该选项不可修改，请刷新设置。")

        validated = {key: _validate(key, value, fields[key]) for key, value in changes.items()}
        if not self.manager.commit_changes(validated):
            raise OSError("未能保存设置，已撤销更改。请检查文件权限和剩余空间。")
        return validated

    def game(self) -> dict:
        """汇总当前游戏路径、是否就绪及汉化安装状态。"""
        from functions.web_update.translation_source import (
            get_translate_source_name,
            get_translation_dir_name,
        )

        configured = str(self.manager.get_setting("game_path") or "")
        picked = resolve_game_dir_ex(configured)[0]
        label = "待设置路径"
        if picked:
            folder = (
                Path(picked)
                / "LimbusCompany_Data"
                / "lang"
                / get_translation_dir_name()
            )
            try:
                installed = folder.is_dir() and any(
                    not path.name.startswith(".") for path in folder.iterdir()
                )
                label = "已安装" if installed else "未安装"
            except OSError:
                label = "无法读取"

        return {
            "path": picked or configured,
            "ready": bool(picked),
            "translation": label,
            "source": get_translate_source_name(),
        }


def desktop_options() -> dict:
    """读取桌面端外观开关，缺省值保持浅色、正常动效和视差开启。"""
    from functions.base.player_core.user_status import get_section

    options = get_section("native_ui", {})
    options = options if isinstance(options, dict) else {}
    defaults = {
        "light": False,
        "reduce_motion": False,
        "parallax": True,
    }
    return {
        key: options.get(key, default) is True
        for key, default in defaults.items()
    }


def save_options(changes: dict):
    """校验并保存桌面端外观开关。"""
    from functions.base.player_core.user_status import set_section

    current = desktop_options()
    if (
        not isinstance(changes, dict)
        or not changes
        or not changes.keys() <= current.keys()
        or not all(type(value) is bool for value in changes.values())
    ):
        raise ValueError("无效的界面偏好。")

    current.update(changes)
    if not set_section("native_ui", current):
        raise OSError("界面偏好保存失败。")
    return current
