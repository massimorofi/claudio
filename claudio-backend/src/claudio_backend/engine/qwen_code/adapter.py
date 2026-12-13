"""Qwen Code engine adapter (quencode spec §3).

Drives the pinned ``qwen`` CLI headlessly (``qwen -p <prompt> --output-format
stream-json``, spec §3.2) through the shared subprocess runner and translates
its JSONL stream into Claudio's frozen SSE events, exactly like the Claude Code
and OpenCode adapters.

Protocol notes (all per the spec's upstream references, §9):

* The spec's canonical invocation is ``qwen -p ... --output-format stream-json``;
  the prompt is passed as the ``-p`` argv value (argv-only launch, never a
  shell, so prompt text can never be interpolated into a command).
* Claudio's assembled ``RunRequest.instructions`` go through Qwen's documented
  ``--append-system-prompt`` interface (the CLI's own native prompt, which its
  tool loop depends on, is preserved); ``RunRequest.user_input`` is the ``-p``
  prompt. Neither is silently omitted (spec §3.3).
* The stream-json schema is Claude-compatible: ``system`` (init, carries
  ``session_id``), ``assistant`` (content blocks: text/thinking/tool_use),
  ``user`` (tool_result blocks) and a terminal ``result`` line carrying
  success/error + usage. The ``result`` event is the terminal; completion is
  only synthesized after a clean exit when the stream produced usable content
  -- a stream of unusable lines is a failure, never an empty success (spec §3.3).
* ``--approval-mode`` maps Claudio's tool policy to Qwen's permission modes.
  ``yolo`` is never used as a default or to simulate Claudio approvals (spec
  §2/§3.4), and because headless ``-p`` mode cannot deliver an interactive
  approve/deny decision back into the CLI (the stream-JSON *input* protocol is
  documented as under construction, spec §3.2), the descriptor honestly
  reports ``approvals=False``.
* Provider settings are materialized from Claudio's ``llm.*`` into the
  Qwen-documented ``OPENAI_BASE_URL`` / ``OPENAI_MODEL`` / ``OPENAI_API_KEY``
  environment (spec §4), with ``HOME`` isolated under the engine's private
  config dir so Qwen's own settings/state never touch the operator's home.

Configuration: the spec's ``engine.qwen_code`` subsection (binary, config_dir,
model, permission_mode) is read defensively via ``getattr`` -- the settings
model lives in claudio-core and gains the subsection when maintainers add it;
until then every setting falls back to the documented default (binary
``qwen``, model from ``llm.model``).

Real end-to-end use needs the pinned Qwen Code CLI in the image and a reachable
OpenAI-compatible endpoint; the deterministic tests drive a fake CLI emitting a
known stream-json transcript, with no network or credentials.
"""
from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path
from typing import Any, AsyncIterator

from claudio_core.engine import (
    EngineCapabilities,
    EngineCheckpoint,
    EngineDescriptor,
    EngineError,
    RunRequest,
)
from claudio_core.events import EventName
from claudio_core.settings import resolve_engine_kind

from ...paths import workspace_state_dir
from ..base import EngineContext
from .. import process as proc
from ..native_config import claude_mcp_config, sync_skill_links, write_private_json

logger = logging.getLogger("claudio.engine.qwen_code")

# Qwen CLI tool name -> Claudio canonical name (artifact tracking + cards),
# mirroring the Claude Code / OpenCode adapters (spec §3.4: translate native
# tool events to Claudio's canonical names).
_QWEN_TOOL_NAMES = {
    "write_file": "write_file",
    "edit": "edit_file",
    "read_file": "read_file",
    "run_shell_command": "run_command",
    "todo_write": "todo_write",
    "web_fetch": "web_fetch",
}

# Qwen todo status -> Claudio PlanItem status (frontend: pending|in_progress|done).
_QWEN_TODO_STATUS = {"completed": "done", "in_progress": "in_progress"}

