"""Google ADK implementation of the Claudio ``RunEngine`` contract.

The engine's job is deliberately narrow: take a framework-neutral
:class:`~claudio_core.engine.RunRequest`, drive one ADK agent run, and
translate ADK events into Claudio SSE events. Budgets, cancellation,
reconnection and persistence are the ``RunManager``'s business and live
above this layer.

Three things drove this design; all were discovered by probing ADK 2.12
rather than reading its documentation.

**Tool wrapping.** Every Claudio tool takes a
:class:`~claudio_core.context.ToolContext` as its first argument. ADK builds
its tool declaration from the callable's signature, so a bound ``ctx``
parameter would leak into the schema as a required model-facing argument.
Each tool is therefore wrapped in a closure whose declared signature omits
``ctx``; the context is captured, never declared.

**Approval.** ``require_confirmation=True`` is inert unless the app is built
with :class:`ResumabilityConfig`. When it is, ADK injects a synthetic
``adk_request_confirmation`` function call with its **own** id and pauses.
Resuming requires a ``function_response`` keyed by *that* id -- using the
original tool-call id produces no events at all. The pause state is small
and explicit (see :class:`AdkPauseState`) rather than an opaque blob.

**Text.** ADK delivers text per-response, not token-by-token, so a
``token`` event here is a chunk of model output rather than a streamed
token. The contract permits that; the frontend appends.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from google.adk.agents import LlmAgent
from google.adk.apps import App
from google.adk.apps._configs import ResumabilityConfig
from google.adk.events.event import Event
from google.adk.runners import Runner
from google.adk.sessions.sqlite_session_service import SqliteSessionService
from google.adk.tools.function_tool import FunctionTool
from google.adk.tools.mcp_tool import (
    McpToolset,
    SseConnectionParams,
    StdioConnectionParams,
    StreamableHTTPConnectionParams,
)
from google.genai import types
from mcp import StdioServerParameters

from claudio_core import Database
from claudio_core.context import RunConcurrency, ToolContext, context_usage_payload
from claudio_core.engine import EngineError, ModelSpec, RunRequest
from claudio_core.events import EventName
from claudio_core.instructions import (
    build_static_instructions,
    render_mcp_block,
    render_nudges,
)
from claudio_core.mcp_status import parse_status_payload, pick_status_tool, to_text
from claudio_core.recovery import is_context_overflow
from claudio_core.settings import (
    AppConfig,
    LLMConfig,
    MCPServerEntry,
    SubagentConfig,
    resolve_profile,
)
from claudio_core.skill_loader import build_skill_functions, scan_skills
from claudio_core.tools.registry import TOOL_FUNCTIONS, TOOL_META, needs_approval_for

from ..paths import resolve_skills_dir, workspace_state_dir
from .error_taxonomy import error_detail, is_retryable

logger = logging.getLogger(__name__)

CONFIRMATION_TOOL = "adk_request_confirmation"


def _adk_version() -> str:
    """The installed google-adk version, for the engine descriptor."""
    try:
        from importlib.metadata import version as _pkg_version

        return _pkg_version("google-adk")
    except Exception:  # noqa: BLE001 - version is informational
        return "unknown"

# Per-call timeout applied to MCP connections (connect + each tool/resource call).
# ADK's own default is 5s, which is tight for a remote server that may be cold;
# give it a more forgiving budget so a slow first connect does not drop the
# server from the catalog.
MCP_CONNECT_TIMEOUT_SECONDS = 30.0
# Cap for the one-shot index-status probe. The probe only decorates the prompt
# with coverage facts; a slow server must never delay the first model call, so
# it gets a short budget and is dropped (status stays unknown) when exceeded.
MCP_STATUS_PROBE_TIMEOUT_SECONDS = 5.0

# --------------------------------------------------------------------------
# Context guard: the always-on "prevent, don't react" truncation
#
# The summary compactor is the meaning-preserving compressor, but it runs at
# the run boundary and can only see the *previous* turn's reported size -- a
# single large tool result (a big file read, a long command dump) can push the
# next request past the model's hard context ceiling before any check fires.
# This guard closes that gap: it runs immediately before EVERY model call and
# truncates the request contents so the prompt can never exceed the window.
# It is deliberately independent of the compactor and its circuit breaker --
# even with compaction disabled, the request still fits.
# --------------------------------------------------------------------------

# Conservative chars-per-token for the size estimate. The "~4 chars/token" prose
# heuristic badly undercounts JSON/code/tool output (~2.4 measured); under-
# counting lets an over-long request through, which is the overflow we are
# preventing. We cost low so the estimate OVER-counts real tokens: over-
# truncating is a soft, recoverable loss; overflow is a hard failure.
_GUARD_CHARS_PER_TOKEN = 2.4
# Never drop the conversation below this many recent turns, however tight the
# budget -- a one-line window leaves the model with nothing to act on.
_GUARD_MIN_KEEP_TURNS = 4


def _turn_text(content: Any) -> str:
    """Flatten one ADK ``Content`` turn to plain text for token costing."""
    chunks: list[str] = []
    for part in getattr(content, "parts", None) or []:
        text = getattr(part, "text", None)
        if text:
            chunks.append(text)
        fcall = getattr(part, "function_call", None)
        if fcall is not None:
            try:
                chunks.append(json.dumps(getattr(fcall, "args", None) or {}, ensure_ascii=False))
            except (TypeError, ValueError):
                pass
        fresp = getattr(part, "function_response", None)
        if fresp is not None:
            try:
                chunks.append(json.dumps(getattr(fresp, "response", None) or {}, ensure_ascii=False))
            except (TypeError, ValueError):
                pass
    return " ".join(chunks)


def _turn_cost(content: Any) -> int:
    """Estimated token cost of one content turn (over-counts, never under)."""
    return max(1, int(len(_turn_text(content)) // _GUARD_CHARS_PER_TOKEN))


def _is_function_response_turn(content: Any) -> bool:
    """True when this turn carries a tool response (cannot start a window)."""
    for part in getattr(content, "parts", None) or []:
        if getattr(part, "function_response", None) is not None:
            return True
    return False


def _fixed_overhead_tokens(llm_request: Any) -> int:
    """Estimate the request overhead that is NOT in ``contents``.

    The system instruction and the tool declarations consume the context
    window too, but the guard only truncates ``contents`` -- so their cost
    must be subtracted from the budget first, or a large instruction/tool set
    would overflow even a "fitting" contents slice. The tool *declarations*
    (the JSON function schemas actually sent to the model) live in
    ``config.tools``; ``tools_dict`` holds the Python tool objects and is not
    what the model sees, so we cost the declarations.
    """
    chars = 0
    config = getattr(llm_request, "config", None)
    if config is None:
        return 0
    system_instruction = getattr(config, "system_instruction", None)
    if system_instruction is not None:
        chars += len(str(system_instruction))
    tools = getattr(config, "tools", None)
    if tools:
        try:
            dumped = [
                t.model_dump(exclude_none=True) if hasattr(t, "model_dump") else t
                for t in tools
            ]
            chars += len(json.dumps(dumped, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            # Unserialisable tool set: assume a generous fixed cost rather
            # than zero, so an unexpected shape cannot silently overflow.
            chars += 4000
    return int(chars // _GUARD_CHARS_PER_TOKEN)


def _tier1_pass(contents: list[Any]) -> tuple[list[Any], Any, int]:
    """Apply the deterministic Tier-1 reduction, returning a NEW contents list.

    Shrinks the payload text of stale/failed/duplicate tool responses. It does
    NOT mutate the incoming ``function_response`` objects in place: ADK builds
    request contents as shallow copies that share the FunctionResponse with the
    session event, so mutating one would rewrite the persisted history (which
    ADK's request-copy contract forbids). Instead a pruned turn gets a freshly
    built Content/Part carrying the same call id/name and a stubbed response,
    and only the request's contents list is replaced. Call/response pairing is
    preserved by construction -- ids and order are untouched.

    Returns ``(new_contents, Tier1Stats, applied_count)``.
    """
    from claudio_core.tier1 import plan_tier1

    # Map each function_call id to (name, args) so a response can be attributed
    # to the call that produced it (for the dedupe key and the tool name).
    calls: dict[str, tuple[str, dict]] = {}
    for content in contents:
        for part in getattr(content, "parts", None) or []:
            fcall = getattr(part, "function_call", None)
            if fcall is not None:
                calls[getattr(fcall, "id", "") or ""] = (
                    getattr(fcall, "name", "") or "",
                    getattr(fcall, "args", None) or {},
                )

    turns: list[dict[str, Any]] = []
    # (content_idx, part_idx, fresp) for each tool-response part.
    resp_locs: list[tuple[int, int, Any]] = []
    for idx, content in enumerate(contents):
        parts = getattr(content, "parts", None) or []
        found = False
        for pidx, part in enumerate(parts):
            fresp = getattr(part, "function_response", None)
            if fresp is None:
                continue
            found = True
            name = getattr(fresp, "name", "") or ""
            call_name, call_args = calls.get(getattr(fresp, "id", "") or "", (name, {}))
            tool = call_name or name
            try:
                text = json.dumps(
                    getattr(fresp, "response", None) or {}, ensure_ascii=False, default=str
                )
            except (TypeError, ValueError):
                text = str(getattr(fresp, "response", None))
            dedupe = None
            if tool in ("read_file", "list_dir"):
                # Key on path AND line range so chunked reads of one file are
                # not collapsed as "superseded" when they cover different lines.
                path = str(call_args.get("path") or call_args.get("file_path") or "")
                if path:
                    lo = call_args.get("start_line")
                    hi = call_args.get("end_line")
                    dedupe = f"{path}:{lo}:{hi}" if (lo or hi) else path
            turns.append(
                {
                    "text": text,
                    "is_tool_result": True,
                    "is_error": _is_error_response(fresp),
                    "tool": tool,
                    "dedupe_key": dedupe,
                }
            )
            resp_locs.append((idx, pidx, fresp))
        if not found:
            turns.append(
                {
                    "text": _turn_text(content),
                    "is_tool_result": False,
                    "is_error": False,
                    "tool": "",
                    "dedupe_key": None,
                }
            )

    replacements, stats = plan_tier1(turns)
    # Build replacement Content objects for pruned turns (never mutate shared
    # parts). ``turns`` is indexed by content index, so a response at content
    # ``cidx`` reads ``replacements[cidx]`` (resp_locs is sparse -- do not zip
    # it positionally against the dense replacements list).
    by_content: dict[int, list[tuple[int, str]]] = {}
    applied = 0
    for (cidx, pidx, _fresp) in resp_locs:
        repl = replacements[cidx]
        if repl is None:
            continue
        by_content.setdefault(cidx, []).append((pidx, repl))
        applied += 1

    if not by_content:
        return contents, stats, 0

    new_contents: list[Any] = list(contents)
    for cidx, swaps in by_content.items():
        old_content = contents[cidx]
        old_parts = list(getattr(old_content, "parts", None) or [])
        for pidx, repl in swaps:
            fresp = getattr(old_parts[pidx], "function_response", None)
            if fresp is None:
                continue
            try:
                new_fr = types.FunctionResponse(
                    id=getattr(fresp, "id", "") or "",
                    name=getattr(fresp, "name", "") or "",
                    response={"_tier1_pruned": True, "preview": repl},
                )
                old_parts[pidx] = types.Part(function_response=new_fr)
            except Exception:  # noqa: BLE001 - leave the original part intact
                continue
        try:
            new_contents[cidx] = types.Content(
                role=getattr(old_content, "role", "user") or "user",
                parts=old_parts,
            )
        except Exception:  # noqa: BLE001
            continue
    return new_contents, stats, applied


def make_context_guard(
    context_window: int,
    max_output_tokens: int,
    reserve: int,
    on_tier1_prune: Any = None,
):
    """Build a ``before_model_callback`` that keeps the request under the window.

    Two deterministic passes run before every model call (issue #58,
    Increment 3):

    * **Tier-1 reduction** -- stale, failed and superseded tool outputs are
      shrunk in place (zero LLM calls), cutting the dominant input-token cost
      on read/edit-heavy runs. ``on_tier1_prune(stats)`` fires the first time
      a pass actually shrinks something so the run can count it.
    * **Keep-window trim** -- if the request is still over budget, the oldest
      whole turns are dropped.

    Keeps the system instruction (untouched, it lives in ``config``) and the
    most recent turns that fit ``context_window - response_room - fixed``,
    dropping the oldest. The kept window never begins on an orphaned tool
    response (its matching call was dropped with the head). Returns ``None``
    so the (possibly trimmed) request proceeds; on any internal error it
    passes the request through unchanged -- a broken guard must not break a
    run that would otherwise have fit.
    """
    response_room = max(int(max_output_tokens), int(reserve))
    pruned_flag = {"fired": False}

    def _guard(_callback_context: Any, llm_request: Any):
        try:
            contents = list(getattr(llm_request, "contents", None) or [])
            if not contents:
                return None
            # Tier-1: deterministic zero-LLM shrink of stale tool payloads.
            try:
                new_contents, _stats, applied = _tier1_pass(contents)
                if applied:
                    contents = new_contents
                    llm_request.contents = new_contents
                    if on_tier1_prune is not None and not pruned_flag["fired"]:
                        pruned_flag["fired"] = True
                        try:
                            on_tier1_prune(_stats)
                        except Exception:  # noqa: BLE001 - counter must not break the call
                            pass
            except Exception as exc:  # noqa: BLE001 - Tier-1 is best-effort
                logger.debug("tier-1 pass skipped: %s", exc)
            fixed = _fixed_overhead_tokens(llm_request)
            budget = context_window - response_room - fixed
            if budget < _GUARD_MIN_KEEP_TURNS:
                budget = _GUARD_MIN_KEEP_TURNS
            total = sum(_turn_cost(c) for c in contents)
            if total <= budget:
                return None
            kept: list[Any] = []
            spent = 0
            for content in reversed(contents):
                cost = _turn_cost(content)
                if spent + cost > budget and kept:
                    break
                kept.insert(0, content)
                spent += cost
            # Never begin the kept window with a tool response whose call was
            # dropped from the head -- that is itself invalid input.
            while kept and _is_function_response_turn(kept[0]):
                kept.pop(0)
            if len(kept) != len(contents):
                logger.warning(
                    "context guard trimmed request contents %d -> %d turns "
                    "(est %d tokens over budget %d)",
                    len(contents),
                    len(kept),
                    total,
                    budget,
                )
            llm_request.contents = kept
            return None
        except Exception as exc:  # noqa: BLE001 - a broken guard passes through
            logger.error("context guard failed, passing request through: %s", exc)
            return None

    return _guard


# --------------------------------------------------------------------------
# Pause state
# --------------------------------------------------------------------------


@dataclass
class AdkPauseState:
    """Everything needed to resume a run paused on a tool confirmation.

    ADK persists the conversation itself, so the only thing to carry across
    the pause is the id of the synthetic confirmation call plus what was
    being asked. ``approved``/``rejection_reason`` are filled in by the
    RunManager when the human answers.
    """

    confirmation_id: str
    original_call_id: str = ""
    tool_name: str = ""
    arguments: dict[str, Any] = field(default_factory=dict)
    hint: str = ""
    approved: bool = True
    rejection_reason: str = ""

    def to_json(self) -> str:
        return json.dumps(
            {
                "kind": "adk_confirmation",
                "confirmation_id": self.confirmation_id,
                "original_call_id": self.original_call_id,
                "tool_name": self.tool_name,
                "arguments": self.arguments,
                "hint": self.hint,
            }
        )

    @classmethod
    def from_json(cls, raw: str) -> "AdkPauseState":
        data = json.loads(raw)
        return cls.from_dict(data)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AdkPauseState":
        if data.get("kind") != "adk_confirmation":
            raise EngineError(
                "bad_resume_state",
                f"Pause state is not an ADK confirmation (got {data.get('kind')!r})",
                retryable=is_retryable("bad_resume_state"),
            )
        return cls(
            confirmation_id=data["confirmation_id"],
            original_call_id=data.get("original_call_id", "") or "",
            tool_name=data.get("tool_name", "") or "",
            arguments=data.get("arguments", {}) or {},
            hint=data.get("hint", "") or "",
            # Deny by default: a persisted pause state says nothing about the
            # human's answer, so a missing key must never read as consent.
            approved=bool(data.get("approved", False)),
            rejection_reason=data.get("rejection_reason", "") or "",
        )


def normalise_state(state: Any) -> AdkPauseState:
    """Accept the pause state in any of the shapes it round-trips through."""
    if isinstance(state, AdkPauseState):
        return state
    if isinstance(state, str):
        return AdkPauseState.from_json(state)
    if isinstance(state, dict):
        return AdkPauseState.from_dict(state)
    raise EngineError("bad_resume_state", f"Unsupported resume state {state!r}")


# --------------------------------------------------------------------------
# Tool wrapping
# --------------------------------------------------------------------------


def _tool_result_is_error(result: Any) -> bool:
    """Whether a tool result dict represents a handled failure."""
    if isinstance(result, dict):
        return bool(result.get("error") or result.get("ok") is False)
    return False


def _record_tool_call(
    ctx: ToolContext,
    name: str,
    started: float,
    result: Any,
    is_error: bool,
    concurrency_group: str | None = None,
) -> None:
    """Feed one tool execution into the unified ledger (issue #58 Inc 0/1).

    ``concurrency_group`` defaults to the batch the call is running inside
    (set by :func:`claudio_core.tool_batch.run_tool_batch`), which is what lets
    the Increment 0b overlap ratio show that a read batch really did overlap.
    """
    accountant = getattr(ctx, "accountant", None)
    if accountant is None:
        return
    from claudio_core.accounting import ToolCallRecord, estimate_tokens
    from claudio_core.tool_batch import current_concurrency_group

    if concurrency_group is None:
        concurrency_group = current_concurrency_group()

    finished = time.time()
    text = _stringify(result)
    accountant.record_tool_call(
        ToolCallRecord(
            run_id=ctx.run_id,
            session_id=ctx.session_id,
            name=name,
            started_at=started,
            finished_at=finished,
            duration_ms=(finished - started) * 1000.0,
            is_error=is_error,
            result_chars=len(text),
            est_result_tokens=estimate_tokens(text),
            concurrency_group=concurrency_group,
        )
    )


def make_adk_tool(
    name: str,
    ctx: ToolContext,
    *,
    require_confirmation: bool,
) -> FunctionTool:
    """Wrap a core tool into an ADK ``FunctionTool`` with ``ctx`` hidden.

    The wrapper accepts ``**kwargs`` and is then given a synthetic
    ``__signature__`` listing only the model-facing parameters, so ADK
    builds the real schema while ``ctx`` stays invisible to the model.

    It is also the tool-telemetry seam (issue #58, Increment 0): every
    execution's duration, outcome and payload size are recorded when the
    context carries an accountant.
    """
    fn = TOOL_FUNCTIONS[name]
    meta = TOOL_META.get(name)
    concurrency_class = getattr(meta, "concurrency", "read_only") if meta else "read_only"

    real = inspect.signature(fn)
    model_params = [p for p in real.parameters.values() if p.name != "ctx"]

    async def _run_guarded(coro_factory):
        """Apply the per-run scheduling policy for this tool's concurrency class.

        Read-only calls overlap under a bounded semaphore; state mutations and
        exclusive calls serialize behind a lock, so ToolContext/filesystem/DB
        writes are race-free and the final state is deterministic regardless of
        the order concurrent calls happen to complete in.
        """
        conc = getattr(ctx, "concurrency", None)
        if conc is None:
            # No scheduling controller (legacy/test caller): run directly.
            return await coro_factory()
        if concurrency_class == "exclusive":
            async with conc.exclusive_lock:
                return await coro_factory()
        if concurrency_class == "state_mutating":
            async with conc.mutation_lock:
                return await coro_factory()
        # read_only: bounded concurrent fan-out.
        async with conc.read_semaphore:
            return await coro_factory()

    async def wrapper(**kwargs: Any) -> dict[str, Any]:
        # ``started`` is stamped *inside* the guard so the recorded duration is
        # execution time, not time spent queueing for the read semaphore.
        # Otherwise a bounded batch would report an inflated overlap ratio.
        timing = {"started": time.time()}

        async def _timed() -> Any:
            timing["started"] = time.time()
            return await fn(ctx, **kwargs)

        try:
            result = await _run_guarded(_timed)
        except Exception as exc:  # noqa: BLE001 - tool errors are data, not crashes
            logger.warning("tool %s raised: %s", name, exc)
            _record_tool_call(ctx, name, timing["started"], {"error": str(exc)}, True)
            return {"error": str(exc)}
        _record_tool_call(
            ctx, name, timing["started"], result, _tool_result_is_error(result)
        )
        return result

    wrapper.__name__ = name
    wrapper.__doc__ = fn.__doc__ or f"{name}."
    wrapper.__signature__ = inspect.Signature(parameters=model_params)

    return FunctionTool(wrapper, require_confirmation=require_confirmation)


# --------------------------------------------------------------------------
# Event translation
# --------------------------------------------------------------------------


def _json_arg(value: Any) -> str:
    """Serialise tool-call arguments as a JSON string.

    The wire contract requires a string here; the React renderer crashes if
    it is handed an object.
    """
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return json.dumps(str(value), ensure_ascii=False)


def _stringify(value: Any) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return str(value)


def _is_error_response(fresp: Any) -> bool:
    resp = getattr(fresp, "response", None)
    if isinstance(resp, dict):
        if resp.get("error"):
            return True
        if resp.get("ok") is False:
            return True
    return False


def translate_event(event: Any) -> list[dict[str, Any]]:
    """Turn one ADK event into zero or more Claudio SSE events.

    ADK mixes function calls, function responses and text within a single
    event, so this fans out rather than mapping one-to-one.
    """
    out: list[dict[str, Any]] = []
    content = getattr(event, "content", None)
    if content is None or not getattr(content, "parts", None):
        return out

    author = getattr(event, "author", "") or ""
    is_model = author not in ("", "user")

    for part in content.parts:
        fcall = getattr(part, "function_call", None)
        if fcall is not None:
            name = getattr(fcall, "name", "") or ""
            if name == CONFIRMATION_TOOL:
                # Surfaced as approval_required by the driver, which also
                # captures the pause state; skip to avoid duplicating it.
                continue
            out.append(
                {
                    "event": EventName.TOOL_CALL.value,
                    "data": {
                        "call_id": getattr(fcall, "id", "") or "",
                        "name": name,
                        "arguments": _json_arg(getattr(fcall, "args", None) or {}),
                    },
                }
            )
            continue

        fresp = getattr(part, "function_response", None)
        if fresp is not None:
            name = getattr(fresp, "name", "") or ""
            if name == CONFIRMATION_TOOL:
                continue
            response = getattr(fresp, "response", None)
            usage = response.get("usage") if isinstance(response, dict) else None
            worker_model = usage.get("model") if isinstance(usage, dict) else None
            out.append(
                {
                    "event": EventName.TOOL_RESULT.value,
                    "data": {
                        "call_id": getattr(fresp, "id", "") or "",
                        "name": name,
                        "output": _stringify(getattr(fresp, "response", None)),
                        "is_error": _is_error_response(fresp),
                        **({"worker_model": worker_model} if worker_model else {}),
                    },
                }
            )
            continue

        text = getattr(part, "text", None) or ""
        if text:
            if getattr(part, "thought", False):
                out.append({"event": EventName.REASONING.value, "data": {"text": text}})
            elif is_model:
                out.append({"event": EventName.TOKEN.value, "data": {"text": text}})

    return out


def find_confirmation(event: Any) -> AdkPauseState | None:
    """Extract the pause state if this event carries a confirmation request."""
    for fcv in event.get_function_calls() or []:
        if getattr(fcv, "name", "") != CONFIRMATION_TOOL:
            continue
        args = getattr(fcv, "args", None) or {}
        original = args.get("originalFunctionCall") or {}
        conf = args.get("toolConfirmation") or {}
        return AdkPauseState(
            confirmation_id=getattr(fcv, "id", "") or "",
            original_call_id=original.get("id", "") or "",
            tool_name=original.get("name", "") or "",
            arguments=original.get("args") or {},
            hint=conf.get("hint", "") or "",
        )
    return None


def usage_from_event(event: Any) -> tuple[int, int]:
    """Return (input_tokens, output_tokens) from an ADK event, or zeros."""
    usage = getattr(event, "usage_metadata", None)
    if not usage:
        return 0, 0
    tin = getattr(usage, "prompt_token_count", None)
    if tin is None:
        tin = getattr(usage, "input_tokens", 0)
    tout = getattr(usage, "candidates_token_count", None)
    if tout is None:
        tout = getattr(usage, "output_tokens", 0)
    return int(tin or 0), int(tout or 0)


def usage_detail_from_event(event: Any) -> dict[str, int]:
    """Full provider usage from an ADK event (issue #58, Increment 0).

    ADK already maps ``prompt_tokens_details.cached_tokens`` onto
    ``cached_content_token_count`` and ``completion_tokens_details.reasoning_tokens``
    onto ``thoughts_token_count`` -- ``usage_from_event`` used to drop both.
    ``reasoning_tokens`` is a subset of the output tokens and is kept separate
    so run totals never double-count it.
    """
    usage = getattr(event, "usage_metadata", None)
    detail = {"input_tokens": 0, "output_tokens": 0, "cached_input_tokens": 0, "reasoning_tokens": 0}
    if not usage:
        return detail
    tin, tout = usage_from_event(event)
    detail["input_tokens"] = tin
    detail["output_tokens"] = tout
    detail["cached_input_tokens"] = int(
        getattr(usage, "cached_content_token_count", 0) or 0
    )
    detail["reasoning_tokens"] = int(
        getattr(usage, "thoughts_token_count", 0) or 0
    )
    return detail


def is_model_response(event: Any) -> bool:
    """True when this event is one completed model response.

    ADK authors *both* the model's own reply and the function-response
    echo with the agent's name (see ``tools/_caller.py``: the function
    response event is built with ``author=_require_agent_name(...)``).
    Counting ``author != "user"`` therefore adds two events per tool
    round-trip and inflates the turn count ~2x -- a ``max_turns: 150``
    cap really stops after ~75 model calls.

    A model turn is an agent-authored event that carries the model's own
    output (text or function calls) and no ``function_response`` part.
    Partial streaming chunks are not counted: the merged final event is
    the turn.
    """
    if getattr(event, "partial", False):
        return False
    author = getattr(event, "author", "") or ""
    if author in ("", "user"):
        return False
    content = getattr(event, "content", None)
    parts = getattr(content, "parts", None) or []
    if not parts:
        return False
    for part in parts:
        if getattr(part, "function_response", None) is not None:
            return False
    return True


def _clip_subagent_output(text: str, max_chars: int) -> str:
    limit = max(1, int(max_chars))
    if len(text) <= limit:
        return text
    marker = f"[Worker output truncated at {limit} characters.]"
    if limit <= len(marker):
        return marker[:limit]
    return text[: limit - len(marker) - 2] + "\n\n" + marker


# --------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------


def adk_db_path(workspace_id: str, session_id: str) -> Path:
    """Where ADK keeps its own session state for one Claudio session.

    Split out from :func:`adk_state_path` so callers that hold only the
    ``workspace_id``/``session_id`` pair (manual compaction, for instance)
    can locate the same SQLite file the engine opened during a run, without
    constructing a full :class:`RunRequest`.
    """
    parent = workspace_state_dir(workspace_id)
    return parent / f"adk-{session_id}.db"


def adk_state_path(request: RunRequest) -> Path:
    """Where ADK keeps its own session state for this Claudio session.

    Lives under the per-workspace runtime state dir (the backend's data tree),
    never inside the user's workspace, so Claudio's own state cannot pollute a
    code repo. The directory is created here because the engine owns this path
    and opens a SQLite file in it; without it the first ``SqliteSessionService``
    open fails with "unable to open database file".
    """
    return adk_db_path(request.workspace_id, request.session_id)


def _sanitize_mcp_prefix(raw: str) -> str:
    """Turn a server id into a safe tool-name prefix.

    Model-facing function names must match ``[A-Za-z0-9_-]``; a server id like
    ``SkillMD.com`` is folded to lowercase with runs of other characters
    collapsed to a single underscore.
    """
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "_", raw).strip("_")
    return cleaned or "mcp"


def _mcp_connection_params(entry: MCPServerEntry) -> Any:
    """Map a configured transport to the matching ADK connection params.

    ``stdio`` uses the entry's command argv; ``sse`` and ``streamable_http`` use
    its url. A bad transport or missing field raises ``ValueError`` so the
    caller can skip that server rather than pass a malformed config to ADK.
    """
    transport = (entry.transport or "stdio").strip().lower()
    if transport == "stdio":
        if not entry.command:
            raise ValueError(f"MCP server {entry.id!r}: stdio transport needs a command")
        return StdioConnectionParams(
            server_params=StdioServerParameters(
                command=entry.command[0],
                args=entry.command[1:],
            ),
            timeout=MCP_CONNECT_TIMEOUT_SECONDS,
        )
    if transport == "sse":
        if not entry.url:
            raise ValueError(f"MCP server {entry.id!r}: sse transport needs a url")
        return SseConnectionParams(
            url=entry.url,
            headers=dict(entry.headers) or None,
            timeout=MCP_CONNECT_TIMEOUT_SECONDS,
        )
    if transport in ("streamable_http", "streamable-http", "streamablehttp", "http"):
        if not entry.url:
            raise ValueError(
                f"MCP server {entry.id!r}: streamable_http transport needs a url"
            )
        return StreamableHTTPConnectionParams(
            url=entry.url,
            headers=dict(entry.headers) or None,
            timeout=MCP_CONNECT_TIMEOUT_SECONDS,
        )
    raise ValueError(f"MCP server {entry.id!r}: unknown transport {entry.transport!r}")


class AdkEngine:
    """A :class:`claudio_core.engine.RunEngine` backed by Google ADK."""

    def __init__(self, config: AppConfig, db: Database, accountant: Any = None) -> None:
        self.config = config
        self.db = db
        # Unified LLM-call ledger (issue #58, Increment 0). Optional so tests
        # and legacy callers can build an engine without accounting.
        self.accountant = accountant
        self._cancelled: set[str] = set()
        # Issue #58 Inc 0a(b)-ia: per-run once-guard so a run cancelled mid-turn
        # contributes exactly one ``cancelled`` call record -- no more (the
        # client boundary already recorded the call) and no less (the run would
        # otherwise contribute nothing).
        self._cancel_guards: dict[str, Callable[[dict[str, Any]], None]] = {}
        # MCP toolsets are built once per (mcp-config, approval-mode) pair and
        # reused across runs so connections pool rather than being re-opened per
        # request. ``_mcp_key`` records what the cached toolsets were built for;
        # ``_mcp_entries`` is the catalog (server id -> tool/resource names) that
        # goes into the system prompt.
        self._mcp_toolsets: list[McpToolset] = []
        self._mcp_entries: list[dict[str, Any]] = []
        self._mcp_key: tuple | None = None
        # Guards the check-then-build of the MCP toolset cache so two concurrent
        # runs cannot both rebuild it (issue #58 review).
        self._mcp_lock = asyncio.Lock()

    # -- construction helpers -------------------------------------------

    def _model(self, spec: ModelSpec, call_context: dict[str, Any] | None = None) -> Any:
        # ReasoningOpenAILlm is a thin subclass of the ADK's OpenAILlm that
        # forwards the model's ``reasoning_content`` deltas as thought parts.
        # The stock OpenAILlm drops them, so the model's thinking never reached
        # the event stream and was never persisted to the session transcript.
        from .reasoning_llm import ReasoningOpenAILlm, make_openai_client

        # max_tokens MUST be passed explicitly. OpenAILlm defaults to 4096, and
        # a reasoning model spends that budget on its reasoning before any
        # answer text — so a large write_file gets truncated mid-tool-call, the
        # truncated call arrives as plain text (not a parsed tool call), and the
        # agent mistakes it for a final answer and stops. The configured value
        # lives in ModelSpec; forward it to the client.
        #
        # The client is built explicitly (rather than letting ADK construct one
        # from base_url/api_key) so it carries the ``api-key`` header that
        # header-stripping gateways require and the max_tokens ->
        # max_completion_tokens retry for reasoning models. When ``client`` is
        # set, ADK ignores base_url/api_key.
        return ReasoningOpenAILlm(
            model=spec.model,
            base_url=spec.base_url,
            api_key=spec.api_key or "local",
            max_tokens=spec.max_tokens,
            client=make_openai_client(spec.base_url, spec.api_key, call_context),
        )

    def _call_context(
        self, request: RunRequest, purpose: str, *, model: str = ""
    ) -> dict[str, Any]:
        """Per-client accounting context for the engine-path HTTP boundary.

        Every HTTP call the resulting client makes is recorded against this
        run with the given purpose (``primary`` for the agent's own turns,
        ``delegate`` for worker sub-agents). The recorder is the accountant's;
        with no accountant attached the client records nothing.
        """
        if self.accountant is None:
            return {}
        # A manager-level retry restarts the whole stream; the ledger records
        # those calls as "retry" so primary vs retry cost is separable.
        if purpose == "primary" and int(request.metadata.get("attempt") or 1) > 1:
            purpose = "retry"
        recorder = self.accountant.make_engine_recorder()
        return {
            "recorder": recorder,
            "run_id": request.run_id,
            "session_id": request.session_id,
            "purpose": purpose,
            "model_role": str(request.metadata.get("model_role") or ""),
            "profile_name": str(request.metadata.get("profile_name") or ""),
            "model": model or request.model.model,
            "reasoning_effort": str(getattr(request.model, "reasoning_effort", "") or ""),
        }

    def _record_run_cancellation(self, request: RunRequest) -> None:
        """Give a cancelled run exactly one ``cancelled`` primary call record.

        The engine installs ``accountant.make_engine_recorder()`` into every
        call context (see :meth:`_call_context`), so ``reasoning_llm`` already
        emits ``outcome="cancelled"`` for an HTTP call cancelled in flight.
        This is the backstop for the cancellations that boundary cannot see --
        a run killed before its first call got recorded (queued, prompt being
        built, cancellation landing inside tool execution).

        Exactly-once is decided from the ledger itself, which is the only place
        that knows what has been recorded:

        * a ``cancelled`` primary record already present means the client
          boundary handled this cancellation, so nothing is added;
        * any other primary/retry record means the turn that was in flight had
          already been accounted for, so a completed-then-cancelled turn is
          never recorded twice;
        * only a run that would otherwise contribute *zero* records gets one.

        A per-run :func:`claudio_core.accounting.once_sink` guard makes a second
        emission structurally impossible even if two cancellation paths race.
        """
        if self.accountant is None:
            return
        run_id = request.run_id
        try:
            prior = [
                r
                for r in self.accountant.llm_calls(run_id)
                if getattr(r, "purpose", "") in ("primary", "retry")
            ]
        except Exception:  # noqa: BLE001 - unreadable ledger: record nothing
            logger.debug("run-cancellation ledger read failed", exc_info=True)
            return
        if prior:
            return
        sink = self._cancel_guards.get(run_id)
        if sink is None:
            from claudio_core.accounting import once_sink

            sink = once_sink(self.accountant.make_engine_recorder())
            self._cancel_guards[run_id] = sink
        if sink is None:  # pragma: no cover - accountant always returns one
            return
        now = time.time()
        try:
            sink(
                {
                    "purpose": "primary",
                    "model": str(request.model.model or ""),
                    "run_id": run_id,
                    "session_id": request.session_id,
                    "model_role": str(request.metadata.get("model_role") or ""),
                    "profile_name": str(request.metadata.get("profile_name") or ""),
                    "reasoning_effort": str(
                        getattr(request.model, "reasoning_effort", "") or ""
                    ),
                    "started_at": now,
                    "finished_at": now,
                    "duration_ms": 0.0,
                    "outcome": "cancelled",
                    "error_code": "cancelled",
                    "attempt": 1,
                    "usage": None,
                    "measured": False,
                }
            )
        except Exception:  # noqa: BLE001 - telemetry must never break a cancel
            logger.debug("run-cancellation record failed", exc_info=True)

    def _build_agent(self, request: RunRequest, ctx: ToolContext) -> LlmAgent:
        tools: list[Any] = []
        fast_routed = request.metadata.get("model_role") == "fast"
        if not fast_routed:
            for name in request.tools.enabled:
                if name not in TOOL_FUNCTIONS:
                    continue
                needs = needs_approval_for(TOOL_META[name], request.tools.approval_mode)
                if name == "delegate_task":
                    needs = self._delegation_needs_approval(
                        request.tools.approval_mode
                    )
                tools.append(make_adk_tool(name, ctx, require_confirmation=needs))

        # Skills use a two-tier loading strategy so the always-on prompt stays
        # small. Tier 1 is the catalog -- skill names and one-line descriptions --
        # which goes into the static system prompt every turn. Tier 2 is the full
        # skill body, pulled only when the agent judges a skill relevant, via the
        # read-only skill tools (list_skills / load_skill / read_skill_resource).
        # The scan runs per request rather than once at startup so a skill added or
        # edited on disk is picked up without a backend restart. If the scan
        # fails we run with no skills rather than failing the whole run.
        skill_entries: list[dict[str, Any]] | None = None
        if self.config.agent.skills_enabled and not fast_routed:
            try:
                scan = scan_skills(resolve_skills_dir(self.config))
            except (OSError, ValueError) as exc:
                logger.warning("skill scan failed: %s", exc)
            else:
                skill_entries = scan.entries
                # Skill tools only read files inside the skills directory, so they
                # never need approval regardless of the run's approval mode.
                for skill_fn in build_skill_functions(scan).values():
                    tools.append(
                        FunctionTool(skill_fn, require_confirmation=False)
                    )

        # MCP toolsets: each enabled server contributes its tools, which ADK
        # injects into the model's function declarations. They are built once per
        # (config, approval-mode) by ``_ensure_mcp`` (called from stream/resume)
        # and reused here.
        if not fast_routed:
            tools.extend(self._mcp_toolsets)

        # The instruction is supplied as a provider rather than a fixed string so
        # the per-turn nudges (todo nag, write-first nudge) are re-evaluated on
        # every turn from the live context. A frozen string computed at run start
        # locks them to their initial values, which is why the todo nag never
        # fired and the plan never updated mid-run. The static text is built once
        # and kept first so the prompt prefix stays cacheable.
        worker_instructions = request.metadata.get("worker_instructions")
        static_instruction = (
            str(worker_instructions)
            if worker_instructions
            else build_static_instructions(
                self.config,
                request.session_id,
                skill_entries=skill_entries,
                mcp_entries=self._mcp_entries,
                workspace=request.workspace,
                learning_memory_block=str(
                    request.metadata.get("learning_memory_block") or ""
                ),
            )
        )

        def _instruction_provider(_callback_context: Any) -> str:
            # Re-audited every turn from the live transcript: narration that named
            # a tool family against the set of tools that actually ran. A frozen
            # string computed at run start could not catch a promise made on turn 3.
            return static_instruction + render_nudges(
                turns_since_todo=ctx.turns_since_todo,
                reads_since_write=ctx.reads_since_write,
                deliverable_written=ctx.deliverable_written,
                unfulfilled_tools=sorted(ctx.planact_report().unfulfilled),
            )

        return LlmAgent(
            name=request.metadata.get("agent_name", "claudio"),
            instruction=_instruction_provider,
            model=self._model(
                request.model,
                self._call_context(request, "primary"),
            ),
            tools=tools,
            before_model_callback=make_context_guard(
                context_window=int(request.model.context_window),
                max_output_tokens=int(request.model.max_tokens),
                reserve=int(self.config.agent.compaction_reserve),
                on_tier1_prune=self._tier1_counter(request.run_id),
            ),
        )

    def _tier1_counter(self, run_id: str):
        """Callback bumping the run's tier-1 compaction counter (Inc 0 ledger)."""
        if self.accountant is None:
            return None

        def _bump(_stats: Any) -> None:
            self.accountant.bump_lifecycle(run_id, "tier1_compactions")

        return _bump

    def _delegation_needs_approval(self, approval_mode: str) -> bool:
        if self.config.agent.subagent_approval_mode == "passthrough":
            return False
        if approval_mode == "always":
            return True
        if approval_mode != "on_request":
            return False
        return any(
            TOOL_META[name].is_destructive
            for subagent in self.config.agent.subagents.values()
            for name in subagent.tools
            if name in TOOL_META
        )

    def _app(self, app_name: str, agent: LlmAgent) -> App:
        return App(
            name=app_name,
            root_agent=agent,
            resumability_config=ResumabilityConfig(is_resumable=True),
        )

    def _cost(
        self, input_tokens: int, output_tokens: int, spec: ModelSpec
    ) -> float:
        return (
            input_tokens / 1_000_000 * spec.price_input_per_mtok
            + output_tokens / 1_000_000 * spec.price_output_per_mtok
        )

    def _make_context(self, request: RunRequest) -> ToolContext:
        return ToolContext(
            config=self.config,
            session_id=request.session_id,
            workspace=request.workspace,
            approval_mode=request.tools.approval_mode,
            db=self.db,
            workspace_id=request.workspace_id,
            workspace_state_dir=workspace_state_dir(request.workspace_id),
            run_id=request.run_id,
            accountant=self.accountant,
            # The live MCP catalog, so the plan/act audit checks a promised
            # code-graph connector against the tools that connector really
            # exposes instead of against a hard-coded vendor name.
            mcp_entries=self._mcp_entries,
            concurrency=RunConcurrency.create(
                int(getattr(self.config.agent, "max_read_concurrency", 4))
            ),
            # The delegate_task tool calls this to spin up a stateless worker
            # sub-agent on the worker profile. Captured per run so the worker
            # inherits this run's workspace and identity.
            agent_factory=lambda **kw: self._run_subagent(request=request, **kw),
        )

    # -- sub-agents (delegation) -----------------------------------------

    def _subagent_instruction(self, sub: SubagentConfig) -> str:
        """Build the worker's system instruction from its SubagentConfig.

        Prefers inline ``instructions``; falls back to reading
        ``instructions_file`` (resolved against the backend base directory).
        A short preamble reinforces the stateless contract: the worker sees
        only the task brief and cannot ask follow-up questions.
        """
        base = ""
        if sub.instructions:
            base = sub.instructions
        elif sub.instructions_file:
            path = Path(sub.instructions_file)
            if not path.is_absolute():
                backend_base = Path(__file__).resolve().parents[2]  # claudio-backend
                path = backend_base / sub.instructions_file
            try:
                base = path.read_text(encoding="utf-8")
            except OSError as exc:
                logger.warning(
                    "subagent instructions_file %s unreadable: %s",
                    sub.instructions_file,
                    exc,
                )
                base = ""
        preamble = (
            "You are a focused worker agent. You receive a single, "
            "self-contained task brief and must complete it using only the "
            "tools you have been given. You have no conversation history and "
            "cannot ask questions: if the brief is ambiguous, make the most "
            "reasonable interpretation and proceed. Do the work, then return "
            "the result as your final message. Do not delegate further."
        )
        if base:
            return preamble + "\n\n" + base
        return preamble

    async def _run_subagent(
        self, *, request: RunRequest, agent: str, task: str
    ) -> dict[str, Any]:
        """Build and drive a stateless worker sub-agent on the worker profile.

        The worker runs in the same workspace as the primary (so it can write
        files the primary then reviews) but with its own in-memory session,
        its own turn budget, and approval OFF -- the human approved the work
        order at delegation time, not each nested call inside it.

        Returns ``{"ok": True, "output": str, "usage": {...}}`` on success,
        or ``{"ok": False, "error": str}`` on failure.
        """
        from google.adk.sessions.in_memory_session_service import InMemorySessionService

        sub = self.config.agent.subagents.get(agent)
        if sub is None:
            return {"ok": False, "error": f"unknown subagent '{agent}'"}

        if self.config.agent.subagent_approval_mode == "passthrough":
            child_runner = request.metadata.get("subagent_run_factory")
            if not callable(child_runner):
                return {
                    "ok": False,
                    "error": "approval passthrough requires the run manager",
                }
            return await child_runner(
                agent=agent,
                task=task,
                instructions=self._subagent_instruction(sub),
            )

        profile = resolve_profile(self.config, "worker")
        if not profile.model:
            return {"ok": False, "error": "worker profile has no model configured"}

        worker_ctx = ToolContext(
            config=self.config,
            session_id=f"{request.session_id}:sub:{agent}",
            workspace=request.workspace,
            approval_mode="off",
            db=self.db,
            workspace_id=request.workspace_id,
            run_id=request.run_id,
            accountant=self.accountant,
            # Workers inherit the same live catalog, so a worker that says it
            # queried the graph is audited against the same real tool names.
            mcp_entries=self._mcp_entries,
            concurrency=RunConcurrency.create(
                int(getattr(self.config.agent, "max_read_concurrency", 4))
            ),
        )
        tools: list[Any] = []
        for name in (sub.tools or []):
            if name not in TOOL_FUNCTIONS:
                valid_names = ", ".join(sorted(TOOL_FUNCTIONS))
                return {
                    "ok": False,
                    "error": (
                        f"worker '{agent}' has unknown tool '{name}'. "
                        f"Valid tools: {valid_names}"
                    ),
                }
            if name == "delegate_task":
                return {
                    "ok": False,
                    "error": f"worker '{agent}' cannot delegate recursively",
                }
            tools.append(make_adk_tool(name, worker_ctx, require_confirmation=False))

        max_tokens = int(profile.max_tokens) or LLMConfig.model_fields[
            "max_tokens"
        ].default
        spec = ModelSpec(
            model=profile.model,
            base_url=profile.base_url,
            api_key=profile.api_key or "local",
            temperature=float(profile.temperature),
            max_tokens=min(max_tokens, profile.context_window),
            timeout_seconds=float(profile.timeout_seconds),
        )
        worker_agent = LlmAgent(
            name=f"worker_{agent}",
            instruction=self._subagent_instruction(sub),
            model=self._model(
                spec,
                self._call_context(request, "delegate", model=spec.model),
            ),
            tools=tools,
            before_model_callback=make_context_guard(
                context_window=int(profile.context_window),
                max_output_tokens=int(spec.max_tokens),
                reserve=int(self.config.agent.compaction_reserve),
                on_tier1_prune=self._tier1_counter(request.run_id),
            ),
        )
        app = App(name=f"claudio-sub-{agent}", root_agent=worker_agent)
        session_service = InMemorySessionService()
        sub_session_id = f"sub-{request.run_id}-{agent}"
        await session_service.create_session(
            app_name=app.name, user_id=request.session_id, session_id=sub_session_id
        )
        runner = Runner(app=app, session_service=session_service)
        new_message = types.Content(role="user", parts=[types.Part(text=task)])

        max_turns = int(sub.max_turns) or 30
        timeout = float(profile.timeout_seconds) or 300.0

        async def _collect() -> tuple[str, int, int, int, bool]:
            final_text = ""
            input_tokens = 0
            output_tokens = 0
            turns = 0
            turn_limit_reached = False
            agen = runner.run_async(
                user_id=request.session_id,
                session_id=sub_session_id,
                new_message=new_message,
            )
            try:
                async for event in agen:
                    tin, tout = usage_from_event(event)
                    input_tokens += tin
                    output_tokens += tout
                    for evt in translate_event(event):
                        if evt["event"] == EventName.TOKEN.value:
                            final_text += evt["data"]["text"]
                    if is_model_response(event):
                        turns += 1
                        is_final = getattr(event, "is_final_response", None)
                        if callable(is_final) and is_final():
                            break
                        if turns >= max_turns:
                            turn_limit_reached = True
                            await agen.aclose()
                            break
            finally:
                try:
                    await agen.aclose()
                except Exception:  # noqa: BLE001 - best-effort close
                    pass
            return final_text, input_tokens, output_tokens, turns, turn_limit_reached

        try:
            final_text, input_tokens, output_tokens, turns, turn_limit_reached = (
                await asyncio.wait_for(_collect(), timeout)
            )
        except asyncio.TimeoutError:
            return {
                "ok": False,
                "error": f"worker '{agent}' timed out after {timeout}s",
            }
        except Exception as exc:  # noqa: BLE001 - surfaced to the primary model
            logger.exception("subagent '%s' run failed", agent)
            return {"ok": False, "error": f"worker '{agent}' run failed: {exc}"}

        cost = (
            input_tokens / 1_000_000 * profile.price_input_per_mtok
            + output_tokens / 1_000_000 * profile.price_output_per_mtok
        )
        final_text = _clip_subagent_output(
            final_text, self.config.agent.max_output_chars
        )
        if turn_limit_reached:
            return {
                "ok": False,
                "output": final_text,
                "error": f"worker '{agent}' reached its {max_turns}-turn limit",
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cost_usd": cost,
                    "turns": turns,
                },
            }
        return {
            "ok": True,
            "output": final_text,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cost_usd": cost,
                "turns": turns,
            },
        }

    # -- MCP -------------------------------------------------------------

    def _mcp_signature(self) -> tuple:
        """A hashable snapshot of the enabled MCP servers.

        Used to decide whether the cached toolsets still match the live config:
        if the set of enabled servers (id / transport / url / command) changes,
        the toolsets must be rebuilt.
        """
        servers = [s for s in self.config.mcp.servers if s.enabled]
        return tuple(
            (s.id, s.transport, s.url or "", tuple(s.command)) for s in servers
        )

    async def _ensure_mcp(self, approval_mode: str) -> None:
        """Build (or reuse) the MCP toolsets for the current config + approval.

        Each enabled server becomes one ``McpToolset`` whose tools ADK injects
        into the model's function declarations automatically. ``use_mcp_resources``
        adds the ``load_mcp_resource`` tool; the resource names we list here go
        into the prompt so the model knows what it can read. Tool names in the
        catalog are prefixed to match what the model actually sees (ADK prefixes
        the function declarations). A server whose tools fail to load is logged
        and skipped rather than failing the run; a server that simply has no
        readable resources keeps its tools.
        """
        key = (self._mcp_signature(), approval_mode)
        if self._mcp_key == key:
            return
        async with self._mcp_lock:
            await self._ensure_mcp_locked(key, approval_mode)

    async def _ensure_mcp_locked(self, key: tuple, approval_mode: str) -> None:
        # Re-check under the lock: another coroutine may have built the cache
        # while this one waited.
        if self._mcp_key == key:
            return
        # Release the previous toolsets before building the replacement set.
        for ts in self._mcp_toolsets:
            try:
                await ts.close()
            except Exception as exc:  # noqa: BLE001 - teardown is best-effort
                logger.warning("MCP toolset close failed: %s", exc)

        require = approval_mode == "always"

        async def _init_server(entry):
            """Initialize one MCP server; return (toolset, entry) or None.

            Independent servers initialize concurrently (issue #58, Increment
            1); a failing or slow server is isolated -- it is logged, closed and
            skipped without affecting the others or the run.
            """
            toolset = None
            try:
                params = _mcp_connection_params(entry)
                prefix = _sanitize_mcp_prefix(entry.id)
                toolset = McpToolset(
                    connection_params=params,
                    use_mcp_resources=True,
                    require_confirmation=require,
                    tool_name_prefix=prefix,
                )
                tools = await asyncio.wait_for(
                    toolset.get_tools(), timeout=MCP_CONNECT_TIMEOUT_SECONDS
                )
            except Exception as exc:  # noqa: BLE001 - one bad server must not sink the run
                logger.warning("MCP server %s failed to load: %s", entry.id, exc)
                if toolset is not None:
                    try:
                        await toolset.close()
                    except Exception:  # noqa: BLE001
                        pass
                return None
            # Resource listing is best-effort. A server that does not implement
            # the resources capability answers resources/list with "Method not
            # found"; that must not discard the server's working tools — only the
            # catalog of readable resource names is lost.
            try:
                resources = await asyncio.wait_for(
                    toolset.list_resources(), timeout=MCP_CONNECT_TIMEOUT_SECONDS
                )
            except Exception as exc:  # noqa: BLE001
                logger.info(
                    "MCP server %s exposes no readable resources: %s",
                    entry.id,
                    exc,
                )
                resources = []
            # The catalog must list the names the model actually sees. ADK
            # prefixes every tool with ``tool_name_prefix`` when building the
            # function declarations (``get_tools_with_prefix``), so the raw
            # names from ``get_tools`` are not what the model can call. Mirror
            # that prefixing here so the prompt never names a tool the model
            # cannot invoke.
            tool_names = [f"{prefix}_{getattr(t, 'name', '')}" for t in tools]
            catalog: dict[str, Any] = {
                "id": entry.id,
                "tools": tool_names,
                "resources": list(resources or []),
                # What the server says about itself (MCP initialize
                # ``instructions``) and what it says each tool does. Both are
                # read by claudio_core.mcp_capability to decide -- with no vendor
                # knowledge in Claudio -- whether this server is a code graph.
                "instructions": await self._read_mcp_instructions(toolset),
                "tool_descriptions": {
                    f"{prefix}_{getattr(t, 'name', '')}": str(
                        getattr(t, "description", "") or ""
                    )
                    for t in tools
                },
                # Operator-declared override ('' = detect from what is advertised).
                "capability": str(getattr(entry, "capability", "") or ""),
                # Filled by the one-shot status probe below; None = unknown.
                "status": None,
            }
            # One probe per server per toolset build, strictly best-effort.
            await self._probe_code_graph_status(catalog, toolset)
            return toolset, catalog

        enabled = [e for e in self.config.mcp.servers if e.enabled]
        # Bounded concurrent fan-out; results keep declaration order so the
        # prompt catalog is stable across runs.
        results = await asyncio.gather(
            *(_init_server(e) for e in enabled), return_exceptions=True
        )
        toolsets: list[McpToolset] = []
        entries: list[dict[str, Any]] = []
        for res in results:
            if isinstance(res, BaseException) or res is None:
                continue
            toolsets.append(res[0])
            entries.append(res[1])

        self._mcp_toolsets = toolsets
        self._mcp_entries = entries
        self._mcp_key = key
        if entries:
            logger.info(
                "Loaded %d MCP server(s): %s",
                len(entries),
                ", ".join(e["id"] for e in entries),
            )

    async def _read_mcp_instructions(self, toolset: Any) -> str:
        """The server's own MCP ``instructions`` text (best-effort, never raises).

        Read off the ``initialize`` result of a pooled session, so this costs no
        extra handshake. A server that sends no instructions, or an ADK version
        that does not expose the private session helper, yields ``""`` -- which
        simply leaves capability detection to the tool names and descriptions.
        """
        try:
            execute = getattr(toolset, "_execute_with_session", None)
            if execute is None:  # pragma: no cover - depends on ADK internals
                return ""

            async def _read(session: Any) -> str:
                init = getattr(session, "initialize_result", None)
                return str(getattr(init, "instructions", "") or "")

            text = await asyncio.wait_for(
                execute(_read, "Failed to read MCP server instructions"),
                timeout=MCP_CONNECT_TIMEOUT_SECONDS,
            )
            return str(text or "")
        except Exception as exc:  # noqa: BLE001 - metadata only, never fatal
            logger.info("MCP instructions unavailable: %s", exc)
            return ""

    async def _probe_code_graph_status(self, entry: dict[str, Any], toolset: Any) -> None:
        """Ask one server for its index/workspace status and store the answer.

        ``entry["status"]`` is what the prompt's readiness block renders, so this
        is the difference between the prompt *asserting* coverage and *reporting*
        it. The probe runs once per server per toolset build, is capped at
        :data:`MCP_STATUS_PROBE_TIMEOUT_SECONDS`, and is strictly best-effort: no
        advertised status tool, a timeout, an error or an unparseable answer all
        leave ``entry["status"] = None`` (rendered as "unknown") and nothing here
        is allowed to raise out of ``_ensure_mcp``.
        """
        entry["status"] = None
        server_id = str(entry.get("id") or "")
        try:
            tool_name = pick_status_tool(
                entry.get("tools") or [], entry.get("tool_descriptions") or {}
            )
            if not tool_name:
                logger.info(
                    "MCP status probe %s: none (no advertised status tool)", server_id
                )
                return

            # The catalog stores the prefixed name the model sees; the session
            # wants the server's own (unprefixed) name.
            prefix = _sanitize_mcp_prefix(server_id)
            raw_name = tool_name
            if raw_name.startswith(prefix + "_"):
                raw_name = raw_name[len(prefix) + 1 :]

            execute = getattr(toolset, "_execute_with_session", None)
            if execute is None:  # pragma: no cover - depends on ADK internals
                logger.info(
                    "MCP status probe %s: none (no session access for %s)",
                    server_id,
                    tool_name,
                )
                return

            async def _call(session: Any) -> Any:
                return await session.call_tool(raw_name, arguments={})

            result = await asyncio.wait_for(
                execute(_call, f"Failed to call status tool {raw_name}"),
                timeout=MCP_STATUS_PROBE_TIMEOUT_SECONDS,
            )
            status = parse_status_payload(to_text(result))
            if status is None:
                logger.info(
                    "MCP status probe %s: none (tool %s returned no parseable "
                    "status; index coverage stays unknown)",
                    server_id,
                    tool_name,
                )
                return
            entry["status"] = status
            tracked = status.get("tracked_repos")
            failed = status.get("failed_repos")
            logger.info(
                "MCP status probe %s: tracked=%s failed=%s (tool %s, generated_at %s)",
                server_id,
                len(tracked) if isinstance(tracked, (list, tuple)) else "unknown",
                len(failed) if isinstance(failed, (list, tuple)) else "unknown",
                tool_name,
                status.get("generated_at") or "not reported",
            )
        except asyncio.TimeoutError:
            entry["status"] = None
            logger.info(
                "MCP status probe %s: failed (no answer within %.1fs; coverage unknown)",
                server_id,
                MCP_STATUS_PROBE_TIMEOUT_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - a failed probe must not sink the run
            entry["status"] = None
            logger.info(
                "MCP status probe %s: failed (%s; coverage unknown)", server_id, exc
            )

    async def close(self) -> None:
        """Release any open MCP sessions. Safe to call repeatedly."""
        for ts in self._mcp_toolsets:
            try:
                await ts.close()
            except Exception as exc:  # noqa: BLE001 - teardown is best-effort
                logger.warning("MCP toolset close failed: %s", exc)
        self._mcp_toolsets = []
        self._mcp_entries = []
        self._mcp_key = None

    # -- lifecycle / identity (issue #57) --------------------------------

    @property
    def descriptor(self) -> Any:
        from claudio_core.engine import EngineCapabilities, EngineDescriptor

        return EngineDescriptor(
            id="adk",
            version=_adk_version(),
            capabilities=EngineCapabilities(
                streaming=True, approvals=True, tools=True,
                compaction=True, resume_after_restart=True, usage_reporting=True,
            ),
        )

    def capabilities(self) -> Any:
        return self.descriptor.capabilities

    async def start(self) -> None:
        """Validate the ADK engine at startup.

        ADK is an in-process library (no external binary), so there is no CLI to
        check; we confirm the import surface is present and the config resolves.
        """
        import google.adk  # noqa: F401 - presence check, engine is in-process

    def reload_config(self, config: Any) -> None:
        # ADK reads config live per run; swapping the object is sufficient.
        self.config = config

    # -- RunEngine API ---------------------------------------------------

    async def stream(self, request: RunRequest) -> AsyncIterator[dict[str, Any]]:
        if request.metadata.get("model_role") != "fast":
            await self._ensure_mcp(request.tools.approval_mode)
        ctx = self._make_context(request)
        agent = self._build_agent(request, ctx)
        adk_session_id = request.metadata.get("adk_session_id") or request.session_id
        app_name = f"claudio-{adk_session_id}"
        app = self._app(app_name, agent)
        session_service = SqliteSessionService(db_path=str(adk_state_path(request)))
        # The ADK session is keyed by the Claudio session_id, not the run_id, so
        # a multi-turn conversation carries its own history across runs: each new
        # chat message appends to the same ADK session and the model sees the
        # prior turns. ``get_session`` returns None when absent, so this is a
        # plain get-or-create rather than a create that would clash on turn two.
        existing = await session_service.get_session(
            app_name=app_name, user_id=adk_session_id, session_id=adk_session_id
        )
        if existing is None:
            await session_service.create_session(
                app_name=app_name,
                user_id=adk_session_id,
                session_id=adk_session_id,
            )
        runner = Runner(app=app, session_service=session_service)
        new_message = types.Content(
            role="user", parts=[types.Part(text=request.user_input)]
        )
        async for evt in self._drive(runner, request, new_message, ctx):
            yield evt

    async def resume(
        self, request: RunRequest, state: Any
    ) -> AsyncIterator[dict[str, Any]]:
        pause = normalise_state(state)
        if request.metadata.get("model_role") != "fast":
            await self._ensure_mcp(request.tools.approval_mode)
        ctx = self._make_context(request)
        agent = self._build_agent(request, ctx)
        adk_session_id = request.metadata.get("adk_session_id") or request.session_id
        app_name = f"claudio-{adk_session_id}"
        app = self._app(app_name, agent)
        session_service = SqliteSessionService(db_path=str(adk_state_path(request)))
        runner = Runner(app=app, session_service=session_service)

        if pause.approved:
            response: dict[str, Any] = {"confirmed": True}
        else:
            # google-adk 2.16 rejects unknown top-level keys in a function
            # response, so a top-level ``reason`` failed the denied run instead
            # of letting it complete. The rejection text rides inside the
            # ADK-accepted ``payload`` key.
            denial = pause.rejection_reason or "The user rejected this action."
            response = {"confirmed": False, "payload": {"reason": denial}}
        new_message = types.Content(
            role="user",
            parts=[
                types.Part(
                    function_response=types.FunctionResponse(
                        id=pause.confirmation_id,
                        name=CONFIRMATION_TOOL,
                        response=response,
                    )
                )
            ],
        )
        async for evt in self._drive(runner, request, new_message, ctx):
            yield evt

    async def cancel(self, run_id: str) -> None:
        self._cancelled.add(run_id)

    # -- conversation access (for manual compaction) ---------------------

    async def get_conversation_items(
        self, session_id: str, workspace_id: str
    ) -> list[dict[str, Any]]:
        """Read the model-facing conversation as OpenAI-style items.

        Converts the ADK session's events into the ``{role, content}`` shape
        that :func:`claudio_core.compaction.render_items` expects, so a
        session can be summarised without the caller touching ADK types.
        Returns an empty list when there is no ADK session yet.
        """
        session_service = SqliteSessionService(
            db_path=str(adk_db_path(workspace_id, session_id))
        )
        try:
            session = await session_service.get_session(
                app_name=f"claudio-{session_id}",
                user_id=session_id,
                session_id=session_id,
            )
        finally:
            await session_service.close()
        if session is None:
            return []
        items: list[dict[str, Any]] = []
        for event in session.events:
            content = getattr(event, "content", None)
            if content is None:
                continue
            parts = getattr(content, "parts", None) or []
            blocks: list[dict[str, Any]] = []
            for part in parts:
                text = getattr(part, "text", None)
                if text:
                    blocks.append({"type": "text", "text": text})
                elif getattr(part, "function_call", None) is not None:
                    fc = part.function_call
                    blocks.append(
                        {"type": "tool_use", "name": getattr(fc, "name", "?")}
                    )
                elif getattr(part, "function_response", None) is not None:
                    blocks.append({"type": "tool_result"})
            if not blocks:
                continue
            author = getattr(event, "author", "user") or "user"
            role = "user" if author == "user" else "assistant"
            items.append({"role": role, "content": blocks})
        return items

    async def replace_conversation(
        self, session_id: str, workspace_id: str, summary: str
    ) -> None:
        """Replace the model-facing conversation with a single summary turn.

        Drops the ADK session's accumulated events and seeds a fresh session
        with the summary as the only prior turn, so the next run starts from
        the compacted context. This is the "compact-and-replace" the manual
        compact button promises: the model no longer sees the long transcript,
        only what the summariser preserved.
        """
        app_name = f"claudio-{session_id}"
        session_service = SqliteSessionService(
            db_path=str(adk_db_path(workspace_id, session_id))
        )
        try:
            try:
                await session_service.delete_session(
                    app_name=app_name, user_id=session_id, session_id=session_id
                )
            except Exception:  # noqa: BLE001 - deleting an absent session is fine
                pass
            session = await session_service.create_session(
                app_name=app_name, user_id=session_id, session_id=session_id
            )
            event = Event(
                invocation_id=f"compact-{uuid.uuid4().hex}",
                author="user",
                content=types.Content(
                    role="user",
                    parts=[
                        types.Part(
                            text=(
                                "[Conversation summary — earlier turns were "
                                "compacted to save context]\n"
                                + summary
                            )
                        )
                    ],
                ),
            )
            await session_service.append_event(session=session, event=event)
            await session_service.flush()
        finally:
            await session_service.close()

    # -- the shared drive loop -------------------------------------------

    async def _drive(
        self,
        runner: Runner,
        request: RunRequest,
        new_message: Any,
        ctx: ToolContext,
    ) -> AsyncIterator[dict[str, Any]]:
        input_tokens = 0
        output_tokens = 0
        cached_tokens = 0
        reasoning_tok = 0
        turns = 0
        final_text = ""
        saw_partial_text = False  # streaming: did this turn stream text deltas?

        adk_session_id = request.metadata.get("adk_session_id") or request.session_id
        streaming = bool(getattr(self.config.agent, "streaming_enabled", False))
        run_kwargs: dict[str, Any] = {}
        if streaming:
            # Issue #58 Inc 4: true incremental streaming. ADK's SSE streaming
            # mode drives the OpenAI client's stream path, so partial text and
            # reasoning deltas arrive as separate events and reach the client
            # as fine-grained token events (the frontend already appends them).
            try:
                from google.adk.agents.run_config import RunConfig, StreamingMode

                run_kwargs["run_config"] = RunConfig(
                    streaming_mode=StreamingMode.SSE
                )
            except Exception:  # noqa: BLE001 - fall back to non-streaming
                streaming = False
        agen = runner.run_async(
            user_id=adk_session_id,
            session_id=adk_session_id,
            new_message=new_message,
            **run_kwargs,
        )
        try:
            async for event in agen:
                if request.run_id in self._cancelled:
                    self._record_run_cancellation(request)
                    await agen.aclose()
                    yield _failed(request.run_id, "cancelled", "Run cancelled by user")
                    self._cancel_guards.pop(request.run_id, None)
                    return

                tin, tout = usage_from_event(event)
                detail = usage_detail_from_event(event)
                cached_tokens += detail["cached_input_tokens"]
                reasoning_tok += detail["reasoning_tokens"]
                input_tokens += tin
                output_tokens += tout
                if tin:
                    # One LLM turn has completed. Bump the live counter the
                    # instruction provider reads, so the todo nag can fire when
                    # the agent has gone too long without updating its plan.
                    # (todo_write itself resets this to 0 when it runs.)
                    ctx.turns_since_todo += 1
                    # The engine is the only layer that knows how large the
                    # prompt actually was, so it publishes the gauge; the
                    # RunManager persists it. The cache fields (issue #58
                    # Increment 0) carry the provider-reported prompt-cache
                    # signal for this turn.
                    yield {
                        "event": EventName.CONTEXT_USAGE.value,
                        "data": context_usage_payload(
                            tin,
                            self.config,
                            "model",
                            cached_input_tokens=detail["cached_input_tokens"],
                            cache_hit_ratio=(
                                detail["cached_input_tokens"] / tin if tin else 0.0
                            ),
                        ),
                    }

                pause = find_confirmation(event)
                if pause is not None:
                    await agen.aclose()
                    yield {
                        "event": EventName.APPROVAL_REQUIRED.value,
                        "data": {
                            "approval_id": pause.confirmation_id,
                            "tool": pause.tool_name,
                            "arguments": _json_arg(pause.arguments),
                            "reason": pause.hint
                            or f"{pause.tool_name} requires approval",
                        },
                    }
                    return

                is_partial = bool(getattr(event, "partial", False))
                for evt in translate_event(event):
                    kind = evt["event"]
                    if kind == EventName.TOKEN.value:
                        text = evt["data"]["text"]
                        if streaming and is_partial:
                            # Incremental delta: stream to the client and
                            # accumulate; the final aggregated event is skipped
                            # so nothing is duplicated.
                            saw_partial_text = True
                            final_text += text
                            ctx.record_assistant_text(text)
                            yield evt
                        elif streaming and not is_partial:
                            # Aggregated final text. Normally already streamed
                            # via partials (so skip it entirely -- re-adding
                            # would double final_output); if no partials
                            # arrived this turn (some servers emit only the
                            # final), emit and accumulate it now so the client
                            # is never left without the text.
                            if not saw_partial_text:
                                final_text += text
                                ctx.record_assistant_text(text)
                                yield evt
                        else:
                            final_text += text
                            ctx.record_assistant_text(text)
                            yield evt
                    elif kind == EventName.REASONING.value:
                        if streaming and not is_partial:
                            continue
                        yield evt
                    elif kind == EventName.TOOL_CALL.value:
                        # In streaming, function-call deltas carry partial args;
                        # emit the completed call once, on the non-partial event.
                        if streaming and is_partial:
                            continue
                        # Record the call itself, not the result: an attempted
                        # call is what discharges a stated intention.
                        ctx.record_tool_call(evt["data"].get("name", ""))
                        yield evt
                    else:
                        yield evt

                if is_model_response(event):
                    saw_partial_text = False
                    turns += 1
                    if request.max_turns and turns >= request.max_turns:
                        await agen.aclose()
                        # The turn cap is not a terminal verdict: the
                        # RunManager may replan and continue with a fresh
                        # budget, so hand it the consumption so far.
                        yield {
                            "event": EventName.RUN_FAILED.value,
                            "data": {
                                "run_id": request.run_id,
                                "error": error_detail(
                                    "max_turns_exceeded",
                                    f"Run stopped after {turns} turns (max_turns reached)",
                                ),
                                "usage": {
                                    "input_tokens": input_tokens,
                                    "output_tokens": output_tokens,
                                    "cost_usd": self._cost(
                                        input_tokens, output_tokens, request.model
                                    ),
                                },
                                "turns": turns,
                            },
                        }
                        return
        except asyncio.CancelledError:
            # The run was cancelled mid-turn. An HTTP call cancelled in flight
            # was already recorded by reasoning_llm with outcome="cancelled";
            # this covers a cancellation the client boundary could not see, and
            # records nothing when the turn had already been accounted for.
            self._record_run_cancellation(request)
            self._cancel_guards.pop(request.run_id, None)
            raise
        except Exception as exc:  # noqa: BLE001 - surface as run_failed
            logger.exception("ADK run failed")
            code, _retryable = _classify_engine_error(exc)
            yield _failed(
                request.run_id,
                code,
                str(exc) or exc.__class__.__name__,
            )
            return

        yield {
            "event": EventName.RUN_COMPLETED.value,
            "data": {
                "run_id": request.run_id,
                "session_id": request.session_id,
                "final_output": final_text,
                "usage": {
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "cost_usd": self._cost(
                        input_tokens, output_tokens, request.model
                    ),
                },
                "turns": turns,
            },
        }


def _failed(run_id: str, code: str, message: str) -> dict[str, Any]:
    """Build a ``run_failed`` event.

    ``retryable`` is resolved by :mod:`claudio_backend.engine.error_taxonomy`, so
    this module never pairs an error code with a retryability of its own.
    """
    return {
        "event": EventName.RUN_FAILED.value,
        "data": {"run_id": run_id, "error": error_detail(code, message)},
    }


def _classify_engine_error(exc: Exception) -> tuple[str, bool]:
    """Map an engine exception to ``(code, retryable)``.

    The code is derived here; the retryability is **not** -- it comes from
    :data:`claudio_backend.engine.error_taxonomy.ERROR_RETRYABILITY` via
    :func:`is_retryable`, so this module holds no code→retryability literal.

    A context overflow is surfaced as ``context_overflow`` (non-retryable as
    a blind retry: the same bloated prompt would overflow again) so the run
    manager's overflow recovery -- summarise, replace, restart -- fires.
    This must be checked before the generic fallthrough: local servers word
    the overflow 400 in many different ways, and treating it as a generic
    ``engine_error`` left the run looping on the same oversized prompt.

    Everything else is a generic retryable ``engine_error`` except the
    failures that replanning and retrying cannot fix: a rejected credential.
    Surfacing an auth failure as non-retryable matters because approval-off
    mode keeps re-running the agent on any recoverable failure -- looping on
    a bad API key would spin forever.
    """
    if is_context_overflow(exc):
        code = "context_overflow"
    else:
        msg = str(exc).lower()
        if (
            "401" in msg
            or "403" in msg
            or "unauthorized" in msg
            or "invalid api key" in msg
            or "incorrect api key" in msg
            or "invalid_api_key" in msg
        ):
            code = "llm_auth_error"
        else:
            code = "engine_error"
    return code, is_retryable(code)


def create_engine(
    config: AppConfig,
    db: Database,
    kind: str | None = None,
    accountant: Any = None,
) -> AdkEngine:
    """Build the engine for this deployment.

    ``kind`` selects the implementation and defaults to the ``CLAUDIO_ENGINE``
    environment variable, then to ``"adk"``. The parameter exists so the
    flag-switch described in the refactor plan (run the same flow through two
    engines and compare) is a constructor argument rather than a code change.

    ``accountant`` is the optional unified LLM-call ledger (issue #58,
    Increment 0) shared with the run manager.
    """
    selected = (kind or os.environ.get("CLAUDIO_ENGINE") or "adk").strip().lower()
    if selected in ("adk", "google_adk", "google-adk"):
        return AdkEngine(config=config, db=db, accountant=accountant)
    raise EngineError(
        "unknown_engine",
        f"Unknown engine {selected!r}; this build provides 'adk'.",
        retryable=is_retryable("unknown_engine"),
    )


__all__ = [
    "AdkEngine",
    "AdkPauseState",
    "create_engine",
    "normalise_state",
    "make_adk_tool",
    "translate_event",
    "find_confirmation",
    "usage_from_event",
    "adk_state_path",
    "CONFIRMATION_TOOL",
]
