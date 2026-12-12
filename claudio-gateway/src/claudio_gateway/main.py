"""Runnable service for the Claudio gateway.

``python -m claudio_gateway --config gateway.toml`` starts the service:

* adapters are built **by platform name** from the validated configuration
  (see :func:`register_adapter_factory` / :func:`build_adapters`),
* each adapter is started and its inbound stream is consumed,
* inbound events are routed to Claudio and the resulting run's SSE stream is
  consumed, persisting a resume cursor per run,
* the durable delivery worker drains the outbox to the platform,
* ``SIGINT``/``SIGTERM`` trigger a graceful shutdown: stop accepting events,
  drain and persist receipts and outbox state, then close the platform and API
  streams.

``python -m claudio_gateway.main --healthcheck --config gateway.toml`` runs the
probes in :mod:`claudio_gateway.health` once, prints a JSON report and exits 0
only when the config validates, the gateway store is reachable and the
configured Claudio base URL is reachable.

A small status server can be enabled with ``--status-port`` and serves
``/health`` (process is up) and ``/ready`` (last computed readiness report).
"""
from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
import os
import signal
import sys
import threading
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence

from .claudio_client import HttpClaudioClient
from .config import AdapterSettings, ConfigError, Settings, load_config, redact_secrets
from .contracts import (
    ConversationKey,
    DeliveryResult,
    InboundMessage,
    OutboundMessage,
    PlatformAdapter,
)
from .delivery import OutboxWorker
from .health import (
    HealthReport,
    check_claudio_api,
    check_config,
    check_store,
    healthcheck_for_path,
    run_healthcheck,
)
from .router import MessageRouter
from .store import GatewayStore

__all__ = [
    "AdapterFactory",
    "GatewayService",
    "UnknownAdapterError",
    "adapter_factory",
    "build_adapters",
    "healthcheck",
    "known_adapters",
    "main",
    "register_adapter_factory",
    "unregister_adapter_factory",
]

LOGGER_NAME = "claudio_gateway"
log = logging.getLogger(LOGGER_NAME)
service_log = logging.getLogger(f"{LOGGER_NAME}.service")
worker_log = logging.getLogger(f"{LOGGER_NAME}.delivery")
stream_log = logging.getLogger(f"{LOGGER_NAME}.stream")

#: Loggers a secret must never appear in.
GATEWAY_LOGGERS: tuple[str, ...] = (
    LOGGER_NAME,
    f"{LOGGER_NAME}.service",
    f"{LOGGER_NAME}.delivery",
    f"{LOGGER_NAME}.stream",
    f"{LOGGER_NAME}.router",
    f"{LOGGER_NAME}.client",
    f"{LOGGER_NAME}.adapter",
)


class UnknownAdapterError(ConfigError):
    """No adapter factory is registered for a configured platform name."""


AdapterFactory = Callable[[AdapterSettings, "GatewayService"], PlatformAdapter]

_ADAPTER_FACTORIES: dict[str, AdapterFactory] = {}


def register_adapter_factory(
    platform: str, factory: AdapterFactory, *, replace: bool = False
) -> None:
    """Register ``factory`` under a platform name from validated config.

    ``platform`` is matched against ``[[adapters]].name``. Third-party adapters
    call this at import time; the service then builds one instance per enabled
    adapter entry (one per bot account).
    """
    name = str(platform).strip().lower()
    if not name:
        raise ValueError("platform name must not be empty")
    if name in _ADAPTER_FACTORIES and not replace:
        raise ValueError(f"adapter factory {name!r} is already registered")
    _ADAPTER_FACTORIES[name] = factory


def unregister_adapter_factory(platform: str) -> None:
    """Remove a previously registered factory (used by tests)."""
    _ADAPTER_FACTORIES.pop(str(platform).strip().lower(), None)


def known_adapters() -> tuple[str, ...]:
    """Platform names that can be built from config."""
    return tuple(sorted(_ADAPTER_FACTORIES))


def adapter_factory(platform: str) -> AdapterFactory:
    name = str(platform).strip().lower()
    try:
        return _ADAPTER_FACTORIES[name]
    except KeyError:
        raise UnknownAdapterError(
            f"no adapter registered for platform {name!r}; "
            f"known platforms: {', '.join(known_adapters()) or '(none)'}",
            path=f"adapters.name={name}",
        ) from None


