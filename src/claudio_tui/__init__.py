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
"""

__version__ = "0.1.0"
