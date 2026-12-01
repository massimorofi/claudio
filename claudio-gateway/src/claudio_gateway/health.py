"""Health and readiness probes for the Claudio gateway.

The same three checks back both the ``/health`` status endpoint served by
:mod:`claudio_gateway.main` and the one-shot
``python -m claudio_gateway.main --healthcheck`` mode:

``config``
    the configuration file parsed and validated (errors are redacted so a
    failing secret never reaches stdout).
``store``
    the gateway's own SQLite store opens and answers a query. The gateway only
    ever opens its own store, never another service's database.
``claudio_api``
    the configured Claudio base URL is reachable.

The report is a JSON object with a top level ``status`` of ``ok`` or ``failed``
plus one entry per check. The process exit status is 0 only when every check
passes.
"""
from __future__ import annotations

import socket
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

from .config import ConfigError, Settings, load_config, redact_secrets

__all__ = [
    "CHECK_CLAUDIO_API",
    "CHECK_CONFIG",
    "CHECK_STORE",
    "STATUS_FAILED",
    "STATUS_OK",
    "CheckResult",
    "HealthReport",
    "REACHABILITY_MODES",
    "check_claudio_api",
    "check_config",
    "check_store",
    "healthcheck_for_path",
    "run_healthcheck",
]

STATUS_OK = "ok"
STATUS_FAILED = "failed"

CHECK_CONFIG = "config"
CHECK_STORE = "store"
CHECK_CLAUDIO_API = "claudio_api"

#: How strictly ``claudio_api`` interprets "reachable".
#:   ``http``    - the API must answer an HTTP request (any status counts).
#:   ``tcp``     - the host and port must accept a TCP connection.
#:   ``resolve`` - the hostname must resolve (use when the API starts with the
#:                 gateway, e.g. in compose, or for offline smoke checks).
REACHABILITY_MODES = ("http", "tcp", "resolve")


@dataclass(frozen=True)
class CheckResult:
    """Outcome of one probe."""

    name: str
    ok: bool
    detail: Mapping[str, Any] = field(default_factory=dict)

    @property
    def status(self) -> str:
        return STATUS_OK if self.ok else STATUS_FAILED

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "status": self.status, "detail": dict(self.detail)}


@dataclass(frozen=True)
class HealthReport:
    """Aggregate report; ``status`` is ``ok`` only when every check passed."""

    status: str
    checks: tuple[CheckResult, ...]
    generated_at: str

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "generated_at": self.generated_at,
            "checks": [check.as_dict() for check in self.checks],
        }

    def to_json(self, *, indent: int | None = 2) -> str:
        import json

        return json.dumps(self.as_dict(), indent=indent, sort_keys=True)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _report(checks: list[CheckResult]) -> HealthReport:
    status = STATUS_OK if all(check.ok for check in checks) else STATUS_FAILED
    return HealthReport(status=status, checks=tuple(checks), generated_at=_now())


def check_config(settings: Settings) -> CheckResult:
    """The config already validated; report what it selected."""
    return CheckResult(
        CHECK_CONFIG,
        True,
        {
            "source_path": str(settings.source_path or ""),
            "adapters": [
                f"{adapter.name}:{adapter.account}" for adapter in settings.adapters
            ],
            "enabled_adapters": [
                f"{adapter.name}:{adapter.account}"
                for adapter in settings.enabled_adapters()
            ],
        },
    )


def check_store(db_path: Any, *, timeout: float = 5.0) -> CheckResult:
    """Open the gateway store and run one trivial query.

    The probe goes through :class:`~claudio_gateway.store.GatewayStore` so that
    ``store.py`` stays the only module in the gateway that owns a SQLite
    connection (a boundary the test suite enforces).
    """
    from .store import GatewayStore

    path = str(db_path)
    started = time.monotonic()
    store = None
    try:
        store = GatewayStore(path, busy_timeout_ms=int(timeout * 1000))
        inbound = int(store.count_inbound())
        conversations = len(store.list_conversations())
    except Exception as exc:
        return CheckResult(
            CHECK_STORE,
            False,
            {"path": path, "error": redact_secrets(str(exc), ())[:300]},
        )
    finally:
        if store is not None:
            try:
                store.close()
            except Exception:  # pragma: no cover - defensive
                pass
    return CheckResult(
        CHECK_STORE,
        True,
        {
            "path": path,
            "inbound_receipts": inbound,
            "conversations": conversations,
            "latency_ms": round((time.monotonic() - started) * 1000, 3),
        },
    )