def _settings_from_mapping(cls: type, values: Mapping[str, Any]):
    """Build a dataclass from ``values``, keeping only fields it declares."""
    if not dataclasses.is_dataclass(cls):
        return cls(**dict(values))
    allowed = {f.name for f in dataclasses.fields(cls) if f.init}
    return cls(**{key: value for key, value in values.items() if key in allowed})


def _build_telegram_adapter(cfg: AdapterSettings, service: "GatewayService") -> PlatformAdapter:
    """Build the Telegram adapter for one configured bot account.

    Imported lazily so running the gateway (or its tests) without ``httpx``
    installed never touches a network stack.
    """
    from .adapters.telegram import TelegramAdapter
    from .adapters.telegram.adapter import TelegramAdapterSettings
    from .adapters.telegram.transport import HttpxTelegramTransport

    token = "" if cfg.token is None else cfg.token.get_secret_value()
    if not token:
        raise ConfigError(
            f"adapter {cfg.name}:{cfg.account} needs a bot token",
            path=f"adapters.token[{cfg.account}]",
        )
    options = dict(cfg.options or {})
    settings = _settings_from_mapping(TelegramAdapterSettings, {"account": cfg.account, **options})
    transport = HttpxTelegramTransport(token, **_transport_kwargs(options))
    return TelegramAdapter(
        transport=transport,
        router=service.router,
        settings=settings,
        account=cfg.account,
    )


def _transport_kwargs(options: Mapping[str, Any]) -> dict[str, Any]:
    allowed = {"base_url", "timeout", "max_retries"}
    return {key: value for key, value in options.items() if key in allowed}


register_adapter_factory("telegram", _build_telegram_adapter, replace=True)


def build_adapters(settings: Settings, service: "GatewayService") -> list[PlatformAdapter]:
    """Instantiate one adapter per *enabled* config entry, by platform name."""
    adapters: list[PlatformAdapter] = []
    for cfg in settings.enabled_adapters():
        factory = adapter_factory(cfg.name)
        adapter = factory(cfg, service)
        adapters.append(adapter)
        service.register_adapter(adapter, account=cfg.account)
    return adapters


# --------------------------------------------------------------------------
# service lifecycle
# --------------------------------------------------------------------------

def _terminal_event_names() -> frozenset[str]:
    """Event names that end a run, taken from the client module if present."""
    from . import claudio_client as client_module

    names = set()
    for attribute in ("SUCCESS_EVENT", "FAILURE_EVENT", "RUN_COMPLETED", "RUN_FAILED"):
        value = getattr(client_module, attribute, None)
        if isinstance(value, str):
            names.add(value)
    names.update({"run_completed", "run_failed", "success", "error"})
    return frozenset(names)


TERMINAL_EVENTS = _terminal_event_names()


def _event_text(event: Any) -> str:
    """Best-effort text carried by one SSE event."""
    data = getattr(event, "data", None)
    if isinstance(data, str):
        return data
    if not isinstance(data, Mapping):
        return ""
    for key in ("text", "content", "delta", "message", "output"):
        value = data.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


