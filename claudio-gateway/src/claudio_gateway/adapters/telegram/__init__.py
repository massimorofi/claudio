"""Telegram platform adapter.

This package is the *only* place in the gateway that knows Telegram exists.
Transport calls, command syntax, callback-query payloads, the 4096-character
message limit and inline-keyboard formatting all live here:

``transport``
    one thin async object for the Bot HTTP API (``getUpdates``, ``sendMessage``,
    ``editMessageText``, ``answerCallbackQuery``), with 429 ``retry_after``
    handling. Tests inject a fake; no bot token is ever required.
``handlers``
    raw ``Update`` dicts -> platform-neutral ``InboundMessage`` (plus the
    unknown-command and unsupported-media replies).
``rendering``
    outbound payloads -> Telegram text, length-safe splits, inline keyboards,
    progress-edit throttling.
``adapter``
    the ``PlatformAdapter`` implementation: long polling with a persisted
    ``getUpdates`` offset, idempotent delivery and approval button flow.

An optional Telegram SDK may be declared as a pip extra; nothing here imports it,
and the test suite never needs one.
"""

from __future__ import annotations

from .adapter import (
    InMemoryOffsetStore,
    JsonFileOffsetStore,
    OffsetStore,
    TelegramAdapter,
    TelegramAdapterSettings,
)
from .transport import (
    BaseTelegramTransport,
    HttpxTelegramTransport,
    TelegramError,
    TelegramRateLimited,
    TelegramResponse,
)

__all__ = [
    "BaseTelegramTransport",
    "HttpxTelegramTransport",
    "InMemoryOffsetStore",
    "JsonFileOffsetStore",
    "OffsetStore",
    "TelegramAdapter",
    "TelegramAdapterSettings",
    "TelegramError",
    "TelegramRateLimited",
    "TelegramResponse",
]
