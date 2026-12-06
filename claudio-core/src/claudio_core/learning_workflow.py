"""Workflow status/report view of the learning-application step.

The learning-application path
(:func:`claudio_core.learning_memory.save_actioned_learning`) always
terminates as exactly one of two states: ``applied`` or ``failed`` with a
concrete, non-empty reason. This module propagates that terminal outcome
into the *workflow* status/report output: a failed learning step is
reported as ``failed`` carrying the concrete reason, so the workflow
record explains *why* learning did not land instead of showing a bare
``blocked`` state with no explanation (the workflow e09a9190 defect: the
code fix — aggregation and tests — succeeded, learning could not be
applied, and the record said only "blocked").

Design rules, mirroring :mod:`claudio_core.learning_memory`:

* The learning step has exactly two terminal states, ``applied`` and
  ``failed``; the old bare ``blocked`` step state is unconstructable.
* A failed learning step must carry a non-empty ``reason`` at
  construction time, so no report can lose the explanation.
* The overall workflow status stays ``blocked`` when learning failed
  (the workflow genuinely did not fully complete), but its ``reason``
  is the concrete propagated failure reason, never empty.

Framework-free (like :mod:`claudio_core.learning` and
:mod:`claudio_core.validation`): pure mapping over the outcome dataclass,
no I/O, no LLM call.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from claudio_core.learning_memory import (
    ACTION_APPLIED,
    ACTION_FAILED,
    LearningActionOutcome,
)

#: Learning step terminal state: the learning reached project memory.
STEP_APPLIED = ACTION_APPLIED

#: Learning step terminal state: nothing was applied and ``reason`` says why.
STEP_FAILED = ACTION_FAILED

#: Overall workflow states surfaced in the status/report output.
WORKFLOW_DONE = "done"
WORKFLOW_BLOCKED = "blocked"


@dataclass(frozen=True)
class LearningWorkflowStep:
    """The learning step as reported in the workflow status output.

    Exactly one of the two terminal states is ever produced:
    :data:`STEP_APPLIED` (with the stored ``entry_id``) or
    :data:`STEP_FAILED` (with a concrete, non-empty ``reason``). The
    former bare ``blocked`` step is rejected at construction, so a
    failed learning step can never be reported without its reason.
    """

    status: str
    reason: str = ""
    entry_id: int | None = None

    def __post_init__(self) -> None:
        if self.status not in (STEP_APPLIED, STEP_FAILED):
            raise ValueError(
                "learning workflow step status must be "
                f"{STEP_APPLIED!r} or {STEP_FAILED!r}, got {self.status!r}"
            )
        if self.status == STEP_FAILED and not (self.reason or "").strip():
            raise ValueError(
                "a failed learning workflow step must carry a non-empty reason"
            )

    @property
    def failed(self) -> bool:
        return self.status == STEP_FAILED

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason, "entry_id": self.entry_id}


def learning_step_from_outcome(outcome: LearningActionOutcome) -> LearningWorkflowStep:
    """Project a learning-application outcome onto the workflow step record.

    The concrete failure reason produced by the learning-application path
    is propagated verbatim into the step, so the workflow report shows
    *why* the learning did not land instead of a bare state.
    """
    if outcome.applied:
        entry_id = None
        if isinstance(outcome.entry, dict):
            raw_id = outcome.entry.get("id")
            if raw_id is not None:
                entry_id = int(raw_id)
        return LearningWorkflowStep(status=STEP_APPLIED, entry_id=entry_id)
    return LearningWorkflowStep(status=STEP_FAILED, reason=outcome.reason)


@dataclass(frozen=True)
class LearningWorkflowReport:
    """Workflow status/report record including the learning step.

    ``status`` is the overall workflow state (``done`` or ``blocked``)
    and ``reason`` explains any non-``done`` state: when the learning
    step failed, the concrete propagated reason is always present and
    non-empty.
    """

    workflow_id: str
    status: str
    code_fix_ok: bool
    learning: LearningWorkflowStep
    reason: str = ""
    notes: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.status not in (WORKFLOW_DONE, WORKFLOW_BLOCKED):
            raise ValueError(
                f"workflow status must be {WORKFLOW_DONE!r} or "
                f"{WORKFLOW_BLOCKED!r}, got {self.status!r}"
            )
        if self.status == WORKFLOW_BLOCKED and not (self.reason or "").strip():
            raise ValueError(
                "a blocked workflow report must carry a non-empty reason"
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "workflow_id": self.workflow_id,
            "status": self.status,
            "code_fix_ok": self.code_fix_ok,
            "learning": self.learning.to_dict(),
            "reason": self.reason,
            "notes": list(self.notes),
        }


def build_learning_workflow_report(
    workflow_id: str,
    *,
    code_fix_ok: bool,
    learning_outcome: LearningActionOutcome,
) -> LearningWorkflowReport:
    """Build the workflow status/report record for one fixed-and-learned run.

    ``code_fix_ok`` carries the code-fix verification (aggregation and
    tests green). ``learning_outcome`` is the terminal outcome of the
    learning-application path; its concrete failure reason (when any)
    is propagated into both the learning step and the overall report
    reason, so a failed learning step never displays as a bare state.
    """
    step = learning_step_from_outcome(learning_outcome)
    if step.failed:
        return LearningWorkflowReport(
            workflow_id=workflow_id,
            status=WORKFLOW_BLOCKED,
            code_fix_ok=code_fix_ok,
            learning=step,
            reason=step.reason,
        )
    if not code_fix_ok:
        return LearningWorkflowReport(
            workflow_id=workflow_id,
            status=WORKFLOW_BLOCKED,
            code_fix_ok=False,
            learning=step,
            reason="workflow not complete: the code fix did not verify",
        )
    return LearningWorkflowReport(
        workflow_id=workflow_id,
        status=WORKFLOW_DONE,
        code_fix_ok=True,
        learning=step,
        reason="",
    )


__all__ = [
    "LearningWorkflowReport",
    "LearningWorkflowStep",
    "STEP_APPLIED",
    "STEP_FAILED",
    "WORKFLOW_BLOCKED",
    "WORKFLOW_DONE",
    "build_learning_workflow_report",
    "learning_step_from_outcome",
]
