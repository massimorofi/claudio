"""Regression guard for the root packaging hook of the Claudio terminal UI.

The TUI used to be installed from a loose requirements file at the repository
root.  That file was deleted and replaced by a root ``pyproject.toml`` which
ships the TUI as one installable unit: a ``tui`` optional-dependency extra and
a ``claudio`` console script (``python3 -m pip install -e ".[tui]"``).

This module fails loudly if any part of that hook regresses:

* ``pyproject.toml`` disappears, or stops declaring ``[project]``;
* the ``tui`` extra disappears or becomes an empty list;
* the console scripts disappear, or point at a module that is not on disk;
* a tracked text file (README.md, docs/, .github/, root requirements files)
  still tells the reader to install the removed requirements file.

There is no bypass path: every check below either passes or fails, and the
module runs both under pytest and standalone with
``python3 tests/test_packaging_metadata.py`` (which prints the parsed extra and
the console-script names).

The filename being searched for is assembled from fragments at runtime, so this
source never contains the literal name and cannot match itself.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

try:  # Python >= 3.11 ships a TOML parser in the standard library.
    import tomllib as _tomllib
except ModuleNotFoundError:  # pragma: no cover - older runtime
    _tomllib = None

# The removed requirements file, built from fragments so that this module does
# not contain the literal name and therefore cannot match its own source.
_REMOVED_FILE_FRAGMENTS = ("requirements", "-", "tui", ".", "txt")
_REMOVED_STEM_FRAGMENTS = ("requirements", "-", "tui")
REMOVED_REQUIREMENTS_FILE = "".join(_REMOVED_FILE_FRAGMENTS)
REMOVED_REQUIREMENTS_STEM = "".join(_REMOVED_STEM_FRAGMENTS)

# git pathspecs for the tracked text locations that may still reference the
# removed file.  ``:(glob)`` keeps ``*`` from crossing directory separators so
# only *root* requirements files are matched.
_TEXT_PATHSPECS = ("README.md", "docs", ".github", ":(glob)requirements*.txt")
# Same scope, expressed as globs for the no-git fallback.
_TEXT_GLOBS = ("README.md", "docs/**/*", ".github/**/*", "requirements*.txt")
_TEXT_SUFFIXES = {
    ".cfg", ".ini", ".json", ".md", ".rst", ".sh", ".toml", ".txt", ".yaml", ".yml",
}

def _strip_comment(line: str) -> str:
    """Drop a trailing ``#`` comment that is not inside a quoted string."""
    out = []
    quote = ""
    for char in line:
        if quote:
            out.append(char)
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
            out.append(char)
        elif char == "#":
            break
        else:
            out.append(char)
    return "".join(out).strip()


def _unquote(token: str) -> str:
    token = token.strip()
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        return token[1:-1]
    return token


def _parse_array(lines) -> list:
    """Turn collected array lines (``[`` ... ``]``) into a list of strings."""
    body = " ".join(lines).strip()
    if body.startswith("["):
        body = body[1:]
    if body.endswith("]"):
        body = body[:-1]
    return [_unquote(item) for item in body.split(",") if _unquote(item)]


def _fallback_parse(text: str) -> dict:
    """Minimal line-based TOML reader (no third-party package required).

    It understands exactly what this repository's root pyproject.toml uses:
    ``[table]`` / ``[dotted.table]`` headers, ``key = "value"`` and
    ``key = [ ... ]`` arrays that may span several lines.  Anything else is kept
    verbatim as a string, which is enough for the tables this test reads.
    """
    data: dict = {}
    table = data
    pending = None  # (owning dict, key, collected lines) while an array continues
    for raw in text.splitlines():
        line = _strip_comment(raw)
        if not line:
            continue
        if pending is not None:
            owner, key, collected = pending
            collected.append(line)
            if line.endswith("]"):
                owner[key] = _parse_array(collected)
                pending = None
            continue
        if line.startswith("["):
            header = line.strip()
            header = header[1:-1] if header.endswith("]") else header[1:]
            node = data
            for segment in header.split("."):
                segment = _unquote(segment.strip())
                node = node.setdefault(segment, {})
            table = node
            continue
        if "=" in line:
            key, _, value = line.partition("=")
            key = _unquote(key)
            value = value.strip()
            if value.startswith("["):
                if value.endswith("]"):
                    table[key] = _parse_array([value])
                else:
                    pending = (table, key, [value])
            else:
                table[key] = _unquote(value)
    return data


