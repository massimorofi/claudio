"""Tests for the TUI Docker tab (engine image builds).

Two layers, mirroring ``test_config_tui.py``:

1. **Dependency-free** tests (always run, no Docker daemon anywhere):
   ``claudio_tui.docker_build`` discovers every engine defined in the repo,
   builds the exact ``docker build`` command line per engine (image tag,
   build args, Dockerfile path), reports docker/daemon availability without
   ever raising, refuses to execute when docker is unusable (the fallback
   path renders the commands instead), and persists the multi-selection
   into the Claudio config.

2. **UI pilot tests** (``App.run_test()``, headless, skipped when textual is
   absent): the Docker tab lists the engines with one-line descriptions in a
   ``SelectionList``, renders the would-run commands and exits cleanly when
   docker is unavailable, shows per-engine build progress/errors, and saves
   the selection to the config file.

No test here talks to a Docker daemon: availability is monkeypatched and
execution uses injected fake runners.
"""
from __future__ import annotations

import asyncio
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from claudio_core.settings import AppConfig
from claudio_tui import config_schema, docker_build
from claudio_tui.docker_build import (
    BuildResult,
    BuildRun,
    DockerStatus,
    build_command,
    build_commands,
    discover_engines,
    docker_status,
    get_engine,
    image_tag,
    load_selection,
    plan_builds,
    run_builds,
    save_selection,
    shell_join,
)


def _worktree_root() -> Path:
    """The worktree root (the dir holding ``src/claudio_tui``)."""
    for cand in Path(__file__).resolve().parents:
        if (cand / "src" / "claudio_tui").is_dir():
            return cand
    raise RuntimeError("worktree root with src/claudio_tui not found")


ROOT = _worktree_root()

DOCKERFILE = "docker/backend/Dockerfile"

#: The exact contract per engine: image tag, build args (ENGINE selector +
#: pinned CLI version + the compose UID/GID args), Dockerfile path, context.
EXPECTED_COMMANDS = {
    "adk": [
        "docker", "build", "-f", DOCKERFILE,
        "-t", "claudio/agent:adk-latest",
        "--build-arg", "ENGINE=adk",
        "--build-arg", "CLAUDIO_UID=1000",
        "--build-arg", "CLAUDIO_GID=1000",
        ".",
    ],
    "opencode": [
        "docker", "build", "-f", DOCKERFILE,
        "-t", "claudio/agent:opencode-latest",
        "--build-arg", "ENGINE=opencode",
        "--build-arg", "OPENCODE_VERSION=1.19.6",
        "--build-arg", "CLAUDIO_UID=1000",
        "--build-arg", "CLAUDIO_GID=1000",
        ".",
    ],
    "claude_code": [
        "docker", "build", "-f", DOCKERFILE,
        "-t", "claudio/agent:claude_code-latest",
        "--build-arg", "ENGINE=claude_code",
        "--build-arg", "CLAUDE_CODE_VERSION=0.0.0-pin-me",
        "--build-arg", "CLAUDIO_UID=1000",
        "--build-arg", "CLAUDIO_GID=1000",
        ".",
    ],
}


# ---------------------------------------------------------------------------
# 1. dependency-free: engine discovery
# ---------------------------------------------------------------------------


def test_discovers_every_engine_defined_in_repo():
    """ADK, Claude Code and OpenCode are all listed, each with a one-line
    plain-language description."""
    engines = discover_engines()
    ids = [e.engine_id for e in engines]
    assert {"adk", "opencode", "claude_code"} <= set(ids)
    assert len(ids) == len(set(ids)), "no duplicate engines"
    for engine in engines:
        assert engine.label and engine.description
        assert "\n" not in engine.description, "description must be one line"
        assert engine.dockerfile == DOCKERFILE
        assert engine.build_args.get("ENGINE") == engine.engine_id


def test_engine_ids_match_the_backend_factory():
    """The tab never drops an engine the backend factory can construct."""
    src = (ROOT / "claudio-backend" / "src" / "claudio_backend" / "engine"
           / "factory.py").read_text()
    handled = set(re.findall(r'selected\s*==\s*"([a-z0-9_]+)"', src))
    handled |= {"adk"}  # the factory matches adk via `selected in (...)`
    assert handled <= {e.engine_id for e in discover_engines()}


