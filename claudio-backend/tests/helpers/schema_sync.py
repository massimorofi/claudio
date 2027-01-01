"""Generic in-process sync between the tool registry and code-generated docs.

Some files under ``docs/`` mirror tool/schema output that lives in code
(``claudio_core/tools/registry.py``). This helper turns that case into one
instance of a generic API instead of a hand-written special case:

* a **renderer** builds the *expected* doc text in-process — it imports
  ``claudio_core.tools.registry`` and introspects the registered tool
  function's signature with ``inspect.signature``, so there is no generator
  process, no shell-out and no captured external output anywhere;
* a **differ** compares that render with the file on disk and returns a
  unified diff (empty list means in sync).

Only the code-derived parts of a doc are rendered:

* the backticked tool name in the H1 title;
* the ``## Parameters`` table columns that come from the signature
  (parameter name, type, default) plus the table header/separator.

Everything else in the file (prose, examples, the free-text ``Meaning``
column) is hand-written documentation, so it is carried over verbatim from the
on-disk file instead of being invented here. That keeps the diff honest: a
change to the registry signature shows up as a unified diff, and nothing that
only exists in prose can silently disagree with code.

Public API
----------

``render_tool_schema(tool)``            registry -> :class:`ToolSchema`
``render_expected_doc(tool, doc_text)`` registry -> expected file text
``diff_docs(expected, actual, ...)``    unified diff between two texts
``diff_generated_doc(tool, doc_path)``  render + compare against the file
``diff_schema(rendered, docs)``         human-readable drift descriptions

The manifest of which docs are code-generated lives in
``tests/helpers/generated_docs.py``.
"""
from __future__ import annotations

import difflib
import inspect
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

# .../claudio-backend/tests/helpers/schema_sync.py -> repo root is 4 levels up.
REPO_ROOT = Path(__file__).resolve().parents[3]

#: Registry key of the edit tool documented by docs/edit_tool.md.
EDIT_TOOL_NAME = "surgical_edit"

#: The edit-tool doc, the original (and still default) generated doc.
DOC_PATH = REPO_ROOT / "docs" / "edit_tool.md"

#: Heading of the section whose table is generated from the registry.
PARAMETERS_HEADING = "## Parameters"

#: First positional parameter of every registered tool function; it is
#: framework-injected context, not part of the tool's public schema.
_CONTEXT_ARG = "ctx"

#: Cell spelling used in the docs for a parameter without a default.
REQUIRED_CELL = "required"

#: Table header when the doc carries a free-text description column.
PARAMETER_COLUMNS_WITH_MEANING = ("Parameter", "Type", "Default", "Meaning")

#: Table header when the doc only carries the code-derived columns.
PARAMETER_COLUMNS = ("Parameter", "Type", "Default")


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
        return REQUIRED_CELL
    return repr(default)


# --------------------------------------------------------------------------
# renderer: registry -> schema
# --------------------------------------------------------------------------
def render_tool_schema(tool: str) -> ToolSchema:
    """Render one tool's schema by importing the registry in-process.

    Imports ``claudio_core.tools.registry`` (no spawned process, no network),
    looks up the registered tool function and derives the schema from its
    signature:
    every parameter after the injected ``ctx`` contributes its name,
    annotation and default, in signature order.
    """
    from claudio_core.tools import registry  # in-process import, no spawned process

    func = registry.TOOL_FUNCTIONS[tool]
    meta = registry.TOOL_META[tool]
    params: list[Param] = []
    for name, param in inspect.signature(func).parameters.items():
        if name == _CONTEXT_ARG:
            continue
        params.append(
            Param(name, _type_name(param.annotation), _default_repr(param.default))
        )
    return ToolSchema(tool=meta.name, parameters=tuple(params))


def render_edit_tool_schema() -> ToolSchema:
    """Render the edit tool's schema (:func:`render_tool_schema` for ``surgical_edit``)."""
    return render_tool_schema(EDIT_TOOL_NAME)


