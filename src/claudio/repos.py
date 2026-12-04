"""Local checkout status helpers for the workspace inspection layer.

A "checkout" is a directory on disk that is expected to contain a copy of a
repository's working tree. Before reading files locally we must detect the
cases where the checkout cannot serve them:

* the directory does not exist at all (missing checkout), or
* the directory exists but holds no files (empty checkout — e.g. a bare
  clone whose working tree was never populated, or a freshly created
  directory that only ever held VCS metadata).

:func:`is_empty_checkout` answers that question; :func:`iter_local_files`
provides the canonical enumeration of user-visible files (VCS metadata such
as ``.git`` is excluded so local and remote views stay comparable).
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, List, Union

PathLike = Union[str, Path]

#: Directory names treated as VCS/working metadata, never user files.
IGNORED_DIRECTORIES = frozenset({".git", ".svn", ".hg"})


def checkout_exists(path: PathLike) -> bool:
    """Return True when ``path`` exists and is a directory."""
    return Path(path).is_dir()


def iter_local_files(path: PathLike,
                     ignored: Iterable[str] = IGNORED_DIRECTORIES) -> List[Path]:
    """Return the user-visible files under ``path``, sorted by relative path.

    Missing directories yield an empty list. Entries under any directory
    named in ``ignored`` (at any depth) are skipped.
    """
    root = Path(path)
    if not root.is_dir():
        return []
    ignored_set = set(ignored)
    files: List[Path] = []
    for candidate in root.rglob("*"):
        if not candidate.is_file():
            continue
        if ignored_set & set(candidate.relative_to(root).parts[:-1]):
            continue
        files.append(candidate)
    files.sort(key=lambda p: str(p.relative_to(root)))
    return files


def is_empty_checkout(path: PathLike,
                      ignored: Iterable[str] = IGNORED_DIRECTORIES) -> bool:
    """Return True when the local checkout is missing or holds no files.

    A directory that exists but contains no user-visible files (ignoring
    VCS metadata like ``.git``) counts as empty, so callers fall back to
    the remote source instead of reporting an empty tree.
    """
    return not iter_local_files(path, ignored=ignored)
