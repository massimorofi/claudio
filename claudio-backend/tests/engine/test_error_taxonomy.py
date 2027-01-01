"""The engine error taxonomy is the single definition of code -> retryability.

Three things are pinned here:

1. ``ERROR_RETRYABILITY`` is non-empty and every row states its own
   transient/permanent classification, with no implicit default for a code that
   is missing from the table;
2. the two consumers -- the ADK stdout adapter and the run manager -- answer the
   retryability question identically, because both resolve through that table;
3. the run-manager module source carries no surviving local code->retryability
   literals: reverting it (or the adapter) to a private mapping fails the test.
"""
from __future__ import annotations

import inspect
import re
import sys
from pathlib import Path

import pytest

# ``tests/engine/`` is collected before the ``tests/`` modules, and
# ``runs/manager.py`` binds the runtime ``claudio`` package defensively at import
# (``try: from claudio import command_blocker`` -> ``None`` on failure). If this
# module were the first to import ``manager`` while the repo-root ``src`` tree is
# still off ``sys.path``, that ``None`` would be cached for the whole session and
# unrelated run-manager integration tests would fail. Mirror the bootstrap
# ``tests/conftest.py`` performs for the other source trees so the import order
# this file introduces is harmless.
_REPO_ROOT = Path(__file__).resolve().parents[3]
for _extra in (_REPO_ROOT / "src", _REPO_ROOT / "claudio-core" / "src"):
    if _extra.is_dir() and str(_extra) not in sys.path:
        sys.path.insert(0, str(_extra))

from claudio_backend.engine import adk_engine  # noqa: E402
from claudio_backend.engine import error_taxonomy as tax  # noqa: E402
from claudio_backend.runs import manager as run_manager  # noqa: E402

#: A code the table classifies transient (a later attempt can succeed).
TRANSIENT_CODE = "network_unreachable"
#: A code the table classifies permanent (a retry reproduces it identically).
PERMANENT_CODE = "llm_auth_error"


def _source(module) -> str:
    """The full source text of an imported module."""
    path = inspect.getsourcefile(module)
    assert path, f"no source file for {module!r}"
    return Path(path).read_text(encoding="utf-8")


def _referenced_codes() -> set[str]:
    """Every error code the two consumers spell out in their source.

    Collected from the classifiers (where a code is returned or assigned) and from
    the emission sites (where a code literal is written into an event payload or an
    ``EngineError``). Anything found here has to be classified by the table.
    """
    codes: set[str] = set()
    for src in (
        inspect.getsource(run_manager._error_code_for),
        inspect.getsource(adk_engine._classify_engine_error),
    ):
        codes |= set(re.findall(r'return\s+"([a-z_]+)"', src))
        codes |= set(re.findall(r'\bcode\s*=\s*"([a-z_]+)"', src))
    for src in (_source(run_manager), _source(adk_engine)):
        codes |= set(re.findall(r'"code":\s*"([a-z_]+)"', src))
        codes |= set(re.findall(r'EngineError\(\s*\n?\s*"([a-z_]+)"', src))
        codes |= set(re.findall(r'error_detail\(\s*\n?\s*"([a-z_]+)"', src))
    return codes


# ---------------------------------------------------------------------------
# 1. the table
# ---------------------------------------------------------------------------

def test_retryability_table_covers_every_error_code() -> None:
    table = tax.ERROR_RETRYABILITY
    assert table, "the retryability table must not be empty"

    for code, row in table.items():
        assert row.code == code, f"row keyed {code!r} declares code {row.code!r}"
        # An explicit transient/permanent value on every row -- never inherited.
        assert isinstance(row.retryability, tax.Retryability), (
            f"{code} has no explicit Retryability"
        )
        assert row.retryability in (
            tax.Retryability.TRANSIENT,
            tax.Retryability.PERMANENT,
        ), f"{code} has an unrecognised retryability {row.retryability!r}"
        assert row.retry_hint.strip(), f"{code} has no retry hint"
        assert isinstance(row.replan_terminal, bool), f"{code} lacks an explicit replan flag"

    # Every code lands in exactly one of the two derived sets.
    assert tax.TRANSIENT_ERROR_CODES | tax.PERMANENT_ERROR_CODES == set(table)
    assert not (tax.TRANSIENT_ERROR_CODES & tax.PERMANENT_ERROR_CODES)
    assert tax.TRANSIENT_ERROR_CODES and tax.PERMANENT_ERROR_CODES

    # No implicit default: an unclassified code raises instead of inheriting one.
    for unknown in ("", "not_an_engine_error_code", "ENGINE_ERROR"):
        with pytest.raises(tax.UnknownEngineErrorCode):
            tax.taxonomy_for(unknown)
        with pytest.raises(tax.UnknownEngineErrorCode):
            tax.is_retryable(unknown)

    # ...and the module cannot grow one silently: no defaulted lookup, no
    # DEFAULT_* constant the table could fall back to.
    src = _source(tax)
    assert not re.search(r"ERROR_RETRYABILITY\.get\(", src), (
        "the table must not be read through a defaulted .get() lookup"
    )
    assert not re.search(r"\bDEFAULT_[A-Z_]+\b", src), (
        "the taxonomy declares an implicit default retryability"
    )

    # Every code either consumer can emit or derive is classified.
    codes = _referenced_codes()
    assert len(codes) >= 8, f"the consumer scan found too few codes to be meaningful: {sorted(codes)}"
    missing = sorted(codes - set(table))
    assert not missing, f"error codes used by a consumer but absent from the table: {missing}"


