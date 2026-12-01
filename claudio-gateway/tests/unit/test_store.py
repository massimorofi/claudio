"""Gateway-owned SQLite store: idempotency, bindings, outbox, SSE cursors."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from claudio_gateway.config import DatabaseSettings, load_config
from claudio_gateway.contracts import ConversationKey, InboundMessage, OutboundMessage
from claudio_gateway.store import (
    GatewayStore,
    OutboxState,
    StoreConflict,
    StoreError,
)

BACKEND_DB_NAME = "claudio" + ".db"


def key(chat: str = "1000", thread: str | None = None, account: str = "bot-main") -> ConversationKey:
    return ConversationKey("telegram", account, chat, thread)


def inbound(event_id: str = "42", chat: str = "1000", thread: str | None = None) -> InboundMessage:
    return InboundMessage(
        conversation=key(chat, thread),
        event_id=event_id,
        sender_id="555",
        text="hi",
    )


def outbound(delivery_key: str = "deliv-1", chat: str = "1000", thread: str | None = None) -> OutboundMessage:
    return OutboundMessage.for_text(key(chat, thread), "hello", delivery_key=delivery_key)


class StorePathTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_db_lives_under_the_configured_gateway_path(self):
        toml = self.root / "gateway.toml"
        toml.write_text(
            f"""
[claudio]
base_url = "http://localhost:8000"
token = "bearer-x"

[[adapters]]
platform = "telegram"
account = "bot-main"
token = "bot-x"

[access]
allowed_platform_accounts = ["bot-main"]
allowed_chat_ids = {{ telegram = ["1"] }}

