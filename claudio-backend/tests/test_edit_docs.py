"""Docs gate for the surgical_edit tool documentation.

Asserts ``docs/edit_tool.md`` exists and documents the tool name plus every
parameter name as literal strings. The expected lists are hard-coded so no
registry import or schema introspection is needed.
"""
from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DOC_PATH = REPO_ROOT / "docs" / "edit_tool.md"

EXPECTED_TOOL_NAME = "surgical_edit"
EXPECTED_PARAMETERS = [
    "path",
    "old_string",
    "new_string",
    "expected_count",
    "dry_run",
]


def test_edit_docs_file_exists() -> None:
    assert DOC_PATH.is_file(), f"missing documentation file: {DOC_PATH}"


def test_edit_docs_documents_tool_and_parameters() -> None:
    text = DOC_PATH.read_text(encoding="utf-8")
    assert EXPECTED_TOOL_NAME in text, (
        f"docs/edit_tool.md does not mention the tool name "
        f"{EXPECTED_TOOL_NAME!r}"
    )
    for parameter in EXPECTED_PARAMETERS:
        assert parameter in text, (
            f"docs/edit_tool.md does not document parameter {parameter!r}"
        )
