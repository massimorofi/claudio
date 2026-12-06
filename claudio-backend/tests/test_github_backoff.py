"""Retry/backoff tests for claudio.github_api_client (mocked HTTP, no network).

Proves the rate-limit retry layer:

* a 429 is retried with backoff honouring ``Retry-After``;
* a rate-limit 403 is retried (``X-RateLimit-Remaining: 0`` / ``Retry-After``);
* non-rate-limit errors (plain 403, 404, 5xx) are never retried;
* the configurable ``max_attempts`` cap is enforced;
* exponential backoff with jitter is applied when no server hint is present.
"""

import sys
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path

import pytest

# Tests live under claudio-backend/tests (exposed at the repo root via the
# ``tests`` symlink); the package under test is the root-level ``src/claudio``.
SRC = Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio import github_api_client as ghc  # noqa: E402

BASE = "https://api.test.example"
RAW_BASE = "https://raw.test.example"
TREE = [{"path": "README.md", "type": "blob", "sha": "a" * 40}]


class FakeResponse:
    """Minimal stand-in for ``requests.Response`` with a headers mapping."""

    def __init__(self, status_code=200, json_data=None, content=b"", headers=None):
        self.status_code = status_code
        self._json = json_data
        self.content = content
        self.headers = dict(headers or {})

    def json(self):
        if self._json is None:
            raise ValueError("no json body")
        return self._json


