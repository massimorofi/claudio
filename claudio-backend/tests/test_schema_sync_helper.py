"""Unit tests for the generic renderer/differ helper in ``helpers/schema_sync.py``.

The helper replaces the old edit-tool special case with one generic API:

* ``render_tool_schema(tool)`` / ``render_expected_doc(tool, doc_text)`` build
  the expected doc text in-process from ``claudio_core/tools/registry.py``;
* ``diff_docs`` / ``diff_generated_doc`` compare a render with the file on disk
  and return a unified diff on mismatch.

Every drift below is produced **in memory** — no file on disk is written, and
nothing here spawns a subprocess or shells out.
"""
from __future__ import annotations

import inspect
import sys
from dataclasses import replace
from pathlib import Path

# Import the helper regardless of pytest import mode / rootdir.
_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from helpers.schema_sync import (  # noqa: E402
    DOC_PATH,
    EDIT_TOOL_NAME,
    PARAMETERS_HEADING,
    Param,
    ToolSchema,
    diff_docs,
    diff_generated_doc,
    diff_schema,
    parse_docs_header,
    parse_docs_meanings,
    parse_docs_schema,
    render_edit_tool_schema,
    render_expected_doc,
    render_parameters_table,
    render_tool_schema,
    sync_diff,
)

EDIT_DOC_TEXT = DOC_PATH.read_text(encoding="utf-8")


# ---------------------------------------------------------------- renderer --
def test_render_tool_schema_is_generic_over_the_registry() -> None:
    """Any registered tool can be rendered, not just the edit tool."""
    from claudio_core.tools import registry

    for tool in ("surgical_edit", "read_file", "run_command", "web_search"):
        schema = render_tool_schema(tool)
        func = registry.TOOL_FUNCTIONS[tool]
        expected = [
            name for name in inspect.signature(func).parameters if name != "ctx"
        ]
        assert schema.tool == registry.TOOL_META[tool].name
        assert [p.name for p in schema.parameters] == expected


def test_render_tool_schema_derives_type_and_default() -> None:
    """Types and defaults come from the signature, in signature order."""
    schema = render_tool_schema(EDIT_TOOL_NAME)
    by_name = {p.name: p for p in schema.parameters}
    assert by_name["path"] == Param("path", "str", "required")
    assert by_name["expected_count"] == Param("expected_count", "int", "1")
    assert by_name["dry_run"] == Param("dry_run", "bool", "False")


def test_render_tool_schema_rejects_unknown_tool() -> None:
    try:
        render_tool_schema("no_such_tool")
    except KeyError:
        return
    raise AssertionError("unknown tool must not render")


def test_render_edit_tool_schema_is_the_edit_tool_instance() -> None:
    """The edit-tool convenience is exactly the generic call for that tool."""
    assert render_edit_tool_schema() == render_tool_schema(EDIT_TOOL_NAME)


def test_render_parameters_table_roundtrips_through_the_parser() -> None:
    """Rendered table text parses back to the same schema."""
    schema = render_tool_schema(EDIT_TOOL_NAME)
    meanings = parse_docs_meanings(EDIT_DOC_TEXT)
    table = render_parameters_table(schema, meanings)
    doc = f"# `{schema.tool}` — generated\n\n{PARAMETERS_HEADING}\n\n{table}\n"
    assert parse_docs_schema(doc) == schema
    assert parse_docs_header(doc) == ("Parameter", "Type", "Default", "Meaning")


def test_render_parameters_table_without_meanings_column() -> None:
    """A doc with only the code-derived columns renders without one."""
    schema = render_tool_schema(EDIT_TOOL_NAME)
    table = render_parameters_table(schema)
    assert table.splitlines()[0] == "| Parameter | Type | Default |"
    assert "`path`" in table and "required" in table


def test_render_expected_doc_is_identical_for_edit_tool() -> None:
    """docs/edit_tool.md currently renders identical (empty diff)."""
    assert render_expected_doc(EDIT_TOOL_NAME, EDIT_DOC_TEXT) == EDIT_DOC_TEXT


