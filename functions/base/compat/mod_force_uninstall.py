import sys
from functions.base.game import mod_force_uninstall

sys.modules[__name__] = mod_force_uninstall