[database]
data_dir = "{self.root / 'gw-data'}"
""",
            encoding="utf-8",
        )
        settings = load_config(toml, env={})
        store = GatewayStore.from_settings(settings)
        self.addCleanup(store.close)
        self.assertEqual(store.db_path, settings.database.db_path)
        self.assertTrue(store.db_path.is_file())
        self.assertTrue(
            str(store.db_path).startswith(str(settings.database.data_dir)),
            "gateway DB must sit under the configured gateway data dir",
        )
        self.assertNotEqual(store.db_path.name, BACKEND_DB_NAME)
        # from_settings also accepts the DatabaseSettings slice directly.
        other = GatewayStore.from_settings(DatabaseSettings(self.root, self.root / "gw.db"))
        self.addCleanup(other.close)
        self.assertEqual(other.db_path, self.root / "gw.db")

    def test_store_refuses_to_open_the_backend_database(self):
        with self.assertRaises(StoreError):
            GatewayStore(self.root / BACKEND_DB_NAME)
        self.assertFalse((self.root / BACKEND_DB_NAME).exists())

    def test_no_store_source_code_opens_the_backend_database(self):
        import claudio_gateway.store as store_module

        source_root = Path(store_module.__file__).resolve().parent
        for path in sorted(source_root.glob("*.py")):
            with self.subTest(module=path.name):
                self.assertNotIn(BACKEND_DB_NAME, path.read_text(encoding="utf-8"))


class ConversationMappingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = GatewayStore(Path(self.tmp.name) / "gw.db")
        self.addCleanup(self.store.close)

    def test_reupsert_returns_the_previously_stored_session_id(self):
        first = self.store.bind_session(key("1000"), "session-original")
        self.assertEqual(first, "session-original")
        again = self.store.bind_session(key("1000"), "session-different")
        self.assertEqual(again, "session-original")
        self.assertEqual(self.store.get_session_id(key("1000")), "session-original")
        # Blank/None thread ids are the same conversation, so the same session.
        self.assertEqual(self.store.bind_session(key("1000", None), "s"), "session-original")
        self.assertEqual(self.store.bind_session(key("1000", ""), "s"), "session-original")
        with self.assertRaises(StoreConflict):
            self.store.bind_session(key("1000"), "session-different", allow_existing=False)

    def test_different_chats_and_threads_never_share_a_session(self):
        bindings = {
            key("1000"): "session-main",
            key("1001"): "session-other-chat",
            key("1000", "3"): "session-thread-3",
            key("1000", "4"): "session-thread-4",
            key("1000", account="bot-b"): "session-other-account",
        }
        for conversation, session_id in bindings.items():
            self.assertEqual(self.store.bind_session(conversation, session_id), session_id)
        stored = [m.session_id for m in self.store.list_conversations()]
        self.assertEqual(len(stored), len(bindings))
        self.assertEqual(len(set(stored)), len(bindings), "each conversation has its own session")
        for conversation, session_id in bindings.items():
            self.assertEqual(self.store.get_session_id(conversation), session_id)
        # A session id cannot be reused by a second conversation.
        with self.assertRaises(StoreConflict):
            self.store.bind_session(key("2000"), "session-main")
        self.assertEqual(self.store.get_session_id(key("2000")), None)
        self.assertTrue(self.store.unbind_conversation(key("1001")))
        self.assertIsNone(self.store.get_session_id(key("1001")))

    def test_binding_requires_a_session_id(self):
        with self.assertRaises(StoreError):
            self.store.bind_session(key("1000"), "   ")


class InboundReceiptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = GatewayStore(Path(self.tmp.name) / "gw.db")
        self.addCleanup(self.store.close)

    def test_duplicate_inbound_event_id_is_detected(self):
        self.assertEqual(self.store.record_inbound(inbound("42")), "inserted")
        self.assertEqual(self.store.record_inbound(inbound("42")), "duplicate")
        self.assertTrue(self.store.has_inbound("telegram", "bot-main", "42"))
        self.assertEqual(self.store.count_inbound(), 1)
        # Same event id on another account is a different event.
        self.assertEqual(
            self.store.record_inbound(
                platform="telegram",
                platform_account="bot-b",
                inbound_event_id="42",
            ),
            "inserted",
        )
        self.assertEqual(self.store.count_inbound(), 2)

    def test_duplicate_raises_integrity_error_in_strict_mode(self):
        self.assertEqual(self.store.record_inbound(inbound("77")), "inserted")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.record_inbound(inbound("77"), strict=True)
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.record_inbound(
                platform="telegram",
                platform_account="bot-main",
                inbound_event_id="77",
                strict=True,
            )

    def test_receipts_can_be_purged_by_age(self):
        self.store.record_inbound(inbound("1"))
        removed = self.store.purge_inbound_older_than(datetime.now(timezone.utc) + timedelta(days=1))
        self.assertEqual(removed, 1)
        self.assertEqual(self.store.count_inbound(), 0)


class OutboxTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = GatewayStore(Path(self.tmp.name) / "gw.db")
        self.addCleanup(self.store.close)

    def test_enqueue_is_idempotent_on_delivery_key(self):
        first = self.store.enqueue_outbound(outbound("deliv-1"))
        second = self.store.enqueue_outbound(outbound("deliv-1"))
        self.assertEqual(first, second)
        self.assertEqual(len(self.store.list_outbox()), 1)

    def test_pending_in_progress_failed_dead_letter(self):
        row_id = self.store.enqueue_outbound(outbound("deliv-9"), max_attempts=2)
        self.assertEqual(self.store.outbox_state(row_id), OutboxState.PENDING)
        # One clock for the whole walk, so backoff deadlines are unambiguous.
        t0 = datetime.now(timezone.utc)

        claimed = self.store.claim_next_outbox(now=t0)
        self.assertIsNotNone(claimed)
        self.assertEqual(claimed.id, row_id)
        self.assertEqual(claimed.state, OutboxState.IN_PROGRESS)
        self.assertEqual(claimed.attempt_count, 1)

        failed = self.store.mark_outbox_failed(
            row_id, "platform 502", backoff_base_seconds=30, now=t0
        )
        self.assertEqual(failed.state, OutboxState.FAILED)
        self.assertEqual(failed.last_error, "platform 502")
        self.assertIsNotNone(failed.next_attempt_at)

        # Not due yet: the backoff must be respected.
        self.assertIsNone(self.store.claim_next_outbox(now=t0))
        later = t0 + timedelta(seconds=31)
        self.assertEqual(self.store.requeue_due_outbox(now=later), 1)
        retry = self.store.claim_next_outbox(now=later)
        self.assertIsNotNone(retry)
        self.assertEqual(retry.state, OutboxState.IN_PROGRESS)
        self.assertEqual(retry.attempt_count, 2)

        dead = self.store.mark_outbox_failed(row_id, "still failing", now=later)
        self.assertEqual(dead.state, OutboxState.DEAD_LETTER)
        self.assertTrue(dead.terminal)
        self.assertEqual([r.id for r in self.store.dead_letters()], [row_id])
        # Dead-lettering is terminal.
        with self.assertRaises(StoreError):
            self.store.transition_outbox(row_id, OutboxState.PENDING)

    def test_successful_delivery_and_illegal_transitions(self):
        row_id = self.store.enqueue_outbound(outbound("deliv-ok"))
        self.store.claim_next_outbox()
        delivered = self.store.mark_outbox_delivered(row_id)
        self.assertEqual(delivered.state, OutboxState.DELIVERED)
        self.assertTrue(delivered.terminal)
        with self.assertRaises(StoreError):
            self.store.mark_outbox_delivered(row_id)
        with self.assertRaises(StoreError):
            self.store.transition_outbox(999, OutboxState.IN_PROGRESS)
        with self.assertRaises(StoreError):
            self.store.transition_outbox(row_id, "bogus")

    def test_expired_leases_return_to_failed(self):
        row_id = self.store.enqueue_outbound(outbound("deliv-lease"))
        self.store.claim_next_outbox(lease_seconds=1.0)
        later = datetime.now(timezone.utc) + timedelta(minutes=1)
        self.assertEqual(self.store.requeue_expired_leases(now=later), 1)
        self.assertEqual(self.store.outbox_state(row_id), OutboxState.FAILED)

    def test_outbox_row_exposes_its_conversation_key(self):
        row_id = self.store.enqueue_outbound(outbound("deliv-key", "1000", "3"))
        row = self.store.get_outbox_by_key("deliv-key")
        self.assertEqual(row.id, row_id)
        self.assertEqual(row.key, key("1000", "3"))
        self.assertEqual(row.payload["text"], "hello")


class RunCursorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = GatewayStore(Path(self.tmp.name) / "gw.db")
        self.addCleanup(self.store.close)

    def test_sse_cursor_round_trips_and_updates(self):
        self.assertIsNone(self.store.get_run_cursor("run-1"))
        self.store.set_run_cursor("run-1", "17", session_id="session-main")
        self.assertEqual(self.store.get_run_cursor("run-1"), "17")
        self.store.set_run_cursor("run-1", 42)
        self.assertEqual(self.store.get_run_cursor("run-1"), "42")
        self.store.set_run_cursor("run-2", "1")
        self.assertEqual(self.store.get_run_cursor("run-2"), "1")
        self.assertTrue(self.store.clear_run_cursor("run-1"))
        self.assertIsNone(self.store.get_run_cursor("run-1"))
        self.assertEqual(self.store.get_run_cursor("run-2"), "1")
        self.assertFalse(self.store.clear_run_cursor("run-1"))
        with self.assertRaises(StoreError):
            self.store.set_run_cursor("", "1")

    def test_cursor_survives_reopening_the_same_file(self):
        path = Path(self.tmp.name) / "reopen.db"
        store = GatewayStore(path)
        store.set_run_cursor("run-x", "99", session_id="s")
        store.bind_session(key("1000", "3"), "session-x")
        store.close()
        reopened = GatewayStore(path)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.get_run_cursor("run-x"), "99")
        self.assertEqual(reopened.get_session_id(key("1000", "3")), "session-x")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
