"""Integration: the runs manager drives the attempt-runtime policies.

The three runtime modules under ``src/claudio`` — ``command_blocker``
(exit-127 environment blockers), ``commit_discipline`` (commit-before-complete
on the success path) and ``wip_snapshot`` (``wip(<attempt-id>)`` on the failure
path) — are wired into ``RunManager``'s attempt flow, so the guarantees hold
in production and not only in the modules' own unit tests.

Each test drives a *simulated attempt* through the real ``RunManager`` (a
scripted engine replays tool events and a terminal event, exactly like the
sibling manager tests) against a scratch git workspace, then asserts the
module was actually exercised:

(a) an exit-127 tool result attaches the module's blocker text to the
    attempt state (``record.environment_blockers``) and propagates it into
    the attempt's final report (``run_completed`` frame) and status
    (persisted ``turn_status``), even when the agent-authored report omits
    it,
(b) the completion path applies commit discipline (a dirty tree lands as the
    deterministic ``task(<attempt-id>)`` commit on the branch),
(c) the failure path snapshots the dirty tree as ``wip(<attempt-id>)``.
"""
from __future__ import annotations

import asyncio
import functools
import json
import subprocess
import sys
import time
from pathlib import Path


def _run(coro_fn):
    """Drive an async test body on a fresh event loop, without a plugin.

    The evidence gate runs this file with plain ``python -m pytest`` and the
    environment is not guaranteed to have pytest-asyncio installed, so the
    async bodies are driven explicitly via ``asyncio.run`` instead of
    depending on the ``asyncio`` marker being honoured by a plugin. Sync
    test functions are unaffected by pytest-asyncio when it *is* installed,
    so this passes with and without the plugin.
    """
    @functools.wraps(coro_fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(coro_fn(*args, **kwargs))

    return wrapper

# The runtime-policy modules live in the repository-root ``src`` tree (the
# Makefile's derived PYTHONPATH). Make them importable regardless of how
# pytest was invoked, *before* the manager module is imported — the manager
# binds the policy modules at import time.
_REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (_REPO_ROOT / "src",):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from claudio import command_blocker, commit_discipline, wip_snapshot  # noqa: E402
from claudio_core.db import Database  # noqa: E402
from claudio_core.metrics import Metrics  # noqa: E402
from claudio_core.session_store import SessionStore  # noqa: E402
from claudio_core.settings import AppConfig  # noqa: E402

from claudio_backend.runs import manager as manager_mod  # noqa: E402
from claudio_backend.runs.manager import RunManager, RunRecord  # noqa: E402

MISSING_TOOL = "definitely-missing-tool"


# ---------------------------------------------------------------------------
# Scratch git workspace helpers
# ---------------------------------------------------------------------------

def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, check=True,
    )
    return proc.stdout.strip()


def _commit(cwd: Path, message: str) -> str:
    return _git(
        cwd,
        "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false",
        "commit", "-q", "-m", message,
    ) or _git(cwd, "rev-parse", "HEAD")


def _make_repo(tmp_path: Path) -> Path:
    """A scratch repo on ``main`` with one base commit (clean tree)."""
    repo = tmp_path / "ws"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("base\n")
    _git(repo, "add", "-A")
    _commit(repo, "base")
    return repo


# ---------------------------------------------------------------------------
# Scripted engine: replays one event list per attempt, dirtying the tree
# ---------------------------------------------------------------------------

TOOL_CALL_127 = {
    "event": "tool_call",
    "data": {
        "call_id": "c1",
        "name": "run_command",
        "arguments": json.dumps({"command": f"{MISSING_TOOL} --version"}),
    },
}

TOOL_RESULT_127 = {
    "event": "tool_result",
    "data": {
        "call_id": "c1",
        "name": "run_command",
        "output": json.dumps(
            {
                "ok": False,
                "exit_code": command_blocker.COMMAND_NOT_FOUND,
                "stdout": "",
                "stderr": f"bash: {MISSING_TOOL}: command not found",
            }
        ),
        "is_error": True,
    },
}

COMPLETED = {
    "event": "run_completed",
    "data": {
        "final_output": "all done",
        "turns": 1,
        "usage": {"input_tokens": 100, "output_tokens": 50, "cost_usd": 0.0},
    },
}

FAILED = {
    "event": "run_failed",
    "data": {
        "error": {
            "code": "engine_error",
            "message": "boom",
            "retryable": False,
        }
    },
}


