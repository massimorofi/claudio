# claudio-gateway

A small, standalone service that connects **Claudio** to messaging platforms
(Telegram today) over Claudio's HTTP API.

It is an **optional add-on**. Claudio's own local and web chat work exactly as
before with the gateway stopped, and Clams' GitHub intake/task APIs never call
it. The gateway owns its own SQLite store, talks only to the public Claudio API,
and imports nothing from `claudio_backend`, `claudio_core` or Clams — a test
walks `src/` and fails the build if that ever changes.

## Delivery semantics (read this first)

**Delivery is at-least-once.** The gateway durably records every inbound event,
retries outbound sends, and resumes an interrupted Claudio run from a persisted
cursor. Where the platform cannot provide an idempotent send — Telegram's
`sendMessage` has no idempotency key — a retry after an ambiguous failure
(timeout, dropped connection after the request left) can produce a **duplicate
message in the chat**. We deliberately do **not** claim exactly-once delivery,
because nothing in that path can guarantee it.

What *is* guaranteed:

* an inbound event already accepted is never resubmitted to Claudio (durable
  inbound receipt + idempotency key on the submit);
* a conversation never gets a second Claudio session because the gateway
  restarted (the session binding is durable);
* an in-flight run resumes from the persisted SSE cursor instead of replaying
  the whole run;
* outbox rows survive a crash and are retried until delivered or dead-lettered.

## Requirements

* Python 3.11+ (stdlib only for the core; `httpx` for the Telegram transport)
* a reachable Claudio API (`base_url` + bearer token)
* a Telegram bot token, if you enable the Telegram adapter

## Quick start

```bash
cd claudio-gateway
python3 -m pip install -e .            # installs httpx and the console script
export CLAUDIO_GATEWAY_CLAUDIO_TOKEN='your-claudio-bearer-token'
export CLAUDIO_GATEWAY_TELEGRAM_TOKEN='123456:ABC-your-bot-token'
python3 -m claudio_gateway --config gateway.toml
```

Check the configuration and connectivity before starting:

```bash
python3 -m claudio_gateway.main --healthcheck --config gateway.toml
```

Prints a JSON report and exits `0` only when the config validates, the gateway
store is reachable and the configured Claudio base URL is reachable.

## Documentation

| Document | Covers |
| --- | --- |
| [docs/telegram.md](docs/telegram.md) | BotFather setup, long-polling operational rules, finding chat/user IDs |
| [docs/secrets.md](docs/secrets.md) | Provisioning tokens from the environment or a secret store |
| [docs/operations.md](docs/operations.md) | Startup, health/readiness, graceful shutdown, log redaction |
| [docs/retention.md](docs/retention.md) | Retention and cleanup policy for receipts and outbox rows |
| [docs/network-tls.md](docs/network-tls.md) | TLS, proxies, egress allowlists, private networks |
| [docs/troubleshooting.md](docs/troubleshooting.md) | Symptom → cause → fix |
| [docs/adding-an-adapter.md](docs/adding-an-adapter.md) | Step-by-step guide to add a new platform adapter |
| [docs/deployment.md](docs/deployment.md) | Docker image and compose service |
