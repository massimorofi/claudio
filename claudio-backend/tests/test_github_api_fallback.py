"""Tests for the GitHub API inspection client (mocked HTTP, no network).

Asserts the exact request paths/queries built for each of the three
fallback strategies, typed-error behaviour on non-200 responses, raw text
content, default-branch ref resolution, token handling through the
config/env mechanism and the in-memory tree cache.
"""

import base64
import sys
from pathlib import Path

import pytest

# Tests live under claudio-backend/tests (exposed at the repo root via the
# ``tests`` symlink); the package under test is the root-level ``src/claudio``.
SRC = Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio import github_api_client as gh  # noqa: E402

BASE = "https://api.test.example"
RAW_BASE = "https://raw.test.example"

TREE_ENTRIES = [
    {"path": "README.md", "mode": "100644", "type": "blob", "sha": "a" * 40, "size": 9},
    {"path": "src", "mode": "040000", "type": "tree", "sha": "b" * 40},
    {"path": "src/app.py", "mode": "100644", "type": "blob", "sha": "c" * 40, "size": 17},
]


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

    def __init__(self, routes=None, default=None):
        self.routes = list(routes or [])
        self.default = default if default is not None else FakeResponse(
            404, json_data={"message": "Not Found"})
        self.calls = []

    def __call__(self, url, params=None, timeout=None, headers=None):
        self.calls.append({"url": url, "params": params,
                           "timeout": timeout, "headers": headers})
        for matcher, response in self.routes:
            if matcher in url:
                return response
        return self.default

    def urls(self):
        return [call["url"] for call in self.calls]

    def tree_calls(self):
        return [url for url in self.urls() if "/git/trees/" in url]


def make_client(ref="main", **kwargs):
    return gh.GitHubInspectionClient("octo", "demo", ref, base_url=BASE,
                                     raw_base_url=RAW_BASE, **kwargs)


@pytest.fixture(autouse=True)
def clean_token_env(monkeypatch):
    for var in gh.TOKEN_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


# --- strategy 1: recursive tree listing --------------------------------------


def test_list_tree_builds_recursive_url():
    branch = "main"
    transport = FakeTransport([
        (f"/git/trees/{branch}?recursive=1",
         FakeResponse(200, json_data={"sha": "d" * 40, "tree": TREE_ENTRIES})),
    ])
    client = make_client(ref=branch, get=transport)

    tree = client.list_tree()

    assert tree == TREE_ENTRIES
    assert transport.calls == [{
        "url": f"{BASE}/repos/octo/demo/git/trees/{branch}?recursive=1",
        "params": None,
        "timeout": gh.DEFAULT_TIMEOUT,
        "headers": None,
    }]
    assert "recursive=1" in transport.calls[0]["url"]


def test_list_files_returns_only_blobs():
    transport = FakeTransport([
        ("/git/trees/", FakeResponse(200, json_data={"tree": TREE_ENTRIES})),
    ])
    client = make_client(get=transport)

    files = client.list_files()

    assert [f["path"] for f in files] == ["README.md", "src/app.py"]


def test_second_listing_of_same_ref_hits_cache():
    transport = FakeTransport([
        ("/git/trees/", FakeResponse(200, json_data={"tree": TREE_ENTRIES})),
    ])
    client = make_client(get=transport)

    first = client.list_tree()
    second = client.list_tree()

    assert first == second
    assert len(transport.tree_calls()) == 1


def test_different_ref_bypasses_tree_cache():
    transport = FakeTransport([
        ("/git/trees/", FakeResponse(200, json_data={"tree": TREE_ENTRIES})),
    ])
    client = make_client(get=transport)

    client.list_tree()
    client.list_tree(ref="dev")

    assert len(transport.tree_calls()) == 2
    assert transport.tree_calls()[1].endswith("/git/trees/dev?recursive=1")


# --- strategy 2: directory/file metadata --------------------------------------


def test_get_contents_propagates_ref_as_query():
    text = "print('hi')\n"
    payload = {
        "name": "app.py",
        "path": "src/app.py",
        "sha": "c" * 40,
        "encoding": "base64",
        "content": base64.b64encode(text.encode()).decode(),
    }
    transport = FakeTransport([("/contents/", FakeResponse(200, json_data=payload))])
    client = make_client(ref="release/1.0", get=transport)

    result = client.get_contents("src/app.py")

    call = transport.calls[0]
    assert call["url"] == f"{BASE}/repos/octo/demo/contents/src/app.py"
    assert call["params"] == {"ref": "release/1.0"}
    assert result["content"] == text
    assert result["raw_content"] == text.encode()


