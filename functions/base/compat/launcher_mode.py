import sys
from functions.base.startup import launcher_mode

sys.modules[__name__] = launcher_mode
