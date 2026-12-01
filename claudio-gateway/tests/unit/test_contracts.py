"""Conversation-key normalisation, message envelopes and the core's purity."""

from __future__ import annotations

import ast
import hashlib
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

from claudio_gateway import contracts
from claudio_gateway.contracts import (
    ApprovalDecision,
    ApprovalRequest,
    ChatType,
    ClaudioClient,
    ConversationKey,
    ContractError,
    DeliveryResult,
    InboundMessage,
    MediaRef,
    OutboundMessage,
    OutboundPayload,
    PlatformAdapter,
    RunEvent,
)

SRC_ROOT = Path(contracts.__file__).resolve().parent
CORE_MODULES = ("contracts.py", "config.py", "store.py")

# The core may only use the standard library plus httpx (used by the HTTP
# client that lives outside these three modules). Anything platform-specific -
# telegram, slack_sdk, discord, discord.py, aiohttp-telegram, telethon, ...
# is a layering violation.
ALLOWED_IMPORT_ROOTS = frozenset(
    {
        "__future__",
        "dataclasses",
        "datetime",
        "enum",
        "typing",
        "hashlib",
        "json",
        "os",
        "pathlib",
        "sqlite3",
        "threading",
        "tomllib",
        "urllib",
        "re",
        "logging",
        "time",
        "uuid",
        "asyncio",
        "claudio_gateway",
    }
)


def key(chat_id: str = "1000", thread: object = None, **kwargs: object) -> ConversationKey:
    return ConversationKey(
        platform=str(kwargs.get("platform", "telegram")),
        platform_account=str(kwargs.get("platform_account", "bot-main")),
        chat_id=chat_id,
        thread_id=None if thread is None else str(thread),
    )


class ConversationKeyTest(unittest.TestCase):
    def test_blank_none_and_empty_thread_ids_collapse_to_one_key(self):
        no_thread = ConversationKey.of("telegram", "bot-main", "1000", None)
        empty_thread = ConversationKey.of("telegram", "bot-main", "1000", "")
        blank_thread = ConversationKey.of("telegram", "bot-main", "1000", "   ")
        self.assertEqual(no_thread, empty_thread)
        self.assertEqual(no_thread, blank_thread)
        self.assertEqual(no_thread.canonical, empty_thread.canonical)
        self.assertEqual(no_thread.digest(), blank_thread.digest())
        self.assertIsNone(no_thread.thread_id)
        self.assertIsNone(empty_thread.thread_id)
        # ... and they hash alike, so a dict/set treats them as one conversation.
        self.assertEqual(len({no_thread, empty_thread, blank_thread}), 1)
        # Storage form also collapses to the same 4-tuple.
        self.assertEqual(no_thread.storage_tuple, blank_thread.storage_tuple)

    def test_distinct_chat_ids_produce_distinct_keys(self):
        a = key("1000")
        b = key("1001")
        self.assertNotEqual(a, b)
        self.assertNotEqual(a.canonical, b.canonical)
        self.assertNotEqual(a.digest(), b.digest())
        self.assertEqual(len({a, b}), 2)

    def test_distinct_thread_ids_produce_distinct_keys(self):
        base = key("1000")
        t1 = key("1000", "3")
        t2 = key("1000", "4")
        self.assertNotEqual(base, t1)
        self.assertNotEqual(t1, t2)
        self.assertEqual(len({base, t1, t2}), 3)
        self.assertTrue(t1.canonical.endswith("#3"))
        self.assertIn("#", t1.canonical)
        self.assertNotIn("#", base.canonical)

    def test_distinct_platform_and_account_produce_distinct_keys(self):
        self.assertNotEqual(key("1000", platform="telegram"), key("1000", platform="slack"))
        self.assertNotEqual(
            key("1000", platform_account="bot-a"), key("1000", platform_account="bot-b")
        )

    def test_same_input_always_yields_the_same_key(self):
        first = ConversationKey.of("Telegram", "Bot-Main", " 1000 ", " 7 ")
        again = ConversationKey.of("Telegram", "Bot-Main", " 1000 ", " 7 ")
        self.assertEqual(first, again)
        self.assertEqual(hash(first), hash(again))
        self.assertEqual(first.canonical, again.canonical)
        self.assertEqual(first.digest(), again.digest())
        # Normalisation: surrounding blanks trimmed, platform/account lower-cased.
        self.assertEqual(first.platform, "telegram")
        self.assertEqual(first.platform_account, "bot-main")
        self.assertEqual(first.chat_id, "1000")
        self.assertEqual(first.thread_id, "7")
        # digest is a plain sha256 of the canonical parts: stable across processes.
        expected = hashlib.sha256("telegram\x1fbot-main\x1f1000\x1f7".encode()).hexdigest()
        self.assertEqual(first.digest(), expected)
        # Round-trip through the storage form keeps identity.
        self.assertEqual(ConversationKey.from_storage_tuple(first.storage_tuple), first)

    def test_required_parts_are_enforced(self):
        for bad in ("", "   ", None):
            with self.assertRaises(ContractError):
                ConversationKey.of("telegram", "bot", bad)
        with self.assertRaises(ContractError):
            ConversationKey.of("", "bot", "1")

    def test_storage_tuple_collapses_thread_for_sqlite(self):
        self.assertEqual(key("9", None).storage_tuple[3], "")
        self.assertEqual(key("9", "2").storage_tuple[3], "2")


