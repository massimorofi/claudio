"""End-to-end runtime tests for committed work (#319, #327, #323 together).

This is the umbrella file: it drives the *runtime* — phase-1
``claudio.wip_snapshot`` and phase-2 ``claudio.commit_discipline`` — end to
end against real scratch git repositories, with all three issue angles
exercised individually and then in combination:

* **#327/#319** — a completion turn whose executor touched files can no
  longer reach the gate as ``no commit on branch``: the runtime commits
  the dirty tree on the task branch *before* the gate runs;
* **#323** — a failed attempt's uncommitted work is snapshotted as
  ``wip(<attempt-id>)`` on the attempt branch, and the retry attempt
  finds that work in its working tree;
* **#62/#319** — a narration-only turn (announces writes/commits,
  performed no write/commit tool action) continues instead of yielding
  to the completion gate.

The last two tests pin the guarantees the combined flow depends on: the
failure path is base-ref agnostic (the snapshot policy must not assume
the base branch is literally ``main``), and the enforcement lives in
runtime code — real git machinery in the enforcement modules — never in
prompt text.
"""

import inspect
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
from claudio import wip_snapshot as ws  # noqa: E402


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args],
                          capture_output=True, text=True, check=True)
    return proc.stdout.strip()


def branch_subjects(repo: Path, branch: str) -> list[str]:
    out = _git(repo, "log", "--format=%s", branch)
    return out.splitlines() if out else []


