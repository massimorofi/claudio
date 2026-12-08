"""Guarded command execution path: per-attempt history + 127 blocker.

Every command executed through :class:`CommandExecutor` is recorded as
``(argv, exit_code, wall duration)`` in a per-attempt history, and the
history is consulted *before* each execution. When the identical argv has
already exited ``127`` (command-not-found) once, re-executing it can only
waste the agent's budget on the same dead end: the executor refuses to run
it again and returns an explicit blocker message instead —

    environment blocker: <tool> not available — stop retrying, report
    the blocker

(where ``<tool>`` is ``argv[0]``) — so the agent reports the environment
gap rather than retrying a missing binary.

Design rules (same conventions as :mod:`claudio.run_tests`):

* The actual invocation is injectable (``runner``) and receives the argv
  tuple, returning the exit code, so the contract can be proven with fake
  commands without spawning processes; the default runner goes through
  :mod:`subprocess` (argv list, never a shell string).
* One executor instance is one attempt's history: a fresh attempt starts
  with a clean slate (``CommandExecutor.new_attempt()``).
* Wall duration is measured with an injectable monotonic ``clock`` so
  tests can derive expected durations from source quantities instead of
  timing real processes.
* A refusal is not an execution: blocked invocations never reach the
  runner and never append to the history.
"""
from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Sequence

__all__ = [
    "COMMAND_NOT_FOUND",
    "BLOCKER_TEMPLATE",
    "CommandRecord",
    "CommandResult",
    "CommandExecutor",
    "blocker_message",
    "subprocess_runner",
]

#: POSIX exit status a shell reports when the program cannot be found.
COMMAND_NOT_FOUND = 127

#: Explicit blocker text surfaced to the agent; ``{tool}`` is ``argv[0]``.
BLOCKER_TEMPLATE = (
    "environment blocker: {tool} not available — stop retrying, report the blocker"
)


def blocker_message(tool: str) -> str:
    """Render the environment-blocker text for the missing ``tool``."""
    return BLOCKER_TEMPLATE.format(tool=tool)


@dataclass(frozen=True)
class CommandRecord:
    """One executed command in the per-attempt history.

    * ``argv`` — the command exactly as it was invoked (immutable tuple).
    * ``exit_code`` — the process exit status.
    * ``duration`` — wall-clock seconds the invocation took.
    """

    argv: tuple[str, ...]
    exit_code: int
    duration: float


@dataclass(frozen=True)
class CommandResult:
    """Outcome of one guarded :meth:`CommandExecutor.execute` call.

    When the invocation was refused, ``blocked`` is ``True``, ``exit_code``
    is ``None`` (nothing ran), and ``message`` carries the explicit blocker
    text the agent must surface instead of retrying.
    """

    argv: tuple[str, ...]
    exit_code: int | None
    duration: float
    blocked: bool = False
    message: str | None = None

    @property
    def ok(self) -> bool:
        """True only for an executed command that exited 0."""
        return not self.blocked and self.exit_code == 0


#: Injectable invocation: receives the argv tuple, returns the exit code.
Runner = Callable[[tuple[str, ...]], int]


def subprocess_runner(argv: tuple[str, ...]) -> int:
    """Default runner: execute ``argv`` (never through a shell) and return
    the exit code."""
    return subprocess.run(list(argv)).returncode


def _normalize_argv(argv: Sequence[str]) -> tuple[str, ...]:
    """Validate and freeze an argv sequence into a comparable tuple."""
    if isinstance(argv, str) or not argv:
        raise ValueError("argv must be a non-empty sequence of strings")
    key = tuple(str(part) for part in argv)
    if not all(key):
        raise ValueError("argv entries must be non-empty strings")
    return key


class CommandExecutor:
    """Command execution path with a per-attempt history and a 127 blocker.

    ``execute(argv)`` consults the history first: if the identical argv
    previously exited 127, it is refused with the environment-blocker
    message and the runner is never called. Otherwise the runner is
    invoked, ``(argv, exit_code, wall duration)`` is appended to the
    history, and the result is returned.
    """

    def __init__(
        self,
        runner: Runner | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._runner = runner if runner is not None else subprocess_runner
        self._clock = clock
        self.history: list[CommandRecord] = []

    @classmethod
    def new_attempt(
        cls,
        runner: Runner | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> "CommandExecutor":
        """Start a fresh attempt: a brand-new, empty command history."""
        return cls(runner, clock=clock)

    def blocker_for(self, argv: Sequence[str]) -> str | None:
        """Return the blocker text if ``argv`` already exited 127 once."""
        key = _normalize_argv(argv)
        for record in self.history:
            if record.argv == key and record.exit_code == COMMAND_NOT_FOUND:
                return blocker_message(key[0])
        return None

    def execute(self, argv: Sequence[str]) -> CommandResult:
        """Run ``argv`` under the per-attempt history guard.

        Identical argv that previously exited 127 is refused: the runner is
        not called, nothing is recorded, and the returned result carries
        ``blocked=True`` with the explicit blocker message.
        """
        key = _normalize_argv(argv)
        blocked = self.blocker_for(key)
        if blocked is not None:
            return CommandResult(
                argv=key, exit_code=None, duration=0.0, blocked=True, message=blocked
            )

        started = self._clock()
        exit_code = int(self._runner(key))
        duration = self._clock() - started

        self.history.append(
            CommandRecord(argv=key, exit_code=exit_code, duration=duration)
        )
        return CommandResult(argv=key, exit_code=exit_code, duration=duration)
