"""Project memory: load a repository's persisted learnings as context text.

Improvement #8 (``claudio_core.learning_memory``) persists every planner
learning that was actioned against a finished repository into the
``claudio_learning_memory`` table, keyed by a normalized repository identity.
This module is the *read side* of that store: given a repository, it loads
the learnings that repository earned, filters them by repository scope, and
renders them as a context block ready to be injected into a prompt (e.g.
``run pytest with PYTHONPATH=benchmark``).

Design rules:

* Scope filtering is delegated to the store: every read is partitioned by
  the normalized ``repo_key``, so a learning saved for repository A is
  never visible when loading repository B. Repository identities are
  normalized (``owner/repo``, URLs and scp-style remotes collapse to the
  same key) by the same function the writer uses.
* Ordering is oldest-first (insertion order), so the block reads as a
  chronological digest of what the repository learned.
* A repository with no learnings renders as the empty string: nothing to
  say costs no tokens.

The module never re-implements the schema or the SQL: it reuses
:mod:`claudio_core.learning_memory` so the reader and the writer can never
drift apart.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Union

from claudio_core.learning_memory import (
    list_actioned_learnings,
    normalize_repo_key,
    render_learning_memory_block,
)

__all__ = ["load_repo_memory", "normalize_repo_key"]

PathLike = Union[str, Path]


async def load_repo_memory(
    repo: str,
    db: Any = None,
    *,
    db_path: PathLike | None = None,
    limit: int | None = None,
) -> str:
    """Return ``repo``'s project memory rendered as context text.

    ``repo`` is any common repository identity spelling (``owner/repo``, a
    HTTPS or SSH remote URL); it is normalized to the same scope key the
    improvement #8 writer used, so lookups match regardless of spelling.

    Exactly one database source must be provided:

    * ``db`` — an already-connected :class:`claudio_core.db.Database`
      (or anything exposing the same ``.conn`` aiosqlite handle);
    * ``db_path`` — a path to the database file, opened and closed for
      this single read.

    ``limit`` optionally caps how many (oldest-first) learnings are
    rendered. Returns ``""`` when the repository has no learnings.
    """
    if db is None and db_path is None:
        raise ValueError("load_repo_memory requires either db or db_path")

    if db is not None:
        entries = await list_actioned_learnings(db, repo=repo, limit=limit)
        return render_learning_memory_block(entries)

    from claudio_core.db import Database

    opened = Database(Path(db_path))
    await opened.connect()
    try:
        entries = await list_actioned_learnings(opened, repo=repo, limit=limit)
    finally:
        await opened.close()
    return render_learning_memory_block(entries)
