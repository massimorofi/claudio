"""Platform-neutral contracts shared by every gateway adapter.

This module is the vocabulary of the gateway. It deliberately knows nothing
about any specific chat platform: there are no provider types, no provider SDK
imports and no provider-specific field names here. Adapter packages
(``claudio_gateway.adapters.*``) translate provider payloads into these types
and out again.

Everything defined here is a plain, immutable value object plus two Protocols:

``PlatformAdapter``
    what the gateway asks a chat platform to do (stream inbound messages,
    deliver an outbound message).
``ClaudioClient``
    what the gateway asks the Claudio service to do (sessions, chat runs, run
    event streams, cancellation, approvals).
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field, replace as _dataclass_replace
from datetime import datetime, timezone
from enum import Enum
from typing import Any, AsyncIterator, Literal, Mapping, Protocol, runtime_checkable

__all__ = [
    "ApprovalDecision",
    "ApprovalRequest",
    "ChatType",
    "ClaudioClient",
    "ConversationKey",
    "DeliveryResult",
    "InboundMessage",
    "MediaRef",
    "OutboundMessage",
    "OutboundPayload",
    "PlatformAdapter",
    "RunEvent",
    "RunRef",
    "SessionRef",
    "ContractError",
]

#: Separator used to build canonical key strings. ``\x1f`` (unit separator)
#: cannot appear in a platform/chat/thread id, so concatenating with it can
#: never make two different tuples collide.
CANONICAL_SEPARATOR = "\x1f"

#: Rendered (human readable) separator used by ``ConversationKey.canonical``.
DISPLAY_SEPARATOR = ":"


class ContractError(ValueError):
    """Raised when a contract value object is constructed with bad data."""


class ChatType(str, Enum):
    """Where a message happened. Deliberately platform-neutral vocabulary."""

    PRIVATE = "private"
    GROUP = "group"
    CHANNEL = "channel"

    @classmethod
    def parse(cls, value: object) -> "ChatType":
        if isinstance(value, cls):
            return value
        text = _text(value)
        return _CHAT_ALIASES.get(text.lower(), cls.PRIVATE)


_CHAT_ALIASES: dict[str, ChatType] = {
    "": ChatType.PRIVATE,
    "private": ChatType.PRIVATE,
    "dm": ChatType.PRIVATE,
    "direct": ChatType.PRIVATE,
    "user": ChatType.PRIVATE,
    "group": ChatType.GROUP,
    "groupchat": ChatType.GROUP,
    "supergroup": ChatType.GROUP,
    "channel": ChatType.CHANNEL,
    "broadcast": ChatType.CHANNEL,
}


class ApprovalDecision(str, Enum):
    """Decision the gateway can send back for a pending tool approval."""

    APPROVE = "approve"
    DENY = "deny"

    @classmethod
    def parse(cls, value: object) -> "ApprovalDecision":
        if isinstance(value, cls):
            return value
        text = _text(value).strip().lower()
        try:
            return _APPROVAL_ALIASES[text]
        except KeyError:
            raise ContractError(
                f"approval decision must be one of {sorted(d.value for d in cls)!r}"
            ) from None


_APPROVAL_ALIASES: dict[str, ApprovalDecision] = {
    "approve": ApprovalDecision.APPROVE,
    "approved": ApprovalDecision.APPROVE,
    "allow": ApprovalDecision.APPROVE,
    "yes": ApprovalDecision.APPROVE,
    "deny": ApprovalDecision.DENY,
    "denied": ApprovalDecision.DENY,
    "reject": ApprovalDecision.DENY,
    "no": ApprovalDecision.DENY,
}


def _text(value: object) -> str:
    """Coerce ``value`` to a stripped string without ever raising."""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _utc(value: object) -> datetime:
    """Normalise a timestamp to an aware UTC datetime."""
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, (int, float)):
        moment = datetime.fromtimestamp(float(value), tz=timezone.utc)
    elif isinstance(value, str) and value.strip():
        moment = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    else:
        raise ContractError("timestamp must be a datetime, epoch number or ISO-8601 string")
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


@dataclass(frozen=True, slots=True)
class ConversationKey:
    """Canonical identity of a conversation on a platform.

    A conversation is addressed by four parts:

    ``platform``
        which messaging platform (``"telegram"``, ``"slack"``, ...).
    ``platform_account``
        which of *our* bot accounts on that platform received it. A gateway
        instance can serve several bots; their chats must never collide.
    ``chat_id``
        the platform's chat/conversation id.
    ``thread_id``
        optional topic/thread id. ``None``, ``""`` and a blank string all mean
        "no thread" and normalise to exactly the same key, so a platform that
        reports ``None`` for a main chat and one that reports ``""`` agree.

    Normalisation happens once, in ``__post_init__``, so ``==``, ``hash()`` and
    :attr:`canonical` are all consistent and stable across processes.
    """

    platform: str
    platform_account: str
    chat_id: str
    thread_id: str | None = None

    def __post_init__(self) -> None:
        platform = _normalize_part(self.platform, "platform")
        account = _normalize_part(self.platform_account, "platform_account")
        chat_id = _normalize_part(self.chat_id, "chat_id")
        # Platform and account are case-insensitive identifiers; chat/thread ids
        # are opaque and keep their case.
        object.__setattr__(self, "platform", platform.lower())
        object.__setattr__(self, "platform_account", account.lower())
        object.__setattr__(self, "chat_id", chat_id)
        thread = _text(self.thread_id)
        # A blank thread id is *identical* to no thread id at all.
        object.__setattr__(self, "thread_id", thread or None)

    # -- construction ----------------------------------------------------
    @classmethod
    def of(
        cls,
        platform: object,
        platform_account: object,
        chat_id: object,
        thread_id: object = None,
    ) -> "ConversationKey":
        """Build a key from arbitrary (already-stringifyable) provider values."""
        return cls(
            platform=_text(platform),
            platform_account=_text(platform_account),
            chat_id=_text(chat_id),
            thread_id=None if thread_id is None else _text(thread_id),
        )

    # -- canonical forms -------------------------------------------------
    @property
    def parts(self) -> tuple[str, str, str, str | None]:
        """The normalised 4-tuple. This *is* the key's identity."""
        return (self.platform, self.platform_account, self.chat_id, self.thread_id)

    @property
    def canonical(self) -> str:
        """Readable canonical string: ``platform:account:chat[#thread]``."""
        base = DISPLAY_SEPARATOR.join(
            (self.platform, self.platform_account, self.chat_id)
        )
        return base if self.thread_id is None else f"{base}#{self.thread_id}"

    @property
    def storage_tuple(self) -> tuple[str, str, str, str]:
        """Key as stored in SQLite: blank thread id collapses to ``""``."""
        return (self.platform, self.platform_account, self.chat_id, self.thread_id or "")

    @classmethod
    def from_storage_tuple(cls, value: tuple[str, str, str, str]) -> "ConversationKey":
        return cls(value[0], value[1], value[2], value[3] or None)

    def digest(self) -> str:
        """Stable sha256 hex digest of the canonical key (safe as a cache id)."""
        raw = CANONICAL_SEPARATOR.join(
            (self.platform, self.platform_account, self.chat_id, self.thread_id or "")
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def __str__(self) -> str:  # pragma: no cover - debugging aid
        return self.canonical


def _normalize_part(value: object, field_name: str) -> str:
    text = _text(value)
    if not text:
        raise ContractError(f"{field_name} is required to build a ConversationKey")
    if CANONICAL_SEPARATOR in text or "#" in text:
        raise ContractError(f"{field_name} must not contain '#' or control separators")
    return text


@dataclass(frozen=True, slots=True)
class MediaRef:
    """A reference to media attached to a message (never the bytes itself).

    The gateway stores and forwards *references*: adapters download/upload
    through their own provider, so no provider object crosses into the core.
    """

    kind: str
    uri: str
    mime_type: str | None = None
    size_bytes: int | None = None
    provider_file_id: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        kind = _text(self.kind).lower()
        if kind not in _MEDIA_KINDS:
            raise ContractError(
                f"media kind must be one of {sorted(_MEDIA_KINDS)!r}, got {kind!r}"
            )
        object.__setattr__(self, "kind", kind)
        uri = _text(self.uri)
        if not uri:
            raise ContractError("MediaRef.uri is required")
        object.__setattr__(self, "uri", uri)
        object.__setattr__(self, "mime_type", _text(self.mime_type) or None)
        object.__setattr__(
            self, "provider_file_id", _text(self.provider_file_id) or None
        )
        if self.size_bytes is not None and int(self.size_bytes) < 0:
            raise ContractError("MediaRef.size_bytes must not be negative")


_MEDIA_KINDS = frozenset(
    {"image", "audio", "voice", "video", "document", "file", "sticker", "location"}
)


def _media_tuple(value: object) -> tuple[MediaRef, ...]:
    if value is None:
        return ()
    if isinstance(value, MediaRef):
        return (value,)
    if isinstance(value, Mapping):
        return (MediaRef(**dict(value)),)
    if isinstance(value, (list, tuple)):
        out: list[MediaRef] = []
        for item in value:
            if isinstance(item, MediaRef):
                out.append(item)
            elif isinstance(item, Mapping):
                out.append(MediaRef(**dict(item)))
            else:
                raise ContractError("media refs must be MediaRef or mapping")
        return tuple(out)
    raise ContractError("media_refs must be a MediaRef, mapping, sequence or None")


def _timestamp_text(value: object) -> str:
    """Canonical ISO-8601 UTC text used for SQLite round-trips."""
    return _utc(value).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class InboundMessage:
    """A message arriving *from* a chat platform, already normalised.

    ``event_id`` is the platform's own stable id for this event (Telegram
    ``update_id``/``message_id``, Slack ``ts``, ...). It is the deduplication
    key: the gateway store refuses to process the same
    ``(platform, platform_account, event_id)`` twice, which is what makes
    webhook redelivery harmless.
    """

    conversation: ConversationKey
    event_id: str
    sender_id: str
    text: str | None = None
    media_refs: tuple[MediaRef, ...] = ()
    receipt_time: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    sender_name: str | None = None
    chat_type: ChatType = ChatType.PRIVATE
    mentions_bot: bool = False
    reply_to_event_id: str | None = None
    locale: str | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.conversation, ConversationKey):
            raise ContractError("InboundMessage.conversation must be a ConversationKey")
        event_id = _text(self.event_id)
        if not event_id:
            raise ContractError("InboundMessage.event_id is required (stable platform id)")
        object.__setattr__(self, "event_id", event_id)
        object.__setattr__(self, "sender_id", _text(self.sender_id))
        text = self.text
        object.__setattr__(self, "text", None if text is None else str(text))
        object.__setattr__(self, "media_refs", _media_tuple(self.media_refs))
        object.__setattr__(self, "receipt_time", _utc(self.receipt_time))
        object.__setattr__(self, "sender_name", _text(self.sender_name) or None)
        object.__setattr__(self, "chat_type", ChatType.parse(self.chat_type))
        object.__setattr__(self, "mentions_bot", bool(self.mentions_bot))
        object.__setattr__(self, "reply_to_event_id", _text(self.reply_to_event_id) or None)
        object.__setattr__(self, "locale", _text(self.locale) or None)

    @property
    def key(self) -> ConversationKey:
        return self.conversation

    @property
    def dedupe_tuple(self) -> tuple[str, str, str]:
        """ ``(platform, platform_account, inbound_event_id)``. """
        return (
            self.conversation.platform,
            self.conversation.platform_account,
            self.event_id,
        )

    @property
    def has_content(self) -> bool:
        return bool((self.text or "").strip() or self.media_refs)

    def with_metadata(self, **extra: Any) -> "InboundMessage":
        merged = dict(self.metadata)
        merged.update(extra)
        return _dataclass_replace(self, metadata=merged)


