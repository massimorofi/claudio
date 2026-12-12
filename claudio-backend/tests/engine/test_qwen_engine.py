"""Qwen Code engine tests (quencode spec).

Factory registration, argv construction against the spec's documented
invocation (``qwen -p <prompt> --output-format stream-json`` + model /
approval-mode / system-prompt / resume flags), and stream-json parsing driven
end-to-end by a FAKE qwen CLI (an executable script emitting a known JSONL
transcript) -- no network, no real binary, no credentials.

Run:  cd claudio-backend && python -m pytest tests/engine/test_qwen_engine.py -q
"""
from __future__ import annotations

import asyncio
import json
import os
import stat
import uuid
from pathlib import Path

import pytest

from claudio_core.engine import EngineError, ModelSpec, RunRequest, ToolPolicy
from claudio_core.settings import AppConfig
from claudio_core.events import EventName

from claudio_backend.engine import create_engine
from claudio_backend.engine.base import EngineContext
from claudio_backend.engine.qwen_code import QwenCodeEngine


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _write_fake_cli(tmp_path: Path, name: str, body: str) -> str:
    """Create an executable fake qwen CLI script and return its absolute path."""
    script = tmp_path / name
    script.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return str(script)


def _config() -> AppConfig:
    return AppConfig.model_validate({
        "llm": {
            "model": "qwen3-coder",
            "base_url": "http://127.0.0.1:9999/v1",
            "api_key": "sk-test-secret",
        },
    })


def _engine(tmp_path: Path, body: str | None = None) -> QwenCodeEngine:
    eng = create_engine(_config(), db=None, kind="qwen_code")
    assert isinstance(eng, QwenCodeEngine)
    if body is not None:
        eng._binary = _write_fake_cli(tmp_path, "qwen.py", body)
    return eng


def _request(tmp_path: Path, prompt: str = "hi", instructions: str = "") -> RunRequest:
    return RunRequest(
        run_id="r1", session_id=f"s-{uuid.uuid4().hex}",
        workspace=tmp_path, instructions=instructions, user_input=prompt,
        model=ModelSpec(model="qwen3-coder"), tools=ToolPolicy(),
    )


def _collect(engine, request) -> list[dict]:
    async def go():
        return [e async for e in engine.stream(request)]
    return asyncio.run(go())


def _after(argv: list[str], flag: str) -> str:
    """Value following ``flag`` in the argv list."""
    return argv[argv.index(flag) + 1]


def _jsonl_body(*objs: dict) -> str:
    lines = "".join(f"print(json.dumps({obj!r}))\n" for obj in objs)
    return "import json\n" + lines


# ---------------------------------------------------------------------------
# (a) factory registration
# ---------------------------------------------------------------------------

def test_factory_returns_qwen_engine_for_id():
    eng = create_engine(AppConfig(), db=None, kind="qwen_code")
    assert isinstance(eng, QwenCodeEngine)
    assert eng.descriptor.id == "qwen_code"


def test_factory_resolves_qwen_short_alias():
    eng = create_engine(AppConfig(), db=None, kind="qwen")
    assert isinstance(eng, QwenCodeEngine)


def test_factory_resolves_qwen_via_env_selector(monkeypatch):
    # CLAUDIO_ENGINE wins over engine.kind, exactly like claude/opencode.
    monkeypatch.setenv("CLAUDIO_ENGINE", "qwen_code")
    eng = create_engine(AppConfig(), db=None)
    assert isinstance(eng, QwenCodeEngine)


def test_factory_unknown_engine_still_raises():
    with pytest.raises(EngineError):
        create_engine(AppConfig(), db=None, kind="bogus")


def test_qwen_descriptor_capabilities_honest():
    # Headless -p mode cannot return approval decisions -> approvals=False.
    caps = create_engine(AppConfig(), db=None, kind="qwen_code").capabilities()
    assert caps.streaming is True and caps.tools is True
    assert caps.approvals is False and caps.usage_reporting is True


# ---------------------------------------------------------------------------
# (b) argv construction (spec §3.2/§3.3: `qwen -p ... --output-format stream-json`)
# ---------------------------------------------------------------------------

def test_argv_matches_spec_for_representative_request(tmp_path):
    eng = _engine(tmp_path)
    eng._binary = "/usr/local/bin/qwen"
    req = _request(tmp_path, prompt="fix the bug", instructions="You are Claudio.")
    argv = eng._argv(req)

    assert isinstance(argv, list) and all(isinstance(a, str) for a in argv)
    assert argv[0] == "/usr/local/bin/qwen"
    # prompt via the documented -p interface, streaming JSONL output
    assert _after(argv, "-p") == "fix the bug"
    assert _after(argv, "--output-format") == "stream-json"
    # model from Claudio's llm.model
    assert _after(argv, "--model") == "qwen3-coder"
    # Claudio's assembled instructions go through the system-prompt interface
    assert _after(argv, "--append-system-prompt") == "You are Claudio."
    # permission mapping: ToolPolicy default "on_request" -> qwen "default";
    # never the unrestricted "yolo" mode
    assert _after(argv, "--approval-mode") == "default"
    assert "yolo" not in argv