class MessageEnvelopeTest(unittest.TestCase):
    def test_inbound_message_normalises_and_exposes_dedupe_tuple(self):
        message = InboundMessage(
            conversation=key("1000", "3"),
            event_id=" 42 ",
            sender_id=" 55 ",
            text="hello",
            media_refs=[{"kind": "IMAGE", "uri": "file:///tmp/a.png"}],
            receipt_time="2026-01-02T03:04:05Z",
            chat_type="supergroup",
        )
        self.assertEqual(message.event_id, "42")
        self.assertEqual(message.sender_id, "55")
        self.assertEqual(message.dedupe_tuple, ("telegram", "bot-main", "42"))
        self.assertEqual(message.chat_type, ChatType.GROUP)
        self.assertTrue(message.has_content)
        self.assertEqual(message.media_refs[0].kind, "image")
        self.assertEqual(message.receipt_time.tzinfo, timezone.utc)
        self.assertTrue(message.receipt_time.utcoffset().total_seconds() == 0)

    def test_inbound_message_requires_stable_event_id(self):
        for bad in ("", "   ", None):
            with self.assertRaises(ContractError):
                InboundMessage(conversation=key(), event_id=bad, sender_id="1")

    def test_media_ref_rejects_unknown_kind_and_missing_uri(self):
        with self.assertRaises(ContractError):
            MediaRef(kind="banana", uri="file:///x")
        with self.assertRaises(ContractError):
            MediaRef(kind="image", uri="  ")

    def test_outbound_message_carries_delivery_and_idempotency_key(self):
        outbound = OutboundMessage.for_text(
            key("1000", "3"), "hi there", delivery_key="deliv-1", reply_to_event_id="42"
        )
        self.assertEqual(outbound.delivery_key, "deliv-1")
        self.assertEqual(outbound.idempotency_key, "deliv-1")
        self.assertEqual(outbound.payload.text, "hi there")
        self.assertEqual(outbound.payload.reply_to_event_id, "42")
        self.assertFalse(outbound.payload.is_empty)
        with self.assertRaises(ContractError):
            OutboundMessage.for_text(key(), "x", delivery_key="  ")

    def test_outbound_payload_rejects_unknown_format(self):
        with self.assertRaises(ContractError):
            OutboundPayload(text="x", format="ansi")

    def test_run_event_terminal_detection_and_text_delta(self):
        event = RunEvent(run_id="r1", event_type="message_delta", data={"text": "hey"}, cursor="7")
        self.assertFalse(event.is_terminal)
        self.assertEqual(event.text_delta, "hey")
        self.assertTrue(RunEvent(run_id="r1", event_type="run_finished").is_terminal)

    def test_approval_decision_parsing(self):
        self.assertIs(ApprovalDecision.parse("approve"), ApprovalDecision.APPROVE)
        self.assertIs(ApprovalDecision.parse("NO"), ApprovalDecision.DENY)
        with self.assertRaises(ContractError):
            ApprovalDecision.parse("maybe")
        self.assertEqual(
            ApprovalRequest(approval_id="a1", tool_name="shell").approval_id, "a1"
        )


