"""Pending approval / clarification interactions and their callback binding.

A *pending interaction* is something the gateway asked the user for: either a
tool-approval decision (Claudio's ``approval_required`` event) or a
clarification question.  Every pending interaction is bound to the triple

``(conversation key, pending request id, originating message id)``

so a callback must arrive from the *same* conversation and — when the platform
tells us which message the callback belongs to — for the *same* originating
message.  Anything else (a stale prompt from a dead run, a replayed button
press, a copy pasted into another chat) is rejected before any Claudio call.

Claudio exposes no clarification-specific endpoint or event: a clarification
question simply arrives as the run's final assistant text.  The gateway
therefore records the question here and treats the *next reply from the same
conversation* as the answer (see ``router.py``).

This module is platform-neutral: it imports nothing from any chat SDK.
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Mapping

from .contracts import ApprovalDecision, ConversationKey, InboundMessage

__all__ = [
    "INTERACTION_METADATA_KEY",
    "InteractionKind",
    "PendingInteraction",
    "InteractionCallback",
    "InteractionRegistry",
    "interaction_from_inbound",
]

#: ``InboundMessage.metadata`` key an adapter uses to surface a button/menu
#: callback as an ordinary inbound message.  The value is a mapping with
#: ``kind``/``request_id`` and, for approvals, ``decision``.
INTERACTION_METADATA_KEY = "claudio_interaction"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _text(value: object) -> str:
    return "" if value is None else str(value).strip()


class InteractionKind(str, Enum):
    """What the gateway is waiting on."""

    APPROVAL = "approval"
    CLARIFICATION = "clarification"

    @classmethod
    def parse(cls, value: object) -> "InteractionKind":
        if isinstance(value, cls):
            return value
        text = _text(value).lower()
        if text in ("approval", "approve", "tool", "tool_approval"):
            return cls.APPROVAL
        if text in ("clarification", "clarify", "question"):
            return cls.CLARIFICATION
        raise ValueError(f"unknown interaction kind {value!r}")


@dataclass(frozen=True, slots=True)
class PendingInteraction:
    """One outstanding question the gateway asked a specific conversation."""

    kind: InteractionKind
    request_id: str
    conversation_key: str
    originating_message_id: str = ""
    session_id: str | None = None
    run_id: str | None = None
    approval_id: str | None = None
    question: str | None = None
    tool_name: str | None = None
    created_at: datetime = field(default_factory=_now)
    expires_at: datetime | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", InteractionKind.parse(self.kind))
        object.__setattr__(self, "request_id", _text(self.request_id))
        object.__setattr__(self, "conversation_key", _text(self.conversation_key))
        object.__setattr__(self, "originating_message_id", _text(self.originating_message_id))
        if not self.request_id:
            raise ValueError("request_id is required")
        if not self.conversation_key:
            raise ValueError("conversation_key is required")

    @property
    def expired(self) -> bool:
        return self.expires_at is not None and _now() >= self.expires_at

    def binding_error(
        self,
        *,
        conversation: ConversationKey | str | None = None,
        originating_message_id: str | None = None,
    ) -> str | None:
        """``None`` when the callback matches this pending record.

        A non-``None`` return explains why the callback must be rejected; the
        caller turns it into an outcome reason and never reaches Claudio.
        """
        if conversation is not None:
            wanted = conversation if isinstance(conversation, str) else conversation.canonical
            if _text(wanted) != self.conversation_key:
                return "conversation_mismatch"
        if originating_message_id not in (None, ""):
            if self.originating_message_id and _text(originating_message_id) != self.originating_message_id:
                return "origin_mismatch"
        return None


@dataclass(frozen=True, slots=True)
class InteractionCallback:
    """A user's answer to a pending interaction, already normalised."""

    kind: InteractionKind
    request_id: str
    conversation: ConversationKey
    decision: ApprovalDecision | None = None
    answer: str | None = None
    sender_id: str = ""
    message_id: str | None = None
    originating_message_id: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", InteractionKind.parse(self.kind))
        object.__setattr__(self, "request_id", _text(self.request_id))
        if not isinstance(self.conversation, ConversationKey):
            raise ValueError("InteractionCallback.conversation must be a ConversationKey")
        if self.decision is not None:
            object.__setattr__(self, "decision", ApprovalDecision.parse(self.decision))
        object.__setattr__(self, "sender_id", _text(self.sender_id))
        object.__setattr__(
            self, "originating_message_id", _text(self.originating_message_id) or None
        )
        object.__setattr__(self, "message_id", _text(self.message_id) or None)


def interaction_from_inbound(message: InboundMessage) -> InteractionCallback | None:
    """Parse an adapter callback out of ``InboundMessage.metadata``.

    Returns ``None`` for an ordinary chat message, so the caller falls through
    to the normal routing path.
    """
    raw = message.metadata.get(INTERACTION_METADATA_KEY) if message.metadata else None
    if not isinstance(raw, Mapping):
        return None
    kind = raw.get("kind")
    request_id = _text(raw.get("request_id") or raw.get("requestId") or raw.get("id"))
    if kind is None or not request_id:
        return None
    decision = raw.get("decision")
    return InteractionCallback(
        kind=InteractionKind.parse(kind),
        request_id=request_id,
        conversation=message.conversation,
        decision=None if decision in (None, "") else ApprovalDecision.parse(decision),
        answer=_text(raw.get("answer") or message.text or "") or None,
        sender_id=message.sender_id,
        message_id=message.event_id,
        originating_message_id=_text(raw.get("originating_message_id")) or None,
        metadata=dict(raw),
    )


