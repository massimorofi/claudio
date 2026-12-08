"""Command-execution blocker: a 127 (command-not-found) argv runs once, ever.

The guarded command execution path (``claudio.command_blocker``) keeps a
per-attempt history of ``(argv, exit_code, wall duration)`` and consults it
before every invocation. These tests prove the contract with fake commands
(an injectable runner that counts invocations and returns scripted exit
codes) — no real processes are spawned:

* a scripted transcript issuing the same 127-exiting command three times
  shows exactly one execution and a blocker report containing
  ``environment blocker`` and the missing tool name;
* a control transcript with distinct commands shows all of them executed;
* the history records argv, exit code and wall duration (derived from an
  injected clock, never a hand-typed rounded constant);
* non-127 failures and a fresh attempt are unaffected.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# The package under test is the root-level ``src/claudio``; make it importable
# regardless of rootdir/PYTHONPATH (same bootstrap as test_memory_before_test_runs).
_HERE = Path(__file__).resolve()
for _ancestor in _HERE.parents:
    _src = _ancestor / "src"
    if (_src / "claudio" / "command_blocker.py").is_file():
        if str(_src) not in sys.path:
            sys.path.insert(0, str(_src))
        break

from claudio.command_blocker import (  # noqa: E402
    BLOCKER_TEMPLATE,
    COMMAND_NOT_FOUND,
    CommandExecutor,
)

MISSING_TOOL = "definitely-not-installed-tool"
MISSING_ARGV = (MISSING_TOOL, "--version")


def fake_runner(exit_codes: dict[tuple[str, ...], int]):
    """Runner double: counts every invocation and returns the scripted code.

    An argv that was never executed again proves the guard refused it before
    reaching the runner; ``calls`` is the execution log the tests assert on.
    """
    calls: list[tuple[str, ...]] = []

    def run(argv: tuple[str, ...]) -> int:
        calls.append(tuple(argv))
        return exit_codes.get(tuple(argv), 0)

    return calls, run


class SteppingClock:
    """Monotonic clock double advancing a fixed ``step`` per reading."""

    def __init__(self, step: float) -> None:
        self.step = step
        self.now = 0.0

    def __call__(self) -> float:
        current = self.now
        self.now += self.step
        return current


def test_repeated_127_command_executes_exactly_once_and_blocker_surfaces():
    """(a) Scripted transcript: same 127-exiting command issued 3 times.

    Exactly one execution reaches the runner; the two refusals each surface
    the explicit blocker text naming the missing tool.
    """
    calls, run = fake_runner({MISSING_ARGV: COMMAND_NOT_FOUND})
    executor = CommandExecutor(run)

    results = [executor.execute(MISSING_ARGV) for _ in range(3)]

    # Exactly one execution: the runner saw the argv once, ever.
    assert calls == [MISSING_ARGV]

    first, second, third = results
    assert first.blocked is False
    assert first.exit_code == COMMAND_NOT_FOUND

    expected_blocker = (
        f"environment blocker: {MISSING_TOOL} not available "
        "— stop retrying, report the blocker"
    )
    for refused in (second, third):
        assert refused.blocked is True
        assert refused.exit_code is None
        assert refused.ok is False
        assert refused.message is not None
        assert "environment blocker" in refused.message
        assert MISSING_TOOL in refused.message
        assert refused.message == expected_blocker
        assert refused.message == BLOCKER_TEMPLATE.format(tool=MISSING_TOOL)


def test_distinct_commands_are_unaffected_and_all_execute():
    """(b) Control transcript: every distinct argv reaches the runner."""
    git_status = ("git", "status")
    git_log = ("git", "log", "--oneline")
    ls_cmd = ("ls", "-la")
    transcript = [git_status, git_log, ls_cmd, git_status]
    calls, run = fake_runner({})  # every scripted command exits 0
    executor = CommandExecutor(run)

    results = [executor.execute(argv) for argv in transcript]

    assert calls == list(transcript)
    assert all(not result.blocked for result in results)
    assert all(result.ok for result in results)


def test_same_tool_with_different_arguments_is_not_blocked():
    """Identity is the whole argv: a new argv is a new command."""
    calls, run = fake_runner({MISSING_ARGV: COMMAND_NOT_FOUND})
    executor = CommandExecutor(run)

    executor.execute(MISSING_ARGV)  # 127, executed
    other = executor.execute((MISSING_TOOL, "--other-flag"))

    assert other.blocked is False
    assert calls == [MISSING_ARGV, (MISSING_TOOL, "--other-flag")]


def test_history_records_argv_exit_code_and_wall_duration():
    """Each executed command lands in the per-attempt history as
    (argv, exit_code, wall duration); the duration is the clock delta."""
    step = 0.25
    git = ("git", "status")
    calls, run = fake_runner({MISSING_ARGV: COMMAND_NOT_FOUND, git: 0})
    executor = CommandExecutor(run, clock=SteppingClock(step))

    result = executor.execute(git)

    assert len(executor.history) == 1
    record = executor.history[0]
    assert record.argv == git
    assert record.exit_code == 0
    # Derived from the source quantities (clock step), not hand-typed.
    assert record.duration == pytest.approx(step)
    assert result.duration == pytest.approx(step)

    executor.execute(MISSING_ARGV)
    assert len(executor.history) == 2
    assert executor.history[1].argv == MISSING_ARGV
    assert executor.history[1].exit_code == COMMAND_NOT_FOUND

    # A refusal is not an execution: the history does not grow.
    executor.execute(MISSING_ARGV)
    assert len(executor.history) == 2
    assert calls == [git, MISSING_ARGV]


def test_non_127_failures_are_not_blocked():
    """Only command-not-found trips the blocker; other exit codes retry."""
    failing = ("pytest", "tests", "-q")
    calls, run = fake_runner({failing: 1})
    executor = CommandExecutor(run)

    results = [executor.execute(failing) for _ in range(3)]

    assert calls == [failing, failing, failing]
    assert all(not result.blocked and result.exit_code == 1 for result in results)


def test_new_attempt_starts_with_a_clean_history():
    """The history is per-attempt: a fresh attempt retries the 127 command."""
    calls, run = fake_runner({MISSING_ARGV: COMMAND_NOT_FOUND})
    attempt = CommandExecutor.new_attempt(run)
    attempt.execute(MISSING_ARGV)
    assert attempt.blocker_for(MISSING_ARGV) is not None

    next_attempt = CommandExecutor.new_attempt(run)
    assert next_attempt.history == []
    result = next_attempt.execute(MISSING_ARGV)
    assert result.blocked is False
    assert calls == [MISSING_ARGV, MISSING_ARGV]
