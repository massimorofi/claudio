"""The ``session_search`` tool: read-only full-text search of past sessions.

Backed by the derived FTS5 index built in task 3
(:mod:`claudio_core.session_index`), which indexes *human-visible* text only:
user turns and assistant final replies. Reasoning blocks, tool-call payloads
and tool results never reach that index, so they can never come back here.

What a hit carries is deliberately small: a short snippet (a bounded character
window around the match, never the message body), the match date, the session
title and the session id. The full transcript stays in the JSONL file; this tool
is a way to *find* a session, not a way to dump one.

Profile / instance scoping
--------------------------
Claudio is a **shared instance**: a bearer token identifies the installation,
not a person, so it says nothing about whose sessions a search may read. The
same rule task 2 applies to personal memory applies here, and the mechanism is
the same: the caller names a ``profile`` explicitly and the search is confined
to that profile's storage. One profile/instance owns one data directory (its own
``claudio.db`` + ``sessions/``), so scoping by directory is a real partition
rather than a filter a caller can talk their way past. A profile that names no
existing instance directory simply gets no results; the search never falls back
to "search everything".

Nothing here queries Clams' database, and no Clams workflow capsules or project
memories are blended into the results: the only tables read are Claudio's own
``claudio_session_messages_fts`` and ``claudio_sessions``.
"""
from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import session_index
from ..context import ToolContext

__all__ = [
    "DEFAULT_MAX_RESULTS",
    "HARD_MAX_RESULTS",
    "SNIPPET_MAX_CHARS",
    "default_base_dir",
    "instance_data_dir",
    "instance_storage",
    "clamp_max_results",
    "parse_timestamp",
    "build_snippet",
    "search_session_messages",
    "session_search",
]

#: Result count used when the caller does not ask for a specific number.
DEFAULT_MAX_RESULTS = 5
#: Hard ceiling. A larger request is clamped down to this, never honoured.
HARD_MAX_RESULTS = 20
#: Returned snippets never exceed this many characters, ellipsis included.
SNIPPET_MAX_CHARS = 300
#: How many candidate rows to pull before applying the filters that cannot be
#: expressed in SQL (date window, workspace). Bounded so a broad query cannot
#: turn into a full table scan of the index.
_MAX_CANDIDATES = 500

_PROFILE_DIRNAME = "profiles"
_DEFAULT_PROFILE = "default"


def default_base_dir() -> Path:
    """The data directory of the primary instance."""
    env = (os.environ.get("CLAUDIO_DATA_DIR") or "").strip()
    if env:
        return Path(env).expanduser()
    return Path("~/.claudio").expanduser()


def _require_profile(profile: str | None) -> str:
    """The explicitly named profile key, or ``ValueError``.

    Mirrors task 2: a shared instance must never guess whose data is meant.
    """
    key = str(profile or "").strip()
    if not key:
        raise ValueError(
            "profile is required: Claudio is a shared instance, so the profile "
            "whose sessions are being searched must be named explicitly"
        )
    # A profile key becomes one path segment; keep it to something safe.
    if key in (".", "..") or any(c in key for c in ("/", "\\", "\0")):
        raise ValueError(f"invalid profile key {profile!r}")
    return key


def instance_data_dir(
    profile: str | None,
    *,
    base_dir: Path | str | None = None,
    default_profile: str = _DEFAULT_PROFILE,
) -> Path:
    """The data directory that belongs to one profile/instance.

    ``<base>/profiles/<profile>`` when it exists. The ``default_profile`` keeps
    the base directory itself when no dedicated directory has been created, so a
    single-tenant install (one data dir, one profile) keeps working unchanged.
    Any other profile with no directory resolves to a path that does not exist,
    which the caller treats as "nothing to search".
    """
    key = _require_profile(profile)
    base = Path(base_dir).expanduser() if base_dir is not None else default_base_dir()
    scoped = base / _PROFILE_DIRNAME / key
    if scoped.is_dir():
        return scoped
    if key == (default_profile or _DEFAULT_PROFILE):
        return base
    return scoped


