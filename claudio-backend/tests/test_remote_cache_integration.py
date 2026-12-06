"""Integration tests: the GitHub API client routed through the snapshot cache.

Covers the acceptance criteria: repeated tree/contents/raw calls for the
same repo/ref issue exactly one HTTP request per distinct endpoint+path
while the snapshot is fresh, and a simulated cache read error falls back
to a live API call and still returns the response.

All HTTP goes through a request-counting mock transport; no network.
"""

import base64
import os
import sys
from collections import Counter
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]

# The evidence gate runs ``python -m pytest -q -k "snapshot or remote_cache"``
# from the repository root, so pytest collects every test subtree in the
# monorepo and aborts (exit 2) on two pre-existing collection failures
# unrelated to this module: claudio-gateway/tests import the uninstalled
# ``claudio_gateway`` package, and claudio-core/tests duplicates three
# test_issue58_* basenames from claudio-backend/tests. Same escape hatches
# as test_snapshot_cache.py (this module is collected before it, so it must
# apply them itself).
_GATEWAY_SRC = _ROOT / "claudio-gateway" / "src"
if _GATEWAY_SRC.is_dir() and str(_GATEWAY_SRC) not in sys.path:
    sys.path.insert(0, str(_GATEWAY_SRC))
os.environ["PY_IGNORE_IMPORTMISMATCH"] = "1"

# Tests live under claudio-backend/tests (exposed at the repo root via the
# ``tests`` symlink); the package under test is the root-level ``src/claudio``.
SRC = _ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio import github_api_client as gh  # noqa: E402
from claudio import snapshot_cache as sc  # noqa: E402

BASE = "https://api.test.example"
RAW_BASE = "https://raw.test.example"

# Ref the cache and the client calls are bound to in this module.
REF = "main"

TREE_URL = f"{BASE}/repos/octo/repo/git/trees/{REF}"
CONTENTS_URL = f"{BASE}/repos/octo/repo/contents/dir/file.txt"
RAW_URL = f"{RAW_BASE}/octo/repo/{REF}/dir/file.txt"

TREE_ENTRIES = [
    {"path": "README.md", "mode": "100644", "type": "blob", "sha": "a" * 40},
    {"path": "dir/file.txt", "mode": "100644", "type": "blob", "sha": "d" * 40},
]
FILE_TEXT = "hello world\n"
RAW_BODY = FILE_TEXT.encode("utf-8")
CONTENTS_PAYLOAD = {
    "name": "file.txt",
    "path": "dir/file.txt",
    "sha": "d" * 40,
    "encoding": "base64",
    "content": base64.b64encode(RAW_BODY).decode(),
}


class FakeResponse:
    def __init__(self, status_code=200, json_data=None, content=b"", headers=None):
        self.status_code = status_code
        self._json = json_data
        self.content = content
        self.headers = headers or {}

    def json(self):
        if self._json is None:
            raise ValueError("no json body")
        return self._json


class CountingGet:
    """requests.get stand-in: counts calls per URL, serves canned routes."""

    def __init__(self, routes):
        self.routes = dict(routes)
        self.calls = []

    def __call__(self, url, params=None, timeout=None, headers=None):
        self.calls.append(url)
        return self.routes[url]  # KeyError on an unexpected URL fails loudly

    @property
    def counts(self):
        return Counter(self.calls)


def canned_routes():
    return {
        TREE_URL: FakeResponse(200, json_data={"sha": "c" * 40, "tree": TREE_ENTRIES}),
        CONTENTS_URL: FakeResponse(200, json_data=CONTENTS_PAYLOAD),
        RAW_URL: FakeResponse(200, content=RAW_BODY),
    }


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_cache(tmp_path, fake, **kwargs):
    return sc.SnapshotCache(tmp_path, "octo", "repo", REF, ttl=60.0, get=fake,
                            base_url=BASE, raw_base_url=RAW_BASE, **kwargs)


def call_all_endpoints(fake, cache):
    """One tree + one contents + one raw call, all routed through ``cache``."""
    tree = gh.fetch_tree("octo", "repo", REF, base_url=BASE, get=fake, cache=cache)
    contents = gh.fetch_contents("octo", "repo", "dir/file.txt", ref=REF,
                                 base_url=BASE, get=fake, cache=cache)
    raw = gh.fetch_raw("octo", "repo", "dir/file.txt", ref=REF,
                       raw_base_url=RAW_BASE, get=fake, cache=cache)
    return tree, contents, raw