# ---------------------------------------------------------------------------
# 2. both consumers resolve through the shared table
# ---------------------------------------------------------------------------

def test_adapter_and_runmanager_resolve_retryability_from_shared_table() -> None:
    assert tax.is_transient(TRANSIENT_CODE)
    assert tax.is_permanent(PERMANENT_CODE)

    for code, expected in ((TRANSIENT_CODE, True), (PERMANENT_CODE, False)):
        # Adapter path: the flag the stdout adapter writes into run_failed.
        adapter_error = adk_engine._failed("run-1", code, "boom")["data"]["error"]
        assert adapter_error["code"] == code
        assert adapter_error["retryable"] is expected, (
            f"adapter classified {code} retryability as {adapter_error['retryable']}"
        )

        # Run-manager path: the answer the retry loop acts on, fed the very dict
        # the adapter produced.
        manager_answer = run_manager._retryability(adapter_error)
        assert manager_answer is expected, (
            f"run manager classified {code} retryability as {manager_answer}"
        )

        # Identical through both, and identical to the table.
        assert adapter_error["retryable"] == manager_answer == tax.is_retryable(code)

    # The same exception classified by either consumer yields the same pair, so
    # neither one is carrying a private code->retryability mapping.
    auth_exc = RuntimeError("401 Unauthorized: invalid api key")
    adapter_pair = adk_engine._classify_engine_error(auth_exc)
    manager_pair = run_manager._classify_error(auth_exc)
    assert adapter_pair == manager_pair == (PERMANENT_CODE, False)
    assert adapter_pair[1] == tax.is_retryable(adapter_pair[0])

    # A transient message signature is answered from the table row in both places,
    # not from a marker tuple the run manager copied for itself.
    stale_code_error = {
        "code": "engine_config_error",
        "message": "connect EHOSTUNREACH 10.0.0.1: no route to provider",
        "retryable": False,
    }
    assert run_manager._retryability(stale_code_error) is True
    assert (
        run_manager._is_network_unreachable_error(stale_code_error)
        is tax.is_retryable_message(stale_code_error["message"])
        is True
    )
    assert tax.is_retryable(TRANSIENT_CODE) is True


# ---------------------------------------------------------------------------
# 3. the run manager keeps no local mapping
# ---------------------------------------------------------------------------

#: Each pattern is a way a consumer could re-introduce its own definition of
#: code -> retryability. The labels name the defect for the assertion message.
_LOCAL_MAPPING_PATTERNS: tuple[tuple[str, str], ...] = (
    (r'"retryable"\s*:\s*(?:True|False)', 'a "retryable": <bool> literal'),
    (r"\bretryable\s*=\s*(?:True|False)\b", "a retryable=<bool> argument"),
    (
        r'return\s+"[a-z_]+"\s*,\s*(?:True|False)',
        'a return ("<code>", <bool>) pair',
    ),
    (
        r"_TERMINAL_FAILURE_CODES\s*=\s*frozenset",
        "a local terminal-code frozenset",
    ),
    (
        r"_STDOUT_OVERFLOW_MARKERS|_NETWORK_UNREACHABLE_MARKERS",
        "a local message-marker tuple",
    ),
    (
        r'"ehostunreach"|"enetunreach"|"etimedout"|"no internet route"',
        "a copied network-unreachable marker",
    ),
    (
        r'"stdout line exceeded"|"runaway output"',
        "a copied stdout-overflow marker",
    ),
)


def _local_mapping_hits(source: str) -> list[str]:
    """The local-mapping defects present in ``source`` (empty means clean)."""
    return [
        label
        for pattern, label in _LOCAL_MAPPING_PATTERNS
        if re.search(pattern, source)
    ]


def test_run_manager_has_no_local_retryability_literals() -> None:
    src = _source(run_manager)
    assert _local_mapping_hits(src) == [], (
        "claudio_backend/runs/manager.py still defines retryability locally: "
        f"{_local_mapping_hits(src)}"
    )

    # The deletion is a real delegation, not a rename: the manager reads the table
    # and its terminal set *is* the table's derived set.
    assert "error_taxonomy" in src
    assert run_manager._TERMINAL_FAILURE_CODES is tax.TERMINAL_FAILURE_CODES
    for code in (TRANSIENT_CODE, PERMANENT_CODE):
        payload = tax.error_detail(code, "boom")
        assert run_manager._retryability(payload) is tax.is_retryable(code)

    # The adapter is held to the same bar, so the table stays the only definition.
    assert _local_mapping_hits(_source(adk_engine)) == [], (
        "claudio_backend/engine/adk_engine.py still defines retryability locally: "
        f"{_local_mapping_hits(_source(adk_engine))}"
    )

    # The detector has teeth: a consumer reverted to a local mapping fails it.
    reverted_manager = src + '\n_TERMINAL_FAILURE_CODES = frozenset({"llm_auth_error"})\n'
    assert _local_mapping_hits(reverted_manager)
    reverted_adapter = src + '\n_STDOUT_OVERFLOW_MARKERS = ("stdout line exceeded",)\n'
    assert _local_mapping_hits(reverted_adapter)
    reverted_pair = src + '\n    return "llm_auth_error", False\n'
    assert _local_mapping_hits(reverted_pair)
