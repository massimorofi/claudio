#!/usr/bin/env python3
"""Repo-wide check: no two test modules may share a basename.

Why this exists
---------------
The root pytest run (``pytest.ini``) traverses every component's ``tests``
directory in the default ``prepend`` import mode.  Those directories are not
packages, so two test modules with the same basename in different collection
roots are imported under one module name: pytest either aborts with
"import file mismatch" or -- worse, when some early-imported test sets
``PY_IGNORE_IMPORTMISMATCH`` -- silently aliases one file onto the other's
cached module and runs the wrong suite under the right node ids.

This general rule replaces the old hardcoded ``collect_ignore`` list in the
root ``conftest.py`` (which excluded the claudio-core ``test_issue58_*``
clashes one file at a time).  Collection correctness itself is pinned by the
task-1 pytest config (``testpaths``/``--import-mode=importlib`` in
``claudio-backend/pyproject.toml``); this script is the repo-wide guard that
keeps basename clashes from being reintroduced.

Scope
-----
A "test directory" is a ``tests`` directory owned by a pytest collection
root: a directory holding ``pytest.ini``, a ``pyproject.toml`` with
``[tool.pytest.ini_options]``, or a ``tox.ini``/``setup.cfg`` with
``[pytest]``.  Symlinks are resolved to their real path and counted once,
so the root ``tests -> claudio-backend/tests`` link can never masquerade as
a clash.  Trees without a pytest config (fixture payloads such as
``benchmark/fixtures/**``, or source-internal copies such as
``src/claudio/tests``) are not collection roots and are not scanned.

Usage
-----
    python3 claudio-backend/scripts/check_unique_test_basenames.py [ROOT]

``ROOT`` defaults to the repository root (two levels above this script).
Exits 1 and prints every clashing basename when a duplicate is found.
"""
from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from pathlib import Path

_SKIP_DIR_NAMES = frozenset(
    {
        "__pycache__",
        "node_modules",
        "venv",
        "build",
        "dist",
    }
)

_TEST_FILE_GLOBS = ("test_*.py", "*_test.py")


def _is_pytest_config(path: Path) -> bool:
    """True if `path` marks its directory as a pytest collection root."""
    name = path.name
    if name == "pytest.ini":
        return True
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    if name == "pyproject.toml":
        return "[tool.pytest.ini_options]" in text
    if name in ("tox.ini", "setup.cfg"):
        return "[pytest]" in text
    return False


def discover_test_dirs(root: Path) -> list[Path]:
    """Return the resolved ``tests`` directories of every pytest collection
    root under `root`, deduplicated by real path (symlinks count once)."""
    root = Path(root).resolve()
    found: list[Path] = []
    seen: set[Path] = set()

    def walk(directory: Path) -> None:
        try:
            entries = sorted(directory.iterdir())
        except OSError:
            return
        subdirs: list[Path] = []
        has_pytest_config = False
        for entry in entries:
            if entry.is_symlink():
                # Never descend symlinked trees: their real location is
                # walked on its own, and resolving here is what makes the
                # root `tests -> claudio-backend/tests` link count once.
                continue
            if entry.is_dir():
                if entry.name not in _SKIP_DIR_NAMES and not entry.name.startswith("."):
                    subdirs.append(entry)
            elif entry.is_file() and _is_pytest_config(entry):
                has_pytest_config = True
        if has_pytest_config:
            tests_dir = directory / "tests"
            if tests_dir.is_dir():
                real = tests_dir.resolve()
                if real not in seen:
                    seen.add(real)
                    found.append(real)
        for sub in subdirs:
            walk(sub)

    walk(root)
    return found


def find_duplicate_basenames(root: Path) -> dict[str, list[str]]:
    """Map every test-module basename shared by two collection roots to the
    (sorted) list of the ``tests`` directories that contain it."""
    groups: dict[str, set[str]] = defaultdict(set)
    for tests_dir in discover_test_dirs(root):
        for pattern in _TEST_FILE_GLOBS:
            for module in tests_dir.rglob(pattern):
                if "__pycache__" in module.parts:
                    continue
                groups[module.name].add(str(tests_dir))
    return {name: sorted(dirs) for name, dirs in sorted(groups.items()) if len(dirs) > 1}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "root",
        nargs="?",
        default=None,
        help="repository root to scan (default: two levels above this script)",
    )
    args = parser.parse_args(argv)
    root = Path(args.root) if args.root else Path(__file__).resolve().parents[2]

    duplicates = find_duplicate_basenames(root)
    if not duplicates:
        print(f"OK: test module basenames are unique across {root}")
        return 0

    print(
        f"FAIL: {len(duplicates)} test module basename(s) shared across "
        "pytest collection roots:",
        file=sys.stderr,
    )
    for name, dirs in duplicates.items():
        print(f"  {name}", file=sys.stderr)
        for directory in dirs:
            print(f"    - {directory}", file=sys.stderr)
    print(
        "Rename one copy (e.g. with a component suffix) so each test module "
        "basename is unique repo-wide.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
