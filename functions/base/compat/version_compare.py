import sys
from functions.base.config import version_compare

sys.modules[__name__] = version_compare
