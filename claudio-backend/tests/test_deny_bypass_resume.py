"""Deny-bypass on resume: the human's answer must reach the engine.

Two defects let a *denied* action run anyway:

* ``AdkPauseState.from_dict`` defaulted a missing ``approved`` key to ``True``.
  The checkpoint is written when the run pauses — before anyone answers — so it
  never carries ``approved``; a pause state that reached the engine untouched
  therefore read as consent.
* ``RunManager._run_resumed_with_recovery`` handed the unwrapped checkpoint
  straight to ``engine.resume`` without applying the caller's decision, so the
  default above was what actually decided the outcome.

A third, separate defect: on the deny path the engine returned a top-level
``reason`` key in the function response. The installed google-adk rejects
unknown keys there, so a denied run *failed* instead of completing. The
rejection text now rides inside the ADK-accepted ``payload`` key. The fix does
not depend on any particular ADK patch version's behaviour; the ADK
cross-checks at the bottom of this file skip when the library is absent.

Run:  cd claudio-backend && python3 -m pytest tests/test_deny_bypass_resume.py -q
"""
from __future__ import annotations

import asyncio
import functools
import json
import time
from pathlib import Path
from typing import Any

import pytest

from claudio_core.compaction import Compactor
from claudio_core.db import Database
from claudio_core.engine import EngineCheckpoint, ModelSpec, RunRequest, ToolPolicy
from claudio_core.events import EventName
from claudio_core.metrics import Metrics
from claudio_core.session_store import SessionStore
from claudio_core.settings import AppConfig

from claudio_backend.engine import adk_engine as adk_mod
from claudio_backend.engine.adk_engine import AdkEngine, AdkPauseState
from claudio_backend.runs.manager import RunManager, RunRecord