class GatewayService:
    """Owns the adapters, the delivery worker and the Claudio SSE consumption.

    Everything the service needs to survive a restart lives in the store: inbound
    receipts (so an already-accepted event is never resubmitted), conversation →
    session bindings (so no duplicate session is created) and per-run SSE
    cursors (so consumption resumes where it stopped). A new process therefore
    only needs a fresh ``GatewayService`` over the same database path.
    """

    def __init__(
        self,
        settings: Settings,
        *,
        store: GatewayStore | None = None,
        client: Any | None = None,
        adapters: Iterable[PlatformAdapter] | None = None,
        poll_interval_seconds: float = 0.05,
    ) -> None:
        self.settings = settings
        self.store = store if store is not None else GatewayStore(settings.database.db_path)
        self.client = (
            client
            if client is not None
            else HttpClaudioClient.from_settings(settings.claudio, store=self.store)
        )
        self.router = MessageRouter(
            store=self.store, claudio=self.client, access=settings.access
        )
        self._adapters: list[PlatformAdapter] = []
        if adapters is not None:
            for adapter in adapters:
                self.register_adapter(adapter)
        else:
            build_adapters(settings, self)
        self._worker = OutboxWorker(self.store, deliver=self._deliver)
        self._poll_interval = float(poll_interval_seconds)
        self._tasks: list[Any] = []
        self._stopping = asyncio.Event()
        self._accepting = True
        self._ready = False
        self._report: HealthReport | None = None
        self._streams_closed = False
        self.consumed_events = 0
        self.resumed_runs = 0

    # -- wiring -------------------------------------------------------------
    def register_adapter(self, adapter: PlatformAdapter, *, account: str | None = None) -> None:
        """Register an adapter with the router and remember it for delivery."""
        self.router.register_adapter(adapter, account=account)
        if adapter not in self._adapters:
            self._adapters.append(adapter)

    @property
    def adapters(self) -> tuple[PlatformAdapter, ...]:
        return tuple(self._adapters)

    async def _deliver(self, message: OutboundMessage) -> DeliveryResult:
        adapter = self.router.adapter_for(message.conversation)
        if adapter is None:
            return DeliveryResult(
                ok=False,
                delivery_key=message.delivery_key,
                retryable=True,
                error=f"no adapter for {message.conversation.platform}",
            )
        return await adapter.deliver(message)

    # -- lifecycle ----------------------------------------------------------
    async def start(self, *, resume: bool = True) -> None:
        """Start adapters, the delivery worker and the inbound pumps."""
        for adapter in self._adapters:
            await adapter.start()
        self._ready = True
        self._accepting = True
        self._tasks.append(asyncio.ensure_future(self._pump_outbox()))
        for adapter in self._adapters:
            self._tasks.append(asyncio.ensure_future(self._pump_inbound(adapter)))
        if resume:
            await self.resume_inflight()

    async def stop(self, *, drain_items: int = 200) -> None:
        """Graceful shutdown: stop accepting, drain/persist, close streams."""
        self._accepting = False
        self._ready = False
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # pragma: no cover - shutdown is best effort
                service_log.debug("task stopped with an error", exc_info=True)
        self._tasks.clear()
        self._stopping.set()
        # Persist + drain: receipts and cursors are already durable; flush what
        # the platform can still accept, leaving the rest pending for restart.
        try:
            await self._worker.drain(max_items=drain_items)
        except Exception:  # pragma: no cover - defensive
            worker_log.debug("final drain did not complete", exc_info=True)
        for adapter in self._adapters:
            try:
                await adapter.stop()
            except Exception:  # pragma: no cover - defensive
                service_log.debug("adapter stop failed", exc_info=True)
        await self.close_streams()
        self.store.close()

    async def close_streams(self) -> None:
        """Close the Claudio API streams (idempotent)."""
        if self._streams_closed:
            return
        self._streams_closed = True
        aclose = getattr(self.client, "aclose", None)
        if aclose is not None:
            await aclose()

    async def run(self) -> None:
        """Run until :meth:`stop` is called (e.g. from a signal handler)."""
        await self._stopping.wait()

    def request_stop(self) -> None:
        """Ask the service to shut down (safe to call from a signal handler)."""
        self._accepting = False
        self._stopping.set()

    # -- inbound ------------------------------------------------------------
    async def _pump_inbound(self, adapter: PlatformAdapter) -> None:
        stream = adapter.inbound()
        iterator = stream.__aiter__()
        while not self._stopping.is_set():
            if not self._accepting:
                return
            try:
                message = await iterator.__anext__()
            except StopAsyncIteration:
                return
            except asyncio.CancelledError:
                await iterator.aclose()
                raise
            except Exception:
                service_log.debug("inbound stream error", exc_info=True)
                return
            try:
                await self.handle_message(message, adapter=adapter)
            except Exception:
                service_log.warning("failed to handle an inbound event", exc_info=True)

    async def handle_message(
        self, message: InboundMessage, *, adapter: PlatformAdapter | None = None
    ) -> str:
        """Process one inbound event exactly once, then follow its run."""
        conversation = message.conversation
        event_id = str(getattr(message, "event_id", "") or "")
        already_accepted = self.store.has_inbound(
            conversation.platform, conversation.platform_account, event_id
        )
        if not already_accepted:
            # Record the receipt *before* submitting, so a crash after this
            # point can never make a restart resubmit the same event.
            already_accepted = (
                self.store.record_inbound(message=message) == "duplicate"
            )
        if already_accepted:
            # Never resubmit an event the gateway already accepted.
            await self._follow_run(conversation, event_id)
            return "duplicate"
        session_id = await self._ensure_session(conversation)
        run = await self.client.submit_chat(
            session_id, message, idempotency_key=event_id or None
        )
        run_id = str(getattr(run, "run_id", "") or "")
        if run_id:
            self._persist_cursor(run_id, "", session_id)
            await self._consume_run(conversation, run_id, session_id)
        return "accepted"

    async def _ensure_session(self, conversation: ConversationKey) -> str:
        """Return the bound session, creating one only when there is none."""
        existing = self.store.get_session_id(conversation)
        if existing:
            return str(existing)
        created = await self.client.create_session()
        session_id = str(
            created.get("session_id")
            if isinstance(created, Mapping)
            else getattr(created, "session_id", "")
        )
        if not session_id:
            raise RuntimeError("Claudio did not return a session id")
        self.store.bind_session(conversation, session_id, allow_existing=True)
        return session_id


    # -- SSE consumption -----------------------------------------------------
    async def _deliver_text(
        self,
        conversation: ConversationKey,
        text: str,
        delivery_key: str,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        """Queue one message for the originating conversation.

        The session id travels in the metadata so the conversation can show
        which Claudio session answered, which is also what makes the session
        discoverable from the platform side.
        """
        try:
            await self.router.deliver(
                conversation, text, delivery_key=delivery_key, metadata=metadata
            )
        except TypeError:  # pragma: no cover - router without metadata support
            await self.router.deliver(
                conversation, text, delivery_key=delivery_key
            )

    def _persist_cursor(self, run_id: str, cursor: str, session_id: str) -> None:
        """Durably remember how far a run's SSE stream has been consumed."""
        try:
            self.store.set_run_cursor(run_id, cursor, session_id=session_id)
        except TypeError:  # pragma: no cover - older store signature
            self.store.set_run_cursor(run_id, cursor)

    def _cursor_for(self, run_id: str) -> str:
        try:
            return str(self.store.get_run_cursor(run_id) or "")
        except Exception:  # pragma: no cover - defensive
            return ""

    async def _consume_run(
        self, conversation: ConversationKey, run_id: str, session_id: str
    ) -> str:
        """Consume a run's SSE stream from the persisted cursor onwards.

        Progress and the final output are written to the outbox (durable), so a
        crash after this point still delivers them on restart. Returns the last
        text seen.
        """
        cursor = self._cursor_for(run_id)
        last_text = ""
        finished = False
        stream = self.client.stream_run_events(run_id, after_cursor=cursor)
        try:
            async for event in stream:
                if not self._accepting and self._stopping.is_set():
                    return last_text
                event_cursor = str(getattr(event, "cursor", "") or "")
                if event_cursor:
                    cursor = event_cursor
                    self._persist_cursor(run_id, cursor, session_id)
                self.consumed_events += 1
                text = _event_text(event)
                event_type = str(getattr(event, "event_type", "") or "")
                if text:
                    last_text = text
                    sequence = getattr(event, "sequence", None)
                    key = f"{run_id}:progress:{sequence if sequence is not None else cursor}"
                    await self._deliver_text(
                        conversation,
                        text,
                        key,
                        {"session_id": session_id, "run_id": run_id},
                    )
                if event_type in TERMINAL_EVENTS:
                    finished = True
                    break
        finally:
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except Exception:  # pragma: no cover - defensive
                    stream_log.debug("SSE stream close failed", exc_info=True)
        if finished:
            # Only a terminal event retires the cursor. A stream that ended
            # quietly leaves it in place so a restart resumes from here.
            self.store.clear_run_cursor(run_id)
        return last_text

    async def _follow_run(self, conversation: ConversationKey, event_id: str) -> None:
        """Resume the run an already-accepted event started, if it is unfinished."""
        session_id = self.store.get_session_id(conversation)
        if not session_id:
            return
        active = await self._active_run(str(session_id))
        if active is None:
            return
        run_id, _cursor = active
        await self._consume_run(conversation, run_id, str(session_id))

    async def resume_inflight(self) -> int:
        """Resume SSE consumption for every run left in flight by a restart.

        A run is in flight when the gateway persisted a cursor for it and never
        cleared it. The cursor is the resume token, so the platform sees the
        remaining progress and the final output exactly once more.
        """
        resumed = 0
        for mapping in self.store.list_conversations():
            session_id = str(getattr(mapping, "session_id", "") or "")
            if not session_id:
                continue
            conversation = getattr(mapping, "key", None)
            if conversation is None:
                continue
            active = await self._active_run(session_id)
            if not active:
                continue
            run_id, cursor = active
            if cursor:
                self._persist_cursor(run_id, cursor, session_id)
            await self._consume_run(conversation, run_id, session_id)
            self.resumed_runs += 1
            resumed += 1
        return resumed

    async def _active_run(self, session_id: str) -> tuple[str, str] | None:
        """Return ``(run_id, persisted_cursor)`` for an unfinished run."""
        active_run = getattr(self.client, "active_run", None)
        if active_run is None:
            return None
        try:
            run = await active_run(session_id)
        except Exception:
            service_log.warning("active_run lookup failed", exc_info=True)
            return None
        if run is None:
            return None
        run_id = str(
            run.get("run_id") if isinstance(run, Mapping) else getattr(run, "run_id", "")
        )
        if not run_id:
            return None
        return run_id, self._cursor_for(run_id)

    # -- outbox pump ---------------------------------------------------------
    async def _pump_outbox(self) -> None:
        while not self._stopping.is_set():
            try:
                worked = await self._worker.process_one()
            except asyncio.CancelledError:
                raise
            except Exception:
                worker_log.debug("delivery attempt failed", exc_info=True)
                worked = False
            if worked:
                continue
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self._poll_interval)
            except asyncio.TimeoutError:
                pass

    # -- health --------------------------------------------------------------
    def health(self) -> dict[str, Any]:
        """Readiness report for the status endpoint."""
        checks_ok = self._ready and self._accepting
        return {
            "status": "ok" if checks_ok else "failed",
            "ready": bool(self._ready),
            "accepting": bool(self._accepting),
            "adapters": sorted(
                {str(getattr(a, "platform", "")) for a in self._adapters}
            ),
            "consumed_events": self.consumed_events,
            "resumed_runs": self.resumed_runs,
        }

    def probe(self) -> HealthReport:
        """Full healthcheck (config + store + API) for the status endpoint."""
        self._report = run_healthcheck(self.settings)
        return self._report


