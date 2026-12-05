"""Workspace/repository inspection with a GitHub API fallback.

The inspection layer answers two questions for a repository checkout:

* what files does it contain (``list_tree``), and
* what are the contents of one of them (``read_file``).

Both are served from the local filesystem when the checkout is populated.
When the local checkout is missing or empty (the
:class:`claudio.workspace_state` detector reports ``MISSING``/``EMPTY``) the
same questions are answered remotely through
:mod:`claudio.github_api_client`, so callers never have to
care where the bytes came from: the result shape is identical for both
sources.

Result shapes
-------------

``list_tree``::

    {"source": "local" | "github",
     "root": "<path>" | "<owner>/<repo>@<ref>",
     "files": [{"path": "rel/path", "type": "file", "size": <int>}, ...]}

``read_file``::

    {"source": "local" | "github",
     "path": "rel/path",
     "content": "<decoded text>",
     "size": <byte length>}

A custom client (anything exposing ``fetch_repo`` / ``fetch_tree`` /
``fetch_contents`` with the :mod:`claudio.github_api_client` signatures) can
be injected through :class:`RemoteRepo`, which is also how tests mock the
remote source.

When a :class:`RemoteRepo` does not pin an explicit ``ref``, the fallback
first calls ``GET /repos/{owner}/{repo}`` and reads the ``default_branch``
field from that metadata response, then uses it for the subsequent
``GET /repos/{owner}/{repo}/git/trees/{branch}?recursive=1`` request. A
missing or failed default-branch lookup raises :class:`GitHubAPIError`
instead of silently assuming a branch name.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Protocol, Union

from . import github_api_client as gh
from . import workspace_state
from .repos import (
    IGNORED_DIRECTORIES,
    PathLike,
    iter_local_files,
)


def _fallback_needed(local_path: PathLike, ignored) -> bool:
    """True when the detector reports MISSING or EMPTY for ``local_path``."""
    return workspace_state.detect_workspace_state(
        local_path, ignored=ignored) is not workspace_state.WorkspaceState.POPULATED

SOURCE_LOCAL = "local"
SOURCE_GITHUB = "github"


class RemoteClient(Protocol):
    """Structural type for anything that can serve repo/tree/contents remotely."""

    def fetch_repo(self, owner: str, repo: str, **kwargs: Any) -> Dict[str, Any]:
        ...

    def fetch_tree(self, owner: str, repo: str, ref: str, **kwargs: Any) -> List[Dict[str, Any]]:
        ...

    def fetch_contents(self, owner: str, repo: str, path: str, ref: Optional[str] = None,
                       **kwargs: Any) -> Dict[str, Any]:
        ...


@dataclass
class RemoteRepo:
    """Coordinates of the GitHub repository backing a local checkout.

    ``ref`` pins the branch/tag/SHA to read remotely. When it is ``None``
    the branch is discovered lazily: the client's ``fetch_repo`` metadata
    response is queried for its ``default_branch`` field on first use and
    the result is cached in ``resolved_ref``.
    """

    owner: str
    repo: str
    ref: Optional[str] = None
    client: RemoteClient = gh
    request_kwargs: Dict[str, Any] = field(default_factory=dict)
    resolved_ref: Optional[str] = field(default=None, repr=False)

    def resolve_ref(self) -> str:
        """Return the ref to read, discovering ``default_branch`` if needed.

        Raises :class:`claudio.github_api_client.GitHubAPIError` when the
        repository metadata response does not carry a usable
        ``default_branch`` value.
        """
        if self.ref is not None:
            return self.ref
        if self.resolved_ref is None:
            fetch_repo = getattr(self.client, "fetch_repo", None)
            if fetch_repo is None:
                raise gh.GitHubAPIError(
                    f"cannot resolve default_branch for {self.owner}/{self.repo}: "
                    f"no ref is pinned and the remote client does not provide fetch_repo"
                )
            payload = fetch_repo(self.owner, self.repo, **self.request_kwargs)
            branch = payload.get("default_branch") if isinstance(payload, dict) else None
            if not isinstance(branch, str) or not branch:
                raise gh.GitHubAPIError(
                    f"repository metadata for {self.owner}/{self.repo} does not "
                    f"include a non-empty default_branch"
                )
            self.resolved_ref = branch
        return self.resolved_ref

    @property
    def root(self) -> str:
        ref = self.ref if self.ref is not None else self.resolved_ref
        return f"{self.owner}/{self.repo}@{ref}"


def _local_file_entries(local_path: PathLike, ignored: Iterable[str]) -> List[Dict[str, Any]]:
    root = Path(local_path)
    entries: List[Dict[str, Any]] = []
    for f in iter_local_files(root, ignored=ignored):
        try:
            size = f.stat().st_size
        except OSError:
            size = 0
        entries.append({
            "path": f.relative_to(root).as_posix(),
            "type": "file",
            "size": size,
        })
    return entries


def _remote_file_entries(remote: RemoteRepo) -> List[Dict[str, Any]]:
    ref = remote.resolve_ref()
    tree = remote.client.fetch_tree(remote.owner, remote.repo, ref,
                                    **remote.request_kwargs)
    entries: List[Dict[str, Any]] = []
    for item in tree:
        if item.get("type") != "blob":
            continue
        entries.append({
            "path": item.get("path", ""),
            "type": "file",
            "size": item.get("size", 0),
        })
    entries.sort(key=lambda entry: entry["path"])
    return entries


def list_tree(local_path: PathLike, remote: Optional[RemoteRepo] = None, *,
              ignored: Iterable[str] = IGNORED_DIRECTORIES) -> Dict[str, Any]:
    """Enumerate the repository's file tree.

    Reads the local checkout when it holds files; otherwise (missing or
    empty checkout) falls back to ``remote`` when one is configured. The
    returned shape is identical in both cases.
    """
    if remote is not None and _fallback_needed(local_path, ignored):
        files = _remote_file_entries(remote)
        return {
            "source": SOURCE_GITHUB,
            "root": remote.root,
            "files": files,
        }
    return {
        "source": SOURCE_LOCAL,
        "root": str(local_path),
        "files": _local_file_entries(local_path, ignored),
    }


def read_file(local_path: PathLike, rel_path: str,
              remote: Optional[RemoteRepo] = None, *,
              ignored: Iterable[str] = IGNORED_DIRECTORIES) -> Dict[str, Any]:
    """Read one file from the checkout, falling back to the remote source.

    Raises :class:`FileNotFoundError` when the file is absent from the
    local checkout or from the remote repository, regardless of source.
    """
    if remote is not None and _fallback_needed(local_path, ignored):
        ref = remote.resolve_ref()
        try:
            payload = remote.client.fetch_contents(remote.owner, remote.repo,
                                                   rel_path, ref=ref,
                                                   **remote.request_kwargs)
        except gh.GitHubNotFoundError as exc:
            raise FileNotFoundError(f"No such file in {remote.root}: {rel_path}") from exc
        content = payload.get("content", "")
        return {
            "source": SOURCE_GITHUB,
            "path": rel_path,
            "content": content,
            "size": len(content.encode("utf-8")),
        }

    root = Path(local_path)
    target = (root / rel_path).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError:
        raise FileNotFoundError(f"No such file: {rel_path}")
    if not target.is_file():
        raise FileNotFoundError(f"No such file: {rel_path}")
    raw = target.read_bytes()
    return {
        "source": SOURCE_LOCAL,
        "path": rel_path,
        "content": raw.decode("utf-8", errors="replace"),
        "size": len(raw),
    }