def test_argv_adds_resume_for_stored_native_session(tmp_path):
    eng = _engine(tmp_path)
    eng._binary = "qwen"
    req = _request(tmp_path)
    eng._save_native_session(req.session_id, "qses-abc")
    argv = eng._argv(req)
    assert _after(argv, "--resume") == "qses-abc"


def test_argv_never_carries_credentials(tmp_path):
    eng = _engine(tmp_path)
    eng._binary = "qwen"
    argv = eng._argv(_request(tmp_path))
    assert "sk-test-secret" not in json.dumps(argv)


def test_env_materializes_qwen_provider_vars(tmp_path):
    eng = _engine(tmp_path)
    env = eng._env()
    # Qwen-documented OpenAI-compatible names, from Claudio's llm.* (spec §4)
    assert env["OPENAI_API_KEY"] == "sk-test-secret"
    assert env["OPENAI_BASE_URL"] == "http://127.0.0.1:9999/v1"
    assert env["OPENAI_MODEL"] == "qwen3-coder"
    # isolated HOME under the engine's private config dir
    assert env["HOME"].endswith("qwen-code")


def test_start_validates_binary_and_captures_version(tmp_path):
    eng = _engine(tmp_path, "print('0.5.2')")
    asyncio.run(eng.start())
    assert eng.descriptor.version == "0.5.2"

    missing = create_engine(_config(), db=None, kind="qwen_code")
    missing._binary = "/no/such/qwen"
    with pytest.raises(EngineError):
        asyncio.run(missing.start())


def test_reload_config_rejects_engine_change(tmp_path, monkeypatch):
    eng = _engine(tmp_path)
    with pytest.raises(EngineError):
        eng.reload_config(AppConfig())  # effective engine is adk
    monkeypatch.setenv("CLAUDIO_ENGINE", "qwen_code")
    eng.reload_config(AppConfig())  # same effective engine -> accepted


# ---------------------------------------------------------------------------
# (c) stream-json parsing — well-formed fixture
# ---------------------------------------------------------------------------

def test_parses_wellformed_stream_into_normalised_events(tmp_path):
    body = _jsonl_body(
        {"type": "system", "subtype": "init", "session_id": "qses-abc"},
        {"type": "assistant", "message": {"content": [
            {"type": "thinking", "thinking": "plan first"},
            {"type": "text", "text": "Hello"},
        ]}},
        {"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": "t1", "name": "write_file",
             "input": {"file_path": "a.txt"}},
        ]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t1", "content": "ok",
             "is_error": False},
        ]}},
        {"type": "result", "subtype": "success", "result": "Hello",
         "session_id": "qses-abc", "num_turns": 1,
         "usage": {"input_tokens": 10, "output_tokens": 3}},
    )
    eng = _engine(tmp_path, body)
    events = _collect(eng, _request(tmp_path))
    kinds = [e["event"] for e in events]

    assert kinds.count(EventName.RUN_COMPLETED.value) == 1
    assert kinds[-1] == EventName.RUN_COMPLETED.value
    assert EventName.RUN_FAILED.value not in kinds

    assert {"event": EventName.REASONING.value, "data": {"text": "plan first"}} in events
    tok = [e for e in events if e["event"] == EventName.TOKEN.value]
    assert tok and tok[0]["data"]["text"] == "Hello"

    tc = [e for e in events if e["event"] == EventName.TOOL_CALL.value][0]
    assert tc["data"]["call_id"] == "t1"
    assert tc["data"]["name"] == "write_file"  # canonical name
    assert isinstance(tc["data"]["arguments"], str)
    assert json.loads(tc["data"]["arguments"]) == {"file_path": "a.txt"}

    tr = [e for e in events if e["event"] == EventName.TOOL_RESULT.value][0]
    assert tr["data"]["call_id"] == "t1" and tr["data"]["output"] == "ok"
    assert tr["data"]["is_error"] is False

    done = events[-1]
    assert done["data"]["final_output"] == "Hello"
    assert done["data"]["usage"]["input_tokens"] == 10
    assert done["data"]["usage"]["output_tokens"] == 3


