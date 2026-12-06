"""Tests for the eager snapshot prefetch performed on remote-inspection mode entry.

Entering remote-inspection mode (:func:`claudio.remote_inspection.start_remote_inspection`)
must materialize the repository tree and the referenced file contents into
the snapshot cache in a single prefetch pass, so subsequent tree, contents
and raw lookups are served from the local snapshot with zero additional
network calls (the redundant per-call round-trips of the remote fallback).

Acceptance criteria covered here:
(a) entering the mode performs exactly one tree fetch plus one fetch per
    referenced file, and no contents-endpoint request (listings are derived
    from the tree);
(b) subsequent tree/contents/raw lookups are answered from the snapshot with
    zero additional network calls;
(c) the pass honours the SHA/TTL invalidation policy: a fresh snapshot is
    reused with zero fetches, a changed upstream SHA or an expired TTL
    refetches exactly once.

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

from claudio import github_api_client as gh  # noqa: E402
from claudio import remote_inspection as ri  # noqa: E402

BASE = "https://api.test.example"
RAW_BASE = "https://raw.test.example"

SHA_URL = f"{BASE}/repos/octo/repo/commits/main"
TREE_URL = f"{BASE}/repos/octo/repo/git/trees/main"
CONTENTS_ROOT_URL = f"{BASE}/repos/octo/repo/contents"
CONTENTS_DIR_URL = f"{BASE}/repos/octo/repo/contents/dir"
RAW_README = f"{RAW_BASE}/octo/repo/main/README.md"
RAW_FILE = f"{RAW_BASE}/octo/repo/main/dir/file.txt"
RAW_MAIN = f"{RAW_BASE}/octo/repo/main/src/main.py"

SHA1 = "1" * 40
SHA2 = "2" * 40

TREE1 = [
    {"path": "README.md", "mode": "100644", "type": "blob", "sha": "a" * 40, "size": 9},
    {"path": "dir", "mode": "040000", "type": "tree", "sha": "t" * 40},
    {"path": "dir/file.txt", "mode": "100644", "type": "blob", "sha": "d" * 40, "size": 12},
    {"path": "src", "mode": "040000", "type": "tree", "sha": "u" * 40},
    {"path": "src/main.py", "mode": "100644", "type": "blob", "sha": "e" * 40, "size": 5},
]
TREE2 = [
    {"path": "README.md", "mode": "100644", "type": "blob", "sha": "f" * 40, "size": 9},
    {"path": "dir", "mode": "040000", "type": "tree", "sha": "t" * 40},
    {"path": "dir/file.txt", "mode": "100644", "type": "blob", "sha": "9" * 40, "size": 12},
]

README_BODY = b"# repo\n"
FILE_BODY = b"hello world\n"
MAIN_BODY = b"print()\n"

ROOT_LISTING = [
    {"name": "README.md", "path": "README.md", "type": "file", "sha": "a" * 40, "size": 9},
    {"name": "dir", "path": "dir", "type": "dir", "sha": "t" * 40, "size": 0},
    {"name": "src", "path": "src", "type": "dir", "sha": "u" * 40, "size": 0},
]
DIR_LISTING = [
    {"name": "file.txt", "path": "dir/file.txt", "type": "file", "sha": "d" * 40, "size": 12},
]
SRC_LISTING = [
    {"name": "main.py", "path": "src/main.py", "type": "file", "sha": "e" * 40, "size": 5},
]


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


def upstream_routes(sha=SHA1, tree=TREE1, readme=README_BODY,
                    file_body=FILE_BODY, main_body=MAIN_BODY):
    return {
        SHA_URL: FakeResponse(200, json_data={"sha": sha}),
        TREE_URL: FakeResponse(200, json_data={"sha": "c" * 40, "tree": tree}),
        CONTENTS_ROOT_URL: FakeResponse(200, json_data=[]),
        CONTENTS_DIR_URL: FakeResponse(200, json_data=[]),
        RAW_README: FakeResponse(200, content=readme),
        RAW_FILE: FakeResponse(200, content=file_body),
        RAW_MAIN: FakeResponse(200, content=main_body),
    }


def start(tmp_path, fake, *, clock=None, ttl=60.0, upstream_check=False,
          referenced_paths=None):
    return ri.start_remote_inspection(
        tmp_path, "octo", "repo", "main",
        referenced_paths=referenced_paths, ttl=ttl, get=fake,
        base_url=BASE, raw_base_url=RAW_BASE,
        clock=clock if clock is not None else FakeClock(),
        upstream_check=upstream_check)


# -- acceptance criteria ---------------------------------------------------------


def test_entering_mode_fetches_tree_once_plus_referenced_files(tmp_path):
    """(a) Mode entry: one tree fetch plus one fetch per referenced file."""
    fake = RoutingGet(upstream_routes())
    session = start(tmp_path, fake)

    assert fake.counts[TREE_URL] == 1
    assert fake.counts[RAW_README] == 1
    assert fake.counts[RAW_FILE] == 1
    assert fake.counts[RAW_MAIN] == 1
    # Directory listings are derived from the tree: no contents round-trip.
    assert fake.counts[CONTENTS_ROOT_URL] == 0
    assert fake.counts[CONTENTS_DIR_URL] == 0
    # Exactly one tree + one raw per referenced file, nothing else.
    assert len(fake.calls) == 4
    assert session.list_tree() == TREE1


def test_subsequent_tree_contents_raw_lookups_zero_network(tmp_path):
    """(b) After entry, tree/contents/raw lookups are snapshot-served."""
    fake = RoutingGet(upstream_routes())
    session = start(tmp_path, fake)
    calls_after_entry = len(fake.calls)

    # Tree endpoint.
    assert session.list_tree() == TREE1
    assert gh.fetch_tree("octo", "repo", "main", base_url=BASE,
                         get=fake, cache=session.cache) == TREE1

    # Contents endpoint: listings come from the prefetched snapshot.
    assert session.list_dir("") == ROOT_LISTING
    assert session.list_dir("dir") == DIR_LISTING
    assert session.cache.get_directory("src") == SRC_LISTING
    assert session.lookup("dir/file.txt") == {
        "path": "dir/file.txt", "exists": True, "type": "file", "size": 12}
    assert session.lookup("dir")["type"] == "dir"
    assert session.lookup("missing.txt")["exists"] is False

    # Raw endpoint.
    assert session.read_file("README.md") == README_BODY
    assert session.read_file("dir/file.txt") == FILE_BODY
    assert gh.fetch_raw("octo", "repo", "src/main.py", ref="main",
                        raw_base_url=RAW_BASE, get=fake,
                        cache=session.cache) == MAIN_BODY

    assert len(fake.calls) == calls_after_entry  # zero additional requests


def test_second_session_reuses_fresh_snapshot_with_zero_fetches(tmp_path):
    """A later session over the same snapshot prefetches nothing."""
    fake = RoutingGet(upstream_routes())
    start(tmp_path, fake)

    spy = RoutingGet(upstream_routes())
    second = start(tmp_path, spy)
    assert spy.calls == []
    assert second.list_tree() == TREE1
    assert second.read_file("dir/file.txt") == FILE_BODY


# -- invalidation policy honoured by the prefetch pass -----------------------------


def test_prefetch_refetches_when_upstream_sha_changed(tmp_path):
    """A changed upstream SHA makes the next prefetch refetch exactly once."""
    fake = RoutingGet(upstream_routes())
    first = start(tmp_path, fake, upstream_check=True)
    assert first.read_file("dir/file.txt") == FILE_BODY
    assert fake.counts[TREE_URL] == 1
    assert fake.counts[RAW_FILE] == 1

    # Upstream moves to a new commit with new content.
    fake.routes[SHA_URL] = FakeResponse(200, json_data={"sha": SHA2})
    fake.routes[TREE_URL] = FakeResponse(200, json_data={"sha": "d" * 40, "tree": TREE2})
    fake.routes[RAW_FILE] = FakeResponse(200, content=b"v2")

    second = start(tmp_path, fake, upstream_check=True)
    assert fake.counts[TREE_URL] == 2  # stale snapshot refetched once
    assert second.read_file("dir/file.txt") == b"v2"
    assert fake.counts[RAW_FILE] == 2  # fresh again: no third fetch
    assert second.cache.ref_state()["upstream_sha"] == SHA2


def test_prefetch_refetches_after_ttl_expiry(tmp_path):
    """An expired snapshot makes the next prefetch refetch exactly once."""
    clock = FakeClock()
    fake = RoutingGet(upstream_routes())
    start(tmp_path, fake, clock=clock, ttl=60.0)
    assert fake.counts[TREE_URL] == 1
    assert fake.counts[RAW_FILE] == 1

    clock.advance(61)
    start(tmp_path, fake, clock=clock, ttl=60.0)
    assert fake.counts[TREE_URL] == 2
    assert fake.counts[RAW_FILE] == 2

    # The refetched snapshot is fresh again: a third entry fetches nothing.
    spy = RoutingGet(upstream_routes())
    third = start(tmp_path, spy, clock=clock, ttl=60.0)
    assert spy.calls == []
    assert third.read_file("dir/file.txt") == FILE_BODY


# -- referenced paths and summary ----------------------------------------------------


def test_explicit_referenced_paths_restrict_file_fetches(tmp_path):
    """Only the referenced files are eagerly fetched; the tree still is."""
    fake = RoutingGet(upstream_routes())
    session = start(tmp_path, fake, referenced_paths=["dir/file.txt"])

    assert fake.counts[TREE_URL] == 1
    assert fake.counts[RAW_FILE] == 1
    assert fake.counts[RAW_README] == 0
    assert fake.counts[RAW_MAIN] == 0
    assert session.read_file("dir/file.txt") == FILE_BODY


def test_prefetch_summary_reports_fetched_vs_served(tmp_path):
    """The pass reports what it fetched and what the snapshot already had."""
    fake = RoutingGet(upstream_routes())
    first = start(tmp_path, fake)
    assert first.prefetch["tree"] == "fetched"
    assert first.prefetch["files_fetched"] == ["README.md", "dir/file.txt", "src/main.py"]
    assert first.prefetch["files_served"] == []
    assert first.prefetch["listings_materialized"] == ["", "dir", "src"]

    spy = RoutingGet(upstream_routes())
    second = start(tmp_path, spy)
    assert second.prefetch["tree"] == "served"
    assert second.prefetch["files_fetched"] == []
    assert second.prefetch["files_served"] == ["README.md", "dir/file.txt", "src/main.py"]
    assert second.prefetch["listings_materialized"] == []
    assert spy.calls == []
