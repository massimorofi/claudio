"""claudio_tui — terminal UI for browsing and editing Claudio's configuration.

Run with::

    PYTHONPATH=src:claudio-core/src python3 -m claudio_tui [--config path/to/config.yaml]

Every variable of :class:`claudio_core.settings.AppConfig` is exposed in a
tabbed form (one tab per top-level section). Variables with a known set of
possible values — engines, modes, providers, log levels, boolean flags, the
tool list — are rendered as selectable choice lists; only genuinely free-form
values (paths, URLs, model names, numbers) use text input. Saving writes the
config through the existing mechanism (``claudio_core.settings``: pydantic
validation + atomic YAML write), so the resulting file is always a valid
Claudio configuration.

The schema and the load/save logic live in :mod:`claudio_tui.config_schema`,
which imports cleanly without ``textual`` installed; the Textual app in
:mod:`claudio_tui.app` builds on top of it.

A **Docker** tab (``claudio_tui.docker_tab``) lists every engine image
defined in the repo (ADK, OpenCode, Claude Code, …) with one-line
descriptions, multi-selects which images to build, shows build progress and
errors, and persists the selection into the config. The command
construction and docker-availability probing live in
:mod:`claudio_tui.docker_build` — importable without ``textual`` and without
a running Docker daemon; when docker is missing the tab renders the exact
``docker build`` commands that would run instead of crashing.
"""

__version__ = "0.1.0"