# --------------------------------------------------------------------------
# status endpoint
# --------------------------------------------------------------------------

def _make_status_handler(service: GatewayService):
    from http.server import BaseHTTPRequestHandler

    class StatusHandler(BaseHTTPRequestHandler):
        server_version = "claudio-gateway/1.0"

        def _emit(self, payload: dict[str, Any], status: int) -> None:
            body = json.dumps(payload, sort_keys=True).encode("utf-8")
            self.send_response(status)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(body)))
            self.send_header("cache-control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 - stdlib naming
            path = (self.path or "/").split("?", 1)[0].rstrip("/") or "/"
            if path in ("/health", "/healthz"):
                self._emit(service.health(), 200)
            elif path in ("/ready", "/readyz"):
                report = service.health()
                self._emit(report, 200 if report["status"] == "ok" else 503)
            elif path in ("/healthcheck", "/status"):
                report = service.probe()
                self._emit(
                    report.as_dict(), 200 if report.ok else 503
                )
            else:
                self._emit({"error": "not found", "path": path}, 404)

        def log_message(self, fmt: str, *args: Any) -> None:
            service_log.debug("status %s", fmt % args)

    return StatusHandler


def serve_status(service: GatewayService, host: str, port: int):
    """Start the status HTTP server on a background thread; returns the server."""
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer((host, int(port)), _make_status_handler(service))
    thread = threading.Thread(
        target=server.serve_forever, name="claudio-gateway-status", daemon=True
    )
    thread.start()
    return server


# --------------------------------------------------------------------------
# one-shot healthcheck mode
# --------------------------------------------------------------------------

def healthcheck(
    config_path: str,
    *,
    env: Mapping[str, str] | None = None,
    mode: str | None = None,
    timeout: float | None = None,
) -> HealthReport:
    """Run the probes once. Exit status is 0 only when every check passes."""
    return healthcheck_for_path(config_path, env=env, mode=mode, timeout=timeout)


# --------------------------------------------------------------------------
# entrypoint
# --------------------------------------------------------------------------

class _RedactingFilter(logging.Filter):
    """Drop configured secrets from every record that passes through."""

    def __init__(self, secrets: Sequence[str] = ()) -> None:
        super().__init__()
        self.secrets: list[str] = [s for s in secrets if s]

    def set_secrets(self, secrets: Sequence[str]) -> None:
        self.secrets = [s for s in secrets if s]

    def filter(self, record: logging.LogRecord) -> bool:
        if self.secrets:
            try:
                message = record.getMessage()
            except Exception:  # pragma: no cover - defensive
                return True
            redacted = redact_secrets(message, self.secrets)
            if redacted != message:
                record.msg = redacted
                record.args = ()
        return True


_LOGGING_FILTER = _RedactingFilter()


def configure_logging(settings: Settings | None = None, *, stream: Any = None) -> None:
    """Configure the gateway loggers with secret redaction attached."""
    level_name = "INFO"
    if settings is not None:
        level_name = str(getattr(settings.logging, "level", "INFO") or "INFO").upper()
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")
    )
    handler.addFilter(_LOGGING_FILTER)
    for name in GATEWAY_LOGGERS:
        logger = logging.getLogger(name)
        logger.handlers.clear()
        logger.addHandler(handler)
        logger.setLevel(getattr(logging, level_name, logging.INFO))
        logger.propagate = False
    if settings is not None:
        _LOGGING_FILTER.set_secrets(settings.secrets())


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m claudio_gateway",
        description="Run the Claudio gateway service.",
    )
    parser.add_argument(
        "--config",
        default=os.environ.get("CLAUDIO_GATEWAY_CONFIG", ""),
        help="path to gateway.toml (validated before anything starts)",
    )
    parser.add_argument(
        "--healthcheck",
        action="store_true",
        help="print a JSON health report and exit 0 only if every check passes",
    )
    parser.add_argument(
        "--healthcheck-mode",
        default=None,
        choices=("http", "tcp", "resolve"),
        help="override claudio.healthcheck_mode for this run",
    )
    parser.add_argument("--status-host", default="127.0.0.1")
    parser.add_argument(
        "--status-port",
        type=int,
        default=0,
        help="serve /health and /ready on this port (0 disables the endpoint)",
    )
    parser.add_argument("--log-level", default=None)
    return parser


