"""Collection determinism guard for the ``tests`` symlink.

The repository root carries a ``tests -> claudio-backend/tests`` symlink. If
collection ever traverses both the symlink and the real directory, every test
file is collected twice under two different paths (the classic "collected
twice" / import-mismatch failure), and same-basename modules from sibling
packages can shadow each other through ``sys.path`` insertion.

The backend pytest config pins this down:

* ``testpaths = ["tests"]`` keeps a bare ``pytest`` run on the real directory,
* ``norecursedirs`` guards recursion if the invocation args ever widen,
* ``--import-mode=importlib`` imports each module by resolved path so
  same-basename test modules cannot shadow each other.

These tests run collection **in-process** (the pytest API, ``pytest.main``)
with the symlink present and assert every test file is collected exactly once.
They fail if a duplicate-collection regression is reintroduced (e.g. a symlink
added inside ``tests``, or ``testpaths``/``--import-mode`` dropped).
"""
from __future__ import annotations

import tomllib
from collections import defaultdict
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
TESTS_DIR = BACKEND / "tests"
PYPROJECT = BACKEND / "pyproject.toml"
REPO_ROOT = BACKEND.parent


def _ini_options() -> dict:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["tool"]["pytest"]["ini_options"]


def _test_files_with_items() -> set[Path]:
    """Resolved paths of on-disk test modules that define at least one test."""
    out: set[Path] = set()
    for path in TESTS_DIR.rglob("test_*.py"):
        text = path.read_text(encoding="utf-8", errors="replace")
        if any(
            line.lstrip().startswith(("def test_", "async def test_"))
            for line in text.splitlines()
        ):
            out.add(path.resolve())
    return out


class _Collector:
    """Captures collected items and collection errors of an in-process run."""

    def __init__(self) -> None:
        self.items: list = []
        self.errors: list = []

    def pytest_collection_modifyitems(self, items):
        self.items.extend(items)

    def pytest_collectreport(self, report):
        if report.failed:
            self.errors.append(report)


def _collect(*extra_args: str) -> tuple[int, _Collector]:
    """Run ``pytest --collect-only`` in-process against the backend config."""
    collector = _Collector()
    args = [
        "-c", str(PYPROJECT),
        "--rootdir", str(BACKEND),
        "-p", "no:cacheprovider",
        "--collect-only", "-q", "--capture=no",
        *extra_args,
    ]
    code = pytest.main(args, plugins=[collector])
    return int(code), collector


def _assert_collected_exactly_once(collector: _Collector) -> None:
    """Each real test file must appear under exactly one collection path."""
    paths = [item.path for item in collector.items]
    assert paths, "in-process collection produced no items"

    by_resolved: dict[Path, set[Path]] = defaultdict(set)
    for path in paths:
        by_resolved[path.resolve()].add(path)

    duplicated = {r: sorted(map(str, ps)) for r, ps in by_resolved.items() if len(ps) > 1}
    assert not duplicated, (
        "test files collected twice under different paths (duplicate "
        f"collection via a symlink?): {duplicated}"
    )

    expected = _test_files_with_items()
    assert set(by_resolved) == expected, (
        "collected file set != unique test files on disk; "
        f"missing={sorted(map(str, expected - set(by_resolved)))} "
        f"unexpected={sorted(map(str, set(by_resolved) - expected))}"
    )
    # No module is collected twice: every collected item's file maps to a
    # single collection path (checked above) and each file's items are unique.
    per_file: dict[Path, list[str]] = defaultdict(list)
    for item in collector.items:
        per_file[item.path.resolve()].append(item.name)
    assert all(len(names) == len(set(names)) for names in per_file.values())


def test_pytest_config_pins_collection():
    """The config must keep testpaths, importlib mode and the recursion guard."""
    ini = _ini_options()
    assert ini.get("testpaths") == ["tests"], (
        "testpaths must pin collection to the real tests dir so the root "
        "`tests` symlink cannot cause double collection"
    )
    assert "--import-mode=importlib" in ini.get("addopts", []), (
        "importlib import mode is what stops same-basename test modules "
        "from shadowing each other"
    )
    assert "norecursedirs" in ini, "norecursedirs must guard directory recursion"


def test_repo_root_tests_symlink_is_present():
    """Document the scenario: the root `tests` symlink points at this dir."""
    link = REPO_ROOT / "tests"
    assert link.is_symlink(), f"expected {link} to be a symlink"
    assert link.resolve() == TESTS_DIR.resolve()


def test_collection_is_deterministic(monkeypatch, capsys):
    """A bare backend run (testpaths) collects every test file exactly once."""
    monkeypatch.chdir(BACKEND)
    code, collector = _collect()
    out = capsys.readouterr().out
    assert code == 0, f"in-process collection exited {code}: {collector.errors}"
    assert not collector.errors, f"collection errors: {collector.errors}"
    assert "collected twice" not in out.lower()
    _assert_collected_exactly_once(collector)


def test_collection_through_tests_symlink_is_deterministic(monkeypatch, tmp_path, capsys):
    """Collecting *through* a `tests` symlink still yields each file once."""
    sim = tmp_path / "sim"
    sim.mkdir()
    sim_link = sim / "tests"
    sim_link.symlink_to(TESTS_DIR)

    monkeypatch.chdir(BACKEND)
    code, collector = _collect(str(sim_link))
    out = capsys.readouterr().out
    assert code == 0, f"in-process collection exited {code}: {collector.errors}"
    assert not collector.errors, f"collection errors: {collector.errors}"
    assert "collected twice" not in out.lower()
    _assert_collected_exactly_once(collector)
