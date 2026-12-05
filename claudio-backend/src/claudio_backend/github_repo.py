"""GitHub repository metadata and tree helpers for the backend.

The backend browses remote repositories through the GitHub REST API. A
recursive tree request must never assume a branch name: before calling
``GET /repos/{owner}/{repo}/git/trees/{ref}?recursive=1`` the client first
calls ``GET /repos/{owner}/{repo}`` and reads the ``default_branch`` field
from the JSON body, then builds the tree URL from that value.

If the metadata call fails, or the body carries no non-empty
``default_branch``, a :class:`GitHubRepoError` is raised — there is no
silent fallback to a hardcoded branch.

Auth, timeout and rate-limit handling are explicit:

* ``headers`` carries credentials (e.g. ``Authorization`` / ``X-GitHub-
  API-Version``) and is forwarded unchanged on every request.
* ``timeout`` bounds every request; exceeding it raises
  :class:`GitHubRepoTimeoutError`.
* 403/429 responses that indicate secondary or primary rate limiting raise
  :class:`GitHubRateLimitError` carrying the server's ``Retry-After`` hint.

The HTTP callable is injectable (``get=``) so callers and tests can drive
the client without network access, mirroring the injectable-client pattern
used by ``claudio.workspace``.
"""
from __future__ import annotations

import logging
from typing import Any, Callable, Dict, Optional
from urllib.parse import quote

import httpx

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.github.com"
DEFAULT_TIMEOUT = 30.0

Get = Callable[..., httpx.Response]


