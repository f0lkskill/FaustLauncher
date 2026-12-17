"""旧插件导入兼容。"""
import sys
from functions.base.logging_tools import log_format

sys.modules[__name__] = log_format
