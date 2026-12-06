"""Regression tests for the recent_changes workspace-binding guard.

The code-graph server's ``recent_changes`` analysis reports paths recorded
when the index was built; they may point at checkouts that no longer exist
or at scopes outside the current workspace. ``claudio.recent_changes``
must reject those and keep only paths bound to a current workspace scope
AND present on the current filesystem. The guard is also wired into the
workspace exploration consumer (``WorkspaceExplorer.guard_recent_changes``
and ``guard_recent_changes_for_workspace``), which binds the workspace
root and checks existence through the source that serves the files.

Filesystem checks are real (tmp_path), not mocked: a bound path is a file
that actually exists, an unbound historical path is one that does not.

Note: this file shares its basename with ``src/claudio/tests/``'s copy of
the guard suite. Neither tests directory is a package, so a root pytest
run imports one module under the cached name and aliases both paths to
it; the suite below is therefore self-contained and covers the full
guard contract (reject unbound, flag missing, retain bound+present) on
its own.
"""

import sys
from pathlib import Path

import pytest

# The package under test is the root-level ``src/claudio``; this file lives
# at ``claudio-backend/tests/``, so the importable root is two levels up.
SRC = Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio import exploration as ex  # noqa: E402
from claudio import recent_changes as rc  # noqa: E402


@pytest.fixture
def workspace(tmp_path):
    """A current workspace scope with one real file."""
    ws = tmp_path / "workspace"
    (ws / "src").mkdir(parents=True)
    (ws / "src" / "app.py").write_text("print('bound')\n")
    return ws


# ---------------------------------------------------------------------------
# The two acceptance cases, as separate named tests.
# ---------------------------------------------------------------------------

def test_recent_changes_unbound_path_is_rejected(workspace, tmp_path):
    """A recent_changes entry whose path is not bound in the current
    workspace (outside every scope, historical checkout) is rejected and
    flagged, never treated as usable."""
    historical = tmp_path / "old-checkout" / "src" / "gone.py"  # never created
    guard = rc.guard_recent_changes([{"path": str(historical)}], [str(workspace)])

    assert guard["checked"] == 1
    assert guard["usable"] == []
    assert len(guard["rejected"]) == 1
    decision = guard["rejected"][0]
    assert decision.path == str(historical).replace("\\", "/")
    assert decision.bound is False
    assert decision.usable is False
    assert decision.reason == rc.REASON_UNBOUND


def test_recent_changes_bound_existing_path_is_accepted(workspace):
    """A recent_changes entry whose path is bound to a current workspace
    scope and exists on disk is retained as usable."""
    bound = workspace / "src" / "app.py"
    guard = rc.guard_recent_changes([{"path": str(bound)}], [str(workspace)])

    assert guard["checked"] == 1
    assert guard["usable"] == [{"path": str(bound)}]
    assert guard["rejected"] == []
    assert rc.usable_paths([{"path": str(bound)}], [str(workspace)]) == [str(bound)]


# ---------------------------------------------------------------------------
# Full guard contract.
# ---------------------------------------------------------------------------

def test_recent_changes_unbound_historical_path_is_rejected_and_bound_path_is_accepted(workspace, tmp_path):
    """The core regression in one payload: a historical path outside the
    workspace is rejected, a workspace-bound existing path is retained."""
    historical = tmp_path / "old-checkout" / "src" / "gone.py"  # never created
    result = [
        {"path": str(workspace / "src" / "app.py")},
        {"path": str(historical)},
    ]

    guard = rc.guard_recent_changes(result, [str(workspace)])

    assert guard["checked"] == 2
    assert guard["usable"] == [{"path": str(workspace / "src" / "app.py")}]
    assert len(guard["rejected"]) == 1
    decision = guard["rejected"][0]
    assert decision.path == str(historical).replace("\\", "/")
    assert decision.bound is False
    assert decision.usable is False
    assert decision.reason == rc.REASON_UNBOUND


def test_recent_changes_bound_but_missing_path_is_flagged(workspace):
    """A path inside the scope that is not on disk is flagged, not trusted."""
    missing = str(workspace / "src" / "deleted.py")
    guard = rc.guard_recent_changes([{"path": missing}], [str(workspace)])

    assert guard["usable"] == []
    assert len(guard["rejected"]) == 1
    assert guard["rejected"][0].bound is True
    assert guard["rejected"][0].exists is False
    assert guard["rejected"][0].reason == rc.REASON_MISSING


def test_recent_changes_unbound_path_is_rejected_even_when_it_exists(tmp_path, workspace):
    """Binding, not mere existence, gates usability: a file that exists but
    lives outside every current scope is still rejected."""
    stray_dir = tmp_path / "other-checkout"
    stray_dir.mkdir()
    stray = stray_dir / "leftover.py"
    stray.write_text("stale\n")

    guard = rc.guard_recent_changes([{"path": str(stray)}], [str(workspace)])

    assert guard["usable"] == []
    assert guard["rejected"][0].reason == rc.REASON_UNBOUND


def test_recent_changes_relative_paths_resolve_inside_scopes(workspace):
    """Relative reported paths are interpreted inside each scope root."""
    guard = rc.guard_recent_changes([{"file": "src/app.py"}], [str(workspace)])

    assert len(guard["usable"]) == 1
    assert guard["usable"][0] == {"file": "src/app.py"}
    assert rc.usable_paths([{"file": "src/app.py"}], [str(workspace)]) == [
        str(workspace / "src" / "app.py")
    ]


