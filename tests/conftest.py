"""Test bootstrap.

The library is vendored at `custom_components/pseg_mymeter/pymymeter/`.
Its own tests import it as the top-level package `pymymeter` (all of its
internal imports are relative, so it works standalone) — that keeps the
library suite free of any Home Assistant dependency. The integration
itself imports the same code as `from .pymymeter import ...`.
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
INTEGRATION_ROOT = REPO_ROOT / "custom_components" / "pseg_mymeter"

for path in (str(REPO_ROOT), str(INTEGRATION_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)
