"""Integration test for the workflow-completion gate (improvement proposal #11).

A fix that makes the test suite green by hiding the root-cause rounded constant
behind a tolerance must NOT let the workflow be marked done. The gate folds the
root-cause pattern elimination check into the executor's fix-verification and
workflow-completion decision:

* ``pytest.approx(0.5417, abs=1e-4)`` against a rounded-constant root cause
  (``0.5417`` where the exact value is ``13/24``) leaves verification FAILED and
  the workflow not complete;
* a fix using the exact ratio ``13/24`` PASSES and completes the workflow.
"""
from __future__ import annotations

from claudio_core.validation import CompletionGate, evaluate_completion_gate

DIAGNOSIS = (
    "The cache hit ratio test failed. Root cause: the assertion hardcoded the "
    "manually rounded constant 0.5417 instead of the exact ratio 13/24, so the "
    "comparison drifted once the numerator changed."
)

# The "fix" that reproduces the root cause: the rounded constant survives, only
# wrapped in a tolerance so the test goes green.
REPRODUCING_FIX = (
    "def test_cache_hit_ratio():\n"
    '    assert acc.usage_totals("r1")["cache_hit_ratio"] == '
    "pytest.approx(0.5417, abs=1e-4)\n"
)

# The real fix: the exact ratio replaces the rounded constant.
ELIMINATING_FIX = (
    "def test_cache_hit_ratio():\n"
    '    assert acc.usage_totals("r1")["cache_hit_ratio"] == '
    "pytest.approx(13 / 24, abs=1e-4)\n"
)


def test_reproducing_fix_leaves_verification_failed():
    gate = evaluate_completion_gate(DIAGNOSIS, REPRODUCING_FIX)
    assert isinstance(gate, CompletionGate)
    assert gate.verification_ok is False
    assert gate.root_cause_ok is False
    assert gate.can_complete is False
    assert "0.5417" in gate.reason


def test_reproducing_fix_blocks_workflow_completion():
    # Even with green tests, a verified deliverable and a clear task list, the
    # workflow is not marked done because the root cause is still present.
    gate = evaluate_completion_gate(
        DIAGNOSIS,
        REPRODUCING_FIX,
        deliverable_ok=True,
        tests_passed=True,
        todos_done=True,
    )
    assert gate.can_complete is False
    assert any("root cause" in b for b in gate.blockers)


def test_eliminating_fix_passes_verification_and_completes():
    gate = evaluate_completion_gate(
        DIAGNOSIS,
        ELIMINATING_FIX,
        deliverable_ok=True,
        tests_passed=True,
        todos_done=True,
    )
    assert gate.verification_ok is True
    assert gate.root_cause_ok is True
    assert gate.can_complete is True
    assert gate.blockers == []


def test_failing_tests_still_block_even_with_exact_ratio():
    gate = evaluate_completion_gate(
        DIAGNOSIS,
        ELIMINATING_FIX,
        tests_passed=False,
    )
    assert gate.verification_ok is False
    assert gate.root_cause_ok is True
    assert gate.can_complete is False


def test_outstanding_todos_block_completion_even_when_root_cause_gone():
    gate = evaluate_completion_gate(
        DIAGNOSIS,
        ELIMINATING_FIX,
        todos_done=False,
    )
    assert gate.verification_ok is True
    assert gate.can_complete is False


def test_gate_is_inert_for_diagnosis_without_numeric_root_cause():
    gate = evaluate_completion_gate(
        "root cause: the systemd timer re-fired after the unit failed",
        "systemctl reset-failed foo.service\n",
    )
    assert gate.root_cause_ok is True
    assert gate.verification_ok is True
    assert gate.can_complete is True