# ---------------------------------------------------------------------------
# 1b. dependency-free: exact docker build command lines (acceptance (a))
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("engine_id", sorted(EXPECTED_COMMANDS))
def test_build_command_per_engine_is_exact(engine_id):
    """Selecting one engine yields exactly its docker build command line."""
    cmd = build_command(get_engine(engine_id))
    assert cmd == EXPECTED_COMMANDS[engine_id]
    # The pieces the task names explicitly: image tag, build args, Dockerfile.
    assert image_tag(get_engine(engine_id)) == EXPECTED_COMMANDS[engine_id][
        EXPECTED_COMMANDS[engine_id].index("-t") + 1
    ]
    assert cmd[cmd.index("-f") + 1] == DOCKERFILE


def test_build_commands_follow_selection_order_and_tag_custom():
    """A multi-selection produces one command per engine, in order, honouring
    a custom tag and context."""
    cmds = build_commands(["claude_code", "adk"], tag="1.2.3", context="/repo")
    assert len(cmds) == 2
    assert cmds[0][cmds[0].index("-t") + 1] == "claudio/agent:claude_code-1.2.3"
    assert cmds[1][cmds[1].index("-t") + 1] == "claudio/agent:adk-1.2.3"
    assert cmds[0][-1] == "/repo" and cmds[1][-1] == "/repo"
    # ENGINE selector present for each.
    assert "ENGINE=claude_code" in cmds[0] and "ENGINE=adk" in cmds[1]


def test_docker_build_module_imports_without_textual():
    """``claudio_tui.docker_build`` must import with textual blocked and no
    Docker daemon involved."""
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
        "import claudio_tui.docker_build as db\n"
        "assert db.build_commands(['adk'])\n"
        "print('ok')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True, text=True, env=env, cwd=ROOT, timeout=60,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"


# ---------------------------------------------------------------------------
# 1c. dependency-free: docker availability + fallback (acceptance (b))
# ---------------------------------------------------------------------------


def test_docker_status_unavailable_when_binary_missing(monkeypatch):
    """No docker binary on PATH → unavailable with a clear reason, no raise."""
    monkeypatch.setattr(docker_build.shutil, "which", lambda _: None)
    status = docker_status()
    assert not status.available
    assert "not found" in status.reason


def test_docker_status_unavailable_when_daemon_unreachable(monkeypatch):
    """Binary present but daemon down (docker info fails) → unavailable."""
    monkeypatch.setattr(docker_build.shutil, "which", lambda _: "/usr/bin/docker")

    def boom(*args, **kwargs):
        raise OSError("connection refused on /var/run/docker.sock")

    monkeypatch.setattr(docker_build.subprocess, "run", boom)
    status = docker_status()
    assert not status.available
    assert "daemon" in status.reason

    def failing_info(*args, **kwargs):
        return subprocess.CompletedProcess(args, 1, "", "Cannot connect to the Docker daemon")

    monkeypatch.setattr(docker_build.subprocess, "run", failing_info)
    status = docker_status()
    assert not status.available
    assert "Cannot connect to the Docker daemon" in status.reason


def test_plan_builds_fallback_renders_exact_commands(monkeypatch):
    """Without docker the plan still carries every command and says so."""
    monkeypatch.setattr(docker_build.shutil, "which", lambda _: None)
    plan = plan_builds(["adk", "opencode"])
    assert not plan.docker_available
    assert "not found" in (plan.reason or "")
    assert plan.commands == [EXPECTED_COMMANDS["adk"], EXPECTED_COMMANDS["opencode"]]
    rendered = plan.render()
    assert "Docker is not available" in rendered
    assert shell_join(EXPECTED_COMMANDS["adk"]) in rendered
    assert shell_join(EXPECTED_COMMANDS["opencode"]) in rendered


