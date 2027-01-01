"""Byte-exact sync gate for every code-generated doc in the manifest.

``tests/helpers/generated_docs.py`` is the single list of ``docs/`` files whose
content mirrors tool/schema output that lives in code. This module turns that
manifest into exactly one test per entry: the expected text is rendered
in-process from the entry's own source module and compared byte-for-byte with
the committed file, so a failure prints the unified diff between the two.

Code is the source of truth. When a case below fails, the doc file is what must
be updated; the generator in ``claudio_core`` is never edited to match a stale
doc.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# Import the helper regardless of pytest import mode / rootdir (same bootstrap
# the sibling test modules use), so this file works when collected by path.
_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from helpers import schema_sync  # noqa: E402
from helpers.generated_docs import GENERATED_DOCS, entries  # noqa: E402

#: Name of the parametrized test below; the coverage gate matches on it.
SYNC_TEST = "test_generated_doc_matches_generator"

#: One collected case per manifest entry, ordered by doc path.
CASES = entries()

#: Readable test ids: the repo-relative doc path of each manifest entry.
CASE_IDS = [case.doc for case in CASES]

# --------------------------------------------------------------------------
# one test per code-generated doc
# --------------------------------------------------------------------------
@pytest.mark.parametrize("entry", CASES, ids=CASE_IDS)
def test_generated_doc_matches_generator(entry):
    """The committed doc is byte-identical to what its generator renders now.

    ``entry.render`` imports the entry's ``source_module`` in-process and
    rebuilds the expected text (H1 tool name + code-derived parameter table,
    prose carried over verbatim). The comparison is on raw bytes, so trailing
    whitespace, a missing final newline or a re-ordered table all fail. The
    failure message carries the unified diff between the render and the file.
    """
    doc_path = entry.path
    assert doc_path.is_file(), (
        f"{entry.doc} is listed in tests/helpers/generated_docs.py but is "
        "missing from the working tree"
    )

    actual_bytes = doc_path.read_bytes()
    actual_text = actual_bytes.decode("utf-8")
    expected_text = entry.render(actual_text)

    if expected_text.encode("utf-8") == actual_bytes:
        return

    # Prefer the manifest's own differ; fall back to a full-text diff so a
    # failure always prints something, even for a drift the differ ignores.
    diff = entry.diff() or schema_sync.diff_docs(
        expected_text,
        actual_text,
        fromfile=f"{entry.doc} (rendered from {entry.source_module})",
        tofile=f"{entry.doc} (on disk)",
    )
    assert expected_text.encode("utf-8") == actual_bytes, "\n".join(
        [
            "",
            f"{entry.doc} has drifted from {entry.source_module}.",
            f"Code is the source of truth: update {entry.doc} to the render "
            "below (never the generator).",
            "",
            *diff,
            "",
        ]
    )


# --------------------------------------------------------------------------
# coverage gate: the manifest and the collected cases are the same set
# --------------------------------------------------------------------------
def _base_name(item) -> str:
    """Undecorated test name of a collected item (parametrisation stripped)."""
    return getattr(item, "originalname", None) or item.name.split("[", 1)[0]


def test_manifest_is_fully_covered_by_collected_cases(request):
    """Every manifest entry has exactly one collected case here, and no more.

    Without this, adding a doc to the manifest and forgetting to wire it up
    (or a parametrisation that silently drops an entry) would still be green:
    the manifest would simply be checked partially and look fine.
    """
    assert GENERATED_DOCS, "the generated-docs manifest is empty"

    cases = [
        item
        for item in request.session.items
        if _base_name(item) == SYNC_TEST
    ]
    covered = {
        item.callspec.params["entry"] for item in cases if hasattr(item, "callspec")
    }

    # Manifest length == number of collected parametrized cases.
    assert len(cases) == len(GENERATED_DOCS), (
        f"expected {len(GENERATED_DOCS)} collected case(s) for the "
        f"{len(GENERATED_DOCS)} manifest entries, collected {len(cases)}: "
        f"{sorted(item.name for item in cases)}"
    )
    assert covered == set(CASES), (
        "the collected cases do not match the manifest: "
        f"missing {sorted(e.doc for e in set(CASES) - covered)}, "
        f"unexpected {sorted(e.doc for e in covered - set(CASES))}"
    )
    # Exactly one case per doc (no duplicate parametrisation of one entry).
    assert len({item.name for item in cases}) == len(cases)


__all__ = [
    "CASES",
    "CASE_IDS",
    "SYNC_TEST",
    "test_generated_doc_matches_generator",
    "test_manifest_is_fully_covered_by_collected_cases",
]
