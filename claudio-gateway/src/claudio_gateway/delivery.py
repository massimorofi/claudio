"""Durable outbox delivery worker.

The gateway never sends to a chat platform inline: it enqueues an
:class:`~claudio_gateway.contracts.OutboundMessage` in the SQLite outbox and
this module drains it. Durability comes from the store (rows survive a restart,
a crash mid-delivery, and a dead worker via lease expiry); this module adds the
*policy*:

* bounded exponential backoff with jitter between attempts,
* a per-platform token-bucket rate limiter that never burns an attempt,
* a hard ``max_attempts`` after which the row moves to ``dead_letter`` with a
  reason an operator can query,
* idempotency per delivery key, so a key is handed to the platform once.

The worker is transport-agnostic: it is given an ``async deliver(message) ->
DeliveryResult`` callable (a platform adapter in production, a fake in tests).
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable, Mapping, Sequence

from .contracts import DeliveryResult, OutboundMessage, OutboundPayload, MediaRef
from .store import GatewayStore, OutboxRow, OutboxState

__all__ = [
    "BackoffPolicy",
    "PlatformRateLimiter",
    "AttemptReport",
    "WorkerSummary",
    "OutboxWorker",
    "OUTCOME_DELIVERED",
    "OUTCOME_RETRY",
    "OUTCOME_DEAD_LETTER",
    "OUTCOME_DEFERRED_RATE_LIMIT",
    "OUTCOME_ALREADY_DELIVERED",
    "OUTCOME_NOTHING_DUE",
]


def _utc(moment: datetime | None = None) -> datetime:
    if moment is None:
        return datetime.now(timezone.utc)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


# --- backoff -----------------------------------------------------------------
@dataclass(frozen=True)
class BackoffPolicy:
    """Bounded exponential backoff with jitter.

    For attempt ``n`` (1-based) the window is centred on
    ``min(max_seconds, base_seconds * multiplier ** (n - 1))`` and widened by
    ``±jitter_ratio``. The drawn delay is then clamped to ``max_seconds``, so a
    delay is always inside ``[centre * (1 - jitter), min(centre * (1 + jitter),
    max_seconds)]`` and never exceeds the cap.
    """

    base_seconds: float = 1.0
    multiplier: float = 2.0
    max_seconds: float = 60.0
    jitter_ratio: float = 0.2
    seed: int | None = None

    def __post_init__(self) -> None:
        if self.base_seconds <= 0:
            raise ValueError("base_seconds must be > 0")
        if self.multiplier < 1:
            raise ValueError("multiplier must be >= 1")
        if self.max_seconds < self.base_seconds:
            raise ValueError("max_seconds must be >= base_seconds")
        if not 0.0 <= self.jitter_ratio < 1.0:
            raise ValueError("jitter_ratio must be in [0, 1)")

    def _rng(self) -> random.Random:
        return random.Random(self.seed)

    def centre_for(self, attempt: int) -> float:
        """The un-jittered delay for a 1-based attempt number."""
        exponent = max(int(attempt), 1) - 1
        return min(float(self.max_seconds), float(self.base_seconds) * (self.multiplier ** exponent))

    def bounds_for(self, attempt: int) -> tuple[float, float]:
        """Inclusive ``(low, high)`` the drawn delay must fall inside."""
        centre = self.centre_for(attempt)
        low = centre * (1.0 - self.jitter_ratio)
        high = min(centre * (1.0 + self.jitter_ratio), float(self.max_seconds))
        return (low, max(low, high))

    def delay_for(self, attempt: int, *, rng: random.Random | None = None) -> float:
        """Draw a jittered, capped delay for the given 1-based attempt."""
        low, high = self.bounds_for(attempt)
        if high <= low:
            return max(0.0, low)
        value = (rng or self._rng()).uniform(low, high)
        return min(value, float(self.max_seconds))


# --- rate limiting -----------------------------------------------------------
class PlatformRateLimiter:
    """Token bucket per platform key.

    ``rate_per_second`` refills the bucket and ``burst`` caps its depth. A
    denial is a scheduling decision, not a delivery attempt, so the worker gives
    the row back to the store untouched and retries when tokens are expected.
    """

    def __init__(
        self,
        *,
        rate_per_second: float,
        burst: int = 1,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if rate_per_second <= 0:
            raise ValueError("rate_per_second must be > 0")
        if burst < 1:
            raise ValueError("burst must be >= 1")
        self.rate_per_second = float(rate_per_second)
        self.burst = int(burst)
        self._clock = clock
        self._tokens: dict[str, float] = {}
        self._last: dict[str, float] = {}

    def _refill(self, key: str) -> float:
        now = float(self._clock())
        tokens = self._tokens.get(key, float(self.burst))
        elapsed = max(0.0, now - self._last.get(key, now))
        tokens = min(float(self.burst), tokens + elapsed * self.rate_per_second)
        self._tokens[key] = tokens
        self._last[key] = now
        return tokens

    def available(self, key: str) -> float:
        return self._refill(key)

    def try_acquire(self, key: str, tokens: float = 1.0) -> bool:
        """Take ``tokens`` for ``key`` if the bucket has them."""
        if self._refill(key) >= tokens:
            self._tokens[key] = self._tokens[key] - tokens
            return True
        return False

    def retry_after(self, key: str, tokens: float = 1.0) -> float:
        """Seconds until ``tokens`` will be available for ``key``."""
        missing = max(0.0, tokens - self._refill(key))
        if missing <= 0:
            return 0.0
        return missing / self.rate_per_second


# --- reports -----------------------------------------------------------------
OUTCOME_DELIVERED = "delivered"
OUTCOME_RETRY = "retry"
OUTCOME_DEAD_LETTER = "dead_letter"
OUTCOME_DEFERRED_RATE_LIMIT = "deferred_rate_limit"
OUTCOME_ALREADY_DELIVERED = "already_delivered"
OUTCOME_NOTHING_DUE = "nothing_due"


@dataclass(frozen=True)
class AttemptReport:
    """What happened to one outbox row in one worker pass."""

    outcome: str
    delivery_key: str
    outbox_id: int | None = None
    platform: str | None = None
    attempt_count: int = 0
    max_attempts: int = 0
    retry_delay: float | None = None
    next_attempt_at: datetime | None = None
    error: str | None = None
    state: str | None = None

    @property
    def delivered(self) -> bool:
        return self.outcome == OUTCOME_DELIVERED

    @property
    def dead(self) -> bool:
        return self.outcome == OUTCOME_DEAD_LETTER


@dataclass
class WorkerSummary:
    """Aggregate of a :meth:`OutboxWorker.drain` run."""

    reports: list[AttemptReport] = field(default_factory=list)

    def count(self, outcome: str) -> int:
        return sum(1 for report in self.reports if report.outcome == outcome)

    @property
    def delivered(self) -> int:
        return self.count(OUTCOME_DELIVERED)

    @property
    def retried(self) -> int:
        return self.count(OUTCOME_RETRY)

    @property
    def dead_lettered(self) -> int:
        return self.count(OUTCOME_DEAD_LETTER)

    @property
    def deferred(self) -> int:
        return self.count(OUTCOME_DEFERRED_RATE_LIMIT)


# --- worker -------------------------------------------------------------------
class OutboxWorker:
    """Drains the durable outbox with retries, rate limits and a dead-letter.

    ``deliver`` is awaited with the reconstructed :class:`OutboundMessage` and
    must return a :class:`DeliveryResult`. ``ok=False`` with ``retryable=True``
    schedules another attempt after a jittered backoff; ``retryable=False``
    dead-letters immediately; exhausting ``max_attempts`` dead-letters with a
    reason that includes the last error.
    """

    def __init__(
        self,
        store: GatewayStore,
        *,
        deliver: Callable[[OutboundMessage], Awaitable[DeliveryResult]],
        backoff: BackoffPolicy | None = None,
        rate_limiter: PlatformRateLimiter | None = None,
        max_attempts: int = 5,
        lease_seconds: float = 60.0,
        poll_interval_seconds: float = 1.0,
        sleep: Callable[[float], Awaitable[Any]] | None = None,
    ) -> None:
        if max_attempts < 1:
            raise ValueError("max_attempts must be >= 1")
        self.store = store
        self._deliver = deliver
        self.backoff = backoff or BackoffPolicy()
        self.rate_limiter = rate_limiter
        self.max_attempts = int(max_attempts)
        self.lease_seconds = float(lease_seconds)
        self.poll_interval_seconds = float(poll_interval_seconds)
        self._sleep = sleep
        self._sent_keys: set[str] = set()
        self.recent_delays: list[float] = []

    # -- public API ----------------------------------------------------------
    async def process_one(
        self, *, now: datetime | None = None, platform: str | None = None
    ) -> AttemptReport | None:
        """Claim and attempt at most one due row. ``None`` when nothing is due."""
        moment = _utc(now)
        self.store.requeue_expired_leases(now=moment)
        row = self.store.claim_next_outbox(
            now=moment, lease_seconds=self.lease_seconds, platform=platform
        )
        if row is None:
            return None
        return await self._attempt(row, moment)

    async def drain(
        self, *, max_items: int | None = None, now: datetime | None = None
    ) -> WorkerSummary:
        """Process due rows until none are ready (or ``max_items`` is reached)."""
        summary = WorkerSummary()
        processed = 0
        while max_items is None or processed < max_items:
            report = await self.process_one(now=now)
            if report is None:
                break
            summary.reports.append(report)
            processed += 1
            if report.outcome == OUTCOME_DEFERRED_RATE_LIMIT:
                break
        return summary

    async def run_forever(self, *, should_stop: Callable[[], bool], now: Callable[[], datetime] | None = None) -> int:
        """Poll loop for a long-running worker; returns the number of passes."""
        passes = 0
        while not should_stop():
            summary = await self.drain(now=now() if now else None)
            passes += 1
            if not summary.reports and self._sleep is not None:
                await self._sleep(self.poll_interval_seconds)
        return passes

    def dead_letters(self) -> list[dict[str, Any]]:
        """Operator-visible dead letters with a queryable reason per row."""
        return [
            {
                "outbox_id": row.id,
                "delivery_key": row.delivery_key,
                "platform": row.platform,
                "attempts": row.attempt_count,
                "max_attempts": row.max_attempts,
                "reason": row.last_error or "unknown",
                "dead_lettered_at": row.updated_at,
            }
            for row in self.store.dead_letters()
        ]

    def delivered_keys(self) -> frozenset[str]:
        return frozenset(self._sent_keys)

    # -- internals -----------------------------------------------------------
    async def _attempt(self, row: OutboxRow, moment: datetime) -> AttemptReport:
        # Idempotency: a delivery key is handed to the platform exactly once,
        # even if the row is somehow re-claimed or re-enqueued.
        if row.delivery_key in self._sent_keys or row.state is OutboxState.DELIVERED:
            self.store.mark_outbox_delivered(row.id, now=moment)
            return AttemptReport(
                OUTCOME_ALREADY_DELIVERED,
                row.delivery_key,
                outbox_id=row.id,
                platform=row.platform,
                attempt_count=row.attempt_count,
                max_attempts=row.max_attempts,
                state=OutboxState.DELIVERED.value,
            )

        if self.rate_limiter is not None and not self.rate_limiter.try_acquire(row.platform):
            wait = self.rate_limiter.retry_after(row.platform)
            released = self.store.release_outbox(
                row.id, next_attempt_at=moment + timedelta(seconds=wait), now=moment,
                error="rate limit: no platform budget",
            )
            return AttemptReport(
                OUTCOME_DEFERRED_RATE_LIMIT,
                row.delivery_key,
                outbox_id=row.id,
                platform=row.platform,
                attempt_count=released.attempt_count,
                max_attempts=released.max_attempts,
                retry_delay=wait,
                next_attempt_at=moment + timedelta(seconds=wait),
                error="rate limit: no platform budget",
                state=released.state.value,
            )

        result = await self._deliver(self.message_from_row(row))
        return self._record(row, result, moment)

    def _record(self, row: OutboxRow, result: DeliveryResult, moment: datetime) -> AttemptReport:
        if result is None or getattr(result, "ok", False):
            self._sent_keys.add(row.delivery_key)
            self.store.mark_outbox_delivered(row.id, now=moment)
            return AttemptReport(
                OUTCOME_DELIVERED,
                row.delivery_key,
                outbox_id=row.id,
                platform=row.platform,
                attempt_count=row.attempt_count,
                max_attempts=row.max_attempts,
                state=OutboxState.DELIVERED.value,
            )

        error = (result.error or "delivery failed")[:500]
        attempts = int(row.attempt_count)
        limit = min(int(row.max_attempts or 0), self.max_attempts) or self.max_attempts
        retryable = bool(result.retryable) and attempts < limit

        if not retryable:
            reason = (
                f"dead lettered after {attempts} attempt(s): {error}"
                if bool(result.retryable)
                else f"dead lettered (permanent failure): {error}"
            )
            dead = self.store.transition_outbox(
                row.id, OutboxState.DEAD_LETTER, error=reason, now=moment
            )
            return AttemptReport(
                OUTCOME_DEAD_LETTER,
                row.delivery_key,
                outbox_id=row.id,
                platform=row.platform,
                attempt_count=dead.attempt_count,
                max_attempts=dead.max_attempts,
                error=reason,
                state=dead.state.value,
            )

        delay = self.backoff.delay_for(attempts)
        self.recent_delays.append(delay)
        due = moment + timedelta(seconds=delay)
        failed = self.store.transition_outbox(
            row.id, OutboxState.FAILED, error=error, next_attempt_at=due, now=moment
        )
        return AttemptReport(
            OUTCOME_RETRY,
            row.delivery_key,
            outbox_id=row.id,
            platform=row.platform,
            attempt_count=failed.attempt_count,
            max_attempts=failed.max_attempts,
            retry_delay=delay,
            next_attempt_at=due,
            error=error,
            state=failed.state.value,
        )

    @staticmethod
    def message_from_row(row: OutboxRow) -> OutboundMessage:
        """Rebuild the outbound message the adapter must send."""
        payload = dict(row.payload or {})
        media = tuple(
            MediaRef(
                kind=str(item.get("kind") or "file"),
                uri=str(item.get("uri") or ""),
                metadata={k: v for k, v in item.items() if k not in ("kind", "uri")},
            )
            for item in payload.get("media") or ()
            if isinstance(item, Mapping)
        )
        body = OutboundPayload(
            text=payload.get("text"),
            media_refs=media,
            reply_to_event_id=payload.get("reply_to_event_id"),
            format=payload.get("format") or "plain",
        )
        return OutboundMessage(
            conversation=row.key, payload=body, delivery_key=row.delivery_key
        )
