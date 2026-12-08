"""Make ``claudio_tui`` importable when this directory is collected directly.

This conftest only fixes ``sys.path`` — it installs nothing. ``textual`` is
declared in ``requirements-tui.txt`` at the repository root; the UI pilot
tests skip themselves via ``pytest.importorskip("textual")`` when it is not
installed, so the suite passes either way.
"""
from __future__ import annotations

import sys
from pathlib import Path

# claudio-backend/tests/tui/conftest.py -> parents[3] is the worktree root.
# Path.resolve() follows symlinks, so this also works when the suite is
# collected through the root ``tests`` symlink.
_ROOT = Path(__file__).resolve().parents[3]
for _entry in ("src", "claudio-core/src", "claudio-backend/src"):
    _p = _ROOT / _entry
    _s = str(_p)
    if _p.is_dir() and _s not in sys.path:
        sys.path.insert(0, _s)
