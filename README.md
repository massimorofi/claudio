# ![image](claudio-frontend/public/claudio-icon-128.png) Claudio

A local-first agentic coding assistant: a chat surface that drives real tools in a
workspace, with human approval on destructive actions, budget tracking, context
compaction, and an autonomous maintenance daemon.

Claudio is **one long-lived agent** with **two independent client surfaces** (Web UI, VS Code).
The agent persists; clients come and go. See [doc/architecture.md](./doc/architecture.md).

The agent's "brain" is pluggable: **ADK** (default, in-process), **OpenCode**,
**Claude Code**, or **Qwen Code** — one engine per backend process, identical
API/UI underneath.
See [doc/engines.md](./doc/engines.md).

![image](doc/Claudio_Components_Architecture.jpeg)

---

## Quick Start

Pick the path that matches your setup. All paths end with the same Web UI and
the same API; only the engine and the runtime differ.

**Prerequisites:** Python 3.11+ and Node 20+ for local paths A/E (Node 22+ if
installing the Qwen Code CLI via npm), or Docker with Compose v2 for paths B–E,
plus a reachable model endpoint.

### A. Plain local run — ADK engine (default)

Any **OpenAI-compatible** endpoint (LM Studio, vLLM, llama.cpp, OpenAI…).

```bash
# 1. Configure LLM
cp claudio-backend/config/config.example.yaml claudio-backend/config/config.yaml
```

Edit `claudio-backend/config/config.yaml` — the minimum:

```yaml
llm:
  base_url: http://127.0.0.1:1234/v1   # your OpenAI-compatible server
  api_key: local                        # or your real key
  model: qwen3.5-4b                     # model id served by that endpoint
server:
  auth_token: change-me-to-a-long-random-token
```

```bash
# 2. Start backend (daemon) — separate terminal
./backend-start.sh                      # http://127.0.0.1:8100

# 3. Start frontend — separate terminal
cd claudio-frontend && npm install && npm run dev   # http://localhost:5173
```

Verify (should report `"engine": "adk"`):

```bash
curl -s -H "Authorization: Bearer change-me-to-a-long-random-token" \
  http://127.0.0.1:8100/api/v1/version
```

### B. Docker — ADK engine

```bash
cp .env.example .env    # edit: CLAUDIO__SERVER__AUTH_TOKEN, CLAUDIO__LLM__*, CLAUDIO_WORKSPACE_DIR
./claudio-ctl start     # builds if needed, waits for health → http://localhost:8080
./docker/smoke_test.sh  # 12 checks
```

Runbook (host execution, volumes, gotchas): [doc/docker.md](./doc/docker.md).

### C. OpenCode engine (Docker)

OpenCode drives any **OpenAI-compatible** endpoint — the same one Claudio
already uses.

**Automated (recommended):**

```bash
scripts/install-engine.sh opencode
# prompts: auth token, base URL, API key, model, pinned OpenCode CLI version
```

**Manual** — put this in `.env` (gitignored):

```bash
# shared backend
CLAUDIO__SERVER__AUTH_TOKEN=<a-long-random-token>
CLAUDIO_HTTP_PORT=8080

# engine selection + model endpoint
CLAUDIO_ENGINE=opencode
CLAUDIO__LLM__BASE_URL=http://192.168.1.172:8731/v1
CLAUDIO__LLM__API_KEY=local
CLAUDIO__LLM__MODEL=qwen3.5-4b

# pin the CLI baked into the image (never 'latest'; placeholder = build fails)
OPENCODE_VERSION=2.7.0
```

Then build and start the OpenCode image variant:

```bash
docker compose -f compose.yaml -f compose.engine-opencode.yaml build agent
docker compose -f compose.yaml -f compose.engine-opencode.yaml up -d
```

Verify — expect `"engine": "opencode"`:

```bash
curl -s -H "Authorization: Bearer <token>" http://localhost:8080/api/v1/version
```

### D. Claude Code engine (Docker)

Claude Code speaks the **Anthropic Messages API** (`/v1/messages`) — it is *not*
automatically compatible with an OpenAI-only `/v1/chat/completions` server.
Point it at `api.anthropic.com` or at a **verified** conversion gateway; the
adapter refuses to start otherwise.

**Automated (recommended):**

```bash
scripts/install-engine.sh claude_code
# prompts: auth token, Anthropic base URL, ANTHROPIC_API_KEY, model,
#          pinned CLI version, endpoint-verified? (true only after checking /v1/messages)
```

