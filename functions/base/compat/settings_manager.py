import sys
from functions.base.config import settings_manager

sys.modules[__name__] = settings_manager
