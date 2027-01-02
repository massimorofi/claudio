"""Configuration: load/validate/merge (defaults < env < yaml), atomic write, history.

The live config lives at ``config/config.yaml``. The config API writes it atomically
and keeps the last 20 versions in SQLite (see :mod:`claudio.db`).

Env vars use the ``CLAUDIO__SECTION__KEY`` convention, e.g.
``CLAUDIO__LLM__MODEL=gpt-5``. They are a bootstrap layer: they set values the
config file does not carry yet (a fresh deployment, a key nobody saved). Anything
explicitly saved through the config API lives in the file and wins, so a save is
never silently reverted by the deployment environment on the next reload.
"""
from __future__ import annotations

import copy
import json
import os
import shlex
import tempfile
from pathlib import Path
from typing import Any

import logging

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

ENV_PREFIX = "CLAUDIO__"

# Keys that require a full backend process restart to take effect.
BACKEND_RESTART_KEYS = {"server.host", "server.port"}
# Keys that require an agent-runtime restart to take effect.
AGENT_RESTART_KEYS = {"mcp"}

# Dotted paths to secret fields, redacted on read and preserved on save.
SECRET_PATHS = [
    "llm.api_key",
    "server.auth_token",
    "autonomous.notification.email.password",
    "search.brave_api_key",
    "search.serper_api_key",
    "search.tavily_api_key",
]
REDACTED = "***"


def _get_path(d: dict, dotted: str):
    cur = d
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


def _set_path(d: dict, dotted: str, value) -> None:
    parts = dotted.split(".")
    cur = d
    for part in parts[:-1]:
        nxt = cur.get(part)
        if not isinstance(nxt, dict):
            nxt = {}
            cur[part] = nxt
        cur = nxt
    cur[parts[-1]] = value


class ServerConfig(BaseModel):
    host: str = "127.0.0.1"
    port: int = 8100
    auth_token: str = "dev-token-change-me"
    cors_origins: list[str] = Field(default_factory=lambda: ["http://localhost:5173"])
    expose_raw_config: bool = False


class LLMConfig(BaseModel):
    provider: str = "openai"
    model: str = "qwen3.5-4b-claude-4.6-opus-reasoning-distilled"
    api_key: str = "local"
    base_url: str | None = "http://127.0.0.1:1234/v1"
    temperature: float = 0.2
    max_tokens: int = 16384
    # The primary model's real context window. Editable in the LLM section so
    # it sits beside the other model parameters. ``None`` means "not set here"
    # and falls back to ``agent.context_window`` (see :func:`resolve_profile`),
    # so existing configs that only carry the agent-level value are unchanged.
    context_window: int | None = Field(default=None, ge=1)
    fallback_model: str | None = None
    timeout_seconds: int = 300
    retry_attempts: int = 3
    price_input_per_mtok: float = 0.0
    price_output_per_mtok: float = 0.0
    # Reasoning-effort level sent to reasoning models ("" = provider default).
    # Recorded by the call ledger now; phase-aware scaling (issue #58 Inc 5)
    # will drive it per turn phase.
    reasoning_effort: str = ""


class ModelProfile(BaseModel):
    """A named, fully-described inference endpoint.

    One profile is one reachable model server. The ``llm`` section remains the
    implicit *primary* profile for backward compatibility; additional profiles
    live here and are assigned to roles (primary / worker / fast) via
    :class:`RolesConfig`. ``resolve_profile`` maps a role to a profile, falling
    back to the ``llm`` section when nothing is configured.
    """

    label: str = ""
    provider: str = "openai"
    model: str = ""
    base_url: str | None = None
    api_key: str = "local"
    temperature: float = 0.2
    max_tokens: int = 16384
    # Per-profile context window: a small worker model may have a much smaller
    # window than the primary, and the delegation budget must respect it.
    context_window: int = Field(default=32768, ge=1)
    price_input_per_mtok: float = 0.0
    price_output_per_mtok: float = 0.0
    timeout_seconds: int = 300
    reasoning_effort: str = ""


class RolesConfig(BaseModel):
    """Which named profile plays each role.

    A role left unset (``None``) falls back to the ``llm`` section, so a config
    with no ``roles`` block behaves exactly as before: one model everywhere.
    """

    primary: str | None = None
    worker: str | None = None
    fast: str | None = None


