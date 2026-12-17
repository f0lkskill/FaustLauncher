import sys
from functions.base.startup import app_initializer

sys.modules[__name__] = app_initializer