def _scratch_repo(tmp_path: Path, name: str, base_ref: str) -> Path:
    """A scratch repo with a single ``base`` commit on *base_ref*."""
    repo = tmp_path / name
    repo.mkdir()
    _git(repo, "init", "-q")
    # Point the unborn HEAD at the base ref regardless of init.defaultBranch.
    _git(repo, "symbolic-ref", "HEAD", f"refs/heads/{base_ref}")
    _git(repo, "config", "user.name", "Scratch")
    _git(repo, "config", "user.email", "scratch@example.invalid")
    (repo / "README.md").write_text("# scratch committed-work repo\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    return repo


@pytest.fixture
def task_repo(tmp_path):
    """main base commit plus a fresh task branch — the state a task's
    completion turn finishes in."""
    repo = _scratch_repo(tmp_path, "task", "main")
    _git(repo, "checkout", "-q", "-b", "task/319")
    return repo


@pytest.fixture
def attempt_repo(tmp_path):
    """main base commit and no attempt branch yet — the state a first
    attempt starts from."""
    return _scratch_repo(tmp_path, "attempt", "main")


@pytest.fixture
def master_repo(tmp_path):
    """A scratch repo whose base ref is ``master``, not ``main``."""
    return _scratch_repo(tmp_path, "master-base", "master")


class RecordingGate:
    """Stand-in completion gate: records every verdict it returns and
    delegates to the real :func:`completion_gate`."""

    def __init__(self, repo: Path):
        self.repo = repo
        self.calls = 0
        self.verdicts: list[dict] = []

    def __call__(self, cwd, branch, base_ref="main"):
        self.calls += 1
        verdict = cd.completion_gate(cwd, branch, base_ref)
        self.verdicts.append(verdict)
        return verdict


NARRATION = ("I will write the new module now and commit it to the task "
             "branch before completing.")


# ---------------------------------------------------------------------------
# Angle #327/#319 — dirty-tree completion: a commit exists on the branch
# ---------------------------------------------------------------------------

def test_committed_work_dirty_completion_never_hits_no_commit_on_branch(task_repo):
    # The executor touched files and never committed them.
    (task_repo / "feature.py").write_text("def feature():\n    return 42\n")
    gate = RecordingGate(task_repo)

    outcome = cd.advance_turn(
        "All done — the feature is implemented.",
        [{"tool": "Write", "input": {"file_path": "feature.py"}}],
        task_repo, "task/319", "t7", gate=gate)

    assert outcome.action == "complete"
    # The gate ran exactly once and never once said `no commit on branch`.
    assert gate.calls == 1
    assert gate.verdicts == [{"ok": True, "reason": ""}]
    assert outcome.gate == {"ok": True, "reason": ""}
    # The runtime's commit is on the branch, beyond base, carrying the work.
    assert outcome.commit["message"] == cd.task_commit_message("t7")
    assert branch_subjects(task_repo, "task/319") == [
        "task(t7): executor work", "base"]
    assert int(_git(task_repo, "rev-list", "--count", "main..task/319")) >= 1
    assert "feature.py" in _git(task_repo, "show", "--name-only",
                                "--format=", "HEAD").splitlines()


# ---------------------------------------------------------------------------
# Angle #323 — failed attempt: the retry finds the previous work on branch
# ---------------------------------------------------------------------------

def test_committed_work_retry_finds_previous_attempt_wip(attempt_repo):
    def failing_work(repo: Path):
        (repo / "discovery.md").write_text("what attempt a1 learned\n")
        raise RuntimeError("attempt a1 died mid-flight")

    first = ws.run_attempt(attempt_repo, "attempt/323", "a1", failing_work)
    assert first.status == "failed"
    assert first.commit["message"] == "wip(a1)"
    assert branch_subjects(attempt_repo, "attempt/323") == ["wip(a1)", "base"]

    # The retry starts on the same branch and finds the prior work in its
    # working tree — no discovery from scratch.
    second = ws.start_attempt(attempt_repo, "attempt/323", "a2")
    assert second.status == "started"
    assert ws.current_branch(attempt_repo) == "attempt/323"
    assert (attempt_repo / "discovery.md").read_text() == \
        "what attempt a1 learned\n"
    assert "discovery.md" in second.recovered_files


# ---------------------------------------------------------------------------
# Angle #62/#319 — narration-only turn: the turn continues
# ---------------------------------------------------------------------------

def test_committed_work_narration_only_turn_continues(task_repo):
    gate = RecordingGate(task_repo)

    outcome = cd.advance_turn(NARRATION, [], task_repo, "task/319", "t7",
                              gate=gate)

    # The turn continues: the gate is never reached and nothing is committed.
    assert outcome.action == "continue"
    assert "narration-only" in outcome.reason
    assert gate.calls == 0
    assert outcome.commit is None
    assert branch_subjects(task_repo, "task/319") == ["base"]


# ---------------------------------------------------------------------------
# All three angles together — one attempt lifecycle end to end
# ---------------------------------------------------------------------------

def test_committed_work_full_lifecycle_all_angles_together(attempt_repo):
    branch = "attempt/e2e"

    # Attempt 1 touches files and fails: the work is snapshotted as wip(a1).
    def failing_work(repo: Path):
        (repo / "discovery.md").write_text("learned in a1\n")
        raise RuntimeError("budget exhausted")

    first = ws.run_attempt(attempt_repo, branch, "a1", failing_work)
    assert first.status == "failed"
    assert first.commit["message"] == "wip(a1)"

    # Attempt 2 (the retry) finds the previous attempt's work on the branch.
    second = ws.start_attempt(attempt_repo, branch, "a2")
    assert second.status == "started"
    assert (attempt_repo / "discovery.md").exists()
    assert "discovery.md" in second.recovered_files

    gate = RecordingGate(attempt_repo)

    # A narration-only turn on the retry continues: the gate never runs and
    # the branch is untouched.
    narr = cd.advance_turn(NARRATION, [], attempt_repo, branch, "t9",
                           gate=gate)
    assert narr.action == "continue"
    assert gate.calls == 0
    assert branch_subjects(attempt_repo, branch) == ["wip(a1)", "base"]

    # The retry then does real work and completes: the dirty tree gets the
    # task commit before the gate, and the gate passes.
    (attempt_repo / "feature.py").write_text("def feature():\n    return 1\n")
    done = cd.advance_turn(
        "Implemented the feature on top of the recovered state.",
        [{"tool": "Write", "input": {"file_path": "feature.py"}}],
        attempt_repo, branch, "t9", gate=gate)
    assert done.action == "complete"
    assert done.gate == {"ok": True, "reason": ""}
    # Across the whole flow the gate never once reported `no commit on branch`.
    assert gate.verdicts and all(v["ok"] for v in gate.verdicts)

    # The branch history shows all three angles: base, the failed attempt's
    # wip snapshot, and the completion commit made before the gate.
    assert branch_subjects(attempt_repo, branch) == [
        "task(t9): executor work", "wip(a1)", "base"]
    tracked = _git(attempt_repo, "ls-files").splitlines()
    assert {"discovery.md", "feature.py"} <= set(tracked)
    assert ws.is_working_tree_dirty(attempt_repo) is False


# ---------------------------------------------------------------------------
# Gap check — the failure-path snapshot must not assume the base is `main`
# ---------------------------------------------------------------------------

def test_committed_work_failure_snapshot_is_base_ref_agnostic(master_repo):
    # The runtime notices a failure before any attempt branch exists, on a
    # repo whose base ref is `master`. The snapshot policy must still create
    # the attempt branch from the real base ref and land the wip commit.
    (master_repo / "wip.md").write_text("work in progress\n")

    result = ws.fail_attempt(master_repo, "attempt/x", "a1",
                             base_ref="master")

    assert result.status == "failed"
    assert result.error == ""
    assert result.commit is not None
    assert result.commit["message"] == "wip(a1)"
    assert branch_subjects(master_repo, "attempt/x") == ["wip(a1)", "base"]
    assert ws.current_branch(master_repo) == "attempt/x"


# ---------------------------------------------------------------------------
# Verification — enforcement is runtime code, not prompt text
# ---------------------------------------------------------------------------

def test_committed_work_enforcement_is_runtime_code_not_prompt_text():
    # The shared git machinery is driven through subprocess, and the phase-2
    # module runs it via the imported `_git` helper.
    assert "subprocess" in inspect.getsource(ws)
    assert "_git" in cd.__dict__ or hasattr(cd, "_git")

    # Commit-before-complete runs real `git add` / `git commit`.
    cb = inspect.getsource(cd.commit_before_complete)
    assert '"add"' in cb and '"commit"' in cb
    # The gate is a real `git rev-list` check producing the exact refusal.
    gate_src = inspect.getsource(cd.completion_gate)
    assert "rev-list" in gate_src and "no commit on branch" in gate_src
    # complete_task orders the commit before the gate in code.
    ct = inspect.getsource(cd.complete_task)
    assert ct.index("commit_before_complete(cwd") < ct.index(
        "(gate or completion_gate)(cwd")
    # The wip snapshot runs real `git add` / `git commit` too.
    snap = inspect.getsource(ws.snapshot_working_tree)
    assert '"add"' in snap and '"commit"' in snap
    # Narration detection is a code predicate over turn text and tool
    # actions, not a prompt instruction.
    narr = inspect.getsource(cd.is_narration_only_turn)
    assert "announces_write_or_commit" in narr
    assert "performed_write_or_commit" in narr

    # No prompt-only mitigation: the refusal reason string lives in the
    # runtime module, and no prompt/markup file in the package carries it.
    runtime_dir = Path(cd.__file__).parent
    py_carriers = sorted(
        p.name for p in runtime_dir.glob("*.py")
        if "no commit on branch" in p.read_text(encoding="utf-8",
                                                errors="ignore"))
    assert py_carriers == ["commit_discipline.py"]
    prompt_carriers = [
        str(p.relative_to(runtime_dir)) for p in runtime_dir.rglob("*")
        if p.is_file() and p.suffix in {".md", ".txt", ".j2", ".jinja",
                                        ".prompt", ".jinja2"}
        and "no commit on branch" in p.read_text(encoding="utf-8",
                                                 errors="ignore")]
    assert prompt_carriers == []
