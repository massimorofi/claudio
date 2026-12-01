# Telegram bot setup and long-polling operations

## 1. Create the bot

1. In Telegram, message **@BotFather** and send `/newbot`.
2. Choose a display name and a unique username ending in `bot`.
3. BotFather replies with the **HTTP API token**, shaped `123456789:AA...`.
   Treat it as a password: see [secrets.md](secrets.md).
4. Optional but recommended: `/setprivacy` → **Disable** if the bot must read
   every message in a group. With privacy enabled the bot only sees messages
   that mention or reply to it, which matches `group_chat_policy = "mention_only"`.
5. `/setcommands` with the commands you want shown, e.g.
   `start - start a new Claudio session`, `new - start a new session`,
   `status - show gateway status`.

## 2. Configure the gateway

```toml
[[adapters]]
platform = "telegram"
account = "claudio"          # one entry per bot account
enabled = true
token = "123456789:AA..."    # prefer the env var, see secrets.md
```

Each `[[adapters]]` entry is one bot identity. The gateway builds one adapter
per enabled entry, keyed by `platform` + `account`.

## 3. Long-polling operational requirements

The gateway uses **getUpdates long polling**, not a webhook. That has
consequences you must respect:

* **One consumer per token.** Telegram allows only one long-polling consumer for
  a bot token. Two gateway processes (or a leftover dev process) using the same
  token will steal updates from each other and both will look flaky. Scale by
  running *one* gateway per bot token; add more bots by adding more tokens.
* **No public inbound port needed.** Because polling is outbound HTTPS, the
  gateway can sit behind NAT or a strict egress firewall. See
  [network-tls.md](network-tls.md).
* **The update offset is the resume point.** The adapter persists the last
  processed `update_id` to an offset file and fsyncs it, so a restart does not
  replay the whole backlog. Keep that file on persistent storage: on a
  container, put it on a volume, not in the writable layer. If the offset is
  lost, Telegram redelivers recent updates; the gateway's durable inbound receipt
  means a redelivered update is **not** resubmitted to Claudio.
* **Never answer a webhook.** If you previously configured a webhook, the
  adapter deletes it on start (`delete_webhook_on_start`) so polling works.
* **Rate limits.** Telegram throttles per chat and globally. The delivery worker
  serialises sends and applies backoff; on `429` it honours the `retry_after`
  the API returns. Do not run several senders against one bot.
* **Long poll timeout.** A poll holds the connection open for
  `poll_timeout_seconds` (default 30 s). Network middleboxes that kill idle
  connections sooner will cause constant reconnect churn — raise the proxy's
  idle timeout or lower `poll_timeout_seconds`.
* **Message length.** Long replies are split to stay under Telegram's 4096-char
  limit (`max_message_length`).

## 4. Discovering allowed chat and user IDs

The gateway denies everything that is not allowlisted, so you must find the
numeric IDs first.

**Your own user id**

1. Message the bot once (any text).
2. Run the gateway with `[logging] level = "DEBUG"`, or use any of these:
   * ask a plain-info bot such as `@userinfobot` or `@getidsbot`;
   * open `https://api.telegram.org/bot<TOKEN>/getUpdates` in a browser and read
     `result[].message.from.id`.

**A chat id**

* Private chats: the chat id equals your user id.
* Groups: the id is **negative** (often `-100...` for supergroups). Post in the
  group, then read `result[].message.chat.id` from `getUpdates`, or add a
  logging bot temporarily.
* Topics/threads inside a supergroup have a `message_thread_id`; allow the
  group chat id and the gateway addresses the thread separately.

Then allowlist them:

```toml
[access]
allowed_platform_accounts = ["claudio"]
allowed_chat_ids   = { telegram = ["5551234", "-1001234567890"] }
allowed_sender_ids = { telegram = ["5551234"] }
group_chat_policy  = "mention_only"
unauthorized_behavior = "deny"
```

`allowed_sender_ids` gates *who* may talk to the bot; `allowed_chat_ids` gates
*where*. A message must pass both. An unauthorised sender gets
`unauthorized_behavior` (default: silently denied, nothing reaches Claudio).

## 5. Verifying it works

```bash
python3 -m claudio_gateway --config gateway.toml
# message the bot, then:
python3 -m claudio_gateway.main --healthcheck --config gateway.toml
```

See [troubleshooting.md](troubleshooting.md) if the bot stays silent.
