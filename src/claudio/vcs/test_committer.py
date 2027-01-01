"""Tests for the one shared committer-resolution helper (#91638970).

Two layers are pinned here:

1. The *decision* — :func:`claudio.vcs.committer.resolve_committer` returns an
   explicitly supplied committer when a caller passes one, otherwise
   ``settings.git_committer`` (``CLAUDIO_GIT_COMMITTER``, else the built-in
   ``massimorofi``), and :func:`committer_env` puts that resolved value into
   ``GIT_COMMITTER_NAME`` / ``GIT_COMMITTER_EMAIL``.
2. The *application* — both commit paths (``claudio.commit_discipline`` and
   ``claudio.wip_snapshot``) commit a real scratch repository under the resolved
   identity, so neither the container's git config nor an ambient
   ``GIT_COMMITTER_NAME`` can re-attribute the commit.

Non-commit git operations (``status``, ``diff``, ``log``) are asserted to stay
exactly as they were: identity-free.
"""

import inspect
import subprocess
import sys
from pathlib import Path

import pytest

# The package under test is the root-level ``src/claudio``; this file lives at
# ``src/claudio/vcs/``, so the importable root is two levels up.
SRC = Path(__file__).resolve().parents[2]
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio import commit_discipline as cd  # noqa: E402
from claudio import settings as st  # noqa: E402
from claudio import wip_snapshot as ws  # noqa: E402
from claudio.vcs import committer as c  # noqa: E402


def _git(cwd, *args, env=None):
    proc = subprocess.run([str(x) for x in ("git", "-C", str(cwd), *args)],
                          capture_output=True, text=True, check=True, env=env)
    return proc.stdout.strip()


@pytest.fixture
def repo(tmp_path):
    """A scratch repo whose *ambient* git identity is deliberately wrong.

    The container config says ``Scratch <scratch@example.invalid>``; every
    commit the runtime makes must ignore it.
    """
    r = tmp_path / "attempt"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "symbolic-ref", "HEAD", "refs/heads/main")
    _git(r, "config", "user.name", "Scratch")
    _git(r, "config", "user.email", "scratch@example.invalid")
    (r / "README.md").write_text("# scratch committer repo\n")
    _git(r, "add", "-A")
    _git(r, "commit", "-q", "-m", "base")
    return r


def committer_of(repo, rev="HEAD"):
    """The ``name|email`` git recorded as the committer of *rev*."""
    return _git(repo, "log", "-1", "--format=%cn|%ce", rev)


def author_of(repo, rev="HEAD"):
    return _git(repo, "log", "-1", "--format=%an|%ae", rev)


@pytest.fixture
def no_dotenv(tmp_path, monkeypatch):
    """Make the settings loader see an absent ``.env``.

    Keeps the "nothing is configured" assertions independent of a developer's
    local ``.env`` file: ``dotenv_values`` resolves ``REPO_ROOT`` at call time.
    """
    monkeypatch.setattr(st, "REPO_ROOT", tmp_path)
    return tmp_path


# ---------------------------------------------------------------------------
# 1. resolve_committer — explicit argument > settings.git_committer > default
# ---------------------------------------------------------------------------

def test_explicit_committer_takes_precedence_over_configured(monkeypatch):
    monkeypatch.setenv(st.GIT_COMMITTER_ENV_VAR, "configured-user")
    assert c.resolve_committer("explicit-user") == "explicit-user"


def test_falls_back_to_settings_git_committer(monkeypatch):
    monkeypatch.setenv(st.GIT_COMMITTER_ENV_VAR, "configured-user")
    assert c.resolve_committer() == "configured-user"
    assert c.resolve_committer(None) == "configured-user"


def test_blank_explicit_falls_back_to_configuration(monkeypatch):
    monkeypatch.setenv(st.GIT_COMMITTER_ENV_VAR, "configured-user")
    assert c.resolve_committer("   ") == "configured-user"


def test_settings_object_is_used_as_the_configured_default():
    settings = st.Settings(git_committer="from-settings")
    assert c.resolve_committer(settings=settings) == "from-settings"
    assert c.resolve_committer("explicit", settings=settings) == "explicit"


def test_builtin_default_when_nothing_is_configured(no_dotenv):
    # An empty env mapping and no .env key -> the built-in default, never an
    # ambient git identity.
    assert c.resolve_committer(env={}) == c.DEFAULT_COMMITTER == "massimorofi"


def test_configured_committer_reads_the_env_mapping_directly(no_dotenv):
    assert c.configured_committer(env={c.COMMITTER_ENV_VAR: "flat-user"}) == "flat-user"
    assert c.configured_committer(env={}) == "massimorofi"


# ---------------------------------------------------------------------------
# 2. From the resolved name to what git is told
# ---------------------------------------------------------------------------

def test_identity_parses_name_email_and_combined_forms():
    assert c.CommitterIdentity.parse("Ann") == c.CommitterIdentity(
        "Ann", "Ann@users.noreply.github.com")
    assert c.CommitterIdentity.parse("ann@example.com") == c.CommitterIdentity(
        "ann@example.com", "ann@example.com")
    assert c.CommitterIdentity.parse("Ann <ann@example.com>") == c.CommitterIdentity(
        "Ann", "ann@example.com")
    assert c.CommitterIdentity.parse(None).name == "massimorofi"


