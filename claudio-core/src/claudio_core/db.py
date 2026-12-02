"""SQLite persistence for Claudio's own state (sessions metadata, config history,
approvals, run records). The OpenAI Agents SDK's SQLiteSession manages its own
tables in the same file; ours are namespaced under ``claudio_``.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiosqlite

from .session_index import FTS_TABLE as SESSION_MESSAGES_FTS_TABLE

SCHEMA = """
CREATE TABLE IF NOT EXISTS claudio_sessions (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    message_count INTEGER NOT NULL DEFAULT 0,
    total_cost_usd REAL NOT NULL DEFAULT 0,
    total_input_tokens INTEGER NOT NULL DEFAULT 0,
    total_output_tokens INTEGER NOT NULL DEFAULT 0,
    last_context_tokens INTEGER NOT NULL DEFAULT 0,
    compaction_disabled INTEGER NOT NULL DEFAULT 0,
    turns_since_todo INTEGER NOT NULL DEFAULT 0,
    todos TEXT NOT NULL DEFAULT '[]',
    learning_captured_entries INTEGER NOT NULL DEFAULT 0,
    workspace_dir TEXT NOT NULL DEFAULT '',
    workspace_origin TEXT NOT NULL DEFAULT 'default',
    -- Frozen personal-memory snapshot taken at session creation. It is written
    -- once and never rewritten by later memory mutations, so an already-running
    -- session keeps the facts it started with while only newly created sessions
    -- see edits. Kept separate from project instruction files (instructions.py)
    -- so personal facts stay distinguishable in the composed prompt.
    memory_snapshot TEXT NOT NULL DEFAULT ''
);

-- Workspace registry: the set of folders the user has made available to
-- Claudio. ``workspace_dir`` on a session is the mechanical value; this table
-- is the picker's source of truth (a SELECT DISTINCT over sessions only shows
-- the past and can never add a never-used folder). ``id`` is a stable uuid so a
-- rename could later be tracked without breaking references.
CREATE TABLE IF NOT EXISTS claudio_workspaces (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    label TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    last_used_at TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS claudio_config_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    saved_at TEXT NOT NULL,
    changed_keys TEXT NOT NULL DEFAULT '[]',
    config_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS claudio_approvals (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    call_id TEXT NOT NULL,
    arguments TEXT NOT NULL DEFAULT '{}',
    reason TEXT NOT NULL DEFAULT '',
    state TEXT NOT NULL DEFAULT 'pending',
    requested_at TEXT NOT NULL,
    resolved_at TEXT,
    decision TEXT,
    decision_reason TEXT
);

CREATE TABLE IF NOT EXISTS claudio_runs (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    state TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    turns_used INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    final_output TEXT,
    error_code TEXT,
    error_message TEXT,
    resume_state_json TEXT
);

CREATE INDEX IF NOT EXISTS idx_runs_session ON claudio_runs (session_id);
CREATE INDEX IF NOT EXISTS idx_approvals_state ON claudio_approvals (state);

-- Unified LLM-call ledger (issue #58, Increment 0). One row per *logical*
-- model call: primary turn, retry (attempt > 1), router, compaction,
-- delegate, learning, wrap-up, daemon, probe. Failed attempts are recorded
-- too -- an optimization that hides work in unreported retries or failures
-- must not be able to hide it here. ``measured`` distinguishes provider-
-- reported usage from calls where the provider sent no usage object.
CREATE TABLE IF NOT EXISTS claudio_llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    purpose TEXT NOT NULL DEFAULT 'primary',
    model TEXT NOT NULL DEFAULT '',
    model_role TEXT NOT NULL DEFAULT '',
    profile_name TEXT NOT NULL DEFAULT '',
    reasoning_effort TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL DEFAULT 0,
    finished_at REAL NOT NULL DEFAULT 0,
    duration_ms REAL NOT NULL DEFAULT 0,
    outcome TEXT NOT NULL DEFAULT 'ok',
    error_code TEXT NOT NULL DEFAULT '',
    attempt INTEGER NOT NULL DEFAULT 1,
    input_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    cached_input_tokens INTEGER NOT NULL DEFAULT 0,
    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    measured INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_llm_calls_run ON claudio_llm_calls (run_id);
CREATE INDEX IF NOT EXISTS idx_llm_calls_purpose ON claudio_llm_calls (purpose);

-- Tool-execution telemetry (issue #58, Increment 0): duration, outcome and
-- the estimated token weight of each tool payload, plus the concurrency
-- group it ran in (empty until bounded parallel execution lands).
CREATE TABLE IF NOT EXISTS claudio_tool_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL DEFAULT '',
    session_id TEXT NOT NULL DEFAULT '',
    call_id TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    started_at REAL NOT NULL DEFAULT 0,
    finished_at REAL NOT NULL DEFAULT 0,
    duration_ms REAL NOT NULL DEFAULT 0,
    is_error INTEGER NOT NULL DEFAULT 0,
    result_chars INTEGER NOT NULL DEFAULT 0,
    est_result_tokens INTEGER NOT NULL DEFAULT 0,
    concurrency_group TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_tool_calls_run ON claudio_tool_calls (run_id);

CREATE TABLE IF NOT EXISTS claudio_health_checks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    verdict TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    details_json TEXT NOT NULL DEFAULT '[]',
    duration_ms INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'scheduled'
);

CREATE INDEX IF NOT EXISTS idx_health_created ON claudio_health_checks (created_at DESC);

CREATE TABLE IF NOT EXISTS claudio_issues (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'health',
    severity TEXT NOT NULL,
    title TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    resolved_at TEXT,
    resolution TEXT
);

CREATE INDEX IF NOT EXISTS idx_issues_status ON claudio_issues (status);

CREATE TABLE IF NOT EXISTS claudio_suggestions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issue_id INTEGER,
    created_at TEXT NOT NULL,
    command TEXT NOT NULL,
    explanation TEXT NOT NULL DEFAULT '',
    risk TEXT NOT NULL DEFAULT 'low',
    reversible INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'pending',
    executed_at TEXT,
    exit_code INTEGER,
    output TEXT
);

CREATE INDEX IF NOT EXISTS idx_suggestions_issue ON claudio_suggestions (issue_id);

CREATE TABLE IF NOT EXISTS claudio_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'operator',
    action TEXT NOT NULL,
    command TEXT,
    exit_code INTEGER,
    detail TEXT
);

