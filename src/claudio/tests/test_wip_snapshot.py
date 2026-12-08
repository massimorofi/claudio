"""Runtime tests for the wip snapshot on attempt failure (#323).

These drive the *runtime* (``claudio.wip_snapshot``), not a prompt: a real
git working tree is created in a scratch repo, an attempt with uncommitted
changes is failed through the runtime, and the git state is asserted
afterwards — the ``wip(<attempt-id>)`` commit exists on the attempt branch
and the next attempt's working tree contains the prior files.
"""

import subprocess
import sys
from pathlib import Path

import pytest

# The package under test is the root-level ``src/claudio``; this file lives
# at ``src/claudio/tests/``, so the importable root is two levels up.
SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio import wip_snapshot as ws  # noqa: E402


class AttemptFailed(Exception):
    """Stand-in for whatever killed the attempt (gate refusal, crash, budget)."""


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args],
                          capture_output=True, text=True, check=True)
    return proc.stdout.strip()


@pytest.fixture
def attempt_repo(tmp_path):
    """A scratch repo: a `main` base commit and no attempt branch yet — the
    state a first attempt starts from.
    """
    repo = tmp_path / "attempt"
    repo.mkdir()
    _git(repo, "init", "-q")
    # Point the unborn HEAD at `main` regardless of init.defaultBranch.
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(repo, "config", "user.name", "Scratch")
    _git(repo, "config", "user.email", "scratch@example.invalid")
    (repo / "README.md").write_text("# scratch attempt repo\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


def branch_subjects(repo: Path, branch: str) -> list[str]:
    out = _git(repo, "log", "--format=%s", branch)
    return out.splitlines() if out else []


# ---------------------------------------------------------------------------
# #323 — a failed attempt with uncommitted changes gets a wip commit
# ---------------------------------------------------------------------------

def test_wip_commit_message_is_deterministic():
    assert ws.wip_commit_message("a1") == "wip(a1)"
    assert ws.wip_commit_message("a1") == ws.wip_commit_message("a1")


def test_failed_attempt_with_uncommitted_changes_writes_wip_commit(attempt_repo):
    def work(repo: Path):
        (repo / "discovery.md").write_text("what attempt a1 learned\n")
        (repo / "notes").mkdir()
        (repo / "notes" / "plan.md").write_text("partial plan\n")
        raise AttemptFailed("attempt a1 hit its budget")

    result = ws.run_attempt(attempt_repo, "attempt/task", "a1", work)

    assert result.status == "failed"
    assert "attempt a1 hit its budget" in result.error
    # The snapshot landed on the attempt branch with the deterministic message.
    assert result.commit == {
        "message": "wip(a1)",
        "sha": _git(attempt_repo, "rev-parse", "HEAD"),
    }
    assert branch_subjects(attempt_repo, "attempt/task") == ["wip(a1)", "base"]
    assert ws.wip_commits(attempt_repo, "attempt/task") == ["wip(a1)"]
    # The working tree is clean again: the failure state is durable in git.
    assert ws.is_working_tree_dirty(attempt_repo) is False


def test_wip_commit_contents_recoverable_by_next_attempt(attempt_repo):
    def failing_work(repo: Path):
        (repo / "discovery.md").write_text("what attempt a1 learned\n")
        raise AttemptFailed("boom")

    first = ws.run_attempt(attempt_repo, "attempt/task", "a1", failing_work)
    assert first.status == "failed"
    assert first.commit is not None

    # The next attempt starts on the same branch and must find the prior
    # files in its working tree — no discovery from scratch.
    second = ws.start_attempt(attempt_repo, "attempt/task", "a2")
    assert second.status == "started"
    assert ws.current_branch(attempt_repo) == "attempt/task"
    assert (attempt_repo / "discovery.md").read_text() == \
        "what attempt a1 learned\n"
    assert "discovery.md" in second.recovered_files

    # And the next attempt can build on the recovered state: a failure of
    # its own snapshots the combined state as wip(a2).
    def second_work(repo: Path):
        (repo / "extra.md").write_text("built on the recovered state\n")
        raise AttemptFailed("boom again")

    third = ws.run_attempt(attempt_repo, "attempt/task", "a2", second_work)
    assert third.status == "failed"
    assert third.commit["message"] == "wip(a2)"
    assert branch_subjects(attempt_repo, "attempt/task") == ["wip(a2)", "wip(a1)", "base"]
    assert (attempt_repo / "discovery.md").exists()
    assert (attempt_repo / "extra.md").exists()


def test_wip_snapshot_survives_a_dirty_tree_left_off_branch(attempt_repo):
    # Even when the runtime notices the failure while HEAD has drifted off
    # the attempt branch, the snapshot still lands on the attempt branch.
    started = ws.start_attempt(attempt_repo, "attempt/task", "a1")
    assert started.status == "started"
    (attempt_repo / "work.md").write_text("in progress\n")
    _git(attempt_repo, "checkout", "-q", "main")

    result = ws.fail_attempt(attempt_repo, "attempt/task", "a1")

    assert result.status == "failed"
    assert result.commit["message"] == "wip(a1)"
    assert branch_subjects(attempt_repo, "attempt/task") == ["wip(a1)", "base"]
    assert ws.current_branch(attempt_repo) == "attempt/task"


# ---------------------------------------------------------------------------
# Boundaries: nothing to snapshot, and the success path stays untouched
# ---------------------------------------------------------------------------

def test_clean_tree_failure_makes_no_wip_commit(attempt_repo):
    ws.start_attempt(attempt_repo, "attempt/task", "a1")

    def failing_work(repo: Path):
        raise AttemptFailed("failed before touching any file")

    result = ws.run_attempt(attempt_repo, "attempt/task", "a1", failing_work)

    assert result.status == "failed"
    assert result.commit is None
    assert branch_subjects(attempt_repo, "attempt/task") == ["base"]


def test_successful_attempt_makes_no_wip_commit(attempt_repo):
    def good_work(repo: Path):
        (repo / "done.md").write_text("finished work\n")

    result = ws.run_attempt(attempt_repo, "attempt/task", "a1", good_work)

    assert result.status == "succeeded"
    assert result.commit is None
    assert ws.wip_commits(attempt_repo, "attempt/task") == []
    # The finished work is still uncommitted — committing it is the
    # completion gate's job, not the wip snapshot's.
    assert ws.is_working_tree_dirty(attempt_repo) is True
