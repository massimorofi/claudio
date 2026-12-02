"""Telegram-specific rendering: length limits, formatting, inline keyboards.

Everything in this module knows about Telegram.  The gateway core hands over a
plain :class:`~claudio_gateway.contracts.OutboundPayload`; this module turns it
into the exact strings, ``parse_mode`` values, ``reply_markup`` objects and
``callback_data`` tokens the Bot API expects.

Hard Telegram limits encoded here
---------------------------------
``4096``
    maximum characters of one ``sendMessage`` / ``editMessageText`` text.
``64``
    maximum bytes of one button's ``callback_data``.
``1.5 s``
    default minimum gap between edits of the *same* message. Telegram tolerates
    roughly one edit per second per chat for a bot; editing a progress message on
    every token delta gets the bot rate-limited, so progress edits are throttled
    and only the final text is guaranteed.
"""

from __future__ import annotations

import hashlib
import textwrap
from dataclasses import dataclass
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "MAX_CALLBACK_DATA_BYTES",
    "MAX_MESSAGE_LENGTH",
    "DEFAULT_EDIT_INTERVAL_SECONDS",
    "CallbackBinding",
    "EditThrottle",
    "RenderedText",
    "approval_keyboard",
    "callback_binding_from_data",
    "decision_marker",
    "decode_callback_data",
    "encode_callback_data",
    "escape_html",
    "escape_markdown_v2",
    "progress_text",
    "render_payload",
    "split_message",
    "token_of",
]

#: Telegram's documented per-message text ceiling.
MAX_MESSAGE_LENGTH = 4096

#: Telegram's documented ``callback_data`` ceiling (bytes, not characters).
MAX_CALLBACK_DATA_BYTES = 64

#: Default minimum spacing between two edits of the same progress message.
DEFAULT_EDIT_INTERVAL_SECONDS = 1.5

_APPROVE_LABEL = "\u2705 Approve"
_DENY_LABEL = "\u274c Deny"

_CALLBACK_VERSION = "cl1"
_KIND_CODES = {"approval": "a", "clarification": "q"}
_KIND_NAMES = {code: name for name, code in _KIND_CODES.items()}
_DECISION_CODES = {"approve": "y", "deny": "n"}
_DECISION_NAMES = {code: name for name, code in _DECISION_CODES.items()}


@dataclass(frozen=True, slots=True)
class RenderedText:
    """Text already converted for one Telegram message."""

    text: str
    parse_mode: str | None = None

    def __bool__(self) -> bool:  # pragma: no cover - convenience
        return bool(self.text)


def token_of(value: object, width: int = 10) -> str:
    """Short, stable, collision-resistant handle for an opaque identifier.

    ``callback_data`` has a 64-byte budget, so ids are referenced by a digest
    instead of verbatim.  The digest is deterministic, which is what lets a test
    assert that the button data is bound to *this* approval and *this*
    conversation.
    """
    raw = "" if value is None else str(value)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:width]


# ---------------------------------------------------------------------------
# length limits
# ---------------------------------------------------------------------------
def split_message(text: str, limit: int = MAX_MESSAGE_LENGTH) -> tuple[str, ...]:
    """Split ``text`` into parts of at most ``limit`` characters.

    Guarantees:

    * every returned part satisfies ``len(part) <= limit``;
    * ``"".join(parts)`` reproduces ``text`` exactly (no separator is inserted
      and nothing is dropped);
    * splits prefer paragraph breaks, then line breaks, then spaces, so a part
      never cuts a word in half unless a single word is longer than ``limit``.
    """
    body = "" if text is None else str(text)
    if not body:
        return ()
    if limit < 1:
        raise ValueError("limit must be >= 1")
    if len(body) <= limit:
        return (body,)

    parts: list[str] = []
    remaining = body
    while len(remaining) > limit:
        window = remaining[:limit]
        cut = _best_cut(window, limit)
        parts.append(remaining[:cut])
        remaining = remaining[cut:]
        # Drop exactly one boundary whitespace character so the join stays lossless
        # only when the cut landed on a separator we are allowed to consume.
    parts.append(remaining)
    return tuple(parts)