**Manual** — put this in `.env`:

```bash
# shared backend
CLAUDIO__SERVER__AUTH_TOKEN=<a-long-random-token>
CLAUDIO_HTTP_PORT=8080

# engine selection + Anthropic Messages endpoint
CLAUDIO_ENGINE=claude_code
CLAUDIO__LLM__BASE_URL=https://api.anthropic.com/v1   # must serve /v1/messages
CLAUDIO__LLM__API_KEY=sk-ant-...
ANTHROPIC_API_KEY=sk-ant-...
CLAUDIO__LLM__MODEL=claude-sonnet-4-5

# pin the CLI baked into the image
CLAUDE_CODE_VERSION=2.0.14

# ONLY after verifying the endpoint serves /v1/messages (e.g. a conversion gateway):
CLAUDE_CODE_ALLOW_OPENAI_ENDPOINT=false
```

Then build and start the Claude Code image variant:

```bash
docker compose -f compose.yaml -f compose.engine-claude-code.yaml build agent
docker compose -f compose.yaml -f compose.engine-claude-code.yaml up -d
```

Verify — expect `"engine": "claude_code"`:

```bash
curl -s -H "Authorization: Bearer <token>" http://localhost:8080/api/v1/version
```

### E. Qwen Code engine (Docker or plain local run)

Qwen Code drives any **OpenAI-compatible** endpoint — the same one Claudio
uses. In Docker, the installer builds the image variant (it provides the
Node.js 22+ runtime the CLI requires; no Node needed on the host):

```bash
scripts/install-engine.sh qwen_code
# prompts: auth token, base URL, API key, model, pinned Qwen Code CLI version
```

Or manually — set in `.env`:

```bash
# engine selection + model endpoint (shared CLAUDIO__LLM__* values)
CLAUDIO_ENGINE=qwen_code
CLAUDIO__LLM__BASE_URL=http://192.168.1.172:8731/v1
CLAUDIO__LLM__API_KEY=local
CLAUDIO__LLM__MODEL=qwen3-coder

# pin the CLI baked into the image
QWEN_CODE_VERSION=0.36.1
```

Then build and start the Qwen Code image variant:

```bash
docker compose -f compose.yaml -f compose.engine-qwen-code.yaml build agent
docker compose -f compose.yaml -f compose.engine-qwen-code.yaml up -d
```

Verify — expect `"engine": "qwen_code"`:

```bash
curl -s -H "Authorization: Bearer <token>" http://localhost:8080/api/v1/version
```

