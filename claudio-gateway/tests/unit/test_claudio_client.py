"""Tests for the Claudio HTTP client, driven entirely by ``httpx.MockTransport``.

No network, no live token: the transport is a fake that records every request so
the tests can pin the exact path, JSON body and bearer header the client sends.

The API prefix is assembled from parts on purpose: one of these tests asserts
that no module other than ``claudio_client.py`` contains that literal, and the
test files must satisfy the same rule.
"""

from __future__ import annotations

import json
import pathlib
import unittest
from typing import Any, Mapping

import httpx

from claudio_gateway.claudio_client import (
    API_PREFIX,
    CLAUDIO_EVENT_NAMES,
    STATUS_COMPLETED,
    STATUS_FAILED,
    STATUS_INCOMPLETE,
    ClaudioHTTPError,
    ClaudioRunFailedError,
    HttpClaudioClient,
    SSEDecoder,
    SSEFrame,
)
from claudio_gateway.contracts import ApprovalDecision, ConversationKey
from claudio_gateway.store import GatewayStore

API = "/api" + "/v1"
TOKEN = "sekret-token"


def sse_bytes(frames: list[tuple[int | None, str, Mapping[str, Any]]]) -> bytes:
    """Render ``(seq, event, data)`` triples as SSE wire bytes."""
    out = []
    for seq, event, data in frames:
        if seq is not None:
            out.append(f"id: {seq}\n")
        out.append(f"event: {event}\n")
        out.append(f"data: {json.dumps(data)}\n")
        out.append("\n")
    return "".join(out).encode("utf-8")


class ChunkStream(httpx.AsyncByteStream):
    """An SSE body that can die in the middle of the stream."""

    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self._chunks:
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk

    async def aclose(self) -> None:
        self.closed = True


class Recorded:
    def __init__(self, request: httpx.Request) -> None:
        self.method = request.method
        self.path = request.url.path
        self.query = dict(request.url.params)
        self.headers = dict(request.headers)
        self.body = json.loads(request.content.decode()) if request.content else None


class FakeTransport:
    """Builds a MockTransport from a route table and records every request."""

    def __init__(self, routes: dict[tuple[str, str], Any]) -> None:
        self.requests: list[Recorded] = []
        self._routes = routes

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(Recorded(request))
        # Every single request must authenticate.
        if request.headers.get("authorization") != f"Bearer {TOKEN}":
            raise AssertionError(
                f"missing bearer header on {request.method} {request.url.path}: "
                f"{request.headers.get('authorization')!r}"
            )
        key = (request.method, request.url.path)
        if key not in self._routes:
            raise AssertionError(f"unexpected request {key[0]} {key[1]}")
        responder = self._routes[key]
        if callable(responder):
            return responder(request)
        return responder

    def request_for(self, method: str, path: str) -> Recorded:
        for record in self.requests:
            if record.method == method and record.path == path:
                return record
        raise AssertionError(f"no recorded {method} {path}; saw {[(r.method, r.path) for r in self.requests]}")

    @property
    def last(self) -> Recorded:
        return self.requests[-1]


def make_client(routes: dict[tuple[str, str], Any], *, store: GatewayStore | None = None):
    transport = FakeTransport(routes)
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(transport.handler), base_url="http://claudio.test"
    )
    return (
        HttpClaudioClient(base_url="http://claudio.test", token=TOKEN, store=store, client=client),
        transport,
    )


def json_response(payload: Any, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload)


def sse_response(frames: list[Any], *, status: int = 200) -> httpx.Response:
    return httpx.Response(
        status,
        content=sse_bytes(frames),
        headers={"content-type": "text/event-stream"},
    )