async def _run_service(service: GatewayService, *, stop_event: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for signal_name in ("SIGINT", "SIGTERM"):
        number = getattr(signal, signal_name, None)
        if number is None:  # pragma: no cover - platform dependent
            continue
        try:
            loop.add_signal_handler(number, service.request_stop)
        except NotImplementedError:  # pragma: no cover - Windows
            pass
    await service.start()
    try:
        await stop_event.wait()
    finally:
        await service.stop()


def main(argv: Sequence[str] | None = None) -> int:
    """Console entrypoint. Returns the process exit status."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.healthcheck:
        if not args.config:
            print(
                json.dumps(
                    {
                        "status": "failed",
                        "checks": [
                            {
                                "name": "config",
                                "status": "failed",
                                "detail": {"error": "--config is required"},
                            }
                        ],
                    },
                    sort_keys=True,
                )
            )
            return 2
        report = healthcheck(
            args.config, mode=args.healthcheck_mode
        )
        print(report.to_json())
        return 0 if report.ok else 1

    if not args.config:
        parser.error("--config is required (or set CLAUDIO_GATEWAY_CONFIG)")
    try:
        settings = load_config(args.config)
    except ConfigError as exc:
        print(f"invalid configuration: {redact_secrets(str(exc), ())}", file=sys.stderr)
        return 2
    if args.log_level:
        object.__setattr__(settings.logging, "level", args.log_level.upper())
    configure_logging(settings)

    service = GatewayService(settings)
    server = None
    if args.status_port:
        server = serve_status(service, args.status_host, args.status_port)
    stop_event = asyncio.Event()
    service._stopping = stop_event  # type: ignore[attr-defined]
    try:
        return asyncio.run(_run_service(service, stop_event=stop_event)) or 0
    except KeyboardInterrupt:  # pragma: no cover - interactive
        service.request_stop()
        return 0
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