# --------------------------------------------------------------------------
# parser: doc text -> schema
# --------------------------------------------------------------------------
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
    """Parse the schema as the doc documents it.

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
    for cells in _table_rows(doc_text, PARAMETERS_HEADING)[2:]:  # skip header + separator
        if len(cells) < 3:
            raise ValueError(f"malformed parameter row: {cells!r}")
        params.append(Param(_unquote(cells[0]), _unquote(cells[1]), _unquote(cells[2])))
    return ToolSchema(tool=tool, parameters=tuple(params))


def parse_docs_header(doc_text: str) -> tuple[str, ...]:
    """Column names of the ``## Parameters`` table as the doc spells them."""
    return tuple(cell.strip() for cell in _table_rows(doc_text, PARAMETERS_HEADING)[0])


def parse_docs_meanings(doc_text: str) -> tuple[str, ...]:
    """Free-text description column of the parameter table, verbatim.

    The description is hand-written prose, never code-generated, so the
    renderer carries it over unchanged. Empty strings when the table has no
    description column.
    """
    rows = _table_rows(doc_text, PARAMETERS_HEADING)[2:]
    return tuple(
        cells[3].strip() if len(cells) > 3 else "" for cells in rows
    )


# --------------------------------------------------------------------------
# renderer: registry -> expected doc text
# --------------------------------------------------------------------------
def _default_cell(default: str) -> str:
    """Docs spelling of one default value (``required`` stays bare)."""
    return REQUIRED_CELL if default == REQUIRED_CELL else f"`{default}`"


def render_parameters_table(
    schema: ToolSchema,
    meanings: Sequence[str] = (),
    columns: Sequence[str] | None = None,
) -> str:
    """Markdown of the code-generated ``## Parameters`` table for ``schema``.

    ``meanings`` supplies the hand-written description column verbatim (the
    renderer never invents prose). When it is empty, or ``columns`` names only
    the code-derived columns, the table is rendered without a description
    column.
    """
    has_meaning = bool(meanings) and (
        columns is None or len(columns) > len(PARAMETER_COLUMNS)
    )
    header = tuple(columns or (
        PARAMETER_COLUMNS_WITH_MEANING if has_meaning else PARAMETER_COLUMNS
    ))
    lines = [
        "| " + " | ".join(header) + " |",
        "| " + " | ".join("---" for _ in header) + " |",
    ]
    for index, param in enumerate(schema.parameters):
        cells = [f"`{param.name}`", f"`{param.type}`", _default_cell(param.default)]
        if has_meaning:
            cells.append(meanings[index] if index < len(meanings) else "")
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _table_line_span(lines: list[str], heading: str) -> tuple[int, int]:
    """Half-open span ``[start, end)`` of the pipe table under ``heading``."""
    try:
        start = next(
            i
            for i, line in enumerate(lines)
            if line.strip().lower().startswith(heading.lower())
        )
    except StopIteration:
        raise ValueError(f"docs are missing the {heading!r} section") from None
    first = next(
        (i for i in range(start + 1, len(lines)) if lines[i].strip().startswith("|")),
        None,
    )
    if first is None:
        raise ValueError(f"no parameter table found under {heading!r}")
    end = next(
        (
            i
            for i in range(first + 1, len(lines))
            if not lines[i].strip().startswith("|")
        ),
        len(lines),
    )
    return first, end


def _rewrite_h1_tool_name(lines: list[str], tool: str) -> None:
    """Rewrite the backticked tool name in the H1 title to ``tool`` (in place)."""
    for index, line in enumerate(lines):
        if not line.startswith("# "):
            continue
        title = line[2:]
        if "`" not in title:
            break
        prefix, _, rest = title.partition("`")
        _, _, suffix = rest.partition("`")
        lines[index] = f"# {prefix}`{tool}`{suffix}"
        break


