"""A second adapter that only satisfies the ``PlatformAdapter`` contract.

Nothing in the core may know what a Telegram (or Slack, or Discord) object is.
This file proves it two ways: a brand-new adapter defined here, registered only
by name through the router's adapter registry, drives a complete inbound ->
outbound turn with zero core changes; and the core modules contain no
platform-SDK imports at all.
"""

from __future__ import annotations

import ast
import pathlib
import tempfile
import unittest
from typing import AsyncIterator

from claudio_gateway.contracts import (
    DeliveryResult,
    InboundMessage,
    OutboundMessage,
    PlatformAdapter,
)

from .fakes import (
    FakeClaudioClient,
    inbound,
    make_access,
    make_router,
    make_store,
)


class CarrierPigeonAdapter:
    """Deliberately *not* a subclass of anything in the core.

    It implements exactly the ``PlatformAdapter`` protocol members and nothing
    else, which is the point: the router must be able to drive it.
    """

    def __init__(self) -> None:
        self.platform_name = "pigeon"
        self.account_name = "loft-1"
        self.delivered: list[OutboundMessage] = []
        self.start_calls = 0
        self.stop_calls = 0
        self._inbox: list[InboundMessage] = []

    @property
    def platform(self) -> str:
        return self.platform_name

    @property
    def platform_account(self) -> str:
        return self.account_name

    async def start(self) -> None:
        self.start_calls += 1

    async def stop(self) -> None:
        self.stop_calls += 1

    def queue(self, *messages: InboundMessage) -> None:
        self._inbox.extend(messages)

    def inbound(self) -> AsyncIterator[InboundMessage]:
        async def _iter() -> AsyncIterator[InboundMessage]:
            for message in list(self._inbox):
                yield message

        return _iter()

    async def deliver(self, message: OutboundMessage) -> DeliveryResult:
        self.delivered.append(message)
        return DeliveryResult(
            ok=True, delivery_key=message.delivery_key, provider_message_id="coo"
        )

    @property
    def texts(self) -> list[str]:
        return [m.payload.text for m in self.delivered if m.payload.text]


class SecondAdapterContractTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.store = make_store(self._tmp.name)
        self.addCleanup(self.store.close)
        self.client = FakeClaudioClient(final_text="Coed.")
        self.pigeon = CarrierPigeonAdapter()
        self.access = make_access(
            accounts=("loft-1",), chats={}, senders={"pigeon": ["keeper-1"]}
        )
        self.router = make_router(self.store, self.client, self.access)

    def test_registered_only_by_the_contract(self) -> None:
        self.assertIsInstance(self.pigeon, PlatformAdapter)
        self.router.register_adapter(self.pigeon)
        self.assertEqual(self.router.platforms, ("pigeon",))
        self.assertIs(self.pigeon, self.router.adapter_for(inbound(platform="pigeon", account="loft-1").conversation))

    async def test_full_inbound_to_outbound_turn(self) -> None:
        self.router.register_adapter(self.pigeon)
        await self.pigeon.start()

        message = inbound(
            text="feed the birds",
            event_id="p-1",
            platform="pigeon",
            account="loft-1",
            sender_id="keeper-1",
        )
        self.pigeon.queue(message)

        routed = []
        async for incoming in self.pigeon.inbound():
            routed.append(await self.router.handle_inbound(incoming))
        self.assertEqual(len(routed), 1, "the adapter streamed exactly one event")
        outcome = routed[0]

        self.assertTrue(outcome.acknowledged)
        self.assertTrue(outcome.authorized)
        self.assertEqual(outcome.session_id, "sess-1")
        self.assertEqual(len(self.client.chat_submissions), 1)
        self.assertEqual(self.client.chat_submissions[0][0], "sess-1")
        self.assertEqual(self.pigeon.texts, ["Coed."])
        self.assertEqual(self.pigeon.delivered[0].conversation.platform, "pigeon")
        self.assertEqual(self.pigeon.delivered[0].payload.reply_to_event_id, "p-1")

        # Run control works through the same contract-only adapter.
        status = await self.router.handle_inbound(
            inbound(text="/status", event_id="p-2", platform="pigeon", account="loft-1", sender_id="keeper-1")
        )
        self.assertIn("sess-1", status.texts[0])
        await self.pigeon.stop()
        self.assertEqual((self.pigeon.start_calls, self.pigeon.stop_calls), (1, 1))

    async def test_two_adapters_coexist_on_one_router(self) -> None:
        from .fakes import FakePlatformAdapter

        other = FakePlatformAdapter(platform="fake", account="acct-1")
        self.router.register_adapter(self.pigeon)
        self.router.register_adapter(other)
        self.assertEqual(self.router.platforms, ("fake", "pigeon"))

        access = make_access(
            accounts=("acct-1", "loft-1"),
            senders={"fake": ["user-1"], "pigeon": ["keeper-1"]},
        )
        router = make_router(self.store, self.client, access)
        router.register_adapter(self.pigeon)
        router.register_adapter(other)
        await router.handle_inbound(inbound(event_id="f-1", platform="fake", account="acct-1", sender_id="user-1"))
        await router.handle_inbound(inbound(event_id="p-9", platform="pigeon", account="loft-1", sender_id="keeper-1"))
        self.assertEqual(len(other.delivered), 1)
        self.assertEqual(len(self.pigeon.delivered), 1)


