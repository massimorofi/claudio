"""Wiring: env-driven fail→green test runs become repo-scoped learnings.

Simulates the command-execution pipeline: a pytest invocation that fails at
collection, then the same invocation turning green once ``PYTHONPATH`` is
set. The wired recorder must persist exactly one repo-scoped learning
through the existing learnings store, carrying the test command, the env
delta and the before/after outcomes — and a repeated identical transition
must not add a second entry.

Run:  python -m pytest tests/test_env_fix_learning.py -q
"""
from __future__ import annotations

import pytest

from claudio_core.db import Database
from claudio_core.learning_memory import list_actioned_learnings
from learning.env_fix_learning import (
    FINGERPRINT_MARKER,
    LEARNING_CATEGORY,
    EnvFixLearningRecorder,
    fingerprint,
    format_env_delta,
)

PYTEST_CMD = "python -m pytest tests -q"
REPO = "acme/app"
FAIL_ENV: dict[str, str] = {}
GREEN_ENV = {"PYTHONPATH": "benchmark"}


async def _open(tmp_path):
    db = Database(tmp_path / "claudio.db")
    await db.connect()
    return db


class FakePipeline:
    """Stands in for the command-execution pipeline's run_command executor."""

    def __init__(self) -> None:
        self.script: list[tuple[int, str]] = []
        self.calls: list[tuple[str, dict]] = []

    def script_next(self, exit_code: int, stdout: str = "") -> None:
        self.script.append((exit_code, stdout))

    async def execute(self, command: str, env: dict | None = None) -> dict:
        self.calls.append((command, dict(env or {})))
        exit_code, stdout = self.script.pop(0)
        return {
            "ok": exit_code == 0,
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": "",
        }


async def _run_fail_then_green(recorder: EnvFixLearningRecorder) -> FakePipeline:
    """One transition: red collection, then green with PYTHONPATH set."""
    pipeline = FakePipeline()
    run = recorder.instrument(pipeline.execute)

    pipeline.script_next(2, "ERROR: collection failure: No module named 'benchmark'")
    first = await run(PYTEST_CMD, FAIL_ENV)
    assert first["ok"] is False and first["exit_code"] == 2

    pipeline.script_next(0, "12 passed in 0.42s")
    second = await run(PYTEST_CMD, GREEN_ENV)
    assert second["ok"] is True and second["exit_code"] == 0
    return pipeline


@pytest.mark.asyncio
async def test_fail_to_green_with_env_change_records_one_learning(tmp_path):
    db = await _open(tmp_path)
    try:
        recorder = EnvFixLearningRecorder(db, repo=REPO)
        await _run_fail_then_green(recorder)

        entries = await list_actioned_learnings(db, repo=REPO)
        assert len(entries) == 1
        entry = entries[0]
        assert entry["repo_key"] == REPO
        assert entry["category"] == LEARNING_CATEGORY
        # The learning carries the command, the env delta and both outcomes.
        assert PYTEST_CMD in entry["content"]
        assert "PYTHONPATH=benchmark" in entry["content"]
        assert "added PYTHONPATH=benchmark" in entry["content"]
        assert "fail" in entry["content"]
        assert "pass" in entry["content"]
        assert "fail -> pass" in entry["title"] or "fail -> pass" in entry["content"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_repeated_identical_transition_does_not_duplicate(tmp_path):
    db = await _open(tmp_path)
    try:
        recorder = EnvFixLearningRecorder(db, repo=REPO)
        await _run_fail_then_green(recorder)
        assert len(await list_actioned_learnings(db, repo=REPO)) == 1

        # Same transition again, through a fresh recorder (later process):
        # the fingerprint must deduplicate against the persisted learning.
        second_recorder = EnvFixLearningRecorder(db, repo=REPO)
        await _run_fail_then_green(second_recorder)

        entries = await list_actioned_learnings(db, repo=REPO)
        assert len(entries) == 1
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_learning_env_delta_matches_detection(tmp_path):
    """The persisted env delta is exactly the PYTHONPATH addition."""
    db = await _open(tmp_path)
    try:
        recorder = EnvFixLearningRecorder(db, repo=REPO)
        await _run_fail_then_green(recorder)

        detections = recorder.detector.detections
        assert len(detections) == 1
        assert detections[0].env_diff.added == {"PYTHONPATH": "benchmark"}
        assert detections[0].env_diff.removed == {}
        assert detections[0].env_diff.changed == {}

        entries = await list_actioned_learnings(db, repo=REPO)
        assert len(entries) == 1
        assert format_env_delta(detections[0]) in entries[0]["content"]
        fp = fingerprint(recorder.repo_key, detections[0])
        assert FINGERPRINT_MARKER.format(fp=fp) in entries[0]["content"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_fail_to_pass_without_env_change_records_nothing(tmp_path):
    """A green run with an identical env is not attributed to the environment."""
    db = await _open(tmp_path)
    try:
        recorder = EnvFixLearningRecorder(db, repo=REPO)
        pipeline = FakePipeline()
        run = recorder.instrument(pipeline.execute)

        pipeline.script_next(1, "1 failed")
        await run(PYTEST_CMD, GREEN_ENV)
        pipeline.script_next(0, "12 passed")
        await run(PYTEST_CMD, GREEN_ENV)

        assert await list_actioned_learnings(db, repo=REPO) == []
    finally:
        await db.close()