def test_get_contents_directory_metadata_has_no_content():
    payload = {"name": "src", "path": "src", "type": "dir", "sha": "b" * 40}
    transport = FakeTransport([("/contents/", FakeResponse(200, json_data=payload))])
    client = make_client(get=transport)

    result = client.get_contents("src")

    assert result["type"] == "dir"
    assert "content" not in result


# --- strategy 3: raw content ----------------------------------------------------


def test_get_raw_text_returns_text():
    body = "# hello\n".encode()
    transport = FakeTransport([
        (f"{RAW_BASE}/", FakeResponse(200, content=body)),
    ])
    client = make_client(get=transport)

    content = client.get_raw_text("README.md")

    assert isinstance(content, str)
    assert content == "# hello\n"
    assert transport.calls[0]["url"] == f"{RAW_BASE}/octo/demo/main/README.md"


# --- typed errors ---------------------------------------------------------------


def test_404_raises_typed_error_naming_missing_path():
    transport = FakeTransport()  # every route 404s
    client = make_client(get=transport)

    with pytest.raises(gh.GitHubNotFoundError) as exc_info:
        client.get_contents("missing.txt")

    assert exc_info.value.status_code == 404
    assert exc_info.value.path == "missing.txt"
    assert "missing.txt" in str(exc_info.value)


def test_non_200_raises_typed_error_with_status_and_path():
    transport = FakeTransport([("/contents/", FakeResponse(503, json_data=None))])
    client = make_client(get=transport)

    with pytest.raises(gh.GitHubHTTPError) as exc_info:
        client.get_contents("src/app.py")

    assert exc_info.value.status_code == 503
    assert exc_info.value.path == "src/app.py"
    assert not isinstance(exc_info.value, gh.GitHubNotFoundError)


def test_404_on_tree_and_raw_also_typed():
    transport = FakeTransport()
    client = make_client(get=transport)

    with pytest.raises(gh.GitHubNotFoundError) as exc_info:
        client.list_tree(ref="nope")
    assert exc_info.value.status_code == 404
    assert exc_info.value.path == "nope"

    with pytest.raises(gh.GitHubNotFoundError) as exc_info:
        client.get_raw_text("nope.txt")
    assert exc_info.value.path == "nope.txt"


# --- default branch fallback ------------------------------------------------------


def test_ref_defaults_to_repository_default_branch():
    transport = FakeTransport([
        # ordered: the tree URL also contains the repo-info prefix, so match it first
        ("/git/trees/trunk?recursive=1", FakeResponse(200, json_data={"tree": TREE_ENTRIES})),
        (f"{BASE}/repos/octo/demo", FakeResponse(200, json_data={"default_branch": "trunk"})),
    ])
    client = make_client(ref=None, get=transport)

    tree = client.list_tree()

    assert tree == TREE_ENTRIES
    assert transport.calls[0]["url"] == f"{BASE}/repos/octo/demo"
    assert transport.tree_calls()[0] == f"{BASE}/repos/octo/demo/git/trees/trunk?recursive=1"
    # default branch resolution is cached: a second listing only reads the tree cache
    client.list_tree()
    assert len(transport.calls) == 2


def test_explicit_ref_skips_default_branch_request():
    branch = "main"
    transport = FakeTransport([
        ("/git/trees/", FakeResponse(200, json_data={"tree": TREE_ENTRIES})),
    ])
    client = make_client(ref=branch, get=transport)

    client.list_tree()

    assert transport.urls() == [
        f"{BASE}/repos/octo/demo/git/trees/{branch}?recursive=1"
    ]


# --- token via config/env mechanism -----------------------------------------------


def test_token_read_from_environment(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "env-secret")
    transport = FakeTransport([("/git/trees/", FakeResponse(200, json_data={"tree": []}))])
    client = make_client(get=transport)

    client.list_tree()

    assert transport.calls[0]["headers"] == {"Authorization": "Bearer env-secret"}


def test_explicit_token_overrides_environment(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "env-secret")
    transport = FakeTransport([("/git/trees/", FakeResponse(200, json_data={"tree": []}))])
    client = make_client(token="explicit-secret", get=transport)

    client.list_tree()

    assert transport.calls[0]["headers"] == {"Authorization": "Bearer explicit-secret"}


def test_no_token_sends_no_authorization_header():
    transport = FakeTransport([("/git/trees/", FakeResponse(200, json_data={"tree": []}))])
    client = make_client(get=transport)

    client.list_tree()

    assert transport.calls[0]["headers"] is None


# --- shipped source contains the literal query -------------------------------------


def test_recursive_literal_in_client_source():
    source = Path(gh.__file__).read_text(encoding="utf-8")
    assert "recursive=1" in source