CREATE TABLE IF NOT EXISTS claudio_tasks (
    key TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    type TEXT NOT NULL DEFAULT 'prompt',
    prompt TEXT NOT NULL DEFAULT '',
    script TEXT,
    schedule TEXT NOT NULL,
    approval_mode TEXT NOT NULL DEFAULT 'off',
    report_only INTEGER NOT NULL DEFAULT 1,
    notify_on TEXT NOT NULL DEFAULT '["warning","critical","failure"]',
    enabled INTEGER NOT NULL DEFAULT 1,
    last_run_at TEXT,
    next_run_at TEXT,
    last_verdict TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS claudio_task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_key TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    verdict TEXT,
    summary TEXT,
    output TEXT,
    exit_code INTEGER,
    trigger TEXT NOT NULL DEFAULT 'scheduled'
);

CREATE INDEX IF NOT EXISTS idx_task_runs_task ON claudio_task_runs (task_key, id DESC);

-- ---- Self-improvement: episodic memory + skill distillation ----

-- Episodic memory: one row per extracted learning.
CREATE TABLE IF NOT EXISTS claudio_learnings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    session_id TEXT,
    run_id TEXT,
    category TEXT NOT NULL,
    title TEXT NOT NULL,
    error_description TEXT,
    root_cause TEXT,
    fix_applied TEXT,
    validated INTEGER NOT NULL DEFAULT 0,
    critical INTEGER NOT NULL DEFAULT 0,
    recurrence_count INTEGER NOT NULL DEFAULT 1,
    status TEXT NOT NULL DEFAULT 'raw',
    promoted_skill TEXT,
    raw_excerpt TEXT
);

CREATE INDEX IF NOT EXISTS idx_learnings_status ON claudio_learnings (status);
CREATE INDEX IF NOT EXISTS idx_learnings_category ON claudio_learnings (category);

-- Full-text search over past errors (external-content FTS5 table).
CREATE VIRTUAL TABLE IF NOT EXISTS claudio_learnings_fts
    USING fts5(title, error_description, root_cause, fix_applied,
               content=claudio_learnings, content_rowid=id);

-- Keep the FTS index in sync with the content table.
CREATE TRIGGER IF NOT EXISTS claudio_learnings_fts_ai AFTER INSERT ON claudio_learnings BEGIN
    INSERT INTO claudio_learnings_fts(rowid, title, error_description, root_cause, fix_applied)
    VALUES (new.id, new.title, new.error_description, new.root_cause, new.fix_applied);
END;

CREATE TRIGGER IF NOT EXISTS claudio_learnings_fts_ad AFTER DELETE ON claudio_learnings BEGIN
    INSERT INTO claudio_learnings_fts(claudio_learnings_fts, rowid, title, error_description, root_cause, fix_applied)
    VALUES ('delete', old.id, old.title, old.error_description, old.root_cause, old.fix_applied);
END;

CREATE TRIGGER IF NOT EXISTS claudio_learnings_fts_au AFTER UPDATE ON claudio_learnings BEGIN
    INSERT INTO claudio_learnings_fts(claudio_learnings_fts, rowid, title, error_description, root_cause, fix_applied)
    VALUES ('delete', old.id, old.title, old.error_description, old.root_cause, old.fix_applied);
    INSERT INTO claudio_learnings_fts(rowid, title, error_description, root_cause, fix_applied)
    VALUES (new.id, new.title, new.error_description, new.root_cause, new.fix_applied);
END;

-- Procedural drafts awaiting operator approval before they reach skills/.
CREATE TABLE IF NOT EXISTS claudio_skill_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    skill_name TEXT NOT NULL,
    description TEXT NOT NULL,
    body TEXT NOT NULL,
    source_learning_ids TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    reviewed_at TEXT,
    review_note TEXT
);

CREATE INDEX IF NOT EXISTS idx_skill_drafts_status ON claudio_skill_drafts (status);

-- One row per consolidation pass (audit + "what changed when").
CREATE TABLE IF NOT EXISTS claudio_consolidations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    learnings_reviewed INTEGER NOT NULL DEFAULT 0,
    drafts_created INTEGER NOT NULL DEFAULT 0,
    summary TEXT,
    report TEXT
);

-- ========================================================== personal memory --
-- Profile-scoped personal facts. These are deliberately NOT the project
-- instruction files (see instructions.py): a fact about the person is a
-- separate source of truth from a project's CLAUDE.md. Every read and write is
-- partitioned by profile_key, so two profiles can never see each other's rows.
CREATE TABLE IF NOT EXISTS claudio_memory_entries (
    id TEXT PRIMARY KEY,
    profile_key TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT 'general',
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    expires_at TEXT,
    source_session_id TEXT,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_memory_entries_profile_active
    ON claudio_memory_entries (profile_key, active);
CREATE INDEX IF NOT EXISTS idx_memory_entries_profile_category
    ON claudio_memory_entries (profile_key, category);

-- Append-only journal: rows are never updated or deleted here. A removal is
-- recorded as op='remove' and mirrored as active=0 on the entry; the entry row
-- itself is never hard-deleted either.
CREATE TABLE IF NOT EXISTS claudio_memory_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entry_id TEXT NOT NULL,
    op TEXT NOT NULL CHECK (op IN ('add', 'patch', 'remove')),
    actor TEXT NOT NULL,
    source TEXT NOT NULL,
    changed_at TEXT NOT NULL,
    before_content TEXT,
    after_content TEXT
);

CREATE INDEX IF NOT EXISTS idx_memory_audit_entry
    ON claudio_memory_audit (entry_id);
CREATE INDEX IF NOT EXISTS idx_memory_audit_changed_at
    ON claudio_memory_audit (changed_at);

-- Derived full-text index over human-visible session messages (user turns and
-- assistant final replies only). This is a projection of the JSONL transcripts,
-- not a mirror of a content table, so it carries its own key columns and keeps
-- them UNINDEXED: a row is addressed by (session_id, message_id) and joins to
-- claudio_sessions for title, created_at and workspace. Rebuilt and reconciled
-- by claudio_core.session_index; the JSONL transcript stays the source of truth.
CREATE VIRTUAL TABLE IF NOT EXISTS claudio_session_messages_fts
    USING fts5(session_id UNINDEXED, message_id UNINDEXED, run_id UNINDEXED,
               role UNINDEXED, created_at UNINDEXED, body,
               tokenize = 'porter unicode61');
