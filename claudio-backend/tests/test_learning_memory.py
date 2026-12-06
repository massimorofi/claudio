"""Repo-scoped persistent project memory for actioned planner learnings.

When a planner learning (e.g. "run pytest with PYTHONPATH=benchmark") is
actioned against a repository whose status is ``done``, it must land in a
durable store keyed by repository identity: retrievable in a later session,
visible only to the repository that earned it, and invisible to every other
repository scope. At session bootstrap the store is surfaced into the planner
context built for that repository, so the knowledge is reused instead of
being rediscovered.

Run:  PYTHONPATH=benchmark python -m pytest tests/test_learning_memory.py -q
"""
from __future__ import annotations

import pytest

from claudio_core.db import Database
from claudio_core.instructions import build_planner_context, build_static_instructions
from claudio_core.learning import Learning
from claudio_core.learning_memory import (
    ACTION_APPLIED,
    ACTION_FAILED,
    LEARNING_MEMORY_HEADER,
    list_actioned_learnings,
    load_project_memory_block,
    normalize_repo_key,
    save_actioned_learning,
)
from claudio_core.settings import AppConfig

LEARNING_TEXT = "run pytest with PYTHONPATH=benchmark"


async def _open(tmp_path, name="claudio.db"):
    db = Database(tmp_path / name)
    await db.connect()
    return db


@pytest.mark.asyncio
async def test_save_actioned_learning_is_retrievable_for_repo_scope(tmp_path):
    db = await _open(tmp_path)
    try:
        outcome = await save_actioned_learning(
            db,
            repo="acme/app",
            learning=LEARNING_TEXT,
            repo_status="done",
        )
        assert outcome.applied
        assert outcome.status == ACTION_APPLIED
        assert outcome.entry is not None
        assert outcome.entry["repo_key"] == "acme/app"
        assert outcome.entry["content"] == LEARNING_TEXT

        entries = await list_actioned_learnings(db, repo="acme/app")
        assert len(entries) == 1
        assert entries[0]["content"] == LEARNING_TEXT
        assert entries[0]["id"] == outcome.entry["id"]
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
        outcome = await save_actioned_learning(
            db, repo="acme/app", learning=LEARNING_TEXT, repo_status="running"
        )
        assert outcome.status == ACTION_FAILED
        assert outcome.reason.strip()
        assert "running" in outcome.reason
        assert outcome.entry is None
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


# ---------------------------------------------------------------------------
# Session bootstrap: project memory is surfaced into the planner context
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_saved_learning_appears_in_planner_context_for_matching_repo(tmp_path):
    """A persisted learning is injected into the planner context built for
    its repository — and omitted from the context built for any other."""
    db = await _open(tmp_path)
    try:
        await save_actioned_learning(
            db,
            repo="acme/app",
            learning=LEARNING_TEXT,
            repo_status="done",
        )
        config = AppConfig()

        context = await build_planner_context(
            db, "acme/app", config, "session-1", workspace=tmp_path
        )
        assert LEARNING_MEMORY_HEADER in context
        assert LEARNING_TEXT in context

        other = await build_planner_context(
            db, "other/repo", config, "session-1", workspace=tmp_path
        )
        assert LEARNING_TEXT not in other
        assert LEARNING_MEMORY_HEADER not in other
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_planner_context_matches_across_repo_identity_spellings(tmp_path):
    """The context lookup follows the same normalized identity as the store:
    a learning earned via the clone URL surfaces for the bare owner/repo."""
    db = await _open(tmp_path)
    try:
        await save_actioned_learning(
            db,
            repo="git@github.com:acme/app.git",
            learning=LEARNING_TEXT,
            repo_status="done",
        )
        context = await build_planner_context(
            db, "acme/app", AppConfig(), "session-1", workspace=tmp_path
        )
        assert LEARNING_TEXT in context
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_planner_context_unchanged_without_project_memory(tmp_path):
    """A repository with no project memory gets the plain static context,
    byte-identical: the bootstrap adds nothing when there is nothing to add."""
    db = await _open(tmp_path)
    try:
        config = AppConfig()
        context = await build_planner_context(
            db, "acme/app", config, "session-1", workspace=tmp_path
        )
        assert context == build_static_instructions(
            config, "session-1", None, None, tmp_path
        )
        assert LEARNING_MEMORY_HEADER not in context
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_load_project_memory_block_is_repo_scoped(tmp_path):
    """The bootstrap loader renders only the matching repository's entries."""
    db = await _open(tmp_path)
    try:
        await save_actioned_learning(
            db, repo="acme/app", learning=LEARNING_TEXT, repo_status="done"
        )
        await save_actioned_learning(
            db, repo="other/repo", learning="unrelated fact", repo_status="done"
        )
        block = await load_project_memory_block(db, repo="acme/app")
        assert LEARNING_TEXT in block
        assert "unrelated fact" not in block
        assert await load_project_memory_block(db, repo="nobody/nothing") == ""
    finally:
        await db.close()
