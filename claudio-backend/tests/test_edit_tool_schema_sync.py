"""Docs/registry sync gate for the edit tool schema.

``docs/edit_tool.md`` must document exactly what ``claudio_core/tools/
registry.py`` defines for ``surgical_edit``. The schema is rendered **in
process** — the registry module is imported directly and the tool function's
signature is introspected (see ``helpers/schema_sync.py``) — so this test
spawns no generator subprocess, captures no external output and never touches
the network.

Two directions are proven:

* the docs match the registry-rendered schema today (positive case);
* any drift between a rendered schema and the docs is reported (negative
  case, perturbed in memory — no file on disk is modified).
"""
from __future__ import annotations

import sys
from dataclasses import replace
from pathlib import Path

# Import the helper regardless of pytest import mode / rootdir: the tests
# directory is importable under the backend pyproject (pythonpath), but the
# evidence gate may run pytest from the repo root with the root pytest.ini.
_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from helpers.schema_sync import (  # noqa: E402
    DOC_PATH,
    Param,
    ToolSchema,
    diff_schema,
    parse_docs_schema,
    render_edit_tool_schema,
)


def test_edit_tool_schema_matches_docs() -> None:
    """The registry-rendered schema and docs/edit_tool.md are in sync."""
    rendered = render_edit_tool_schema()
    docs = parse_docs_schema(DOC_PATH.read_text(encoding="utf-8"))
    diffs = diff_schema(rendered, docs)
    assert not diffs, "docs/edit_tool.md drifted from the registry schema:\n" + "\n".join(
        f"- {line}" for line in diffs
    )


def test_rendered_schema_is_derived_from_the_registry() -> None:
    """The render really comes from the registry, not a hand-typed copy."""
    from claudio_core.tools import registry

    rendered = render_edit_tool_schema()
    assert rendered.tool == "surgical_edit"
    assert "surgical_edit" in registry.TOOL_FUNCTIONS
    # One entry per public parameter (signature minus the injected ctx),
    # in signature order.
    import inspect

    expected_names = [
        name
        for name in inspect.signature(registry.TOOL_FUNCTIONS["surgical_edit"]).parameters
        if name != "ctx"
    ]
    assert [p.name for p in rendered.parameters] == expected_names


def test_drift_is_detected() -> None:
    """Negative case: a perturbed rendered schema diffs against the real docs.

    Every perturbation is applied to the in-memory render — no file on disk
    is written — and each must produce at least one drift description.
    """
    docs = parse_docs_schema(DOC_PATH.read_text(encoding="utf-8"))
    rendered = render_edit_tool_schema()
    assert diff_schema(rendered, docs) == []  # baseline: in sync

    by_name = {p.name: p for p in rendered.parameters}

    perturbations: list[tuple[str, ToolSchema]] = [
        (
            "changed default",
            replace(
                rendered,
                parameters=tuple(
                    replace(p, default="2") if p.name == "expected_count" else p
                    for p in rendered.parameters
                ),
            ),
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
        ),
        (
            "dropped parameter",
            replace(
                rendered,
                parameters=tuple(p for p in rendered.parameters if p.name != "dry_run"),
            ),
        ),
        (
            "added parameter",
            replace(
                rendered,
                parameters=rendered.parameters + (Param("force", "bool", "False"),),
            ),
        ),
        (
            "reordered parameters",
            replace(rendered, parameters=tuple(reversed(rendered.parameters))),
        ),
        (
            "renamed tool",
            replace(rendered, tool="surgical_edit_v2"),
        ),
    ]

    assert len(perturbations) >= 4
    for label, perturbed in perturbations:
        diffs = diff_schema(perturbed, docs)
        assert diffs, f"drift not detected for perturbation: {label}"
        assert all(isinstance(line, str) and line for line in diffs)

    # Sanity: the perturbed schemas differ from the baseline render only in
    # memory — the on-disk docs and registry are untouched and still in sync.
    assert diff_schema(render_edit_tool_schema(), docs) == []
    assert by_name  # every public parameter was seen