@dataclass(frozen=True, slots=True)
class OutboundPayload:
    """What the gateway wants to say, independent of any platform format."""

    text: str | None = None
    media_refs: tuple[MediaRef, ...] = ()
    reply_to_event_id: str | None = None
    in_reply_to_delivery_key: str | None = None
    format: Literal["plain", "markdown", "html"] = "plain"
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "media_refs", _media_tuple(self.media_refs))
        text = self.text
        object.__setattr__(self, "text", None if text is None else str(text))
        fmt = _text(self.format).lower()
        if fmt not in ("plain", "markdown", "html"):
            raise ContractError("OutboundPayload.format must be plain|markdown|html")
        object.__setattr__(self, "format", fmt)
        object.__setattr__(
            self, "reply_to_event_id", _text(self.reply_to_event_id) or None
        )
        object.__setattr__(
            self, "in_reply_to_delivery_key", _text(self.in_reply_to_delivery_key) or None
        )

    @property
    def is_empty(self) -> bool:
        return not (self.text or "").strip() and not self.media_refs


@dataclass(frozen=True, slots=True)
class OutboundMessage:
    """A message going *to* a chat platform, plus its idempotency handle.

    ``delivery_key`` is the gateway-generated idempotency key. The outbox has a
    UNIQUE index on it, so a crash between "queued" and "sent" can never result
    in a duplicate message reaching the user.
    """

    conversation: ConversationKey
    payload: OutboundPayload
    delivery_key: str
    idempotency_key: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.conversation, ConversationKey):
            raise ContractError("OutboundMessage.conversation must be a ConversationKey")
        if not isinstance(self.payload, OutboundPayload):
            raise ContractError("OutboundMessage.payload must be an OutboundPayload")
        key = _text(self.delivery_key)
        if not key:
            raise ContractError("OutboundMessage.delivery_key is required")
        object.__setattr__(self, "delivery_key", key)
        object.__setattr__(
            self, "idempotency_key", _text(self.idempotency_key) or key
        )

    @classmethod
    def for_text(
        cls,
        conversation: ConversationKey,
        text: str,
        *,
        delivery_key: str,
        reply_to_event_id: str | None = None,
        media_refs: tuple[MediaRef, ...] = (),
        metadata: Mapping[str, Any] | None = None,
    ) -> "OutboundMessage":
        payload = OutboundPayload(
            text=text,
            media_refs=media_refs,
            reply_to_event_id=reply_to_event_id,
            metadata=dict(metadata or {}),
        )
        return cls(conversation=conversation, payload=payload, delivery_key=delivery_key)


