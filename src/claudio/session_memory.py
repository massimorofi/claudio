"""Session-initialization hook: prepend repo-scoped memory to the agent context.

:func:`claudio.project_memory.load_repo_memory` (task 1) is the *read side*
of the improvement #8 learning store: given a repository it renders the
learnings that repository earned in earlier sessions. This module is the
*consumer*: when a session starts for a repository, the hook runs that
retrieval once and prepends the resulting block to the agent context, so
the very first turn already knows the validated lessons (e.g.
``run pytest with PYTHONPATH=benchmark``) instead of rediscovering them.

Design rules:

* The retrieval is delegated to :func:`claudio.project_memory.load_repo_memory`
  verbatim — scope normalization, ordering and rendering all come from the
  task-1 contract and are never re-implemented here.
* A repository with no learnings starts with a context that is
  **byte-identical** to the base context: nothing to say costs no tokens and
  changes nothing.
* Project memory is an optimization, never a session blocker: any failure of
  the lookup (unreachable store, closed handle, corrupt row) degrades to the
  unchanged context and is logged, mirroring the run manager's rule.
* The block is *prepended* (memory first, then the base context) so the
  session's own instructions remain the tail of the prompt.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from .project_memory import PathLike, load_repo_memory

__all__ = ["Session", "start_session"]

logger = logging.getLogger("claudio.session_memory")


@dataclass(frozen=True)
class Session:
    """A started session: the repository it is bound to and its agent context.

    * ``repo`` — the repository identity the session was started for.
    * ``agent_context`` — the context the agent runs with: the repository's
      project memory block (when it has one) prepended to the base context.
    * ``project_memory`` — the rendered block that was prepended (``""`` when
      the repository has no learnings or the lookup degraded).
    """

    repo: str
    agent_context: str
    project_memory: str


async def start_session(
    repo: str,
    agent_context: str = "",
    *,
    db: Any = None,
    db_path: PathLike | None = None,
    limit: int | None = None,
) -> Session:
    """Start a session for ``repo`` with its project memory in the context.

    Runs the task-1 retrieval (:func:`claudio.project_memory.load_repo_memory`)
    for ``repo`` and prepends the rendered block to ``agent_context``. The
    database source is passed straight through: exactly one of ``db`` (an
    already-connected handle) or ``db_path`` (a file opened for this single
    read) must be given; ``limit`` optionally caps how many learnings are
    rendered.

    Returns a :class:`Session`. When the repository has no learnings — or
    the lookup fails for any reason — ``agent_context`` is returned
    unchanged.
    """
    if db is None and db_path is None:
        raise ValueError("start_session requires either db or db_path")

    try:
        block = await load_repo_memory(repo, db, db_path=db_path, limit=limit)
    except Exception as exc:  # noqa: BLE001 - memory must never block a session
        logger.warning("project memory load failed for %s: %s", repo, exc)
        block = ""

    if block.strip():
        context = f"{block}\n\n{agent_context}" if agent_context else block
    else:
        context = agent_context

    return Session(repo=repo, agent_context=context, project_memory=block)
