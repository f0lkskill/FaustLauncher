import sys
from functions.base.game import load_mod

sys.modules[__name__] = load_mod
