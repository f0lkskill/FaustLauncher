"""旧插件导入兼容。"""
import sys
from functions.base.logging_tools import log_manager

sys.modules[__name__] = log_manager
