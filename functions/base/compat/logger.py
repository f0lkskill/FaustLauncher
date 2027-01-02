"""旧插件导入兼容。"""
import sys
from functions.base.logging_tools import logger

sys.modules[__name__] = logger
