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

The same history also guards against re-verifying expensive work: when the
identical argv already exited ``0`` in this attempt and its recorded
duration exceeds a configurable long-running threshold
(``long_running_threshold`` seconds), the re-run is not silent — the result
carries a steer message telling the agent the command already succeeded and
that it should conclude instead of re-verifying. The policy is configurable
(``repeat_success_policy``):

* ``"warn"`` (default) — warn-and-allow: the command still executes, and the
  returned result carries the steer text alongside its exit code.
* ``"block"`` — the re-run is refused: the runner is never called, nothing
  is recorded, and the result is ``blocked=True`` with the steer text.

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
    "DEFAULT_LONG_RUNNING_THRESHOLD",
    "REPEAT_POLICIES",
    "REPEAT_STEER_TEMPLATE",
    "CommandRecord",
    "CommandResult",
    "CommandExecutor",
    "blocker_message",
    "repeat_steer_message",
    "subprocess_runner",
]

#: POSIX exit status a shell reports when the program cannot be found.
COMMAND_NOT_FOUND = 127

#: Explicit blocker text surfaced to the agent; ``{tool}`` is ``argv[0]``.
BLOCKER_TEMPLATE = (
    "environment blocker: {tool} not available — stop retrying, report the blocker"
)

#: Default wall-clock seconds above which a successful command counts as
#: long-running, i.e. expensive enough that re-running it to "double-check"
#: wastes the attempt's budget.
DEFAULT_LONG_RUNNING_THRESHOLD = 30.0

#: Supported repeat-success policies: warn-and-allow (default) or block.
REPEAT_POLICIES = ("warn", "block")

#: Steer text surfaced when an already-successful long-running argv is
#: re-issued; ``{tool}`` is ``argv[0]`` and ``{duration}`` the recorded
#: wall-clock seconds of the prior success.
REPEAT_STEER_TEMPLATE = (
    "steer: {tool} already succeeded in this attempt ({duration:.1f}s) — "
    "do not re-verify; conclude and report the results"
)


def blocker_message(tool: str) -> str:
    """Render the environment-blocker text for the missing ``tool``."""
    return BLOCKER_TEMPLATE.format(tool=tool)


def repeat_steer_message(tool: str, duration: float) -> str:
    """Render the repeat-success steer text for ``tool``.

    ``duration`` is the recorded wall-clock seconds of the prior success.
    """
    return REPEAT_STEER_TEMPLATE.format(tool=tool, duration=duration)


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

    A command that *did* execute may still carry a ``message``: under the
    default warn-and-allow repeat-success policy the re-run of an
    already-successful long-running argv executes normally and its result
    attaches the steer text alongside the real exit code.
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

    The history also feeds the repeat-success guard: identical argv that
    already exited 0 with a recorded duration exceeding
    ``long_running_threshold`` is steered instead of silently re-run —
    ``"warn"`` (default) executes the re-run and attaches the steer text to
    its result, ``"block"`` refuses it outright (runner never called).
    """

    def __init__(
        self,
        runner: Runner | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        long_running_threshold: float = DEFAULT_LONG_RUNNING_THRESHOLD,
        repeat_success_policy: str = "warn",
    ) -> None:
        if long_running_threshold < 0:
            raise ValueError("long_running_threshold must be non-negative")
        if repeat_success_policy not in REPEAT_POLICIES:
            raise ValueError(
                "repeat_success_policy must be one of "
                + ", ".join(repr(p) for p in REPEAT_POLICIES)
            )
        self._runner = runner if runner is not None else subprocess_runner
        self._clock = clock
        self._long_running_threshold = long_running_threshold
        self._repeat_success_policy = repeat_success_policy
        self.history: list[CommandRecord] = []

    @property
    def long_running_threshold(self) -> float:
        """Wall-clock seconds above which a success counts as long-running."""
        return self._long_running_threshold

    @property
    def repeat_success_policy(self) -> str:
        """Configured repeat-success policy: ``"warn"`` or ``"block"``."""
        return self._repeat_success_policy

    @classmethod
    def new_attempt(
        cls,
        runner: Runner | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        long_running_threshold: float = DEFAULT_LONG_RUNNING_THRESHOLD,
        repeat_success_policy: str = "warn",
    ) -> "CommandExecutor":
        """Start a fresh attempt: a brand-new, empty command history."""
        return cls(
            runner,
            clock=clock,
            long_running_threshold=long_running_threshold,
            repeat_success_policy=repeat_success_policy,
        )

    def blocker_for(self, argv: Sequence[str]) -> str | None:
        """Return the blocker text if ``argv`` already exited 127 once."""
        key = _normalize_argv(argv)
        for record in self.history:
            if record.argv == key and record.exit_code == COMMAND_NOT_FOUND:
                return blocker_message(key[0])
        return None

    def long_running_success_for(
        self, argv: Sequence[str]
    ) -> CommandRecord | None:
        """Return the prior successful record for ``argv``, if long-running.

        A record qualifies when it has the identical argv, exited 0, and its
        recorded duration *exceeds* ``long_running_threshold``. The earliest
        qualifying record is returned.
        """
        key = _normalize_argv(argv)
        for record in self.history:
            if (
                record.argv == key
                and record.exit_code == 0
                and record.duration > self._long_running_threshold
            ):
                return record
        return None

    def repeat_steer_for(self, argv: Sequence[str]) -> str | None:
        """Return the steer text if ``argv`` already succeeded long-running."""
        record = self.long_running_success_for(argv)
        if record is None:
            return None
        return repeat_steer_message(record.argv[0], record.duration)

    def execute(self, argv: Sequence[str]) -> CommandResult:
        """Run ``argv`` under the per-attempt history guard.

        Identical argv that previously exited 127 is refused: the runner is
        not called, nothing is recorded, and the returned result carries
        ``blocked=True`` with the explicit blocker message.

        Identical argv that already exited 0 with a long-running duration
        is steered: under the ``"block"`` policy it is refused like a
        blocker (runner never called, nothing recorded); under the default
        ``"warn"`` policy it executes and its result carries the steer text
        alongside the real exit code.
        """
        key = _normalize_argv(argv)
        blocked = self.blocker_for(key)
        if blocked is not None:
            return CommandResult(
                argv=key, exit_code=None, duration=0.0, blocked=True, message=blocked
            )

        steer = self.repeat_steer_for(key)
        if steer is not None and self._repeat_success_policy == "block":
            return CommandResult(
                argv=key, exit_code=None, duration=0.0, blocked=True, message=steer
            )

        started = self._clock()
        exit_code = int(self._runner(key))
        duration = self._clock() - started

        self.history.append(
            CommandRecord(argv=key, exit_code=exit_code, duration=duration)
        )
        return CommandResult(
            argv=key, exit_code=exit_code, duration=duration, message=steer
        )
