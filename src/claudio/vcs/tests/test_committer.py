"""Committer identity is honoured by every commit backend (hermetic, tmp repos).

Four behaviours are pinned, one per acceptance criterion:

(a) :func:`claudio.settings.load_settings` defaults ``git_committer`` to exactly
    ``'massimorofi'`` when ``CLAUDIO_GIT_COMMITTER`` is unset.
(b) An env-provided ``CLAUDIO_GIT_COMMITTER`` overrides that default.
(c) For **each configured commit backend**
    (:func:`claudio.commit_discipline.commit_before_complete` and
    :func:`claudio.wip_snapshot.snapshot_working_tree`) committing in a
    throwaway repository created under ``tmp_path`` records the configured
    committer name, asserted from commit metadata (``git log -1 --format=%cn``).
(d) An explicitly supplied ``committer`` argument overrides the configured
    default on every backend.

Hermeticity rules this file enforces on itself:

* every repository is created under ``tmp_path``; the worktree's own repository
  is never the target of a git command (asserted by
  :func:`_assert_throwaway` and by :func:`test_no_git_command_touches_the_worktree`),
* the throwaway repo gets a *local* ``user.name`` / ``user.email`` (deliberately
  wrong, so a leaked ambient identity is visible) and the process environment is
  scrubbed of ``GIT_COMMITTER_*`` / ``GIT_AUTHOR_*`` / ``CLAUDIO_GIT_COMMITTER``,
* ``GIT_CONFIG_GLOBAL`` / ``GIT_CONFIG_SYSTEM`` point at ``os.devnull`` and
  ``settings.REPO_ROOT`` is redirected at the tmp dir, so neither a developer's
  global git config nor a local ``.env`` can change an expected value.
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

# ``src/claudio/vcs/tests/test_committer.py`` -> parents[3] == ``src``, the
# importable root that owns the ``claudio`` package.
SRC = Path(__file__).resolve().parents[3]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio import commit_discipline as cd  # noqa: E402
from claudio import settings as st  # noqa: E402
from claudio import wip_snapshot as ws  # noqa: E402
from claudio.vcs import committer as c  # noqa: E402

WORKTREE_ROOT = SRC.parent

#: The deliberately wrong identity written into each throwaway repo's *local*
#: config. A commit that reports it means the resolved identity leaked.
AMBIENT_NAME = "Ambient Container"
AMBIENT_EMAIL = "ambient@example.invalid"

#: A wrong ambient committer identity in the process environment, which the
#: commit path must overwrite (it uses ``committer_env(base=os.environ)``).
AMBIENT_ENV_NAME = "Ambient Env"
AMBIENT_ENV_EMAIL = "ambient-env@example.invalid"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _git(cwd, *args, env=None):
    """Run git in *cwd* (a throwaway repo only) and return trimmed stdout."""
    _assert_throwaway(cwd)
    proc = subprocess.run(
        ["git", "-C", str(cwd), *[str(a) for a in args]],
        capture_output=True, text=True, check=True,
        env=dict(os.environ if env is None else env),
    )
    return proc.stdout.strip()


def _assert_throwaway(cwd) -> None:
    """Refuse to run any git command against the worktree's own repository."""
    path = Path(cwd).resolve()
    assert WORKTREE_ROOT not in path.parents and path != WORKTREE_ROOT, (
        f"refusing to run git inside the worktree: {path}"
    )


def committer_name(repo) -> str:
    """The committer name git recorded for HEAD (``git log -1 --format=%cn``)."""
    return _git(repo, "log", "-1", "--format=%cn")


def committer_email(repo) -> str:
    return _git(repo, "log", "-1", "--format=%ce")


def author_name(repo) -> str:
    return _git(repo, "log", "-1", "--format=%an")


def _commit_with_discipline(repo, committer=None):
    """Success-path backend: the pre-completion task commit."""
    (repo / "work.md").write_text("executor work\n", encoding="utf-8")
    made = cd.commit_before_complete(repo, "attempt/x", "t1", "main", committer)
    assert made is not None, "the dirty tree should have produced a commit"
    return made


def _commit_with_wip_snapshot(repo, committer=None):
    """Failure-path backend: the ``wip(...)`` snapshot commit."""
    (repo / "notes.md").write_text("attempt work\n", encoding="utf-8")
    made = ws.snapshot_working_tree(repo, "attempt/x", "a1", "main", committer)
    assert made is not None, "the dirty tree should have produced a snapshot"
    return made


#: Every commit backend the runtime configures: name -> callable(repo, committer).
COMMIT_BACKENDS = {
    "commit_discipline": _commit_with_discipline,
    "wip_snapshot": _commit_with_wip_snapshot,
}


