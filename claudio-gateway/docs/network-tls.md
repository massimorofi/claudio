# TLS and network restrictions

## Outbound only

The gateway makes **outbound HTTPS** to two places and listens on nothing by
default:

* the Claudio API (`claudio.base_url`),
* the platform (Telegram's Bot API).

Because Telegram is reached by long polling, there is no webhook to expose: no
inbound port, no public URL, no tunnel. A host with no ingress at all can run the
gateway.

## TLS to Claudio

Use `https://` for `base_url` whenever Claudio is not on the same machine:

```toml
[claudio]
base_url = "https://claudio.example/api"
```

* The platform verifies the certificate against the system trust store. Keep CA
  certificates current in the image (`ca-certificates`), or mount your internal
  CA and point at it:

  ```bash
  export SSL_CERT_FILE=/etc/ssl/certs/internal-ca.pem
  ```

* **Plain HTTP is fine only on loopback or inside a private network** (e.g.
  `http://claudio:8000/api` on a compose network). Never send the bearer token
  over the public internet unencrypted: the token is a static secret in an
  `Authorization` header, and TLS is what keeps it secret in transit.
* mTLS or a client certificate, if your gateway requires one, belongs on a
  reverse proxy in front of Claudio rather than in the gateway config.

## Egress allowlists

If your network only allows named destinations, allow:

| Destination | Port | Why |
| --- | --- | --- |
| your Claudio host | 443 (or your TLS port) | sessions, chat, SSE stream |
| `api.telegram.org` | 443 | long polling + sendMessage |

Two operational notes:

* **SSE must not be buffered.** The run stream is a long-lived `text/event-stream`
  response. A proxy that buffers responses (nginx `proxy_buffering on`, some
  service meshes, some WAFs) delays or truncates progress and can make the
  gateway look hung. Disable buffering for the API path, and set read timeouts
  longer than the longest run you expect.
* **Idle timeouts cut long polls.** Telegram long polling holds a connection for
  `poll_timeout_seconds` (default 30 s). Any middlebox with a shorter idle
  timeout will sever it repeatedly. Raise the middlebox timeout or lower the poll
  timeout.

A worked nginx example for the Claudio side:

```nginx
location /api/ {
    proxy_pass http://claudio:8000;
    proxy_http_version 1.1;
    proxy_buffering off;          # required for SSE
    proxy_cache off;
    proxy_read_timeout 3600s;
    proxy_set_header Connection "";
}
```

## HTTP proxies

If egress must go through a proxy, configure the standard variables before
starting the gateway:

```bash
export HTTPS_PROXY=http://proxy.internal:3128
export NO_PROXY=claudio.internal,127.0.0.1
```

`httpx` (used by the Telegram transport) honours these. Keep the Claudio host in
`NO_PROXY` when it is inside the same network, otherwise the proxy becomes an
unnecessary failure domain.

## The status endpoint

`--status-port` binds a plain-HTTP status endpoint. It is unauthenticated, so:

* bind it to loopback (`--status-host 127.0.0.1`, the default) or to a management
  interface, never a public one;
* if you need it remotely, terminate TLS in a reverse proxy and add auth there:

```nginx
location /gateway-health {
    proxy_pass http://127.0.0.1:8081/health;
    auth_basic "gateway";
    auth_basic_user_file /etc/nginx/.htpasswd;
}
```

## DNS and startup ordering

In compose/Kubernetes the API host may not resolve or answer when the gateway
starts. Two options:

* set `healthcheck_mode = "resolve"` (or `"tcp"`) so the probe matches what you
  can actually prove at that moment, and let the delivery worker retry; or
* gate startup on the API: run the `--healthcheck` mode as an init container and
  only start the gateway once it exits 0.

Either way, a temporarily unreachable API is not fatal: outbound sends stay in
the durable outbox and are retried, and inbound runs resume from their persisted
cursor.
