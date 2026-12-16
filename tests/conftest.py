"""Shared test setup."""

import os
import sys

# Qt widgets are tested without a display server; on Windows the real platform is used
# so that window styles, hot keys and capture exclusion can be exercised.
if sys.platform != "win32":
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