@dataclass(frozen=True, slots=True)
class DeliveryResult:
    """Outcome of one attempt to hand a message to a platform."""

    ok: bool
    delivery_key: str
    provider_message_id: str | None = None
    retryable: bool = False
    error: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "ok", bool(self.ok))
        object.__setattr__(self, "retryable", bool(self.retryable))
        object.__setattr__(self, "provider_message_id", _text(self.provider_message_id) or None)
        object.__setattr__(self, "error", _text(self.error) or None)


@dataclass(frozen=True, slots=True)
class SessionRef:
    """Handle for a Claudio session created/resumed for one conversation."""

    session_id: str
    conversation: ConversationKey | None = None
    recreated: bool = False
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        session_id = _text(self.session_id)
        if not session_id:
            raise ContractError("SessionRef.session_id is required")
        object.__setattr__(self, "session_id", session_id)
        object.__setattr__(self, "recreated", bool(self.recreated))


@dataclass(frozen=True, slots=True)
class RunRef:
    """Handle for one Claudio run (one submitted chat turn)."""

    run_id: str
    session_id: str | None = None
    started_at: datetime | None = None

    def __post_init__(self) -> None:
        run_id = _text(self.run_id)
        if not run_id:
            raise ContractError("RunRef.run_id is required")
        object.__setattr__(self, "run_id", run_id)
        object.__setattr__(self, "session_id", _text(self.session_id) or None)
        if self.started_at is not None:
            object.__setattr__(self, "started_at", _utc(self.started_at))


