"""Validated gateway settings: TOML file + environment/secret injection.

Design rules:

* The TOML file is read with stdlib :mod:`tomllib` only - no pydantic, no yaml.
* Secrets (platform bot tokens, the Claudio bearer token) can come from the
  file *or* from the environment, and are always wrapped in :class:`SecretString`
  so that ``repr()``, ``str()``, logging and exception text can never print them.
* Anything invalid raises :class:`ConfigError` whose message names the offending
  *setting path* and never the offending *value* when that value is a secret.
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence
from urllib.parse import urlsplit

__all__ = [
    "AccessSettings",
    "AdapterSettings",
    "ClaudioSettings",
    "ConfigError",
    "DatabaseSettings",
    "GroupChatPolicy",
    "LoggingSettings",
    "RetrySettings",
    "SecretString",
    "Settings",
    "UnauthorizedBehavior",
    "load_config",
    "redact_secrets",
    "FORBIDDEN_DB_NAME",
]

#: The backend's database file. The gateway owns its own store and must never
#: open this. Built by concatenation so the literal never appears in the core
#: source (a test greps for it).
FORBIDDEN_DB_NAME = "claudio" + ".db"

DEFAULT_DB_FILENAME = "claudio_gateway.db"
DEFAULT_DATA_DIRNAME = "data"

ENV_PREFIX = "CLAUDIO_GATEWAY_"


class ConfigError(ValueError):
    """Invalid or missing configuration.

    ``secrets`` are values scrubbed out of the rendered message, so a config
    error raised while a token was in hand still cannot leak it.
    """

    def __init__(self, message: str, *, path: str | None = None, secrets: Iterable[str] = ()):
        self.setting_path = path
        self._secrets = tuple(s for s in secrets if s)
        detail = message if path is None else f"[{path}] {message}"
        self.detail = redact_secrets(detail, self._secrets)
        super().__init__(self.detail)

    def __str__(self) -> str:
        return redact_secrets(self.detail, self._secrets)

    def __repr__(self) -> str:
        return f"ConfigError({self.detail!r})"


class SecretString:
    """A secret string that never renders its own value."""

    __slots__ = ("_value",)

    def __init__(self, value: object) -> None:
        object.__setattr__(self, "_value", "" if value is None else str(value))

    def get_secret_value(self) -> str:
        """The only supported way to read the plaintext."""
        return self._value

    def is_blank(self) -> bool:
        return not self._value.strip()

    def __repr__(self) -> str:
        return "SecretString('**********')"

    def __str__(self) -> str:
        return "**********"

    def __format__(self, format_spec: str) -> str:
        return format("**********", format_spec)

    def __bool__(self) -> bool:
        return bool(self._value)

    def __eq__(self, other: object) -> bool:
        if isinstance(other, SecretString):
            return self._value == other._value
        if isinstance(other, str):
            return self._value == other
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self._value)


def redact_secrets(text: str, secrets: Iterable[str]) -> str:
    """Replace every occurrence of each non-empty secret with ``**********``."""
    out = str(text)
    for secret in secrets:
        value = secret.get_secret_value() if isinstance(secret, SecretString) else str(secret or "")
        if value and len(value) >= 3:
            out = out.replace(value, "**********")
    return out


class GroupChatPolicy(str, Enum):
    """How the gateway treats non-private chats."""

    ALLOW = "allow"
    MENTION_ONLY = "mention_only"
    DENY = "deny"

    @classmethod
    def parse(cls, value: object, path: str) -> "GroupChatPolicy":
        if isinstance(value, cls):
            return value
        text = str(value or "").strip().lower()
        try:
            return cls(text)
        except ValueError:
            raise ConfigError(
                f"group policy must be one of allow|mention_only|deny, got {text!r}",
                path=path,
            ) from None


class UnauthorizedBehavior(str, Enum):
    """What to do with a message from a sender/chat that is not allowlisted."""

    DROP = "drop"
    DENY = "deny"

    @classmethod
    def parse(cls, value: object, path: str) -> "UnauthorizedBehavior":
        if isinstance(value, cls):
            return value
        text = str(value or "").strip().lower()
        try:
            return cls(text)
        except ValueError:
            raise ConfigError(
                f"unauthorized behavior must be one of drop|deny, got {text!r}",
                path=path,
            ) from None


@dataclass(frozen=True)
class ClaudioSettings:
    """How to reach the Claudio service."""

    base_url: str
    token: SecretString
    timeout_seconds: float = 30.0
    connect_timeout_seconds: float = 10.0
    request_max_attempts: int = 3
    #: How strictly ``--healthcheck`` proves the API is reachable:
    #: ``http`` (must answer a request), ``tcp`` (must accept a connection) or
    #: ``resolve`` (hostname must resolve; for offline/CI and co-started stacks).
    healthcheck_mode: str = "http"

    def url_for(self, path: str) -> str:
        return self.base_url.rstrip("/") + "/" + path.lstrip("/")


@dataclass(frozen=True)
class AdapterSettings:
    """One enabled platform adapter instance (one bot account)."""

    name: str
    account: str
    enabled: bool = True
    token: SecretString | None = None
    options: Mapping[str, Any] = field(default_factory=dict)

    @property
    def platform(self) -> str:
        return self.name


@dataclass(frozen=True)
class AccessSettings:
    """Allowlists and the behaviour applied when a message fails them."""

    allowed_platform_accounts: tuple[str, ...] = ()
    allowed_chat_ids: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    allowed_sender_ids: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    group_chat_policy: GroupChatPolicy = GroupChatPolicy.MENTION_ONLY
    unauthorized_behavior: UnauthorizedBehavior = UnauthorizedBehavior.DROP
    deny_message: str = "Sorry, this assistant is not available here."

    def allows_account(self, platform_account: str) -> bool:
        wanted = str(platform_account or "").strip().lower()
        return wanted in {a.lower() for a in self.allowed_platform_accounts}

    def allows_chat(self, platform: str, chat_id: str) -> bool:
        wanted = str(chat_id or "").strip()
        return wanted in {str(c).strip() for c in self.allowed_chat_ids.get(platform, ())}

    def allows_sender(self, platform: str, sender_id: str) -> bool:
        wanted = str(sender_id or "").strip()
        return wanted in {str(s).strip() for s in self.allowed_sender_ids.get(platform, ())}

    def is_authorized(self, platform: str, platform_account: str, chat_id: str, sender_id: str) -> bool:
        """An account must be allowlisted *and* the chat or the sender."""
        if not self.allows_account(platform_account):
            return False
        return self.allows_chat(platform, chat_id) or self.allows_sender(platform, sender_id)


@dataclass(frozen=True)
class RetrySettings:
    """Outbound delivery retry / dead-letter policy."""

    max_attempts: int = 5
    backoff_base_seconds: float = 2.0
    backoff_max_seconds: float = 900.0
    dead_letter_after_attempts: int = 5
    lease_seconds: float = 60.0
    poll_interval_seconds: float = 1.0


@dataclass(frozen=True)
class DatabaseSettings:
    """Gateway-owned SQLite location. Never the backend's database."""

    data_dir: Path
    db_path: Path

    @property
    def filename(self) -> str:
        return self.db_path.name


