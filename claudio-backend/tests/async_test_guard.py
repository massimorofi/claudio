"""Fail the pytest session when an async test is collected but never executed.

Why this plugin exists
----------------------
An ``async def`` test that is collected but never actually awaited is the
quietest possible false green:

* If ``pytest-asyncio`` is not active (missing dependency, or someone runs the
  suite with ``-p no:asyncio``), pytest 9 still collects the coroutine
  functions but never awaits them: they are reported as failures/skips and the
  suite's verdict no longer reflects the async code paths at all.
* If an async test is collected but skipped or xfailed (``@pytest.mark.skip``,
  a skipping fixture, an ``xfail`` marker), pytest exits 0. The async code path
  under test was never exercised and nothing says so.

Both cases look like a passing suite. This guard turns each of them into a
non-zero exit status, so the evidence is the exit code itself -- no log-text
grepping required.

Two independent checks
----------------------
(a) MISSING PLUGIN -- ``pytest_collection_modifyitems`` aborts the session with
    ``pytest.UsageError`` when a collected item is a coroutine function or
    carries the ``asyncio`` marker while
    ``config.pluginmanager.getplugin("asyncio")`` is ``None``. The message names
    ``pytest-asyncio`` and lists the affected node IDs. Because a plain
    ``--collect-only`` of the backend suite exits 0 while the plugin is present,
    a non-zero exit from the same command plus ``-p no:asyncio`` can only come
    from this guard.

(b) COLLECTED-BUT-SKIPPED -- ``pytest_runtest_logreport`` records what happened
    to every asyncio-marked / coroutine item, and ``pytest_sessionfinish``
    forces a non-zero session exit when any of them was skipped, xfailed or
    never ran, printing the offending node IDs.

On a healthy run (plugin active, every async test executed) the guard prints
nothing and leaves the exit status untouched.

Registration
------------
``claudio-backend/tests/conftest.py`` imports the hook functions from this
module, which makes the guard active for the whole backend suite. The module is
also standalone: ``pytest -p async_test_guard <path>`` works from any directory
as long as this file is importable (e.g. ``PYTHONPATH=claudio-backend/tests``).

Self-check
----------
``python3 claudio-backend/tests/async_test_guard.py --selfcheck`` runs the
scenarios below in throwaway temp dirs and asserts on exit codes.
"""
from __future__ import annotations

import asyncio
import inspect
import os
import sys
from pathlib import Path
from typing import Any, List, Optional, Set

import pytest

__all__ = [
    "pytest_sessionstart",
    "pytest_collection_modifyitems",
    "pytest_runtest_logreport",
    "pytest_sessionfinish",
]

#: Name pytest-asyncio registers itself under (setuptools entry point
#: ``pytest11.asyncio = pytest_asyncio.plugin``). ``-p no:asyncio`` blocks it.
ASYNCIO_PLUGIN_NAME = "asyncio"

#: pytest ExitCode values the guard must not touch: an interrupted run (2), an
#: internal error (3) or a usage error (4) already carries a meaningful
#: non-zero verdict, and "never ran" is meaningless when the session never got
#: that far.
_HANDS_OFF_EXIT_CODES = frozenset({2, 3, 4})

#: At most this many node IDs are listed in a single report.
_MAX_LISTED = 40

PREFIX = "async-test-guard:"


# --------------------------------------------------------------------------- #
# detection helpers
# --------------------------------------------------------------------------- #
def _is_coroutine_function(obj: Any) -> bool:
    """True for ``async def`` functions, including wrapped / bound ones."""
    seen: List[Any] = [obj, getattr(obj, "__wrapped__", None)]
    for candidate in seen:
        if candidate is None:
            continue
        try:
            if asyncio.iscoroutinefunction(candidate) or inspect.iscoroutinefunction(
                candidate
            ):
                return True
        except Exception:  # pragma: no cover - defensive against exotic objects
            continue
    return False


def _has_asyncio_marker(obj: Any) -> bool:
    """True when ``@pytest.mark.asyncio`` was applied directly to ``obj``."""
    for mark in getattr(obj, "pytestmark", ()) or ():
        if getattr(mark, "name", None) == ASYNCIO_PLUGIN_NAME:
            return True
    return False


def item_is_async(item: Any) -> bool:
    """True when a collected item is an async test (asyncio marker or coroutine)."""
    try:
        if item.get_closest_marker(ASYNCIO_PLUGIN_NAME) is not None:
            return True
    except Exception:  # pragma: no cover - items without marker support
        pass
    obj = getattr(item, "function", None) or getattr(item, "obj", None)
    return _is_coroutine_function(obj)


def asyncio_plugin_active(config: Any) -> bool:
    """False when pytest-asyncio is not registered (absent or ``-p no:asyncio``)."""
    try:
        return config.pluginmanager.getplugin(ASYNCIO_PLUGIN_NAME) is not None
    except Exception:  # pragma: no cover - config always has a pluginmanager
        return True


# --------------------------------------------------------------------------- #
# per-session bookkeeping
# --------------------------------------------------------------------------- #
class _SessionGuard:
    """Tracks the fate of every async item belonging to one pytest session."""

    def __init__(self, session: Any) -> None:
        self.session = session
        self.tracked: Set[str] = set()
        self.executed: Set[str] = set()
        self.skipped: Set[str] = set()
        self.xfailed: Set[str] = set()
        self.errored: Set[str] = set()
        self.collect_only = False

    # -- reporting -------------------------------------------------------- #
    def record(self, report: Any) -> None:
        nodeid = getattr(report, "nodeid", None)
        if nodeid is None or nodeid not in self.tracked:
            return
        outcome = getattr(report, "outcome", None)
        wasxfail = getattr(report, "wasxfail", None)
        if outcome == "skipped":
            if wasxfail is not None:
                self.xfailed.add(nodeid)
            else:
                self.skipped.add(nodeid)
        elif outcome == "failed":
            # A call-phase failure means the test really ran. A setup/teardown
            # failure is an error, not a skip, so it must not be reported as
            # "never ran" on top of the error pytest already prints.
            if getattr(report, "when", None) == "call":
                self.executed.add(nodeid)
            else:
                self.errored.add(nodeid)
        elif outcome == "passed":
            if getattr(report, "when", None) == "call":
                self.executed.add(nodeid)

    def offenders(self, include_never_ran: bool):
        """Return ``(skipped, xfailed, never_ran)`` sorted node ID lists."""
        skipped = sorted(self.skipped - self.executed)
        xfailed = sorted(self.xfailed - self.executed)
        never_ran: List[str] = []
        if include_never_ran:
            accounted = self.executed | self.skipped | self.xfailed | self.errored
            never_ran = sorted(self.tracked - accounted)
        return skipped, xfailed, never_ran


#: One state per active session, innermost last. A stack keeps an in-process
#: ``pytest.main()`` run (test_collection_determinism.py does exactly that) from
#: clobbering the state of the session that embeds it.
_SESSIONS: List[_SessionGuard] = []


def _guard_for(session: Any) -> _SessionGuard:
    for guard in reversed(_SESSIONS):
        if guard.session is session:
            return guard
    guard = _SessionGuard(session)
    _SESSIONS.append(guard)
    return guard


def _drop_guard(session: Any) -> Optional[_SessionGuard]:
    for index in range(len(_SESSIONS) - 1, -1, -1):
        if _SESSIONS[index].session is session:
            return _SESSIONS.pop(index)
    return None


def _current_guard() -> Optional[_SessionGuard]:
    return _SESSIONS[-1] if _SESSIONS else None


