"""The single module that knows Claudio's HTTP surface.

Every endpoint path, request payload and SSE frame shape of the versioned
Claudio API lives here and nowhere else in the gateway. Adapters and workers
talk to :class:`HttpClaudioClient` in gateway vocabulary (sessions, runs,
approvals), so an API revision is a one-file change.

Mounted API (``Authorization: Bearer <token>`` on every request)::

    POST   {P}/sessions
    GET    {P}/sessions/{id}
    GET    {P}/sessions/{id}/active_run
    POST   {P}/chat/stream            {message, session_id?, approval_mode?, files?}
    GET    {P}/chat/runs/{run_id}
    POST   {P}/chat/runs/{run_id}/cancel
    GET    {P}/chat/runs/{run_id}/stream?last_event_id=<int>
    GET    {P}/approvals/pending
    POST   {P}/approvals/{approval_id}   {decision, reason?}

where ``{P}`` is :data:`API_PREFIX`.

Success is defined narrowly: only ``run_completed`` means a run completed.
``run_failed``, any non-2xx response and any dropped stream are explicit
failures and are never reported as completed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Iterable, Mapping, Sequence

import httpx

from .contracts import (
    ApprovalDecision,
    ApprovalRequest,
    ConversationKey,
    InboundMessage,
    RunEvent,
    RunRef,
    SessionRef,
)
from .store import GatewayStore

__all__ = [
    "API_PREFIX",
    "CLAUDIO_EVENT_NAMES",
    "StreamedEvent",
    "RunOutcome",
    "ClaudioError",
    "ClaudioConfigError",
    "ClaudioHTTPError",
    "ClaudioSessionNotFoundError",
    "ClaudioStreamError",
    "ClaudioRunFailedError",
    "SSEFrame",
    "SSEDecoder",
    "HttpClaudioClient",
    "STATUS_COMPLETED",
    "STATUS_FAILED",
    "STATUS_INCOMPLETE",
]


#: The one place the versioned prefix is spelled out.
API_PREFIX = "/api/v1"

# --- frozen Claudio event names -------------------------------------------
RUN_STARTED = "run_started"
RUN_COMPLETED = "run_completed"
RUN_FAILED = "run_failed"
RUN_RESTARTING = "run_restarting"
RUN_COMPACTED = "run_compacted"
TOKEN = "token"
REASONING = "reasoning"
TOOL_CALL = "tool_call"
TOOL_RESULT = "tool_result"
HANDOFF = "handoff"
APPROVAL_REQUIRED = "approval_required"
CONTEXT_USAGE = "context_usage"
HEARTBEAT = "heartbeat"

#: Every event name the gateway knows how to parse.
CLAUDIO_EVENT_NAMES: frozenset[str] = frozenset(
    {
        RUN_STARTED,
        RUN_COMPLETED,
        RUN_FAILED,
        RUN_RESTARTING,
        RUN_COMPACTED,
        TOKEN,
        REASONING,
        TOOL_CALL,
        TOOL_RESULT,
        HANDOFF,
        APPROVAL_REQUIRED,
        CONTEXT_USAGE,
        HEARTBEAT,
    }
)

#: The only event that counts as success.
SUCCESS_EVENT = RUN_COMPLETED
#: The event that means Claudio itself reported a failure.
FAILURE_EVENT = RUN_FAILED

STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_INCOMPLETE = "incomplete"


# --- errors ----------------------------------------------------------------
class ClaudioError(RuntimeError):
    """Base class for every failure surfaced by the Claudio client."""


class ClaudioConfigError(ClaudioError):
    """The client is missing a base URL or a bearer token."""


class ClaudioHTTPError(ClaudioError):
    """Claudio answered with a non-2xx status."""

    def __init__(self, status_code: int, detail: str, *, path: str = "") -> None:
        self.status_code = int(status_code)
        self.detail = detail
        self.path = path
        super().__init__(f"Claudio returned {self.status_code} for {path}: {detail}")


class ClaudioSessionNotFoundError(ClaudioHTTPError):
    """The requested session no longer exists."""

    def __init__(self, session_id: str, detail: str = "session not found") -> None:
        super().__init__(404, detail, path=f"{API_PREFIX}/sessions/{session_id}")
        self.session_id = session_id


class ClaudioStreamError(ClaudioError):
    """The SSE stream dropped before a terminal event arrived."""

    def __init__(self, message: str, *, run_id: str | None = None, last_seq: int | None = None) -> None:
        super().__init__(message)
        self.run_id = run_id
        self.last_seq = last_seq


class ClaudioRunFailedError(ClaudioError):
    """Claudio reported ``run_failed`` on the stream."""

    def __init__(self, run_id: str | None, detail: str) -> None:
        super().__init__(f"run {run_id} failed: {detail}")
        self.run_id = run_id
        self.detail = detail


# --- SSE --------------------------------------------------------------------
@dataclass(frozen=True)
class SSEFrame:
    """One decoded ``id:`` / ``event:`` / ``data:`` frame."""

    seq: int | None
    event: str
    data: Mapping[str, Any] = field(default_factory=dict)
    raw_data: str = ""


def _coerce_seq(value: str | None) -> int | None:
    if value is None:
        return None
    text = value.strip()
    if not text:
        return None
    try:
        return int(text)
    except ValueError:
        return None


class SSEDecoder:
    """Incremental parser for the ``id:``/``event:``/``data:`` frames Claudio sends.

    Feed it one line at a time (no trailing newline); it returns a frame when a
    blank line dispatches one. Comment lines (``:``) and unknown fields are
    ignored per the SSE spec, and multiple ``data:`` lines join with ``\\n``.
    """

    def __init__(self) -> None:
        self._seq: int | None = None
        self._event: str | None = None
        self._data: list[str] = []

    def feed(self, line: str) -> SSEFrame | None:
        if line == "":
            return self._dispatch()
        if line.startswith(":"):
            return None
        field, _, value = line.partition(":")
        if value.startswith(" "):
            value = value[1:]
        if field == "id":
            self._seq = _coerce_seq(value)
        elif field == "event":
            self._event = value.strip()
        elif field == "data":
            self._data.append(value)
        return None

    def _dispatch(self) -> SSEFrame | None:
        if not self._data and self._event is None:
            return None
        raw = "\n".join(self._data)
        event = self._event or "message"
        seq = self._seq
        self._event = None
        self._data = []
        return SSEFrame(seq=seq, event=event, data=_load_json(raw), raw_data=raw)

    def flush(self) -> SSEFrame | None:
        """Dispatch a trailing frame that was never followed by a blank line."""
        return self._dispatch()


def _load_json(raw: str) -> Mapping[str, Any]:
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {"text": raw}
    if isinstance(parsed, Mapping):
        return dict(parsed)
    return {"value": parsed}


@dataclass(frozen=True)
class StreamedEvent:
    """One non-heartbeat event retained from a run's stream."""

    seq: int | None
    event: str
    data: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class RunOutcome:
    """Terminal result of driving one Claudio run to completion.

    ``status`` is ``completed`` only when Claudio emitted ``run_completed``.
    ``failed`` means Claudio (or the transport) said it went wrong, and
    ``incomplete`` means the stream ended with no terminal event at all. Neither
    is ever reported as completed.
    """

    run_id: str | None = None
    session_id: str | None = None
    status: str = STATUS_INCOMPLETE
    events: tuple[StreamedEvent, ...] = ()
    last_seq: int | None = None
    error: str | None = None
    text: str = ""
    unknown_event_names: tuple[str, ...] = ()

    @property
    def completed(self) -> bool:
        return self.status == STATUS_COMPLETED

    @property
    def ok(self) -> bool:
        return self.completed

    @property
    def failed(self) -> bool:
        return self.status != STATUS_COMPLETED

    def event_names(self) -> tuple[str, ...]:
        return tuple(e.event for e in self.events)