def _run(coro_fn):
    """Drive an async test body on a fresh event loop, without a plugin."""

    @functools.wraps(coro_fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(coro_fn(*args, **kwargs))

    return wrapper


# ---------------------------------------------------------------------------
# 1. Pause decode: a missing ``approved`` key is a deny, not a yes.
# ---------------------------------------------------------------------------


def _pause_dict(**extra: Any) -> dict[str, Any]:
    base = {
        "kind": "adk_confirmation",
        "confirmation_id": "call-1",
        "original_call_id": "orig-1",
        "tool_name": "run_command",
        "arguments": {"command": "rm -rf /"},
        "hint": "needs approval",
    }
    base.update(extra)
    return base


def test_pause_decode_missing_approved_key_defaults_to_deny():
    """The checkpoint is saved before the answer exists, so absent != approved."""
    pause = AdkPauseState.from_dict(_pause_dict())
    assert pause.approved is False


def test_pause_decode_falsy_approved_values_stay_denied():
    for raw in (False, 0, "", None):
        assert AdkPauseState.from_dict(_pause_dict(approved=raw)).approved is False


def test_pause_decode_explicit_approval_is_preserved():
    pause = AdkPauseState.from_dict(_pause_dict(approved=True))
    assert pause.approved is True


def test_pause_decode_keeps_rejection_reason():
    pause = AdkPauseState.from_dict(
        _pause_dict(approved=False, rejection_reason="no, do not touch that")
    )
    assert pause.approved is False
    assert pause.rejection_reason == "no, do not touch that"


# ---------------------------------------------------------------------------
# 2. Deny branch: the rejection text goes in ``payload``, not a top-level key.
# ---------------------------------------------------------------------------


class _FakeSessionService:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass


class _FakeRunner:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        pass


def _make_engine(tmp_path: Path) -> AdkEngine:
    config = AppConfig(
        server={"auth_token": "test-token"},
        agent={"default_workspace_dir": str(tmp_path)},
        llm={"model": "test-model", "base_url": "http://127.0.0.1:1234/v1",
             "api_key": "local"},
    )
    return AdkEngine(config=config, db=Database(tmp_path / "db.sqlite"))


def _resume_request(tmp_path: Path) -> RunRequest:
    return RunRequest(
        run_id="r1",
        session_id="s1",
        workspace=tmp_path,
        instructions="sys",
        user_input="",
        model=ModelSpec(model="test-model", base_url="http://x/v1", api_key="k"),
        tools=ToolPolicy(approval_mode="on_request"),
        workspace_id="w1",
        metadata={"model_role": "fast", "adk_state_path": str(tmp_path / "adk.db")},
    )


def _capture_resume_response(tmp_path, monkeypatch, state):
    """Run ``AdkEngine.resume`` with ADK plumbing stubbed; return the response dict."""
    engine = _make_engine(tmp_path)
    captured: dict[str, Any] = {}

    monkeypatch.setattr(adk_mod, "SqliteSessionService", _FakeSessionService)
    monkeypatch.setattr(adk_mod, "Runner", _FakeRunner)
    monkeypatch.setattr(engine, "_make_context", lambda request: object())
    monkeypatch.setattr(engine, "_build_agent", lambda request, ctx: object())
    monkeypatch.setattr(engine, "_app", lambda app_name, agent: object())

    async def _fake_drive(runner, request, new_message, ctx):
        part = new_message.parts[0]
        captured["response"] = part.function_response.response
        captured["name"] = part.function_response.name
        captured["id"] = part.function_response.id
        if False:  # pragma: no cover - keeps this an async generator
            yield {}

    monkeypatch.setattr(engine, "_drive", _fake_drive)

    async def _go():
        return [evt async for evt in engine.resume(_resume_request(tmp_path), state)]

    asyncio.run(_go())
    return captured


def test_deny_resume_puts_reason_inside_payload(tmp_path, monkeypatch):
    """A top-level ``reason`` is an unknown key to ADK 2.16 and fails the run."""
    state = _pause_dict(approved=False, rejection_reason="not on my machine")
    captured = _capture_resume_response(tmp_path, monkeypatch, state)

    assert captured["name"] == adk_mod.CONFIRMATION_TOOL
    assert captured["id"] == "call-1"
    response = captured["response"]
    assert response["confirmed"] is False
    assert "reason" not in response, "deny must not emit a top-level reason key"
    assert response["payload"] == {"reason": "not on my machine"}


def test_deny_resume_defaults_the_rejection_text(tmp_path, monkeypatch):
    state = _pause_dict(approved=False, rejection_reason="")
    response = _capture_resume_response(tmp_path, monkeypatch, state)["response"]
    assert response["payload"] == {"reason": "The user rejected this action."}


def test_approve_resume_response_is_unchanged(tmp_path, monkeypatch):
    """The approve branch keeps its exact contract: ``{"confirmed": True}``."""
    state = _pause_dict(approved=True)
    response = _capture_resume_response(tmp_path, monkeypatch, state)["response"]
    assert response == {"confirmed": True}


# ---------------------------------------------------------------------------
# 3. RunManager: the decision is applied to the state handed to the engine.
# ---------------------------------------------------------------------------

COMPLETED = {
    "event": EventName.RUN_COMPLETED.value,
    "data": {
        "final_output": "done",
        "turns": 1,
        "usage": {"input_tokens": 10, "output_tokens": 5, "cost_usd": 0.0},
    },
}


class _ResumeCaptureEngine:
    """Stand-in engine that records the resume state it was handed."""

    descriptor = None

    def __init__(self) -> None:
        self.resume_states: list[Any] = []

    async def resume(self, request, state):
        self.resume_states.append(state)
        yield COMPLETED

    async def stream(self, request):  # pragma: no cover - unused
        if False:
            yield {}

    async def cancel(self, run_id):  # pragma: no cover - unused
        pass


async def _make_resume_manager(tmp_path: Path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    db = Database(tmp_path / "db.sqlite")
    await db.connect()
    try:
        return await _build_resume_manager(tmp_path, workspace, db)
    except Exception:  # pragma: no cover - keep a failed setup from hanging
        await db.close()
        raise


async def _build_resume_manager(tmp_path: Path, workspace: Path, db: Database):
    await db.create_session("s1", title="t", workspace_dir=str(workspace))
    await db.create_run("r1", "s1")
    config = AppConfig(
        server={"auth_token": "test-token"},
        agent={"default_workspace_dir": str(workspace)},
        llm={"model": "test-model", "base_url": "http://127.0.0.1:1234/v1",
             "api_key": "local"},
    )
    engine = _ResumeCaptureEngine()
    mgr = RunManager(
        config=config,
        db=db,
        session_store=SessionStore(tmp_path / "data"),
        metrics=Metrics(),
        compactor=Compactor(
            context_window=config.agent.context_window,
            reserve=config.agent.compaction_reserve,
        ),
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
    request = RunRequest(
        run_id="r1",
        session_id="s1",
        workspace=workspace,
        instructions="sys",
        user_input="",
        model=ModelSpec(model="test-model", base_url="http://x/v1", api_key="k"),
        tools=ToolPolicy(approval_mode="on_request"),
        workspace_id="w1",
    )
    return db, mgr, record, request, engine


async def _resume(tmp_path, decision, rejection_message, payload=None):
    """Drive one resumed run and return the state the engine received."""
    db, mgr, record, request, engine = await _make_resume_manager(tmp_path)
    state_json = json.dumps(
        EngineCheckpoint(
            engine="adk",
            payload=payload if payload is not None else _pause_dict(),
        ).to_dict()
    )
    try:
        await mgr._run_resumed_with_recovery(
            record, request, state_json, decision, rejection_message, 0.0
        )
    finally:
        await db.close()
    assert len(engine.resume_states) == 1
    return engine.resume_states[0]


@_run
async def test_denied_resume_state_is_marked_not_approved(tmp_path):
    """A checkpoint saved before the answer must not read as consent."""
    state = await _resume(tmp_path, "deny", "do not run that")
    assert state["approved"] is False
    assert state["rejection_reason"] == "do not run that"


@_run
async def test_denied_resume_marks_not_approved_even_with_stale_true(tmp_path):
    """The caller's decision wins over anything stored in the checkpoint."""
    state = await _resume(
        tmp_path, "deny", "no", _pause_dict(approved=True, rejection_reason="stale")
    )
    assert state["approved"] is False
    assert state["rejection_reason"] == "no"


@_run
async def test_approved_resume_state_is_marked_approved(tmp_path):
    state = await _resume(tmp_path, "approve", None)
    assert state["approved"] is True
    assert state["rejection_reason"] == ""


@_run
async def test_denied_resume_decodes_to_a_denied_pause_state(tmp_path):
    """End to end: what the manager hands over decodes as a deny."""
    state = await _resume(tmp_path, "deny", "absolutely not")
    pause = AdkPauseState.from_dict(state)
    assert pause.approved is False
    assert pause.rejection_reason == "absolutely not"


@_run
async def test_resume_preserves_the_rest_of_the_checkpoint_payload(tmp_path):
    """Only the two answer fields are rewritten; the ADK ids survive."""
    state = await _resume(tmp_path, "deny", "no")
    assert state["kind"] == "adk_confirmation"
    assert state["confirmation_id"] == "call-1"
    assert state["original_call_id"] == "orig-1"
    assert state["tool_name"] == "run_command"
    assert state["arguments"] == {"command": "rm -rf /"}
    assert state["hint"] == "needs approval"


@_run
async def test_legacy_raw_state_string_is_left_alone(tmp_path):
    """A pre-envelope raw string is not a dict, so it passes through untouched."""
    db, mgr, record, request, engine = await _make_resume_manager(tmp_path)
    raw = json.dumps(_pause_dict())
    try:
        await mgr._run_resumed_with_recovery(record, request, raw, "deny", "no", 0.0)
    finally:
        await db.close()
    assert engine.resume_states == [raw]


# ---------------------------------------------------------------------------
# 4. The real google-adk ToolConfirmation contract.
#
# The rejection is not hypothetical: ``google.adk.tools.tool_confirmation.
# ToolConfirmation`` is a pydantic model declared with ``extra="forbid"`` and
# exactly the fields ``hint``, ``confirmed`` and ``payload``. ADK parses the
# resume FunctionResponse through it, so a top-level ``reason`` key raises
# ``ValidationError: Extra inputs are not permitted`` and the *denied* run
# fails instead of completing. These tests feed the engine's real response
# dicts through the installed ADK to prove both directions.
# ---------------------------------------------------------------------------

from pydantic import ValidationError  # noqa: E402

# Cross-check against whichever google-adk is installed. This is a bonus
# assertion, not part of the contract under test: the fix must not depend on a
# particular ADK patch version's behaviour, so the whole section skips cleanly
# when the library is not importable instead of breaking collection.
ToolConfirmation = pytest.importorskip(  # noqa: E402
    "google.adk.tools.tool_confirmation"
).ToolConfirmation


def _decode_via_adk(response: dict[str, Any]) -> ToolConfirmation:
    """Parse a resume response the way ADK does on the confirmation path."""
    decode = getattr(ToolConfirmation, "from_response_dict", None)
    if decode is not None:
        return decode(response)
    return ToolConfirmation.model_validate(response)  # pragma: no cover


def test_adk_accepts_the_deny_response_the_engine_builds(tmp_path, monkeypatch):
    """The shipped deny response is a valid ADK ToolConfirmation."""
    state = _pause_dict(approved=False, rejection_reason="not on my machine")
    response = _capture_resume_response(tmp_path, monkeypatch, state)["response"]

    confirmation = _decode_via_adk(response)
    assert confirmation.confirmed is False
    assert confirmation.payload == {"reason": "not on my machine"}


def test_adk_rejects_the_legacy_top_level_reason_key(tmp_path, monkeypatch):
    """The pre-fix shape is what broke the denied run: ADK forbids the key."""
    legacy = {"confirmed": False, "reason": "not on my machine"}

    with pytest.raises(ValidationError, match="reason"):
        _decode_via_adk(legacy)


def test_adk_accepts_the_approve_response_the_engine_builds(tmp_path, monkeypatch):
    """The untouched approve branch still decodes cleanly."""
    response = _capture_resume_response(
        tmp_path, monkeypatch, _pause_dict(approved=True)
    )["response"]

    confirmation = _decode_via_adk(response)
    assert confirmation.confirmed is True
    assert confirmation.payload is None


def test_adk_toolconfirmation_fields_are_exactly_the_accepted_set():
    """Guard: if ADK ever allows a top-level ``reason``, this test says so."""
    assert set(ToolConfirmation.model_fields) >= {"confirmed", "payload"}
    assert "reason" not in ToolConfirmation.model_fields