def test_recent_changes_accepts_payload_dict_and_dict_scopes(workspace):
    """Payload dicts (``{"changes": [...]}``) and scope records with a
    ``path`` key are both understood."""
    result = {"changes": [{"path": str(workspace / "src" / "app.py")}]}
    scopes = [{"path": str(workspace)}]

    guard = rc.guard_recent_changes(result, scopes)

    assert len(guard["usable"]) == 1
    assert guard["rejected"] == []


def test_recent_changes_without_scopes_rejects_everything(workspace):
    """No reported scopes binds nothing: fail safe by rejecting."""
    guard = rc.guard_recent_changes([{"path": str(workspace / "src" / "app.py")}], [])

    assert guard["usable"] == []
    assert guard["rejected"][0].reason == rc.REASON_UNBOUND


def test_recent_changes_malformed_entries_are_flagged_not_fatal(workspace):
    """Junk entries are flagged with a reason; good entries still pass."""
    result = [
        {"nope": 1},
        None,
        42,
        {"path": "   "},
        str(workspace / "src" / "app.py"),
    ]

    guard = rc.guard_recent_changes(result, [str(workspace)])

    assert guard["checked"] == 5
    assert guard["usable"] == [str(workspace / "src" / "app.py")]
    assert len(guard["rejected"]) == 4
    assert all(d.reason == rc.REASON_NO_PATH for d in guard["rejected"])


def test_recent_changes_guard_never_raises_on_junk_payloads():
    for payload in (None, "text", 7, {"unexpected": object()}, [object()]):
        guard = rc.guard_recent_changes(payload, ["/nowhere"])
        assert guard["usable"] == []


# ---------------------------------------------------------------------------
# Consumer wiring: the guard must be reachable from the workspace
# exploration entry point, which binds the current workspace root and
# verifies existence through the source that actually serves the files.
# ---------------------------------------------------------------------------

def test_recent_changes_explorer_consumer_rejects_unbound_and_accepts_bound(workspace, tmp_path):
    """Wired regression: WorkspaceExplorer.guard_recent_changes rejects a
    historical path not bound to the current workspace and retains the
    workspace-bound path that exists on the filesystem."""
    historical = tmp_path / "old-checkout" / "src" / "gone.py"  # never created
    stray_dir = tmp_path / "other-checkout"
    stray_dir.mkdir()
    stray = stray_dir / "leftover.py"
    stray.write_text("stale\n")

    explorer = ex.open_workspace(workspace)
    assert explorer.mode == ex.MODE_LOCAL

    result = [
        {"path": str(workspace / "src" / "app.py")},
        {"path": str(historical)},
        {"path": str(stray)},
    ]
    guard = explorer.guard_recent_changes(result)

    assert guard["checked"] == 3
    assert guard["usable"] == [{"path": str(workspace / "src" / "app.py")}]
    rejected_paths = {d.path for d in guard["rejected"]}
    assert rejected_paths == {
        str(historical).replace("\\", "/"),
        str(stray).replace("\\", "/"),
    }
    assert all(d.usable is False for d in guard["rejected"])
    reasons = {d.reason for d in guard["rejected"]}
    assert reasons == {rc.REASON_UNBOUND}


def test_recent_changes_explorer_consumer_flags_bound_but_missing(workspace):
    """A path inside the workspace scope that is no longer on disk is
    flagged, never assumed accessible."""
    explorer = ex.open_workspace(workspace)
    guard = explorer.guard_recent_changes([{"path": str(workspace / "src" / "gone.py")}])

    assert guard["usable"] == []
    assert guard["rejected"][0].bound is True
    assert guard["rejected"][0].reason == rc.REASON_MISSING


def test_recent_changes_explorer_consumer_honours_gortex_scope_records(workspace, tmp_path):
    """repos/scopes records reported by the code-graph workspace layer
    (dicts with a path-ish key) extend the binding; anything outside every
    declared scope stays rejected."""
    extra = tmp_path / "extra-repo"
    (extra / "pkg").mkdir(parents=True)
    (extra / "pkg" / "mod.py").write_text("bound via scope record\n")
    outside = tmp_path / "untracked"
    outside.mkdir()
    (outside / "x.py").write_text("no scope\n")

    explorer = ex.open_workspace(workspace)
    scopes = [{"path": str(extra), "name": "extra-repo"}]
    guard = explorer.guard_recent_changes(
        [
            {"path": str(extra / "pkg" / "mod.py")},
            {"path": str(workspace / "src" / "app.py")},
            {"path": str(outside / "x.py")},
        ],
        scopes,
    )

    assert guard["usable"] == [
        {"path": str(extra / "pkg" / "mod.py")},
        {"path": str(workspace / "src" / "app.py")},
    ]
    assert len(guard["rejected"]) == 1
    assert guard["rejected"][0].reason == rc.REASON_UNBOUND


def test_recent_changes_for_workspace_module_entry_point(workspace, tmp_path):
    """The module-level convenience guard binds the workspace at ``root``
    and applies the same reject/accept rule in one call."""
    historical = tmp_path / "removed" / "file.py"
    out = ex.guard_recent_changes_for_workspace(
        workspace,
        [
            {"path": str(workspace / "src" / "app.py")},
            {"path": str(historical)},
        ],
    )

    assert out["usable"] == [{"path": str(workspace / "src" / "app.py")}]
    assert len(out["rejected"]) == 1
    assert out["rejected"][0].usable is False
