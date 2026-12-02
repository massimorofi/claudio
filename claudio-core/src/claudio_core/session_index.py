"""Derived full-text index over the human-visible messages of a session.

The JSONL transcripts written by :mod:`claudio_core.session_store` are the
source of truth. This module maintains a *derived* FTS5 projection of them in
the main SQLite database so a session's text can be searched without scanning
every transcript file.

What gets indexed is deliberately narrow:

* ``user`` turns and ``assistant`` final replies only;
* reasoning / thinking blocks, tool-call payloads and tool results are skipped
  (they are machine-visible, not human-visible, and they dominate transcript
  volume);
* any value that looks like a credential is dropped before it reaches SQLite —
  long high-entropy tokens and known api-key prefixes.

Rows are keyed by ``(session_id, message_id)`` where ``message_id`` is the
zero-padded line number of the entry inside ``<sessions_dir>/<session_id>.jsonl``
so a hit can be traced back to the exact transcript line and joined to
``claudio_sessions`` for the title, ``created_at`` and workspace.

Because the index is derived it is always rebuildable: :func:`rebuild_session_index`
repopulates it from JSONL alone and :func:`reconcile_session_index` reports and
repairs both missing and orphaned rows, so a crash mid-append or a database
restore can never leave it permanently desynchronised.

No agent-facing or HTTP-facing search surface lives here; this module is the
storage layer only.
"""
from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

#: Default database filename inside a data dir (mirrors the supervisor).
DB_FILENAME = "claudio.db"

#: The derived index table.
FTS_TABLE = "claudio_session_messages_fts"

#: Sessions metadata table the index joins against.
SESSIONS_TABLE = "claudio_sessions"

#: DDL appended verbatim to :data:`claudio_core.db.SCHEMA`. Kept here so the
#: index can create its own table against a database written before the schema
#: shipped it (and so a test can assert the two never drift).
FTS_DDL = """\
-- Derived full-text index over human-visible session messages (user turns and
-- assistant final replies only). This is a projection of the JSONL transcripts,
-- not a mirror of a content table, so it carries its own key columns and keeps
-- them UNINDEXED: a row is addressed by (session_id, message_id) and joins to
-- claudio_sessions for title, created_at and workspace. Rebuilt and reconciled
-- by claudio_core.session_index; the JSONL transcript stays the source of truth.
CREATE VIRTUAL TABLE IF NOT EXISTS claudio_session_messages_fts
    USING fts5(session_id UNINDEXED, message_id UNINDEXED, run_id UNINDEXED,
               role UNINDEXED, created_at UNINDEXED, body,
               tokenize = 'porter unicode61');"""

#: Transcript entry kinds that are human-visible and therefore indexed.
INDEXABLE_KINDS = frozenset({"user", "assistant"})

#: Transcript entry kinds that must never reach the index even when they carry
#: text (reasoning deltas and tool payloads are machine-visible).
SKIPPED_KINDS = frozenset(
    {
        "reasoning",
        "thinking",
        "redacted_thinking",
        "tool",
        "tool_call",
        "tool_result",
        "tool_use",
        "function_call",
        "function_call_output",
        "turn_status",
        "usage",
        "event",
        "todo",
        "todo_list",
        "compact",
        "system",
        "developer",
    }
)

__all__ = [
    "DB_FILENAME",
    "FTS_TABLE",
    "FTS_DDL",
    "INDEXABLE_KINDS",
    "REDACTED",
    "SKIPPED_KINDS",
    "build_match_query",
    "count_indexed",
    "default_db_path",
    "default_sessions_dir",
    "delete_session_index",
    "entry_kind",
    "ensure_schema",
    "extract_text",
    "indexed_keys",
    "indexed_session_ids",
    "index_transcript_line",
    "index_transcript_lines",
    "looks_secret",
    "message_id_for",
    "open_index",
    "read_transcript",
    "rebuild_session_index",
    "reconcile_session_index",
    "redact_secrets",
    "row_for_entry",
    "rows_for_transcript",
    "search_session_index",
]


# --------------------------------------------------------------------------
# Secret shaping
# --------------------------------------------------------------------------

#: Prefixes that only ever appear at the start of a credential.
_SECRET_PREFIXES = (
    "sk-ant-",
    "sk-proj-",
    "sk-svcacct-",
    "sk_live_",
    "sk_test_",
    "sk-",
    "pk_live_",
    "pk_test_",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "github_pat_",
    "xoxb-",
    "xoxa-",
    "xoxp-",
    "xoxr-",
    "xoxs-",
    "AKIA",
    "ASIA",
    "AIza",
    "ya29.",
    "glpat-",
    "dckr_pat_",
    "hf_",
    "pplx-",
    "npm_",
    "sonar_",
    "SG.",
)

