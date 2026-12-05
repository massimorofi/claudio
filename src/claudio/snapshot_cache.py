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
    """

    def __init__(self, root: PathLike, owner: str, repo: str, ref: str = "main", *,
                 ttl: float = DEFAULT_TTL,
                 get: Optional[gh.Get] = None,
                 base_url: str = gh.DEFAULT_BASE_URL,
                 raw_base_url: str = gh.DEFAULT_RAW_BASE_URL,
                 timeout: float = gh.DEFAULT_TIMEOUT,
                 headers: Optional[Dict[str, str]] = None,
                 clock: Callable[[], float] = time.time) -> None:
        if ttl <= 0:
            raise SnapshotCacheError(f"ttl must be positive, got {ttl!r}")
        self.root = Path(root)
        self.owner = owner
        self.repo = repo
        self.ref = ref
        self.ttl = float(ttl)
        self.transport: gh.Get = get if get is not None else requests.get
        self.base_url = base_url
        self.raw_base_url = raw_base_url
        self.timeout = timeout
        self.headers = headers
        self.clock = clock
        self.snapshot_dir = self.root / f"{owner}__{repo}@{ref}"
        self._meta_dir = self.snapshot_dir / META_DIR
        self._index_path = self._meta_dir / INDEX_FILE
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
        if entry and self._is_fresh(entry, now):
            materialized = self.snapshot_dir / str(entry.get("path", ""))
            if entry.get("path") and materialized.is_file():
                return materialized.read_bytes(), entry

        payload = fetch()
        self._materialize(rel_path, payload)
        entry = {
            "endpoint": endpoint,
            "path": rel_path,
            "sha": hashlib.sha256(payload).hexdigest(),
            "etag": _etag_of(self._last_response),
            "fetched_at": now,
            "ttl": self.ttl,
        }
        index[key] = entry
        self._save_index(index)
        return payload, entry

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
