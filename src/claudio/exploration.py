"""Filesystem/exploration entry points with a transparent GitHub fallback.

This module is the single wiring point between the workspace-state detector
(:mod:`claudio.workspace_state`) and the GitHub API inspection client
(:class:`claudio.github_api_client.GitHubInspectionClient`). Callers use the
same three entry points regardless of where the bytes come from:

* :meth:`WorkspaceExplorer.list_dir` — directory listing
* :meth:`WorkspaceExplorer.lookup` — path lookup (stat-like metadata)
* :meth:`WorkspaceExplorer.read_file` — file content
* :meth:`WorkspaceExplorer.guard_recent_changes` — filter code-graph
  ``recent_changes`` results: a reported path is only usable when it is
  bound to a current workspace scope and exists on the current filesystem
  (see :mod:`claudio.recent_changes`)

Selection rule
--------------

On construction the workspace path is classified with
:func:`claudio.workspace_state.detect`:

* ``POPULATED`` (or missing remote identity) -> mode ``local``: every call is
  served from the local filesystem, no HTTP request is ever made;
* ``MISSING`` / ``EMPTY`` with a resolvable ``origin`` remote -> mode
  ``remote_fallback``: listing is served from the recursive git tree
  endpoint, path lookup from the contents endpoint and file reads from
  raw.githubusercontent.com.

The selected mode is reported on every result (``"mode"`` key), exposed via
:attr:`WorkspaceExplorer.mode` and :func:`session_mode`, and logged **once
per session** per distinct mode so the planner and the logs make the
strategy visible without re-logging on every call.

The HTTP transport is injectable (``get=``) and forwarded to the inspection
client, which is how tests mock the network.
"""

from __future__ import annotations

import logging
import os
import posixpath
from pathlib import Path
from typing import Any, Dict, List, Optional

from . import recent_changes as _recent_changes
from . import workspace_state
from .github_api_client import (
    DEFAULT_BASE_URL,
    DEFAULT_RAW_BASE_URL,
    Get,
    GitHubInspectionClient,
    GitHubNotFoundError,
)
from .repos import IGNORED_DIRECTORIES, PathLike

__all__ = [
    "MODE_LOCAL",
    "MODE_REMOTE_FALLBACK",
    "WorkspaceExplorer",
    "guard_recent_changes_for_workspace",
    "open_workspace",
    "session_mode",
    "logged_modes",
    "reset_session",
]

MODE_LOCAL = "local"
MODE_REMOTE_FALLBACK = "remote_fallback"

logger = logging.getLogger("claudio.exploration")

_session: Dict[str, Any] = {"mode": None, "logged": set()}


def session_mode() -> Optional[str]:
    """The mode selected by the most recent workspace decision (or None)."""
    return _session["mode"]


def logged_modes() -> frozenset:
    """Modes already surfaced in the log during this session."""
    return frozenset(_session["logged"])


def reset_session() -> None:
    """Forget the session's mode history (tests, or a new planner session)."""
    _session["mode"] = None
    _session["logged"] = set()


def _record_mode(mode: str, detail: str) -> None:
    _session["mode"] = mode
    if mode not in _session["logged"]:
        _session["logged"].add(mode)
        logger.info("exploration mode selected: %s (%s)", mode, detail)


def _normalize(rel: str) -> str:
    """Normalize a relative path: no leading/trailing slashes, no ``./``."""
    cleaned = posixpath.normpath(str(rel).replace("\\", "/").strip())
    if cleaned in (".", ""):
        return ""
    if cleaned.startswith("../") or cleaned == "..":
        raise ValueError(f"path escapes the workspace: {rel!r}")
    return cleaned