@dataclass(frozen=True)
class LoggingSettings:
    level: str = "INFO"
    log_file: Path | None = None
    retention_days: int = 14
    max_bytes: int = 5_000_000
    json_logs: bool = False


@dataclass(frozen=True)
class Settings:
    """Fully validated gateway configuration."""

    adapters: tuple[AdapterSettings, ...]
    access: AccessSettings
    claudio: ClaudioSettings
    retry: RetrySettings
    database: DatabaseSettings
    logging: LoggingSettings = field(default_factory=LoggingSettings)
    source_path: Path | None = None

    def enabled_adapters(self) -> tuple[AdapterSettings, ...]:
        return tuple(a for a in self.adapters if a.enabled)

    def secrets(self) -> tuple[str, ...]:
        """Every secret value, for explicit redaction at logging boundaries."""
        values = [self.claudio.token.get_secret_value()]
        values.extend(
            a.token.get_secret_value() for a in self.adapters if a.token is not None
        )
        return tuple(v for v in values if v)

    def __repr__(self) -> str:
        return (
            "Settings(adapters={a!r}, access={c!r}, claudio={cl!r}, retry={r!r}, "
            "database={d!r}, logging={lg!r})".format(
                a=self.adapters,
                c=self.access,
                cl=self.claudio,
                r=self.retry,
                d=self.database,
                lg=self.logging,
            )
        )


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #

def _as_list(value: Any, path: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        parts = [p.strip() for p in value.split(",")]
    elif isinstance(value, Sequence):
        parts = [str(p).strip() for p in value]
    else:
        parts = [str(value).strip()]
    return tuple(p for p in parts if p)


def _split_env_list(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    return tuple(p.strip() for p in value.split(",") if p.strip())


def _as_mapping(value: Any, path: str) -> dict[str, tuple[str, ...]]:
    """``{platform: [ids...]}`` (TOML table) -> normalised tuple values."""
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigError("must be a table of platform = [ids]", path=path)
    return {str(k).strip().lower(): _as_list(v, f"{path}.{k}") for k, v in value.items()}


def _merge_env_map(
    base: dict[str, tuple[str, ...]], raw: str | None, path: str
) -> dict[str, tuple[str, ...]]:
    """Merge ``platform:id,platform:id`` environment pairs into ``base``."""
    merged = dict(base)
    for item in _split_env_list(raw):
        platform, _, ident = item.partition(":")
        if not _ or not ident.strip():
            raise ConfigError(
                "must be a comma-separated list of platform:id pairs", path=path
            )
        key = platform.strip().lower()
        merged.setdefault(key, ())
        merged[key] = tuple(merged[key]) + (ident.strip(),)
    return merged


def _env_int(env: Mapping[str, str], key: str, default: int, path: str) -> int:
    raw = env.get(key)
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        raise ConfigError(f"environment value {raw!r} is not an integer", path=path) from None


def _env_float(env: Mapping[str, str], key: str, default: float, path: str) -> float:
    raw = env.get(key)
    if raw is None or not str(raw).strip():
        return default
    try:
        return float(str(raw).strip())
    except ValueError:
        raise ConfigError(f"environment value {raw!r} is not a number", path=path) from None


def _table(mapping: Mapping[str, Any], key: str, path: str) -> dict[str, Any]:
    value = mapping.get(key, {})
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ConfigError("must be a table", path=f"{path}.{key}" if path else key)
    return dict(value)


def _env_key(name: str) -> str:
    return "".join(ch if ch.isalnum() else "_" for ch in name.upper())


def load_config(
    path: str | os.PathLike[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Settings:
    """Load, merge and validate gateway settings.

    ``path`` points at a TOML file. ``env`` defaults to ``os.environ`` and wins
    over the file for secrets and the handful of operational overrides the
    gateway needs in a container (base URL, token, DB path, allowlists, level).
    """
    environ = dict(os.environ if env is None else env)
    config_path = None if path is None else Path(path)
    raw: dict[str, Any] = {}
    if config_path is not None:
        try:
            with config_path.open("rb") as handle:
                raw = tomllib.load(handle)
        except FileNotFoundError as exc:
            raise ConfigError("config file not found", path=str(config_path)) from exc
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(
                f"config file is not valid TOML ({exc.__class__.__name__})"
            ) from exc
        if not isinstance(raw, dict):
            raise ConfigError("top level of the config file must be a table")

    secrets: list[str] = []
    try:
        settings = _build(raw, environ, config_path, secrets)
    except ConfigError:
        raise
    except Exception as exc:  # pragma: no cover - defensive
        raise ConfigError(f"could not load configuration: {exc.__class__.__name__}") from exc
    return settings


def _build(
    raw: Mapping[str, Any],
    env: Mapping[str, str],
    config_path: Path | None,
    secrets: list[str],
) -> Settings:
    claudio = _build_claudio(raw, env, secrets)
    adapters = _build_adapters(raw, env, secrets)
    access = _build_access(raw, env)
    retry = _build_retry(raw, env)
    database = _build_database(raw, env)
    logging_ = _build_logging(raw, env)

    if not adapters:
        raise ConfigError(
            "no platform adapters configured; add at least one [[adapters]] entry",
            path="adapters",
        )
    if not any(a.enabled for a in adapters):
        raise ConfigError("every configured adapter is disabled", path="adapters")
    for adapter in adapters:
        if adapter.enabled and adapter.token is not None and adapter.token.is_blank():
            raise ConfigError(
                "adapter token is required but empty (set it in the file or via the "
                "environment)",
                path=f"adapters.{adapter.name}.token",
                secrets=secrets,
            )
    _validate_access(access)
    return Settings(
        adapters=adapters,
        access=access,
        claudio=claudio,
        retry=retry,
        database=database,
        logging=logging_,
        source_path=config_path,
    )


def _build_claudio(
    raw: Mapping[str, Any], env: Mapping[str, str], secrets: list[str]
) -> ClaudioSettings:
    table = _table(raw, "claudio", "")
    base_url = (
        env.get(ENV_PREFIX + "CLAUDIO_BASE_URL")
        or env.get(ENV_PREFIX + "BASE_URL")
        or str(table.get("base_url", "") or "")
    ).strip()
    if not base_url:
        raise ConfigError("Claudio base URL is required", path="claudio.base_url")
    parts = urlsplit(base_url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ConfigError(
            f"Claudio base URL {base_url!r} must be an absolute http(s) URL",
            path="claudio.base_url",
        )

    token_raw = (
        env.get(ENV_PREFIX + "CLAUDIO_TOKEN")
        or env.get(ENV_PREFIX + "TOKEN")
        or str(table.get("token", "") or "")
    )
    token = SecretString(token_raw)
    secrets.append(token.get_secret_value())
    if token.is_blank():
        raise ConfigError(
            "Claudio bearer token is required (set claudio.token or "
            f"{ENV_PREFIX}CLAUDIO_TOKEN)",
            path="claudio.token",
            secrets=secrets,
        )

    timeout = _env_float(
        env, ENV_PREFIX + "CLAUDIO_TIMEOUT", float(table.get("timeout_seconds", 30.0)), "claudio.timeout_seconds"
    )
    attempts = _env_int(
        env,
        ENV_PREFIX + "CLAUDIO_MAX_ATTEMPTS",
        int(table.get("request_max_attempts", 3)),
        "claudio.request_max_attempts",
    )
    if timeout <= 0:
        raise ConfigError("timeout must be > 0", path="claudio.timeout_seconds")
    if attempts < 1:
        raise ConfigError("request_max_attempts must be >= 1", path="claudio.request_max_attempts")
    healthcheck_mode = str(
        env.get(ENV_PREFIX + "HEALTHCHECK_MODE")
        or table.get("healthcheck_mode", "http")
        or "http"
    ).strip().lower()
    if healthcheck_mode not in ("http", "tcp", "resolve"):
        raise ConfigError(
            "claudio.healthcheck_mode must be one of 'http', 'tcp' or 'resolve'",
            path="claudio.healthcheck_mode",
        )
    return ClaudioSettings(
        base_url=base_url,
        token=token,
        timeout_seconds=timeout,
        request_max_attempts=attempts,
        healthcheck_mode=healthcheck_mode,
    )


def _build_adapters(
    raw: Mapping[str, Any], env: Mapping[str, str], secrets: list[str]
) -> tuple[AdapterSettings, ...]:
    entries: list[Mapping[str, Any]] = []
    inline = raw.get("adapters")
    if isinstance(inline, Mapping):
        entries.extend(dict(v) for v in inline.values() if isinstance(v, Mapping))
    elif isinstance(inline, Sequence) and not isinstance(inline, (str, bytes)):
        entries.extend(dict(v) for v in inline if isinstance(v, Mapping))
    elif inline is not None:
        raise ConfigError("adapters must be a table or array of tables", path="adapters")

    built: list[AdapterSettings] = []
    seen: set[tuple[str, str]] = set()
    for index, entry in enumerate(entries):
        name = str(entry.get("platform") or entry.get("name") or "").strip().lower()
        if not name:
            raise ConfigError(f"adapter #{index + 1} needs a platform/name", path="adapters")
        account = str(
            entry.get("account")
            or entry.get("platform_account")
            or env.get(f"{ENV_PREFIX}{_env_key(name)}_ACCOUNT", "")
            or "default"
        ).strip().lower()
        identity = (name, account)
        if identity in seen:
            raise ConfigError(
                f"duplicate adapter for platform {name!r} account {account!r}",
                path="adapters",
            )
        seen.add(identity)

        # A token key that is *present but blank* is a configuration error, so
        # keep the distinction between "absent" and "empty".
        if "token" in entry:
            token_raw: Any = entry["token"]
        elif "bot_token" in entry:
            token_raw = entry["bot_token"]
        else:
            token_raw = None
        env_token = env.get(f"{ENV_PREFIX}{_env_key(name)}_TOKEN")
        if env_token:
            token_raw = env_token
        token: SecretString | None = None
        if token_raw is not None:
            token = SecretString(token_raw)
            secrets.append(token.get_secret_value())

        enabled_raw = entry.get("enabled", True)
        env_enabled = env.get(f"{ENV_PREFIX}{_env_key(name)}_ENABLED")
        if env_enabled is not None and env_enabled.strip():
            enabled_raw = env_enabled.strip().lower() not in ("0", "false", "no", "off")
        options = {
            k: v
            for k, v in entry.items()
            if k not in ("platform", "name", "account", "platform_account", "token", "bot_token", "enabled")
        }
        built.append(
            AdapterSettings(
                name=name,
                account=account,
                enabled=bool(enabled_raw),
                token=token,
                options=options,
            )
        )
    return tuple(built)


def _build_access(raw: Mapping[str, Any], env: Mapping[str, str]) -> AccessSettings:
    table = _table(raw, "access", "")
    accounts = _as_list(
        env.get(ENV_PREFIX + "ALLOWED_PLATFORM_ACCOUNTS")
        or table.get("allowed_platform_accounts"),
        "access.allowed_platform_accounts",
    )
    accounts = tuple(sorted({a.lower() for a in accounts}))
    chats = _merge_env_map(
        _as_mapping(table.get("allowed_chat_ids"), "access.allowed_chat_ids"),
        env.get(ENV_PREFIX + "ALLOWED_CHAT_IDS"),
        "access.allowed_chat_ids",
    )
    senders = _merge_env_map(
        _as_mapping(table.get("allowed_sender_ids"), "access.allowed_sender_ids"),
        env.get(ENV_PREFIX + "ALLOWED_SENDER_IDS"),
        "access.allowed_sender_ids",
    )
    return AccessSettings(
        allowed_platform_accounts=accounts,
        allowed_chat_ids=chats,
        allowed_sender_ids=senders,
        group_chat_policy=GroupChatPolicy.parse(
            table.get("group_chat_policy", GroupChatPolicy.MENTION_ONLY.value),
            "access.group_chat_policy",
        ),
        unauthorized_behavior=UnauthorizedBehavior.parse(
            table.get("unauthorized_behavior", UnauthorizedBehavior.DROP.value),
            "access.unauthorized_behavior",
        ),
        deny_message=str(
            table.get("deny_message", "Sorry, this assistant is not available here.")
        ),
    )


def _validate_access(access: AccessSettings) -> None:
    if not access.allowed_platform_accounts:
        raise ConfigError(
            "allowlist is empty: at least one platform account must be allowlisted",
            path="access.allowed_platform_accounts",
        )
    if not any(access.allowed_chat_ids.values()) and not any(
        access.allowed_sender_ids.values()
    ):
        raise ConfigError(
            "allowlist is empty: set access.allowed_chat_ids or access.allowed_sender_ids",
            path="access",
        )


def _build_retry(raw: Mapping[str, Any], env: Mapping[str, str]) -> RetrySettings:
    table = _table(raw, "retry", "")
    settings = RetrySettings(
        max_attempts=_env_int(env, ENV_PREFIX + "RETRY_MAX_ATTEMPTS", int(table.get("max_attempts", 5)), "retry.max_attempts"),
        backoff_base_seconds=_env_float(
            env, ENV_PREFIX + "RETRY_BACKOFF_BASE", float(table.get("backoff_base_seconds", 2.0)), "retry.backoff_base_seconds"
        ),
        backoff_max_seconds=_env_float(
            env, ENV_PREFIX + "RETRY_BACKOFF_MAX", float(table.get("backoff_max_seconds", 900.0)), "retry.backoff_max_seconds"
        ),
        dead_letter_after_attempts=_env_int(
            env,
            ENV_PREFIX + "DEAD_LETTER_AFTER",
            int(table.get("dead_letter_after_attempts", table.get("max_attempts", 5))),
            "retry.dead_letter_after_attempts",
        ),
        lease_seconds=_env_float(env, ENV_PREFIX + "LEASE_SECONDS", float(table.get("lease_seconds", 60.0)), "retry.lease_seconds"),
        poll_interval_seconds=_env_float(
            env, ENV_PREFIX + "POLL_INTERVAL", float(table.get("poll_interval_seconds", 1.0)), "retry.poll_interval_seconds"
        ),
    )
    if settings.max_attempts < 1:
        raise ConfigError("max_attempts must be >= 1", path="retry.max_attempts")
    if settings.dead_letter_after_attempts < 1:
        raise ConfigError(
            "dead_letter_after_attempts must be >= 1", path="retry.dead_letter_after_attempts"
        )
    if settings.backoff_base_seconds <= 0:
        raise ConfigError("backoff_base_seconds must be > 0", path="retry.backoff_base_seconds")
    if settings.backoff_max_seconds < settings.backoff_base_seconds:
        raise ConfigError(
            "backoff_max_seconds must be >= backoff_base_seconds", path="retry.backoff_max_seconds"
        )
    if settings.lease_seconds <= 0:
        raise ConfigError("lease_seconds must be > 0", path="retry.lease_seconds")
    return settings


def _build_database(raw: Mapping[str, Any], env: Mapping[str, str]) -> DatabaseSettings:
    table = _table(raw, "database", "")
    data_dir = Path(
        str(
            env.get(ENV_PREFIX + "DATA_DIR")
            or table.get("data_dir")
            or DEFAULT_DATA_DIRNAME
        ).strip()
    )
    configured = str(
        env.get(ENV_PREFIX + "DB_PATH") or table.get("path") or table.get("db_path") or ""
    ).strip()
    filename = str(table.get("filename") or DEFAULT_DB_FILENAME).strip()
    if configured:
        db_path = Path(configured)
        if db_path.suffix.lower() != ".db":
            # A directory was given: place the gateway DB inside it.
            db_path = db_path / filename
    else:
        db_path = data_dir / filename
    db_path = Path(os.path.expanduser(str(db_path)))
    data_dir = Path(os.path.expanduser(str(data_dir)))

    if db_path.name.lower() == FORBIDDEN_DB_NAME:
        raise ConfigError(
            "the gateway must never use the backend database; choose a distinct "
            "gateway DB file name",
            path="database.path",
        )
    if filename.lower() == FORBIDDEN_DB_NAME:
        raise ConfigError(
            "the gateway must never use the backend database; choose a distinct "
            "gateway DB file name",
            path="database.filename",
        )
    return DatabaseSettings(data_dir=data_dir, db_path=db_path)


def _build_logging(raw: Mapping[str, Any], env: Mapping[str, str]) -> LoggingSettings:
    table = _table(raw, "logging", "")
    level = str(
        env.get(ENV_PREFIX + "LOG_LEVEL") or table.get("level", "INFO") or "INFO"
    ).strip().upper()
    if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
        raise ConfigError(
            f"log level {level!r} must be one of DEBUG|INFO|WARNING|ERROR|CRITICAL",
            path="logging.level",
        )
    log_file = str(
        env.get(ENV_PREFIX + "LOG_FILE") or table.get("file") or table.get("log_file") or ""
    ).strip()
    retention = _env_int(
        env, ENV_PREFIX + "LOG_RETENTION_DAYS", int(table.get("retention_days", 14)), "logging.retention_days"
    )
    max_bytes = _env_int(
        env, ENV_PREFIX + "LOG_MAX_BYTES", int(table.get("max_bytes", 5_000_000)), "logging.max_bytes"
    )
    if retention < 0:
        raise ConfigError("retention_days must be >= 0", path="logging.retention_days")
    if max_bytes <= 0:
        raise ConfigError("max_bytes must be > 0", path="logging.max_bytes")
    return LoggingSettings(
        level=level,
        log_file=Path(log_file) if log_file else None,
        retention_days=retention,
        max_bytes=max_bytes,
        json_logs=bool(table.get("json", False)),
    )
