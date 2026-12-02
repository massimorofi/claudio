"""Session store: the JSONL audit mirror (framework-free half).

Upstream this module also created the OpenAI SDK's ``SQLiteSession`` — the
model-facing conversation store. That half belongs to the engine, which owns
the framework. What is left here is the part that never needed it: the
append-only JSONL transcript that powers ``GET /sessions/{id}/messages`` and
survives even if the engine's store is reset.

The model-facing store is described by :class:`ConversationStore` so core can
reason about it (read items, clear, replace) without knowing who provides it.

Every append also feeds the derived full-text index in
:mod:`claudio_core.session_index`. The JSONL file stays the source of truth: an
index write that fails is logged and ignored, and
``session_index.reconcile_session_index()`` repairs the difference later.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from . import session_index

logger = logging.getLogger(__name__)


@runtime_checkable
class ConversationStore(Protocol):
    """The model-facing conversation history.

    An engine supplies one of these. The item shape is the OpenAI-style
    message dict (``{"role": ..., "content": ...}``), which every engine in
    play can produce; core only reads and replaces, never mutates in place.
    """

    async def get_items(self) -> list[dict[str, Any]]:
        """Return the conversation as a list of message dicts."""
        ...

    async def add_items(self, items: list[dict[str, Any]]) -> None:
        """Append messages to the conversation."""
        ...

    async def clear_session(self) -> None:
        """Drop the conversation."""
        ...


class SessionStore:
    """Append-only JSONL transcript, one file per session."""

    def __init__(self, data_dir: Path, db_path: Path | None = None) -> None:
        self.data_dir = data_dir
        self.sessions_dir = data_dir / "sessions"
        self.sessions_dir.mkdir(parents=True, exist_ok=True)
        # The derived full-text index lives in the main database, which by
        # convention sits next to the transcript directory. Callers that put it
        # elsewhere pass ``db_path``.
        self.db_path = Path(db_path) if db_path is not None else session_index.default_db_path(data_dir)
        self._line_counts: dict[str, int] = {}

    def _transcript_path(self, session_id: str) -> Path:
        return self.sessions_dir / f"{session_id}.jsonl"

    def _peek_line_no(self, session_id: str) -> int:
        """Line index the next appended entry will occupy."""
        count = self._line_counts.get(session_id)
        if count is None:
            path = self._transcript_path(session_id)
            count = 0
            if path.exists():
                with open(path, "rb") as f:
                    count = sum(1 for line in f if line.strip())
        return count

    def index_line(self, session_id: str, entry: dict[str, Any], line_no: int) -> int:
        """Mirror one transcript line into the full-text index.

        Best-effort by design: the JSONL transcript is the source of truth and
        ``reconcile_session_index()`` repairs anything missed, so an index
        failure must never lose or delay an audit entry.
        """
        try:
            return session_index.index_transcript_line(self.db_path, session_id, entry, line_no)
        except Exception:  # noqa: BLE001 - indexing must not break the audit mirror
            logger.warning(
                "session index append failed for %s line %s", session_id, line_no,
                exc_info=True,
            )
            return 0

    def append(self, session_id: str, entry: dict[str, Any]) -> None:
        """Append one event to the JSONL transcript and to the search index."""
        entry = dict(entry)
        entry.setdefault("ts", datetime.now(timezone.utc).isoformat())
        line_no = self._peek_line_no(session_id)
        with open(self._transcript_path(session_id), "a") as f:
            f.write(json.dumps(entry, default=str) + "\n")
        self._line_counts[session_id] = line_no + 1
        self.index_line(session_id, entry, line_no)

    def read(self, session_id: str) -> list[dict[str, Any]]:
        path = self._transcript_path(session_id)
        if not path.exists():
            return []
        out: list[dict[str, Any]] = []
        with open(path) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
        return out

    def drop_index(self, session_id: str) -> int:
        """Remove a session's rows from the derived full-text index."""
        try:
            return session_index.delete_session_index(self.db_path, session_id)
        except Exception:  # noqa: BLE001 - see index_line
            logger.warning("session index delete failed for %s", session_id, exc_info=True)
            return 0

    def clear(self, session_id: str) -> None:
        path = self._transcript_path(session_id)
        self._line_counts[session_id] = 0
        if path.exists():
            path.unlink()
        # The transcript is gone, so its indexed text must go with it.
        self.drop_index(session_id)

    def delete(self, session_id: str) -> None:
        self.clear(session_id)

    @staticmethod
    def repair_orphans(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Ensure every tool_call has a matching tool_result (Claudio §6.7).

        Any tool_call without a result gets a synthesized error result appended,
        so the rendered transcript is always well-formed.
        """
        result_ids = {
            e.get("call_id")
            for e in entries
            if e.get("type") == "tool_result" and e.get("call_id")
        }
        repaired = list(entries)
        for e in entries:
            if e.get("type") == "tool_call" and e.get("call_id") not in result_ids:
                repaired.append(
                    {
                        "type": "tool_result",
                        "call_id": e.get("call_id"),
                        "name": e.get("name"),
                        "output": "No result recorded (interrupted)",
                        "is_error": True,
                        "synthetic": True,
                    }
                )
        return repaired


__all__ = ["SessionStore", "ConversationStore"]
