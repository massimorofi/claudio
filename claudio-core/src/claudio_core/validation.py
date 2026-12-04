"""Workflow-completion gate: a fix must eliminate the root cause to finish.

The executor finalises a run by deciding whether the workflow is *done*. That
decision (see ``RunManager._finalize_completed``) folds together the fix's
verification result — did the tests pass, was a deliverable written and does it
verify — with the state of the task list. Until now a fix could be marked done
while it still reproduced the very pattern the diagnosis named as the root
cause: a test that "passes" only because a manually rounded constant was hidden
behind a tolerance (``pytest.approx(0.5417, abs=1e-4)`` where the true value is
the exact ratio ``13/24``) is a green run over an unfixed bug.

This module wires the root-cause pattern elimination check
(:func:`claudio_core.root_cause_check.check_fix_against_root_cause`) into that
decision. A workflow may be marked done only when:

* the fix's own verification passed (tests green, deliverable verified), and
* the applied fix no longer contains the root-cause pattern.

When the fix reproduces the root-cause constant the gate reports verification as
**failed**, so the run is not marked complete even though the test suite is
green. A fix that drops the constant — ideally replacing it with the exact
expression named in the diagnosis — clears the gate.

Framework-free (like :mod:`claudio_core.learning` and
:mod:`claudio_core.root_cause_check`): pure text analysis, no LLM call, no I/O.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from claudio_core.root_cause_check import (
    RootCauseCheckResult,
    check_fix_against_root_cause,
)

logger = logging.getLogger(__name__)


@dataclass
class CompletionGate:
    """Verdict of the workflow-completion gate for one applied fix."""

    can_complete: bool
    verification_ok: bool
    root_cause_ok: bool
    reason: str
    root_cause: RootCauseCheckResult | None = None
    blockers: list[str] = field(default_factory=list)


def evaluate_completion_gate(
    diagnosis: str,
    changed_code: str,
    *,
    deliverable_ok: bool = True,
    tests_passed: bool = True,
    todos_done: bool = True,
) -> CompletionGate:
    """Decide whether a workflow may be marked done after a fix.

    ``diagnosis`` is the bug diagnosis / root-cause text, ``changed_code`` the
    code the fix introduced. ``deliverable_ok`` / ``tests_passed`` carry the
    fix's own verification outcome (the same signals the executor already
    computes when it finalises a run) and ``todos_done`` whether the task list
    is clear.

    The root-cause elimination check is layered on top: even when the fix's
    tests are green, a fix that keeps the rounded root-cause constant (e.g.
    ``pytest.approx(0.5417, abs=1e-4)``) fails verification here and blocks
    completion. A fix that replaced the constant with the exact expression
    (``13/24``) passes. When the diagnosis has no numeric root-cause pattern the
    check is inert and never blocks a legitimate fix.
    """
    root_cause = check_fix_against_root_cause(diagnosis, changed_code)
    root_cause_ok = root_cause.accepted

    blockers: list[str] = []
    if not tests_passed:
        blockers.append("fix verification failed: tests did not pass")
    if not deliverable_ok:
        blockers.append("fix verification failed: deliverable did not verify")
    if not root_cause_ok:
        blockers.append(f"fix reproduces the root cause: {root_cause.reason}")

    verification_ok = tests_passed and deliverable_ok and root_cause_ok
    can_complete = verification_ok and todos_done
    if not can_complete and todos_done is False:
        blockers.append("workflow not complete: outstanding todos remain")

    if blockers:
        reason = "; ".join(blockers)
        logger.info("completion gate blocked the fix: %s", reason)
    else:
        reason = "fix verified and root-cause pattern eliminated"

    return CompletionGate(
        can_complete=can_complete,
        verification_ok=verification_ok,
        root_cause_ok=root_cause_ok,
        reason=reason,
        root_cause=root_cause,
        blockers=blockers,
    )


__all__ = ["CompletionGate", "evaluate_completion_gate"]