class PlatformNeutralityTest(unittest.TestCase):
    """The core must not *import* any platform SDK."""

    CORE = pathlib.Path(__file__).resolve().parents[2] / "src" / "claudio_gateway"
    CORE_MODULES = (
        "router.py",
        "interactions.py",
        "contracts.py",
        "config.py",
        "store.py",
        "delivery.py",
        "claudio_client.py",
    )
    FORBIDDEN = (
        "telegram",
        "telethon",
        "pyrogram",
        "aiogram",
        "discord",
        "slack",
        "whatsapp",
        "signal",
        "mtproto",
        "mautrix",
    )

    def _imports(self, path: pathlib.Path) -> list[str]:
        """Every imported module and symbol name in one file."""
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        found: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                found.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                # Keep the leading dots so a relative core import is visible
                # as ``.config`` rather than being mistaken for stdlib.
                prefix = "." * int(node.level or 0)
                module = f"{prefix}{node.module or ''}"
                if node.module:
                    found.append(module)
                found.extend(f"{module}.{alias.name}" for alias in node.names)
        return found

    def test_core_modules_import_no_platform_symbols(self) -> None:
        for name in self.CORE_MODULES:
            path = self.CORE / name
            self.assertTrue(path.exists(), f"missing core module {name}")
            for imported in self._imports(path):
                lowered = imported.lower()
                for token in self.FORBIDDEN:
                    self.assertNotIn(
                        token,
                        lowered,
                        f"{name} must stay platform-neutral but imports {imported!r}",
                    )

    def test_core_never_imports_the_adapters_package(self) -> None:
        for name in self.CORE_MODULES:
            for imported in self._imports(self.CORE / name):
                self.assertNotIn("adapters", imported.lower(), f"{name} imports {imported!r}")

    def test_router_and_interactions_import_only_gateway_core(self) -> None:
        allowed = {
            "__future__",
            "uuid",
            "threading",
            "dataclasses",
            "enum",
            "typing",
            "datetime",
            "ast",
            "asyncio",
            "logging",
            "time",
        }
        for name in ("router.py", "interactions.py"):
            for imported in self._imports(self.CORE / name):
                if imported.startswith("."):
                    continue  # a sibling module inside claudio_gateway
                root = imported.split(".", 1)[0]
                self.assertTrue(
                    root in allowed or root.startswith("claudio_gateway"),
                    f"{name} unexpectedly imports {imported!r}",
                )


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
