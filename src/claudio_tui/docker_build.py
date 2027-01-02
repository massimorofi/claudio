"""Docker image build planning for the Claudio engines.

This module is deliberately **free of ``textual`` and of any running Docker
daemon**: it only *plans* the exact ``docker build`` command lines for the
engine images defined in this repository, and reports whether Docker is
usable. The Textual Docker tab in :mod:`claudio_tui.docker_tab` renders the
plan; when Docker is missing or the daemon is unreachable the tab shows the
commands that *would* run instead of crashing.

Engines are discovered from the repo itself:

* the registry below (one entry per engine image, with a plain-language
  description and the build args the Dockerfile expects),
* :data:`claudio_tui.config_schema.ENUM_CHOICES["engine.kind"]` (mirrors the
  ``EngineConfig._validate_kind`` allowed set),
* the ``selected == "<id>"`` branches in
  ``claudio-backend/src/claudio_backend/engine/factory.py``.

Any id found by the latter two but missing from the registry still appears
(with a generic description), so a newly added engine is never silently
dropped from the tab.

The command contract (asserted per engine in
``claudio-backend/tests/tui/test_docker_tab.py``)::

    docker build -f docker/backend/Dockerfile -t claudio/agent:<engine>-<tag>
                 --build-arg ENGINE=<engine> [--build-arg <PIN>=<version>]...
                 --build-arg CLAUDIO_UID=<uid> --build-arg CLAUDIO_GID=<gid> .

mirroring ``compose.yaml`` + ``compose.engine-*.yaml`` (same Dockerfile, same
build args, per-engine image tag so several engine images can coexist).
"""
from __future__ import annotations

import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

# ---------------------------------------------------------------------------
# Engine registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EngineImage:
    """One buildable engine image: what it is and how to build it."""

    engine_id: str            # config value, e.g. "claude_code"
    label: str                # short display name, e.g. "Claude Code"
    description: str          # one-line plain-language description
    dockerfile: str = "docker/backend/Dockerfile"
    image_repo: str = "claudio/agent"
    #: build args baked into the image (ENGINE selector + pinned CLI version)
    build_args: dict[str, str] = field(default_factory=dict)


#: The engine images this repo knows how to build (docker/backend/Dockerfile
#: takes ``ARG ENGINE`` and installs the matching pinned CLI; version pins
#: mirror the defaults in the compose.engine-*.yaml overrides).
_REGISTRY: list[EngineImage] = [
    EngineImage(
        engine_id="adk",
        label="ADK",
        description=(
            "Default engine: the Google ADK agent runs in-process inside the "
            "Python backend image; no extra CLI is installed."
        ),
        build_args={"ENGINE": "adk"},
    ),
    EngineImage(
        engine_id="opencode",
        label="OpenCode",
        description=(
            "Backend image with the pinned OpenCode CLI baked in; used when "
            "engine.kind=opencode."
        ),
        build_args={"ENGINE": "opencode", "OPENCODE_VERSION": "1.19.6"},
    ),
    EngineImage(
        engine_id="claude_code",
        label="Claude Code",
        description=(
            "Backend image with the pinned Claude Code CLI baked in; used when "
            "engine.kind=claude_code."
        ),
        build_args={"ENGINE": "claude_code", "CLAUDE_CODE_VERSION": "0.0.0-pin-me"},
    ),
    EngineImage(
        engine_id="qwen_code",
        label="Qwen Code",
        description=(
            "Backend image with the pinned Qwen Code CLI baked in (the image "
            "provides the Node.js 22+ runtime it requires); used when "
            "engine.kind=qwen_code."
        ),
        build_args={"ENGINE": "qwen_code", "QWEN_CODE_VERSION": "0.36.1"},
    ),
]

_GENERIC_DESCRIPTION = (
    "Backend image variant for the {id} engine (see docker/backend/Dockerfile)."
)


def _factory_engine_ids() -> list[str]:
    """Engine ids handled by ``create_engine`` in the backend factory source."""
    try:
        root = Path(__file__).resolve().parents[2]
        src = (root / "claudio-backend" / "src" / "claudio_backend" / "engine"
               / "factory.py").read_text()
    except OSError:
        return []
    # Only the `selected == "<id>"` branches: the `selected in (...)` tuple
    # holds aliases of existing engines (e.g. "google_adk"), not new engines.
    return re.findall(r'selected\s*==\s*"([a-z0-9_]+)"', src)


