"""Unit tests for learning.env_fix: environment-driven test-fix detection.

A previously failing test invocation that turns green after an environment
change (e.g. PYTHONPATH added) must be detected with the exact env delta;
a fail→pass transition with an identical environment must NOT be attributed
to an env change; and non-transitions (pass→pass, fail→fail) must produce no
detection.

Run:  python -m pytest tests/test_env_fix_detection.py -q
"""
from __future__ import annotations

from learning import env_fix
from learning.env_fix import (
    STATUS_FAIL,
    STATUS_PASS,
    EnvFixDetection,
    EnvFixDetector,
    detect_env_fix,
    detect_env_fixes,
    diff_env,
)

PYTEST_CMD = "python -m pytest tests -q"


def _run(command=PYTEST_CMD, env=None, exit_code=0):
    return env_fix.TestRun(command=command, env=dict(env or {}), exit_code=exit_code)


class TestFailToPassWithEnvDelta:
    """(a) fail→pass with an env delta is detected and the delta is correct."""

    def test_added_pythonpath_is_detected_with_correct_delta(self):
        before = _run(env={"PATH": "/usr/bin"}, exit_code=1)
        after = _run(env={"PATH": "/usr/bin", "PYTHONPATH": "benchmark"}, exit_code=0)

        detections = detect_env_fixes([before, after])

        assert len(detections) == 1
        detection = detections[0]
        assert isinstance(detection, EnvFixDetection)
        assert detection.command == PYTEST_CMD
        assert detection.before_status == STATUS_FAIL
        assert detection.after_status == STATUS_PASS
        assert detection.env_diff.added == {"PYTHONPATH": "benchmark"}
        assert detection.env_diff.removed == {}
        assert detection.env_diff.changed == {}
        assert not detection.env_diff.is_empty

    def test_changed_env_value_is_detected_with_correct_delta(self):
        before = _run(env={"PYTHONPATH": ""}, exit_code=1)
        after = _run(env={"PYTHONPATH": "benchmark:src"}, exit_code=0)

        detections = detect_env_fixes([before, after])

        assert len(detections) == 1
        assert detections[0].env_diff.changed == {
            "PYTHONPATH": ("", "benchmark:src")
        }
        assert detections[0].env_diff.added == {}

    def test_removed_env_var_counts_as_delta(self):
        before = _run(env={"VIRTUAL_ENV": "/broken/venv"}, exit_code=2)
        after = _run(env={}, exit_code=0)

        detections = detect_env_fixes([before, after])

        assert len(detections) == 1
        assert detections[0].env_diff.removed == {"VIRTUAL_ENV": "/broken/venv"}

    def test_pairwise_helper_returns_typed_result(self):
        before = _run(env={}, exit_code=1)
        after = _run(env={"PYTHONPATH": "benchmark"}, exit_code=0)

        detection = detect_env_fix(before, after)

        assert detection is not None
        assert (detection.before_status, detection.after_status) == ("fail", "pass")
        assert detection.env_diff.as_dict()["added"] == {"PYTHONPATH": "benchmark"}


class TestFailToPassWithIdenticalEnv:
    """(b) fail→pass with identical env is NOT attributed to an env change."""

    def test_identical_env_produces_no_detection(self):
        env = {"PATH": "/usr/bin", "PYTHONPATH": "benchmark"}
        before = _run(env=env, exit_code=1)
        after = _run(env=env, exit_code=0)

        assert detect_env_fixes([before, after]) == []

    def test_equal_but_distinct_env_mappings_are_identical(self):
        before = _run(env={"A": "1", "B": "2"}, exit_code=1)
        after = _run(env={"B": "2", "A": "1"}, exit_code=0)

        assert detect_env_fixes([before, after]) == []
        assert diff_env(before.env, after.env).is_empty


class TestNonTransitions:
    """(c) pass→pass and fail→fail produce no detection."""

    def test_pass_to_pass_with_env_delta_is_ignored(self):
        before = _run(env={"PATH": "/usr/bin"}, exit_code=0)
        after = _run(env={"PATH": "/usr/bin", "PYTHONPATH": "benchmark"}, exit_code=0)

        assert detect_env_fixes([before, after]) == []

    def test_fail_to_fail_with_env_delta_is_ignored(self):
        before = _run(env={"PATH": "/usr/bin"}, exit_code=1)
        after = _run(env={"PATH": "/usr/bin", "PYTHONPATH": "benchmark"}, exit_code=1)

        assert detect_env_fixes([before, after]) == []

    def test_pass_to_fail_is_not_an_env_fix(self):
        before = _run(env={"PYTHONPATH": "benchmark"}, exit_code=0)
        after = _run(env={}, exit_code=1)

        assert detect_env_fixes([before, after]) == []


class TestDetectorStream:
    """The streaming detector tracks consecutive runs and their indices."""

    def test_record_returns_detection_on_the_fixing_transition(self):
        detector = EnvFixDetector()

        assert detector.record(_run(env={}, exit_code=1)) is None
        detection = detector.record(_run(env={"PYTHONPATH": "benchmark"}, exit_code=0))

        assert detection is not None
        assert detection.before_index == 0
        assert detection.after_index == 1
        assert detector.detections == [detection]
        assert len(detector.runs) == 2

    def test_multiple_transitions_across_a_longer_stream(self):
        runs = [
            _run(env={}, exit_code=1),
            _run(env={"PYTHONPATH": "benchmark"}, exit_code=0),
            _run(env={"PYTHONPATH": "benchmark"}, exit_code=0),
            _run(env={"PYTHONPATH": "benchmark"}, exit_code=1),
            _run(
                env={"PYTHONPATH": "benchmark", "PYTEST_ADDOPTS": "-x"},
                exit_code=0,
            ),
        ]

        detections = detect_env_fixes(runs)

        assert [(d.before_index, d.after_index) for d in detections] == [(0, 1), (3, 4)]
        assert detections[1].env_diff.added == {"PYTEST_ADDOPTS": "-x"}

    def test_different_commands_are_not_a_transition(self):
        before = _run(command="python -m pytest tests -q", env={}, exit_code=1)
        after = _run(command="python -m pytest tests -x", env={"PYTHONPATH": "b"}, exit_code=0)

        assert detect_env_fixes([before, after]) == []
