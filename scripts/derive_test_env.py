#!/usr/bin/env python3
"""Derive test-environment settings from repository configuration files.

Scans pyproject.toml, pytest.ini, tox.ini, setup.cfg, Makefile and
.github/workflows/*.yml for required PYTHONPATH entries (e.g. ``benchmark``)
and install steps, then emits shell-compatible ``export PYTHONPATH=...``
lines (with ``--export``, always emitting at least a default PYTHONPATH)
plus a recommended pytest command.
"""

from __future__ import annotations

import argparse
import re
import sys
from configparser import ConfigParser, Error as ConfigParserError
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    tomllib = None

DEFAULT_PYTHONPATH = "."

_ENTRY_SPLIT_RE = re.compile(r"[\s:]+")
_MAKEFILE_PYTHONPATH_RE = re.compile(r"PYTHONPATH\s*[:+?]?=\s*([^\s#'\"]+)")
_WORKFLOW_PYTHONPATH_RE = re.compile(r"PYTHONPATH\s*:\s*[\"']?([^\s\"'#]+)")
_PIP_INSTALL_RE = re.compile(
    r"(?:python3?(?:\.\d+)?\s+-m\s+)?pip3?\s+install[^\n\"']+"
)


def _split_entries(value: str) -> list[str]:
    return [part for part in _ENTRY_SPLIT_RE.split(value.strip()) if part]


def _extend_unique(dst: list[str], items: list[str]) -> None:
    for item in items:
        if item and item not in dst:
            dst.append(item)


def _read_ini_section(path: Path, section: str):
    if not path.is_file():
        return None
    parser = ConfigParser(interpolation=None)
    try:
        parser.read(path, encoding="utf-8")
    except (ConfigParserError, OSError, UnicodeDecodeError):
        return None
    if parser.has_section(section):
        return parser[section]
    return None


def _ini_pythonpath(section, key: str = "pythonpath") -> list[str]:
    if section is None:
        return []
    value = section.get(key, "").strip()
    return _split_entries(value) if value else []


def _from_pyproject(root: Path) -> tuple[list[str], list[str], list[str]]:
    entries: list[str] = []
    installs: list[str] = []
    testpaths: list[str] = []
    path = root / "pyproject.toml"
    if not path.is_file() or tomllib is None:
        return entries, installs, testpaths
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return entries, installs, testpaths
    ini_options = data.get("tool", {}).get("pytest", {}).get("ini_options", {})
    pythonpath = ini_options.get("pythonpath")
    if isinstance(pythonpath, str):
        _extend_unique(entries, _split_entries(pythonpath))
    elif isinstance(pythonpath, list):
        for item in pythonpath:
            if isinstance(item, str):
                _extend_unique(entries, _split_entries(item))
    configured_testpaths = ini_options.get("testpaths")
    if isinstance(configured_testpaths, list):
        testpaths = [str(item) for item in configured_testpaths if item]
    project = data.get("project")
    if isinstance(project, dict) and project.get("name"):
        extras = project.get("optional-dependencies", {})
        target = ".[dev]" if isinstance(extras, dict) and "dev" in extras else "."
        installs.append(f"python3 -m pip install -e {target}")
    return entries, installs, testpaths


def _from_pytest_ini(root: Path) -> tuple[list[str], list[str], list[str]]:
    section = _read_ini_section(root / "pytest.ini", "pytest")
    testpaths = _ini_pythonpath(section, "testpaths")
    return _ini_pythonpath(section), [], testpaths


def _from_tox_ini(root: Path) -> tuple[list[str], list[str], list[str]]:
    entries: list[str] = []
    installs: list[str] = []
    pytest_section = _read_ini_section(root / "tox.ini", "pytest")
    _extend_unique(entries, _ini_pythonpath(pytest_section))
    testpaths = _ini_pythonpath(pytest_section, "testpaths")
    testenv = _read_ini_section(root / "tox.ini", "testenv")
    if testenv is not None:
        deps = testenv.get("deps", "")
        for dep in deps.splitlines():
            dep = dep.strip()
            if dep and not dep.startswith("#"):
                installs.append(f"python3 -m pip install {dep}")
        setenv = testenv.get("setenv", "")
        for match in _MAKEFILE_PYTHONPATH_RE.finditer(setenv):
            _extend_unique(entries, _split_entries(match.group(1)))
    return entries, installs, testpaths