def _schema_engine_ids() -> list[str]:
    """Engine ids from the config schema's enumerated ``engine.kind`` choices."""
    try:
        from .config_schema import ENUM_CHOICES

        return list(ENUM_CHOICES.get("engine.kind", []))
    except Exception:  # pragma: no cover - schema import must never break planning
        return []


def discover_engines() -> list[EngineImage]:
    """Every engine defined in the repo, registry order first, then extras.

    Extras (ids found in the config schema or the backend factory but absent
    from the registry) get a generic description and the default
    ``ENGINE=<id>`` build arg, so they are still buildable from the tab.
    """
    engines: dict[str, EngineImage] = {e.engine_id: e for e in _REGISTRY}
    for engine_id in [*_schema_engine_ids(), *_factory_engine_ids()]:
        if engine_id in engines:
            continue
        engines[engine_id] = EngineImage(
            engine_id=engine_id,
            label=engine_id.replace("_", " ").title(),
            description=_GENERIC_DESCRIPTION.format(id=engine_id),
            build_args={"ENGINE": engine_id},
        )
    return list(engines.values())


def get_engine(engine_id: str) -> EngineImage:
    """The :class:`EngineImage` for ``engine_id`` (raises ``KeyError`` if unknown)."""
    for engine in discover_engines():
        if engine.engine_id == engine_id:
            return engine
    raise KeyError(f"unknown engine {engine_id!r}")


# ---------------------------------------------------------------------------
# Command construction
# ---------------------------------------------------------------------------

DEFAULT_TAG = "latest"
DEFAULT_CONTEXT = "."
DEFAULT_UID = "1000"
DEFAULT_GID = "1000"


def image_tag(engine: EngineImage, tag: str = DEFAULT_TAG) -> str:
    """Per-engine image tag, e.g. ``claudio/agent:opencode-latest``."""
    return f"{engine.image_repo}:{engine.engine_id}-{tag}"


def build_command(
    engine: EngineImage,
    *,
    tag: str = DEFAULT_TAG,
    context: str = DEFAULT_CONTEXT,
    uid: str | None = DEFAULT_UID,
    gid: str | None = DEFAULT_GID,
    extra_build_args: dict[str, str] | None = None,
) -> list[str]:
    """The exact ``docker build`` argv for one engine image.

    ``uid``/``gid`` map to the ``CLAUDIO_UID``/``CLAUDIO_GID`` build args
    ``compose.yaml`` passes (pass ``None`` to omit them);
    ``extra_build_args`` overrides/adds build args on top of the engine's.
    """
    args = dict(engine.build_args)
    if uid is not None:
        args["CLAUDIO_UID"] = str(uid)
    if gid is not None:
        args["CLAUDIO_GID"] = str(gid)
    if extra_build_args:
        args.update(extra_build_args)
    cmd = ["docker", "build", "-f", engine.dockerfile, "-t", image_tag(engine, tag)]
    for key, value in args.items():
        cmd += ["--build-arg", f"{key}={value}"]
    cmd.append(context)
    return cmd


def build_commands(
    selected: Sequence[str],
    *,
    tag: str = DEFAULT_TAG,
    context: str = DEFAULT_CONTEXT,
    uid: str | None = DEFAULT_UID,
    gid: str | None = DEFAULT_GID,
) -> list[list[str]]:
    """One ``docker build`` argv per selected engine id, in selection order."""
    return [
        build_command(get_engine(eid), tag=tag, context=context, uid=uid, gid=gid)
        for eid in selected
    ]


def shell_join(argv: Sequence[str]) -> str:
    """Display form of a command line (shell-quoted, one line)."""
    return shlex.join(argv)


# ---------------------------------------------------------------------------
# Docker availability (never raises)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DockerStatus:
    """Whether the ``docker`` CLI and its daemon are usable."""

    available: bool
    reason: str
    version: str | None = None