def render_expected_doc(
    tool: str,
    doc_text: str,
    *,
    schema: ToolSchema | None = None,
    heading: str = PARAMETERS_HEADING,
) -> str:
    """Expected text of ``doc_text``, rebuilt in-process from the registry.

    ``tool`` is the registry key the doc mirrors and ``doc_text`` the current
    file content. The code-derived parts (H1 tool name, parameter table) are
    re-rendered from ``claudio_core.tools.registry``; every other line is
    carried over verbatim, because it is prose no renderer may claim to own.
    Pass ``schema`` to render from a schema other than the live registry
    (used by the tests to prove drift detection without touching any file).
    """
    rendered = schema or render_tool_schema(tool)
    lines = doc_text.splitlines()
    start, end = _table_line_span(lines, heading)
    table = render_parameters_table(
        rendered,
        meanings=parse_docs_meanings(doc_text),
        columns=parse_docs_header(doc_text),
    )
    lines[start:end] = table.splitlines()
    _rewrite_h1_tool_name(lines, rendered.tool)
    text = "\n".join(lines)
    # ``splitlines`` dropped the file's final newline; put it back so the render
    # is byte-identical to a well-formed file rather than merely line-equal.
    return text + "\n" if doc_text.endswith("\n") else text


# --------------------------------------------------------------------------
# differ: expected render vs file on disk -> unified diff
# --------------------------------------------------------------------------
def diff_docs(
    expected_text: str,
    actual_text: str,
    *,
    fromfile: str = "rendered from the registry",
    tofile: str = "on disk",
) -> list[str]:
    """Unified diff between expected and actual doc text (empty means in sync)."""
    return list(
        difflib.unified_diff(
            expected_text.splitlines(),
            actual_text.splitlines(),
            fromfile=fromfile,
            tofile=tofile,
            lineterm="",
            n=3,
        )
    )


def diff_generated_doc(
    tool: str,
    doc_path: Path,
    *,
    schema: ToolSchema | None = None,
) -> list[str]:
    """Unified diff of one generated doc against its in-process render.

    Renders the expected text from the registry and compares it with the file
    on disk. An empty list means the doc matches the code; each returned line
    is one line of a standard unified diff.
    """
    doc_text = Path(doc_path).read_text(encoding="utf-8")
    expected = render_expected_doc(tool, doc_text, schema=schema)
    return diff_docs(
        expected,
        doc_text,
        fromfile=f"{_relative(doc_path)} (rendered from claudio_core.tools.registry)",
        tofile=f"{_relative(doc_path)} (on disk)",
    )


def _relative(path: Path) -> str:
    """Repo-relative POSIX spelling of ``path`` for diff headers."""
    resolved = Path(path).resolve()
    try:
        return resolved.relative_to(REPO_ROOT).as_posix()
    except ValueError:
        return resolved.as_posix()


# --------------------------------------------------------------------------
# human-readable drift descriptions (kept: they name the offending parameter)
# --------------------------------------------------------------------------
def diff_schema(rendered: ToolSchema, docs: ToolSchema) -> list[str]:
    """Describe every drift between a registry-rendered schema and the docs.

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


def sync_diff(
    tool: str = EDIT_TOOL_NAME,
    doc_path: Path = DOC_PATH,
) -> list[str]:
    """Convenience: unified diff of one generated doc against its live render."""
    return diff_generated_doc(tool, doc_path)


__all__ = [
    "Param",
    "ToolSchema",
    "EDIT_TOOL_NAME",
    "DOC_PATH",
    "REPO_ROOT",
    "PARAMETERS_HEADING",
    "REQUIRED_CELL",
    "render_tool_schema",
    "render_edit_tool_schema",
    "parse_docs_schema",
    "parse_docs_header",
    "parse_docs_meanings",
    "render_parameters_table",
    "render_expected_doc",
    "diff_docs",
    "diff_generated_doc",
    "diff_schema",
    "sync_diff",
]
