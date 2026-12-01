"""One thin async transport for the Telegram Bot HTTP API.

Every Telegram HTTP call made by the gateway goes through exactly one object of
this module.  That is what makes the adapter testable: a test injects a fake
transport, records ``(method, payload)`` pairs and returns canned Bot-API
envelopes, so no bot token and no network are involved.

Why a hand-written transport instead of an SDK
----------------------------------------------
The Telegram Bot API is a small JSON-over-HTTPS surface (``sendMessage``,
``editMessageText``, ``answerCallbackQuery``, ``getUpdates``, ...).  Depending
on a third-party Telegram SDK would put a hard runtime requirement on the whole
gateway for the sake of a handful of POSTs, and it would make the "no platform
SDK outside ``adapters/telegram/``" rule harder to check.  An SDK is therefore
declared only as an *optional extra* in ``pyproject.toml`` and is never imported
by test code.

Retry policy lives in :class:`BaseTelegramTransport`, i.e. *above* the single
raw HTTP attempt (:meth:`BaseTelegramTransport.request`).  A fake transport only
implements ``request``, so the 429 handling is exercised by tests exactly the
same way it runs in production.
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Protocol, runtime_checkable

__all__ = [
    "API_BASE_URL",
    "BOT_TOKEN_ENVIRONMENT_VARIABLE",
    "BaseTelegramTransport",
    "HttpxTelegramTransport",
    "RawTelegramTransport",
    "TelegramError",
    "TelegramRateLimited",
    "TelegramResponse",
    "TelegramTransport",
    "SleepLike",
]

#: Documented Bot API root.  Overridable so a test can point at a local server.
API_BASE_URL = "https://api.telegram.org"

#: Where the token is read from when a transport is built from the environment.
#: The token is never required at import time and never required by tests.
BOT_TOKEN_ENVIRONMENT_VARIABLE = "CLAUDIO_TELEGRAM_BOT_TOKEN"

#: ``asyncio.sleep``-shaped callable; injected so tests never really wait.
SleepLike = Callable[[float], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class TelegramResponse:
    """One decoded Bot API envelope (``ok`` / ``result`` / ``description``)."""

    ok: bool
    result: Any = None
    description: str = ""
    error_code: int | None = None
    retry_after: float | None = None

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any], *, http_status: int = 200) -> "TelegramResponse":
        """Build from a raw JSON body plus the HTTP status that carried it."""
        body = dict(payload)
        ok = bool(body.get("ok", http_status < 400))
        error_code = body.get("error_code")
        if error_code is None and http_status >= 400:
            error_code = int(http_status)
        parameters = body.get("parameters")
        retry_after: float | None = None
        if isinstance(parameters, Mapping):
            raw = parameters.get("retry_after")
            if raw is not None:
                try:
                    retry_after = max(0.0, float(raw))
                except (TypeError, ValueError):
                    retry_after = None
        if http_status == 429 and retry_after is None:
            retry_after = 1.0
        return cls(
            ok=ok,
            result=body.get("result"),
            description=str(body.get("description") or ""),
            error_code=None if error_code is None else int(error_code),
            retry_after=retry_after,
        )


class TelegramError(RuntimeError):
    """A Telegram method failed. Carries the method name and API description."""

    def __init__(
        self,
        method: str,
        description: str = "",
        *,
        code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"{method} failed: {description or 'no description'}")
        self.method = method
        self.description = description
        self.code = code
        self.retry_after = retry_after


class TelegramRateLimited(TelegramError):
    """HTTP 429. ``retry_after`` is the delay Telegram asked us to wait."""

    def __init__(self, method: str, *, retry_after: float, description: str = "") -> None:
        super().__init__(
            method,
            description or "Too Many Requests",
            code=429,
            retry_after=max(0.0, float(retry_after)),
        )


@runtime_checkable
class RawTelegramTransport(Protocol):
    """A single, non-retrying Bot API request."""

    async def request(self, method: str, payload: Mapping[str, Any]) -> TelegramResponse:
        """Perform one ``POST /bot<token>/<method>`` and decode the envelope."""
        ...

    async def aclose(self) -> None:
        """Release the underlying connection pool."""
        ...


@runtime_checkable
class TelegramTransport(Protocol):
    """What :class:`~claudio_gateway.adapters.telegram.adapter.TelegramAdapter` uses."""

    async def call(self, method: str, payload: Mapping[str, Any] | None = None) -> Any:
        """Call a Bot API method, honouring ``retry_after``; return ``result``."""
        ...

    async def aclose(self) -> None:
        ...


class BaseTelegramTransport:
    """Retry policy shared by every transport implementation.

    Subclasses implement :meth:`request` (one raw attempt).  :meth:`call`
    adds the documented behaviour for 429 responses: wait exactly the number of
    seconds Telegram asked for, retry, and only give up after ``max_retries``
    so a rate limit is never silently dropped.
    """

    #: methods that mutate nothing and are therefore safe to retry
    retryable_methods = frozenset(
        {
            "getUpdates",
            "getMe",
            "sendMessage",
            "editMessageText",
            "answerCallbackQuery",
            "deleteMessage",
            "sendChatAction",
            "setMyCommands",
        }
    )

    def __init__(
        self,
        *,
        max_retries: int = 3,
        sleep: SleepLike | None = None,
        on_retry: Callable[[str, float, int], None] | None = None,
    ) -> None:
        self.max_retries = max(0, int(max_retries))
        self._sleep = sleep or asyncio.sleep
        self._on_retry = on_retry
        self.rate_limit_waits: list[float] = []

    async def call(self, method: str, payload: Mapping[str, Any] | None = None) -> Any:
        body = dict(payload or {})
        attempt = 0
        while True:
            try:
                response = await self.request(method, body)
            except TelegramRateLimited as exc:
                if attempt >= self.max_retries:
                    raise
                delay = float(exc.retry_after or 0.0)
                self._note_wait(method, delay, attempt)
                await self._sleep(delay)
                attempt += 1
                continue
            if response.ok:
                return response.result
            if response.retry_after is not None:
                if attempt >= self.max_retries:
                    raise TelegramRateLimited(
                        method, retry_after=response.retry_after, description=response.description
                    )
                self._note_wait(method, float(response.retry_after), attempt)
                await self._sleep(float(response.retry_after))
                attempt += 1
                continue
            raise TelegramError(
                method, response.description, code=response.error_code
            )

    def _note_wait(self, method: str, delay: float, attempt: int) -> None:
        self.rate_limit_waits.append(delay)
        if self._on_retry is not None:
            self._on_retry(method, delay, attempt)

    async def request(self, method: str, payload: Mapping[str, Any]) -> TelegramResponse:
        raise NotImplementedError

    async def aclose(self) -> None:  # pragma: no cover - nothing to release
        return None


class HttpxTelegramTransport(BaseTelegramTransport):
    """Production transport: ``httpx`` against the documented Bot HTTP API.

    ``httpx`` is imported lazily so that importing the adapter package (and
    therefore running the unit tests) never requires a network stack.
    """

    def __init__(
        self,
        bot_token: str | None = None,
        *,
        base_url: str = API_BASE_URL,
        client: Any | None = None,
        timeout: float = 60.0,
        max_retries: int = 3,
        sleep: SleepLike | None = None,
    ) -> None:
        super().__init__(max_retries=max_retries, sleep=sleep)
        self._token = str(bot_token or os.environ.get(BOT_TOKEN_ENVIRONMENT_VARIABLE) or "").strip()
        if not self._token and client is None:
            raise TelegramError(
                "configure",
                f"no Telegram bot token: pass bot_token= or set "
                f"{BOT_TOKEN_ENVIRONMENT_VARIABLE}",
            )
        self._base_url = base_url.rstrip("/")
        self._timeout = float(timeout)
        self._client = client
        self._owns_client = client is None

    @property
    def method_url(self) -> str:  # pragma: no cover - debugging aid
        return f"{self._base_url}/bot<redacted>"

    def url_for(self, method: str) -> str:
        return f"{self._base_url}/bot{self._token}/{method}"

    async def _ensure_client(self) -> Any:
        if self._client is None:
            import httpx  # declared as a hard dependency of the gateway package

            self._client = httpx.AsyncClient(timeout=self._timeout)
            self._owns_client = True
        return self._client

    async def request(self, method: str, payload: Mapping[str, Any]) -> TelegramResponse:
        client = await self._ensure_client()
        response = await client.post(self.url_for(method), json=dict(payload))
        try:
            body = response.json()
        except ValueError:
            body = {"ok": response.status_code < 400, "description": response.text[:200]}
        if not isinstance(body, Mapping):
            body = {"ok": False, "description": "malformed JSON envelope"}
        return TelegramResponse.from_payload(body, http_status=int(response.status_code))

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            close = getattr(self._client, "aclose", None)
            if close is not None:
                await close()
            self._client = None
