"""旧插件导入兼容。"""
import sys
from functions.base.steam import steam_game_args

sys.modules[__name__] = steam_game_args
