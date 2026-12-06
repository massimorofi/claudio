"""Executor-facing surgical edit tool over the ``claudio.surgical_edit`` primitive.

Exposes the surgical file-edit primitive as a first-class tool so executors
apply exact-count string replacements through the tool surface instead of
writing ad-hoc patch scripts. The handler delegates every decision (count
guard, unified-diff preview, dry run, atomic write) to the primitive and
translates its typed errors into a structured result:

* ``ok`` -- whether the call succeeded;
* ``diff`` -- the unified-diff preview of the change (empty on failure);
* ``error_kind`` -- a stable machine-readable error class on failure
  (``zero_match``, ``multiple_matches``, ``count_mismatch``,
  ``file_not_found``, ``invalid_arguments``, ``outside_workspace``, ...).

Like the other file tools the previous content is backed up before a real
write, so ``rewind_files`` can undo it.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from ..context import ToolContext
from .files import _backup_file
from .verify import check_syntax

_PRIMITIVE: Any = None


def _load_primitive() -> Any:
    """Import ``claudio.surgical_edit`` lazily, bootstrapping the repo ``src`` tree.

    The primitive lives in the root-level ``src/claudio`` package, which is on
    ``PYTHONPATH`` in the derived test environment and in the deployed image.
    When it is not (e.g. a per-package test run), fall back to the repository
    layout relative to this file before giving up.
    """
    global _PRIMITIVE
    if _PRIMITIVE is None:
        try:
            from claudio import surgical_edit as prim
        except ImportError:
            repo_src = Path(__file__).resolve().parents[4] / "src"
            if str(repo_src) not in sys.path:
                sys.path.insert(0, str(repo_src))
            from claudio import surgical_edit as prim
        _PRIMITIVE = prim
    return _PRIMITIVE


def _error_kind(exc: Exception, prim: Any) -> str:
    """Map a primitive (or I/O) failure onto a stable machine-readable kind."""
    if isinstance(exc, prim.ZeroMatchError):
        return "zero_match"
    if isinstance(exc, prim.MultipleMatchesError):
        return "multiple_matches"
    if isinstance(exc, prim.CountMismatchError):
        return "count_mismatch"
    if isinstance(exc, FileNotFoundError):
        return "file_not_found"
    if isinstance(exc, IsADirectoryError):
        return "not_a_file"
    if isinstance(exc, UnicodeDecodeError):
        return "not_text"
    if isinstance(exc, ValueError):
        return "invalid_arguments"
    if isinstance(exc, OSError):
        return "io_error"
    return "internal_error"


async def surgical_edit(
    ctx: ToolContext,
    path: str,
    old_string: str,
    new_string: str,
    expected_count: int = 1,
    dry_run: bool = False,
) -> dict:
    """Replace an exact string in a file with a count guard and a diff preview.

    The primitive-backed surgical edit: ``old_string`` is replaced with
    ``new_string`` only when it occurs exactly ``expected_count`` times (once
    by default), so ambiguous or missing matches are refused instead of
    silently patching the wrong place. Every successful call carries a
    unified-diff preview; with ``dry_run`` the diff is returned and the file
    is not touched. Prefer this over ad-hoc patch scripts: the write is atomic
    and the previous content is backed up for ``rewind_files``.

    Args:
        path: File path (relative to the workspace, or absolute).
        old_string: Exact text to find. Must not be empty.
        new_string: Replacement text.
        expected_count: Required number of occurrences of ``old_string``
            (default 1). The edit is refused when the count differs.
        dry_run: When true, compute the diff preview without writing.
    """
    target = ctx.resolve_path(path)
    if ctx.approval_mode == "on_request" and not ctx.is_within_workspace(target):
        return {
            "ok": False,
            "error_kind": "outside_workspace",
            "error": f"Path outside workspace: {path}",
            "diff": "",
        }
    if isinstance(expected_count, str):
        try:
            expected_count = int(expected_count)
        except ValueError:
            return {
                "ok": False,
                "error_kind": "invalid_arguments",
                "error": f"expected_count must be an integer, got {expected_count!r}",
                "diff": "",
            }

    prim = _load_primitive()
    try:
        if not dry_run:
            _backup_file(ctx, target)
        result = prim.surgical_edit(
            str(target),
            old_string,
            new_string,
            expected_count=expected_count,
            dry_run=dry_run,
        )
    except Exception as exc:  # noqa: BLE001 - tool errors are data, not crashes
        return {
            "ok": False,
            "error_kind": _error_kind(exc, prim),
            "error": str(exc),
            "diff": "",
        }

    payload: dict = {
        "ok": True,
        "error_kind": None,
        "edited": str(result.path),
        "changed": result.changed,
        "dry_run": result.dry_run,
        "occurrences": result.occurrences,
        "expected_count": result.expected_count,
        "diff": result.diff,
    }
    if result.changed:
        # A real edit is produced output (see write_file) and gets the same
        # deterministic post-write syntax check.
        ctx.deliverable_written = True
        ctx.reads_since_write = 0
        try:
            new_text = target.read_text(encoding="utf-8", errors="replace")
        except OSError:
            new_text = ""
        verification = check_syntax(target, new_text)
        if verification is not None:
            payload["verification"] = verification
    return payload


__all__ = ["surgical_edit"]
