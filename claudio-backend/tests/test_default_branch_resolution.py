"""Default-branch resolution for claudio_backend.github_repo (no network).

The GitHub HTTP layer is stubbed: ``GET /repos/{owner}/{repo}`` answers with
a ``default_branch`` (``master`` or a custom name such as ``trunk``) and the
recursive tree request must be issued against that resolved branch —
``/git/trees/master?recursive=1`` / ``/git/trees/trunk?recursive=1`` — never
against a hardcoded ``main``.

Documented failure behavior (see the module docstring): when the metadata
request fails, a :class:`GitHubRepoError` is raised and no tree request is
issued — there is no silent fallback to a hardcoded branch.
"""

from urllib.parse import urlencode

import pytest

from claudio_backend import github_repo


BASE = "https://api.test.example"
OWNER = "octo"
REPO = "demo"

# Branch name the legacy implementation used to hardcode; the resolved
# default branch must always win over it.
LEGACY_BRANCH = "main"

MOCK_TREE = [
    {"path": "README.md", "mode": "100644", "type": "blob", "sha": "a" * 40},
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
    """Stand-in for the HTTP ``get`` callable: routes by URL, records requests.

    Every issued request is recorded as the full URL including the query
    string (e.g. ``.../git/trees/master?recursive=1``). A route value that
    is an Exception is raised instead of returned.
    """

    def __init__(self, routes):
        self.routes = routes
        self.requests = []

    def __call__(self, url, params=None, timeout=None, headers=None):
        full_url = f"{url}?{urlencode(params)}" if params else url
        self.requests.append(full_url)
        target = self.routes.get(url)
        if isinstance(target, Exception):
            raise target
        if target is None:
            return FakeResponse(404, json_data={"message": "Not Found"})
        return target

    @property
    def tree_requests(self):
        return [url for url in self.requests if "/git/trees/" in url]


def stub_for_default_branch(branch):
    """Stub where repo metadata reports ``branch`` as the default branch."""
    return StubGitHubHTTP({
        f"{BASE}/repos/{OWNER}/{REPO}": FakeResponse(
            200, json_data={"name": REPO, "default_branch": branch}
        ),
        f"{BASE}/repos/{OWNER}/{REPO}/git/trees/{branch}": FakeResponse(
            200, json_data={"sha": "c" * 40, "tree": MOCK_TREE}
        ),
    })


def test_default_branch_master_drives_recursive_tree_request():
    stub = stub_for_default_branch("master")

    tree = github_repo.fetch_recursive_tree(OWNER, REPO, base_url=BASE, get=stub)

    assert tree == MOCK_TREE
    assert stub.requests == [
        f"{BASE}/repos/{OWNER}/{REPO}",
        f"{BASE}/repos/{OWNER}/{REPO}/git/trees/master?recursive=1",
    ]


def test_default_branch_custom_name_drives_recursive_tree_request():
    stub = stub_for_default_branch("trunk")

    tree = github_repo.fetch_recursive_tree(OWNER, REPO, base_url=BASE, get=stub)

    assert tree == MOCK_TREE
    assert stub.requests == [
        f"{BASE}/repos/{OWNER}/{REPO}",
        f"{BASE}/repos/{OWNER}/{REPO}/git/trees/trunk?recursive=1",
    ]


def test_default_branch_resolution_never_requests_main():
    for branch in ("master", "trunk"):
        stub = stub_for_default_branch(branch)
        github_repo.fetch_recursive_tree(OWNER, REPO, base_url=BASE, get=stub)

        assert stub.tree_requests == [
            f"{BASE}/repos/{OWNER}/{REPO}/git/trees/{branch}?recursive=1"
        ]
        assert not any(f"/git/trees/{LEGACY_BRANCH}" in url
                       for url in stub.requests)


def test_default_branch_metadata_failure_raises_without_main_fallback():
    # Documented behavior: a failed metadata request raises GitHubRepoError;
    # there is no silent fallback to a hardcoded branch such as "main".
    stub = StubGitHubHTTP({
        f"{BASE}/repos/{OWNER}/{REPO}": FakeResponse(
            500, json_data={"message": "server error"}
        ),
    })

    with pytest.raises(github_repo.GitHubRepoError) as exc_info:
        github_repo.fetch_recursive_tree(OWNER, REPO, base_url=BASE, get=stub)

    assert exc_info.value.status_code == 500
    assert stub.requests == [f"{BASE}/repos/{OWNER}/{REPO}"]
    assert stub.tree_requests == []
