"""Telegram rendering rules: length limits, formatting, buttons, throttling.

Pure unit tests -- no transport, no clock surprises (the throttle takes an
injected virtual clock).
"""

from __future__ import annotations

import unittest

from claudio_gateway.adapters.telegram import rendering as R
from claudio_gateway.contracts import OutboundPayload


class SplitMessageTests(unittest.TestCase):
    def test_short_text_is_one_part(self) -> None:
        self.assertEqual(R.split_message("hello"), ("hello",))

    def test_empty_text_has_no_parts(self) -> None:
        self.assertEqual(R.split_message(""), ())

    def test_exactly_at_the_limit_is_not_split(self) -> None:
        text = "x" * R.MAX_MESSAGE_LENGTH
        self.assertEqual(R.split_message(text), (text,))

    def test_long_text_parts_stay_under_the_limit_and_preserve_content(self) -> None:
        text = ("paragraph one\n\n" * 900)[:9000]
        parts = R.split_message(text)
        self.assertGreater(len(parts), 1)
        for part in parts:
            self.assertLessEqual(len(part), R.MAX_MESSAGE_LENGTH)
        self.assertEqual("".join(parts), text)

    def test_split_prefers_a_word_boundary(self) -> None:
        text = " ".join(f"word{i}" for i in range(2000))
        parts = R.split_message(text, limit=100)
        for part in parts[:-1]:
            self.assertTrue(part.endswith(" ") or part[-1].isalnum(), part[-6:])
        self.assertEqual("".join(parts), text)

    def test_single_oversized_word_is_hard_cut(self) -> None:
        text = "a" * 5000
        parts = R.split_message(text, limit=4096)
        self.assertEqual([len(p) for p in parts], [4096, 904])
        self.assertEqual("".join(parts), text)

    def test_progress_text_is_capped(self) -> None:
        capped = R.progress_text("y" * 5000, limit=100)
        self.assertLessEqual(len(capped), 100)
        self.assertTrue(capped.endswith("\u2026"))


class FormattingTests(unittest.TestCase):
    def test_plain_payload_sends_no_parse_mode(self) -> None:
        rendered = R.render_payload(OutboundPayload(text="a *b* _c_", format="plain"))
        self.assertEqual(rendered.parse_mode, None)
        self.assertEqual(rendered.text, "a *b* _c_")

    def test_markdown_payload_uses_markdownv2_and_escapes(self) -> None:
        rendered = R.render_payload(OutboundPayload(text="a *b*", format="markdown"))
        self.assertEqual(rendered.parse_mode, "MarkdownV2")
        self.assertEqual(rendered.text, "a \\*b\\*")

    def test_html_payload_uses_html(self) -> None:
        rendered = R.render_payload(OutboundPayload(text="<b>hi</b>", format="html"))
        self.assertEqual(rendered.parse_mode, "HTML")

    def test_escape_helpers(self) -> None:
        self.assertEqual(R.escape_html("a<b>&c"), "a&lt;b&gt;&amp;c")
        self.assertEqual(R.escape_markdown_v2("1.5"), "1\\.5")


class CallbackDataTests(unittest.TestCase):
    def setUp(self) -> None:
        self.binding = R.CallbackBinding(
            kind="approval",
            request_id="appr-123",
            conversation_key="telegram:default:42",
            decision="approve",
            originating_message_id="900",
        )

    def test_callback_data_fits_telegrams_byte_budget(self) -> None:
        data = R.encode_callback_data(self.binding)
        self.assertLessEqual(len(data.encode("utf-8")), R.MAX_CALLBACK_DATA_BYTES)

    def test_callback_data_is_bound_to_the_approval_and_conversation(self) -> None:
        data = R.encode_callback_data(self.binding)
        self.assertIn(R.token_of("appr-123"), data)
        self.assertIn(R.token_of("telegram:default:42"), data)

    def test_round_trip_through_a_registry_recovers_the_ids(self) -> None:
        registry: dict[str, R.CallbackBinding] = {}
        data = R.encode_callback_data(self.binding, registry=registry)
        decoded = R.decode_callback_data(data, registry=registry)
        self.assertIsNotNone(decoded)
        self.assertEqual(decoded.request_id, "appr-123")
        self.assertEqual(decoded.conversation_key, "telegram:default:42")
        self.assertEqual(decoded.decision, "approve")

    def test_decode_rejects_a_foreign_conversation(self) -> None:
        data = R.encode_callback_data(self.binding)
        self.assertIsNone(
            R.decode_callback_data(data, conversation_key="telegram:default:999")
        )

    def test_decode_rejects_garbage(self) -> None:
        self.assertIsNone(R.decode_callback_data("not-ours"))
        self.assertIsNone(R.decode_callback_data(""))

    def test_approval_keyboard_has_approve_and_deny(self) -> None:
        registry: dict[str, R.CallbackBinding] = {}
        keyboard = R.approval_keyboard(
            "appr-123", "telegram:default:42", registry=registry
        )
        rows = keyboard["inline_keyboard"]
        self.assertEqual(len(rows), 1)
        self.assertEqual([button["text"] for button in rows[0]], ["\u2705 Approve", "\u274c Deny"])
        decisions = [button["callback_data"] for button in rows[0]]
        self.assertNotEqual(decisions[0], decisions[1])
        for data in decisions:
            self.assertLessEqual(len(data.encode("utf-8")), R.MAX_CALLBACK_DATA_BYTES)
            decoded = R.decode_callback_data(data, registry=registry)
            self.assertEqual(decoded.request_id, "appr-123")
            self.assertEqual(decoded.conversation_key, "telegram:default:42")
        self.assertEqual(R.decode_callback_data(decisions[0], registry=registry).decision, "approve")
        self.assertEqual(R.decode_callback_data(decisions[1], registry=registry).decision, "deny")

    def test_decision_marker(self) -> None:
        self.assertIn("Approved", R.decision_marker("approve", actor="ada"))
        self.assertIn("Denied", R.decision_marker("deny"))


class EditThrottleTests(unittest.TestCase):
    def test_at_most_one_edit_per_interval(self) -> None:
        now = {"t": 0.0}
        throttle = R.EditThrottle(max_per_second=2.0, clock=lambda: now["t"])
        allowed = 0
        for _step in range(100):
            now["t"] += 0.01
            if throttle.allow("m1"):
                allowed += 1
        # 100 steps of 10 ms = 1 s of virtual time at 2 edits/s -> ~2 edits.
        self.assertLessEqual(allowed, 3)
        self.assertGreaterEqual(allowed, 1)

    def test_first_edit_is_always_allowed(self) -> None:
        throttle = R.EditThrottle(max_per_second=1.0, clock=lambda: 5.0)
        self.assertTrue(throttle.allow("m"))
        self.assertFalse(throttle.allow("m"))

    def test_throttle_is_per_message(self) -> None:
        now = {"t": 0.0}
        throttle = R.EditThrottle(max_per_second=1.0, clock=lambda: now["t"])
        self.assertTrue(throttle.allow("a"))
        self.assertTrue(throttle.allow("b"))
        self.assertFalse(throttle.allow("a"))

    def test_time_until_next_counts_down(self) -> None:
        now = {"t": 0.0}
        throttle = R.EditThrottle(max_per_second=1.0, clock=lambda: now["t"])
        throttle.allow("m")
        self.assertAlmostEqual(throttle.time_until_next("m"), 1.0)
        now["t"] = 0.5
        self.assertAlmostEqual(throttle.time_until_next("m"), 0.5)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
