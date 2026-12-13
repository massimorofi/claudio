"""WIP snapshots feed the retry prompt: resuming from prior state is default.

Two guarantees, one per layer:

(a) :func:`claudio.wip_snapshot.wip_commits` reports, for each
    ``wip(<attempt-id>)`` commit on a branch, its full ``sha`` and the list
    of changed file ``files`` — while each entry still *is* the subject
    string, so existing subject comparisons keep holding.

(b) The runs manager's retry prompt (the input the recovery loop restarts a
    failed attempt with) names the prior attempt's ``wip(<attempt-id>)``
    reference: the reference itself, its sha and its changed file names.
    With no prior snapshot the prompt is the plain continue prompt, so the
    behaviour is additive and never breaks a first attempt.

The manager tests drive a *simulated attempt* through the real ``RunManager``
(a scripted engine replays one event list per attempt) against a scratch git
workspace whose branch already carries the prior attempt's ``wip`` commit —
exactly the state a failed attempt leaves behind (issue #323).
"""
from __future__ import annotations

import asyncio
import functools
import subprocess
import sys
import time
from pathlib import Path

# The runtime-policy modules live in the repository-root ``src`` tree (the
# Makefile's derived PYTHONPATH). Make them importable regardless of how
# pytest was invoked, *before* the manager module is imported — the manager
# binds the policy modules at import time. ``resolve()`` follows the ``tests``
# symlink, so this file's real home is ``claudio-backend/tests`` and the repo
# root is two levels up.
_REPO_ROOT = Path(__file__).resolve().parents[2]
for _p in (_REPO_ROOT / "src",):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from claudio import wip_snapshot  # noqa: E402
from claudio_core.db import Database  # noqa: E402
from claudio_core.metrics import Metrics  # noqa: E402
from claudio_core.session_store import SessionStore  # noqa: E402
from claudio_core.settings import AppConfig  # noqa: E402

from claudio_backend.runs import manager as manager_mod  # noqa: E402
from claudio_backend.runs.manager import RunManager, RunRecord  # noqa: E402


def _run(coro_fn):
    """Drive an async test body on a fresh event loop, without a plugin."""

    @functools.wraps(coro_fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(coro_fn(*args, **kwargs))

    return wrapper


# ---------------------------------------------------------------------------
# Scratch git workspace helpers
# ---------------------------------------------------------------------------

def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, check=True,
    )
    return proc.stdout.strip()


def _make_repo(tmp_path: Path) -> Path:
    """A scratch repo on ``main`` with one base commit (clean tree)."""
    repo = tmp_path / "ws"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "README.md").write_text("base\n")
    _git(repo, "add", "-A")
    _git(
        repo,
        "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
        "-c", "commit.gpgsign=false",
        "commit", "-q", "-m", "base",
    )
    return repo


# ---------------------------------------------------------------------------
# (a) wip_commits(): sha + changed files per wip commit
# ---------------------------------------------------------------------------

def test_wip_commits_returns_sha_and_changed_files(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "discovery.md").write_text("prior findings\n")
    (repo / "pkg").mkdir()
    (repo / "pkg" / "helper.py").write_text("HELPER = 1\n")
    snapshot = wip_snapshot.snapshot_working_tree(repo, "main", "a1")

    commits = wip_snapshot.wip_commits(repo, "main")
    assert len(commits) == 1
    commit = commits[0]
    # The entry carries the recovery detail…
    assert commit.sha == snapshot["sha"]
    assert sorted(commit.files) == ["discovery.md", "pkg/helper.py"]
    # …while still *being* the subject, so the pre-existing subject contract
    # (``wip_commits(...) == ["wip(a1)"]``) keeps holding for old callers.
    assert commit == "wip(a1)"
    assert str(commit) == wip_snapshot.wip_commit_message("a1")


def test_wip_commits_lists_each_wip_commit_newest_first(tmp_path):
    repo = _make_repo(tmp_path)
    (repo / "one.md").write_text("1\n")
    s1 = wip_snapshot.snapshot_working_tree(repo, "main", "a1")
    (repo / "two.md").write_text("2\n")
    s2 = wip_snapshot.snapshot_working_tree(repo, "main", "a2")

    commits = wip_snapshot.wip_commits(repo, "main")
    # Newest first: the prior attempt's snapshot is the entry a retry resumes
    # from. The non-wip base commit is excluded.
    assert commits == ["wip(a2)", "wip(a1)"]
    assert commits[0].sha == s2["sha"]
    assert commits[0].files == ["two.md"]
    assert commits[1].sha == s1["sha"]
    assert commits[1].files == ["one.md"]


