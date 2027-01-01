"""Inventory gate over the manifest of code-generated docs.

``tests/helpers/generated_docs.py`` is the single list of every ``docs/`` file
whose content mirrors tool/schema output from code. For each entry this test
asserts:

* the doc path exists on disk;
* its source module imports (in-process, no subprocess, no shell-out);
* the renderer/differ pair are callables wired to the generic helper;

and, for ``docs/edit_tool.md`` specifically, that the doc currently renders
identical to the registry (empty unified diff).
"""
from __future__ import annotations

import sys
from pathlib import Path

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
