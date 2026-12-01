"""Config loading, validation and secret hygiene."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from claudio_gateway.config import (
    ConfigError,
    DatabaseSettings,
    GroupChatPolicy,
    SecretString,
    UnauthorizedBehavior,
    load_config,
    redact_secrets,
)

BOT_TOKEN = "1234567:AAH-bot-token-SECRETLIKE"
BEARER = "claudio-bearer-SECRET-abcdef123456"


def good_toml(data_dir: str) -> str:
    return f"""
[claudio]
base_url = "http://claudio.local:8000/api"
token = "{BEARER}"

[[adapters]]
platform = "telegram"
account = "bot-main"
token = "{BOT_TOKEN}"

[access]
allowed_platform_accounts = ["bot-main"]
allowed_chat_ids = {{ telegram = ["1000", "1001"] }}
allowed_sender_ids = {{ telegram = ["555"] }}
group_chat_policy = "mention_only"
unauthorized_behavior = "deny"

[retry]
max_attempts = 4
backoff_base_seconds = 1.5
dead_letter_after_attempts = 4

[database]
data_dir = "{data_dir}"

[logging]
level = "DEBUG"
retention_days = 7
"""


class ConfigLoaderTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = Path(self.tmp.name) / "gateway-data"
        self.path = Path(self.tmp.name) / "gateway.toml"

    def write(self, text: str) -> Path:
        self.path.write_text(text, encoding="utf-8")
        return self.path

    # -- happy path -------------------------------------------------------
    def test_valid_config_loads_and_is_typed(self):
        settings = load_config(self.write(good_toml(str(self.data_dir))), env={})
        self.assertEqual(settings.claudio.base_url, "http://claudio.local:8000/api")
        self.assertEqual(settings.claudio.token.get_secret_value(), BEARER)
        self.assertEqual(len(settings.enabled_adapters()), 1)
        adapter = settings.enabled_adapters()[0]
        self.assertEqual(adapter.name, "telegram")
        self.assertEqual(adapter.account, "bot-main")
        self.assertEqual(adapter.token.get_secret_value(), BOT_TOKEN)
        self.assertEqual(settings.access.group_chat_policy, GroupChatPolicy.MENTION_ONLY)
        self.assertEqual(settings.access.unauthorized_behavior, UnauthorizedBehavior.DENY)
        self.assertEqual(settings.retry.max_attempts, 4)
        self.assertEqual(settings.logging.level, "DEBUG")
        self.assertEqual(settings.logging.retention_days, 7)
        self.assertTrue(settings.access.is_authorized("telegram", "bot-main", "1000", "9"))
        self.assertTrue(settings.access.is_authorized("telegram", "bot-main", "999", "555"))
        self.assertFalse(settings.access.is_authorized("telegram", "bot-main", "999", "9"))
        self.assertFalse(settings.access.is_authorized("telegram", "other-bot", "1000", "555"))
        # DB defaults inside the configured gateway data dir, never the backend's file.
        self.assertEqual(settings.database.data_dir, self.data_dir)
        self.assertEqual(settings.database.db_path.parent, self.data_dir)
        self.assertEqual(settings.database.filename, "claudio_gateway.db")

    def test_environment_injects_secrets_and_overrides(self):
        toml_text = good_toml(str(self.data_dir)).replace(f'token = "{BEARER}"', "")
        settings = load_config(
            self.write(toml_text),
            env={
                "CLAUDIO_GATEWAY_CLAUDIO_TOKEN": BEARER,
                "CLAUDIO_GATEWAY_TELEGRAM_TOKEN": "env-bot-token-XYZ",
                "CLAUDIO_GATEWAY_CLAUDIO_BASE_URL": "https://claudio.example.com",
                "CLAUDIO_GATEWAY_DB_PATH": str(Path(self.tmp.name) / "custom" / "gw.db"),
                "CLAUDIO_GATEWAY_ALLOWED_CHAT_IDS": "slack:C123",
                "CLAUDIO_GATEWAY_LOG_LEVEL": "warning",
            },
        )
        self.assertEqual(settings.claudio.token.get_secret_value(), BEARER)
        self.assertEqual(settings.claudio.base_url, "https://claudio.example.com")
        self.assertEqual(
            settings.enabled_adapters()[0].token.get_secret_value(), "env-bot-token-XYZ"
        )
        self.assertEqual(settings.database.db_path.name, "gw.db")
        self.assertIn("C123", settings.access.allowed_chat_ids["slack"])
        self.assertEqual(settings.logging.level, "WARNING")

    # -- validation -------------------------------------------------------
    def test_empty_platform_account_allowlist_is_rejected(self):
        text = good_toml(str(self.data_dir)).replace(
            'allowed_platform_accounts = ["bot-main"]', 'allowed_platform_accounts = []'
        )
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.write(text), env={})
        self.assertIn("allowed_platform_accounts", str(ctx.exception))

    def test_empty_chat_and_sender_allowlists_are_rejected(self):
        text = good_toml(str(self.data_dir)).replace(
            'allowed_chat_ids = { telegram = ["1000", "1001"] }', 'allowed_chat_ids = {}'
        ).replace('allowed_sender_ids = { telegram = ["555"] }', 'allowed_sender_ids = {}')
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.write(text), env={})
        self.assertIn("allowlist is empty", str(ctx.exception))

    def test_non_url_claudio_base_url_is_rejected(self):
        for bad in ("not-a-url", "://nope", "localhost:8000", ""):
            with self.subTest(bad=bad):
                text = good_toml(str(self.data_dir)).replace(
                    'base_url = "http://claudio.local:8000/api"', f'base_url = "{bad}"'
                )
                with self.assertRaises(ConfigError):
                    load_config(self.write(text), env={})

    def test_credential_less_claudio_base_url_is_rejected(self):
        text = good_toml(str(self.data_dir)).replace(f'token = "{BEARER}"', "")
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.write(text), env={})
        self.assertIn("token", str(ctx.exception))

    def test_blank_adapter_token_is_rejected(self):
        text = good_toml(str(self.data_dir)).replace(f'token = "{BOT_TOKEN}"', 'token = ""')
        with self.assertRaises(ConfigError):
            load_config(self.write(text), env={})

    def test_no_adapters_is_rejected(self):
        text = good_toml(str(self.data_dir)).replace("[[adapters]]", "[[nothing]]")
        with self.assertRaises(ConfigError):
            load_config(self.write(text), env={})

    def test_all_adapters_disabled_is_rejected(self):
        text = good_toml(str(self.data_dir)).replace(
            '[[adapters]]\nplatform = "telegram"',
            '[[adapters]]\nenabled = false\nplatform = "telegram"',
        )
        with self.assertRaises(ConfigError):
            load_config(self.write(text), env={})

    def test_bad_enum_values_are_rejected(self):
        for setting, bad in (
            ("group_chat_policy", "yolo"),
            ("unauthorized_behavior", "ignore"),
            ("level", "LOUD"),
        ):
            with self.subTest(setting=setting):
                text = good_toml(str(self.data_dir)).replace(
                    f'{setting} = "mention_only"'
                    if setting == "group_chat_policy"
                    else f'{setting} = "deny"'
                    if setting == "unauthorized_behavior"
                    else f'level = "DEBUG"',
                    f'{setting} = "{bad}"',
                )
                with self.assertRaises(ConfigError):
                    load_config(self.write(text), env={})

    def test_bad_numeric_settings_are_rejected(self):
        for line, bad in (
            ("max_attempts = 4", "max_attempts = 0"),
            ("backoff_base_seconds = 1.5", "backoff_base_seconds = -1"),
            ("retention_days = 7", "retention_days = -3"),
        ):
            with self.subTest(line=line):
                text = good_toml(str(self.data_dir)).replace(line, bad)
                with self.assertRaises(ConfigError):
                    load_config(self.write(text), env={})

    def test_gateway_db_filename_must_not_be_the_backend_database(self):
        text = good_toml(str(self.data_dir)).replace(
            "[database]\ndata_dir", '[database]\nfilename = "claudio.db"\ndata_dir'
        )
        with self.assertRaises(ConfigError):
            load_config(self.write(text), env={})

    def test_gateway_db_must_not_be_the_backend_database(self):
        text = good_toml(str(self.data_dir)).replace(
            "[database]\ndata_dir = \"%s\"" % self.data_dir,
            "[database]\npath = \"%s\"" % (Path(self.tmp.name) / ("claudio" + ".db")),
        )
        with self.assertRaises(ConfigError):
            load_config(self.write(text), env={})

    def test_missing_file_and_bad_toml_raise_config_errors(self):
        with self.assertRaises(ConfigError):
            load_config(Path(self.tmp.name) / "nope.toml", env={})
        with self.assertRaises(ConfigError):
            load_config(self.write("this is = = not toml"), env={})


class SecretHygieneTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_dir = Path(self.tmp.name) / "data"
        self.path = Path(self.tmp.name) / "gateway.toml"

    def write(self, text: str) -> Path:
        self.path.write_text(text, encoding="utf-8")
        return self.path

    def test_secret_string_never_renders_its_value(self):
        secret = SecretString(BOT_TOKEN)
        self.assertNotIn(BOT_TOKEN, repr(secret))
        self.assertNotIn(BOT_TOKEN, str(secret))
        self.assertNotIn(BOT_TOKEN, f"{secret}")
        self.assertNotIn(BOT_TOKEN, f"{secret!r}")
        self.assertEqual(secret.get_secret_value(), BOT_TOKEN)
        self.assertEqual(SecretString(BOT_TOKEN), secret)

    def test_settings_repr_and_str_hide_both_tokens(self):
        settings = load_config(self.write(good_toml(str(self.data_dir))), env={})
        for rendered in (repr(settings), str(settings), repr(settings.claudio), str(settings.claudio)):
            self.assertNotIn(BOT_TOKEN, rendered)
            self.assertNotIn(BEARER, rendered)
        for adapter in settings.adapters:
            self.assertNotIn(BOT_TOKEN, repr(adapter))
        self.assertIn(BEARER, settings.claudio.token.get_secret_value())

    def test_raised_config_error_hides_both_tokens(self):
        # Valid tokens, invalid allowlist -> error raised while secrets are in hand.
        text = good_toml(str(self.data_dir)).replace(
            'allowed_platform_accounts = ["bot-main"]', 'allowed_platform_accounts = []'
        )
        with self.assertRaises(ConfigError) as ctx:
            load_config(self.write(text), env={})
        error = ctx.exception
        for rendered in (str(error), repr(error), error.detail):
            self.assertNotIn(BOT_TOKEN, rendered)
            self.assertNotIn(BEARER, rendered)
        # Same for an error raised after the bearer token was read.
        with self.assertRaises(ConfigError) as ctx2:
            load_config(
                self.write(good_toml(str(self.data_dir)).replace(f'token = "{BOT_TOKEN}"', 'token = "  "')),
                env={},
            )
        self.assertNotIn(BEARER, str(ctx2.exception))
        self.assertNotIn(BEARER, repr(ctx2.exception))

    def test_redact_secrets_helper(self):
        text = f"connecting with {BEARER} and {BOT_TOKEN}"
        scrubbed = redact_secrets(text, [SecretString(BEARER), BOT_TOKEN])
        self.assertNotIn(BEARER, scrubbed)
        self.assertNotIn(BOT_TOKEN, scrubbed)

    def test_database_settings_rejects_backend_db_name(self):
        with self.assertRaises(ConfigError):
            load_config(
                self.write(
                    good_toml(str(self.data_dir)).replace(
                        'data_dir = "%s"' % self.data_dir,
                        'path = "%s"' % (Path(self.tmp.name) / ("claudio" + ".db")),
                    )
                ),
                env={},
            )
        self.assertEqual(DatabaseSettings(Path("/tmp"), Path("gw.db")).filename, "gw.db")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
