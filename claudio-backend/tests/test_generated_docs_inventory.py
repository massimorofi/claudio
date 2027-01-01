"""Inventory gate over the manifest of code-generated docs.

``tests/helpers/generated_docs.py`` is the single list of every ``docs/`` file
whose content mirrors tool/schema output from code. For each entry this test
asserts:

* the doc path exists on disk;
* its source module imports (in-process, no subprocess, no shell-out);
* the renderer/differ pair are callables wired to the generic helper;

and, for ``docs/edit_tool.md`` specifically, that the doc currently renders
identical to the registry (empty unified diff).

The last section is the *completeness guard*: it scans ``docs/`` for any file
that carries the generator banner or otherwise mirrors registry/tool schema
output, and fails when such a file has no manifest entry. A new generated doc
therefore cannot ship without a sync test, because shipping it without an entry
turns this gate red instead of leaving it silently un-covered.
"""
from __future__ import annotations

import re
import sys
from collections.abc import Iterable, Mapping
from importlib import import_module
from pathlib import Path
from typing import Callable

import pytest

# Import the helper regardless of pytest import mode / rootdir.
_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from helpers import schema_sync  # noqa: E402
from helpers.generated_docs import (  # noqa: E402
    GENERATED_DOCS,
    REPO_ROOT,
    entries,
    entry_for,
)

DOC_KEYS = sorted(GENERATED_DOCS)


def test_manifest_is_non_empty_and_seeded_with_the_edit_tool_doc() -> None:
    assert GENERATED_DOCS, "the generated-docs manifest must not be empty"
    assert "docs/edit_tool.md" in GENERATED_DOCS
    entry = entry_for("docs/edit_tool.md")
    assert entry.tool == schema_sync.EDIT_TOOL_NAME
    assert entry.source_module == "claudio_core.tools.registry"


def test_manifest_is_keyed_by_doc_path() -> None:
    assert set(GENERATED_DOCS) == {entry.doc for entry in entries()}


@pytest.mark.parametrize("doc", DOC_KEYS)
def test_manifest_doc_path_exists(doc: str) -> None:
    entry = entry_for(doc)
    path = entry.path
    assert path.is_absolute()
    assert path.is_relative_to(REPO_ROOT)
    assert path.is_file(), f"manifest entry {doc!r} points at a missing file: {path}"


@pytest.mark.parametrize("doc", DOC_KEYS)
def test_manifest_source_module_imports(doc: str) -> None:
    """The source module is imported in-process; nothing is spawned."""
    module = entry_for(doc).import_source()
    assert module.__name__ == entry_for(doc).source_module
    assert hasattr(module, "TOOL_FUNCTIONS")
    assert entry_for(doc).tool in module.TOOL_FUNCTIONS
    assert entry_for(doc).tool in module.TOOL_META


@pytest.mark.parametrize("doc", DOC_KEYS)
def test_manifest_entry_wires_the_generic_api(doc: str) -> None:
    entry = entry_for(doc)
    assert callable(entry.renderer)
    assert callable(entry.differ)
    # The manifest reuses the generic renderer/differ, not a bespoke copy.
    assert entry.renderer is schema_sync.render_expected_doc
    assert entry.differ is schema_sync.diff_generated_doc


@pytest.mark.parametrize("doc", DOC_KEYS)
def test_manifest_doc_renders_identical(doc: str) -> None:
    """Every generated doc matches its in-process render (empty unified diff)."""
    entry = entry_for(doc)
    diff = entry.diff()
    assert not diff, f"{doc} drifted from {entry.source_module}:\n" + "\n".join(diff)


def test_edit_tool_doc_renders_identical() -> None:
    """Explicit gate for docs/edit_tool.md: the render equals the file exactly."""
    entry = entry_for("docs/edit_tool.md")
    on_disk = entry.path.read_text(encoding="utf-8")
    assert entry.render(on_disk) == on_disk
    assert entry.diff() == []
    assert schema_sync.sync_diff(entry.tool, entry.path) == []


