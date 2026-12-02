"""claudio-gateway: platform-neutral gateway between chat platforms and Claudio.

Layering rule (enforced by tests/unit/test_contracts.py):

* :mod:`claudio_gateway.contracts`, :mod:`claudio_gateway.config` and
  :mod:`claudio_gateway.store` are the *core*. They must stay free of any
  messaging-platform SDK (Telegram, Slack, Discord, ...) and must never open
  the backend's own database file (see ``config.FORBIDDEN_DB_NAME``).
* Platform-specific code lives in ``claudio_gateway.adapters.*`` and is the only
  place where provider types are allowed.

The public surface is intentionally small: conversation identity, message
envelopes, the two protocols the gateway speaks (``PlatformAdapter`` towards a
chat platform, ``ClaudioClient`` towards the Claudio service) and the
gateway-owned persistence layer.
"""

from .config import (
    AccessSettings,
    AdapterSettings,
    ClaudioSettings,
    ConfigError,
    DatabaseSettings,
    GroupChatPolicy,
    LoggingSettings,
    RetrySettings,
    SecretString,
    Settings,
    UnauthorizedBehavior,
    load_config,
    redact_secrets,
)
from .contracts import (
    ApprovalDecision,
    ApprovalRequest,
    ClaudioClient,
    ConversationKey,
    DeliveryResult,
    InboundMessage,
    MediaRef,
    OutboundMessage,
    OutboundPayload,
    PlatformAdapter,
    RunEvent,
    RunRef,
    SessionRef,
)
from .store import (
    ConversationMapping,
    GatewayStore,
    OutboxRow,
    OutboxState,
    StoreError,
)

__all__ = [
    # contracts
    "ApprovalDecision",
    "ApprovalRequest",
    "ClaudioClient",
    "ConversationKey",
    "DeliveryResult",
    "InboundMessage",
    "MediaRef",
    "OutboundMessage",
    "OutboundPayload",
    "PlatformAdapter",
    "RunEvent",
    "RunRef",
    "SessionRef",
    # config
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
    # store
    "ConversationMapping",
    "GatewayStore",
    "OutboxRow",
    "OutboxState",
    "StoreError",
]

__version__ = "0.1.0"
