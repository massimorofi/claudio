"""Session-initialization memory injection (root ``src/claudio/session_memory``).

The hook wires the task-1 retrieval (``claudio.project_memory.load_repo_memory``)
into session start: a session begun for a repository must carry that
repository's persisted learnings in its agent context, and a repository
without learnings must start with a context that is byte-identical to the
base context. These tests prove the contract end-to-end against the real
improvement #8 store (``claudio_core.learning_memory``).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

# The package under test is the root-level ``src/claudio``; make it importable
# regardless of rootdir/PYTHONPATH (same bootstrap as test_project_memory).
_ROOT = Path(__file__).resolve().parents[1]
_SRC = str(_ROOT / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from claudio.session_memory import Session, start_session  # noqa: E402
from claudio_core.db import Database  # noqa: E402
from claudio_core.learning_memory import save_actioned_learning  # noqa: E402

LEARNING = "run pytest with PYTHONPATH=benchmark"
BASE_CONTEXT = "You are Claudio. Follow the operating procedure."


async def _open(tmp_path, name="claudio.db"):
    db = Database(tmp_path / name)
    await db.connect()
    return db


@pytest.mark.asyncio
async def test_session_for_repo_with_learning_has_it_in_agent_context(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING)

    session = await start_session("acme/app", BASE_CONTEXT, db=db)
    await db.close()

    assert isinstance(session, Session)
    assert LEARNING in session.agent_context
    assert "Project memory" in session.agent_context


@pytest.mark.asyncio
async def test_learning_block_is_prepended_before_base_context(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING)

    session = await start_session("acme/app", BASE_CONTEXT, db=db)
    await db.close()

    assert session.agent_context.index(LEARNING) < session.agent_context.index(
        BASE_CONTEXT
    )
    assert session.agent_context.endswith(BASE_CONTEXT)


@pytest.mark.asyncio
async def test_repo_without_learnings_starts_with_unchanged_context(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING)

    session = await start_session("other/repo", BASE_CONTEXT, db=db)
    await db.close()

    assert session.agent_context == BASE_CONTEXT
    assert session.project_memory == ""


@pytest.mark.asyncio
async def test_learning_for_repo_a_never_reaches_repo_b_session(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING)

    mine = await start_session("acme/app", BASE_CONTEXT, db=db)
    theirs = await start_session("someone/else", BASE_CONTEXT, db=db)
    await db.close()

    assert LEARNING in mine.agent_context
    assert LEARNING not in theirs.agent_context
    assert theirs.agent_context == BASE_CONTEXT


@pytest.mark.asyncio
async def test_identity_spellings_resolve_to_the_same_repo_memory(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(
        db, repo="https://github.com/Acme/App.git", learning=LEARNING
    )

    session = await start_session("acme/app", BASE_CONTEXT, db=db)
    await db.close()

    assert LEARNING in session.agent_context


@pytest.mark.asyncio
async def test_start_session_from_db_path(tmp_path):
    path = tmp_path / "claudio.db"
    db = await _open(tmp_path, "claudio.db")
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING)
    await db.close()

    session = await start_session("acme/app", BASE_CONTEXT, db_path=path)
    assert LEARNING in session.agent_context

    empty = await start_session("other/repo", BASE_CONTEXT, db_path=path)
    assert empty.agent_context == BASE_CONTEXT


@pytest.mark.asyncio
async def test_lookup_failure_degrades_to_unchanged_context(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING)
    await db.close()  # closed handle: the retrieval cannot serve the read

    session = await start_session("acme/app", BASE_CONTEXT, db=db)

    assert session.agent_context == BASE_CONTEXT
    assert session.project_memory == ""


@pytest.mark.asyncio
async def test_start_session_requires_a_database_source():
    with pytest.raises(ValueError):
        await start_session("acme/app", BASE_CONTEXT)
