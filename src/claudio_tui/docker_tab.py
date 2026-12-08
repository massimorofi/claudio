"""Docker tab: pick engine images, build them, persist the selection.

The tab lists every engine image defined in the repo (one line of plain
language each), lets the user multi-select which images to build with a
``SelectionList`` (this Textual build has no ``MultiSelect``/``CheckboxGroup``),
shows build progress and errors, and saves the selection into the Claudio
config.

All command construction and docker probing lives in
:mod:`claudio_tui.docker_build` (importable without textual and without a
Docker daemon). When docker is missing or the daemon is unreachable the tab
renders the exact ``docker build`` commands that *would* run — it never
crashes.
"""
from __future__ import annotations

from pathlib import Path

from textual import on
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, SelectionList, Static

from . import docker_build
from .docker_build import EngineImage


class DockerTab(Vertical):
    """Engine-image build picker embedded as a tab in :class:`ConfigApp`."""

    DEFAULT_CSS = """
    DockerTab { padding: 1 2; }
    DockerTab #docker-engines { height: auto; margin-bottom: 1; }
    DockerTab #docker-buttons { height: auto; margin-bottom: 1; }
    DockerTab #docker-build-button { margin-right: 2; }
    DockerTab #docker-output { height: auto; margin-top: 1; }
    """

    def __init__(
        self,
        config_path: str | Path,
        engines: list[EngineImage] | None = None,
        selected: list[str] | None = None,
    ) -> None:
        super().__init__()
        self.config_path = Path(config_path)
        self.engines = engines if engines is not None else docker_build.discover_engines()
        self._initial = set(selected or [])
        #: plain text of the output panel (plan / progress / errors)
        self.last_output = ""

    def compose(self):
        yield Static(
            "Select the engine images to build, then build or save the "
            "selection. Each image is the Claudio agent backend with that "
            "engine's CLI baked in.",
            id="docker-intro",
        )
        yield SelectionList(
            *[
                (f"{e.label} — {e.description}", e.engine_id, e.engine_id in self._initial)
                for e in self.engines
            ],
            id="docker-engines",
        )
        with Horizontal(id="docker-buttons"):
            yield Button("Save selection", id="docker-save-button", variant="primary")
            yield Button("Build selected images", id="docker-build-button", variant="success")
        yield Static("", id="docker-output")

    # -- state ------------------------------------------------------------

    @property
    def selected(self) -> list[str]:
        """Selected engine ids, in registry order."""
        chosen = set(self.query_one("#docker-engines", SelectionList).selected)
        return [e.engine_id for e in self.engines if e.engine_id in chosen]

    def set_selected(self, engine_ids: list[str]) -> None:
        widget = self.query_one("#docker-engines", SelectionList)
        widget.deselect_all()
        for engine_id in engine_ids:
            widget.select(engine_id)

    def _output(self) -> Static:
        return self.query_one("#docker-output", Static)

    def _show(self, text: str) -> None:
        self.last_output = text
        self._output().update(text)

    # -- actions ------------------------------------------------------------

    @on(Button.Pressed, "#docker-save-button")
    def _save_pressed(self, event: Button.Pressed) -> None:
        self.save_selection()

    def save_selection(self) -> dict:
        """Persist the current selection into the Claudio config file."""
        ids = self.selected
        try:
            written = docker_build.save_selection(self.config_path, ids)
        except Exception as exc:  # never crash the UI on a bad write
            self._show(f"SAVE FAILED: {exc}")
            raise
        self._show(
            f"Saved selection of {len(ids)} engine(s) to {self.config_path}"
        )
        return written

    @on(Button.Pressed, "#docker-build-button")
    def _build_pressed(self, event: Button.Pressed) -> None:
        self.build_selected()

    def build_selected(self) -> docker_build.BuildRun:
        """Show the plan, then run the builds when docker is usable.

        With no docker binary or an unreachable daemon this only renders the
        exact commands that would run and returns cleanly. Each executed
        engine appends its progress line (``OK``/``FAIL`` + error output) to
        the panel; a failing build stops the run without crashing the UI.
        """
        ids = self.selected
        status = docker_build.docker_status()
        plan = docker_build.plan_builds(ids, status=status)
        lines = [plan.render()]
        self._show("\n".join(lines))
        if not plan.docker_available or not plan.commands:
            return docker_build.BuildRun(False, plan.reason or "nothing to build")
        results: list[docker_build.BuildResult] = []
        for engine_id in ids:
            run = docker_build.run_builds([engine_id], status=status)
            result = run.results[0]
            results.append(result)
            command = docker_build.shell_join(result.command)
            if result.ok:
                lines.append(f"OK   {command}")
            else:
                detail = result.output or (
                    f"exit code {result.returncode}"
                    if result.returncode is not None else "could not run"
                )
                lines.append(f"FAIL {command}\n{detail}")
            self._show("\n".join(lines))
            if not result.ok:
                break
        return docker_build.BuildRun(True, "builds executed", results)
