"""Operator-facing HTTP API for the profile-scoped personal-memory store.

Five routes, all partitioned by an explicit ``profile`` key:

* ``GET    /memory``             -- the profile's active, unexpired facts
* ``POST   /memory``             -- add a fact
* ``PATCH  /memory/{id}``        -- change a fact in place
* ``DELETE /memory/{id}``        -- soft-remove a fact (history is kept)
* ``GET    /memory/audit/{id}``  -- the audit journal for one fact

Why ``profile`` is always explicit
----------------------------------
Claudio runs as a **shared instance**: the bearer token authenticates the
installation, not a human being, so it cannot be used to decide *whose* facts a
call touches. Every handler therefore takes the profile as an ordinary request
parameter and never derives it from the credential. A request that names no
profile is rejected rather than guessed at.

Cross-profile access is refused by the store itself: ``patch_entry`` /
``remove_entry`` / ``get_entry`` look the id up *within* the given profile and
raise :class:`MemoryEntryNotFoundError` otherwise, so one profile can neither
read nor mutate another's rows (and cannot even tell whether the id exists).

A write that would push a profile past its character budget surfaces as a
visible ``413`` whose body names the budget -- never a silent no-op.
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Request

from claudio_core import memory as store

from .deps import ApiError, require_auth

router = APIRouter()


def _profile_of(body: dict | None, query_profile: str | None) -> str:
    """The explicitly named profile, or a visible 422.

    Never falls back to the bearer token: on a shared instance the token says
    nothing about which person is meant.
    """
    raw = ""
    if isinstance(body, dict):
        raw = str(body.get("profile") or body.get("profile_key") or "")
    if not raw.strip():
        raw = query_profile or ""
    key = raw.strip()
    if not key:
        raise ApiError(
            422,
            "validation_error",
            "profile is required: Claudio is a shared instance, so the profile "
            "whose memory is being read or written must be named explicitly",
        )
    return key


def _budget(request: Request) -> int | None:
    config = getattr(request.app.state.supervisor, "config", None)
    try:
        return int(config.memory.char_budget)
    except Exception:  # noqa: BLE001 - absent/partial config falls back to the store default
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


def _raise_store_error(exc: Exception) -> "NoReturn":  # type: ignore[name-defined]
    """Translate a store exception into the API's error envelope."""
    if isinstance(exc, store.MemoryBudgetError):
        # A budget overflow must be loud: the body names the budget, how much is
        # in use, and what the write would have cost. Nothing was written.
        raise ApiError(
            413,
            "memory_budget_exceeded",
            str(exc),
            details={
                "budget": exc.budget,
                "current_chars": exc.current_chars,
                "projected_chars": exc.projected_chars,
                "over_by": exc.over_by,
                "profile_key": exc.profile_key,
            },
        )
    if isinstance(exc, store.MemoryEntryNotFoundError):
        # Covers "no such id" and "that id belongs to another profile" alike, so
        # a caller cannot probe rows it does not own.
        raise ApiError(404, "not_found", str(exc))
    if isinstance(exc, ValueError):
        raise ApiError(422, "validation_error", str(exc))
    raise exc


# --------------------------------------------------------------------------- #

@router.get("/memory")
async def list_memory(
    request: Request,
    profile: str | None = None,
    category: str | None = None,
    include_inactive: bool = False,
    limit: int = 200,
) -> dict:
    """The profile's active, unexpired facts (newest writes last)."""
    require_auth(request)
    db = request.app.state.supervisor.db
    key = _profile_of(None, profile)
    limit = max(1, min(int(limit), 1000))
    try:
        entries = await store.list_entries(
            db,
            profile_key=key,
            category=(category or "").strip() or None,
            include_inactive=bool(include_inactive),
            limit=limit,
        )
    except Exception as exc:  # noqa: BLE001
        _raise_store_error(exc)
    return {
        "profile_key": key,
        "count": len(entries),
        "entries": [_entry_public(e) for e in entries],
    }