class SearchConfig(BaseModel):
    """Web search backend configuration.

    A keyed search API (Brave / Serper / Tavily) is strongly preferred over
    keyless HTML scraping: keyed APIs return stable, structured JSON and are
    not subject to the CAPTCHA bot-walls that silently break scraping. When
    no key is configured the tool falls back to scraping, but every provider's
    output is then gated on a relevance check so a blocked provider cannot
    pass junk off as a successful result.
    """

    # auto: try every provider that has a key, then the scraping fallback.
    # An explicit name uses only that provider.
    provider: str = "auto"  # auto | brave | serper | tavily | scraping
    brave_api_key: str = ""
    serper_api_key: str = ""
    tavily_api_key: str = ""
    # Locale pinning: stops results geo-drifting to the exit-IP region.
    language: str = "en"
    country: str = "us"
    # Minimum query-term overlap (0..1) a provider's top result must reach to
    # be accepted. Below it the provider is treated as failed. 0 disables.
    min_relevance: float = 0.2
    timeout_seconds: int = 12

    @field_validator("provider")
    @classmethod
    def _check_provider(cls, v: str) -> str:
        allowed = ("auto", "brave", "serper", "tavily", "scraping")
        norm = (v or "auto").strip().lower()
        if norm not in allowed:
            raise ValueError(f"provider must be one of: {', '.join(allowed)}")
        return norm

    @field_validator("min_relevance")
    @classmethod
    def _check_min_relevance(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            raise ValueError("min_relevance must be between 0.0 and 1.0")
        return v


class SubagentConfig(BaseModel):
    description: str = ""
    instructions_file: str | None = None
    instructions: str | None = None
    tools: list[str] = Field(default_factory=list)
    max_turns: int = Field(default=30, ge=1)


#: The tools an agent gets when a config does not name any explicitly. Mirrors
#: ``config/config.example.yaml`` so the default deployment behaves the same
#: with and without a written config, plus ``memory`` so the agent can read and
#: write the operator's personal facts out of the box.
DEFAULT_ENABLED_TOOLS: list[str] = [
    "read_file",
    "list_dir",
    "web_search",
    "delegate_task",
    "write_file",
    "run_command",
    "edit_file",
    "web_fetch",
    "rewind_files",
    "todo_write",
    # Compound read-only tools (issue #58 Inc 2): collapse multi-step
    # read/search sequences into single deterministic calls.
    "batch_read",
    "search_with_context",
    "locate_symbol",
    # Profile-scoped personal facts (add / patch / remove / list).
    "memory",
    # Read-only search of past sessions, backed by the derived FTS index.
    "session_search",
]


class AgentToolsConfig(BaseModel):
    enabled: list[str] = Field(default_factory=lambda: list(DEFAULT_ENABLED_TOOLS))
    disabled: list[str] = Field(default_factory=list)


class AgentConfig(BaseModel):
    name: str = "claudio"
    instructions_file: str | None = "instructions.md"
    instructions: str | None = None
    max_turns: int = 50
    # When a run finishes but its task list still has open items, the agent is
    # nudged to keep going until the plan is done. This caps how many times that
    # auto-continuation fires in one user turn — the backstop against a model
    # that keeps "finishing" without making progress. 0 disables it.
    max_auto_continues: int = 10
    max_budget_usd: float = 5.0
    # Hard per-run ceilings (issue #58, Increment 5). 0 = unlimited. These stop
    # a runaway run on physical resources (model calls, wall-clock seconds,
    # total tokens) rather than only on USD -- local models are unpriced, so a
    # cost budget alone never bounds them.
    max_model_calls: int = 0
    max_run_seconds: int = 0
    max_run_tokens: int = 0
    # Phase-aware reasoning effort (issue #58, Increment 5): the effort level
    # for "routine" turns (plain continuation/reads) vs "high-stakes" turns
    # (first turn, or right after a failure/replan). "" disables scaling.
    reasoning_effort_high: str = ""
    reasoning_effort_low: str = ""
    approval_mode: str = "on_request"  # off | on_request | always
    host_execution_enabled: bool = False
    host_execution_socket: str | None = None
    # The default workspace for NEW sessions. The workspace is a property of a
    # session, fixed at creation; this is only the fallback used when a session
    # is created without an explicit workspace. (Formerly the single global
    # ``workspace_dir``; demoted to a default.)
    default_workspace_dir: str = "./data/workspace"
    # A workspace is exactly what the agent's file tools can read and write, so
    # the set of selectable roots can be restricted. A candidate workspace must
    # fall inside one of these (compared on resolved paths). An empty list
    # disables this check — the dangerous-root backstop in
    # ``claudio_backend.paths`` still refuses ``/``, ``/home``, ``/etc`` and the
    # other system roots, so the default is safe; set this to tighten it.
    workspace_allowed_roots: list[str] = Field(default_factory=list)
    # When a session is created (or resumed) with a workspace that does not
    # exist inside this process's filesystem, bind-mount it on the fly from
    # ``workspace_host_mirror`` at the same absolute path. This is how a
    # containerised backend serves an arbitrary host directory chosen by a
    # client (e.g. the VS Code extension sends the open folder's host path)
    # without any per-project static mount. Requires the deployment to expose
    # the host filesystem at the mirror path and to grant the container the
    # privilege to mount (see docker/backend/Dockerfile + clams compose).
    # Off by default; a no-op when the requested path already exists.
    workspace_auto_mount: bool = False
    # Directory inside the container that mirrors the host filesystem root
    # (compose: ``- /:/host:rslave``). Only consulted when
    # ``workspace_auto_mount`` is enabled.
    workspace_host_mirror: str = "/host"
    context_window: int = 32768
    compaction_reserve: int = 8192
    # HTTP timeout for the compaction summarizer call specifically. Compaction is
    # a long single-shot generation (a ~12k-char transcript summarized in one
    # request); on a slow local reasoning model the generic ``llm.timeout_seconds``
    # (120s) is too short and the request times out, which trips the circuit
    # breaker and disables compaction for the session. Give compaction its own,
    # much larger budget so a slow summarizer does not silently kill it.
    compaction_timeout_seconds: int = 300
    max_output_chars: int = Field(default=8000, ge=1)
    strict_tools: bool = False
    skills_enabled: bool = True
    skills_dir: str = "./skills"
    auto_routing_enabled: bool = False
    # Issue #58 Inc 2: short-circuit the auto-router's LLM call when the
    # request unambiguously needs tools (deterministic "primary" first).
    router_deterministic_first: bool = True
    # Issue #58 Inc 1: cap on concurrent read-only tool calls per run. State
    # mutations are always serialized regardless of this value.
    max_read_concurrency: int = Field(default=4, ge=1)
    # Issue #58 Inc 4: stream model text incrementally to clients (ADK SSE
    # streaming mode). Off by default -- the non-streaming path is the proven
    # one; enabling this makes token events arrive as fine-grained deltas.
    streaming_enabled: bool = False
    subagent_approval_mode: str = "one_gate"
    tools: AgentToolsConfig = Field(default_factory=AgentToolsConfig)
    subagents: dict[str, SubagentConfig] = Field(default_factory=dict)

    @field_validator("approval_mode")
    @classmethod
    def _check_approval_mode(cls, v: str) -> str:
        if v not in ("off", "on_request", "always"):
            raise ValueError("approval_mode must be one of: off, on_request, always")
        return v

    @field_validator("subagent_approval_mode")
    @classmethod
    def _check_subagent_approval_mode(cls, v: str) -> str:
        if v not in ("one_gate", "passthrough"):
            raise ValueError(
                "subagent_approval_mode must be one of: one_gate, passthrough"
            )
        return v

    @model_validator(mode="before")
    @classmethod
    def _backcompat_workspace_dir(cls, data: Any) -> Any:
        """Accept the old ``workspace_dir`` key as ``default_workspace_dir``.

        The workspace was demoted from a single global setting to a per-session
        value, with this key as the default for new sessions. Older configs and
        the VS Code extension before its Phase 4 change write ``workspace_dir``;
        map it across so they keep working. The old key, when present, wins over
        the default.
        """
        if isinstance(data, dict) and "workspace_dir" in data:
            data = {**data}
            old = data.pop("workspace_dir")
            if old:
                data["default_workspace_dir"] = old
            logging.getLogger(__name__).warning(
                "deprecated config key 'agent.workspace_dir'; use "
                "'agent.default_workspace_dir'"
            )
        return data


class MCPServerEntry(BaseModel):
    id: str
    transport: str = "stdio"  # stdio | sse | streamable_http
    command: list[str] = Field(default_factory=list)
    url: str | None = None
    enabled: bool = True
    # Operator-declared capability override for this server. Generic: it names
    # *what the server does*, never which product provides it, and Claudio has
    # no vendor knowledge baked in. Empty (the default) means "figure it out
    # from what the server advertises"; ``code_graph`` pins the code-navigation
    # policy on without any heuristics. See claudio_core.mcp_capability.
    capability: str = ""

    @field_validator("capability")
    @classmethod
    def _known_capability(cls, v: str) -> str:
        from claudio_core.mcp_capability import CAPABILITY_CODE_GRAPH

        value = (v or "").strip().lower()
        if value not in ("", CAPABILITY_CODE_GRAPH):
            raise ValueError(
                "capability must be '' (detect from what the server advertises) "
                f"or {CAPABILITY_CODE_GRAPH!r} (operator override), got {v!r}"
            )
        return value
    # Extra HTTP headers sent on every request for the http/sse transports.
    # Used to carry a bearer token to an authenticated Streamable HTTP MCP
    # endpoint (e.g. {"Authorization": "Bearer <token>"} for a code-graph server
    # that refuses a non-localhost bind without one). Ignored by stdio.
    headers: dict[str, str] = Field(default_factory=dict)

    @field_validator("command", mode="before")
    @classmethod
    def _coerce_command(cls, v: Any) -> Any:
        """Accept a command line as a string and store it as an argv list.

        The UI edits ``command`` as a single string, and sends an empty string
        for HTTP/SSE servers where no command applies. Both arrive here as a
        ``str``; the schema is ``list[str]``. Normalize so an empty/blank string
        becomes ``[]`` and a populated one is split into argv tokens (quoted
        arguments preserved). A value that is already a list passes through.
        """
        if v is None:
            return []
        if isinstance(v, str):
            if not v.strip():
                return []
            return shlex.split(v)
        return v


class MCPConfig(BaseModel):
    servers: list[MCPServerEntry] = Field(default_factory=list)


class MonitoringConfig(BaseModel):
    log_level: str = "INFO"
    log_retention_days: int = 7
    metrics_snapshot_interval_seconds: int = 5


class EmailNotifyConfig(BaseModel):
    enabled: bool = False
    smtp_host: str = ""
    smtp_port: int = 587
    username: str = ""
    password: str = ""
    from_addr: str = ""
    to_addr: str = ""
    use_tls: bool = True


class WebhookNotifyConfig(BaseModel):
    enabled: bool = False
    url: str = ""


class NotificationConfig(BaseModel):
    enabled: bool = False
    email: EmailNotifyConfig = Field(default_factory=EmailNotifyConfig)
    webhook: WebhookNotifyConfig = Field(default_factory=WebhookNotifyConfig)


class HealthCheckConfig(BaseModel):
    enabled: bool = True
    interval_minutes: int = 10
    # Thresholds for the read-only diagnostics (see claudio.autonomous.health).
    disk_warn_percent: float = 85.0
    disk_crit_percent: float = 95.0
    mem_crit_percent: float = 95.0
    swap_warn_percent: float = 80.0
    load_warn_factor: float = 1.0
    load_crit_factor: float = 2.0
    # Backup freshness (see §9.1). Empty backup_path disables the check.
    backup_path: str = ""
    backup_max_age_hours: float = 26.0
    # How far back the journal check looks. MUST be a time window, not a line
    # count: a fixed ``-n 200`` window returns days of *historical* errors, so a
    # perfectly successful fix never turns the monitor green.
    journal_lookback_minutes: int = 15
    # The health check as an editable shell script. When non-empty it is the
    # source of truth: the script runs instead of the built-in Python diagnostics
    # and its exit code decides the verdict (0 = ok, non-zero = critical). Edit it
    # in the Tasks panel like any other task.
    script: str = ""


class MaintenanceConfig(BaseModel):
    """Scheduled maintenance (spec §8). Safe actions run automatically; the
    irreversible ones (autoremove, full upgrade, docker prune) are always routed
    through the suggestion/accept flow regardless of these toggles (spec §3.4)."""

    enabled: bool = False
    schedule: str = "0 3 * * *"          # cron, evaluated in UTC
    vacuum_size: str = "200M"            # journalctl --vacuum-size value
    temp_dirs: list[str] = Field(default_factory=lambda: ["/tmp", "/var/tmp"])
    audit_retention_days: int = 90       # how long to keep audit rows
    # Per-action toggles.
    apt_update: bool = True
    vacuum_logs: bool = True
    temp_cleanup: bool = True
    autoremove: bool = True
    full_upgrade: bool = False
    docker_prune: bool = False
    # The maintenance run as an editable shell script. When non-empty it is the
    # source of truth: the script runs directly instead of the built-in
    # config-driven playbook. Edit it in the Tasks panel like any other task.
    # Skipped while report_only is in effect (it mutates the host).
    script: str = ""

    @field_validator("schedule")
    @classmethod
    def _check_schedule(cls, v: str) -> str:
        from croniter import croniter

        if not croniter.is_valid(v):
            raise ValueError(f"invalid cron schedule: {v!r}")
        return v

    @field_validator("vacuum_size")
    @classmethod
    def _check_vacuum_size(cls, v: str) -> str:
        from .safety.allowlist import validate_vacuum_size

        return validate_vacuum_size(v)


class RecoveryConfig(BaseModel):
    """Boot-time disaster recovery (spec §9). Safe, reversible actions only."""

    enabled: bool = False
    expected_services: list[str] = Field(default_factory=list)
    restart_allowlist: list[str] = Field(default_factory=list)


class SelfImprovementConfig(BaseModel):
    """Self-improvement loop: per-run episodic capture + periodic skill
    distillation (Reflexion / Mem0 style).

    Capture runs after every completed run and writes structured "learnings"
    (error / root cause / validated fix) to the episodic store. Consolidation
    runs on its own schedule (or on demand) and distills recurring learnings
    into skills. The whole feature is off until ``enabled`` is set true.
    """

    enabled: bool = False                 # master switch (off by default)
    capture_enabled: bool = True          # run the post-run extractor
    consolidation_schedule: str = "0 4 * * 1"   # weekly, Mon 04:00 UTC
    promotion_threshold: int = 3        # recurrence_count >= N promotes
    auto_promote: bool = False          # apply skill changes without approval
    max_learnings: int = 5000           # cap episodic table (prune oldest)
    retention_days: int = 180           # prune raw learnings older than this
    max_auto_skills: int = 20           # cap auto-generated skills (bloat guard)

    @field_validator("consolidation_schedule")
    @classmethod
    def _check_schedule(cls, v: str) -> str:
        from croniter import croniter

        if not croniter.is_valid(v):
            raise ValueError(f"invalid cron schedule: {v!r}")
        return v


class AutonomousConfig(BaseModel):
    enabled: bool = False
    report_only: bool = True
    # How many distinct fix attempts the agent will work through for one issue
    # before giving up. Each attempt is a different command, proposed with the
    # previous failures fed back to it.
    max_fix_attempts: int = 3
    health_check: HealthCheckConfig = Field(default_factory=HealthCheckConfig)
    maintenance: MaintenanceConfig = Field(default_factory=MaintenanceConfig)
    recovery: RecoveryConfig = Field(default_factory=RecoveryConfig)
    notification: NotificationConfig = Field(default_factory=NotificationConfig)
    # When set, replaces the built-in command allowlist (see autonomous/allowlist).
    command_allowlist: list[str] | None = None

    @field_validator("command_allowlist")
    @classmethod
    def _check_command_allowlist(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return v
        from .safety.allowlist import validate_command_entry

        return [validate_command_entry(e) for e in v]


class OpenCodeEngineConfig(BaseModel):
    """OpenCode engine settings (issue #57)."""

    model: str | None = None            # default: resolved Claudio primary profile
    config_dir: str | None = None       # default: private path under backend data
    server_mode: str = "standalone"     # standalone | server
    binary: str = "opencode"            # pinned CLI name/path in the image
    # Provider id the generated opencode.json registers for the Claudio
    # gateway; model references become "<provider>/<llm.model>".
    provider_name: str = "claudio"
    # opencode defaults max_tokens to 32000, which strict gateways reject;
    # keep the declared model output limit under the server cap. opencode
    # requires BOTH context and output when a limit is declared.
    output_token_limit: int = 16000
    context_token_limit: int = 131072


class ClaudeCodeEngineConfig(BaseModel):
    """Claude Code engine settings (issue #57)."""

    model: str | None = None            # mapped to a supported Claude Code model id
    config_dir: str | None = None       # default: private path under backend data
    # acceptEdits is the unattended default: in headless `-p` mode there is no
    # interactive operator to answer permission prompts, so "default" silently
    # auto-denies every file modification (issue #57).
    permission_mode: str = "acceptEdits"  # default | acceptEdits | plan
    binary: str = "claude"              # pinned CLI name/path in the image
    # Claude Code speaks the Anthropic Messages API. The adapter refuses to run
    # against an OpenAI-only endpoint unless this is explicitly enabled after the
    # endpoint's /v1/messages compatibility has been verified.
    allow_openai_endpoint: bool = False


class QwenCodeEngineConfig(BaseModel):
    """Qwen Code engine settings (quencode spec §3)."""

    model: str | None = None            # default: resolved Claudio primary profile
    config_dir: str | None = None       # default: private path under backend data
    binary: str = "qwen"                # pinned CLI name/path in the image
    # Value passed to `qwen --approval-mode`. Default None lets the adapter map
    # Claudio's tool policy (auto-approve -> auto-edit, otherwise default);
    # "yolo" is ignored — it must never simulate Claudio approvals (spec §3.4).
    permission_mode: str | None = None


class EngineConfig(BaseModel):
    """Pluggable backend engine selection (issue #57).

    ``kind`` is the deployment-wide engine: ``adk`` (default), ``opencode``,
    ``claude_code`` or ``qwen_code``. The ``CLAUDIO_ENGINE`` environment
    variable overrides it for runtime compatibility; the effective value is
    exposed on ``/version``. Selecting a non-default engine requires the
    matching backend image with that CLI installed; startup fails clearly if
    the binary is missing.
    """

    kind: str = "adk"
    startup_timeout_seconds: int = Field(default=30, ge=1)
    run_timeout_seconds: int = Field(default=1800, ge=1)
    opencode: OpenCodeEngineConfig = Field(default_factory=OpenCodeEngineConfig)
    claude_code: ClaudeCodeEngineConfig = Field(default_factory=ClaudeCodeEngineConfig)
    qwen_code: QwenCodeEngineConfig = Field(default_factory=QwenCodeEngineConfig)

    @field_validator("kind")
    @classmethod
    def _validate_kind(cls, v: str) -> str:
        allowed = {"adk", "opencode", "claude_code", "qwen_code"}
        if v not in allowed:
            raise ValueError(
                f"unknown engine kind {v!r}; expected one of {sorted(allowed)}"
            )
        return v


class MemoryConfig(BaseModel):
    """Profile-scoped personal memory (``claudio_memory_entries``).

    ``char_budget`` is the hard ceiling on the total number of characters of
    *active* facts stored for a single profile. Adding or patching a fact that
    would push the profile past this ceiling raises ``MemoryBudgetError``
    instead of silently truncating, compressing or evicting existing facts: a
    quietly-dropped fact is much worse than a write that fails loudly and can
    be retried with shorter text.

    Override with ``CLAUDIO__MEMORY__CHAR_BUDGET`` like any other setting.
    """

    char_budget: int = 4000
    # Default category for facts added without an explicit one.
    default_category: str = "general"
    # The profile key used when a caller (the agent tool, or a session created
    # without an explicit profile) does not name one. Claudio is a shared
    # instance: a bearer token identifies the *installation*, not a person, so
    # the person whose facts are being read or written always has to be named
    # explicitly by the caller. This is only the fallback when nothing is named.
    default_profile: str = "default"


class AppConfig(BaseModel):
    server: ServerConfig = Field(default_factory=ServerConfig)
    llm: LLMConfig = Field(default_factory=LLMConfig)
    model_profiles: dict[str, ModelProfile] = Field(default_factory=dict)
    roles: RolesConfig = Field(default_factory=RolesConfig)
    agent: AgentConfig = Field(default_factory=AgentConfig)
    search: SearchConfig = Field(default_factory=SearchConfig)
    mcp: MCPConfig = Field(default_factory=MCPConfig)
    monitoring: MonitoringConfig = Field(default_factory=MonitoringConfig)
    autonomous: AutonomousConfig = Field(default_factory=AutonomousConfig)
    self_improvement: SelfImprovementConfig = Field(
        default_factory=SelfImprovementConfig
    )
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    engine: EngineConfig = Field(default_factory=EngineConfig)


def _llm_as_profile(llm: LLMConfig, context_window: int) -> ModelProfile:
    """Build a profile from the legacy ``llm`` section.

    The ``llm`` section predates profiles and carries no ``context_window`` of
    its own, so the caller passes the effective window (``agent.context_window``
    for the primary role).
    """
    return ModelProfile(
        label="primary (llm section)",
        provider=llm.provider,
        model=llm.model,
        base_url=llm.base_url,
        api_key=llm.api_key,
        temperature=llm.temperature,
        max_tokens=llm.max_tokens,
        context_window=context_window,
        price_input_per_mtok=llm.price_input_per_mtok,
        price_output_per_mtok=llm.price_output_per_mtok,
        timeout_seconds=llm.timeout_seconds,
        reasoning_effort=llm.reasoning_effort,
    )


def resolve_engine_kind(config: "AppConfig") -> str:
    """The effective engine id after configuration resolution (issue #57).

    ``CLAUDIO_ENGINE`` (env) wins over ``engine.kind`` (config) for runtime
    compatibility with the existing factory; when neither is set the default is
    ``adk``. The single effective value is what ``/version`` reports and what the
    factory constructs -- there is exactly one authoritative engine per process.
    """
    import os

    env = (os.environ.get("CLAUDIO_ENGINE") or "").strip().lower()
    if env:
        # Normalize aliases the factory accepts.
        if env in ("google_adk", "google-adk"):
            return "adk"
        return env
    return (config.engine.kind or "adk").strip().lower()


def resolve_profile(config: "AppConfig", role: str) -> ModelProfile:
    """Resolve a role name to a concrete :class:`ModelProfile`.

    ``role`` is one of ``primary`` / ``worker`` / ``fast``. The profile named
    in ``config.roles.<role>`` is returned when it exists in
    ``config.model_profiles``. Otherwise the ``llm`` section is used as the
    implicit primary profile, so a config with no ``model_profiles`` /
    ``roles`` behaves exactly as before (one model everywhere).
    """
    role_value = getattr(config.roles, role, None)
    if role_value and role_value in config.model_profiles:
        return config.model_profiles[role_value]
    # Fall back to the llm section. The effective context window is the llm
    # section's own when it carries one, otherwise the agent-level value --
    # so a window set in the LLM config wins, and a config that only sets
    # ``agent.context_window`` behaves exactly as before.
    effective_window = config.llm.context_window or config.agent.context_window
    return _llm_as_profile(config.llm, effective_window)


def validate_role_references(config: "AppConfig") -> list[str]:
    """Return role names that reference a profile which does not exist.

    Empty list means every configured role points at a real profile. Roles left
    unset are fine (they fall back to the ``llm`` section). Used by the config
    API to surface a typo in ``roles`` as a non-fatal warning rather than a
    silent fallback to the primary model.
    """
    problems: list[str] = []
    for role in ("primary", "worker", "fast"):
        role_value = getattr(config.roles, role, None)
        if role_value and role_value not in config.model_profiles:
            problems.append(role)
    return problems


def _env_overrides() -> dict[str, Any]:
    """Collect ``CLAUDIO__SECTION__KEY`` env vars into a nested dict.

    Supports arbitrary nesting depth (``__`` separates levels), so a value under
    a sub-model works too — e.g. ``CLAUDIO__ENGINE__CLAUDE_CODE__ALLOW_OPENAI_ENDPOINT``
    maps to ``engine.claude_code.allow_openai_endpoint`` (issue #57). The final
    segment is the key; earlier segments are nested sections.
    """
    out: dict[str, Any] = {}
    for raw_key, value in os.environ.items():
        if not raw_key.startswith(ENV_PREFIX):
            continue
        parts = raw_key[len(ENV_PREFIX):].lower().split("__")
        if len(parts) < 2:
            continue
        # Try to parse JSON for non-string types (lists, numbers, bools, null).
        try:
            parsed: Any = json.loads(value)
        except (json.JSONDecodeError, ValueError):
            parsed = value
        node = out
        for part in parts[:-1]:
            nxt = node.get(part)
            if not isinstance(nxt, dict):
                nxt = {}
                node[part] = nxt
            node = nxt
        node[parts[-1]] = parsed
    return out


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = copy.deepcopy(v)
    return result


def load_config_dict(config_path: Path) -> dict[str, Any]:
    """Raw config dict: defaults < env < yaml.

    The saved file is the authority — env only fills what it does not carry.
    Reordering this (env last) silently reverted every explicit save whose key
    the deployment also pinned in ``CLAUDIO__*`` env vars, because the config
    API calls :func:`load_config` again right after writing.
    """
    base = AppConfig().model_dump()
    base = _deep_merge(base, _env_overrides())
    if config_path.exists():
        with open(config_path) as f:
            loaded = yaml.safe_load(f) or {}
        if not isinstance(loaded, dict):
            raise ValueError("config.yaml must contain a mapping at the top level")
        base = _deep_merge(base, loaded)
    return base


def load_config(config_path: Path) -> AppConfig:
    return AppConfig.model_validate(load_config_dict(config_path))


def validate_candidate(candidate: dict[str, Any]) -> AppConfig:
    """Validate a candidate config dict (merged over current defaults)."""
    base = AppConfig().model_dump()
    merged = _deep_merge(base, candidate or {})
    return AppConfig.model_validate(merged)


def _profile_secret_paths(cfg_dict: dict) -> list[str]:
    """Dynamic secret paths for ``model_profiles.<name>.api_key``.

    ``SECRET_PATHS`` is a fixed list, but model profiles are an open-ended
    dict keyed by an operator-chosen name, so their ``api_key`` paths cannot
    be enumerated statically. Compute them from the dict actually in hand.
    """
    paths: list[str] = []
    if not isinstance(cfg_dict, dict):
        return paths
    profiles = cfg_dict.get("model_profiles")
    if isinstance(profiles, dict):
        for name in profiles:
            paths.append(f"model_profiles.{name}.api_key")
    return paths


def _all_secret_paths(cfg_dict: dict) -> list[str]:
    """Fixed secret paths plus the dynamic per-profile api_key paths."""
    return SECRET_PATHS + _profile_secret_paths(cfg_dict)


def redact_secrets(cfg_dict: dict[str, Any]) -> dict[str, Any]:
    """Return a copy with secret fields replaced by '***'."""
    out = copy.deepcopy(cfg_dict)
    for path in _all_secret_paths(out):
        if _get_path(out, path):
            _set_path(out, path, REDACTED)
    return out


def restore_redacted_secrets(candidate: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Replace redacted placeholders in ``candidate`` with the real values from ``current``.

    The config API redacts secrets on read (see :func:`redact_secrets`). When a
    client echoes that redacted config back on save, the ``***`` placeholders must
    not overwrite the stored secrets — a field carrying the placeholder is treated
    as "unchanged".

    The set of paths considered is the union of the fixed ``SECRET_PATHS`` and
    the per-profile ``api_key`` paths present in either dict, so a profile added
    in this save (present only in ``candidate``) and one being preserved (present
    in ``current``) are both handled.
    """
    out = copy.deepcopy(candidate)
    paths = list(dict.fromkeys(_all_secret_paths(current) + _all_secret_paths(candidate)))
    for path in paths:
        if _get_path(out, path) == REDACTED:
            cur = _get_path(current, path)
            if cur:
                _set_path(out, path, cur)
    return out


def changed_keys(old: dict[str, Any], new: dict[str, Any]) -> list[str]:
    """Dotted keys that differ between two config dicts."""
    diffs: list[str] = []
    for section in set(old) | set(new):
        o = old.get(section)
        n = new.get(section)
        if isinstance(o, dict) and isinstance(n, dict):
            for k in set(o) | set(n):
                if o.get(k) != n.get(k):
                    diffs.append(f"{section}.{k}")
        elif o != n:
            diffs.append(section)
    return diffs


def restart_required_for(changed: list[str]) -> list[str]:
    """Map changed keys to the restart actions they require."""
    required: list[str] = []
    for key in changed:
        if key in BACKEND_RESTART_KEYS and "backend" not in required:
            required.append("backend")
        section = key.split(".", 1)[0]
        if section in AGENT_RESTART_KEYS and "agent" not in required:
            required.append("agent")
    return required


def write_config_atomic(config_path: Path, cfg_dict: dict[str, Any]) -> None:
    """Write YAML atomically (temp file + rename)."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(config_path.parent), suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            yaml.safe_dump(cfg_dict, f, sort_keys=False, default_flow_style=False)
        os.replace(tmp, config_path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def config_schema_json() -> dict[str, Any]:
    """JSON Schema of AppConfig for frontend form rendering."""
    return AppConfig.model_json_schema()
