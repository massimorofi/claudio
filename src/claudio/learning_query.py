"""Query interface over the executor learning store.

The executor records learnings (validated lessons from finished runs) and
callers need to retrieve the ones *applicable to the current context*: a
learning earned while working on codebase ``acme/app`` with context tags
``["pytest", "ci"]`` should surface for a query asking for those tags on that
codebase, and for nothing else.

This module provides that retrieval layer:

* :meth:`LearningQueryStore.record` stores a learning with its context tags
  and codebase.
* :meth:`LearningQueryStore.query_learnings` filters the recorded learnings:
  the ``tags`` filter uses **AND semantics** (an entry matches only if it
  carries *every* requested tag) and the ``codebase`` filter is an **exact
  match** on the stored codebase identity. Filters combine with AND; omitting
  a filter (``None`` or empty) disables that dimension, and a query with no
  filters returns everything.
* :func:`ingest_learning_memory_entries` bridges the existing repo-scoped
  executor learning store (``claudio_core.learning_memory`` rows:
  ``repo_key``/``category``/``title``/``content``) into this query interface,
  mapping ``repo_key`` to the codebase and ``category`` to a context tag.

Entries are returned as plain dicts (defensive copies), so callers never
mutate the store through a result.
"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from typing import Any, Iterable


def _normalize_tag(tag: Any) -> str:
    text = str(tag).strip()
    if not text:
        raise ValueError("learning tags must be non-empty strings")
    return text.casefold()


def _normalize_tags(tags: Iterable[Any] | None) -> tuple[str, ...]:
    if tags is None:
        return ()
    normalized = tuple(dict.fromkeys(_normalize_tag(t) for t in tags))
    return normalized


def _normalize_codebase(codebase: Any) -> str | None:
    if codebase is None:
        return None
    text = str(codebase).strip()
    return text or None


class LearningQueryStore:
    """In-memory learning store with a tag/codebase query interface.

    Thread-safe for record and query: a single lock guards the entry list
    and the id counter.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: list[dict[str, Any]] = []
        self._next_id = 1

    def record(
        self,
        content: str,
        *,
        tags: Iterable[str] | None = None,
        codebase: str | None = None,
        **metadata: Any,
    ) -> dict[str, Any]:
        """Record one learning with its context tags and codebase.

        ``content`` is the learning text; ``tags`` are context tags (order
        and duplicates are irrelevant, matching is case-insensitive);
        ``codebase`` is the exact codebase identity the learning applies to
        (``None`` records a codebase-agnostic learning). Extra keyword
        arguments are kept as metadata. Returns a copy of the stored entry.
        """
        text = str(content).strip()
        if not text:
            raise ValueError("learning content is required and must be non-empty")
        entry_tags = _normalize_tags(tags)
        entry_codebase = _normalize_codebase(codebase)
        with self._lock:
            entry: dict[str, Any] = {
                "id": self._next_id,
                "content": text,
                "tags": list(entry_tags),
                "codebase": entry_codebase,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "metadata": dict(metadata),
            }
            self._next_id += 1
            self._entries.append(entry)
        return self._copy(entry)

    def query_learnings(
        self,
        *,
        tags: Iterable[str] | None = None,
        codebase: str | None = None,
    ) -> list[dict[str, Any]]:
        """Recorded learnings matching the filters, oldest first.

        ``tags`` uses AND semantics: an entry is returned only if it carries
        every requested tag. ``codebase`` is an exact match against the
        stored codebase identity. Both filters combine; a missing (``None``
        or empty) filter matches everything on that dimension, so a query
        with no filters returns all recorded learnings.
        """
        wanted_tags = set(_normalize_tags(tags))
        wanted_codebase = _normalize_codebase(codebase)
        with self._lock:
            matches = [
                self._copy(e)
                for e in self._entries
                if self._matches(e, wanted_tags, wanted_codebase)
            ]
        return matches

    def all(self) -> list[dict[str, Any]]:
        """Every recorded learning, oldest first."""
        with self._lock:
            return [self._copy(e) for e in self._entries]

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)

    @staticmethod
    def _matches(
        entry: dict[str, Any],
        wanted_tags: set[str],
        wanted_codebase: str | None,
    ) -> bool:
        if wanted_codebase is not None and entry["codebase"] != wanted_codebase:
            return False
        if wanted_tags and not wanted_tags.issubset(set(entry["tags"])):
            return False
        return True

    @staticmethod
    def _copy(entry: dict[str, Any]) -> dict[str, Any]:
        clone = dict(entry)
        clone["tags"] = list(entry["tags"])
        clone["metadata"] = dict(entry["metadata"])
        return clone


def ingest_learning_memory_entries(
    store: LearningQueryStore,
    entries: Iterable[dict[str, Any]],
) -> int:
    """Load rows from the existing executor learning store into ``store``.

    Accepts the dict rows produced by
    ``claudio_core.learning_memory.list_actioned_learnings`` (keys
    ``repo_key``, ``category``, ``title``, ``content``, ...): the normalized
    ``repo_key`` becomes the codebase and the ``category`` becomes a context
    tag, so learnings already earned by the executor become queryable
    through :meth:`LearningQueryStore.query_learnings`. Returns the number
    of entries ingested.
    """
    count = 0
    for row in entries:
        content = str(row.get("content") or row.get("title") or "").strip()
        if not content:
            continue
        tags: list[str] = []
        category = str(row.get("category") or "").strip()
        if category:
            tags.append(category)
        store.record(
            content,
            tags=tags,
            codebase=row.get("repo_key"),
            source_id=row.get("id"),
            title=row.get("title"),
        )
        count += 1
    return count


_default_store = LearningQueryStore()


def get_default_store() -> LearningQueryStore:
    """Process-wide default :class:`LearningQueryStore`."""
    return _default_store


def record_learning(
    content: str,
    *,
    tags: Iterable[str] | None = None,
    codebase: str | None = None,
    **metadata: Any,
) -> dict[str, Any]:
    """Record a learning on the default store. See :meth:`LearningQueryStore.record`."""
    return _default_store.record(content, tags=tags, codebase=codebase, **metadata)


def query_learnings(
    *,
    tags: Iterable[str] | None = None,
    codebase: str | None = None,
) -> list[dict[str, Any]]:
    """Query the default store. See :meth:`LearningQueryStore.query_learnings`."""
    return _default_store.query_learnings(tags=tags, codebase=codebase)
