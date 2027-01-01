"""Runtime: snapshot the attempt working tree as a ``wip`` commit on failure.

Issue #323. When an attempt fails mid-flight, everything the executor had
already discovered and written lives only in the working tree — and the next
attempt starts from the base ref and redoes that discovery from scratch.
The runtime closes this gap in *code* (not prompt text): on the failure path
it commits the attempt's dirty working tree to the attempt branch with the
deterministic message ``wip(<attempt-id>)``, so the next attempt that starts
on that branch finds the prior state in its working tree.

The two runtime entry points mirror the attempt lifecycle:

* :func:`start_attempt` — make the attempt branch current (creating it from
  the base ref on first use). Because the previous attempt's ``wip`` commit
  is on the branch, the working tree now contains the prior files.
* :func:`fail_attempt` — the failure path: snapshot the working tree as a
  ``wip(<attempt-id>)`` commit on the attempt branch. A clean tree needs no
  snapshot; a snapshot that itself fails is reported, never swallowed.

:func:`run_attempt` drives one attempt end to end: start, run the caller's
work callable, and on any exception take the failure path. The success path
deliberately does *not* snapshot — committing finished work is the
completion gate's job (see ``claudio.commit_discipline``), not this module's.

Like the sibling runtime modules this is vendor-free: git is driven through
``subprocess`` so the policy is testable against real scratch repositories, and
the commit identity comes from the one shared helper
(:mod:`claudio.vcs.committer`) and is passed on the commit invocation, so the
policy never depends on the container's git config.
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping

from .vcs.committer import committer_env, committer_git_args

__all__ = [
    "WipSnapshotError",
    "WipCommit",
    "wip_commit_message",
    "working_tree_status",
    "is_working_tree_dirty",
    "current_branch",
    "wip_commits",
    "ensure_attempt_branch",
    "snapshot_working_tree",
    "AttemptResult",
    "start_attempt",
    "fail_attempt",
    "run_attempt",
]


class WipSnapshotError(RuntimeError):
    """A git operation the wip-snapshot policy depends on failed."""


# The committer identity for a snapshot is *not* decided here: it comes from the
# one shared helper, :func:`claudio.vcs.committer.resolve_committer` (explicit
# per-commit argument > ``settings.git_committer`` > built-in default), and is
# applied to the commit invocation via :func:`committer_env` and
# :func:`committer_git_args`. The previous hard-coded ``COMMIT_CONFIG`` tuple
# lived here and is gone for that reason.


def _git(cwd: Path | str, *args: str,
         env: Mapping[str, str] | None = None) -> str:
    """Run one git command in *cwd* and return trimmed stdout.

    ``env`` is only ever supplied by the commit path (it carries the resolved
    ``GIT_COMMITTER_*`` / ``GIT_AUTHOR_*`` identity from
    :func:`claudio.vcs.committer.committer_env`); read-only operations such as
    ``status``, ``diff`` and ``log`` run with the process environment.
    """
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True, text=True, check=False,
        env=dict(os.environ if env is None else env),
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise WipSnapshotError(f"git {' '.join(args)} failed: {detail}")
    return proc.stdout.strip()


# ---------------------------------------------------------------------------
# Deterministic naming and tree inspection
# ---------------------------------------------------------------------------

def wip_commit_message(attempt_id: str) -> str:
    """The deterministic snapshot message: ``wip(<attempt-id>)``.

    Same input -> same message, so the next attempt (and any tooling) can
    match the snapshot it is recovering from.
    """
    return f"wip({attempt_id})"


def working_tree_status(cwd: Path | str) -> str:
    """Porcelain status of the attempt working tree ("" when clean)."""
    return _git(cwd, "status", "--porcelain")


def is_working_tree_dirty(cwd: Path | str) -> bool:
    """True when the attempt working tree has uncommitted changes."""
    return working_tree_status(cwd) != ""


def current_branch(cwd: Path | str) -> str:
    """Name of the branch currently checked out in *cwd*."""
    return _git(cwd, "rev-parse", "--abbrev-ref", "HEAD")


class WipCommit(str):
    """The subject of a ``wip(...)`` commit, extended with its recovery detail.

    It *is* the subject string — ``wip_commits(...) == ["wip(a1)"]`` keeps
    holding, so callers that only compare subjects are unaffected — and it
    additionally carries ``.sha`` (the full commit sha) and ``.files`` (the
    file names the commit changed). That is what a resuming attempt needs to
    reference the prior state: the runs manager names the prior attempt's
    snapshot, its sha and its files in the retry prompt.
    """

    def __new__(cls, message: str, sha: str = "", files: list[str] | None = None):
        self = super().__new__(cls, message)
        self.sha = sha
        self.files = list(files or [])
        return self


def wip_commits(cwd: Path | str, branch: str) -> list[WipCommit]:
    """The ``wip(...)`` commits on *branch*, newest first (``git log`` order).

    Each entry is the commit subject — so comparisons against bare subject
    strings keep working — and additionally carries ``.sha`` and ``.files``:
    the commit's full sha and the file names it changed. The newest entry is
    the prior attempt's snapshot the next attempt resumes from.
    """
    raw = _git(cwd, "log", "--format=%H%x00%s", branch)
    commits: list[WipCommit] = []
    for line in raw.splitlines():
        sha, sep, subject = line.partition("\x00")
        if not sep or not subject.startswith("wip("):
            continue
        # ``--pretty=format:`` suppresses the commit header so stdout is just
        # the changed-file list (with a leading blank line to filter out).
        files = [
            f for f in _git(cwd, "show", "--pretty=format:", "--name-only", sha).splitlines()
            if f
        ]
        commits.append(WipCommit(subject, sha, files))
    return commits


# ---------------------------------------------------------------------------
# The attempt branch
# ---------------------------------------------------------------------------

def ensure_attempt_branch(cwd: Path | str, branch: str,
                          base_ref: str = "main") -> str:
    """Make *branch* the current branch, creating it from *base_ref* when it
    does not exist yet.

    Returns "created" or "checked-out" so callers can tell a first attempt
    from a recovery attempt.
    """
    exists = _git(cwd, "branch", "--list", branch) != ""
    if not exists:
        _git(cwd, "checkout", "-q", "-b", branch, base_ref)
        return "created"
    if current_branch(cwd) != branch:
        _git(cwd, "checkout", "-q", branch)
    return "checked-out"


def snapshot_working_tree(cwd: Path | str, branch: str,
                          attempt_id: str,
                          base_ref: str = "main",
                          committer: str | None = None) -> dict[str, str] | None:
    """Commit the attempt's working tree on *branch* as ``wip(<attempt-id>)``.

    *base_ref* is forwarded to :func:`ensure_attempt_branch`, so a snapshot
    taken before the attempt branch exists still branches from the real
    base ref — the policy never assumes the base is literally ``main``.
    *committer* is the optional explicit per-commit identity; when it is ``None``
    the configured ``settings.git_committer`` is used. Either way the identity is
    resolved by :mod:`claudio.vcs.committer` and applied to the commit invocation,
    so a snapshot is never attributed to the container's ambient git identity.
    Returns ``{"message", "sha"}`` when a snapshot was needed, or ``None``
    when the tree was already clean (nothing to recover). A failing git
    operation raises :class:`WipSnapshotError` — the failure path must
    report it, never swallow it.
    """
    ensure_attempt_branch(cwd, branch, base_ref)
    if not is_working_tree_dirty(cwd):
        return None
    message = wip_commit_message(attempt_id)
    env = committer_env(committer)
    _git(cwd, "add", "-A", env=env)
    _git(cwd, *committer_git_args(committer), "commit", "-q", "-m", message,
         env=env)
    return {"message": message, "sha": _git(cwd, "rev-parse", "HEAD", env=env)}


# ---------------------------------------------------------------------------
# Attempt lifecycle
# ---------------------------------------------------------------------------

@dataclass
class AttemptResult:
    """Result of driving one attempt through the runtime."""

    status: str  # started | succeeded | failed
    attempt_id: str
    branch: str
    commit: dict[str, str] | None = None
    recovered_files: list[str] = field(default_factory=list)
    error: str = ""


def start_attempt(cwd: Path | str, branch: str, attempt_id: str,
                  base_ref: str = "main") -> AttemptResult:
    """Begin an attempt on *branch*.

    When a previous attempt failed it left a ``wip`` commit on this branch,
    so checking the branch out puts the prior files back into the working
    tree — the next attempt starts from the prior state instead of redoing
    discovery from scratch.
    """
    ensure_attempt_branch(cwd, branch, base_ref)
    files = _git(cwd, "ls-files").splitlines()
    return AttemptResult("started", attempt_id, branch, recovered_files=files)


def fail_attempt(cwd: Path | str, branch: str, attempt_id: str,
                 base_ref: str = "main",
                 committer: str | None = None) -> AttemptResult:
    """The failure path: snapshot the working tree as ``wip(<attempt-id>)``.

    A dirty tree becomes one commit on the attempt branch; a clean tree
    needs no snapshot. *base_ref* is the ref to branch from when the
    attempt branch does not exist yet (the failure can be noticed before
    :func:`start_attempt` ever created it). *committer* is the optional explicit
    per-commit identity forwarded to :func:`snapshot_working_tree`. A snapshot
    that git refuses is reported in ``error`` so the caller can surface it — the
    recovery guarantee must never fail silently.
    """
    try:
        commit = snapshot_working_tree(cwd, branch, attempt_id, base_ref,
                                       committer)
    except WipSnapshotError as exc:
        return AttemptResult("failed", attempt_id, branch, error=str(exc))
    return AttemptResult("failed", attempt_id, branch, commit=commit)


def run_attempt(cwd: Path | str, branch: str, attempt_id: str,
                work: Callable[[Path], Any],
                base_ref: str = "main",
                committer: str | None = None) -> AttemptResult:
    """Drive one attempt: start on the branch, run *work*, snapshot on failure.

    *work* receives the attempt working tree path. If it raises, the runtime
    takes the failure path (:func:`fail_attempt`) and reports the exception
    in ``error``; the snapshot commit is reported in ``commit``. If *work*
    returns, the attempt succeeded and no wip snapshot is made — committing
    finished work belongs to the completion gate, not to this policy.
    *committer* is the optional explicit per-commit identity used for the
    snapshot; ``None`` falls back to the configured ``settings.git_committer``.
    """
    started = start_attempt(cwd, branch, attempt_id, base_ref)
    try:
        work(Path(cwd))
    except Exception as exc:  # noqa: BLE001 - any failure triggers the snapshot
        result = fail_attempt(cwd, branch, attempt_id, base_ref, committer)
        result.error = f"attempt {attempt_id} failed: {exc}"
        return result
    return AttemptResult("succeeded", attempt_id, branch,
                         recovered_files=started.recovered_files)
