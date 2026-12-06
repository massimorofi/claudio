"""Tests for the explicit invalidation policy of claudio.snapshot_cache.

The policy (``upstream_check=True``) records the upstream commit SHA and the
fetch timestamp per ref and, on snapshot access, treats the snapshot as
stale when the remote ref SHA has changed or the configured TTL has elapsed,
refetching the tree and cached files instead of serving stale content.

Acceptance criteria covered here:
(a) a snapshot with matching upstream SHA within the TTL is served from
    cache with no refetch;
(b) a changed upstream commit SHA triggers a refetch;
(c) TTL expiry triggers a refetch.

All HTTP goes through a URL-routing mock transport; no network.
"""

import os
import sys
from collections import Counter
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]

# Same bootstrap as test_snapshot_cache.py: the evidence gate may collect the
# whole monorepo, so apply the known escape hatches and make the root-level
# ``src/claudio`` package importable regardless of the derived environment.
_GATEWAY_SRC = _ROOT / "claudio-gateway" / "src"
if _GATEWAY_SRC.is_dir() and str(_GATEWAY_SRC) not in sys.path:
    sys.path.insert(0, str(_GATEWAY_SRC))
os.environ["PY_IGNORE_IMPORTMISMATCH"] = "1"

SRC = _ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio import snapshot_cache as sc  # noqa: E402

BASE = "https://api.test.example"
RAW_BASE = "https://raw.test.example"

SHA_URL = f"{BASE}/repos/octo/repo/commits/main"
TREE_URL = f"{BASE}/repos/octo/repo/git/trees/main"
RAW_URL = f"{RAW_BASE}/octo/repo/main/dir/file.txt"

SHA1 = "1" * 40
SHA2 = "2" * 40

TREE1 = [{"path": "README.md", "mode": "100644", "type": "blob", "sha": "a" * 40}]
TREE2 = [{"path": "CHANGELOG.md", "mode": "100644", "type": "blob", "sha": "b" * 40}]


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


class RoutingGet:
    """requests.get stand-in: counts calls per URL, serves mutable routes."""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.calls = []

    def __call__(self, url, params=None, timeout=None, headers=None):
        self.calls.append(url)
        return self.routes[url]  # KeyError on an unexpected URL fails loudly

    @property
    def counts(self):
        return Counter(self.calls)


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def upstream_routes(sha=SHA1, tree=TREE1, raw=b"v1"):
    return {
        SHA_URL: FakeResponse(200, json_data={"sha": sha}),
        TREE_URL: FakeResponse(200, json_data={"sha": "c" * 40, "tree": tree}),
        RAW_URL: FakeResponse(200, content=raw),
    }


def make_cache(tmp_path, fake, clock=None, *, upstream_check=True, ttl=60.0):
    return sc.SnapshotCache(tmp_path, "octo", "repo", "main", ttl=ttl, get=fake,
                            base_url=BASE, raw_base_url=RAW_BASE,
                            clock=clock if clock is not None else FakeClock(),
                            upstream_check=upstream_check)


def snapshot(tmp_path):
    return tmp_path / "octo__repo@main"


# -- acceptance criteria ---------------------------------------------------------


def test_matching_sha_within_ttl_served_from_cache_no_refetch(tmp_path):
    """(a) Matching upstream SHA within the TTL: served from cache, no refetch."""
    clock = FakeClock()
    fake = RoutingGet(upstream_routes())
    cache = make_cache(tmp_path, fake, clock)

    assert cache.get_tree() == TREE1
    assert fake.counts[TREE_URL] == 1
    assert fake.counts[SHA_URL] == 1  # SHA recorded at fetch time

    # Still within the TTL and the remote SHA is unchanged: the tree is
    # served from the snapshot; only the lightweight SHA probe hits the API.
    assert cache.get_tree() == TREE1
    assert fake.counts[TREE_URL] == 1  # no refetch
    assert fake.counts[SHA_URL] == 2   # probe only

    # Same for cached files.
    assert cache.get_file("dir/file.txt") == b"v1"
    assert fake.counts[RAW_URL] == 1
    assert cache.get_file("dir/file.txt") == b"v1"
    assert fake.counts[RAW_URL] == 1  # no refetch

    # A brand-new cache over the same root (a later workflow) also serves
    # the fresh, SHA-matching snapshot without refetching the tree.
    assert cache.get_tree() == TREE1
    assert fake.counts[TREE_URL] == 1


