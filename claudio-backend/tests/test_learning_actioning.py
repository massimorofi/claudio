"""Terminal-state contract of the learning-application path.

Every execution of :func:`claudio_core.learning_memory.save_actioned_learning`
must terminate as exactly one of two states:

* ``applied`` — the learning reached project memory and the stored entry is
  handed back;
* ``failed`` — nothing was written and a concrete, non-empty ``reason``
  explains why.

There is no third, silent outcome: a run can never end "blocked" with neither
an applied improvement nor an explanation. Constructing a failed outcome
without a reason (or any status outside applied/failed) is rejected outright.
The terminal outcome is propagated into the workflow status/report output
(:mod:`claudio_core.learning_workflow`): a failed learning step displays the
concrete reason instead of a bare "blocked" state (workflow e09a9190).

Run:  PYTHONPATH=benchmark python -m pytest tests/test_learning_actioning.py -q
"""
from __future__ import annotations

import pytest

from claudio_core.db import Database
from claudio_core.learning import Learning
from claudio_core.learning_memory import (
    ACTION_APPLIED,
    ACTION_FAILED,
    LearningActionOutcome,
    list_actioned_learnings,
    save_actioned_learning,
)
from claudio_core.learning_workflow import (
    STEP_APPLIED,
    STEP_FAILED,
    WORKFLOW_BLOCKED,
    WORKFLOW_DONE,
    LearningWorkflowStep,
    build_learning_workflow_report,
    learning_step_from_outcome,
)

LEARNING_TEXT = "run pytest with PYTHONPATH=benchmark"


async def _open(tmp_path, name="claudio.db"):
    db = Database(tmp_path / name)
    await db.connect()
    return db


@pytest.mark.asyncio
async def test_learning_actioning_apply_success_terminates_applied(tmp_path):
    """A learning actioned against a done repository ends ``applied`` and the
    entry is durably retrievable for that repository scope."""
    db = await _open(tmp_path)
    try:
        outcome = await save_actioned_learning(
            db,
            repo="acme/app",
            learning=Learning(
                category="testing",
                title=LEARNING_TEXT,
                fix_applied=LEARNING_TEXT,
                validated=True,
            ),
            repo_status="done",
            session_id="s-1",
            run_id="r-1",
        )
        assert outcome.status == ACTION_APPLIED
        assert outcome.applied is True
        assert outcome.reason == ""
        assert outcome.entry is not None
        assert outcome.entry["repo_key"] == "acme/app"
        assert outcome.entry["title"] == LEARNING_TEXT
        assert outcome.entry["session_id"] == "s-1"
        assert outcome.entry["run_id"] == "r-1"

        entries = await list_actioned_learnings(db, repo="acme/app")
        assert [e["id"] for e in entries] == [outcome.entry["id"]]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_learning_actioning_failure_terminates_failed_with_explicit_reason(
    tmp_path,
):
    """A learning actioned against a not-yet-done repository ends ``failed``
    carrying a concrete reason, and nothing is written."""
    db = await _open(tmp_path)
    try:
        outcome = await save_actioned_learning(
            db,
            repo="acme/app",
            learning=LEARNING_TEXT,
            repo_status="running",
        )
        assert outcome.status == ACTION_FAILED
        assert outcome.applied is False
        assert isinstance(outcome.reason, str)
        assert outcome.reason.strip(), "a failed action must carry a non-empty reason"
        assert "running" in outcome.reason
        assert "done" in outcome.reason
        assert outcome.entry is None
        assert await list_actioned_learnings(db, repo="acme/app") == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_learning_actioning_unusable_repo_identity_fails_with_reason(tmp_path):
    """An empty repository identity cannot be scoped: the execution ends
    ``failed`` with the concrete reason instead of raising or vanishing."""
    db = await _open(tmp_path)
    try:
        outcome = await save_actioned_learning(
            db, repo="   ", learning=LEARNING_TEXT, repo_status="done"
        )
        assert outcome.status == ACTION_FAILED
        assert outcome.reason.strip()
        assert "identity" in outcome.reason
        assert outcome.entry is None
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_learning_actioning_invalid_payload_fails_with_reason(tmp_path):
    """An empty learning payload ends ``failed`` with an explicit reason."""
    db = await _open(tmp_path)
    try:
        outcome = await save_actioned_learning(
            db, repo="acme/app", learning="   ", repo_status="done"
        )
        assert outcome.status == ACTION_FAILED
        assert outcome.reason.strip()
        assert "learning" in outcome.reason
        assert await list_actioned_learnings(db, repo="acme/app") == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_learning_actioning_store_error_fails_with_reason(tmp_path):
    """A store write error is reported as ``failed`` with the underlying
    cause in the reason, never re-raised as a silent crash."""

    class _BrokenDB:
        conn = None

    outcome = await save_actioned_learning(
        _BrokenDB(), repo="acme/app", learning=LEARNING_TEXT, repo_status="done"
    )
    assert outcome.status == ACTION_FAILED
    assert outcome.reason.strip()
    assert "store write failed" in outcome.reason
    assert outcome.entry is None


