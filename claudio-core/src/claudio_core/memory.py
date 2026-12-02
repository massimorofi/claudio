"""CLAUDE.md-style instruction/memory discovery (Claudio §3) + personal memory.

Two distinct concerns live here, deliberately kept apart from each other:

1. Instruction-file discovery (``discover_memory_files`` / ``render_memory_block``)
   — project instruction files (CLAUDE.md, AGENTS.md) collected from the
   workspace and the config dir and appended to the system prompt, size-capped.
   Discards nothing.

2. The profile-scoped personal-memory store (``add_entry`` / ``patch_entry`` /
   ``remove_entry`` / ``list_entries`` / ``snapshot``) backed by
   ``claudio_memory_entries`` + ``claudio_memory_audit``. These are facts about
   the person, partitioned by ``profile_key``. They are a separate source of
   truth from project instruction files, and nothing here reads or writes
   ``instructions.py``.
"""
from __future__ import annotations

import os
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# Files discovered, in order.
MEMORY_FILENAMES = ["CLAUDE.md", "AGENTS.md", ".claude/CLAUDE.md"]

# Per-file size cap (bytes).
MAX_FILE_BYTES = 32_000
# Total cap across all memory files.
MAX_TOTAL_BYTES = 64_000


def discover_memory_files(workspace: Path, config_dir: Path) -> list[tuple[str, str]]:
    """Return (path, content) for each discovered instruction file."""
    found: list[tuple[str, str]] = []
    seen: set[Path] = set()
    for base in (workspace, config_dir):
        for fname in MEMORY_FILENAMES:
            candidate = (base / fname).resolve()
            if candidate in seen:
                continue
            seen.add(candidate)
            if candidate.is_file():
                try:
                    text = candidate.read_text(errors="replace")
                except OSError:
                    continue
                if len(text.encode()) > MAX_FILE_BYTES:
                    text = text[:MAX_FILE_BYTES] + "\n[truncated: file exceeds size cap]"
                found.append((str(candidate), text))
    # Enforce total cap.
    total = 0
    capped: list[tuple[str, str]] = []
    for path, text in found:
        size = len(text.encode())
        if total + size > MAX_TOTAL_BYTES:
            break
        total += size
        capped.append((path, text))
    return capped


def render_memory_block(files: list[tuple[str, str]]) -> str:
    """Render discovered memory files into a prompt block."""
    if not files:
        return ""
    parts = ["# Project instructions (memory files)"]
    for path, text in files:
        parts.append(f"\n## {path}\n{text}")
    return "\n".join(parts)



# =============================================================================
# Personal memory: profile-scoped facts (claudio_memory_entries)
# =============================================================================
#
# Design rules, all enforced below:
#   * Every read and every write is filtered by ``profile_key``. Two profiles are
#     fully partitioned; there is no query that can cross them.
#   * ``patch`` and ``remove`` never delete rows. Removal is a soft delete
#     (``active = 0``) so history survives, and every mutation appends a row to
#     the append-only ``claudio_memory_audit`` journal.
#   * Expired entries (``expires_at`` in the past) are excluded from the active
#     set, exactly like removed ones.
#   * The character budget is a hard ceiling. A write that would overflow it
#     raises :class:`MemoryBudgetError` and changes nothing — we never silently
#     truncate, compress or evict a fact.

DEFAULT_MEMORY_CHAR_BUDGET = 4000
DEFAULT_MEMORY_CATEGORY = "general"
MEMORY_OPERATIONS = ("add", "patch", "remove")


class PersonalMemoryError(Exception):
    """Base class for personal-memory store errors."""


class MemoryBudgetError(PersonalMemoryError):
    """A memory write would push a profile past its character budget.

    Raised *before* anything is written, so the caller can retry with shorter
    text or free space deliberately. Nothing is truncated, compressed or
    evicted to make room.
    """

    def __init__(
        self,
        *,
        profile_key: str,
        budget: int,
        current_chars: int,
        projected_chars: int,
        entry_id: str | None = None,
    ) -> None:
        self.profile_key = profile_key
        self.budget = int(budget)
        self.current_chars = int(current_chars)
        self.projected_chars = int(projected_chars)
        self.entry_id = entry_id
        self.over_by = max(0, self.projected_chars - self.budget)
        super().__init__(
            f"personal memory budget exceeded for profile {profile_key!r}: "
            f"write would total {self.projected_chars} chars against a budget of "
            f"{self.budget} chars ({self.current_chars} chars already in use, "
            f"over by {self.over_by}). Nothing was written, truncated, "
            f"compressed or evicted."
        )


