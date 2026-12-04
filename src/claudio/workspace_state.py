"""Workspace-state detection for the exploration layer.

Exploration code repeatedly needs the same answer about a configured
workspace/repository path: *can I read it locally, or must I go to the
remote?* This module turns that question into a single, non-re-implementable
check.

Given a path it classifies the workspace into one of three states
(:class:`WorkspaceState`):

``MISSING``
    the path does not exist on disk at all;
``EMPTY``
    the path exists but holds no user-visible files once VCS metadata such
    as ``.git`` is ignored (a bare/never-populated checkout);
``POPULATED``
    the path exists and contains at least one user-visible file.

The classification drives :attr:`WorkspaceStatus.should_use_remote_fallback`
— ``True`` for ``MISSING`` and ``EMPTY``, ``False`` for ``POPULATED`` — and
the resolved repository identity (:class:`RepoIdentity`: ``owner``, ``name``
and default ``ref``) parsed from the configured ``origin`` remote, so
downstream code never re-implements either the emptiness check or the
remote-URL parsing.

The emptiness logic deliberately reuses :mod:`claudio.repos` so local/remote
views stay comparable with the rest of the inspection layer.
"""

from __future__ import annotations

import configparser
import re
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Optional, Union
from urllib.parse import parse_qs, urlparse

from .repos import IGNORED_DIRECTORIES, PathLike, iter_local_files

__all__ = [
    "WorkspaceState",
    "RepoIdentity",
    "WorkspaceStatus",
    "detect_workspace_state",
    "parse_repo_identity",
    "detect",
    "should_use_remote_fallback",
]

#: Repository identity used when a remote carries no explicit ref.
DEFAULT_REF = "main"

# scp-style remotes: ``[user@]host:path`` (no ``://`` scheme).
_SCP_STYLE = re.compile(r"^(?:(?P<user>[^@/:]+)@)?(?P<host>[^:/]+):(?P<path>.+)$")


class WorkspaceState(str, Enum):
    """How populated a configured workspace path currently is."""

    MISSING = "missing"
    EMPTY = "empty"
    POPULATED = "populated"


@dataclass(frozen=True)
class RepoIdentity:
    """Owner/name plus default ref of the repository behind a remote URL."""

    owner: str
    name: str
    ref: str = DEFAULT_REF

    @property
    def full_name(self) -> str:
        """Canonical ``owner/name`` identifier."""
        return f"{self.owner}/{self.name}"

    def __str__(self) -> str:
        return f"{self.full_name}@{self.ref}"


@dataclass(frozen=True)
class WorkspaceStatus:
    """Result of inspecting a workspace path."""

    path: Path
    state: WorkspaceState
    repo: Optional[RepoIdentity] = None

    @property
    def should_use_remote_fallback(self) -> bool:
        """True when the local checkout cannot serve files (missing/empty)."""
        return self.state in (WorkspaceState.MISSING, WorkspaceState.EMPTY)

    @property
    def exists(self) -> bool:
        return self.state is not WorkspaceState.MISSING


def detect_workspace_state(path: PathLike,
                           ignored=IGNORED_DIRECTORIES) -> WorkspaceState:
    """Classify ``path`` as MISSING, EMPTY or POPULATED.

    VCS metadata directories (``.git`` and friends) are ignored, so a
    directory that holds only ``.git`` is reported as EMPTY rather than
    POPULATED.
    """
    root = Path(path)
    if not root.is_dir():
        return WorkspaceState.MISSING
    if not iter_local_files(root, ignored=ignored):
        return WorkspaceState.EMPTY
    return WorkspaceState.POPULATED


def _split_repo_path(raw_path: str) -> list:
    """Return the non-empty path segments, dropping a trailing ``.git``."""
    cleaned = raw_path.strip().strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[: -len(".git")]
    return [segment for segment in cleaned.split("/") if segment]


def _extract_ref(url: str) -> "tuple[str, Optional[str]]":
    """Split an optional ref (``?ref=`` query or ``#fragment``) off ``url``.

    Returns ``(url_without_ref, ref_or_None)``.
    """
    fragment: Optional[str] = None
    if "#" in url:
        url, fragment = url.split("#", 1)
        fragment = fragment or None

    query_ref: Optional[str] = None
    if "?" in url:
        base, _, query = url.partition("?")
        values = parse_qs(query).get("ref")
        if values and values[0]:
            query_ref = values[0]
        url = base

    return url, (query_ref or fragment)


def parse_repo_identity(remote_url: str,
                        default_ref: str = DEFAULT_REF) -> RepoIdentity:
    """Parse ``owner``/``name``/``ref`` from a git remote URL.

    Understands the common remote shapes::

        https://github.com/owner/name.git
        http://github.com/owner/name
        ssh://git@github.com/owner/name.git
        git@github.com:owner/name.git
        git://github.com/owner/name

    The default ref is ``default_ref`` unless the URL carries one as a
    ``?ref=`` query parameter or a ``#fragment``. For hosts with nested
    groups (e.g. GitLab) the last two path segments are used as
    ``owner``/``name``.

    Raises :class:`ValueError` when the URL does not contain an
    ``owner/name`` pair.
    """
    if not remote_url or not remote_url.strip():
        raise ValueError("empty remote URL")

    url, ref = _extract_ref(remote_url.strip())

    if "://" in url:
        parsed = urlparse(url)
        raw_path = parsed.path
    else:
        match = _SCP_STYLE.match(url)
        if match:
            raw_path = match.group("path")
        else:
            raw_path = url

    segments = _split_repo_path(raw_path)
    if len(segments) < 2:
        raise ValueError(f"could not parse owner/name from remote URL: {remote_url!r}")

    owner, name = segments[-2], segments[-1]
    return RepoIdentity(owner=owner, name=name, ref=ref or default_ref)


def _read_origin_url(path: PathLike) -> Optional[str]:
    """Return the ``origin`` remote URL recorded in ``path/.git/config``."""
    git_dir = Path(path) / ".git"
    config_file = git_dir / "config" if git_dir.is_dir() else None
    if config_file is None or not config_file.is_file():
        return None
    parser = configparser.ConfigParser()
    try:
        parser.read(config_file, encoding="utf-8")
    except configparser.Error:
        return None
    for section in parser.sections():
        if section.replace(" ", "").lower() == 'remote"origin"':
            url = parser.get(section, "url", fallback=None)
            if url:
                return url.strip()
    return None


def detect(path: PathLike,
           remote_url: Optional[str] = None,
           default_ref: str = DEFAULT_REF) -> WorkspaceStatus:
    """Inspect ``path`` and resolve its repository identity.

    ``remote_url`` is the configured ``origin`` remote; when omitted it is
    read from ``path/.git/config`` if present. The returned
    :class:`WorkspaceStatus` carries the state, the resolved
    :class:`RepoIdentity` (or ``None`` when no remote is known) and the
    ``should_use_remote_fallback`` decision, so callers never re-implement
    the check.
    """
    state = detect_workspace_state(path)
    url = remote_url or _read_origin_url(path)
    repo: Optional[RepoIdentity] = None
    if url:
        repo = parse_repo_identity(url, default_ref=default_ref)
    return WorkspaceStatus(path=Path(path), state=state, repo=repo)


def should_use_remote_fallback(path: PathLike,
                               ignored=IGNORED_DIRECTORIES) -> bool:
    """Convenience boolean: True when ``path`` is missing or empty."""
    return detect_workspace_state(path, ignored=ignored) is not WorkspaceState.POPULATED