#: Candidate tokens: long runs of characters that appear in encoded keys.
_TOKEN_RE = re.compile(r"[A-Za-z0-9_\-./+=]{12,}")

#: A UUID is an identifier that shows up constantly in transcripts; it is
#: high-entropy by construction and is not a credential.
_UUID_RE = re.compile(r"\A[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\Z")

#: Shortest token considered for the generic high-entropy rule.
_ENTROPY_MIN_LEN = 20

#: Bits per character above which a long mixed token is treated as a key.
_ENTROPY_MIN_BITS = 3.5

REDACTED = "[REDACTED]"


def _shannon_entropy(value: str) -> float:
    """Bits of Shannon entropy per character of ``value``."""
    if not value:
        return 0.0
    counts: dict[str, int] = {}
    for ch in value:
        counts[ch] = counts.get(ch, 0) + 1
    total = len(value)
    return -sum(
        (n / total) * math.log2(n / total) for n in counts.values()
    )


def looks_secret(token: str) -> bool:
    """True when ``token`` is shaped like a credential rather than prose.

    Two independent signals are used so a key is caught whether or not we know
    its vendor: a well-known api-key prefix, or a long high-entropy run that
    mixes letters and digits (base64/hex-ish). Ordinary words, dates and UUIDs
    are not flagged.
    """
    if not token:
        return False
    if _UUID_RE.match(token):
        return False
    for prefix in _SECRET_PREFIXES:
        if token.startswith(prefix) and len(token) >= len(prefix) + 8:
            return True
    if len(token) < _ENTROPY_MIN_LEN:
        return False
    # Slashes and dots mean a path, domain or filename rather than an opaque
    # key; those are exactly the strings a user needs to be able to search for.
    if "/" in token or "." in token:
        return False
    has_digit = any(ch.isdigit() for ch in token)
    has_alpha = any(ch.isalpha() for ch in token)
    if not (has_digit and has_alpha):
        return False
    return _shannon_entropy(token) >= _ENTROPY_MIN_BITS


def redact_secrets(text: str) -> tuple[str, bool]:
    """Replace every secret-shaped token in ``text`` with ``REDACTED``.

    Returns the cleaned text and whether anything was removed. Redacting (rather
    than dropping the row) keeps a message that merely *mentions* a key
    searchable while making the key itself unretrievable.
    """
    if not text:
        return text, False
    found = False

    def _sub(match: re.Match[str]) -> str:
        nonlocal found
        token = match.group(0)
        if looks_secret(token):
            found = True
            return REDACTED
        return token

    cleaned = _TOKEN_RE.sub(_sub, text)
    return cleaned, found


# --------------------------------------------------------------------------
# Transcript -> indexable rows
# --------------------------------------------------------------------------


def message_id_for(line_no: int) -> str:
    """Stable per-session message id: the zero-padded transcript line number."""
    return f"{int(line_no):06d}"


def entry_kind(entry: Any) -> str:
    """The transcript entry's kind, tolerating ``type`` or ``role`` spellings."""
    if not isinstance(entry, dict):
        return ""
    kind = entry.get("type") or entry.get("role") or entry.get("kind") or ""
    return str(kind).strip().lower()


def _text_from_value(value: Any) -> str:
    """Pull human-visible text out of a str / block list / dict.

    Content blocks that are reasoning or tool payloads are skipped by kind, and
    non-text leaves (numbers, dicts of metadata) contribute nothing.
    """
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return ""
    if isinstance(value, list):
        parts = [_text_from_value(item) for item in value]
        return "\n".join(part for part in parts if part.strip())
    if isinstance(value, dict):
        kind = entry_kind(value)
        if kind in SKIPPED_KINDS:
            return ""
        for field in ("text", "content"):
            found = _text_from_value(value.get(field))
            if found.strip():
                return found
        return ""
    return ""


def extract_text(entry: Any) -> str:
    """Human-visible text of an indexable entry, or ``""`` when there is none."""
    if not isinstance(entry, dict):
        return ""
    for field in ("content", "text", "final_output", "message"):
        text = _text_from_value(entry.get(field))
        if text.strip():
            return text
    return ""


