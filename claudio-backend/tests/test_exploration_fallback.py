"""Integration tests for the exploration entry points' GitHub fallback.

The HTTP transport is mocked (a fake ``requests.get`` injected into the
inspection client), so no network is touched. Asserts the wired behaviour:

* empty (or missing) workspace -> mode ``remote_fallback``: directory
  listing comes from the recursive ``git/trees`` endpoint, path lookup from
  the ``contents`` endpoint and file reads from raw.githubusercontent.com;
* populated workspace -> mode ``local``: the same calls return local
  content and **no HTTP request is made**;
* the selected mode is surfaced once per session in the log.
"""

import logging
import sys
from pathlib import Path

import pytest

# Tests live under claudio-backend/tests (exposed at the repo root via the
# ``tests`` symlink); the package under test is the root-level ``src/claudio``.
SRC = Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio import exploration as ex  # noqa: E402

BASE = "https://api.test.example"
RAW_BASE = "https://raw.test.example"

ORIGIN_URL = "https://github.com/octo/demo.git"

# Ref resolved from the workspace identity (no branch in the origin URL).
BRANCH = "main"

TREE_ENTRIES = [
    {"path": "README.md", "mode": "100644", "type": "blob", "sha": "a" * 40, "size": 9},
    {"path": "src", "mode": "040000", "type": "tree", "sha": "b" * 40},
    {"path": "src/app.py", "mode": "100644", "type": "blob", "sha": "c" * 40, "size": 17},
]

RAW_APP = "print('hi')\n"


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, content=b""):
        self.status_code = status_code
        self._json = json_data
        self.content = content

    def json(self):
        if self._json is None:
            raise ValueError("no json body")
        return self._json


class FakeTransport:
    """Stand-in for requests.get: routes by URL substring, records every call."""

    def __init__(self):
        self.routes = [
            (f"/git/trees/{BRANCH}?recursive=1",
             FakeResponse(200, json_data={"sha": "d" * 40, "tree": TREE_ENTRIES})),
            ("/contents/",
             FakeResponse(200, json_data={
                 "name": "README.md", "path": "README.md",
                 "type": "file", "size": 9})),
            (f"{RAW_BASE}/octo/demo/{BRANCH}/",
             FakeResponse(200, content=RAW_APP.encode("utf-8"))),
        ]
        self.calls = []

    def __call__(self, url, params=None, timeout=None, headers=None):
        self.calls.append({"url": url, "params": params})
        for matcher, response in self.routes:
            if matcher in url:
                return response
        return FakeResponse(404, json_data={"message": "Not Found"})

    def urls(self):
        return [call["url"] for call in self.calls]


@pytest.fixture(autouse=True)
def fresh_session():
    ex.reset_session()
    yield
    ex.reset_session()


@pytest.fixture
def transport():
    return FakeTransport()


def empty_workspace(tmp_path):
    """A never-populated checkout: only .git metadata with an origin remote."""
    ws = tmp_path / "empty-ws"
    (ws / ".git").mkdir(parents=True)
    (ws / ".git" / "config").write_text(
        '[core]\n\trepositoryformatversion = 0\n'
        '[remote "origin"]\n'
        f'\turl = {ORIGIN_URL}\n'
        '\tfetch = +refs/heads/*:refs/remotes/origin/*\n'
    )
    return ws


def open_ws(path, transport, **kwargs):
    """open_workspace wired to the fake transport endpoints."""
    return ex.open_workspace(path, get=transport, base_url=BASE,
                            raw_base_url=RAW_BASE, **kwargs)


def populated_workspace(tmp_path):
    ws = tmp_path / "pop-ws"
    (ws / "src").mkdir(parents=True)
    (ws / "README.md").write_text("# local\n")
    (ws / "src" / "app.py").write_text("x = 1\n")
    return ws


# --- empty workspace -> remote_fallback ---------------------------------------


def test_empty_workspace_reports_remote_fallback_mode(tmp_path, transport):
    explorer = open_ws(empty_workspace(tmp_path), transport)

    assert explorer.mode == ex.MODE_REMOTE_FALLBACK
    assert explorer.status.state is ex.workspace_state.WorkspaceState.EMPTY
    assert ex.session_mode() == "remote_fallback"