For a **plain local run** (no Docker): install the
[Qwen Code CLI](https://github.com/QwenLM/qwen-code) and make sure `qwen` is
available on `PATH`. For the npm installation, use Node.js 22+:

```bash
npm install -g @qwen-code/qwen-code
qwen --version
```

Configure `llm.base_url`, `llm.api_key`, `llm.model`, and
`server.auth_token` in `claudio-backend/config/config.yaml` as shown in path A.
The endpoint must be OpenAI-compatible. Then select Qwen Code through the
environment variable when starting the backend:

```bash
CLAUDIO_ENGINE=qwen_code ./backend-start.sh
```

Start the frontend as in path A. Verify that `/api/v1/version` reports
`"engine": "qwen_code"`. The backend passes the configured endpoint, key, and
model to the CLI; you do not need to configure those provider variables again
in Qwen's own settings.

Qwen Code's current headless adapter reports `approvals=false`, so it does not
provide Claudio's interactive approval pause/resume capability. Full guide
(including switching and troubleshooting): [doc/engine-setup.md](./doc/engine-setup.md).

### Switching engines / rollback

Switching recreates only the `agent` container (no frontend rebuild). Roll back
to ADK with `docker compose -f compose.yaml up -d --build agent` (no
`CLAUDIO_ENGINE` set). Full guide incl. troubleshooting:
[doc/engine-setup.md](./doc/engine-setup.md); architecture of the pluggable
engines: [doc/engines.md](./doc/engines.md).

### F. Telegram bot (optional add-on)

Telegram is served by the standalone **`claudio-gateway`** service, which talks
to Claudio's public HTTP API. It is not part of `compose.yaml` and Claudio works
without it. The gateway uses outbound `getUpdates` long polling, so it needs no
public inbound port.

**Create the bot:** message `@BotFather` → `/newbot` → copy the token
(`123456789:AA...`). For groups, consider `/setprivacy` → Disable.

**Create `gateway.toml`:**

```toml
[claudio]
base_url = "http://127.0.0.1:8100/api"   # Docker/Compose: http://claudio:8000/api
healthcheck_mode = "http"                 # "resolve" while co-starting

[access]
allowed_platform_accounts = ["claudio"]
allowed_chat_ids   = { telegram = ["YOUR_USER_ID"] }
allowed_sender_ids = { telegram = ["YOUR_USER_ID"] }
group_chat_policy  = "mention_only"
unauthorized_behavior = "deny"

[database]
data_dir = "/var/lib/claudio-gateway"

[[adapters]]
platform = "telegram"
account = "claudio"
enabled = true
```

Set the secrets from the environment; the Claudio token is the backend's
`server.auth_token`:

```bash
export CLAUDIO_GATEWAY_CLAUDIO_TOKEN='<backend server.auth_token>'
export CLAUDIO_GATEWAY_TELEGRAM_TOKEN='<BotFather token>'
```

**Find the IDs:** message the bot once, then open
`https://api.telegram.org/bot<TOKEN>/getUpdates` and read
`result[].message.from.id` / `result[].message.chat.id`. Private chat IDs equal
the user ID; group IDs are negative. The account must be allowlisted and either
the chat or sender must match.

**Run it:**

```bash
cd claudio-gateway
python3 -m pip install -e .
python3 -m claudio_gateway.main --healthcheck --config gateway.toml
python3 -m claudio_gateway --config gateway.toml
```

Docker, from the repository root:

```bash
docker build -f claudio-gateway/Dockerfile -t claudio-gateway:local .

docker run --rm \
  -v "$PWD/gateway.toml:/etc/claudio-gateway/gateway.toml:ro" \
  -v claudio-gateway-data:/var/lib/claudio-gateway \
  -e CLAUDIO_GATEWAY_CLAUDIO_TOKEN \
  -e CLAUDIO_GATEWAY_TELEGRAM_TOKEN \
  claudio-gateway:local
```

Run exactly **one gateway per bot token**; Telegram allows one long-polling
consumer per token. Keep the data volume: it holds the Telegram offset, session
bindings, and outbox. Delivery is at-least-once, so retries can rarely duplicate
a Telegram message. See
[claudio-gateway/README.md](./claudio-gateway/README.md) and
[telegram.md](./claudio-gateway/docs/telegram.md).

### G. Configure everything from the terminal (TUI)

The **configuration TUI** (`claudio_tui`) is a tabbed terminal form for every
`config.yaml` variable — engines, modes, providers and flags are dropdowns,
not free text — plus a **docker** tab that builds the engine images.

```bash
# 1. Install the TUI and its dependency (Textual) through the package extra
python3 -m pip install -e ".[tui]"

# 2. Launch it against the backend config file
PYTHONPATH=src:claudio-core/src:claudio-backend/src \
  python3 -m claudio_tui --config claudio-backend/config/config.yaml
```

Inside the TUI: pick a tab (one per config section), choose values from the
dropdowns / checklists, then press **Ctrl+S** or **Save config** — the file is
validated against the real config model and written atomically, so a bad
value is refused and your existing config is never touched. On the **docker**
tab, tick the engine images to build (ADK / OpenCode / Claude Code), then
**Build selected images** runs the exact `docker build` commands (if Docker
is unavailable it prints them instead of failing). Restart the backend to
apply saved changes.

Every tab and every option is explained in plain language in
[docs/tui.md](./docs/tui.md).

---

## Components

| Component | Package | Purpose |
|-----------|---------|---------|
| **Core** | `claudio-core` | Framework-free: tools, storage, config, safety, event protocol, engine contract |
| **Backend** | `claudio-backend` | Pluggable engines (ADK / OpenCode / Claude Code) + FastAPI + autonomous daemon |
| **Frontend** | `claudio-frontend` | React SPA (chat, config, workspace, monitor, tasks, memory) |
| **Gateway** | `claudio-gateway` | Optional Telegram bridge over the public API |
| **VS Code** | `claudio-vscode` | Extension (chat + diffs + status bar) — *planned* |

Architecture guarantees: [doc/architecture.md](./doc/architecture.md)

---

## Documentation Map

| Doc | What it covers |
|-----|----------------|
| [architecture.md](./doc/architecture.md) | One agent, two clients — system narrative, run-lifecycle state diagram, guarantees, invariants |
| [engines.md](./doc/engines.md) | **Multi-backend architecture (issue #57)** — factory, selection, checkpoints, CLI adapters, Mermaid state diagrams |
| [engine-setup.md](./doc/engine-setup.md) | Operational: build/run the OpenCode & Claude Code containers, troubleshooting |
| [backend.md](./doc/backend.md) | ADK engine internals, RunManager, daemon modules, MCP, API summary |
| [frontend.md](./doc/frontend.md) | Views, SSE handling, components, build |
| [core.md](./doc/core.md) | Event protocol, engine contract, tools, storage, safety, compaction |
| [configuration.md](./doc/configuration.md) | Single source for all config (env, yaml, secrets, engine, restart semantics) |
| [skills.md](./doc/skills.md) | Skills directory, workspace paths, refresh workflow, authoring |
| [docker.md](./doc/docker.md) | Docker operational runbook |
| [docs/tui.md](./docs/tui.md) | Configuration TUI: plain-language guide to every tab and option |
| [claudio-gateway/README.md](./claudio-gateway/README.md) | Optional Telegram gateway: setup, delivery semantics, operations |


---

## Configuration

All config lives in `claudio-backend/config/config.yaml` (gitignored).
Environment overrides: `CLAUDIO__SECTION__KEY=value`

| Section | Key Settings | Doc |
|---------|--------------|-----|
| `server` | `host`, `port`, `auth_token` | [configuration.md](./doc/configuration.md) |
| `llm` | `provider`, `model`, `base_url`, `api_key` | [configuration.md](./doc/configuration.md) |
| `agent` | `workspace_dir`, `approval_mode`, `max_turns`, `skills_dir` | [configuration.md](./doc/configuration.md) |
| `engine` | `kind` (`adk`/`opencode`/`claude_code`), timeouts, per-engine options | [engines.md](./doc/engines.md) |
| `mcp` | External tool servers | [backend.md](./doc/backend.md#mcp-servers) |
| `autonomous` | Health, maintenance, recovery | [backend.md](./doc/backend.md#autonomous-daemon) |

**Critical gotcha**: `skills_dir` is cwd-independent; `workspace_dir` is cwd-dependent.
See [doc/skills.md](./doc/skills.md#3-the-resolution-asymmetry-gotcha).

### Git committer identity — `CLAUDIO_GIT_COMMITTER`

`CLAUDIO_GIT_COMMITTER` is the committer identity for **all** git commits Claudio
makes, across **every configured backend** — the success-path task commit and the
failure-path `wip(...)` snapshot both resolve their identity through the one shared
helper (`src/claudio/vcs/committer.py`), so no backend commits with an ambient or
hard-coded identity.

| Setting | Default | Read as |
|---------|---------|---------|
| `CLAUDIO_GIT_COMMITTER` | `massimorofi` | `settings.git_committer` (`src/claudio/settings.py`) |

The default `massimorofi` applies whenever the variable is unset or blank, so a
commit is never attributed to whatever `user.name` happens to be configured in the
container. A bare name is given a synthesized `name@users.noreply.github.com`
address; `Name <email@host>` and a bare `email@host` are accepted too.

**Override per environment** — layering is built-in default < `.env` < process env,
so an exported value (shell, CI, Docker Compose) always wins over a stale `.env`:

```bash
# .env, or exported in the shell / compose environment
CLAUDIO_GIT_COMMITTER=claudio-bot
CLAUDIO_GIT_COMMITTER='Claudio Bot <claudio-bot@example.com>'   # name + address
```

**Override per commit** — pass the `committer` argument at the call site; a non-blank
argument beats the configured value on every backend:

```python
commit_before_complete(repo, branch, task_id, base, committer="Retry Bot")
```

Precedence, highest first: **explicit per-commit `committer` argument** >
**`CLAUDIO_GIT_COMMITTER`** (process env, then `.env`) > **built-in default
`massimorofi`**. The focused tests that pin this contract are
`src/claudio/vcs/tests/test_committer.py`, run with:

```bash
python -m pytest -q src/claudio/vcs/tests/test_committer.py
```

---

## Skills

Curated Agent Skills in `claudio-backend/skills/` — merged per core area.
Refresh workflow: [doc/skills.md](./doc/skills.md#refreshing-skills)

---

## Development

```bash
# Core
cd claudio-core && .venv/bin/pip install -e ".[dev]" && .venv/bin/python -m pytest

# Backend
cd claudio-backend && .venv/bin/pip install -e ".[dev]" && .venv/bin/lint-imports

# Frontend
cd claudio-frontend && npm install && npm run build
```

Verification checklist: [doc/architecture.md#6-invariants](./doc/architecture.md#6-invariants)
