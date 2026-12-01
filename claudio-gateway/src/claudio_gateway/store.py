"""Gateway-owned SQLite persistence.

The gateway keeps its *own* database file. It never opens the backend's
database (the file name built from ``FORBIDDEN_DB_NAME`` in
:mod:`claudio_gateway.config`), and :class:`GatewayStore` refuses to construct
itself against it.

Four things are persisted here:

``conversation_mappings``
    ``(platform, platform_account, chat_id, thread_id) -> claudio session_id``.
    The binding is immutable: re-upserting an existing conversation returns the
    session id that was stored first, so a restart never silently re-parents a
    chat onto a different Claudio session.
``inbound_receipts``
    idempotency ledger with a UNIQUE index on
    ``(platform, platform_account, inbound_event_id)`` so a redelivered webhook
    is recognised as a duplicate instead of run twice.
``outbox``
    outbound delivery queue with attempt count, next-attempt time and terminal
    ``dead_letter`` state, keyed by a UNIQUE delivery (idempotency) key.
``run_stream_cursors``
    the last Claudio SSE cursor seen per run, so a reconnect resumes instead of
    replaying.

Only stdlib ``sqlite3`` is used, and every statement is parameterised.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Mapping, Sequence

from .config import FORBIDDEN_DB_NAME, DatabaseSettings
from .contracts import ConversationKey, InboundMessage, OutboundMessage

__all__ = [
    "ConversationMapping",
    "GatewayStore",
    "OutboxRow",
    "OutboxState",
    "StoreError",
    "StoreConflict",
]


class StoreError(RuntimeError):
    """Invalid store usage or an illegal state transition."""


class StoreConflict(StoreError):
    """A write would break a uniqueness guarantee of the gateway store."""


class OutboxState(str, Enum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    DELIVERED = "delivered"
    FAILED = "failed"
    DEAD_LETTER = "dead_letter"


#: Legal outbox transitions. Anything else is a programming error.
_ALLOWED_TRANSITIONS: dict[OutboxState, frozenset[OutboxState]] = {
    OutboxState.PENDING: frozenset({OutboxState.IN_PROGRESS, OutboxState.DEAD_LETTER}),
    OutboxState.IN_PROGRESS: frozenset(
        {OutboxState.DELIVERED, OutboxState.FAILED, OutboxState.DEAD_LETTER, OutboxState.PENDING}
    ),
    OutboxState.FAILED: frozenset({OutboxState.PENDING, OutboxState.IN_PROGRESS, OutboxState.DEAD_LETTER}),
    OutboxState.DELIVERED: frozenset(),
    OutboxState.DEAD_LETTER: frozenset(),
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS conversation_mappings (
    platform           TEXT NOT NULL,
    platform_account   TEXT NOT NULL,
    chat_id            TEXT NOT NULL,
    thread_id          TEXT NOT NULL DEFAULT '',
    session_id         TEXT NOT NULL,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    PRIMARY KEY (platform, platform_account, chat_id, thread_id)
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_conversation_session
    ON conversation_mappings (session_id);

CREATE TABLE IF NOT EXISTS inbound_receipts (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    platform           TEXT NOT NULL,
    platform_account   TEXT NOT NULL,
    inbound_event_id   TEXT NOT NULL,
    chat_id            TEXT NOT NULL DEFAULT '',
    thread_id          TEXT NOT NULL DEFAULT '',
    sender_id          TEXT NOT NULL DEFAULT '',
    received_at        TEXT NOT NULL,
    payload_json       TEXT NOT NULL DEFAULT '{}',
    UNIQUE (platform, platform_account, inbound_event_id)
);

CREATE INDEX IF NOT EXISTS idx_inbound_received
    ON inbound_receipts (received_at);

CREATE TABLE IF NOT EXISTS outbox (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    delivery_key       TEXT NOT NULL,
    platform           TEXT NOT NULL,
    platform_account   TEXT NOT NULL,
    chat_id            TEXT NOT NULL,
    thread_id          TEXT NOT NULL DEFAULT '',
    payload_json       TEXT NOT NULL,
    state              TEXT NOT NULL CHECK (state IN
                        ('pending','in_progress','delivered','failed','dead_letter')),
    attempt_count      INTEGER NOT NULL DEFAULT 0,
    max_attempts       INTEGER NOT NULL DEFAULT 5,
    next_attempt_at    TEXT,
    lease_expires_at   TEXT,
    last_error         TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    completed_at       TEXT,
    UNIQUE (delivery_key)
);

CREATE INDEX IF NOT EXISTS idx_outbox_due
    ON outbox (state, next_attempt_at);

CREATE TABLE IF NOT EXISTS run_stream_cursors (
    run_id             TEXT PRIMARY KEY,
    session_id         TEXT,
    cursor             TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);
"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse(text: object) -> datetime | None:
    if not text:
        return None
    raw = str(text)
    try:
        return datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:  # pragma: no cover - defensive
        return None


@dataclass(frozen=True)
class ConversationMapping:
    platform: str
    platform_account: str
    chat_id: str
    thread_id: str
    session_id: str
    created_at: str
    updated_at: str

    @property
    def key(self) -> ConversationKey:
        return ConversationKey(
            self.platform, self.platform_account, self.chat_id, self.thread_id or None
        )


@dataclass(frozen=True)
class OutboxRow:
    id: int
    delivery_key: str
    platform: str
    platform_account: str
    chat_id: str
    thread_id: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    state: OutboxState = OutboxState.PENDING
    attempt_count: int = 0
    max_attempts: int = 5
    next_attempt_at: str | None = None
    last_error: str | None = None
    created_at: str = ""
    updated_at: str = ""

    @property
    def key(self) -> ConversationKey:
        return ConversationKey(
            self.platform, self.platform_account, self.chat_id, self.thread_id or None
        )

    @property
    def terminal(self) -> bool:
        return self.state in (OutboxState.DELIVERED, OutboxState.DEAD_LETTER)


class GatewayStore:
    """SQLite store owned exclusively by the gateway.

    The connection is opened once and guarded by a lock, so the store is safe to
    use from the gateway's worker threads. ``isolation_level=None`` puts SQLite
    in autocommit mode and each multi-statement operation wraps itself in an
    explicit ``BEGIN IMMEDIATE`` transaction.
    """

    def __init__(self, db_path: str | Path, *, busy_timeout_ms: int = 10_000) -> None:
        path = Path(db_path)
        if path.name.lower() == FORBIDDEN_DB_NAME:
            raise StoreError(
                "refusing to open the backend database: the gateway must use its own file"
            )
        self._db_path = path
        self._lock = threading.RLock()
        if path.parent != Path(""):
            path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(
            str(path),
            check_same_thread=False,
            isolation_level=None,
            timeout=busy_timeout_ms / 1000.0,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.executescript(_SCHEMA)

    # -- lifecycle -------------------------------------------------------
    @classmethod
    def from_settings(cls, settings: DatabaseSettings | Any) -> "GatewayStore":
        """Open the store described by ``DatabaseSettings`` (or full ``Settings``)."""
        database = getattr(settings, "database", settings)
        return cls(database.db_path)

    @property
    def db_path(self) -> Path:
        return self._db_path

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "GatewayStore":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- internals -------------------------------------------------------
    def _execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._conn.execute(sql, tuple(params))

    def _fetchone(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, tuple(params)).fetchone()

    def _fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, tuple(params)).fetchall())

    # -- conversation mappings --------------------------------------------
    def bind_session(
        self,
        key: ConversationKey,
        session_id: str,
        *,
        allow_existing: bool = True,
    ) -> str:
        """Bind ``key`` to ``session_id`` and return the *effective* session id.

        Idempotent: if the conversation already has a session, the stored one is
        returned unchanged (``session_id`` is ignored) unless
        ``allow_existing=False``, in which case a :class:`StoreConflict` is
        raised. A session id already bound to a *different* conversation always
        conflicts.
        """
        session_id = str(session_id or "").strip()
        if not session_id:
            raise StoreError("session_id is required to bind a conversation")
        platform, account, chat_id, thread_id = key.storage_tuple
        moment = _iso(_now())
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT session_id FROM conversation_mappings "
                    "WHERE platform=? AND platform_account=? AND chat_id=? AND thread_id=?",
                    (platform, account, chat_id, thread_id),
                ).fetchone()
                if row is not None:
                    stored = row["session_id"]
                    if stored != session_id and not allow_existing:
                        raise StoreConflict(
                            f"conversation {key.canonical} is already bound to "
                            f"session {stored!r}"
                        )
                    self._conn.execute(
                        "UPDATE conversation_mappings SET updated_at=? "
                        "WHERE platform=? AND platform_account=? AND chat_id=? AND thread_id=?",
                        (
                            moment,
                            platform,
                            account,
                            chat_id,
                            thread_id,
                        ),
                    )
                    self._conn.execute("COMMIT")
                    return stored
                clash = self._conn.execute(
                    "SELECT platform, platform_account, chat_id, thread_id "
                    "FROM conversation_mappings WHERE session_id=?",
                    (session_id,),
                ).fetchone()
                if clash is not None:
                    raise StoreConflict(
                        f"session {session_id!r} is already bound to another conversation"
                    )
                self._conn.execute(
                    "INSERT INTO conversation_mappings "
                    "(platform, platform_account, chat_id, thread_id, session_id, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?)",
                    (platform, account, chat_id, thread_id, session_id, moment, moment),
                )
                self._conn.execute("COMMIT")
                return session_id
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    # Backwards-friendly alias used by the pipeline.
    upsert_conversation = bind_session

    def get_session_id(self, key: ConversationKey) -> str | None:
        platform, account, chat_id, thread_id = key.storage_tuple
        row = self._fetchone(
            "SELECT session_id FROM conversation_mappings "
            "WHERE platform=? AND platform_account=? AND chat_id=? AND thread_id=?",
            (platform, account, chat_id, thread_id),
        )
        return None if row is None else row["session_id"]

    def get_conversation(self, key: ConversationKey) -> ConversationMapping | None:
        platform, account, chat_id, thread_id = key.storage_tuple
        row = self._fetchone(
            "SELECT * FROM conversation_mappings "
            "WHERE platform=? AND platform_account=? AND chat_id=? AND thread_id=?",
            (platform, account, chat_id, thread_id),
        )
        return None if row is None else _mapping_from_row(row)

    def list_conversations(self, *, platform: str | None = None) -> list[ConversationMapping]:
        if platform is None:
            rows = self._fetchall("SELECT * FROM conversation_mappings ORDER BY created_at")
        else:
            rows = self._fetchall(
                "SELECT * FROM conversation_mappings WHERE platform=? ORDER BY created_at",
                (platform.lower(),),
            )
        return [_mapping_from_row(r) for r in rows]

    def unbind_conversation(self, key: ConversationKey) -> bool:
        platform, account, chat_id, thread_id = key.storage_tuple
        cursor = self._execute(
            "DELETE FROM conversation_mappings "
            "WHERE platform=? AND platform_account=? AND chat_id=? AND thread_id=?",
            (platform, account, chat_id, thread_id),
        )
        return cursor.rowcount > 0

    # -- inbound receipts -------------------------------------------------
    def record_inbound(
        self,
        message: InboundMessage | None = None,
        *,
        platform: str | None = None,
        platform_account: str | None = None,
        inbound_event_id: str | None = None,
        chat_id: str | None = None,
        thread_id: str | None = None,
        sender_id: str | None = None,
        received_at: datetime | str | None = None,
        payload: Mapping[str, Any] | None = None,
        strict: bool = False,
    ) -> str:
        """Insert one inbound receipt.

        Returns ``"inserted"`` the first time and ``"duplicate"`` for any repeat
        of ``(platform, platform_account, inbound_event_id)``. With
        ``strict=True`` the duplicate surfaces as :class:`sqlite3.IntegrityError`
        instead of a return code.
        """
        if message is not None:
            platform, account, event_id = message.dedupe_tuple
            chat_id = message.conversation.chat_id
            thread_id = message.conversation.thread_id or ""
            sender_id = message.sender_id
            received_at = message.receipt_time
            payload = {"text": message.text, "media": len(message.media_refs)}
        else:
            platform = str(platform or "").strip().lower()
            account = str(platform_account or "").strip().lower()
            event_id = str(inbound_event_id or "").strip()
            if not (platform and account and event_id):
                raise StoreError(
                    "platform, platform_account and inbound_event_id are required"
                )
            chat_id = str(chat_id or "")
            thread_id = str(thread_id or "")
            sender_id = str(sender_id or "")
        moment = _iso(_now() if received_at is None else _coerce_dt(received_at))
        body = json.dumps(dict(payload or {}), sort_keys=True, default=str)
        try:
            self._execute(
                "INSERT INTO inbound_receipts "
                "(platform, platform_account, inbound_event_id, chat_id, thread_id, "
                " sender_id, received_at, payload_json) VALUES (?,?,?,?,?,?,?,?)",
                (platform, account, event_id, chat_id, thread_id, sender_id, moment, body),
            )
        except sqlite3.IntegrityError:
            if strict:
                raise
            return "duplicate"
        return "inserted"

    def has_inbound(
        self, platform: str, platform_account: str, inbound_event_id: str
    ) -> bool:
        row = self._fetchone(
            "SELECT 1 FROM inbound_receipts "
            "WHERE platform=? AND platform_account=? AND inbound_event_id=?",
            (
                str(platform).strip().lower(),
                str(platform_account).strip().lower(),
                str(inbound_event_id).strip(),
            ),
        )
        return row is not None

    def count_inbound(self) -> int:
        row = self._fetchone("SELECT COUNT(*) AS n FROM inbound_receipts")
        return int(row["n"])

    def purge_inbound_older_than(self, cutoff: datetime) -> int:
        cursor = self._execute(
            "DELETE FROM inbound_receipts WHERE received_at < ?", (_iso(cutoff),)
        )
        return cursor.rowcount

    # -- outbox -----------------------------------------------------------
    def enqueue_outbound(
        self,
        message: OutboundMessage | None = None,
        *,
        delivery_key: str | None = None,
        key: ConversationKey | None = None,
        payload: Mapping[str, Any] | None = None,
        max_attempts: int = 5,
        next_attempt_at: datetime | str | None = None,
    ) -> int:
        """Queue an outbound message. Idempotent on ``delivery_key``.

        Re-enqueueing the same delivery key returns the existing row id instead
        of creating a second delivery.
        """
        if message is not None:
            key = message.conversation
            delivery_key = message.delivery_key
            payload = {
                "text": message.payload.text,
                "media": [dict(m.metadata) | {"kind": m.kind, "uri": m.uri} for m in message.payload.media_refs],
                "format": message.payload.format,
                "reply_to_event_id": message.payload.reply_to_event_id,
            }
        delivery_key = str(delivery_key or "").strip()
        if not delivery_key:
            raise StoreError("delivery_key is required to enqueue an outbound message")
        if key is None:
            raise StoreError("a conversation key is required to enqueue an outbound message")
        if max_attempts < 1:
            raise StoreError("max_attempts must be >= 1")
        platform, account, chat_id, thread_id = key.storage_tuple
        moment = _iso(_now())
        due = _iso(_now() if next_attempt_at is None else _coerce_dt(next_attempt_at))
        body = json.dumps(dict(payload or {}), sort_keys=True, default=str)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                existing = self._conn.execute(
                    "SELECT id FROM outbox WHERE delivery_key=?", (delivery_key,)
                ).fetchone()
                if existing is not None:
                    self._conn.execute("COMMIT")
                    return int(existing["id"])
                cursor = self._conn.execute(
                    "INSERT INTO outbox (delivery_key, platform, platform_account, chat_id, "
                    "thread_id, payload_json, state, attempt_count, max_attempts, "
                    "next_attempt_at, created_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,0,?,?,?,?)",
                    (
                        delivery_key,
                        platform,
                        account,
                        chat_id,
                        thread_id,
                        body,
                        OutboxState.PENDING.value,
                        int(max_attempts),
                        due,
                        moment,
                        moment,
                    ),
                )
                self._conn.execute("COMMIT")
                return int(cursor.lastrowid)
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def claim_next_outbox(
        self,
        *,
        now: datetime | None = None,
        lease_seconds: float = 60.0,
        platform: str | None = None,
    ) -> OutboxRow | None:
        """Atomically move one due row ``pending``/``failed`` -> ``in_progress``.

        ``attempt_count`` is incremented here, so a crash mid-delivery still
        counts as an attempt and the row eventually dead-letters instead of
        looping forever.

        ``platform`` restricts the claim to one platform, which lets the delivery
        worker respect a per-platform rate limit without burning attempts on
        rows it is not allowed to send yet.
        """
        moment = now or _now()
        sql = (
            "SELECT * FROM outbox "
            "WHERE (state IN ('pending','failed') "
            "       AND (next_attempt_at IS NULL OR next_attempt_at <= ?)) "
        )
        params: list[Any] = [_iso(moment)]
        if platform is not None:
            sql += "AND platform=? "
            params.append(str(platform))
        sql += "ORDER BY next_attempt_at IS NULL, next_attempt_at, id LIMIT 1"
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(sql, params).fetchone()
                if row is None:
                    self._conn.execute("COMMIT")
                    return None
                self._conn.execute(
                    "UPDATE outbox SET state='in_progress', attempt_count=attempt_count+1, "
                    "lease_expires_at=?, updated_at=? WHERE id=?",
                    (
                        _iso(moment + timedelta(seconds=max(lease_seconds, 1.0))),
                        _iso(moment),
                        row["id"],
                    ),
                )
                claimed = self._conn.execute(
                    "SELECT * FROM outbox WHERE id=?", (row["id"],)
                ).fetchone()
                self._conn.execute("COMMIT")
                return _row_from_record(claimed)
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def transition_outbox(
        self,
        outbox_id: int,
        to_state: OutboxState | str,
        *,
        error: str | None = None,
        next_attempt_at: datetime | str | None = None,
        now: datetime | None = None,
    ) -> OutboxRow:
        """Force a legal state transition (raises :class:`StoreError` otherwise)."""
        target = _as_state(to_state)
        current = self.get_outbox(outbox_id)
        if current is None:
            raise StoreError(f"outbox row {outbox_id} does not exist")
        if target not in _ALLOWED_TRANSITIONS[current.state]:
            raise StoreError(
                f"illegal outbox transition {current.state.value} -> {target.value}"
            )
        moment = now or _now()
        due = (
            _iso(_coerce_dt(next_attempt_at))
            if next_attempt_at is not None
            else current.next_attempt_at
        )
        completed = _iso(moment) if target in (OutboxState.DELIVERED, OutboxState.DEAD_LETTER) else None
        self._execute(
            "UPDATE outbox SET state=?, last_error=COALESCE(?, last_error), "
            "next_attempt_at=?, completed_at=COALESCE(?, completed_at), updated_at=? WHERE id=?",
            (target.value, error, due, completed, _iso(moment), outbox_id),
        )
        row = self.get_outbox(outbox_id)
        if row is None:  # pragma: no cover - defensive
            raise StoreError(f"outbox row {outbox_id} disappeared")
        return row

    def mark_outbox_delivered(self, outbox_id: int, *, now: datetime | None = None) -> OutboxRow:
        return self.transition_outbox(outbox_id, OutboxState.DELIVERED, now=now)

    def mark_outbox_failed(
        self,
        outbox_id: int,
        error: str,
        *,
        backoff_base_seconds: float = 2.0,
        backoff_max_seconds: float = 900.0,
        now: datetime | None = None,
    ) -> OutboxRow:
        """Record a failed attempt.

        ``failed`` when another attempt remains (with an exponential backoff
        ``next_attempt_at``), ``dead_letter`` once ``attempt_count`` has reached
        ``max_attempts``.
        """
        moment = now or _now()
        row = self.get_outbox(outbox_id)
        if row is None:
            raise StoreError(f"outbox row {outbox_id} does not exist")
        if row.attempt_count >= row.max_attempts:
            return self.transition_outbox(
                outbox_id, OutboxState.DEAD_LETTER, error=error, now=moment
            )
        delay = min(
            backoff_max_seconds,
            backoff_base_seconds * (2 ** max(row.attempt_count - 1, 0)),
        )
        return self.transition_outbox(
            outbox_id,
            OutboxState.FAILED,
            error=error,
            next_attempt_at=moment + timedelta(seconds=delay),
            now=moment,
        )

    def requeue_due_outbox(self, *, now: datetime | None = None) -> int:
        """Move every due ``failed`` row back to ``pending`` for another attempt."""
        cursor = self._execute(
            "UPDATE outbox SET state='pending', updated_at=? "
            "WHERE state='failed' AND (next_attempt_at IS NULL OR next_attempt_at <= ?)",
            (_iso(now or _now()), _iso(now or _now())),
        )
        return cursor.rowcount

    def requeue_expired_leases(self, *, now: datetime | None = None) -> int:
        """Return rows whose lease expired (worker died mid-delivery) to ``failed``."""
        cursor = self._execute(
            "UPDATE outbox SET state='failed', updated_at=? "
            "WHERE state='in_progress' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?",
            (_iso(now or _now()), _iso(now or _now())),
        )
        return cursor.rowcount

    def release_outbox(
        self,
        outbox_id: int,
        *,
        next_attempt_at: datetime | str | None = None,
        error: str | None = None,
        now: datetime | None = None,
    ) -> OutboxRow:
        """Give a claimed row back to ``pending`` without counting an attempt.

        The delivery worker uses this when a row is *not* attempted at all (for
        example its platform rate limit has no budget left), so throttling never
        consumes one of the row's real delivery attempts.
        """
        moment = now or _now()
        due = _iso(_coerce_dt(next_attempt_at)) if next_attempt_at is not None else None
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._conn.execute(
                    "UPDATE outbox SET state='pending', "
                    "attempt_count=MAX(attempt_count-1, 0), "
                    "lease_expires_at=NULL, "
                    "next_attempt_at=COALESCE(?, next_attempt_at), "
                    "last_error=COALESCE(?, last_error), updated_at=? "
                    "WHERE id=? AND state='in_progress'",
                    (due, error, _iso(moment), int(outbox_id)),
                )
                if cursor.rowcount != 1:
                    self._conn.execute("ROLLBACK")
                    raise StoreError(
                        f"outbox row {outbox_id} is not in progress and cannot be released"
                    )
                row = self._conn.execute(
                    "SELECT * FROM outbox WHERE id=?", (int(outbox_id),)
                ).fetchone()
                self._conn.execute("COMMIT")
                return _row_from_record(row)
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def get_outbox(self, outbox_id: int) -> OutboxRow | None:
        row = self._fetchone("SELECT * FROM outbox WHERE id=?", (outbox_id,))
        return None if row is None else _row_from_record(row)

    def get_outbox_by_key(self, delivery_key: str) -> OutboxRow | None:
        row = self._fetchone("SELECT * FROM outbox WHERE delivery_key=?", (str(delivery_key),))
        return None if row is None else _row_from_record(row)

    def outbox_state(self, outbox_id: int) -> OutboxState:
        row = self.get_outbox(outbox_id)
        if row is None:
            raise StoreError(f"outbox row {outbox_id} does not exist")
        return row.state

    def list_outbox(self, state: OutboxState | str | None = None) -> list[OutboxRow]:
        if state is None:
            rows = self._fetchall("SELECT * FROM outbox ORDER BY id")
        else:
            rows = self._fetchall(
                "SELECT * FROM outbox WHERE state=? ORDER BY id", (_as_state(state).value,)
            )
        return [_row_from_record(r) for r in rows]

    def dead_letters(self) -> list[OutboxRow]:
        return self.list_outbox(OutboxState.DEAD_LETTER)

    # -- Claudio SSE cursors ----------------------------------------------
    def set_run_cursor(
        self, run_id: str, cursor: str | int | None, *, session_id: str | None = None
    ) -> None:
        """Persist the last SSE cursor seen for ``run_id``."""
        run_id = str(run_id or "").strip()
        if not run_id:
            raise StoreError("run_id is required to store a stream cursor")
        value = "" if cursor is None else str(cursor)
        self._execute(
            "INSERT INTO run_stream_cursors (run_id, session_id, cursor, updated_at) "
            "VALUES (?,?,?,?) "
            "ON CONFLICT(run_id) DO UPDATE SET cursor=excluded.cursor, "
            "session_id=COALESCE(excluded.session_id, run_stream_cursors.session_id), "
            "updated_at=excluded.updated_at",
            (run_id, session_id, value, _iso(_now())),
        )

    def get_run_cursor(self, run_id: str) -> str | None:
        row = self._fetchone(
            "SELECT cursor FROM run_stream_cursors WHERE run_id=?", (str(run_id),)
        )
        if row is None:
            return None
        return row["cursor"] or None

    def clear_run_cursor(self, run_id: str) -> bool:
        result = self._execute(
            "DELETE FROM run_stream_cursors WHERE run_id=?", (str(run_id),)
        )
        return result.rowcount > 0

    # -- maintenance ------------------------------------------------------
    def vacuum(self) -> None:
        with self._lock:
            self._conn.execute("VACUUM")


def _as_state(value: OutboxState | str) -> OutboxState:
    """Coerce a state to :class:`OutboxState` (str-mixin enums do not ``str()`` back)."""
    if isinstance(value, OutboxState):
        return value
    try:
        return OutboxState(str(value).strip().lower())
    except ValueError:
        raise StoreError(
            f"unknown outbox state {str(value)!r}; expected one of "
            f"{sorted(s.value for s in OutboxState)}"
        ) from None


def _coerce_dt(value: datetime | str) -> datetime:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    parsed = _parse(value)
    if parsed is None:
        raise StoreError(f"not a timestamp: {type(value).__name__}")
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _mapping_from_row(row: sqlite3.Row) -> ConversationMapping:
    return ConversationMapping(
        platform=row["platform"],
        platform_account=row["platform_account"],
        chat_id=row["chat_id"],
        thread_id=row["thread_id"],
        session_id=row["session_id"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _row_from_record(row: sqlite3.Row) -> OutboxRow:
    try:
        payload = json.loads(row["payload_json"] or "{}")
    except json.JSONDecodeError:  # pragma: no cover - defensive
        payload = {}
    return OutboxRow(
        id=int(row["id"]),
        delivery_key=row["delivery_key"],
        platform=row["platform"],
        platform_account=row["platform_account"],
        chat_id=row["chat_id"],
        thread_id=row["thread_id"],
        payload=payload,
        state=OutboxState(row["state"]),
        attempt_count=int(row["attempt_count"]),
        max_attempts=int(row["max_attempts"]),
        next_attempt_at=row["next_attempt_at"],
        last_error=row["last_error"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )
