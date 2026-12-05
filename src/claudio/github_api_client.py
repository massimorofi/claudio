"""Minimal GitHub REST API client.

Provides helpers to fetch:

* a recursive git tree via ``GET /repos/{owner}/{repo}/git/trees/{ref}?recursive=1``
* file contents via ``GET /repos/{owner}/{repo}/contents/{path}``
* raw file bytes via ``raw.githubusercontent.com``

The API base URL and the raw host are configurable so tests can point the
client at a mock server, and every request honours an explicit timeout.
HTTP failures are raised as typed exceptions derived from :class:`GitHubAPIError`.

Every fetch helper accepts an optional ``cache`` — a
:class:`claudio.snapshot_cache.SnapshotCache` bound to the same
``(owner, repo, ref)`` — and routes the call through it: identical requests
for the same repo/ref are served from the local snapshot while the entry is
fresh (zero HTTP requests) and refetched exactly once when missing or
expired. Any cache failure (read error, materialization error, invalid
path, unsupported cache object) degrades gracefully to a direct API call,
so inspection keeps working even when the snapshot is unusable.
"""

from __future__ import annotations

import base64
import json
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


def _cache_matches(cache: Any, owner: str, repo: str, ref: Optional[str]) -> bool:
    """True when ``cache`` is bound to exactly this ``(owner, repo, ref)``."""
    return (getattr(cache, "owner", None) == owner
            and getattr(cache, "repo", None) == repo
            and getattr(cache, "ref", None) == ref)


def _cached_contents_payload(cache: Any, path: str) -> Dict[str, Any]:
    """Serve the raw contents-endpoint payload for ``path`` through ``cache``.

    Uses the snapshot cache's lookup/materialization machinery (TTL index,
    read-only mirror) under a dedicated ``contents-file:`` key so repeated
    calls for the same endpoint+path issue exactly one HTTP request while
    the snapshot entry is fresh.
    """
    from . import snapshot_cache as sc  # lazy: snapshot_cache imports this module

    rel = sc._validate_rel_path(path)
    key = f"contents-file:{rel}"
    document = f"{sc.CONTENTS_DIR}/_files/{rel}.json"

    def fetch() -> bytes:
        url = (f"{cache.base_url.rstrip('/')}/repos/{cache.owner}/{cache.repo}"
               f"/contents/{quote(rel, safe='/')}")
        response = _request(cache.transport, url, params={"ref": cache.ref},
                            timeout=cache.timeout, headers=cache.headers)
        payload = response.json()
        if not isinstance(payload, dict):
            raise GitHubAPIError(f"unexpected contents response for {url}", url=url)
        return json.dumps(payload, sort_keys=True).encode("utf-8")

    payload, _entry = cache._lookup(key, document, sc.ENDPOINT_CONTENTS, fetch)
    result = json.loads(payload)
    if not isinstance(result, dict):
        raise GitHubAPIError(f"malformed cached contents document for {path}")
    return result


def _decoded_contents(payload: Dict[str, Any], path: str, url: str) -> Dict[str, Any]:
    """Attach decoded ``content``/``raw_content`` to a contents payload."""
    encoded = payload.get("content", "")
    try:
        raw = base64.b64decode(encoded) if encoded else b""
    except (ValueError, TypeError) as exc:
        raise GitHubAPIError(f"could not decode contents for {path}: {exc}", url=url) from exc

    result = dict(payload)
    result["raw_content"] = raw
    result["content"] = raw.decode("utf-8", errors="replace")
    return result


def fetch_tree(owner: str, repo: str, ref: str, *,
               base_url: str = DEFAULT_BASE_URL,
               timeout: float = DEFAULT_TIMEOUT,
               headers: Optional[Dict[str, str]] = None,
               get: Optional[Get] = None,
               cache: Optional[Any] = None) -> List[Dict[str, Any]]:
    """Return the recursive list of tree entries for ``ref``.

    Calls ``GET {base_url}/repos/{owner}/{repo}/git/trees/{ref}?recursive=1``
    and returns the parsed ``tree`` array from the response body. When
    ``cache`` is a snapshot cache bound to the same ``(owner, repo, ref)``,
    the call is routed through it; any cache failure falls back to the
    direct API call.
    """
    if cache is not None and _cache_matches(cache, owner, repo, ref):
        try:
            return cache.get_tree()
        except Exception:
            pass  # cache failure: degrade to a direct API call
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
                   get: Optional[Get] = None,
                   cache: Optional[Any] = None) -> Dict[str, Any]:
    """Fetch file metadata and decoded contents for ``path``.

    Calls ``GET {base_url}/repos/{owner}/{repo}/contents/{path}`` and returns
    a dict with the entry metadata plus ``content`` (decoded text) and
    ``raw_content`` (decoded bytes). When ``cache`` is a snapshot cache bound
    to the same ``(owner, repo, ref)`` (an explicit ``ref`` is required), the
    call is routed through it; any cache failure falls back to the direct
    API call.
    """
    if (cache is not None and ref is not None
            and _cache_matches(cache, owner, repo, ref)):
        try:
            return _decoded_contents(_cached_contents_payload(cache, path),
                                     path, f"snapshot-cache:{cache.snapshot_dir}")
        except Exception:
            pass  # cache failure: degrade to a direct API call
    get = get or requests.get
    url = f"{base_url.rstrip('/')}/repos/{owner}/{repo}/contents/{quote(path, safe='/')}"
    params = {"ref": ref} if ref else None
    response = _request(get, url, params=params, timeout=timeout, headers=headers)
    payload = response.json()
    if not isinstance(payload, dict):
        raise GitHubAPIError(f"unexpected contents response for {url}", url=url)
    return _decoded_contents(payload, path, url)


def fetch_raw(owner: str, repo: str, path: str, *,
              ref: str = "HEAD",
              raw_base_url: str = DEFAULT_RAW_BASE_URL,
              timeout: float = DEFAULT_TIMEOUT,
              headers: Optional[Dict[str, str]] = None,
              get: Optional[Get] = None,
              cache: Optional[Any] = None) -> bytes:
    """Fetch raw file bytes from ``raw.githubusercontent.com``.

    Calls ``GET {raw_base_url}/{owner}/{repo}/{ref}/{path}`` and returns the
    response body as bytes. When ``cache`` is a snapshot cache bound to the
    same ``(owner, repo, ref)``, the call is routed through it; any cache
    failure falls back to the direct API call.
    """
    if cache is not None and _cache_matches(cache, owner, repo, ref):
        try:
            return cache.get_file(path)
        except Exception:
            pass  # cache failure: degrade to a direct API call
    get = get or requests.get
    url = (f"{raw_base_url.rstrip('/')}/{owner}/{repo}/{quote(ref, safe='')}"
           f"/{quote(path, safe='/')}")
    response = _request(get, url, timeout=timeout, headers=headers)
    return response.content
