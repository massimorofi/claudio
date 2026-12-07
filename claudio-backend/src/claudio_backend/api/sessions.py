"""Session endpoints."""
from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

from fastapi import APIRouter, Request

from claudio_core import memory as store
from claudio_core.context import context_usage_payload
from claudio_core.tools import session_search as session_search_tool

from .app import mount_memory
from .deps import require_auth, ApiError
from ..mounts import ensure_host_workspace
from ..paths import validate_workspace_dir, WorkspaceValidationError

router = APIRouter()

# Delimiters that keep the personal-memory block visibly separate from project
# instructions in the composed prompt. The two are different sources of truth --
# one is a database of facts about the person, the other is a checked-in
# CLAUDE.md/AGENTS.md -- and the composed prompt must not blur them.
MEMORY_BLOCK_HEADER = "# Personal memory (frozen at session creation)"
MEMORY_BLOCK_FOOTER = "# End of personal memory"


def _search_base_dir(request: Request) -> Path:
    """The primary instance's data directory, if the app publishes one.

    Checked in order: an explicit ``app.state.data_dir``, the supervisor's
    ``data_dir``, then the environment default. The profile key is applied on top
    of this by the search layer, so this is only the root the per-profile
    directories live under.
    """
    state = request.app.state
    candidate = getattr(state, "data_dir", None)
    if candidate:
        return Path(str(candidate))
    supervisor = getattr(state, "supervisor", None)
    candidate = getattr(supervisor, "data_dir", None)
    if candidate:
        return Path(str(candidate))
    return session_search_tool.default_base_dir()


def _search_default_profile(request: Request) -> str:
    """``memory.default_profile`` for the running app, tolerating a stub."""
    supervisor = getattr(request.app.state, "supervisor", None)
    try:
        value = str(supervisor.config.memory.default_profile or "").strip()
    except Exception:  # noqa: BLE001 - partial config in tests
        value = ""
    return value or "default"


def _session_profile(body: dict, config) -> str:
    """The profile whose facts this session should start with.

    Named explicitly by the caller wherever possible. The fallback is the
    configured ``memory.default_profile`` -- never an identity inferred from the
    bearer token, which on a shared instance identifies the installation.
    """
    raw = ""
    if isinstance(body, dict):
        raw = str(body.get("profile") or body.get("profile_key") or "")
    if raw.strip():
        return raw.strip()
    try:
        configured = str(config.memory.default_profile or "").strip()
    except Exception:  # noqa: BLE001 - partial config in tests
        configured = ""
    return configured or "default"


async def build_memory_snapshot(db, *, profile_key: str, config) -> tuple[str, str | None]:
    """The profile's read-only snapshot to freeze onto a new session.

    Returns ``(snapshot_text, warning)``. A snapshot that cannot be rendered
    (e.g. the active set already exceeds a budget that was lowered after the
    facts were written) degrades to an empty block plus a warning rather than
    failing session creation -- but it never silently drops facts into a
    truncated block.
    """
    try:
        budget = int(config.memory.char_budget)
    except Exception:  # noqa: BLE001
        budget = None
    try:
        text = await store.snapshot(
            db,
            profile_key=profile_key,
            char_budget=budget,
            header=MEMORY_BLOCK_HEADER,
        )
    except store.MemoryBudgetError as exc:
        return "", f"personal memory snapshot skipped: {exc}"
    except ValueError as exc:
        return "", f"personal memory snapshot skipped: {exc}"
    return text, None


def compose_instruction_context(snapshot: str, base_instructions: str = "") -> str:
    """Prepend the frozen personal-memory block to a session's instructions.

    Deliberately a separate path from ``claudio_core.instructions``: project
    instruction files are discovered there, personal facts come from here, and
    the composed prompt keeps them in two clearly labelled blocks so neither can
    be mistaken for the other.
    """
    block = ""
    if snapshot and snapshot.strip():
        # ``snapshot`` already opens with MEMORY_BLOCK_HEADER (it is passed in as
        # the store's render header), so only the closing marker is added here.
        block = f"{snapshot.strip()}\n{MEMORY_BLOCK_FOOTER}\n\n"
    base = (base_instructions or "").strip()
    if not base:
        return block.rstrip("\n")
    return f"{block}{base}" if block else base