class InteractionRegistry:
    """Thread-safe, in-memory record of outstanding interactions.

    ``consume`` is the only operation that hands an interaction to Claudio: it
    removes the record atomically, so a replayed callback finds nothing to act
    on.  Consumed ids are remembered as tombstones so a replay is reported as
    ``already_consumed`` rather than as an unknown id.
    """

    def __init__(self, *, default_ttl_seconds: float | None = None, tombstone_limit: int = 512) -> None:
        self._lock = threading.RLock()
        self._pending: dict[tuple[str, str], PendingInteraction] = {}
        self._consumed: set[tuple[str, str]] = set()
        self._tombstones: list[tuple[str, str]] = []
        self._tombstone_limit = max(1, int(tombstone_limit))
        self._ttl = timedelta(seconds=default_ttl_seconds) if default_ttl_seconds else None

    # -- recording ---------------------------------------------------------
    def record(
        self,
        kind: InteractionKind | str,
        conversation: ConversationKey | str,
        *,
        request_id: str | None = None,
        originating_message_id: str | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        approval_id: str | None = None,
        question: str | None = None,
        tool_name: str | None = None,
        ttl_seconds: float | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> PendingInteraction:
        key = conversation if isinstance(conversation, str) else conversation.canonical
        ttl = timedelta(seconds=ttl_seconds) if ttl_seconds else self._ttl
        pending = PendingInteraction(
            kind=InteractionKind.parse(kind),
            request_id=_text(request_id) or uuid.uuid4().hex,
            conversation_key=key,
            originating_message_id=_text(originating_message_id),
            session_id=_text(session_id) or None,
            run_id=_text(run_id) or None,
            approval_id=_text(approval_id) or None,
            question=None if question is None else str(question),
            tool_name=_text(tool_name) or None,
            expires_at=None if ttl is None else _now() + ttl,
            metadata=dict(metadata or {}),
        )
        with self._lock:
            self._consumed.discard((pending.kind.value, pending.request_id))
            self._pending[(pending.kind.value, pending.request_id)] = pending
        return pending

    # -- reads -------------------------------------------------------------
    def get(self, kind: InteractionKind | str, request_id: str) -> PendingInteraction | None:
        wanted = (InteractionKind.parse(kind).value, _text(request_id))
        with self._lock:
            pending = self._pending.get(wanted)
        return None if pending is None or pending.expired else pending

    def pending_for(
        self, kind: InteractionKind | str, conversation: ConversationKey | str
    ) -> tuple[PendingInteraction, ...]:
        wanted_kind = InteractionKind.parse(kind).value
        key = conversation if isinstance(conversation, str) else conversation.canonical
        with self._lock:
            rows = [p for (k, _), p in self._pending.items() if k == wanted_kind]
        return tuple(
            sorted(
                (p for p in rows if p.conversation_key == key and not p.expired),
                key=lambda p: p.created_at,
            )
        )

    def latest_for(
        self, kind: InteractionKind | str, conversation: ConversationKey | str
    ) -> PendingInteraction | None:
        rows = self.pending_for(kind, conversation)
        return rows[-1] if rows else None

    def __len__(self) -> int:
        with self._lock:
            return sum(1 for p in self._pending.values() if not p.expired)

    # -- consumption -------------------------------------------------------
    def consume(
        self,
        kind: InteractionKind | str,
        request_id: str,
        *,
        conversation: ConversationKey | str | None = None,
        originating_message_id: str | None = None,
    ) -> tuple[PendingInteraction | None, str]:
        """Return ``(pending, reason)``.

        ``pending`` is non-``None`` only when ``reason == "ok"``, i.e. the
        callback is bound to this exact conversation and message and the
        request had not been used before.  Reasons: ``ok``, ``unknown``,
        ``expired``, ``already_consumed``, ``conversation_mismatch``,
        ``origin_mismatch``.
        """
        parsed = InteractionKind.parse(kind)
        wanted = (parsed.value, _text(request_id))
        with self._lock:
            pending = self._pending.get(wanted)
            if pending is None:
                if wanted in self._consumed:
                    return None, "already_consumed"
                return None, "unknown"
            if pending.expired:
                del self._pending[wanted]
                return None, "expired"
            error = pending.binding_error(
                conversation=conversation,
                originating_message_id=originating_message_id,
            )
            if error is not None:
                # Leave the record in place: the legitimate callback may
                # still arrive from the conversation that owns it.
                return None, error
            del self._pending[wanted]
            self._consumed.add(wanted)
            self._tombstones.append(wanted)
            while len(self._tombstones) > self._tombstone_limit:
                self._consumed.discard(self._tombstones.pop(0))
        return pending, "ok"

    def clear_for(
        self, conversation: ConversationKey | str, kind: InteractionKind | str | None = None
    ) -> int:
        key = conversation if isinstance(conversation, str) else conversation.canonical
        wanted = None if kind is None else InteractionKind.parse(kind).value
        with self._lock:
            doomed = [
                k
                for k, p in self._pending.items()
                if p.conversation_key == key and (wanted is None or k[0] == wanted)
            ]
            for k in doomed:
                del self._pending[k]
        return len(doomed)
