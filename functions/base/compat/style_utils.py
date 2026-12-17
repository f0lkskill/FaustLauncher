"""旧插件导入兼容。"""
import sys
from functions.base.ui import style_utils

sys.modules[__name__] = style_utils
