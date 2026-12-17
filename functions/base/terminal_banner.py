"""旧插件导入兼容。"""
import sys
from functions.base.logging_tools import terminal_banner

sys.modules[__name__] = terminal_banner
