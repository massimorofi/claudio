"""First-class surgical file edit with diff preview and atomic writes.

This module provides a single entrypoint, :func:`surgical_edit`, that
replaces occurrences of ``old_string`` with ``new_string`` inside a file
only when the number of occurrences matches the caller's expectation
(exactly once by default, or ``expected_count`` when specified).

Guarantees
----------

* **Exact-count matching** — the edit is applied only when the occurrence
  count equals ``expected_count``; otherwise a distinct typed error is
  raised and the file is left untouched:

  - :class:`ZeroMatchError` — ``old_string`` does not occur at all;
  - :class:`MultipleMatchesError` — ``old_string`` occurs more often than
    expected (ambiguous edit);
  - :class:`CountMismatchError` — fewer occurrences than expected (but at
    least one).

* **Unified-diff preview** — every result carries a unified diff of the
  change (``EditResult.diff``), whether or not the file was written.
* **Dry run** — with ``dry_run=True`` nothing is written; the diff preview
  is still produced and ``EditResult.changed`` is ``False``.
* **Atomic write** — the new content is written to a temporary file in the
  same directory (flushed and fsynced) and moved into place with
  ``os.replace``, so readers never observe a partially written file. The
  original file mode is preserved.

Example
-------

::

    from claudio.surgical_edit import surgical_edit

    result = surgical_edit("src/app.py", "print('old')", "print('new')")
    print(result.diff)
"""

from __future__ import annotations

import difflib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Union

__all__ = [
    "surgical_edit",
    "SurgicalEditError",
    "ZeroMatchError",
    "MultipleMatchesError",
    "CountMismatchError",
    "EditResult",
]


class SurgicalEditError(Exception):
    """Base class for every surgical-edit failure; the file is unchanged."""

    def __init__(self, path: str, old_string: str, occurrences: int, message: str):
        super().__init__(message)
        self.path = path
        self.old_string = old_string
        self.occurrences = occurrences


class ZeroMatchError(SurgicalEditError):
    """``old_string`` was not found in the file."""

    def __init__(self, path: str, old_string: str):
        super().__init__(
            path,
            old_string,
            0,
            f"old_string not found in {path!r} (0 occurrences); no edit applied",
        )


class MultipleMatchesError(SurgicalEditError):
    """``old_string`` occurs more often than the expected count."""

    def __init__(self, path: str, old_string: str, occurrences: int, expected_count: int):
        super().__init__(
            path,
            old_string,
            occurrences,
            f"old_string occurs {occurrences} times in {path!r}, expected "
            f"{expected_count}; edit is ambiguous and was not applied",
        )


class CountMismatchError(SurgicalEditError):
    """``old_string`` occurs fewer times than expected (but at least once)."""

    def __init__(self, path: str, old_string: str, occurrences: int, expected_count: int):
        super().__init__(
            path,
            old_string,
            occurrences,
            f"old_string occurs {occurrences} times in {path!r}, expected "
            f"{expected_count}; no edit applied",
        )


@dataclass(frozen=True)
class EditResult:
    """Outcome of a :func:`surgical_edit` call."""

    path: str
    occurrences: int
    expected_count: int
    dry_run: bool
    changed: bool
    diff: str


def _unified_diff(original: str, updated: str, path: str) -> str:
    lines = difflib.unified_diff(
        original.splitlines(keepends=True),
        updated.splitlines(keepends=True),
        fromfile=path,
        tofile=path,
    )
    return "".join(lines)


def _atomic_write(path: Path, content: str) -> None:
    directory = path.parent
    mode = path.stat().st_mode
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=str(directory)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_name, mode & 0o777)
        os.replace(tmp_name, str(path))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def surgical_edit(
    path: Union[str, "os.PathLike[str]"],
    old_string: str,
    new_string: str,
    expected_count: int = 1,
    dry_run: bool = False,
) -> EditResult:
    """Replace ``old_string`` with ``new_string`` in ``path`` surgically.

    This is the single public entrypoint of the module.

    Parameters
    ----------
    path:
        File to edit. Must exist and be readable as UTF-8 text.
    old_string, new_string:
        Exact text to find and its replacement. ``old_string`` must not be
        empty.
    expected_count:
        Required number of occurrences of ``old_string``. Defaults to ``1``
        (unique match). All occurrences are replaced when the count matches.
    dry_run:
        When ``True``, compute the diff preview but never touch the file.

    Returns
    -------
    EditResult
        Carries the occurrence count, a unified-diff preview (``diff``) and
        whether the file was actually modified (``changed``).

    Raises
    ------
    ZeroMatchError
        ``old_string`` does not occur in the file.
    MultipleMatchesError
        ``old_string`` occurs more often than ``expected_count``.
    CountMismatchError
        ``old_string`` occurs fewer times than ``expected_count``.
    FileNotFoundError
        ``path`` does not exist.
    ValueError
        ``old_string`` is empty or ``expected_count`` is not positive.
    """
    if not old_string:
        raise ValueError("old_string must not be empty")
    if expected_count < 1:
        raise ValueError("expected_count must be a positive integer")

    file_path = Path(path)
    original = file_path.read_text(encoding="utf-8")
    occurrences = original.count(old_string)

    if occurrences == 0:
        raise ZeroMatchError(str(file_path), old_string)
    if occurrences > expected_count:
        raise MultipleMatchesError(str(file_path), old_string, occurrences, expected_count)
    if occurrences < expected_count:
        raise CountMismatchError(str(file_path), old_string, occurrences, expected_count)

    updated = original.replace(old_string, new_string)
    diff = _unified_diff(original, updated, str(file_path))

    if dry_run:
        return EditResult(
            path=str(file_path),
            occurrences=occurrences,
            expected_count=expected_count,
            dry_run=True,
            changed=False,
            diff=diff,
        )

    _atomic_write(file_path, updated)
    return EditResult(
        path=str(file_path),
        occurrences=occurrences,
        expected_count=expected_count,
        dry_run=False,
        changed=True,
        diff=diff,
    )
