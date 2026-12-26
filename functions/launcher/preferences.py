"""共享旧配置文件。桌面请求在修改任何值之前先校验整批变更。"""

from __future__ import annotations

import math
from pathlib import Path

from functions.base.config.settings_manager import SettingsManager
from functions.base.steam.steam_locator import resolve_game_dir_ex

# These affect embedded browser widgets only. Keep them intact on disk.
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
CHARACTER_FIELDS = {
    "char_enabled",
    "char_appear_interval",
    "char_speech_interval",
    "char_stay_interval",
}
PAGES = ("通用", "启动", "美化", "云端")
TYPES = {"boolean", "integer", "float", "string", "combobox", "range2"}


def game_folder(value: str) -> str:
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
    kind = field["type"]
    label = field.get("name") or key
    if key == "game_path":
        return game_folder(value)
    if kind == "boolean" and type(value) is bool:
        return value
    if kind == "string" and isinstance(value, str) and len(value) <= 4096 and "\0" not in value:
        return value
    if kind == "combobox" and type(value) is int and 0 <= value < len(field.get("options", [])):
        return value
    if kind == "range2" and isinstance(value, list) and len(value) == 2:
        if all(type(n) is int for n in value) and field["min"] <= value[0] <= value[1] <= field["max"]:
            return list(value)
    if kind in {"float", "integer"} and type(value) in {int, float}:
        if kind == "integer" and type(value) is not int:
            raise ValueError(f"{label} 需要整数。")
        if math.isfinite(value) and field.get("min", -math.inf) <= value <= field.get("max", math.inf):
            return value
    raise ValueError(f"{label} 的值无效，请检查类型或取值范围。")


class Preferences:
    def __init__(self, manager: SettingsManager):
        self.manager = manager

    def fields(self) -> dict:
        return {
            key: field
            for key, field in self.manager.get_all_settings().items()
            if isinstance(field, dict)
            and key not in LEGACY_ONLY
            and field.get("type") in TYPES
            and (field.get("page") in PAGES or key in CHARACTER_FIELDS)
        }

    def schema(self) -> list:
        return [
            {
                "key": key,
                "page": "外观" if key in CHARACTER_FIELDS else field["page"],
                "value": field.get("value", field.get("default")),
                **{
                    k: field[k]
                    for k in (
                        "type",
                        "name",
                        "description",
                        "options",
                        "min",
                        "max",
                        "step",
                        "default",
                    )
                    if k in field
                },
            }
            for key, field in self.fields().items()
        ]

    def commit(self, changes: dict):
        if not isinstance(changes, dict) or not changes:
            raise ValueError("没有可保存的设置。")
        fields = self.fields()
        if changes.keys() - fields.keys():
            raise ValueError("该选项不可修改，请刷新设置。")
        validated = {k: _validate(k, v, fields[k]) for k, v in changes.items()}
        if not self.manager.commit_changes(validated):
            raise OSError("未能保存设置，已撤销更改。请检查文件权限和剩余空间。")
        return validated

    def game(self) -> dict:
        from functions.web_update.translation_source import (
            get_translate_source_name,
            get_translation_dir_name,
        )

        configured = str(self.manager.get_setting("game_path") or "")
        picked = resolve_game_dir_ex(configured)[0]
        label = "待设置路径"
        if picked:
            folder = Path(picked) / "LimbusCompany_Data" / "lang" / get_translation_dir_name()
            try:
                installed = folder.is_dir() and any(
                    not p.name.startswith(".") for p in folder.iterdir()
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
    from functions.base.player_core.user_status import get_section

    options = get_section("native_ui", {})
    options = options if isinstance(options, dict) else {}
    defaults = {"light": False, "reduce_motion": False, "parallax": True}
    return {key: options.get(key, default) is True for key, default in defaults.items()}


def save_options(changes: dict):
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
