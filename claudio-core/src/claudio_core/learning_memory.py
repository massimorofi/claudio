"""Repo-scoped persistent project memory for actioned learnings.

When the planner actions a learning (e.g. "run pytest with
``PYTHONPATH=benchmark``") against a repository whose work is finished
(status ``done``), that knowledge belongs to the *repository*, not to the
ephemeral run that discovered it. This module stores such learnings in a
durable SQLite table keyed by a normalized repository identity, so they are
still retrievable in later sessions and in a different process.

Design rules, mirroring :mod:`claudio_core.memory`:

* Every read and every write is partitioned by ``repo_key``. Two repositories
  are fully isolated; there is no query that can cross them.
* The store only accepts learnings actioned against a ``done`` repository.
  An in-flight or failed repo must not pollute project memory with knowledge
  that was never validated on finished work — but a rejected action is never
  silent: it terminates as ``failed`` carrying a concrete reason.
* Every execution of the application path terminates as one of exactly two
  states: ``applied`` (the learning reached project memory) or ``failed``
  (nothing was written and ``reason`` explains why). There is no third,
  silent outcome.
* Persistence is the database file itself: reopening a :class:`Database` on
  the same path in a later session sees the same rows.

The table is owned by this module (``ensure_schema`` is idempotent and runs
before every operation) so the store works against any connected
:class:`~claudio_core.db.Database` without a global migration.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids the LLM import chain
    from .learning import Learning

logger = logging.getLogger(__name__)

#: The only repository status whose actioned learnings reach project memory.
REPO_STATUS_DONE = "done"

#: Terminal state: the learning was written into project memory.
ACTION_APPLIED = "applied"

#: Terminal state: nothing was written and ``reason`` explains why.
ACTION_FAILED = "failed"


@dataclass(frozen=True)
class LearningActionOutcome:
    """Terminal outcome of one learning-action execution.

    Exactly one of the two states is ever produced: :data:`ACTION_APPLIED`
    (with the stored ``entry``) or :data:`ACTION_FAILED` (with a concrete,
    non-empty ``reason``). A failed action can never be silent: constructing
    one without a reason is an error, so no code path can terminate as an
    unexplained no-op.
    """

    status: str
    reason: str = ""
    entry: dict[str, Any] | None = None

    def __post_init__(self) -> None:
        if self.status not in (ACTION_APPLIED, ACTION_FAILED):
            raise ValueError(
                "learning action status must be "
                f"{ACTION_APPLIED!r} or {ACTION_FAILED!r}, got {self.status!r}"
            )
        if self.status == ACTION_FAILED and not (self.reason or "").strip():
            raise ValueError(
                "a failed learning action must carry a non-empty reason"
            )

    @property
    def applied(self) -> bool:
        return self.status == ACTION_APPLIED

    def to_dict(self) -> dict[str, Any]:
        return {"status": self.status, "reason": self.reason, "entry": self.entry}

#: Default category for entries saved without an explicit one.
DEFAULT_LEARNING_CATEGORY = "learning"

TABLE_LEARNING_MEMORY = "claudio_learning_memory"

#: Header of the block rendered into the planner context. Kept distinct from
#: the personal-memory and memory-file blocks so the model can tell where
#: validated repository experience starts.
LEARNING_MEMORY_HEADER = "# Project memory (learned for this repository)"

SCHEMA = f"""
CREATE TABLE IF NOT EXISTS {TABLE_LEARNING_MEMORY} (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    repo_key TEXT NOT NULL,
    category TEXT NOT NULL DEFAULT '{DEFAULT_LEARNING_CATEGORY}',
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    actioned_at TEXT NOT NULL,
    session_id TEXT,
    run_id TEXT,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE INDEX IF NOT EXISTS idx_learning_memory_repo_active
    ON {TABLE_LEARNING_MEMORY} (repo_key, active);
"""

_SCHEME_RE = re.compile(r"^(?:https?|git|ssh|file)://", re.IGNORECASE)
_SCP_STYLE_RE = re.compile(r"^[^/@\s]+@[^:/\s]+:")


def normalize_repo_key(identity: str) -> str:
    """Canonical repository scope key from any common identity spelling.

    ``owner/repo``, ``https://host/owner/repo(.git)`` and
    ``git@host:owner/repo(.git)`` all reduce to the same lowercase
    ``owner/repo`` key, so one repository always lands in one scope no matter
    how the planner spelled it. A local checkout path is kept as-is (just
    normalized) because it has no host to strip. Raises ``ValueError`` for an
    empty or unusable identity.
    """
    text = (identity or "").strip()
    if not text:
        raise ValueError("repository identity is required and must be non-empty")
    text = _SCHEME_RE.sub("", text)
    # git@host:owner/repo -> git@host/owner/repo, so the host is one segment.
    text = _SCP_STYLE_RE.sub(lambda m: m.group(0)[:-1] + "/", text)
    if text.endswith(".git"):
        text = text[: -len(".git")]
    text = re.sub(r"/{2,}", "/", text).strip("/").lower()
    parts = text.split("/")
    # Drop a leading host segment (github.com, git@host, user@host:port...).
    if len(parts) > 1 and ("@" in parts[0] or "." in parts[0].split(":")[0]):
        parts = parts[1:]
    key = "/".join(parts)
    if not key:
        raise ValueError(f"repository identity {identity!r} normalizes to nothing")
    return key


def _learning_fields(learning: "Learning | dict[str, Any] | str") -> dict[str, str]:
    """Coerce a Learning dataclass, a mapping or a plain string to fields."""
    if isinstance(learning, str):
        text = learning.strip()
        if not text:
            raise ValueError("learning text is required and must be non-empty")
        first = text.splitlines()[0].strip()
        return {
            "category": DEFAULT_LEARNING_CATEGORY,
            "title": (first[:120] or text[:120]),
            "content": text,
        }
    if hasattr(learning, "to_dict"):
        data = learning.to_dict()
    elif isinstance(learning, dict):
        data = dict(learning)
    else:
        raise TypeError(
            "learning must be a Learning, a dict or a non-empty string, "
            f"got {type(learning).__name__}"
        )
    title = str(data.get("title", "")).strip()
    if not title:
        raise ValueError("learning title is required and must be non-empty")
    parts = [
        str(data.get(k, "") or "").strip()
        for k in ("error_description", "root_cause", "fix_applied")
    ]
    content = str(data.get("content", "") or "").strip() or "\n".join(
        p for p in parts if p
    ) or title
    category = str(data.get("category", "") or "").strip() or DEFAULT_LEARNING_CATEGORY
    return {"category": category, "title": title, "content": content}


async def ensure_schema(db: Any) -> None:
    """Create the repo-scoped learning-memory table if it does not exist."""
    await db.conn.executescript(SCHEMA)
    await db.conn.commit()


async def save_actioned_learning(
    db: Any,
    *,
    repo: str,
    learning: "Learning | dict[str, Any] | str",
    repo_status: str = REPO_STATUS_DONE,
    session_id: str | None = None,
    run_id: str | None = None,
) -> LearningActionOutcome:
    """Persist a learning actioned against ``repo`` into project memory.

    Every execution terminates as exactly one of two states, never silently:

    * :data:`ACTION_APPLIED` — the learning was written; ``entry`` carries
      the stored row, keyed by the normalized repository identity and
      surviving across sessions in the database file.
    * :data:`ACTION_FAILED` — nothing was written and ``reason`` is a
      concrete, non-empty explanation (repository not ``done``, unusable
      repository identity, invalid learning payload, or a store write
      error). There is no third, unexplained outcome.
    """
    status_norm = (repo_status or "").strip().lower()
    if status_norm != REPO_STATUS_DONE:
        reason = (
            f"learning not actioned: repository {repo!r} has status "
            f"{repo_status!r}; only repositories with status "
            f"{REPO_STATUS_DONE!r} accept actioned learnings"
        )
        logger.info("learning action failed: %s", reason)
        return LearningActionOutcome(status=ACTION_FAILED, reason=reason)
    try:
        repo_key = normalize_repo_key(repo)
    except ValueError as exc:
        reason = f"learning not actioned: repository identity is unusable: {exc}"
        logger.info("learning action failed: %s", reason)
        return LearningActionOutcome(status=ACTION_FAILED, reason=reason)
    try:
        fields = _learning_fields(learning)
    except (ValueError, TypeError) as exc:
        reason = f"learning not actioned: invalid learning payload: {exc}"
        logger.info("learning action failed: %s", reason)
        return LearningActionOutcome(status=ACTION_FAILED, reason=reason)
    try:
        await ensure_schema(db)
        cur = await db.conn.execute(
            f"INSERT INTO {TABLE_LEARNING_MEMORY} "
            "(repo_key, category, title, content, actioned_at, session_id, run_id, active) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 1)",
            (
                repo_key,
                fields["category"],
                fields["title"],
                fields["content"],
                datetime.now(timezone.utc).isoformat(),
                session_id,
                run_id,
            ),
        )
        await db.conn.commit()
        entry_id = int(cur.lastrowid or 0)
        async with db.conn.execute(
            f"SELECT * FROM {TABLE_LEARNING_MEMORY} WHERE id = ?", (entry_id,)
        ) as cur:
            row = await cur.fetchone()
    except Exception as exc:  # noqa: BLE001 - the failure must be reported, not silent
        reason = f"learning not actioned: store write failed: {exc}"
        logger.warning("learning action failed: %s", reason)
        return LearningActionOutcome(status=ACTION_FAILED, reason=reason)
    if row is None:
        reason = (
            "learning not actioned: the insert reported success but no stored "
            f"row was found for repository {repo_key!r}"
        )
        logger.warning("learning action failed: %s", reason)
        return LearningActionOutcome(status=ACTION_FAILED, reason=reason)
    return LearningActionOutcome(status=ACTION_APPLIED, entry=dict(row))


async def list_actioned_learnings(
    db: Any,
    *,
    repo: str,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Active learnings for one repository scope, oldest first.

    The query is always filtered by the normalized ``repo_key``: entries
    saved under a different repository are never returned.
    """
    repo_key = normalize_repo_key(repo)
    await ensure_schema(db)
    sql = (
        f"SELECT * FROM {TABLE_LEARNING_MEMORY} "
        "WHERE repo_key = ? AND active = 1 "
        "ORDER BY id ASC"
    )
    params: list[Any] = [repo_key]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    async with db.conn.execute(sql, tuple(params)) as cur:
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


def render_learning_memory_block(entries: "list[dict[str, Any]]") -> str:
    """Render a repository's learnings into a planner-context block.

    Returns ``""`` when there is nothing to say: a repository that has never
    earned a learning pays no tokens for the section. Each line carries the
    category and the validated content, so a known working invocation (e.g.
    ``PYTHONPATH=benchmark``) is stated plainly for reuse.
    """
    if not entries:
        return ""
    lines = [
        LEARNING_MEMORY_HEADER,
        "Validated lessons from previous sessions on this repository. "
        "Reuse them instead of rediscovering:",
    ]
    for entry in entries:
        title = str(entry.get("title", "")).strip()
        content = str(entry.get("content", "")).strip()
        category = str(entry.get("category", "") or "").strip()
        prefix = f"- [{category}] " if category else "- "
        if content and content != title:
            lines.append(f"{prefix}{title}: {content}")
        else:
            lines.append(f"{prefix}{title or content}")
    return "\n".join(lines)


async def load_project_memory_block(
    db: Any,
    *,
    repo: str,
    limit: int | None = None,
) -> str:
    """Load one repository's project memory, rendered for the planner context.

    This is the session-bootstrap read: given the repository a session is
    bound to, it returns the block of learnings that repository earned in
    earlier sessions (``""`` when it has none). The scope rule of
    :func:`list_actioned_learnings` carries over — entries saved under a
    different repository are never rendered here.
    """
    entries = await list_actioned_learnings(db, repo=repo, limit=limit)
    return render_learning_memory_block(entries)