def _from_setup_cfg(root: Path) -> tuple[list[str], list[str], list[str]]:
    section = _read_ini_section(root / "setup.cfg", "tool:pytest")
    testpaths = _ini_pythonpath(section, "testpaths")
    return _ini_pythonpath(section), [], testpaths


def _from_makefile(root: Path) -> tuple[list[str], list[str], list[str]]:
    entries: list[str] = []
    installs: list[str] = []
    path = root / "Makefile"
    if not path.is_file():
        return entries, installs, []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return entries, installs, []
    for match in _MAKEFILE_PYTHONPATH_RE.finditer(text):
        _extend_unique(entries, _split_entries(match.group(1)))
    for match in _PIP_INSTALL_RE.finditer(text):
        installs.append(match.group(0).strip())
    return entries, installs, []


def _from_workflows(root: Path) -> tuple[list[str], list[str], list[str]]:
    entries: list[str] = []
    installs: list[str] = []
    for pattern in (".github/workflows/*.yml", ".github/workflows/*.yaml"):
        for path in sorted(root.glob(pattern)):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for match in _WORKFLOW_PYTHONPATH_RE.finditer(text):
                _extend_unique(entries, _split_entries(match.group(1)))
            for match in _PIP_INSTALL_RE.finditer(text):
                installs.append(match.group(0).strip())
    return entries, installs, []


def derive(root=".") -> dict:
    """Scan configuration files under ``root`` and collect test-env settings."""
    root = Path(root)
    result = {"pythonpath": [], "install_steps": [], "testpaths": []}
    for source in (
        _from_pyproject,
        _from_pytest_ini,
        _from_tox_ini,
        _from_setup_cfg,
        _from_makefile,
        _from_workflows,
    ):
        entries, installs, testpaths = source(root)
        _extend_unique(result["pythonpath"], entries)
        _extend_unique(result["install_steps"], installs)
        _extend_unique(result["testpaths"], testpaths)
    return result


def pytest_command(result: dict, root=".") -> str:
    """Return the recommended pytest command line."""
    paths = list(result.get("testpaths") or [])
    if not paths and (Path(root) / "tests").is_dir():
        paths = ["tests"]
    target = " ".join(paths) if paths else "."
    return f"python3 -m pytest {target} -q"


def format_export(result: dict, root=".") -> str:
    """Render shell-compatible export lines plus install/test guidance."""
    entries = result.get("pythonpath") or []
    joined = ":".join(entries) if entries else DEFAULT_PYTHONPATH
    lines = [f'export PYTHONPATH="{joined}"']
    install_steps = result.get("install_steps") or []
    if install_steps:
        lines.append("# Install steps:")
        lines.extend(f"#   {step}" for step in install_steps)
    lines.append("# Recommended test command:")
    lines.append(f"#   {pytest_command(result, root)}")
    return "\n".join(lines)


def format_summary(result: dict, root=".") -> str:
    """Render a human-readable summary of what was detected."""
    entries = result.get("pythonpath") or []
    lines = [
        "PYTHONPATH entries: "
        + (", ".join(entries) if entries else f"(none found; default {DEFAULT_PYTHONPATH!r})")
    ]
    install_steps = result.get("install_steps") or []
    if install_steps:
        lines.append("Install steps:")
        lines.extend(f"  {step}" for step in install_steps)
    lines.append(f"Recommended test command: {pytest_command(result, root)}")
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Derive PYTHONPATH and install steps from repo test configs."
    )
    parser.add_argument(
        "--root",
        default=".",
        help="repository root to scan (default: current directory)",
    )
    parser.add_argument(
        "--export",
        action="store_true",
        help="emit shell-compatible export lines (always includes a default PYTHONPATH)",
    )
    args = parser.parse_args(argv)
    result = derive(args.root)
    if args.export:
        print(format_export(result, args.root))
    else:
        print(format_summary(result, args.root))
    return 0


if __name__ == "__main__":
    sys.exit(main())
