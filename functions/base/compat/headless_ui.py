import sys
from functions.base.startup import headless_ui

sys.modules[__name__] = headless_ui
