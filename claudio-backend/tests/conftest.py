"""Make the backend test suite importable from a bare environment.

The Clams evidence gate (and any CI run) may invoke pytest in a container
where neither ``claudio_backend`` nor ``claudio_core`` is pip-installed.
Many test modules import both at module level, so collection dies with
``ModuleNotFoundError: No module named 'claudio_core'`` (27 collection
errors, live finding claudio#58 T2 gate). The pyproject ``pythonpath``
only covers ``src`` and only when rootdir resolves to claudio-backend.

Computing both source trees from ``__file__`` makes collection work
regardless of cwd, rootdir or PYTHONPATH.
"""
from __future__ import annotations

import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parents[1]   # .../claudio-backend
for _p in (_BACKEND / "src", _BACKEND.parent / "claudio-core" / "src"):
    _s = str(_p)
    if _p.is_dir() and _s not in sys.path:
        sys.path.insert(0, _s)


# --- async test guard ---------------------------------------------------------
# ``async_test_guard`` turns "an async test was collected but never executed"
# (pytest-asyncio missing, or an asyncio-marked test skipped/xfailed) into a
# non-zero session exit. Importing its hook functions here activates it for the
# whole backend suite; the module stays standalone, so
# ``pytest -p async_test_guard <path>`` also works on its own.
#
# The hooks are imported rather than declared through ``pytest_plugins`` because
# pytest 9 rejects ``pytest_plugins`` in a conftest that is not loaded as the
# top-level (initial) one — which happens whenever the suite is invoked from the
# repository root instead of from ``claudio-backend``. Importing works either way.
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from async_test_guard import (  # noqa: E402
    pytest_collection_modifyitems,
    pytest_runtest_logreport,
    pytest_sessionfinish,
    pytest_sessionstart,
)
