"""Detect environment-driven fixes between consecutive test-command runs.

Agents frequently fix a failing test invocation by changing the environment
rather than the code — the canonical case being a missing ``PYTHONPATH`` entry
that turns ``python -m pytest`` from red to green once exported. This module
inspects a stream of consecutive test-command executions and reports exactly
those fail→pass transitions that are attributable to an environment delta:
the failing run, the passing run and the key-level difference between their
environments.

Attribution rules:

- Only *consecutive* runs are compared, and only runs of the *same* command:
  a different command is a different invocation, not the same run turning
  green.
- A transition is detected only when the earlier run failed (non-zero exit
  code) and the later run passed (exit code 0).
- The env delta must be non-empty. A fail→pass transition with an identical
  environment is deliberately **not** attributed to an environment change —
  something else (a code edit, a flaky test) fixed it, and claiming the env
  would poison downstream learning.

The typed result (:class:`EnvFixDetection`) carries the command, the
:class:`EnvDiff` between the two runs and the before/after status, so callers
can persist or surface the finding without re-deriving anything.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

STATUS_PASS = "pass"
STATUS_FAIL = "fail"


@dataclass(frozen=True)
class TestRun:
    """One recorded execution of a test command."""

    command: str
    env: Mapping[str, str] = field(default_factory=dict)
    exit_code: int = 0

    @property
    def passed(self) -> bool:
        return self.exit_code == 0

    @property
    def status(self) -> str:
        return STATUS_PASS if self.passed else STATUS_FAIL


@dataclass(frozen=True)
class EnvDiff:
    """Key-level difference between two environment snapshots.

    ``added`` / ``removed`` map a key to its new / old value; ``changed`` maps
    a key present in both snapshots with differing values to
    ``(old_value, new_value)``.
    """

    added: Dict[str, str] = field(default_factory=dict)
    removed: Dict[str, str] = field(default_factory=dict)
    changed: Dict[str, Tuple[str, str]] = field(default_factory=dict)

    @property
    def is_empty(self) -> bool:
        return not (self.added or self.removed or self.changed)

    def as_dict(self) -> Dict[str, Dict[str, object]]:
        """JSON-friendly view of the delta."""
        return {
            "added": dict(self.added),
            "removed": dict(self.removed),
            "changed": {
                key: {"before": old, "after": new}
                for key, (old, new) in self.changed.items()
            },
        }


def diff_env(
    before: Mapping[str, str], after: Mapping[str, str]
) -> EnvDiff:
    """Return the key-level difference between two environment mappings."""
    added = {key: value for key, value in after.items() if key not in before}
    removed = {key: value for key, value in before.items() if key not in after}
    changed = {
        key: (before[key], after[key])
        for key in before.keys() & after.keys()
        if before[key] != after[key]
    }
    return EnvDiff(added=added, removed=removed, changed=changed)


@dataclass(frozen=True)
class EnvFixDetection:
    """Typed result: a failing test run turned green with an env delta.

    ``before_index`` / ``after_index`` are positions in the recorded run
    sequence (``-1`` when the pair was compared standalone).
    """

    command: str
    env_diff: EnvDiff
    before_status: str
    after_status: str
    before_index: int = -1
    after_index: int = -1


def detect_env_fix(
    before: TestRun,
    after: TestRun,
    before_index: int = -1,
    after_index: int = -1,
) -> Optional[EnvFixDetection]:
    """Compare one consecutive pair of runs; return a detection or ``None``.

    A detection requires: same command, ``before`` failed, ``after`` passed
    and a non-empty environment delta between the two runs.
    """
    if before.command != after.command:
        return None
    if before.passed or not after.passed:
        return None
    env_diff = diff_env(before.env, after.env)
    if env_diff.is_empty:
        return None
    return EnvFixDetection(
        command=after.command,
        env_diff=env_diff,
        before_status=before.status,
        after_status=after.status,
        before_index=before_index,
        after_index=after_index,
    )


class EnvFixDetector:
    """Streaming recorder of consecutive test runs.

    Feed runs in execution order with :meth:`record`; each call returns the
    detection produced by the transition into that run (or ``None``) and all
    detections are kept in :attr:`detections`.
    """

    def __init__(self) -> None:
        self._runs: List[TestRun] = []
        self._detections: List[EnvFixDetection] = []

    def record(self, run: TestRun) -> Optional[EnvFixDetection]:
        """Record one run and evaluate the transition from its predecessor."""
        detection: Optional[EnvFixDetection] = None
        if self._runs:
            detection = detect_env_fix(
                self._runs[-1],
                run,
                before_index=len(self._runs) - 1,
                after_index=len(self._runs),
            )
        self._runs.append(run)
        if detection is not None:
            self._detections.append(detection)
        return detection

    @property
    def runs(self) -> Tuple[TestRun, ...]:
        return tuple(self._runs)

    @property
    def detections(self) -> List[EnvFixDetection]:
        return list(self._detections)

    def reset(self) -> None:
        self._runs.clear()
        self._detections.clear()


def detect_env_fixes(runs: Sequence[TestRun]) -> List[EnvFixDetection]:
    """Scan a sequence of consecutive runs and return every env-fix detection."""
    detector = EnvFixDetector()
    for run in runs:
        detector.record(run)
    return detector.detections
