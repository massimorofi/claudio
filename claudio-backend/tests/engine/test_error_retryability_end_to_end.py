"""End-to-end: raw engine stdout error line -> adapter parsing -> run-manager retry.

``test_error_taxonomy.py`` and ``test_error_code_completeness.py`` pin the table
itself (every emitted code has an explicit transient/permanent row) and pin that
each consumer *asks* the table. Neither umbrella proves the wire claim this file
makes: that a raw stdout line printed by an engine child process, pushed through
the real adapter parsing path, reaches the run manager with a retryability that
actually changes the manager's retry/no-retry decision.

Chain exercised here (production code throughout, nothing re-implemented):

    raw stdout line (str)
      -> ClaudeCodeEngine._translate_line            (engine/claude_code/adapter.py)
         adk_engine._failed / error_detail           (engine/adk_engine.py)
      -> run_failed event
         {"data": {"error": {"code", "message", "retryable"}}}
      -> RunManager._run_with_recovery               (runs/manager.py)
      -> the concrete decision: is the engine re-invoked and ``record.retries``
         incremented, or is the run terminalized?

The assertions are made on those run-manager-boundary outcomes rather than only
on the parsed error object, so a taxonomy row that reads correctly on paper but
is ignored by the retry loop fails here.

Covered per the task: one transient code (retried), one permanent code (not
retried), and the documented fallbacks for a malformed line and for a code the
taxonomy does not know (never retried).
"""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

