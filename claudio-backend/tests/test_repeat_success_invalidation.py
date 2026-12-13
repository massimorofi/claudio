"""Input-change invalidation of the repeat-success steer.

The repeat-success guard (proven in ``test_command_repeat.py``) steers the
agent away from re-running an already-green long-running command. That
guard must NOT fire in the normal edit-then-verify loop: when the command's
input files changed since the prior exit-0, the previous green result no
longer describes the working tree, so the re-run is legitimate and must
proceed unsteered (and must not be refused under the ``"block"`` policy).

The two configuration knobs exercised here are documented in the module
docstring of ``claudio.command_blocker``:

* ``long_running_threshold`` — wall-clock seconds above which a success is
  expensive enough that a repeat is steered (default 30 s; the injected
  stepping clock makes every fake invocation 45 s long).
* ``repeat_success_policy`` — ``"warn"`` (default: attach the steer text to
  the re-run's result) or ``"block"`` (refuse the re-run outright).

Invalidation is decided by an input fingerprint: by default the
``(mtime_ns, size)`` of every existing file path referenced in argv (and
every file under a referenced directory), captured right after the prior
exit-0 and re-checked before steering. The fingerprint source is injectable
(``input_fingerprint=``), so the flip-the-value tests below prove the hook
without touching the disk, while the ``tmp_path`` tests prove the default
fingerprint against real file edits.
"""
from __future__ import annotations

import os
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
    REPEAT_STEER_TEMPLATE,
    CommandExecutor,
)

SLOW_TOOL = "slow-build-tool"
#: Clock step that makes every invocation long-running (45s > default 30s).
LONG_STEP = 45.0


def fake_runner():
    """Runner double: counts every invocation and always exits 0."""
    calls: list[tuple[str, ...]] = []

    def run(argv: tuple[str, ...]) -> int:
        calls.append(tuple(argv))
        return 0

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


def edit(path: Path) -> None:
    """Simulate an agent editing an input file after the prior exit-0.

    Writes different-length content and bumps ``mtime_ns`` explicitly so
    the fingerprint changes regardless of filesystem timestamp granularity.
    """
    path.write_text(path.read_text() + "# edited since the last green run\n")
    stat = path.stat()
    os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10**9))


# ---------------------------------------------------------------------------
# (a) Re-running after editing an input file is NOT steered
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("policy", ["warn", "block"])
def test_edited_input_file_invalidates_the_steer(tmp_path, policy):
    """Edit-then-verify: the re-run after an input edit runs unsteered."""
    input_file = tmp_path / "target.py"
    input_file.write_text("x = 1\n")
    argv = (SLOW_TOOL, str(input_file))

    calls, run = fake_runner()
    executor = CommandExecutor(
        run, clock=SteppingClock(LONG_STEP), repeat_success_policy=policy
    )

    first = executor.execute(argv)
    assert first.message is None and first.ok

    edit(input_file)

    second = executor.execute(argv)
    # The green result predates the edit: no steer, and under "block" the
    # re-run is not refused either — it reaches the runner.
    assert second.blocked is False
    assert second.ok
    assert second.message is None
    assert calls == [argv, argv]

    # Invalidation is per-record, not permanent: the re-run went green on
    # the edited inputs, so a further unchanged re-run is steered again.
    third = executor.execute(argv)
    assert third.message == expected_steer(SLOW_TOOL, LONG_STEP)


def test_edited_file_inside_referenced_directory_invalidates_the_steer(tmp_path):
    """A directory argument fingerprints its files: editing one skips the steer."""
    pkg = tmp_path / "pkg"
    pkg.mkdir()
    member = pkg / "module.py"
    member.write_text("value = 1\n")
    argv = (SLOW_TOOL, str(pkg))

    calls, run = fake_runner()
    executor = CommandExecutor(run, clock=SteppingClock(LONG_STEP))

    executor.execute(argv)
    edit(member)
    second = executor.execute(argv)

    assert second.message is None
    assert calls == [argv, argv]


def test_injected_fingerprint_change_skips_the_steer():
    """The fingerprint source is injectable; a changed fingerprint skips the steer."""
    state = {"fingerprint": "inputs-v1"}
    argv = (SLOW_TOOL, "--all")

    calls, run = fake_runner()
    executor = CommandExecutor(
        run,
        clock=SteppingClock(LONG_STEP),
        repeat_success_policy="block",
        input_fingerprint=lambda argv: state["fingerprint"],
    )

    executor.execute(argv)
    assert executor.history[0].inputs_fingerprint == "inputs-v1"

    state["fingerprint"] = "inputs-v2"  # simulate the edit-then-verify loop

    second = executor.execute(argv)
    assert second.blocked is False
    assert second.message is None
    assert calls == [argv, argv]


# ---------------------------------------------------------------------------
# (b) Re-running with unchanged inputs IS steered
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("policy", ["warn", "block"])
def test_unchanged_input_file_keeps_the_steer(tmp_path, policy):
    """No edit since the prior exit-0: the green expensive re-run is steered."""
    input_file = tmp_path / "target.py"
    input_file.write_text("x = 1\n")
    argv = (SLOW_TOOL, str(input_file))

    calls, run = fake_runner()
    executor = CommandExecutor(
        run, clock=SteppingClock(LONG_STEP), repeat_success_policy=policy
    )

    first = executor.execute(argv)
    assert first.message is None

    second = executor.execute(argv)
    if policy == "warn":
        assert second.blocked is False
        assert second.ok
        assert second.message == expected_steer(SLOW_TOOL, LONG_STEP)
        assert calls == [argv, argv]
    else:
        assert second.blocked is True
        assert second.exit_code is None
        assert second.message == expected_steer(SLOW_TOOL, LONG_STEP)
        assert calls == [argv]


def test_injected_fingerprint_unchanged_keeps_the_steer():
    """An unchanged injected fingerprint leaves the repeat-success guard armed."""
    argv = (SLOW_TOOL, "--all")

    calls, run = fake_runner()
    executor = CommandExecutor(
        run,
        clock=SteppingClock(LONG_STEP),
        input_fingerprint=lambda argv: "stable",
    )

    executor.execute(argv)
    second = executor.execute(argv)

    assert second.message == expected_steer(SLOW_TOOL, LONG_STEP)
    assert calls == [argv, argv]


def test_argv_without_file_paths_is_always_steered():
    """Commands with no existing path arguments have an empty fingerprint and
    are never invalidated (backward-compatible with the plain repeat guard)."""
    argv = (SLOW_TOOL, "--all")

    calls, run = fake_runner()
    executor = CommandExecutor(
        run, clock=SteppingClock(LONG_STEP), repeat_success_policy="block"
    )

    executor.execute(argv)
    second = executor.execute(argv)

    assert second.blocked is True
    assert second.message == expected_steer(SLOW_TOOL, LONG_STEP)
    assert calls == [argv]


def test_deleted_input_file_invalidates_the_steer(tmp_path):
    """Deleting a referenced input also changes the fingerprint: no steer."""
    input_file = tmp_path / "target.py"
    input_file.write_text("x = 1\n")
    argv = (SLOW_TOOL, str(input_file))

    calls, run = fake_runner()
    executor = CommandExecutor(run, clock=SteppingClock(LONG_STEP))

    executor.execute(argv)
    input_file.unlink()
    second = executor.execute(argv)

    assert second.message is None
    assert calls == [argv, argv]
