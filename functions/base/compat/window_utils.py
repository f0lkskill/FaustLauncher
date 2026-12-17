"""旧插件导入兼容。"""
import sys
from functions.base.ui import window_utils

sys.modules[__name__] = window_utils