def _dig(node, *path):
    for segment in path:
        if not isinstance(node, dict):
            return {}
        node = node.get(segment)
    return node if node is not None else {}


def _repo_root() -> Path:
    """Repository root (works from the ``tests`` symlink and in a git worktree)."""
    here = Path(__file__).resolve()
    for candidate in here.parents:
        if (candidate / ".git").exists() and (candidate / "pyproject.toml").is_file():
            return candidate
    for candidate in here.parents:
        if (candidate / "src" / "claudio_tui").is_dir():
            return candidate
    raise AssertionError(f"could not locate the repository root above {here}")


def _package_roots(root: Path, raw: dict) -> list:
    """Directories that ``import claudio_tui`` can resolve from."""
    roots = [root, root / "src"]
    package_dir = _dig(raw, "tool", "setuptools", "package-dir")
    values = package_dir.values() if isinstance(package_dir, dict) else []
    for value in values:
        if isinstance(value, str):
            candidate = (root / value).resolve()
            if candidate not in roots:
                roots.append(candidate)
    return roots


def _tracked_text_files(root: Path) -> list:
    """Tracked text files inside the searched scope (git, else a glob fallback)."""
    names: list = []
    try:
        proc = subprocess.run(
            ["git", "ls-files", "-z", "--", *_TEXT_PATHSPECS],
            cwd=str(root),
            capture_output=True,
            text=True,
        )
    except OSError:
        proc = None
    if proc is not None and proc.returncode == 0 and proc.stdout.strip():
        names = sorted(name for name in proc.stdout.split("\0") if name)
    else:  # no git available: walk the same scope from disk
        found = set()
        for pattern in _TEXT_GLOBS:
            for path in root.glob(pattern):
                if path.is_file():
                    found.add(str(path.relative_to(root)))
        names = sorted(found)
    return [
        name
        for name in names
        if (root / name).is_file() and Path(name).suffix.lower() in _TEXT_SUFFIXES
    ]


class PackagingMetadata:
    """Parsed view of the root packaging hook plus the evidence this test needs."""

    def __init__(self) -> None:
        self.root = _repo_root()
        self.pyproject = self.root / "pyproject.toml"
        self.text = self.pyproject.read_text(encoding="utf-8")
        self.parser_name = "tomllib"
        if _tomllib is not None:
            self.raw = _tomllib.loads(self.text)
        else:  # standard-library parser unavailable on this runtime
            self.parser_name = "line-based fallback"
            self.raw = _fallback_parse(self.text)
        self.project = _dig(self.raw, "project")
        self.extras = _dig(self.raw, "project", "optional-dependencies")
        self.scripts = _dig(self.raw, "project", "scripts")
        self.tui_extra = list(self.extras.get("tui") or []) if isinstance(self.extras, dict) else []
        self.package_roots = _package_roots(self.root, self.raw)
        self.scanned = _tracked_text_files(self.root)
        self.stale_references = self._find_stale_references()

    def module_target(self, spec: str):
        """Resolve ``pkg.mod:attr`` to the file that must exist on disk."""
        module, _, attribute = str(spec).partition(":")
        parts = [part for part in module.split(".") if part]
        if not parts:
            return None, None, None
        for base in self.package_roots:
            for candidate in (
                base.joinpath(*parts).with_suffix(".py"),
                base.joinpath(*parts, "__init__.py"),
            ):
                if candidate.is_file():
                    return candidate, module, attribute
        return None, module, attribute

    def _find_stale_references(self) -> list:
        needle = REMOVED_REQUIREMENTS_STEM.lower()
        hits = []
        for name in self.scanned:
            body = (self.root / name).read_text(encoding="utf-8", errors="replace")
            for number, line in enumerate(body.splitlines(), start=1):
                if needle in line.lower():
                    hits.append(f"{name}:{number}: {line.strip()}")
        return hits