def test_run_builds_refuses_without_docker_and_never_executes(monkeypatch):
    """The fallback path returns cleanly; the runner is never invoked."""
    monkeypatch.setattr(docker_build.shutil, "which", lambda _: None)
    calls: list = []

    def runner(cmd, **kwargs):
        calls.append(cmd)
        raise AssertionError("must not execute without docker")

    run = run_builds(["adk", "claude_code"], runner=runner)
    assert not run.executed
    assert run.results == []
    assert "docker not available" in run.reason
    assert calls == []


def test_run_builds_executes_and_reports_errors():
    """With docker available, each command runs via the injected runner; a
    failing build is reported as an error and stops the run (no raise)."""
    ok = DockerStatus(True, "docker daemon reachable")
    seen: list[list[str]] = []

    def runner(cmd, **kwargs):
        seen.append(cmd)
        code = 0 if "claudio/agent:adk-latest" in cmd else 1
        return subprocess.CompletedProcess(cmd, code, "", "" if code == 0 else "step failed")

    run = run_builds(["adk", "opencode"], status=ok, runner=runner)
    assert run.executed
    assert seen == [EXPECTED_COMMANDS["adk"], EXPECTED_COMMANDS["opencode"]]
    assert [r.engine_id for r in run.results] == ["adk", "opencode"]
    assert run.results[0].ok and run.results[0].returncode == 0
    assert not run.results[1].ok and "step failed" in run.results[1].output

    # A failing first build stops the run before the second engine.
    run2 = run_builds(["opencode", "adk"], status=ok, runner=runner)
    assert [r.engine_id for r in run2.results] == ["opencode"]


# ---------------------------------------------------------------------------
# 1d. dependency-free: selection persistence into the Claudio config
# ---------------------------------------------------------------------------


def test_selection_persists_to_config_and_round_trips(tmp_path):
    """The multi-selection is written through the real config mechanism and
    reads back as a valid Claudio configuration."""
    cfg = tmp_path / "config.yaml"
    written = save_selection(cfg, ["opencode", "claude_code"])
    assert cfg.exists()
    on_disk = yaml.safe_load(cfg.read_text())
    assert on_disk["docker"]["build_images"] == ["opencode", "claude_code"]
    AppConfig.model_validate(on_disk)  # still a valid Claudio config
    # Round-trip through the merged-config loader.
    assert load_selection(config_schema.load_config(cfg)) == ["opencode", "claude_code"]
    assert written["docker"]["build_images"] == ["opencode", "claude_code"]


def test_load_selection_ignores_unknown_and_missing(tmp_path):
    """Unknown engine ids and a missing config degrade to an empty list."""
    assert load_selection(None) == []
    assert load_selection({}) == []
    assert load_selection({"docker": {"build_images": ["not-an-engine", "adk"]}}) == ["adk"]
    cfg = tmp_path / "config.yaml"
    cfg.write_text("docker:\n  build_images: [bogus_engine]\n")
    assert load_selection(config_schema.load_config(cfg)) == []


# ---------------------------------------------------------------------------
# 2. UI pilot tests — skipped when textual is not installed
# ---------------------------------------------------------------------------


def _textual():
    pytest.importorskip("textual")
    from textual.widgets import SelectionList, TabbedContent, TabPane

    from claudio_tui.app import ConfigApp

    return ConfigApp, SelectionList, TabbedContent, TabPane


def test_pilot_docker_tab_lists_engines_with_descriptions(tmp_path):
    """The app has a docker tab whose SelectionList shows one line per engine
    (label + plain-language description) — a SelectionList, not free text."""
    ConfigApp, SelectionList, TabbedContent, TabPane = _textual()
    app = ConfigApp(tmp_path / "config.yaml")

    async def scenario():
        async with app.run_test() as pilot:
            tabs = app.query_one("#config-tabs", TabbedContent)
            assert "tab-docker" in [pane.id for pane in tabs.query(TabPane)]
            app.activate_tab("docker")
            await pilot.pause()
            assert tabs.active == "tab-docker"
            widget = app.docker_tab.query_one("#docker-engines", SelectionList)
            values = [str(opt.value) for opt in widget.options]
            assert {"adk", "opencode", "claude_code"} <= set(values)
            prompts = {
                str(opt.value): str(opt.prompt) for opt in widget.options
            }
            for engine in discover_engines():
                assert engine.label in prompts[engine.engine_id]
                assert engine.description in prompts[engine.engine_id]

    asyncio.run(scenario())


