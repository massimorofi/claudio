"""Bash tool output-ceiling tests.

The bash tool clips command output to ``agent.max_output_chars`` per call.
Above the ceiling the text is truncated exactly at the limit and a note is
appended advising to redirect output to a file and print a summary; at or
below the ceiling the output must pass through unchanged, with no hint.
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from claudio_core.context import ToolContext
from claudio_core.settings import AppConfig
from claudio_core.tools.shell import _enforce_output_ceiling, run_command


LIMIT = 100
HINT_MARKER = "per-command ceiling"


def _ctx(tmp_path: Path, limit: int = LIMIT) -> ToolContext:
    config = AppConfig(agent={"max_output_chars": limit})
    return ToolContext(
        config=config,
        session_id="test",
        workspace=tmp_path,
        approval_mode="off",
        db=None,
    )


def _repeat_cmd(n: int, stream: str = "stdout") -> str:
    # Emits exactly n 'x' chars (no trailing newline) on the chosen stream.
    cmd = f"head -c {n} /dev/zero | tr '\\0' 'x'"
    if stream == "stderr":
        cmd += " >&2"
    return cmd


def _run(tmp_path: Path, command: str, limit: int = LIMIT) -> dict:
    return asyncio.run(run_command(_ctx(tmp_path, limit), command))


def _assert_truncated_at_limit(text: str, limit: int, raw_len: int) -> None:
    assert text.startswith("x" * limit)
    # Nothing of the raw payload survives past the ceiling.
    assert "x" * (limit + 1) not in text
    omitted = raw_len - limit
    assert text[limit] == "\n"
    note = text[limit:]
    assert HINT_MARKER in note
    assert f"truncated at the {limit}-character" in note
    assert f"{omitted} chars omitted" in note
    assert "redirect output to a file" in note


def _assert_unchanged(text: str, raw_len: int) -> None:
    assert text == "x" * raw_len
    assert HINT_MARKER not in text
    assert "truncated" not in text
    assert "redirect" not in text


# ---- run_command (bash tool) ------------------------------------------


def test_bash_output_cap_above_ceiling_truncates_at_limit_and_appends_hint(tmp_path):
    raw_len = LIMIT + 50
    result = _run(tmp_path, _repeat_cmd(raw_len))
    assert result["ok"] is True
    _assert_truncated_at_limit(result["stdout"], LIMIT, raw_len)


def test_bash_output_cap_at_ceiling_is_unchanged_without_hint(tmp_path):
    result = _run(tmp_path, _repeat_cmd(LIMIT))
    assert result["ok"] is True
    _assert_unchanged(result["stdout"], LIMIT)


def test_bash_output_cap_below_ceiling_is_unchanged_without_hint(tmp_path):
    raw_len = LIMIT - 1
    result = _run(tmp_path, _repeat_cmd(raw_len))
    assert result["ok"] is True
    _assert_unchanged(result["stdout"], raw_len)


def test_bash_output_cap_stderr_above_ceiling_truncated_with_hint(tmp_path):
    raw_len = LIMIT + 50
    result = _run(tmp_path, _repeat_cmd(raw_len, stream="stderr"))
    assert result["ok"] is True
    _assert_truncated_at_limit(result["stderr"], LIMIT, raw_len)
    assert result["stdout"] == ""


def test_bash_output_cap_stderr_at_or_below_ceiling_unchanged(tmp_path):
    result = _run(tmp_path, _repeat_cmd(LIMIT, stream="stderr"))
    assert result["ok"] is True
    _assert_unchanged(result["stderr"], LIMIT)


def test_bash_output_cap_both_streams_capped_independently(tmp_path):
    raw_len = LIMIT + 50
    cmd = f"{_repeat_cmd(raw_len)}; {_repeat_cmd(raw_len, stream='stderr')}"
    result = _run(tmp_path, cmd)
    assert result["ok"] is True
    _assert_truncated_at_limit(result["stdout"], LIMIT, raw_len)
    _assert_truncated_at_limit(result["stderr"], LIMIT, raw_len)


# ---- _enforce_output_ceiling (unit) ------------------------------------


def test_bash_output_cap_enforce_helper_above_ceiling_clips_and_hints():
    text = "x" * (LIMIT + 50)
    clipped = _enforce_output_ceiling(text, LIMIT)
    _assert_truncated_at_limit(clipped, LIMIT, len(text))


def test_bash_output_cap_enforce_helper_at_or_below_ceiling_is_identity():
    for n in (0, LIMIT - 1, LIMIT):
        text = "x" * n
        assert _enforce_output_ceiling(text, LIMIT) == text
