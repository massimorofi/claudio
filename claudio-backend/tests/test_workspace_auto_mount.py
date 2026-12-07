"""Tests for ``ensure_host_workspace`` (on-demand workspace bind mounts).

The real ``mount`` syscall is never invoked: ``subprocess.run`` is
monkeypatched. These cover the decision logic — when a mount is attempted,
when it is skipped, and how failures surface.
"""
from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from claudio_backend import mounts
from claudio_backend.paths import WorkspaceValidationError


def make_config(*, auto_mount: bool, mirror: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        agent=SimpleNamespace(
            workspace_auto_mount=auto_mount,
            workspace_host_mirror=mirror if mirror is not None else "",
        )
    )


@pytest.fixture
def recorded(monkeypatch):
    """Capture subprocess.run calls; succeed by default."""
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mounts.subprocess, "run", fake_run)
    return calls


def test_disabled_is_noop(tmp_path, recorded):
    mirror = tmp_path / "host"
    target = tmp_path / "ws"
    (mirror / target.relative_to("/")).mkdir(parents=True)
    cfg = make_config(auto_mount=False, mirror=str(mirror))
    assert mounts.ensure_host_workspace(str(target), cfg) is False
    assert recorded == []


def test_existing_path_is_noop(tmp_path, recorded):
    target = tmp_path / "ws"
    target.mkdir()
    cfg = make_config(auto_mount=True, mirror=str(tmp_path / "host"))
    assert mounts.ensure_host_workspace(str(target), cfg) is False
    assert recorded == []


def test_mounts_missing_path_from_mirror(tmp_path, recorded):
    mirror = tmp_path / "host"
    target = tmp_path / "ws"
    src = mirror / target.relative_to("/")
    src.mkdir(parents=True)
    cfg = make_config(auto_mount=True, mirror=str(mirror))
    assert mounts.ensure_host_workspace(str(target), cfg) is True
    assert recorded == [
        ["sudo", "-n", "mount", "--mkdir", "--bind", str(src), str(target)]
    ]
    assert target.is_dir()  # mountpoint created


def test_mkdir_bind_falls_back_to_plain_bind(tmp_path, monkeypatch):
    mirror = tmp_path / "host"
    target = tmp_path / "ws"
    src = mirror / target.relative_to("/")
    src.mkdir(parents=True)

    calls: list[list[str]] = []

    def first_fails(cmd, **kwargs):
        calls.append(list(cmd))
        if "--mkdir" in cmd:
            raise subprocess.CalledProcessError(32, cmd, stderr="unrecognized option")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(mounts.subprocess, "run", first_fails)
    cfg = make_config(auto_mount=True, mirror=str(mirror))
    assert mounts.ensure_host_workspace(str(target), cfg) is True
    assert calls == [
        ["sudo", "-n", "mount", "--mkdir", "--bind", str(src), str(target)],
        ["sudo", "-n", "mount", "--bind", str(src), str(target)],
    ]


def test_relative_path_is_noop(tmp_path, recorded):
    cfg = make_config(auto_mount=True, mirror=str(tmp_path / "host"))
    assert mounts.ensure_host_workspace("some/relative/dir", cfg) is False
    assert recorded == []


def test_no_mirror_configured_is_noop(tmp_path, recorded):
    target = tmp_path / "ws"
    cfg = make_config(auto_mount=True, mirror=None)
    assert mounts.ensure_host_workspace(str(target), cfg) is False
    assert recorded == []


def test_missing_in_mirror_raises(tmp_path, recorded):
    mirror = tmp_path / "host"
    mirror.mkdir()
    target = tmp_path / "ws"
    cfg = make_config(auto_mount=True, mirror=str(mirror))
    with pytest.raises(WorkspaceValidationError, match="not found in the host"):
        mounts.ensure_host_workspace(str(target), cfg)
    assert recorded == []


def test_absent_mirror_dir_raises(tmp_path, recorded):
    target = tmp_path / "ws"
    cfg = make_config(auto_mount=True, mirror=str(tmp_path / "nope"))
    with pytest.raises(WorkspaceValidationError, match="mirror"):
        mounts.ensure_host_workspace(str(target), cfg)