# RunRequest.tools.approval_mode -> Qwen --approval-mode value. "off" (Claudio
# auto-approves) maps to "auto-edit", the most autonomous mode that still keeps
# Qwen's guardrails; "yolo" is deliberately unreachable from this map -- the
# spec forbids using it to simulate Claudio approvals or as a default (§3.4).
_APPROVAL_MODE_MAP = {
    "off": "auto-edit",
    "on_request": "default",
    "always": "default",
}


def _flatten_tool_content(content: Any) -> str:
    """tool_result content is a string or a list of {type:text} blocks."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(
            str(c.get("text", "")) for c in content
            if isinstance(c, dict) and c.get("type") == "text"
        )
    return str(content or "")


class QwenCodeEngine:
    """A :class:`claudio_core.engine.RunEngine` backed by the Qwen Code CLI."""

    ENGINE_ID = "qwen_code"
    # The factory also resolves this short alias (task registration id 'qwen').
    ALIASES = ("qwen_code", "qwen")

    def __init__(self, ctx: EngineContext) -> None:
        self._ctx = ctx
        self.config = ctx.config
        self.db = ctx.db
        self.accountant = ctx.accountant
        self.profile_health = ctx.profile_health
        self._cancelled: set[str] = set()
        self._binary = self._setting("binary", "") or "qwen"

    # -- identity / lifecycle ---------------------------------------------

    @property
    def descriptor(self) -> EngineDescriptor:
        return EngineDescriptor(
            id=self.ENGINE_ID,
            version=getattr(self, "_resolved_version", "unknown"),
            capabilities=EngineCapabilities(
                # approvals=False: headless -p mode cannot return an approve/
                # deny decision into the CLI (stream-JSON input is under
                # construction, spec §3.2); reporting it true would claim a
                # capability the pinned protocol cannot honor.
                streaming=True, approvals=False, tools=True,
                compaction=True, resume_after_restart=True, usage_reporting=True,
            ),
        )

    def capabilities(self) -> EngineCapabilities:
        return self.descriptor.capabilities

    def _setting(self, name: str, default: Any = None) -> Any:
        """Read one ``engine.qwen_code`` setting defensively (see module doc)."""
        section = getattr(self.config.engine, "qwen_code", None)
        return getattr(section, name, default) if section is not None else default

    @property
    def _binary_path(self) -> str:
        return self._binary

    def _config_dir(self) -> Path:
        d = self._setting("config_dir")
        if d:
            return Path(d)
        base = workspace_state_dir("__engine__")
        p = base / "qwen-code"
        p.mkdir(parents=True, exist_ok=True)
        return p

    def _model(self) -> str:
        """Qwen model: explicit override, else Claudio's configured model (§4)."""
        return (self._setting("model") or self.config.llm.model or "").strip()

    def _prepare_native_config(self) -> None:
        """Generate Qwen's private settings (MCP servers) under its HOME.

        Qwen reads ``$HOME/.qwen/settings.json``; HOME is isolated to the
        engine config dir, so the file lands there. MCP credentials stay in
        this owner-only file (``write_private_json``), never in argv or logs
        (spec §3.5).
        """
        servers = claude_mcp_config(self.config)
        settings = self._config_dir() / ".qwen" / "settings.json"
        if servers:
            write_private_json(settings, {"mcpServers": servers})
        else:
            try:
                settings.unlink()
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("failed to remove stale Qwen settings %s: %s", settings, exc)
        try:
            sync_skill_links(self.config, self._config_dir() / "skills")
        except (OSError, ValueError) as exc:
            logger.warning("failed to sync skills: %s", exc)

    async def start(self) -> None:
        """Validate the Qwen binary is present; capture its version best-effort."""
        path = shutil.which(self._binary)
        if not path:
            raise EngineError(
                "engine_unavailable",
                f"Qwen Code binary {self._binary!r} not found in the image; "
                "select the qwen_code backend image or set engine.kind=adk",
                retryable=False,
            )
        self._prepare_native_config()
        try:
            result = await proc.run_collect(
                [self._binary, "--version"],
                cwd=Path.cwd(),
                env=proc.build_env(),
                timeout_seconds=self.config.engine.startup_timeout_seconds,
            )
            if result.stdout_lines:
                self._resolved_version = result.stdout_lines[0].strip()
        except proc.ProcessError:
            self._resolved_version = "unknown"

    def reload_config(self, config: Any) -> None:
        # Compare the EFFECTIVE engine (CLAUDIO_ENGINE env wins over
        # engine.kind, exactly like the factory) -- same contract as the
        # Claude Code / OpenCode adapters.
        if resolve_engine_kind(config) not in self.ALIASES:
            raise EngineError(
                "engine_reload_requires_restart",
                "changing engine.kind requires a backend restart/rebuild",
                retryable=False,
            )
        self.config = config
        self._binary = self._setting("binary", "") or "qwen"
        self._prepare_native_config()

    async def close(self) -> None:
        return None

    # -- environment / sessions --------------------------------------------

    def _env(self) -> dict[str, str]:
        """Minimal child env: Qwen-documented OpenAI-compatible provider vars
        materialized from Claudio's ``llm.*`` (spec §4), isolated HOME. The
        parent environment is never forwarded wholesale."""
        llm = self.config.llm
        extra = {
            "OPENAI_API_KEY": llm.api_key or "local",
            "OPENAI_BASE_URL": (llm.base_url or "").strip(),
        }
        model = self._model()
        if model:
            extra["OPENAI_MODEL"] = model
        return proc.build_env(base={"HOME": str(self._config_dir())}, extra=extra)

    def _session_path(self, session_id: str) -> Path:
        base = workspace_state_dir("__engine__") / "qwen-code-sessions"
        base.mkdir(parents=True, exist_ok=True)
        return base / f"{session_id}.json"

    def _load_native_session(self, session_id: str) -> str:
        try:
            return str(json.loads(self._session_path(session_id).read_text())["native_session"])
        except (OSError, ValueError, KeyError, TypeError):
            return ""

    def _save_native_session(self, session_id: str, native: str) -> None:
        if not native:
            return
        try:
            self._session_path(session_id).write_text(
                json.dumps({"native_session": native})
            )
        except OSError:
            pass

    def _clear_native_session(self, session_id: str) -> None:
        try:
            self._session_path(session_id).unlink()
        except OSError:
            pass

    # -- argv ---------------------------------------------------------------

    def _approval_mode(self, request: RunRequest) -> str:
        configured = str(self._setting("permission_mode", "") or "").strip()
        # Never let the operator's config silently reach "yolo" (spec §3.4:
        # must not default to yolo or bypass Claudio policy).
        if configured and configured.lower() != "yolo":
            return configured
        return _APPROVAL_MODE_MAP.get(request.tools.approval_mode, "default")

    def _argv(self, request: RunRequest) -> list[str]:
        """Build the headless argv: ``qwen -p <prompt> --output-format
        stream-json`` plus model / permission / system-prompt / resume flags.

        argv list only (execv, never shell-interpolated). No permission-bypass
        flag is ever emitted."""
        self._prepare_native_config()
        argv = [
            self._binary, "-p", request.user_input,
            "--output-format", "stream-json",
        ]
        model = self._model()
        if model:
            argv += ["--model", model]
        argv += ["--approval-mode", self._approval_mode(request)]
        if request.instructions:
            argv += ["--append-system-prompt", request.instructions]
        # Conversation continuity: Qwen keeps its transcript under the isolated
        # HOME; --resume replays it so turn 2 sees turn 1. A stale id is
        # handled by the fresh-run fallback in _stream_with_resume_fallback.
        native = self._load_native_session(request.session_id)
        if native:
            argv += ["--resume", native]
        return argv

    # -- run operations ------------------------------------------------------

    async def stream(self, request: RunRequest) -> AsyncIterator[dict[str, Any]]:
        async for evt in self._stream_with_resume_fallback(request):
            yield evt

    async def resume(self, request: RunRequest, state: Any) -> AsyncIterator[dict[str, Any]]:
        if isinstance(state, EngineCheckpoint):
            checkpoint = state
        elif isinstance(state, dict) and "engine" in state:
            checkpoint = EngineCheckpoint.from_dict(state)
        else:
            checkpoint = EngineCheckpoint(engine=self.ENGINE_ID, payload=state or {})
        checkpoint.validate_for(self.ENGINE_ID)
        async for evt in self._stream_with_resume_fallback(request):
            yield evt

    async def _stream_with_resume_fallback(
        self, request: RunRequest
    ) -> AsyncIterator[dict[str, Any]]:
        """Run once; if the stored Qwen session is stale, retry fresh (spec
        §3.5: clear the stale id and retry the original request once)."""
        async for evt in self._drive(request):
            code = ((evt.get("data") or {}).get("error") or {}).get("code")
            if evt.get("event") == EventName.RUN_FAILED.value and code == "engine_resume_stale":
                self._clear_native_session(request.session_id)
                async for evt2 in self._drive(request):
                    yield evt2
                return
            yield evt

    async def _drive(self, request: RunRequest) -> AsyncIterator[dict[str, Any]]:
        argv = self._argv(request)
        self._last_text = ""
        self._saw_usable = False
        self._saw_terminal = False
        try:
            async for line in proc.stream_lines(
                argv,
                cwd=request.workspace,
                env=self._env(),
                timeout_seconds=self.config.engine.run_timeout_seconds,
            ):
                if request.run_id in self._cancelled:
                    yield self._failed(request, "cancelled", "Run cancelled by user")
                    return
                for event in self._translate_line(line, request):
                    yield event
                    if event["event"] in (EventName.RUN_COMPLETED.value,
                                          EventName.RUN_FAILED.value,
                                          EventName.APPROVAL_REQUIRED.value):
                        self._saw_terminal = True
                        return
        except proc.ProcessError as exc:
            # Launch/exit failures are config problems: replanning would fail
            # identically forever. Only a timeout stays retryable. A
            # network-unreachable upstream is transient, not config: retry it.
            if proc.is_network_unreachable(exc):
                code = "network_unreachable"
            else:
                code = "engine_error" if "timeout" in str(exc).lower() else "engine_config_error"
            yield self._failed(request, code, str(exc))
            return
        if self._saw_terminal:
            return
        # Qwen's protocol ends with an explicit ``result`` line. If the process
        # exited cleanly without one, synthesize completion only when the
        # stream carried usable content; a stream of unusable lines must not
        # become a success-shaped answer (spec §3.3).
        if self._saw_usable:
            yield {
                "event": EventName.RUN_COMPLETED.value,
                "data": {
                    "run_id": request.run_id,
                    "session_id": request.session_id,
                    "final_output": self._last_text,
                    "usage": {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0},
                    "turns": 0,
                },
            }
        else:
            yield self._failed(
                request, "engine_error",
                "Qwen Code produced no usable response on stdout",
            )

    # -- event translation -----------------------------------------------------

    def _translate_line(self, line: str, request: RunRequest) -> list[dict[str, Any]]:
        """Translate one stream-json line into zero or more Claudio events.

        Unknown event types are ignored (like the existing adapters); malformed
        JSON is skipped here, and a stream that never produced usable content
        fails at EOF in :meth:`_drive`.
        """
        try:
            obj = json.loads(line)
        except (ValueError, TypeError):
            return []
        if not isinstance(obj, dict):
            return []
        kind = obj.get("type")
        if kind in ("system", "result"):
            # Persist the native session id so the next turn can --resume.
            sid = obj.get("session_id")
            if sid:
                self._save_native_session(request.session_id, str(sid))
        if kind == "system":
            return []
        if kind == "assistant":
            return self._translate_blocks(
                (obj.get("message") or {}).get("content") or []
            )
        if kind == "user":
            out = []
            for block in (obj.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "tool_result":
                    out.append({
                        "event": EventName.TOOL_RESULT.value,
                        "data": {
                            "call_id": str(block.get("tool_use_id") or ""),
                            "name": str(block.get("name") or ""),
                            "output": _flatten_tool_content(block.get("content")),
                            "is_error": bool(block.get("is_error")),
                        },
                    })
            return out
        if kind == "result":
            usage = obj.get("usage") or {}
            text = obj.get("result") or self._last_text
            if obj.get("is_error"):
                low = str(text).lower()
                if "no conversation found" in low or ("resume" in low and "session" in low):
                    # Stale --resume target (config dir wiped): let the
                    # adapter's fresh-run fallback handle it.
                    return [self._failed(request, "engine_resume_stale", str(text))]
                if proc.is_network_unreachable(text):
                    # The provider is unreachable right now (no route, connect
                    # timeout): transient, so retryable -- not a config fault.
                    return [self._failed(request, "network_unreachable", str(text))]
                # An explicit CLI error result fails the run -- never a
                # success-shaped fallback (spec §3.3).
                return [self._failed(
                    request, "engine_config_error",
                    str(text or "Qwen Code reported an error"),
                )]
            self._saw_usable = True
            return [{
                "event": EventName.RUN_COMPLETED.value,
                "data": {
                    "run_id": request.run_id,
                    "session_id": request.session_id,
                    "final_output": str(text),
                    "usage": {
                        "input_tokens": int(usage.get("input_tokens") or 0),
                        "output_tokens": int(usage.get("output_tokens") or 0),
                        "cost_usd": float(obj.get("total_cost_usd") or 0.0),
                    },
                    "turns": obj.get("num_turns", 0),
                },
            }]
        return []

    def _translate_blocks(self, parts: list[Any]) -> list[dict[str, Any]]:
        """Unwrap assistant content blocks into Claudio events, in order."""
        out: list[dict[str, Any]] = []
        for p in parts:
            if not isinstance(p, dict):
                continue
            btype = p.get("type")
            if btype == "text" and p.get("text"):
                text = str(p["text"])
                self._saw_usable = True
                self._last_text += text
                out.append({"event": EventName.TOKEN.value, "data": {"text": text}})
            elif btype == "thinking" and p.get("thinking"):
                out.append({
                    "event": EventName.REASONING.value,
                    "data": {"text": str(p["thinking"])},
                })
            elif btype == "tool_use":
                raw = str(p.get("name") or "")
                name = _QWEN_TOOL_NAMES.get(raw, raw)
                args = p.get("input") or {}
                if raw == "todo_write":
                    # Map Qwen's todo list onto Claudio's plan contract
                    # (wholesale-replacement {"items": [{content, status}]}).
                    name = "todo_write"
                    args = {
                        "items": [
                            {
                                "content": str(t.get("content") or ""),
                                "status": _QWEN_TODO_STATUS.get(str(t.get("status")), "pending"),
                            }
                            for t in (args.get("todos") or [])
                            if isinstance(t, dict)
                        ]
                    }
                self._saw_usable = True
                out.append({
                    "event": EventName.TOOL_CALL.value,
                    "data": {
                        "call_id": str(p.get("id") or ""),
                        "name": name,
                        "arguments": json.dumps(args),
                    },
                })
        return out

    def _failed(self, request: RunRequest, code: str, message: str) -> dict[str, Any]:
        # A network-unreachable upstream is transient: the run manager retries it.
        retryable = code == "network_unreachable"
        return {
            "event": EventName.RUN_FAILED.value,
            "data": {"run_id": request.run_id, "error": {"code": code, "message": message, "retryable": retryable}},
        }

    async def cancel(self, run_id: str) -> None:
        self._cancelled.add(run_id)

    # -- conversation mirror (native transcript is not editable) ------------

    def _mirror_path(self, session_id: str, workspace_id: str) -> Path:
        base = workspace_state_dir(workspace_id or "__engine__") / "qwen-code-mirror"
        base.mkdir(parents=True, exist_ok=True)
        return base / f"{session_id}.json"

    async def get_conversation_items(self, session_id: str, workspace_id: str) -> list[dict[str, Any]]:
        path = self._mirror_path(session_id, workspace_id)
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except (ValueError, OSError):
            return []

    async def replace_conversation(self, session_id: str, workspace_id: str, summary: str) -> None:
        path = self._mirror_path(session_id, workspace_id)
        items = [{"role": "user", "content": [{"type": "text", "text": "[Compacted]\n" + summary}]}]
        try:
            path.write_text(json.dumps(items), encoding="utf-8")
        except OSError:
            pass