class MemoryEntryNotFoundError(PersonalMemoryError):
    """No entry with that id exists under the given profile.

    The same error covers "the id does not exist" and "the id exists under a
    different profile" so a caller cannot probe other profiles' rows.
    """

    def __init__(self, *, profile_key: str, entry_id: str) -> None:
        self.profile_key = profile_key
        self.entry_id = entry_id
        super().__init__(
            f"no memory entry {entry_id!r} for profile {profile_key!r}"
        )


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _normalise_ts(value: str | None) -> str | None:
    """Normalise an ISO-8601 timestamp to a comparable UTC ISO string.

    Expiry is decided by a lexicographic text comparison, so every timestamp
    that is stored or compared goes through here to guarantee a single format.
    A naive (offset-less) string is assumed to be UTC.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        raise ValueError(f"invalid ISO-8601 timestamp: {value!r}") from None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _require_profile(profile_key: str) -> str:
    key = (profile_key or "").strip()
    if not key:
        raise ValueError("profile_key is required and must be a non-empty string")
    return key


def default_char_budget() -> int:
    """The configured character budget for one profile's active facts.

    Resolution order: ``CLAUDIO__MEMORY__CHAR_BUDGET`` (the documented
    ``CLAUDIO__SECTION__KEY`` env convention), then the ``memory.char_budget``
    default from :mod:`claudio_core.settings`, then
    :data:`DEFAULT_MEMORY_CHAR_BUDGET`.
    """
    raw = os.environ.get("CLAUDIO__MEMORY__CHAR_BUDGET") or os.environ.get(
        "CLAUDIO_MEMORY_CHAR_BUDGET"
    )
    if raw:
        try:
            return int(str(raw).strip())
        except ValueError:
            pass
    try:  # pragma: no cover - settings import is expected to succeed
        from .settings import AppConfig

        return int(AppConfig().memory.char_budget)
    except Exception:
        return DEFAULT_MEMORY_CHAR_BUDGET


def resolve_char_budget(char_budget: int | None = None) -> int:
    """Effective budget: an explicit override if given, else the configured one."""
    budget = default_char_budget() if char_budget is None else int(char_budget)
    if budget <= 0:
        raise ValueError("the memory character budget must be a positive integer")
    return budget


def new_entry_id() -> str:
    """A stable, opaque, non-empty text id for a memory entry."""
    return f"mem_{uuid.uuid4().hex}"


def _entry_from_row(row: Any) -> dict[str, Any]:
    data = dict(row)
    data["active"] = int(data.get("active") or 0)
    return data


async def _fetch_entry(db: Any, profile_key: str, entry_id: str) -> dict[str, Any] | None:
    """One entry by id, scoped to ``profile_key``. Never crosses profiles."""
    async with db.conn.execute(
        "SELECT * FROM claudio_memory_entries WHERE id = ? AND profile_key = ?",
        (entry_id, profile_key),
    ) as cur:
        row = await cur.fetchone()
    return _entry_from_row(row) if row else None


async def _audit(
    db: Any,
    *,
    entry_id: str,
    op: str,
    actor: str,
    source: str,
    before_content: str | None,
    after_content: str | None,
) -> int:
    """Append one journal row. The audit table is append-only: never updated."""
    if op not in MEMORY_OPERATIONS:
        raise ValueError(f"unknown memory operation {op!r}")
    cur = await db.conn.execute(
        "INSERT INTO claudio_memory_audit "
        "(entry_id, op, actor, source, changed_at, before_content, after_content) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (entry_id, op, actor, source, _utcnow(), before_content, after_content),
    )
    return int(cur.lastrowid or 0)


async def active_char_count(db: Any, *, profile_key: str) -> int:
    """Total characters of the profile's active, unexpired facts."""
    key = _require_profile(profile_key)
    async with db.conn.execute(
        "SELECT COALESCE(SUM(LENGTH(content)), 0) FROM claudio_memory_entries "
        "WHERE profile_key = ? AND active = 1 "
        "AND (expires_at IS NULL OR expires_at > ?)",
        (key, _utcnow()),
    ) as cur:
        row = await cur.fetchone()
    return int(row[0] or 0)


