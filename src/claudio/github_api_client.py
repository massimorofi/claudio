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

:class:`GitHubInspectionClient` bundles the three strategies above for one
repository, adding an optional token from the config/env mechanism, a
default-branch fallback for ``ref`` and an in-memory tree cache.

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
import os
import random
import time
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import quote

import requests

DEFAULT_BASE_URL = "https://api.github.com"
DEFAULT_RAW_BASE_URL = "https://raw.githubusercontent.com"
DEFAULT_TIMEOUT = 30.0

#: Environment variables consulted (in order) when no explicit token is given.
TOKEN_ENV_VARS = ("GITHUB_TOKEN", "GH_TOKEN")

# --- retry / backoff configuration ---------------------------------------------

#: Total attempts (first try included) before giving up on a rate-limited call.
DEFAULT_MAX_ATTEMPTS = 4
#: Base of the exponential backoff, in seconds.
DEFAULT_BACKOFF_BASE = 1.0
#: Upper bound on the computed backoff, in seconds.
DEFAULT_BACKOFF_MAX = 60.0
#: Fraction of the exponential delay added as random jitter (0.0 - 1.0).
DEFAULT_JITTER_RATIO = 0.25
#: HTTP statuses that may be retried (403 only when it signals rate limiting).
RETRYABLE_STATUSES = frozenset({403, 429})
#: Environment variable consulted for the default ``max_attempts`` setting.
MAX_ATTEMPTS_ENV_VAR = "CLAUDIO_GITHUB_MAX_ATTEMPTS"

# --- per-workflow call budget configuration --------------------------------------

#: Remote calls allowed per workflow before the budget is exhausted.
DEFAULT_CALL_BUDGET = 1000
#: Environment variable consulted for the default budget size.
CALL_BUDGET_ENV_VAR = "CLAUDIO_GITHUB_CALL_BUDGET"
#: Environment variable consulted for the current workflow identifier.
WORKFLOW_ID_ENV_VAR = "CLAUDIO_WORKFLOW_ID"
#: Workflow identifier used when none is configured.
DEFAULT_WORKFLOW_ID = "default"

Get = Callable[..., requests.Response]


@dataclass(frozen=True)
class RetryPolicy:
    """How :func:`_request` retries rate-limited (403/429) responses.

    ``max_attempts`` caps the total number of tries (first request included).
    Between tries the client sleeps for an exponential backoff with jitter,
    unless the response carries a ``Retry-After`` or ``X-RateLimit-Reset``
    hint, which is honoured verbatim. ``sleep``/``rng``/``now`` are injectable
    so tests can drive timing deterministically without real waiting.
    """

    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    base_delay: float = DEFAULT_BACKOFF_BASE
    max_delay: float = DEFAULT_BACKOFF_MAX
    jitter_ratio: float = DEFAULT_JITTER_RATIO
    sleep: Callable[[float], None] = field(default=time.sleep)
    rng: Callable[[], float] = field(default=random.random)
    now: Callable[[], float] = field(default=time.time)


def resolve_max_attempts(explicit: Optional[int] = None) -> int:
    """Return the effective ``max_attempts`` (>= 1).

    Precedence: an explicit value, then ``CLAUDIO_GITHUB_MAX_ATTEMPTS`` in the
    environment, then :data:`DEFAULT_MAX_ATTEMPTS`. Non-integer or ``< 1``
    environment values are ignored in favour of the default.
    """
    if explicit is not None:
        try:
            value = int(explicit)
        except (TypeError, ValueError):
            value = DEFAULT_MAX_ATTEMPTS
        return value if value >= 1 else DEFAULT_MAX_ATTEMPTS
    raw = os.environ.get(MAX_ATTEMPTS_ENV_VAR)
    if raw:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_MAX_ATTEMPTS
        if value >= 1:
            return value
    return DEFAULT_MAX_ATTEMPTS


