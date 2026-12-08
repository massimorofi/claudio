"""Tests for the Claudio configuration TUI (``claudio_tui``).

Two layers:

1. **Dependency-free** tests (always run): schema completeness over the live
   ``AppConfig`` model and a save/load round-trip that selects a value for
   *every* enumerated variable, persists through the real config mechanism
   and asserts the written ``config.yaml`` contains exactly those values and
   parses as a valid Claudio configuration. These exercise
   ``claudio_tui.config_schema``, which never imports ``textual``.

2. **UI pilot tests** (``App.run_test()``, headless): each starts with
   ``pytest.importorskip("textual")`` so the suite passes whether or not
   Textual is installed (it is declared in ``requirements-tui.txt``; nothing
   here installs it).
"""
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import types as _types
import typing
from pathlib import Path

import pytest
import yaml
from pydantic import BaseModel

from claudio_core.settings import AppConfig, load_config
from claudio_tui import config_schema
from claudio_tui.config_schema import (
    SELECTABLE_KINDS,
    build_fields,
    enumerated_specs,
    sections_of,
)


def _worktree_root() -> Path:
    """The worktree root (the dir holding ``src/claudio_tui``)."""
    for cand in Path(__file__).resolve().parents:
        if (cand / "src" / "claudio_tui").is_dir():
            return cand
    raise RuntimeError("worktree root with src/claudio_tui not found")


ROOT = _worktree_root()


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _get(d: dict, dotted: str):
    cur = d
    for part in dotted.split("."):
        assert isinstance(cur, dict) and part in cur, f"{dotted} missing from config"
        cur = cur[part]
    return cur


def _target_value(spec) -> object:
    """A selectable value for an enumerated spec, different from its default."""
    if spec.kind == "bool":
        return not bool(spec.value)
    if spec.kind == "multichoice":
        return spec.choices[:2]
    options = [c for c in spec.choices if c != spec.value] or spec.choices
    return options[0]


def _expected(spec, value):
    """What the config file must carry for ``value`` after the save round-trip."""
    if spec.optional and value == "":
        return None
    return value


def _expected_leaf_paths() -> list[str]:
    """Independent walk of AppConfig's leaf fields (mirrors the schema walk)."""

    def unwrap(annotation):
        origin = typing.get_origin(annotation)
        if origin is typing.Union or origin is _types.UnionType:
            args = [a for a in typing.get_args(annotation) if a is not type(None)]
            if len(args) == 1:
                return args[0]
        return annotation

    out: list[str] = []

    def walk(model: type[BaseModel], prefix: str) -> None:
        for name, f in model.model_fields.items():
            path = f"{prefix}{name}"
            inner = unwrap(f.annotation)
            if isinstance(inner, type) and issubclass(inner, BaseModel):
                walk(inner, path + ".")
            else:
                out.append(path)

    walk(AppConfig, "")
    return out


# ---------------------------------------------------------------------------
# 1. dependency-free: schema completeness
# ---------------------------------------------------------------------------


def test_schema_covers_every_leaf_field():
    """One FieldSpec per AppConfig leaf, no duplicates, none missing."""
    specs = build_fields()
    paths = [s.path for s in specs]
    assert len(paths) == len(set(paths)), "duplicate field paths"
    assert set(paths) == set(_expected_leaf_paths()), (
        "schema must expose exactly the AppConfig leaf variables"
    )
    assert len(paths) > 100, "expected the full config surface"
    # Sections group by first path segment and keep declaration order.
    assert list(sections_of(specs)) == list(
        dict.fromkeys(s.section for s in specs)
    )


def test_enumerated_variables_are_selectable_with_choices():
    """Every variable with a known finite set renders as choices, not free text."""
    specs = build_fields()
    enum_specs = enumerated_specs(specs)
    assert enum_specs, "expected enumerated variables to exist"
    paths = {s.path for s in enum_specs}
    for must in (
        "engine.kind",
        "engine.opencode.server_mode",
        "engine.claude_code.permission_mode",
        "agent.approval_mode",
        "agent.subagent_approval_mode",
        "search.provider",
        "monitoring.log_level",
        "agent.tools.enabled",
        "agent.tools.disabled",
        "server.expose_raw_config",
        "agent.skills_enabled",
        "engine.claude_code.allow_openai_endpoint",
    ):
        assert must in paths, f"{must} must be a selectable variable"
    for s in enum_specs:
        assert s.kind in SELECTABLE_KINDS
        assert s.choices, f"{s.path}: selectable field must offer choices"
        if s.kind in ("choice", "bool"):
            # Select rejects values outside its options list: the current
            # value must always be one of the choices.
            assert s.value in s.choices, (s.path, s.value)
        if s.kind == "multichoice":
            assert set(s.value or []) <= set(s.choices), s.path
    # Free-text kinds carry no choices; enumerated kinds never fall back to them.
    for s in specs:
        if s.kind in ("int", "float", "str", "json"):
            assert s.choices == []


