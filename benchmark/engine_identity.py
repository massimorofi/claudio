#!/usr/bin/env python3
"""Engine identity verification for the Claudio benchmark recording step.

Before any results are recorded, ``benchmark/run_benchmarks.sh`` queries every
configured engine endpoint's identity API (a plain ``GET`` that answers with
JSON containing an ``"engine"`` field, as served by
``benchmark/stub_engine.py --serve``) and compares the *serving* engine against
the *configured* one (google_adk / claude_code / opencode). A mismatch means
the port is held by a different engine than the suite is about to benchmark, so
recording results would silently attribute them to the wrong backend: the
check then fails with a diagnostic naming both engines and the entry point
aborts before ``benchmark/runner.py`` records anything.

The HTTP transport is injectable (``opener=``) so unit tests never hit the
network; the default opener is stdlib ``urllib``.

CLI (used by run_benchmarks.sh)::

    python3 benchmark/engine_identity.py --endpoints name:host:port[,...]

Exits 0 when every endpoint reports its configured engine, 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.request

DEFAULT_IDENTITY_PATH = "/"
DEFAULT_TIMEOUT_S = 2.0

# Endpoint env var shared with benchmark/run_benchmarks.sh.
ENDPOINTS_ENV = "BENCHMARK_ENGINE_ENDPOINTS"
DEFAULT_ENDPOINTS = (
    "google_adk:127.0.0.1:8317,claude_code:127.0.0.1:8318,opencode:127.0.0.1:8319"
)


def parse_endpoints(raw: str) -> list[tuple[str, str, str]]:
    """Parse a comma-separated ``name:host:port`` list into triples.

    Mirrors the ``BENCHMARK_ENGINE_ENDPOINTS`` format used by
    ``benchmark/run_benchmarks.sh``. Blank entries are skipped.
    """
    entries: list[tuple[str, str, str]] = []
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        name, _, rest = item.partition(":")
        host, _, port = rest.rpartition(":")
        name, host, port = name.strip(), host.strip(), port.strip()
        if not name or not host or not port:
            raise ValueError(f"malformed endpoint entry {item!r}; expected name:host:port")
        entries.append((name, host, port))
    return entries


def _default_opener(url: str, timeout: float) -> str:
    with urllib.request.urlopen(url, timeout=timeout) as resp:  # noqa: S310 - fixed http URL
        return resp.read().decode("utf-8", "replace")


def fetch_serving_engine(
    host: str,
    port: str,
    *,
    path: str = DEFAULT_IDENTITY_PATH,
    timeout: float = DEFAULT_TIMEOUT_S,
    opener=None,
) -> str | None:
    """Return the engine name the endpoint at ``host:port`` reports, or None.

    The identity API is a ``GET`` on ``path`` answering JSON with an
    ``"engine"`` field. Any transport/parse failure (endpoint down, non-JSON
    body, missing field) yields ``None`` so callers can distinguish
    "mismatch" from "cannot tell".
    """
    if opener is None:
        opener = _default_opener
    url = f"http://{host}:{port}{path}"
    try:
        body = opener(url, timeout)
    except Exception:
        return None
    try:
        data = json.loads(body)
    except (TypeError, ValueError):
        return None
    if isinstance(data, dict):
        engine = data.get("engine")
        if isinstance(engine, str) and engine.strip():
            return engine.strip()
    return None


def check_engine_identity(
    configured_engine: str,
    host: str,
    port: str,
    *,
    path: str = DEFAULT_IDENTITY_PATH,
    timeout: float = DEFAULT_TIMEOUT_S,
    opener=None,
) -> dict:
    """Compare the serving endpoint's engine identity with the configured one.

    Returns a result dict::

        {"configured": str, "serving": str | None, "ok": bool, "detail": str}

    ``ok`` is True only when the endpoint reports exactly
    ``configured_engine``. Every failure ``detail`` names the configured
    engine; a mismatch also names the actually-serving engine.
    """
    serving = fetch_serving_engine(
        host, port, path=path, timeout=timeout, opener=opener
    )
    result = {"configured": configured_engine, "serving": serving, "ok": False, "detail": ""}
    if serving is None:
        result["detail"] = (
            f"ENGINE IDENTITY UNKNOWN: endpoint configured as engine "
            f"'{configured_engine}' at {host}:{port}{path} did not report a serving "
            f"engine identity; refusing to record results against an unverified engine"
        )
        return result
    if serving == configured_engine:
        result["ok"] = True
        result["detail"] = (
            f"serving engine '{serving}' matches configured engine "
            f"'{configured_engine}' at {host}:{port}"
        )
        return result
    result["detail"] = (
        f"ENGINE IDENTITY MISMATCH: endpoint {host}:{port} is configured as engine "
        f"'{configured_engine}' but the serving endpoint reports engine "
        f"'{serving}'; refusing to record results for the wrong engine"
    )
    return result


def check_endpoints(
    raw_endpoints: str,
    *,
    path: str = DEFAULT_IDENTITY_PATH,
    timeout: float = DEFAULT_TIMEOUT_S,
    opener=None,
) -> list[dict]:
    """Run :func:`check_engine_identity` for every ``name:host:port`` entry."""
    results = []
    for name, host, port in parse_endpoints(raw_endpoints):
        res = check_engine_identity(
            name, host, port, path=path, timeout=timeout, opener=opener
        )
        res["endpoint"] = f"{name}:{host}:{port}"
        results.append(res)
    return results


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="verify each configured engine endpoint serves the configured engine"
    )
    ap.add_argument(
        "--endpoints",
        default=os.environ.get(ENDPOINTS_ENV, DEFAULT_ENDPOINTS),
        help=f"comma-separated name:host:port list (default: ${ENDPOINTS_ENV})",
    )
    ap.add_argument("--path", default=DEFAULT_IDENTITY_PATH, help="identity API path")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S)
    args = ap.parse_args(argv)

    try:
        results = check_endpoints(args.endpoints, path=args.path, timeout=args.timeout)
    except ValueError as exc:
        print(f"claudio-benchmark: engine identity: {exc}", file=sys.stderr)
        return 2

    failed = [r for r in results if not r["ok"]]
    for res in results:
        stream = sys.stderr if not res["ok"] else sys.stdout
        print(f"claudio-benchmark: engine identity [{res['endpoint']}]: {res['detail']}",
              file=stream)
    if failed:
        print(
            f"claudio-benchmark: engine identity check failed for {len(failed)} "
            f"endpoint(s); no results will be recorded",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
