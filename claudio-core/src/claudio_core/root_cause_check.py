"""Root-cause pattern check for the executor's learning/validation logic.

A recurring failure mode in self-applied fixes: the diagnosis identifies the
root cause as a *manually rounded numeric constant* (e.g. a test asserted
``0.5417`` where the true value is the exact ratio ``13/24``), but the "fix"
keeps the same rounded constant and merely wraps it in a tolerance —
``pytest.approx(0.5417, abs=1e-4)``. The bug is still in the code; the fix
only hides it.

This module extracts the root-cause pattern from the diagnosis text and scans
the applied fix's changed code for it:

* the fix is **rejected** when the rounded constant persists anywhere in the
  changed code, even wrapped in a tolerance;
* the fix is **accepted** when the constant is gone — ideally replaced by the
  exact expression named in the diagnosis (e.g. ``13/24``).

Framework-free (like :mod:`claudio_core.learning`): pure text analysis, no
LLM call, no I/O.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)

# Decimal literals such as ``0.5417``.
_DECIMAL_RE = re.compile(r"\b\d+\.\d+\b")
# Integer ratio literals such as ``13/24`` (spaces tolerated).
_FRACTION_RE = re.compile(r"\b(\d+)\s*/\s*(\d+)\b")
# Words that mark a line as describing the rounding/hardcoding root cause.
_ROUND_HINT_RE = re.compile(
    r"round|hardcod|truncat|constant|approx|literal", re.IGNORECASE
)
# Tolerance wrappers that must NOT excuse a persisted rounded constant.
_TOLERANCE_RE = re.compile(
    r"approx|abs\s*=|rel\s*=|tolerance|\btol\b|epsilon|\beps\b", re.IGNORECASE
)


@dataclass
class RootCausePattern:
    """The rounded-constant pattern extracted from a bug diagnosis."""

    literal: str
    value: float
    decimals: int
    exact_expression: str | None = None


@dataclass
class RootCauseCheckResult:
    """Verdict of scanning a fix's changed code for the root-cause pattern."""

    accepted: bool
    reason: str
    pattern: RootCausePattern | None = None
    offenders: list[str] = field(default_factory=list)


def _line_of(text: str, pos: int) -> str:
    start = text.rfind("\n", 0, pos) + 1
    end = text.find("\n", pos)
    if end == -1:
        end = len(text)
    return text[start:end]


def _fractions_in(text: str) -> list[tuple[str, float]]:
    out: list[tuple[str, float]] = []
    for m in _FRACTION_RE.finditer(text):
        num, den = int(m.group(1)), int(m.group(2))
        if den:
            out.append((f"{num}/{den}", num / den))
    return out


def extract_root_cause_pattern(diagnosis: str) -> RootCausePattern | None:
    """Extract the rounded-constant root-cause pattern from a diagnosis.

    Returns the decimal literal that best looks like the root cause — scored
    by proximity to rounding/hardcoding wording and by matching an exact
    ratio named in the same diagnosis (``0.5417`` matches ``13/24`` because
    ``round(13/24, 4) == 0.5417``). Returns ``None`` when the diagnosis
    contains no numeric constant to key on.
    """
    if not diagnosis:
        return None
    fractions = _fractions_in(diagnosis)
    best: RootCausePattern | None = None
    best_score = -1
    for m in _DECIMAL_RE.finditer(diagnosis):
        literal = m.group(0)
        try:
            value = float(literal)
        except ValueError:
            continue
        decimals = len(literal.split(".", 1)[1])
        score = 0
        if _ROUND_HINT_RE.search(_line_of(diagnosis, m.start())):
            score += 2
        exact: str | None = None
        for expr, fval in fractions:
            if round(fval, decimals) == round(value, decimals):
                exact = expr
                score += 3
                break
        if score > best_score:
            best_score = score
            best = RootCausePattern(
                literal=literal,
                value=value,
                decimals=decimals,
                exact_expression=exact,
            )
    return best


def check_fix_against_root_cause(
    diagnosis: str,
    changed_code: str,
    pattern: RootCausePattern | None = None,
) -> RootCauseCheckResult:
    """Reject a fix whose changed code still contains the root-cause constant.

    ``diagnosis`` is the bug diagnosis / root-cause text, ``changed_code`` the
    code introduced by the applied fix. A persisted rounded constant is a
    rejection *even when wrapped in a tolerance* (``pytest.approx(0.5417,
    abs=1e-4)``); a fix that dropped the constant — e.g. using the exact
    ratio ``13/24`` — is accepted. When no pattern can be extracted the check
    is inert and accepts, so diagnoses without a numeric root cause never
    block a fix.
    """
    pat = pattern or extract_root_cause_pattern(diagnosis)
    if pat is None:
        return RootCauseCheckResult(
            accepted=True,
            reason="no numeric root-cause pattern in diagnosis; check inert",
        )
    offenders: list[str] = []
    wrapped_in_tolerance = False
    for line in (changed_code or "").splitlines():
        for m in _DECIMAL_RE.finditer(line):
            try:
                value = float(m.group(0))
            except ValueError:
                continue
            if value == pat.value:
                offenders.append(line.strip())
                if _TOLERANCE_RE.search(line):
                    wrapped_in_tolerance = True
                break
    if offenders:
        reason = (
            f"fix keeps the root-cause rounded constant {pat.literal}"
        )
        if pat.exact_expression:
            reason += f" instead of the exact expression {pat.exact_expression}"
        if wrapped_in_tolerance:
            reason += " even wrapped in a tolerance"
        reason += f": {offenders[0]}"
        return RootCauseCheckResult(
            accepted=False, reason=reason, pattern=pat, offenders=offenders
        )
    reason = f"root-cause constant {pat.literal} is absent from the fix"
    squeezed = (changed_code or "").replace(" ", "")
    if pat.exact_expression and pat.exact_expression in squeezed:
        reason += f"; replaced by the exact expression {pat.exact_expression}"
    return RootCauseCheckResult(accepted=True, reason=reason, pattern=pat)
