"""Privacy guarantee: secrets and message bodies never reach the logs.

A capture handler is attached to every gateway logger while a real turn runs
against the stub Claudio API. The turn uses a known bot token, a known Claudio
bearer token and a distinctive message body; none of the three may appear in
any emitted log record.
"""
from __future__ import annotations

import asyncio
import logging
import tempfile
import unittest
from pathlib import Path

from claudio_gateway.claudio_client import HttpClaudioClient
from claudio_gateway.main import GATEWAY_LOGGERS, GatewayService, configure_logging
from claudio_gateway.store import GatewayStore

from .stub_claudio import StubClaudio
from .support import (
    DISTINCTIVE_BODY,
    KNOWN_BOT_TOKEN,
    KNOWN_CLAUDIO_TOKEN,
    FakePlatformTransport,
    inbound,
    make_settings,
)


class CaptureHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:  # pragma: no cover - defensive
            message = str(record.msg)
        if record.exc_info:
            message = f"{message} | {record.exc_info}"
        self.records.append(message)


class PrivacyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.stub = StubClaudio()
        self.stub.start()
        self.stub.stream_limit = 1
        self.settings = make_settings(self.tmp, self.stub.base_url)
        self.capture = CaptureHandler()
        configure_logging(self.settings)
        for name in GATEWAY_LOGGERS:
            logger = logging.getLogger(name)
            logger.addHandler(self.capture)
            logger.setLevel(logging.DEBUG)

    def tearDown(self) -> None:
        for name in GATEWAY_LOGGERS:
            logging.getLogger(name).removeHandler(self.capture)
        logging.getLogger().handlers.clear()
        self.stub.stop()
        self._tmp.cleanup()

    def _run_one_turn(self) -> None:
        async def scenario() -> None:
            adapter = FakePlatformTransport()
            store = GatewayStore(self.settings.database.db_path)
            client = HttpClaudioClient.from_settings(self.settings.claudio, store=store)
            service = GatewayService(
                self.settings, store=store, client=client, adapters=[adapter]
            )
            await service.start()
            message = inbound()
            adapter.push(message)
            await service.handle_message(message, adapter=adapter)
            await asyncio.sleep(0.05)
            await service.stop()

        asyncio.run(scenario())

    def test_secrets_and_body_never_appear_in_logs(self) -> None:
        self._run_one_turn()
        joined = "\n".join(self.capture.records)
        for secret in (KNOWN_BOT_TOKEN, KNOWN_CLAUDIO_TOKEN, DISTINCTIVE_BODY):
            self.assertNotIn(
                secret,
                joined,
                f"a protected value leaked into the gateway logs ({len(self.capture.records)} records)",
            )

    def test_the_turn_actually_ran(self) -> None:
        """Guard against the privacy test passing because nothing happened."""
        logging.getLogger("claudio_gateway.service").info("probe-marker-for-capture")
        self._run_one_turn()
        self.assertEqual(self.stub.submit_count, 1)
        self.assertTrue(
            any("probe-marker-for-capture" in text for text in self.capture.records),
            "the capture handler is not wired to the gateway loggers",
        )

    def test_redaction_filter_masks_configured_secrets(self) -> None:
        logging.getLogger("claudio_gateway.service").error(
            f"authorization failed with {KNOWN_CLAUDIO_TOKEN}"
        )
        self.assertTrue(self.capture.records, "nothing was captured")
        self.assertNotIn(KNOWN_CLAUDIO_TOKEN, "\n".join(self.capture.records))
        self.assertIn("**********", "\n".join(self.capture.records))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
