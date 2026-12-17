"""旧插件导入兼容。"""
import sys
from functions.base.steam import vdf_text

sys.modules[__name__] = vdf_text