def instance_storage(
    profile: str | None,
    *,
    base_dir: Path | str | None = None,
    db_path: Path | str | None = None,
    sessions_dir: Path | str | None = None,
    default_profile: str = _DEFAULT_PROFILE,
) -> tuple[Path, Path]:
    """``(db_path, sessions_dir)`` for one profile/instance.

    An explicit ``db_path`` wins (the caller has already chosen the instance);
    otherwise the profile decides the data directory and the standard layout
    inside it is used.
    """
    if db_path is not None:
        db = Path(db_path).expanduser()
    else:
        data_dir = instance_data_dir(
            profile, base_dir=base_dir, default_profile=default_profile
        )
        db = session_index.default_db_path(data_dir)
    sessions = (
        Path(sessions_dir).expanduser()
        if sessions_dir is not None
        else session_index.default_sessions_dir(db)
    )
    return db, sessions


# ---------------------------------------------------------------------------
# Filter helpers
# ---------------------------------------------------------------------------


def clamp_max_results(value: Any) -> int:
    """Clamp a requested result count into ``[1, HARD_MAX_RESULTS]``.

    A request above the cap is narrowed to the cap rather than rejected: the cap
    exists to bound what a caller can pull, and silently honouring a bigger
    number would defeat it. Anything unusable falls back to the default.
    """
    try:
        n = int(value)
    except (TypeError, ValueError):
        return DEFAULT_MAX_RESULTS
    if n < 1:
        return 1
    return min(n, HARD_MAX_RESULTS)


