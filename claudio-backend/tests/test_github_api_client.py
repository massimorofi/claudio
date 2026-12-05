"""Tests for claudio.github_api_client with mocked HTTP (no network)."""

import base64
import sys
from pathlib import Path

import pytest

# Tests live under claudio-backend/tests (exposed at the repo root via the
# ``tests`` symlink); the package under test is the root-level ``src/claudio``.
SRC = Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio import github_api_client as ghc  # noqa: E402


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, content=b""):
        self.status_code = status_code
        self._json = json_data
        self.content = content

    def json(self):
        if self._json is None:
            raise ValueError("no json body")
        return self._json


class FakeGet:
    """Stand-in for requests.get recording calls and returning a canned response."""

    def __init__(self, response):
        self.response = response
        self.calls = []

    def __call__(self, url, params=None, timeout=None, headers=None):
        self.calls.append({"url": url, "params": params, "timeout": timeout})
        return self.response


BASE = "https://api.test.example"
RAW_BASE = "https://raw.test.example"


def test_fetch_tree_returns_parsed_entries():
    entries = [
        {"path": "README.md", "mode": "100644", "type": "blob", "sha": "a" * 40},
        {"path": "src", "mode": "040000", "type": "tree", "sha": "b" * 40},
    ]
    fake = FakeGet(FakeResponse(200, json_data={"sha": "c" * 40, "tree": entries}))
    tree = ghc.fetch_tree("octo", "repo", "trunk", base_url=BASE, get=fake)

    assert tree == entries
    call = fake.calls[0]
    assert call["url"] == f"{BASE}/repos/octo/repo/git/trees/trunk"
    assert call["params"] == {"recursive": "1"}
    assert call["timeout"] == ghc.DEFAULT_TIMEOUT


def test_fetch_tree_sends_configured_timeout():
    fake = FakeGet(FakeResponse(200, json_data={"tree": []}))
    ghc.fetch_tree("o", "r", "ref", base_url=BASE, timeout=7.5, get=fake)
    assert fake.calls[0]["timeout"] == 7.5


def test_fetch_repo_returns_metadata():
    payload = {"full_name": "octo/repo", "default_branch": "develop"}
    fake = FakeGet(FakeResponse(200, json_data=payload))
    result = ghc.fetch_repo("octo", "repo", base_url=BASE, get=fake)

    assert result == payload
    assert fake.calls[0]["url"] == f"{BASE}/repos/octo/repo"


def test_fetch_default_branch_reads_default_branch_field():
    fake = FakeGet(FakeResponse(200, json_data={"default_branch": "release/v2"}))
    branch = ghc.fetch_default_branch("octo", "repo", base_url=BASE, get=fake)

    assert branch == "release/v2"
    assert fake.calls[0]["url"] == f"{BASE}/repos/octo/repo"


def test_fetch_default_branch_missing_field_raises():
    fake = FakeGet(FakeResponse(200, json_data={"name": "repo"}))
    with pytest.raises(ghc.GitHubAPIError, match="default_branch"):
        ghc.fetch_default_branch("octo", "repo", base_url=BASE, get=fake)


def test_fetch_default_branch_empty_field_raises():
    fake = FakeGet(FakeResponse(200, json_data={"default_branch": ""}))
    with pytest.raises(ghc.GitHubAPIError, match="default_branch"):
        ghc.fetch_default_branch("octo", "repo", base_url=BASE, get=fake)


def test_fetch_default_branch_http_error_propagates():
    fake = FakeGet(FakeResponse(404, json_data={"message": "Not Found"}))
    with pytest.raises(ghc.GitHubNotFoundError):
        ghc.fetch_default_branch("octo", "missing", base_url=BASE, get=fake)


def test_fetch_contents_returns_decoded_file_data():
    text = "hello world\n"
    payload = {
        "name": "file.txt",
        "path": "dir/file.txt",
        "sha": "d" * 40,
        "encoding": "base64",
        "content": base64.b64encode(text.encode()).decode(),
    }
    fake = FakeGet(FakeResponse(200, json_data=payload))
    result = ghc.fetch_contents("octo", "repo", "dir/file.txt", base_url=BASE, get=fake)

    assert result["content"] == text
    assert result["raw_content"] == text.encode()
    assert result["path"] == "dir/file.txt"
    call = fake.calls[0]
    assert call["url"] == f"{BASE}/repos/octo/repo/contents/dir/file.txt"


def test_fetch_raw_returns_bytes():
    body = b"\x89PNG raw bytes\x00"
    fake = FakeGet(FakeResponse(200, content=body))
    data = ghc.fetch_raw("octo", "repo", "img/logo.png", ref="v1.0",
                         raw_base_url=RAW_BASE, get=fake)

    assert isinstance(data, bytes)
    assert data == body
    assert fake.calls[0]["url"] == f"{RAW_BASE}/octo/repo/v1.0/img/logo.png"


def test_404_raises_typed_error():
    fake = FakeGet(FakeResponse(404, json_data={"message": "Not Found"}))
    with pytest.raises(ghc.GitHubNotFoundError) as exc_info:
        ghc.fetch_tree("octo", "repo", "missing-ref", base_url=BASE, get=fake)
    assert exc_info.value.status_code == 404

    with pytest.raises(ghc.GitHubNotFoundError):
        ghc.fetch_contents("octo", "repo", "nope.txt", base_url=BASE, get=fake)

    with pytest.raises(ghc.GitHubNotFoundError):
        ghc.fetch_raw("octo", "repo", "nope.txt", raw_base_url=RAW_BASE, get=fake)


def test_other_http_errors_raise_typed_error():
    fake = FakeGet(FakeResponse(500, json_data={"message": "boom"}))
    with pytest.raises(ghc.GitHubHTTPError) as exc_info:
        ghc.fetch_tree("octo", "repo", "main", base_url=BASE, get=fake)
    assert exc_info.value.status_code == 500
    assert not isinstance(exc_info.value, ghc.GitHubNotFoundError)


def test_error_hierarchy():
    assert issubclass(ghc.GitHubNotFoundError, ghc.GitHubHTTPError)
    assert issubclass(ghc.GitHubHTTPError, ghc.GitHubAPIError)
    assert issubclass(ghc.GitHubTimeoutError, ghc.GitHubAPIError)
    assert issubclass(ghc.GitHubConnectionError, ghc.GitHubAPIError)
