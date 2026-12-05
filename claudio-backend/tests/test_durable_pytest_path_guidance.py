"""Guard the durable-fix guidance committed in docs/.

The rule: when a ``PYTHONPATH=<dir>`` prefix is what makes pytest collect the
tests, the agent must additionally propose a durable fix (the pytest
``pythonpath`` ini option or an editable install). This test locates that
guidance file and asserts the rule keywords survive, so the guidance cannot
silently regress.

Run:  pytest tests/test_durable_pytest_path_guidance.py -q
"""
from __future__ import annotations

from pathlib import Path

GUIDANCE_NAME = "agent-test-collection-guidance.md"

KEYWORDS = ("durable fix", "pythonpath", "editable install")


def _ancestor_dirs() -> list[Path]:
    """Ancestor dirs of the test file, via both the symlinked and real paths.

    ``tests`` is a symlink into ``claudio-backend/tests`` while ``docs/`` lives
    at the workspace root, so the unresolved path must also be considered.
    """
    dirs: list[Path] = []
    for base in (Path(__file__).parent, Path(__file__).resolve().parent):
        for ancestor in (base, *base.parents):
            if ancestor not in dirs:
                dirs.append(ancestor)
    return dirs


def _locate_guidance_file() -> Path:
    """Find the updated guidance file, tolerating a rename under docs/."""
    for ancestor in _ancestor_dirs():
        expected = ancestor / "docs" / GUIDANCE_NAME
        if expected.is_file():
            return expected
    for ancestor in _ancestor_dirs():
        docs = ancestor / "docs"
        if not docs.is_dir():
            continue
        for path in sorted(docs.glob("*.md")):
            if all(keyword in path.read_text(encoding="utf-8").lower() for keyword in KEYWORDS):
                return path
    raise AssertionError("no guidance file with the durable-fix rule keywords found under any docs/ directory")


def test_guidance_file_exists():
    guidance = _locate_guidance_file()
    assert guidance.is_file()


def test_guidance_contains_durable_fix_rule_keywords():
    content = _locate_guidance_file().read_text(encoding="utf-8").lower()
    missing = [keyword for keyword in KEYWORDS if keyword not in content]
    assert not missing, f"guidance file is missing durable-fix rule keywords: {missing}"