class EndpointContractTests(unittest.IsolatedAsyncioTestCase):
    """Paths, bodies and the bearer header on every request."""

    async def test_prefix_is_the_versioned_api(self) -> None:
        self.assertEqual(API_PREFIX, API)

    async def test_create_session_path_and_body(self) -> None:
        api, transport = make_client({("POST", API + "/sessions"): json_response({"session_id": "s-1"})})
        ref = await api.create_session(ConversationKey("telegram", "bot", "42"), metadata={"k": "v"})
        self.assertEqual(ref.session_id, "s-1")
        record = transport.last
        self.assertEqual(record.path, API + "/sessions")
        self.assertEqual(record.body, {"metadata": {"k": "v"}})
        self.assertEqual(record.headers["authorization"], f"Bearer {TOKEN}")
        await api.aclose()

    async def test_create_session_unwraps_nested_session_body(self) -> None:
        # The real backend answers POST /sessions with {"session": {...}}.
        api, _ = make_client({
            ("POST", API + "/sessions"): json_response(
                {"session": {"id": "s-nested"}, "profile_key": "default"})
        })
        ref = await api.create_session(ConversationKey("telegram", "bot", "42"))
        self.assertEqual(ref.session_id, "s-nested")
        await api.aclose()

    async def test_resume_session_path(self) -> None:
        api, transport = make_client({("GET", API + "/sessions/s-9"): json_response({"session_id": "s-9"})})
        ref = await api.resume_session(None, "s-9")
        self.assertEqual(ref.session_id, "s-9")
        self.assertEqual(transport.last.path, API + "/sessions/s-9")
        await api.aclose()

    async def test_resume_session_missing_raises(self) -> None:
        api, _ = make_client({("GET", API + "/sessions/gone"): json_response({"detail": "nope"}, 404)})
        with self.assertRaises(ClaudioHTTPError) as ctx:
            await api.resume_session(None, "gone")
        self.assertEqual(ctx.exception.status_code, 404)
        await api.aclose()

    async def test_active_run_path_and_absent(self) -> None:
        api, transport = make_client(
            {("GET", API + "/sessions/s-1/active_run"): json_response({"run_id": "r-7"})}
        )
        run = await api.active_run("s-1")
        self.assertEqual(run.run_id, "r-7")
        self.assertEqual(transport.last.path, API + "/sessions/s-1/active_run")
        await api.aclose()

        api2, _ = make_client({("GET", API + "/sessions/s-2/active_run"): json_response({"detail": "none"}, 404)})
        self.assertIsNone(await api2.active_run("s-2"))
        await api2.aclose()

    async def test_get_run_and_cancel_paths(self) -> None:
        api, transport = make_client(
            {
                ("GET", API + "/chat/runs/r-1"): json_response({"run_id": "r-1", "status": "running"}),
                ("POST", API + "/chat/runs/r-1/cancel"): json_response({"cancelled": True}),
            }
        )
        self.assertEqual((await api.get_run("r-1"))["status"], "running")
        await api.cancel_run("r-1")
        self.assertEqual(transport.requests[0].path, API + "/chat/runs/r-1")
        self.assertEqual(transport.requests[1].path, API + "/chat/runs/r-1/cancel")
        await api.aclose()

    async def test_approvals_pending_path_and_filter(self) -> None:
        api, transport = make_client(
            {
                ("GET", API + "/approvals/pending"): json_response(
                    {"approvals": [{"approval_id": "a-1", "tool_name": "shell", "run_id": "r-1"}]}
                )
            }
        )
        items = await api.list_pending_approvals(session_id="s-1")
        self.assertEqual(items[0].approval_id, "a-1")
        self.assertEqual(items[0].tool_name, "shell")
        record = transport.last
        self.assertEqual(record.path, API + "/approvals/pending")
        self.assertEqual(record.query, {"session_id": "s-1"})
        await api.aclose()

    async def test_approval_resolve_body_carries_decision(self) -> None:
        api, transport = make_client(
            {("POST", API + "/approvals/a-1"): json_response({"ok": True})}
        )
        await api.submit_approval_decision("a-1", ApprovalDecision.APPROVE)
        self.assertEqual(transport.last.path, API + "/approvals/a-1")
        self.assertEqual(transport.last.body, {"decision": "approve"})

        await api.submit_approval_decision("a-1", "deny", reason="not today")
        self.assertEqual(transport.last.body, {"decision": "deny", "reason": "not today"})
        await api.aclose()

    async def test_chat_stream_body_has_exactly_the_documented_keys(self) -> None:
        route = {("POST", API + "/chat/stream"): sse_response([(1, "run_started", {"run_id": "r-1", "session_id": "s-1"})])}
        api, transport = make_client(route)
        await api.run_chat(
            "hello",
            session_id="s-1",
            approval_mode="explicit",
            files=[{"name": "a.txt", "uri": "file://a.txt"}],
        )
        record = transport.last
        self.assertEqual(record.path, API + "/chat/stream")
        self.assertEqual(
            record.body,
            {
                "message": "hello",
                "session_id": "s-1",
                "approval_mode": "explicit",
                "files": [{"name": "a.txt", "uri": "file://a.txt"}],
            },
        )
        await api.aclose()

    async def test_optional_keys_are_omitted_when_unset(self) -> None:
        route = {("POST", API + "/chat/stream"): sse_response([(1, "run_started", {"run_id": "r-1"})])}
        api, transport = make_client(route)
        await api.run_chat("hi")
        self.assertEqual(transport.last.body, {"message": "hi"})
        await api.aclose()


