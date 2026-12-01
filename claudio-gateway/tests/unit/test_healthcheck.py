"""Healthcheck probes and the ``--healthcheck`` CLI mode."""
from __future__ import annotations

import io
import json
import os
import socket
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from claudio_gateway.config import load_config
from claudio_gateway.health import (
    CHECK_CLAUDIO_API,
    CHECK_CONFIG,
    CHECK_STORE,
    check_claudio_api,
    check_store,
    healthcheck_for_path,
    run_healthcheck,
)
from claudio_gateway.main import healthcheck, main

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "gateway.toml"


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class HealthcheckFixtureTests(unittest.TestCase):
    def test_shipped_fixture_is_healthy(self) -> None:
        report = healthcheck(str(FIXTURE))
        self.assertTrue(report.ok, report.to_json())
        payload = report.as_dict()
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(
            [check["name"] for check in payload["checks"]],
            [CHECK_CONFIG, CHECK_STORE, CHECK_CLAUDIO_API],
        )
        for check in payload["checks"]:
            self.assertEqual(check["status"], "ok")

    def test_missing_config_path_is_not_ok(self) -> None:
        report = healthcheck(str(FIXTURE.parent / "does-not-exist.toml"))
        self.assertFalse(report.ok)
        self.assertEqual(report.as_dict()["status"], "failed")
        self.assertEqual(report.checks[0].name, CHECK_CONFIG)

    def test_invalid_config_reports_redacted_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            secret = "super-secret-bearer-value"
            path = Path(tmp) / "bad.toml"
            path.write_text(
                "[claudio]\n"
                f'token = "{secret}"\n'
                'base_url = "not-a-url"\n',
                encoding="utf-8",
            )
            report = healthcheck(str(path))
        self.assertFalse(report.ok)
        rendered = report.to_json()
        self.assertNotIn(secret, rendered)

    def test_unresolvable_host_fails_the_api_check(self) -> None:
        result = check_claudio_api(
            "http://claudio.invalid-does-not-exist.test:8000", mode="resolve"
        )
        self.assertFalse(result.ok)

    def test_refused_connection_fails_tcp_and_http(self) -> None:
        url = f"http://127.0.0.1:{_free_port()}"
        self.assertFalse(check_claudio_api(url, mode="tcp").ok)
        self.assertFalse(check_claudio_api(url, mode="http").ok)

    def test_listening_service_is_reachable(self) -> None:
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        url = f"http://127.0.0.1:{port}"

        def answer_once() -> None:
            connection, _ = listener.accept()
            with connection:
                try:
                    connection.recv(4096)
                except OSError:
                    pass
                connection.sendall(
                    b"HTTP/1.1 401 Unauthorized\r\ncontent-length: 0\r\n\r\n"
                )

        thread = threading.Thread(target=answer_once, daemon=True)
        thread.start()
        try:
            self.assertTrue(check_claudio_api(url, mode="http", timeout=2.0).ok)
        finally:
            thread.join(timeout=3.0)
            listener.close()
        second = socket.socket()
        second.bind(("127.0.0.1", 0))
        second.listen(1)
        try:
            self.assertTrue(
                check_claudio_api(
                    f"http://127.0.0.1:{second.getsockname()[1]}",
                    mode="tcp",
                    timeout=2.0,
                ).ok
            )
        finally:
            second.close()

    def test_http_check_accepts_any_answer(self) -> None:
        """A 5xx still proves the API is listening; only transport fails."""
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]

        def answer_once() -> None:
            connection, _ = listener.accept()
            with connection:
                connection.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\ncontent-length: 0\r\n\r\n"
                )

        thread = threading.Thread(target=answer_once, daemon=True)
        thread.start()
        try:
            result = check_claudio_api(
                f"http://127.0.0.1:{port}", mode="http", timeout=2.0
            )
            self.assertTrue(result.ok)
            self.assertEqual(result.detail.get("status_code"), 503)
        finally:
            thread.join(timeout=3.0)
            listener.close()

    def test_bad_scheme_fails(self) -> None:
        self.assertFalse(check_claudio_api("ftp://example.test", mode="resolve").ok)

    def test_unreachable_store_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocked"
            blocker.write_text("not a directory", encoding="utf-8")
            path = blocker / "gateway.db"
            result = check_store(path)
        self.assertFalse(result.ok)
        self.assertIn("path", result.detail)
        self.assertIn("error", result.detail)

    def test_store_check_reports_a_reachable_store(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            result = check_store(Path(tmp) / "gateway.db")
        self.assertTrue(result.ok, result.detail)
        self.assertEqual(result.detail["inbound_receipts"], 0)


class HealthcheckCliTests(unittest.TestCase):
    def test_cli_prints_json_and_exits_zero(self) -> None:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            status = main(["--healthcheck", "--config", str(FIXTURE)])
        self.assertEqual(status, 0)
        payload = json.loads(buffer.getvalue())
        self.assertIn("status", payload)
        self.assertEqual(payload["status"], "ok")

    def test_cli_exits_non_zero_when_config_path_is_missing(self) -> None:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            status = main(
                ["--healthcheck", "--config", str(FIXTURE.parent / "absent.toml")]
            )
        self.assertNotEqual(status, 0)
        self.assertEqual(json.loads(buffer.getvalue())["status"], "failed")

    def test_cli_exits_non_zero_without_a_config_path(self) -> None:
        buffer = io.StringIO()
        environment = dict(os.environ)
        environment.pop("CLAUDIO_GATEWAY_CONFIG", None)
        with redirect_stdout(buffer):
            status = main(["--healthcheck"])
        self.assertNotEqual(status, 0)
        self.assertEqual(json.loads(buffer.getvalue())["status"], "failed")

    def test_cli_mode_override_reaches_the_probe(self) -> None:
        buffer = io.StringIO()
        with redirect_stdout(buffer):
            status = main(
                [
                    "--healthcheck",
                    "--config",
                    str(FIXTURE),
                    "--healthcheck-mode",
                    "tcp",
                ]
            )
        payload = json.loads(buffer.getvalue())
        api_check = next(
            check for check in payload["checks"] if check["name"] == CHECK_CLAUDIO_API
        )
        self.assertEqual(api_check["detail"]["mode"], "tcp")
        # Nothing listens on the fixture port, so strict mode must fail.
        self.assertNotEqual(status, 0)
        self.assertEqual(payload["status"], "failed")

    def test_run_healthcheck_uses_configured_mode(self) -> None:
        settings = load_config(str(FIXTURE))
        self.assertEqual(settings.claudio.healthcheck_mode, "resolve")
        report = run_healthcheck(settings)
        self.assertTrue(report.ok)

    def test_status_endpoint_shape(self) -> None:
        from claudio_gateway.main import GatewayService

        settings = load_config(str(FIXTURE))
        service = GatewayService(settings, adapters=[])
        try:
            payload = service.health()
            self.assertIn("status", payload)
            # Not started yet, so not ready; it accepts work once started.
            self.assertEqual(payload["status"], "failed")
            self.assertFalse(payload["ready"])
            self.assertTrue(payload["accepting"])
            service.request_stop()
            self.assertFalse(service.health()["accepting"])
        finally:
            service.store.close()

    def test_status_server_serves_health_and_ready(self) -> None:
        from urllib.error import HTTPError
        from urllib.request import urlopen

        from claudio_gateway.main import GatewayService, serve_status

        settings = load_config(str(FIXTURE))
        service = GatewayService(settings, adapters=[])
        server = serve_status(service, "127.0.0.1", 0)
        try:
            port = server.server_address[1]
            with urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as response:
                payload = json.loads(response.read().decode("utf-8"))
            self.assertIn("status", payload)
            with self.assertRaises(HTTPError) as refused:
                urlopen(f"http://127.0.0.1:{port}/ready", timeout=5)
            self.assertEqual(refused.exception.code, 503)
        finally:
            server.shutdown()
            server.server_close()
            service.store.close()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
