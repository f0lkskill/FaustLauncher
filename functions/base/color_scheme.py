"""旧插件导入兼容。"""
import sys
from functions.base.ui import color_scheme

sys.modules[__name__] = color_scheme