def row_for_entry(session_id: str, entry: Any, line_no: int) -> dict[str, Any] | None:
    """Build one index row, or ``None`` when the entry must not be indexed.

    An entry is skipped when it is not a user/assistant turn, when it carries no
    text, or when its only content was secret-shaped.
    """
    kind = entry_kind(entry)
    if kind not in INDEXABLE_KINDS:
        return None
    raw = extract_text(entry)
    if not raw.strip():
        return None
    body, _redacted = redact_secrets(raw)
    if not body.strip() or body.strip() == REDACTED:
        return None
    created_at = ""
    for field in ("ts", "created_at", "timestamp"):
        value = entry.get(field)
        if value:
            created_at = str(value)
            break
    return {
        "session_id": str(session_id),
        "message_id": message_id_for(line_no),
        "run_id": str(entry.get("run_id") or ""),
        "role": kind,
        "created_at": created_at,
        "body": body,
    }


def rows_for_transcript(session_id: str, entries: Iterable[Any]) -> list[dict[str, Any]]:
    """Every indexable row of a transcript, in file order."""
    rows: list[dict[str, Any]] = []
    for line_no, entry in enumerate(entries):
        row = row_for_entry(session_id, entry, line_no)
        if row is not None:
            rows.append(row)
    return rows


def read_transcript(path: Path) -> list[dict[str, Any]]:
    """Parse a JSONL transcript positionally.

    Blank lines are ignored; a line that fails to decode is kept as an empty
    placeholder so the surviving entries keep the same line numbers the append
    path assigned them (``message_id`` is positional).
    """
    path = Path(path)
    if not path.exists():
        return []
    entries: list[dict[str, Any]] = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            if not line.strip():
                continue
            try:
                entries.append(json.loads(line))
            except json.JSONDecodeError:
                entries.append({})
    return entries


# --------------------------------------------------------------------------
# SQLite plumbing
# --------------------------------------------------------------------------


def default_db_path(data_dir: Path) -> Path:
    """The database a :class:`SessionStore` rooted at ``data_dir`` indexes into."""
    return Path(data_dir) / DB_FILENAME


