"""旧插件导入兼容。"""
import sys
from functions.base.steam import steam_launch_options

sys.modules[__name__] = steam_launch_options
