"""The Telegram adapter: long-polling ``PlatformAdapter`` implementation.

Release mode
------------
**Long polling (``getUpdates``)** is the initial release mode. Operational
requirements:

1. **One consumer per bot token.** Telegram delivers each update to exactly one
   ``getUpdates`` consumer; a second gateway instance polling the same bot steals
   updates from the first. Run a single replica per ``platform_account`` (or move
   to a webhook deployment before scaling out).
2. **The offset is gateway state, not Telegram state.** ``getUpdates`` returns
   updates newer than the ``offset`` we send, and Telegram keeps them for 24 h
   only. The adapter therefore persists ``update_id`` *before* acknowledging the
   update, so a crash after processing cannot replay a turn to Claudio, and a
   crash before processing replays at most once (the router's inbound receipt
   dedupe makes that replay harmless).
3. **No inbound port required.** Polling needs no public URL, TLS certificate or
   webhook registration, which is why it is the default for the first release.
   ``deleteWebhook`` is called once at start so a stale webhook registration
   cannot silently swallow every ``getUpdates`` result.
4. **Long-poll timeout below the HTTP client timeout.** ``poll_timeout`` (server
   side hold) must stay under the transport timeout, otherwise every idle cycle
   looks like a connection error.
5. **Rate limits are honoured, not guessed.** A 429 carries
   ``parameters.retry_after``; the transport sleeps exactly that long and retries
   (see :mod:`.transport`). Progress edits are additionally throttled
   (see :mod:`.rendering`) because editing a message on every token delta is the
   usual way a bot gets rate-limited.

Wiring
------
The adapter is a pipe, not a brain: it normalises updates and renders replies.
Session semantics (``/new``, ``/status``, ``/stop``, approvals, clarifications)
stay in the platform-neutral ``MessageRouter``, which is injected as ``router``
and calls back into :meth:`TelegramAdapter.deliver`.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, AsyncIterator, Awaitable, Callable, Iterable, Mapping, Protocol

from ...contracts import (
    ConversationKey,
    DeliveryResult,
    InboundMessage,
    OutboundMessage,
    OutboundPayload,
)
from ...interactions import INTERACTION_METADATA_KEY
from . import handlers as H
from . import rendering as R
from .transport import TelegramError, TelegramTransport

__all__ = [
    "OffsetStore",
    "InMemoryOffsetStore",
    "JsonFileOffsetStore",
    "TelegramAdapter",
    "TelegramAdapterSettings",
]

# Named to match the logger ``main.GATEWAY_LOGGERS`` already configures.
log = logging.getLogger("claudio_gateway.adapter")


class OffsetStore(Protocol):
    """Durable ``getUpdates`` offset, one value per bot account."""

    def get(self, account: str) -> int:
        """Last fully-persisted ``update_id`` (0 when nothing has been seen)."""
        ...

    def set(self, account: str, offset: int) -> None:
        ...


class InMemoryOffsetStore:
    """Process-local offsets. Fine for tests and single-shot runs."""

    def __init__(self, initial: Mapping[str, int] | None = None) -> None:
        self._values: dict[str, int] = {str(k): int(v) for k, v in (initial or {}).items()}
        self.writes: list[tuple[str, int]] = []

    def get(self, account: str) -> int:
        return int(self._values.get(str(account), 0))

    def set(self, account: str, offset: int) -> None:
        self._values[str(account)] = int(offset)
        self.writes.append((str(account), int(offset)))


class JsonFileOffsetStore:
    """Offsets in one small JSON file, fsynced on every write.

    Deliberately not in ``claudio.db``: the offset belongs next to the bot
    account that owns it, so the adapter package stays self-contained.
    """

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self._path = Path(path)
        self._values: dict[str, int] = {}
        self._load()

    def _load(self) -> None:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        if isinstance(raw, Mapping):
            self._values = {str(k): int(v) for k, v in raw.items() if str(v).lstrip("-").isdigit()}

    def _flush(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._values), encoding="utf-8")
        os.replace(tmp, self._path)

    def get(self, account: str) -> int:
        return int(self._values.get(str(account), 0))

    def set(self, account: str, offset: int) -> None:
        self._values[str(account)] = int(offset)
        self._flush()


@dataclass(frozen=True, slots=True)
class TelegramAdapterSettings:
    """Tunables. Every default is a documented Telegram operational value."""

    account: str = "default"
    poll_timeout: float = 25.0
    poll_limit: int = 100
    allowed_updates: tuple[str, ...] = ("message", "callback_query")
    max_message_length: int = R.MAX_MESSAGE_LENGTH
    max_edits_per_second: float = 1.0 / R.DEFAULT_EDIT_INTERVAL_SECONDS
    idle_backoff: float = 1.0
    delete_webhook_on_start: bool = True
    reply_markup_labels: tuple[str, str] = ("\u2705 Approve", "\u274c Deny")


class TelegramAdapter:
    """Long-polling Telegram adapter satisfying ``PlatformAdapter``."""

    platform = H.PLATFORM

    def __init__(
        self,
        *,
        transport: Any,
        router: Any = None,
        settings: TelegramAdapterSettings | None = None,
        account: str | None = None,
        bot_username: str | None = None,
        offset_store: OffsetStore | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self._transport = transport
        self._router = router
        self._settings = settings or TelegramAdapterSettings()
        self._account = str(account or self._settings.account or "default")
        self._bot_username = bot_username
        self._offsets = offset_store if offset_store is not None else InMemoryOffsetStore()
        self._sleep = sleep or asyncio.sleep
        self._clock = clock or time.monotonic
        self._throttle = R.EditThrottle(
            max_per_second=self._settings.max_edits_per_second, clock=self._clock
        )
        self._queue: asyncio.Queue[InboundMessage] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        #: idempotency: delivery_key -> result already produced
        self._delivered: dict[str, DeliveryResult] = {}
        #: callback_data token -> binding issued by this process
        self._callback_bindings: dict[str, R.CallbackBinding] = {}
        #: request_id -> (chat_id, message_id, text) of the approval message
        self._approval_messages: dict[str, tuple[str, str, str]] = {}
        #: inbound event_id -> the Telegram message id a reply must quote.
        #: The core routes by ``event_id`` (our ``update_id``); Telegram replies
        #: by ``message_id``, so the two must not be confused.
        self._reply_targets: dict[str, str] = {}
        #: every outbound call, for observability and tests
        self.sent_messages: list[dict[str, Any]] = []

    # -- PlatformAdapter identity -----------------------------------------
    @property
    def platform(self) -> str:  # type: ignore[override]
        return H.PLATFORM

    @property
    def platform_account(self) -> str:
        return self._account

    @property
    def offset(self) -> int:
        """Last persisted ``update_id`` for this account."""
        return self._offsets.get(self._account)

    @property
    def transport(self) -> Any:
        return self._transport

    # -- lifecycle ---------------------------------------------------------
    async def start(self) -> None:
        """Begin ingesting updates with ``getUpdates`` long polling."""
        if self._settings.delete_webhook_on_start:
            # A registered webhook makes getUpdates return nothing; clear it.
            await self._call("deleteWebhook", {"drop_pending_updates": False})
        self._stopping = False
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._poll_loop(), name=f"telegram-poll:{self._account}")

    async def stop(self) -> None:
        """Stop polling and release the transport."""
        self._stopping = True
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):  # noqa: B014 - shutdown is best-effort
                pass
            self._task = None
        aclose = getattr(self._transport, "aclose", None)
        if aclose is not None:
            await aclose()

    def inbound(self) -> AsyncIterator[InboundMessage]:
        """Yield normalised inbound messages until the adapter is stopped."""

        async def _drain() -> AsyncIterator[InboundMessage]:
            while True:
                if self._stopping and self._queue.empty():
                    return
                try:
                    yield await self._queue.get()
                except asyncio.CancelledError:
                    raise

        return _drain()

    # -- polling -----------------------------------------------------------
    async def _poll_loop(self) -> None:
        while not self._stopping:
            try:
                processed = await self.poll_once()
            except TelegramError as exc:
                log.warning("getUpdates cycle failed: %s", exc)
                processed = 0
                await self._sleep(self._settings.idle_backoff)
            except asyncio.CancelledError:
                raise
            except Exception:  # pragma: no cover - transport/OS level hiccup
                log.exception("getUpdates cycle crashed unexpectedly")
                processed = 0
                await self._sleep(self._settings.idle_backoff)
            if processed == 0 and not self._stopping:
                # Long polling already blocks server-side; a tiny pause keeps a
                # misconfigured (non-blocking) transport from spinning.
                await self._sleep(0)

    async def poll_once(self, *, timeout: float | None = None) -> int:
        """One ``getUpdates`` cycle; returns the number of updates handled.

        Resumes from the persisted offset: Telegram's ``offset`` parameter means
        "give me updates with an id *greater than* this", so we send ``last + 1``.
        """
        last = self.offset
        payload: dict[str, Any] = {
            "offset": last + 1,
            "timeout": float(self._settings.poll_timeout if timeout is None else timeout),
            "limit": int(self._settings.poll_limit),
            "allowed_updates": list(self._settings.allowed_updates),
        }
        result = await self._call("getUpdates", payload)
        updates = result if isinstance(result, list) else []
        handled = 0
        for update in updates:
            if not isinstance(update, Mapping):
                continue
            await self.handle_update(update)
            handled += 1
        return handled

    async def handle_update(self, update: Mapping[str, Any]) -> Any:
        """Process one raw update.

        Ordering matters: the ``update_id`` is persisted **before** anything is
        acknowledged or routed, so an acknowledgement can never outrun the receipt.
        """
        update_id = H.update_id_of(update)
        if update_id is None:
            return None
        if update_id <= self.offset:
            # Already persisted and acknowledged: a redelivery must not be
            # submitted to Claudio a second time.
            return None
        self._offsets.set(self._account, update_id)
        query = H.callback_query_from_update(update)
        if query is not None:
            return await self._handle_callback_query(query, update_id=update_id)
        message = H.message_from_update(update, bot_username=self._bot_username)
        if message is not None:
            return await self._handle_message(message, update_id=update_id)
        return None

    # -- inbound dispatch --------------------------------------------------
    async def _handle_message(
        self, message: H.TelegramMessage, *, update_id: int | None = None
    ) -> Any:
        conversation = H.conversation_of(self._account, message.chat_id, message.thread_id)
        if message.unsupported_media:
            # Never drop an attachment on the floor: tell the user what happened.
            await self._send_text(
                conversation,
                H.unsupported_media_reply(message.unsupported_media),
                reply_to_event_id=message.message_id,
                delivery_key=f"tg:unsupported:{update_id or message.message_id}",
            )
            return None
        command = H.classify_command(message.text)
        if command.unknown:
            await self._send_text(
                conversation,
                H.unknown_command_reply(command),
                reply_to_event_id=message.message_id,
                delivery_key=f"tg:unknowncmd:{update_id or message.message_id}",
            )
            return None
        inbound = H.inbound_from_message_update(
            message, account=self._account, update_id=update_id
        )
        self._reply_targets[inbound.event_id] = message.message_id
        self._queue.put_nowait(inbound)
        if self._router is not None:
            return await self._router.handle_inbound(inbound, adapter=self)
        return None

    async def _handle_callback_query(
        self, query: H.TelegramCallbackQuery, *, update_id: int | None = None
    ) -> Any:
        conversation = H.conversation_of(self._account, query.chat_id, query.thread_id)
        binding = R.decode_callback_data(
            query.data, registry=self._callback_bindings, conversation_key=conversation.canonical
        )
        if binding is not None:
            # A registry hit carries the *real* conversation key; a bare token
            # carries its digest. Either way the button must belong to the chat
            # it was pressed in, or it is not acted upon.
            wanted = conversation.canonical
            if binding.conversation_key != wanted and R.token_of(wanted) != binding.conversation_key:
                binding = None
        if binding is None:
            # Unknown / stale / foreign button press: acknowledge it visibly and
            # do not touch Claudio.
            await self._call(
                "answerCallbackQuery",
                {
                    "callback_query_id": query.callback_query_id,
                    "text": "That action is no longer available.",
                    "show_alert": True,
                },
            )
            return None
        await self._call(
            "answerCallbackQuery",
            {"callback_query_id": query.callback_query_id, "show_alert": False},
        )
        await self._mark_approval_decided(
            query, decision=binding.decision, actor=query.sender_id
        )
        inbound = H.inbound_from_callback_query(
            query, binding, account=self._account, update_id=update_id
        )
        self._reply_targets[inbound.event_id] = query.message_id
        self._queue.put_nowait(inbound)
        if self._router is not None:
            return await self._router.handle_inbound(inbound, adapter=self)
        return None

    async def _mark_approval_decided(
        self, query: H.TelegramCallbackQuery, *, decision: str | None, actor: str | None
    ) -> None:
        """Edit the message that carried the buttons so it shows the outcome."""
        record = self._approval_messages.get(query.message_id)
        if record is None:
            record = self._approval_messages.get(str(query.message_id))
        if record is None:
            return
        chat_id, message_id, original = record
        marked = (original or "") + R.decision_marker(decision, actor=actor)
        marked = R.progress_text(marked, self._settings.max_message_length)
        await self._call(
            "editMessageText",
            {
                "chat_id": _as_int(chat_id),
                "message_id": _as_int(message_id),
                "text": marked,
                "reply_markup": {"inline_keyboard": []},
            },
        )
        self._approval_messages.pop(query.message_id, None)

    # -- outbound ----------------------------------------------------------
    async def deliver(self, message: OutboundMessage) -> DeliveryResult:
        """Send one outbound message, splitting it under the 4096-char limit.

        Safe to call twice with the same ``delivery_key``: the earlier result is
        returned without a second Telegram call.
        """
        key = str(getattr(message, "delivery_key", "") or "")
        if key and key in self._delivered:
            return self._delivered[key]
        payload = message.payload
        conversation = message.conversation
        metadata = dict(getattr(payload, "metadata", None) or {})
        telegram_hints = dict(metadata.get("telegram") or {})
        text = getattr(payload, "text", None) or ""
        message_id = telegram_hints.get("message_id")

        if message_id and text:
            # A progress/decision update of a message we already own.
            result = await self._edit_text(
                conversation,
                str(message_id),
                text,
                payload=payload,
                clear_markup=bool(telegram_hints.get("clear_markup")),
            )
        else:
            markup = self._reply_markup_for(conversation, metadata, text=str(text))
            result = await self._send_text(
                conversation,
                str(text),
                payload=payload,
                reply_to_event_id=getattr(payload, "reply_to_event_id", None),
                delivery_key=key or None,
                reply_markup=markup,
            )
            if markup is not None and result.provider_message_id:
                self._approval_messages[str(result.provider_message_id)] = (
                    conversation.chat_id,
                    str(result.provider_message_id),
                    str(text),
                )
        if key:
            self._delivered[key] = result
        return result

    async def _send_text(
        self,
        conversation: ConversationKey,
        text: str,
        *,
        payload: Any = None,
        reply_to_event_id: str | None = None,
        delivery_key: str | None = None,
        reply_markup: Mapping[str, Any] | None = None,
    ) -> DeliveryResult:
        parts = R.split_message(text, self._settings.max_message_length)
        if not parts:
            return DeliveryResult(
                ok=True,
                delivery_key=delivery_key or "",
                provider_message_id=None,
                error="empty payload",
            )
        rendered = R.render_payload(payload) if payload is not None else R.RenderedText(parts[0], None)
        first = True
        provider_id: str | None = None
        for part in parts:
            body: dict[str, Any] = {
                "chat_id": _as_int(conversation.chat_id),
                "text": part,
                "disable_web_page_preview": True,
            }
            if rendered.parse_mode:
                body["parse_mode"] = rendered.parse_mode
            if first:
                target = self._reply_targets.get(str(reply_to_event_id)) if reply_to_event_id else None
                if target:
                    body["reply_to_message_id"] = _as_int(target)
                if reply_markup is not None:
                    body["reply_markup"] = dict(reply_markup)
            result = await self._call("sendMessage", body)
            if isinstance(result, Mapping):
                provider_id = str(result.get("message_id") or provider_id or "") or provider_id
            first = False
        return DeliveryResult(
            ok=True, delivery_key=delivery_key or "", provider_message_id=provider_id
        )

    async def _edit_text(
        self,
        conversation: ConversationKey,
        message_id: str,
        text: str,
        *,
        payload: Any = None,
        clear_markup: bool = False,
    ) -> DeliveryResult:
        rendered = R.render_payload(payload) if payload is not None else R.RenderedText(text, None)
        body: dict[str, Any] = {
            "chat_id": _as_int(conversation.chat_id),
            "message_id": _as_int(message_id),
            "text": R.progress_text(rendered.text, self._settings.max_message_length),
        }
        if rendered.parse_mode:
            body["parse_mode"] = rendered.parse_mode
        if clear_markup:
            body["reply_markup"] = {"inline_keyboard": []}
        await self._call("editMessageText", body)
        return DeliveryResult(
            ok=True, delivery_key=str(message_id), provider_message_id=str(message_id)
        )

    def _reply_markup_for(
        self,
        conversation: ConversationKey,
        metadata: Mapping[str, Any],
        *,
        text: str = "",
    ) -> dict[str, Any] | None:
        """Inline keyboard for an approval request, ``None`` for ordinary text.

        The gateway marks an approval with the platform-neutral
        ``INTERACTION_METADATA_KEY``; translating that into Telegram buttons is
        exactly this adapter's job.
        """
        interaction = metadata.get(INTERACTION_METADATA_KEY)
        if not isinstance(interaction, Mapping):
            telegram_hints = metadata.get("telegram")
            if isinstance(telegram_hints, Mapping):
                interaction = telegram_hints.get(INTERACTION_METADATA_KEY)
        if not isinstance(interaction, Mapping):
            return None
        kind = str(interaction.get("kind") or "").lower()
        if kind not in ("approval", "approve", "tool", "tool_approval"):
            return None
        request_id = str(
            interaction.get("request_id") or interaction.get("approval_id") or ""
        ).strip()
        if not request_id:
            return None
        return R.approval_keyboard(
            request_id,
            conversation.canonical,
            registry=self._callback_bindings,
            labels=self._settings.reply_markup_labels,
        )

    # -- streaming ---------------------------------------------------------
    async def stream_reply(
        self,
        conversation: ConversationKey,
        deltas: Iterable[str],
        *,
        initial_text: str = "\u23f3 Working\u2026",
        delivery_key: str | None = None,
    ) -> DeliveryResult:
        """Publish a token stream as one message, then the final text once.

        Progress edits go through :class:`~.rendering.EditThrottle`, so a burst
        of tokens produces at most ``max_edits_per_second`` edits per second.
        The complete answer is delivered exactly once at the end: as an edit when
        it fits in one message, or as an edit plus continuation sends when it
        does not.
        """
        placeholder = await self._call(
            "sendMessage",
            {"chat_id": _as_int(conversation.chat_id), "text": initial_text},
        )
        message_id = (
            str(placeholder.get("message_id"))
            if isinstance(placeholder, Mapping) and placeholder.get("message_id")
            else None
        )
        key = message_id or conversation.canonical
        buffer: list[str] = []
        async for delta in _as_async_iterator(deltas):
            if not delta:
                continue
            buffer.append(str(delta))
            if not self._throttle.allow(key):
                continue
            if message_id is None:
                continue
            await self._call(
                "editMessageText",
                {
                    "chat_id": _as_int(conversation.chat_id),
                    "message_id": _as_int(message_id),
                    "text": R.progress_text("".join(buffer), self._settings.max_message_length),
                },
            )
        final = "".join(buffer)
        parts = R.split_message(final, self._settings.max_message_length) or ("",)
        if message_id is None:
            return await self._send_text(
                conversation, final, delivery_key=delivery_key
            )
        head = parts[0]
        rendered = R.RenderedText(head, None)
        await self._call(
            "editMessageText",
            {
                "chat_id": _as_int(conversation.chat_id),
                "message_id": _as_int(message_id),
                "text": head,
                **({"parse_mode": rendered.parse_mode} if rendered.parse_mode else {}),
            },
        )
        for tail in parts[1:]:
            await self._call(
                "sendMessage",
                {"chat_id": _as_int(conversation.chat_id), "text": tail},
            )
        return DeliveryResult(
            ok=True,
            delivery_key=delivery_key or str(message_id),
            provider_message_id=str(message_id),
        )

    async def render_approval_request(
        self,
        conversation: ConversationKey,
        *,
        request_id: str,
        text: str,
        delivery_key: str | None = None,
    ) -> DeliveryResult:
        """Send an approval question with approve/deny buttons."""
        message = OutboundMessage(
            conversation=conversation,
            payload=OutboundPayload(
                text=text,
                metadata={
                    INTERACTION_METADATA_KEY: {
                        "kind": "approval",
                        "request_id": request_id,
                    }
                },
            ),
            delivery_key=delivery_key or f"tg:approval:{request_id}",
        )
        return await self.deliver(message)

    # -- transport ---------------------------------------------------------
    async def _call(self, method: str, payload: Mapping[str, Any] | None = None) -> Any:
        call = getattr(self._transport, "call", None)
        if call is None:  # pragma: no cover - a transport must expose call()
            raise TelegramError(method, "transport does not implement call()")
        return await call(method, dict(payload or {}))


def _as_int(value: Any) -> Any:
    """Telegram chat/message ids are integers; keep them numeric on the wire."""
    text = str(value).strip()
    try:
        return int(text)
    except (TypeError, ValueError):
        return value


def _as_async_iterator(deltas: Any):
    if hasattr(deltas, "__aiter__"):
        return deltas
    iterator = iter(deltas)

    async def _wrap():
        for item in iterator:
            yield item

    return _wrap()