def test_committer_env_sets_git_committer_name_from_the_resolved_value():
    env = c.committer_env("Explicit <ex@example.com>", base={})
    assert env["GIT_COMMITTER_NAME"] == "Explicit"
    assert env["GIT_COMMITTER_EMAIL"] == "ex@example.com"
    assert env["GIT_AUTHOR_NAME"] == "Explicit"
    assert env["GIT_AUTHOR_EMAIL"] == "ex@example.com"


def test_committer_env_uses_configuration_when_no_override(no_dotenv, monkeypatch):
    monkeypatch.setenv(st.GIT_COMMITTER_ENV_VAR, "configured-user")
    env = c.committer_env(base={})
    assert env["GIT_COMMITTER_NAME"] == "configured-user"
    assert env["GIT_COMMITTER_EMAIL"] == "configured-user@users.noreply.github.com"


def test_committer_env_overwrites_an_ambient_committer_identity():
    env = c.committer_env("resolved-user", base={"GIT_COMMITTER_NAME": "Ambient"})
    assert env["GIT_COMMITTER_NAME"] == "resolved-user"


def test_committer_git_args_pin_identity_and_disable_signing():
    args = c.committer_git_args("Ann <ann@example.com>")
    assert args == ["-c", "user.name=Ann", "-c", "user.email=ann@example.com",
                    "-c", "commit.gpgsign=false"]


# ---------------------------------------------------------------------------
# 3. Application — both commit paths commit as the resolved identity
# ---------------------------------------------------------------------------

def test_wip_snapshot_commits_as_the_explicit_committer(repo):
    (repo / "notes.md").write_text("attempt work\n")
    result = ws.snapshot_working_tree(repo, "attempt/x", "a1", "main",
                                      committer="Wip Bot <wip@example.invalid>")
    assert result is not None and result["message"] == "wip(a1)"
    assert committer_of(repo) == "Wip Bot|wip@example.invalid"
    assert author_of(repo) == "Wip Bot|wip@example.invalid"


def test_wip_snapshot_commits_as_the_configured_committer(repo, monkeypatch):
    monkeypatch.setenv(st.GIT_COMMITTER_ENV_VAR, "configured-user")
    (repo / "notes.md").write_text("attempt work\n")
    ws.snapshot_working_tree(repo, "attempt/x", "a1")
    assert committer_of(repo) == (
        "configured-user|configured-user@users.noreply.github.com")


def test_fail_attempt_forwards_the_explicit_committer(repo):
    (repo / "notes.md").write_text("attempt work\n")
    result = ws.fail_attempt(repo, "attempt/x", "a1", committer="Retry Bot")
    assert result.error == "" and result.commit is not None
    assert committer_of(repo) == "Retry Bot|Retry Bot@users.noreply.github.com"


def test_commit_before_complete_commits_as_the_explicit_committer(repo):
    (repo / "work.md").write_text("executor work\n")
    result = cd.commit_before_complete(repo, "attempt/x", "t1", "main",
                                       committer="Done Bot <done@example.invalid>")
    assert result is not None and result["message"] == "task(t1): executor work"
    assert committer_of(repo) == "Done Bot|done@example.invalid"


def test_commit_before_complete_uses_configuration_over_ambient_config(repo,
                                                                       monkeypatch):
    monkeypatch.setenv(st.GIT_COMMITTER_ENV_VAR, "configured-user")
    (repo / "work.md").write_text("executor work\n")
    cd.commit_before_complete(repo, "attempt/x", "t1")
    # The scratch repo's own user.name is "Scratch"; the resolved identity wins.
    assert committer_of(repo).startswith("configured-user|")


def test_complete_task_forwards_the_explicit_committer(repo):
    (repo / "work.md").write_text("executor work\n")
    outcome = cd.complete_task(repo, "attempt/x", "t1", committer="Gate Bot")
    assert outcome.status == "completed"
    assert committer_of(repo) == "Gate Bot|Gate Bot@users.noreply.github.com"


# ---------------------------------------------------------------------------
# 4. Consolidation — no hard-coded identity, non-commit ops untouched
# ---------------------------------------------------------------------------

def test_no_backend_carries_a_hardcoded_committer_identity():
    for module in (ws, cd):
        source = inspect.getsource(module)
        assert "Claudio Executor" not in source
        assert "executor@claudio.local" not in source
        # The ``-c user.name=...`` list is assembled by the shared helper only.
        assert "user.name=" not in source


def test_both_commit_paths_obtain_identity_from_the_helper():
    for func in (cd.commit_before_complete, ws.snapshot_working_tree):
        source = inspect.getsource(func)
        assert "committer_env(" in source
        assert "committer_git_args(" in source


def test_non_commit_git_operations_stay_identity_free():
    # status / log / rev-list do not go through the committer helper at all.
    for func in (ws.working_tree_status, ws.wip_commits, cd.completion_gate):
        assert "committer" not in inspect.getsource(func)