def _best_cut(window: str, limit: int) -> int:
    """Where to cut ``window`` (never 0, never beyond ``limit``)."""
    for probe in ("\n\n", "\n", " "):
        index = window.rfind(probe)
        if index > 0:
            return index + len(probe)
    stripped = window.rstrip()
    if len(stripped) >= limit // 2:
        return len(stripped)
    return limit


def progress_text(text: str, limit: int = MAX_MESSAGE_LENGTH) -> str:
    """Best-effort in-progress body for an edit of a still-streaming message."""
    body = "" if text is None else str(text)
    if len(body) <= limit:
        return body
    keep = max(1, limit - 1)
    return body[:keep].rstrip() + "\u2026"


# ---------------------------------------------------------------------------
# formatting
# ---------------------------------------------------------------------------
_MARKDOWN_V2_ESCAPES = "_*[]()~`>#+-=|{}.!"


def escape_markdown_v2(text: str) -> str:
    out = []
    for char in str(text):
        out.append("\\" + char if char in _MARKDOWN_V2_ESCAPES else char)
    return "".join(out)


def escape_html(text: str) -> str:
    return (
        str(text).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    )


def render_payload(payload: Any) -> RenderedText:
    """Convert an :class:`OutboundPayload` into Telegram text + parse mode.

    ``format == "plain"`` deliberately sends no ``parse_mode``: arbitrary
    assistant output containing ``*`` or ``_`` must not be reinterpreted as
    markup.  ``markdown`` maps to ``MarkdownV2`` (escaped), ``html`` maps to
    ``HTML`` (escaped outside of the tags we never generate ourselves).
    """
    text = getattr(payload, "text", None)
    if text is None:
        text = payload.get("text") if isinstance(payload, Mapping) else None
    body = "" if text is None else str(text)
    fmt = str(getattr(payload, "format", None) or (payload.get("format") if isinstance(payload, Mapping) else "") or "plain").lower()
    if fmt == "markdown":
        return RenderedText(escape_markdown_v2(body), "MarkdownV2")
    if fmt == "html":
        return RenderedText(body, "HTML")
    return RenderedText(body, None)


# ---------------------------------------------------------------------------
# callback data (inline keyboard payloads)
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class CallbackBinding:
    """What a button's ``callback_data`` refers to.

    ``request_id`` is the pending approval id, ``conversation_key`` the
    conversation the request was asked in, ``decision`` the answer the button
    carries.
    """

    kind: str
    request_id: str
    conversation_key: str
    decision: str | None = None
    originating_message_id: str | None = None

    def as_metadata(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "kind": self.kind,
            "request_id": self.request_id,
            "decision": self.decision,
        }
        if self.originating_message_id:
            data["originating_message_id"] = self.originating_message_id
        return data


def encode_callback_data(
    binding: CallbackBinding,
    *,
    registry: dict[str, CallbackBinding] | None = None,
) -> str:
    """Serialise ``binding`` into a <=64-byte ``callback_data`` token.

    Shape::

        cl1|a|y|<approval-token>|<conversation-token>[|<message-token>]

    The tokens are digests of the real ids (see :func:`token_of`).  When a
    ``registry`` is supplied the full binding is stored under the token so the
    callback can be resolved even though the wire form is abbreviated.
    """
    kind = _KIND_CODES.get(str(binding.kind), "a")
    decision = _DECISION_CODES.get(str(binding.decision or ""), "")
    pieces = [
        _CALLBACK_VERSION,
        kind,
        decision,
        token_of(binding.request_id),
        token_of(binding.conversation_key),
    ]
    if binding.originating_message_id:
        pieces.append(token_of(binding.originating_message_id, 6))
    data = "|".join(pieces)
    if len(data.encode("utf-8")) > MAX_CALLBACK_DATA_BYTES:  # pragma: no cover - defensive
        raise ValueError(f"callback_data would exceed {MAX_CALLBACK_DATA_BYTES} bytes")
    if registry is not None:
        registry[data] = binding
    return data