def test_learning_actioning_silent_blocked_outcome_is_unconstructable():
    """The type itself forbids the old silent outcome: a failed action
    without a reason, and any status other than applied/failed (e.g. the
    former silent "blocked" end), are rejected at construction."""
    with pytest.raises(ValueError):
        LearningActionOutcome(status=ACTION_FAILED, reason="")
    with pytest.raises(ValueError):
        LearningActionOutcome(status=ACTION_FAILED, reason="   ")
    with pytest.raises(ValueError):
        LearningActionOutcome(status="blocked", reason="no explanation")


@pytest.mark.asyncio
async def test_learning_actioning_workflow_regression(tmp_path):
    """Workflow e09a9190 regression: the code fix (aggregation and tests)
    succeeded but the learning could not be applied. The workflow status/
    report record must carry the concrete failure reason — never a bare
    "blocked" state with no explanation."""
    db = await _open(tmp_path)
    try:
        # The learning could not be applied: the repository was not done
        # when the planner actioned the learning.
        outcome = await save_actioned_learning(
            db,
            repo="acme/app",
            learning=Learning(
                category="testing",
                title=LEARNING_TEXT,
                fix_applied=LEARNING_TEXT,
                validated=True,
            ),
            repo_status="running",
            run_id="r-e09a9190",
        )
        assert outcome.status == ACTION_FAILED

        # The code fix itself verified: aggregation and tests green.
        report = build_learning_workflow_report(
            "e09a9190", code_fix_ok=True, learning_outcome=outcome
        )
        record = report.to_dict()

        assert record["workflow_id"] == "e09a9190"
        assert record["code_fix_ok"] is True
        assert record["status"] == WORKFLOW_BLOCKED
        # The learning step is failed and carries the concrete reason.
        assert record["learning"]["status"] == STEP_FAILED
        assert record["learning"]["reason"].strip(), (
            "a failed learning step must display the concrete reason, "
            "not a bare blocked state"
        )
        # The reason is the one produced by the learning-application path.
        assert record["learning"]["reason"] == outcome.reason
        # And it is propagated to the top-level workflow record.
        assert record["reason"].strip()
        assert record["reason"] == outcome.reason
        assert "running" in record["reason"]
        assert "done" in record["reason"]
        assert await list_actioned_learnings(db, repo="acme/app") == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_learning_actioning_workflow_report_applied_path(tmp_path):
    """When the learning lands, the workflow report is ``done``: the step
    is ``applied`` with the stored entry id and no failure reason."""
    db = await _open(tmp_path)
    try:
        outcome = await save_actioned_learning(
            db, repo="acme/app", learning=LEARNING_TEXT, repo_status="done"
        )
        assert outcome.status == ACTION_APPLIED
        record = build_learning_workflow_report(
            "wf-1", code_fix_ok=True, learning_outcome=outcome
        ).to_dict()
        assert record["status"] == WORKFLOW_DONE
        assert record["reason"] == ""
        assert record["learning"]["status"] == STEP_APPLIED
        assert record["learning"]["reason"] == ""
        assert record["learning"]["entry_id"] == outcome.entry["id"]
    finally:
        await db.close()


def test_learning_actioning_workflow_blocked_step_is_unconstructable():
    """The workflow view forbids the old bare state too: a failed step
    without a reason, and a ``blocked`` step status, are rejected at
    construction, so no report can lose the concrete failure reason."""
    with pytest.raises(ValueError):
        LearningWorkflowStep(status=STEP_FAILED, reason="")
    with pytest.raises(ValueError):
        LearningWorkflowStep(status="blocked", reason="no explanation")
    outcome = LearningActionOutcome(status=ACTION_FAILED, reason="store write failed")
    step = learning_step_from_outcome(outcome)
    assert step.failed is True
    assert step.reason == "store write failed"