def _emit(session: Any, lines: List[str]) -> None:
    """Write guard lines through the terminal reporter (falling back to print)."""
    reporter = None
    try:
        reporter = session.config.pluginmanager.getplugin("terminalreporter")
    except Exception:  # pragma: no cover - defensive
        reporter = None
    for line in lines:
        if reporter is not None:
            reporter.write_line(line)
        else:
            print(line)


def _listed(ids: List[str]) -> List[str]:
    shown = [f"    - {nodeid}" for nodeid in ids[:_MAX_LISTED]]
    if len(ids) > _MAX_LISTED:
        shown.append(f"    ... and {len(ids) - _MAX_LISTED} more")
    return shown


# --------------------------------------------------------------------------- #
# pytest hooks
# --------------------------------------------------------------------------- #
def pytest_sessionstart(session: Any) -> None:
    """Open a bookkeeping slot for this session."""
    _guard_for(session)


def pytest_collection_modifyitems(session: Any, config: Any, items: Any) -> None:
    """Abort when async tests exist but pytest-asyncio is not active (check a)."""
    guard = _guard_for(session)
    guard.tracked = {item.nodeid for item in items if item_is_async(item)}
    try:
        guard.collect_only = bool(config.getoption("collectonly"))
    except Exception:  # pragma: no cover - option always registered by pytest
        guard.collect_only = False

    if asyncio_plugin_active(config):
        return
    if not guard.tracked:
        # Nothing async in this session: the missing plugin is nobody's problem,
        # and staying silent keeps the guard inert for sync-only suites.
        return

    affected = sorted(guard.tracked)
    # UsageError is reported by pytest itself (exit code 4) and the session is
    # aborted before anything runs, so the message carries the whole finding:
    # it names pytest-asyncio and lists the affected node IDs.
    raise pytest.UsageError(
        "\n".join(
            [
                f"{PREFIX} async tests were collected but pytest-asyncio is not "
                "active (missing plugin).",
                f"{PREFIX} {len(affected)} async test(s) cannot run without "
                "pytest-asyncio, so their verdict would be meaningless.",
                f"{PREFIX} Enable pytest-asyncio "
                '(`pip install "pytest-asyncio>=1.0,<2"`) and drop `-p no:asyncio`.',
                f"{PREFIX} Affected node IDs ({len(affected)}):",
                *_listed(affected),
            ]
        )
    )


def pytest_runtest_logreport(report: Any) -> None:
    """Remember what happened to each tracked async item (check b input)."""
    guard = _current_guard()
    if guard is None or not guard.tracked:
        return
    guard.record(report)


def pytest_sessionfinish(session: Any, exitstatus: Any) -> None:
    """Fail the session if an async test was skipped, xfailed or never ran (b)."""
    guard = _drop_guard(session)
    if guard is None:
        return
    # A collect-only session never runs anything: "never ran" is not a finding,
    # and this is what keeps `pytest --collect-only tests` exit 0.
    if guard.collect_only:
        return

    code = int(exitstatus)
    if code in _HANDS_OFF_EXIT_CODES:
        return

    skipped, xfailed, never_ran = guard.offenders(include_never_ran=code == 0)
    if not (skipped or xfailed or never_ran):
        return

    total = len(skipped) + len(xfailed) + len(never_ran)
    lines = [
        "",
        f"{PREFIX} ERROR: {total} async test(s) were collected but never executed.",
    ]
    if skipped:
        lines.append(f"{PREFIX} skipped ({len(skipped)}):")
        lines.extend(_listed(skipped))
    if xfailed:
        lines.append(f"{PREFIX} xfailed ({len(xfailed)}):")
        lines.extend(_listed(xfailed))
    if never_ran:
        lines.append(f"{PREFIX} never ran ({len(never_ran)}):")
        lines.extend(_listed(never_ran))
    lines.append(
        f"{PREFIX} A collected async test that does not run cannot pass; "
        "failing the session."
    )
    _emit(session, lines)

    if code == 0:
        # 1 == ExitCode.TESTS_FAILED. wrap_session returns session.exitstatus
        # *after* pytest_sessionfinish hooks run, so this flips the verdict.
        session.exitstatus = 1