def test_pyproject_toml_exists_and_declares_a_project() -> None:
    meta = PackagingMetadata()
    assert meta.pyproject.is_file(), f"{meta.pyproject} is missing: the TUI has no packaging hook"
    assert isinstance(meta.project, dict) and meta.project, (
        f"{meta.pyproject} does not declare a [project] table"
    )
    assert str(meta.project.get("name", "")).strip(), (
        f"{meta.pyproject} declares [project] without a name"
    )


def test_tui_extra_is_declared_and_non_empty() -> None:
    meta = PackagingMetadata()
    assert isinstance(meta.extras, dict) and "tui" in meta.extras, (
        f"{meta.pyproject} lost its 'tui' optional-dependency extra "
        f"(extras found: {sorted(meta.extras) if isinstance(meta.extras, dict) else meta.extras})"
    )
    assert meta.tui_extra, f"the 'tui' extra in {meta.pyproject} is empty"
    assert all(
        isinstance(item, str) and item.strip() for item in meta.tui_extra
    ), f"the 'tui' extra contains a blank or non-string requirement: {meta.tui_extra}"


def test_console_scripts_declare_module_paths_that_exist_on_disk() -> None:
    meta = PackagingMetadata()
    assert isinstance(meta.scripts, dict) and meta.scripts, (
        f"{meta.pyproject} declares no [project.scripts] console script"
    )
    resolved = []
    unresolved = []
    for name, spec in sorted(meta.scripts.items()):
        path, module, attribute = meta.module_target(str(spec))
        if not attribute:
            unresolved.append(f"{name} = {spec!r} has no 'module:attr' target")
        elif path is None:
            unresolved.append(f"{name} = {spec!r} -> no {module.replace('.', '/')} module under {meta.package_roots}")
        else:
            resolved.append(f"{name} -> {path.relative_to(meta.root)}")
    assert not unresolved, "console script(s) point at a module that is not on disk: " + "; ".join(unresolved)
    assert resolved, f"none of the console scripts in {meta.pyproject} resolve to a file on disk"


def test_no_tracked_text_file_references_the_removed_requirements_file() -> None:
    meta = PackagingMetadata()
    assert meta.scanned, (
        f"no tracked text file found under {list(_TEXT_PATHSPECS)} in {meta.root}: "
        "the stale-reference check would pass vacuously"
    )
    assert not meta.stale_references, (
        f"tracked file(s) still reference the removed {REMOVED_REQUIREMENTS_FILE}: "
        + " | ".join(meta.stale_references)
    )


def test_fallback_reader_agrees_with_the_parsed_metadata() -> None:
    """The no-dependency reader must yield the same extra and scripts."""
    meta = PackagingMetadata()
    parsed = _fallback_parse(meta.text)
    assert list(_dig(parsed, "project", "optional-dependencies", "tui") or []) == meta.tui_extra, (
        "the line-based fallback reader disagrees with the parsed 'tui' extra"
    )
    assert _dig(parsed, "project", "scripts") == meta.scripts, (
        "the line-based fallback reader disagrees with the parsed console scripts"
    )


def main(argv=None) -> int:
    for check in (
        test_pyproject_toml_exists_and_declares_a_project,
        test_tui_extra_is_declared_and_non_empty,
        test_console_scripts_declare_module_paths_that_exist_on_disk,
        test_no_tracked_text_file_references_the_removed_requirements_file,
        test_fallback_reader_agrees_with_the_parsed_metadata,
    ):
        check()

    meta = PackagingMetadata()
    print(f"pyproject      : {meta.pyproject} (parsed with {meta.parser_name})")
    print(f"tui extra      : {', '.join(meta.tui_extra)}")
    print(
        "console scripts: "
        + ", ".join(f"{name} -> {spec}" for name, spec in sorted(meta.scripts.items()))
    )
    print(
        "resolved on disk: "
        + ", ".join(
            str(meta.module_target(str(spec))[0].relative_to(meta.root))
            for name, spec in sorted(meta.scripts.items())
        )
    )
    print(
        f"stale refs     : 0 in {len(meta.scanned)} tracked text file(s) searched for "
        f"{REMOVED_REQUIREMENTS_FILE!r}"
    )
    print("packaging metadata OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
