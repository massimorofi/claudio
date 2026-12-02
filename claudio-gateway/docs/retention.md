# Retention and cleanup

The gateway store keeps rows that make restart, dedupe and delivery auditing
possible. Left alone it grows forever, so it has an explicit retention policy.

## What is stored

| Table | Purpose | Grows with |
| --- | --- | --- |
| inbound receipts | "this platform event was already accepted" | every inbound message |
| conversation → session bindings | one row per conversation | conversations |
| run stream cursors | SSE resume point for an in-flight run | in-flight runs (cleared on completion) |
| outbox rows | durable delivery queue + audit of what was sent | every outbound message |

## Policy

```toml
[logging]
retention_days = 7      # default
```

* **Inbound receipts** are pruned older than `retention_days`. Telegram only
  redelivers updates for a short window (roughly 24 h of `getUpdates`
  retention), so a receipt older than that can no longer be replayed and is safe
  to drop. Keep this value **at least** as long as your platform's redelivery
  window; 7 days is a comfortable margin.
* **Terminal outbox rows** (delivered or dead-lettered) are pruned on the same
  window. They exist for auditing and retry, not history.
* **Pending / retrying outbox rows are never pruned.** Deleting them would
  silently drop a user's answer. If a row cannot be delivered it becomes a dead
  letter and stays until an operator clears it.
* **Run stream cursors** are removed as soon as a run reaches a terminal event.
  A cursor that outlives its run means the process died mid-stream; it is cleared
  the next time that run is resumed and completes.
* **Conversation bindings are never pruned automatically.** They are the
  identity of a chat's Claudio session; dropping one would start a fresh session
  mid-conversation. Expire them deliberately instead:

```bash
sqlite3 data/claudio_gateway.db "DELETE FROM conversation_sessions WHERE chat_id='-100123';"
```

(or send the conversation a "new session" command, which rebinds it).

## Running the cleanup

The gateway deliberately does **not** delete rows behind your back: `store.py` is
the only module that opens the database, and it exposes no automatic purge, so
cleanup is an explicit operator step you can audit and schedule.

Run it from cron (stop nothing — the deletes are short and use the same busy
timeout as the service):

```cron
# nightly: drop receipts and terminal outbox rows past the retention window
17 3 * * * /usr/local/bin/gateway-retention /etc/claudio-gateway/data/claudio_gateway.db 7
```

`/usr/local/bin/gateway-retention` is a two-line shell wrapper around the SQL
above:

```bash
#!/bin/sh
db="$1"; days="${2:-7}"
sqlite3 "$db" "DELETE FROM inbound_events WHERE received_at < datetime('now', '-' || $days || ' days');
               DELETE FROM outbox WHERE state IN ('delivered','dead') AND updated_at < datetime('now', '-' || $days || ' days');"
```

Adjust the table/column names to your schema version
(`sqlite3 "$db" .schema` lists them). Pruning is idempotent.

If you would rather bound growth than schedule a job, put the same `DELETE`s in
a nightly container command and keep the volume small.

## Sizing

Rows are small (ids, timestamps, short payloads). A busy single-bot deployment
measured in the low thousands of messages per day stays in the tens of
megabytes with a 7-day window. If you raise `retention_days`, watch the file
size and consider moving the store to faster storage before adding replicas —
the store is a single SQLite file and the gateway is a **single process per bot
token**.

## Backups

The store is one SQLite file, so a cold copy is enough:

```bash
sqlite3 data/claudio_gateway.db ".backup '/backup/gateway-$(date +%F).db'"
```

A backup taken while the service runs is fine (WAL mode), but restoring means
stopping the gateway first. Restoring an old backup replays old receipts — which
is exactly the safety property: old events stay deduped, so nothing is
resubmitted.
