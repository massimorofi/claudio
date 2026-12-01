"""Boundary tests: the gateway is a standalone service.

It must not import Claudio's backend/core, must not open Claudio's database, and
must own exactly one SQLite store module. Together these prove the gateway is
optional for Claudio's local/web chat and for Clams' GitHub intake/task APIs:
nothing here is on either of those code paths.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"

#: Modules the gateway may never import. ``clams`` is the GitHub intake/task
#: platform, ``claudio_backend``/``claudio_core`` are Claudio's own packages.
FORBIDDEN_MODULES = ("clams", "claudio_backend", "claudio_core")

IMPORT_RE = re.compile(
    r"^\s*(?:from|import)\s+(?:"
    + "|".join(re.escape(name) for name in FORBIDDEN_MODULES)
    + r")\b",
    re.MULTILINE,
)
SQLITE_CONNECT_RE = re.compile(r"\bsqlite3\s*\.\s*connect\s*\(|\bconnect\s*\(\s*[\"']")
SQLITE_IMPORT_RE = re.compile(r"^\s*(?:import\s+sqlite3|from\s+sqlite3)\b", re.MULTILINE)
#: The backend's database file name. The gateway owns ``claudio_gateway.db`` and
#: must never point at Claudio's own file.
BACKEND_DB_NAME = "claudio" + ".db"


def source_files() -> list[Path]:
    assert SRC.is_dir(), f"missing source tree: {SRC}"
    return sorted(p for p in SRC.rglob("*.py") if "__pycache__" not in p.parts)


def code_text(path: Path) -> str:
    """Source of ``path`` with docstrings and comments removed.

    Prose is allowed to *name* the backend database to explain that it must not
    be used; only real code may not reference it. Stripping docstrings and
    comments keeps that distinction honest.
    """
    import ast
    import io
    import tokenize

    text = path.read_text(encoding="utf-8")
    try:
        tree = ast.parse(text)
    except SyntaxError:  # pragma: no cover - sources always parse
        return text
    lines = text.splitlines()
    hidden: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        body = getattr(node, "body", [])
        if not body:
            continue
        first = body[0]
        if (
            isinstance(first, ast.Expr)
            and isinstance(first.value, ast.Constant)
            and isinstance(first.value.value, str)
        ):
            hidden.update(range(first.lineno, (first.end_lineno or first.lineno) + 1))
    try:
        for token in tokenize.generate_tokens(io.StringIO(text).readline):
            if token.type == tokenize.COMMENT:
                hidden.add(token.start[0])
    except (tokenize.TokenError, IndentationError):  # pragma: no cover
        pass
    return "\n".join(
        line for number, line in enumerate(lines, start=1) if number not in hidden
    )


class BoundaryTests(unittest.TestCase):
    def test_source_tree_is_present(self) -> None:
        self.assertTrue(source_files(), "no Python sources found")

    def test_no_forbidden_imports(self) -> None:
        offenders: list[str] = []
        for path in source_files():
            text = path.read_text(encoding="utf-8")
            for match in IMPORT_RE.finditer(text):
                line = text[: match.start()].count("\n") + 1
                offenders.append(f"{path.relative_to(SRC)}:{line}: {match.group(0).strip()}")
        self.assertEqual(
            offenders,
            [],
            "the gateway must not import Claudio's backend/core or Clams",
        )

    def test_only_store_opens_a_sqlite_connection(self) -> None:
        openers: list[str] = []
        importers: list[str] = []
        for path in source_files():
            text = path.read_text(encoding="utf-8")
            relative = path.relative_to(SRC).as_posix()
            if SQLITE_CONNECT_RE.search(text):
                openers.append(relative)
            if SQLITE_IMPORT_RE.search(text):
                importers.append(relative)
        self.assertEqual(
            openers,
            ["claudio_gateway/store.py"],
            "only store.py may open a SQLite connection",
        )
        self.assertEqual(
            importers,
            ["claudio_gateway/store.py"],
            "only store.py may import sqlite3",
        )

    def test_no_source_references_the_backend_database(self) -> None:
        offenders = [
            path.relative_to(SRC).as_posix()
            for path in source_files()
            if BACKEND_DB_NAME in code_text(path)
        ]
        self.assertEqual(
            offenders,
            [],
            f"no gateway source may reference a {BACKEND_DB_NAME} path",
        )

    def test_backend_database_mentioned_only_as_a_prohibition(self) -> None:
        """Prose may warn about the backend database; code may not use it."""
        for path in source_files():
            text = path.read_text(encoding="utf-8")
            if BACKEND_DB_NAME not in text:
                continue
            self.assertNotIn(
                BACKEND_DB_NAME,
                code_text(path),
                f"{path.relative_to(SRC)} uses the backend database in code",
            )

    def test_gateway_store_has_its_own_filename(self) -> None:
        from claudio_gateway.config import DEFAULT_DB_FILENAME, FORBIDDEN_DB_NAME

        self.assertNotEqual(DEFAULT_DB_FILENAME, FORBIDDEN_DB_NAME)
        self.assertIn("gateway", DEFAULT_DB_FILENAME)

    def test_gateway_package_imports_without_claudio_or_clams(self) -> None:
        """Importing the gateway must not pull in Claudio or Clams modules."""
        import sys

        import claudio_gateway.main  # noqa: F401

        loaded = [
            name
            for name in sys.modules
            if name.split(".")[0] in FORBIDDEN_MODULES
        ]
        self.assertEqual(loaded, [], f"importing the gateway loaded {loaded}")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