def default_retry_policy(**overrides: Any) -> RetryPolicy:
    """Build a :class:`RetryPolicy` whose ``max_attempts`` honours the env."""
    overrides.setdefault("max_attempts", resolve_max_attempts())
    return RetryPolicy(**overrides)


def resolve_workflow_id(workflow_id: Optional[str] = None) -> str:
    """Return the effective workflow identifier.

    Precedence: an explicit value, then ``CLAUDIO_WORKFLOW_ID`` in the
    environment, then :data:`DEFAULT_WORKFLOW_ID`.
    """
    if workflow_id:
        return str(workflow_id)
    raw = os.environ.get(WORKFLOW_ID_ENV_VAR)
    if raw and raw.strip():
        return raw.strip()
    return DEFAULT_WORKFLOW_ID


def resolve_call_budget_limit(explicit: Optional[int] = None) -> int:
    """Return the effective call-budget size (>= 0).

    Precedence: an explicit value, then ``CLAUDIO_GITHUB_CALL_BUDGET`` in the
    environment, then :data:`DEFAULT_CALL_BUDGET`. Non-integer or negative
    values are ignored in favour of the default.
    """
    if explicit is not None:
        try:
            value = int(explicit)
        except (TypeError, ValueError):
            return DEFAULT_CALL_BUDGET
        return value if value >= 0 else DEFAULT_CALL_BUDGET
    raw = os.environ.get(CALL_BUDGET_ENV_VAR)
    if raw:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return DEFAULT_CALL_BUDGET
        if value >= 0:
            return value
    return DEFAULT_CALL_BUDGET


@dataclass
class CallBudget:
    """Per-workflow allowance of remote calls issued by the client.

    Every HTTP request issued through :func:`_request` consumes one unit
    (retries included). When the budget is exhausted :meth:`consume` raises
    :class:`GitHubCallBudgetExhaustedError` and no request is made.
    Budgets are scoped by ``workflow_id``: two workflows never share units.
    """

    workflow_id: str = DEFAULT_WORKFLOW_ID
    limit: int = DEFAULT_CALL_BUDGET
    used: int = 0

    @property
    def remaining(self) -> int:
        """Units still available (never negative)."""
        return max(0, self.limit - self.used)

    def consume(self, *, url: Optional[str] = None,
                path: Optional[str] = None) -> None:
        """Charge one remote call; raise when the budget is exhausted."""
        if self.used >= self.limit:
            raise GitHubCallBudgetExhaustedError(
                f"call budget exhausted for workflow {self.workflow_id!r}: "
                f"{self.used}/{self.limit} calls used ({url})",
                workflow_id=self.workflow_id, limit=self.limit,
                used=self.used, url=url, path=path)
        self.used += 1


_call_budgets: Dict[str, CallBudget] = {}


def get_call_budget(workflow_id: Optional[str] = None, *,
                    limit: Optional[int] = None) -> CallBudget:
    """Return (creating on first use) the budget for one workflow.

    The workflow is resolved by :func:`resolve_workflow_id`; the size by
    :func:`resolve_call_budget_limit` on first creation. Repeat calls for
    the same workflow return the same counter, so the budget accumulates
    across every client of that workflow but stays isolated from other
    workflows.
    """
    wid = resolve_workflow_id(workflow_id)
    budget = _call_budgets.get(wid)
    if budget is None:
        budget = CallBudget(workflow_id=wid,
                            limit=resolve_call_budget_limit(limit))
        _call_budgets[wid] = budget
    return budget


def reset_call_budgets(workflow_id: Optional[str] = None) -> None:
    """Drop one workflow's budget (or every budget when no id is given)."""
    if workflow_id is None:
        _call_budgets.clear()
    else:
        _call_budgets.pop(resolve_workflow_id(workflow_id), None)


def resolve_token(token: Optional[str] = None) -> Optional[str]:
    """Return the API token to use, honouring the config/env mechanism.

    An explicit ``token`` always wins; otherwise the first non-empty value of
    ``GITHUB_TOKEN`` / ``GH_TOKEN`` in the environment is used.
    """
    if token:
        return token
    for var in TOKEN_ENV_VARS:
        value = os.environ.get(var)
        if value:
            return value
    return None


