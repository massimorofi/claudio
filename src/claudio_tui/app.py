"""Textual application: browse and edit every Claudio config variable.

One tab per top-level ``AppConfig`` section. Enumerated variables (engines,
modes, providers, log levels, booleans, the tool list) render as choice lists;
free-form values render as text inputs. Saving collects the widget values,
validates them with the real ``AppConfig`` model and writes the file through
``claudio_core.settings.write_config_atomic`` — the same mechanism the backend
config API uses — so the written config is always valid for the rest of the
tool. All schema/persistence logic lives in :mod:`claudio_tui.config_schema`.

Note on this Textual build (8.x): there is no ``MultiSelect``/``CheckboxGroup``
widget, so multi-choice fields (the tool lists) use ``SelectionList``; and
``Select`` rejects values outside its options list, so every spec's choices
always include the current value (see ``config_schema._classify``).
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from textual import on
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, ScrollableContainer
from textual.widgets import (
    Button,
    Header,
    Footer,
    Input,
    Label,
    Select,
    SelectionList,
    Static,
    TabbedContent,
    TabPane,
)

from . import config_schema, docker_build
from .config_schema import FieldSpec, build_fields, sections_of
from .docker_tab import DockerTab

DEFAULT_CONFIG_PATH = Path("config") / "config.yaml"


def widget_id(path: str) -> str:
    """DOM id for the widget editing ``path`` (dots are not valid in ids)."""
    return "fld-" + path.replace(".", "-")


class ConfigApp(App):
    """Tabbed, choice-driven editor for Claudio's ``config.yaml``."""

    CSS = """
    #status { width: 1fr; padding: 0 1; }
    #savebar { height: auto; padding: 0 1; }
    #save-button { margin-right: 2; }
    .field-row { height: auto; margin-bottom: 0; }
    .field-label { width: 36; padding: 1 1 0 0; }
    .field-row Select { width: 30; }
    .field-row Input { width: 1fr; }
    SelectionList { height: auto; }
    """

    BINDINGS = [Binding("ctrl+s", "save", "Save config", priority=True)]

    def __init__(self, config_path: str | Path | None = None) -> None:
        super().__init__()
        self.config_path = Path(config_path) if config_path else DEFAULT_CONFIG_PATH
        #: merged config the widgets were initialised from (defaults < env < yaml)
        self._base: dict[str, Any] = config_schema.load_config(self.config_path)
        self.specs: list[FieldSpec] = build_fields(self._base)
        self._by_path: dict[str, FieldSpec] = {s.path: s for s in self.specs}
        #: the exact dict written by the last successful save
        self.last_saved: dict[str, Any] | None = None

    # -- layout ---------------------------------------------------------

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        grouped = sections_of(self.specs)
        first = f"tab-{next(iter(grouped))}"
        with TabbedContent(id="config-tabs", initial=first):
            for section, specs in grouped.items():
                with TabPane(section, id=f"tab-{section}"):
                    with ScrollableContainer(classes="tab-body"):
                        for spec in specs:
                            with Horizontal(classes="field-row"):
                                yield Label(spec.label, classes="field-label")
                                yield self._make_widget(spec)
            with TabPane("docker", id="tab-docker"):
                yield DockerTab(
                    self.config_path,
                    selected=docker_build.load_selection(self._base),
                )
        with Horizontal(id="savebar"):
            yield Button("Save config", id="save-button", variant="success")
            yield Static("", id="status")
        yield Footer()

    def _make_widget(self, spec: FieldSpec):
        wid = widget_id(spec.path)
        if spec.kind == "choice":
            options = [(c if c != "" else "(unset)", c) for c in spec.choices]
            return Select(options, value=spec.value, allow_blank=False, id=wid)
        if spec.kind == "bool":
            return Select(
                [("true", True), ("false", False)], value=bool(spec.value),
                allow_blank=False, id=wid,
            )
        if spec.kind == "multichoice":
            selected = set(spec.value if isinstance(spec.value, list) else [])
            return SelectionList(
                *[(name, name, name in selected) for name in spec.choices], id=wid
            )
        if spec.kind == "json":
            return Input(value=json.dumps(spec.value), id=wid)
        text = "" if spec.value is None else str(spec.value)
        return Input(value=text, placeholder=spec.kind, id=wid)

    def on_mount(self) -> None:
        self.query_one("#status", Static).update(
            f"Loaded {len(self.specs)} config values from {self.config_path}"
        )

    # -- value access -----------------------------------------------------

    def get_field(self, path: str) -> Any:
        """Current widget value for ``path`` (coerced to the config type)."""
        spec = self._by_path[path]
        widget = self.query_one(f"#{widget_id(path)}")
        if spec.kind == "choice":
            value = widget.value
            return "" if value is None else value
        if spec.kind == "bool":
            return bool(widget.value)
        if spec.kind == "multichoice":
            selected = set(widget.selected)
            return [name for name in spec.choices if name in selected]
        if spec.kind == "json":
            return json.loads(widget.value or "null")
        return self._coerce_text(spec, widget.value)

    def set_field(self, path: str, value: Any) -> None:
        """Programmatically select/enter a value for ``path``."""
        spec = self._by_path[path]
        widget = self.query_one(f"#{widget_id(path)}")
        if spec.kind == "choice":
            widget.value = "" if value is None else value
        elif spec.kind == "bool":
            widget.value = bool(value)
        elif spec.kind == "multichoice":
            widget.deselect_all()
            for name in value or []:
                widget.select(name)
        elif spec.kind == "json":
            widget.value = json.dumps(value)
        else:
            widget.value = "" if value is None else str(value)

    def _coerce_text(self, spec: FieldSpec, text: str) -> Any:
        text = text.strip()
        if spec.kind == "int":
            if not text:
                if spec.optional:
                    return None
                raise ValueError(f"{spec.path}: expected an integer, got empty input")
            return int(text)
        if spec.kind == "float":
            if not text:
                if spec.optional:
                    return None
                raise ValueError(f"{spec.path}: expected a number, got empty input")
            return float(text)
        # free-form string
        if spec.optional and not text:
            return None
        return text

    def collect(self) -> dict[str, Any]:
        """Full config dict: the loaded base overlaid with every widget value."""
        values = {spec.path: self.get_field(spec.path) for spec in self.specs}
        return config_schema.collect_values(self._base, self.specs, values)

    # -- persistence --------------------------------------------------------

    def save(self) -> dict[str, Any]:
        """Validate with the real AppConfig and write the config atomically.

        Raises ``pydantic.ValidationError`` / ``ValueError`` on invalid input
        without touching the file. Returns the exact dict written.
        """
        data = self.collect()
        self.last_saved = config_schema.save_config(self.config_path, data)
        return self.last_saved

    def action_save(self) -> None:
        status = self.query_one("#status", Static)
        try:
            self.save()
        except Exception as exc:  # surface, never crash the UI
            status.update(f"SAVE FAILED: {exc}")
            return
        status.update(f"Saved {len(self.specs)} values to {self.config_path}")

    @on(Button.Pressed, "#save-button")
    def _save_pressed(self, event: Button.Pressed) -> None:
        self.action_save()

    def activate_tab(self, section: str) -> None:
        """Open the tab for a top-level section (e.g. ``"engine"``) or ``"docker"``."""
        self.query_one("#config-tabs", TabbedContent).active = f"tab-{section}"

    @property
    def docker_tab(self) -> DockerTab:
        """The engine-image build tab."""
        return self.query_one(DockerTab)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="claudio-tui",
        description="Browse and edit every Claudio configuration variable.",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="path to config.yaml (default: ./config/config.yaml)",
    )
    args = parser.parse_args(argv)
    ConfigApp(args.config).run()
