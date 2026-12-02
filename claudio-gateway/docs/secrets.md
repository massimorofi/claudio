# Secret provisioning

The gateway has exactly two kinds of secret: the **Claudio bearer token** and
one **platform token per bot account**. Both may be supplied from the
environment or a secret store; neither should live in a committed file.

## 1. Environment variables (simplest)

Every secret has an environment override with the `CLAUDIO_GATEWAY_` prefix:

```bash
export CLAUDIO_GATEWAY_CLAUDIO_TOKEN='claudio-bearer-token'
export CLAUDIO_GATEWAY_TELEGRAM_TOKEN='123456:ABC-bot-token'
```

Environment wins over the TOML file, so you can keep one config in git and
inject secrets per deployment.

## 2. Secret store / file indirection

Prefer `*_FILE` when your platform mounts secrets as files (Docker secrets,
Kubernetes service-account tokens, Vault agent):

```bash
export CLAUDIO_GATEWAY_CLAUDIO_TOKEN_FILE=/run/secrets/claudio_token
```

Compose example:

```yaml
services:
  claudio-gateway:
    secrets: [claudio_token, telegram_token]
    environment:
      CLAUDIO_GATEWAY_CLAUDIO_TOKEN_FILE: /run/secrets/claudio_token
      CLAUDIO_GATEWAY_TELEGRAM_TOKEN_FILE: /run/secrets/telegram_token
secrets:
  claudio_token:
    external: true
  telegram_token:
    external: true
```

With Vault or similar, render the file at start:

```bash
vault kv get -field=token secret/claudio/gateway > /run/secrets/claudio_token
```

## 3. What the validator does

* A missing required secret fails config validation with a message that names
  the *setting*, never the value.
* Secret values are wrapped so they do not print by accident
  (`SecretString.get_secret_value()` is the only accessor).
* A logging filter replaces every configured secret with `**********` before a
  record is written, so a stack trace or an upstream error body cannot leak a
  token into stdout, journald or a log shipper.
* An integration test runs a real turn with a known bot token, a known Claudio
  token and a distinctive message body, captures every gateway log record, and
  fails if any of the three appears.

## 4. Rotating a token

1. Reissue the token in the platform (BotFather `/revoke` for Telegram).
2. Update the secret in the store / environment.
3. Restart the gateway (config is read once at startup).
4. `python3 -m claudio_gateway.main --healthcheck --config gateway.toml` to
   confirm the new value works.

Rotate the Claudio bearer token the same way; it is scoped to the API the
gateway consumes.

## 5. Least privilege

* The Claudio token should be scoped to the chat/session endpoints the gateway
  needs — nothing more.
* The bot token grants full read of everything its chats can see. Allowlists in
  `[access]` are the compensating control: an unlisted chat or sender is
  rejected before anything reaches Claudio.
* Never put a real token in `tests/fixtures/gateway.toml`; it holds obviously
  fake placeholder values so a leaked fixture is harmless.
