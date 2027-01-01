"""Single manifest of the docs that are generated from code.

Every entry says: *this doc path mirrors tool/schema output that lives in this
source module, and this callable renders the expected text.* Adding a new
generated doc means adding one entry here — no new bespoke test file.

The renderer/differ pair themselves are the generic API in
``tests/helpers/schema_sync.py``: they import the source module in-process
(no spawned process, no shell-out) and compare the render with the file on disk.

Scope note: only docs that mirror **tool/schema output from code** belong here.
``docs/tui.md`` and ``docs/mcp-codegraph.md`` carry option tables too, but they
document operator configuration (``settings.py`` / MCP config entries), not the
tool registry, so they are out of scope for this manifest.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Callable

# Import the helper regardless of pytest import mode / rootdir (same bootstrap
# the test modules use), so the manifest works when imported by path.
_TESTS_DIR = Path(__file__).resolve().parents[1]
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from helpers import schema_sync  # noqa: E402

REPO_ROOT = schema_sync.REPO_ROOT

#: Signature of a renderer: ``(tool, doc_text) -> expected doc text``.
Renderer = Callable[..., str]
#: Signature of a differ: ``(tool, doc_path) -> unified diff lines``.
Differ = Callable[..., list[str]]


@dataclass(frozen=True)
class GeneratedDoc:
    """One code-generated doc: where it is, what generates it, how to check it."""

    #: Repo-relative doc path, e.g. ``docs/edit_tool.md``.
    doc: str
    #: Registry key whose schema the doc mirrors.
    tool: str
    #: Module the expected text is rendered from (imported in-process).
    source_module: str
    #: Builds the expected doc text from the source module.
    renderer: Renderer = schema_sync.render_expected_doc
    #: Compares the render with the file on disk; unified diff, empty == in sync.
    differ: Differ = schema_sync.diff_generated_doc

    @property
    def path(self) -> Path:
        """Absolute path of the documented file."""
        return REPO_ROOT / self.doc

    def import_source(self) -> ModuleType:
        """Import the source module in-process (no spawned process, no shell-out)."""
        return import_module(self.source_module)

    def render(self, doc_text: str) -> str:
        """Expected text of this doc, built from the source module."""
        return self.renderer(self.tool, doc_text)

    def diff(self) -> list[str]:
        """Unified diff between this doc on disk and its in-process render."""
        return self.differ(self.tool, self.path)


#: The manifest: doc path -> what generates it.
GENERATED_DOCS: dict[str, GeneratedDoc] = {
    entry.doc: entry
    for entry in (
        GeneratedDoc(
            doc="docs/edit_tool.md",
            tool=schema_sync.EDIT_TOOL_NAME,
            source_module="claudio_core.tools.registry",
        ),
    )
}


def entries() -> tuple[GeneratedDoc, ...]:
    """All manifest entries, ordered by doc path."""
    return tuple(GENERATED_DOCS[key] for key in sorted(GENERATED_DOCS))


def entry_for(doc: str) -> GeneratedDoc:
    """The manifest entry for ``doc`` (repo-relative path)."""
    return GENERATED_DOCS[doc]


__all__ = [
    "GeneratedDoc",
    "GENERATED_DOCS",
    "REPO_ROOT",
    "entries",
    "entry_for",
]