RUN_FIXTURE: list[tuple[int | None, str, Mapping[str, Any]]] = [
    (1, "run_started", {"run_id": "r-1", "session_id": "s-1"}),
    (2, "heartbeat", {}),
    (3, "token", {"text": "Hel"}),
    (4, "reasoning", {"text": "thinking"}),
    (5, "tool_call", {"name": "shell"}),
    (6, "heartbeat", {}),
    (7, "tool_result", {"ok": True}),
    (8, "context_usage", {"used": 10}),
    (9, "token", {"text": "lo"}),
    (10, "run_completed", {}),
]


class SSEParsingTests(unittest.IsolatedAsyncioTestCase):
    """Ordered (seq, event, data) tuples, heartbeats skipped, cursor persisted."""

    async def test_decoder_yields_frames_on_blank_line(self) -> None:
        decoder = SSEDecoder()
        self.assertIsNone(decoder.feed("id: 4"))
        self.assertIsNone(decoder.feed("event: token"))
        self.assertIsNone(decoder.feed("data: {\"text\": \"hi\"}"))
        frame = decoder.feed("")
        self.assertIsInstance(frame, SSEFrame)
        self.assertEqual((frame.seq, frame.event, frame.data), (4, "token", {"text": "hi"}))
        self.assertIsNone(decoder.feed(": keep-alive"))

    async def test_multiline_data_joins_and_bad_json_is_kept_as_text(self) -> None:
        decoder = SSEDecoder()
        for line in ("event: token", "data: {\"a\":", "data: 1}", ""):
            frame = decoder.feed(line)
        self.assertEqual(frame.data, {"a": 1})
        decoder = SSEDecoder()
        for line in ("event: token", "data: not json", ""):
            frame = decoder.feed(line)
        self.assertEqual(frame.data, {"text": "not json"})

    async def test_stream_yields_ordered_tuples_and_skips_heartbeats(self) -> None:
        api, transport = make_client({("POST", API + "/chat/stream"): sse_response(RUN_FIXTURE)})
        outcome = await api.run_chat("hi", session_id="s-1")
        self.assertEqual(
            [(e.seq, e.event) for e in outcome.events],
            [
                (1, "run_started"),
                (3, "token"),
                (4, "reasoning"),
                (5, "tool_call"),
                (7, "tool_result"),
                (8, "context_usage"),
                (9, "token"),
                (10, "run_completed"),
            ],
        )
        self.assertNotIn("heartbeat", outcome.event_names())
        self.assertEqual(outcome.text, "Hello")
        self.assertTrue(outcome.completed)
        self.assertEqual(outcome.status, STATUS_COMPLETED)
        self.assertEqual(transport.last.path, API + "/chat/stream")
        await api.aclose()

    async def test_non_terminal_frozen_events_do_not_end_the_run(self) -> None:
        api, _ = make_client(
            {
                ("POST", API + "/chat/stream"): sse_response(
                    [
                        (1, "run_started", {"run_id": "r-n"}),
                        (2, "run_restarting", {"reason": "model swap"}),
                        (3, "run_compacted", {"freed": 5}),
                        (4, "handoff", {"to": "worker"}),
                        (5, "approval_required", {"approval_id": "a-9"}),
                        (6, "tool_call", {"name": "write"}),
                        (7, "tool_result", {"ok": True}),
                        (8, "run_completed", {}),
                    ]
                )
            }
        )
        outcome = await api.run_chat("go")
        self.assertTrue(outcome.completed)
        self.assertEqual(
            outcome.event_names(),
            (
                "run_started",
                "run_restarting",
                "run_compacted",
                "handoff",
                "approval_required",
                "tool_call",
                "tool_result",
                "run_completed",
            ),
        )
        self.assertEqual(outcome.last_seq, 8)
        await api.aclose()

    async def test_every_fixture_event_name_is_frozen(self) -> None:
        self.assertEqual(
            CLAUDIO_EVENT_NAMES,
            frozenset(
                {
                    "run_started",
                    "run_completed",
                    "run_failed",
                    "run_restarting",
                    "run_compacted",
                    "token",
                    "reasoning",
                    "tool_call",
                    "tool_result",
                    "handoff",
                    "approval_required",
                    "context_usage",
                    "heartbeat",
                }
            ),
        )

    async def test_highest_seq_persisted_and_reconnect_uses_exact_cursor(self) -> None:
        with GatewayStore(self_path()) as store:
            dropped = [
                (1, "run_started", {"run_id": "r-9", "session_id": "s-9"}),
                (2, "token", {"text": "a"}),
                (3, "heartbeat", {}),
                (4, "token", {"text": "b"}),
            ]
            api, transport = make_client(
                {("POST", API + "/chat/stream"): sse_response(dropped)}, store=store
            )
            outcome = await api.run_chat("hi", session_id="s-9")
            self.assertEqual(outcome.last_seq, 4)
            self.assertEqual(store.get_run_cursor("r-9"), "4")
            await api.aclose()

            resumed = [(5, "run_completed", {})]
            api2, transport2 = make_client(
                {("GET", API + "/chat/runs/r-9/stream"): sse_response(resumed)}, store=store
            )
            second = await api2.resume_run("r-9")
            self.assertTrue(second.completed)
            record = transport2.last
            self.assertEqual(record.path, API + "/chat/runs/r-9/stream")
            self.assertEqual(record.query, {"last_event_id": "4"})
            self.assertEqual(store.get_run_cursor("r-9"), "5")
            await api2.aclose()

    async def test_stream_run_events_iterates_and_persists(self) -> None:
        with GatewayStore(self_path()) as store:
            api, transport = make_client(
                {
                    ("GET", API + "/chat/runs/r-3/stream"): sse_response(
                        [
                            (1, "token", {"text": "x"}),
                            (2, "heartbeat", {}),
                            (3, "run_completed", {}),
                        ]
                    )
                },
                store=store,
            )
            seen = []
            async for event in api.stream_run_events("r-3"):
                seen.append((event.sequence, event.event_type))
            self.assertEqual(seen, [(1, "token"), (3, "run_completed")])
            self.assertEqual(store.get_run_cursor("r-3"), "3")
            self.assertEqual(transport.last.query, {})
            await api.aclose()

    async def test_explicit_after_cursor_is_sent_as_last_event_id(self) -> None:
        api, transport = make_client(
            {("GET", API + "/chat/runs/r-4/stream"): sse_response([(8, "run_completed", {})])}
        )
        events = [e async for e in api.stream_run_events("r-4", after_cursor=7)]
        self.assertEqual(len(events), 1)
        self.assertEqual(transport.last.query, {"last_event_id": "7"})
        await api.aclose()