class GitHubAPIError(Exception):
    """Base class for every error raised by this module."""

    def __init__(self, message: str, *, status_code: Optional[int] = None,
                 url: Optional[str] = None, path: Optional[str] = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.url = url
        self.path = path


class GitHubHTTPError(GitHubAPIError):
    """Raised for HTTP error responses (status >= 400)."""


class GitHubNotFoundError(GitHubHTTPError):
    """Raised when the server answers with 404 Not Found."""


class GitHubRateLimitError(GitHubHTTPError):
    """Raised when a rate-limited (403/429) response outlives the retry budget."""


class GitHubTimeoutError(GitHubAPIError):
    """Raised when a request exceeds the configured timeout."""


class GitHubConnectionError(GitHubAPIError):
    """Raised when the request fails before a response is received."""


class GitHubCallBudgetExhaustedError(GitHubAPIError):
    """Raised when a workflow's remote call budget is exhausted.

    The rejected call never reaches the network: the client raises this
    distinct signal *before* issuing the HTTP request.
    """

    def __init__(self, message: str, *, workflow_id: Optional[str] = None,
                 limit: Optional[int] = None, used: Optional[int] = None,
                 status_code: Optional[int] = None,
                 url: Optional[str] = None, path: Optional[str] = None) -> None:
        super().__init__(message, status_code=status_code, url=url, path=path)
        self.workflow_id = workflow_id
        self.limit = limit
        self.used = used


def _header(response: Any, name: str) -> Optional[str]:
    """Case-insensitive header lookup that tolerates responses without headers."""
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    getter = getattr(headers, "get", None)
    if getter is not None:
        value = getter(name)
        if value is not None:
            return value
    try:
        items = headers.items()
    except AttributeError:
        return None
    target = name.lower()
    for key, value in items:
        if str(key).lower() == target:
            return value
    return None


def _is_rate_limited(status: Optional[int], response: Any) -> bool:
    """True when the response signals primary/secondary rate limiting.

    A 429 is always rate limiting. A 403 counts only when it carries a
    ``Retry-After`` hint or an exhausted ``X-RateLimit-Remaining`` quota;
    a plain forbidden 403 (no such headers) is not rate limiting.
    """
    if status == 429:
        return True
    if status == 403:
        if _header(response, "Retry-After") is not None:
            return True
        remaining = _header(response, "X-RateLimit-Remaining")
        if remaining is not None and str(remaining).strip() == "0":
            return True
    return False


def _is_retryable(status: Optional[int], response: Any) -> bool:
    """Whether a response status should trigger a retry."""
    return status in RETRYABLE_STATUSES and _is_rate_limited(status, response)


def _parse_retry_after(response: Any, now: float) -> Optional[float]:
    """Seconds to wait per a ``Retry-After`` header (delta-seconds or HTTP-date)."""
    raw = _header(response, "Retry-After")
    if raw is None:
        return None
    raw = str(raw).strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0.0, dt.timestamp() - now)