def _split_host(base_url: str) -> tuple[str, int, str]:
    parts = urlsplit(base_url)
    scheme = (parts.scheme or "http").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"unsupported scheme {scheme!r} in Claudio base_url")
    host = parts.hostname
    if not host:
        raise ValueError("Claudio base_url has no hostname")
    port = parts.port or (443 if scheme == "https" else 80)
    return host, int(port), scheme


def check_claudio_api(
    base_url: str,
    token: str = "",
    *,
    mode: str = "http",
    timeout: float = 5.0,
) -> CheckResult:
    """Probe the configured Claudio base URL.

    Any HTTP status is treated as reachable: it proves the service is listening.
    Only a transport failure (DNS, refused, timeout) fails the check.
    """
    detail: dict[str, Any] = {"base_url": base_url, "mode": mode}
    try:
        host, port, scheme = _split_host(base_url)
    except ValueError as exc:
        return CheckResult(CHECK_CLAUDIO_API, False, {**detail, "error": str(exc)})
    detail["host"] = host
    detail["port"] = port

    started = time.monotonic()
    try:
        if mode == "resolve":
            socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        elif mode == "tcp":
            with socket.create_connection((host, port), timeout=timeout):
                pass
        elif mode == "http":
            request = Request(base_url.rstrip("/") + "/", method="GET")
            request.add_header("accept", "application/json")
            if token:
                request.add_header("authorization", f"Bearer {token}")
            try:
                with urlopen(request, timeout=timeout) as response:
                    detail["status_code"] = int(response.status)
            except HTTPError as response_error:
                # The service answered; that is what "reachable" means here.
                detail["status_code"] = int(response_error.code)
        else:
            return CheckResult(
                CHECK_CLAUDIO_API,
                False,
                {**detail, "error": f"unknown reachability mode {mode!r}"},
            )
    except (OSError, socket.timeout) as exc:
        return CheckResult(
            CHECK_CLAUDIO_API,
            False,
            {**detail, "error": redact_secrets(str(exc), ())[:300]},
        )
    detail["latency_ms"] = round((time.monotonic() - started) * 1000, 3)
    return CheckResult(CHECK_CLAUDIO_API, True, detail)


def run_healthcheck(
    settings: Settings,
    *,
    mode: str | None = None,
    timeout: float | None = None,
) -> HealthReport:
    """Run every check against an already validated ``settings`` object."""
    claudio = settings.claudio
    probe_mode = mode or getattr(claudio, "healthcheck_mode", "http") or "http"
    probe_timeout = timeout if timeout is not None else min(
        float(getattr(claudio, "connect_timeout_seconds", 10.0) or 10.0), 10.0
    )
    token = ""
    secret = getattr(claudio, "token", None)
    if secret is not None:
        token = secret.get_secret_value()
    checks = [
        check_config(settings),
        check_store(settings.database.db_path, timeout=probe_timeout),
        check_claudio_api(
            claudio.base_url,
            token,
            mode=probe_mode,
            timeout=probe_timeout,
        ),
    ]
    return _report(checks)


def healthcheck_for_path(
    path: str,
    *,
    env: Mapping[str, str] | None = None,
    mode: str | None = None,
    timeout: float | None = None,
) -> HealthReport:
    """Load ``path`` and run the checks; a config error is a failed check."""
    try:
        settings = load_config(path, env=env)
    except ConfigError as exc:
        return _report(
            [
                CheckResult(
                    CHECK_CONFIG,
                    False,
                    {
                        "source_path": str(path),
                        "error": redact_secrets(str(exc), ())[:500],
                    },
                )
            ]
        )
    except OSError as exc:
        return _report(
            [
                CheckResult(
                    CHECK_CONFIG,
                    False,
                    {"source_path": str(path), "error": redact_secrets(str(exc), ())[:300]},
                )
            ]
        )
    return run_healthcheck(settings, mode=mode, timeout=timeout)