def self_path(name: str = "test.db") -> pathlib.Path:
    import tempfile

    directory = tempfile.mkdtemp(prefix="gw-test-")
    return pathlib.Path(directory) / name


class FailureSemanticsTests(unittest.IsolatedAsyncioTestCase):
    """Only ``run_completed`` is success; everything else is an explicit failure."""

    async def test_run_completed_is_success(self) -> None:
        api, _ = make_client(
            {
                ("POST", API + "/chat/stream"): sse_response(
                    [(1, "run_started", {"run_id": "r-1"}), (2, "run_completed", {})]
                )
            }
        )
        outcome = await api.run_chat("hi")
        self.assertTrue(outcome.completed)
        self.assertFalse(outcome.failed)
        self.assertEqual(outcome.status, STATUS_COMPLETED)
        self.assertIsNone(outcome.error)
        await api.aclose()

    async def test_run_failed_is_a_failure_and_never_completed(self) -> None:
        api, _ = make_client(
            {
                ("POST", API + "/chat/stream"): sse_response(
                    [
                        (1, "run_started", {"run_id": "r-2"}),
                        (2, "token", {"text": "partial"}),
                        (3, "run_failed", {"error": "tool exploded"}),
                    ]
                )
            }
        )
        outcome = await api.run_chat("hi")
        self.assertFalse(outcome.completed)
        self.assertTrue(outcome.failed)
        self.assertEqual(outcome.status, STATUS_FAILED)
        self.assertEqual(outcome.run_id, "r-2")
        self.assertIn("tool exploded", outcome.error or "")
        self.assertNotIn(STATUS_COMPLETED, outcome.status)
        await api.aclose()

    async def test_run_failed_on_resume_is_also_a_failure(self) -> None:
        api, _ = make_client(
            {("GET", API + "/chat/runs/r-2/stream"): sse_response([(5, "run_failed", {"detail": "boom"})])}
        )
        outcome = await api.resume_run("r-2", last_event_id=4)
        self.assertFalse(outcome.completed)
        self.assertEqual(outcome.status, STATUS_FAILED)
        await api.aclose()

    async def test_http_500_is_a_failure_and_never_completed(self) -> None:
        api, transport = make_client(
            {("POST", API + "/chat/stream"): httpx.Response(500, json={"detail": "kaboom"})}
        )
        outcome = await api.run_chat("hi")
        self.assertFalse(outcome.completed)
        self.assertEqual(outcome.status, STATUS_FAILED)
        self.assertIn("500", outcome.error or "")
        self.assertEqual(transport.last.path, API + "/chat/stream")
        await api.aclose()

    async def test_mid_stream_disconnect_is_a_failure_and_never_completed(self) -> None:
        stream = ChunkStream(
            [
                sse_bytes([(1, "run_started", {"run_id": "r-5"}), (2, "token", {"text": "par"})]),
                httpx.ReadError("connection dropped"),
            ]
        )
        api, _ = make_client(
            {
                ("POST", API + "/chat/stream"): httpx.Response(
                    200, stream=stream, headers={"content-type": "text/event-stream"}
                )
            }
        )
        outcome = await api.run_chat("hi")
        self.assertFalse(outcome.completed)
        self.assertNotEqual(outcome.status, STATUS_COMPLETED)
        self.assertEqual(outcome.status, STATUS_INCOMPLETE)
        self.assertIsNotNone(outcome.error)
        await api.aclose()

    async def test_stream_that_ends_without_terminal_event_is_not_completed(self) -> None:
        api, _ = make_client(
            {
                ("POST", API + "/chat/stream"): sse_response(
                    [(1, "run_started", {"run_id": "r-6"}), (2, "token", {"text": "half"})]
                )
            }
        )
        outcome = await api.run_chat("hi")
        self.assertFalse(outcome.completed)
        self.assertEqual(outcome.status, STATUS_INCOMPLETE)
        await api.aclose()

    async def test_non_2xx_on_resume_is_a_failure(self) -> None:
        api, _ = make_client(
            {("GET", API + "/chat/runs/r-7/stream"): httpx.Response(503, text="unavailable")}
        )
        outcome = await api.resume_run("r-7", last_event_id=1)
        self.assertFalse(outcome.completed)
        self.assertEqual(outcome.status, STATUS_FAILED)
        await api.aclose()

    async def test_submit_chat_retains_ids_and_raises_on_failure(self) -> None:
        api, _ = make_client(
            {
                ("POST", API + "/chat/stream"): sse_response(
                    [(1, "run_started", {"run_id": "r-8", "session_id": "s-8"}), (2, "token", {"text": "x"})]
                )
            }
        )
        ref = await api.submit_chat("s-8", "hello")
        self.assertEqual(ref.run_id, "r-8")
        self.assertEqual(ref.session_id, "s-8")
        await api.aclose()

        api2, _ = make_client(
            {("POST", API + "/chat/stream"): sse_response([(1, "run_failed", {"error": "no"})])}
        )
        with self.assertRaises(ClaudioRunFailedError):
            await api2.submit_chat("s-1", "hello")
        await api2.aclose()


class ModuleBoundaryTests(unittest.TestCase):
    """``claudio_client.py`` is the only module that knows the API prefix."""

    def test_only_claudio_client_contains_the_api_prefix(self) -> None:
        root = pathlib.Path(__file__).resolve().parents[2]
        needle = API
        offenders: list[str] = []
        for path in sorted(root.rglob("*.py")):
            if ".git" in path.parts:
                continue
            if path.name == "claudio_client.py":
                continue
            if needle in path.read_text(encoding="utf-8"):
                offenders.append(str(path.relative_to(root)))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
