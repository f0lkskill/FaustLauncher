"""启动器基础设施包。

集中放设置管理、路径解析、日志、主题/配色、Steam 定位与绑定、窗口外观、
游戏启动等被各层复用的公共模块。这里只作为包声明，不主动导入子模块，
避免循环依赖和不必要的启动开销。
"""

import importlib
import importlib.abc
import importlib.util
import sys

# 旧插件仍会通过 functions.base.<模块> 导入；集中在这张表里惰性映射到新路径，
# 不再维护一份份重定向文件，也不提前导入任何模块。
_LEGACY_MODULE_SUBPACKAGES = {
    "animation_utils": "ui",
    "app_initializer": "startup",
    "cheat_offsets": "runtime",
    "color_scheme": "ui",
    "console_log": "logging_tools",
    "custom_notebook": "ui",
    "game_launcher": "game",
    "hang_probe": "game",
    "headless_ui": "startup",
    "il2cpp_api_names": "runtime",
    "il2cpp_exports": "runtime",
    "launcher_mode": "startup",
    "load_mod": "game",
    "log_format": "logging_tools",
    "log_manager": "logging_tools",
    "logger": "logging_tools",
    "mod_force_uninstall": "game",
    "rounded_card": "ui",
    "settings_manager": "config",
    "skin_store": "ui",
    "skin_theme": "ui",
    "sound_utils": "ui",
    "steam_binding": "steam",
    "steam_game_args": "steam",
    "steam_launch_options": "steam",
    "steam_locator": "steam",
    "steam_playtime": "player_core",
    "style_utils": "ui",
    "terminal_banner": "logging_tools",
    "user_api": "player_core",
    "user_player": "player_core",
    "user_system": "player_core",
    "vdf_text": "steam",
    "version_compare": "config",
    "web_config": "config",
    "window_chrome": "ui",
    "window_utils": "ui",
}


class _LegacyModuleLoader(importlib.abc.Loader):
    """把旧模块名解析到对应的新模块对象。"""

    def __init__(self, target: str):
        self.target = target

    def create_module(self, spec):
        return importlib.import_module(self.target)

    def exec_module(self, module):
        pass


class _LegacyModuleFinder(importlib.abc.MetaPathFinder):
    """惰性处理 functions.base.<旧模块名> 的导入，不存在的名字仍正常报错。"""

    prefix = __name__ + "."

    def find_spec(self, fullname, path=None, target=None):
        if not fullname.startswith(self.prefix):
            return None
        short = fullname[len(self.prefix):]
        if "." in short:
            return None
        subpackage = _LEGACY_MODULE_SUBPACKAGES.get(short)
        if not subpackage:
            return None
        module_name = f"{__name__}.{subpackage}.{short}"
        return importlib.util.spec_from_loader(
            fullname, _LegacyModuleLoader(module_name))


if not any(isinstance(finder, _LegacyModuleFinder) for finder in sys.meta_path):
    sys.meta_path.append(_LegacyModuleFinder())
