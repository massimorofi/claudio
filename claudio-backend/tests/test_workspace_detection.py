"""Tests for claudio.workspace_state: MISSING / EMPTY / POPULATED detection.

Each of the three workspace states is exercised with a temporary directory,
and the repository identity (owner/name/ref) is parsed from an origin remote
URL. The detector is the single source of truth for the remote-fallback
decision, so the tests assert both the state and the derived boolean.
"""

import sys
from pathlib import Path

import pytest

# Tests live under claudio-backend/tests (exposed at the repo root via the
# ``tests`` symlink); the package under test is the root-level ``src/claudio``.
SRC = Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio import workspace_state as wsd  # noqa: E402


# --- the three states ------------------------------------------------------


def test_nonexistent_path_is_missing_and_falls_back(tmp_path):
    missing = tmp_path / "does-not-exist"

    state = wsd.detect_workspace_state(missing)
    status = wsd.detect(missing)

    assert state is wsd.WorkspaceState.MISSING
    assert status.state is wsd.WorkspaceState.MISSING
    assert status.should_use_remote_fallback is True
    assert status.exists is False


def test_directory_with_only_git_is_empty_and_falls_back(tmp_path):
    checkout = tmp_path / "checkout"
    (checkout / ".git").mkdir(parents=True)
    # metadata-only content must not count as a user-visible file
    (checkout / ".git" / "HEAD").write_text("ref: refs/heads/main\n")

    state = wsd.detect_workspace_state(checkout)
    status = wsd.detect(checkout)

    assert state is wsd.WorkspaceState.EMPTY
    assert status.state is wsd.WorkspaceState.EMPTY
    assert status.should_use_remote_fallback is True


def test_directory_with_source_files_is_populated_no_fallback(tmp_path):
    checkout = tmp_path / "checkout"
    (checkout / "src").mkdir(parents=True)
    (checkout / "README.md").write_text("# hello\n")
    (checkout / "src" / "app.py").write_text("print('hi')\n")

    state = wsd.detect_workspace_state(checkout)
    status = wsd.detect(checkout)

    assert state is wsd.WorkspaceState.POPULATED
    assert status.state is wsd.WorkspaceState.POPULATED
    assert status.should_use_remote_fallback is False
    assert status.exists is True


def test_empty_directory_is_empty(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()

    assert wsd.detect_workspace_state(empty) is wsd.WorkspaceState.EMPTY
    assert wsd.should_use_remote_fallback(empty) is True


def test_should_use_remote_fallback_helper(tmp_path):
    populated = tmp_path / "pop"
    populated.mkdir()
    (populated / "f.txt").write_text("x")
    missing = tmp_path / "gone"

    assert wsd.should_use_remote_fallback(populated) is False
    assert wsd.should_use_remote_fallback(missing) is True


# --- repository identity parsing ------------------------------------------


def test_owner_name_ref_extracted_from_origin_url():
    repo = wsd.parse_repo_identity("https://github.com/octo/demo.git?ref=release/1.0")

    assert repo.owner == "octo"
    assert repo.name == "demo"
    assert repo.ref == "release/1.0"
    assert repo.full_name == "octo/demo"


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://github.com/octo/demo.git", ("octo", "demo", "main")),
        ("http://github.com/octo/demo", ("octo", "demo", "main")),
        ("git@github.com:octo/demo.git", ("octo", "demo", "main")),
        ("ssh://git@github.com/octo/demo.git", ("octo", "demo", "main")),
        ("git://github.com/octo/demo", ("octo", "demo", "main")),
        ("https://gitlab.com/group/sub/proj.git", ("sub", "proj", "main")),
        ("https://github.com/octo/demo#develop", ("octo", "demo", "develop")),
        ("git@github.com:octo/demo.git?ref=trunk", ("octo", "demo", "trunk")),
    ],
)
def test_parse_repo_identity_variants(url, expected):
    owner, name, ref = expected
    repo = wsd.parse_repo_identity(url)
    assert (repo.owner, repo.name, repo.ref) == (owner, name, ref)


def test_parse_repo_identity_custom_default_ref():
    repo = wsd.parse_repo_identity("https://github.com/octo/demo.git", default_ref="master")
    assert repo.ref == "master"


def test_parse_repo_identity_rejects_garbage():
    with pytest.raises(ValueError):
        wsd.parse_repo_identity("not a url")
    with pytest.raises(ValueError):
        wsd.parse_repo_identity("")


# --- detect() wiring -------------------------------------------------------


def test_detect_reads_origin_from_git_config(tmp_path):
    checkout = tmp_path / "checkout"
    git_dir = checkout / ".git"
    git_dir.mkdir(parents=True)
    (git_dir / "config").write_text(
        '[core]\n\trepositoryformatversion = 0\n'
        '[remote "origin"]\n'
        "\turl = https://github.com/octo/demo.git\n"
        "\tfetch = +refs/heads/*:refs/remotes/origin/*\n"
    )

    status = wsd.detect(checkout)

    assert status.state is wsd.WorkspaceState.EMPTY
    assert status.should_use_remote_fallback is True
    assert status.repo is not None
    assert status.repo.owner == "octo"
    assert status.repo.name == "demo"
    assert status.repo.ref == "main"


def test_detect_explicit_remote_url_overrides(tmp_path):
    missing = tmp_path / "gone"
    status = wsd.detect(missing, remote_url="git@github.com:acme/widget.git?ref=dev")

    assert status.state is wsd.WorkspaceState.MISSING
    assert status.should_use_remote_fallback is True
    assert status.repo.full_name == "acme/widget"
    assert status.repo.ref == "dev"


def test_detect_without_remote_has_no_identity(tmp_path):
    status = wsd.detect(tmp_path)
    assert status.repo is None
