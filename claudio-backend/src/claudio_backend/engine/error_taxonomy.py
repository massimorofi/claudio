"""The single authoritative map of engine error code -> retryability.

Every engine error code the backend can surface on a ``run_failed`` event (or
raise as :class:`~claudio_backend.errors.EngineError`) is declared here exactly
once, with an explicit ``transient``/``permanent`` classification and a retry
hint. Before this module the mapping was duplicated -- and therefore drifting:

* the ADK engine classifier returned ``(code, True/False)`` literals;
* the run manager kept its own terminal-code set, its own ``(code, True/False)``
  classifier literals and private copies of the network-unreachable and residual
  oversized-stdout message markers;
* the stdout adapters answered retryability with a local
  ``retryable = code == "network_unreachable"`` expression, so a generic
  ``engine_error`` (documented as retryable) came out non-retryable there while
  the ADK engine returned it retryable.

Both consumers resolve through this table now: the engine classifier and the
run-manager classifier return ``is_retryable(code)``, the retry loop acts on
:func:`retryability_for_error`, the replan guard reads
:data:`TERMINAL_FAILURE_CODES`, and the message signatures live on their rows as
``message_markers``. A consumer that spells a code out next to a retryability
boolean is a second definition of it, which
``tests/engine/test_error_taxonomy.py`` fails on.

There is deliberately **no implicit default** in the table: every row states its
own :class:`Retryability` and :class:`UnknownEngineErrorCode` is raised for a code
that is missing, so a new error code has to be classified here instead of silently
inheriting a retryability.
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Any


class Retryability(str, Enum):
    """Whether an engine failure can succeed on a later attempt.

    ``TRANSIENT`` failures depend on state that can change between attempts
    (connectivity, provider load, a stream that produced nothing).
    ``PERMANENT`` failures are a property of the configuration or of the input and
    would repeat identically, so retrying them only loops.
    """

    TRANSIENT = "transient"
    PERMANENT = "permanent"


class UnknownEngineErrorCode(KeyError):
    """Raised when a code is missing from :data:`ERROR_RETRYABILITY`."""


@dataclass(frozen=True)
class ErrorTaxonomy:
    """One table row: a code, its explicit classification and a retry hint.

    ``retryability`` and ``replan_terminal`` are required so no row can inherit a
    default classification. ``message_markers`` are the lowercase substrings that
    identify this code in a raw provider/child-process message when the failure
    surfaces under a generic code; they live on the row so no consumer keeps a
    private copy of them.
    """

    code: str
    retryability: Retryability
    retry_hint: str
    replan_terminal: bool
    message_markers: tuple[str, ...] = ()

    @property
    def is_transient(self) -> bool:
        return self.retryability is Retryability.TRANSIENT

    @property
    def is_permanent(self) -> bool:
        return self.retryability is Retryability.PERMANENT

    @property
    def retryable(self) -> bool:
        """The boolean the retry loop consumes (transient -> retry)."""
        return self.is_transient


# ---------------------------------------------------------------------------
# The table: every engine error code, classified explicitly.
#
# ``replan_terminal`` marks the failures that replanning cannot fix -- the set the
# run manager consults before it replans in approval-off mode. It is a separate
# axis from ``retryability`` on purpose: ``engine_ended`` is permanent (a blind
# retry of the same stream reproduces nothing) yet still replannable, while
# ``max_turns_exceeded`` is not a blind-retry candidate but is exactly what the
# replan path exists to recover from.
#
# Adding a code anywhere in the engine requires adding its row here; the coverage
# test in tests/engine/test_error_taxonomy.py scans the consumer sources and fails
# on any unclassified code.
# ---------------------------------------------------------------------------

_T = Retryability.TRANSIENT
_P = Retryability.PERMANENT

ERROR_RETRYABILITY: dict[str, ErrorTaxonomy] = {
    row.code: row
    for row in (
        # -- transient: the next attempt can land on different state ----------
        ErrorTaxonomy(
            "network_unreachable", _T,
            "No route to the provider / connect timeout. Back off briefly and "
            "retry; the endpoint may come back.",
            replan_terminal=False,
            message_markers=("ehostunreach", "enetunreach", "etimedout",
                             "no internet route"),
        ),
        ErrorTaxonomy(
            "engine_error", _T,
            "Generic engine failure. Retry once with the same input before "
            "escalating; a timeout or an empty stdout stream lands here.",
            replan_terminal=False,
        ),
        ErrorTaxonomy(
            "llm_unavailable", _T,
            "The provider is rate-limiting (429), overloaded (503) or the "
            "connection timed out. Back off and retry; the next attempt may "
            "land on a healthy slot.",
            replan_terminal=False,
        ),
        ErrorTaxonomy(
            "engine_resume_stale", _T,
            "The persisted native session id no longer resolves. Drop the "
            "resume target and retry as a fresh run.",
            replan_terminal=False,
        ),
        ErrorTaxonomy(
            "stdout_overflow", _T,
            "Residual oversized-stdout failure: the shared subprocess runner "
            "truncates chatty child output instead of raising, so a leftover "
            "marker here is the child being noisy, not a bad configuration. "
            "Retry; do not terminalize it as a config error.",
            replan_terminal=False,
            message_markers=("stdout line exceeded", "runaway output"),
        ),
        # -- permanent: retrying reproduces the identical failure -------------
        ErrorTaxonomy(
            "engine_config_error", _P,
            "The provider rejected the model or endpoint. Fix the config; "
            "replanning would loop forever.",
            replan_terminal=True,
        ),
        ErrorTaxonomy(
            "engine_endpoint_unsupported", _P,
            "The configured endpoint does not speak this engine's protocol. "
            "Point at a compatible endpoint or select another engine.",
            replan_terminal=False,
        ),
        ErrorTaxonomy(
            "engine_unavailable", _P,
            "The engine binary is not present in this image. Install it or "
            "select another engine; a retry cannot make it appear.",
            replan_terminal=False,
        ),
        ErrorTaxonomy(
            "engine_reload_requires_restart", _P,
            "engine.kind changed at runtime. Restart/rebuild the backend "
            "instead of retrying the run.",
            replan_terminal=False,
        ),
        ErrorTaxonomy(
            "engine_ended", _P,
            "The engine process ended without producing a terminal event. "
            "Do not blind-retry the same stream; the manager replans instead.",
            replan_terminal=False,
        ),
        ErrorTaxonomy(
            "unknown_engine", _P,
            "CLAUDIO_ENGINE names an engine this build does not provide. Fix "
            "the selection; retrying cannot register a new engine.",
            replan_terminal=False,
        ),
        ErrorTaxonomy(
            "llm_auth_error", _P,
            "The credential was rejected (401/403/invalid api key). Rotate "
            "the key; approval-off mode would otherwise spin forever.",
            replan_terminal=True,
        ),
        ErrorTaxonomy(
            "input_rejected", _P,
            "The provider rejected the input itself (guardrail/tripwire). "
            "Change the prompt or attachments; an identical retry fails "
            "identically.",
            replan_terminal=True,
        ),
        ErrorTaxonomy(
            "context_overflow", _P,
            "Not a blind-retry candidate: the same bloated prompt overflows "
            "again. Hand off to overflow recovery (summarise, replace, restart).",
            replan_terminal=False,
        ),
        ErrorTaxonomy(
            "bad_resume_state", _P,
            "The stored resume state is corrupt. Start a fresh run instead of "
            "retrying the unreadable state.",
            replan_terminal=True,
        ),
        ErrorTaxonomy(
            "budget_exceeded", _P,
            "Session spend reached its budget. Raise the budget or stop; a "
            "retry only spends more.",
            replan_terminal=True,
        ),
        ErrorTaxonomy(
            "cancelled", _P,
            "A human cancelled the run. Never auto-retry a cancellation.",
            replan_terminal=True,
        ),
        ErrorTaxonomy(
            "max_turns_exceeded", _P,
            "The run hit its turn cap, so the same step would hit it again. "
            "Not a blind retry: replan with a different route and a fresh cap.",
            replan_terminal=False,
        ),
        ErrorTaxonomy(
            "internal_error", _P,
            "Unclassified backend failure. Terminalize the run and read the "
            "traceback; add a row here if it becomes a distinct code.",
            replan_terminal=False,
        ),
    )
}


def taxonomy_for(code: str) -> ErrorTaxonomy:
    """Return the table row for ``code``.

    Raises :class:`UnknownEngineErrorCode` for an unclassified code: there is no
    implicit default, so a new code cannot silently inherit a retryability.
    """
    try:
        return ERROR_RETRYABILITY[code]
    except KeyError:
        raise UnknownEngineErrorCode(
            f"engine error code {code!r} is not classified in "
            f"claudio_backend.engine.error_taxonomy; add it to ERROR_RETRYABILITY"
        ) from None


def is_transient(code: str) -> bool:
    """True when ``code`` is classified transient (may succeed on retry)."""
    return taxonomy_for(code).is_transient


def is_permanent(code: str) -> bool:
    """True when ``code`` is classified permanent (retry reproduces it)."""
    return taxonomy_for(code).is_permanent


def is_retryable(code: str) -> bool:
    """The single retryability answer every consumer must use for ``code``.

    This is the function the engine classifier and the run-manager classifier call
    instead of comparing ``code`` against their own literal sets.
    """
    return taxonomy_for(code).retryable


def retry_hint(code: str) -> str:
    """Human/operator-facing hint describing what to do about ``code``."""
    return taxonomy_for(code).retry_hint


def classify_message(message: object) -> str | None:
    """Return the code whose ``message_markers`` appear in ``message``.

    A failure can surface under a generic code (or from an engine that does not
    classify upstreams at all) while its message still carries a specific
    signature. Resolving the signature here keeps that knowledge in the table
    instead of in each consumer. Returns ``None`` when no marker matches.
    """
    text = str(message or "").lower()
    if not text:
        return None
    for row in ERROR_RETRYABILITY.values():
        if row.message_markers and any(m in text for m in row.message_markers):
            return row.code
    return None


def message_matches_code(message: object, code: str) -> bool:
    """True when ``message`` carries the signature the row of ``code`` declares."""
    return classify_message(message) == code


def is_retryable_message(message: object) -> bool:
    """True when a raw message matches a transient row of the table."""
    found = classify_message(message)
    return False if found is None else is_retryable(found)


def retryability_for_error(err: object) -> bool:
    """The one retryability answer for a ``run_failed`` error dict.

    Honours the ``retryable`` flag the engine already derived from this table, then
    falls back to the message signature so an error that surfaces under a generic
    code is still retried. A consumer that calls this holds no retryability
    knowledge of its own.
    """
    if not isinstance(err, dict):
        return False
    return bool(err.get("retryable", False)) or is_retryable_message(err.get("message"))


def retryability_for_emitted_code(code: object) -> bool:
    """Retryability for a code being written into a ``run_failed`` event.

    Codes the taxonomy does not know are never retried: an unclassified code is a
    taxonomy gap (the coverage test fails on it) and the safe answer for a gap is
    to stop rather than to loop. This is the only place the unknown case is
    answered, so no consumer carries a default of its own.
    """
    if isinstance(code, str) and code in ERROR_RETRYABILITY:
        return is_retryable(code)
    return False


def error_detail(code: str, message: str) -> dict[str, Any]:
    """Build the ``error`` payload of a ``run_failed`` event from the table.

    The payload shape is fixed by the contract (``code`` + ``message`` +
    ``retryable``); deriving it here means no consumer pairs a code literal with a
    retryability literal.
    """
    return {
        "code": code,
        "message": message,
        "retryable": retryability_for_emitted_code(code),
    }


TRANSIENT_ERROR_CODES = frozenset(
    code for code, row in ERROR_RETRYABILITY.items() if row.is_transient
)
PERMANENT_ERROR_CODES = frozenset(
    code for code, row in ERROR_RETRYABILITY.items() if row.is_permanent
)
ENGINE_ERROR_CODES = tuple(sorted(ERROR_RETRYABILITY))

#: Codes replanning cannot fix, derived from the rows that declare it. The single
#: definition of the "terminal failure" set every consumer must use.
TERMINAL_FAILURE_CODES = frozenset(
    code for code, row in ERROR_RETRYABILITY.items() if row.replan_terminal
)

#: code -> the lowercase message markers that identify it, derived from the rows.
MESSAGE_MARKERS: dict[str, tuple[str, ...]] = {
    row.code: row.message_markers for row in ERROR_RETRYABILITY.values()
    if row.message_markers
}


__all__ = [
    "Retryability",
    "UnknownEngineErrorCode",
    "ErrorTaxonomy",
    "ERROR_RETRYABILITY",
    "TRANSIENT_ERROR_CODES",
    "PERMANENT_ERROR_CODES",
    "TERMINAL_FAILURE_CODES",
    "MESSAGE_MARKERS",
    "ENGINE_ERROR_CODES",
    "taxonomy_for",
    "is_transient",
    "is_permanent",
    "is_retryable",
    "retry_hint",
    "classify_message",
    "message_matches_code",
    "is_retryable_message",
    "retryability_for_error",
    "retryability_for_emitted_code",
    "error_detail",
]
