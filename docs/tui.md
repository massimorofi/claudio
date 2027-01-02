# Claudio Configuration TUI — plain-language guide

This page explains the **Claudio configuration terminal UI** (`claudio_tui`):
what it is, how to use it, and what **every option on every tab does** —
written for someone who has never seen Claudio's internals. No programming
knowledge is assumed; technical terms are explained where they first appear.

## What this tool is

Claudio is a self-hosted AI assistant. Almost everything about how it behaves
— which AI model it talks to, which folder it works in, when it should ask
your permission, how much money a task may spend — is controlled by one text
file called `config.yaml`.

Editing that file by hand is error-prone: it has well over a hundred settings,
and a typo can stop the assistant from starting. The **configuration TUI**
("terminal user interface") is a program you run in a terminal window that
shows every setting in a form you can browse and edit with the keyboard:
settings with a fixed set of legal values (like the log level) are dropdown
lists you pick from, so you cannot type an illegal value; only genuinely
free-form values (URLs, file paths, numbers) are typed in. When you press
**Save**, the program checks the whole configuration against Claudio's own
rules and only then writes the file — so a saved file is always a valid
Claudio configuration.

## Install and launch

From the repository root:

```bash
# 1. Install the TUI and its one dependency (the Textual terminal-UI library)
python3 -m pip install -e ".[tui]"

# 2. Launch the TUI, pointed at the backend's config file
PYTHONPATH=src:claudio-core/src:claudio-backend/src \
  python3 -m claudio_tui --config claudio-backend/config/config.yaml
```

Without `--config` it uses `./config/config.yaml` relative to where you
launched it. `python3 -m claudio_tui --help` lists the options.

## How to use it

- **Tabs.** There is one tab per top-level section of the configuration file
  (`server`, `llm`, `agent`, …) plus a special **docker** tab for building
  engine images. Move between tabs with **Tab** / arrow keys (or the mouse).
- **Dropdowns.** Click or focus a dropdown and pick one of the listed values.
  You cannot type anything else — that is deliberate.
- **Checklists.** Two settings (`agent.tools.enabled` / `agent.tools.disabled`)
  and the docker tab use multi-select lists: move with the arrows, toggle an
  entry with **Space**.
- **Text boxes.** Free-form values (numbers, paths, URLs, JSON) are typed.
- **Save.** Press **Ctrl+S** or the green **Save config** button. The status
  line at the bottom confirms success. If any value is invalid (for example
  letters in the port number), the save is **refused**, the status line says
  why, and your existing config file is left untouched — a failed save can
  never corrupt or delete your configuration.
- **Where values come from.** When the TUI opens, each field shows the value
  Claudio would actually use: built-in defaults, overridden by your
  `config.yaml`, overridden by `CLAUDIO__SECTION__KEY` environment variables.
  Saving writes everything into the YAML file.

## Tab reference

Below, every option is listed by its dotted name (the position in the config
file, e.g. `llm.model` is the `model:` entry under `llm:`). "Default" is the
built-in value shown when nothing is configured.

### `server` — how the backend service is reached

The backend is the always-running program that talks to the AI model and
serves the web chat. These settings control how other programs find it on the
network.

