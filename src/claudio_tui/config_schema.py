"""Field schema and load/save logic for the Claudio configuration TUI.

This module deliberately does **not** import ``textual``: it holds the config
schema (variable names, allowed values, defaults) and the persistence logic,
so both can be imported and tested without the TUI dependency. The Textual
app in :mod:`claudio_tui.app` builds its widgets on top of it.

The schema walks the live :class:`claudio_core.settings.AppConfig` pydantic
model against the current merged config dict (defaults < env < yaml, via
``load_config_dict``) and produces a flat list of :class:`FieldSpec` — one
per leaf variable.

Classification rules:

* ``bool`` fields            → kind ``bool`` (choice list true/false)
* paths in :data:`ENUM_CHOICES` → kind ``choice`` (fixed known set)
* ``roles.*``                → kind ``choice`` over the profile names present
  in the config (plus the empty value = "unset, fall back to the llm section")
* ``llm.fallback_model``     → kind ``choice`` over the models present in the
  config (plus empty = "no fallback")
* ``agent.tools.enabled`` / ``agent.tools.disabled`` → kind ``multichoice``
  over the tool registry (``ALL_TOOL_NAMES``)
* ``int`` / ``float`` / ``str`` → kind ``int`` / ``float`` / ``str`` (free text)
* ``list`` / ``dict`` fields with no fixed set (``model_profiles``,
  ``mcp.servers``, ``agent.subagents``, path lists, ...) → kind ``json``
  (free-form JSON text)

The enumerated sets mirror the validators in ``claudio_core.settings`` (and
the documented values in ``config/config.example.yaml``); keep them in sync
when a validator's allowed set changes.
"""
from __future__ import annotations

import copy
import types
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Union, get_args, get_origin

from pydantic import BaseModel

from claudio_core.settings import (
    AppConfig,
    load_config_dict,
    write_config_atomic,
)
from claudio_core.tools.registry import ALL_TOOL_NAMES