@pytest.fixture(params=sorted(COMMIT_BACKENDS))
def backend(request):
    """One configured commit backend (parametrised over all of them)."""
    return COMMIT_BACKENDS[request.param]


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    """Scrub the process environment and the settings loader's ``.env`` lookup.

    Nothing a developer's shell or repo-local ``.env`` could set is allowed to
    reach an assertion: ``CLAUDIO_GIT_COMMITTER`` and the ambient ``GIT_*``
    identity variables are removed, git's global/system config files are
    redirected at ``os.devnull``, and ``settings.REPO_ROOT`` (which owns the
    ``.env`` path) points at the tmp dir.
    """
    for var in (st.GIT_COMMITTER_ENV_VAR, c.COMMITTER_ENV_VAR,
                "GIT_COMMITTER_NAME", "GIT_COMMITTER_EMAIL",
                "GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", os.devnull)
    monkeypatch.setattr(st, "REPO_ROOT", tmp_path)
    return tmp_path


@pytest.fixture
def repo(isolated_env):
    """A throwaway git repo under ``tmp_path`` with a deliberately wrong identity.

    Its *local* ``user.name`` / ``user.email`` and the ambient
    ``GIT_COMMITTER_NAME`` / ``GIT_COMMITTER_EMAIL`` all say "Ambient ...", so a
    commit that reports the configured or explicit identity proves neither the
    repo config nor the process environment leaked through.
    """
    r = isolated_env / "throwaway"
    r.mkdir()
    _assert_throwaway(r)
    _git(r, "init", "-q")
    _git(r, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(r, "config", "--local", "user.name", AMBIENT_NAME)
    _git(r, "config", "--local", "user.email", AMBIENT_EMAIL)
    _git(r, "config", "--local", "commit.gpgsign", "false")
    ambient_env = dict(os.environ)
    ambient_env["GIT_COMMITTER_NAME"] = AMBIENT_ENV_NAME
    ambient_env["GIT_COMMITTER_EMAIL"] = AMBIENT_ENV_EMAIL
    (r / "README.md").write_text("# throwaway committer repo\n", encoding="utf-8")
    _git(r, "add", "-A", env=ambient_env)
    _git(r, "commit", "-q", "-m", "base", env=ambient_env)
    # The base commit is the only one made with the ambient identity; it exists
    # so the attempt branch has something to branch from.
    assert committer_name(r) == AMBIENT_ENV_NAME
    return r


@pytest.fixture
def git_cwd_log(monkeypatch):
    """Every ``git -C <cwd>`` invocation made while the fixture is active."""
    calls: list[str] = []
    real_run = subprocess.run

    def recording_run(cmd, *args, **kwargs):
        argv = [str(x) for x in cmd]
        if argv and Path(argv[0]).name.startswith("git") and "-C" in argv:
            calls.append(argv[argv.index("-C") + 1])
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", recording_run)
    return calls


# ---------------------------------------------------------------------------
# (a) CLAUDIO_GIT_COMMITTER unset -> the settings default is exactly 'massimorofi'
# ---------------------------------------------------------------------------

def test_settings_default_committer_is_exactly_massimorofi_when_unset(isolated_env):
    """No env key, no ``.env`` key -> ``git_committer == 'massimorofi'``."""
    missing_dotenv = isolated_env / "absent.env"
    assert not missing_dotenv.exists()

    settings = st.load_settings(env={}, dotenv_path=missing_dotenv)
    assert settings.git_committer == "massimorofi"
    assert st.DEFAULT_GIT_COMMITTER == "massimorofi"
    assert c.DEFAULT_COMMITTER == "massimorofi"

    # The same answer through the process environment and through the committer
    # helper, with the variable genuinely absent.
    assert st.GIT_COMMITTER_ENV_VAR not in os.environ
    assert st.load_settings().git_committer == "massimorofi"
    assert c.resolve_committer() == "massimorofi"
    assert c.resolve_committer(env={}) == "massimorofi"
    assert c.configured_committer(env={}) == "massimorofi"


def test_blank_env_value_is_treated_as_unset_and_keeps_the_default(isolated_env):
    """A whitespace-only value is "unset", so the default survives."""
    missing_dotenv = isolated_env / "absent.env"
    settings = st.load_settings(env={st.GIT_COMMITTER_ENV_VAR: "   "},
                                dotenv_path=missing_dotenv)
    assert settings.git_committer == "massimorofi"


# ---------------------------------------------------------------------------
# (b) an env-provided value overrides that default
# ---------------------------------------------------------------------------

def test_env_provided_value_overrides_the_default(isolated_env):
    missing_dotenv = isolated_env / "absent.env"
    settings = st.load_settings(env={st.GIT_COMMITTER_ENV_VAR: "env-user"},
                                dotenv_path=missing_dotenv)
    assert settings.git_committer == "env-user"
    assert settings.committer_for() == "env-user"
    assert c.resolve_committer(env={st.GIT_COMMITTER_ENV_VAR: "env-user"}) == "env-user"


def test_process_environment_overrides_the_default(isolated_env, monkeypatch):
    """The real process env is what the commit paths read, so pin it too."""
    monkeypatch.setenv(st.GIT_COMMITTER_ENV_VAR, "process-user")
    assert st.load_settings().git_committer == "process-user"
    assert c.resolve_committer() == "process-user"
    assert c.committer_env(base={})["GIT_COMMITTER_NAME"] == "process-user"


def test_dotenv_layer_is_overridden_by_the_process_env(isolated_env):
    """Layering: built-in default < ``.env`` < process env."""
    dotenv = isolated_env / "layered.env"
    dotenv.write_text(f"{st.GIT_COMMITTER_ENV_VAR}=dotenv-user\n", encoding="utf-8")
    assert st.load_settings(env={}, dotenv_path=dotenv).git_committer == "dotenv-user"
    assert st.load_settings(
        env={st.GIT_COMMITTER_ENV_VAR: "process-user"}, dotenv_path=dotenv
    ).git_committer == "process-user"


# ---------------------------------------------------------------------------
# (c) each configured commit backend records the configured committer name
# ---------------------------------------------------------------------------

def test_each_backend_records_the_configured_committer(repo, backend, monkeypatch):
    """``git log -1 --format=%cn`` in a throwaway tmp repo says the configured name."""
    monkeypatch.setenv(st.GIT_COMMITTER_ENV_VAR, "configured-user")

    made = backend(repo)

    assert committer_name(repo) == "configured-user"
    assert committer_email(repo) == f"configured-user@{c.NO_REPLY_DOMAIN}"
    assert author_name(repo) == "configured-user"
    # Neither the repo's local config nor an ambient GIT_COMMITTER_NAME won.
    assert committer_name(repo) != AMBIENT_NAME
    assert committer_name(repo) != AMBIENT_ENV_NAME
    assert made["sha"] == _git(repo, "rev-parse", "HEAD")


def test_each_backend_falls_back_to_the_default_identity_when_unconfigured(
        repo, backend):
    """Unconfigured means ``massimorofi`` in git metadata, never the container's."""
    backend(repo)
    assert committer_name(repo) == "massimorofi"
    assert committer_email(repo) == f"massimorofi@{c.NO_REPLY_DOMAIN}"


# ---------------------------------------------------------------------------
# (d) an explicitly supplied committer argument overrides the configured default
# ---------------------------------------------------------------------------

def test_explicit_committer_argument_overrides_the_configured_default(
        repo, backend, monkeypatch):
    monkeypatch.setenv(st.GIT_COMMITTER_ENV_VAR, "configured-user")

    backend(repo, committer="Explicit Bot <explicit@example.invalid>")

    assert committer_name(repo) == "Explicit Bot"
    assert committer_email(repo) == "explicit@example.invalid"
    assert author_name(repo) == "Explicit Bot"


def test_explicit_committer_argument_overrides_the_builtin_default(repo, backend):
    """Nothing configured: the argument still wins over ``massimorofi``."""
    backend(repo, committer="Retry Bot")
    assert committer_name(repo) == "Retry Bot"
    assert committer_email(repo) == f"Retry Bot@{c.NO_REPLY_DOMAIN}"


def test_lifecycle_wrappers_forward_the_explicit_committer(repo, monkeypatch):
    """``complete_task`` / ``fail_attempt`` pass the argument down to the backend."""
    monkeypatch.setenv(st.GIT_COMMITTER_ENV_VAR, "configured-user")

    (repo / "work.md").write_text("executor work\n", encoding="utf-8")
    outcome = cd.complete_task(repo, "attempt/x", "t1", committer="Gate Bot")
    assert outcome.status == "completed"
    assert committer_name(repo) == "Gate Bot"

    (repo / "notes.md").write_text("attempt work\n", encoding="utf-8")
    result = ws.fail_attempt(repo, "attempt/x", "a2", committer="Wip Bot")
    assert result.error == "" and result.commit is not None
    assert committer_name(repo) == "Wip Bot"


# ---------------------------------------------------------------------------
# Hermeticity guard
# ---------------------------------------------------------------------------

def test_no_git_command_touches_the_worktree(repo, backend, monkeypatch, git_cwd_log,
                                             tmp_path):
    """Every git invocation of a commit runs inside the throwaway tmp repo."""
    monkeypatch.setenv(st.GIT_COMMITTER_ENV_VAR, "configured-user")
    backend(repo)

    assert git_cwd_log, "no git command was recorded"
    throwaway = repo.resolve()
    # The throwaway repo lives under pytest's tmp root, never in the worktree.
    assert throwaway.is_relative_to(tmp_path.resolve())
    assert WORKTREE_ROOT not in throwaway.parents
    for cwd in git_cwd_log:
        path = Path(cwd).resolve()
        assert path == throwaway, f"git ran outside the throwaway repo: {path}"
        assert WORKTREE_ROOT not in path.parents and path != WORKTREE_ROOT
