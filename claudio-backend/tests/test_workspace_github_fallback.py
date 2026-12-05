"""Tests for claudio.workspace local/remote inspection fallback.

The remote GitHub client is mocked: an empty (or missing) local checkout must
be served from the mocked remote tree/contents, while a populated local
checkout must be served from the filesystem without touching the client.
"""

import sys
from pathlib import Path

import pytest

# Tests live under claudio-backend/tests (exposed at the repo root via the
# ``tests`` symlink); the package under test is the root-level ``src/claudio``.
SRC = Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio import github_api_client as gh  # noqa: E402
from claudio import workspace as ws  # noqa: E402


MOCK_TREE = [
    {"path": "README.md", "mode": "100644", "type": "blob", "sha": "a" * 40, "size": 9},
    {"path": "src", "mode": "040000", "type": "tree", "sha": "b" * 40},
    {"path": "src/app.py", "mode": "100644", "type": "blob", "sha": "c" * 40, "size": 17},
]

MOCK_CONTENTS = {
    "README.md": {"name": "README.md", "path": "README.md", "content": "# hello\n"},
    "src/app.py": {"name": "app.py", "path": "src/app.py", "content": "print('hi')\n"},
}


class FakeClient:
    """Stand-in for claudio.github_api_client recording every call."""

    def __init__(self, tree=None, contents=None, repo_meta=None):
        self.tree = tree if tree is not None else MOCK_TREE
        self.contents = contents if contents is not None else MOCK_CONTENTS
        self.repo_meta = repo_meta if repo_meta is not None else {"default_branch": "develop"}
        self.calls = []

    def fetch_repo(self, owner, repo, **kwargs):
        self.calls.append(("fetch_repo", owner, repo))
        if isinstance(self.repo_meta, Exception):
            raise self.repo_meta
        return self.repo_meta

    def fetch_tree(self, owner, repo, ref, **kwargs):
        self.calls.append(("fetch_tree", owner, repo, ref))
        return self.tree

    def fetch_contents(self, owner, repo, path, ref=None, **kwargs):
        self.calls.append(("fetch_contents", owner, repo, path, ref))
        if path in self.contents:
            return self.contents[path]
        raise gh.GitHubNotFoundError(f"not found: {path}", status_code=404)


class NoRepoMetaClient(FakeClient):
    """Client without a usable ``fetch_repo``, for unpinned-ref error coverage."""

    fetch_repo = None  # type: ignore[assignment]


def make_remote(client):
    return ws.RemoteRepo(owner="octo", repo="demo", ref="main", client=client)


def make_unpinned_remote(client):
    return ws.RemoteRepo(owner="octo", repo="demo", client=client)


# --- empty / missing local checkout -> remote fallback ---------------------


def test_empty_local_workspace_uses_remote_tree(tmp_path):
    client = FakeClient()
    result = ws.list_tree(tmp_path, make_remote(client))

    assert result["source"] == "github"
    assert result["root"] == "octo/demo@main"
    assert result["files"] == [
        {"path": "README.md", "type": "file", "size": 9},
        {"path": "src/app.py", "type": "file", "size": 17},
    ]
    assert client.calls == [("fetch_tree", "octo", "demo", "main")]


def test_missing_local_checkout_uses_remote_tree(tmp_path):
    missing = tmp_path / "no-such-checkout"
    client = FakeClient()
    result = ws.list_tree(missing, make_remote(client))

    assert result["source"] == "github"
    assert [f["path"] for f in result["files"]] == ["README.md", "src/app.py"]
    assert client.calls == [("fetch_tree", "octo", "demo", "main")]


def test_checkout_with_only_git_metadata_is_treated_as_empty(tmp_path):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "config").write_text("[core]\n")
    client = FakeClient()
    result = ws.list_tree(tmp_path, make_remote(client))

    assert result["source"] == "github"
    assert client.calls == [("fetch_tree", "octo", "demo", "main")]


def test_empty_local_workspace_reads_contents_remotely(tmp_path):
    client = FakeClient()
    result = ws.read_file(tmp_path, "src/app.py", make_remote(client))

    assert result == {
        "source": "github",
        "path": "src/app.py",
        "content": "print('hi')\n",
        "size": len(b"print('hi')\n"),
    }
    assert client.calls == [("fetch_contents", "octo", "demo", "src/app.py", "main")]


def test_remote_missing_file_raises_file_not_found(tmp_path):
    client = FakeClient()
    with pytest.raises(FileNotFoundError):
        ws.read_file(tmp_path, "missing.txt", make_remote(client))


# --- populated local checkout -> filesystem, client untouched ---------------