def test_manifest_never_shells_out() -> None:
    """Neither the manifest nor the generic helper spawns an external process."""
    for name in ("generated_docs.py", "schema_sync.py"):
        text = (_TESTS_DIR / "helpers" / name).read_text(encoding="utf-8")
        for banned in ("subprocess", "check_output", "Popen", "os.system"):
            assert banned not in text, f"{banned!r} found in helpers/{name}"



# ---------------------------------------------------------------------------
# completeness guard: a generated doc cannot ship without a manifest entry
# ---------------------------------------------------------------------------
#
# Everything above checks the manifest against the files it names. That is only
# half the contract: a doc that mirrors registry output but was never added to
# ``GENERATED_DOCS`` would be checked by nobody and still look green. The gate
# below closes that hole by scanning ``docs/`` in the other direction — from
# file to manifest — so an unlisted generated doc fails the run.
#
# Detection is deliberately conservative and line-anchored: a banner must start
# the line (after markdown quoting/bullets/bold markers), because the word
# "generated" appears in ordinary prose in several hand-written docs.

#: Directory the guard scans for generated docs.
DOCS_DIR = REPO_ROOT / "docs"

#: Markdown decoration a banner line may be prefixed with (quote, bullet, bold).
_BANNER_PREFIX = r"[>\-*\s]*"

#: Line-anchored banners that declare "this text is generated from code".
#:
#: Each item is ``(human-readable reason, compiled pattern)``; the reason is
#: what the failure message prints, so it must name the signal that fired.
GENERATOR_BANNERS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "provenance banner `Source: <code file>`",
        re.compile(_BANNER_PREFIX + r"source:\s*`?[\w./-]+\.(py|pyi|rs|go|ts|js)\b", re.I),
    ),
    (
        "generated-from banner",
        re.compile(_BANNER_PREFIX + r"(generated from|generated by)\b", re.I),
    ),
    (
        "auto-generated banner",
        re.compile(
            _BANNER_PREFIX + r"(auto-?generated|automatically generated)\b", re.I
        ),
    ),
    (
        "do-not-edit banner",
        re.compile(_BANNER_PREFIX + r"do not (manually )?edit\b", re.I),
    ),
)

#: How many leading lines of a file are examined for a generator banner.
#:
#: A banner declares provenance, so it lives in the document header. Scanning
#: only the header keeps a hand-written doc that *documents* the banners (the
#: standard itself, ``docs/testing.md``) from being mistaken for a generated one.
BANNER_SCAN_LINES = 20

#: Opening/closing line of a fenced markdown code block.
FENCE = re.compile(r"^\s*(?:```|~~~)")

#: A markdown table header with the code-derived parameter columns. A doc that
#: carries one is mirroring ``render_tool_schema`` output whether or not it says
#: so, so it belongs in the manifest.
PARAMETER_TABLE_HEADER = re.compile(
    r"^\s*\|.*\bparameter\b.*\btype\b.*\bdefault\b.*\|\s*$", re.I
)

#: An H1 of the form ``# `tool_name` ...`` — the heading the renderer owns.
H1_TOOL_NAME = re.compile(r"^\s*#\s+`([a-z_][a-z0-9_]*)`")


def _anchored(path: Path, anchor: Path) -> str:
    """``path`` rendered relative to ``anchor`` (posix, no leading ``./``)."""
    try:
        return path.relative_to(anchor).as_posix()
    except ValueError:
        return path.as_posix()


def registry_tool_names(manifest: Mapping[str, object] | None = None) -> set[str]:
    """Every tool name the manifest's source modules expose (imported in-process)."""
    manifest = GENERATED_DOCS if manifest is None else manifest
    modules = {
        getattr(entry, "source_module", None) for entry in manifest.values()
    }
    names: set[str] = set()
    for module_name in sorted(m for m in modules if m):
        try:
            module = import_module(module_name)
        except Exception:  # pragma: no cover - an unimportable module is its own bug
            continue
        names.update(getattr(module, "TOOL_FUNCTIONS", {}) or {})
    names.add(schema_sync.EDIT_TOOL_NAME)
    return names