def default_sessions_dir(db_path: Path) -> Path:
    """The transcript directory that belongs to ``db_path``."""
    return Path(db_path).parent / "sessions"


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create the derived index if the database predates it.

    The DDL also lives in :data:`claudio_core.db.SCHEMA`; running it again here
    is a no-op and keeps the index usable against a database opened directly.
    """
    conn.executescript(FTS_DDL)
    conn.commit()


def open_index(db_path: Path | str) -> sqlite3.Connection:
    """Open the database and make sure the derived index exists."""
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    ensure_schema(conn)
    return conn


def _insert_rows(conn: sqlite3.Connection, rows: Iterable[dict[str, Any]]) -> int:
    """Insert rows, replacing any row already stored under the same key.

    FTS5 has no unique constraint, so idempotency comes from deleting the key
    first: re-indexing the same transcript line can never duplicate a hit.
    """
    inserted = 0
    for row in rows:
        conn.execute(
            f"DELETE FROM {FTS_TABLE} WHERE session_id = ? AND message_id = ?",
            (row["session_id"], row["message_id"]),
        )
        conn.execute(
            f"INSERT INTO {FTS_TABLE} "
            "(session_id, message_id, run_id, role, created_at, body) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                row["session_id"],
                row["message_id"],
                row.get("run_id", ""),
                row.get("role", ""),
                row.get("created_at", ""),
                row["body"],
            ),
        )
        inserted += 1
    return inserted


def index_transcript_line(
    db_path: Path | str, session_id: str, entry: Any, line_no: int
) -> int:
    """Index one freshly appended transcript line.

    Returns the number of rows written (0 when the entry is not indexable), so
    the append path can call this unconditionally for every entry it writes.
    """
    row = row_for_entry(session_id, entry, line_no)
    if row is None:
        return 0
    conn = open_index(db_path)
    try:
        with conn:
            count = _insert_rows(conn, [row])
        return count
    finally:
        conn.close()


def index_transcript_lines(
    db_path: Path | str, session_id: str, entries: Iterable[Any], *, first_line_no: int = 0
) -> int:
    """Index a run of transcript lines starting at ``first_line_no``."""
    rows = [
        row
        for offset, entry in enumerate(entries)
        if (row := row_for_entry(session_id, entry, first_line_no + offset)) is not None
    ]
    if not rows:
        return 0
    conn = open_index(db_path)
    try:
        with conn:
            return _insert_rows(conn, rows)
    finally:
        conn.close()


def delete_session_index(db_path: Path | str, session_id: str) -> int:
    """Remove every indexed row belonging to ``session_id``.

    Used when a session is deleted (or its transcript cleared) so the index
    never keeps text for a session that no longer exists.
    """
    conn = open_index(db_path)
    try:
        with conn:
            cur = conn.execute(
                f"DELETE FROM {FTS_TABLE} WHERE session_id = ?", (str(session_id),)
            )
            return cur.rowcount or 0
    finally:
        conn.close()


def indexed_keys(conn: sqlite3.Connection, session_id: str) -> set[str]:
    """Message ids currently stored for one session."""
    cur = conn.execute(
        f"SELECT message_id FROM {FTS_TABLE} WHERE session_id = ?", (str(session_id),)
    )
    return {row[0] for row in cur.fetchall()}


def indexed_session_ids(conn: sqlite3.Connection) -> set[str]:
    """Every session id that currently has rows in the index."""
    cur = conn.execute(f"SELECT DISTINCT session_id FROM {FTS_TABLE}")
    return {row[0] for row in cur.fetchall()}


# --------------------------------------------------------------------------
# Rebuild, reconcile, search
# --------------------------------------------------------------------------


def _transcript_sessions(sessions_dir: Path) -> dict[str, Path]:
    """Map session id -> transcript path for every transcript on disk."""
    sessions_dir = Path(sessions_dir)
    if not sessions_dir.exists():
        return {}
    return {path.stem: path for path in sorted(sessions_dir.glob("*.jsonl"))}


def rebuild_session_index(
    db_path: Path | str,
    sessions_dir: Path | str | None = None,
    session_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Repopulate the index from the JSONL transcripts.

    Idempotent: each session's rows are dropped and rewritten, so running it
    twice yields the same index. Only ``session_ids`` are rebuilt; by default
    every session that has a transcript *or* still has rows in the index (so a
    session whose transcript is gone loses its stale rows too).

    Returns ``{"sessions": n, "rows": m, "cleared": k, "rebuilt_without_transcript": [...]}``.
    """
    db_path = Path(db_path)
    sessions_dir = Path(sessions_dir) if sessions_dir is not None else default_sessions_dir(db_path)
    transcripts = _transcript_sessions(sessions_dir)

    conn = open_index(db_path)
    try:
        targets = (
            {str(s) for s in session_ids}
            if session_ids is not None
            else set(transcripts) | indexed_session_ids(conn)
        )
        cleared = 0
        rows_written = 0
        without_transcript: list[str] = []
        with conn:
            for session_id in sorted(targets):
                cleared += (
                    conn.execute(
                        f"DELETE FROM {FTS_TABLE} WHERE session_id = ?", (session_id,)
                    ).rowcount
                    or 0
                )
                path = transcripts.get(session_id)
                if path is None:
                    without_transcript.append(session_id)
                    continue
                rows = rows_for_transcript(session_id, read_transcript(path))
                rows_written += _insert_rows(conn, rows)
        return {
            "sessions": len(targets),
            "rows": rows_written,
            "cleared": cleared,
            "rebuilt_without_transcript": without_transcript,
        }
    finally:
        conn.close()