class _ScriptedEngine:
    """Engine stand-in replaying one scripted event list per attempt.

    ``work`` runs at the start of each attempt — it is the simulated executor
    work (here: writing a file into the attempt workspace, dirtying the tree).
    """

    def __init__(self, scripts, work=None):
        self.scripts = scripts
        self.work = work
        self.attempts = 0

    async def stream(self, request):
        idx = min(self.attempts, len(self.scripts) - 1)
        self.attempts += 1
        if self.work is not None:
            self.work()
        for ev in self.scripts[idx]:
            yield ev

    async def get_conversation_items(self, session_id, workspace_id):
        return []

    async def replace_conversation(self, session_id, workspace_id, summary):
        pass

    async def cancel(self, run_id):
        pass


def _config(tmp_path: Path, workspace: Path) -> AppConfig:
    return AppConfig(
        server={"auth_token": "test-token"},
        agent={
            "default_workspace_dir": str(workspace),
            "context_window": 32768,
            "compaction_reserve": 8192,
            "compaction_timeout_seconds": 300,
        },
        llm={
            "model": "test-model",
            "base_url": "http://127.0.0.1:1234/v1",
            "api_key": "local",
        },
    )


async def _make_manager(tmp_path: Path, workspace: Path, scripts, work=None):
    db = Database(tmp_path / "db.sqlite")
    await db.connect()
    await db.create_session("s1", title="t", workspace_dir=str(workspace))
    await db.create_run("r1", "s1")
    config = _config(tmp_path, workspace)
    from claudio_core.compaction import Compactor

    compactor = Compactor(
        context_window=config.agent.context_window,
        reserve=config.agent.compaction_reserve,
    )
    engine = _ScriptedEngine(scripts, work)
    mgr = RunManager(
        config=config,
        db=db,
        session_store=SessionStore(tmp_path / "data"),
        metrics=Metrics(),
        compactor=compactor,
        engine=engine,
    )
    record = RunRecord(
        run_id="r1",
        session_id="s1",
        workspace=workspace,
        workspace_id="w1",
        approval_mode="on_request",
    )
    record.started_at = time.time()
    return db, mgr, record


def _dirty(workspace: Path):
    def work():
        (workspace / "discovery.md").write_text("attempt findings\n")

    return work


def _final_turn_status(mgr, session_id: str = "s1") -> dict:
    """The last persisted ``turn_status`` entry — the attempt's final status."""
    entries = [
        entry
        for entry in mgr.session_store.read(session_id)
        if entry.get("type") == "turn_status"
    ]
    assert entries, "no turn_status persisted for the attempt"
    return entries[-1]


def _published_frame(record, event_name: str) -> dict:
    """The SSE frame the manager published for ``event_name`` (final report)."""
    for _seq, event in record.events:
        if event.get("event") == event_name:
            return event
    raise AssertionError(f"no {event_name!r} frame was published")


# ---------------------------------------------------------------------------
# Wiring: the manager really uses the three modules (not a re-implementation)
# ---------------------------------------------------------------------------

def test_runs_manager_binds_the_runtime_modules():
    assert manager_mod._command_blocker is command_blocker
    assert manager_mod._commit_discipline is commit_discipline
    assert manager_mod._wip_snapshot is wip_snapshot


# ---------------------------------------------------------------------------
# (a) exit-127 environment blocker attached to the attempt state
# ---------------------------------------------------------------------------

@_run
async def test_exit_127_tool_result_records_blocker_on_attempt(tmp_path):
    repo = _make_repo(tmp_path)
    db, mgr, record = await _make_manager(
        tmp_path, repo, [[TOOL_CALL_127, TOOL_RESULT_127, COMPLETED]]
    )
    try:
        request = mgr._build_request(record, "do the thing", None)
        await mgr._run_with_recovery(record, request, 0.0)

        assert record.state == "completed"
        # The blocker text is the module's own deterministic message, derived
        # from the missing tool — not a hand-typed copy.
        assert record.environment_blockers == [
            command_blocker.blocker_message(MISSING_TOOL)
        ]
        # The attempt's per-attempt CommandExecutor history carries the 127,
        # so a re-run of the same argv would be refused by the module itself.
        executor = record._command_executor
        assert isinstance(executor, command_blocker.CommandExecutor)
        assert executor.history[-1].exit_code == command_blocker.COMMAND_NOT_FOUND
        assert executor.blocker_for((MISSING_TOOL, "--version")) == (
            command_blocker.blocker_message(MISSING_TOOL)
        )
        # The recorded blocker is propagated into the attempt's final report
        # and status even though the agent-authored report ("all done") omits
        # it: the run_completed frame carries it and so does the persisted
        # turn status.
        blocker = command_blocker.blocker_message(MISSING_TOOL)
        completed_frame = _published_frame(record, "run_completed")
        assert completed_frame["data"]["summary"]["environment_blockers"] == [
            blocker
        ]
        status = _final_turn_status(mgr)
        assert status["status"] == "completed"
        assert status["environment_blockers"] == [blocker]
    finally:
        await db.close()


