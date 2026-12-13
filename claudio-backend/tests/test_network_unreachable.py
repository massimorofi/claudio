"""Network-unreachable upstream errors map to a distinct retryable code.

Regression: when the host has no route to the provider (EHOSTUNREACH /
ENETUNREACH / ETIMEDOUT / "No internet route"), the CLI engines surfaced the
failure as ``engine_config_error`` with ``retryable: false`` -- a terminal 500
that stopped the run even though the fault is transient connectivity. The
adapters now map these to ``network_unreachable`` with ``retryable: true``, and
the runs-manager retryability table treats that code (and its message markers)
as retryable instead of terminal.

Driven end-to-end against FAKE CLIs (executable scripts emitting a known
transcript) -- no network, no real binaries, exactly like the issue #57 suite.

Run:  cd claudio-backend && python -m pytest tests/test_network_unreachable.py -q
"""
from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path

from claudio_core.engine import ModelSpec, RunRequest, ToolPolicy
from claudio_core.settings import AppConfig
from claudio_core.events import EventName

from claudio_backend.engine import create_engine
from claudio_backend.engine.base import EngineContext
from claudio_backend.engine.claude_code import ClaudeCodeEngine
from claudio_backend.engine.opencode import OpenCodeEngine
from claudio_backend.engine.qwen_code import QwenCodeEngine
from claudio_backend.runs.manager import (
    _TERMINAL_FAILURE_CODES,
    _is_network_unreachable_error,
)