# --------------------------------------------------------------------------- #
# self-check harness
# --------------------------------------------------------------------------- #
# The backend suite is the guard's runtime home, but the guard has to work in
# isolation too, so the scenarios below build throwaway test trees in a temp
# directory and assert purely on the exit status of a real pytest subprocess --
# the same evidence the acceptance gate uses.
#
#   python3 claudio-backend/tests/async_test_guard.py --selfcheck [-v]
# --------------------------------------------------------------------------- #
_ASYNC_SKIPPED = """
import pytest


@pytest.mark.skip(reason="simulated-missing-plugin")
@pytest.mark.asyncio
async def test_async_never_ran():
    assert True
"""

_ASYNC_XFAILED = """
import pytest


@pytest.mark.xfail(reason="simulated-broken-async")
@pytest.mark.asyncio
async def test_async_xfailed():
    assert False
"""

_ASYNC_SWALLOWED = '''
import pytest


@pytest.mark.asyncio
async def test_async_never_ran():
    assert True


@pytest.mark.asyncio
async def test_async_ran():
    assert True
'''

_SWALLOW_CONFTEST = '''
def pytest_runtest_protocol(item, nextitem):
    """Pretend the item exists but never let it run (no reports at all)."""
    return True if item.name == "test_async_never_ran" else None
'''

_ASYNC_HEALTHY = """
import pytest


@pytest.mark.asyncio
async def test_async_ok():
    assert True


def test_sync_ok():
    assert True
"""

_SYNC_ONLY = """
def test_sync_ok():
    assert True
"""


def _run_pytest(
    tmp: Path,
    files: dict,
    args: List[str],
    *,
    with_guard: bool,
    env: Optional[dict] = None,
) -> Any:
    """Run pytest in ``tmp`` against ``files`` and return the CompletedProcess."""
    import subprocess
    import tempfile as _tempfile

    workdir = Path(_tempfile.mkdtemp(prefix="scenario-", dir=str(tmp)))
    for filename, body in files.items():
        (workdir / filename).write_text(body, encoding="utf-8")

    environ = dict(os.environ)
    # Keep each scenario independent of the caller's environment: no inherited
    # pytest options, and no PYTHONPATH leaking the backend project in (the
    # scenario dirs live under /tmp, so no pyproject/ini file is discovered).
    environ.pop("PYTEST_ADDOPTS", None)
    guard_dir = str(Path(__file__).resolve().parent)
    environ["PYTHONPATH"] = guard_dir
    if env:
        environ.update(env)

    cmd = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    if with_guard:
        cmd += ["-p", "async_test_guard"]
    cmd += args + [str(workdir)]
    return subprocess.run(
        cmd, cwd=str(workdir), env=environ, capture_output=True, text=True, timeout=300
    )


