"""Approvals and clarifications are bound to their conversation."""

from __future__ import annotations

import tempfile
import unittest

from claudio_gateway.contracts import ApprovalDecision
from claudio_gateway.interactions import InteractionKind

from .fakes import (
    FakeClaudioClient,
    FakePlatformAdapter,
    inbound,
    interaction_metadata,
    make_access,
    make_router,
    make_store,
)


class ApprovalContractTest(unittest.IsolatedAsyncioTestCase):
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
        self.session = self.router.store.bind_session(inbound().conversation, "sess-1")

    def _pending(self, *, chat_id="chat-1", origin="evt-ask", request_id="appr-1"):
        return self.router.record_approval(
            inbound(chat_id=chat_id).conversation,
            "approval-77",
            request_id=request_id,
            originating_message_id=origin,
            session_id=self.session,
            run_id="run-1",
            tool_name="shell",
        )

    async def _callback(self, decision, **kw):
        return await self.router.handle_inbound(
            inbound(
                event_id=kw.pop("event_id", "evt-cb"),
                sender_id=kw.pop("sender_id", "user-1"),
                chat_id=kw.get("chat_id", "chat-1"),
                text=None,
                metadata=interaction_metadata(
                    kw.pop("request_id", "appr-1"),
                    decision=decision,
                    originating_message_id=kw.pop("origin", "evt-ask"),
                ),
            )
        )

    async def test_approve_resolves_once_with_approve(self) -> None:
        self._pending()
        outcome = await self._callback("approve")
        self.assertEqual(outcome.reason, "approve")
        self.assertEqual(len(self.client.approval_decisions), 1)
        approval_id, decision, decided_by = self.client.approval_decisions[0]
        self.assertEqual(approval_id, "approval-77")
        self.assertIs(decision, ApprovalDecision.APPROVE)
        self.assertEqual(decided_by, "user-1")
        self.assertEqual(self.client.count("submit_approval_decision"), 1)

    async def test_deny_resolves_once_with_deny(self) -> None:
        self._pending()
        outcome = await self._callback("deny")
        self.assertEqual(outcome.reason, "deny")
        self.assertEqual(len(self.client.approval_decisions), 1)
        self.assertIs(self.client.approval_decisions[0][1], ApprovalDecision.DENY)

    async def test_replayed_callback_is_rejected_with_no_approval_call(self) -> None:
        self._pending()
        first = await self._callback("approve", event_id="cb-1")
        replay = await self._callback("approve", event_id="cb-2")
        self.assertEqual(len(self.client.approval_decisions), 1)
        self.assertFalse(first.rejected)
        self.assertTrue(replay.rejected)
        self.assertEqual(replay.reason, "already_consumed")
        self.assertEqual(self.client.count("submit_approval_decision"), 1)

    async def test_stale_request_id_is_rejected_with_no_approval_call(self) -> None:
        self._pending(request_id="appr-live")
        outcome = await self._callback("approve", request_id="appr-dead")
        self.assertTrue(outcome.rejected)
        self.assertEqual(outcome.reason, "unknown")
        self.assertEqual(self.client.approval_decisions, [])
        self.assertEqual(self.client.count("submit_approval_decision"), 0)

    async def test_cross_chat_callback_is_rejected(self) -> None:
        self._pending(chat_id="chat-1")
        outcome = await self._callback("approve", chat_id="chat-2", event_id="cb-x")
        self.assertTrue(outcome.rejected)
        self.assertEqual(outcome.reason, "conversation_mismatch")
        self.assertEqual(self.client.approval_decisions, [])
        # The legitimate callback still works afterwards.
        good = await self._callback("approve", event_id="cb-ok")
        self.assertFalse(good.rejected)
        self.assertEqual(len(self.client.approval_decisions), 1)

    async def test_callback_for_another_message_is_rejected(self) -> None:
        self._pending(origin="evt-ask")
        outcome = await self._callback("approve", origin="evt-other", event_id="cb-o")
        self.assertTrue(outcome.rejected)
        self.assertEqual(outcome.reason, "origin_mismatch")
        self.assertEqual(self.client.approval_decisions, [])

    async def test_unauthorized_callback_never_reaches_claudio(self) -> None:
        self._pending()
        router = make_router(
            self.store,
            self.client,
            make_access(senders={"fake": ["user-1"]}),
            adapters=[self.adapter],
        )
        router.store.bind_session(inbound(chat_id="chat-9").conversation, "sess-9")
        outcome = await router.handle_inbound(
            inbound(
                event_id="cb-9",
                sender_id="intruder",
                chat_id="chat-9",
                text=None,
                metadata=interaction_metadata("appr-1", decision="approve"),
            )
        )
        self.assertFalse(outcome.authorized)
        self.assertEqual(self.client.calls, [])


class ClarificationContractTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = make_store(self._tmp.name)
        self.addCleanup(self.store.close)
        self.client = FakeClaudioClient(final_text="Clarification: which file?")
        self.adapter = FakePlatformAdapter()
        self.access = make_access(senders={"fake": ["user-1", "user-2"]})
        self.router = make_router(
            self.store,
            self.client,
            self.access,
            adapters=[self.adapter],
            clarification_detector=lambda text: text.lstrip().lower().startswith("clarification:"),
        )

    async def test_question_records_a_pending_request(self) -> None:
        outcome = await self.router.handle_inbound(inbound(event_id="q1", sender_id="user-1"))
        self.assertIsNotNone(outcome.pending)
        self.assertIs(outcome.pending.kind, InteractionKind.CLARIFICATION)
        self.assertEqual(outcome.pending.question, "Clarification: which file?")
        self.assertEqual(outcome.pending.session_id, outcome.session_id)
        self.assertEqual(len(self.router.pending_interactions(inbound().conversation)), 1)

    async def test_next_reply_from_that_conversation_answers_it(self) -> None:
        asked = await self.router.handle_inbound(inbound(event_id="q1", sender_id="user-1"))
        self.client.final_text = "Patched."
        answered = await self.router.handle_inbound(
            inbound(text="main.py", event_id="q2", sender_id="user-1")
        )
        self.assertEqual(answered.action.value, "clarification_reply")
        self.assertEqual(answered.session_id, asked.session_id)
        self.assertEqual(len(self.client.chat_submissions), 2)
        self.assertEqual(
            {s for s, _e, _k in self.client.chat_submissions}, {asked.session_id}
        )
        self.assertEqual(self.router.pending_interactions(inbound().conversation), ())

    async def test_reply_from_a_different_conversation_does_not_answer_it(self) -> None:
        asked = await self.router.handle_inbound(inbound(event_id="q1", sender_id="user-1"))
        self.client.final_text = "Patched."
        other = await self.router.handle_inbound(
            inbound(text="main.py", event_id="q2", sender_id="user-2", chat_id="chat-2")
        )
        self.assertEqual(other.action.value, "chat")
        self.assertNotEqual(other.session_id, asked.session_id)
        self.assertEqual(len(self.router.pending_interactions(inbound().conversation)), 1)

    async def test_explicit_record_and_clear(self) -> None:
        self.client.final_text = "Patched."
        routed = await self.router.handle_inbound(inbound(event_id="e0", sender_id="user-1"))
        self.assertIsNone(
            self.router.latest_pending(inbound().conversation, InteractionKind.CLARIFICATION)
        )
        pending = self.router.record_clarification(
            inbound().conversation, "Which branch?", session_id=routed.session_id
        )
        self.assertEqual(len(self.router.pending_interactions(inbound().conversation)), 1)
        self.router.interactions.consume(
            InteractionKind.CLARIFICATION, pending.request_id, conversation=inbound().conversation
        )
        self.assertEqual(self.router.pending_interactions(inbound().conversation), ())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