def docker_status(docker_bin: str = "docker", timeout: float = 10.0) -> DockerStatus:
    """Check the docker CLI and daemon without ever raising.

    * binary missing from PATH → unavailable ("docker binary not found…")
    * ``docker info`` fails / times out → unavailable ("docker daemon …")
    """
    if shutil.which(docker_bin) is None:
        return DockerStatus(False, f"{docker_bin} binary not found on PATH")
    try:
        proc = subprocess.run(
            [docker_bin, "info"], capture_output=True, text=True, timeout=timeout
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return DockerStatus(False, f"docker daemon unreachable: {exc}")
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        first = detail[0] if detail else f"exit code {proc.returncode}"
        return DockerStatus(False, f"docker daemon unreachable: {first}")
    version = (proc.stdout or "").strip().splitlines()
    return DockerStatus(True, "docker daemon reachable", version=version[0] if version else None)


# ---------------------------------------------------------------------------
# Planning and (optional) execution
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BuildPlan:
    """What would be built, and whether Docker can actually do it right now."""

    commands: list[list[str]]
    docker_available: bool
    reason: str | None = None

    def render(self) -> str:
        """Human-readable plan shown in the tab (commands always included)."""
        lines = []
        if not self.commands:
            lines.append("No engines selected.")
            return "\n".join(lines)
        if self.docker_available:
            lines.append("Docker is available. Running these builds:")
        else:
            lines.append(
                f"Docker is not available ({self.reason}). "
                "These are the exact commands that would run:"
            )
        lines += [shell_join(cmd) for cmd in self.commands]
        return "\n".join(lines)


def plan_builds(
    selected: Sequence[str],
    *,
    status: DockerStatus | None = None,
    **command_kwargs: Any,
) -> BuildPlan:
    """Plan the builds for ``selected`` engine ids (no daemon required)."""
    status = status or docker_status()
    return BuildPlan(
        commands=build_commands(selected, **command_kwargs),
        docker_available=status.available,
        reason=None if status.available else status.reason,
    )


@dataclass(frozen=True)
class BuildResult:
    """Outcome of one ``docker build`` execution attempt."""

    engine_id: str
    command: list[str]
    returncode: int | None
    ok: bool
    output: str = ""


@dataclass(frozen=True)
class BuildRun:
    """Result of a whole build request (possibly not executed at all)."""

    executed: bool
    reason: str
    results: list[BuildResult] = field(default_factory=list)


def run_builds(
    selected: Sequence[str],
    *,
    status: DockerStatus | None = None,
    runner: Callable[..., subprocess.CompletedProcess] = subprocess.run,
    timeout: float | None = None,
    **command_kwargs: Any,
) -> BuildRun:
    """Execute the planned builds, or refuse cleanly when Docker is unusable.

    ``runner`` is injectable for tests; it is only ever called when the
    docker CLI and daemon are available. A failing build stops the run and
    is reported as an error, never raised.
    """
    status = status or docker_status()
    if not status.available:
        return BuildRun(False, f"docker not available: {status.reason}")
    results: list[BuildResult] = []
    for engine_id in selected:
        cmd = build_command(get_engine(engine_id), **command_kwargs)
        try:
            proc = runner(cmd, capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            results.append(BuildResult(engine_id, cmd, None, False, str(exc)))
            break
        output = ((proc.stdout or "") + (proc.stderr or "")).strip()
        ok = proc.returncode == 0
        results.append(BuildResult(engine_id, cmd, proc.returncode, ok, output))
        if not ok:
            break
    return BuildRun(True, "builds executed", results)


# ---------------------------------------------------------------------------
# Selection persistence (config.yaml, same mechanism as the config TUI)
# ---------------------------------------------------------------------------

#: dotted config path the multi-selection is persisted to. ``AppConfig``
#: ignores unknown sections (pydantic default), so the key round-trips
#: through validation and the atomic YAML write untouched.
SELECTION_CONFIG_PATH = "docker.build_images"


def load_selection(config_dict: dict[str, Any] | None) -> list[str]:
    """Previously persisted engine ids (empty when unset/invalid)."""
    known = {e.engine_id for e in discover_engines()}
    section = (config_dict or {}).get("docker")
    value = section.get("build_images") if isinstance(section, dict) else None
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and v in known]


def save_selection(config_path: str | Path, engine_ids: Sequence[str]) -> dict:
    """Persist the selection into the Claudio config and return what was written.

    Goes through :func:`claudio_tui.config_schema.save_config` (pydantic
    validation + atomic write), so the file stays a valid Claudio config.
    """
    from . import config_schema

    path = Path(config_path)
    data = config_schema.load_config(path)
    config_schema.set_path(data, SELECTION_CONFIG_PATH, list(engine_ids))
    return config_schema.save_config(path, data)