class GitHubRepoError(Exception):
    """Base error for repository metadata and tree lookups."""

    def __init__(self, message: str, *, status_code: Optional[int] = None,
                 url: Optional[str] = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.url = url


class GitHubRepoHTTPError(GitHubRepoError):
    """Raised for HTTP error responses (status >= 400)."""


class GitHubRepoNotFoundError(GitHubRepoHTTPError):
    """Raised when the server answers with 404 Not Found."""


class GitHubRepoTimeoutError(GitHubRepoError):
    """Raised when a request exceeds the configured timeout."""


class GitHubRepoConnectionError(GitHubRepoError):
    """Raised when the request fails before a response is received."""


class GitHubRateLimitError(GitHubRepoError):
    """Raised when GitHub rate limits the request (403/429)."""

    def __init__(self, message: str, *, status_code: Optional[int] = None,
                 url: Optional[str] = None,
                 retry_after: Optional[float] = None) -> None:
        super().__init__(message, status_code=status_code, url=url)
        self.retry_after = retry_after


def _request(get: Get, url: str, *, params: Optional[Dict[str, Any]] = None,
             timeout: float, headers: Optional[Dict[str, str]] = None) -> httpx.Response:
    try:
        response = get(url, params=params, timeout=timeout, headers=headers)
    except httpx.TimeoutException as exc:
        raise GitHubRepoTimeoutError(f"request timed out after {timeout}s: {url}", url=url) from exc
    except httpx.HTTPError as exc:
        raise GitHubRepoConnectionError(f"request failed: {url}: {exc}", url=url) from exc

    status = getattr(response, "status_code", None)
    if status in (403, 429):
        remaining = response.headers.get("x-ratelimit-remaining")
        if status == 429 or remaining == "0":
            retry_after = _retry_after_seconds(response)
            raise GitHubRateLimitError(
                f"rate limited by GitHub (HTTP {status}) for {url}"
                + (f"; retry after {retry_after}s" if retry_after else ""),
                status_code=status, url=url, retry_after=retry_after,
            )
    if status == 404:
        raise GitHubRepoNotFoundError(f"not found: {url}", status_code=status, url=url)
    if status is not None and status >= 400:
        raise GitHubRepoHTTPError(f"HTTP {status} for {url}", status_code=status, url=url)
    return response


def _retry_after_seconds(response: httpx.Response) -> Optional[float]:
    raw = response.headers.get("retry-after")
    if raw is None:
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def repo_metadata_url(base_url: str, owner: str, repo: str) -> str:
    """Return the ``GET /repos/{owner}/{repo}`` metadata endpoint URL."""
    return f"{base_url.rstrip('/')}/repos/{owner}/{repo}"


def tree_url(base_url: str, owner: str, repo: str, ref: str) -> str:
    """Return the recursive tree URL for an already-resolved ``ref``."""
    return (f"{base_url.rstrip('/')}/repos/{owner}/{repo}"
            f"/git/trees/{quote(ref, safe='')}")


def fetch_repo_metadata(owner: str, repo: str, *,
                        base_url: str = DEFAULT_BASE_URL,
                        timeout: float = DEFAULT_TIMEOUT,
                        headers: Optional[Dict[str, str]] = None,
                        get: Optional[Get] = None) -> Dict[str, Any]:
    """Return the parsed JSON body of ``GET /repos/{owner}/{repo}``."""
    get = get or _default_get
    url = repo_metadata_url(base_url, owner, repo)
    response = _request(get, url, timeout=timeout, headers=headers)
    try:
        payload = response.json()
    except ValueError as exc:
        raise GitHubRepoError(f"invalid JSON from {url}", url=url) from exc
    if not isinstance(payload, dict):
        raise GitHubRepoError(f"unexpected repository metadata for {url}", url=url)
    return payload


def resolve_default_branch(owner: str, repo: str, *,
                           base_url: str = DEFAULT_BASE_URL,
                           timeout: float = DEFAULT_TIMEOUT,
                           headers: Optional[Dict[str, str]] = None,
                           get: Optional[Get] = None) -> str:
    """Return the repository's ``default_branch`` from its metadata.

    Calls ``GET /repos/{owner}/{repo}`` and reads the ``default_branch``
    field from the JSON body. Raises :class:`GitHubRepoError` when the
    field is missing or empty instead of assuming a branch name.
    """
    url = repo_metadata_url(base_url, owner, repo)
    payload = fetch_repo_metadata(owner, repo, base_url=base_url, timeout=timeout,
                                  headers=headers, get=get)
    branch = payload.get("default_branch")
    if not isinstance(branch, str) or not branch:
        raise GitHubRepoError(
            f"repository metadata for {owner}/{repo} does not include a "
            f"non-empty default_branch: {url}",
            url=url,
        )
    return branch


def fetch_recursive_tree(owner: str, repo: str, ref: Optional[str] = None, *,
                         base_url: str = DEFAULT_BASE_URL,
                         timeout: float = DEFAULT_TIMEOUT,
                         headers: Optional[Dict[str, str]] = None,
                         get: Optional[Get] = None) -> list:
    """Return the recursive tree entries for ``ref`` (or the default branch).

    When ``ref`` is ``None`` the branch is discovered via
    :func:`resolve_default_branch` (``GET /repos/{owner}/{repo}``), never
    assumed, and the tree is fetched from
    ``GET /repos/{owner}/{repo}/git/trees/{default_branch}?recursive=1``.
    """
    get = get or _default_get
    if ref is None:
        ref = resolve_default_branch(owner, repo, base_url=base_url,
                                     timeout=timeout, headers=headers, get=get)
        logger.debug("resolved default_branch for %s/%s: %s", owner, repo, ref)
    url = tree_url(base_url, owner, repo, ref)
    response = _request(get, url, params={"recursive": "1"}, timeout=timeout, headers=headers)
    try:
        payload = response.json()
    except ValueError as exc:
        raise GitHubRepoError(f"invalid JSON from {url}", url=url) from exc
    tree = payload.get("tree") if isinstance(payload, dict) else None
    if tree is None:
        raise GitHubRepoError(f"malformed tree response for {url}", url=url)
    return tree


def _default_get(url: str, **kwargs: Any) -> httpx.Response:
    with httpx.Client() as client:
        return client.get(url, **kwargs)
