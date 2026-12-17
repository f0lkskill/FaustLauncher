"""旧插件导入兼容。"""
import sys
from functions.base.ui import animation_utils

sys.modules[__name__] = animation_utils
