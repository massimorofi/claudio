"""Runtime tests for commit-before-complete (#319, #327).

These drive the *runtime* (``claudio.commit_discipline``), not a prompt.
A real git working tree is created in a scratch repo and the policy is
exercised end to end:

* dirty tree at completion => a commit exists on the task branch *before
  the gate runs*, so the gate no longer reports ``no commit on branch``;
* narration-only turn (announces writes/commits, no write/commit tool
  action) => the turn continues instead of completing.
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

from claudio import commit_discipline as cd  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args],
                          capture_output=True, text=True, check=True)
    return proc.stdout.strip()


@pytest.fixture
def task_repo(tmp_path):
    """A scratch repo: a `main` base commit and a fresh task branch — the
    state a task's work session starts from.
    """
    repo = tmp_path / "task"
    repo.mkdir()
    _git(repo, "init", "-q")
    # Point the unborn HEAD at `main` regardless of init.defaultBranch.
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(repo, "config", "user.name", "Scratch")
    _git(repo, "config", "user.email", "scratch@example.invalid")
    (repo / "README.md").write_text("# scratch task repo\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "checkout", "-q", "-b", "task/319")
    return repo


def branch_subjects(repo: Path, branch: str) -> list[str]:
    out = _git(repo, "log", "--format=%s", branch)
    return out.splitlines() if out else []


class RecordingGate:
    """Stand-in completion gate: records the branch state *at the moment
    the gate runs* and delegates to the real :func:`completion_gate`.
    """

    def __init__(self, repo: Path):
        self.repo = repo
        self.calls = 0
        self.subjects_at_call: list[str] = []
        self.verdicts: list[dict] = []

    def __call__(self, cwd, branch, base_ref="main"):
        self.calls += 1
        self.subjects_at_call.append(branch_subjects(Path(cwd), branch))
        verdict = cd.completion_gate(cwd, branch, base_ref)
        self.verdicts.append(verdict)
        return verdict


# ---------------------------------------------------------------------------
# #327 — dirty tree at completion: the commit lands before the gate runs
# ---------------------------------------------------------------------------

def test_commit_before_complete_message_is_deterministic():
    assert cd.task_commit_message("t7") == "task(t7): executor work"
    assert cd.task_commit_message("t7") == cd.task_commit_message("t7")


def test_commit_before_complete_dirty_tree_gets_commit_before_gate(task_repo):
    (task_repo / "feature.py").write_text("def feature():\n    return 42\n")
    (task_repo / "tests").mkdir()
    (task_repo / "tests" / "test_feature.py").write_text("def test_x():\n    pass\n")

    gate = RecordingGate(task_repo)
    outcome = cd.complete_task(task_repo, "task/319", "t7", gate=gate)

    # The gate ran exactly once, and at the moment it ran the task commit
    # was already on the branch — the ordering is what the policy is for.
    assert gate.calls == 1
    assert gate.subjects_at_call[0] == ["task(t7): executor work", "base"]
    # The gate no longer reports `no commit on branch`.
    assert gate.verdicts[0] == {"ok": True, "reason": ""}
    assert outcome.status == "completed"
    assert outcome.commit == {
        "message": "task(t7): executor work",
        "sha": _git(task_repo, "rev-parse", "HEAD"),
    }
    assert branch_subjects(task_repo, "task/319") == [
        "task(t7): executor work", "base"]
    # The committed tree carries the executor's work, and the working
    # tree is clean afterwards.
    assert "feature.py" in _git(task_repo, "show", "--name-only",
                                "--format=", "HEAD").splitlines()
    assert cd.is_working_tree_dirty(task_repo) is False


def test_commit_before_complete_clean_tree_makes_no_extra_commit(task_repo):
    (task_repo / "done.md").write_text("already committed work\n")
    _git(task_repo, "add", "-A")
    _git(task_repo, "commit", "-q", "-m", "executor: own commit")

    outcome = cd.complete_task(task_repo, "task/319", "t7")

    assert outcome.commit is None
    assert outcome.status == "completed"
    assert outcome.gate == {"ok": True, "reason": ""}
    assert branch_subjects(task_repo, "task/319") == [
        "executor: own commit", "base"]


def test_commit_before_complete_gate_alone_reports_no_commit_on_branch(task_repo):
    # Without the policy, a dirty tree reaching the gate is refused — this
    # is the defect the commit-before-complete half of #327 removes.
    (task_repo / "work.md").write_text("uncommitted work\n")

    verdict = cd.completion_gate(task_repo, "task/319")

    assert verdict == {"ok": False, "reason": "no commit on branch"}


# ---------------------------------------------------------------------------
# #62 (merged into #319) — intent-only narration continues the turn
# ---------------------------------------------------------------------------

NARRATION = ("I will write the new module now and commit it to the task "
             "branch before completing.")


def test_commit_before_complete_narration_only_turn_continues(task_repo):
    gate = RecordingGate(task_repo)

    outcome = cd.advance_turn(NARRATION, [], task_repo, "task/319", "t7",
                              gate=gate)

    # The turn continues instead of completing: the gate is never reached.
    assert outcome.action == "continue"
    assert "narration-only" in outcome.reason
    assert gate.calls == 0
    assert outcome.gate is None
    assert outcome.commit is None
    # Nothing was committed and the branch is untouched — the runtime did
    # not complete the task on a narration-only turn.
    assert branch_subjects(task_repo, "task/319") == ["base"]


def test_commit_before_complete_narration_with_only_reads_continues(task_repo):
    # Read-only tool actions do not count as write/commit actions.
    actions = [{"tool": "Read", "input": {"file_path": "README.md"}},
               {"tool": "Grep", "input": {"pattern": "def "}}]

    outcome = cd.advance_turn(NARRATION, actions, task_repo, "task/319", "t7")

    assert outcome.action == "continue"


def test_commit_before_complete_turn_with_write_tool_completes(task_repo):
    (task_repo / "feature.py").write_text("def feature():\n    return 42\n")
    actions = [{"tool": "Write", "input": {"file_path": "feature.py"}}]

    outcome = cd.advance_turn(NARRATION, actions, task_repo, "task/319", "t7")

    assert outcome.action == "complete"
    assert outcome.commit["message"] == "task(t7): executor work"
    assert outcome.gate == {"ok": True, "reason": ""}


def test_commit_before_complete_turn_with_git_commit_action_completes(task_repo):
    (task_repo / "feature.py").write_text("def feature():\n    return 42\n")
    _git(task_repo, "add", "-A")
    _git(task_repo, "commit", "-q", "-m", "task(t7): executor work")
    actions = ["Bash git commit -m 'task(t7): executor work'"]

    outcome = cd.advance_turn(NARRATION, actions, task_repo, "task/319", "t7")

    assert outcome.action == "complete"
    assert outcome.commit is None  # tree already clean; nothing to add
    assert outcome.gate == {"ok": True, "reason": ""}


def test_commit_before_complete_plain_turn_is_not_narration_only(task_repo):
    # A turn that does not announce writes/commits is not narration-only:
    # it completes normally (and the dirty tree gets the policy commit).
    (task_repo / "fix.py").write_text("x = 1\n")

    outcome = cd.advance_turn("Done. The tests pass and the fix is in.", [],
                              task_repo, "task/319", "t7")

    assert outcome.action == "complete"
    assert outcome.commit["message"] == "task(t7): executor work"
    assert outcome.gate["ok"] is True