def test_pilot_docker_tab_no_docker_fallback_renders_commands(tmp_path, monkeypatch):
    """Acceptance (b) in the UI: with docker missing, clicking Build shows the
    exact commands that would run and the app exits cleanly (no crash)."""
    ConfigApp, _, _, _ = _textual()
    monkeypatch.setattr(
        docker_build, "docker_status",
        lambda **kw: DockerStatus(False, "docker binary not found on PATH"),
    )
    app = ConfigApp(tmp_path / "config.yaml")

    async def scenario():
        async with app.run_test() as pilot:
            app.activate_tab("docker")
            await pilot.pause()
            app.docker_tab.set_selected(["adk", "claude_code"])
            await pilot.click("#docker-build-button")
            await pilot.pause()
            output = app.docker_tab.last_output
            assert "Docker is not available" in output
            assert "docker binary not found on PATH" in output
            assert shell_join(EXPECTED_COMMANDS["adk"]) in output
            assert shell_join(EXPECTED_COMMANDS["claude_code"]) in output
            assert app.is_running  # degraded gracefully, did not crash

    asyncio.run(scenario())
    assert not app.is_running  # run_test shut the app down cleanly


def test_pilot_docker_tab_shows_build_progress_and_errors(tmp_path, monkeypatch):
    """With docker available the tab runs the builds and appends per-engine
    OK/FAIL progress lines, including the failing build's error output."""
    ConfigApp, _, _, _ = _textual()
    monkeypatch.setattr(
        docker_build, "docker_status",
        lambda **kw: DockerStatus(True, "docker daemon reachable"),
    )

    def fake_run_builds(selected, *, status=None, **kwargs):
        results = [
            BuildResult(eid, build_command(get_engine(eid)),
                        0 if eid == "adk" else 1, eid == "adk",
                        "" if eid == "adk" else "error: step failed")
            for eid in selected
        ]
        return BuildRun(True, "builds executed", results)

    monkeypatch.setattr(docker_build, "run_builds", fake_run_builds)
    app = ConfigApp(tmp_path / "config.yaml")

    async def scenario():
        async with app.run_test() as pilot:
            app.activate_tab("docker")
            await pilot.pause()
            app.docker_tab.set_selected(["adk", "opencode"])
            await pilot.click("#docker-build-button")
            await pilot.pause()
            output = app.docker_tab.last_output
            assert "Docker is available" in output
            assert "OK   " in output
            assert "FAIL " in output
            assert "error: step failed" in output
            assert shell_join(EXPECTED_COMMANDS["opencode"]) in output
            assert app.is_running

    asyncio.run(scenario())


def test_pilot_docker_tab_saves_selection_to_config(tmp_path):
    """Selecting engines and clicking Save persists them into config.yaml;
    a fresh app pre-selects what was saved."""
    ConfigApp, SelectionList, _, _ = _textual()
    cfg = tmp_path / "config.yaml"

    async def scenario():
        app = ConfigApp(cfg)
        async with app.run_test() as pilot:
            app.activate_tab("docker")
            await pilot.pause()
            app.docker_tab.set_selected(["opencode", "claude_code"])
            await pilot.click("#docker-save-button")
            await pilot.pause()
            assert "Saved selection" in app.docker_tab.last_output

    asyncio.run(scenario())
    written = yaml.safe_load(cfg.read_text())
    assert written["docker"]["build_images"] == ["opencode", "claude_code"]
    AppConfig.model_validate(written)

    # Reload: the saved selection comes back pre-selected in the tab.
    app2 = ConfigApp(cfg)
    assert docker_build.load_selection(app2._base) == ["opencode", "claude_code"]

    async def scenario2():
        async with app2.run_test() as pilot:
            app2.activate_tab("docker")
            await pilot.pause()
            widget = app2.docker_tab.query_one("#docker-engines", SelectionList)
            assert set(app2.docker_tab.selected) == {"opencode", "claude_code"}
            assert set(widget.selected) == {"opencode", "claude_code"}

    asyncio.run(scenario2())