def test_config_schema_imports_without_textual():
    """``claudio_tui.config_schema`` must import with textual blocked."""
    env = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join(
            [str(ROOT / "src"), str(ROOT / "claudio-core/src"),
             str(ROOT / "claudio-backend/src")]
        ),
    )
    code = (
        "import sys\n"
        "sys.modules['textual'] = None\n"  # any `import textual` now fails
        "import claudio_tui.config_schema as cs\n"
        "assert cs.build_fields()\n"
        "print('ok')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, env=env, cwd=ROOT, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"


# ---------------------------------------------------------------------------
# 1b. dependency-free: save/load round-trip
# ---------------------------------------------------------------------------


def test_round_trip_every_enumerated_variable(tmp_path):
    """Acceptance scenario without the UI: select a value for EVERY
    enumerated variable, save through the real config mechanism, and assert
    the written file contains exactly those values and parses as a valid
    Claudio configuration.
    """
    cfg = tmp_path / "config.yaml"
    base = config_schema.load_config(cfg)  # missing file -> merged defaults
    specs = build_fields(base)
    enum_specs = enumerated_specs(specs)
    assert enum_specs

    targets = {s.path: _target_value(s) for s in enum_specs}
    data = config_schema.collect_values(base, specs, targets)
    saved = config_schema.save_config(cfg, data)

    assert cfg.exists(), "save must write the config file"
    written = yaml.safe_load(cfg.read_text())
    by_path = {s.path: s for s in specs}
    for path, value in targets.items():
        assert _get(written, path) == _expected(by_path[path], value), path
    # The written file is a valid Claudio configuration through the real
    # loading mechanism (defaults < env < yaml -> AppConfig).
    AppConfig.model_validate(written)
    loaded = load_config(cfg)
    assert loaded.engine.kind == targets["engine.kind"]
    assert loaded.agent.approval_mode == targets["agent.approval_mode"]
    assert loaded.search.provider == targets["search.provider"]
    assert loaded.monitoring.log_level == targets["monitoring.log_level"]
    assert loaded.agent.tools.enabled == targets["agent.tools.enabled"]
    # Reload round-trip: reading the file back yields the chosen values.
    reloaded = config_schema.load_config(cfg)
    for path, value in targets.items():
        assert _get(reloaded, path) == _expected(by_path[path], value), path
    assert saved == data


def test_save_rejects_invalid_values_without_writing(tmp_path):
    """An invalid value fails AppConfig validation and leaves no file behind."""
    cfg = tmp_path / "config.yaml"
    base = config_schema.load_config(cfg)
    specs = build_fields(base)
    data = config_schema.collect_values(base, specs, {"server.port": "not-a-number"})
    with pytest.raises(ValueError):  # pydantic ValidationError subclasses ValueError
        config_schema.save_config(cfg, data)
    assert not cfg.exists()


# ---------------------------------------------------------------------------
# 2. UI pilot tests — skipped when textual is not installed
# ---------------------------------------------------------------------------


def _textual():
    """Import the Textual app, or skip the test when textual is absent."""
    pytest.importorskip("textual")
    from textual.widgets import Input, Select, SelectionList, TabbedContent, TabPane

    from claudio_tui.app import ConfigApp, widget_id

    return ConfigApp, widget_id, Input, Select, SelectionList, TabbedContent, TabPane


def test_pilot_config_tabs_render_every_section(tmp_path):
    """The app renders one tab per top-level config section, with widgets."""
    ConfigApp, widget_id, _, Select, _, TabbedContent, TabPane = _textual()
    app = ConfigApp(tmp_path / "does-not-exist.yaml")
    expected_sections = list(sections_of(app.specs))
    assert expected_sections == list(sections_of(build_fields()))

    async def scenario():
        async with app.run_test() as pilot:
            tabs = app.query_one("#config-tabs", TabbedContent)
            tab_ids = [pane.id for pane in tabs.query(TabPane)]
            # One tab per config section, plus the engine-image Docker tab.
            assert tab_ids == [f"tab-{s}" for s in expected_sections] + ["tab-docker"]
            # The engine tab renders its enumerated selects.
            app.activate_tab("engine")
            await pilot.pause()
            assert tabs.active == "tab-engine"
            kind = app.query_one(f"#{widget_id('engine.kind')}", Select)
            assert kind.value == app._by_path["engine.kind"].value
            # Selecting from the list works; free text is impossible.
            kind.value = "claude_code"
            assert kind.value == "claude_code"
            with pytest.raises(Exception) as excinfo:
                kind.value = "not-a-real-engine"
            assert "InvalidSelectValueError" in type(excinfo.value).__name__

    asyncio.run(scenario())


def test_pilot_every_enumerated_variable_uses_choice_widgets(tmp_path):
    """Every enumerated variable is a choice widget — never free text — and
    every choice is selectable; then select a value for all of them, save
    via the UI, and verify the persisted file."""
    ConfigApp, widget_id, Input, Select, SelectionList, _, _ = _textual()
    cfg = tmp_path / "config.yaml"
    specs = build_fields()
    enum_specs = enumerated_specs(specs)
    targets = {s.path: _target_value(s) for s in enum_specs}

    async def scenario():
        app = ConfigApp(cfg)
        async with app.run_test() as pilot:
            for section in dict.fromkeys(s.section for s in enum_specs):
                app.activate_tab(section)
                await pilot.pause()
            for spec in enum_specs:
                widget = app.query_one(f"#{widget_id(spec.path)}")
                assert not isinstance(widget, Input), (
                    f"{spec.path} must be selectable, not free text"
                )
                if spec.kind == "multichoice":
                    assert isinstance(widget, SelectionList), spec.path
                    # This Textual build keys selections by their prompt.
                    assert set(spec.choices) <= {
                        str(opt.prompt) for opt in widget.options
                    }, spec.path
                else:
                    assert isinstance(widget, Select), spec.path
                    original = widget.value
                    for choice in spec.choices:
                        widget.value = choice
                        assert widget.value == choice, (spec.path, choice)
                    widget.value = original
            for path, value in targets.items():
                app.set_field(path, value)
            for path, value in targets.items():
                assert app.get_field(path) == value, path
            app.save()
            assert app.last_saved is not None

    asyncio.run(scenario())

    assert cfg.exists(), "save must write the config file"
    written = yaml.safe_load(cfg.read_text())
    by_path = {s.path: s for s in enum_specs}
    for path, value in targets.items():
        assert _get(written, path) == _expected(by_path[path], value), path
    AppConfig.model_validate(written)
    loaded = load_config(cfg)
    assert loaded.engine.kind == targets["engine.kind"]
    assert loaded.agent.tools.enabled == targets["agent.tools.enabled"]


def test_pilot_save_button_click_writes_chosen_values(tmp_path):
    """A real click on the Save button persists the selected values."""
    ConfigApp, widget_id, _, _, _, _, _ = _textual()
    cfg = tmp_path / "config.yaml"

    async def scenario():
        app = ConfigApp(cfg)
        async with app.run_test() as pilot:
            app.activate_tab("engine")
            await pilot.pause()
            app.set_field("engine.kind", "claude_code")
            app.set_field("engine.claude_code.permission_mode", "plan")
            await pilot.click("#save-button")
            await pilot.pause()
            assert app.last_saved is not None, "clicking Save must persist"

    asyncio.run(scenario())
    written = yaml.safe_load(cfg.read_text())
    assert _get(written, "engine.kind") == "claude_code"
    assert _get(written, "engine.claude_code.permission_mode") == "plan"
    load_config(cfg)  # parses as a valid Claudio config


def test_pilot_free_form_fields_use_text_input(tmp_path):
    """Only variables without a fixed set fall back to free-form input."""
    ConfigApp, widget_id, Input, Select, _, _, _ = _textual()
    app = ConfigApp(tmp_path / "config.yaml")

    async def scenario():
        async with app.run_test():
            # Free-form: model name, endpoint URL, port, JSON structures.
            assert isinstance(app.query_one(f"#{widget_id('llm.model')}"), Input)
            assert isinstance(app.query_one(f"#{widget_id('llm.base_url')}"), Input)
            assert isinstance(app.query_one(f"#{widget_id('server.port')}"), Input)
            assert isinstance(app.query_one(f"#{widget_id('model_profiles')}"), Input)
            assert isinstance(app.query_one(f"#{widget_id('mcp.servers')}"), Input)
            # Enumerated: choice selects, never free text.
            assert isinstance(app.query_one(f"#{widget_id('engine.kind')}"), Select)
            assert isinstance(
                app.query_one(f"#{widget_id('monitoring.log_level')}"), Select
            )

    asyncio.run(scenario())


def test_pilot_invalid_value_is_rejected_without_writing(tmp_path):
    """A bad numeric value fails validation and leaves no config file behind."""
    ConfigApp, widget_id, _, _, _, _, _ = _textual()
    cfg = tmp_path / "config.yaml"

    async def scenario():
        app = ConfigApp(cfg)
        async with app.run_test():
            app.set_field("server.port", "not-a-number")
            with pytest.raises(ValueError):
                app.save()
            assert not cfg.exists()

    asyncio.run(scenario())


def test_pilot_module_entry_point_is_runnable():
    """``python -m claudio_tui --help`` works with the derived PYTHONPATH."""
    pytest.importorskip("textual")  # the entry point launches the Textual app
    env = dict(
        os.environ,
        PYTHONPATH=os.pathsep.join(
            [str(ROOT / "src"), str(ROOT / "claudio-core/src"),
             str(ROOT / "claudio-backend/src")]
        ),
    )
    proc = subprocess.run(
        [sys.executable, "-m", "claudio_tui", "--help"],
        capture_output=True,
        text=True,
        env=env,
        cwd=ROOT,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert "--config" in proc.stdout