@router.get("/sessions")
async def list_sessions(request: Request) -> dict:
    require_auth(request)
    supervisor = request.app.state.supervisor
    rows = await supervisor.db.list_sessions()
    return {
        "sessions": [
            {
                "id": r["id"],
                "title": r["title"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "message_count": r["message_count"],
                "total_cost_usd": r["total_cost_usd"],
            }
            for r in rows
        ]
    }


@router.get("/sessions/search")
async def search_sessions(
    request: Request,
    q: str = "",
    profile: str | None = None,
    max_results: int = session_search_tool.DEFAULT_MAX_RESULTS,
    since: str = "",
    until: str = "",
    session_id: str = "",
    workspace: str = "",
) -> dict:
    """Full-text search of one profile's past sessions.

    Reads the derived FTS index (task 3) and returns bounded snippets -- never a
    transcript, a reasoning block or a tool payload.

    ``profile`` is required and never inferred from the bearer token: Claudio is a
    shared instance, so the token identifies the installation, not a person. The
    key selects which instance's storage is searched at all, so a caller cannot
    read another profile's messages even with a perfect query. A search with no
    matches -- including one for a profile with no stored sessions -- is an empty
    list, not an error.
    """
    require_auth(request)
    key = str(profile or "").strip()
    if not key:
        raise ApiError(
            422,
            "validation_error",
            "profile is required: Claudio is a shared instance, so the profile "
            "whose sessions are being searched must be named explicitly",
        )
    if not (q or "").strip():
        raise ApiError(422, "validation_error", "q must be a non-empty search string")
    try:
        outcome = session_search_tool.search_session_messages(
            q,
            profile=key,
            max_results=max_results,
            since=since or None,
            until=until or None,
            session_id=session_id or None,
            workspace=workspace or None,
            base_dir=_search_base_dir(request),
            default_profile=_search_default_profile(request),
        )
    except ValueError as exc:
        # An unparseable since/until is rejected rather than ignored: silently
        # dropping a filter would widen the result set past what was asked for.
        raise ApiError(422, "validation_error", str(exc)) from exc
    if not outcome.get("ok"):
        raise ApiError(422, "validation_error", outcome.get("error") or "search failed")
    return {
        "profile": outcome["profile"],
        "query": outcome["query"],
        "count": outcome["count"],
        "max_results": outcome["max_results"],
        "clamped": outcome.get("clamped", False),
        "results": outcome["results"],
    }


@router.post("/sessions")
async def create_session(request: Request) -> dict:
    """Create a new session bound to a workspace.

    Lets a client (the VS Code extension) own an explicit session bound to a
    folder up front, instead of mutating shared config or letting the first
    chat message mint a session implicitly. The workspace is validated and
    registered exactly as a new chat session's would be (see
    ``chat._bind_workspace``), so the binding is identical — we just make it
    before any message is sent.
    """
    require_auth(request)
    supervisor = request.app.state.supervisor
    body = await request.json()
    raw = body.get("workspace_dir") or supervisor.config.agent.default_workspace_dir
    origin = body.get("origin") or body.get("workspace_origin") or "vscode"
    title = body.get("title") or "New session"
    allowed = supervisor.config.agent.workspace_allowed_roots
    try:
        # Container deployments: bind-mount the requested host directory on
        # the fly (no-op when disabled or the path already exists). A mounted
        # workspace is exempt from the static allowlist — enabling auto-mount
        # is the operator opting into arbitrary host directories.
        mounted = await asyncio.to_thread(
            ensure_host_workspace, raw, supervisor.config
        )
        relax = mounted or supervisor.config.agent.workspace_auto_mount
        ws = validate_workspace_dir(raw, allowed_roots=[] if relax else allowed)
    except WorkspaceValidationError as e:
        raise ApiError(422, "validation_error", f"Invalid workspace: {e}")
    ws.mkdir(parents=True, exist_ok=True)
    await supervisor.db.register_workspace(str(ws))

    # Freeze the profile's personal facts at creation time. This snapshot is
    # written once and never rewritten by later add/patch/remove calls, so an
    # already-running session keeps the facts it started with and only *new*
    # sessions see the change. It is a separate block from project instructions
    # (see ``compose_instruction_context``).
    profile_key = _session_profile(body, supervisor.config)
    snapshot, snapshot_warning = await build_memory_snapshot(
        supervisor.db, profile_key=profile_key, config=supervisor.config
    )
    instruction_context = compose_instruction_context(
        snapshot, getattr(supervisor.config.agent, "instructions", "") or ""
    )

    session_id = str(uuid.uuid4())
    await supervisor.db.create_session(
        session_id,
        title=title,
        workspace_dir=str(ws),
        workspace_origin=origin,
        memory_snapshot=snapshot,
    )
    row = await supervisor.db.get_session(session_id)
    out: dict = {"session": row, "profile_key": profile_key,
                 "memory_snapshot": snapshot,
                 "instruction_context": instruction_context}
    if snapshot_warning:
        out["memory_snapshot_warning"] = snapshot_warning
    return out


@router.patch("/sessions/{session_id}")
async def patch_session(request: Request, session_id: str) -> dict:
    """Update mutable session fields (currently: title).

    The extension creates its session up front (``POST /sessions``), before
    any user message exists, so the title it can supply is a placeholder.
    This lets it rename the session once the first message arrives — the
    same title a session created implicitly by the first chat message gets
    (see ``chat.chat_stream``).
    """
    require_auth(request)
    supervisor = request.app.state.supervisor
    row = await supervisor.db.get_session(session_id)
    if not row:
        raise ApiError(404, "not_found", f"No session {session_id}")
    body = await request.json()
    title = body.get("title")
    if title is None:
        raise ApiError(422, "validation_error", "title is required")
    title = str(title).strip()
    if not title:
        raise ApiError(422, "validation_error", "title must not be empty")
    await supervisor.db.update_session(session_id, title=title)
    updated = await supervisor.db.get_session(session_id)
    return {"session": updated}


@router.get("/sessions/{session_id}")
async def get_session(request: Request, session_id: str) -> dict:
    require_auth(request)
    supervisor = request.app.state.supervisor
    row = await supervisor.db.get_session(session_id)
    if not row:
        raise ApiError(404, "not_found", f"No session {session_id}")
    out = dict(row)
    # Seed the context gauge on page load from the persisted last-turn size.
    if supervisor.config:
        last_ctx = int(row.get("last_context_tokens") or 0)
        auto_off = bool(
            supervisor.compactor and supervisor.compactor.is_disabled(session_id)
        )
        out["context_usage"] = context_usage_payload(
            last_ctx, supervisor.config, "stored", auto_disabled=auto_off
        )
    return out


@router.post("/sessions/{session_id}/compact")
async def compact_session(request: Request, session_id: str) -> dict:
    """Manually compact a session's context.

    Works whether or not a run is active. A run paused for approval must be
    resolved first (409), since compacting the session under a paused state
    would corrupt the resume state.
    """
    require_auth(request)
    supervisor = request.app.state.supervisor
    row = await supervisor.db.get_session(session_id)
    if not row:
        raise ApiError(404, "not_found", f"No session {session_id}")
    if supervisor.run_manager is None:
        raise ApiError(503, "unavailable", "Run manager not initialized")
    return await supervisor.run_manager.request_compact(session_id)


@router.get("/sessions/{session_id}/messages")
async def get_messages(request: Request, session_id: str, limit: int = 200) -> dict:
    require_auth(request)
    supervisor = request.app.state.supervisor
    row = await supervisor.db.get_session(session_id)
    if not row:
        raise ApiError(404, "not_found", f"No session {session_id}")
    entries = supervisor.session_store.read(session_id)
    repaired = supervisor.session_store.repair_orphans(entries)
    return {"messages": repaired[-limit:]}


@router.get("/sessions/{session_id}/active_run")
async def get_active_run(request: Request, session_id: str) -> dict:
    """Return the in-flight run for a session, if one is still going.

    Lets the UI reattach to a run that was started before a page reload.
    """
    require_auth(request)
    supervisor = request.app.state.supervisor
    record = supervisor.run_manager.get_active_run_for_session(session_id)
    if record is None:
        return {"active": False}
    return {
        "active": True,
        "run_id": record.run_id,
        "state": record.state,
        "last_seq": record.seq,
    }


@router.delete("/sessions/{session_id}")
async def delete_session(request: Request, session_id: str) -> dict:
    require_auth(request)
    supervisor = request.app.state.supervisor
    await supervisor.db.delete_session(session_id)
    supervisor.session_store.delete(session_id)
    return {"deleted": True}


@router.post("/sessions/{session_id}/clear")
async def clear_session(request: Request, session_id: str) -> dict:
    require_auth(request)
    supervisor = request.app.state.supervisor
    row = await supervisor.db.get_session(session_id)
    if not row:
        raise ApiError(404, "not_found", f"No session {session_id}")
    supervisor.session_store.clear(session_id)
    await supervisor.db.update_session(
        session_id,
        message_count=0,
        turns_since_todo=0,
        learning_captured_entries=0,
    )
    return {"cleared": True}


# --------------------------------------------------------------------------- #
# Operator memory routes, mounted through this router.
#
# ``claudio_backend/app.py`` includes ``sessions.router`` but is outside this
# task's writable paths, so it cannot include ``memory.router`` itself. Mounting
# the memory routes onto this router is what makes ``/api/v1/memory/...`` live
# in the deployed server; the registration itself lives in exactly one place
# (``api/app.py``), which owns the ordering and the idempotency check.
mount_memory(router)
