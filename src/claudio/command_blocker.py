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

The steer is skipped when the command's *input files changed* since that
prior exit-0 — the normal edit-then-verify loop. The executor fingerprints
the existing file paths referenced by argv (each file's ``mtime_ns`` and
size; for a directory argument, every file beneath it) immediately after
the successful run, and re-checks the fingerprint before steering: if it
differs, the previous green result no longer describes the working tree,
so the re-run proceeds unsteered (and, under ``"block"``, is not refused).
An unchanged fingerprint keeps the steer. The fingerprint source is
injectable (``input_fingerprint=``) so tests can flip it without touching
the disk.

Configuration knobs, in one place:

* ``long_running_threshold`` — wall-clock seconds above which a success
  counts as long-running (its duration must *exceed* the threshold); only
  long-running successes are eligible for the repeat steer. Defaults to
  ``DEFAULT_LONG_RUNNING_THRESHOLD`` (30.0 s).
* ``repeat_success_policy`` — ``"warn"`` (default, attach the steer text to
  the re-run's result) or ``"block"`` (refuse the re-run outright).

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

import os
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

__all__ = [
    "COMMAND_NOT_FOUND",
    "BLOCKER_TEMPLATE",
    "DEFAULT_LONG_RUNNING_THRESHOLD",
    "MAX_INPUT_FILES",
    "REPEAT_POLICIES",
    "REPEAT_STEER_TEMPLATE",
    "CommandRecord",
    "CommandResult",
    "CommandExecutor",
    "blocker_message",
    "default_input_fingerprint",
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

#: Upper bound on the number of files fingerprinted per directory argument,
#: so a wide directory path in argv cannot make the guard walk unbounded.
MAX_INPUT_FILES = 2000


def default_input_fingerprint(argv: tuple[str, ...]) -> tuple:
    """Fingerprint the input files referenced by ``argv``.

    Each argv entry that names an existing file contributes its
    ``(mtime_ns, size)``; an entry naming a directory contributes the same
    pair for every file beneath it (up to :data:`MAX_INPUT_FILES`).
    Entries that are flags or do not exist on disk contribute nothing, so
    commands without file arguments get an empty fingerprint and are never
    invalidated. The result is a hashable tuple compared for equality: any
    edit, addition, or deletion under a referenced path changes it.
    """
    parts: list[tuple] = []
    for part in argv:
        if part.startswith("-"):
            continue
        path = Path(part)
        try:
            if path.is_file():
                stat = path.stat()
                parts.append((part, "file", stat.st_mtime_ns, stat.st_size))
            elif path.is_dir():
                entries: list[tuple[str, int, int]] = []
                for root, dirs, files in os.walk(path):
                    dirs.sort()
                    for name in sorted(files):
                        candidate = Path(root) / name
                        try:
                            stat = candidate.stat()
                        except OSError:
                            continue
                        entries.append(
                            (
                                str(candidate.relative_to(path)),
                                stat.st_mtime_ns,
                                stat.st_size,
                            )
                        )
                        if len(entries) >= MAX_INPUT_FILES:
                            break
                    if len(entries) >= MAX_INPUT_FILES:
                        break
                parts.append((part, "dir", tuple(entries)))
        except OSError:
            continue
    return tuple(parts)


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
    * ``inputs_fingerprint`` — fingerprint of the command's input files
      taken right after the invocation finished; a prior success whose
      fingerprint differs from the current one is invalidated (the inputs
      changed since that exit-0) and no longer steers re-runs. ``None``
      when no fingerprint was taken.
    """

    argv: tuple[str, ...]
    exit_code: int
    duration: float
    inputs_fingerprint: object = None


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
    The guard is invalidated when the command's input files changed since
    that prior exit-0: the fingerprint recorded with the success is
    re-checked before steering, and a changed fingerprint skips the steer
    so the normal edit-then-verify loop runs unimpeded.
    """

    def __init__(
        self,
        runner: Runner | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
        long_running_threshold: float = DEFAULT_LONG_RUNNING_THRESHOLD,
        repeat_success_policy: str = "warn",
        input_fingerprint: Callable[[tuple[str, ...]], object] | None = None,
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
        self._input_fingerprint = (
            input_fingerprint
            if input_fingerprint is not None
            else default_input_fingerprint
        )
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
        input_fingerprint: Callable[[tuple[str, ...]], object] | None = None,
    ) -> "CommandExecutor":
        """Start a fresh attempt: a brand-new, empty command history."""
        return cls(
            runner,
            clock=clock,
            long_running_threshold=long_running_threshold,
            repeat_success_policy=repeat_success_policy,
            input_fingerprint=input_fingerprint,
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

        A record qualifies when it has the identical argv, exited 0, its
        recorded duration *exceeds* ``long_running_threshold``, and its
        input fingerprint still matches the current one. A success whose
        inputs changed since that exit-0 is invalidated (the normal
        edit-then-verify loop) and does not qualify. The earliest
        qualifying record is returned.
        """
        key = _normalize_argv(argv)
        current = self._input_fingerprint(key)
        for record in self.history:
            if (
                record.argv == key
                and record.exit_code == 0
                and record.duration > self._long_running_threshold
                and record.inputs_fingerprint == current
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
        alongside the real exit code. The steer is skipped when the input
        fingerprint recorded with that success no longer matches the tree:
        the inputs changed since the prior exit-0, so the re-run is a
        legitimate edit-then-verify and proceeds unsteered.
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
        # Fingerprint taken right after the run finished: it captures the
        # inputs as they were when the command exited, so a later edit is
        # what invalidates the steer, not a change made during the run.
        inputs_fingerprint = self._input_fingerprint(key)

        self.history.append(
            CommandRecord(
                argv=key,
                exit_code=exit_code,
                duration=duration,
                inputs_fingerprint=inputs_fingerprint,
            )
        )
        return CommandResult(
            argv=key, exit_code=exit_code, duration=duration, message=steer
        )
