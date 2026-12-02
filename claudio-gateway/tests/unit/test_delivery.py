"""Tests for the durable outbox worker: backoff, rate limits, dead-letter, idempotency."""

from __future__ import annotations

import pathlib
import random
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from claudio_gateway.contracts import (
    ConversationKey,
    DeliveryResult,
    OutboundMessage,
    OutboundPayload,
)
from claudio_gateway.delivery import (
    OUTCOME_DEAD_LETTER,
    OUTCOME_DELIVERED,
    OUTCOME_DEFERRED_RATE_LIMIT,
    OUTCOME_RETRY,
    BackoffPolicy,
    OutboxWorker,
    PlatformRateLimiter,
)
from claudio_gateway.store import GatewayStore, OutboxState

KEY = ConversationKey("telegram", "bot-1", "42")
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def new_store() -> GatewayStore:
    return GatewayStore(pathlib.Path(tempfile.mkdtemp(prefix="gw-delivery-")) / "g.db")


def outbound(text: str, delivery_key: str, key: ConversationKey = KEY) -> OutboundMessage:
    return OutboundMessage(
        conversation=key, payload=OutboundPayload(text=text), delivery_key=delivery_key
    )


def enqueue(store: GatewayStore, message: OutboundMessage, **kw) -> int:
    """Enqueue a row that is already due at ``T0`` (the tests' frozen clock)."""
    kw.setdefault("next_attempt_at", T0)
    return store.enqueue_outbound(message, **kw)


class RecordingSender:
    """A fake platform adapter that records calls and replays scripted results."""

    def __init__(
        self,
        results: list[DeliveryResult] | None = None,
        *,
        default: DeliveryResult | None = None,
    ) -> None:
        self.calls: list[OutboundMessage] = []
        self._results = list(results or [])
        self._default = default

    def queue(self, result: DeliveryResult) -> None:
        self._results.append(result)

    async def __call__(self, message: OutboundMessage) -> DeliveryResult:
        self.calls.append(message)
        if self._results:
            return self._results.pop(0)
        if self._default is not None:
            return DeliveryResult(
                ok=self._default.ok,
                delivery_key=message.delivery_key,
                retryable=self._default.retryable,
                error=self._default.error,
            )
        return DeliveryResult(ok=True, delivery_key=message.delivery_key, provider_message_id="pm-1")


def transient(error: str = "platform 503") -> DeliveryResult:
    return DeliveryResult(ok=False, delivery_key="", retryable=True, error=error)


class BackoffPolicyTests(unittest.TestCase):
    def test_delays_grow_are_jittered_and_capped(self) -> None:
        policy = BackoffPolicy(base_seconds=1.0, multiplier=2.0, max_seconds=4.0, jitter_ratio=0.1, seed=7)
        rng = random.Random(7)
        previous = 0.0
        for attempt in range(1, 8):
            low, high = policy.bounds_for(attempt)
            delay = policy.delay_for(attempt, rng=rng)
            self.assertGreaterEqual(delay, low)
            self.assertLessEqual(delay, high)
            self.assertLessEqual(delay, policy.max_seconds)
            if attempt > 1:
                self.assertGreaterEqual(delay, previous * 0.9)
            previous = delay
        self.assertLess(policy.bounds_for(1)[1], policy.bounds_for(2)[0])
        self.assertEqual(policy.centre_for(10), 4.0)

    def test_validation(self) -> None:
        with self.assertRaises(ValueError):
            BackoffPolicy(base_seconds=0)
        with self.assertRaises(ValueError):
            BackoffPolicy(base_seconds=5, max_seconds=1)
        with self.assertRaises(ValueError):
            BackoffPolicy(jitter_ratio=1.5)


class PlatformRateLimiterTests(unittest.TestCase):
    def test_bucket_is_per_platform_and_refills(self) -> None:
        clock = {"t": 100.0}
        limiter = PlatformRateLimiter(rate_per_second=1.0, burst=1, clock=lambda: clock["t"])
        self.assertTrue(limiter.try_acquire("telegram"))
        self.assertFalse(limiter.try_acquire("telegram"))
        self.assertTrue(limiter.try_acquire("discord"))
        self.assertAlmostEqual(limiter.retry_after("telegram"), 1.0)
        clock["t"] += 2.0
        self.assertTrue(limiter.try_acquire("telegram"))


class OutboxWorkerTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_marks_delivered(self) -> None:
        store = new_store()
        enqueue(store, outbound("hello", "dk-1"))
        sender = RecordingSender()
        worker = OutboxWorker(store, deliver=sender)
        report = await worker.process_one(now=T0)
        self.assertEqual(report.outcome, OUTCOME_DELIVERED)
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(sender.calls[0].payload.text, "hello")
        self.assertEqual(store.get_outbox_by_key("dk-1").state, OutboxState.DELIVERED)
        store.close()

    async def test_transient_failures_retry_with_growing_capped_delays(self) -> None:
        store = new_store()
        enqueue(store, outbound("hi", "dk-retry"), max_attempts=8)
        sender = RecordingSender(default=transient())
        policy = BackoffPolicy(base_seconds=1.0, multiplier=2.0, max_seconds=4.0, jitter_ratio=0.1, seed=3)
        worker = OutboxWorker(store, deliver=sender, backoff=policy, max_attempts=8)

        moments = [T0]
        delays: list[float] = []
        now = T0
        for _ in range(5):
            report = await worker.process_one(now=now)
            self.assertEqual(report.outcome, OUTCOME_RETRY)
            self.assertEqual(report.state, OutboxState.FAILED.value)
            delay = report.retry_delay
            low, high = policy.bounds_for(report.attempt_count)
            self.assertGreaterEqual(delay, low)
            self.assertLessEqual(delay, high)
            self.assertLessEqual(delay, policy.max_seconds)
            delays.append(delay)
            row = store.get_outbox_by_key("dk-retry")
            self.assertEqual(row.state, OutboxState.FAILED)
            due = datetime.fromisoformat(row.next_attempt_at)
            self.assertAlmostEqual((due - now).total_seconds(), delay, places=3)
            moments.append(due)
            now = due
        self.assertEqual(len(sender.calls), 5)
        self.assertLess(delays[0], delays[1])
        self.assertLess(delays[1], delays[2])
        self.assertLessEqual(delays[-1], 4.0)
        store.close()

    async def test_row_is_not_due_before_the_backoff_elapses(self) -> None:
        store = new_store()
        enqueue(store, outbound("hi", "dk-wait"), max_attempts=5)
        sender = RecordingSender([transient()])
        worker = OutboxWorker(
            store, deliver=sender, backoff=BackoffPolicy(base_seconds=30.0, max_seconds=30.0, jitter_ratio=0.0)
        )
        await worker.process_one(now=T0)
        self.assertIsNone(await worker.process_one(now=T0 + timedelta(seconds=10)))
        self.assertEqual(len(sender.calls), 1)
        store.close()

    async def test_max_attempts_dead_letters_with_queryable_reason(self) -> None:
        store = new_store()
        enqueue(store, outbound("hi", "dk-dead"), max_attempts=3)
        sender = RecordingSender(default=transient())
        worker = OutboxWorker(store, deliver=sender, max_attempts=3)
        now = T0
        outcomes = []
        for _ in range(4):
            report = await worker.process_one(now=now)
            outcomes.append(None if report is None else report.outcome)
            if report is not None and report.next_attempt_at:
                now = report.next_attempt_at
        self.assertEqual(outcomes, [OUTCOME_RETRY, OUTCOME_RETRY, OUTCOME_DEAD_LETTER, None])
        self.assertEqual(len(sender.calls), 3)
        row = store.get_outbox_by_key("dk-dead")
        self.assertEqual(row.state, OutboxState.DEAD_LETTER)
        self.assertIn("platform 503", row.last_error)
        dead = worker.dead_letters()
        self.assertEqual(len(dead), 1)
        self.assertEqual(dead[0]["delivery_key"], "dk-dead")
        self.assertEqual(dead[0]["attempts"], 3)
        self.assertIn("dead lettered", dead[0]["reason"])
        self.assertEqual([r.delivery_key for r in store.dead_letters()], ["dk-dead"])
        store.close()

    async def test_permanent_failure_dead_letters_immediately(self) -> None:
        store = new_store()
        enqueue(store, outbound("hi", "dk-perm"), max_attempts=9)
        sender = RecordingSender(
            [DeliveryResult(ok=False, delivery_key="dk-perm", retryable=False, error="bad chat id")]
        )
        worker = OutboxWorker(store, deliver=sender, max_attempts=9)
        report = await worker.process_one(now=T0)
        self.assertEqual(report.outcome, OUTCOME_DEAD_LETTER)
        self.assertEqual(len(sender.calls), 1)
        self.assertIn("permanent failure", report.error)
        self.assertEqual(store.get_outbox_by_key("dk-perm").state, OutboxState.DEAD_LETTER)
        store.close()

    async def test_repeated_delivery_key_is_sent_once(self) -> None:
        store = new_store()
        first = enqueue(store, outbound("dup", "dk-dup"))
        second = enqueue(store, outbound("dup", "dk-dup"))
        self.assertEqual(first, second)
        sender = RecordingSender()
        worker = OutboxWorker(store, deliver=sender)
        summary = await worker.drain(now=T0)
        self.assertEqual(summary.delivered, 1)
        summary2 = await worker.drain(now=T0)
        self.assertEqual(summary2.reports, [])
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(store.get_outbox_by_key("dk-dup").state, OutboxState.DELIVERED)
        store.close()

    async def test_delivery_key_not_resent_after_requeue(self) -> None:
        store = new_store()
        row_id = enqueue(store, outbound("dup", "dk-once"))
        sender = RecordingSender()
        worker = OutboxWorker(store, deliver=sender)
        await worker.process_one(now=T0)
        self.assertEqual(len(sender.calls), 1)
        self.assertIn("dk-once", worker.delivered_keys())
        # Re-enqueueing a key that already went out returns the same delivered
        # row, and a delivered row is never claimed again.
        self.assertEqual(enqueue(store, outbound("dup", "dk-once")), row_id)
        self.assertIsNone(await worker.process_one(now=T0))
        self.assertEqual(len(sender.calls), 1)
        self.assertEqual(store.get_outbox_by_key("dk-once").state, OutboxState.DELIVERED)
        store.close()

    async def test_rate_limiter_defers_without_burning_attempts(self) -> None:
        store = new_store()
        enqueue(store, outbound("a", "dk-a"))
        enqueue(store, outbound("b", "dk-b"))
        sender = RecordingSender()
        limiter = PlatformRateLimiter(rate_per_second=1.0, burst=1, clock=lambda: 5.0)
        worker = OutboxWorker(store, deliver=sender, rate_limiter=limiter)
        summary = await worker.drain(now=T0, max_items=2)
        self.assertEqual(summary.delivered, 1)
        self.assertEqual(summary.deferred, 1)
        self.assertEqual(len(sender.calls), 1)
        deferred = store.get_outbox_by_key("dk-b")
        self.assertEqual(deferred.state, OutboxState.PENDING)
        self.assertEqual(deferred.attempt_count, 0)
        self.assertIn("rate limit", deferred.last_error)
        report = summary.reports[-1]
        self.assertEqual(report.outcome, OUTCOME_DEFERRED_RATE_LIMIT)
        self.assertIsNotNone(report.next_attempt_at)
        store.close()

    async def test_rate_limiter_is_per_platform(self) -> None:
        store = new_store()
        tg = ConversationKey("telegram", "bot-1", "1")
        dc = ConversationKey("discord", "bot-1", "2")
        enqueue(store, outbound("tg", "dk-tg", tg))
        enqueue(store, outbound("dc", "dk-dc", dc))
        sender = RecordingSender()
        limiter = PlatformRateLimiter(rate_per_second=1.0, burst=1, clock=lambda: 9.0)
        worker = OutboxWorker(store, deliver=sender, rate_limiter=limiter)
        summary = await worker.drain(now=T0, max_items=2)
        self.assertEqual(summary.delivered, 2)
        self.assertEqual(summary.deferred, 0)
        store.close()

    async def test_drain_processes_every_due_row(self) -> None:
        store = new_store()
        for index in range(3):
            enqueue(store, outbound(f"m{index}", f"dk-{index}"))
        sender = RecordingSender()
        worker = OutboxWorker(store, deliver=sender)
        summary = await worker.drain(now=T0)
        self.assertEqual(summary.delivered, 3)
        self.assertEqual(len(sender.calls), 3)
        store.close()

    async def test_expired_lease_is_requeued_before_claiming(self) -> None:
        store = new_store()
        enqueue(store, outbound("crash", "dk-crash"), max_attempts=2)
        store.claim_next_outbox(now=T0, lease_seconds=1.0)
        sender = RecordingSender()
        worker = OutboxWorker(store, deliver=sender, lease_seconds=1.0, max_attempts=2)
        report = await worker.process_one(now=T0 + timedelta(seconds=5))
        self.assertEqual(report.outcome, OUTCOME_DELIVERED)
        store.close()


if __name__ == "__main__":
    unittest.main()