def test_changed_upstream_sha_triggers_refetch(tmp_path):
    """(b) A changed upstream commit SHA invalidates and refetches."""
    fake = RoutingGet(upstream_routes())
    cache = make_cache(tmp_path, fake)

    assert cache.get_tree() == TREE1
    assert cache.get_file("dir/file.txt") == b"v1"
    assert fake.counts == Counter({SHA_URL: 2, TREE_URL: 1, RAW_URL: 1})

    # Upstream moves to a new commit with new content.
    fake.routes[SHA_URL] = FakeResponse(200, json_data={"sha": SHA2})
    fake.routes[TREE_URL] = FakeResponse(200, json_data={"sha": "d" * 40, "tree": TREE2})
    fake.routes[RAW_URL] = FakeResponse(200, content=b"v2")

    # The next access probes the SHA, sees the change and refetches the tree.
    assert cache.get_tree() == TREE2
    assert fake.counts[TREE_URL] == 2

    # The stale materialized file was purged at invalidation time, so even a
    # direct disk reader can no longer ground a plan on stale content.
    assert not (snapshot(tmp_path) / "dir" / "file.txt").exists()

    # The cached file refetches fresh content instead of serving the stale one.
    assert cache.get_file("dir/file.txt") == b"v2"
    assert fake.counts[RAW_URL] == 2

    # The new SHA is recorded; the snapshot is fresh again (no further refetch).
    assert cache.ref_state()["upstream_sha"] == SHA2
    assert cache.get_tree() == TREE2
    assert fake.counts[TREE_URL] == 2


def test_ttl_expiry_triggers_refetch(tmp_path):
    """(c) Once the configured TTL elapses, the snapshot refetches."""
    clock = FakeClock()
    fake = RoutingGet(upstream_routes())
    cache = make_cache(tmp_path, fake, clock, ttl=60.0)

    assert cache.get_tree() == TREE1
    assert fake.counts[TREE_URL] == 1

    clock.advance(61)
    assert cache.get_tree() == TREE1
    assert fake.counts[TREE_URL] == 2  # exactly one refetch on expiry

    # The refetched snapshot is fresh again: no further requests.
    assert cache.get_tree() == TREE1
    assert fake.counts[TREE_URL] == 2


# -- recorded per-ref state --------------------------------------------------------


def test_upstream_sha_and_fetch_timestamp_recorded_per_ref(tmp_path):
    """The policy records the upstream commit SHA and fetch timestamp per ref."""
    clock = FakeClock(2222.0)
    fake = RoutingGet(upstream_routes(sha=SHA1))
    cache = make_cache(tmp_path, fake, clock)

    assert cache.ref_state() is None
    cache.get_tree()

    state = cache.ref_state()
    assert state == {"ref": "main", "upstream_sha": SHA1, "fetched_at": 2222.0}

    ref_meta = snapshot(tmp_path) / ".meta" / "ref.json"
    assert ref_meta.is_file()
    assert "upstream_sha" in ref_meta.read_text(encoding="utf-8")


def test_stale_snapshot_across_cache_instances_refetches(tmp_path):
    """A later workflow (new cache instance) never grounds on a stale snapshot."""
    fake = RoutingGet(upstream_routes())
    first = make_cache(tmp_path, fake)
    assert first.get_tree() == TREE1
    assert fake.counts[TREE_URL] == 1

    # Upstream moves between the two sessions.
    fake.routes[SHA_URL] = FakeResponse(200, json_data={"sha": SHA2})
    fake.routes[TREE_URL] = FakeResponse(200, json_data={"sha": "d" * 40, "tree": TREE2})

    second = make_cache(tmp_path, fake)
    assert second.get_tree() == TREE2
    assert fake.counts[TREE_URL] == 2


# -- degradation and default behaviour ----------------------------------------------


def test_sha_probe_failure_serves_fresh_cache(tmp_path):
    """A failing SHA probe cannot tell staleness: the TTL-fresh cache is served."""
    fake = RoutingGet(upstream_routes())
    cache = make_cache(tmp_path, fake)
    assert cache.get_tree() == TREE1
    assert fake.counts[TREE_URL] == 1

    fake.routes[SHA_URL] = FakeResponse(500, json_data={"message": "boom"})
    assert cache.get_tree() == TREE1  # served from cache, no refetch
    assert fake.counts[TREE_URL] == 1


def test_policy_disabled_by_default_performs_no_probe(tmp_path):
    """Without the explicit policy the plain TTL cache keeps zero-request hits."""
    fake = RoutingGet(upstream_routes())
    cache = make_cache(tmp_path, fake, upstream_check=False)

    assert cache.get_tree() == TREE1
    assert cache.get_tree() == TREE1
    assert fake.counts[TREE_URL] == 1
    assert SHA_URL not in fake.counts  # no probe, no recorded state
    assert cache.ref_state() is None