def _prose_lines(text: str) -> list[tuple[int, str]]:
    """Lines that are *not* inside a fenced markdown code block: ``(index, line)``.

    A fenced block is sample content, not the document's own structure, so a
    banner or a parameter table shown as an example must not count.
    """
    out: list[tuple[int, str]] = []
    fenced = False
    for index, line in enumerate(text.splitlines()):
        if FENCE.match(line):
            fenced = not fenced
            continue
        if not fenced:
            out.append((index, line))
    return out


def generated_doc_reasons(text: str, tool_names: Iterable[str] = ()) -> list[str]:
    """Why ``text`` looks code-generated; empty list means "hand-written doc"."""
    tools = set(tool_names)
    reasons: list[str] = []

    def add(reason: str) -> None:
        if reason not in reasons:
            reasons.append(reason)

    for index, line in _prose_lines(text):
        if index < BANNER_SCAN_LINES:
            for reason, pattern in GENERATOR_BANNERS:
                if pattern.match(line):
                    add(reason)
        if line.strip() == schema_sync.PARAMETERS_HEADING:
            add(f"`{schema_sync.PARAMETERS_HEADING}` section (rendered from the registry)")
        if PARAMETER_TABLE_HEADER.match(line):
            add("code-derived parameter table header")
        heading = H1_TOOL_NAME.match(line)
        if heading and heading.group(1) in tools:
            add(f"H1 names registry tool `{heading.group(1)}`")
    return reasons


def scan_generated_docs(
    docs_dir: Path = DOCS_DIR, tool_names: Iterable[str] = ()
) -> dict[str, list[str]]:
    """Every file under ``docs_dir`` that looks code-generated: path -> reasons."""
    if not docs_dir.is_dir():  # pragma: no cover - a broken checkout, not a drift
        return {}
    found: dict[str, list[str]] = {}
    for path in sorted(docs_dir.rglob("*.md")):
        if not path.is_file():
            continue
        reasons = generated_doc_reasons(
            path.read_text(encoding="utf-8", errors="replace"), tool_names
        )
        if reasons:
            found[_anchored(path, docs_dir.parent)] = reasons
    return found


def unmanifested_generated_docs(
    manifest: Mapping[str, object] = GENERATED_DOCS, docs_dir: Path = DOCS_DIR
) -> list[tuple[str, list[str]]]:
    """Generated docs on disk that the manifest does not list, sorted by path."""
    found = scan_generated_docs(docs_dir, registry_tool_names(manifest))
    return sorted(
        (doc, reasons) for doc, reasons in found.items() if doc not in manifest
    )


def assert_manifest_is_complete(
    manifest: Mapping[str, object] = GENERATED_DOCS, docs_dir: Path = DOCS_DIR
) -> list[tuple[str, list[str]]]:
    """Fail if any generated doc under ``docs_dir`` is missing from ``manifest``."""
    missing = unmanifested_generated_docs(manifest, docs_dir)
    if missing:
        detail = "\n".join(
            f"  - {doc} ({'; '.join(reasons)})" for doc, reasons in missing
        )
        raise AssertionError(
            f"{len(missing)} code-generated doc(s) under {DOCS_DIR.name}/ are "
            "missing from the manifest in tests/helpers/generated_docs.py, so "
            "they have no sync test:\n"
            f"{detail}\n"
            "Add one GeneratedDoc entry per doc (see docs/testing.md); the doc "
            "content itself must be rendered in-process by "
            "tests/helpers/schema_sync.py, never captured from a subprocess."
        )
    return missing


def test_every_generated_doc_on_disk_is_in_the_manifest() -> None:
    """The completeness gate: no generated doc may ship without a sync test."""
    assert_manifest_is_complete()