@router.post("/memory")
async def add_memory(request: Request, profile: str | None = None) -> dict:
    """Add a personal fact for ``profile``."""
    require_auth(request)
    db = request.app.state.supervisor.db
    body = await request.json()
    key = _profile_of(body, profile)
    content = str((body or {}).get("content") or "")
    category = str((body or {}).get("category") or "")
    expires_at = (body or {}).get("expires_at")
    source = str((body or {}).get("source") or "operator")
    actor = str((body or {}).get("actor") or "operator")
    try:
        entry = await store.add_entry(
            db,
            profile_key=key,
            content=content,
            category=category.strip() or store.DEFAULT_MEMORY_CATEGORY,
            expires_at=(str(expires_at).strip() if expires_at else None),
            source_session_id=(body or {}).get("source_session_id"),
            actor=actor,
            source=source,
            char_budget=_budget(request),
        )
    except Exception as exc:  # noqa: BLE001
        _raise_store_error(exc)
    return {"profile_key": key, "entry": _entry_public(entry)}


@router.patch("/memory/{entry_id}")
async def patch_memory(
    request: Request, entry_id: str, profile: str | None = None
) -> dict:
    """Change a fact in place and append a ``patch`` audit row."""
    require_auth(request)
    db = request.app.state.supervisor.db
    body = await request.json()
    key = _profile_of(body, profile)
    content = str((body or {}).get("content") or "")
    category = (body or {}).get("category")
    # ``expires_at`` is a sentinel in the store: absent leaves it unchanged,
    # explicit null clears it.
    has_expiry = isinstance(body, dict) and "expires_at" in body
    try:
        kwargs: dict[str, Any] = {}
        if has_expiry:
            raw = body.get("expires_at")
            kwargs["expires_at"] = str(raw).strip() if raw else None
        entry = await store.patch_entry(
            db,
            profile_key=key,
            entry_id=entry_id,
            content=content,
            category=(str(category).strip() if category is not None else None),
            actor=str((body or {}).get("actor") or "operator"),
            source=str((body or {}).get("source") or "operator"),
            char_budget=_budget(request),
            **kwargs,
        )
    except Exception as exc:  # noqa: BLE001
        _raise_store_error(exc)
    return {"profile_key": key, "entry": _entry_public(entry)}


@router.delete("/memory/{entry_id}")
async def remove_memory(
    request: Request, entry_id: str, profile: str | None = None
) -> dict:
    """Soft-remove a fact (``active = 0``) and append a ``remove`` audit row.

    The row is never hard-deleted, so the audit trail and the fact's history
    survive; it simply stops appearing in the active set and in the snapshot of
    any *newly created* session.
    """
    require_auth(request)
    db = request.app.state.supervisor.db
    body = None
    if request.headers.get("content-type", "").startswith("application/json"):
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - a body-less DELETE is the normal case
            body = None
    key = _profile_of(body, profile)
    try:
        entry = await store.remove_entry(
            db,
            profile_key=key,
            entry_id=entry_id,
            actor=str((body or {}).get("actor") or "operator"),
            source=str((body or {}).get("source") or "operator"),
        )
    except Exception as exc:  # noqa: BLE001
        _raise_store_error(exc)
    return {"profile_key": key, "entry": _entry_public(entry), "removed": True}


@router.get("/memory/audit/{entry_id}")
async def memory_audit(
    request: Request,
    entry_id: str,
    profile: str | None = None,
    op: str | None = None,
    limit: int = 100,
) -> dict:
    """The append-only audit journal for one fact, newest first.

    Scoped to ``profile`` through a join to the owning entry, so another profile
    cannot read it.
    """
    require_auth(request)
    db = request.app.state.supervisor.db
    key = _profile_of(None, profile)
    limit = max(1, min(int(limit), 500))
    # Refuse to leak an audit trail for an id that is not this profile's.
    entry = await store.get_entry(db, profile_key=key, entry_id=entry_id,
                                  include_inactive=True)
    if entry is None:
        raise ApiError(
            404,
            "not_found",
            f"no memory entry {entry_id!r} for profile {key!r}",
        )
    rows = await store.list_audit(
        db,
        profile_key=key,
        entry_id=entry_id,
        op=(op or "").strip() or None,
        limit=limit,
    )
    return {"profile_key": key, "entry_id": entry_id, "audit": rows}


__all__ = ["router"]
