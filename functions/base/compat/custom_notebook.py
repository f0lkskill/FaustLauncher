"""旧插件导入兼容。"""
import sys
from functions.base.ui import custom_notebook

sys.modules[__name__] = custom_notebook
