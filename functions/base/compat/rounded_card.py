"""旧插件导入兼容。"""
import sys
from functions.base.ui import rounded_card

sys.modules[__name__] = rounded_card