class WorkspaceExplorer:
    """Listing, path lookup and file reads for one workspace path.

    The local/remote decision is taken once, from the workspace-state
    detector; every entry point then serves from the chosen source with an
    identical result shape (``"mode"`` included) so callers stay
    source-agnostic.
    """

    def __init__(self, root: PathLike, *,
                 remote_url: Optional[str] = None,
                 ref: Optional[str] = None,
                 token: Optional[str] = None,
                 base_url: str = DEFAULT_BASE_URL,
                 raw_base_url: str = DEFAULT_RAW_BASE_URL,
                 get: Optional[Get] = None,
                 ignored=IGNORED_DIRECTORIES) -> None:
        self.root = Path(root)
        self.ignored = frozenset(ignored)
        self.status = workspace_state.detect(self.root, remote_url=remote_url)
        identity = self.status.repo
        if self.status.should_use_remote_fallback and identity is not None:
            self.mode = MODE_REMOTE_FALLBACK
            self.client: Optional[GitHubInspectionClient] = GitHubInspectionClient(
                identity.owner, identity.name, ref or identity.ref,
                token=token, base_url=base_url, raw_base_url=raw_base_url,
                get=get)
            detail = f"workspace {self.status.state.value} -> {identity}"
        else:
            self.mode = MODE_LOCAL
            self.client = None
            detail = f"workspace {self.status.state.value} at {self.root}"
        _record_mode(self.mode, detail)

    # -- listing ---------------------------------------------------------------

    def list_dir(self, rel: str = "") -> Dict[str, Any]:
        """List the entries of directory ``rel`` (root when empty)."""
        rel = _normalize(rel)
        if self.client is not None:
            entries = self._remote_list(rel)
        else:
            entries = self._local_list(rel)
        return {"mode": self.mode, "path": rel, "entries": entries}

    def _local_list(self, rel: str) -> List[Dict[str, Any]]:
        target = self.root / rel if rel else self.root
        if not target.is_dir():
            raise NotADirectoryError(f"No such directory: {rel or '.'}")
        entries: List[Dict[str, Any]] = []
        for child in sorted(target.iterdir(), key=lambda p: p.name):
            if child.name in self.ignored:
                continue
            entries.append({
                "name": child.name,
                "path": posixpath.join(rel, child.name) if rel else child.name,
                "type": "dir" if child.is_dir() else "file",
                "size": child.stat().st_size if child.is_file() else 0,
            })
        return entries

    def _remote_list(self, rel: str) -> List[Dict[str, Any]]:
        assert self.client is not None
        entries: List[Dict[str, Any]] = []
        for item in self.client.list_tree():
            path = item.get("path", "")
            parent = posixpath.dirname(path)
            if parent != rel:
                continue
            entries.append({
                "name": posixpath.basename(path),
                "path": path,
                "type": "dir" if item.get("type") == "tree" else "file",
                "size": item.get("size", 0),
            })
        entries.sort(key=lambda entry: entry["path"])
        return entries

    # -- path lookup -------------------------------------------------------------

    def lookup(self, rel: str) -> Dict[str, Any]:
        """Return metadata for ``rel``; ``exists`` is False when absent."""
        rel = _normalize(rel)
        if self.client is None:
            target = self.root / rel if rel else self.root
            exists = target.exists()
            return {
                "mode": self.mode,
                "path": rel,
                "exists": exists,
                "type": ("dir" if target.is_dir()
                         else "file" if target.is_file() else None),
                "size": target.stat().st_size if target.is_file() else 0,
            }
        assert self.client is not None
        try:
            payload = self.client.get_contents(rel)
        except GitHubNotFoundError:
            return {"mode": self.mode, "path": rel, "exists": False,
                    "type": None, "size": 0}
        kind = payload.get("type")
        return {
            "mode": self.mode,
            "path": rel,
            "exists": True,
            "type": "dir" if kind == "dir" else "file",
            "size": payload.get("size", 0),
        }

    # -- file reads --------------------------------------------------------------

    def read_file(self, rel: str) -> Dict[str, Any]:
        """Return the text content of ``rel`` from the selected source."""
        rel = _normalize(rel)
        if self.client is None:
            target = self.root / rel
            if not target.is_file():
                raise FileNotFoundError(f"No such file: {rel}")
            raw = target.read_bytes()
            return {"mode": self.mode, "path": rel,
                    "content": raw.decode("utf-8", errors="replace"),
                    "size": len(raw)}
        assert self.client is not None
        try:
            text = self.client.get_raw_text(rel)
        except GitHubNotFoundError as exc:
            raise FileNotFoundError(f"No such file in remote: {rel}") from exc
        return {"mode": self.mode, "path": rel, "content": text,
                "size": len(text.encode("utf-8"))}

    # -- code-graph recent_changes guard -----------------------------------------

    def _candidate_exists(self, candidate: str) -> bool:
        """Existence of a resolved absolute path, served by the selected source.

        Paths inside this workspace are checked through the source that
        actually serves it (filesystem stat in ``local`` mode, the contents
        endpoint in ``remote_fallback`` mode). Paths inside an additional
        declared scope (a sibling repository reported by the code-graph
        workspace layer) are checked directly on the current filesystem.
        """
        try:
            rel = posixpath.relpath(str(candidate), str(self.root))
        except ValueError:
            return False
        if rel == ".." or rel.startswith("../"):
            return os.path.exists(candidate)
        try:
            return bool(self.lookup(rel).get("exists"))
        except (ValueError, NotADirectoryError, FileNotFoundError):
            return False

    def guard_recent_changes(self,
                             result: Any,
                             scopes: Optional[Any] = None) -> Dict[str, Any]:
        """Filter a code-graph ``recent_changes`` payload against this workspace.

        This is the consumer-side guard every caller must pass
        ``recent_changes`` results through before treating a reported path
        as usable. Each entry is cross-checked against the scopes bound to
        the current workspace -- this explorer's root plus any repository/
        scope records reported by the code-graph workspace ``repos``/
        ``scopes`` calls (plain path strings or dicts with a path-ish key)
        -- and a bound path is then verified to exist on the current
        filesystem (or remote source, in fallback mode). Paths not bound to
        the current workspace are skipped and flagged in ``rejected``, never
        assumed accessible. Returns the
        :func:`claudio.recent_changes.guard_recent_changes` verdict dict
        (``checked`` / ``usable`` / ``rejected``).
        """
        bound: List[Any] = [str(self.root)]
        if scopes:
            bound.extend(list(scopes))
        return _recent_changes.guard_recent_changes(result, bound,
                                                    exists=self._candidate_exists)


def open_workspace(root: PathLike, **kwargs: Any) -> WorkspaceExplorer:
    """Build a :class:`WorkspaceExplorer` for ``root`` (detector decides mode)."""
    return WorkspaceExplorer(root, **kwargs)


def guard_recent_changes_for_workspace(root: PathLike,
                                       result: Any,
                                       scopes: Optional[Any] = None,
                                       **kwargs: Any) -> Dict[str, Any]:
    """One-shot guard for a ``recent_changes`` payload against a workspace.

    Opens the workspace at ``root`` (detector picks local vs remote
    fallback) and filters ``result`` through
    :meth:`WorkspaceExplorer.guard_recent_changes`, cross-checking every
    reported path against the workspace scope plus ``scopes`` (the
    code-graph workspace ``repos``/``scopes`` records) and verifying
    existence on the current filesystem before anything is treated as
    usable.
    """
    return WorkspaceExplorer(root, **kwargs).guard_recent_changes(result, scopes)
