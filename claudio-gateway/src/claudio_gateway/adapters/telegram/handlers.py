"""Telegram update normalisation: raw Bot-API dicts in, contracts out.

This is the only place that knows the shape of a Telegram ``Update``.  It turns
``message``, ``edited_message`` and ``callback_query`` payloads into the
platform-neutral :class:`~claudio_gateway.contracts.InboundMessage`, and it
decides the Telegram-specific input policy:

* which text counts as a command (Telegram syntax ``/cmd@BotName args``),
* what to do with an unknown command (reply, never drop silently),
* what to do with media the gateway cannot ingest yet (reply, never drop),
* how a button press becomes an interaction callback.

Nothing here touches the network; the adapter owns transport calls.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ...contracts import (
    ChatType,
    ConversationKey,
    InboundMessage,
    MediaRef,
)
from ...interactions import INTERACTION_METADATA_KEY

__all__ = [
    "PLATFORM",
    "KNOWN_COMMANDS",
    "HELP_COMMANDS",
    "Command",
    "TelegramCallbackQuery",
    "TelegramMessage",
    "UpdateKind",
    "callback_query_from_update",
    "classify_command",
    "inbound_from_callback_query",
    "inbound_from_message_update",
    "message_from_update",
    "unsupported_media_reply",
    "unknown_command_reply",
    "update_id_of",
]

PLATFORM = "telegram"

#: Commands the gateway understands. Anything else starting with ``/`` is an
#: unknown command and gets a helpful reply instead of being forwarded to
#: Claudio as if it were prose.
KNOWN_COMMANDS = frozenset({"/new", "/status", "/open", "/stop"})

HELP_COMMANDS = ("/new", "/status", "/stop")

#: Media kinds Telegram reports that the gateway can turn into a ``MediaRef``.
#: Everything else is answered with :func:`unsupported_media_reply`.
SUPPORTED_MEDIA_KEYS = frozenset({"photo"})

#: Telegram ``Update`` keys that carry media we cannot ingest yet.
UNSUPPORTED_MEDIA_KEYS = (
    "document",
    "video",
    "audio",
    "voice",
    "video_note",
    "animation",
    "sticker",
    "contact",
    "poll",
    "venue",
    "dice",
    "story",
)


class UpdateKind:
    """Which flavour of Telegram ``Update`` we are looking at."""

    MESSAGE = "message"
    CALLBACK_QUERY = "callback_query"
    IGNORED = "ignored"


@dataclass(frozen=True, slots=True)
class Command:
    """Result of reading Telegram command syntax out of a message body."""

    name: str | None = None
    args: str = ""
    unknown: bool = False

    @property
    def is_command(self) -> bool:
        return self.name is not None or self.unknown


@dataclass(frozen=True, slots=True)
class TelegramMessage:
    """The subset of a Telegram ``Message`` the gateway cares about."""

    chat_id: str
    message_id: str
    sender_id: str
    text: str | None = None
    sender_name: str | None = None
    chat_type: ChatType = ChatType.PRIVATE
    thread_id: str | None = None
    mentions_bot: bool = False
    reply_to_message_id: str | None = None
    media: tuple[MediaRef, ...] = ()
    unsupported_media: tuple[str, ...] = ()
    locale: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict)

    @property
    def event_id(self) -> str:
        return self.message_id


@dataclass(frozen=True, slots=True)
class TelegramCallbackQuery:
    """A button press, already reduced to what the gateway needs."""

    callback_query_id: str
    chat_id: str
    message_id: str
    sender_id: str
    data: str
    thread_id: str | None = None
    chat_type: ChatType = ChatType.PRIVATE
    raw: Mapping[str, Any] = field(default_factory=dict)


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _first_mapping(update: Mapping[str, Any], *keys: str) -> Mapping[str, Any] | None:
    for key in keys:
        value = update.get(key)
        if isinstance(value, Mapping):
            return value
    return None


def update_id_of(update: Mapping[str, Any]) -> int | None:
    """The ``update_id`` of a raw update, or ``None`` when absent/unparsable."""
    raw = update.get("update_id")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def classify_command(text: Any) -> Command:
    """Read Telegram command syntax.

    ``/status`` and ``/status@my_bot`` are the same command (Telegram appends
    ``@botname`` in groups).  A leading ``/`` that is not a known command is
    reported as ``unknown=True`` so the adapter can answer it instead of
    submitting ``/frob`` to the model as prose.
    """
    body = _text(text)
    if not body.startswith("/"):
        return Command(args=body)
    head, _, rest = body[1:].partition(" ")
    name = head.split("@", 1)[0].lower()
    if not name:
        return Command(args=body)
    normalised = f"/{name}"
    if normalised in KNOWN_COMMANDS:
        return Command(name=normalised, args=rest.strip())
    return Command(name=normalised, args=rest.strip(), unknown=True)


def _chat_type(chat: Mapping[str, Any]) -> ChatType:
    kind = _text(chat.get("type")).lower()
    return ChatType.parse(kind)


def _mentions_bot(message: Mapping[str, Any], bot_username: str | None) -> bool:
    """True for a private chat, or when the bot is @-mentioned / replied to."""
    chat = message.get("chat")
    if isinstance(chat, Mapping) and _text(chat.get("type")).lower() in ("", "private"):
        return True
    wanted = _text(bot_username).lstrip("@").lower()
    entities = message.get("entities") or message.get("caption_entities") or ()
    if isinstance(entities, Sequence) and not isinstance(entities, (str, bytes)):
        for entity in entities:
            if not isinstance(entity, Mapping):
                continue
            if _text(entity.get("type")).lower() != "mention":
                continue
            raw = message.get("text") or message.get("caption") or ""
            try:
                offset = int(entity.get("offset", 0))
                length = int(entity.get("length", 0))
            except (TypeError, ValueError):
                continue
            mentioned = str(raw)[offset : offset + length].lstrip("@").lower()
            if wanted and mentioned == wanted:
                return True
    return _text(message.get("reply_to_message_id")) != ""


def _media_of(message: Mapping[str, Any]) -> tuple[tuple[MediaRef, ...], tuple[str, ...]]:
    supported: list[MediaRef] = []
    unsupported: list[str] = []
    photos = message.get("photo")
    if isinstance(photos, Sequence) and not isinstance(photos, (str, bytes)) and photos:
        best = photos[-1] if isinstance(photos[-1], Mapping) else {}
        supported.append(
            MediaRef(
                kind="image",
                uri=f"telegram://file/{_text(best.get('file_id')) or 'unknown'}",
                mime_type="image/jpeg",
                size_bytes=None if best.get("file_size") is None else int(best.get("file_size") or 0),
                provider_file_id=_text(best.get("file_id")) or None,
                metadata={"width": best.get("width"), "height": best.get("height")},
            )
        )
    for key in UNSUPPORTED_MEDIA_KEYS:
        if message.get(key):
            unsupported.append(key)
    return tuple(supported), tuple(unsupported)


def message_from_update(
    update: Mapping[str, Any], *, bot_username: str | None = None
) -> TelegramMessage | None:
    """Extract the message a raw ``Update`` carries, if any."""
    raw = _first_mapping(update, "message", "edited_message")
    if raw is None:
        return None
    chat = raw.get("chat")
    if not isinstance(chat, Mapping):
        return None
    chat_id = _text(chat.get("id"))
    message_id = _text(raw.get("message_id"))
    if not chat_id or not message_id:
        return None
    sender = raw.get("from")
    sender = sender if isinstance(sender, Mapping) else {}
    sender_id = _text(sender.get("id")) or chat_id
    first = _text(sender.get("first_name"))
    last = _text(sender.get("last_name"))
    sender_name = " ".join(part for part in (first, last) if part) or _text(
        sender.get("username")
    ) or None
    body = raw.get("text")
    if body is None:
        body = raw.get("caption")
    media, unsupported = _media_of(raw)
    thread = raw.get("message_thread_id")
    return TelegramMessage(
        chat_id=chat_id,
        message_id=message_id,
        sender_id=sender_id,
        text=None if body is None else str(body),
        sender_name=sender_name,
        chat_type=_chat_type(chat),
        thread_id=None if thread is None else _text(thread) or None,
        mentions_bot=_mentions_bot(raw, bot_username),
        reply_to_message_id=_text(raw.get("reply_to_message_id")) or None,
        media=media,
        unsupported_media=unsupported,
        locale=_text(sender.get("language_code")) or None,
        raw=raw,
    )


def callback_query_from_update(update: Mapping[str, Any]) -> TelegramCallbackQuery | None:
    """Extract a ``callback_query`` (inline-button press) from a raw update."""
    raw = _first_mapping(update, "callback_query")
    if raw is None:
        return None
    callback_id = _text(raw.get("id"))
    if not callback_id:
        return None
    message = raw.get("message")
    message = message if isinstance(message, Mapping) else {}
    chat = message.get("chat")
    chat = chat if isinstance(chat, Mapping) else {}
    sender = raw.get("from")
    sender = sender if isinstance(sender, Mapping) else {}
    thread = message.get("message_thread_id")
    return TelegramCallbackQuery(
        callback_query_id=callback_id,
        chat_id=_text(chat.get("id")),
        message_id=_text(message.get("message_id")),
        sender_id=_text(sender.get("id")),
        data=_text(raw.get("data")),
        thread_id=None if thread is None else _text(thread) or None,
        chat_type=_chat_type(chat) if chat else ChatType.PRIVATE,
        raw=raw,
    )


def conversation_of(
    account: str, chat_id: str, thread_id: str | None = None
) -> ConversationKey:
    return ConversationKey.of(PLATFORM, account, chat_id, thread_id)


def inbound_from_message_update(
    message: TelegramMessage,
    *,
    account: str,
    update_id: int | None = None,
    receipt_time: Any = None,
) -> InboundMessage:
    """Turn a normalised Telegram message into an ``InboundMessage``."""
    conversation = ConversationKey.of(PLATFORM, account, message.chat_id, message.thread_id)
    kwargs: dict[str, Any] = {
        "conversation": conversation,
        # The update id is the stable dedupe key when present; a bare message
        # (e.g. posted straight to ``handle_message``) falls back to its id.
        "event_id": str(update_id) if update_id is not None else message.event_id,
        "sender_id": message.sender_id,
        "text": message.text,
        "media_refs": message.media,
        "sender_name": message.sender_name,
        "chat_type": message.chat_type,
        "mentions_bot": message.mentions_bot,
        "reply_to_event_id": message.reply_to_message_id,
        "locale": message.locale,
        "metadata": {
            "telegram": {
                "chat_id": message.chat_id,
                "message_id": message.message_id,
                "thread_id": message.thread_id,
                "unsupported_media": list(message.unsupported_media),
            }
        },
    }
    if receipt_time is not None:
        kwargs["receipt_time"] = receipt_time
    return InboundMessage(**kwargs)


def inbound_from_callback_query(
    query: TelegramCallbackQuery,
    binding: Any,
    *,
    account: str,
    update_id: int | None = None,
    receipt_time: Any = None,
) -> InboundMessage:
    """Turn a button press into an ``InboundMessage`` carrying an interaction.

    ``binding`` is the :class:`~.rendering.CallbackBinding` decoded from the
    button's ``callback_data``.  Putting it under
    ``INTERACTION_METADATA_KEY`` is what lets the platform-neutral router pick
    it up with ``interaction_from_inbound`` -- the router never learns that a
    Telegram button was involved.
    """
    conversation = ConversationKey.of(PLATFORM, account, query.chat_id, query.thread_id)
    interaction: dict[str, Any] = {
        "kind": getattr(binding, "kind", "approval"),
        "request_id": getattr(binding, "request_id", ""),
        "decision": getattr(binding, "decision", None),
        "originating_message_id": query.message_id or getattr(
            binding, "originating_message_id", None
        ),
    }
    metadata: dict[str, Any] = {
        INTERACTION_METADATA_KEY: interaction,
        "telegram": {
            "chat_id": query.chat_id,
            "message_id": query.message_id,
            "callback_query_id": query.callback_query_id,
            "thread_id": query.thread_id,
        },
    }
    kwargs: dict[str, Any] = {
        "conversation": conversation,
        "event_id": str(update_id) if update_id is not None else f"callback:{query.callback_query_id}",
        "sender_id": query.sender_id,
        "text": None,
        "chat_type": query.chat_type,
        "mentions_bot": True,
        "metadata": metadata,
    }
    if receipt_time is not None:
        kwargs["receipt_time"] = receipt_time
    return InboundMessage(**kwargs)


def unknown_command_reply(command: Command) -> str:
    """Reply for a ``/something`` the gateway does not implement."""
    name = command.name or "/?"
    lines = [
        f"I don't know the command {name}.",
        "I can help with:",
        *[f"  {item}" for item in HELP_COMMANDS],
    ]
    return "\n".join(lines)


def unsupported_media_reply(kinds: Sequence[str]) -> str:
    """Reply for an attachment type the gateway cannot ingest yet."""
    names = [str(kind).replace("_", " ") for kind in kinds if str(kind)]
    listed = ", ".join(names) if names else "that attachment"
    return (
        f"I can't read {listed} yet - I only work with text right now. "
        "Please paste the important part as text and I'll pick it up."
    )
