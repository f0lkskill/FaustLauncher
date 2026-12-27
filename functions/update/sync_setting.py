"""更新前把当前用户设置同步到新版本包。

``version_info`` 永远使用新包自带的值，避免旧版本号被写回新包，导致更新成功后
启动器仍然认为自己是旧版本。新链路由调用方显式传入当前配置和新包配置路径，
旧调用方式（无参数）仍然兼容原来的相对路径。
"""

import os

from functions.base.common.json_io import read_json, write_json

CURRENT_CONFIG_FILE = "config/settings.json"
TARGET_CONFIG_FILE = "cache/new_version/FaustLauncher/config/settings.json"
BLACK_KEYS = ("version_info",)


def sync_settings(current_config=None, target_config=None, *,
                  install_root=None, new_dir=None):
    """把当前配置中的用户项同步到新包配置；成功返回 True，目标异常返回 False。"""
    if current_config is None:
        base = os.path.abspath(install_root) if install_root else os.getcwd()
        current_config = os.path.join(base, "config", "settings.json")
    if target_config is None:
        if new_dir:
            target_config = os.path.join(
                os.path.abspath(new_dir), "config", "settings.json")
        else:
            base = os.path.abspath(install_root) if install_root else os.getcwd()
            target_config = os.path.join(base, TARGET_CONFIG_FILE)

    current_config = os.path.abspath(current_config)
    target_config = os.path.abspath(target_config)

    if not os.path.exists(current_config):
        print(f"跳过设置同步：源文件不存在 {current_config}")
        return True
    if not os.path.exists(target_config):
        print(f"设置同步失败：目标文件不存在 {target_config}")
        return False

    try:
        source_data = read_json(current_config)
        target_data = read_json(target_config)
    except Exception as exc:
        print(f"设置同步失败：读取配置异常 {type(exc).__name__}: {exc}")
        return False
    if not isinstance(source_data, dict) or not isinstance(target_data, dict):
        print("设置同步失败：配置文件顶层不是对象")
        return False

    for key, value in source_data.items():
        if key in BLACK_KEYS:
            continue
        if key not in target_data:
            continue
        try:
            target_data[key]["value"] = value["value"]
        except (KeyError, TypeError):
            # 新版本里非 value/value 结构的设置项保持新包默认值。
            continue

    try:
        write_json(target_config, target_data, indent=4)
    except Exception as exc:
        print(f"设置同步失败：写入新包配置异常 {type(exc).__name__}: {exc}")
        return False
    return True
