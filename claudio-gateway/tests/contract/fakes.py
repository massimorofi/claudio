"""Recording fakes used by every contract test.

``FakePlatformAdapter`` satisfies :class:`PlatformAdapter` and nothing more, so
a test can prove the core needs no platform-specific code.  ``FakeClaudioClient``
satisfies :class:`ClaudioClient` and records every call, which is what the
"zero Claudio calls when unauthorized" assertions are made against.
"""

from __future__ import annotations

from typing import Any, AsyncIterator, Mapping

from claudio_gateway.contracts import (
    ApprovalDecision,
    ConversationKey,
    DeliveryResult,
    InboundMessage,
    OutboundMessage,
    RunRef,
    SessionRef,
)


class RecordingStub:
    """Shared call log: one entry per Claudio/platform operation."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def _record(self, operation: str, *args: Any, **kwargs: Any) -> None:
        self.calls.append((operation, args, kwargs))

    @property
    def operations(self) -> list[str]:
        return [name for name, _a, _k in self.calls]

    def count(self, operation: str) -> int:
        return sum(1 for name in self.operations if name == operation)

    def reset(self) -> None:
        self.calls.clear()


class FakeClaudioClient(RecordingStub):
    """Recording stand-in for the Claudio HTTP client."""

    def __init__(
        self,
        *,
        session_prefix: str = "sess",
        run_prefix: str = "run",
        final_text: str = "Hello back.",
        final_texts: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__()
        self.session_prefix = session_prefix
        self.run_prefix = run_prefix
        self.final_text = final_text
        self.final_texts = dict(final_texts or {})
        self.created_sessions: list[ConversationKey] = []
        self.chat_submissions: list[tuple[str, str, str | None]] = []
        self.cancelled_runs: list[str] = []
        self.approval_decisions: list[tuple[str, ApprovalDecision, str | None]] = []
        self.active_runs: dict[str, RunRef | None] = {}
        self.run_records: dict[str, dict[str, Any]] = {}
        self._counter = 0

    # -- session ---------------------------------------------------------
    async def create_session(
        self, conversation: ConversationKey, *, metadata: Mapping[str, Any] | None = None
    ) -> SessionRef:
        self._record("create_session", conversation, metadata=metadata)
        self._counter += 1
        session_id = f"{self.session_prefix}-{self._counter}"
        self.created_sessions.append(conversation)
        return SessionRef(session_id=session_id, conversation=conversation)

    async def get_session(self, session_id: str) -> Mapping[str, Any]:
        self._record("get_session", session_id)
        return {"session_id": session_id, "status": "active"}

    async def active_run(self, session_id: str) -> RunRef | None:
        self._record("active_run", session_id)
        return self.active_runs.get(session_id)

    # -- chat ------------------------------------------------------------
    async def submit_chat(
        self,
        session_id: str,
        message: InboundMessage,
        *,
        idempotency_key: str | None = None,
    ) -> RunRef:
        self._record("submit_chat", session_id, message, idempotency_key=idempotency_key)
        self.chat_submissions.append((session_id, message.event_id, idempotency_key))
        self._counter += 1
        run_id = f"{self.run_prefix}-{self._counter}"
        answer = self.final_texts.get(message.event_id, self.final_text)
        self.run_records[run_id] = {"status": "completed", "final_text": answer}
        return RunRef(run_id=run_id, session_id=session_id)

    async def get_run(self, run_id: str) -> Mapping[str, Any]:
        self._record("get_run", run_id)
        return dict(self.run_records.get(run_id, {}))

    async def cancel_run(self, run_id: str) -> None:
        self._record("cancel_run", run_id)
        self.cancelled_runs.append(run_id)

    # -- approvals -------------------------------------------------------
    async def list_pending_approvals(self, session_id: str | None = None) -> list[Any]:
        self._record("list_pending_approvals", session_id)
        return []

    async def submit_approval_decision(
        self,
        approval_id: str,
        decision: ApprovalDecision,
        *,
        decided_by: str | None = None,
        reason: str | None = None,
    ) -> None:
        self._record(
            "submit_approval_decision",
            approval_id,
            decision,
            decided_by=decided_by,
            reason=reason,
        )
        self.approval_decisions.append(
            (approval_id, ApprovalDecision.parse(decision), decided_by)
        )


class FakePlatformAdapter(RecordingStub):
    """A platform adapter that only implements the ``PlatformAdapter`` contract."""

    def __init__(self, *, platform: str = "fake", account: str = "acct-1") -> None:
        super().__init__()
        self._platform = platform
        self._account = account
        self.delivered: list[OutboundMessage] = []
        self.started = 0
        self.stopped = 0
        self._inbox: list[InboundMessage] = []

    @property
    def platform(self) -> str:
        return self._platform

    @property
    def platform_account(self) -> str:
        return self._account

    async def start(self) -> None:
        self._record("start")
        self.started += 1

    async def stop(self) -> None:
        self._record("stop")
        self.stopped += 1

    def queue(self, *messages: InboundMessage) -> None:
        self._inbox.extend(messages)

    def inbound(self) -> AsyncIterator[InboundMessage]:
        async def _iter() -> AsyncIterator[InboundMessage]:
            for message in list(self._inbox):
                yield message

        return _iter()

    async def deliver(self, message: OutboundMessage) -> DeliveryResult:
        self._record("deliver", message)
        self.delivered.append(message)
        return DeliveryResult(
            ok=True,
            delivery_key=message.delivery_key,
            provider_message_id=f"out-{len(self.delivered)}",
        )

    @property
    def texts(self) -> list[str]:
        return [m.payload.text for m in self.delivered if m.payload.text]

    def reset(self) -> None:
        super().reset()
        self.delivered.clear()


def key(
    chat_id: str = "chat-1",
    *,
    platform: str = "fake",
    account: str = "acct-1",
    thread_id: str | None = None,
) -> ConversationKey:
    return ConversationKey(platform, account, chat_id, thread_id)


def inbound(
    text: str = "hello",
    *,
    event_id: str = "evt-1",
    sender_id: str = "user-1",
    chat_id: str = "chat-1",
    platform: str = "fake",
    account: str = "acct-1",
    thread_id: str | None = None,
    chat_type: Any = None,
    mentions_bot: bool = False,
    metadata: Mapping[str, Any] | None = None,
    **kwargs: Any,
) -> InboundMessage:
    from claudio_gateway.contracts import ChatType

    return InboundMessage(
        conversation=key(
            chat_id, platform=platform, account=account, thread_id=thread_id
        ),
        event_id=event_id,
        sender_id=sender_id,
        text=text,
        chat_type=ChatType.parse(chat_type) if chat_type is not None else ChatType.PRIVATE,
        mentions_bot=mentions_bot,
        metadata=dict(metadata or {}),
        **kwargs,
    )


def interaction_metadata(
    request_id: str,
    *,
    kind: str = "approval",
    decision: str | None = None,
    originating_message_id: str | None = None,
    answer: str | None = None,
) -> dict[str, Any]:
    from claudio_gateway.interactions import INTERACTION_METADATA_KEY

    payload: dict[str, Any] = {"kind": kind, "request_id": request_id}
    if decision is not None:
        payload["decision"] = decision
    if originating_message_id is not None:
        payload["originating_message_id"] = originating_message_id
    if answer is not None:
        payload["answer"] = answer
    return {INTERACTION_METADATA_KEY: payload}


# --------------------------------------------------------------------------- #
# Test harness helpers                                                        #
# --------------------------------------------------------------------------- #
def make_store(tmpdir: str):
    """A gateway store in its own file (never the backend ``claudio.db``)."""
    from claudio_gateway.store import GatewayStore

    return GatewayStore(f"{tmpdir}/gateway-contract.db")


def make_access(
    *,
    accounts=("acct-1",),
    chats: Mapping[str, Any] | None = None,
    senders: Mapping[str, Any] | None = None,
    group_policy: Any = "mention_only",
    unauthorized: Any = "drop",
    deny_message: str = "Sorry, this assistant is not available here.",
):
    from claudio_gateway.config import AccessSettings, GroupChatPolicy, UnauthorizedBehavior

    return AccessSettings(
        allowed_platform_accounts=tuple(accounts or ()),
        allowed_chat_ids={k: tuple(v) for k, v in dict(chats or {}).items()},
        allowed_sender_ids={k: tuple(v) for k, v in dict(senders or {}).items()},
        group_chat_policy=GroupChatPolicy.parse(group_policy, "access.group_chat_policy"),
        unauthorized_behavior=UnauthorizedBehavior.parse(
            unauthorized, "access.unauthorized_behavior"
        ),
        deny_message=deny_message,
    )


def make_router(
    store,
    client,
    access,
    *,
    adapters=(),
    chat_allows_all_members: bool = False,
    base_url: str | None = None,
    clarification_detector=None,
):
    from claudio_gateway.router import MessageRouter

    return MessageRouter(
        store=store,
        claudio=client,
        access=access,
        adapters=adapters,
        chat_allows_all_members=chat_allows_all_members,
        base_url=base_url,
        clarification_detector=clarification_detector,
    )