@dataclass(frozen=True, slots=True)
class RunEvent:
    """One event from a Claudio run's SSE stream.

    ``cursor`` is the transport-level resume token (the SSE ``id:`` field). The
    gateway persists it per run so a reconnect continues where it stopped
    instead of replaying the whole run into the chat.
    """

    run_id: str
    event_type: str
    data: Mapping[str, Any] = field(default_factory=dict)
    cursor: str | None = None
    sequence: int | None = None
    timestamp: datetime | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", _text(self.run_id))
        object.__setattr__(self, "event_type", _text(self.event_type))
        cursor = _text(self.cursor)
        object.__setattr__(self, "cursor", cursor or None)
        if self.timestamp is not None:
            object.__setattr__(self, "timestamp", _utc(self.timestamp))

    @property
    def is_terminal(self) -> bool:
        return self.event_type in _TERMINAL_RUN_EVENTS

    @property
    def text_delta(self) -> str:
        for key in ("text", "delta", "content"):
            value = self.data.get(key)
            if isinstance(value, str) and value:
                return value
        return ""


_TERMINAL_RUN_EVENTS = frozenset(
    {"run_finished", "run_completed", "run_cancelled", "run_failed", "error", "done"}
)


@dataclass(frozen=True, slots=True)
class ApprovalRequest:
    """A pending tool approval that the gateway must surface to a human."""

    approval_id: str
    run_id: str | None = None
    session_id: str | None = None
    tool_name: str | None = None
    arguments: Mapping[str, Any] = field(default_factory=dict)
    requested_at: datetime | None = None
    expires_at: datetime | None = None
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        approval_id = _text(self.approval_id)
        if not approval_id:
            raise ContractError("ApprovalRequest.approval_id is required")
        object.__setattr__(self, "approval_id", approval_id)
        object.__setattr__(self, "run_id", _text(self.run_id) or None)
        object.__setattr__(self, "session_id", _text(self.session_id) or None)
        object.__setattr__(self, "tool_name", _text(self.tool_name) or None)
        for name in ("requested_at", "expires_at"):
            value = getattr(self, name)
            if value is not None:
                object.__setattr__(self, name, _utc(value))


