"""旧插件导入兼容。"""
import sys
from functions.base.player_core import user_system

sys.modules[__name__] = user_system
