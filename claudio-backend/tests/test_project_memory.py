"""Unit tests for the project-memory loader (root ``src/claudio/project_memory``).

The loader reads the learnings persisted by improvement #8
(``claudio_core.learning_memory``) and renders them as context text. These
tests prove the contract:

* scope filtering: a learning stored for repository A is returned for A and
  never for repository B (identities normalize to the same scope key);
* ordering: learnings render oldest-first;
* empty memory: a repository with no learnings yields ``""``.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# The package under test is the root-level ``src/claudio``; make it importable
# regardless of rootdir/PYTHONPATH (same bootstrap as test_exploration_fallback).
_ROOT = Path(__file__).resolve().parents[2]
_SRC = str(_ROOT / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from claudio.project_memory import load_repo_memory  # noqa: E402
from claudio_core.db import Database  # noqa: E402
from claudio_core.learning_memory import save_actioned_learning  # noqa: E402

LEARNING_A = "run pytest with PYTHONPATH=benchmark"


async def _open(tmp_path, name="claudio.db"):
    db = Database(tmp_path / name)
    await db.connect()
    return db


@pytest.mark.asyncio
async def test_learning_stored_for_repo_a_is_returned_for_repo_a(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING_A)

    block = await load_repo_memory("acme/app", db)
    await db.close()
    assert LEARNING_A in block
    assert "Project memory" in block


@pytest.mark.asyncio
async def test_learning_stored_for_repo_a_is_not_returned_for_repo_b(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING_A)

    other = await load_repo_memory("other/repo", db)
    await db.close()
    assert other == ""


@pytest.mark.asyncio
async def test_repo_with_no_learnings_yields_empty_string(tmp_path):
    db = await _open(tmp_path)
    empty = await load_repo_memory("nobody/nothing", db)
    await db.close()
    assert empty == ""


@pytest.mark.asyncio
async def test_learnings_render_oldest_first(tmp_path):
    db = await _open(tmp_path)
    first = "always export PYTHONPATH=benchmark before pytest"
    second = "make test is the canonical entry point"
    await save_actioned_learning(db, repo="acme/app", learning=first)
    await save_actioned_learning(db, repo="acme/app", learning=second)

    block = await load_repo_memory("acme/app", db)
    await db.close()
    assert first in block and second in block
    assert block.index(first) < block.index(second)


@pytest.mark.asyncio
async def test_scope_is_normalized_across_identity_spellings(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(
        db, repo="https://github.com/Acme/App.git", learning=LEARNING_A
    )

    mine = await load_repo_memory("acme/app", db)
    theirs = await load_repo_memory("someone/else", db)
    await db.close()
    assert LEARNING_A in mine
    assert theirs == ""


@pytest.mark.asyncio
async def test_load_from_db_path_survives_reopen(tmp_path):
    path = tmp_path / "claudio.db"
    db = await _open(tmp_path, "claudio.db")
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING_A)
    await db.close()

    assert LEARNING_A in await load_repo_memory("acme/app", db_path=path)
    assert await load_repo_memory("other/repo", db_path=path) == ""


@pytest.mark.asyncio
async def test_limit_caps_rendered_learnings(tmp_path):
    db = await _open(tmp_path)
    first = "first validated lesson"
    second = "second validated lesson"
    await save_actioned_learning(db, repo="acme/app", learning=first)
    await save_actioned_learning(db, repo="acme/app", learning=second)

    block = await load_repo_memory("acme/app", db, limit=1)
    await db.close()
    assert first in block
    assert second not in block