@runtime_checkable
class PlatformAdapter(Protocol):
    """What the gateway requires from a chat-platform adapter.

    Implementations live in ``claudio_gateway.adapters.*``. The core only ever
    sees :class:`InboundMessage` / :class:`OutboundMessage`.
    """

    @property
    def platform(self) -> str:
        """Platform id, e.g. ``"telegram"`` (lower-case, no SDK types)."""
        ...

    @property
    def platform_account(self) -> str:
        """Which bot account this adapter instance is bound to."""
        ...

    async def start(self) -> None:
        """Begin ingesting events for this account."""
        ...

    async def stop(self) -> None:
        """Stop ingesting and release provider resources."""
        ...

    def inbound(self) -> AsyncIterator[InboundMessage]:
        """Yield normalised inbound messages until the adapter is stopped."""
        ...

    async def deliver(self, message: OutboundMessage) -> DeliveryResult:
        """Send one outbound message. Must be safe to call twice with the same
        ``delivery_key`` (return the earlier result instead of re-sending)."""
        ...


@runtime_checkable
class ClaudioClient(Protocol):
    """What the gateway requires from the Claudio service.

    Every method is expressed in gateway vocabulary (conversation keys, session
    ids, run ids) so the HTTP implementation can be swapped for an in-process
    one without touching gateway logic.
    """

    async def create_session(
        self,
        conversation: ConversationKey,
        *,
        metadata: Mapping[str, Any] | None = None,
    ) -> SessionRef:
        """Create a fresh Claudio session for ``conversation``."""
        ...

    async def resume_session(
        self, conversation: ConversationKey, session_id: str
    ) -> SessionRef:
        """Resume an existing session; raise if it no longer exists."""
        ...

    async def submit_chat(
        self,
        session_id: str,
        message: InboundMessage,
        *,
        idempotency_key: str | None = None,
    ) -> RunRef:
        """Submit one chat turn and return the run it started."""
        ...

    def stream_run_events(
        self, run_id: str, *, after_cursor: str | None = None
    ) -> AsyncIterator[RunEvent]:
        """Stream run events, resuming after ``after_cursor`` when given."""
        ...

    async def cancel_run(self, run_id: str) -> None:
        """Request cancellation of an in-flight run."""
        ...

    async def list_pending_approvals(
        self, *, session_id: str | None = None
    ) -> tuple[ApprovalRequest, ...]:
        """Approvals waiting on a human, optionally filtered by session."""
        ...

    async def submit_approval_decision(
        self,
        approval_id: str,
        decision: ApprovalDecision,
        *,
        decided_by: str | None = None,
        reason: str | None = None,
    ) -> None:
        """Send the human's approve/deny decision back to Claudio."""
        ...