def test_populated_local_workspace_uses_filesystem(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "README.md").write_text("# local\n")
    (tmp_path / "src" / "app.py").write_text("x = 1\n")
    client = FakeClient()

    result = ws.list_tree(tmp_path, make_remote(client))

    assert result["source"] == "local"
    assert result["root"] == str(tmp_path)
    assert result["files"] == [
        {"path": "README.md", "type": "file", "size": len(b"# local\n")},
        {"path": "src/app.py", "type": "file", "size": len(b"x = 1\n")},
    ]
    assert client.calls == []


def test_populated_local_workspace_read_file_does_not_call_client(tmp_path):
    (tmp_path / "notes.txt").write_text("from disk\n")
    client = FakeClient()

    result = ws.read_file(tmp_path, "notes.txt", make_remote(client))

    assert result == {
        "source": "local",
        "path": "notes.txt",
        "content": "from disk\n",
        "size": len(b"from disk\n"),
    }
    assert client.calls == []


def test_local_missing_file_raises_file_not_found(tmp_path):
    (tmp_path / "keep.txt").write_text("here\n")
    client = FakeClient()
    with pytest.raises(FileNotFoundError):
        ws.read_file(tmp_path, "absent.txt", make_remote(client))
    assert client.calls == []


# --- source-agnostic result shape -------------------------------------------


def test_result_shape_is_source_agnostic(tmp_path):
    populated = tmp_path / "populated"
    populated.mkdir()
    (populated / "README.md").write_text("# local\n")
    empty = tmp_path / "empty"
    empty.mkdir()
    client = FakeClient()
    remote = make_remote(client)

    local_result = ws.list_tree(populated, remote)
    remote_result = ws.list_tree(empty, remote)
    assert local_result.keys() == remote_result.keys()
    for entry in local_result["files"] + remote_result["files"]:
        assert set(entry) == {"path", "type", "size"}

    local_file = ws.read_file(populated, "README.md", remote)
    remote_file = ws.read_file(empty, "README.md", remote)
    assert local_file.keys() == remote_file.keys()


# --- default-branch discovery (no pinned ref) --------------------------------


def test_unpinned_ref_resolves_default_branch_before_fetching_tree(tmp_path):
    client = FakeClient(repo_meta={"default_branch": "develop"})
    result = ws.list_tree(tmp_path, make_unpinned_remote(client))

    assert result["source"] == "github"
    assert result["root"] == "octo/demo@develop"
    assert client.calls == [
        ("fetch_repo", "octo", "demo"),
        ("fetch_tree", "octo", "demo", "develop"),
    ]


def test_default_branch_is_resolved_once_and_cached(tmp_path):
    client = FakeClient(repo_meta={"default_branch": "develop"})
    remote = make_unpinned_remote(client)

    ws.list_tree(tmp_path, remote)
    ws.list_tree(tmp_path, remote)

    assert [call[0] for call in client.calls] == ["fetch_repo", "fetch_tree", "fetch_tree"]


def test_read_file_uses_resolved_default_branch(tmp_path):
    client = FakeClient(repo_meta={"default_branch": "develop"})
    result = ws.read_file(tmp_path, "README.md", make_unpinned_remote(client))

    assert result["source"] == "github"
    assert result["content"] == "# hello\n"
    assert client.calls == [
        ("fetch_repo", "octo", "demo"),
        ("fetch_contents", "octo", "demo", "README.md", "develop"),
    ]


def test_explicit_ref_skips_repo_metadata_lookup(tmp_path):
    client = FakeClient(repo_meta={"default_branch": "develop"})
    result = ws.list_tree(tmp_path, make_remote(client))

    assert result["root"] == "octo/demo@main"
    assert client.calls == [("fetch_tree", "octo", "demo", "main")]


def test_missing_default_branch_field_raises_clear_error(tmp_path):
    client = FakeClient(repo_meta={"name": "demo"})
    with pytest.raises(gh.GitHubAPIError, match="default_branch"):
        ws.list_tree(tmp_path, make_unpinned_remote(client))


def test_failed_repo_lookup_propagates(tmp_path):
    client = FakeClient(repo_meta=gh.GitHubNotFoundError("not found", status_code=404))
    with pytest.raises(gh.GitHubNotFoundError):
        ws.list_tree(tmp_path, make_unpinned_remote(client))


def test_client_without_fetch_repo_and_unpinned_ref_raises(tmp_path):
    client = NoRepoMetaClient()
    with pytest.raises(gh.GitHubAPIError, match="fetch_repo"):
        ws.list_tree(tmp_path, make_unpinned_remote(client))
