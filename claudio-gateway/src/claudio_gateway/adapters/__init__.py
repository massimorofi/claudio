"""Chat-platform adapters.

Every package in here translates one platform's payloads into the
platform-neutral vocabulary of :mod:`claudio_gateway.contracts` and back out
again.  Nothing in this namespace is imported by the gateway core: the core only
ever sees :class:`~claudio_gateway.contracts.InboundMessage` /
:class:`~claudio_gateway.contracts.OutboundMessage` objects produced by an
adapter that a host has registered.

The rule this package exists to enforce (see
``tests/unit/test_core_has_no_platform_sdk.py``): platform-specific knowledge --
transport calls, command syntax, callback-query payloads, message-length
limits, formatting -- lives *inside* the adapter package that owns it and never
leaks into ``claudio_gateway`` core modules.
"""

from __future__ import annotations

__all__: list[str] = []