def reconcile_session_index(
    db_path: Path | str,
    sessions_dir: Path | str | None = None,
    session_ids: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Compare the index against the transcripts and repair the difference.

    Both directions are covered: a row the transcripts say should exist but does
    not (crash between the JSONL write and the index write, or a database
    restore that predates the append) is inserted, and a row the transcripts no
    longer contain (a deleted line, a deleted session) is removed. The index is
    never left desynchronised by a run of this function.

    Returns a report with ``missing`` / ``orphaned`` keys (each a list of
    ``{"session_id", "message_id", "role"}``), the counts repaired, and
    ``in_sync`` for the state *before* repair.
    """
    db_path = Path(db_path)
    sessions_dir = (
        Path(sessions_dir) if sessions_dir is not None else default_sessions_dir(db_path)
    )
    transcripts = _transcript_sessions(sessions_dir)

    conn = open_index(db_path)
    try:
        targets = (
            {str(s) for s in session_ids}
            if session_ids is not None
            else set(transcripts) | indexed_session_ids(conn)
        )
        missing: list[dict[str, Any]] = []
        orphaned: list[dict[str, Any]] = []
        stale: list[dict[str, Any]] = []
        with conn:
            for session_id in sorted(targets):
                expected_rows = (
                    rows_for_transcript(session_id, read_transcript(transcripts[session_id]))
                    if session_id in transcripts
                    else []
                )
                expected = {row["message_id"]: row for row in expected_rows}
                actual = {
                    row["message_id"]: row["body"]
                    for row in conn.execute(
                        f"SELECT message_id, body FROM {FTS_TABLE} WHERE session_id = ?",
                        (session_id,),
                    )
                }
                gone = sorted(set(actual) - set(expected))
                absent = sorted(set(expected) - set(actual))
                changed = sorted(
                    key
                    for key in set(expected) & set(actual)
                    if actual[key] != expected[key]["body"]
                )
                missing.extend(
                    {
                        "session_id": session_id,
                        "message_id": key,
                        "role": expected[key]["role"],
                    }
                    for key in absent
                )
                orphaned.extend(
                    {"session_id": session_id, "message_id": key} for key in gone
                )
                stale.extend(
                    {
                        "session_id": session_id,
                        "message_id": key,
                        "role": expected[key]["role"],
                    }
                    for key in changed
                )
                repairs = [expected[key] for key in absent + changed]
                if repairs:
                    # _insert_rows deletes the key first, so a stale body is
                    # replaced rather than duplicated.
                    _insert_rows(conn, repairs)
                if gone:
                    conn.executemany(
                        f"DELETE FROM {FTS_TABLE} "
                        "WHERE session_id = ? AND message_id = ?",
                        [(session_id, key) for key in gone],
                    )
        return {
            "checked_sessions": len(targets),
            "missing": missing,
            "orphaned": orphaned,
            "stale": stale,
            "inserted": len(missing) + len(stale),
            "deleted": len(orphaned),
            "in_sync": not (missing or orphaned or stale),
        }
    finally:
        conn.close()


def build_match_query(query: str) -> str:
    """Turn free text into a safe FTS5 MATCH expression.

    Every word is quoted and the terms are ANDed, so FTS5 operators typed by a
    caller (``AND``, ``*``, ``:``, ``NEAR``) are matched as literal text instead
    of changing the query shape. A phrase therefore has to appear in full.
    """
    terms = [t for t in re.split(r"[^\w]+", query or "") if t]
    if not terms:
        return ""
    return " AND ".join(f'"{t}"' for t in terms)


def search_session_index(
    db_path: Path | str,
    query: str,
    *,
    limit: int = 20,
    session_id: str | None = None,
) -> list[dict[str, Any]]:
    """Full-text search of indexed messages, joined to session metadata.

    Storage-layer only: no HTTP route or agent tool is wired to this here. Each
    hit carries the index key (``session_id`` / ``message_id``), the matching
    text and the joined ``claudio_sessions`` columns (title, created_at,
    workspace_dir, workspace_origin).
    """
    fts_query = build_match_query(query)
    if not fts_query:
        return []
    sql = (
        "SELECT f.session_id, f.message_id, f.run_id, f.role, f.created_at, f.body, "
        "       s.title, s.created_at AS session_created_at, "
        "       s.workspace_dir, s.workspace_origin "
        f"FROM {FTS_TABLE} AS f "
        f"JOIN {SESSIONS_TABLE} AS s ON s.id = f.session_id "
        f"WHERE {FTS_TABLE} MATCH ?"
    )
    params: list[Any] = [fts_query]
    if session_id is not None:
        sql += " AND f.session_id = ?"
        params.append(str(session_id))
    sql += f" ORDER BY bm25({FTS_TABLE}) LIMIT ?"
    params.append(int(limit))

    conn = open_index(db_path)
    try:
        try:
            cur = conn.execute(sql, params)
        except sqlite3.OperationalError:
            # A malformed MATCH expression is a miss, not a crash.
            return []
        return [dict(row) for row in cur.fetchall()]
    finally:
        conn.close()


def count_indexed(db_path: Path | str, session_id: str | None = None) -> int:
    """Rows currently stored, optionally scoped to one session."""
    conn = open_index(db_path)
    try:
        if session_id is None:
            sql = f"SELECT COUNT(*) FROM {FTS_TABLE}"
            params: tuple[Any, ...] = ()
        else:
            sql = f"SELECT COUNT(*) FROM {FTS_TABLE} WHERE session_id = ?"
            params = (str(session_id),)
        return int(conn.execute(sql, params).fetchone()[0])
    finally:
        conn.close()
