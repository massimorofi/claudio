"""Shared helpers for the integration tests: fake platform transport + config."""
from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, AsyncIterator

from claudio_gateway.config import Settings, load_config
from claudio_gateway.contracts import ConversationKey, DeliveryResult, InboundMessage

#: Strings a privacy test plants and then proves never reach the logs.
KNOWN_BOT_TOKEN = "7300000:AAKnownBotToken-zzz9f3a"
KNOWN_CLAUDIO_TOKEN = "claudio-bearer-known-7b2c1d"
DISTINCTIVE_BODY = "ZZ-DISTINCTIVE-MESSAGE-BODY-QQ"

FIXTURE_TOML = """
[claudio]
token = "{claudio_token}"
base_url = "{base_url}"
timeout_seconds = 5.0
connect_timeout_seconds = 2.0
healthcheck_mode = "resolve"

[access]
allowed_platform_accounts = ["claudio"]
allowed_chat_ids = {{ telegram = ["1000"] }}
allowed_sender_ids = {{ telegram = ["555"] }}
unauthorized_behavior = "deny"

[retry]
max_attempts = 3

[database]
data_dir = "{data_dir}"

[logging]
level = "DEBUG"

[[adapters]]
platform = "telegram"
account = "claudio"
enabled = true
token = "{bot_token}"
"""


def make_settings(
    tmp: Path,
    base_url: str,
    *,
    bot_token: str = KNOWN_BOT_TOKEN,
    claudio_token: str = KNOWN_CLAUDIO_TOKEN,
) -> Settings:
    """Write a real config file for the stub and load it through ``load_config``."""
    path = tmp / "gateway.toml"
    path.write_text(
        FIXTURE_TOML.format(
            claudio_token=claudio_token,
            base_url=base_url,
            data_dir=tmp / "data",
            bot_token=bot_token,
        ),
        encoding="utf-8",
    )
    return load_config(str(path))


def conversation() -> ConversationKey:
    return ConversationKey(
        platform="telegram", platform_account="claudio", chat_id="1000"
    )


def inbound(text: str = DISTINCTIVE_BODY, event_id: str = "42") -> InboundMessage:
    return InboundMessage(
        conversation=conversation(), event_id=event_id, sender_id="555", text=text
    )


class FakePlatformTransport:
    """In-memory stand-in for a platform long-polling transport.

    Satisfies the ``PlatformAdapter`` contract: ``inbound()`` yields queued
    events, ``deliver`` records what the gateway tried to send.
    """

    platform = "telegram"

    def __init__(self, account: str = "claudio") -> None:
        self.platform_account = account
        self._queue: asyncio.Queue[InboundMessage] = asyncio.Queue()
        self.delivered: list[Any] = []
        self.started = 0
        self.stopped = 0

    async def start(self) -> None:
        self.started += 1

    async def stop(self) -> None:
        self.stopped += 1

    def push(self, message: InboundMessage) -> None:
        self._queue.put_nowait(message)

    async def inbound(self) -> AsyncIterator[InboundMessage]:
        while True:
            message = await self._queue.get()
            yield message

    async def deliver(self, message: Any) -> DeliveryResult:
        self.delivered.append(message)
        return DeliveryResult(
            ok=True,
            delivery_key=getattr(message, "delivery_key", "fake"),
            provider_message_id=f"pm-{len(self.delivered)}",
        )

    @property
    def texts(self) -> list[str]:
        out: list[str] = []
        for message in self.delivered:
            payload = getattr(message, "payload", None)
            if isinstance(payload, dict):
                out.append(str(payload.get("text", "")))
            else:
                out.append(str(payload))
        return out

    async def wait_for_texts(self, count: int, timeout: float = 10.0) -> list[str]:
        async def watch() -> None:
            while len(self.delivered) < count:
                await asyncio.sleep(0.01)

        await asyncio.wait_for(watch(), timeout)
        return self.texts
