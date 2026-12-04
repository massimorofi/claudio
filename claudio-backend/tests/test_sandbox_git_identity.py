#!/usr/bin/env python3
"""Standalone proof: a fresh benchmark sandbox with NO global git identity commits.

The benchmark sandbox path (``make_sandbox`` -> ``seed_sandbox`` -> ``commit_seed``
in ``benchmark/runner.py``) must configure ``user.name`` / ``user.email`` inside
the freshly initialized sandbox repo (repo-local ``.git/config``) immediately
after ``git init`` and before any commit, so a sandbox that has no global git
identity can still commit.

This script runs that whole path with ``HOME`` pointing at an empty temporary
directory (no ``~/.gitconfig``), no system git config and no
``GIT_AUTHOR_*`` / ``GIT_COMMITTER_*`` overrides anywhere, then:

* asserts the seed commit created by ``commit_seed`` succeeds and its author
  matches the sandbox-local identity (proving the identity was configured
  before the first commit);
* performs one more commit through the same sandbox git path and asserts its
  author name/email equal the configured sandbox-local identity.

Exit status 0 == pass. Run from the repo root:

    python tests/test_sandbox_git_identity.py
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

# This file lives at <repo>/claudio-backend/tests/, reachable from the repo
# root through the `tests` symlink, so the repo root is two levels up.
ROOT = Path(__file__).resolve().parents[2]
BENCH = ROOT / "benchmark"
if str(BENCH) not in sys.path:
    sys.path.insert(0, str(BENCH))

import runner  # noqa: E402  (path set up above)


def fail(msg: str, detail: str = "") -> int:
    print(f"FAIL: {msg}")
    if detail:
        print(detail)
    return 1


def author_of(sandbox: Path, rev: str) -> tuple[str, str] | None:
    """Return (author name, author email) of *rev*, or None if it doesn't exist."""
    res = runner.git(["log", "-1", "--format=%an%n%ae", rev], sandbox)
    if res.returncode != 0:
        return None
    lines = res.stdout.splitlines()
    return (lines[0], lines[1]) if len(lines) >= 2 else None


def main() -> int:
    empty_home = Path(tempfile.mkdtemp(prefix="sandbox-gitid-home-"))
    sandbox: Path | None = None
    try:
        if (empty_home / ".gitconfig").exists():
            return fail("empty HOME unexpectedly contains a .gitconfig")

        # The whole sandbox git path runs in this environment: empty HOME (no
        # global config), no system config, and deliberately NO GIT_AUTHOR_* /
        # GIT_COMMITTER_* vars, so only the repo-local identity can satisfy
        # git's author requirement.
        runner.GIT_ENV = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(empty_home),
            "GIT_CONFIG_NOSYSTEM": "1",
        }

        task = runner.Task(
            id="t_git_identity",
            prompt="noop",
            seed_files={"app.txt": "seed content\n"},
        )
        sandbox = runner.make_sandbox("generic", task.id, 1)
        runner.seed_sandbox(sandbox, task)

        # --- normal sandbox path: init + local identity + seed commit ------
        if not runner.commit_seed(sandbox):
            return fail("commit_seed failed in a sandbox without a global git identity")

        # --- the configured sandbox-local identity -------------------------
        name = runner.git(["config", "user.name"], sandbox).stdout.strip()
        email = runner.git(["config", "user.email"], sandbox).stdout.strip()
        if not name or not email:
            return fail(
                "sandbox repo has no local user.name/user.email configured",
                f"user.name={name!r} user.email={email!r}",
            )

        # The seed commit itself must already carry that identity, proving the
        # config was applied before the first commit was created.
        seed_author = author_of(sandbox, "HEAD")
        if seed_author is None:
            return fail("no commit exists after commit_seed")
        if seed_author != (name, email):
            return fail(
                "seed commit author does not match the sandbox-local identity",
                f"commit author={seed_author!r} configured={(name, email)!r}",
            )

        # --- one more commit through the same sandbox path ------------------
        (sandbox / "engine.txt").write_text("committed without a global identity\n")
        res = runner.git(["add", "-A"], sandbox)
        if res.returncode != 0:
            return fail(f"git add failed: {res.stderr.strip()}")
        res = runner.git(["commit", "-q", "-m", "engine-style commit"], sandbox)
        if res.returncode != 0:
            return fail(
                "commit failed in a sandbox without a global git identity",
                res.stderr.strip(),
            )

        author = author_of(sandbox, "HEAD")
        if author != (name, email):
            return fail(
                "commit author does not match the configured sandbox-local identity",
                f"commit author={author!r} configured={(name, email)!r}",
            )

        count = runner.git(["rev-list", "--count", "HEAD"], sandbox).stdout.strip()
        print(
            f"OK: sandbox with empty HOME created {count} commits; "
            f"author={author[0]} <{author[1]}> matches sandbox-local identity"
        )
        return 0
    finally:
        if sandbox is not None:
            shutil.rmtree(sandbox, ignore_errors=True)
        shutil.rmtree(empty_home, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
