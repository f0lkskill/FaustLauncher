"""旧插件导入兼容。"""
import sys
from functions.base.steam import steam_binding

sys.modules[__name__] = steam_binding
