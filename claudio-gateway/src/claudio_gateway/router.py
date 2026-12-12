"""Platform-neutral routing core: authorize, deduplicate, route, interact.

The router is the only place the gateway decides *whether* a message may reach
Claudio and *which* Claudio session it belongs to.  Adapters stay dumb pipes:
they normalise platform events into :class:`~.contracts.InboundMessage` and
send back :class:`~.contracts.OutboundMessage`.

Ordering is a security property, so it is fixed here:

1. **Authorization first.**  Account allowlist, chat/sender allowlists and the
   group-chat policy are evaluated before *any* Claudio call, before the
   receipt is written and before anything is sent back.  Default is deny.  A
   chat allowlist never authorizes every member of that chat unless
   ``chat_allows_all_members`` was explicitly configured.
2. **Receipt before acknowledgement.**  The inbound event id is persisted
   (``store.record_inbound``) before the outcome is returned, and a duplicate
   receipt short-circuits with zero Claudio calls: at most one chat submission
   per event id.
3. **Then** commands (``/new``, ``/status``, ``/open``, ``/stop``), interaction
   callbacks, and finally the chat turn on the mapped session.

Clarifications: Claudio has no clarification endpoint or event, so a
clarification question arrives as the run's final assistant text.  The router
records it as a pending interaction bound to the conversation and submits the
next reply from *that same conversation* as the next chat turn on the mapped
session.

Nothing in this module imports a chat-platform SDK.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Awaitable, Callable, Mapping

from .config import AccessSettings, GroupChatPolicy, UnauthorizedBehavior
from .contracts import (
    ApprovalDecision,
    ChatType,
    ConversationKey,
    InboundMessage,
    OutboundMessage,
    PlatformAdapter,
)
from .interactions import (
    InteractionCallback,
    InteractionKind,
    InteractionRegistry,
    PendingInteraction,
    interaction_from_inbound,
)

__all__ = [
    "RouteAction",
    "AuthorizationDecision",
    "AuthorizationPolicy",
    "RouteOutcome",
    "MessageRouter",
    "parse_command",
]

log = logging.getLogger(__name__)

# Run states that mean "this run will not produce more output".  The live API
# spells the field ``state``; test fakes spell it ``status``; accept both.
TERMINAL_RUN_STATES = frozenset({"completed", "failed", "cancelled"})


class RouteAction(str, Enum):
    """What the router did with one inbound event."""

    CHAT = "chat"
    CLARIFICATION_REPLY = "clarification_reply"
    NEW_SESSION = "new_session"
    STATUS = "status"
    OPEN = "open"
    STOP = "stop"
    APPROVAL = "approval"
    INTERACTION_REJECTED = "interaction_rejected"
    DUPLICATE = "duplicate"
    UNAUTHORIZED = "unauthorized"
    IGNORED = "ignored"


@dataclass(frozen=True, slots=True)
class AuthorizationDecision:
    """Result of the authorization gate. ``allowed=False`` means deny."""

    allowed: bool
    reason: str = ""

    def __bool__(self) -> bool:  # pragma: no cover - convenience
        return self.allowed


@dataclass(frozen=True, slots=True)
class AuthorizationPolicy:
    """Account + chat + sender allowlists and the group-chat policy.

    Default deny at every step.  The important subtlety: being listed in
    ``allowed_chat_ids`` says *this chat is reachable*, it does **not** say
    *every member of this chat may talk to the assistant*.  Group membership is
    never an authorization on its own; a sender must be allowlisted, or the
    operator must explicitly set ``chat_allows_all_members``.
    """

    access: AccessSettings
    chat_allows_all_members: bool = False

    @classmethod
    def from_settings(cls, settings: Any, *, chat_allows_all_members: bool = False) -> "AuthorizationPolicy":
        access = getattr(settings, "access", settings)
        if not isinstance(access, AccessSettings):
            raise TypeError("expected AccessSettings or Settings")
        return cls(access=access, chat_allows_all_members=bool(chat_allows_all_members))

    def evaluate(self, message: InboundMessage) -> AuthorizationDecision:
        conversation = message.conversation
        platform = conversation.platform
        # 1. Which of our bot accounts received it.
        if not self.access.allows_account(conversation.platform_account):
            return AuthorizationDecision(False, "account_not_allowed")
        # 2. Group-chat policy for anything that is not a private chat.
        if message.chat_type is not ChatType.PRIVATE:
            policy = self.access.group_chat_policy
            if policy is GroupChatPolicy.DENY:
                return AuthorizationDecision(False, "group_policy_deny")
            if policy is GroupChatPolicy.MENTION_ONLY and not message.mentions_bot:
                return AuthorizationDecision(False, "group_policy_mention_required")
        # 3. The individual sender.
        if self.access.allows_sender(platform, message.sender_id):
            return AuthorizationDecision(True, "sender_allowed")
        # 4. The chat, but only with the explicit opt-in that every member may
        #    speak (never implied by a chat allowlist alone).
        if self.access.allows_chat(platform, conversation.chat_id):
            if self.chat_allows_all_members:
                return AuthorizationDecision(True, "chat_allowed_all_members")
            return AuthorizationDecision(False, "sender_not_allowlisted")
        # 5. Default deny.
        return AuthorizationDecision(False, "not_allowlisted")


@dataclass(frozen=True, slots=True)
class RouteOutcome:
    """The router's answer for one inbound event."""

    action: RouteAction
    acknowledged: bool = True
    authorized: bool = True
    reason: str = ""
    session_id: str | None = None
    run_id: str | None = None
    created_session: bool = False
    duplicate: bool = False
    rejected: bool = False
    outbound: tuple[OutboundMessage, ...] = ()
    pending: PendingInteraction | None = None

    @property
    def texts(self) -> tuple[str, ...]:
        return tuple(
            m.payload.text for m in self.outbound if m.payload and m.payload.text
        )


