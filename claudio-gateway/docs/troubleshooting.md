# Troubleshooting

Start every investigation with the two probes:

```bash
python3 -m claudio_gateway.main --healthcheck --config gateway.toml
curl -fsS http://127.0.0.1:8081/ready
```

## The bot never replies

| Check | How | Fix |
| --- | --- | --- |
| Is the gateway running and started? | `--healthcheck` exits 0, `/ready` returns 200 | start it, check the supervisor log |
| Is the chat allowlisted? | `[access].allowed_chat_ids` must contain the numeric chat id | add the id, restart ([telegram.md](telegram.md#4-discovering-allowed-chat-and-user-ids)) |
| Is the sender allowlisted? | `[access].allowed_sender_ids` | add the user id |
| Group chat but bot is in privacy mode? | bot only sees mentions | `/setprivacy` → Disable, or mention the bot |
| Another consumer stole the updates? | a second process/container with the same token | one process per bot token |
| Is the API reachable? | `claudio_api` check | fix `base_url`, TLS, proxy, DNS |

Set `[logging] level = "DEBUG"` for detail. Log output is redacted, so tokens
never appear; you will see ids and counts only.

## `config` check fails

The message names the offending setting, never its value, e.g.
`[claudio.token] Claudio bearer token is required (set claudio.token or
CLAUDIO_GATEWAY_CLAUDIO_TOKEN)`. Export the variable or fill the key, then rerun
the healthcheck. A missing file reports `config file not found` and exits
non-zero.

## `store` check fails

* `unable to open database file` — the directory does not exist or is not
  writable by the service user. Fix `[database].data_dir` ownership
  (`chown gateway /var/lib/claudio-gateway`).
* `database is locked` — another process holds a write lock. Only one gateway per
  store file.
* Corruption — stop the service, take a copy, and restore from backup
  ([retention.md](retention.md#backups)).

## `claudio_api` check fails

* `Name or service not known` — DNS. In compose use the service name; in
  Kubernetes the Service DNS name.
* `Connection refused` — wrong port, or Claudio is not up yet. Use
  `healthcheck_mode = "resolve"` while co-starting.
* A timeout with `mode = "http"` — something between you and Claudio is
  buffering or dropping the request; see [network-tls.md](network-tls.md).

## Duplicate messages appear in the chat

This is the documented **at-least-once** behaviour: a send that timed out after
Telegram had already accepted it is retried, and Telegram's `sendMessage` has no
idempotency key. If duplicates are frequent, look for an unstable link to
`api.telegram.org` (short timeouts, flaky proxy). You can lower
`[retry].max_attempts` to trade completeness for fewer repeats.

## A restart replays an old message

The Telegram offset file was lost (container without a volume). Restore the
volume; the store's inbound receipts are the backstop that prevents a resubmit
to Claudio.

## Progress stops, final answer never arrives

Usually a middlebox cutting the SSE stream. The gateway resumes from the
persisted cursor on restart, so restarting the process often completes the
answer. Fix the proxy read timeout / buffering
([network-tls.md](network-tls.md)).

## Messages stuck in the outbox

```bash
sqlite3 data/claudio_gateway.db "SELECT state, count(*) FROM outbox GROUP BY state;"
```

* `pending` with a future `next_attempt_at` — normal backoff, wait.
* `retrying` forever — the platform keeps refusing; check the bot token and rate
  limits.
* `dead` — dead-lettered after `dead_letter_after_attempts`. The error is stored
  on the row; fix the cause and move the row back to `pending` to retry.

## Reading the logs

| Logger | What it covers |
| --- | --- |
| `claudio_gateway.service` | startup, shutdown, inbound handling |
| `claudio_gateway.stream` | SSE consumption and resume |
| `claudio_gateway.delivery` | outbox attempts, retries, dead letters |
| `claudio_gateway.router` | authorization, dedupe, session binding |

If you see `**********` that is the redaction filter working, not a bug.

## Getting more help

Collect: the healthcheck JSON, `/ready` output, the last 200 log lines, and
`sqlite3 <db> "SELECT state, count(*) FROM outbox GROUP BY state;"`. Never
include a token — the logs already have them redacted.
