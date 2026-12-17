"""Keep optional imports consistent with the Windows portable build."""

import sys

# Overlay upgrades can leave native extensions without NumPy's Python package.
# Make openpyxl take its supported no-NumPy path even with that directory present.
sys.modules["numpy"] = None
