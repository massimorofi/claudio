"""Restart / resume guarantees, proven against a real localhost Claudio stub.

A "restart" here is exactly what the acceptance criteria describe: the first
service object is stopped and closed, then brand new process-state objects
(store, client, router, worker, adapter) are built over the *same* database
file. Nothing is passed from one process to the other except what SQLite holds.
"""
from __future__ import annotations

import asyncio
import dataclasses
import tempfile
import unittest
from pathlib import Path

from claudio_gateway.claudio_client import HttpClaudioClient
from claudio_gateway.config import SecretString
from claudio_gateway.main import GatewayService
from claudio_gateway.store import GatewayStore

from .stub_claudio import StubClaudio
from .support import FakePlatformTransport, inbound, make_settings


def _client(settings, store):
    claudio = dataclasses.replace(
        settings.claudio,
        base_url=settings.claudio.base_url,
        token=SecretString(str(settings.claudio.token.get_secret_value())),
    )
    return HttpClaudioClient.from_settings(claudio, store=store)


class RestartResumeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.stub = StubClaudio()
        self.stub.start()
        # Phase 1 may only serve one event before the stream drops: that is the
        # simulated crash in the middle of a run.
        self.stub.stream_limit = 1
        self.settings = make_settings(self.tmp, self.stub.base_url)
        self.db_path = self.settings.database.db_path

    def tearDown(self) -> None:
        self.stub.stop()
        self._tmp.cleanup()

    def _service(self, adapter: FakePlatformTransport) -> GatewayService:
        store = GatewayStore(self.db_path)
        return GatewayService(
            self.settings, store=store, client=_client(self.settings, store), adapters=[adapter]
        )

    def test_restart_resumes_from_the_persisted_cursor(self) -> None:
        async def wait_until(predicate, timeout: float = 15.0) -> bool:
            async def poll() -> None:
                while not predicate():
                    await asyncio.sleep(0.01)

            try:
                await asyncio.wait_for(poll(), timeout)
                return True
            except asyncio.TimeoutError:
                return False

        async def scenario() -> None:
            # ---------------- process 1 ----------------
            first_adapter = FakePlatformTransport()
            service_one = self._service(first_adapter)
            await service_one.start()
            message = inbound()
            # Driven through the adapter's inbound stream, i.e. the real path.
            first_adapter.push(message)
            self.assertTrue(
                await wait_until(lambda: self.stub.submit_count >= 1),
                "the inbound event was never submitted to Claudio",
            )
            run_id = self.stub.run_id
            self.assertTrue(
                await wait_until(
                    lambda: bool(service_one.store.get_run_cursor(run_id))
                ),
                "the SSE cursor must be durable before the process dies",
            )
            cursor_after_crash = int(service_one.store.get_run_cursor(run_id))
            self.assertEqual(self.stub.sessions_created, 1)
            first_session = service_one.store.get_session_id(message.conversation)
            first_texts = list(first_adapter.texts)
            await service_one.stop()

            # ---------------- process 2 (restart) ----------------
            self.stub.stream_limit = None  # the run can now finish
            second_adapter = FakePlatformTransport()
            service_two = self._service(second_adapter)
            await service_two.start()  # start() resumes what the store says is in flight

            self.assertTrue(
                await wait_until(lambda: "final answer" in " ".join(second_adapter.texts)),
                f"the resumed run never reached the conversation: {second_adapter.texts}",
            )
            # The platform redelivers the same update id after the restart.
            await service_two.handle_message(inbound(), adapter=second_adapter)
            second_session = service_two.store.get_session_id(message.conversation)
            second_cursors = list(self.stub.cursors_requested())
            final_texts = list(second_adapter.texts)
            run_cursor = service_two.store.get_run_cursor(run_id)
            await service_two.stop()

            # no resubmit of the already-accepted inbound event
            self.assertEqual(
                self.stub.submit_count, 1, "an accepted event must not be resubmitted"
            )
            # no duplicate session
            self.assertEqual(
                self.stub.sessions_created, 1, "restart must not create a new session"
            )
            self.assertEqual(
                second_session, first_session, "restart must reuse the bound session"
            )
            # the resume request carried the persisted cursor
            self.assertIn(
                cursor_after_crash,
                second_cursors,
                "the resumed SSE request must start from the persisted cursor",
            )
            # progress plus the final output reached the originating conversation
            texts = first_texts + final_texts
            self.assertTrue(
                any("progress" in text for text in texts), f"no progress delivered: {texts}"
            )
            self.assertTrue(
                any("final answer" in text for text in texts), f"no final delivered: {texts}"
            )
            # the run is no longer in flight
            self.assertIsNone(run_cursor)

        asyncio.run(scenario())

    def test_shutdown_stops_accepting_and_closes_streams(self) -> None:
        async def scenario() -> None:
            adapter = FakePlatformTransport()
            service = self._service(adapter)
            await service.start()
            self.assertTrue(service.health()["accepting"])
            await service.stop()
            self.assertFalse(service.health()["accepting"])
            self.assertEqual(adapter.started, 1)
            self.assertEqual(adapter.stopped, 1)
            self.assertTrue(service._streams_closed)
            # A stopped service refuses new work rather than queueing it.
            self.assertEqual(service.health()["status"], "failed")

        asyncio.run(scenario())

    def test_build_adapters_uses_the_platform_name_registry(self) -> None:
        from claudio_gateway.main import (
            build_adapters,
            known_adapters,
            register_adapter_factory,
            unregister_adapter_factory,
        )

        self.assertIn("telegram", known_adapters())
        built: list[str] = []

        def factory(cfg, service):
            built.append(f"{cfg.name}:{cfg.account}")
            return FakePlatformTransport(account=cfg.account)

        register_adapter_factory("telegram", factory, replace=True)
        try:
            service = GatewayService(
                self.settings,
                store=GatewayStore(self.db_path),
                client=_client(self.settings, GatewayStore(self.db_path)),
                adapters=[],
            )
            try:
                adapters = build_adapters(self.settings, service)
                self.assertEqual(built, ["telegram:claudio"])
                self.assertEqual(len(adapters), 1)
                self.assertEqual(len(service.adapters), 1)
            finally:
                service.store.close()
        finally:
            register_adapter_factory(
                "telegram",
                # restore the real factory lazily so other tests keep working
                __import__(
                    "claudio_gateway.main", fromlist=["_build_telegram_adapter"]
                )._build_telegram_adapter,
                replace=True,
            )
            unregister_adapter_factory("nonexistent")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
