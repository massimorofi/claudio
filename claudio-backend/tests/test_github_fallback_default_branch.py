"""Default-branch resolution in the GitHub API fallback (no network).

The GitHub API fallback must never assume a branch name for the recursive
tree listing: it first queries ``GET /repos/{owner}/{repo}``, reads
``default_branch`` from the response and only then issues
``GET /repos/{owner}/{repo}/git/trees/{branch}?recursive=1``.

These tests stub the metadata endpoint with ``master`` and with a custom
name (``trunk``) and assert the tree request is issued against exactly the
branch reported by the stub — for both fallback entry points:
``claudio.github_api_client.GitHubInspectionClient`` (the exploration
remote fallback) and ``claudio_backend.github_repo.fetch_recursive_tree``.
"""

import sys
from pathlib import Path
from urllib.parse import urlencode

import pytest

# Tests live under claudio-backend/tests (exposed at the repo root via the
# ``tests`` symlink); the exploration fallback under test is the root-level
# ``src/claudio`` package.
SRC = Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio import github_api_client as gh  # noqa: E402
from claudio_backend import github_repo  # noqa: E402

BASE = "https://api.test.example"
RAW_BASE = "https://raw.test.example"
OWNER = "octo"
REPO = "demo"

TREE_ENTRIES = [
    {"path": "README.md", "mode": "100644", "type": "blob", "sha": "a" * 40, "size": 9},
    {"path": "src", "mode": "040000", "type": "tree", "sha": "b" * 40},
]


class FakeResponse:
    def __init__(self, status_code=200, json_data=None):
        self.status_code = status_code
        self._json = json_data
        self.headers = {}

    def json(self):
        if self._json is None:
            raise ValueError("no json body")
        return self._json


class StubGitHubHTTP:
    """Stand-in for the HTTP ``get`` callable: routes by full URL, records.

    Every issued request is recorded as the full URL including the query
    string (e.g. ``.../git/trees/master?recursive=1``), whether the caller
    embedded the query in the URL or passed it as ``params``. Unknown URLs
    answer 404, so a request for any other branch fails loudly.
    """

    def __init__(self, branch):
        self.routes = {
            f"{BASE}/repos/{OWNER}/{REPO}": FakeResponse(
                200, json_data={"name": REPO, "default_branch": branch}
            ),
            f"{BASE}/repos/{OWNER}/{REPO}/git/trees/{branch}?recursive=1":
                FakeResponse(200, json_data={"sha": "c" * 40, "tree": TREE_ENTRIES}),
        }
        self.requests = []

    def __call__(self, url, params=None, timeout=None, headers=None):
        full_url = f"{url}?{urlencode(params)}" if params else url
        self.requests.append(full_url)
        return self.routes.get(
            full_url, FakeResponse(404, json_data={"message": "Not Found"})
        )

    @property
    def tree_requests(self):
        return [url for url in self.requests if "/git/trees/" in url]


def inspection_client(stub):
    """Fallback client with no configured ref: the default branch must be
    discovered from the repository metadata, never assumed."""
    return gh.GitHubInspectionClient(OWNER, REPO, None, base_url=BASE,
                                     raw_base_url=RAW_BASE, get=stub)


# --- claudio.github_api_client (exploration remote fallback) ---------------------


def test_inspection_client_uses_default_branch_master():
    stub = StubGitHubHTTP("master")

    tree = inspection_client(stub).list_tree()

    assert tree == TREE_ENTRIES
    assert stub.requests == [
        f"{BASE}/repos/{OWNER}/{REPO}",
        f"{BASE}/repos/{OWNER}/{REPO}/git/trees/master?recursive=1",
    ]


def test_inspection_client_uses_custom_default_branch_trunk():
    stub = StubGitHubHTTP("trunk")

    tree = inspection_client(stub).list_tree()

    assert tree == TREE_ENTRIES
    assert stub.requests == [
        f"{BASE}/repos/{OWNER}/{REPO}",
        f"{BASE}/repos/{OWNER}/{REPO}/git/trees/trunk?recursive=1",
    ]


# --- claudio_backend.github_repo (backend fallback helper) ------------------------


def test_backend_fallback_uses_default_branch_master():
    stub = StubGitHubHTTP("master")

    tree = github_repo.fetch_recursive_tree(OWNER, REPO, base_url=BASE, get=stub)

    assert tree == TREE_ENTRIES
    assert stub.requests == [
        f"{BASE}/repos/{OWNER}/{REPO}",
        f"{BASE}/repos/{OWNER}/{REPO}/git/trees/master?recursive=1",
    ]


def test_backend_fallback_uses_custom_default_branch_trunk():
    stub = StubGitHubHTTP("trunk")

    tree = github_repo.fetch_recursive_tree(OWNER, REPO, base_url=BASE, get=stub)

    assert tree == TREE_ENTRIES
    assert stub.requests == [
        f"{BASE}/repos/{OWNER}/{REPO}",
        f"{BASE}/repos/{OWNER}/{REPO}/git/trees/trunk?recursive=1",
    ]


# --- the metadata endpoint is always queried first ---------------------------------


@pytest.mark.parametrize("branch", ["master", "trunk"])
def test_metadata_endpoint_precedes_tree_request(branch):
    stub = StubGitHubHTTP(branch)

    inspection_client(stub).list_tree()

    assert stub.requests[0] == f"{BASE}/repos/{OWNER}/{REPO}"
    assert stub.tree_requests == [
        f"{BASE}/repos/{OWNER}/{REPO}/git/trees/{branch}?recursive=1"
    ]
