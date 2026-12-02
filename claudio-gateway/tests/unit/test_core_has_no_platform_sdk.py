"""Guard: no Telegram (or any platform) knowledge outside ``adapters/telegram/``.

The whole point of the adapter boundary is that the gateway core stays
platform-neutral.  This test makes that enforceable instead of aspirational: it
scans every shipped module *outside* ``adapters/telegram/`` and fails if any of
them imports a Telegram SDK or contains a raw Telegram Bot-API string.
"""

from __future__ import annotations

import unittest
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parents[2] / "src" / "claudio_gateway"
ADAPTER_DIR = SRC_ROOT / "adapters" / "telegram"

#: Raw Telegram Bot API / SDK markers that must never appear outside the adapter.
FORBIDDEN_STRINGS = (
    "getUpdates",
    "sendMessage",
    "callback_query",
)

FORBIDDEN_IMPORTS = (
    "import telegram",
    "from telegram",
    "import telethon",
    "from telethon",
    "import pytesseract",  # never seen as a real dep, kept as a canary
    "from pyrogram",
    "import pyrogram",
)


def python_files_outside_adapter() -> list[Path]:
    files: list[Path] = []
    for path in sorted(SRC_ROOT.rglob("*.py")):
        try:
            path.relative_to(ADAPTER_DIR)
        except ValueError:
            files.append(path)
        else:
            continue
    return files


class CoreHasNoPlatformSdk(unittest.TestCase):
    def test_adapter_package_actually_exists(self) -> None:
        """The guard is only meaningful if the adapter package is present."""
        self.assertTrue(ADAPTER_DIR.is_dir(), f"missing {ADAPTER_DIR}")
        for name in ("adapter.py", "handlers.py", "rendering.py", "transport.py"):
            self.assertTrue((ADAPTER_DIR / name).is_file(), f"missing adapters/telegram/{name}")

    def test_adapter_package_is_where_telegram_lives(self) -> None:
        """Positive control: the strings we forbid do exist inside the adapter."""
        blob = "\n".join(
            path.read_text(encoding="utf-8") for path in sorted(ADAPTER_DIR.rglob("*.py"))
        )
        for marker in FORBIDDEN_STRINGS:
            self.assertIn(marker, blob, f"adapters/telegram should mention {marker!r}")

    def test_no_platform_sdk_import_outside_adapter(self) -> None:
        offenders: list[str] = []
        for path in python_files_outside_adapter():
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            for needle in FORBIDDEN_IMPORTS:
                if needle in text:
                    offenders.append(f"{path.relative_to(SRC_ROOT)}: {needle}")
        self.assertEqual(offenders, [], "platform SDK import outside adapters/telegram")

    def test_no_telegram_api_strings_outside_adapter(self) -> None:
        offenders: list[str] = []
        for path in python_files_outside_adapter():
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            for needle in FORBIDDEN_STRINGS:
                if needle in text:
                    offenders.append(f"{path.relative_to(SRC_ROOT)}: {needle}")
        self.assertEqual(offenders, [], "Telegram API string outside adapters/telegram")

    def test_no_other_platform_packages_imported_by_core(self) -> None:
        """Slack/Discord/etc. would break the same rule Telegram does."""
        blob_parts: list[str] = []
        for path in python_files_outside_adapter():
            if path.is_file():
                blob_parts.append(path.read_text(encoding="utf-8"))
        blob = "\n".join(blob_parts)
        for needle in ("slack_sdk", "discord", "python_telegram", "telethon"):
            self.assertNotIn(needle, blob)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