def test_mount_inside_mirror_refused(tmp_path, recorded):
    mirror = tmp_path / "host"
    mirror.mkdir(parents=True)
    # A *missing* path inside the mirror would otherwise be mirrored into
    # itself; existing paths short-circuit earlier as a plain no-op.
    nested = mirror / "somewhere"
    cfg = make_config(auto_mount=True, mirror=str(mirror))
    with pytest.raises(WorkspaceValidationError, match="inside the host mirror"):
        mounts.ensure_host_workspace(str(nested), cfg)


def test_mount_failure_cleans_up_mountpoint(tmp_path, monkeypatch):
    mirror = tmp_path / "host"
    target = tmp_path / "ws"
    (mirror / target.relative_to("/")).mkdir(parents=True)

    def fail(cmd, **kwargs):
        raise subprocess.CalledProcessError(32, cmd, stderr="mount: permission denied")

    monkeypatch.setattr(mounts.subprocess, "run", fail)
    cfg = make_config(auto_mount=True, mirror=str(mirror))
    with pytest.raises(WorkspaceValidationError, match="permission denied"):
        mounts.ensure_host_workspace(str(target), cfg)
    # The empty mountpoint we created must not linger, or validation would
    # accept an empty directory as the workspace.
    assert not target.exists()


def test_dotdot_normalized_before_mount(tmp_path, recorded):
    mirror = tmp_path / "host"
    target = tmp_path / "ws"
    src = mirror / target.relative_to("/")
    src.mkdir(parents=True)
    cfg = make_config(auto_mount=True, mirror=str(mirror))
    raw = f"{target}/sub/../"  # normpath -> exactly `target`
    assert mounts.ensure_host_workspace(raw, cfg) is True
    # The mount target passed to sudo must be the collapsed path: an
    # uncollapsed `..` would make kernel resolution of the target disagree
    # with the component-wise mirror source.
    assert recorded == [
        ["sudo", "-n", "mount", "--mkdir", "--bind", str(src), str(target)]
    ]


def test_dangerous_root_rejected_before_any_mount(tmp_path, recorded):
    # The dangerous-root backstop must run BEFORE the mount side effect, so a
    # rejected request never leaves a bind mount shadowing container paths.
    mirror = tmp_path / "host"
    etc = mirror / "etc"
    etc.mkdir(parents=True)
    cfg = make_config(auto_mount=True, mirror=str(mirror))
    with pytest.raises(WorkspaceValidationError, match="dangerous"):
        mounts.ensure_host_workspace("/etc", cfg)
    assert recorded == []


def test_leftover_mountpoint_is_remounted(tmp_path, recorded):
    # After `docker restart` the bind mount is gone but the empty mountpoint
    # directory survives in the writable layer; resume must re-mount, not
    # silently work in the empty directory.
    mirror = tmp_path / "host"
    target = tmp_path / "ws"
    src = mirror / target.relative_to("/")
    (src / "real-file.txt").mkdir(parents=True)
    target.mkdir()  # empty leftover
    cfg = make_config(auto_mount=True, mirror=str(mirror))
    assert mounts.ensure_host_workspace(str(target), cfg) is True
    assert recorded == [
        ["sudo", "-n", "mount", "--mkdir", "--bind", str(src), str(target)]
    ]


def test_nonempty_existing_dir_not_remounted(tmp_path, recorded):
    mirror = tmp_path / "host"
    target = tmp_path / "ws"
    src = mirror / target.relative_to("/")
    src.mkdir(parents=True)
    (src / "f").mkdir()
    target.mkdir()
    (target / "own-file").write_text("x")  # real in-container content
    cfg = make_config(auto_mount=True, mirror=str(mirror))
    assert mounts.ensure_host_workspace(str(target), cfg) is False
    assert recorded == []


def test_empty_dir_with_empty_mirror_is_noop(tmp_path, recorded):
    mirror = tmp_path / "host"
    target = tmp_path / "ws"
    (mirror / target.relative_to("/")).mkdir(parents=True)
    target.mkdir()
    cfg = make_config(auto_mount=True, mirror=str(mirror))
    assert mounts.ensure_host_workspace(str(target), cfg) is False
    assert recorded == []


def test_dangerous_root_still_rejected_by_validation(tmp_path):
    # ensure_host_workspace itself does not police dangerous roots; the
    # validate_workspace_dir backstop does, and it runs after the mount.
    from claudio_backend.paths import validate_workspace_dir

    with pytest.raises(WorkspaceValidationError, match="dangerous"):
        validate_workspace_dir("/home", allowed_roots=[], must_exist=False)