def test_render_expected_doc_only_owns_code_derived_lines() -> None:
    """Prose is carried over verbatim; only the table/H1 name are re-rendered."""
    rendered = render_expected_doc(
        EDIT_TOOL_NAME,
        EDIT_DOC_TEXT,
        schema=ToolSchema(
            tool="renamed_tool",
            parameters=(Param("only", "str", "required"),),
        ),
    )
    assert rendered != EDIT_DOC_TEXT
    # Hand-written prose survives untouched, the generated table does not.
    assert "## Dry-run behavior" in rendered
    assert "| `only` | `str` | required |" in rendered
    assert "`old_string`" not in rendered.split(PARAMETERS_HEADING)[1].split("##")[0]


# ------------------------------------------------------------------ differ --
def test_diff_docs_is_empty_for_equal_text() -> None:
    assert diff_docs("a\nb\n", "a\nb\n") == []


def test_diff_docs_returns_unified_diff_lines() -> None:
    lines = diff_docs("a\nchanged\n", "a\noriginal\n", fromfile="exp", tofile="disk")
    assert lines[0].startswith("--- exp")
    assert lines[1].startswith("+++ disk")
    assert any(line.startswith("@@") for line in lines)
    assert "-changed" in lines
    assert "+original" in lines


def test_diff_generated_doc_is_empty_for_edit_tool() -> None:
    assert diff_generated_doc(EDIT_TOOL_NAME, DOC_PATH) == []
    assert sync_diff() == []


def test_diff_generated_doc_reports_drift_as_a_unified_diff() -> None:
    """Negative case: a perturbed render diffs against the on-disk file."""
    rendered = render_tool_schema(EDIT_TOOL_NAME)
    perturbations: list[tuple[str, ToolSchema, str]] = [
        (
            "changed default",
            replace(
                rendered,
                parameters=tuple(
                    replace(p, default="2") if p.name == "expected_count" else p
                    for p in rendered.parameters
                ),
            ),
            "`2`",
        ),
        (
            "changed type",
            replace(
                rendered,
                parameters=tuple(
                    replace(p, type="Path") if p.name == "path" else p
                    for p in rendered.parameters
                ),
            ),
            "`Path`",
        ),
        # The diff runs render -> disk, so a parameter the render dropped shows
        # up as a disk-only (+) line and one it added as a render-only (-) line.
        ("dropped parameter", replace(
            rendered,
            parameters=tuple(p for p in rendered.parameters if p.name != "dry_run"),
        ), "+| `dry_run`"),
        (
            "added parameter",
            replace(rendered, parameters=rendered.parameters + (Param("force", "bool", "False"),)),
            "-| `force`",
        ),
        ("renamed tool", replace(rendered, tool="surgical_edit_v2"), "surgical_edit_v2"),
    ]

    assert len(perturbations) >= 4
    for label, perturbed, needle in perturbations:
        lines = diff_generated_doc(EDIT_TOOL_NAME, DOC_PATH, schema=perturbed)
        assert lines, f"no diff produced for perturbation: {label}"
        assert lines[0].startswith("--- docs/edit_tool.md")
        assert any(needle in line for line in lines), (
            f"{label!r} diff does not mention {needle!r}: {lines}"
        )

    # The on-disk doc and the live registry are untouched and still in sync.
    assert diff_generated_doc(EDIT_TOOL_NAME, DOC_PATH) == []


def test_diff_generated_doc_missing_section_raises() -> None:
    """A doc without the generated section is an error, not a silent pass."""
    from helpers.schema_sync import _table_line_span

    try:
        _table_line_span("# nothing here\n", PARAMETERS_HEADING)
    except ValueError:
        return
    raise AssertionError("missing section must raise")


# ------------------------------------------------- drift descriptions (kept) --
def test_diff_schema_still_describes_drift_in_words() -> None:
    docs = parse_docs_schema(EDIT_DOC_TEXT)
    rendered = render_tool_schema(EDIT_TOOL_NAME)
    assert diff_schema(rendered, docs) == []
    drifted = replace(
        rendered,
        parameters=tuple(
            replace(p, default="9") if p.name == "expected_count" else p
            for p in rendered.parameters
        ),
    )
    descriptions = diff_schema(drifted, docs)
    assert len(descriptions) == 1
    assert "expected_count" in descriptions[0]


# ------------------------------------------------------------- no shelling --
def test_helper_never_shells_out() -> None:
    """The generic API is in-process: no spawned process, no shell-out."""
    source = Path(__file__).resolve().parent / "helpers" / "schema_sync.py"
    text = source.read_text(encoding="utf-8")
    for banned in ("subprocess", "check_output", "Popen", "os.system"):
        assert banned not in text, f"{banned!r} found in {source}"
