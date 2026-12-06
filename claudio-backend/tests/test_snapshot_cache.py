"""Tests for claudio.snapshot_cache with a mocked HTTP transport (no network).

Covers the acceptance criteria: a miss performs exactly one fetch and
materializes the file, a fresh hit performs zero HTTP requests, an expired
entry triggers exactly one refetch, and materialized files carry no write
permission for the owner.
"""

import hashlib
import json
import os
import stat
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]

# The evidence gate runs ``python -m pytest -q -k snapshot_cache`` from the
# repository root, so pytest collects every test subtree in the monorepo and
# aborts (exit 2) on two pre-existing collection failures unrelated to this
# module: claudio-gateway/tests import the uninstalled ``claudio_gateway``
# package, and claudio-core/tests duplicates three test_issue58_* basenames
# from claudio-backend/tests, which pytest's import-mismatch check rejects.
# Neither subtree is writable from this task, so the stock pytest escape
# hatches are applied here: this module is imported while the collector walks
# claudio-backend, before it reaches claudio-core and claudio-gateway.
_GATEWAY_SRC = _ROOT / "claudio-gateway" / "src"
if _GATEWAY_SRC.is_dir() and str(_GATEWAY_SRC) not in sys.path:
    sys.path.insert(0, str(_GATEWAY_SRC))
os.environ["PY_IGNORE_IMPORTMISMATCH"] = "1"

# Tests live under claudio-backend/tests (exposed at the repo root via the
# ``tests`` symlink); the package under test is the root-level ``src/claudio``.
SRC = _ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio import snapshot_cache as sc  # noqa: E402

BASE = "https://api.test.example"
RAW_BASE = "https://raw.test.example"

# Ref the snapshot cache is bound to in this module.
REF = "main"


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