# ---------------------------------------------------------------------------
# (b) the manager's retry prompt names the prior wip commit
# ---------------------------------------------------------------------------

RETRYABLE_FAILED = {
    "event": "run_failed",
    "data": {
        "error": {
            "code": "engine_error",
            "message": "transient boom",
            "retryable": True,
        }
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


class _ScriptedEngine:
    """Engine stand-in replaying one scripted event list per attempt.

    Every request the recovery loop builds is appended to ``requests`` so a
    test can inspect the retry prompt the next attempt was restarted with.
    """

    def __init__(self, scripts, requests):
        self.scripts = scripts
        self.requests = requests
        self.attempts = 0

    async def stream(self, request):
        self.requests.append(request)
        idx = min(self.attempts, len(self.scripts) - 1)
        self.attempts += 1
        for ev in self.scripts[idx]:
            yield ev

    async def get_conversation_items(self, session_id, workspace_id):
        return []

    async def replace_conversation(self, session_id, workspace_id, summary):
        pass

    async def cancel(self, run_id):
        pass


async def _make_manager(tmp_path: Path, workspace: Path, scripts, requests):
    db = Database(tmp_path / "db.sqlite")
    await db.connect()
    await db.create_session("s1", title="t", workspace_dir=str(workspace))
    await db.create_run("r1", "s1")
    config = AppConfig(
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
    from claudio_core.compaction import Compactor

    compactor = Compactor(
        context_window=config.agent.context_window,
        reserve=config.agent.compaction_reserve,
    )
    engine = _ScriptedEngine(scripts, requests)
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


@_run
async def test_retry_prompt_names_prior_wip_commit(tmp_path):
    repo = _make_repo(tmp_path)
    # The prior attempt failed and its failure path left a wip(<attempt-id>)
    # snapshot on the branch — the state the next attempt must resume from.
    (repo / "discovery.md").write_text("prior findings\n")
    (repo / "partial_impl.py").write_text("X = 1\n")
    prior = wip_snapshot.snapshot_working_tree(repo, "main", "prev-attempt")

    requests: list = []
    db, mgr, record = await _make_manager(
        tmp_path, repo, [[RETRYABLE_FAILED], [COMPLETED]], requests
    )
    try:
        request = mgr._build_request(record, "do the thing", None)
        await mgr._run_with_recovery(record, request, 0.0)

        assert record.state == "completed"
        assert len(requests) == 2, "the retryable failure was not retried"
        assert requests[0].user_input == "do the thing"
        retry_prompt = requests[1].user_input
        # The retry prompt references the prior attempt's wip snapshot by its
        # deterministic message, names its sha, and lists its changed files.
        assert "wip(prev-attempt)" in retry_prompt
        assert prior["sha"] in retry_prompt
        assert "discovery.md" in retry_prompt
        assert "partial_impl.py" in retry_prompt
        # The continue prompt is still the base of the retry prompt.
        assert retry_prompt.startswith(manager_mod.CONTINUE_PROMPT)
    finally:
        await db.close()


@_run
async def test_retry_prompt_without_prior_wip_is_the_plain_continue_prompt(tmp_path):
    repo = _make_repo(tmp_path)
    requests: list = []
    db, mgr, record = await _make_manager(
        tmp_path, repo, [[RETRYABLE_FAILED], [COMPLETED]], requests
    )
    try:
        request = mgr._build_request(record, "do the thing", None)
        await mgr._run_with_recovery(record, request, 0.0)

        assert record.state == "completed"
        assert len(requests) == 2
        # No prior snapshot: the retry prompt is exactly the continue prompt —
        # the WIP block is added only when there is prior state to resume from.
        assert requests[1].user_input == manager_mod.CONTINUE_PROMPT
        assert "wip(" not in requests[1].user_input
    finally:
        await db.close()
