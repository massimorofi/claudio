"""Repo-wide guard: test module basenames must be unique across collection roots.

The root pytest run traverses every component's ``tests`` directory in the
default ``prepend`` import mode, where two same-basename test modules in
different (non-package) directories collide on one module name and break
collection ("import file mismatch") or silently alias one file onto the
other's cached module.  This used to be patched per-file with a hardcoded
``collect_ignore`` list in the root ``conftest.py``; this suite replaces it
with the general rule, enforced by
``claudio-backend/scripts/check_unique_test_basenames.py``:

* every test module basename is unique across the repo's pytest collection
  roots (the ``tests`` directories of directories holding a pytest config),
* the root ``tests -> claudio-backend/tests`` symlink is resolved and
  counted once, so symlinked collection paths cannot masquerade as a clash
  (collection determinism itself is pinned by the task-1 config in
  ``claudio-backend/pyproject.toml``),
* the root ``conftest.py`` no longer carries the duplicate-basename
  ``collect_ignore`` workaround.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT_PATH = _REPO_ROOT / "claudio-backend" / "scripts" / "check_unique_test_basenames.py"


def _load_checker():
    spec = importlib.util.spec_from_file_location(
        "check_unique_test_basenames", _SCRIPT_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


checker = _load_checker()


def _make_component(root: Path, name: str, config: str, *test_files: str) -> Path:
    comp = root / name
    comp.mkdir(parents=True)
    if config.endswith(".ini"):
        (comp / config).write_text("[pytest]\n")
    else:
        (comp / config).write_text("[tool.pytest.ini_options]\n")
    tests = comp / "tests"
    tests.mkdir()
    for test_file in test_files:
        (tests / test_file).write_text("def test_ok():\n    assert True\n")
    return tests


def test_current_tree_has_unique_test_basenames():
    """The acceptance gate: the repo as it stands passes the uniqueness rule."""
    duplicates = checker.find_duplicate_basenames(_REPO_ROOT)
    assert not duplicates, "test module basenames shared across collection roots:\n" + "\n".join(
        f"  {name}: {dirs}" for name, dirs in duplicates.items()
    )


def test_collection_roots_are_discovered_and_symlink_deduplicated():
    """Backend and core tests dirs are in scope; the root ``tests`` symlink
    resolves to the backend dir and must not be counted a second time."""
    test_dirs = checker.discover_test_dirs(_REPO_ROOT)
    rel = sorted(str(p.relative_to(_REPO_ROOT)) for p in test_dirs)
    assert "claudio-backend/tests" in rel
    assert "claudio-core/tests" in rel
    # realpath dedup: the symlinked root `tests` appears exactly once, as
    # the resolved backend path.
    assert len(test_dirs) == len(set(test_dirs))
    assert rel.count("claudio-backend/tests") == 1


def test_fails_deterministically_on_injected_duplicate(tmp_path):
    """Two test files given the same basename across collection roots are
    reported, and the lint entry point exits non-zero."""
    _make_component(tmp_path, "comp-a", "pytest.ini", "test_shared.py", "test_only_a.py")
    _make_component(tmp_path, "comp-b", "pyproject.toml", "test_shared.py")

    duplicates = checker.find_duplicate_basenames(tmp_path)
    assert list(duplicates) == ["test_shared.py"]
    assert [Path(d).name for d in duplicates["test_shared.py"]] == ["tests", "tests"]
    assert {str(Path(d).parent.name) for d in duplicates["test_shared.py"]} == {
        "comp-a",
        "comp-b",
    }

    assert checker.main([str(tmp_path)]) == 1


def test_clean_tree_and_symlink_pass(tmp_path):
    """A tree with unique basenames passes, and a root ``tests`` symlink onto
    a real tests dir is not a false duplicate."""
    tests = _make_component(tmp_path, "comp", "pyproject.toml", "test_one.py", "test_two.py")
    (tmp_path / "pytest.ini").write_text("[pytest]\n")
    (tmp_path / "tests").symlink_to(tests)

    assert checker.find_duplicate_basenames(tmp_path) == {}
    assert checker.main([str(tmp_path)]) == 0


def test_root_conftest_no_longer_carries_basename_collect_ignore_workaround():
    """The ad-hoc claudio-core ``test_issue58_*`` collect_ignore entries are
    gone; collection correctness comes from the task-1 pytest config."""
    conftest_text = (_REPO_ROOT / "conftest.py").read_text(encoding="utf-8")
    assert "test_issue58" not in conftest_text
    assert "claudio-core/tests" not in conftest_text