"""


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    """Thin async wrapper over aiosqlite with Claudio's schema."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._conn: aiosqlite.Connection | None = None

    async def connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.executescript(SCHEMA)
        await self._migrate()
        await self._conn.commit()

    async def _migrate(self) -> None:
        """Add columns introduced after the initial schema, if missing."""
        async with self.conn.execute("PRAGMA table_info(claudio_runs)") as cur:
            cols = {row["name"] for row in await cur.fetchall()}
        if "resume_state_json" not in cols:
            await self.conn.execute(
                "ALTER TABLE claudio_runs ADD COLUMN resume_state_json TEXT"
            )
            await self.conn.commit()
        # Issue #58 Increment 0: per-run accounting aggregates. Cached and
        # reasoning tokens come from provider usage (never estimated); the
        # lifecycle counters make retries/replans/continuations/compactions
        # durable instead of loop-local.
        _run_counters = {
            "cached_input_tokens": "INTEGER NOT NULL DEFAULT 0",
            "reasoning_tokens": "INTEGER NOT NULL DEFAULT 0",
            "model_calls": "INTEGER NOT NULL DEFAULT 0",
            "retries": "INTEGER NOT NULL DEFAULT 0",
            "replans": "INTEGER NOT NULL DEFAULT 0",
            "auto_continues": "INTEGER NOT NULL DEFAULT 0",
            "tier1_compactions": "INTEGER NOT NULL DEFAULT 0",
            "tier2_compactions": "INTEGER NOT NULL DEFAULT 0",
            "tool_calls": "INTEGER NOT NULL DEFAULT 0",
            "cache_hit_ratio": "REAL NOT NULL DEFAULT 0",
        }
        for _col, _decl in _run_counters.items():
            if _col not in cols:
                await self.conn.execute(
                    f"ALTER TABLE claudio_runs ADD COLUMN {_col} {_decl}"
                )
                await self.conn.commit()
        async with self.conn.execute("PRAGMA table_info(claudio_sessions)") as cur:
            scols = {row["name"] for row in await cur.fetchall()}
        if "last_context_tokens" not in scols:
            await self.conn.execute(
                "ALTER TABLE claudio_sessions ADD COLUMN last_context_tokens INTEGER NOT NULL DEFAULT 0"
            )
            await self.conn.commit()
        if "todos" not in scols:
            await self.conn.execute(
                "ALTER TABLE claudio_sessions ADD COLUMN todos TEXT NOT NULL DEFAULT '[]'"
            )
            await self.conn.commit()
        # Self-improvement capture watermark: how many transcript entries have
        # already been handed to the learning extractor. Each run captures only
        # the entries appended since this number, so a fixed incident is not
        # re-read (and its recurrence not re-inflated) on every later run.
        if "learning_captured_entries" not in scols:
            await self.conn.execute(
                "ALTER TABLE claudio_sessions ADD COLUMN learning_captured_entries INTEGER NOT NULL DEFAULT 0"
            )
            await self.conn.commit()
        # Per-session workspace: the workspace is a property of a session, fixed
        # at creation, not a global mutable setting. ``workspace_origin`` records
        # provenance ('default' | 'vscode' | 'webui') so the UI can show where a
        # session came from and flag an assumed (backfilled) workspace.
        if "workspace_dir" not in scols:
            await self.conn.execute(
                "ALTER TABLE claudio_sessions ADD COLUMN workspace_dir TEXT NOT NULL DEFAULT ''"
            )
            await self.conn.commit()
        if "workspace_origin" not in scols:
            await self.conn.execute(
                "ALTER TABLE claudio_sessions ADD COLUMN workspace_origin TEXT NOT NULL DEFAULT 'default'"
            )
            await self.conn.commit()
        # Frozen personal-memory snapshot captured when the session was created.
        # Existing sessions get the empty string, i.e. "no personal facts were
        # injected", which is exactly their historical behaviour.
        if "memory_snapshot" not in scols:
            await self.conn.execute(
                "ALTER TABLE claudio_sessions ADD COLUMN memory_snapshot TEXT NOT NULL DEFAULT ''"
            )
            await self.conn.commit()
        # Task types: 'prompt' (agent playbook) vs 'script' (direct shell).
        # Existing rows default to 'prompt' with no script, preserving behavior.
        async with self.conn.execute("PRAGMA table_info(claudio_tasks)") as cur:
            tcols = {row["name"] for row in await cur.fetchall()}
        if "type" not in tcols:
            await self.conn.execute(
                "ALTER TABLE claudio_tasks ADD COLUMN type TEXT NOT NULL DEFAULT 'prompt'"
            )
            await self.conn.commit()
        if "script" not in tcols:
            await self.conn.execute("ALTER TABLE claudio_tasks ADD COLUMN script TEXT")
            await self.conn.commit()
        # Make suggestions.issue_id nullable: maintenance suggestions are not tied
        # to a detected issue. SQLite can't drop NOT NULL in place, so rebuild the
        # table only if the column is still NOT NULL (idempotent on fresh DBs).
        async with self.conn.execute("PRAGMA table_info(claudio_suggestions)") as cur:
            sugg = {row["name"]: row for row in await cur.fetchall()}
        issue_col = sugg.get("issue_id")
        if issue_col is not None and issue_col["notnull"] == 1:
            await self.conn.executescript(
                """
                CREATE TABLE claudio_suggestions_new (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    issue_id INTEGER,
                    created_at TEXT NOT NULL,
                    command TEXT NOT NULL,
                    explanation TEXT NOT NULL DEFAULT '',
                    risk TEXT NOT NULL DEFAULT 'low',
                    reversible INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'pending',
                    executed_at TEXT,
                    exit_code INTEGER,
                    output TEXT
                );
                INSERT INTO claudio_suggestions_new
                    (id, issue_id, created_at, command, explanation, risk,
                     reversible, status, executed_at, exit_code, output)
                    SELECT id, issue_id, created_at, command, explanation, risk,
                           reversible, status, executed_at, exit_code, output
                    FROM claudio_suggestions;
                DROP TABLE claudio_suggestions;
                ALTER TABLE claudio_suggestions_new RENAME TO claudio_suggestions;
                CREATE INDEX IF NOT EXISTS idx_suggestions_issue
                    ON claudio_suggestions (issue_id);
                """
            )
            await self.conn.commit()

    async def close(self) -> None:
        if self._conn:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("Database not connected")
        return self._conn

    # ---- sessions -------------------------------------------------------

    async def create_session(
        self,
        session_id: str,
        title: str = "",
        *,
        workspace_dir: str | None = None,
        workspace_origin: str = "default",
        memory_snapshot: str = "",
    ) -> dict[str, Any]:
        # ``workspace_dir`` is optional so every existing caller keeps working
        # unchanged; when omitted the session stores the empty string and is
        # treated as having no bound workspace until one is set.
        #
        # ``memory_snapshot`` is the frozen personal-memory block taken at
        # creation time. It is written once here and never updated by later
        # memory mutations, so an in-flight session's prompt cannot change
        # underneath it.
        now = utcnow()
        await self.conn.execute(
            "INSERT INTO claudio_sessions "
            "(id, title, created_at, updated_at, workspace_dir, workspace_origin, "
            " memory_snapshot) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                session_id,
                title,
                now,
                now,
                workspace_dir or "",
                workspace_origin,
                memory_snapshot or "",
            ),
        )
        await self.conn.commit()
        return await self.get_session(session_id)  # type: ignore[return-value]

    async def get_session(self, session_id: str) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM claudio_sessions WHERE id = ?", (session_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def list_sessions(self) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM claudio_sessions ORDER BY updated_at DESC"
        ) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def update_session(self, session_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = utcnow()
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self.conn.execute(
            f"UPDATE claudio_sessions SET {cols} WHERE id = ?",
            (*fields.values(), session_id),
        )
        await self.conn.commit()

    async def delete_session(self, session_id: str) -> None:
        await self.conn.execute("DELETE FROM claudio_sessions WHERE id = ?", (session_id,))
        # The derived index must not outlive the session it indexes; the JSONL
        # transcript is removed alongside this call.
        await self.conn.execute(
            f"DELETE FROM {SESSION_MESSAGES_FTS_TABLE} WHERE session_id = ?", (session_id,)
        )
        await self.conn.commit()

    async def clear_all_sessions(self) -> None:
        await self.conn.execute("DELETE FROM claudio_sessions")
        await self.conn.execute(f"DELETE FROM {SESSION_MESSAGES_FTS_TABLE}")
        await self.conn.commit()

    async def list_compaction_disabled_session_ids(self) -> list[str]:
        """Session ids whose compaction circuit breaker is tripped."""
        async with self.conn.execute(
            "SELECT id FROM claudio_sessions WHERE compaction_disabled = 1"
        ) as cur:
            rows = await cur.fetchall()
            return [r["id"] for r in rows]

    async def get_session_workspace(self, session_id: str) -> str | None:
        """Return the workspace path stored on a session, or None if unset."""
        async with self.conn.execute(
            "SELECT workspace_dir FROM claudio_sessions WHERE id = ?", (session_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return None
        return row["workspace_dir"] or None

    # ---- workspace registry --------------------------------------------

    async def register_workspace(self, path: str, label: str = "") -> dict[str, Any]:
        """Register a workspace folder, idempotent on path.

        If ``path`` is already registered the existing record is returned and
        its ``last_used_at`` refreshed; no duplicate row is created. Otherwise
        a new record with a fresh uuid is inserted and returned.
        """
        now = utcnow()
        async with self.conn.execute(
            "SELECT * FROM claudio_workspaces WHERE path = ?", (path,)
        ) as cur:
            existing = await cur.fetchone()
        if existing:
            await self.conn.execute(
                "UPDATE claudio_workspaces SET last_used_at = ? WHERE id = ?",
                (now, existing["id"]),
            )
            await self.conn.commit()
            return dict(existing)
        ws_id = str(uuid.uuid4())
        await self.conn.execute(
            "INSERT INTO claudio_workspaces "
            "(id, path, label, created_at, last_used_at) VALUES (?, ?, ?, ?, ?)",
            (ws_id, path, label, now, now),
        )
        await self.conn.commit()
        return await self.get_workspace(ws_id)  # type: ignore[return-value]

    async def get_workspace(self, workspace_id: str) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM claudio_workspaces WHERE id = ?", (workspace_id,)
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def touch_workspace(self, workspace_id: str) -> None:
        """Refresh a workspace's ``last_used_at`` to now."""
        await self.conn.execute(
            "UPDATE claudio_workspaces SET last_used_at = ? WHERE id = ?",
            (utcnow(), workspace_id),
        )
        await self.conn.commit()

    async def list_workspaces(self) -> list[dict[str, Any]]:
        """All registered workspaces, most-recently-used first."""
        async with self.conn.execute(
            "SELECT * FROM claudio_workspaces ORDER BY last_used_at DESC"
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def delete_workspace(self, workspace_id: str) -> None:
        """Remove a workspace from the registry. Does not touch the disk."""
        await self.conn.execute(
            "DELETE FROM claudio_workspaces WHERE id = ?", (workspace_id,)
        )
        await self.conn.commit()

    # ---- config history -------------------------------------------------

    async def add_config_version(
        self, cfg_dict: dict[str, Any], changed: list[str]
    ) -> int:
        cur = await self.conn.execute(
            "INSERT INTO claudio_config_history (saved_at, changed_keys, config_json) VALUES (?, ?, ?)",
            (utcnow(), json.dumps(changed), json.dumps(cfg_dict)),
        )
        await self.conn.commit()
        new_id = cur.lastrowid
        # Keep only the last 20 versions.
        await self.conn.execute(
            "DELETE FROM claudio_config_history WHERE id < (SELECT MAX(id) - 19 FROM claudio_config_history)"
        )
        await self.conn.commit()
        return int(new_id or 0)

    async def list_config_history(self) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT id, saved_at, changed_keys FROM claudio_config_history ORDER BY id DESC"
        ) as cur:
            rows = await cur.fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["changed_keys"] = json.loads(d.get("changed_keys") or "[]")
                out.append(d)
            return out

    async def get_config_version(self, version_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM claudio_config_history WHERE id = ?", (version_id,)
        ) as cur:
            row = await cur.fetchone()
            if not row:
                return None
        d = dict(row)
        d["config"] = json.loads(d["config_json"])
        d["changed_keys"] = json.loads(d.get("changed_keys") or "[]")
        return d

    # ---- approvals ------------------------------------------------------

    async def create_approval(
        self,
        run_id: str,
        session_id: str,
        tool_name: str,
        call_id: str,
        arguments: Any,
        reason: str = "",
    ) -> str:
        approval_id = str(uuid.uuid4())
        await self.conn.execute(
            """INSERT INTO claudio_approvals
               (id, run_id, session_id, tool_name, call_id, arguments, reason, state, requested_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
            (
                approval_id,
                run_id,
                session_id,
                tool_name,
                call_id,
                json.dumps(arguments),
                reason,
                utcnow(),
            ),
        )
        await self.conn.commit()
        return approval_id

    async def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM claudio_approvals WHERE id = ?", (approval_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def list_pending_approvals(self) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM claudio_approvals WHERE state = 'pending' ORDER BY requested_at ASC"
        ) as cur:
            rows = await cur.fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["arguments"] = json.loads(d.get("arguments") or "{}")
                out.append(d)
            return out

    async def resolve_approval(
        self, approval_id: str, decision: str, reason: str = ""
    ) -> None:
        await self.conn.execute(
            "UPDATE claudio_approvals SET state = 'resolved', decision = ?, decision_reason = ?, resolved_at = ? WHERE id = ?",
            (decision, reason, utcnow(), approval_id),
        )
        await self.conn.commit()

    # ---- runs -----------------------------------------------------------

    async def create_run(self, run_id: str, session_id: str) -> None:
        await self.conn.execute(
            "INSERT INTO claudio_runs (id, session_id, state, started_at) VALUES (?, ?, 'running', ?)",
            (run_id, session_id, utcnow()),
        )
        await self.conn.commit()

    async def update_run(self, run_id: str, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self.conn.execute(
            f"UPDATE claudio_runs SET {cols} WHERE id = ?",
            (*fields.values(), run_id),
        )
        await self.conn.commit()

    async def get_run(self, run_id: str) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM claudio_runs WHERE id = ?", (run_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def list_runs(self, limit: int = 50) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM claudio_runs ORDER BY started_at DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
            return [dict(r) for r in rows]

    async def run_totals(self) -> dict[str, Any]:
        """Cumulative totals across every persisted run.

        Computed from the runs table so the monitoring overview reflects durable
        reality and survives a backend restart, unlike the in-memory counters
        which are scoped to the current process uptime.
        """
        async with self.conn.execute(
            "SELECT "
            "COUNT(*) AS runs_total, "
            "COALESCE(SUM(CASE WHEN state = 'completed' THEN 1 ELSE 0 END), 0) AS runs_completed, "
            "COALESCE(SUM(CASE WHEN state = 'failed' THEN 1 ELSE 0 END), 0) AS runs_failed, "
            "COALESCE(SUM(input_tokens), 0) AS tokens_in, "
            "COALESCE(SUM(output_tokens), 0) AS tokens_out, "
            "COALESCE(SUM(cost_usd), 0) AS cost_usd "
            "FROM claudio_runs"
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else {}

    # ---- LLM-call ledger & tool telemetry (issue #58 Increment 0) --------

    _LLM_CALL_COLUMNS = (
        "run_id", "session_id", "purpose", "model", "model_role",
        "profile_name", "reasoning_effort", "started_at", "finished_at",
        "duration_ms", "outcome", "error_code", "attempt", "input_tokens",
        "output_tokens", "cached_input_tokens", "reasoning_tokens",
        "cost_usd", "measured",
    )

    _LLM_CALL_INT_COLUMNS = frozenset(
        {
            "attempt", "input_tokens", "output_tokens",
            "cached_input_tokens", "reasoning_tokens", "measured",
        }
    )
    _LLM_CALL_FLOAT_COLUMNS = frozenset(
        {"started_at", "finished_at", "duration_ms", "cost_usd"}
    )

    async def add_llm_calls(self, rows: list[dict[str, Any]]) -> None:
        """Insert buffered :class:`LlmCallRecord` dicts in one transaction."""
        if not rows:
            return
        cols = ", ".join(self._LLM_CALL_COLUMNS)
        marks = ", ".join("?" for _ in self._LLM_CALL_COLUMNS)

        def coerce(col: str, r: dict[str, Any]) -> Any:
            val = r.get(col)
            if col in self._LLM_CALL_INT_COLUMNS:
                return int(val or 0)
            if col in self._LLM_CALL_FLOAT_COLUMNS:
                return float(val or 0.0)
            return val if val is not None else ""

        await self.conn.executemany(
            f"INSERT INTO claudio_llm_calls ({cols}) VALUES ({marks})",
            [tuple(coerce(c, r) for c in self._LLM_CALL_COLUMNS) for r in rows],
        )
        await self.conn.commit()

    async def list_llm_calls(self, run_id: str) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM claudio_llm_calls WHERE run_id = ? ORDER BY id",
            (run_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def llm_call_stats(self, run_id: str | None = None) -> dict[str, Any]:
        """Aggregate the ledger (one run, or all runs when ``run_id`` is None).

        Token sums cover *measured* calls only, so unmeasured attempts cannot
        dilute the cache-hit ratio. ``by_purpose`` breaks the call count down
        by purpose for the reconciliation the plan asks for.
        """
        where = "WHERE run_id = ?" if run_id is not None else ""
        params: tuple = (run_id,) if run_id is not None else ()
        async with self.conn.execute(
            f"""SELECT
                  COUNT(*) AS calls,
                  COALESCE(SUM(CASE WHEN outcome != 'ok' THEN 1 ELSE 0 END), 0) AS errors,
                  COALESCE(SUM(CASE WHEN measured = 1 THEN input_tokens ELSE 0 END), 0) AS input_tokens,
                  COALESCE(SUM(CASE WHEN measured = 1 THEN output_tokens ELSE 0 END), 0) AS output_tokens,
                  COALESCE(SUM(CASE WHEN measured = 1 THEN cached_input_tokens ELSE 0 END), 0) AS cached_input_tokens,
                  COALESCE(SUM(CASE WHEN measured = 1 THEN reasoning_tokens ELSE 0 END), 0) AS reasoning_tokens,
                  COALESCE(SUM(cost_usd), 0) AS cost_usd
                FROM claudio_llm_calls {where}""",
            params,
        ) as cur:
            row = dict(await cur.fetchone() or {})
        by_purpose: dict[str, int] = {}
        async with self.conn.execute(
            f"SELECT purpose, COUNT(*) AS n FROM claudio_llm_calls {where} GROUP BY purpose",
            params,
        ) as cur:
            for r in await cur.fetchall():
                by_purpose[r["purpose"]] = r["n"]
        tin = int(row.get("input_tokens") or 0)
        cached = int(row.get("cached_input_tokens") or 0)
        row["by_purpose"] = by_purpose
        row["cache_hit_ratio"] = (
            round(min(1.0, max(0.0, cached / tin)), 4) if tin > 0 else 0.0
        )
        return row

    _TOOL_CALL_COLUMNS = (
        "run_id", "session_id", "call_id", "name", "started_at",
        "finished_at", "duration_ms", "is_error", "result_chars",
        "est_result_tokens", "concurrency_group",
    )

    _TOOL_CALL_BOOL_COLUMNS = frozenset({"is_error"})
    _TOOL_CALL_INT_COLUMNS = frozenset({"result_chars", "est_result_tokens"})
    _TOOL_CALL_FLOAT_COLUMNS = frozenset(
        {"started_at", "finished_at", "duration_ms"}
    )

    async def add_tool_calls(self, rows: list[dict[str, Any]]) -> None:
        if not rows:
            return
        cols = ", ".join(self._TOOL_CALL_COLUMNS)
        marks = ", ".join("?" for _ in self._TOOL_CALL_COLUMNS)

        def coerce(col: str, r: dict[str, Any]) -> Any:
            val = r.get(col)
            if col in self._TOOL_CALL_BOOL_COLUMNS:
                return int(bool(val))
            if col in self._TOOL_CALL_INT_COLUMNS:
                return int(val or 0)
            if col in self._TOOL_CALL_FLOAT_COLUMNS:
                return float(val or 0.0)
            return val if val is not None else ""

        await self.conn.executemany(
            f"INSERT INTO claudio_tool_calls ({cols}) VALUES ({marks})",
            [tuple(coerce(c, r) for c in self._TOOL_CALL_COLUMNS) for r in rows],
        )
        await self.conn.commit()

    async def list_tool_calls(self, run_id: str) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM claudio_tool_calls WHERE run_id = ? ORDER BY id",
            (run_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def fail_interrupted_runs(self) -> int:
        """On boot, mark any run left 'running' by a crash as failed."""
        cur = await self.conn.execute(
            "UPDATE claudio_runs SET state = 'failed', error_code = 'backend_restarted', "
            "error_message = 'Backend restarted while the run was in progress', finished_at = ? "
            "WHERE state = 'running'",
            (utcnow(),),
        )
        await self.conn.commit()
        return cur.rowcount or 0

    # ---- health checks --------------------------------------------------

    async def add_health_check(
        self,
        verdict: str,
        summary: str,
        details: list[dict[str, Any]],
        duration_ms: int = 0,
        source: str = "scheduled",
    ) -> int:
        cur = await self.conn.execute(
            "INSERT INTO claudio_health_checks "
            "(created_at, verdict, summary, details_json, duration_ms, source) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (utcnow(), verdict, summary, json.dumps(details), duration_ms, source),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def get_latest_health_check(self) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM claudio_health_checks ORDER BY id DESC LIMIT 1"
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        d["details"] = json.loads(d.get("details_json") or "[]")
        return d

    async def list_health_checks(self, limit: int = 50) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM claudio_health_checks ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["details"] = json.loads(d.get("details_json") or "[]")
            out.append(d)
        return out

    # ---- issues ---------------------------------------------------------

    async def create_issue(
        self,
        severity: str,
        title: str,
        detail: str = "",
        source: str = "health",
    ) -> int:
        cur = await self.conn.execute(
            "INSERT INTO claudio_issues "
            "(created_at, source, severity, title, detail, status) "
            "VALUES (?, ?, ?, ?, ?, 'open')",
            (utcnow(), source, severity, title, detail),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def get_issue(self, issue_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM claudio_issues WHERE id = ?", (issue_id,)
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def list_issues(self, status: str | None = None) -> list[dict[str, Any]]:
        if status:
            async with self.conn.execute(
                "SELECT * FROM claudio_issues WHERE status = ? ORDER BY id DESC", (status,)
            ) as cur:
                rows = await cur.fetchall()
        else:
            async with self.conn.execute(
                "SELECT * FROM claudio_issues ORDER BY id DESC"
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def update_issue_status(
        self, issue_id: int, status: str, resolution: str | None = None
    ) -> None:
        if status in ("acknowledged", "resolved"):
            await self.conn.execute(
                "UPDATE claudio_issues SET status = ?, resolution = ?, resolved_at = ? "
                "WHERE id = ?",
                (status, resolution, utcnow(), issue_id),
            )
        else:
            await self.conn.execute(
                "UPDATE claudio_issues SET status = ? WHERE id = ?", (status, issue_id)
            )
        await self.conn.commit()

    async def count_open_issues(self) -> int:
        async with self.conn.execute(
            "SELECT COUNT(*) AS n FROM claudio_issues WHERE status = 'open'"
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return 0
        return int(row["n"] or 0)

    async def find_open_issue_by_title(self, title: str) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM claudio_issues WHERE status = 'open' AND title = ? LIMIT 1",
            (title,),
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    # ---- suggestions ----------------------------------------------------

    async def add_suggestion(
        self,
        issue_id: int,
        command: str,
        explanation: str = "",
        risk: str = "low",
        reversible: bool = True,
    ) -> int:
        cur = await self.conn.execute(
            "INSERT INTO claudio_suggestions "
            "(issue_id, created_at, command, explanation, risk, reversible, status) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending')",
            (issue_id, utcnow(), command, explanation, risk, 1 if reversible else 0),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def get_suggestion(self, suggestion_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM claudio_suggestions WHERE id = ?", (suggestion_id,)
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def list_suggestions_for_issue(self, issue_id: int) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM claudio_suggestions WHERE issue_id = ? ORDER BY id DESC",
            (issue_id,),
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def update_suggestion(self, suggestion_id: int, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self.conn.execute(
            f"UPDATE claudio_suggestions SET {cols} WHERE id = ?",
            (*fields.values(), suggestion_id),
        )
        await self.conn.commit()

    # ---- audit ----------------------------------------------------------

    async def add_audit(
        self,
        action: str,
        command: str | None = None,
        exit_code: int | None = None,
        detail: str | None = None,
        actor: str = "operator",
    ) -> int:
        cur = await self.conn.execute(
            "INSERT INTO claudio_audit "
            "(created_at, actor, action, command, exit_code, detail) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (utcnow(), actor, action, command, exit_code, detail),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def list_audit(
        self,
        limit: int = 100,
        action: str | None = None,
        actor: str | None = None,
        since: str | None = None,
        until: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if action:
            clauses.append("action = ?")
            params.append(action)
        if actor:
            clauses.append("actor = ?")
            params.append(actor)
        if since:
            clauses.append("created_at >= ?")
            params.append(since)
        if until:
            clauses.append("created_at <= ?")
            params.append(until)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        async with self.conn.execute(
            f"SELECT * FROM claudio_audit {where} ORDER BY id DESC LIMIT ?",
            (*params, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def delete_audit_older_than(self, cutoff_iso: str) -> int:
        """Delete audit rows created before ``cutoff_iso``. Returns rows removed."""
        cur = await self.conn.execute(
            "DELETE FROM claudio_audit WHERE created_at < ?", (cutoff_iso,)
        )
        await self.conn.commit()
        return cur.rowcount or 0

    # ---- tasks ----------------------------------------------------------

    @staticmethod
    def _task_from_row(row: Any) -> dict[str, Any]:
        d = dict(row)
        d["report_only"] = bool(d.get("report_only"))
        d["enabled"] = bool(d.get("enabled"))
        d["notify_on"] = json.loads(d.get("notify_on") or '["warning","critical","failure"]')
        return d

    async def create_task(
        self,
        key: str,
        name: str,
        prompt: str,
        schedule: str,
        approval_mode: str = "off",
        report_only: bool = True,
        notify_on: list[str] | None = None,
        enabled: bool = True,
        type: str = "prompt",
        script: str | None = None,
    ) -> dict[str, Any]:
        now = utcnow()
        notify = json.dumps(notify_on if notify_on is not None else ["warning", "critical", "failure"])
        await self.conn.execute(
            "INSERT INTO claudio_tasks "
            "(key, name, type, prompt, script, schedule, approval_mode, report_only, "
            "notify_on, enabled, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                key,
                name,
                type,
                prompt,
                script,
                schedule,
                approval_mode,
                1 if report_only else 0,
                notify,
                1 if enabled else 0,
                now,
                now,
            ),
        )
        await self.conn.commit()
        return await self.get_task(key)  # type: ignore[return-value]

    async def get_task(self, key: str) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM claudio_tasks WHERE key = ?", (key,)
        ) as cur:
            row = await cur.fetchone()
        return self._task_from_row(row) if row else None

    async def list_tasks(self) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM claudio_tasks ORDER BY created_at ASC"
        ) as cur:
            rows = await cur.fetchall()
        return [self._task_from_row(r) for r in rows]

    async def list_enabled_tasks(self) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM claudio_tasks WHERE enabled = 1 ORDER BY created_at ASC"
        ) as cur:
            rows = await cur.fetchall()
        return [self._task_from_row(r) for r in rows]

    async def update_task(self, key: str, **fields: Any) -> dict[str, Any] | None:
        if not fields:
            return await self.get_task(key)
        if "report_only" in fields:
            fields["report_only"] = 1 if fields["report_only"] else 0
        if "enabled" in fields:
            fields["enabled"] = 1 if fields["enabled"] else 0
        if "notify_on" in fields and not isinstance(fields["notify_on"], str):
            fields["notify_on"] = json.dumps(fields["notify_on"])
        fields["updated_at"] = utcnow()
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self.conn.execute(
            f"UPDATE claudio_tasks SET {cols} WHERE key = ?",
            (*fields.values(), key),
        )
        await self.conn.commit()
        return await self.get_task(key)

    async def delete_task(self, key: str) -> None:
        await self.conn.execute("DELETE FROM claudio_tasks WHERE key = ?", (key,))
        await self.conn.commit()

    # ---- task runs ------------------------------------------------------

    async def add_task_run(self, task_key: str, trigger: str = "scheduled") -> int:
        cur = await self.conn.execute(
            "INSERT INTO claudio_task_runs (task_key, started_at, trigger) VALUES (?, ?, ?)",
            (task_key, utcnow(), trigger),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def update_task_run(self, run_id: int, **fields: Any) -> None:
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self.conn.execute(
            f"UPDATE claudio_task_runs SET {cols} WHERE id = ?",
            (*fields.values(), run_id),
        )
        await self.conn.commit()

    async def get_task_run(self, run_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM claudio_task_runs WHERE id = ?", (run_id,)
        ) as cur:
            row = await cur.fetchone()
        return dict(row) if row else None

    async def list_task_runs(
        self, task_key: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        if task_key:
            async with self.conn.execute(
                "SELECT * FROM claudio_task_runs WHERE task_key = ? ORDER BY id DESC LIMIT ?",
                (task_key, limit),
            ) as cur:
                rows = await cur.fetchall()
        else:
            async with self.conn.execute(
                "SELECT * FROM claudio_task_runs ORDER BY id DESC LIMIT ?", (limit,)
            ) as cur:
                rows = await cur.fetchall()
        return [dict(r) for r in rows]

    # ---- learnings (episodic memory) -----------------------------------

    @staticmethod
    def _learning_from_row(row: Any) -> dict[str, Any]:
        d = dict(row)
        d["validated"] = bool(d.get("validated"))
        d["critical"] = bool(d.get("critical"))
        return d

    async def add_learning(
        self,
        category: str,
        title: str,
        error_description: str = "",
        root_cause: str = "",
        fix_applied: str = "",
        validated: bool = False,
        critical: bool = False,
        session_id: str | None = None,
        run_id: str | None = None,
        raw_excerpt: str = "",
    ) -> int:
        cur = await self.conn.execute(
            "INSERT INTO claudio_learnings "
            "(created_at, session_id, run_id, category, title, error_description, "
            "root_cause, fix_applied, validated, critical, recurrence_count, "
            "status, raw_excerpt) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'raw', ?)",
            (
                utcnow(),
                session_id,
                run_id,
                category,
                title,
                error_description,
                root_cause,
                fix_applied,
                1 if validated else 0,
                1 if critical else 0,
                raw_excerpt,
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def find_similar_learning(
        self, query: str, status: str | None = None
    ) -> dict[str, Any] | None:
        """FTS search for a learning resembling ``query``.

        Returns the single best match, or None. The query is sanitized into
        quoted tokens joined by OR so FTS5 special characters can't break the
        MATCH expression.
        """
        tokens = re.findall(r"[A-Za-z0-9_]+", query or "")
        if not tokens:
            return None
        # Cap the term count so a long error string doesn't build a huge query.
        terms = list(dict.fromkeys(t.lower() for t in tokens))[:8]
        fts_query = " OR ".join(f'"{t}"' for t in terms)
        sql = (
            "SELECT l.* FROM claudio_learnings_fts f "
            "JOIN claudio_learnings l ON l.id = f.rowid "
            "WHERE claudio_learnings_fts MATCH ?"
        )
        params: list[Any] = [fts_query]
        if status:
            sql += " AND l.status = ?"
            params.append(status)
        sql += " ORDER BY bm25(claudio_learnings_fts) LIMIT 1"
        try:
            async with self.conn.execute(sql, params) as cur:
                row = await cur.fetchone()
        except Exception:  # noqa: BLE001 - FTS query failure is not fatal
            return None
        return self._learning_from_row(row) if row else None

    async def bump_learning_recurrence(self, learning_id: int) -> None:
        await self.conn.execute(
            "UPDATE claudio_learnings SET recurrence_count = recurrence_count + 1 "
            "WHERE id = ?",
            (learning_id,),
        )
        await self.conn.commit()

    async def search_learnings(
        self,
        query: str,
        status: str | None = None,
        category: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Full-text search over learnings, returning ranked matches.

        Same tokenization/sanitization as :meth:`find_similar_learning` but
        returns many rows (best first) instead of one. Used by the read-side
        ``GET /learning?q=`` endpoint.
        """
        tokens = re.findall(r"[A-Za-z0-9_]+", query or "")
        if not tokens:
            return []
        terms = list(dict.fromkeys(t.lower() for t in tokens))[:12]
        fts_query = " OR ".join(f'"{t}"' for t in terms)
        sql = (
            "SELECT l.* FROM claudio_learnings_fts f "
            "JOIN claudio_learnings l ON l.id = f.rowid "
            "WHERE claudio_learnings_fts MATCH ?"
        )
        params: list[Any] = [fts_query]
        if status:
            sql += " AND l.status = ?"
            params.append(status)
        if category:
            sql += " AND l.category = ?"
            params.append(category)
        sql += " ORDER BY bm25(claudio_learnings_fts) LIMIT ?"
        params.append(limit)
        try:
            async with self.conn.execute(sql, params) as cur:
                rows = await cur.fetchall()
        except Exception:  # noqa: BLE001 - FTS failure is not fatal
            return []
        return [self._learning_from_row(r) for r in rows]

    async def list_learnings(
        self,
        status: str | None = None,
        category: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if category:
            clauses.append("category = ?")
            params.append(category)
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        async with self.conn.execute(
            f"SELECT * FROM claudio_learnings {where} ORDER BY id DESC LIMIT ?",
            (*params, limit),
        ) as cur:
            rows = await cur.fetchall()
        return [self._learning_from_row(r) for r in rows]

    async def update_learning_status(
        self, learning_id: int, status: str, promoted_skill: str | None = None
    ) -> None:
        if promoted_skill is not None:
            await self.conn.execute(
                "UPDATE claudio_learnings SET status = ?, promoted_skill = ? WHERE id = ?",
                (status, promoted_skill, learning_id),
            )
        else:
            await self.conn.execute(
                "UPDATE claudio_learnings SET status = ? WHERE id = ?",
                (status, learning_id),
            )
        await self.conn.commit()

    async def count_learnings(self, status: str | None = None) -> int:
        if status:
            async with self.conn.execute(
                "SELECT COUNT(*) AS n FROM claudio_learnings WHERE status = ?", (status,)
            ) as cur:
                row = await cur.fetchone()
        else:
            async with self.conn.execute(
                "SELECT COUNT(*) AS n FROM claudio_learnings"
            ) as cur:
                row = await cur.fetchone()
        return int((row["n"] if row else 0) or 0)

    async def list_learning_categories(self) -> list[dict[str, Any]]:
        """Distinct categories with their learning counts, most common first."""
        async with self.conn.execute(
            "SELECT category, COUNT(*) AS n FROM claudio_learnings "
            "GROUP BY category ORDER BY n DESC"
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def delete_learnings_older_than(self, cutoff_iso: str) -> int:
        cur = await self.conn.execute(
            "DELETE FROM claudio_learnings WHERE created_at < ?", (cutoff_iso,)
        )
        await self.conn.commit()
        return cur.rowcount or 0

    async def delete_oldest_raw_learnings(self, n: int) -> int:
        """Delete the ``n`` oldest ``raw`` learnings (hard store-cap pruning).

        Only raw rows are eligible — processed/promoted history is kept for
        traceability. Returns the number of rows deleted.
        """
        if n <= 0:
            return 0
        cur = await self.conn.execute(
            "DELETE FROM claudio_learnings WHERE id IN ("
            "  SELECT id FROM claudio_learnings WHERE status = 'raw'"
            "  ORDER BY id ASC LIMIT ?"
            ")",
            (n,),
        )
        await self.conn.commit()
        return cur.rowcount or 0

    # ---- skill drafts --------------------------------------------------

    async def add_skill_draft(
        self,
        skill_name: str,
        description: str,
        body: str,
        source_learning_ids: list[int] | None = None,
    ) -> int:
        cur = await self.conn.execute(
            "INSERT INTO claudio_skill_drafts "
            "(created_at, skill_name, description, body, source_learning_ids, status) "
            "VALUES (?, ?, ?, ?, ?, 'pending')",
            (
                utcnow(),
                skill_name,
                description,
                body,
                json.dumps(source_learning_ids or []),
            ),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def get_skill_draft(self, draft_id: int) -> dict[str, Any] | None:
        async with self.conn.execute(
            "SELECT * FROM claudio_skill_drafts WHERE id = ?", (draft_id,)
        ) as cur:
            row = await cur.fetchone()
        if not row:
            return None
        d = dict(row)
        d["source_learning_ids"] = json.loads(d.get("source_learning_ids") or "[]")
        return d

    async def list_skill_drafts(self, status: str | None = None) -> list[dict[str, Any]]:
        if status:
            async with self.conn.execute(
                "SELECT * FROM claudio_skill_drafts WHERE status = ? ORDER BY id DESC",
                (status,),
            ) as cur:
                rows = await cur.fetchall()
        else:
            async with self.conn.execute(
                "SELECT * FROM claudio_skill_drafts ORDER BY id DESC"
            ) as cur:
                rows = await cur.fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["source_learning_ids"] = json.loads(d.get("source_learning_ids") or "[]")
            out.append(d)
        return out

    async def update_skill_draft(self, draft_id: int, **fields: Any) -> None:
        if not fields:
            return
        if "source_learning_ids" in fields and not isinstance(
            fields["source_learning_ids"], str
        ):
            fields["source_learning_ids"] = json.dumps(fields["source_learning_ids"])
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self.conn.execute(
            f"UPDATE claudio_skill_drafts SET {cols} WHERE id = ?",
            (*fields.values(), draft_id),
        )
        await self.conn.commit()

    # ---- consolidations ------------------------------------------------

    async def add_consolidation(
        self,
        learnings_reviewed: int,
        drafts_created: int,
        summary: str = "",
        report: str = "",
    ) -> int:
        cur = await self.conn.execute(
            "INSERT INTO claudio_consolidations "
            "(created_at, learnings_reviewed, drafts_created, summary, report) "
            "VALUES (?, ?, ?, ?, ?)",
            (utcnow(), learnings_reviewed, drafts_created, summary, report),
        )
        await self.conn.commit()
        return int(cur.lastrowid or 0)

    async def list_consolidations(self, limit: int = 20) -> list[dict[str, Any]]:
        async with self.conn.execute(
            "SELECT * FROM claudio_consolidations ORDER BY id DESC LIMIT ?", (limit,)
        ) as cur:
            rows = await cur.fetchall()
        return [dict(r) for r in rows]
