# Startup, health checks and shutdown

## Startup

```bash
python3 -m claudio_gateway --config gateway.toml
# or, after `pip install -e .`
claudio-gateway --config gateway.toml
```

Order of operations, and why:

1. **Validate config first.** Nothing opens a socket or a database until the
   whole configuration parses and every secret resolves. A typo fails fast with
   the offending setting name (never the value).
2. **Open the gateway store** (its own SQLite file, never another service's).
3. **Build adapters by platform name** from each enabled `[[adapters]]` entry.
   An unknown platform name is a hard error that lists the known names.
4. **Start each adapter** (Telegram: delete any webhook, then begin long polling).
5. **Start the delivery worker** and the per-adapter inbound pumps.
6. **Resume anything the store says is in flight** — see the restart section.

Run it under a supervisor so a crash is restarted:

```ini
# /etc/systemd/system/claudio-gateway.service
[Unit]
Description=Claudio gateway
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 -m claudio_gateway --config /etc/claudio-gateway/gateway.toml
Restart=always
RestartSec=3
Environment=CLAUDIO_GATEWAY_CLAUDIO_TOKEN_FILE=/etc/claudio-gateway/claudio.token
DynamicUser=yes
StateDirectory=claudio-gateway

[Install]
WantedBy=multi-user.target
```

## Health and readiness

Two modes, same three checks (`config`, `store`, `claudio_api`).

**One-shot probe** (for containers, cron, deploy gates):

```bash
python3 -m claudio_gateway.main --healthcheck --config gateway.toml
```

Prints a JSON object with a top-level `status` (`ok` / `failed`) and one entry
per check, and exits `0` only when all three pass. A missing or invalid config
path exits non-zero.

```json
{
  "status": "ok",
  "generated_at": "2026-01-01T00:00:00+00:00",
  "checks": [
    {"name": "config", "status": "ok", "detail": {"source_path": "gateway.toml"}},
    {"name": "store", "status": "ok", "detail": {"path": ".../claudio_gateway.db"}},
    {"name": "claudio_api", "status": "ok", "detail": {"base_url": "https://claudio.example/api"}}
  ]
}
```

How strictly "reachable" is meant is configurable, because a gateway that starts
*with* Claudio must not fail its own probe while the API is still booting:

```toml
[claudio]
healthcheck_mode = "http"   # http (default) | tcp | resolve
```

* `http` — the API must answer an HTTP request (any status code counts: it
  proves the service is listening). Use this in production.
* `tcp` — the host and port must accept a connection.
* `resolve` — the hostname must resolve. For co-started stacks (compose) and
  offline smoke checks.

Override per run with `--healthcheck-mode`.

**Status endpoint** (optional, enable with `--status-port`):

```bash
python3 -m claudio_gateway --config gateway.toml --status-port 8081
```

| Path | Meaning | Status code |
| --- | --- | --- |
| `/health` | process is up and accepting events | always 200 |
| `/ready` | started, accepting, adapters registered | 200, else 503 |
| `/healthcheck` | full probe (config + store + API) | 200, else 503 |

Bind it to loopback or a management network; it is unauthenticated by design and
should sit behind a reverse proxy if exposed.

## Graceful shutdown

`SIGTERM` (and `SIGINT`) trigger an ordered stop:

1. **Stop accepting** new inbound events; adapters keep their connection until
   they are told to stop.
2. **Cancel** the inbound pumps and the outbox pump.
3. **Drain and persist**: the outbox is flushed once more; inbound receipts,
   session bindings and per-run SSE cursors are already durable in SQLite.
4. **Stop adapters** (platform streams closed).
5. **Close the Claudio API streams** and the store.

Anything that could not be sent stays `pending` in the outbox and is retried by
the next process. A run whose stream was cut keeps its cursor, so the next
process resumes from that cursor instead of replaying the run.

## Restart and resume

Everything needed to resume lives in the store, so a restart is just a new
process over the same database file:

* inbound receipt → the already-accepted event is never resubmitted to Claudio;
* conversation → session binding → no duplicate session is created;
* per-run SSE cursor → the stream is re-requested from `last_event_id`.

Progress and the final output that arrived after the cursor are delivered to the
originating conversation when the resumed stream reaches them.

## Log hygiene

Loggers are named `claudio_gateway`, `claudio_gateway.service`,
`claudio_gateway.delivery`, `claudio_gateway.stream`, `claudio_gateway.router`.
A redaction filter replaces every configured secret with `**********`. Message
bodies are never logged — only ids and counts.
