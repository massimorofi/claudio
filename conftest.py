"""Root conftest: bootstrap the derived test env and skip orphaned legacy tests."""
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent


def _derived_pythonpath():
    # scripts/derive_test_env.py scans pytest.ini, Makefile, pyproject.toml,
    # tox.ini and setup.cfg for the PYTHONPATH entries the suite needs.
    # Prepend them here so the first pytest invocation works even when the
    # derived environment was not eval'd into the shell beforehand.
    scripts = str(_ROOT / "scripts")
    if scripts not in sys.path:
        sys.path.insert(0, scripts)
    try:
        from derive_test_env import derive

        return derive(_ROOT).get("pythonpath") or ["benchmark"]
    except Exception:
        return ["benchmark"]


for _entry in _derived_pythonpath():
    _path = str((_ROOT / _entry).resolve())
    if _path not in sys.path:
        sys.path.insert(0, _path)

# benchmark/tests/test_probes.py targets the pre-T2 probes API
# (probe_all(which=...), old entry schema) that merge 3da21e6 replaced;
# it can never pass against the current benchmark/probes.py.
# The current API is covered by benchmark/tests/test_capability.py.
# Deleting the stale file is outside this task's writable paths, so it is
# excluded from collection here instead.
#
# The duplicate-basename workaround that used to live here (excluding the
# claudio-core issue-58 copies that clashed with the backend ones) is gone:
# those files were renamed to *_core.py, and basename uniqueness across
# pytest collection roots is now enforced repo-wide by
# claudio-backend/scripts/check_unique_test_basenames.py (guarded by
# claudio-backend/tests/test_unique_test_basenames.py) instead of a
# hardcoded ignore list.  Symlink-safe collection is pinned by the pytest
# config in claudio-backend/pyproject.toml (testpaths + importlib mode).
collect_ignore = [
    "benchmark/tests/test_probes.py",
]