COMMANDS = {"/new", "/status", "/open", "/stop"}


def parse_command(text: str | None) -> tuple[str | None, str]:
    """Return ``(command, rest)``. ``/new@otherbot`` normalises to ``/new``."""
    raw = (text or "").strip()
    if not raw.startswith("/"):
        return None, raw
    head, _, rest = raw.partition(" ")
    name = head.split("@", 1)[0].lower()
    if name not in COMMANDS:
        return None, raw
    return name, rest.strip()


ClarificationDetector = Callable[[str], bool]


def question_marker(text: str) -> bool:
    """Conservative default detector: an explicit ``Clarification:`` marker.

    Claudio has no clarification event, so the operator decides how a final
    assistant text is recognised as a question.  The default only fires on an
    explicit marker; a looser heuristic (e.g. "ends with ?") can be injected.
    """
    stripped = (text or "").lstrip()
    return stripped.lower().startswith(("clarification:", "clarify:"))


class MessageRouter:
    """Authorize, deduplicate and route inbound events to Claudio sessions.

    ``store`` is a :class:`~.store.GatewayStore` (conversation mappings +
    inbound receipts), ``claudio`` satisfies the
    :class:`~.contracts.ClaudioClient` protocol, and adapters are registered by
    platform name so the core never learns what a Telegram or Slack object is.
    """

    def __init__(
        self,
        *,
        store: Any,
        claudio: Any,
        access: AccessSettings | Any,
        adapters: Any = (),
        chat_allows_all_members: bool = False,
        base_url: str | None = None,
        ui_link_template: str = "{base_url}/sessions/{session_id}",
        clarification_detector: ClarificationDetector | None = None,
        interactions: InteractionRegistry | None = None,
        approval_ttl_seconds: float | None = None,
    ) -> None:
        if not isinstance(access, AccessSettings):
            access = getattr(access, "access", access)
        self.store = store
        self.claudio = claudio
        self.policy = AuthorizationPolicy(
            access=access, chat_allows_all_members=chat_allows_all_members
        )
        self.access = access
        self.interactions = interactions or InteractionRegistry()
        self.base_url = (base_url or "").rstrip("/") or None
        self._ui_link_template = ui_link_template
        self._clarification_detector = clarification_detector or question_marker
        self._approval_ttl = approval_ttl_seconds
        # Bounded wait used when the SSE follow ends before the run does (see
        # ``_await_terminal``).  Instance attributes so tests can shrink them.
        self.terminal_timeout_s = 300.0
        self.terminal_poll_s = 5.0
        self._adapters: dict[tuple[str, str], PlatformAdapter] = {}
        for adapter in adapters or ():
            self.register_adapter(adapter)

    # -- adapter registry --------------------------------------------------
    def register_adapter(self, adapter: PlatformAdapter, *, account: str | None = None) -> None:
        """Register an adapter by platform name (plus its bot account)."""
        platform = str(getattr(adapter, "platform", "") or "").strip().lower()
        if not platform:
            raise ValueError("adapter must expose a non-empty platform name")
        bound = account if account is not None else getattr(adapter, "platform_account", "")
        self._adapters[(platform, str(bound or "").strip().lower())] = adapter

    def adapter_for(self, conversation: ConversationKey) -> PlatformAdapter | None:
        wanted = conversation.platform.lower()
        exact = self._adapters.get((wanted, conversation.platform_account.lower()))
        if exact is not None:
            return exact
        matches = [a for (platform, _), a in self._adapters.items() if platform == wanted]
        return matches[0] if len(matches) == 1 else None

    @property
    def platforms(self) -> tuple[str, ...]:
        return tuple(sorted({platform for platform, _ in self._adapters}))


    # -- outbound ----------------------------------------------------------
    async def deliver(
        self,
        conversation: ConversationKey,
        text: str,
        *,
        reply_to_event_id: str | None = None,
        delivery_key: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> OutboundMessage | None:
        """Send one outbound message through the registered adapter."""
        adapter = self.adapter_for(conversation)
        if adapter is None:
            return None
        message = OutboundMessage.for_text(
            conversation,
            text,
            delivery_key=delivery_key or f"gw:{uuid.uuid4().hex}",
            reply_to_event_id=reply_to_event_id,
            metadata=dict(metadata or {}),
        )
        await adapter.deliver(message)
        return message

    # -- authorization -----------------------------------------------------
    def authorize(self, message: InboundMessage) -> AuthorizationDecision:
        return self.policy.evaluate(message)

    def ui_link(self, session_id: str) -> str | None:
        if not self.base_url:
            return None
        return self._ui_link_template.format(base_url=self.base_url, session_id=session_id)

    # -- session mapping ---------------------------------------------------
    def mapped_session(self, conversation: ConversationKey) -> str | None:
        return self.store.get_session_id(conversation)

    async def ensure_session(
        self, conversation: ConversationKey, *, force_new: bool = False
    ) -> tuple[str, bool]:
        """Return ``(session_id, created)`` for this conversation.

        An existing mapping is always reused; a session is created only when
        there is no mapping (or ``/new`` forced one).
        """
        if not force_new:
            existing = self.store.get_session_id(conversation)
            if existing:
                return existing, False
        if force_new:
            self.store.unbind_conversation(conversation)
        reference = await self.claudio.create_session(conversation)
        session_id = str(getattr(reference, "session_id", reference) or "").strip()
        if not session_id:
            raise RuntimeError("Claudio returned a session without a session_id")
        effective = self.store.bind_session(conversation, session_id)
        return effective, True


    # -- inbound -----------------------------------------------------------
    async def handle_inbound(
        self, message: InboundMessage, *, adapter: PlatformAdapter | None = None
    ) -> RouteOutcome:
        """One inbound event in, one acknowledged outcome out."""
        if adapter is not None:
            self.register_adapter(adapter, account=message.conversation.platform_account)
        conversation = message.conversation

        # 1. Authorization happens before anything else: no receipt, no Claudio
        #    call, no session, nothing is read from the store.
        decision = self.authorize(message)
        if not decision.allowed:
            return await self._unauthorized(conversation, message, decision.reason)

        # 2. Persist the receipt before acknowledging.  A duplicate short-circuits
        #    with zero Claudio calls, which is what makes redelivery harmless.
        state = self.store.record_inbound(message)
        if state != "inserted":
            return RouteOutcome(
                action=RouteAction.DUPLICATE,
                acknowledged=True,
                duplicate=True,
                reason="duplicate_event_id",
                session_id=self.store.get_session_id(conversation),
            )

        # 3. Button/menu callbacks (approvals, clarification answers).
        callback = interaction_from_inbound(message)
        if callback is not None:
            return await self.handle_callback(callback)

        # 4. Run-control and session commands.
        command, _rest = parse_command(message.text)
        if command is not None:
            return await self._handle_command(command, message)

        # 5. An ordinary chat turn (possibly the answer to a clarification).
        return await self._handle_chat(message)

    async def _unauthorized(
        self, conversation: ConversationKey, message: InboundMessage, reason: str
    ) -> RouteOutcome:
        outbound: tuple[OutboundMessage, ...] = ()
        if self.access.unauthorized_behavior is UnauthorizedBehavior.DENY:
            sent = await self.deliver(
                conversation,
                self.access.deny_message,
                reply_to_event_id=message.event_id,
                delivery_key=f"deny:{conversation.digest()}:{message.event_id}",
                metadata={"reason": reason},
            )
            outbound = () if sent is None else (sent,)
        return RouteOutcome(
            action=RouteAction.UNAUTHORIZED,
            # Still acknowledged: the platform must stop redelivering a message
            # we have deliberately dropped or answered.
            acknowledged=True,
            authorized=False,
            reason=reason,
            outbound=outbound,
        )


    # -- commands ----------------------------------------------------------
    async def _handle_command(
        self, command: str, message: InboundMessage
    ) -> RouteOutcome:
        conversation = message.conversation
        if command == "/new":
            session_id, _ = await self.ensure_session(conversation, force_new=True)
            self.interactions.clear_for(conversation)
            sent = await self.deliver(
                conversation,
                f"Started a new session: {session_id}",
                reply_to_event_id=message.event_id,
                delivery_key=f"new:{conversation.digest()}:{message.event_id}",
            )
            return RouteOutcome(
                action=RouteAction.NEW_SESSION,
                session_id=session_id,
                created_session=True,
                outbound=() if sent is None else (sent,),
            )

        session_id = self.store.get_session_id(conversation)
        if command == "/status":
            text = await self._status_text(conversation, session_id)
            sent = await self.deliver(
                conversation,
                text,
                reply_to_event_id=message.event_id,
                delivery_key=f"status:{conversation.digest()}:{message.event_id}",
            )
            return RouteOutcome(
                action=RouteAction.STATUS,
                session_id=session_id,
                reason="" if session_id else "no_session",
                outbound=() if sent is None else (sent,),
            )

        if command == "/open":
            if not session_id:
                sent = await self.deliver(
                    conversation,
                    "No session yet. Send a message first.",
                    reply_to_event_id=message.event_id,
                    delivery_key=f"open:{conversation.digest()}:{message.event_id}",
                )
                return RouteOutcome(
                    action=RouteAction.OPEN,
                    reason="no_session",
                    outbound=() if sent is None else (sent,),
                )
            link = self.ui_link(session_id)
            text = f"Session {session_id}" + (f"\n{link}" if link else "")
            sent = await self.deliver(
                conversation,
                text,
                reply_to_event_id=message.event_id,
                delivery_key=f"open:{conversation.digest()}:{message.event_id}",
            )
            return RouteOutcome(
                action=RouteAction.OPEN,
                session_id=session_id,
                outbound=() if sent is None else (sent,),
            )

        # /stop -> cancel the active run, never the session.
        if not session_id:
            sent = await self.deliver(
                conversation,
                "No session yet, so nothing to stop.",
                reply_to_event_id=message.event_id,
                delivery_key=f"stop:{conversation.digest()}:{message.event_id}",
            )
            return RouteOutcome(
                action=RouteAction.STOP,
                reason="no_session",
                outbound=() if sent is None else (sent,),
            )
        run = await self.active_run(conversation)
        if run is None:
            sent = await self.deliver(
                conversation,
                f"Nothing is running in session {session_id}.",
                reply_to_event_id=message.event_id,
                delivery_key=f"stop:{conversation.digest()}:{message.event_id}",
            )
            return RouteOutcome(
                action=RouteAction.STOP,
                session_id=session_id,
                reason="no_active_run",
                outbound=() if sent is None else (sent,),
            )
        run_id = str(getattr(run, "run_id", run) or "")
        await self.claudio.cancel_run(run_id)
        sent = await self.deliver(
            conversation,
            f"Stopped run {run_id}.",
            reply_to_event_id=message.event_id,
            delivery_key=f"stop:{conversation.digest()}:{message.event_id}",
        )
        return RouteOutcome(
            action=RouteAction.STOP,
            session_id=session_id,
            run_id=run_id,
            outbound=() if sent is None else (sent,),
        )

    async def active_run(self, conversation: ConversationKey) -> Any | None:
        """Read the active run for the mapped session (``None`` when idle)."""
        session_id = self.store.get_session_id(conversation)
        if not session_id:
            return None
        reader = getattr(self.claudio, "active_run", None)
        if reader is None:
            return None
        return await reader(session_id)

    async def _status_text(self, conversation: ConversationKey, session_id: str | None) -> str:
        if not session_id:
            return "No session yet. Send a message first."
        run = await self.active_run(conversation)
        if run is None:
            return f"Session {session_id} is idle."
        run_id = getattr(run, "run_id", None)
        status = getattr(run, "status", None)
        detail = f" (run {run_id}" + (f", {status})" if status else ")") if run_id else ""
        return f"Session {session_id} is running{detail}"


    # -- chat turns --------------------------------------------------------
    async def _handle_chat(self, message: InboundMessage) -> RouteOutcome:
        conversation = message.conversation
        if not message.has_content:
            return RouteOutcome(
                action=RouteAction.IGNORED, reason="empty_message",
                session_id=self.store.get_session_id(conversation),
            )

        session_id, created = await self.ensure_session(conversation)

        # A reply that answers an outstanding clarification is still just the
        # next chat turn on the same session; we only clear the pending record.
        pending = self.interactions.latest_for(InteractionKind.CLARIFICATION, conversation)
        action = RouteAction.CHAT
        if pending is not None:
            consumed, reason = self.interactions.consume(
                InteractionKind.CLARIFICATION,
                pending.request_id,
                conversation=conversation,
            )
            if consumed is not None:
                action = RouteAction.CLARIFICATION_REPLY

        run = await self.claudio.submit_chat(
            session_id, message, idempotency_key=message.event_id
        )
        run_id = str(getattr(run, "run_id", "") or "") or None

        # submit_chat returns as soon as the run has started, so the run
        # record does not carry the answer yet. Drive the run to a terminal
        # state first (when the client can); a client without the capability
        # falls through to reading whatever the record already holds.
        waiter = getattr(self.claudio, "resume_run", None)
        record: Mapping[str, Any] | None = None
        if run_id and waiter is not None:
            outcome: Any = None
            try:
                outcome = await waiter(run_id)
            except Exception as exc:  # noqa: BLE001 - a dropped stream must not lose the ack
                log.warning(
                    "run %s: following the stream failed (%s); polling the run record",
                    run_id,
                    exc,
                )
            status = str(getattr(outcome, "status", "") or "")
            if outcome is None or status not in TERMINAL_RUN_STATES:
                if outcome is not None:
                    log.warning(
                        "run %s: the stream ended before the run completed (status %s);"
                        " polling the run record",
                        run_id,
                        status or "unknown",
                    )
                record = await self._await_terminal(run_id)
        answer = await self._final_text(run, record=record)
        if run_id and not answer:
            log.warning(
                "run %s: no final text could be retrieved; nothing will be delivered",
                run_id,
            )
        if run_id:
            # The run reached a terminal state here (or the read failed); in
            # both cases there is nothing for a restart to resume.
            self.store.clear_run_cursor(run_id)
        outbound: tuple[OutboundMessage, ...] = ()
        recorded: PendingInteraction | None = None
        if answer:
            if self._clarification_detector(answer):
                recorded = self.record_clarification(
                    conversation,
                    answer,
                    session_id=session_id,
                    run_id=run_id,
                    originating_message_id=message.event_id,
                )
            sent = await self.deliver(
                conversation,
                answer,
                reply_to_event_id=message.event_id,
                delivery_key=f"answer:{conversation.digest()}:{message.event_id}",
                metadata={"session_id": session_id} if session_id else None,
            )
            outbound = () if sent is None else (sent,)

        return RouteOutcome(
            action=action,
            session_id=session_id,
            run_id=run_id,
            created_session=created,
            outbound=outbound,
            pending=recorded,
        )

    async def _await_terminal(self, run_id: str) -> Mapping[str, Any] | None:
        """Poll the run record until it reports a terminal state.

        The SSE follow can end early — a read timeout on a quiet stretch of
        the stream, a proxy dropping the connection — while the run keeps
        executing on the server.  Rather than lose the answer silently, give
        the record a bounded chance to reach a terminal state and return it
        (the caller feeds it straight to :meth:`_final_text`).  ``None`` means
        the deadline passed or the client cannot read run records.
        """
        reader = getattr(self.claudio, "get_run", None)
        if reader is None:
            return None
        deadline = time.monotonic() + self.terminal_timeout_s
        while True:
            try:
                record = await reader(run_id)
            except Exception as exc:  # noqa: BLE001 - keep polling; the run may still land
                log.debug("run %s: record read failed while polling: %s", run_id, exc)
                record = None
            if isinstance(record, Mapping):
                state = str(record.get("state") or record.get("status") or "")
                if state in TERMINAL_RUN_STATES:
                    return record
            if time.monotonic() >= deadline:
                log.warning(
                    "run %s: still not terminal after %.0fs of polling",
                    run_id,
                    self.terminal_timeout_s,
                )
                return None
            await asyncio.sleep(self.terminal_poll_s)

    async def _final_text(
        self, run: Any, *, record: Mapping[str, Any] | None = None
    ) -> str | None:
        """Best-effort final assistant text for a finished run.

        Claudio returns the answer through the run, so the router reads it from
        the run reference when it carries one and otherwise asks Claudio for the
        run record.  A client that exposes neither simply yields no text: the
        answer then reaches the chat through the streaming path instead.
        ``record`` may be a run record already fetched by ``_await_terminal``,
        so the terminal check and the answer read share one round trip.
        """
        for attribute in ("final_text", "answer", "text", "output_text"):
            value = getattr(run, attribute, None)
            if isinstance(value, str) and value.strip():
                return value.strip()
        reader = getattr(self.claudio, "get_run", None)
        run_id = str(getattr(run, "run_id", "") or "")
        if record is None:
            if reader is None or not run_id:
                return None
            try:
                record = await reader(run_id)
            except Exception:  # noqa: BLE001 - a missing run must not lose the ack
                return None
        if isinstance(record, Mapping):
            for key in ("final_text", "output_text", "answer", "text", "response"):
                value = record.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()
            # Claudio's run record carries the answer inside the terminal
            # event's payload (``run_completed`` -> ``final_output``), not as
            # a top-level field.
            events = record.get("events")
            if isinstance(events, (list, tuple)):
                for event in reversed(list(events)):
                    if not isinstance(event, Mapping):
                        continue
                    if str(event.get("event") or event.get("type") or "") != "run_completed":
                        continue
                    data = event.get("data")
                    if isinstance(data, str) and data.strip():
                        return data.strip()
                    if isinstance(data, Mapping):
                        for key in ("final_output", "final_text", "output_text", "answer", "text"):
                            value = data.get(key)
                            if isinstance(value, str) and value.strip():
                                return value.strip()
                    break
        return None


    # -- interactions ------------------------------------------------------
    def record_approval(
        self,
        conversation: ConversationKey,
        approval_id: str,
        *,
        request_id: str | None = None,
        originating_message_id: str | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        tool_name: str | None = None,
        question: str | None = None,
    ) -> PendingInteraction:
        """Remember an outstanding tool approval bound to this conversation."""
        return self.interactions.record(
            InteractionKind.APPROVAL,
            conversation,
            request_id=request_id or approval_id,
            originating_message_id=originating_message_id,
            session_id=session_id,
            run_id=run_id,
            approval_id=approval_id,
            tool_name=tool_name,
            question=question,
            ttl_seconds=self._approval_ttl,
        )

    def record_clarification(
        self,
        conversation: ConversationKey,
        question: str,
        *,
        session_id: str | None = None,
        run_id: str | None = None,
        originating_message_id: str | None = None,
        request_id: str | None = None,
    ) -> PendingInteraction:
        """Remember that Claudio's last answer was really a question."""
        return self.interactions.record(
            InteractionKind.CLARIFICATION,
            conversation,
            request_id=request_id,
            originating_message_id=originating_message_id,
            session_id=session_id,
            run_id=run_id,
            question=question,
        )

    def latest_pending(
        self, conversation: ConversationKey, kind: InteractionKind | str
    ) -> PendingInteraction | None:
        """The most recent outstanding question for this conversation."""
        return self.interactions.latest_for(kind, conversation)

    def pending_interactions(
        self, conversation: ConversationKey, kind: InteractionKind | str | None = None
    ) -> tuple[PendingInteraction, ...]:
        if kind is None:
            return tuple(
                sorted(
                    self.interactions.pending_for(InteractionKind.APPROVAL, conversation)
                    + self.interactions.pending_for(InteractionKind.CLARIFICATION, conversation),
                    key=lambda p: p.created_at,
                )
            )
        return self.interactions.pending_for(kind, conversation)

    async def handle_callback(self, callback: InteractionCallback) -> RouteOutcome:
        """Resolve one approval/clarification callback against its pending record."""
        if callback.kind is InteractionKind.APPROVAL:
            return await self._handle_approval(callback)
        return await self._handle_clarification_callback(callback)

    async def _handle_approval(self, callback: InteractionCallback) -> RouteOutcome:
        pending, reason = self.interactions.consume(
            InteractionKind.APPROVAL,
            callback.request_id,
            conversation=callback.conversation,
            originating_message_id=callback.originating_message_id,
        )
        if pending is None:
            return RouteOutcome(
                action=RouteAction.INTERACTION_REJECTED,
                acknowledged=True,
                rejected=True,
                reason=reason,
                session_id=self.store.get_session_id(callback.conversation),
            )
        if callback.decision is None:
            self.interactions.record(
                InteractionKind.APPROVAL,
                callback.conversation,
                request_id=pending.request_id,
                originating_message_id=pending.originating_message_id,
                session_id=pending.session_id,
                run_id=pending.run_id,
                approval_id=pending.approval_id,
                tool_name=pending.tool_name,
            )
            return RouteOutcome(
                action=RouteAction.INTERACTION_REJECTED,
                rejected=True,
                reason="missing_decision",
                session_id=pending.session_id,
            )
        decision = ApprovalDecision.parse(callback.decision)
        await self.claudio.submit_approval_decision(
            pending.approval_id or pending.request_id,
            decision,
            decided_by=callback.sender_id or None,
        )
        sent = await self.deliver(
            callback.conversation,
            f"{'Approved' if decision is ApprovalDecision.APPROVE else 'Denied'}"
            f" {pending.tool_name or pending.request_id}.",
            reply_to_event_id=callback.message_id,
            delivery_key=f"approval:{callback.conversation.digest()}:{callback.request_id}"
            f":{decision.value}",
        )
        return RouteOutcome(
            action=RouteAction.APPROVAL,
            session_id=pending.session_id,
            run_id=pending.run_id,
            reason=decision.value,
            outbound=() if sent is None else (sent,),
        )

    async def _handle_clarification_callback(
        self, callback: InteractionCallback
    ) -> RouteOutcome:
        pending, reason = self.interactions.consume(
            InteractionKind.CLARIFICATION,
            callback.request_id,
            conversation=callback.conversation,
            originating_message_id=callback.originating_message_id,
        )
        if pending is None:
            return RouteOutcome(
                action=RouteAction.INTERACTION_REJECTED,
                acknowledged=True,
                rejected=True,
                reason=reason,
            )
        session_id = pending.session_id or self.store.get_session_id(callback.conversation)
        if not session_id:
            return RouteOutcome(
                action=RouteAction.INTERACTION_REJECTED,
                rejected=True,
                reason="no_session",
            )
        synthetic = InboundMessage(
            conversation=callback.conversation,
            event_id=callback.message_id or callback.request_id,
            sender_id=callback.sender_id,
            text=callback.answer or "",
        )
        run = await self.claudio.submit_chat(
            session_id, synthetic, idempotency_key=synthetic.event_id
        )
        return RouteOutcome(
            action=RouteAction.CLARIFICATION_REPLY,
            session_id=session_id,
            run_id=str(getattr(run, "run_id", "") or "") or None,
        )