def test_the_guard_actually_sees_the_generated_docs_on_disk() -> None:
    """Non-vacuity check: the scan finds the known generated doc, not nothing."""
    found = scan_generated_docs(DOCS_DIR, registry_tool_names())
    assert "docs/edit_tool.md" in found, (
        "the completeness guard detected no generated doc at all, which means "
        "it is vacuously green rather than actually guarding"
    )


def test_the_guard_leaves_hand_written_docs_alone() -> None:
    """Prose that merely mentions "generated" must not be flagged as generated."""
    listed = set(GENERATED_DOCS)
    found = scan_generated_docs(DOCS_DIR, registry_tool_names())
    assert set(found) <= listed, f"false positives: {sorted(set(found) - listed)}"


def test_a_doc_that_documents_the_banners_is_not_flagged(tmp_path: Path) -> None:
    """Showing a banner as an example must not make a doc itself generated.

    ``docs/testing.md`` is the standard for generated docs, so it quotes every
    banner and a sample parameter table. Banners are read from the document
    header only, and fenced code blocks are sample content, so this doc stays
    out of the manifest.
    """
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "testing.md").write_text(
        "# Testing code-generated docs\n\n"
        "The standard lives in `tests/helpers/schema_sync.py`.\n\n"
        "## The standard\n\n"
        "Any of these counts as a banner:\n\n"
        "```markdown\n"
        "Source: `claudio-core/src/claudio_core/tools/my_tool.py`\n"
        "Generated from `claudio_core.tools.registry`\n"
        "Auto-generated - do not edit by hand.\n"
        "```\n\n"
        "The table looks like:\n\n"
        "```\n"
        "| Parameter | Type | Default |\n"
        "```\n",
        encoding="utf-8",
    )
    assert unmanifested_generated_docs({}, docs) == []
    # The real standard doc is itself covered by this rule.
    assert "docs/testing.md" not in scan_generated_docs(DOCS_DIR, registry_tool_names())


def test_guard_flags_a_banner_doc_that_is_not_in_the_manifest(tmp_path: Path) -> None:
    """A doc carrying the banner but no manifest entry turns the gate red."""
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "new_tool.md").write_text(
        "# `new_tool` — brand new\n\nGenerated from `claudio_core.tools.registry`.\n",
        encoding="utf-8",
    )
    (docs / "hand_written.md").write_text(
        "# Notes\n\nThis prose mentions that reports are generated weekly.\n",
        encoding="utf-8",
    )
    missing = unmanifested_generated_docs({}, docs)
    assert [doc for doc, _ in missing] == ["docs/new_tool.md"]


def test_guard_flags_a_registry_table_without_a_banner(tmp_path: Path) -> None:
    """A doc mirroring schema output but carrying no banner is still caught."""
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "quiet.md").write_text(
        "# Quiet doc\n\n"
        f"{schema_sync.PARAMETERS_HEADING}\n\n"
        "| Parameter | Type | Default |\n| --- | --- | --- |\n| path | str | required |\n",
        encoding="utf-8",
    )
    missing = unmanifested_generated_docs({}, docs)
    assert [doc for doc, _ in missing] == ["docs/quiet.md"]


def test_guard_fails_when_a_manifest_entry_is_removed() -> None:
    """Negative case: dropping an entry from the manifest must fail the guard.

    This is the acceptance criterion for the gate itself — if the guard only
    ever passed, it would prove nothing about a doc that ships unlisted.
    """
    assert GENERATED_DOCS, "the manifest must be seeded for this check to mean anything"
    assert unmanifested_generated_docs() == []

    dropped = {
        doc: entry for doc, entry in GENERATED_DOCS.items() if doc != "docs/edit_tool.md"
    }
    assert len(dropped) == len(GENERATED_DOCS) - 1

    with pytest.raises(AssertionError) as excinfo:
        assert_manifest_is_complete(dropped)
    message = str(excinfo.value)
    assert "docs/edit_tool.md" in message
    assert "generated_docs.py" in message