#: Dotted config paths whose valid values are a fixed, known set. Mirrors the
#: ``field_validator`` allowed sets in ``claudio_core.settings`` and the
#: documented engine/mode/provider options.
ENUM_CHOICES: dict[str, list[str]] = {
    # Engines (issue #57): EngineConfig._validate_kind, plus "qwen_code" — the
    # canonical Qwen Code id registered in the backend factory (which also
    # accepts the "qwen" short alias). NOTE: claudio_core.settings'
    # EngineConfig._validate_kind does not list qwen_code yet, so saving a
    # qwen_code selection through save_config is rejected until that
    # allow-list (outside this module) is updated to match.
    "engine.kind": ["adk", "opencode", "claude_code", "qwen_code"],
    # Modes.
    "engine.opencode.server_mode": ["standalone", "server"],
    "engine.claude_code.permission_mode": ["default", "acceptEdits", "plan"],
    "agent.approval_mode": ["off", "on_request", "always"],
    "agent.subagent_approval_mode": ["one_gate", "passthrough"],
    # Providers / enumerated options: SearchConfig._check_provider.
    "search.provider": ["auto", "brave", "serper", "tavily", "scraping"],
    "monitoring.log_level": ["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
    # Reasoning effort levels sent to reasoning models ("" = provider default).
    "llm.reasoning_effort": ["", "low", "medium", "high"],
    "agent.reasoning_effort_high": ["", "low", "medium", "high"],
    "agent.reasoning_effort_low": ["", "low", "medium", "high"],
}

#: List-valued fields whose elements come from a known universe (the tool
#: registry), rendered as a multi-select instead of free-form JSON.
MULTICHOICE_CHOICES: dict[str, list[str]] = {
    "agent.tools.enabled": list(ALL_TOOL_NAMES),
    "agent.tools.disabled": list(ALL_TOOL_NAMES),
}

#: Kinds whose widget is a list of choices rather than free text.
SELECTABLE_KINDS = ("choice", "bool", "multichoice")


@dataclass
class FieldSpec:
    """One leaf config variable, ready to render."""

    path: str            # dotted path, e.g. "engine.claude_code.permission_mode"
    section: str         # first path segment — becomes the tab title
    label: str           # display label (the dotted path)
    kind: str            # choice | bool | multichoice | int | float | str | json
    value: Any           # current value from the merged config dict
    choices: list[Any] = field(default_factory=list)  # selectable options
    optional: bool = False  # None is a valid value (Optional[...] annotation)


def _unwrap_optional(annotation: Any) -> tuple[Any, bool]:
    """Return (inner_type, is_optional) for ``T | None`` / ``Optional[T]``."""
    origin = get_origin(annotation)
    if origin is Union or origin is types.UnionType:
        args = [a for a in get_args(annotation) if a is not type(None)]
        if len(args) == 1:
            return args[0], True
    return annotation, False


def _dynamic_choices(path: str, config: dict[str, Any]) -> list[str] | None:
    """Choices derived from the config itself (roles → profiles, fallback → models)."""
    if path.startswith("roles."):
        profiles = config.get("model_profiles") or {}
        return [""] + sorted(profiles)
    if path == "llm.fallback_model":
        models: set[str] = set()
        llm = config.get("llm") or {}
        if llm.get("model"):
            models.add(str(llm["model"]))
        for profile in (config.get("model_profiles") or {}).values():
            if isinstance(profile, dict) and profile.get("model"):
                models.add(str(profile["model"]))
        return [""] + sorted(models)
    return None


def _classify(
    path: str, inner: Any, value: Any, config: dict[str, Any]
) -> tuple[str, list[Any]]:
    """Return (kind, choices) for one leaf field."""
    dynamic = _dynamic_choices(path, config)
    if dynamic is not None:
        choices = list(dynamic)
        if isinstance(value, str) and value not in choices:
            choices.append(value)
        return "choice", choices
    if path in ENUM_CHOICES:
        choices = list(ENUM_CHOICES[path])
        current = "" if value is None else value
        if current not in choices:
            choices.append(current)
        return "choice", choices
    if inner is bool:
        return "bool", [True, False]
    if path in MULTICHOICE_CHOICES:
        universe = list(MULTICHOICE_CHOICES[path])
        selected = value if isinstance(value, list) else []
        choices = list(dict.fromkeys([*universe, *[v for v in selected if v not in universe]]))
        return "multichoice", choices
    if inner is int:
        return "int", []
    if inner is float:
        return "float", []
    if inner is str:
        return "str", []
    origin = get_origin(inner)
    if origin in (list, dict) or isinstance(value, (list, dict)):
        return "json", []
    return "str", []


def _walk(
    model_cls: type[BaseModel],
    data: Any,
    prefix: str,
    config: dict[str, Any],
    out: list[FieldSpec],
) -> None:
    data = data if isinstance(data, dict) else {}
    for name, f in model_cls.model_fields.items():
        path = f"{prefix}{name}"
        value = data.get(name)
        inner, optional = _unwrap_optional(f.annotation)
        if isinstance(inner, type) and issubclass(inner, BaseModel):
            _walk(inner, value, path + ".", config, out)
            continue
        kind, choices = _classify(path, inner, value, config)
        if kind == "choice" and value is None:
            value = ""
        out.append(
            FieldSpec(
                path=path,
                section=path.split(".", 1)[0],
                label=path,
                kind=kind,
                value=value,
                choices=choices,
                optional=optional,
            )
        )


def build_fields(config_dict: dict[str, Any] | None = None) -> list[FieldSpec]:
    """Flat list of every leaf config variable, in AppConfig declaration order."""
    if config_dict is None:
        config_dict = AppConfig().model_dump()
    out: list[FieldSpec] = []
    _walk(AppConfig, config_dict, "", config_dict, out)
    return out


def enumerated_specs(specs: list[FieldSpec]) -> list[FieldSpec]:
    """The subset of specs that must be selectable from a list of choices."""
    return [s for s in specs if s.kind in SELECTABLE_KINDS]


def sections_of(specs: list[FieldSpec]) -> dict[str, list[FieldSpec]]:
    """Group specs by top-level section, preserving order (tab order)."""
    grouped: dict[str, list[FieldSpec]] = {}
    for s in specs:
        grouped.setdefault(s.section, []).append(s)
    return grouped


# ---------------------------------------------------------------------------
# Load / save logic (no textual — the same mechanism the backend config API
# uses: merged-config read, pydantic validation, atomic YAML write).
# ---------------------------------------------------------------------------


def load_config(path: str | Path) -> dict[str, Any]:
    """Merged config dict (defaults < env < yaml) for ``path``."""
    return load_config_dict(Path(path))


def set_path(d: dict, dotted: str, value: Any) -> None:
    """Store ``value`` at the dotted key path inside nested dict ``d``."""
    parts = dotted.split(".")
    cur = d
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


def get_path(d: dict, dotted: str) -> Any:
    """Read the value stored at ``dotted`` inside nested dict ``d``."""
    cur: Any = d
    for part in dotted.split("."):
        cur = cur[part]
    return cur


def normalize(spec: FieldSpec, value: Any) -> Any:
    """Coerce a chosen/entered value to what belongs in the config file.

    An unset optional field is represented as ``""`` in the UI and ``None``
    in the file.
    """
    if spec.optional and value == "":
        return None
    return value


def collect_values(
    base: dict[str, Any],
    specs: list[FieldSpec],
    values: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Full config dict: ``base`` overlaid with ``values`` (default: spec values).

    Every value is normalized (see :func:`normalize`), so the result is ready
    for :func:`save_config`.
    """
    values = values or {}
    data = copy.deepcopy(base)
    for spec in specs:
        value = values.get(spec.path, spec.value)
        set_path(data, spec.path, normalize(spec, value))
    return data


def save_config(path: str | Path, data: dict[str, Any]) -> dict[str, Any]:
    """Validate ``data`` with the real ``AppConfig`` and write it atomically.

    Raises ``pydantic.ValidationError`` / ``ValueError`` on invalid input
    without touching the file. Returns the exact dict written.
    """
    AppConfig.model_validate(data)
    write_config_atomic(Path(path), data)
    return data
