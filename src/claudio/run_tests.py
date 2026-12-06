"""Test-run path: apply repo-scoped memory immediately before test commands.

:func:`claudio.project_memory.load_repo_memory` (task 1) is the *read side*
of the improvement #8 learning store and
:func:`claudio.session_memory.start_session` injects it at session start.
This module is the second consumer, at the point that matters for test
invocations: right before a test command is run for a repository, that
repository's learnings are retrieved once more and folded into the command
environment, so a validated lesson like ``run pytest with
PYTHONPATH=benchmark`` is applied to the invocation itself instead of being
rediscovered through a failed collection.

Design rules:

* Retrieval is delegated to :func:`claudio.project_memory.load_repo_memory`
  verbatim and runs immediately before the invocation: scope normalization,
  ordering and rendering are never re-implemented here.
* A learning is free text; an ``ENV=value`` token with an uppercase variable
  name is read as an environment hint (``PYTHONPATH=benchmark``). Lowercase
  prose such as ``x=1`` is never mistaken for an environment assignment.
* ``PYTHONPATH`` is merged with any existing value (the learned path entry
  is appended, never clobbered); every other variable is set to the learned
  value, and a later learning wins over an earlier one for the same name.
* No learnings — or a failed lookup — means the invocation is identical to
  a run without this module: the command and the environment object are
  passed through untouched. Project memory is an optimization, never a
  test blocker, so any retrieval failure degrades to the unchanged
  invocation and is logged.
* The actual invocation is injectable (``invoker``) so the contract can be
  observed without spawning processes; the default invoker runs the command
  through :mod:`subprocess` with the computed environment.
"""
from __future__ import annotations

import logging
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence, Union

from .project_memory import PathLike, load_repo_memory

__all__ = ["TestRun", "learned_environment", "run_tests"]

logger = logging.getLogger("claudio.run_tests")

Command = Union[str, Sequence[str]]

#: ``ENV=value`` hints inside learning text: an uppercase variable name
#: (the shell/env convention) preceded by a word boundary, and a value that
#: stops at whitespace or sentence punctuation.
_ENV_ASSIGNMENT_RE = re.compile(r"""(?<![A-Za-z0-9_./-])([A-Z][A-Z0-9_]*)=([^\s,;:'"]+)""")

#: Variables whose value is a search path: learned entries are appended to
#: any existing value instead of replacing it.
_PATH_VARIABLES = frozenset({"PYTHONPATH"})


@dataclass(frozen=True)
class TestRun:
    """The outcome of one memory-aware test invocation.

    * ``command`` — the test command exactly as it was invoked.
    * ``env`` — the environment the command was invoked with: the caller's
      ``env`` untouched when the repository has no applicable learnings,
      otherwise a new mapping carrying the learned variables.
    * ``project_memory`` — the retrieved learning block (``""`` when the
      repository has no learnings or the lookup degraded).
    * ``result`` — whatever the invoker returned (a ``CompletedProcess``
      with the default invoker).
    """

    __test__ = False  # not a pytest test class, despite the Test* name

    command: Command
    env: Mapping[str, str] | None
    project_memory: str
    result: Any = None


def learned_environment(block: str) -> dict[str, str]:
    """Extract the ``ENV=value`` hints a project-memory block states.

    Learnings render oldest-first, so when two learnings assign the same
    variable the later (more recent) one wins.
    """
    learned: dict[str, str] = {}
    for name, value in _ENV_ASSIGNMENT_RE.findall(block):
        learned[name] = value
    return learned


def _apply_learned_environment(
    env: Mapping[str, str] | None, learned: Mapping[str, str]
) -> Mapping[str, str] | None:
    """Fold ``learned`` into ``env`` without ever mutating the caller's map.

    With nothing learned the caller's object is returned untouched (same
    object), so an invocation without learnings is byte-identical to one
    made without this module.
    """
    if not learned:
        return env
    base: dict[str, str] = dict(env) if env is not None else dict(os.environ)
    for name, value in learned.items():
        if name in _PATH_VARIABLES and base.get(name):
            entries = base[name].split(os.pathsep)
            if value not in entries:
                base[name] = base[name] + os.pathsep + value
        else:
            base[name] = value
    return base


def _subprocess_invoker(command: Command, env: dict[str, str] | None) -> Any:
    """Default invoker: run the test command with the computed environment."""
    return subprocess.run(
        command,
        shell=isinstance(command, (str, bytes)),
        env=env,
        capture_output=True,
        text=True,
    )


async def run_tests(
    repo: str,
    command: Command,
    *,
    db: Any = None,
    db_path: PathLike | None = None,
    env: Mapping[str, str] | None = None,
    invoker: Callable[[Command, Mapping[str, str] | None], Any] | None = None,
    limit: int | None = None,
) -> TestRun:
    """Run ``command`` for ``repo`` with the repository's learnings applied.

    The repository's project memory is retrieved (via
    :func:`claudio.project_memory.load_repo_memory`) immediately before the
    command is invoked, and every ``ENV=value`` hint it carries is folded
    into the invocation environment: with a stored
    ``run pytest with PYTHONPATH=benchmark`` learning the invoker receives
    ``PYTHONPATH`` set to ``benchmark``; with no learnings the invoker
    receives the command and environment exactly as given.

    Exactly one database source must be provided (``db`` or ``db_path``),
    mirroring the task-1 contract. ``env`` is the base environment the
    learned variables are folded into (``None`` means the process
    environment). ``invoker`` replaces the actual execution and receives
    ``(command, env)``; ``limit`` optionally caps how many learnings are
    retrieved.
    """
    if db is None and db_path is None:
        raise ValueError("run_tests requires either db or db_path")

    try:
        block = await load_repo_memory(repo, db, db_path=db_path, limit=limit)
    except Exception as exc:  # noqa: BLE001 - memory must never block a test run
        logger.warning("project memory load failed for %s: %s", repo, exc)
        block = ""

    effective_env = _apply_learned_environment(env, learned_environment(block))
    invoke = invoker if invoker is not None else _subprocess_invoker
    result = invoke(command, effective_env)
    return TestRun(command=command, env=effective_env, project_memory=block, result=result)