class SequenceGet:
    """Stand-in for ``requests.get`` returning a scripted sequence of responses."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, params=None, timeout=None, headers=None):
        self.calls.append({"url": url, "params": params, "timeout": timeout})
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]

    @property
    def call_count(self):
        return len(self.calls)


class SleepRecorder:
    """Records every backoff delay instead of actually sleeping."""

    def __init__(self):
        self.delays = []

    def __call__(self, seconds):
        self.delays.append(seconds)


def policy(sleep, *, max_attempts=ghc.DEFAULT_MAX_ATTEMPTS, base=1.0,
           cap=60.0, jitter=0.0, rng=lambda: 0.0, now=lambda: 1_000.0):
    return ghc.RetryPolicy(
        max_attempts=max_attempts,
        base_delay=base,
        max_delay=cap,
        jitter_ratio=jitter,
        sleep=sleep,
        rng=rng,
        now=now,
    )


# --- 429 retried, honouring Retry-After ----------------------------------------

def test_429_is_retried_honoring_retry_after():
    sleeper = SleepRecorder()
    fake = SequenceGet([
        FakeResponse(429, json_data={"message": "rate limited"},
                     headers={"Retry-After": "3"}),
        FakeResponse(200, json_data={"tree": TREE}),
    ])
    tree = ghc.fetch_tree("octo", "repo", "main", base_url=BASE, get=fake,
                          retry=policy(sleeper))

    assert tree == TREE
    assert fake.call_count == 2
    # The server's Retry-After hint is honoured verbatim (no jitter on hints).
    assert sleeper.delays == [3.0]


def test_429_retry_after_http_date_is_honored():
    now = 1_700_000_000.0
    reset_dt = datetime.fromtimestamp(now + 7, tz=timezone.utc)
    sleeper = SleepRecorder()
    fake = SequenceGet([
        FakeResponse(429, json_data=None,
                     headers={"Retry-After": format_datetime(reset_dt, usegmt=True)}),
        FakeResponse(200, json_data={"tree": TREE}),
    ])
    ghc.fetch_tree("octo", "repo", "main", base_url=BASE, get=fake,
                   retry=policy(sleeper, now=lambda: now))

    assert fake.call_count == 2
    assert sleeper.delays == [pytest.approx(7.0)]


# --- rate-limit 403 retried ------------------------------------------------------

def test_rate_limit_403_is_retried():
    sleeper = SleepRecorder()
    fake = SequenceGet([
        FakeResponse(403, json_data={"message": "API rate limit exceeded"},
                     headers={"X-RateLimit-Remaining": "0",
                              "X-RateLimit-Reset": "1005"}),
        FakeResponse(200, json_data={"tree": TREE}),
    ])
    tree = ghc.fetch_tree("octo", "repo", "main", base_url=BASE, get=fake,
                          retry=policy(sleeper))

    assert tree == TREE
    assert fake.call_count == 2
    # X-RateLimit-Reset (epoch 1005) minus now (1000) == 5s wait.
    assert sleeper.delays == [pytest.approx(5.0)]


def test_rate_limit_403_with_retry_after_is_retried():
    sleeper = SleepRecorder()
    fake = SequenceGet([
        FakeResponse(403, json_data={"message": "secondary rate limit"},
                     headers={"Retry-After": "8"}),
        FakeResponse(200, json_data={"tree": TREE}),
    ])
    tree = ghc.fetch_tree("octo", "repo", "main", base_url=BASE, get=fake,
                          retry=policy(sleeper))

    assert tree == TREE
    assert fake.call_count == 2
    assert sleeper.delays == [8.0]


# --- non-rate-limit errors are NOT retried ---------------------------------------

def test_plain_403_is_not_retried():
    sleeper = SleepRecorder()
    fake = SequenceGet([FakeResponse(403, json_data={"message": "Forbidden"})])
    with pytest.raises(ghc.GitHubHTTPError) as exc_info:
        ghc.fetch_tree("octo", "repo", "main", base_url=BASE, get=fake,
                       retry=policy(sleeper))

    assert exc_info.value.status_code == 403
    assert not isinstance(exc_info.value, ghc.GitHubRateLimitError)
    assert fake.call_count == 1
    assert sleeper.delays == []


def test_404_is_not_retried():
    sleeper = SleepRecorder()
    fake = SequenceGet([FakeResponse(404, json_data={"message": "Not Found"})])
    with pytest.raises(ghc.GitHubNotFoundError):
        ghc.fetch_contents("octo", "repo", "nope.txt", base_url=BASE, get=fake,
                           retry=policy(sleeper))
    assert fake.call_count == 1
    assert sleeper.delays == []


def test_server_error_is_not_retried():
    sleeper = SleepRecorder()
    fake = SequenceGet([FakeResponse(500, json_data={"message": "boom"})])
    with pytest.raises(ghc.GitHubHTTPError):
        ghc.fetch_raw("octo", "repo", "f.txt", raw_base_url=RAW_BASE, get=fake,
                      retry=policy(sleeper))
    assert fake.call_count == 1
    assert sleeper.delays == []


# --- max-attempts cap enforced ---------------------------------------------------

def test_max_attempts_cap_is_enforced():
    sleeper = SleepRecorder()
    fake = SequenceGet([FakeResponse(429, json_data=None,
                                     headers={"Retry-After": "1"})])
    with pytest.raises(ghc.GitHubRateLimitError) as exc_info:
        ghc.fetch_tree("octo", "repo", "main", base_url=BASE, get=fake,
                       retry=policy(sleeper, max_attempts=3))

    # Exactly max_attempts requests, and a sleep only between them (cap - 1).
    assert fake.call_count == 3
    assert len(sleeper.delays) == 2
    assert exc_info.value.status_code == 429


def test_max_attempts_one_disables_retries():
    sleeper = SleepRecorder()
    fake = SequenceGet([FakeResponse(429, json_data=None,
                                     headers={"Retry-After": "1"})])
    with pytest.raises(ghc.GitHubRateLimitError):
        ghc.fetch_tree("octo", "repo", "main", base_url=BASE, get=fake,
                       retry=policy(sleeper, max_attempts=1))
    assert fake.call_count == 1
    assert sleeper.delays == []


def test_max_attempts_is_configurable_via_env(monkeypatch):
    monkeypatch.setenv(ghc.MAX_ATTEMPTS_ENV_VAR, "2")
    assert ghc.resolve_max_attempts() == 2
    assert ghc.default_retry_policy().max_attempts == 2

    monkeypatch.setenv(ghc.MAX_ATTEMPTS_ENV_VAR, "not-a-number")
    assert ghc.resolve_max_attempts() == ghc.DEFAULT_MAX_ATTEMPTS

    # An explicit value always wins over the environment.
    monkeypatch.setenv(ghc.MAX_ATTEMPTS_ENV_VAR, "5")
    assert ghc.resolve_max_attempts(1) == 1


# --- exponential backoff with jitter ---------------------------------------------

def test_exponential_backoff_with_jitter_without_headers():
    sleeper = SleepRecorder()
    fake = SequenceGet([
        FakeResponse(429, json_data=None),
        FakeResponse(429, json_data=None),
        FakeResponse(200, json_data={"tree": TREE}),
    ])
    # rng() == 0.5, jitter_ratio == 0.5 -> delay = exp * (1 + 0.25).
    # attempt 1: exp = 1.0 -> 1.25 ; attempt 2: exp = 2.0 -> 2.5
    tree = ghc.fetch_tree("octo", "repo", "main", base_url=BASE, get=fake,
                          retry=policy(sleeper, max_attempts=3, base=1.0,
                                       jitter=0.5, rng=lambda: 0.5))

    assert tree == TREE
    assert sleeper.delays == [pytest.approx(1.25), pytest.approx(2.5)]


def test_backoff_is_capped_by_max_delay():
    sleeper = SleepRecorder()
    fake = SequenceGet([
        FakeResponse(429, json_data=None),
        FakeResponse(429, json_data=None),
        FakeResponse(429, json_data=None),
        FakeResponse(200, json_data={"tree": TREE}),
    ])
    ghc.fetch_tree("octo", "repo", "main", base_url=BASE, get=fake,
                   retry=policy(sleeper, max_attempts=4, base=10.0, cap=15.0,
                                jitter=0.0))
    # 10, then min(15, 20)=15, then min(15, 40)=15.
    assert sleeper.delays == [pytest.approx(10.0), pytest.approx(15.0),
                              pytest.approx(15.0)]


# --- retry works through the inspection client -----------------------------------

def test_inspection_client_retries_rate_limit():
    sleeper = SleepRecorder()
    fake = SequenceGet([
        FakeResponse(403, json_data={"message": "rate limited"},
                     headers={"X-RateLimit-Remaining": "0",
                              "X-RateLimit-Reset": "1002"}),
        FakeResponse(200, json_data={"tree": TREE}),
    ])
    client = ghc.GitHubInspectionClient("octo", "demo", "main", base_url=BASE,
                                        get=fake, retry=policy(sleeper))
    assert client.list_tree() == TREE
    assert fake.call_count == 2
    assert sleeper.delays == [pytest.approx(2.0)]
