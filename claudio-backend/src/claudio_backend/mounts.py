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
disappear when it is recreated — which is why the resume path re-runs this
check before trusting a stored workspace.

A workspace that was auto-mounted is exempt from the
``workspace_allowed_roots`` allowlist at the call sites (the operator opted
into "any host directory" by enabling auto-mount); the dangerous-root
backstop in :mod:`claudio_backend.paths` still applies.
"""
from __future__ import annotations

import logging
import subprocess
from pathlib import Path

from claudio_core.settings import AppConfig

from .paths import WorkspaceValidationError

log = logging.getLogger(__name__)


def _is_mounted(target: Path) -> bool:
    """True if ``target`` is itself a mountpoint (per /proc/mounts)."""
    needle = str(target)
    try:
        with open("/proc/mounts", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[1] == needle:
                    return True
    except OSError:
        pass
    return False


def _served_from_mirror(p: Path, agent) -> bool:
    """True if ``p`` is a bind mount whose source lives under the mirror."""
    if not _is_mounted(p):
        return False
    mirror_raw = str(getattr(agent, "workspace_host_mirror", "") or "").strip()
    if not mirror_raw:
        return False
    try:
        with open("/proc/mounts", encoding="utf-8") as fh:
            needle = str(p)
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[1] == needle:
                    return parts[0].startswith(mirror_raw)
    except OSError:
        pass
    return False


def _cleanup_mountpoint(p: Path) -> None:
    """Remove a mountpoint we created but failed to mount onto."""
    try:
        p.rmdir()
    except OSError:
        pass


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

    p = Path(str(raw).strip()).expanduser()
    if not p.is_absolute():
        return False
    if p.exists():
        # Either a real in-container directory or already mounted from a
        # previous session in this container's lifetime.
        return _served_from_mirror(p, agent)

    mirror_raw = str(getattr(agent, "workspace_host_mirror", "") or "").strip()
    if not mirror_raw:
        # Nothing to mount from; let validate_workspace_dir report the missing
        # path with its usual message rather than inventing a second one.
        return False
    mirror = Path(mirror_raw).expanduser()
    if not mirror.is_dir():
        raise WorkspaceValidationError(
            f"workspace path does not exist: {p}, and the auto-mount mirror "
            f"{mirror} is not available (mount the host filesystem there, or "
            "disable agent.workspace_auto_mount)"
        )
    # Refuse to mirror the mirror into itself (weird recursion, no legitimate
    # use).
    try:
        p.relative_to(mirror)
        raise WorkspaceValidationError(
            f"refusing to auto-mount {p}: it is inside the host mirror {mirror}"
        )
    except ValueError:
        pass

    src = mirror / p.relative_to("/")
    if not src.is_dir():
        raise WorkspaceValidationError(
            f"workspace path does not exist: {p} (not found in the host "
            f"mirror at {src})"
        )

    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise WorkspaceValidationError(
            f"cannot create mountpoint for {p}: {exc}"
        ) from exc

    if not _is_mounted(p):
        try:
            subprocess.run(
                ["sudo", "-n", "mount", "--bind", str(src), str(p)],
                check=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
        except FileNotFoundError as exc:
            _cleanup_mountpoint(p)
            raise WorkspaceValidationError(
                f"auto-mount of {p} failed: sudo/mount not available in this image"
            ) from exc
        except subprocess.CalledProcessError as exc:
            _cleanup_mountpoint(p)
            detail = (exc.stderr or str(exc)).strip()
            raise WorkspaceValidationError(
                f"auto-mount of {p} failed: {detail}"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            _cleanup_mountpoint(p)
            raise WorkspaceValidationError(
                f"auto-mount of {p} timed out"
            ) from exc
        log.info("auto-mounted workspace %s from %s", p, src)
    return True


__all__ = ["ensure_host_workspace"]
