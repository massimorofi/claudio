"""Make the gateway test suite importable from a bare environment.

The Clams evidence gate (and any CI run) may invoke pytest from the repo
root, where rootdir resolves to the monorepo: the pyproject ``pythonpath``
does not apply and ``claudio_gateway`` is not pip-installed, so collection
dies with ``ModuleNotFoundError: No module named 'claudio_gateway'``.

Computing the source tree from ``__file__`` makes collection work
regardless of cwd, rootdir or PYTHONPATH, mirroring
``claudio-backend/tests/conftest.py``.
"""
from __future__ import annotations

import sys
from pathlib import Path

_GATEWAY = Path(__file__).resolve().parents[1]   # .../claudio-gateway
_src = str(_GATEWAY / "src")
if (_GATEWAY / "src").is_dir() and _src not in sys.path:
    sys.path.insert(0, _src)