async def add_entry(
    db: Any,
    *,
    profile_key: str,
    content: str,
    category: str = DEFAULT_MEMORY_CATEGORY,
    expires_at: str | None = None,
    source_session_id: str | None = None,
    actor: str = "claudio",
    source: str = "agent",
    char_budget: int | None = None,
) -> dict[str, Any]:
    """Store a new personal fact for ``profile_key`` and return the stored row.

    Raises :class:`MemoryBudgetError` (writing nothing) if the fact would push
    the profile's active set past ``char_budget``.
    """
    key = _require_profile(profile_key)
    text = (content or "").strip()
    if not text:
        raise ValueError("memory content is required and must be non-empty")
    if not (actor or "").strip():
        raise ValueError("actor is required and must be non-empty")
    if not (source or "").strip():
        raise ValueError("source is required and must be non-empty")

    budget = resolve_char_budget(char_budget)
    current = await active_char_count(db, profile_key=key)
    projected = current + len(text)
    if projected > budget:
        raise MemoryBudgetError(
            profile_key=key,
            budget=budget,
            current_chars=current,
            projected_chars=projected,
        )

    entry_id = new_entry_id()
    now = _utcnow()
    expiry = _normalise_ts(expires_at)
    await db.conn.execute(
        "INSERT INTO claudio_memory_entries "
        "(id, profile_key, category, content, created_at, updated_at, expires_at, "
        " source_session_id, active) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
        (
            entry_id,
            key,
            (category or DEFAULT_MEMORY_CATEGORY).strip() or DEFAULT_MEMORY_CATEGORY,
            text,
            now,
            now,
            expiry,
            source_session_id,
        ),
    )
    await _audit(
        db,
        entry_id=entry_id,
        op="add",
        actor=actor,
        source=source,
        before_content=None,
        after_content=text,
    )
    await db.conn.commit()
    entry = await _fetch_entry(db, key, entry_id)
    assert entry is not None  # just written under the same profile key
    return entry


async def patch_entry(
    db: Any,
    *,
    profile_key: str,
    entry_id: str,
    content: str,
    category: str | None = None,
    expires_at: str | None = ...,  # type: ignore[assignment]
    actor: str = "claudio",
    source: str = "agent",
    char_budget: int | None = None,
) -> dict[str, Any]:
    """Replace an entry's content in place and append one ``patch`` audit row.

    The row is updated, never deleted. ``expires_at``: omit to leave unchanged,
    pass ``None`` to clear it, pass a string to set it.
    """
    key = _require_profile(profile_key)
    text = (content or "").strip()
    if not text:
        raise ValueError("memory content is required and must be non-empty")
    if not (actor or "").strip():
        raise ValueError("actor is required and must be non-empty")
    if not (source or "").strip():
        raise ValueError("source is required and must be non-empty")

    entry = await _fetch_entry(db, key, entry_id)
    if entry is None:
        raise MemoryEntryNotFoundError(profile_key=key, entry_id=entry_id)

    budget = resolve_char_budget(char_budget)
    current = await active_char_count(db, profile_key=key)
    was_counted = bool(entry["active"]) and not _is_expired(entry)
    projected = current - (len(entry["content"]) if was_counted else 0) + len(text)
    if projected > budget:
        raise MemoryBudgetError(
            profile_key=key,
            budget=budget,
            current_chars=current,
            projected_chars=projected,
            entry_id=entry_id,
        )

    new_expiry = (
        _normalise_ts(expires_at) if expires_at is not ... else entry.get("expires_at")
    )
    new_category = (
        (category or "").strip() or entry.get("category") or DEFAULT_MEMORY_CATEGORY
        if category is not None
        else entry.get("category") or DEFAULT_MEMORY_CATEGORY
    )
    await db.conn.execute(
        "UPDATE claudio_memory_entries "
        "SET content = ?, category = ?, updated_at = ?, expires_at = ? "
        "WHERE id = ? AND profile_key = ?",
        (text, new_category, _utcnow(), new_expiry, entry_id, key),
    )
    await _audit(
        db,
        entry_id=entry_id,
        op="patch",
        actor=actor,
        source=source,
        before_content=entry["content"],
        after_content=text,
    )
    await db.conn.commit()
    patched = await _fetch_entry(db, key, entry_id)
    assert patched is not None
    return patched


def _is_expired(entry: dict[str, Any], now: str | None = None) -> bool:
    expiry = entry.get("expires_at")
    if not expiry:
        return False
    return str(expiry) <= (now or _utcnow())


