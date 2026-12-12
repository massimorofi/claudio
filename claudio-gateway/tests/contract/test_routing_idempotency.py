"""Session mapping, run control and at-most-one submission per event id."""

from __future__ import annotations

import tempfile
import unittest

from .fakes import (
    FakeClaudioClient,
    FakePlatformAdapter,
    inbound,
    make_access,
    make_router,
    make_store,
)


class RoutingIdempotencyContractTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = make_store(self._tmp.name)
        self.addCleanup(self.store.close)
        self.client = FakeClaudioClient()
        self.adapter = FakePlatformAdapter()
        self.access = make_access(senders={"fake": ["user-1", "user-2"]})
        self.router = make_router(
            self.store, self.client, self.access, adapters=[self.adapter]
        )

    # -- idempotency -------------------------------------------------------
    async def test_same_event_id_twice_submits_exactly_one_chat(self) -> None:
        message = inbound(text="do the thing", event_id="evt-dup", sender_id="user-1")
        first = await self.router.handle_inbound(message)
        second = await self.router.handle_inbound(message)

        self.assertTrue(first.acknowledged, "first delivery must be acknowledged")
        self.assertTrue(second.acknowledged, "redelivery must also be acknowledged")
        self.assertFalse(first.duplicate)
        self.assertTrue(second.duplicate)
        self.assertEqual(len(self.client.chat_submissions), 1)
        self.assertEqual(len(self.client.created_sessions), 1)
        self.assertEqual(self.client.count("submit_chat"), 1)
        self.assertEqual(self.client.count("create_session"), 1)
        # The submission carries the event id as its idempotency key.
        self.assertEqual(self.client.chat_submissions[0][2], "evt-dup")

    async def test_receipt_is_persisted_before_the_claudio_call(self) -> None:
        message = inbound(event_id="evt-order", sender_id="user-1")
        self.assertEqual(self.store.count_inbound(), 0)
        await self.router.handle_inbound(message)
        self.assertEqual(self.store.count_inbound(), 1)
        self.assertEqual(self.client.count("submit_chat"), 1)

    async def test_duplicate_event_id_in_another_account_is_not_a_duplicate(self) -> None:
        await self.router.handle_inbound(inbound(event_id="evt-x", account="acct-1"))
        other = make_router(
            self.store,
            self.client,
            make_access(accounts=("acct-1", "acct-2"), senders={"fake": ["user-1"]}),
            adapters=[self.adapter],
        )
        outcome = await other.handle_inbound(
            inbound(event_id="evt-x", account="acct-2", sender_id="user-1")
        )
        self.assertFalse(outcome.duplicate)
        self.assertEqual(len(self.client.chat_submissions), 2)

    # -- session mapping ---------------------------------------------------
    async def test_second_message_resumes_the_same_session(self) -> None:
        first = await self.router.handle_inbound(inbound(event_id="e1", sender_id="user-1"))
        second = await self.router.handle_inbound(inbound(event_id="e2", sender_id="user-1"))
        self.assertEqual(first.session_id, second.session_id)
        self.assertTrue(first.created_session)
        self.assertFalse(second.created_session)
        self.assertEqual(len(self.client.created_sessions), 1)
        self.assertEqual(
            {session for session, _e, _k in self.client.chat_submissions}, {first.session_id}
        )

    async def test_new_command_forces_a_different_session(self) -> None:
        before = await self.router.handle_inbound(inbound(event_id="e1", sender_id="user-1"))
        fresh = await self.router.handle_inbound(inbound(text="/new", event_id="e2", sender_id="user-1"))
        after = await self.router.handle_inbound(inbound(event_id="e3", sender_id="user-1"))
        self.assertEqual(fresh.reason, "")
        self.assertNotEqual(fresh.session_id, before.session_id)
        self.assertEqual(after.session_id, fresh.session_id)
        self.assertEqual(self.client.count("create_session"), 2)
        self.assertIn("new session", self.adapter.texts[-2].lower())

    async def test_chats_and_threads_never_collide(self) -> None:
        sessions = set()
        for index, (chat_id, thread_id) in enumerate(
            [("chat-1", None), ("chat-1", "t1"), ("chat-1", "t2"), ("chat-2", None), ("chat-2", "t1")]
        ):
            outcome = await self.router.handle_inbound(
                inbound(
                    event_id=f"e{index}",
                    sender_id="user-1",
                    chat_id=chat_id,
                    thread_id=thread_id,
                )
            )
            sessions.add(outcome.session_id)
        self.assertEqual(len(sessions), 5, "each conversation key needs its own session")
        self.assertEqual(self.client.count("create_session"), 5)

    async def test_blank_and_missing_thread_id_are_the_same_conversation(self) -> None:
        one = await self.router.handle_inbound(inbound(event_id="e1", thread_id=None))
        two = await self.router.handle_inbound(inbound(event_id="e2", thread_id=""))
        self.assertEqual(one.session_id, two.session_id)

    # -- status / open / stop ----------------------------------------------
    async def test_status_returns_the_mapped_session_id(self) -> None:
        routed = await self.router.handle_inbound(inbound(event_id="e1", sender_id="user-1"))
        status = await self.router.handle_inbound(inbound(text="/status", event_id="e2", sender_id="user-1"))
        self.assertEqual(status.session_id, routed.session_id)
        self.assertIn(routed.session_id, self.adapter.texts[-1])

    async def test_status_without_a_session_says_so_and_calls_no_claudio(self) -> None:
        status = await self.router.handle_inbound(inbound(text="/status", event_id="e0", sender_id="user-1"))
        self.assertEqual(status.reason, "no_session")
        self.assertEqual(self.client.calls, [])

    async def test_open_returns_session_id_and_link_when_base_url_is_set(self) -> None:
        router = make_router(
            self.store,
            self.client,
            self.access,
            adapters=[self.adapter],
            base_url="https://claudio.example.com/",
        )
        routed = await router.handle_inbound(inbound(event_id="e1", sender_id="user-1"))
        opened = await router.handle_inbound(inbound(text="/open", event_id="e2", sender_id="user-1"))
        self.assertEqual(opened.session_id, routed.session_id)
        self.assertIn(routed.session_id, opened.texts[0])
        self.assertIn(f"https://claudio.example.com/sessions/{routed.session_id}", opened.texts[0])

    async def test_open_without_base_url_omits_a_link(self) -> None:
        await self.router.handle_inbound(inbound(event_id="e1", sender_id="user-1"))
        opened = await self.router.handle_inbound(inbound(text="/open", event_id="e2", sender_id="user-1"))
        self.assertNotIn("http", opened.texts[0])

    async def test_stop_cancels_the_active_run(self) -> None:
        routed = await self.router.handle_inbound(inbound(event_id="e1", sender_id="user-1"))
        from claudio_gateway.contracts import RunRef

        self.client.active_runs[routed.session_id] = RunRef(run_id="run-live", session_id=routed.session_id)
        stopped = await self.router.handle_inbound(inbound(text="/stop", event_id="e2", sender_id="user-1"))
        self.assertEqual(stopped.run_id, "run-live")
        self.assertEqual(self.client.cancelled_runs, ["run-live"])
        self.assertEqual(self.client.count("cancel_run"), 1)

    async def test_stop_with_no_active_run_cancels_nothing(self) -> None:
        await self.router.handle_inbound(inbound(event_id="e1", sender_id="user-1"))
        stopped = await self.router.handle_inbound(inbound(text="/stop", event_id="e2", sender_id="user-1"))
        self.assertEqual(stopped.reason, "no_active_run")
        self.assertEqual(self.client.cancelled_runs, [])

    async def test_run_state_is_readable_from_the_router(self) -> None:
        routed = await self.router.handle_inbound(inbound(event_id="e1", sender_id="user-1"))
        self.assertIsNone(await self.router.active_run(inbound().conversation))
        from claudio_gateway.contracts import RunRef

        self.client.active_runs[routed.session_id] = RunRef(run_id="run-9", session_id=routed.session_id)
        run = await self.router.active_run(inbound().conversation)
        self.assertEqual(getattr(run, "run_id"), "run-9")

    # -- final answer extraction --------------------------------------------
    async def test_answer_is_read_from_the_run_completed_event_payload(self) -> None:
        """The real Claudio run record has no top-level final-text field.

        ``GET /chat/runs/{id}`` answers with ``events`` and the answer lives in
        the ``run_completed`` event's ``final_output`` payload; the router must
        find it there or the reply is silently dropped.
        """

        async def get_run(run_id: str):
            return {
                "run_id": run_id,
                "state": "completed",
                "events": [
                    {"event": "run_started", "data": {"run_id": run_id}},
                    {"event": "token", "data": {"text": "partial"}},
                    {"event": "run_completed", "data": {"final_output": "The real answer."}},
                ],
            }

        self.client.get_run = get_run
        await self.router.handle_inbound(
            inbound(text="hi", event_id="evt-events", sender_id="user-1")
        )
        self.assertIn("The real answer.", self.adapter.texts)

    async def test_router_drives_the_run_to_completion_before_reading_it(self) -> None:
        """submit_chat returns at run_started; the answer only exists after
        the run reaches a terminal state, so the router must wait for it."""
        order: list[str] = []

        async def resume_run(run_id: str):
            order.append("resume")

            class _Outcome:
                text = ""

            return _Outcome()

        original_get_run = self.client.get_run

        async def get_run(run_id: str):
            order.append("get_run")
            return await original_get_run(run_id)

        self.client.resume_run = resume_run
        self.client.get_run = get_run
        routed = await self.router.handle_inbound(
            inbound(text="hi", event_id="evt-wait", sender_id="user-1")
        )
        self.assertEqual(order, ["resume", "get_run"])
        # The fake's run record carries the answer once read after the wait.
        self.assertIn(self.client.final_text, self.adapter.texts)

    async def test_dropped_stream_polls_the_run_until_it_completes(self) -> None:
        """A stream that ends before the run must not lose the answer.

        The httpx read timeout can fire on a quiet stretch of the SSE follow
        while the run keeps executing; the client then reports the run as
        non-terminal.  The router must poll ``get_run`` until the record goes
        terminal and still deliver the answer.
        """

        async def resume_run(run_id: str):
            class _Outcome:
                status = "incomplete"
                text = ""

            return _Outcome()

        reads = {"n": 0}

        async def get_run(run_id: str):
            reads["n"] += 1
            if reads["n"] == 1:
                return {"run_id": run_id, "state": "running", "events": []}
            return {
                "run_id": run_id,
                "state": "completed",
                "events": [
                    {"event": "run_completed", "data": {"final_output": "Late but delivered."}},
                ],
            }

        self.client.resume_run = resume_run
        self.client.get_run = get_run
        self.router.terminal_poll_s = 0.01
        await self.router.handle_inbound(
            inbound(text="hi", event_id="evt-poll", sender_id="user-1")
        )
        self.assertGreaterEqual(reads["n"], 2)
        self.assertIn("Late but delivered.", self.adapter.texts)

    async def test_resume_run_raising_still_polls_and_delivers(self) -> None:
        """Even a client whose follow raises is followed by record polling."""

        async def resume_run(run_id: str):
            raise RuntimeError("stream dropped")

        async def get_run(run_id: str):
            return {
                "run_id": run_id,
                "state": "completed",
                "events": [
                    {"event": "run_completed", "data": {"final_output": "Recovered."}},
                ],
            }

        self.client.resume_run = resume_run
        self.client.get_run = get_run
        self.router.terminal_poll_s = 0.01
        await self.router.handle_inbound(
            inbound(text="hi", event_id="evt-raise", sender_id="user-1")
        )
        self.assertIn("Recovered.", self.adapter.texts)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