@_run
async def test_successful_command_records_no_blocker(tmp_path):
    repo = _make_repo(tmp_path)
    ok_result = {
        "event": "tool_result",
        "data": {
            "call_id": "c1",
            "name": "run_command",
            "output": json.dumps({"ok": True, "exit_code": 0, "stdout": "", "stderr": ""}),
            "is_error": False,
        },
    }
    db, mgr, record = await _make_manager(
        tmp_path, repo, [[TOOL_CALL_127, ok_result, COMPLETED]]
    )
    try:
        request = mgr._build_request(record, "do the thing", None)
        await mgr._run_with_recovery(record, request, 0.0)
        assert record.environment_blockers == []
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# (b) commit discipline applied on the completion path
# ---------------------------------------------------------------------------

@_run
async def test_completion_applies_commit_discipline(tmp_path):
    repo = _make_repo(tmp_path)
    db, mgr, record = await _make_manager(
        tmp_path,
        repo,
        [[COMPLETED]],
        work=_dirty(repo),  # executor left the tree dirty
    )
    try:
        request = mgr._build_request(record, "do the thing", None)
        await mgr._run_with_recovery(record, request, 0.0)

        assert record.state == "completed"
        # The runtime committed the dirty tree with the module's deterministic
        # message before the completion was reported.
        expected_message = commit_discipline.task_commit_message(record.run_id)
        assert record.commit_discipline is not None
        assert record.commit_discipline["commit"]["message"] == expected_message
        subjects = _git(repo, "log", "--format=%s", "main").splitlines()
        assert subjects[0] == expected_message
        # The tree is clean now: nothing can reach the gate as "no commit".
        assert not wip_snapshot.is_working_tree_dirty(repo)
    finally:
        await db.close()


@_run
async def test_clean_tree_completion_makes_no_commit(tmp_path):
    repo = _make_repo(tmp_path)
    db, mgr, record = await _make_manager(tmp_path, repo, [[COMPLETED]])
    try:
        request = mgr._build_request(record, "do the thing", None)
        await mgr._run_with_recovery(record, request, 0.0)
        assert record.state == "completed"
        # Policy applied (no error) but a clean tree needs no commit.
        assert record.commit_discipline == {"branch": "main", "commit": None}
    finally:
        await db.close()


# ---------------------------------------------------------------------------
# (c) wip(<attempt-id>) snapshot on the failure path
# ---------------------------------------------------------------------------

@_run
async def test_failure_takes_wip_snapshot(tmp_path):
    repo = _make_repo(tmp_path)
    db, mgr, record = await _make_manager(
        tmp_path,
        repo,
        [[TOOL_CALL_127, TOOL_RESULT_127, FAILED]],
        work=_dirty(repo),  # discovery the next attempt must not redo
    )
    try:
        request = mgr._build_request(record, "do the thing", None)
        await mgr._run_with_recovery(record, request, 0.0)

        assert record.state == "failed"
        # The failure path snapshotted the tree as wip(<attempt-id>).
        expected_message = wip_snapshot.wip_commit_message(record.run_id)
        assert record.wip_snapshot is not None
        assert record.wip_snapshot["commit"]["message"] == expected_message
        assert wip_snapshot.wip_commits(repo, "main") == [expected_message]
        assert not wip_snapshot.is_working_tree_dirty(repo)
        # The blocker observed before the failure is still on the attempt state.
        assert record.environment_blockers == [
            command_blocker.blocker_message(MISSING_TOOL)
        ]
        # …and in the attempt's final status: the run_failed wire shape is
        # contract-pinned to run_id + error, so the blocker text rides the
        # persisted turn status instead.
        status = _final_turn_status(mgr)
        assert status["status"] == "failed"
        assert status["environment_blockers"] == [
            command_blocker.blocker_message(MISSING_TOOL)
        ]
    finally:
        await db.close()


@_run
async def test_non_git_workspace_skips_policies_without_error(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "notes.md").write_text("work in a non-git workspace\n")
    db, mgr, record = await _make_manager(tmp_path, plain, [[FAILED]])
    try:
        request = mgr._build_request(record, "do the thing", None)
        await mgr._run_with_recovery(record, request, 0.0)
        # No git to enforce against: the policies no-op instead of failing.
        assert record.state == "failed"
        assert record.wip_snapshot is None
        assert record.commit_discipline is None
    finally:
        await db.close()