| Option | What it does | Default |
|---|---|---|
| `server.host` | Which network the service listens on. `127.0.0.1` = only this computer; `0.0.0.0` = reachable from other machines (used inside Docker). | `127.0.0.1` |
| `server.port` | The network port the service listens on. | `8100` |
| `server.auth_token` | The secret passphrase every request must carry. Anyone who knows it can command Claudio, so replace the placeholder with a long random string. | `dev-token-change-me` |
| `server.cors_origins` | JSON list of web-page addresses that browsers are allowed to call the API from (the web frontend's dev address must be in the list). | `["http://localhost:5173"]` |
| `server.expose_raw_config` | If on, the API also returns the raw configuration (including secrets) to callers who know the token. Leave off except while debugging. | `false` |

### `llm` — the AI model Claudio talks to

"LLM" = large language model, the AI that does the thinking. These settings
say **where** it lives and **how** to talk to it.

| Option | What it does | Default |
|---|---|---|
| `llm.provider` | Which API dialect to speak. `openai` means "any OpenAI-compatible server" — LM Studio, vLLM, llama.cpp, OpenAI itself, … | `openai` |
| `llm.model` | The exact model name the server should run. | `qwen3.5-4b-claude-4.6-opus-reasoning-distilled` |
| `llm.api_key` | The secret key for the model server. Local servers usually accept any non-empty word, e.g. `local`. | `local` |
| `llm.base_url` | The web address of the model server. | `http://127.0.0.1:1234/v1` |
| `llm.temperature` | How inventive vs. predictable the answers are, from `0.0` (very consistent) to about `1` (varied). | `0.2` |
| `llm.max_tokens` | Maximum length of one answer, in *tokens* (roughly ¾ of a word per token). | `16384` |
| `llm.context_window` | How much text (in tokens) the model can keep in mind at once. Leave blank to let Claudio decide. | blank |
| `llm.fallback_model` | A spare model to switch to automatically if the main one fails. The dropdown lists the models already present in your config; blank = no fallback. | blank |
| `llm.timeout_seconds` | How long to wait for one answer before giving up. | `300` |
| `llm.retry_attempts` | How many extra tries after a failed request. | `3` |
| `llm.price_input_per_mtok` | Price in US dollars per million *input* tokens, used for cost reports. `0` = free/local. | `0.0` |
| `llm.price_output_per_mtok` | Same, for *output* tokens. | `0.0` |
| `llm.reasoning_effort` | For "reasoning" models that can think before answering: how much thinking to ask for — blank (the provider's own default), `low`, `medium` or `high`. | blank |

### `model_profiles` — extra named model setups

One JSON text box. By default it is empty `{}` and everything uses the `llm`
section above. If you want different models for different jobs (a strong one
for the main conversation, a cheap one for background chores), you add named
"profiles" here — each profile repeats the same fields as the `llm` section
(`model`, `base_url`, `api_key`, `temperature`, `max_tokens`, `context_window`,
prices, …) — and then assign them in the `roles` tab.

Example of what goes in the box:

```json
{"fast-small": {"model": "qwen3.5-4b", "base_url": "http://127.0.0.1:1234/v1", "api_key": "local"}}
```

### `roles` — who does which job

Three dropdowns, each listing the profile names you defined in
`model_profiles` (plus blank):

| Option | Job | If blank |
|---|---|---|
| `roles.primary` | The main conversation — the "brain" you chat with. | Uses the `llm` section. |
| `roles.worker` | Delegated sub-tasks the assistant hands off to helpers. | Falls back to the primary model. |
| `roles.fast` | Quick one-shot background jobs (summarising old chat, tidying notes). | Falls back to the primary model. |

### `agent` — the assistant's own behaviour

The largest tab: what the assistant is called, what rules it follows, how
much it may spend, and what it is allowed to touch.

| Option | What it does | Default |
|---|---|---|
| `agent.name` | The assistant's display name. | `claudio` |
| `agent.instructions_file` | Name of a file (inside the workspace) with standing instructions the assistant reads at startup. | `instructions.md` |
| `agent.instructions` | Instructions typed directly here instead of a file; blank = use the file above. | blank |
| `agent.max_turns` | How many steps (think + use-a-tool counts as one) a single task may take. | `50` |
| `agent.max_auto_continues` | How many times the assistant may automatically resume a task that stopped early. | `10` |
| `agent.max_budget_usd` | Maximum money (US dollars) one task may spend before it is stopped. | `5.0` |
| `agent.max_model_calls` | Hard cap on AI calls per task; `0` = no cap. | `0` |
| `agent.max_run_seconds` | Wall-clock time limit per task in seconds; `0` = no limit. | `0` |
| `agent.max_run_tokens` | Total token limit per task; `0` = no limit. | `0` |
| `agent.reasoning_effort_high` | Reasoning effort to request for *hard* requests (blank = provider default, or `low`/`medium`/`high`). | blank |
| `agent.reasoning_effort_low` | Same, for *easy* requests. | blank |
| `agent.approval_mode` | When the assistant must ask a human before acting: `off` = never ask, `on_request` = ask for risky/destructive actions, `always` = ask for everything. | `on_request` |
| `agent.host_execution_enabled` | If on, shell commands run on the real host machine (through a special helper daemon) instead of inside the container. Off keeps commands sandboxed. | `false` |
| `agent.host_execution_socket` | Where that helper daemon listens, if host execution is on. | blank |
| `agent.default_workspace_dir` | The folder the assistant works in — where it reads and edits your files. | `./data/workspace` |
| `agent.workspace_allowed_roots` | JSON list of folders the assistant may touch at all; empty list = no restriction. | `[]` |
| `agent.workspace_auto_mount` | If on, automatically makes your host folder visible inside the container. | `false` |
| `agent.workspace_host_mirror` | The in-container path where the host's whole filesystem is mirrored (for host execution). | `/host` |
| `agent.context_window` | Conversation size (in tokens) the assistant budgets for before it starts summarising older messages ("compaction"). | `32768` |
| `agent.compaction_reserve` | Tokens kept free for the model's reply while summarising. | `8192` |
| `agent.compaction_timeout_seconds` | How long one summarising pass may take. | `300` |
| `agent.max_output_chars` | Maximum characters kept from one tool's output (long command output is cut). | `8000` |
| `agent.strict_tools` | If on, tool calls must match their declared form exactly; sloppy calls are rejected instead of repaired. | `false` |
| `agent.skills_enabled` | Whether the assistant may use "skills" — reusable how-to instruction packs. | `true` |
| `agent.skills_dir` | The folder where those skills live. | `./skills` |
| `agent.auto_routing_enabled` | If on, a quick classifier sends clearly simple questions to the cheap `fast` model. | `false` |
| `agent.router_deterministic_first` | If on, the router tries simple rules before consulting a model. | `true` |
| `agent.max_read_concurrency` | How many files the assistant may read at the same time. | `4` |
| `agent.streaming_enabled` | If on, answers appear word-by-word as they are generated. | `false` |
| `agent.subagent_approval_mode` | How helper agents ask permission: `one_gate` = their requests come up through the main conversation's approval, `passthrough` = they ask directly. | `one_gate` |
| `agent.tools.enabled` | Multi-select checklist of which tools the assistant may use (read files, write files, run commands, web search, delegate tasks, memory, …). | a sensible starter set |
| `agent.tools.disabled` | Multi-select block-list: tools removed even if enabled above. | none |
| `agent.subagents` | JSON describing named helper agents the main assistant can delegate to (each with a description, instructions, tool list and turn limit). | `{}` |

### `search` — web search

Used by the assistant's web-search tool.

| Option | What it does | Default |
|---|---|---|
| `search.provider` | Which search service to use: `auto` = the first one whose key is filled in, or force `brave`, `serper`, `tavily` or `scraping` (key-free but flakier). | `auto` |
| `search.brave_api_key` | Account key for Brave Search. | blank |
| `search.serper_api_key` | Account key for Serper (Google results API). | blank |
| `search.tavily_api_key` | Account key for Tavily (search built for AI). | blank |
| `search.language` | Two-letter language to bias results toward. | `en` |
| `search.country` | Two-letter country to bias results toward. | `us` |
| `search.min_relevance` | Results scoring below this (0–1) are dropped. | `0.2` |
| `search.timeout_seconds` | How long to wait for search results. | `12` |

### `mcp` — plug-in external tool servers

One JSON list box. "MCP" (Model Context Protocol) is a standard way to give
the assistant tools that live in *other* programs — a code-search server, a
skill registry, and so on. Each entry names the server (`id`), how to reach
it (`transport` + `url` or `command`), any auth `headers`, and `enabled`.
An empty list `[]` (the default) means the assistant only has its built-in
tools. See `config/config.example.yaml` for a worked example.

### `monitoring` — logs and metrics

| Option | What it does | Default |
|---|---|---|
| `monitoring.log_level` | How chatty the backend's log is: `DEBUG` (everything) → `INFO` → `WARNING` → `ERROR` → `CRITICAL` (only disasters). | `INFO` |
| `monitoring.log_retention_days` | How many days of log files are kept before old ones are deleted. | `7` |
| `monitoring.metrics_snapshot_interval_seconds` | How often a performance snapshot is recorded, in seconds. | `5` |

### `autonomous` — the self-maintenance daemon

Claudio can watch and maintain its own machine. Everything here is **off by
default**; switch pieces on only when you want them.

| Option | What it does | Default |
|---|---|---|
| `autonomous.enabled` | Master switch for the maintenance daemon. | `false` |
| `autonomous.report_only` | If on, the daemon only *reports* problems; if off it may also fix them. | `true` |
| `autonomous.max_fix_attempts` | How many times it retries an automatic fix. | `3` |

Health checks (`autonomous.health_check.*`) — periodic look at system
vitals:

| Option | What it does | Default |
|---|---|---|
| `health_check.enabled` | Turn health checks on/off. | `true` |
| `health_check.interval_minutes` | How often to check. | `10` |
| `health_check.disk_warn_percent` / `disk_crit_percent` | Disk-full warning / alarm thresholds (percent used). | `85` / `95` |
| `health_check.mem_crit_percent` | Memory alarm threshold. | `95` |
| `health_check.swap_warn_percent` | Swap-space warning threshold. | `80` |
| `health_check.load_warn_factor` / `load_crit_factor` | CPU load thresholds, as multiples of the number of CPU cores. | `1.0` / `2.0` |
| `health_check.backup_path` | Where to look for database backups; blank = skip backup checks. | blank |
| `health_check.backup_max_age_hours` | A backup older than this counts as "backup is stale". | `26` |
| `health_check.journal_lookback_minutes` | How far back to scan system logs for errors. | `15` |
| `health_check.script` | Optional extra check script to run. | blank |

Maintenance (`autonomous.maintenance.*`) — scheduled housekeeping:

| Option | What it does | Default |
|---|---|---|
| `maintenance.enabled` | Turn scheduled maintenance on/off. | `false` |
| `maintenance.schedule` | When to run it, in cron notation (`0 3 * * *` = 03:00 daily). | `0 3 * * *` |
| `maintenance.vacuum_size` | Database files bigger than this get compacted ("vacuumed"). | `200M` |
| `maintenance.temp_dirs` | JSON list of temporary folders to clean. | `["/tmp", "/var/tmp"]` |
| `maintenance.audit_retention_days` | How long audit records are kept. | `90` |
| `maintenance.apt_update` | Refresh the Linux package index during maintenance. | `true` |
| `maintenance.vacuum_logs` | Trim old system logs. | `true` |
| `maintenance.temp_cleanup` | Delete old temp files. | `true` |
| `maintenance.autoremove` | Remove unused Linux packages. | `true` |
| `maintenance.full_upgrade` | Apply all pending Linux package upgrades (bigger change — off by default). | `false` |
| `maintenance.docker_prune` | Delete unused Docker images/containers. | `false` |
| `maintenance.script` | Optional extra maintenance script to run. | blank |

Recovery (`autonomous.recovery.*`):

| Option | What it does | Default |
|---|---|---|
| `recovery.enabled` | Turn automatic recovery on/off. | `false` |
| `recovery.expected_services` | JSON list of services that must be running (e.g. `["claudio-backend"]`). | `[]` |
| `recovery.restart_allowlist` | JSON list of services the daemon is allowed to restart. | `[]` |

Notifications (`autonomous.notification.*`) — how the daemon tells you about
problems:

| Option | What it does | Default |
|---|---|---|
| `notification.enabled` | Master switch for notifications. | `false` |
| `notification.email.enabled` | Send reports by email. | `false` |
| `notification.email.smtp_host` / `smtp_port` | Your mail server address and port. | blank / `587` |
| `notification.email.username` / `password` | Mail login. | blank |
| `notification.email.from_addr` / `to_addr` | Sender and recipient addresses. | blank |
| `notification.email.use_tls` | Encrypt the connection to the mail server. | `true` |
| `notification.webhook.enabled` | Post reports to a URL (e.g. a chat-ops hook). | `false` |
| `notification.webhook.url` | That URL. | blank |

| Option | What it does | Default |
|---|---|---|
| `autonomous.command_allowlist` | JSON list of shell commands maintenance may run; `null` = the built-in safe set. | `null` |

### `self_improvement` — the learning loop

Claudio can note what worked during sessions and turn repeated lessons into
new skills.

| Option | What it does | Default |
|---|---|---|
| `self_improvement.enabled` | Master switch. | `false` |
| `self_improvement.capture_enabled` | Record learnings from sessions. | `true` |
| `self_improvement.consolidation_schedule` | When to merge raw notes into skills, in cron notation (`0 4 * * 1` = Monday 04:00). | `0 4 * * 1` |
| `self_improvement.promotion_threshold` | How many times a lesson must recur before it becomes a skill candidate. | `3` |
| `self_improvement.auto_promote` | Promote candidates automatically, without a human review. | `false` |
| `self_improvement.max_learnings` | Cap on stored learnings. | `5000` |
| `self_improvement.retention_days` | How long learnings are kept. | `180` |
| `self_improvement.max_auto_skills` | Cap on auto-generated skills. | `20` |

### `memory` — long-term notes

| Option | What it does | Default |
|---|---|---|
| `memory.char_budget` | Maximum characters of stored memory injected into the assistant's prompt. | `4000` |
| `memory.default_category` | Category used for notes saved without one. | `general` |
| `memory.default_profile` | Which memory profile to use when none is named. | `default` |

### `engine` — which "brain" drives the assistant

Claudio can run on different engine programs. One engine per backend
process; changing it needs a backend restart, and for the three Docker engines
the matching image (see the **docker** tab).

| Option | What it does | Default |
|---|---|---|
| `engine.kind` | Which engine: `adk` (built into the Python backend, no extra software), `opencode` (OpenCode CLI), `claude_code` (Claude Code CLI), or `qwen_code` (Qwen Code CLI). | `adk` |
| `engine.startup_timeout_seconds` | How long to wait for the engine to start. | `30` |
| `engine.run_timeout_seconds` | Maximum length of one engine run. | `1800` |

OpenCode options (`engine.opencode.*`):

| Option | What it does | Default |
|---|---|---|
| `opencode.model` | Model the OpenCode CLI should use; blank = Claudio's primary model. | blank |
| `opencode.config_dir` | Where OpenCode keeps its own settings; blank = a private folder under the backend's data. | blank |
| `opencode.server_mode` | `standalone` = a fresh OpenCode process per run; `server` = one long-running shared process. | `standalone` |
| `opencode.binary` | The OpenCode program to run (name or full path). | `opencode` |
| `opencode.provider_name` | Name OpenCode uses for the model endpoint Claudio registers with it. | `claudio` |
| `opencode.output_token_limit` | Maximum answer size OpenCode may request. | `16000` |
| `opencode.context_token_limit` | Conversation size advertised to OpenCode. | `131072` |

Claude Code options (`engine.claude_code.*`):

| Option | What it does | Default |
|---|---|---|
| `claude_code.model` | Model Claude Code should use; blank = mapped from Claudio's primary model. | blank |
| `claude_code.config_dir` | Where Claude Code keeps its own settings; blank = private default. | blank |
| `claude_code.permission_mode` | How Claude Code asks before acting: `default` = ask per action, `acceptEdits` = auto-accept file edits, `plan` = read-only planning mode. | `acceptEdits` |
| `claude_code.binary` | The `claude` program to run (name or full path). | `claude` |
| `claude_code.allow_openai_endpoint` | Claude Code normally requires an Anthropic-style endpoint. Turn on only after verifying your endpoint really speaks that protocol (e.g. through a conversion gateway). | `false` |

Qwen Code options (`engine.qwen_code.*`):

| Option | What it does | Default |
|---|---|---|
| `qwen_code.model` | Model the Qwen Code CLI should use; blank = Claudio's primary model. | blank |
| `qwen_code.config_dir` | Where Qwen Code keeps its own settings (used as the CLI's isolated home); blank = a private folder under the backend's data. | blank |
| `qwen_code.permission_mode` | Value passed to `qwen --approval-mode`; blank = map Claudio's tool policy (`auto-edit` when auto-approving, otherwise `default`). `yolo` is ignored — it never bypasses Claudio approvals. | blank |
| `qwen_code.binary` | The Qwen Code program to run (name or full path). | `qwen` |

### `docker` — build the engine images

This tab is not configuration fields but an action panel. It lists every
engine image the repository can build — **ADK**, **OpenCode**, **Claude
Code**, **Qwen Code** — each with a one-line description of what it is (an
engine image is the Claudio backend with that engine's command-line program
baked in).

- Tick the images you want with **Space**.
- **Save selection** stores your picks in the config file (under
  `docker.build_images`) so they are remembered next time.
- **Build selected images** runs the real `docker build` for each ticked
  image and shows progress (`OK`/`FAIL` lines with any error output). If
  Docker is not installed or its daemon is not running, nothing crashes: the
  tab instead prints the exact `docker build` commands that *would* run, so
  you can copy them or fix Docker and try again.

## Troubleshooting

- **"SAVE FAILED: …" in the status line** — one of your values is invalid
  (a non-number in a number field, malformed JSON, …). The message names the
  problem; fix it and save again. Your previous file is untouched.
- **A dropdown is missing a value you expected** — dropdowns for `roles.*`
  and `llm.fallback_model` are built from what is already in your config;
  add the profile/model in the `model_profiles` / `llm` tabs first.
- **The TUI will not start** — check you installed the `tui` extra
  (`python3 -m pip install -e ".[tui]"`) and
  set `PYTHONPATH` as in [Install and launch](#install-and-launch).
- **Changes not taking effect** — the backend reads its config at startup;
  restart it after saving.

Related docs: [configuration.md](../doc/configuration.md) (the config file
itself), [engines.md](../doc/engines.md) (how engines work),
[docker.md](../doc/docker.md) (Docker runbook).
