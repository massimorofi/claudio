# Adding a new platform adapter

The gateway knows nothing about platforms except through a small registry. Adding
Slack, Matrix, Signal or a webhook bridge is a self-contained change: implement
the adapter contract, register it under a platform name, add config, add tests.
Nothing in `router.py`, `delivery.py`, `store.py` or `claudio_client.py` has to
change.

Worked reference: `src/claudio_gateway/adapters/telegram/`.

## 0. Decide the identity

Pick a lowercase platform name — it is what operators write in
`[[adapters]] platform = "..."` and what conversations are tagged with. It must
be unique and stable; it is stored in the database.

## 1. Implement the adapter contract

An adapter satisfies the `PlatformAdapter` protocol in `contracts.py`:

```python
class PlatformAdapter(Protocol):
    platform: str                       # "slack"
    platform_account: str               # which configured bot/workspace

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def inbound(self) -> AsyncIterator[InboundMessage]: ...
    async def deliver(self, message: OutboundMessage) -> DeliveryResult: ...
```

(Exact signatures are in `src/claudio_gateway/contracts.py`; copy the shape from
the Telegram adapter.)

Rules the contract encodes:

* **`inbound()` yields `InboundMessage`** with a stable `event_id` (the platform's
  own update/message id). That id is the dedupe key: the gateway records a
  durable receipt for it, so a redelivered event is never resubmitted to
  Claudio. If your platform has no per-event id, synthesise one that is stable
  across redeliveries.
* **`deliver()` returns a `DeliveryResult`.** Set `ok=True` with a
  `provider_message_id` on success. On failure set `ok=False` and, critically,
  `retryable` — `True` for rate limits and transient network errors, `False` for
  "this chat no longer exists". The delivery worker uses it to decide between
  backoff and dead-lettering.
* **Never let `deliver()` raise for a normal platform error.** Return a failed
  `DeliveryResult`; exceptions are reserved for bugs.
* **`stop()` must be idempotent** and must actually close the platform stream,
  because graceful shutdown calls it.
* **Do not log message bodies or tokens.** The gateway's redaction filter covers
  configured secrets, but the platform's own identifiers and user text are yours
  to keep out of logs. There is an integration test that fails if a known bot
  token, a known Claudio token or a distinctive message body appears in any
  gateway log record — put your adapter's logger under `claudio_gateway.*` so it
  is covered.

## 2. Keep the transport separate

Split the HTTP/socket layer from the adapter (see `adapters/telegram/transport.py`
vs `adapter.py`). The adapter maps platform objects to `InboundMessage` /
`OutboundMessage`; the transport speaks the wire. That split is what lets the
tests run hermetically against a fake transport.

Import heavy or optional dependencies **lazily** (inside the factory function), so
that installing the gateway without your platform's SDK never breaks startup for
other platforms.

## 3. Register it by platform name

```python
# claudio_gateway/adapters/slack/__init__.py
from ...main import register_adapter_factory

def _build(cfg, service):
    from .adapter import SlackAdapter          # lazy import
    from .transport import SlackTransport
    token = cfg.token.get_secret_value()
    return SlackAdapter(transport=SlackTransport(token), router=service.router,
                        account=cfg.account, settings=...)

register_adapter_factory("slack", _build)
```

`build_adapters()` looks the name up in the registry and builds one instance per
**enabled** `[[adapters]]` entry, then registers it with the router. An unknown
platform name is a hard startup error that lists the known names — a typo fails
loudly instead of silently doing nothing.

If your adapter should be optional, register it from an extra module and document
the import, or register it unconditionally and let the lazy import raise a clear
"install the slack extra" error when someone enables it without the dependency.

## 4. Add configuration

Add the platform's options to the adapter entry; unknown keys are ignored unless
you validate them:

```toml
[[adapters]]
platform = "slack"
account = "workspace-a"
enabled = true
token = "xoxb-..."
signing_secret = "..."      # your own keys
```

Resolve secrets from the environment (`CLAUDIO_GATEWAY_SLACK_TOKEN`) and never
require a literal in the file. If you add a *required* key, add validation in
`config.py` so a missing value fails at startup with a named path.

## 5. Persist your resume point

If the platform needs a cursor (offset, sequence, timestamp), store it **outside**
the gateway store — the store is the gateway's own schema and `store.py` is not
yours to extend. The Telegram adapter keeps its offset in a small fsynced JSON
file next to the account. Do the same, and put it on a volume.

## 6. Test it

Minimum set, mirroring what the Telegram adapter has:

1. **Unit tests** for the mapping: platform payload → `InboundMessage`, and
   `OutboundMessage` → API call, including chunking of long text.
2. **Contract tests** against a fake transport: `start`/`stop` idempotence,
   `deliver` returning `retryable=True` on a 429 and `retryable=False` on a
   permanent error.
3. **An integration test** that runs a turn through `GatewayService` with your
   fake adapter and asserts progress + final output reach the conversation, and
   that a restart does not resubmit an accepted event.
4. **A privacy test** asserting your bot token and the message body never appear
   in captured log records.

Run them the same way as the rest:

```bash
cd claudio-gateway
PYTHONPATH=src python3 -m unittest discover -s tests/unit -t .
PYTHONPATH=src python3 -m unittest discover -s tests/integration -t .
```

## 7. Document it

Add a page under `docs/` (like `docs/telegram.md`) covering: creating the
app/bot, the operational constraints of your transport (long polling vs webhook,
rate limits, message length), and how an operator discovers the chat/user IDs to
allowlist. Link it from the README's documentation table.

## Checklist

- [ ] `platform` name chosen and unique
- [ ] `InboundMessage.event_id` stable across redeliveries
- [ ] `DeliveryResult.retryable` set correctly for transient vs permanent errors
- [ ] `stop()` idempotent and actually closes the stream
- [ ] optional dependencies imported lazily
- [ ] registered with `register_adapter_factory("<name>", ...)`
- [ ] secrets from env/secret store, never logged
- [ ] resume point persisted outside the gateway store
- [ ] unit + contract + integration + privacy tests
- [ ] `docs/<platform>.md` written and linked from the README
