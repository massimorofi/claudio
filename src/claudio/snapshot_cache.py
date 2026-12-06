"""Snapshot cache for remote GitHub API responses.

Materializes the responses of :mod:`claudio.github_api_client` (recursive git
tree, directory contents listings and raw file contents) into a deterministic
local scratch directory that mirrors the repository path layout::

    <root>/<owner>__<repo>@<ref>/
        _tree.json            # materialized git tree
        _contents/<dir>.json  # materialized directory listings
        <repo/rel/path/file>  # materialized raw file contents
        .meta/index.json      # per-entry metadata (cache-managed)

Each entry records its endpoint kind, the response ``ETag`` header (when
present) plus a content sha256, the ``fetched_at`` timestamp and the TTL.
Lookups serve from the snapshot while the entry is fresh (zero HTTP
requests) and refetch exactly once when it is missing or expired.

Explicit invalidation policy (``upstream_check=True``, off by default so the
plain TTL cache keeps its zero-request behaviour): the cache records the
upstream commit SHA the ref pointed at, plus the fetch timestamp, per ref in
``.meta/ref.json``. On snapshot access an entry that is still within its TTL
is probed against ``GET /repos/{owner}/{repo}/commits/{ref}``; when the
remote SHA has changed — or when the TTL has elapsed — the whole snapshot is
treated as stale: the index is cleared, the read-only mirror is purged and
the tree and cached files are refetched, so later workflows never ground
plans on stale tree/file contents. A failing SHA probe degrades gracefully
to serving the (still TTL-fresh) cache.

Eager prefetch (``prefetch()``) materializes a whole snapshot in a single
pass when remote-inspection mode starts: one tree fetch, one raw fetch per
referenced file, and the directory listings derived locally from the tree
(zero contents-endpoint round-trips), so later tree/contents/raw lookups
are served from the snapshot instead of issuing per-call requests. The
pass routes every fetch through the normal lookup path, so the TTL and the
SHA invalidation policy above are honoured: a fresh snapshot prefetches
nothing and a stale one refetches exactly once.

Materialized files are written ``0o444`` inside ``0o555`` directories so the
snapshot can be consumed by grep/read tooling without mutation risk; the
cache unseals the path chain itself when it needs to refresh an entry.

The HTTP transport is injectable (``get``, same contract as
:func:`claudio.github_api_client.fetch_tree`'s) so tests can mock the network
without monkeypatching.
"""

from __future__ import annotations

import hashlib
import json
import os
import posixpath
import shutil
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple, Union
from urllib.parse import quote

import requests

from . import github_api_client as gh

PathLike = Union[str, Path]

#: Default entry lifetime in seconds.
DEFAULT_TTL = 900.0

ENDPOINT_TREE = "tree"
ENDPOINT_CONTENTS = "contents"
ENDPOINT_RAW = "raw"

#: Reserved snapshot-relative locations for non-file documents.
TREE_DOCUMENT = "_tree.json"
CONTENTS_DIR = "_contents"
ROOT_LISTING = "_root"

#: Cache-managed metadata lives outside the read-only mirror.
META_DIR = ".meta"
INDEX_FILE = "index.json"
REF_META_FILE = "ref.json"

DIR_MODE = 0o555
FILE_MODE = 0o444
WRITE_DIR_MODE = 0o755
WRITE_FILE_MODE = 0o644


class SnapshotCacheError(Exception):
    """Raised when a snapshot lookup cannot be served or materialized."""


def _validate_rel_path(path: str) -> str:
    """Return ``path`` normalized, rejecting traversal outside the snapshot."""
    parts = Path(path).parts
    if not path or path.startswith("/") or ".." in parts or Path(path).is_absolute():
        raise SnapshotCacheError(f"invalid repository-relative path: {path!r}")
    return Path(*parts).as_posix()