def parse_timestamp(value: Any, *, field: str = "timestamp") -> datetime:
    """Parse an ISO-8601 bound into an aware UTC datetime.

    A naive timestamp is read as UTC; a ``Z`` suffix is accepted. Anything else
    raises ``ValueError`` so a malformed window is reported instead of being
    quietly ignored (an ignored ``since`` would silently widen results).
    """
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{field} is empty")
    candidate = text
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise ValueError(f"{field} {value!r} is not an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _as_utc(value: Any) -> datetime | None:
    """Best-effort parse of an indexed timestamp; ``None`` when unparseable."""
    try:
        return parse_timestamp(value, field="match date")
    except (ValueError, TypeError):
        return None


def _terms(query: str) -> list[str]:
    """The query's word terms, longest first (used to locate the match)."""
    seen: list[str] = []
    for token in re.split(r"[^\w]+", query or ""):
        token = token.strip()
        if token and token.lower() not in {t.lower() for t in seen}:
            seen.append(token)
    return sorted(seen, key=len, reverse=True)


def build_snippet(body: str, query: str) -> str:
    """A bounded character window around the match -- never the whole message.

    The window is centred as well as it can be on the first occurrence of a query
    term and then truncated to :data:`SNIPPET_MAX_CHARS` characters including the
    ellipsis marks, so the payload size does not depend on how long the message
    was. Whitespace is collapsed because a snippet is a preview, not a quote.
    """
    text = re.sub(r"\s+", " ", str(body or "")).strip()
    if not text:
        return ""
    lowered = text.lower()
    position = -1
    for term in _terms(query):
        found = lowered.find(term.lower())
        if found < 0 and len(term) > 4:
            # The index tokenizes with porter stemming, so the stored word may be
            # a stem of the query ("running" indexed, "running" queried as
            # "runs"). A prefix is enough to point the window at the right place.
            found = lowered.find(term[:4].lower())
        if found >= 0 and (position < 0 or found < position):
            position = found
    if position < 0:
        position = 0
    radius = max(0, SNIPPET_MAX_CHARS // 2 - 1)
    start = max(0, position - radius)
    end = min(len(text), start + SNIPPET_MAX_CHARS)
    start = max(0, end - SNIPPET_MAX_CHARS)
    snippet = text[start:end].strip()
    if start > 0:
        snippet = "\u2026" + snippet
    if end < len(text):
        snippet = snippet + "\u2026"
    return snippet[:SNIPPET_MAX_CHARS]


def _workspace_matches(requested: str, actual: str) -> bool:
    """Does a session's workspace satisfy the requested workspace/project?

    Equal paths match, and so does a session rooted *inside* the requested
    project directory. Comparison is on normalised absolute paths so a trailing
    slash or a ``..`` cannot slip past the filter.
    """
    if not requested.strip():
        return True
    if not (actual or "").strip():
        return False
    want = Path(os.path.expanduser(requested.strip())).resolve(strict=False)
    got = Path(os.path.expanduser(actual.strip())).resolve(strict=False)
    if want == got:
        return True
    try:
        got.relative_to(want)
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


def search_session_messages(
    query: str,
    *,
    profile: str | None = None,
    max_results: Any = DEFAULT_MAX_RESULTS,
    since: str | None = None,
    until: str | None = None,
    session_id: str | None = None,
    workspace: str | None = None,
    base_dir: Path | str | None = None,
    db_path: Path | str | None = None,
    sessions_dir: Path | str | None = None,
    default_profile: str = _DEFAULT_PROFILE,
) -> dict[str, Any]:
    """Search one profile/instance's indexed session messages.

    Returns ``{"ok": True, "results": [...], ...}`` where every result carries
    ``session_id``, ``session_title``, ``date``, ``role`` and a bounded
    ``snippet``. No message body, reasoning text or tool payload is ever
    returned. Filters that would widen the result set past the cap are clamped;
    filters that cannot be parsed are rejected.
    """
    text = str(query or "").strip()
    if not text:
        return {"ok": False, "error": "query must be a non-empty string"}

    try:
        key = _require_profile(profile)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}

    limit = clamp_max_results(max_results)
    try:
        requested = int(max_results)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        requested = limit
    clamped = requested > limit

    since_dt = until_dt = None
    if since not in (None, ""):
        since_dt = parse_timestamp(since, field="since")
    if until not in (None, ""):
        until_dt = parse_timestamp(until, field="until")
    if since_dt and until_dt and since_dt > until_dt:
        raise ValueError("'since' is later than 'until'; the window is empty")

    db, _sessions = instance_storage(
        key,
        base_dir=base_dir,
        db_path=db_path,
        sessions_dir=sessions_dir,
        default_profile=default_profile,
    )
    if not db.is_file():
        # No index for this instance: nothing to search, and nothing of anyone
        # else's either. An empty result is the correct answer, not an error.
        return {
            "ok": True,
            "query": text,
            "profile": key,
            "count": 0,
            "max_results": limit,
            "clamped": clamped,
            "results": [],
        }

    fts_query = session_index.build_match_query(text)
    if not fts_query:
        return {
            "ok": True,
            "query": text,
            "profile": key,
            "count": 0,
            "max_results": limit,
            "clamped": clamped,
            "results": [],
        }

    sql = (
        "SELECT f.session_id, f.message_id, f.role, f.created_at AS message_created_at,"
        "       f.body, "
        "       s.title, s.created_at AS session_created_at,"
        "       s.workspace_dir, s.workspace_origin "
        f"FROM {session_index.FTS_TABLE} AS f "
        f"JOIN {session_index.SESSIONS_TABLE} AS s ON s.id = f.session_id "
        f"WHERE {session_index.FTS_TABLE} MATCH ?"
    )
    params: list[Any] = [fts_query]
    scoped_to = str(session_id).strip() if session_id else ""
    if scoped_to:
        sql += " AND f.session_id = ?"
        params.append(scoped_to)
    # Fetch more candidates than needed because the date and workspace filters
    # run afterwards; the *returned* count is still capped at ``limit``.
    sql += f" ORDER BY bm25({session_index.FTS_TABLE}) LIMIT ?"
    params.append(_MAX_CANDIDATES if (since_dt or until_dt or workspace) else limit)

    conn = session_index.open_index(db)
    try:
        try:
            rows = conn.execute(sql, params).fetchall()
        except sqlite3.OperationalError:
            # A MATCH expression SQLite rejects is a miss, not a crash.
            return {
                "ok": True,
                "query": text,
                "profile": key,
                "count": 0,
                "max_results": limit,
                "clamped": clamped,
                "results": [],
            }
    finally:
        conn.close()

    results: list[dict[str, Any]] = []
    for row in rows:
        match_date = str(row["message_created_at"] or "") or str(
            row["session_created_at"] or ""
        )
        if since_dt or until_dt:
            when = _as_utc(match_date)
            if when is None:
                # Undatable row: keep it only when no window was asked for, so a
                # window can never be widened by a row that dodges it.
                continue
            if since_dt and when < since_dt:
                continue
            if until_dt and when > until_dt:
                continue
        if workspace and not _workspace_matches(workspace, row["workspace_dir"] or ""):
            continue
        results.append(
            {
                "session_id": row["session_id"],
                "session_title": row["title"] or "",
                "date": match_date,
                "role": row["role"] or "",
                "workspace": row["workspace_dir"] or "",
                "message_id": row["message_id"],
                "snippet": build_snippet(row["body"], text),
            }
        )
        if len(results) >= limit:
            break

    return {
        "ok": True,
        "query": text,
        "profile": key,
        "count": len(results),
        "max_results": limit,
        "clamped": clamped,
        "results": results,
    }


# ---------------------------------------------------------------------------
# Agent-facing tool
# ---------------------------------------------------------------------------


def _default_profile_for(ctx: ToolContext) -> str:
    """The configured fallback profile, tolerating a bare stub config in tests."""
    try:
        value = str(ctx.config.memory.default_profile or "").strip()
    except Exception:  # noqa: BLE001 - config may be a stub
        value = ""
    return value or _DEFAULT_PROFILE


def _base_dir_for(ctx: ToolContext) -> Path:
    """The primary instance's data directory, derived from the open database."""
    candidate = getattr(ctx, "db_path", None)
    if candidate:
        return Path(candidate).expanduser().parent
    return default_base_dir()


async def session_search(
    ctx: ToolContext,
    query: str,
    max_results: int = DEFAULT_MAX_RESULTS,
    since: str = "",
    until: str = "",
    session_id: str = "",
    workspace: str = "",
    profile: str = "",
) -> dict:
    """Search past conversations for something the user said or you replied.

    Searches only human-visible text: user turns and assistant final replies.
    Reasoning, tool calls and tool results are not indexed and cannot be
    returned. Each hit is a short snippet around the match plus the session id,
    session title and date -- enough to decide which session to open, never the
    transcript itself.

    Args:
        query: Words to look for. All of them must appear (they are ANDed), so a
            few distinctive words beat a whole sentence.
        max_results: How many hits to return. Defaults to 5 and is capped at 20;
            a larger request is clamped down, never honoured.
        since: Optional ISO-8601 lower bound on the match date (inclusive).
        until: Optional ISO-8601 upper bound on the match date (inclusive).
        session_id: Restrict the search to one session.
        workspace: Restrict to sessions of one project/workspace directory.
        profile: Which profile/instance's sessions to search. Claudio is a shared
            instance, so this must be named; omit it only when the deployment has
            a single user and ``memory.default_profile`` is set.

    Returns:
        ``{"ok": True, "count": n, "results": [{"session_id", "session_title",
        "date", "snippet", ...}]}``, or ``{"ok": False, "error": ...}`` when the
        query or a filter is unusable. No matches is ``ok`` with an empty list.
    """
    key = (profile or "").strip() or _default_profile_for(ctx)
    try:
        return search_session_messages(
            query,
            profile=key,
            max_results=max_results,
            since=since or None,
            until=until or None,
            session_id=session_id or None,
            workspace=workspace or None,
            base_dir=_base_dir_for(ctx),
            default_profile=_default_profile_for(ctx),
        )
    except (ValueError, TypeError) as exc:
        return {"ok": False, "error": str(exc)}
