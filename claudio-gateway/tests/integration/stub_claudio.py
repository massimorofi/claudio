"""A hermetic stub of the Claudio API: a real HTTP server bound to localhost.

The integration tests exercise the *real* :class:`HttpClaudioClient` (and
therefore the real SSE parsing, cursor handling and retry behaviour) against
this stub, so nothing here mocks a Python object: the gateway speaks HTTP to a
socket exactly as it would to Claudio.

Wire contract implemented (under the client's versioned API prefix):

``POST /sessions``                       -> ``{"session_id": ...}``
``GET  /sessions/{id}``                  -> the session record
``GET  /sessions/{id}/active_run``       -> ``{"run_id": ...}`` or 404
``POST /chat/stream``                    -> SSE, ``run_started`` then close
``GET  /chat/runs/{id}/stream``          -> SSE, honouring ``last_event_id``

``stream_limit`` caps how many events one stream request may serve. Setting it
below the number of pending events makes the stream end without a terminal
event, which is how the tests simulate the gateway dying mid-run.
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit

# Imported rather than restated: only ``claudio_client`` may spell the API prefix.
from claudio_gateway.claudio_client import API_PREFIX


def frame(event: str, payload: Mapping[str, Any], cursor: int) -> str:
    """One SSE frame in the shape the Claudio client parses."""
    return (
        f"id: {cursor}\n"
        f"event: {event}\n"
        f"data: {json.dumps(dict(payload))}\n\n"
    )


class StubClaudio:
    """Scripted Claudio API. Mutate the public attributes between phases."""

    def __init__(
        self,
        *,
        session_id: str = "sess-gateway-1",
        run_id: str = "run-gateway-1",
        events: list[tuple[str, dict[str, Any]]] | None = None,
    ) -> None:
        self.session_id = session_id
        self.run_id = run_id
        #: ``(event_name, data)`` pairs, each assigned a 1-based integer cursor.
        self.events: list[tuple[str, dict[str, Any]]] = list(
            events
            if events is not None
            else [
                ("message", {"text": "progress one"}),
                ("message", {"text": "progress two"}),
                ("run_completed", {"text": "final answer"}),
            ]
        )
        #: How many events a single stream request may serve (None = all).
        self.stream_limit: int | None = None
        self.has_active_run = True
        self.sessions_created = 0
        self.submitted_bodies: list[dict[str, Any]] = []
        self.stream_requests: list[dict[str, Any]] = []
        self.session_reads: list[str] = []
        self.paths_seen: list[tuple[str, str]] = []
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.base_url = ""

    # -- lifecycle ----------------------------------------------------------
    def start(self) -> str:
        stub = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt: str, *args: Any) -> None:
                pass

            # -- helpers
            def _sse_headers(self) -> None:
                self.send_response(200)
                self.send_header("content-type", "text/event-stream")
                self.send_header("cache-control", "no-store")
                self.send_header("transfer-encoding", "chunked")
                self.end_headers()

            def _write_frame(self, text: str) -> None:
                body = text.encode("utf-8")
                self.wfile.write(b"%X\r\n" % len(body))
                self.wfile.write(body + b"\r\n")
                self.wfile.flush()

            def _end_chunks(self) -> None:
                """Terminate the chunked body, then drop the connection."""
                try:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except OSError:
                    pass
                self.close_connection = True

            def _json(self, payload: Mapping[str, Any], status: int = 200) -> None:
                body = json.dumps(dict(payload)).encode("utf-8")
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _read_body(self) -> dict[str, Any]:
                length = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(length) if length else b""
                if not raw:
                    return {}
                try:
                    return json.loads(raw.decode("utf-8"))
                except json.JSONDecodeError:
                    return {"raw": raw.decode("utf-8", "replace")}

            # -- routing
            def do_GET(self) -> None:  # noqa: N802
                stub.paths_seen.append(("GET", self.path))
                parts = urlsplit(self.path)
                path = parts.path
                query = parse_qs(parts.query)
                if path.startswith(API_PREFIX + "/chat/runs/"):
                    run_id = path.rsplit("/", 2)[-2]
                    self._handle_stream(run_id, query)
                elif path.startswith(API_PREFIX + "/sessions/"):
                    tail = path[len(API_PREFIX + "/sessions/") :]
                    if tail.endswith("/active_run"):
                        session_id = tail[: -len("/active_run")]
                        stub.session_reads.append(session_id)
                        if stub.has_active_run:
                            self._json({"run_id": stub.run_id, "session_id": session_id})
                        else:
                            self._json({"detail": "no active run"}, 404)
                    else:
                        stub.session_reads.append(tail)
                        self._json(
                            {
                                "session_id": tail,
                                "id": tail,
                                "source": "gateway-integration-stub",
                                "messages": [],
                            }
                        )
                else:
                    self._json({"detail": "not found", "path": path}, 404)

            def do_POST(self) -> None:  # noqa: N802
                stub.paths_seen.append(("POST", self.path))
                path = urlsplit(self.path).path
                body = self._read_body()
                if path == API_PREFIX + "/sessions":
                    stub.sessions_created += 1
                    self._json({"session_id": stub.session_id})
                elif path == API_PREFIX + "/chat/stream":
                    stub.submitted_bodies.append(body)
                    self._sse_headers()
                    self._write_frame(
                        frame(
                            "run_started",
                            {
                                "run_id": stub.run_id,
                                "session_id": body.get("session_id", stub.session_id),
                            },
                            1,
                        )
                    )
                    self._end_chunks()
                else:
                    self._json({"detail": "not found", "path": path}, 404)

            def _handle_stream(self, run_id: str, query: Mapping[str, list[str]]) -> None:
                raw_after = (query.get("last_event_id") or ["0"])[0]
                try:
                    after = int(raw_after)
                except ValueError:
                    after = 0
                stub.stream_requests.append({"run_id": run_id, "last_event_id": after})
                self._sse_headers()
                served = 0
                for index, (event_name, data) in enumerate(stub.events, start=1):
                    if index <= after:
                        continue
                    if stub.stream_limit is not None and served >= stub.stream_limit:
                        break
                    self._write_frame(frame(event_name, data, index))
                    served += 1
                self._end_chunks()

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        # The client adds the versioned API prefix itself, so hand out the origin.
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self.base_url

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def __enter__(self) -> "StubClaudio":
        self.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # -- assertions helpers -------------------------------------------------
    @property
    def submit_count(self) -> int:
        return len(self.submitted_bodies)

    def cursors_requested(self) -> list[int]:
        return [entry["last_event_id"] for entry in self.stream_requests]