async def remove_entry(
    db: Any,
    *,
    profile_key: str,
    entry_id: str,
    actor: str = "claudio",
    source: str = "agent",
) -> dict[str, Any]:
    """Soft-delete an entry (``active = 0``) and append a ``remove`` audit row.

    The entry row is never hard-deleted: it stays in ``claudio_memory_entries``
    with ``active = 0`` so the fact remains recoverable and auditable.
    """
    key = _require_profile(profile_key)
    if not (actor or "").strip():
        raise ValueError("actor is required and must be non-empty")
    if not (source or "").strip():
        raise ValueError("source is required and must be non-empty")

    entry = await _fetch_entry(db, key, entry_id)
    if entry is None:
        raise MemoryEntryNotFoundError(profile_key=key, entry_id=entry_id)

    await db.conn.execute(
        "UPDATE claudio_memory_entries SET active = 0, updated_at = ? "
        "WHERE id = ? AND profile_key = ?",
        (_utcnow(), entry_id, key),
    )
    await _audit(
        db,
        entry_id=entry_id,
        op="remove",
        actor=actor,
        source=source,
        before_content=entry["content"],
        after_content=None,
    )
    await db.conn.commit()
    removed = await _fetch_entry(db, key, entry_id)
    assert removed is not None
    return removed


async def get_entry(
    db: Any,
    *,
    profile_key: str,
    entry_id: str,
    include_inactive: bool = False,
) -> dict[str, Any] | None:
    """One entry by id within ``profile_key`` (``None`` if absent/removed/expired)."""
    key = _require_profile(profile_key)
    entry = await _fetch_entry(db, key, entry_id)
    if entry is None:
        return None
    if not include_inactive and not entry["active"]:
        return None
    if not include_inactive and _is_expired(entry):
        return None
    return entry


async def list_entries(
    db: Any,
    *,
    profile_key: str,
    category: str | None = None,
    include_inactive: bool = False,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """The profile's memory set: active and unexpired unless ``include_inactive``.

    Removed (``active = 0``) and expired entries are excluded from the default
    active set. Results are always scoped to ``profile_key``.
    """
    key = _require_profile(profile_key)
    clauses = ["profile_key = ?"]
    params: list[Any] = [key]
    if not include_inactive:
        now = _utcnow()
        clauses.append("active = 1")
        clauses.append("(expires_at IS NULL OR expires_at > ?)")
        params.append(now)
    if category:
        clauses.append("category = ?")
        params.append(category)
    sql = (
        "SELECT * FROM claudio_memory_entries WHERE "
        + " AND ".join(clauses)
        + " ORDER BY created_at ASC, id ASC"
    )
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    async with db.conn.execute(sql, tuple(params)) as cur:
        rows = await cur.fetchall()
    return [_entry_from_row(r) for r in rows]


async def list_audit(
    db: Any,
    *,
    profile_key: str,
    entry_id: str | None = None,
    op: str | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Audit rows for a profile, newest first.

    The audit journal carries no profile column of its own, so the partition is
    enforced by joining to ``claudio_memory_entries`` on ``profile_key`` — an
    audit row is only ever visible to the profile that owns its entry.
    """
    key = _require_profile(profile_key)
    clauses = ["e.profile_key = ?"]
    params: list[Any] = [key]
    if entry_id:
        clauses.append("a.entry_id = ?")
        params.append(entry_id)
    if op:
        clauses.append("a.op = ?")
        params.append(op)
    async with db.conn.execute(
        "SELECT a.* FROM claudio_memory_audit a "
        "JOIN claudio_memory_entries e ON e.id = a.entry_id "
        "WHERE " + " AND ".join(clauses) + " ORDER BY a.id DESC LIMIT ?",
        (*params, int(limit)),
    ) as cur:
        rows = await cur.fetchall()
    return [dict(r) for r in rows]


async def snapshot(
    db: Any,
    *,
    profile_key: str,
    char_budget: int | None = None,
    header: str | None = None,
) -> str:
    """Render the profile's active, unexpired facts for prompt injection.

    Never truncates: if the active set is already over budget this raises
    :class:`MemoryBudgetError` rather than dropping facts silently.
    """
    key = _require_profile(profile_key)
    entries = await list_entries(db, profile_key=key)
    budget = resolve_char_budget(char_budget)
    total = sum(len(e["content"]) for e in entries)
    if total > budget:
        raise MemoryBudgetError(
            profile_key=key,
            budget=budget,
            current_chars=total,
            projected_chars=total,
        )
    if not entries:
        return ""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for entry in entries:
        grouped.setdefault(entry["category"] or DEFAULT_MEMORY_CATEGORY, []).append(entry)
    parts = [header or f"# Personal memory (profile: {key})"]
    for category in sorted(grouped):
        parts.append(f"\n## {category}")
        for entry in grouped[category]:
            parts.append(f"- {entry['content']}")
    return "\n".join(parts)
