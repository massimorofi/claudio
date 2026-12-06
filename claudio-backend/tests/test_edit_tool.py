"""Executor tool-surface tests for the surgical edit tool (``surgical_edit``).

The tool wires the ``claudio.surgical_edit`` primitive into the executor's
tool registry so executors can invoke it directly instead of writing ad-hoc
patch scripts. Covers: registration in the registry/inventory, the parameter
schema (path, old_string, new_string, optional expected_count, optional
dry_run), and a dry-run invocation that returns a diff without modifying the
file.
"""

import asyncio
import inspect
import sys
from pathlib import Path

# Tests live under claudio-backend/tests; the primitive under test lives in
# the root-level ``src/claudio`` package (same bootstrap as test_edit_core).
SRC = Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio_core.context import ToolContext  # noqa: E402
from claudio_core.settings import AppConfig  # noqa: E402
from claudio_core.tools.registry import (  # noqa: E402
    TOOL_FUNCTIONS,
    TOOL_META,
    select_tool_names,
    tool_inventory,
)

TOOL_NAME = "surgical_edit"
ORIGINAL = "alpha\nbeta\ngamma\n"


def _ctx(tmp_path):
    return ToolContext(
        config=AppConfig(),
        session_id="s1",
        workspace=tmp_path,
        approval_mode="off",
        db=None,
        run_id="r1",
    )


def _make(tmp_path, content=ORIGINAL, name="target.txt"):
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return path


def test_edit_tool_registered_in_executor_tool_registry():
    assert TOOL_NAME in TOOL_FUNCTIONS
    assert TOOL_NAME in TOOL_META
    assert TOOL_NAME in {item["name"] for item in tool_inventory()}
    assert select_tool_names([TOOL_NAME]) == [TOOL_NAME]


def test_edit_tool_is_selectable_and_serialized():
    meta = TOOL_META[TOOL_NAME]
    assert meta.name == TOOL_NAME
    assert meta.is_destructive is True
    assert meta.path_arg == "path"
    assert meta.concurrency == "state_mutating"


def test_edit_tool_schema_has_required_parameters():
    fn = TOOL_FUNCTIONS[TOOL_NAME]
    # The engine builds the model-facing schema from the signature minus ctx.
    params = {
        name: p
        for name, p in inspect.signature(fn).parameters.items()
        if name != "ctx"
    }
    assert set(params) == {"path", "old_string", "new_string", "expected_count", "dry_run"}
    for required in ("path", "old_string", "new_string"):
        assert params[required].default is inspect.Parameter.empty
    assert params["expected_count"].default == 1
    assert params["dry_run"].default is False


def test_edit_tool_has_stable_name_and_description():
    fn = TOOL_FUNCTIONS[TOOL_NAME]
    assert callable(fn)
    assert asyncio.iscoroutinefunction(fn)
    doc = inspect.getdoc(fn) or ""
    assert doc.strip()
    assert "dry_run" in doc


def test_edit_tool_dry_run_returns_diff_without_modifying_file(tmp_path):
    path = _make(tmp_path)
    ctx = _ctx(tmp_path)

    result = asyncio.run(
        TOOL_FUNCTIONS[TOOL_NAME](ctx, "target.txt", "beta", "BETA", dry_run=True)
    )

    assert result["ok"] is True
    assert result["error_kind"] is None
    assert result["dry_run"] is True
    assert result["changed"] is False
    assert "-beta" in result["diff"]
    assert "+BETA" in result["diff"]
    assert path.read_text(encoding="utf-8") == ORIGINAL


def test_edit_tool_applies_edit_and_reports_diff(tmp_path):
    path = _make(tmp_path)
    ctx = _ctx(tmp_path)

    result = asyncio.run(
        TOOL_FUNCTIONS[TOOL_NAME](ctx, "target.txt", "beta", "BETA")
    )

    assert result["ok"] is True
    assert result["changed"] is True
    assert "-beta" in result["diff"] and "+BETA" in result["diff"]
    assert path.read_text(encoding="utf-8") == "alpha\nBETA\ngamma\n"


def test_edit_tool_zero_match_returns_error_kind(tmp_path):
    path = _make(tmp_path)
    ctx = _ctx(tmp_path)

    result = asyncio.run(
        TOOL_FUNCTIONS[TOOL_NAME](ctx, "target.txt", "delta", "DELTA")
    )

    assert result["ok"] is False
    assert result["error_kind"] == "zero_match"
    assert result["diff"] == ""
    assert path.read_text(encoding="utf-8") == ORIGINAL


def test_edit_tool_multiple_matches_respects_expected_count(tmp_path):
    path = _make(tmp_path, content="x\nx\n")
    ctx = _ctx(tmp_path)

    ambiguous = asyncio.run(
        TOOL_FUNCTIONS[TOOL_NAME](ctx, "target.txt", "x", "y")
    )
    assert ambiguous["ok"] is False
    assert ambiguous["error_kind"] == "multiple_matches"
    assert path.read_text(encoding="utf-8") == "x\nx\n"

    both = asyncio.run(
        TOOL_FUNCTIONS[TOOL_NAME](ctx, "target.txt", "x", "y", expected_count=2)
    )
    assert both["ok"] is True
    assert both["occurrences"] == 2
    assert path.read_text(encoding="utf-8") == "y\ny\n"
