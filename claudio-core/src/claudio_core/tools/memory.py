"""The ``memory`` tool: read and write the operator's personal facts.

Backed by the profile-scoped store in :mod:`claudio_core.memory`
(``claudio_memory_entries`` + ``claudio_memory_audit``). These are facts about
the *person*, which is a different source of truth from a project's CLAUDE.md /
AGENTS.md instruction files (those are discovered by ``instructions.py`` and are
never touched here).

Claudio is a **shared instance**: a bearer token identifies the installation,
not a human being. So the profile whose facts are being read or written must be
named explicitly. ``profile`` is therefore an argument of every action; when it
is omitted it falls back to ``memory.default_profile`` rather than to whatever
identity the transport happens to carry.

Every action returns a plain dict with ``ok`` plus either the result or a
human-readable ``error``; a budget overflow is reported as an error naming the
budget instead of being silently absorbed.
"""
from __future__ import annotations

from typing import Any

from .. import memory as store
from ..context import ToolContext

ACTIONS = ("add", "patch", "remove", "list")


def _resolve_profile(ctx: ToolContext, profile: str | None) -> str:
    """Explicit profile wins; otherwise the configured fallback profile."""
    text = (profile or "").strip()
    if text:
        return text
    default = ""
    try:
        default = str(ctx.config.memory.default_profile or "").strip()
    except Exception:  # noqa: BLE001 - config may be a bare stub in tests
        default = ""
    return default or "default"


def _budget_for(ctx: ToolContext) -> int | None:
    """The configured per-profile budget, or None to let the store resolve it."""
    try:
        return int(ctx.config.memory.char_budget)
    except Exception:  # noqa: BLE001
        return None


def _entry_public(entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": entry["id"],
        "profile_key": entry["profile_key"],
        "category": entry.get("category") or store.DEFAULT_MEMORY_CATEGORY,
        "content": entry["content"],
        "created_at": entry.get("created_at"),
        "updated_at": entry.get("updated_at"),
        "expires_at": entry.get("expires_at"),
        "active": int(entry.get("active") or 0),
    }


def _error(message: str, **extra: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": False, "error": message}
    out.update(extra)
    return out


async def memory(
    ctx: ToolContext,
    action: str,
    content: str = "",
    entry_id: str = "",
    profile: str = "",
    category: str = "",
    expires_at: str = "",
    limit: int = 100,
) -> dict:
    """Add, change, remove or list personal facts remembered about a profile.

    Use this for durable facts about the person you are talking to (their name,
    preferences, recurring constraints), not for project conventions - those
    belong in a project instruction file.

    Args:
        action: One of ``add`` | ``patch`` | ``remove`` | ``list``.
        content: The fact text. Required for ``add``, and for ``patch`` when the
            text is changing.
        entry_id: The id of the fact to ``patch`` or ``remove``.
        profile: Whose facts these are. Claudio is a shared instance, so this
            must be named explicitly; omit it only when the deployment has a
            single user and ``memory.default_profile`` is set.
        category: Optional grouping label for ``add`` / ``patch``
            (defaults to ``general``).
        expires_at: Optional ISO-8601 expiry for ``add`` / ``patch``. An expired
            fact stops showing up in ``list`` and in a new session's snapshot.
        limit: Maximum number of facts returned by ``list``.

    Returns:
        ``{"ok": True, ...}`` with the written entry, the list of entries, or the
        audit trail; ``{"ok": False, "error": ...}`` otherwise. A write that would
        exceed the profile's character budget fails loudly and writes nothing.
    """
    act = (action or "").strip().lower()
    if act not in ACTIONS:
        return _error(
            f"unknown action {action!r}; expected one of: {', '.join(ACTIONS)}"
        )

    key = _resolve_profile(ctx, profile)
    db = ctx.db
    budget = _budget_for(ctx)

    try:
        if act == "add":
            if not (content or "").strip():
                return _error("action='add' requires non-empty content")
            entry = await store.add_entry(
                db,
                profile_key=key,
                content=content,
                category=(category or "").strip() or store.DEFAULT_MEMORY_CATEGORY,
                expires_at=(expires_at or "").strip() or None,
                source_session_id=getattr(ctx, "session_id", "") or None,
                actor="agent",
                source="agent",
                char_budget=budget,
            )
            return {"ok": True, "action": act, "profile_key": key,
                    "entry": _entry_public(entry)}

        if act == "patch":
            if not (entry_id or "").strip():
                return _error("action='patch' requires entry_id")
            if not (content or "").strip():
                return _error("action='patch' requires non-empty content")
            # ``expires_at`` is a sentinel in the store: omitting it leaves the
            # existing expiry alone, passing None clears it. Only forward it when
            # the caller actually named one, so a plain text patch does not
            # silently drop a fact's expiry.
            kwargs: dict[str, Any] = {}
            if (expires_at or "").strip():
                kwargs["expires_at"] = expires_at.strip()
            entry = await store.patch_entry(
                db,
                profile_key=key,
                entry_id=entry_id.strip(),
                content=content,
                category=(category or "").strip() or None,
                actor="agent",
                source="agent",
                char_budget=budget,
                **kwargs,
            )
            return {"ok": True, "action": act, "profile_key": key,
                    "entry": _entry_public(entry)}

        if act == "remove":
            if not (entry_id or "").strip():
                return _error("action='remove' requires entry_id")
            entry = await store.remove_entry(
                db,
                profile_key=key,
                entry_id=entry_id.strip(),
                actor="agent",
                source="agent",
            )
            return {"ok": True, "action": act, "profile_key": key,
                    "entry": _entry_public(entry),
                    "note": "The fact is hidden from new sessions; history is kept."}

        # list
        entries = await store.list_entries(
            db, profile_key=key, limit=max(1, int(limit))
        )
        return {
            "ok": True,
            "action": act,
            "profile_key": key,
            "count": len(entries),
            "entries": [_entry_public(e) for e in entries],
        }
    except store.MemoryBudgetError as exc:
        return _error(
            str(exc),
            code="memory_budget_exceeded",
            budget=exc.budget,
            current_chars=exc.current_chars,
            projected_chars=exc.projected_chars,
            over_by=exc.over_by,
        )
    except store.MemoryEntryNotFoundError as exc:
        return _error(str(exc), code="not_found")
    except ValueError as exc:
        return _error(str(exc), code="validation_error")


__all__ = ["memory", "ACTIONS"]
