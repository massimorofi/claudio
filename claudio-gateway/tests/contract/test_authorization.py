"""Authorization must happen before anything reaches Claudio."""

from __future__ import annotations

import tempfile
import unittest

from claudio_gateway.contracts import PlatformAdapter

from .fakes import (
    FakeClaudioClient,
    FakePlatformAdapter,
    inbound,
    make_access,
    make_router,
    make_store,
)


class AuthorizationContractTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = make_store(self._tmp.name)
        self.addCleanup(self.store.close)
        self.client = FakeClaudioClient()
        self.adapter = FakePlatformAdapter()

    def _router(self, access, **kw):
        return make_router(self.store, self.client, access, adapters=[self.adapter], **kw)

    # -- default deny ------------------------------------------------------
    async def test_unauthorized_chat_makes_zero_claudio_calls(self) -> None:
        router = self._router(make_access(chats={"fake": ["other-chat"]}, senders={}))
        outcome = await router.handle_inbound(inbound(chat_id="chat-1", sender_id="user-9"))
        self.assertFalse(outcome.authorized)
        self.assertEqual(outcome.reason, "not_allowlisted")
        self.assertEqual(self.client.calls, [], "default deny must not call Claudio")
        self.assertEqual(self.adapter.delivered, [], "drop must not reply either")
        self.assertTrue(outcome.acknowledged)

    async def test_unauthorized_sender_in_an_allowed_chat_is_denied(self) -> None:
        """A chat allowlist never authorizes every member by implication."""
        router = self._router(make_access(chats={"fake": ["chat-1"]}, senders={}))
        outcome = await router.handle_inbound(inbound(chat_id="chat-1", sender_id="intruder"))
        self.assertFalse(outcome.authorized)
        self.assertEqual(outcome.reason, "sender_not_allowlisted")
        self.assertEqual(self.client.calls, [])
        self.assertEqual(self.adapter.delivered, [])

    async def test_chat_allows_all_members_only_when_configured(self) -> None:
        access = make_access(chats={"fake": ["chat-1"]}, senders={})
        strict = self._router(access)
        denied = await strict.handle_inbound(
            inbound(event_id="evt-a", chat_id="chat-1", sender_id="member-1")
        )
        self.assertFalse(denied.authorized)
        self.assertEqual(self.client.calls, [])

        permissive = self._router(access, chat_allows_all_members=True)
        allowed = await permissive.handle_inbound(
            inbound(event_id="evt-b", chat_id="chat-1", sender_id="member-1")
        )
        self.assertTrue(allowed.authorized)
        self.assertEqual(allowed.reason, "")
        self.assertEqual(len(self.client.chat_submissions), 1)

    async def test_unlisted_account_is_denied(self) -> None:
        router = self._router(make_access(accounts=("acct-1",), chats={"fake": ["chat-1"]}))
        outcome = await router.handle_inbound(
            inbound(account="rogue-bot", chat_id="chat-1", sender_id="user-1")
        )
        self.assertFalse(outcome.authorized)
        self.assertEqual(outcome.reason, "account_not_allowed")
        self.assertEqual(self.client.calls, [])

    # -- group policy ------------------------------------------------------
    async def test_group_chat_denied_by_policy_makes_zero_claudio_calls(self) -> None:
        router = self._router(
            make_access(group_policy="deny", chats={"fake": ["chat-1"]}, senders={"fake": ["user-1"]})
        )
        outcome = await router.handle_inbound(
            inbound(chat_id="chat-1", sender_id="user-1", chat_type="group")
        )
        self.assertFalse(outcome.authorized)
        self.assertEqual(outcome.reason, "group_policy_deny")
        self.assertEqual(self.client.calls, [])

    async def test_group_mention_only_requires_a_mention(self) -> None:
        access = make_access(
            group_policy="mention_only", chats={"fake": ["chat-1"]}, senders={"fake": ["user-1"]}
        )
        router = self._router(access)
        unmentioned = await router.handle_inbound(
            inbound(chat_id="chat-1", sender_id="user-1", chat_type="group", mentions_bot=False)
        )
        self.assertFalse(unmentioned.authorized)
        self.assertEqual(unmentioned.reason, "group_policy_mention_required")
        self.assertEqual(self.client.calls, [])

        mentioned = await router.handle_inbound(
            inbound(
                event_id="evt-2",
                chat_id="chat-1",
                sender_id="user-1",
                chat_type="group",
                mentions_bot=True,
            )
        )
        self.assertTrue(mentioned.authorized)
        self.assertEqual(len(self.client.chat_submissions), 1)

    async def test_group_policy_allow_admits_allowlisted_sender(self) -> None:
        router = self._router(
            make_access(group_policy="allow", chats={"fake": ["chat-1"]}, senders={"fake": ["user-1"]})
        )
        outcome = await router.handle_inbound(
            inbound(chat_id="chat-1", sender_id="user-1", chat_type="group")
        )
        self.assertTrue(outcome.authorized)
        self.assertEqual(len(self.client.chat_submissions), 1)

    # -- configured unauthorized behavior ----------------------------------
    async def test_drop_behavior_produces_no_outbound(self) -> None:
        router = self._router(make_access(chats={}, senders={}, unauthorized="drop"))
        outcome = await router.handle_inbound(inbound(sender_id="nobody"))
        self.assertEqual(outcome.outbound, ())
        self.assertEqual(self.adapter.delivered, [])
        self.assertEqual(self.client.calls, [])

    async def test_deny_behavior_replies_with_the_generic_denial(self) -> None:
        router = self._router(
            make_access(chats={}, senders={}, unauthorized="deny", deny_message="Nope.")
        )
        outcome = await router.handle_inbound(inbound(sender_id="nobody", event_id="evt-d"))
        self.assertFalse(outcome.authorized)
        self.assertEqual(outcome.texts, ("Nope.",))
        self.assertEqual(self.adapter.texts, ["Nope."])
        self.assertEqual(self.client.calls, [], "a denial must not reach Claudio")
        self.assertTrue(outcome.acknowledged)

    async def test_denial_is_bound_to_the_offending_message(self) -> None:
        router = self._router(make_access(unauthorized="deny"))
        outcome = await router.handle_inbound(inbound(event_id="evt-r", sender_id="nobody"))
        self.assertEqual(outcome.outbound[0].payload.reply_to_event_id, "evt-r")
        self.assertEqual(outcome.outbound[0].conversation, inbound(chat_id="chat-1").conversation)

    def test_policy_is_reusable_without_a_store_or_client(self) -> None:
        router = self._router(make_access(senders={"fake": ["user-1"]}))
        self.assertTrue(router.authorize(inbound(sender_id="user-1")).allowed)
        self.assertFalse(router.authorize(inbound(sender_id="user-2")).allowed)

    def test_fake_adapter_satisfies_the_platform_contract(self) -> None:
        self.assertIsInstance(self.adapter, PlatformAdapter)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
