"""Repo-scoped persistent project memory for actioned planner learnings.

When a planner learning (e.g. "run pytest with PYTHONPATH=benchmark") is
actioned against a repository whose status is ``done``, it must land in a
durable store keyed by repository identity: retrievable in a later session,
visible only to the repository that earned it, and invisible to every other
repository scope.

Run:  PYTHONPATH=benchmark python -m pytest tests/test_learning_memory.py -q
"""
from __future__ import annotations

import pytest

from claudio_core.db import Database
from claudio_core.learning import Learning
from claudio_core.learning_memory import (
    list_actioned_learnings,
    normalize_repo_key,
    save_actioned_learning,
)

LEARNING_TEXT = "run pytest with PYTHONPATH=benchmark"


async def _open(tmp_path, name="claudio.db"):
    db = Database(tmp_path / name)
    await db.connect()
    return db


@pytest.mark.asyncio
async def test_save_actioned_learning_is_retrievable_for_repo_scope(tmp_path):
    db = await _open(tmp_path)
    try:
        saved = await save_actioned_learning(
            db,
            repo="acme/app",
            learning=LEARNING_TEXT,
            repo_status="done",
        )
        assert saved is not None
        assert saved["repo_key"] == "acme/app"
        assert saved["content"] == LEARNING_TEXT

        entries = await list_actioned_learnings(db, repo="acme/app")
        assert len(entries) == 1
        assert entries[0]["content"] == LEARNING_TEXT
        assert entries[0]["id"] == saved["id"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_different_repo_scope_does_not_see_the_entry(tmp_path):
    db = await _open(tmp_path)
    try:
        await save_actioned_learning(
            db, repo="acme/app", learning=LEARNING_TEXT, repo_status="done"
        )
        other = await list_actioned_learnings(db, repo="other/repo")
        assert other == []
        # The owning scope still sees exactly its own entry.
        mine = await list_actioned_learnings(db, repo="acme/app")
        assert [e["content"] for e in mine] == [LEARNING_TEXT]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_entry_survives_across_sessions(tmp_path):
    path = tmp_path / "claudio.db"
    db = Database(path)
    await db.connect()
    try:
        await save_actioned_learning(
            db,
            repo="acme/app",
            learning=Learning(
                category="testing",
                title=LEARNING_TEXT,
                fix_applied=LEARNING_TEXT,
                validated=True,
            ),
            repo_status="done",
        )
    finally:
        await db.close()

    # A brand-new Database on the same file is a new session: the entry is
    # still there, and still invisible to other repo scopes.
    reopened = Database(path)
    await reopened.connect()
    try:
        entries = await list_actioned_learnings(reopened, repo="acme/app")
        assert len(entries) == 1
        assert entries[0]["title"] == LEARNING_TEXT
        assert entries[0]["category"] == "testing"
        assert await list_actioned_learnings(reopened, repo="acme/other") == []
    finally:
        await reopened.close()


@pytest.mark.asyncio
async def test_learning_not_saved_when_repo_status_is_not_done(tmp_path):
    db = await _open(tmp_path)
    try:
        saved = await save_actioned_learning(
            db, repo="acme/app", learning=LEARNING_TEXT, repo_status="running"
        )
        assert saved is None
        assert await list_actioned_learnings(db, repo="acme/app") == []
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_repo_identity_spellings_share_one_scope(tmp_path):
    assert normalize_repo_key("https://GitHub.com/Acme/App.git") == "acme/app"
    assert normalize_repo_key("git@github.com:acme/app.git") == "acme/app"
    assert normalize_repo_key("acme/app") == "acme/app"

    db = await _open(tmp_path)
    try:
        await save_actioned_learning(
            db,
            repo="https://github.com/acme/app.git",
            learning=LEARNING_TEXT,
            repo_status="done",
        )
        entries = await list_actioned_learnings(db, repo="acme/app")
        assert len(entries) == 1
    finally:
        await db.close()