def test_empty_workspace_directory_listing_returns_remote_tree_entries(
        tmp_path, transport):
    explorer = open_ws(empty_workspace(tmp_path), transport)

    listing = explorer.list_dir()

    assert listing["mode"] == "remote_fallback"
    assert [(e["path"], e["type"]) for e in listing["entries"]] == [
        ("README.md", "file"),
        ("src", "dir"),
    ]
    assert any(f"/git/trees/{BRANCH}?recursive=1" in url
               for url in transport.urls())


def test_empty_workspace_nested_listing_from_remote_tree(tmp_path, transport):
    explorer = open_ws(empty_workspace(tmp_path), transport)

    listing = explorer.list_dir("src")

    assert listing["entries"] == [
        {"name": "app.py", "path": "src/app.py", "type": "file", "size": 17},
    ]


def test_empty_workspace_file_read_returns_remote_raw_content(tmp_path, transport):
    explorer = open_ws(empty_workspace(tmp_path), transport)

    result = explorer.read_file("src/app.py")

    assert result == {
        "mode": "remote_fallback",
        "path": "src/app.py",
        "content": RAW_APP,
        "size": len(RAW_APP.encode("utf-8")),
    }
    assert any(url.startswith(f"{RAW_BASE}/octo/demo/{BRANCH}/src/app.py")
               for url in transport.urls())


def test_empty_workspace_path_lookup_uses_contents_endpoint(tmp_path, transport):
    explorer = open_ws(empty_workspace(tmp_path), transport)

    info = explorer.lookup("README.md")

    assert info["mode"] == "remote_fallback"
    assert info["exists"] is True
    assert info["type"] == "file"
    assert info["size"] == 9
    assert any("/contents/README.md" in url for url in transport.urls())


def test_missing_workspace_falls_back_with_explicit_remote(tmp_path, transport):
    explorer = open_ws(tmp_path / "nope", transport, remote_url=ORIGIN_URL)

    assert explorer.mode == "remote_fallback"
    assert [e["path"] for e in explorer.list_dir()["entries"]] == [
        "README.md", "src"]


# --- populated workspace -> local, zero HTTP -----------------------------------


def test_populated_workspace_reports_local_mode(tmp_path, transport):
    explorer = open_ws(populated_workspace(tmp_path), transport)

    assert explorer.mode == ex.MODE_LOCAL
    assert ex.session_mode() == "local"
    assert transport.calls == []


def test_populated_workspace_listing_is_local_and_makes_no_http_request(
        tmp_path, transport):
    explorer = open_ws(populated_workspace(tmp_path), transport)

    listing = explorer.list_dir()

    assert listing["mode"] == "local"
    assert [(e["path"], e["type"]) for e in listing["entries"]] == [
        ("README.md", "file"),
        ("src", "dir"),
    ]
    assert transport.calls == []


def test_populated_workspace_read_and_lookup_are_local_and_offline(
        tmp_path, transport):
    ws = populated_workspace(tmp_path)
    explorer = open_ws(ws, transport)

    read = explorer.read_file("src/app.py")
    info = explorer.lookup("README.md")

    assert read == {"mode": "local", "path": "src/app.py",
                    "content": "x = 1\n", "size": len(b"x = 1\n")}
    assert info["mode"] == "local"
    assert info["exists"] is True
    assert info["size"] == len(b"# local\n")
    assert transport.calls == []


def test_populated_workspace_reads_local_content_not_remote(tmp_path, transport):
    ws = populated_workspace(tmp_path)
    explorer = open_ws(ws, transport)

    assert explorer.read_file("README.md")["content"] == "# local\n"
    assert transport.calls == []


# --- mode surfaced once per session ---------------------------------------------


def test_mode_is_logged_once_per_session(tmp_path, transport, caplog):
    caplog.set_level(logging.INFO, logger="claudio.exploration")

    open_ws(empty_workspace(tmp_path), transport)
    open_ws(tmp_path / "nope-2", transport, remote_url=ORIGIN_URL)

    mode_records = [r for r in caplog.records
                    if "exploration mode selected" in r.getMessage()]
    assert [r.getMessage() for r in mode_records] == [
        "exploration mode selected: remote_fallback "
        "(workspace empty -> octo/demo@main)"
    ]
    assert ex.logged_modes() == frozenset({"remote_fallback"})