def _parse_ratelimit_reset(response: Any, now: float) -> Optional[float]:
    """Seconds to wait per an ``X-RateLimit-Reset`` epoch header."""
    raw = _header(response, "X-RateLimit-Reset")
    if raw is None:
        return None
    try:
        reset = float(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return max(0.0, reset - now)


def _compute_delay(response: Any, attempt: int, policy: RetryPolicy) -> float:
    """Delay before the next try: server hint first, else exponential + jitter."""
    now = policy.now()
    retry_after = _parse_retry_after(response, now)
    if retry_after is not None:
        return retry_after
    reset = _parse_ratelimit_reset(response, now)
    if reset is not None:
        return reset
    exponential = min(policy.max_delay, policy.base_delay * (2 ** (attempt - 1)))
    jitter = policy.rng() * policy.jitter_ratio * exponential
    return exponential + jitter


def _finalize(response: Any, *, url: str, path: Optional[str]) -> requests.Response:
    """Map a terminal response to the module's typed error, or return it."""
    status = getattr(response, "status_code", None)
    if status == 404:
        raise GitHubNotFoundError(f"not found: {url}", status_code=status, url=url, path=path)
    if status is None or not 200 <= status < 300:
        if _is_rate_limited(status, response):
            raise GitHubRateLimitError(
                f"HTTP {status} rate limited for {url}",
                status_code=status, url=url, path=path)
        raise GitHubHTTPError(f"HTTP {status} for {url}", status_code=status, url=url, path=path)
    return response


def _request(get: Get, url: str, *, params: Optional[Dict[str, Any]] = None,
             timeout: float, headers: Optional[Dict[str, str]] = None,
             path: Optional[str] = None,
             retry: Optional[RetryPolicy] = None,
             budget: Optional[CallBudget] = None) -> requests.Response:
    """Issue a request, retrying rate-limited (403/429) responses with backoff.

    Non-rate-limit errors (404, plain 403, 5xx, timeouts, connection errors)
    are raised on the first occurrence; only 429 and rate-limit 403 responses
    consume the retry budget, sleeping per :func:`_compute_delay` and capped
    by ``retry.max_attempts`` total tries.

    When ``budget`` is given, every attempt issued charges it one unit; an
    exhausted budget raises :class:`GitHubCallBudgetExhaustedError` before
    the HTTP request is made.
    """
    policy = retry if retry is not None else default_retry_policy()
    attempt = 1
    while True:
        if budget is not None:
            budget.consume(url=url, path=path)
        try:
            response = get(url, params=params, timeout=timeout, headers=headers)
        except requests.exceptions.Timeout as exc:
            raise GitHubTimeoutError(f"request timed out after {timeout}s: {url}", url=url, path=path) from exc
        except requests.exceptions.RequestException as exc:
            raise GitHubConnectionError(f"request failed: {url}: {exc}", url=url, path=path) from exc

        status = getattr(response, "status_code", None)
        if _is_retryable(status, response) and attempt < policy.max_attempts:
            policy.sleep(_compute_delay(response, attempt, policy))
            attempt += 1
            continue

        return _finalize(response, url=url, path=path)


def _cache_matches(cache: Any, owner: str, repo: str, ref: Optional[str]) -> bool:
    """True when ``cache`` is bound to exactly this ``(owner, repo, ref)``."""
    return (getattr(cache, "owner", None) == owner
            and getattr(cache, "repo", None) == repo
            and getattr(cache, "ref", None) == ref)


def fetch_repo(owner: str, repo: str, *,
               base_url: str = DEFAULT_BASE_URL,
               timeout: float = DEFAULT_TIMEOUT,
               headers: Optional[Dict[str, str]] = None,
               get: Optional[Get] = None,
               retry: Optional[RetryPolicy] = None,
               budget: Optional[CallBudget] = None) -> Dict[str, Any]:
    """Return the repository metadata object for ``owner``/``repo``.

    Calls ``GET {base_url}/repos/{owner}/{repo}`` and returns the parsed
    JSON body, which includes the ``default_branch`` field.
    """
    get = get or requests.get
    url = f"{base_url.rstrip('/')}/repos/{owner}/{repo}"
    response = _request(get, url, timeout=timeout, headers=headers, retry=retry,
                        budget=budget)
    payload = response.json()
    if not isinstance(payload, dict):
        raise GitHubAPIError(f"unexpected repository metadata for {url}", url=url)
    return payload


def fetch_default_branch(owner: str, repo: str, *,
                         base_url: str = DEFAULT_BASE_URL,
                         timeout: float = DEFAULT_TIMEOUT,
                         headers: Optional[Dict[str, str]] = None,
                         get: Optional[Get] = None,
                         retry: Optional[RetryPolicy] = None,
                         budget: Optional[CallBudget] = None) -> str:
    """Return the repository's ``default_branch``.

    Calls :func:`fetch_repo` (``GET {base_url}/repos/{owner}/{repo}``) and
    reads the ``default_branch`` field from the response. Raises
    :class:`GitHubAPIError` when the field is missing or empty instead of
    silently assuming a branch name.
    """
    url = f"{base_url.rstrip('/')}/repos/{owner}/{repo}"
    payload = fetch_repo(owner, repo, base_url=base_url, timeout=timeout,
                         headers=headers, get=get, retry=retry, budget=budget)
    branch = payload.get("default_branch")
    if not isinstance(branch, str) or not branch:
        raise GitHubAPIError(
            f"repository metadata for {owner}/{repo} does not include a "
            f"non-empty default_branch: {url}",
            url=url,
        )
    return branch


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
               cache: Optional[Any] = None,
               retry: Optional[RetryPolicy] = None,
               budget: Optional[CallBudget] = None) -> List[Dict[str, Any]]:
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
    response = _request(get, url, params={"recursive": "1"}, timeout=timeout,
                        headers=headers, path=ref, retry=retry, budget=budget)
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
                    cache: Optional[Any] = None,
                    retry: Optional[RetryPolicy] = None,
                    budget: Optional[CallBudget] = None) -> Dict[str, Any]:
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
    response = _request(get, url, params=params, timeout=timeout, headers=headers,
                        path=path, retry=retry, budget=budget)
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
              cache: Optional[Any] = None,
              retry: Optional[RetryPolicy] = None,
              budget: Optional[CallBudget] = None) -> bytes:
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
    response = _request(get, url, timeout=timeout, headers=headers, path=path,
                        retry=retry, budget=budget)
    return response.content


