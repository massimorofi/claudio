"""Repeat-success steer: an already-succeeded long-running argv is not re-run silently.

Extends the per-attempt history guard proven in ``test_command_blocker.py``
(the 127 environment blocker). The same ``(argv, exit_code, wall duration)``
history is consulted before every invocation: when the identical argv already
exited ``0`` in this attempt and its recorded duration exceeds a configurable
long-running threshold, the re-run is steered — the agent is told the command
already succeeded and should conclude instead of re-verifying. The policy is
configurable between ``"warn"`` (default: warn-and-allow — the command still
executes and its result carries the steer text) and ``"block"`` (the re-run is
refused; the runner is never called).

All tests use fake commands: an injectable runner that counts invocations and
an injected stepping clock, so durations are derived from source quantities
and no real processes are spawned.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# The package under test is the root-level ``src/claudio``; make it importable
# regardless of rootdir/PYTHONPATH (same bootstrap as test_command_blocker).
_HERE = Path(__file__).resolve()
for _ancestor in _HERE.parents:
    _src = _ancestor / "src"
    if (_src / "claudio" / "command_blocker.py").is_file():
        if str(_src) not in sys.path:
            sys.path.insert(0, str(_src))
        break

from claudio.command_blocker import (  # noqa: E402
    COMMAND_NOT_FOUND,
    DEFAULT_LONG_RUNNING_THRESHOLD,
    REPEAT_STEER_TEMPLATE,
    CommandExecutor,
)

SLOW_TOOL = "slow-build-tool"
SLOW_ARGV = (SLOW_TOOL, "--all")
FAST_TOOL = "quick-check-tool"
FAST_ARGV = (FAST_TOOL, "--once")

#: Clock step that makes every invocation long-running (45s > default 30s).
LONG_STEP = 45.0
#: Clock step that keeps every invocation short-running (0.25s < default 30s).
SHORT_STEP = 0.25


def fake_runner(exit_codes: dict[tuple[str, ...], int] | None = None):
    """Runner double: counts every invocation and returns the scripted code.

    An argv that was never executed again proves the guard refused it before
    reaching the runner; ``calls`` is the execution log the tests assert on.
    """
    scripted = exit_codes or {}
    calls: list[tuple[str, ...]] = []

    def run(argv: tuple[str, ...]) -> int:
        calls.append(tuple(argv))
        return scripted.get(tuple(argv), 0)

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


def expected_steer(tool: str, duration: float) -> str:
    """Steer text derived from the same source quantities the guard uses."""
    return REPEAT_STEER_TEMPLATE.format(tool=tool, duration=duration)


# ---------------------------------------------------------------------------
# (a) Re-running an already-successful long-running command produces the steer
# ---------------------------------------------------------------------------


def test_default_policy_is_warn_and_allow():
    """Out of the box the executor warns and still runs the re-run."""
    calls, run = fake_runner()
    executor = CommandExecutor(run, clock=SteppingClock(LONG_STEP))
    assert executor.repeat_success_policy == "warn"
    assert executor.long_running_threshold == DEFAULT_LONG_RUNNING_THRESHOLD

    first = executor.execute(SLOW_ARGV)
    second = executor.execute(SLOW_ARGV)

    # Warn-and-allow: both executions reached the runner.
    assert calls == [SLOW_ARGV, SLOW_ARGV]
    # The first run had no prior success: no steer.
    assert first.message is None
    assert first.ok is True
    # The re-run executed and carries the steer text alongside its exit code.
    assert second.blocked is False
    assert second.exit_code == 0
    assert second.ok is True
    assert second.message is not None
    assert "already succeeded" in second.message
    assert "conclude" in second.message
    # Duration in the steer is derived from the source quantity (clock step).
    assert second.message == expected_steer(SLOW_TOOL, LONG_STEP)


def test_warn_policy_steers_every_repeated_long_running_success():
    """Each re-run of the successful long-running argv gets the steer."""
    calls, run = fake_runner()
    executor = CommandExecutor(run, clock=SteppingClock(LONG_STEP))

    results = [executor.execute(SLOW_ARGV) for _ in range(3)]

    assert calls == [SLOW_ARGV, SLOW_ARGV, SLOW_ARGV]
    assert results[0].message is None
    steer = expected_steer(SLOW_TOOL, LONG_STEP)
    assert results[1].message == steer
    assert results[2].message == steer


def test_block_policy_refuses_repeated_long_running_success_with_zero_executions():
    """Under ``block`` the re-run is refused: zero additional executions."""
    calls, run = fake_runner()
    executor = CommandExecutor(
        run, clock=SteppingClock(LONG_STEP), repeat_success_policy="block"
    )

    first = executor.execute(SLOW_ARGV)
    second = executor.execute(SLOW_ARGV)

    # Exactly one execution: the refusal never reached the runner.
    assert calls == [SLOW_ARGV]
    assert first.blocked is False
    assert first.exit_code == 0
    assert first.message is None

    assert second.blocked is True
    assert second.exit_code is None
    assert second.duration == 0.0
    assert second.ok is False
    assert second.message is not None
    assert "already succeeded" in second.message
    assert "conclude" in second.message
    assert second.message == expected_steer(SLOW_TOOL, LONG_STEP)


def test_block_refusal_is_not_an_execution_and_history_does_not_grow():
    """A blocked re-run leaves the per-attempt history untouched."""
    calls, run = fake_runner()
    executor = CommandExecutor(
        run, clock=SteppingClock(LONG_STEP), repeat_success_policy="block"
    )

    executor.execute(SLOW_ARGV)
    history_after_first = list(executor.history)
    for _ in range(3):
        refused = executor.execute(SLOW_ARGV)
        assert refused.blocked is True

    assert executor.history == history_after_first
    assert len(executor.history) == 1
    assert calls == [SLOW_ARGV]


def test_steer_text_names_tool_and_prior_duration():
    """The steer names argv[0] and the recorded duration of the success."""
    step = 12.5
    calls, run = fake_runner()
    executor = CommandExecutor(
        run,
        clock=SteppingClock(step),
        long_running_threshold=10.0,
        repeat_success_policy="block",
    )

    executor.execute(SLOW_ARGV)
    refused = executor.execute(SLOW_ARGV)

    assert refused.message is not None
    assert SLOW_TOOL in refused.message
    assert f"{step:.1f}s" in refused.message


# ---------------------------------------------------------------------------
# (b) Short or distinct commands are unaffected
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("policy", ["warn", "block"])
def test_short_command_repetition_runs_normally_without_steer(policy):
    """A successful command under the threshold re-runs silently."""
    calls, run = fake_runner()
    executor = CommandExecutor(
        run, clock=SteppingClock(SHORT_STEP), repeat_success_policy=policy
    )

    first = executor.execute(FAST_ARGV)
    second = executor.execute(FAST_ARGV)

    assert calls == [FAST_ARGV, FAST_ARGV]
    for result in (first, second):
        assert result.blocked is False
        assert result.ok is True
        assert result.message is None


@pytest.mark.parametrize("policy", ["warn", "block"])
def test_distinct_commands_are_unaffected(policy):
    """Identity is the whole argv: a different argv never trips the steer."""
    other = (FAST_TOOL, "--other-flag")
    calls, run = fake_runner()
    executor = CommandExecutor(
        run, clock=SteppingClock(LONG_STEP), repeat_success_policy=policy
    )

    executor.execute(SLOW_ARGV)
    result = executor.execute(other)

    assert calls == [SLOW_ARGV, other]
    assert result.blocked is False
    assert result.ok is True
    assert result.message is None


def test_failed_long_running_command_is_not_steered():
    """Only exit 0 counts: a slow failure may be retried freely."""
    calls, run = fake_runner({SLOW_ARGV: 1})
    executor = CommandExecutor(
        run, clock=SteppingClock(LONG_STEP), repeat_success_policy="block"
    )

    first = executor.execute(SLOW_ARGV)
    second = executor.execute(SLOW_ARGV)

    assert calls == [SLOW_ARGV, SLOW_ARGV]
    for result in (first, second):
        assert result.blocked is False
        assert result.exit_code == 1
        assert result.message is None


def test_duration_equal_to_threshold_is_not_long_running():
    """The guard fires only when the duration *exceeds* the threshold."""
    calls, run = fake_runner()
    executor = CommandExecutor(
        run,
        clock=SteppingClock(10.0),
        long_running_threshold=10.0,
        repeat_success_policy="block",
    )

    executor.execute(SLOW_ARGV)
    second = executor.execute(SLOW_ARGV)

    assert calls == [SLOW_ARGV, SLOW_ARGV]
    assert second.blocked is False
    assert second.message is None


def test_long_running_threshold_is_configurable():
    """The same wall duration is long under a low threshold, short under a high one."""
    step = 5.0

    low_calls, low_run = fake_runner()
    low = CommandExecutor(
        low_run,
        clock=SteppingClock(step),
        long_running_threshold=step - 1.0,
        repeat_success_policy="block",
    )
    low.execute(SLOW_ARGV)
    steered = low.execute(SLOW_ARGV)
    assert steered.blocked is True
    assert low_calls == [SLOW_ARGV]

    high_calls, high_run = fake_runner()
    high = CommandExecutor(
        high_run,
        clock=SteppingClock(step),
        long_running_threshold=step + 1.0,
        repeat_success_policy="block",
    )
    high.execute(SLOW_ARGV)
    unsteered = high.execute(SLOW_ARGV)
    assert unsteered.blocked is False
    assert unsteered.message is None
    assert high_calls == [SLOW_ARGV, SLOW_ARGV]


def test_new_attempt_resets_the_repeat_success_guard():
    """The steer is per-attempt: a fresh attempt re-runs without steer text."""
    calls, run = fake_runner()
    attempt = CommandExecutor.new_attempt(
        run, clock=SteppingClock(LONG_STEP), repeat_success_policy="block"
    )
    attempt.execute(SLOW_ARGV)
    assert attempt.repeat_steer_for(SLOW_ARGV) is not None

    next_attempt = CommandExecutor.new_attempt(
        run, clock=SteppingClock(LONG_STEP), repeat_success_policy="block"
    )
    assert next_attempt.history == []
    result = next_attempt.execute(SLOW_ARGV)
    assert result.blocked is False
    assert result.message is None
    assert calls == [SLOW_ARGV, SLOW_ARGV]


def test_repeat_success_guard_coexists_with_the_127_blocker():
    """The 127 environment blocker keeps precedence; the steer is separate."""
    missing = ("definitely-not-installed-tool", "--version")
    calls, run = fake_runner({missing: COMMAND_NOT_FOUND})
    executor = CommandExecutor(
        run, clock=SteppingClock(LONG_STEP), repeat_success_policy="block"
    )

    executor.execute(SLOW_ARGV)  # long success
    executor.execute(missing)  # 127, executed once
    refused_missing = executor.execute(missing)  # 127 blocker on the retry
    steered_slow = executor.execute(SLOW_ARGV)  # repeat-success steer

    assert refused_missing.blocked is True
    assert refused_missing.message is not None
    assert "environment blocker" in refused_missing.message
    assert steered_slow.blocked is True
    assert steered_slow.message is not None
    assert "already succeeded" in steered_slow.message
    assert calls == [SLOW_ARGV, missing]


def test_invalid_configuration_is_rejected():
    """Unknown policies and negative thresholds fail fast at construction."""
    calls, run = fake_runner()
    with pytest.raises(ValueError):
        CommandExecutor(run, repeat_success_policy="explode")
    with pytest.raises(ValueError):
        CommandExecutor(run, long_running_threshold=-1.0)
