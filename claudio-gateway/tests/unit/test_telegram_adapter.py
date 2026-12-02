"""Telegram adapter behaviour, asserted against a fake transport.

Hermetic by construction:

* no bot token -- :class:`RecordingTransport` never touches a network stack;
* no network -- every assertion reads the recorded ``(method, payload)`` pairs;
* no wall clock -- the throttle and the 429 retry take injected clocks/sleeps.

The gateway core under test is the real :class:`MessageRouter` + real
:class:`GatewayStore` (a temporary SQLite file) with a fake ``ClaudioClient``,
so the recorded Telegram call sequence is the one a real turn would produce.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any

from claudio_gateway.adapters.telegram import rendering as R
from claudio_gateway.adapters.telegram.adapter import (
    InMemoryOffsetStore,
    JsonFileOffsetStore,
    TelegramAdapter,
    TelegramAdapterSettings,
)
from claudio_gateway.adapters.telegram.transport import (
    BaseTelegramTransport,
    TelegramResponse,
)
from claudio_gateway.config import AccessSettings
from claudio_gateway.contracts import (
    ApprovalDecision,
    ConversationKey,
    OutboundMessage,
    OutboundPayload,
)
from claudio_gateway.router import MessageRouter
from claudio_gateway.store import GatewayStore

CHAT_ID = "42"
SENDER_ID = "777"
ACCOUNT = "default"


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------
class RecordingTransport(BaseTelegramTransport):
    """A fake raw transport that records calls and replays canned envelopes.

    It subclasses :class:`BaseTelegramTransport` on purpose: the 429
    ``retry_after`` policy then runs for real in tests instead of being stubbed
    away.
    """

    def __init__(self, *, sleeps: list[float], log: list[str]) -> None:
        super().__init__(max_retries=3, sleep=self._make_sleep(sleeps))
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.log = log
        self.sleeps = sleeps
        self.queued_updates: list[list[dict[str, Any]]] = []
        self.scripted: dict[str, list[TelegramResponse]] = {}
        self.closed = False
        self._next_message_id = 5000

    @staticmethod
    def _make_sleep(sleeps: list[float]):
        async def _sleep(delay: float) -> None:
            sleeps.append(float(delay))

        return _sleep

    def queue_updates(self, *updates: dict[str, Any]) -> None:
        self.queued_updates.append(list(updates))

    def script(self, method: str, *responses: TelegramResponse) -> None:
        self.scripted.setdefault(method, []).extend(responses)

    async def request(self, method: str, payload) -> TelegramResponse:
        self.calls.append((method, dict(payload)))
        self.log.append(f"call:{method}")
        scripted = self.scripted.get(method)
        if scripted:
            return scripted.pop(0)
        if method == "getUpdates":
            batch = self.queued_updates.pop(0) if self.queued_updates else []
            return TelegramResponse(ok=True, result=batch)
        if method == "sendMessage":
            self._next_message_id += 1
            return TelegramResponse(
                ok=True,
                result={"message_id": self._next_message_id, "chat": {"id": int(CHAT_ID)}},
            )
        return TelegramResponse(ok=True, result=True)

    async def aclose(self) -> None:
        self.closed = True

    # -- inspection helpers ------------------------------------------------
    @property
    def methods(self) -> list[str]:
        return [method for method, _ in self.calls]

    def payloads(self, wanted: str) -> list[dict[str, Any]]:
        return [payload for method, payload in self.calls if method == wanted]

    def sent_texts(self) -> list[str]:
        return [p.get("text", "") for m, p in self.calls if m == "sendMessage"]

    def edited_texts(self) -> list[str]:
        return [p.get("text", "") for m, p in self.calls if m == "editMessageText"]

    def last(self, method: str) -> dict[str, Any]:
        for name, payload in reversed(self.calls):
            if name == method:
                return payload
        raise AssertionError(f"no {method} call recorded; got {self.methods}")


class FakeRun:
    def __init__(self, run_id: str, *, final_text: str | None = None, status: str = "completed"):
        self.run_id = run_id
        self.final_text = final_text
        self.status = status


class FakeClaudio:
    """In-process stand-in for the Claudio service."""

    def __init__(self, *, answer: str = "Noted.") -> None:
        self.answer = answer
        self.sessions_created = 0
        self.submitted: list[tuple[str, str | None]] = []
        self.idempotency_keys: list[str | None] = []
        self.cancelled: list[str] = []
        self.decisions: list[tuple[str, ApprovalDecision]] = []
        self.active: Any | None = None
        self._sessions = 0

    async def create_session(self, conversation, *, metadata=None):
        self._sessions += 1
        self.sessions_created += 1
        return _SessionRef(f"sess-{self._sessions}")

    async def resume_session(self, conversation, session_id):
        return _SessionRef(session_id)

    async def submit_chat(self, session_id, message, *, idempotency_key=None):
        self.submitted.append((session_id, message.text))
        self.idempotency_keys.append(idempotency_key)
        return FakeRun(f"run-{len(self.submitted)}", final_text=self.answer)

    async def cancel_run(self, run_id):
        self.cancelled.append(run_id)

    async def active_run(self, session_id):
        return self.active

    async def list_pending_approvals(self, *, session_id=None):
        return ()

    async def submit_approval_decision(self, approval_id, decision, *, decided_by=None):
        self.decisions.append((approval_id, ApprovalDecision.parse(decision)))


class _SessionRef:
    def __init__(self, session_id: str) -> None:
        self.session_id = session_id


class LoggingOffsetStore(InMemoryOffsetStore):
    """Offset store that records *when* the offset was written."""

    def __init__(self, log: list[str]) -> None:
        super().__init__()
        self.log = log

    def set(self, account: str, offset: int) -> None:
        super().set(account, offset)
        self.log.append(f"offset:{offset}")


# ---------------------------------------------------------------------------
# update builders
# ---------------------------------------------------------------------------
def message_update(
    update_id: int,
    text: str | None,
    *,
    chat_id: str = CHAT_ID,
    message_id: int | None = None,
    sender_id: str = SENDER_ID,
    chat_type: str = "private",
    **extra: Any,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "message_id": message_id if message_id is not None else 5000 + update_id,
        "from": {"id": int(sender_id), "first_name": "Ada", "language_code": "en"},
        "chat": {"id": int(chat_id), "type": chat_type},
        "date": 1_700_000_000,
    }
    if text is not None:
        message["text"] = text
    message.update(extra)
    return {"update_id": update_id, "message": message}


def callback_update(
    update_id: int,
    *,
    callback_id: str,
    data: str,
    chat_id: str = CHAT_ID,
    message_id: int = 6001,
    sender_id: str = SENDER_ID,
) -> dict[str, Any]:
    return {
        "update_id": update_id,
        "callback_query": {
            "id": callback_id,
            "from": {"id": int(sender_id), "first_name": "Ada"},
            "message": {
                "message_id": message_id,
                "chat": {"id": int(chat_id), "type": "private"},
                "date": 1_700_000_000,
            },
            "data": data,
        },
    }


# ---------------------------------------------------------------------------
# harness
# ---------------------------------------------------------------------------
class TelegramHarness(unittest.IsolatedAsyncioTestCase):
    """Real router + real SQLite store + fake Claudio + fake Telegram transport."""

    answer = "Noted."

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.log: list[str] = []
        self.sleeps: list[float] = []
        self.now = {"t": 0.0}
        self.store = GatewayStore(Path(self._tmp.name) / "gateway.db")
        self.transport = RecordingTransport(sleeps=self.sleeps, log=self.log)
        self.claudio = FakeClaudio(answer=self.answer)
        self.offsets = LoggingOffsetStore(self.log)
        self.access = AccessSettings(
            allowed_platform_accounts=(ACCOUNT,),
            allowed_sender_ids={"telegram": (SENDER_ID,)},
        )
        self.router = MessageRouter(store=self.store, claudio=self.claudio, access=self.access)
        self.adapter = self._build_adapter()
        self.router.register_adapter(self.adapter)

    def _build_adapter(self, **settings_kwargs: Any) -> TelegramAdapter:
        settings = TelegramAdapterSettings(
            account=ACCOUNT,
            poll_timeout=0.0,
            delete_webhook_on_start=False,
            **settings_kwargs,
        )
        return TelegramAdapter(
            transport=self.transport,
            router=self.router,
            account=ACCOUNT,
            offset_store=self.offsets,
            settings=settings,
            sleep=self._sleep,
            clock=lambda: self.now["t"],
        )

    async def _sleep(self, delay: float) -> None:
        self.sleeps.append(float(delay))
        self.now["t"] += float(delay)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    async def send(self, update_id: int, text: str | None = None, **extra: Any):
        self.transport.queue_updates(message_update(update_id, text, **extra))
        return await self.adapter.poll_once()

    def conversation(self, chat_id: str = CHAT_ID) -> ConversationKey:
        return ConversationKey.of("telegram", ACCOUNT, chat_id)


class NormalTurnTests(TelegramHarness):
    async def test_natural_language_turn_produces_one_send_message(self) -> None:
        await self.send(1, "summarise the changelog")

        self.assertEqual(self.transport.methods, ["getUpdates", "sendMessage"])
        self.assertEqual(self.transport.sent_texts(), ["Noted."])
        payload = self.transport.last("sendMessage")
        self.assertEqual(payload["chat_id"], int(CHAT_ID))
        self.assertEqual(payload["reply_to_message_id"], 5001)
        self.assertEqual(self.claudio.submitted, [("sess-1", "summarise the changelog")])

    async def test_second_message_continues_the_same_session(self) -> None:
        await self.send(1, "first")
        await self.send(2, "second")

        self.assertEqual(self.claudio.sessions_created, 1)
        self.assertEqual(
            self.claudio.submitted, [("sess-1", "first"), ("sess-1", "second")]
        )
        self.assertEqual(self.transport.methods, ["getUpdates", "sendMessage"] * 2)

    async def test_inbound_update_id_is_used_as_the_idempotency_key(self) -> None:
        await self.send(7, "hello")
        self.assertEqual(self.claudio.idempotency_keys, ["7"])

    async def test_inbound_is_exposed_on_the_inbound_stream(self) -> None:
        await self.send(3, "streamed?")
        stream = self.adapter.inbound()
        message = await stream.__anext__()
        self.assertEqual(message.text, "streamed?")
        self.assertEqual(message.conversation, self.conversation())


class CommandTests(TelegramHarness):
    async def test_new_creates_a_fresh_session_and_replies(self) -> None:
        await self.send(1, "before")
        self.transport.calls.clear()
        self.log.clear()

        await self.send(2, "/new")

        self.assertEqual(self.claudio.sessions_created, 2)
        self.assertEqual(self.transport.methods, ["getUpdates", "sendMessage"])
        self.assertEqual(self.transport.sent_texts(), ["Started a new session: sess-2"])
        # /new itself is never submitted to Claudio as prose.
        self.assertEqual([text for _sid, text in self.claudio.submitted], ["before"])

    async def test_message_after_new_continues_the_new_session(self) -> None:
        await self.send(1, "before")
        await self.send(2, "/new")
        await self.send(3, "after")

        self.assertEqual(
            self.claudio.submitted,
            [("sess-1", "before"), ("sess-2", "after")],
        )

    async def test_command_mention_syntax_is_normalised(self) -> None:
        await self.send(1, "hi")
        await self.send(2, "/new@my_claudio_bot")
        self.assertEqual(self.claudio.sessions_created, 2)

    async def test_status_reports_the_mapped_session(self) -> None:
        await self.send(1, "hi")
        self.transport.calls.clear()

        await self.send(2, "/status")

        self.assertEqual(self.transport.methods, ["getUpdates", "sendMessage"])
        self.assertEqual(self.transport.sent_texts(), ["Session sess-1 is idle."])
        self.assertEqual(self.claudio.submitted, [("sess-1", "hi")])

    async def test_status_without_a_session_is_useful(self) -> None:
        await self.send(1, "/status")
        self.assertEqual(
            self.transport.sent_texts(), ["No session yet. Send a message first."]
        )

    async def test_stop_cancels_the_active_run(self) -> None:
        await self.send(1, "go")
        self.claudio.active = FakeRun("run-9", status="running")
        self.transport.calls.clear()

        await self.send(2, "/stop")

        self.assertEqual(self.claudio.cancelled, ["run-9"])
        self.assertEqual(self.transport.methods, ["getUpdates", "sendMessage"])
        self.assertEqual(self.transport.sent_texts(), ["Stopped run run-9."])

    async def test_stop_with_nothing_running_says_so(self) -> None:
        await self.send(1, "go")
        self.claudio.active = None
        self.transport.calls.clear()

        await self.send(2, "/stop")

        self.assertEqual(self.claudio.cancelled, [])
        self.assertEqual(
            self.transport.sent_texts(), ["Nothing is running in session sess-1."]
        )

    async def test_stop_without_a_session_is_useful(self) -> None:
        await self.send(1, "/stop")
        self.assertEqual(
            self.transport.sent_texts(), ["No session yet, so nothing to stop."]
        )


class UnknownInputTests(TelegramHarness):
    async def test_unknown_command_gets_a_useful_reply(self) -> None:
        await self.send(1, "/frobnicate the thing")

        texts = self.transport.sent_texts()
        self.assertEqual(len(texts), 1)
        self.assertTrue(texts[0].strip(), "reply must not be empty")
        self.assertIn("/frobnicate", texts[0])
        self.assertIn("/new", texts[0])
        # and it was never forwarded to Claudio
        self.assertEqual(self.claudio.submitted, [])

    async def test_unsupported_media_gets_a_useful_reply(self) -> None:
        await self.send(1, None, document={"file_id": "ABC", "file_name": "big.zip"})

        texts = self.transport.sent_texts()
        self.assertEqual(len(texts), 1)
        self.assertTrue(texts[0].strip())
        self.assertIn("document", texts[0])
        self.assertEqual(self.claudio.submitted, [])

    async def test_voice_and_sticker_are_reported_too(self) -> None:
        await self.send(1, None, voice={"file_id": "V1"})
        await self.send(2, None, sticker={"file_id": "S1"})
        texts = self.transport.sent_texts()
        self.assertEqual(len(texts), 2)
        self.assertIn("voice", texts[0])
        self.assertIn("sticker", texts[1])


class LengthLimitTests(TelegramHarness):
    async def test_long_final_response_is_split_under_4096_and_kept_whole(self) -> None:
        # Ends on a non-whitespace character: the router trims the run's final
        # text, so a trailing newline would legitimately not reach the chat.
        long_answer = ("chunk alpha beta.\n\n" * 700)[:9000].rstrip()
        self.claudio.answer = long_answer

        await self.send(1, "give me everything")

        parts = self.transport.sent_texts()
        self.assertGreater(len(parts), 1)
        for part in parts:
            self.assertLessEqual(len(part), 4096)
        self.assertEqual("".join(parts), long_answer)

    async def test_final_answer_is_delivered_exactly_once(self) -> None:
        answer = "final answer body"
        self.claudio.answer = answer

        await self.send(1, "ask")

        self.assertEqual(self.transport.sent_texts().count(answer), 1)

    async def test_replaying_a_delivery_key_does_not_send_twice(self) -> None:
        message = OutboundMessage(
            conversation=self.conversation(),
            payload=OutboundPayload(text="idempotent body"),
            delivery_key="answer:replay",
        )

        await self.adapter.deliver(message)
        before = len(self.transport.calls)
        again = await self.adapter.deliver(message)

        self.assertEqual(len(self.transport.calls), before)
        self.assertTrue(again.ok)
        self.assertEqual(self.transport.sent_texts().count("idempotent body"), 1)

    async def test_empty_payload_sends_nothing(self) -> None:
        result = await self.adapter.deliver(
            OutboundMessage(
                conversation=self.conversation(),
                payload=OutboundPayload(text=""),
                delivery_key="empty",
            )
        )
        self.assertTrue(result.ok)
        self.assertEqual(self.transport.methods, [])


class StreamingTests(TelegramHarness):
    async def test_progress_edits_are_throttled_and_final_sent_once(self) -> None:
        deltas = [f"tok{i} " for i in range(200)]

        async def fast_stream():
            for delta in deltas:
                self.now["t"] += 0.01  # 200 tokens in 2 virtual seconds
                yield delta

        result = await self.adapter.stream_reply(self.conversation(), fast_stream())

        edits = self.transport.payloads("editMessageText")
        # 2 virtual seconds at the configured 1 edit/s bound, plus the final edit.
        self.assertLessEqual(len(edits), 4, f"too many progress edits: {len(edits)}")
        self.assertLess(len(edits), len(deltas))
        final = "".join(deltas)
        delivered = [p["text"] for p in edits if p["text"] == final]
        delivered += [t for t in self.transport.sent_texts() if t == final]
        self.assertEqual(len(delivered), 1, "the final answer must be delivered once")
        self.assertTrue(result.ok)

    async def test_long_streamed_answer_is_split_and_complete(self) -> None:
        body = ("streamed chunk\n" * 900)[:9000]

        async def stream():
            for piece in [body[i : i + 500] for i in range(0, len(body), 500)]:
                self.now["t"] += 0.5
                yield piece

        await self.adapter.stream_reply(self.conversation(), stream())

        edits = self.transport.payloads("editMessageText")
        head = edits[-1]
        tails = self.transport.sent_texts()[1:]  # [0] is the "Working" placeholder
        self.assertEqual(head["text"] + "".join(t for t in tails), body)
        for part in tails:
            self.assertLessEqual(len(part), 4096)


class RateLimitTests(TelegramHarness):
    async def test_429_retry_after_is_honoured_then_the_call_succeeds(self) -> None:
        self.transport.script(
            "sendMessage",
            TelegramResponse(
                ok=False,
                error_code=429,
                description="Too Many Requests",
                retry_after=2.5,
            ),
        )

        await self.send(1, "hello")

        # Waited exactly what Telegram asked for, then retried instead of dropping.
        self.assertEqual(self.sleeps, [2.5])
        self.assertEqual(self.transport.methods.count("sendMessage"), 2)
        self.assertEqual(self.transport.sent_texts(), ["Noted.", "Noted."])
        self.assertEqual(self.transport.rate_limit_waits, [2.5])

    async def test_rate_limit_on_getupdates_is_retried_not_dropped(self) -> None:
        self.transport.script(
            "getUpdates",
            TelegramResponse(ok=False, error_code=429, retry_after=1.25, description="slow down"),
        )
        self.transport.queue_updates(message_update(1, "hi"))

        handled = await self.adapter.poll_once()

        self.assertEqual(self.sleeps, [1.25])
        self.assertEqual(self.transport.methods.count("getUpdates"), 2)
        self.assertEqual(handled, 1)


class ApprovalTests(TelegramHarness):
    async def _ask_for_approval(self, request_id: str = "appr-42") -> tuple[str, str]:
        result = await self.adapter.render_approval_request(
            self.conversation(),
            request_id=request_id,
            text="Claudio wants to run `deploy` \u2014 approve?",
        )
        self.assertTrue(result.ok)
        keyboard = self.transport.last("sendMessage")["reply_markup"]
        buttons = keyboard["inline_keyboard"][0]
        self.assertEqual([b["text"] for b in buttons], ["\u2705 Approve", "\u274c Deny"])
        self.router.record_approval(
            self.conversation(),
            request_id,
            originating_message_id=str(result.provider_message_id),
        )
        return buttons[0]["callback_data"], str(result.provider_message_id)

    async def test_approval_renders_bound_inline_buttons(self) -> None:
        data, _message_id = await self._ask_for_approval()

        self.assertIn(R.token_of("appr-42"), data)
        self.assertIn(R.token_of(self.conversation().canonical), data)
        self.assertLessEqual(len(data.encode("utf-8")), 64)

    async def test_approve_answers_callback_edits_message_and_notifies_claudio(self) -> None:
        data, message_id = await self._ask_for_approval()
        self.transport.calls.clear()

        await self.adapter.handle_update(
            callback_update(9, callback_id="cb-1", data=data, message_id=int(message_id))
        )

        self.assertEqual(
            self.transport.methods, ["answerCallbackQuery", "editMessageText", "sendMessage"]
        )
        self.assertEqual(
            self.transport.last("answerCallbackQuery")["callback_query_id"], "cb-1"
        )
        edit = self.transport.last("editMessageText")
        self.assertEqual(edit["message_id"], int(message_id))
        self.assertIn("Approved", edit["text"])
        self.assertEqual(edit["reply_markup"], {"inline_keyboard": []})
        self.assertEqual(self.claudio.decisions, [("appr-42", ApprovalDecision.APPROVE)])
        self.assertTrue(self.transport.sent_texts()[-1].strip())

    async def test_deny_marks_the_originating_message_as_denied(self) -> None:
        _approve_data, message_id = await self._ask_for_approval("appr-77")
        keyboard = self.transport.last("sendMessage")["reply_markup"]
        deny_data = keyboard["inline_keyboard"][0][1]["callback_data"]
        self.transport.calls.clear()

        await self.adapter.handle_update(
            callback_update(10, callback_id="cb-2", data=deny_data, message_id=int(message_id))
        )

        self.assertIn("editMessageText", self.transport.methods)
        self.assertIn("Denied", self.transport.last("editMessageText")["text"])
        self.assertEqual(self.claudio.decisions, [("appr-77", ApprovalDecision.DENY)])

    async def test_button_press_from_another_conversation_is_not_acted_on(self) -> None:
        data, message_id = await self._ask_for_approval("appr-99")
        self.transport.calls.clear()

        await self.adapter.handle_update(
            callback_update(
                11,
                callback_id="cb-3",
                data=data,
                chat_id="999",
                message_id=int(message_id),
            )
        )

        self.assertEqual(self.transport.methods, ["answerCallbackQuery"])
        self.assertEqual(self.claudio.decisions, [])

    async def test_stale_button_press_is_answered_not_dropped(self) -> None:
        await self.adapter.handle_update(
            callback_update(12, callback_id="cb-4", data="cl1|a|y|deadbeef|cafebab")
        )
        self.assertEqual(self.transport.methods, ["answerCallbackQuery"])
        self.assertTrue(self.transport.last("answerCallbackQuery")["show_alert"])


class ClarificationTests(TelegramHarness):
    async def test_question_goes_to_the_same_conversation_and_the_reply_is_linked(self) -> None:
        self.claudio.answer = "Clarification: which file should I patch?"

        await self.send(1, "fix the report")

        question = self.transport.sent_texts()[-1]
        self.assertIn("which file", question)
        self.assertEqual(self.transport.last("sendMessage")["chat_id"], int(CHAT_ID))
        pending = self.router.latest_pending(self.conversation(), "clarification")
        self.assertIsNotNone(pending)

        self.claudio.answer = "Patched."
        await self.send(2, "the pdf one")

        self.assertEqual(
            self.claudio.submitted,
            [("sess-1", "fix the report"), ("sess-1", "the pdf one")],
        )
        self.assertEqual(self.transport.last("sendMessage")["chat_id"], int(CHAT_ID))
        self.assertIsNone(self.router.latest_pending(self.conversation(), "clarification"))


class OffsetAndDeduplicationTests(TelegramHarness):
    async def test_update_id_is_persisted_before_the_reply_is_acknowledged(self) -> None:
        await self.send(1, "hello")
        self.assertIn("offset:1", self.log)
        self.assertLess(self.log.index("offset:1"), self.log.index("call:sendMessage"))

    async def test_polling_resumes_from_the_persisted_offset(self) -> None:
        self.transport.queue_updates(message_update(1, "a"), message_update(2, "b"))
        await self.adapter.poll_once()
        self.assertEqual(self.adapter.offset, 2)

        self.transport.queued_updates.clear()
        await self.adapter.poll_once()
        self.assertEqual(self.transport.last("getUpdates")["offset"], 3)

    async def test_a_new_adapter_resumes_from_the_saved_offset(self) -> None:
        self.transport.queue_updates(message_update(40, "a"))
        await self.adapter.poll_once()

        second = self._build_adapter()
        self.transport.queued_updates.clear()
        await second.poll_once()

        self.assertEqual(self.transport.last("getUpdates")["offset"], 41)

    async def test_duplicate_update_id_is_not_submitted_twice(self) -> None:
        update = message_update(5, "only once")

        await self.adapter.handle_update(update)
        await self.adapter.handle_update(dict(update))

        self.assertEqual(len(self.claudio.submitted), 1)
        self.assertEqual(self.transport.methods.count("sendMessage"), 1)

    async def test_duplicate_update_from_a_batch_is_not_submitted_twice(self) -> None:
        self.transport.queue_updates(message_update(6, "dup"), message_update(6, "dup"))
        await self.adapter.poll_once()
        self.assertEqual(len(self.claudio.submitted), 1)

    async def test_offset_survives_a_restart_through_the_json_store(self) -> None:
        path = Path(self._tmp.name) / "offsets.json"
        store = JsonFileOffsetStore(path)
        store.set(ACCOUNT, 12)
        self.assertEqual(JsonFileOffsetStore(path).get(ACCOUNT), 12)

    async def test_start_clears_a_stale_webhook_and_stop_closes_the_transport(self) -> None:
        settings = TelegramAdapterSettings(
            account=ACCOUNT, poll_timeout=0.0, delete_webhook_on_start=True
        )
        adapter = TelegramAdapter(
            transport=self.transport,
            router=self.router,
            account=ACCOUNT,
            offset_store=self.offsets,
            settings=settings,
            sleep=self._sleep,
            clock=lambda: self.now["t"],
        )
        await adapter.start()
        await adapter.stop()
        self.assertEqual(self.transport.methods[0], "deleteWebhook")
        self.assertTrue(self.transport.closed)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