class GitHubInspectionClient:
    """Inspection client codifying the three GitHub fallback strategies.

    * :meth:`list_tree` / :meth:`list_files` — recursive tree listing via
      ``GET /repos/{owner}/{repo}/git/trees/{ref}?recursive=1``
    * :meth:`get_contents` — directory/file metadata via
      ``GET /repos/{owner}/{repo}/contents/{path}?ref={ref}``
    * :meth:`get_raw_text` — file content via
      ``raw.githubusercontent.com/{owner}/{repo}/{ref}/{path}``

    ``ref`` defaults to the repository default branch (resolved once via
    ``GET /repos/{owner}/{repo}`` and cached). An optional token is taken
    from the config/env mechanism (see :func:`resolve_token`) and sent as a
    bearer header. Tree listings are cached in memory per ``(owner, repo,
    ref)`` so repeated listings do not re-request the tree. Every non-200
    response raises a :class:`GitHubAPIError` carrying the status and path.

    Every remote call (tree, contents, raw and the default-branch lookup,
    retries included) charges a per-workflow :class:`CallBudget`: an
    explicit ``budget``, else the shared budget of ``workflow_id``
    (see :func:`get_call_budget`). When the budget is exhausted the client
    raises :class:`GitHubCallBudgetExhaustedError` without issuing the
    request; budgets of distinct workflows are independent.
    """

    def __init__(self, owner: str, repo: str, ref: Optional[str] = None, *,
                 token: Optional[str] = None,
                 base_url: str = DEFAULT_BASE_URL,
                 raw_base_url: str = DEFAULT_RAW_BASE_URL,
                 timeout: float = DEFAULT_TIMEOUT,
                 get: Optional[Get] = None,
                 retry: Optional[RetryPolicy] = None,
                 budget: Optional[CallBudget] = None,
                 workflow_id: Optional[str] = None) -> None:
        self.owner = owner
        self.repo = repo
        self._ref = ref
        self.token = resolve_token(token)
        self.base_url = base_url.rstrip("/")
        self.raw_base_url = raw_base_url.rstrip("/")
        self.timeout = timeout
        self.get: Get = get or requests.get
        self.retry = retry
        self.call_budget = (budget if budget is not None
                            else get_call_budget(workflow_id))
        self._tree_cache: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        self._default_branch: Optional[str] = None

    # -- request plumbing -----------------------------------------------------

    def _headers(self) -> Optional[Dict[str, str]]:
        if self.token:
            return {"Authorization": f"Bearer {self.token}"}
        return None

    @property
    def ref(self) -> str:
        """The effective ref: the configured one, else the default branch."""
        if self._ref:
            return self._ref
        if self._default_branch is None:
            url = f"{self.base_url}/repos/{self.owner}/{self.repo}"
            response = _request(self.get, url, timeout=self.timeout,
                                headers=self._headers(), path=self.repo,
                                retry=self.retry, budget=self.call_budget)
            payload = response.json()
            branch = payload.get("default_branch") if isinstance(payload, dict) else None
            if not branch:
                raise GitHubAPIError(f"no default_branch in repository info: {url}",
                                     url=url, path=self.repo)
            self._default_branch = branch
        return self._default_branch

    def _resolve_ref(self, ref: Optional[str]) -> str:
        return ref or self.ref

    # -- strategy 1: recursive tree listing ------------------------------------

    def list_tree(self, ref: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return the recursive tree entries for ``ref`` (cached per ref)."""
        resolved = self._resolve_ref(ref)
        key = (self.owner, self.repo, resolved)
        if key not in self._tree_cache:
            url = (f"{self.base_url}/repos/{self.owner}/{self.repo}"
                   f"/git/trees/{quote(resolved, safe='')}?recursive=1")
            response = _request(self.get, url, timeout=self.timeout,
                                headers=self._headers(), path=resolved,
                                retry=self.retry, budget=self.call_budget)
            payload = response.json()
            tree = payload.get("tree") if isinstance(payload, dict) else None
            if tree is None:
                raise GitHubAPIError(f"malformed tree response for {url}",
                                     url=url, path=resolved)
            self._tree_cache[key] = tree
        return self._tree_cache[key]

    def list_files(self, ref: Optional[str] = None) -> List[Dict[str, Any]]:
        """Return only the blob (file) entries of the recursive tree."""
        return [entry for entry in self.list_tree(ref) if entry.get("type") == "blob"]

    # -- strategy 2: directory/file metadata -----------------------------------

    def get_contents(self, path: str, ref: Optional[str] = None) -> Dict[str, Any]:
        """Fetch metadata (and decoded content for files) for ``path``."""
        resolved = self._resolve_ref(ref)
        url = f"{self.base_url}/repos/{self.owner}/{self.repo}/contents/{quote(path, safe='/')}"
        response = _request(self.get, url, params={"ref": resolved},
                            timeout=self.timeout, headers=self._headers(), path=path,
                            retry=self.retry, budget=self.call_budget)
        payload = response.json()
        if not isinstance(payload, dict):
            raise GitHubAPIError(f"unexpected contents response for {url}",
                                 url=url, path=path)
        result = dict(payload)
        encoded = payload.get("content")
        if isinstance(encoded, str) and encoded:
            try:
                raw = base64.b64decode(encoded)
            except (ValueError, TypeError) as exc:
                raise GitHubAPIError(f"could not decode contents for {path}: {exc}",
                                     url=url, path=path) from exc
            result["raw_content"] = raw
            result["content"] = raw.decode("utf-8", errors="replace")
        return result

    # -- strategy 3: raw file content -------------------------------------------

    def get_raw_text(self, path: str, ref: Optional[str] = None) -> str:
        """Fetch the file at ``path`` from raw.githubusercontent.com as text."""
        resolved = self._resolve_ref(ref)
        url = (f"{self.raw_base_url}/{self.owner}/{self.repo}"
               f"/{quote(resolved, safe='')}/{quote(path, safe='/')}")
        response = _request(self.get, url, timeout=self.timeout,
                            headers=self._headers(), path=path, retry=self.retry,
                            budget=self.call_budget)
        return response.content.decode("utf-8", errors="replace")