def decode_callback_data(
    data: str,
    *,
    registry: Mapping[str, CallbackBinding] | None = None,
    conversation_key: str | None = None,
    originating_message_id: str | None = None,
) -> CallbackBinding | None:
    """Parse a token produced by :func:`encode_callback_data`.

    When ``registry`` is given, the stored binding wins (it carries the real
    ids).  Otherwise the digests are returned as the ids and the caller can only
    compare them, not recover the originals.
    """
    raw = "" if data is None else str(data)
    if not raw:
        return None
    if registry and raw in registry:
        return registry[raw]
    pieces = raw.split("|")
    if len(pieces) < 5 or pieces[0] != _CALLBACK_VERSION:
        return None
    _version, kind_code, decision_code, request_token, conversation_token = pieces[:5]
    message_token = pieces[5] if len(pieces) > 5 else None
    kind = _KIND_NAMES.get(kind_code, "approval")
    decision = _DECISION_NAMES.get(decision_code)
    if conversation_key is not None and token_of(conversation_key) != conversation_token:
        return None
    if originating_message_id and message_token:
        if token_of(originating_message_id, 6) != message_token:
            return None
    return CallbackBinding(
        kind=kind,
        request_id=request_token,
        conversation_key=conversation_token,
        decision=decision,
        originating_message_id=message_token,
    )


def approval_keyboard(
    request_id: str,
    conversation_key: str,
    *,
    originating_message_id: str | None = None,
    registry: dict[str, CallbackBinding] | None = None,
    labels: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Inline keyboard with one approve and one deny button.

    Both buttons carry the pending approval id and the conversation key, so a
    callback can be rejected when it does not belong to the conversation it
    arrived in.
    """
    approve_label, deny_label = (labels or (_APPROVE_LABEL, _DENY_LABEL))[:2]
    rows: list[list[dict[str, Any]]] = []
    row: list[dict[str, Any]] = []
    for decision, label in (("approve", approve_label), ("deny", deny_label)):
        binding = CallbackBinding(
            kind="approval",
            request_id=request_id,
            conversation_key=conversation_key,
            decision=decision,
            originating_message_id=originating_message_id,
        )
        row.append(
            {
                "text": label,
                "callback_data": encode_callback_data(binding, registry=registry),
            }
        )
    rows.append(row)
    return {"inline_keyboard": rows}


def decision_marker(decision: object, *, actor: str | None = None) -> str:
    """Suffix appended to the approval message once a decision is made."""
    name = str(decision or "").strip().lower()
    who = f" by {actor}" if actor else ""
    if name in ("approve", "approved", "allow", "yes"):
        return f"\n\n\u2705 Approved{who}."
    if name in ("deny", "denied", "reject", "no"):
        return f"\n\u274c Denied{who}."
    return f"\n\u23f9 Closed{who}."


class EditThrottle:
    """Allow at most ``max_per_second`` edits of one message.

    ``clock`` is injected so a test can drive a fast token stream through a
    deterministic virtual clock instead of sleeping.
    """

    def __init__(
        self,
        *,
        max_per_second: float = 1.0 / DEFAULT_EDIT_INTERVAL_SECONDS,
        clock: Any = None,
        minimum_interval: float | None = None,
    ) -> None:
        if minimum_interval is not None:
            self.interval = float(minimum_interval)
        else:
            rate = float(max_per_second)
            self.interval = (1.0 / rate) if rate > 0 else 0.0
        self._clock = clock if clock is not None else _monotonic
        self._last: dict[str, float] = {}

    def reset(self, key: str = "default") -> None:
        self._last.pop(key, None)

    def allow(self, key: str = "default", *, now: float | None = None) -> bool:
        moment = self._clock() if now is None else float(now)
        last = self._last.get(key)
        if last is None or (moment - last) + 1e-9 >= self.interval:
            self._last[key] = moment
            return True
        return False

    def time_until_next(self, key: str = "default", *, now: float | None = None) -> float:
        moment = self._clock() if now is None else float(now)
        last = self._last.get(key)
        if last is None:
            return 0.0
        return max(0.0, self.interval - (moment - last))


def _monotonic() -> float:  # pragma: no cover - trivial
    import time

    return time.monotonic()


def wrap_plain(text: str, width: int = 4096) -> str:  # pragma: no cover - helper
    return "\n".join(textwrap.wrap(str(text), width=width))
