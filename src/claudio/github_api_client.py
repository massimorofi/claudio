"""Minimal GitHub REST API client.

Provides helpers to fetch:

* repository metadata via ``GET /repos/{owner}/{repo}`` (used to discover the
  ``default_branch`` before requesting a tree)
* a recursive git tree via ``GET /repos/{owner}/{repo}/git/trees/{ref}?recursive=1``
* file contents via ``GET /repos/{owner}/{repo}/contents/{path}``
* raw file bytes via ``raw.githubusercontent.com``

The API base URL and the raw host are configurable so tests can point the
client at a mock server, and every request honours an explicit timeout.
HTTP failures are raised as typed exceptions derived from :class:`GitHubAPIError`.
"""

from __future__ import annotations

import base64
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import quote

import requests

DEFAULT_BASE_URL = "https://api.github.com"
DEFAULT_RAW_BASE_URL = "https://raw.githubusercontent.com"
DEFAULT_TIMEOUT = 30.0

Get = Callable[..., requests.Response]


class GitHubAPIError(Exception):
    """Base class for every error raised by this module."""

    def __init__(self, message: str, *, status_code: Optional[int] = None,
                 url: Optional[str] = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.url = url


class GitHubHTTPError(GitHubAPIError):
    """Raised for HTTP error responses (status >= 400)."""


class GitHubNotFoundError(GitHubHTTPError):
    """Raised when the server answers with 404 Not Found."""


class GitHubTimeoutError(GitHubAPIError):
    """Raised when a request exceeds the configured timeout."""


class GitHubConnectionError(GitHubAPIError):
    """Raised when the request fails before a response is received."""


def _request(get: Get, url: str, *, params: Optional[Dict[str, Any]] = None,
             timeout: float, headers: Optional[Dict[str, str]] = None) -> requests.Response:
    try:
        response = get(url, params=params, timeout=timeout, headers=headers)
    except requests.exceptions.Timeout as exc:
        raise GitHubTimeoutError(f"request timed out after {timeout}s: {url}", url=url) from exc
    except requests.exceptions.RequestException as exc:
        raise GitHubConnectionError(f"request failed: {url}: {exc}", url=url) from exc

    status = getattr(response, "status_code", None)
    if status == 404:
        raise GitHubNotFoundError(f"not found: {url}", status_code=status, url=url)
    if status is not None and status >= 400:
        raise GitHubHTTPError(f"HTTP {status} for {url}", status_code=status, url=url)
    return response


def fetch_repo(owner: str, repo: str, *,
               base_url: str = DEFAULT_BASE_URL,
               timeout: float = DEFAULT_TIMEOUT,
               headers: Optional[Dict[str, str]] = None,
               get: Optional[Get] = None) -> Dict[str, Any]:
    """Return the repository metadata object for ``owner``/``repo``.

    Calls ``GET {base_url}/repos/{owner}/{repo}`` and returns the parsed
    JSON body, which includes the ``default_branch`` field.
    """
    get = get or requests.get
    url = f"{base_url.rstrip('/')}/repos/{owner}/{repo}"
    response = _request(get, url, timeout=timeout, headers=headers)
    payload = response.json()
    if not isinstance(payload, dict):
        raise GitHubAPIError(f"unexpected repository metadata for {url}", url=url)
    return payload


def fetch_default_branch(owner: str, repo: str, *,
                         base_url: str = DEFAULT_BASE_URL,
                         timeout: float = DEFAULT_TIMEOUT,
                         headers: Optional[Dict[str, str]] = None,
                         get: Optional[Get] = None) -> str:
    """Return the repository's ``default_branch``.

    Calls :func:`fetch_repo` (``GET {base_url}/repos/{owner}/{repo}``) and
    reads the ``default_branch`` field from the response. Raises
    :class:`GitHubAPIError` when the field is missing or empty instead of
    silently assuming a branch name.
    """
    url = f"{base_url.rstrip('/')}/repos/{owner}/{repo}"
    payload = fetch_repo(owner, repo, base_url=base_url, timeout=timeout,
                         headers=headers, get=get)
    branch = payload.get("default_branch")
    if not isinstance(branch, str) or not branch:
        raise GitHubAPIError(
            f"repository metadata for {owner}/{repo} does not include a "
            f"non-empty default_branch: {url}",
            url=url,
        )
    return branch


def fetch_tree(owner: str, repo: str, ref: str, *,
               base_url: str = DEFAULT_BASE_URL,
               timeout: float = DEFAULT_TIMEOUT,
               headers: Optional[Dict[str, str]] = None,
               get: Optional[Get] = None) -> List[Dict[str, Any]]:
    """Return the recursive list of tree entries for ``ref``.

    Calls ``GET {base_url}/repos/{owner}/{repo}/git/trees/{ref}?recursive=1``
    and returns the parsed ``tree`` array from the response body.
    """
    get = get or requests.get
    url = f"{base_url.rstrip('/')}/repos/{owner}/{repo}/git/trees/{quote(ref, safe='')}"
    response = _request(get, url, params={"recursive": "1"}, timeout=timeout, headers=headers)
    payload = response.json()
    tree = payload.get("tree") if isinstance(payload, dict) else None
    if tree is None:
        raise GitHubAPIError(f"malformed tree response for {url}", url=url)
    return tree


def fetch_contents(owner: str, repo: str, path: str, *,
                   ref: Optional[str] = None,
                   base_url: str = DEFAULT_BASE_URL,
                   timeout: float = DEFAULT_TIMEOUT,
                   headers: Optional[Dict[str, str]] = None,
                   get: Optional[Get] = None) -> Dict[str, Any]:
    """Fetch file metadata and decoded contents for ``path``.

    Calls ``GET {base_url}/repos/{owner}/{repo}/contents/{path}`` and returns
    a dict with the entry metadata plus ``content`` (decoded text) and
    ``raw_content`` (decoded bytes).
    """
    get = get or requests.get
    url = f"{base_url.rstrip('/')}/repos/{owner}/{repo}/contents/{quote(path, safe='/')}"
    params = {"ref": ref} if ref else None
    response = _request(get, url, params=params, timeout=timeout, headers=headers)
    payload = response.json()
    if not isinstance(payload, dict):
        raise GitHubAPIError(f"unexpected contents response for {url}", url=url)

    encoded = payload.get("content", "")
    try:
        raw = base64.b64decode(encoded) if encoded else b""
    except (ValueError, TypeError) as exc:
        raise GitHubAPIError(f"could not decode contents for {path}: {exc}", url=url) from exc

    result = dict(payload)
    result["raw_content"] = raw
    result["content"] = raw.decode("utf-8", errors="replace")
    return result


def fetch_raw(owner: str, repo: str, path: str, *,
              ref: str = "HEAD",
              raw_base_url: str = DEFAULT_RAW_BASE_URL,
              timeout: float = DEFAULT_TIMEOUT,
              headers: Optional[Dict[str, str]] = None,
              get: Optional[Get] = None) -> bytes:
    """Fetch raw file bytes from ``raw.githubusercontent.com``.

    Calls ``GET {raw_base_url}/{owner}/{repo}/{ref}/{path}`` and returns the
    response body as bytes.
    """
    get = get or requests.get
    url = (f"{raw_base_url.rstrip('/')}/{owner}/{repo}/{quote(ref, safe='')}"
           f"/{quote(path, safe='/')}")
    response = _request(get, url, timeout=timeout, headers=headers)
    return response.content