def selfcheck(verbose: bool = False) -> int:
    """Run every scenario; return 0 when all of them behave as documented."""
    import tempfile

    failures: List[str] = []
    root = Path(tempfile.mkdtemp(prefix="async-test-guard-"))

    def check(label: str, ok: bool, detail: str = "") -> None:
        if ok:
            if verbose:
                print(f"PASS  {label}")
        else:
            failures.append(f"{label}: {detail}")
            print(f"FAIL  {label}: {detail}")

    # 1. vacuous pass: a skipped async test is green for bare pytest ...
    base = _run_pytest(root, {"test_s.py": _ASYNC_SKIPPED}, [], with_guard=False)
    check(
        "skipped async test exits 0 without the guard",
        base.returncode == 0,
        f"rc={base.returncode}\n{base.stdout[-800:]}",
    )
    # ... and a hard failure with it.
    guarded = _run_pytest(root, {"test_s.py": _ASYNC_SKIPPED}, [], with_guard=True)
    check(
        "skipped async test exits non-zero with the guard",
        guarded.returncode != 0,
        f"rc={guarded.returncode}\n{guarded.stdout[-800:]}",
    )

    # 2. xfailed async test: green without the guard, red with it.
    base = _run_pytest(root, {"test_x.py": _ASYNC_XFAILED}, [], with_guard=False)
    check(
        "xfailed async test exits 0 without the guard",
        base.returncode == 0,
        f"rc={base.returncode}\n{base.stdout[-800:]}",
    )
    guarded = _run_pytest(root, {"test_x.py": _ASYNC_XFAILED}, [], with_guard=True)
    check(
        "xfailed async test exits non-zero with the guard",
        guarded.returncode != 0,
        f"rc={guarded.returncode}\n{guarded.stdout[-800:]}",
    )

    # 3. collected but never reported (no logreport at all) -> non-zero.
    files = {"test_n.py": _ASYNC_SWALLOWED, "conftest.py": _SWALLOW_CONFTEST}
    base = _run_pytest(root, files, [], with_guard=False)
    guarded = _run_pytest(root, files, [], with_guard=True)
    check(
        "async test that never ran exits non-zero with the guard",
        guarded.returncode != 0 and base.returncode == 0,
        f"without={base.returncode} with={guarded.returncode}\n{guarded.stdout[-800:]}",
    )

    # 4. missing plugin: async tests present while pytest-asyncio is disabled.
    #    This is the gate's differential: --collect-only is green without the
    #    guard and can only be red because the guard aborted the session.
    files = {"test_a.py": _ASYNC_HEALTHY, "test_s.py": _SYNC_ONLY}
    base = _run_pytest(
        root, files, ["-p", "no:asyncio", "--collect-only"], with_guard=False
    )
    check(
        "suite with -p no:asyncio exits 0 without the guard",
        base.returncode == 0,
        f"rc={base.returncode}\n{base.stdout[-1500:]}",
    )
    guarded = _run_pytest(
        root, files, ["-p", "no:asyncio", "--collect-only"], with_guard=True
    )
    check(
        "suite with -p no:asyncio exits non-zero with the guard",
        guarded.returncode != 0,
        f"rc={guarded.returncode}\n{guarded.stdout[-1500:]}",
    )
    check(
        "missing-plugin abort is a usage error (exit 4)",
        guarded.returncode == 4,
        f"rc={guarded.returncode}\n{guarded.stdout[-1500:]}",
    )

    # 5. healthy runs stay untouched and silent.
    healthy = _run_pytest(root, {"test_h.py": _ASYNC_HEALTHY}, [], with_guard=True)
    check(
        "healthy async run exits 0 with the guard",
        healthy.returncode == 0,
        f"rc={healthy.returncode}\n{healthy.stdout[-800:]}",
    )
    check(
        "healthy async run prints nothing from the guard",
        PREFIX not in healthy.stdout,
        healthy.stdout[-1500:],
    )
    sync_only = _run_pytest(root, {"test_s.py": _SYNC_ONLY}, [], with_guard=True)
    check(
        "sync-only run exits 0 with the guard",
        sync_only.returncode == 0,
        f"rc={sync_only.returncode}\n{sync_only.stdout[-800:]}",
    )
    collect_only = _run_pytest(
        root, {"test_h.py": _ASYNC_HEALTHY}, ["--collect-only"], with_guard=True
    )
    check(
        "--collect-only exits 0 with the guard",
        collect_only.returncode == 0,
        f"rc={collect_only.returncode}\n{collect_only.stdout[-800:]}",
    )

    if failures:
        print(f"\n{len(failures)} self-check(s) failed:")
        for line in failures:
            print(" -", line)
        return 1
    print("async_test_guard selfcheck: all scenarios passed")
    return 0


if __name__ == "__main__":
    sys.exit(selfcheck(verbose="-v" in sys.argv))
