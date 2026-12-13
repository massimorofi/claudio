"""Regression: a single stdout line above MAX_LINE_CHARS must not kill the run.

Previously the shared subprocess runner raised ProcessError on an oversized
line, which the CLI-engine adapters surfaced as a terminal engine_config_error
(a non-retryable 500). Now the line is truncated with an explicit marker, the
request stays alive, and any residual error of this kind is retryable in the
runs-manager retryability table.

Run:  cd claudio-backend && python -m pytest tests -k stdout -q
"""
from __future__ import annotations

import asyncio
import stat
from pathlib import Path

from claudio_core.engine import ModelSpec, RunRequest, ToolPolicy
from claudio_core.events import EventName
from claudio_core.settings import AppConfig

from claudio_backend.engine import process as proc
from claudio_backend.engine.base import EngineContext
from claudio_backend.engine.opencode import OpenCodeEngine
from claudio_backend.runs.manager import (
    _TERMINAL_FAILURE_CODES,
    _is_stdout_overflow_error,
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


# ---------------------------------------------------------------------------
# Line-handling path: oversized line is truncated, never fatal
# ---------------------------------------------------------------------------

def test_stdout_line_over_limit_is_truncated_with_marker(tmp_path):
    # A single stdout line larger than MAX_LINE_CHARS used to raise
    # ProcessError (non-retryable 500). It must now come through truncated
    # with an explicit truncation marker, with no exception raised.
    oversized_chars = proc.MAX_LINE_CHARS + 50_000
    cli = _write_fake_cli(
        tmp_path, "bigline.py",
        f"import sys\nsys.stdout.write('x' * {oversized_chars} + '\\n')\n",
    )

    async def go():
        out = []
        async for line in proc.stream_lines(
            [cli], cwd=tmp_path, env=proc.build_env(), timeout_seconds=30
        ):
            out.append(line)
        return out

    lines = asyncio.run(go())  # must not raise
    assert len(lines) == 1
    line = lines[0]
    assert proc.truncation_marker(proc.MAX_LINE_CHARS) in line
    assert len(line) <= proc.MAX_LINE_CHARS
    assert line.startswith("x")  # the kept prefix is the original content


def test_stdout_line_at_limit_is_not_truncated(tmp_path):
    # Boundary: a line of exactly MAX_LINE_CHARS passes through untouched --
    # no marker, no truncation.
    cli = _write_fake_cli(
        tmp_path, "exactline.py",
        f"import sys\nsys.stdout.write('y' * {proc.MAX_LINE_CHARS} + '\\n')\n",
    )

    async def go():
        out = []
        async for line in proc.stream_lines(
            [cli], cwd=tmp_path, env=proc.build_env(), timeout_seconds=30
        ):
            out.append(line)
        return out

    lines = asyncio.run(go())
    assert lines == ["y" * proc.MAX_LINE_CHARS]
    assert "TRUNCATED" not in lines[0]


def test_truncate_line_bounds_length_and_marks_marker():
    # Unit-level contract of the truncation helper: output length is bounded
    # by the limit and the marker is always present.
    limit = 100
    line = proc.truncate_line("z" * (limit + 500), limit)
    assert len(line) == limit
    assert proc.truncation_marker(limit) in line


# ---------------------------------------------------------------------------
# End-to-end: the run survives an oversized NDJSON line
# ---------------------------------------------------------------------------

def test_stdout_oversized_ndjson_line_keeps_run_alive(tmp_path):
    # An NDJSON text event carrying a >1 MB tool result: the truncated line
    # is malformed JSON and gets skipped by the adapter, and the run still
    # completes -- no RUN_FAILED, no 500.
    body = (
        "import sys, json\n"
        "print(json.dumps({'type':'text','sessionID':'s','part':{'type':'text',"
        "'text':'x' * 1_100_000}}))\n"
        "print(json.dumps({'type':'text','sessionID':'s','part':{'type':'text','text':'ok'}}))\n"
        "print(json.dumps({'type':'step_finish','sessionID':'s','part':"
        "{'type':'step-finish','tokens':{'input':1,'output':1,'reasoning':0},'cost':0.0}}))\n"
    )
    cli = _write_fake_cli(tmp_path, "opencode_big.py", body)
    cfg = AppConfig.model_validate(
        {"engine": {"kind": "opencode", "opencode": {"binary": cli}}}
    )
    eng = OpenCodeEngine(EngineContext(config=cfg, db=None))
    events = _collect(eng, _request(tmp_path))
    kinds = [e["event"] for e in events]
    assert EventName.RUN_FAILED.value not in kinds
    assert kinds.count(EventName.RUN_COMPLETED.value) == 1


# ---------------------------------------------------------------------------
# Runs-manager retryability: residual stdout-overflow errors retry
# ---------------------------------------------------------------------------

def test_residual_stdout_overflow_error_is_retryable_not_terminal():
    # If an oversized-stdout ProcessError still surfaces (e.g. from an older
    # adapter path), the manager must treat it as retryable rather than as a
    # terminal engine_config_error.
    residual = {
        "code": "engine_config_error",
        "message": "stdout line exceeded 1000000 chars (possible runaway output)",
        "retryable": False,
    }
    assert _is_stdout_overflow_error(residual)

    # A genuine config error (bad binary, rejected model) stays terminal.
    genuine = {
        "code": "engine_config_error",
        "message": "failed to launch 'opencode': No such file or directory",
        "retryable": False,
    }
    assert not _is_stdout_overflow_error(genuine)
    assert "engine_config_error" in _TERMINAL_FAILURE_CODES
