"""旧插件导入兼容。"""
import sys
from functions.base.ui import window_chrome

sys.modules[__name__] = window_chrome
