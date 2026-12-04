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

    def __init__(self, tree=None, contents=None):
        self.tree = tree if tree is not None else MOCK_TREE
        self.contents = contents if contents is not None else MOCK_CONTENTS
        self.calls = []

    def fetch_tree(self, owner, repo, ref, **kwargs):
        self.calls.append(("fetch_tree", owner, repo, ref))
        return self.tree

    def fetch_contents(self, owner, repo, path, ref=None, **kwargs):
        self.calls.append(("fetch_contents", owner, repo, path, ref))
        if path in self.contents:
            return self.contents[path]
        raise gh.GitHubNotFoundError(f"not found: {path}", status_code=404)


def make_remote(client):
    return ws.RemoteRepo(owner="octo", repo="demo", ref="main", client=client)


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
