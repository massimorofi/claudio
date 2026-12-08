"""In-process schema sync between the tool registry and ``docs/edit_tool.md``.

The edit tool's documentation must track the registry's definition of
``surgical_edit``. This helper renders the schema **in-process** — it imports
``claudio_core.tools.registry`` directly and derives the schema from the
registered tool function's signature with ``inspect.signature`` — so there is
no generator subprocess and no captured external output anywhere in the flow.

Three pieces:

* :func:`render_edit_tool_schema` — the schema as the registry defines it
  (tool name plus one entry per public parameter: name, type, default).
* :func:`parse_docs_schema` — the schema as ``docs/edit_tool.md`` documents
  it (tool name from the H1, parameters from the ``## Parameters`` table).
* :func:`diff_schema` — a list of human-readable drift descriptions between
  the two; empty means in sync.

The negative case in the paired test perturbs a rendered schema *in memory*
(no file is touched) and shows :func:`diff_schema` reports the drift.
"""
from __future__ import annotations

import inspect
from dataclasses import dataclass
from pathlib import Path

# .../claudio-backend/tests/helpers/schema_sync.py -> repo root is 4 levels up.
REPO_ROOT = Path(__file__).resolve().parents[3]
DOC_PATH = REPO_ROOT / "docs" / "edit_tool.md"

#: Registry key of the edit tool documented by docs/edit_tool.md.
EDIT_TOOL_NAME = "surgical_edit"

#: First positional parameter of every registered tool function; it is
#: framework-injected context, not part of the tool's public schema.
_CONTEXT_ARG = "ctx"


@dataclass(frozen=True)
class Param:
    """One tool parameter as rendered from the registry signature."""

    name: str
    type: str
    default: str  # "required", or the literal repr of the default value


@dataclass(frozen=True)
class ToolSchema:
    """The rendered/documented shape of one tool."""

    tool: str
    parameters: tuple[Param, ...]


def _type_name(annotation: object) -> str:
    """Normalize a signature annotation to the short name the docs table uses."""
    if annotation is inspect.Parameter.empty:
        return "any"
    if isinstance(annotation, type):
        return annotation.__name__
    # ``from __future__ import annotations`` leaves them as strings.
    text = str(annotation).strip()
    return text.rsplit(".", 1)[-1] if text else "any"


def _default_repr(default: object) -> str:
    """Normalize a signature default to the docs table spelling."""
    if default is inspect.Parameter.empty:
        return "required"
    return repr(default)


def render_edit_tool_schema() -> ToolSchema:
    """Render the edit tool's schema by importing the registry in-process.

    Imports ``claudio_core.tools.registry`` (no subprocess, no network), looks
    up the registered tool function and derives the schema from its
    signature: every parameter after the injected ``ctx`` contributes its
    name, annotation and default.
    """
    from claudio_core.tools import registry  # in-process import, no subprocess

    func = registry.TOOL_FUNCTIONS[EDIT_TOOL_NAME]
    meta = registry.TOOL_META[EDIT_TOOL_NAME]
    params: list[Param] = []
    for name, param in inspect.signature(func).parameters.items():
        if name == _CONTEXT_ARG:
            continue
        params.append(Param(name, _type_name(param.annotation), _default_repr(param.default)))
    return ToolSchema(tool=meta.name, parameters=tuple(params))


def _unquote(cell: str) -> str:
    """Strip surrounding whitespace and inline-code backticks from a table cell."""
    return cell.strip().strip("`").strip()


def _table_rows(text: str, heading: str) -> list[list[str]]:
    """Return the pipe-table rows that follow ``heading`` (header row included)."""
    lines = text.splitlines()
    try:
        start = next(
            i
            for i, line in enumerate(lines)
            if line.strip().lower().startswith(heading.lower())
        )
    except StopIteration:
        raise ValueError(f"docs are missing the {heading!r} section") from None
    rows: list[list[str]] = []
    for line in lines[start + 1 :]:
        stripped = line.strip()
        if stripped.startswith("|"):
            rows.append([cell.strip() for cell in stripped.strip("|").split("|")])
        elif rows:
            break  # table finished
    if len(rows) < 3:  # header + separator + at least one data row
        raise ValueError(f"no parameter table found under {heading!r}")
    return rows


def parse_docs_schema(doc_text: str) -> ToolSchema:
    """Parse the schema as ``docs/edit_tool.md`` documents it.

    The tool name comes from the first backticked token of the H1 title; the
    parameters come from the ``## Parameters`` markdown table
    (``| Parameter | Type | Default | Meaning |``).
    """
    tool = ""
    for line in doc_text.splitlines():
        if line.startswith("# "):
            title = line[2:]
            if "`" in title:
                tool = title.split("`")[1]
            else:
                tool = title.split()[0]
            break
    params: list[Param] = []
    for cells in _table_rows(doc_text, "## Parameters")[2:]:  # skip header + separator
        if len(cells) < 3:
            raise ValueError(f"malformed parameter row: {cells!r}")
        params.append(Param(_unquote(cells[0]), _unquote(cells[1]), _unquote(cells[2])))
    return ToolSchema(tool=tool, parameters=tuple(params))


def diff_schema(rendered: ToolSchema, docs: ToolSchema) -> list[str]:
    """Describe every drift between the registry-rendered schema and the docs.

    An empty list means the docs match the registry. Each entry is a
    self-contained sentence naming the offending parameter and both sides.
    """
    diffs: list[str] = []
    if rendered.tool != docs.tool:
        diffs.append(
            f"tool name: registry renders {rendered.tool!r}, docs document {docs.tool!r}"
        )
    rendered_params = rendered.parameters
    docs_params = docs.parameters
    for index in range(max(len(rendered_params), len(docs_params))):
        rp = rendered_params[index] if index < len(rendered_params) else None
        dp = docs_params[index] if index < len(docs_params) else None
        if rp is None:
            diffs.append(
                f"docs document extra parameter {dp.name!r} that the registry schema does not have"
            )
        elif dp is None:
            diffs.append(
                f"registry parameter {rp.name!r} (type {rp.type}, default {rp.default}) "
                "is missing from the docs"
            )
        elif rp.name != dp.name:
            diffs.append(
                f"parameter #{index + 1}: registry renders {rp.name!r}, docs document {dp.name!r}"
            )
        else:
            if rp.type != dp.type:
                diffs.append(
                    f"parameter {rp.name!r}: type is {rp.type!r} in the registry, "
                    f"{dp.type!r} in the docs"
                )
            if rp.default != dp.default:
                diffs.append(
                    f"parameter {rp.name!r}: default is {rp.default!r} in the registry, "
                    f"{dp.default!r} in the docs"
                )
    return diffs


def sync_diff() -> list[str]:
    """Convenience: diff the live registry render against the on-disk docs."""
    return diff_schema(render_edit_tool_schema(), parse_docs_schema(DOC_PATH.read_text(encoding="utf-8")))


__all__ = [
    "Param",
    "ToolSchema",
    "EDIT_TOOL_NAME",
    "DOC_PATH",
    "REPO_ROOT",
    "render_edit_tool_schema",
    "parse_docs_schema",
    "diff_schema",
    "sync_diff",
]