def test_session_id_persisted_during_run_enables_resume_next_turn(tmp_path):
    body = _jsonl_body(
        {"type": "system", "subtype": "init", "session_id": "qses-keep"},
        {"type": "result", "subtype": "success", "result": "done",
         "session_id": "qses-keep", "usage": {}},
    )
    eng = _engine(tmp_path, body)
    req = _request(tmp_path)
    _collect(eng, req)
    assert eng._load_native_session(req.session_id) == "qses-keep"
    assert _after(eng._argv(req), "--resume") == "qses-keep"


def test_stale_resume_retries_fresh_once(tmp_path):
    # With --resume the fake CLI reports the stale session; without it, it
    # answers normally -- the adapter must clear the id and retry once.
    body = (
        "import sys, json\n"
        "if '--resume' in sys.argv:\n"
        "    print(json.dumps({'type':'result','is_error':True,"
        "                     'result':'No conversation found with session ID qses-stale'}))\n"
        "else:\n"
        "    print(json.dumps({'type':'result','subtype':'success',"
        "                     'result':'fresh answer','session_id':'qses-new','usage':{}}))\n"
    )
    eng = _engine(tmp_path, body)
    req = _request(tmp_path)
    eng._save_native_session(req.session_id, "qses-stale")
    events = _collect(eng, req)
    kinds = [e["event"] for e in events]
    assert kinds.count(EventName.RUN_COMPLETED.value) == 1
    assert EventName.RUN_FAILED.value not in kinds
    assert events[-1]["data"]["final_output"] == "fresh answer"
    assert eng._load_native_session(req.session_id) == "qses-new"


# ---------------------------------------------------------------------------
# (c) stream-json parsing — malformed / failure fixtures
# ---------------------------------------------------------------------------

def test_malformed_output_with_nonzero_exit_fails_run(tmp_path):
    # Garbage on stdout AND a non-zero exit: exactly one run_failed, never a
    # success-shaped fallback (spec §3.3).
    eng = _engine(tmp_path, "print('this is not json')\nimport sys\nsys.exit(1)\n")
    events = _collect(eng, _request(tmp_path))
    kinds = [e["event"] for e in events]
    assert kinds.count(EventName.RUN_FAILED.value) == 1
    assert EventName.RUN_COMPLETED.value not in kinds
    err = events[0]["data"]["error"]
    assert err["code"] == "engine_config_error"
    assert "exited with code 1" in err["message"]


def test_unusable_stream_with_clean_exit_is_not_success(tmp_path):
    # Exit 0 but the stream carried no usable response: must fail, not
    # synthesize an empty success (spec §3.3).
    eng = _engine(tmp_path, "print('garbage line')\nprint('42')\n")
    events = _collect(eng, _request(tmp_path))
    kinds = [e["event"] for e in events]
    assert kinds.count(EventName.RUN_FAILED.value) == 1
    assert EventName.RUN_COMPLETED.value not in kinds


def test_explicit_error_result_fails_run(tmp_path):
    body = _jsonl_body(
        {"type": "result", "is_error": True, "result": "model not found"},
    )
    eng = _engine(tmp_path, body)
    events = _collect(eng, _request(tmp_path))
    kinds = [e["event"] for e in events]
    assert kinds.count(EventName.RUN_FAILED.value) == 1
    assert EventName.RUN_COMPLETED.value not in kinds
    assert "model not found" in events[0]["data"]["error"]["message"]


def test_unknown_event_types_ignored_malformed_lines_skipped(tmp_path):
    # Unknown protocol types are ignored like the existing adapters do; a
    # malformed line in the middle does not derail the well-formed stream.
    body = (
        "import json\n"
        "print(json.dumps({'type':'system','subtype':'init','session_id':'s'}))\n"
        "print('not json at all')\n"
        "print(json.dumps({'type':'some_future_event','data':{}}))\n"
        "print(json.dumps({'type':'result','subtype':'success','result':'ok',"
        "                 'session_id':'s','usage':{}}))\n"
    )
    eng = _engine(tmp_path, body)
    events = _collect(eng, _request(tmp_path))
    kinds = [e["event"] for e in events]
    assert kinds.count(EventName.RUN_COMPLETED.value) == 1
    assert EventName.RUN_FAILED.value not in kinds


# ---------------------------------------------------------------------------
# conversation mirror
# ---------------------------------------------------------------------------

def test_conversation_mirror_roundtrip(tmp_path):
    eng = _engine(tmp_path, "print('x')")
    sid = f"mirror-{os.getpid()}-{id(eng)}"
    wid = f"ws-{os.getpid()}-{id(eng)}"

    async def go():
        assert await eng.get_conversation_items(sid, wid) == []
        await eng.replace_conversation(sid, wid, "SUMMARY")
        items = await eng.get_conversation_items(sid, wid)
        assert items and "SUMMARY" in json.dumps(items)

    asyncio.run(go())