class SnapshotCache:
    """TTL snapshot cache over the GitHub API helpers.

    One instance owns one deterministic snapshot directory derived from
    ``(root, owner, repo, ref)``; two instances pointing at the same root
    share the snapshot, which is what makes persistence testable.

    With ``upstream_check=True`` the explicit invalidation policy is enabled:
    the upstream commit SHA of ``ref`` and the fetch timestamp are recorded
    per ref, and every access of a TTL-fresh entry probes the remote SHA.
    A changed SHA (or an elapsed TTL) invalidates the whole snapshot and
    refetches the tree and cached files instead of serving stale content.
    """

    def __init__(self, root: PathLike, owner: str, repo: str, ref: str = "main", *,
                 ttl: float = DEFAULT_TTL,
                 get: Optional[gh.Get] = None,
                 base_url: str = gh.DEFAULT_BASE_URL,
                 raw_base_url: str = gh.DEFAULT_RAW_BASE_URL,
                 timeout: float = gh.DEFAULT_TIMEOUT,
                 headers: Optional[Dict[str, str]] = None,
                 clock: Callable[[], float] = time.time,
                 upstream_check: bool = False) -> None:
        if ttl <= 0:
            raise SnapshotCacheError(f"ttl must be positive, got {ttl!r}")
        self.root = Path(root)
        self.owner = owner
        self.repo = repo
        self.ref = ref
        self.ttl = float(ttl)
        self.upstream_check = bool(upstream_check)
        self.transport: gh.Get = get if get is not None else requests.get
        self.base_url = base_url
        self.raw_base_url = raw_base_url
        self.timeout = timeout
        self.headers = headers
        self.clock = clock
        self.snapshot_dir = self.root / f"{owner}__{repo}@{ref}"
        self._meta_dir = self.snapshot_dir / META_DIR
        self._index_path = self._meta_dir / INDEX_FILE
        self._ref_meta_path = self._meta_dir / REF_META_FILE
        self._last_response: Any = None

    # -- public lookups --------------------------------------------------

    def get_tree(self) -> List[Dict[str, Any]]:
        """Return the recursive git tree entries for ``ref``."""
        payload, _ = self._lookup(
            "tree", TREE_DOCUMENT, ENDPOINT_TREE, self._fetch_tree_document)
        return json.loads(payload)

    def get_directory(self, path: str = "") -> List[Dict[str, Any]]:
        """Return the contents listing of directory ``path`` ("" = repo root)."""
        if path:
            path = _validate_rel_path(path)
        rel = f"{CONTENTS_DIR}/{path or ROOT_LISTING}.json"
        payload, _ = self._lookup(
            f"contents:{path}", rel, ENDPOINT_CONTENTS,
            lambda: self._fetch_directory_document(path))
        return json.loads(payload)

    def get_file(self, path: str) -> bytes:
        """Return the raw bytes of repository file ``path``."""
        rel = _validate_rel_path(path)
        payload, _ = self._lookup(
            f"raw:{rel}", rel, ENDPOINT_RAW,
            lambda: gh.fetch_raw(self.owner, self.repo, rel, ref=self.ref,
                                 raw_base_url=self.raw_base_url, timeout=self.timeout,
                                 headers=self.headers, get=self._get))
        return payload

    def entry(self, key: str) -> Optional[Dict[str, Any]]:
        """Return the stored metadata for cache key ``key``, if any."""
        return self._load_index().get(key)

    def is_fresh(self, key: str) -> bool:
        """Return True when the entry for ``key`` exists and has not expired."""
        entry = self._load_index().get(key)
        if not entry:
            return False
        return self._is_fresh(entry, self.clock())

    def ref_state(self) -> Optional[Dict[str, Any]]:
        """Return the recorded per-ref invalidation state, if any.

        The state maps ``ref``, ``upstream_sha`` (the commit the ref pointed
        at when the snapshot was fetched) and ``fetched_at`` (the timestamp
        of that fetch). Returns ``None`` when nothing has been recorded yet.
        """
        meta = self._load_ref_meta()
        return meta or None

    def resolve_ref_sha(self) -> str:
        """Return the commit SHA the remote ``ref`` currently points at.

        Calls ``GET {base_url}/repos/{owner}/{repo}/commits/{ref}`` through
        the injectable transport. Raises :class:`SnapshotCacheError` (or a
        :class:`claudio.github_api_client.GitHubAPIError`) on failure; the
        invalidation policy treats any failure as "cannot tell" and keeps
        serving the TTL-fresh cache.
        """
        url = (f"{self.base_url.rstrip('/')}/repos/{self.owner}/{self.repo}"
               f"/commits/{quote(self.ref, safe='')}")
        response = gh._request(self._get, url, timeout=self.timeout,
                               headers=self.headers)
        payload = response.json()
        sha = payload.get("sha") if isinstance(payload, dict) else None
        if not isinstance(sha, str) or not sha:
            raise SnapshotCacheError(f"no commit sha for ref {self.ref!r} at {url}")
        return sha

    # -- eager prefetch ---------------------------------------------------------

    def prefetch(self, paths: Optional[List[str]] = None) -> Dict[str, Any]:
        """Materialize the tree and referenced file contents in one pass.

        Fetches the recursive tree once, then the raw bytes of every
        referenced file — all blob entries of the tree by default, or
        exactly ``paths`` when given — then derives the directory listings
        from the tree and materializes them locally (no contents-endpoint
        round-trip). Every fetch goes through the normal lookup path, so
        the TTL and the explicit SHA invalidation policy are honoured: a
        fresh snapshot is served with zero fetches, a stale one refetches
        exactly once.

        Returns a summary of what the pass did: the tree status
        (``"fetched"``/``"served"``), the tree entries themselves, the
        file paths fetched versus served from the snapshot, and the
        directories whose listings were (re)materialized.
        """
        tree_before = self.entry("tree")
        tree = self.get_tree()
        tree_after = self.entry("tree")
        tree_fetched = not (tree_before and tree_after
                            and tree_before.get("fetched_at") == tree_after.get("fetched_at"))

        if paths is None:
            targets = [str(item["path"]) for item in tree
                       if item.get("type") == "blob" and item.get("path")]
        else:
            targets = [str(path) for path in paths]

        files_fetched: List[str] = []
        files_served: List[str] = []
        for rel in targets:
            key = f"raw:{rel}"
            before = self.entry(key)
            self.get_file(rel)
            after = self.entry(key)
            if before and after and before.get("fetched_at") == after.get("fetched_at"):
                files_served.append(rel)
            else:
                files_fetched.append(rel)

        listings = self._materialize_directory_listings(tree)
        return {
            "tree": "fetched" if tree_fetched else "served",
            "entries": tree,
            "files_fetched": files_fetched,
            "files_served": files_served,
            "listings_materialized": listings,
        }

    def _materialize_directory_listings(self, tree: List[Dict[str, Any]]) -> List[str]:
        """Derive directory listings from the tree and store them locally.

        The recursive tree already contains every path, so the contents
        listings can be computed without any HTTP call and materialized
        under the same keys ``get_directory`` uses, letting later contents
        lookups be served from the snapshot. Entries already fresh in the
        index are left untouched; derived documents are flagged so they can
        be told apart from endpoint responses.
        """
        listings: Dict[str, List[Dict[str, Any]]] = {}
        for item in tree:
            path = str(item.get("path", ""))
            if not path:
                continue
            parent = posixpath.dirname(path)
            listings.setdefault(parent, []).append({
                "name": posixpath.basename(path),
                "path": path,
                "type": "dir" if item.get("type") == "tree" else "file",
                "sha": item.get("sha"),
                "size": item.get("size", 0),
            })

        now = self.clock()
        index = self._load_index()
        materialized: List[str] = []
        for dir_path in sorted(listings):
            key = f"contents:{dir_path}"
            rel = f"{CONTENTS_DIR}/{dir_path or ROOT_LISTING}.json"
            existing = index.get(key)
            if (existing and self._is_fresh(existing, now)
                    and (self.snapshot_dir / str(existing.get("path", ""))).is_file()):
                continue
            entries = sorted(listings[dir_path], key=lambda e: e["path"])
            payload = _canonical_json(entries)
            self._materialize(rel, payload)
            index[key] = {
                "endpoint": ENDPOINT_CONTENTS,
                "path": rel,
                "sha": hashlib.sha256(payload).hexdigest(),
                "etag": None,
                "fetched_at": now,
                "ttl": self.ttl,
                "derived": True,
            }
            materialized.append(dir_path)
        if materialized:
            self._save_index(index)
        return materialized

    # -- fetchers (exactly one HTTP call each) ----------------------------

    def _get(self, url: str, **kwargs: Any):
        response = self.transport(url, **kwargs)
        self._last_response = response
        return response

    def _fetch_tree_document(self) -> bytes:
        tree = gh.fetch_tree(self.owner, self.repo, self.ref,
                             base_url=self.base_url, timeout=self.timeout,
                             headers=self.headers, get=self._get)
        return _canonical_json(tree)

    def _fetch_directory_document(self, path: str) -> bytes:
        url = f"{self.base_url.rstrip('/')}/repos/{self.owner}/{self.repo}/contents"
        if path:
            url = f"{url}/{quote(path, safe='/')}"
        params = {"ref": self.ref} if self.ref else None
        response = gh._request(self._get, url, params=params,
                               timeout=self.timeout, headers=self.headers)
        payload = response.json()
        if not isinstance(payload, list):
            raise gh.GitHubAPIError(f"unexpected directory listing for {url}", url=url)
        return _canonical_json(payload)

    # -- core lookup / materialization -------------------------------------

    def _lookup(self, key: str, rel_path: str, endpoint: str,
                fetch: Callable[[], bytes]) -> Tuple[bytes, Dict[str, Any]]:
        now = self.clock()
        index = self._load_index()
        entry = index.get(key)
        probed_sha: Optional[str] = None
        if entry and self._is_fresh(entry, now):
            stale, probed_sha = self._check_upstream(index, now)
            if not stale:
                materialized = self.snapshot_dir / str(entry.get("path", ""))
                if entry.get("path") and materialized.is_file():
                    return materialized.read_bytes(), entry

        payload = fetch()
        etag = _etag_of(self._last_response)
        self._materialize(rel_path, payload)
        entry = {
            "endpoint": endpoint,
            "path": rel_path,
            "sha": hashlib.sha256(payload).hexdigest(),
            "etag": etag,
            "fetched_at": now,
            "ttl": self.ttl,
        }
        index[key] = entry
        self._save_index(index)
        self._record_upstream_sha(now, probed_sha)
        return payload, entry

    # -- explicit invalidation policy -----------------------------------------

    def _check_upstream(self, index: Dict[str, Any],
                        now: float) -> Tuple[bool, Optional[str]]:
        """Probe the remote ref SHA for a TTL-fresh entry.

        Returns ``(stale, current_sha)``. The snapshot is stale when the
        remote SHA differs from the recorded one: the whole index is then
        cleared and the read-only mirror purged, so no later lookup can
        serve stale tree/file content. When the policy is disabled the probe
        is skipped; when the probe fails the cache is kept (graceful
        degradation — inspection must not break on a flaky probe).
        """
        if not self.upstream_check:
            return False, None
        try:
            sha = self.resolve_ref_sha()
        except Exception:
            return False, None
        recorded = self._load_ref_meta().get("upstream_sha")
        if recorded and sha and recorded != sha:
            self._invalidate(index)
            return True, sha
        return False, sha

    def _invalidate(self, index: Dict[str, Any]) -> None:
        """Drop every cached entry and purge the materialized mirror."""
        index.clear()
        self._save_index(index)
        self._purge_mirror()

    def _purge_mirror(self) -> None:
        """Delete the read-only mirror (everything except ``.meta``)."""
        if not self.snapshot_dir.is_dir():
            return
        self.snapshot_dir.chmod(WRITE_DIR_MODE)
        for child in sorted(self.snapshot_dir.iterdir()):
            if child.name == META_DIR:
                continue
            if child.is_dir():
                child.chmod(WRITE_DIR_MODE)
                for dirpath, dirnames, filenames in os.walk(child):
                    for name in dirnames:
                        os.chmod(os.path.join(dirpath, name), WRITE_DIR_MODE)
                    for name in filenames:
                        os.chmod(os.path.join(dirpath, name), WRITE_FILE_MODE)
                shutil.rmtree(child)
            else:
                child.chmod(WRITE_FILE_MODE)
                child.unlink()

    def _record_upstream_sha(self, now: float,
                             known_sha: Optional[str] = None) -> None:
        """Persist the upstream commit SHA and fetch timestamp for ``ref``."""
        if not self.upstream_check:
            return
        sha = known_sha
        if sha is None:
            try:
                sha = self.resolve_ref_sha()
            except Exception:
                return
        self._save_ref_meta({
            "ref": self.ref,
            "upstream_sha": sha,
            "fetched_at": now,
        })

    def _is_fresh(self, entry: Dict[str, Any], now: float) -> bool:
        try:
            return now < float(entry["fetched_at"]) + float(entry["ttl"])
        except (KeyError, TypeError, ValueError):
            return False

    def _materialize(self, rel_path: str, data: bytes) -> Path:
        target = self.snapshot_dir / rel_path
        self.snapshot_dir.mkdir(parents=True, exist_ok=True)
        self._unseal(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        self._seal(target)
        return target

    def _mirror_dirs(self, target: Path) -> List[Path]:
        """Snapshot-contained directories from ``snapshot_dir`` down to target."""
        dirs: List[Path] = []
        current = target.parent
        while current != self.snapshot_dir and current.is_relative_to(self.snapshot_dir):
            dirs.append(current)
            current = current.parent
        return dirs  # deepest first

    def _unseal(self, target: Path) -> None:
        self.snapshot_dir.chmod(WRITE_DIR_MODE)
        for directory in reversed(self._mirror_dirs(target)):
            if directory.is_dir():
                directory.chmod(WRITE_DIR_MODE)
        if target.exists():
            target.chmod(WRITE_FILE_MODE)

    def _seal(self, target: Path) -> None:
        target.chmod(FILE_MODE)
        for directory in self._mirror_dirs(target):
            directory.chmod(DIR_MODE)

    # -- metadata index ------------------------------------------------------

    def _load_index(self) -> Dict[str, Any]:
        try:
            data = json.loads(self._index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_index(self, index: Dict[str, Any]) -> None:
        self._meta_dir.mkdir(parents=True, exist_ok=True)
        self._index_path.write_text(
            json.dumps(index, sort_keys=True, indent=2), encoding="utf-8")
        self._index_path.chmod(WRITE_FILE_MODE)

    def _load_ref_meta(self) -> Dict[str, Any]:
        try:
            data = json.loads(self._ref_meta_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def _save_ref_meta(self, meta: Dict[str, Any]) -> None:
        self._meta_dir.mkdir(parents=True, exist_ok=True)
        self._ref_meta_path.write_text(
            json.dumps(meta, sort_keys=True, indent=2), encoding="utf-8")
        self._ref_meta_path.chmod(WRITE_FILE_MODE)


def _canonical_json(payload: Any) -> bytes:
    return json.dumps(payload, sort_keys=True).encode("utf-8")


def _etag_of(response: Any) -> Optional[str]:
    headers = getattr(response, "headers", None)
    items = getattr(headers, "items", None)
    if items is None:
        return None
    for name, value in items():
        if str(name).lower() == "etag":
            return value
    return None
