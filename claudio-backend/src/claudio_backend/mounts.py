"""On-demand bind-mounting of host workspace directories.

When the backend runs inside a container, a workspace path chosen by a client
(the VS Code extension sends the open folder's path on the *host*) does not
exist inside the container unless it was bind-mounted at deploy time — which
only works for directories known in advance. With
``agent.workspace_auto_mount`` enabled, a missing workspace is mounted **when
the session is created**, from a host-filesystem mirror
(``agent.workspace_host_mirror``, e.g. ``/host``) into the container at the
same absolute path, so the agent sees exactly the path the user sees in their
editor, for any directory on the host.

The mount is performed via ``sudo mount --bind`` (the backend process runs as
the unprivileged ``claudio`` user; the image grants that user a narrow
sudoers rule and the container gets CAP_SYS_ADMIN). Mounts live in the
container's own mount namespace: they are private to this container and
disappear when it is restarted or recreated — which is why the resume path
re-runs this check before trusting a stored workspace, and why an existing
but *empty* directory whose host-mirror counterpart has content is treated
as a leftover mountpoint and re-mounted.

A workspace that was auto-mounted is exempt from the
``workspace_allowed_roots`` allowlist at the call sites (the operator opted
into "any host directory" by enabling auto-mount); the dangerous-root
backstop in :mod:`claudio_backend.paths` still applies.
"""
from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

from claudio_core.settings import AppConfig

from .paths import WorkspaceValidationError, validate_workspace_dir

log = logging.getLogger(__name__)


# Bounded symlink chase per path component (loop protection).
_MAX_SYMLINK_HOPS = 40


def _mirror_resolve(mirror: Path, p: Path) -> Path:
    """Resolve ``p`` inside ``mirror``, following symlinks within the mirror.

    Absolute symlink targets are re-anchored under the mirror (the host's
    ``/x`` is the container's ``/host/x``), so a symlinked directory anywhere
    along the path resolves to the real host location instead of escaping
    the mirror.
    """
    cur = mirror
    for part in p.parts[1:]:  # skip the leading "/"
        cur = cur / part
        for _ in range(_MAX_SYMLINK_HOPS):
            try:
                tgt = os.readlink(cur)
            except OSError:
                break
            t = Path(tgt)
            if t.is_absolute():
                cur = mirror / t.relative_to("/")
            else:
                cur = cur.parent / t
            cur = Path(os.path.normpath(cur))
    return cur


def _cleanup_mountpoint(p: Path) -> None:
    """Remove a mountpoint we created but failed to mount onto."""
    try:
        p.rmdir()
    except OSError:
        pass


def _is_empty_dir(p: Path) -> bool:
    try:
        next(p.iterdir())
    except StopIteration:
        return True
    except OSError:
        return False
    return False


def _inside(p: Path, parent: Path) -> bool:
    try:
        p.relative_to(parent)
    except ValueError:
        return False
    return True


def ensure_host_workspace(raw: str, config: AppConfig) -> bool:
    """Make ``raw`` exist inside this container, bind-mounting it if needed.

    Returns ``True`` when the workspace was (or already is) served from the
    host mirror — callers use that to relax the allowed-roots check. Raises
    :class:`WorkspaceValidationError` when a mount was attempted and failed,
    so the caller reports a clear 4xx instead of silently working in an empty
    directory.

    No-ops (returns ``False``) when auto-mount is disabled, the path is
    relative (those anchor to the backend base), the path already exists, or
    no mirror is configured.
    """
    agent = config.agent
    if not getattr(agent, "workspace_auto_mount", False):
        return False

    # Collapse ``..``/``.`` lexically *before* anything touches the
    # filesystem: the mount target is passed to sudo as a string and resolved
    # by the kernel, while the mirror source is built component-wise — an
    # uncollapsed ``..`` would make the two disagree and could bind a host
    # directory onto an existing container path (shadowing container
    # internals, defeating the exists() guard below).
    p = Path(os.path.normpath(str(Path(str(raw).strip()).expanduser())))
    if not p.is_absolute():
        return False

    # Run the dangerous-root / backend-data-dir backstop BEFORE any mount
    # side effect, so a request that validation would ultimately reject can
    # never leave a bind mount or junk mountpoint behind.
    validate_workspace_dir(str(p), allowed_roots=[], must_exist=False)

    mirror_raw = str(getattr(agent, "workspace_host_mirror", "") or "").strip()
    mirror = Path(mirror_raw).expanduser() if mirror_raw else None
    mirror_ok = bool(mirror is not None and mirror.is_dir())

    if p.exists():
        if os.path.ismount(p):
            # A mountpoint placed by us (previous session) or by the operator
            # (compose volume).
            return True
        if not mirror_ok:
            # Plain in-container directory; nothing to mount from anyway.
            return False
        src = _mirror_resolve(mirror, p)
        # A bind mount does not survive a container *restart* (the mount
        # namespace is torn down) but the mountpoint directory we created
        # persists in the writable layer. Without this check the resume path
        # would silently operate on that empty leftover. Re-mount only in
        # exactly that case: our directory is empty while the host mirror has
        # content for it. Any other existing directory is the normal
        # in-container case and stays subject to the allowlist.
        if (
            _is_empty_dir(p)
            and not _inside(p, mirror)
            and src.is_dir()
            and not _is_empty_dir(src)
        ):
            pass  # fall through to the mount below
        else:
            return False
    else:
        if not mirror_raw:
            # Nothing to mount from; let validate_workspace_dir report the
            # missing path with its usual message rather than inventing a
            # second one.
            return False
        if not mirror_ok:
            raise WorkspaceValidationError(
                f"workspace path does not exist: {p}, and the auto-mount "
                f"mirror {mirror} is not available (mount the host "
                "filesystem there, or disable agent.workspace_auto_mount)"
            )
        # Refuse to mirror the mirror into itself (weird recursion, no
        # legitimate use).
        if _inside(p, mirror):
            raise WorkspaceValidationError(
                f"refusing to auto-mount {p}: it is inside the host mirror "
                f"{mirror}"
            )
        src = _mirror_resolve(mirror, p)
        if not src.is_dir():
            raise WorkspaceValidationError(
                f"workspace path does not exist: {p} (not found in the host "
                f"mirror at {src})"
            )

    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass  # root-owned parents (e.g. /home); `mount --mkdir` covers it

    if not os.path.ismount(p):
        # ``--mkdir`` lets the privileged helper create the mountpoint too;
        # the plain bind is the fallback for util-linux without it (after
        # our own mkdir above succeeded).
        last_err = ""
        for cmd in (
            ["sudo", "-n", "mount", "--mkdir", "--bind", str(src), str(p)],
            ["sudo", "-n", "mount", "--bind", str(src), str(p)],
        ):
            try:
                subprocess.run(
                    cmd, check=True, capture_output=True, text=True, timeout=30
                )
                last_err = ""
                break
            except subprocess.CalledProcessError as exc:
                last_err = (exc.stderr or str(exc)).strip() or str(exc)
            except FileNotFoundError:
                last_err = "sudo/mount not available in this image"
                break
            except subprocess.TimeoutExpired:
                last_err = "timed out"
                break
        if last_err:
            _cleanup_mountpoint(p)
            raise WorkspaceValidationError(
                f"auto-mount of {p} failed: {last_err}"
            )
        log.info("auto-mounted workspace %s from %s", p, src)
    return True


__all__ = ["ensure_host_workspace"]
