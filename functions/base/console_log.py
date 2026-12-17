"""旧插件导入兼容。"""
import sys
from functions.base.logging_tools import console_log

sys.modules[__name__] = console_log