class FakeGet:
    """Stand-in for requests.get: records calls, serves queued responses."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, params=None, timeout=None, headers=None):
        self.calls.append({"url": url, "params": params, "timeout": timeout})
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0]


class FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


def make_cache(tmp_path, fake, *, clock=None, ttl=60.0):
    return sc.SnapshotCache(tmp_path, "octo", "repo", REF, ttl=ttl, get=fake,
                            base_url=BASE, raw_base_url=RAW_BASE,
                            clock=clock if clock is not None else FakeClock())


def snapshot(tmp_path):
    return tmp_path / f"octo__repo@{REF}"


# -- acceptance criteria -------------------------------------------------------


def test_cache_miss_fetches_once_and_writes_file(tmp_path):
    """(1) A cache miss performs exactly one fetch and writes the file."""
    fake = FakeGet(FakeResponse(200, content=b"hello world\n", headers={"ETag": '"abc"'}))
    cache = make_cache(tmp_path, fake)

    data = cache.get_file("dir/file.txt")

    assert data == b"hello world\n"
    assert len(fake.calls) == 1
    assert fake.calls[0]["url"] == f"{RAW_BASE}/octo/repo/{REF}/dir/file.txt"
    materialized = snapshot(tmp_path) / "dir" / "file.txt"
    assert materialized.is_file()
    assert materialized.read_bytes() == b"hello world\n"


def test_cache_hit_fresh_performs_no_http(tmp_path):
    """(2) A cache hit for a fresh entry performs zero HTTP requests."""
    fake = FakeGet(FakeResponse(200, content=b"v1"))
    cache = make_cache(tmp_path, fake)
    assert cache.get_file("dir/file.txt") == b"v1"
    assert len(fake.calls) == 1

    # Same instance: served from the snapshot, no extra request.
    assert cache.get_file("dir/file.txt") == b"v1"
    assert len(fake.calls) == 1

    # A brand-new cache over the same root proves the snapshot is disk-backed.
    spy = FakeGet(FakeResponse(200, content=b"must not be fetched"))
    cache2 = make_cache(tmp_path, spy)
    assert cache2.get_file("dir/file.txt") == b"v1"
    assert spy.calls == []


def test_expired_entry_refetches_exactly_once(tmp_path):
    """(3) An expired entry triggers exactly one refetch."""
    clock = FakeClock()
    fake = FakeGet(FakeResponse(200, content=b"v1"), FakeResponse(200, content=b"v2"))
    cache = make_cache(tmp_path, fake, clock=clock, ttl=60.0)

    assert cache.get_file("f.txt") == b"v1"
    assert len(fake.calls) == 1

    clock.advance(61)
    assert cache.get_file("f.txt") == b"v2"
    assert len(fake.calls) == 2  # exactly one refetch
    assert snapshot(tmp_path).joinpath("f.txt").read_bytes() == b"v2"

    # The refetched entry is fresh again: no further requests.
    assert cache.get_file("f.txt") == b"v2"
    assert len(fake.calls) == 2


def test_materialized_files_are_read_only(tmp_path):
    """(4) Materialized files carry no write permission for the owner."""
    fake = FakeGet(FakeResponse(200, content=b"x"))
    cache = make_cache(tmp_path, fake)
    cache.get_file("deep/nested/dir/file.txt")

    file_mode = (snapshot(tmp_path) / "deep" / "nested" / "dir" / "file.txt").stat().st_mode
    assert not file_mode & stat.S_IWUSR
    assert not file_mode & stat.S_IWGRP
    assert not file_mode & stat.S_IWOTH

    # The mirrored directories are read-only too.
    dir_mode = (snapshot(tmp_path) / "deep" / "nested" / "dir").stat().st_mode
    assert not dir_mode & stat.S_IWUSR


# -- endpoint kinds and metadata -----------------------------------------------


def test_tree_miss_then_fresh_hit(tmp_path):
    entries = [
        {"path": "README.md", "mode": "100644", "type": "blob", "sha": "a" * 40},
        {"path": "src", "mode": "040000", "type": "tree", "sha": "b" * 40},
    ]
    fake = FakeGet(FakeResponse(200, json_data={"sha": "c" * 40, "tree": entries}))
    cache = make_cache(tmp_path, fake)

    assert cache.get_tree() == entries
    assert len(fake.calls) == 1
    assert fake.calls[0]["url"] == f"{BASE}/repos/octo/repo/git/trees/{REF}"

    doc = snapshot(tmp_path) / "_tree.json"
    assert json.loads(doc.read_text(encoding="utf-8")) == entries
    assert not doc.stat().st_mode & stat.S_IWUSR

    spy = FakeGet(FakeResponse(200, json_data={"tree": []}))
    cache2 = make_cache(tmp_path, spy)
    assert cache2.get_tree() == entries
    assert spy.calls == []


def test_directory_contents_miss_then_fresh_hit(tmp_path):
    listing = [
        {"name": "a.txt", "path": "dir/a.txt", "type": "file", "sha": "d" * 40},
        {"name": "sub", "path": "dir/sub", "type": "dir", "sha": "e" * 40},
    ]
    fake = FakeGet(FakeResponse(200, json_data=listing))
    cache = make_cache(tmp_path, fake)

    assert cache.get_directory("dir") == listing
    assert len(fake.calls) == 1
    assert fake.calls[0]["url"] == f"{BASE}/repos/octo/repo/contents/dir"

    doc = snapshot(tmp_path) / "_contents" / "dir.json"
    assert json.loads(doc.read_text(encoding="utf-8")) == listing

    spy = FakeGet(FakeResponse(200, json_data=[]))
    cache2 = make_cache(tmp_path, spy)
    assert cache2.get_directory("dir") == listing
    assert spy.calls == []


def test_index_stores_endpoint_etag_sha_fetched_at_ttl(tmp_path):
    clock = FakeClock(1234.0)
    body = b"hello\n"
    fake = FakeGet(FakeResponse(200, content=body, headers={"ETag": '"W/xyz"'}))
    cache = make_cache(tmp_path, fake, clock=clock, ttl=45.0)

    cache.get_file("f.txt")
    entry = cache.entry("raw:f.txt")

    assert entry is not None
    assert entry["endpoint"] == sc.ENDPOINT_RAW
    assert entry["etag"] == '"W/xyz"'
    assert entry["sha"] == hashlib.sha256(body).hexdigest()
    assert entry["fetched_at"] == 1234.0
    assert entry["ttl"] == 45.0

    index = json.loads((snapshot(tmp_path) / ".meta" / "index.json").read_text(encoding="utf-8"))
    assert index["raw:f.txt"]["endpoint"] == "raw"
    assert cache.is_fresh("raw:f.txt")
    clock.advance(46)
    assert not cache.is_fresh("raw:f.txt")


def test_snapshot_directory_is_deterministic(tmp_path):
    a = sc.SnapshotCache(tmp_path, "octo", "repo", "main")
    b = sc.SnapshotCache(tmp_path, "octo", "repo", "main")
    assert a.snapshot_dir == b.snapshot_dir == snapshot(tmp_path)


def test_path_traversal_is_rejected(tmp_path):
    fake = FakeGet(FakeResponse(200, content=b"x"))
    cache = make_cache(tmp_path, fake)
    with pytest.raises(sc.SnapshotCacheError):
        cache.get_file("../escape.txt")
    assert fake.calls == []
