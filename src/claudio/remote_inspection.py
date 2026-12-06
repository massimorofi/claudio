"""Remote-inspection mode with an eager snapshot prefetch pass.

When a workspace is bare/empty and inspection falls back to the GitHub
API, every grounding call used to issue its own round-trip: one request
per tree listing, one per contents lookup and one per raw file read.
:class:`RemoteInspectionSession` turns that around: entering remote
inspection mode runs a single prefetch pass
(:meth:`claudio.snapshot_cache.SnapshotCache.prefetch`) that eagerly
materializes the repository tree and the referenced file contents into
the snapshot cache, deriving the directory listings locally from the
tree. Every later tree, contents and raw lookup is then served from the
local snapshot with zero additional network calls.

The pass honours the snapshot cache's invalidation policy: with
``upstream_check=True`` the recorded upstream commit SHA and the TTL are
checked before anything is served, so a session started against a stale
snapshot refetches exactly once instead of grounding plans on stale
content, while a fresh snapshot is reused with no fetches at all.

The HTTP transport is injectable (``get=``, same contract as
:mod:`claudio.github_api_client`) so tests can mock the network without
monkeypatching.
"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from . import github_api_client as gh
from .snapshot_cache import DEFAULT_TTL, SnapshotCache

__all__ = ["RemoteInspectionSession", "start_remote_inspection"]


class RemoteInspectionSession:
    """One remote-inspection session backed by a prefetched snapshot.

    Constructing the session *is* entering remote-inspection mode: the
    tree and the referenced file contents are materialized into the
    snapshot cache immediately (one tree fetch plus one raw fetch per
    referenced file; directory listings are derived from the tree with
    no contents-endpoint request). The grounding lookups below are then
    served from the snapshot while it is fresh.
    """

    def __init__(self, snapshot_root: Any, owner: str, repo: str,
                 ref: str = "main", *,
                 referenced_paths: Optional[List[str]] = None,
                 ttl: float = DEFAULT_TTL,
                 get: Optional[gh.Get] = None,
                 base_url: str = gh.DEFAULT_BASE_URL,
                 raw_base_url: str = gh.DEFAULT_RAW_BASE_URL,
                 timeout: float = gh.DEFAULT_TIMEOUT,
                 headers: Optional[Dict[str, str]] = None,
                 clock: Callable[[], float] = time.time,
                 upstream_check: bool = False) -> None:
        self.cache = SnapshotCache(snapshot_root, owner, repo, ref, ttl=ttl,
                                   get=get, base_url=base_url,
                                   raw_base_url=raw_base_url, timeout=timeout,
                                   headers=headers, clock=clock,
                                   upstream_check=upstream_check)
        self.prefetch = self.cache.prefetch(referenced_paths)
        self._tree: List[Dict[str, Any]] = self.prefetch["entries"]

    # -- grounding lookups, served from the snapshot ------------------------

    def list_tree(self) -> List[Dict[str, Any]]:
        """Return the recursive tree entries (snapshot-served)."""
        return list(self._tree)

    def list_dir(self, path: str = "") -> List[Dict[str, Any]]:
        """Return the contents listing of ``path`` from the snapshot."""
        return self.cache.get_directory(path)

    def lookup(self, path: str) -> Dict[str, Any]:
        """Return metadata for ``path``, derived from the snapshot tree."""
        path = str(path).strip("/")
        for item in self._tree:
            if item.get("path") == path:
                return {
                    "path": path,
                    "exists": True,
                    "type": "dir" if item.get("type") == "tree" else "file",
                    "size": item.get("size", 0),
                }
        return {"path": path, "exists": False, "type": None, "size": 0}

    def read_file(self, path: str) -> bytes:
        """Return the raw bytes of ``path`` from the snapshot."""
        return self.cache.get_file(path)


def start_remote_inspection(snapshot_root: Any, owner: str, repo: str,
                            ref: str = "main", **kwargs: Any) -> RemoteInspectionSession:
    """Enter remote-inspection mode: build the session and prefetch eagerly.

    ``referenced_paths`` (keyword) restricts the eager file fetches to the
    given repository-relative paths; by default every blob in the tree is
    materialized. All remaining keyword arguments are forwarded to
    :class:`RemoteInspectionSession`.
    """
    return RemoteInspectionSession(snapshot_root, owner, repo, ref, **kwargs)
