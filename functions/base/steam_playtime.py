"""旧插件导入兼容。"""
import sys
from functions.base.player_core import steam_playtime

sys.modules[__name__] = steam_playtime