class CorePurityTest(unittest.TestCase):
    """The core must stay platform-neutral: no provider SDK, no backend DB."""

    def _imports(self, module_name: str) -> set[str]:
        tree = ast.parse((SRC_ROOT / module_name).read_text(encoding="utf-8"))
        found: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    found.add(node.module.split(".")[0])
        return found

    def test_core_imports_are_stdlib_only(self):
        for module_name in CORE_MODULES:
            with self.subTest(module=module_name):
                offenders = self._imports(module_name) - ALLOWED_IMPORT_ROOTS
                self.assertEqual(offenders, set(), f"{module_name} imports {sorted(offenders)}")

    def test_no_platform_sdk_is_imported_by_the_core(self):
        # Provider SDK packages. The core may only import the stdlib (see the
        # allowlist test above), so none of these may appear as an import.
        sdk_roots = {
            "telegram",
            "telethon",
            "aiogram",
            "pyrogram",
            "slack_sdk",
            "slack",
            "discord",
            "discord_slash",
            "whatsapp",
            "twilio",
            "matrix",
            "mautrix",
            "signal",
        }
        for module_name in CORE_MODULES:
            with self.subTest(module=module_name):
                offenders = self._imports(module_name) & sdk_roots
                self.assertEqual(offenders, set())

    def test_no_provider_type_names_leak_into_the_core(self):
        # Concrete provider *types* are the thing the acceptance criterion bans.
        provider_types = (
            "TelegramMessage",
            "telegram.types",
            "telegram.ext",
            "CallbackQuery",
            "InputMediaPhoto",
            "slack_sdk.web",
            "discord.Message",
        )
        for module_name in CORE_MODULES:
            source = (SRC_ROOT / module_name).read_text(encoding="utf-8")
            for token in provider_types:
                with self.subTest(module=module_name, token=token):
                    self.assertNotIn(token, source)

    def test_no_core_module_references_the_backend_database_file(self):
        forbidden = "claudio" + ".db"
        for path in sorted(SRC_ROOT.glob("*.py")):
            with self.subTest(path=path.name):
                self.assertNotIn(forbidden, path.read_text(encoding="utf-8"))

    def test_httpx_is_available_for_the_http_client(self):  # pragma: no cover - env probe
        try:
            import httpx  # noqa: F401
        except ImportError:  # pragma: no cover
            self.skipTest("httpx not installed")
        self.assertTrue(True)


class ProtocolConformanceTest(unittest.IsolatedAsyncioTestCase):
    """The Protocols describe the gateway's two seams and are checkable at runtime."""

    async def test_fake_adapter_and_client_satisfy_the_protocols(self):
        from typing import AsyncIterator

        class FakeAdapter:
            platform = "telegram"
            platform_account = "bot-main"

            async def start(self) -> None: ...
            async def stop(self) -> None: ...

            def inbound(self) -> AsyncIterator[InboundMessage]:
                async def gen():
                    if False:  # pragma: no cover
                        yield InboundMessage(key(), "1", "1")

                return gen()

            async def deliver(self, message: OutboundMessage) -> DeliveryResult:
                return DeliveryResult(ok=True, delivery_key=message.delivery_key)

        class FakeClient:
            async def create_session(self, conversation, *, metadata=None): ...
            async def resume_session(self, conversation, session_id): ...
            async def submit_chat(self, session_id, message, *, idempotency_key=None): ...

            def stream_run_events(self, run_id, *, after_cursor=None):
                async def gen():
                    if False:  # pragma: no cover
                        yield RunEvent(run_id, "x")

                return gen()

            async def cancel_run(self, run_id): ...
            async def list_pending_approvals(self, *, session_id=None): ...
            async def submit_approval_decision(
                self, approval_id, decision, *, decided_by=None, reason=None
            ): ...

        self.assertIsInstance(FakeAdapter(), PlatformAdapter)
        self.assertIsInstance(FakeClient(), ClaudioClient)

        class NotAnAdapter:
            platform = "telegram"

        self.assertNotIsInstance(NotAnAdapter(), PlatformAdapter)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