# --- client -----------------------------------------------------------------
class HttpClaudioClient:
    """Async HTTP client for the versioned Claudio API.

    ``base_url``/``token`` are the only configuration needed; tests inject an
    ``httpx.AsyncClient`` whose transport is an :class:`httpx.MockTransport`.
    When a :class:`~claudio_gateway.store.GatewayStore` is supplied the client
    persists the highest consumed SSE sequence per run so a reconnect resumes
    with exactly that ``last_event_id``.
    """

    def __init__(
        self,
        *,
        base_url: str = "",
        token: str = "",
        store: GatewayStore | None = None,
        client: httpx.AsyncClient | None = None,
        approval_mode: str | None = None,
        timeout: float = 30.0,
        connect_timeout: float = 10.0,
    ) -> None:
        self._store = store
        self._approval_mode = approval_mode
        self._owns_client = client is None
        self._token = (token or "").strip()
        if client is None:
            if not base_url.strip():
                raise ClaudioConfigError("base_url or an injected client is required")
            if not self._token:
                raise ClaudioConfigError("a bearer token is required")
            client = httpx.AsyncClient(
                base_url=base_url.rstrip("/"),
                timeout=httpx.Timeout(timeout, connect=connect_timeout),
            )
        self._client = client

    # -- construction helpers ------------------------------------------------
    @classmethod
    def from_settings(cls, settings: Any, *, store: GatewayStore | None = None, **kw: Any) -> "HttpClaudioClient":
        """Build from a :class:`~claudio_gateway.config.ClaudioSettings`."""
        token = getattr(settings, "token", None)
        secret = token.get_secret_value() if hasattr(token, "get_secret_value") else str(token or "")
        return cls(
            base_url=str(getattr(settings, "base_url", "") or ""),
            token=secret,
            store=store,
            timeout=float(getattr(settings, "timeout_seconds", 30.0)),
            connect_timeout=float(getattr(settings, "connect_timeout_seconds", 10.0)),
            **kw,
        )

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def __aenter__(self) -> "HttpClaudioClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # -- request plumbing ----------------------------------------------------
    @property
    def auth_header(self) -> dict[str, str]:
        """The bearer header attached to *every* request."""
        return {"Authorization": f"Bearer {self._token}"}

    def _path(self, tail: str) -> str:
        return f"{API_PREFIX}{tail}"

    def _json_headers(self) -> dict[str, str]:
        return {**self.auth_header, "accept": "application/json"}

    def _sse_headers(self) -> dict[str, str]:
        return {**self.auth_header, "accept": "text/event-stream"}

    @staticmethod
    def _detail(response: httpx.Response) -> str:
        body = (response.content or b"").decode("utf-8", "replace").strip()
        if not body:
            return response.reason_phrase or "error"
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            return body[:400]
        if isinstance(parsed, Mapping):
            for key in ("detail", "error", "message"):
                value = parsed.get(key)
                if value:
                    return str(value)[:400]
        return body[:400]

    async def _request(
        self,
        method: str,
        tail: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        allow_404: bool = False,
    ) -> httpx.Response:
        path = self._path(tail)
        response = await self._client.request(
            method,
            path,
            json=dict(json_body) if json_body is not None else None,
            params=dict(params) if params else None,
            headers=self._json_headers(),
        )
        if response.status_code == 404 and allow_404:
            return response
        if not 200 <= response.status_code < 300:
            raise ClaudioHTTPError(response.status_code, self._detail(response), path=path)
        return response

    async def _json(self, method: str, tail: str, **kw: Any) -> Any:
        response = await self._request(method, tail, **kw)
        if not response.content:
            return {}
        try:
            return response.json()
        except json.JSONDecodeError:
            return {}

    # -- sessions ------------------------------------------------------------
    async def create_session(
        self,
        conversation: ConversationKey | None = None,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> SessionRef:
        """``POST {P}/sessions`` -> a session handle."""
        payload = {"metadata": dict(metadata or {})}
        body = await self._json("POST", "/sessions", json_body=payload)
        session_id = _first_id(body)
        if not session_id:
            raise ClaudioError("Claudio did not return a session id")
        return SessionRef(session_id=session_id, conversation=conversation, metadata=_as_mapping(body))

    async def resume_session(
        self, conversation: ConversationKey | None, session_id: str
    ) -> SessionRef:
        """``GET {P}/sessions/{id}``; raises if the session is gone."""
        body = await self._json("GET", f"/sessions/{session_id}")
        return SessionRef(
            session_id=_first_id(body, default=session_id),
            conversation=conversation,
            metadata=_as_mapping(body),
        )

    async def get_session(self, session_id: str) -> Mapping[str, Any]:
        return _as_mapping(await self._json("GET", f"/sessions/{session_id}"))

    async def active_run(self, session_id: str) -> RunRef | None:
        """``GET {P}/sessions/{id}/active_run`` -> the in-flight run, if any."""
        response = await self._request(
            "GET", f"/sessions/{session_id}/active_run", allow_404=True
        )
        if response.status_code == 404:
            return None
        body = _as_mapping(_json_or_empty(response))
        run_id = _first_id(body, keys=("run_id", "id", "active_run_id"))
        if not run_id:
            return None
        return RunRef(run_id=run_id, session_id=session_id)


    # -- chat + runs ---------------------------------------------------------
    def stream_body(
        self,
        message: str,
        *,
        session_id: str | None = None,
        approval_mode: str | None = None,
        files: Sequence[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Build the ``POST {P}/chat/stream`` body (only the documented keys)."""
        body: dict[str, Any] = {"message": message}
        if session_id is not None:
            body["session_id"] = session_id
        mode = approval_mode if approval_mode is not None else self._approval_mode
        if mode is not None:
            body["approval_mode"] = mode
        if files:
            body["files"] = [dict(item) for item in files]
        return body

    async def submit_chat(
        self,
        session_id: str,
        message: InboundMessage | str,
        *,
        idempotency_key: str | None = None,
        approval_mode: str | None = None,
        files: Sequence[Mapping[str, Any]] | None = None,
    ) -> RunRef:
        """Open a chat turn and return the run it started.

        Claudio answers ``POST {P}/chat/stream`` with the run's SSE stream, so
        this reads frames until ``run_started`` (persisting each cursor), then
        closes the response. The caller continues with
        :meth:`stream_run_events` / :meth:`resume_run`, which reconnect with the
        stored ``last_event_id`` and therefore lose nothing.
        """
        text = message if isinstance(message, str) else (message.text or "")
        body = self.stream_body(
            text, session_id=session_id, approval_mode=approval_mode, files=files
        )
        outcome = await self._consume(
            "POST", "/chat/stream", json_body=body, stop_on_start=True
        )
        if outcome.status == STATUS_FAILED:
            raise ClaudioRunFailedError(outcome.run_id, outcome.error or "run failed")
        if not outcome.run_id:
            raise ClaudioStreamError(
                "Claudio opened no run (no run_started event)",
                last_seq=outcome.last_seq,
            )
        return RunRef(run_id=outcome.run_id, session_id=outcome.session_id or session_id)

    async def get_run(self, run_id: str) -> Mapping[str, Any]:
        """``GET {P}/chat/runs/{run_id}`` -> the run record."""
        return _as_mapping(await self._json("GET", f"/chat/runs/{run_id}"))

    async def cancel_run(self, run_id: str) -> None:
        """``POST {P}/chat/runs/{run_id}/cancel``."""
        await self._request("POST", f"/chat/runs/{run_id}/cancel", json_body={})

    def stream_run_events(
        self, run_id: str, *, after_cursor: str | int | None = None
    ) -> AsyncIterator[RunEvent]:
        """``GET {P}/chat/runs/{run_id}/stream`` as a :class:`RunEvent` iterator.

        Heartbeats are consumed (their sequence is persisted) but not yielded.
        A dropped stream raises :class:`ClaudioStreamError` rather than ending
        quietly, so a caller can never mistake it for a finished run.
        """
        return self._iter_events(run_id, after_cursor=after_cursor)

    async def _iter_events(
        self, run_id: str, *, after_cursor: str | int | None
    ) -> AsyncIterator[RunEvent]:
        cursor = after_cursor if after_cursor is not None else self.cursor_for(run_id)
        params = _cursor_params(cursor)
        async for frame in self._frames("GET", f"/chat/runs/{run_id}/stream", params=params):
            self._persist_cursor(run_id, frame)
            if frame.event == HEARTBEAT:
                continue
            yield RunEvent(
                run_id=run_id,
                event_type=frame.event,
                data=frame.data,
                cursor=None if frame.seq is None else str(frame.seq),
                sequence=frame.seq,
            )
            if frame.event in (SUCCESS_EVENT, FAILURE_EVENT):
                return

    async def run_chat(
        self,
        message: str,
        *,
        session_id: str | None = None,
        approval_mode: str | None = None,
        files: Sequence[Mapping[str, Any]] | None = None,
    ) -> RunOutcome:
        """Drive one chat turn end to end and return its terminal outcome."""
        body = self.stream_body(
            message, session_id=session_id, approval_mode=approval_mode, files=files
        )
        return await self._consume("POST", "/chat/stream", json_body=body)

    async def resume_run(
        self, run_id: str, *, last_event_id: str | int | None = None
    ) -> RunOutcome:
        """Reconnect to a run's stream from the persisted (or given) cursor."""
        cursor = last_event_id if last_event_id is not None else self.cursor_for(run_id)
        return await self._consume(
            "GET", f"/chat/runs/{run_id}/stream", params=_cursor_params(cursor), run_id=run_id
        )

    def cursor_for(self, run_id: str) -> str | None:
        return None if self._store is None else self._store.get_run_cursor(run_id)


    # -- stream engine -------------------------------------------------------
    async def _frames(
        self,
        method: str,
        tail: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> AsyncIterator[SSEFrame]:
        """Yield decoded SSE frames; raise on non-2xx and on a dropped stream."""
        path = self._path(tail)
        decoder = SSEDecoder()
        try:
            async with self._client.stream(
                method,
                path,
                json=dict(json_body) if json_body is not None else None,
                params=dict(params) if params else None,
                headers=self._sse_headers(),
            ) as response:
                if not 200 <= response.status_code < 300:
                    await response.aread()
                    raise ClaudioHTTPError(
                        response.status_code, self._detail(response), path=path
                    )
                async for line in response.aiter_lines():
                    frame = decoder.feed(line)
                    if frame is not None:
                        yield frame
                tail_frame = decoder.flush()
                if tail_frame is not None:
                    yield tail_frame
        except (httpx.HTTPError, httpx.StreamError) as exc:
            raise ClaudioStreamError(
                f"Claudio stream dropped ({type(exc).__name__}: {exc})",
                last_seq=None,
            ) from exc

    async def _consume(
        self,
        method: str,
        tail: str,
        *,
        json_body: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
        run_id: str | None = None,
        stop_on_start: bool = False,
    ) -> RunOutcome:
        """Read a run stream to its terminal event and classify the outcome."""
        events: list[StreamedEvent] = []
        chunks: list[str] = []
        unknown: list[str] = []
        last_seq: int | None = None
        status = STATUS_INCOMPLETE
        error: str | None = None
        resolved_run = run_id
        resolved_session: str | None = None
        try:
            async for frame in self._frames(method, tail, json_body=json_body, params=params):
                if frame.seq is not None:
                    last_seq = frame.seq
                if frame.event == RUN_STARTED:
                    resolved_run = _first_id(frame.data, keys=("run_id", "id"), default=resolved_run)
                    resolved_session = _first_id(
                        frame.data, keys=("session_id",), default=resolved_session
                    )
                if resolved_run and frame.seq is not None:
                    self._persist_cursor(resolved_run, frame)
                if frame.event == HEARTBEAT:
                    continue
                if frame.event not in CLAUDIO_EVENT_NAMES:
                    unknown.append(frame.event)
                    continue
                events.append(StreamedEvent(seq=frame.seq, event=frame.event, data=frame.data))
                if frame.event == TOKEN:
                    delta = frame.data.get("text") or frame.data.get("delta") or ""
                    if isinstance(delta, str):
                        chunks.append(delta)
                if frame.event == SUCCESS_EVENT:
                    status = STATUS_COMPLETED
                    break
                if frame.event == FAILURE_EVENT:
                    status = STATUS_FAILED
                    error = _failure_detail(frame.data)
                    break
                if stop_on_start and frame.event == RUN_STARTED:
                    break
        except ClaudioHTTPError as exc:
            status, error = STATUS_FAILED, str(exc)
        except ClaudioStreamError as exc:
            status, error = STATUS_INCOMPLETE, str(exc)
        return RunOutcome(
            run_id=resolved_run,
            session_id=resolved_session,
            status=status,
            events=tuple(events),
            last_seq=last_seq,
            error=error,
            text="".join(chunks),
            unknown_event_names=tuple(dict.fromkeys(unknown)),
        )

    def _persist_cursor(self, run_id: str | None, frame: SSEFrame) -> None:
        if self._store is None or run_id is None or frame.seq is None:
            return
        self._store.set_run_cursor(run_id, frame.seq)

    # -- approvals -----------------------------------------------------------
    async def list_pending_approvals(
        self, *, session_id: str | None = None
    ) -> tuple[ApprovalRequest, ...]:
        """``GET {P}/approvals/pending``."""
        params = {"session_id": session_id} if session_id else None
        body = await self._json("GET", "/approvals/pending", params=params)
        items = body
        if isinstance(body, Mapping):
            items = body.get("approvals") or body.get("items") or []
        return tuple(_approval(item) for item in items if isinstance(item, Mapping))

    async def submit_approval_decision(
        self,
        approval_id: str,
        decision: ApprovalDecision | str,
        *,
        decided_by: str | None = None,
        reason: str | None = None,
    ) -> Mapping[str, Any]:
        """``POST {P}/approvals/{id}`` with ``{decision, reason?}``."""
        value = decision.value if isinstance(decision, ApprovalDecision) else str(decision)
        if value not in (ApprovalDecision.APPROVE.value, ApprovalDecision.DENY.value):
            raise ClaudioError(f"unknown approval decision {value!r}")
        body: dict[str, Any] = {"decision": value}
        if reason is not None:
            body["reason"] = reason
        if decided_by is not None:
            body["decided_by"] = decided_by
        return _as_mapping(await self._json("POST", f"/approvals/{approval_id}", json_body=body))


# --- small payload helpers ---------------------------------------------------
def _as_mapping(value: Any) -> Mapping[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _json_or_empty(response: httpx.Response) -> Any:
    if not response.content:
        return {}
    try:
        return response.json()
    except json.JSONDecodeError:
        return {}


def _first_id(
    body: Any,
    *,
    keys: Sequence[str] = ("session_id", "run_id", "id"),
    default: str | None = None,
) -> str | None:
    if isinstance(body, Mapping):
        for key in keys:
            value = body.get(key)
            if isinstance(value, (str, int)) and str(value).strip():
                return str(value)
        # Some Claudio endpoints wrap the resource: POST /sessions answers
        # with {"session": {...}} rather than a flat id field.
        for wrapper in ("session", "run"):
            inner = body.get(wrapper)
            if isinstance(inner, Mapping):
                nested = _first_id(inner, keys=keys)
                if nested:
                    return nested
    return default


def _cursor_params(cursor: str | int | None) -> dict[str, Any] | None:
    if cursor is None or str(cursor).strip() == "":
        return None
    return {"last_event_id": int(str(cursor))}


def _failure_detail(data: Mapping[str, Any]) -> str:
    for key in ("error", "detail", "message", "reason"):
        value = data.get(key)
        if value:
            return str(value)
    return "run_failed"


def _approval(item: Mapping[str, Any]) -> ApprovalRequest:
    return ApprovalRequest(
        approval_id=str(item.get("approval_id") or item.get("id") or ""),
        run_id=item.get("run_id"),
        session_id=item.get("session_id"),
        tool_name=item.get("tool_name") or item.get("tool"),
        arguments=_as_mapping(item.get("arguments") or item.get("args") or {}),
        metadata=dict(item),
    )