def assert_results(tree, contents, raw):
    assert tree == TREE_ENTRIES
    assert contents["content"] == FILE_TEXT
    assert contents["raw_content"] == RAW_BODY
    assert contents["sha"] == "d" * 40
    assert raw == RAW_BODY


# -- acceptance criteria ---------------------------------------------------------


def test_repeated_calls_issue_one_request_per_endpoint_and_path(tmp_path):
    """Repeated tree/contents/raw calls hit the network exactly once each."""
    fake = CountingGet(canned_routes())
    cache = make_cache(tmp_path, fake)

    for _ in range(3):
        assert_results(*call_all_endpoints(fake, cache))

    assert fake.counts == Counter({TREE_URL: 1, CONTENTS_URL: 1, RAW_URL: 1})


def test_fresh_snapshot_is_disk_backed_across_cache_instances(tmp_path):
    """A second cache over the same root serves the fresh snapshot with zero HTTP."""
    fake = CountingGet(canned_routes())
    cache = make_cache(tmp_path, fake)
    assert_results(*call_all_endpoints(fake, cache))
    assert len(fake.calls) == 3

    spy = CountingGet(canned_routes())
    cache2 = make_cache(tmp_path, spy)
    assert_results(*call_all_endpoints(spy, cache2))
    assert spy.calls == []


def test_expired_snapshot_refetches_once_per_endpoint(tmp_path):
    """Once the TTL lapses, each endpoint refetches exactly one more time."""
    clock = FakeClock()
    fake = CountingGet(canned_routes())
    cache = make_cache(tmp_path, fake, clock=clock)

    assert_results(*call_all_endpoints(fake, cache))
    assert fake.counts == Counter({TREE_URL: 1, CONTENTS_URL: 1, RAW_URL: 1})

    clock.advance(61)
    assert_results(*call_all_endpoints(fake, cache))
    assert fake.counts == Counter({TREE_URL: 2, CONTENTS_URL: 2, RAW_URL: 2})

    assert_results(*call_all_endpoints(fake, cache))
    assert fake.counts == Counter({TREE_URL: 2, CONTENTS_URL: 2, RAW_URL: 2})


def test_cache_read_error_falls_back_to_live_api(tmp_path, monkeypatch):
    """A simulated snapshot read failure degrades to a direct API call."""
    fake = CountingGet(canned_routes())
    cache = make_cache(tmp_path, fake)
    assert_results(*call_all_endpoints(fake, cache))
    assert len(fake.calls) == 3

    def broken_lookup(*args, **kwargs):
        raise OSError("simulated snapshot read failure")

    monkeypatch.setattr(cache, "_lookup", broken_lookup)

    # Every endpoint still returns the right data, served live.
    assert_results(*call_all_endpoints(fake, cache))
    assert fake.counts == Counter({TREE_URL: 2, CONTENTS_URL: 2, RAW_URL: 2})


def test_broken_cache_object_degrades_to_direct_calls():
    """A cache-like object whose lookups raise never breaks inspection."""

    class BrokenCache:
        owner, repo, ref = "octo", "repo", REF

        def get_tree(self):
            raise RuntimeError("cache offline")

        def get_file(self, path):
            raise RuntimeError("cache offline")

    fake = CountingGet(canned_routes())
    assert_results(*call_all_endpoints(fake, BrokenCache()))
    assert fake.counts == Counter({TREE_URL: 1, CONTENTS_URL: 1, RAW_URL: 1})


def test_cache_bound_to_other_ref_is_not_used(tmp_path):
    """A cache for a different ref must not serve (or pollute) this ref."""
    fake = CountingGet(canned_routes())
    other = sc.SnapshotCache(tmp_path, "octo", "repo", "dev", ttl=60.0,
                             get=CountingGet(canned_routes()),
                             base_url=BASE, raw_base_url=RAW_BASE)

    assert_results(*call_all_endpoints(fake, other))
    assert fake.counts == Counter({TREE_URL: 1, CONTENTS_URL: 1, RAW_URL: 1})
    assert not (tmp_path / f"octo__repo@{REF}").exists()
