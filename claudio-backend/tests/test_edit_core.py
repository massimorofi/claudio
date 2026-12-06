"""Unit tests for the surgical file edit core (claudio.surgical_edit).

All tests run against temporary files; nothing outside ``tmp_path`` is
touched. Covers: successful single replacement, zero-match error,
multiple-match error, dry-run leaving the file unchanged and
expected-count replacement of every occurrence.
"""

import sys
from pathlib import Path

import pytest

# Tests live under claudio-backend/tests (exposed at the repo root via the
# ``tests`` symlink); the package under test is the root-level ``src/claudio``.
SRC = Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio.surgical_edit import (  # noqa: E402
    EditResult,
    MultipleMatchesError,
    SurgicalEditError,
    ZeroMatchError,
    surgical_edit,
)

ORIGINAL = "alpha\nbeta\ngamma\n"


def _make(tmp_path, content=ORIGINAL, name="target.txt"):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return path


def test_edit_core_single_replacement(tmp_path):
    path = _make(tmp_path)

    result = surgical_edit(path, "beta", "BETA")

    assert isinstance(result, EditResult)
    assert result.changed is True
    assert result.dry_run is False
    assert result.occurrences == 1
    assert path.read_text(encoding="utf-8") == "alpha\nBETA\ngamma\n"
    # unified-diff preview reflects the applied change
    assert "-beta" in result.diff
    assert "+BETA" in result.diff
    assert result.diff.startswith("---")


def test_edit_core_zero_match_error(tmp_path):
    path = _make(tmp_path)

    with pytest.raises(ZeroMatchError) as excinfo:
        surgical_edit(path, "delta", "DELTA")

    assert isinstance(excinfo.value, SurgicalEditError)
    assert excinfo.value.occurrences == 0
    # file untouched on failure
    assert path.read_text(encoding="utf-8") == ORIGINAL


def test_edit_core_multiple_match_error(tmp_path):
    path = _make(tmp_path, content="dup\ndup\ndup\n")

    with pytest.raises(MultipleMatchesError) as excinfo:
        surgical_edit(path, "dup", "DUP")

    assert isinstance(excinfo.value, SurgicalEditError)
    assert not isinstance(excinfo.value, ZeroMatchError)
    assert excinfo.value.occurrences == 3
    # ambiguous edit is never applied
    assert path.read_text(encoding="utf-8") == "dup\ndup\ndup\n"


def test_edit_core_dry_run_leaves_file_unchanged(tmp_path):
    path = _make(tmp_path)
    before = path.read_bytes()

    result = surgical_edit(path, "beta", "BETA", dry_run=True)

    assert result.changed is False
    assert result.dry_run is True
    assert path.read_bytes() == before
    # the preview is still produced without touching the file
    assert "-beta" in result.diff
    assert "+BETA" in result.diff


def test_edit_core_expected_count_replacement(tmp_path):
    path = _make(tmp_path, content="dup\nkeep\ndup\n")

    result = surgical_edit(path, "dup", "DUP", expected_count=2)

    assert result.changed is True
    assert result.occurrences == 2
    assert result.expected_count == 2
    assert path.read_text(encoding="utf-8") == "DUP\nkeep\nDUP\n"


def test_edit_core_expected_count_too_high_raises(tmp_path):
    path = _make(tmp_path, content="dup\nkeep\ndup\n")

    with pytest.raises(SurgicalEditError):
        surgical_edit(path, "dup", "DUP", expected_count=5)

    assert path.read_text(encoding="utf-8") == "dup\nkeep\ndup\n"


def test_edit_core_atomic_write_preserves_mode(tmp_path):
    path = _make(tmp_path)
    path.chmod(0o640)

    surgical_edit(path, "beta", "BETA")

    assert path.stat().st_mode & 0o777 == 0o640
    assert path.read_text(encoding="utf-8") == "alpha\nBETA\ngamma\n"
    # no leftover temp files in the directory
    assert [p.name for p in tmp_path.iterdir()] == ["target.txt"]