def _write_fake_cli(tmp_path: Path, name: str, body: str) -> str:
    script = tmp_path / name
    script.write_text("#!/usr/bin/env python3\n" + body, encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return str(script)


def _request(tmp_path: Path, prompt: str = "hi") -> RunRequest:
    return RunRequest(
        run_id="r1", session_id="s1", workspace=tmp_path, instructions="",
        user_input=prompt, model=ModelSpec(model="m"), tools=ToolPolicy(),
    )


def _collect(engine, request) -> list[dict]:
    async def go():
        return [e async for e in engine.stream(request)]
    return asyncio.run(go())


def _failed_event(events: list[dict]) -> dict:
    fails = [e for e in events if e["event"] == EventName.RUN_FAILED.value]
    assert fails, f"no RUN_FAILED in {[e['event'] for e in events]}"
    return fails[0]


def _claude_engine(tmp_path: Path, body: str) -> ClaudeCodeEngine:
    cli = _write_fake_cli(tmp_path, "claude.py", body)
    cfg = AppConfig.model_validate({
        "llm": {"base_url": "https://api.anthropic.com/v1", "api_key": "k"},
        "engine": {"kind": "claude_code", "claude_code": {"binary": cli}},
    })
    return ClaudeCodeEngine(EngineContext(config=cfg, db=None))


def _opencode_engine(tmp_path: Path, body: str) -> OpenCodeEngine:
    cli = _write_fake_cli(tmp_path, "opencode.py", body)
    cfg = AppConfig.model_validate({
        "engine": {"kind": "opencode", "opencode": {"binary": cli}},
    })
    return OpenCodeEngine(EngineContext(config=cfg, db=None))


def _qwen_engine(tmp_path: Path, body: str) -> QwenCodeEngine:
    cfg = AppConfig.model_validate({
        "llm": {"model": "qwen3-coder", "base_url": "http://127.0.0.1:9999/v1",
                "api_key": "sk-test"},
    })
    eng = create_engine(cfg, db=None, kind="qwen_code")
    assert isinstance(eng, QwenCodeEngine)
    eng._binary = _write_fake_cli(tmp_path, "qwen.py", body)
    return eng


# ---------------------------------------------------------------------------
# Adapter mapping: EHOSTUNREACH via the CLI error-result line
# ---------------------------------------------------------------------------

def test_claude_code_ehostunreach_result_is_network_unreachable_retryable(tmp_path):
    # The CLI exits 0 but flags the result as an error whose text reports no
    # route to the provider: transient connectivity, not a config fault.
    body = (
        "import sys;sys.stdin.read()\nimport json\n"
        "print(json.dumps({'type':'result','result':"
        "\"API Error: No internet route to api.anthropic.com (EHOSTUNREACH)\","
        "'is_error':True,'usage':{}}))\n"
    )
    eng = _claude_engine(tmp_path, body)
    err = _failed_event(_collect(eng, _request(tmp_path)))["data"]["error"]
    assert err["code"] == "network_unreachable"
    assert err["retryable"] is True


def test_claude_code_ehostunreach_process_error_is_network_unreachable_retryable(tmp_path):
    # The CLI exits non-zero with the connect error on stderr: the shared
    # subprocess runner raises ProcessError and the adapter must classify the
    # network marker before falling through to engine_config_error.
    body = (
        "import sys;sys.stdin.read()\n"
        "sys.stderr.write('Error: connect EHOSTUNREACH 160.79.104.10:443\\n')\n"
        "sys.exit(1)\n"
    )
    eng = _claude_engine(tmp_path, body)
    err = _failed_event(_collect(eng, _request(tmp_path)))["data"]["error"]
    assert err["code"] == "network_unreachable"
    assert err["retryable"] is True


# ---------------------------------------------------------------------------
# Adapter mapping: ENETUNREACH (OpenCode error line)
# ---------------------------------------------------------------------------

def test_opencode_enetunreach_error_line_is_network_unreachable_retryable(tmp_path):
    body = (
        "import json\n"
        "print(json.dumps({'type':'error','error':{'name':'APIError',"
        "'data':{'message':'connect ENETUNREACH 1.1.1.1:443 - network is unreachable'}}}))\n"
    )
    eng = _opencode_engine(tmp_path, body)
    err = _failed_event(_collect(eng, _request(tmp_path)))["data"]["error"]
    assert err["code"] == "network_unreachable"
    assert err["retryable"] is True


# ---------------------------------------------------------------------------
# Adapter mapping: ETIMEDOUT (Qwen Code error-result line)
# ---------------------------------------------------------------------------

def test_qwen_etimedout_result_is_network_unreachable_retryable(tmp_path):
    body = (
        "import json\n"
        "print(json.dumps({'type':'result','result':"
        "\"Request failed: connect ETIMEDOUT 160.79.104.10:443\","
        "'is_error':True,'usage':{}}))\n"
    )
    eng = _qwen_engine(tmp_path, body)
    err = _failed_event(_collect(eng, _request(tmp_path)))["data"]["error"]
    assert err["code"] == "network_unreachable"
    assert err["retryable"] is True


# ---------------------------------------------------------------------------
# Manager retryability table
# ---------------------------------------------------------------------------

def test_network_unreachable_markers_are_detected():
    for message in (
        "connect EHOSTUNREACH 160.79.104.10:443",
        "connect ENETUNREACH 1.1.1.1:443",
        "connect ETIMEDOUT 160.79.104.10:443",
        "No internet route to api.anthropic.com",
    ):
        assert _is_network_unreachable_error({"message": message}), message


def test_network_unreachable_is_retryable_not_terminal():
    # The distinct code must be retryable and must not sit in the terminal set
    # (unlike engine_config_error, which stays terminal for real config faults).
    err = {"code": "network_unreachable",
           "message": "connect EHOSTUNREACH 160.79.104.10:443",
           "retryable": True}
    assert err["retryable"] is True
    assert "network_unreachable" not in _TERMINAL_FAILURE_CODES
    assert _is_network_unreachable_error(err) is True


def test_engine_config_error_with_network_message_is_still_retryable():
    # Safety net: an engine that does not classify upstreams may still surface
    # the fault under the old terminal code; the manager's marker check keeps
    # it retryable instead of terminalizing the run.
    err = {"code": "engine_config_error",
           "message": "No internet route to api.anthropic.com (EHOSTUNREACH)",
           "retryable": False}
    assert _is_network_unreachable_error(err) is True


def test_genuine_config_error_stays_terminal_non_retryable():
    # A rejected model/endpoint has no network marker: unchanged behavior.
    err = {"code": "engine_config_error",
           "message": "There is an issue with the selected model",
           "retryable": False}
    assert _is_network_unreachable_error(err) is False
    assert "engine_config_error" in _TERMINAL_FAILURE_CODES
