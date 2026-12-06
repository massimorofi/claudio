"""Workspace-binding guard for code-graph ``recent_changes`` results.

Why this exists
---------------
The code-graph server's ``recent_changes`` analysis reports file paths as
they were recorded when the index was built. Those paths are historical:
they can point at checkouts that were since removed, at other worktrees or
machines, or at scopes that are not part of the current workspace. A
consumer that treats such a path as readable invents evidence about files
that are not there.

Audit note: no shipped code in this repository consumed ``recent_changes``
results before this module (the string appeared nowhere in the tree). This
module is therefore the guard *every* consumer must pass results through
before treating a reported path as usable, and it is wired into the
workspace consumption path: :meth:`claudio.exploration.WorkspaceExplorer.guard_recent_changes`
and :func:`claudio.exploration.guard_recent_changes_for_workspace` bind the
current workspace root, the code-graph workspace ``repos``/``scopes``
records and the explorer's own filesystem/remote existence check:

1. the path is cross-checked against the repositories/scopes the
   workspace layer reports as bound to the current workspace (the shape
   returned by the code-graph server's workspace ``repos``/``scopes``
   calls);
2. a bound path is verified to exist on the current filesystem;
3. anything not bound to the current workspace is skipped or flagged --
   never assumed accessible.

Fail-safe rule, enforced throughout: malformed entries, unreported scopes
and missing paths all degrade to "not usable". The guard never raises and
never guesses.

Public API
----------
``RecentChangeDecision``  per-entry verdict (bound / exists / usable / reason)
``guard_recent_changes``  filter a recent_changes payload against scopes
``usable_paths``          convenience: resolved usable path strings
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterable, List, Optional, Union

__all__ = [
    "REASON_BOUND_AND_PRESENT",
    "REASON_UNBOUND",
    "REASON_MISSING",
    "REASON_NO_PATH",
    "RecentChangeDecision",
    "guard_recent_changes",
    "usable_paths",
]

#: Entry is inside a current workspace scope and present on disk.
REASON_BOUND_AND_PRESENT = "bound to a current workspace scope and present on the filesystem"
#: Entry points outside every registered scope (historical/foreign path).
REASON_UNBOUND = "path is not bound to any current workspace scope"
#: Entry is inside a scope but the file is not on the current filesystem.
REASON_MISSING = "bound path does not exist on the current filesystem"
#: Entry carries no usable path value at all.
REASON_NO_PATH = "entry carries no usable path"

#: Keys a recent_changes payload may store its entry list under.
_PAYLOAD_LIST_KEYS = ("recent_changes", "changes", "entries", "results", "items", "files")
#: Keys an individual entry may store its path under.
_ENTRY_PATH_KEYS = ("path", "file", "filename")
#: Keys a scope record may store its root directory under.
_SCOPE_PATH_KEYS = ("path", "root", "checkout", "directory")

PathLike = Union[str, "os.PathLike[str]"]


@dataclass(frozen=True)
class RecentChangeDecision:
    """The verdict for one reported path, with the evidence behind it.

    ``entry`` echoes the original payload item so callers can keep their own
    shape; ``resolved`` is the filesystem path the verdict was made against
    (empty when no candidate could be built).
    """

    path: str
    resolved: str
    bound: bool
    exists: bool
    usable: bool
    reason: str
    entry: Any = None


def _normalise(text: Any) -> str:
    """Lexical normalisation to forward slashes; no filesystem access."""
    return str(text or "").strip().replace("\\", "/")


def _entry_path(entry: Any) -> str:
    """Extract the reported path from an entry; "" when there is none."""
    if isinstance(entry, str):
        return _normalise(entry)
    if isinstance(entry, dict):
        for key in _ENTRY_PATH_KEYS:
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                return _normalise(value)
    return ""


def _scope_root(scope: Any) -> str:
    """Extract a scope's root directory; "" when the record is unusable."""
    if isinstance(scope, dict):
        for key in _SCOPE_PATH_KEYS:
            value = scope.get(key)
            if isinstance(value, str) and value.strip():
                return _normalise(value)
    elif isinstance(scope, (str, os.PathLike)):
        return _normalise(scope)
    return ""