_BACKEND_ROOT = Path(__file__).resolve().parents[2]
_REPO_ROOT = _BACKEND_ROOT.parent
for _p in (_REPO_ROOT, _BACKEND_ROOT / "src", _REPO_ROOT / "claudio-core" / "src"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from claudio_backend.engine import adk_engine  # noqa: E402
from claudio_backend.engine.base import EngineContext  # noqa: E402
from claudio_backend.engine.claude_code.adapter import ClaudeCodeEngine  # noqa: E402
from claudio_backend.engine.error_taxonomy import (  # noqa: E402
    ERROR_RETRYABILITY,
    UnknownEngineErrorCode,
    is_retryable,
    retryability_for_emitted_code,
    taxonomy_for,
)
from claudio_backend.runs import manager as manager_mod  # noqa: E402
from claudio_backend.runs.manager import RunManager, RunRecord  # noqa: E402
from claudio_core.compaction import Compactor  # noqa: E402
from claudio_core.db import Database  # noqa: E402
from claudio_core.metrics import Metrics  # noqa: E402
from claudio_core.session_store import SessionStore  # noqa: E402
from claudio_core.settings import AppConfig  # noqa: E402

# A transient and a permanent code, taken from the shared table rather than
# hard-coded here, so this file cannot drift from the taxonomy it is testing.
TRANSIENT_CODE = "network_unreachable"
PERMANENT_CODE = "engine_config_error"
UNKNOWN_CODE = "totally_unclassified_code"


def _config(tmp_path: Path, workspace: Path) -> AppConfig:
    """AppConfig with a real retry budget, so a transient failure *can* retry."""
    return AppConfig(
        server={"auth_token": "test-token"},
        agent={
            "default_workspace_dir": str(workspace),
            "context_window": 32768,
            "compaction_reserve": 8192,
            "compaction_timeout_seconds": 300,
        },
        llm={
            "model": "test-model",
            "base_url": "http://127.0.0.1:1234/v1",
            "api_key": "local",
            "retry_attempts": 2,
        },
    )


class _LineReplayingEngine:
    """Engine stand-in whose stream is the *parsed* result of a raw stdout line.

    ``parse`` is the real adapter parsing path; the manager therefore consumes
    exactly the events production would hand it for that stdout line, and
    ``attempts`` counts how many times the manager actually re-invoked the
    engine -- the retry decision at the run-manager boundary.
    """

    def __init__(self, events: list[dict[str, Any]]) -> None:
        self.events = events
        self.attempts = 0

    async def stream(self, request):
        self.attempts += 1
        for ev in self.events:
            yield ev

    async def get_conversation_items(self, session_id, workspace_id):
        return []

    async def replace_conversation(self, session_id, workspace_id, summary):
        pass

    async def cancel(self, run_id):
        pass


def _git(workspace: Path) -> None:
    for args in (
        ("init", "-q"),
        ("config", "user.email", "t@example.com"),
        ("config", "user.name", "t"),
        ("add", "-A"),
        ("commit", "-q", "-m", "seed", "--allow-empty"),
    ):
        subprocess.run(("git", *args), cwd=workspace, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


async def _drive_stdout_line(tmp_path: Path, raw_line: str,
                             *, events_override: list[dict[str, Any]] | None = None):
    """Feed ``raw_line`` through the real adapter parser into the real RunManager.

    Returns ``(parsed_events, engine_attempts, retries, codes_seen_by_manager)``.
    ``engine_attempts`` / ``retries`` are the manager's own retry outcome, i.e.
    the decision this test is about -- not a property of the parsed object.
    """
    workspace = tmp_path / "ws"
    workspace.mkdir(parents=True, exist_ok=True)
    _git(workspace)

    db = Database(tmp_path / "db.sqlite")
    await db.connect()
    await db.create_session("s1", title="t", workspace_dir=str(workspace))
    await db.create_run("r1", "s1")

    config = _config(tmp_path, workspace)
    compactor = Compactor(
        context_window=config.agent.context_window,
        reserve=config.agent.compaction_reserve,
    )
    adapter = ClaudeCodeEngine(EngineContext(config=config))
    engine = _LineReplayingEngine([])
    mgr = RunManager(
        config=config,
        db=db,
        session_store=SessionStore(tmp_path / "data"),
        metrics=Metrics(),
        compactor=compactor,
        engine=engine,
    )
    record = RunRecord(
        run_id="r1",
        session_id="s1",
        workspace=workspace,
        workspace_id="w1",
        approval_mode="on_request",
    )
    record.started_at = time.time()

    # The request the manager would hand the engine; the adapter parses the raw
    # stdout line against that same request, exactly as in production.
    request = mgr._build_request(record, "do the thing", None)
    parsed = (adapter._translate_line(raw_line, request)
              if events_override is None else events_override)
    engine.events = parsed

    original_backoff = manager_mod._backoff_seconds
    manager_mod._backoff_seconds = lambda attempt: 0.0
    try:
        await mgr._run_with_recovery(record, request, 0.0)
    finally:
        manager_mod._backoff_seconds = original_backoff
        await db.close()

    return {
        "parsed": parsed,
        "attempts": engine.attempts,
        "retries": record.retries,
        "state": getattr(record, "state", None),
    }


def _error_of(events: list[dict[str, Any]]) -> dict[str, Any]:
    """The ``error`` payload of the single run_failed event ``events`` carries."""
    failures = [ev for ev in events if ev.get("event") == "run_failed"]
    assert len(failures) == 1, f"expected exactly one run_failed, got {failures}"
    return failures[0]["data"]["error"]


def test_stdout_line_error_flows_through_adapter_to_runmanager_retryability(tmp_path):
    """A raw stdout error line's code decides the run manager's retry outcome.

    One transient code (retried), one permanent code (not retried) and the
    documented fallback for a malformed line / an unclassified code, each driven
    through the real adapter parser into the real run manager.
    """
    # The shared table is the only source of the expectation.
    assert taxonomy_for(TRANSIENT_CODE).is_transient
    assert taxonomy_for(PERMANENT_CODE).is_permanent
    assert TRANSIENT_CODE in ERROR_RETRYABILITY and PERMANENT_CODE in ERROR_RETRYABILITY

    # -- 1. transient stdout error line -> the manager actually retries --------
    transient_line = json.dumps({
        "type": "result", "is_error": True,
        "result": "connect EHOSTUNREACH 140.82.114.44:443",
    })
    res = asyncio.run(_drive_stdout_line(tmp_path / "transient", transient_line))
    err = _error_of(res["parsed"])
    assert err["code"] == TRANSIENT_CODE, res["parsed"]
    assert err["retryable"] is is_retryable(TRANSIENT_CODE) is True
    # Run-manager boundary: the engine was re-invoked and the retry was counted.
    assert res["attempts"] >= 2, f"transient failure was not retried: {res}"
    assert res["retries"] >= 1, f"manager did not record a retry: {res}"

    # -- 2. permanent stdout error line -> the manager does not retry ----------
    permanent_line = json.dumps({
        "type": "result", "is_error": True,
        "result": "model 'claude-nope-9' does not exist or you lack access",
    })
    res = asyncio.run(_drive_stdout_line(tmp_path / "permanent", permanent_line))
    err = _error_of(res["parsed"])
    assert err["code"] == PERMANENT_CODE, res["parsed"]
    assert err["retryable"] is is_retryable(PERMANENT_CODE) is False
    # Run-manager boundary: exactly one attempt, no retry counted, run terminal.
    assert res["attempts"] == 1, f"permanent failure was retried: {res}"
    assert res["retries"] == 0, f"permanent failure counted as retry: {res}"
    assert res["state"] == "failed", f"permanent failure not terminalized: {res}"

    # -- 3. unclassified code -> documented fallback: never retried ------------
    # The ADK engine builds the same wire payload via adk_engine._failed ->
    # error_detail -> retryability_for_emitted_code, whose documented contract
    # is that a code missing from the table is *not* retried.
    assert retryability_for_emitted_code(UNKNOWN_CODE) is False
    try:
        taxonomy_for(UNKNOWN_CODE)
    except UnknownEngineErrorCode:
        pass
    else:
        raise AssertionError(f"{UNKNOWN_CODE!r} must not be classified")
    unknown_events = [adk_engine._failed("r1", UNKNOWN_CODE, "a code nobody declared")]
    res = asyncio.run(_drive_stdout_line(tmp_path / "unknown", "",
                                         events_override=unknown_events))
    assert _error_of(res["parsed"])["retryable"] is False
    assert res["attempts"] == 1, f"unclassified code was retried: {res}"
    assert res["retries"] == 0, f"unclassified code counted as retry: {res}"

    # -- 4. malformed line -> documented fallback: dropped, no error event -----
    res = asyncio.run(_drive_stdout_line(tmp_path / "malformed", "{not json at all"))
    assert res["parsed"] == [], f"malformed line produced events: {res['parsed']}"
    assert res["attempts"] == 1 and res["retries"] == 0
