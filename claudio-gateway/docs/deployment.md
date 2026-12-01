# Deploying the gateway on its own

The gateway is a separate deployable. It does not need Claudio's web UI, it does
not need Clams, and neither of them needs it. The only thing it requires at
runtime is a reachable Claudio **API** endpoint and its own data volume.

## Image

```bash
# from the repository root
docker build -f claudio-gateway/Dockerfile -t claudio-gateway:local .
```

The image copies only `claudio-gateway/`, so nothing from `claudio-backend`,
`claudio-frontend` or Clams is present in it.

Run it:

```bash
docker run --rm \
  -v "$PWD/gateway.toml:/etc/claudio-gateway/gateway.toml:ro" \
  -v claudio-gateway-data:/var/lib/claudio-gateway \
  -e CLAUDIO_GATEWAY_CLAUDIO_TOKEN \
  -e CLAUDIO_GATEWAY_TELEGRAM_TOKEN \
  -p 127.0.0.1:8081:8081 \
  claudio-gateway:local
```

One container per bot token (Telegram allows a single long-polling consumer per
token). The image runs as an unprivileged user and writes only under
`/var/lib/claudio-gateway`.

## Compose service snippet

Add this to a compose file. It is written so it can be dropped into a stack that
also runs Claudio, or into a stack of its own — the only dependency is the API
base URL.

```yaml
services:
  claudio-gateway:
    build:
      context: ..
      dockerfile: claudio-gateway/Dockerfile
    image: claudio-gateway:local
    restart: unless-stopped
    depends_on:
      # Only the API matters. If Claudio's web UI is not in this stack, delete
      # this block entirely: the gateway does not care.
      claudio:
        condition: service_started
    environment:
      CLAUDIO_GATEWAY_CONFIG: /etc/claudio-gateway/gateway.toml
      CLAUDIO_GATEWAY_DATA_DIR: /var/lib/claudio-gateway
      CLAUDIO_GATEWAY_CLAUDIO_TOKEN_FILE: /run/secrets/claudio_token
      CLAUDIO_GATEWAY_TELEGRAM_TOKEN_FILE: /run/secrets/telegram_token
    volumes:
      - ./gateway.toml:/etc/claudio-gateway/gateway.toml:ro
      - claudio-gateway-data:/var/lib/claudio-gateway
    secrets:
      - claudio_token
      - telegram_token
    ports:
      - "127.0.0.1:8081:8081"   # status endpoint, loopback only
    healthcheck:
      test:
        - CMD
        - python3
        - -m
        - claudio_gateway.main
        - --healthcheck
        - --config
        - /etc/claudio-gateway/gateway.toml
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 20s

volumes:
  claudio-gateway-data:

secrets:
  claudio_token:
    external: true
  telegram_token:
    external: true
```

In compose, `base_url` is normally the service DNS name
(`base_url = "http://claudio:8000/api"`). Because both services start together,
set `healthcheck_mode = "resolve"` in that config so the gateway's own probe
does not fail while Claudio is still booting; switch it back to `"http"` once the
API is stable.

## What must persist

| Path | Why |
| --- | --- |
| `/var/lib/claudio-gateway/claudio_gateway.db` | receipts, session bindings, outbox, run cursors |
| the Telegram offset file | resume point for long polling |

Losing the store means losing dedupe and outbox state: in-flight answers would be
lost and, in the worst case, a redelivered Telegram update would be processed
again. Losing the offset means Telegram redelivers recent updates — the store's
receipts are what stop those from becoming duplicate runs.

## Scaling

Do not scale by running two replicas of the same bot token: Telegram permits one
long-polling consumer per token and the two would steal each other's updates.
Scale horizontally by **sharding bot tokens across processes** (one token per
process), each with its own volume. The SQLite store is single-writer by design.

## Verifying a deployment

```bash
docker compose exec claudio-gateway \
  python3 -m claudio_gateway.main --healthcheck --config /etc/claudio-gateway/gateway.toml
curl -fsS http://127.0.0.1:8081/ready
```
