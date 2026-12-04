"""Root-cause pattern check: a fix must not keep the rounded constant that
caused the bug, even wrapped in a tolerance.

Scenario under test: the diagnosis says the root cause was a manually rounded
numeric constant (``0.5417`` where the exact value is the ratio ``13/24``).
The validation logic must reject a fix that keeps ``0.5417`` (e.g.
``pytest.approx(0.5417, abs=1e-4)``) and accept a fix that replaces it with
the exact expression (``13/24``).
"""
from __future__ import annotations

import asyncio
import json

from claudio_core.learning import Learning, extract_learnings, validate_learning_fix
from claudio_core.root_cause_check import (
    check_fix_against_root_cause,
    extract_root_cause_pattern,
)

DIAGNOSIS = (
    "The cache hit ratio test failed. Root cause: the assertion hardcoded the "
    "manually rounded constant 0.5417 instead of the exact ratio 13/24, so the "
    "comparison drifted once the numerator changed."
)

REJECTED_FIX = (
    "def test_cache_hit_ratio():\n"
    '    assert acc.usage_totals("r1")["cache_hit_ratio"] == '
    "pytest.approx(0.5417, abs=1e-4)\n"
)

ACCEPTED_FIX = (
    "def test_cache_hit_ratio():\n"
    '    assert acc.usage_totals("r1")["cache_hit_ratio"] == '
    "pytest.approx(13 / 24, abs=1e-4)\n"
)


# ---- extraction ----------------------------------------------------------


def test_extract_root_cause_pattern_finds_rounded_constant_and_exact_ratio():
    pattern = extract_root_cause_pattern(DIAGNOSIS)
    assert pattern is not None
    assert pattern.literal == "0.5417"
    assert pattern.value == 0.5417
    assert pattern.decimals == 4
    assert pattern.exact_expression == "13/24"


def test_extract_root_cause_pattern_returns_none_without_numbers():
    assert extract_root_cause_pattern("root cause: a race between the timer and the unit") is None


# ---- reject: rounded constant persists (even under a tolerance) ----------


def test_fix_keeping_rounded_constant_with_tolerance_is_rejected():
    result = check_fix_against_root_cause(DIAGNOSIS, REJECTED_FIX)
    assert result.accepted is False
    assert "0.5417" in result.reason
    assert "tolerance" in result.reason
    assert result.offenders


def test_fix_keeping_rounded_constant_without_tolerance_is_rejected():
    code = 'assert acc.usage_totals("r1")["cache_hit_ratio"] == 0.5417\n'
    result = check_fix_against_root_cause(DIAGNOSIS, code)
    assert result.accepted is False


# ---- accept: exact expression replaces the constant ----------------------


def test_fix_using_exact_ratio_is_accepted():
    result = check_fix_against_root_cause(DIAGNOSIS, ACCEPTED_FIX)
    assert result.accepted is True
    assert "13/24" in result.reason


def test_check_is_inert_when_diagnosis_has_no_numeric_pattern():
    result = check_fix_against_root_cause(
        "root cause: the systemd timer re-fired after the unit failed",
        "systemctl reset-failed foo.service\n",
    )
    assert result.accepted is True


# ---- learning validation integration -------------------------------------


def test_validate_learning_fix_rejects_rounded_constant_fix():
    learning = Learning(
        category="testing",
        title="cache hit ratio assertion",
        root_cause=DIAGNOSIS,
        fix_applied=REJECTED_FIX,
        validated=True,
    )
    out = validate_learning_fix(learning)
    assert out.validated is False


def test_validate_learning_fix_accepts_exact_ratio_fix():
    learning = Learning(
        category="testing",
        title="cache hit ratio assertion",
        root_cause=DIAGNOSIS,
        fix_applied=ACCEPTED_FIX,
        validated=True,
    )
    out = validate_learning_fix(learning)
    assert out.validated is True


def test_extract_learnings_demotes_fix_that_keeps_root_cause_pattern(monkeypatch):
    items = [
        {
            "category": "testing",
            "title": "cache hit ratio assertion",
            "error_description": "assertion failed on cache_hit_ratio",
            "root_cause": DIAGNOSIS,
            "fix_applied": REJECTED_FIX,
            "validated": True,
            "critical": False,
        },
        {
            "category": "testing",
            "title": "cache hit ratio assertion (exact)",
            "error_description": "assertion failed on cache_hit_ratio",
            "root_cause": DIAGNOSIS,
            "fix_applied": ACCEPTED_FIX,
            "validated": True,
            "critical": False,
        },
    ]

    async def fake_completion(**kwargs):
        return json.dumps(items)

    monkeypatch.setattr(
        "claudio_core.learning.openai_chat_completion", fake_completion
    )

    from claudio_core.settings import AppConfig

    transcript = [
        {"type": "user", "content": "fix the flaky cache ratio test"},
        {"type": "assistant", "content": "patched the assertion"},
    ]
    learnings = asyncio.run(extract_learnings(transcript, AppConfig()))
    assert len(learnings) == 2
    by_title = {l.title: l for l in learnings}
    assert by_title["cache hit ratio assertion"].validated is False
    assert by_title["cache hit ratio assertion (exact)"].validated is True
