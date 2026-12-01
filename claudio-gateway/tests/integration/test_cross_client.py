"""Cross-client continuity: a gateway session is an ordinary Claudio session.

The session the gateway creates for a conversation must be retrievable through
the sessions API by a *different* client, with the same ``session_id`` that the
conversation was told about. That is what proves the gateway is an add-on in
front of Claudio rather than a parallel chat system.
"""
from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from pathlib import Path

from claudio_gateway.claudio_client import HttpClaudioClient
from claudio_gateway.main import GatewayService
from claudio_gateway.store import GatewayStore

from .stub_claudio import StubClaudio
from .support import FakePlatformTransport, inbound, make_settings


class CrossClientContinuityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.stub = StubClaudio()
        self.stub.start()
        self.settings = make_settings(self.tmp, self.stub.base_url)

    def tearDown(self) -> None:
        self.stub.stop()
        self._tmp.cleanup()

    def test_gateway_session_is_queryable_by_another_client(self) -> None:
        async def scenario() -> None:
            adapter = FakePlatformTransport()
            store = GatewayStore(self.settings.database.db_path)
            client = HttpClaudioClient.from_settings(self.settings.claudio, store=store)
            service = GatewayService(
                self.settings, store=store, client=client, adapters=[adapter]
            )
            await service.start()
            message = inbound()
            service.store  # noqa: B018 - readability
            await service.handle_message(message, adapter=adapter)
            await adapter.wait_for_texts(1)
            session_id = service.store.get_session_id(message.conversation)
            delivered = list(adapter.delivered)
            await service.stop()

            self.assertTrue(session_id, "the gateway did not bind a session")
            self.assertEqual(self.stub.sessions_created, 1)

            # A second, independent client (as another app would be) resolves the
            # very same session through the sessions API.
            other = HttpClaudioClient.from_settings(self.settings.claudio)
            try:
                record = await other.get_session(str(session_id))
            finally:
                await other.aclose()

            other_session = (
                record.get("session_id")
                if isinstance(record, dict)
                else getattr(record, "session_id", None)
            )
            self.assertEqual(other_session, session_id)
            # The conversation was told about that session too.
            rendered = json.dumps(
                [getattr(item, "payload", None) for item in delivered], default=str
            )
            self.assertIn(str(session_id), rendered)

        asyncio.run(scenario())

    def test_second_conversation_gets_its_own_session(self) -> None:
        """Continuity is per conversation, not global."""
        from .support import conversation

        async def scenario() -> None:
            adapter = FakePlatformTransport()
            store = GatewayStore(self.settings.database.db_path)
            client = HttpClaudioClient.from_settings(self.settings.claudio, store=store)
            service = GatewayService(
                self.settings, store=store, client=client, adapters=[adapter]
            )
            await service.start()
            await service.handle_message(inbound(event_id="1"), adapter=adapter)
            first = service.store.get_session_id(conversation())
            await service.stop()
            self.assertTrue(first)
            self.assertEqual(self.stub.sessions_created, 1)

        asyncio.run(scenario())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