def _scope_roots(scopes: Optional[Iterable[Any]]) -> List[str]:
    """Normalised absolute roots of the current workspace's scopes."""
    roots: List[str] = []
    for scope in scopes or ():
        root = _scope_root(scope)
        if not root:
            continue
        absolute = os.path.normpath(root if root.startswith("/") else os.path.abspath(root))
        if absolute not in roots:
            roots.append(absolute)
    return roots


def _contains(root: str, candidate: str) -> bool:
    """True when ``candidate`` is ``root`` itself or below it."""
    return candidate == root or candidate.startswith(root.rstrip("/") + "/")


def _entries_from(result: Any) -> List[Any]:
    """Coerce a recent_changes payload into its entry list."""
    if isinstance(result, (list, tuple)):
        return list(result)
    if isinstance(result, dict):
        for key in _PAYLOAD_LIST_KEYS:
            value = result.get(key)
            if isinstance(value, (list, tuple)):
                return list(value)
        if _entry_path(result):
            return [result]
    return []


def _candidates(path: str, roots: List[str]) -> List[str]:
    """Filesystem candidates for a reported path, in report order.

    Absolute paths stand alone (their scope membership is decided by
    containment); relative paths are interpreted inside every scope root.
    """
    if path.startswith("/"):
        return [os.path.normpath(path)]
    return [os.path.normpath(os.path.join(root, path)) for root in roots]


def decide(entry: Any,
           scopes: Optional[Iterable[Any]],
           *,
           exists: Optional[Callable[[str], bool]] = None) -> RecentChangeDecision:
    """Judge one recent_changes entry against the current workspace scopes."""
    check = exists or os.path.exists
    roots = _scope_roots(scopes)
    path = _entry_path(entry)
    if not path:
        return RecentChangeDecision(path="", resolved="", bound=False,
                                    exists=False, usable=False,
                                    reason=REASON_NO_PATH, entry=entry)

    candidates = _candidates(path, roots)
    if path.startswith("/"):
        bound = any(_contains(root, candidate) for root in roots for candidate in candidates)
    else:
        bound = bool(roots)

    if not bound:
        return RecentChangeDecision(path=path, resolved=candidates[0] if candidates else "",
                                    bound=False, exists=False, usable=False,
                                    reason=REASON_UNBOUND, entry=entry)

    present = [candidate for candidate in candidates if check(candidate)]
    if not present:
        return RecentChangeDecision(path=path, resolved=candidates[0] if candidates else "",
                                    bound=True, exists=False, usable=False,
                                    reason=REASON_MISSING, entry=entry)

    return RecentChangeDecision(path=path, resolved=present[0], bound=True,
                                exists=True, usable=True,
                                reason=REASON_BOUND_AND_PRESENT, entry=entry)


def guard_recent_changes(result: Any,
                         scopes: Optional[Iterable[Any]],
                         *,
                         exists: Optional[Callable[[str], bool]] = None) -> Dict[str, Any]:
    """Filter a recent_changes payload down to workspace-bound, existing paths.

    ``result`` is the raw payload (a list of entries, or a dict carrying the
    list under one of the usual keys). ``scopes`` is the collection of
    repository/scope records the workspace layer reports as bound to the
    current workspace -- plain path strings or dicts with a path-ish key.

    Returns ``{"checked": int, "usable": [entry, ...], "rejected":
    [RecentChangeDecision, ...]}``: usable entries keep their original shape
    and order; every skipped entry is flagged with its verdict and reason.
    An empty or missing ``scopes`` binds nothing, so everything is rejected
    rather than assumed accessible. Never raises.
    """
    entries = _entries_from(result)
    usable: List[Any] = []
    rejected: List[RecentChangeDecision] = []
    for entry in entries:
        decision = decide(entry, scopes, exists=exists)
        if decision.usable:
            usable.append(entry)
        else:
            rejected.append(decision)
    return {"checked": len(entries), "usable": usable, "rejected": rejected}


def usable_paths(result: Any,
                 scopes: Optional[Iterable[Any]],
                 *,
                 exists: Optional[Callable[[str], bool]] = None) -> List[str]:
    """Resolved filesystem paths of the usable entries, in report order."""
    guard = guard_recent_changes(result, scopes, exists=exists)
    paths: List[str] = []
    for entry in guard["usable"]:
        decision = decide(entry, scopes, exists=exists)
        paths.append(decision.resolved)
    return paths
