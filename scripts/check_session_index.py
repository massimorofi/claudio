"""Stdlib-only checks for the derived session full-text index.

Run with a plain interpreter, no pytest and no ruff:

    python scripts/check_session_index.py
"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

# The worktree's claudio-core/src must win over any installed copy.
WORKTREE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(WORKTREE / "claudio-core" / "src"))

from claudio_core import session_index  # noqa: E402
from claudio_core.db import SCHEMA  # noqa: E402
from claudio_core.session_store import SessionStore  # noqa: E402

PHRASE = "zephyr canister protocol"
SECRET = "sk-ant-API0sVeryLongRandomStuff9f3a2b1c"
SECRET_TAIL = "VeryLongRandomStuff9f3a2b1c"


def make_db(db_path: Path) -> None:
    """Create the database from the shipped SCHEMA (proves the DDL lives there)."""
    conn = sqlite3.connect(str(db_path))
    try:
        with conn:
            conn.executescript(SCHEMA)
    finally:
        conn.close()


def add_session(db_path: Path, session_id: str, title: str, workspace: str) -> None:
    conn = sqlite3.connect(str(db_path))
    try:
        with conn:
            conn.execute(
                "INSERT INTO claudio_sessions "
                "(id, title, created_at, updated_at, workspace_dir, workspace_origin) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (session_id, title, "2026-12-02T00:00:00+00:00", "2026-12-02T00:00:00+00:00",
                 workspace, "webui"),
            )
    finally:
        conn.close()


def raw_bodies(db_path: Path) -> list[str]:
    conn = sqlite3.connect(str(db_path))
    try:
        return [r[0] for r in conn.execute(
            f"SELECT body FROM {session_index.FTS_TABLE} ORDER BY session_id, message_id"
        )]
    finally:
        conn.close()


def hit_keys(rows: list[dict]) -> set[tuple[str, str]]:
    return {(r["session_id"], r["message_id"]) for r in rows}


class IndexFixture(unittest.TestCase):
    """Shared temp-dir scaffolding: DB + JSONL transcripts live in tempfile."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="check_session_index_")
        self.addCleanup(self._tmp.cleanup)
        self.data_dir = Path(self._tmp.name)
        self.db_path = self.data_dir / "claudio.db"
        self.sessions_dir = self.data_dir / "sessions"
        make_db(self.db_path)
        self.store = SessionStore(self.data_dir)

    def new_session(self, session_id: str, title: str = "Billing rewrite",
                    workspace: str = "/work/billing") -> None:
        add_session(self.db_path, session_id, title, workspace)

    def transcript_lines(self, session_id: str) -> list[dict]:
        path = self.sessions_dir / f"{session_id}.jsonl"
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


class TestSchemaPlacement(IndexFixture):
    def test_fts_ddl_is_in_db_schema(self) -> None:
        self.assertIn(session_index.FTS_DDL.strip(), SCHEMA)

    def test_fts_table_exists_after_schema_apply(self) -> None:
        conn = sqlite3.connect(str(self.db_path))
        try:
            names = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE name = ?",
                    (session_index.FTS_TABLE,),
                )
            }
        finally:
            conn.close()
        self.assertEqual(names, {session_index.FTS_TABLE})


class TestAppendPath(IndexFixture):
    def test_user_and_assistant_rows_are_searchable_and_joined(self) -> None:
        self.new_session("s1")
        self.store.append("s1", {"type": "user", "content": f"please apply the {PHRASE} today"})
        self.store.append(
            "s1",
            {"type": "assistant", "content": f"the {PHRASE} has been applied", "run_id": "r1"},
        )

        rows = session_index.search_session_index(self.db_path, PHRASE)
        self.assertEqual(len(rows), 2, f"expected both rows, got {rows}")
        self.assertEqual({r["role"] for r in rows}, {"user", "assistant"})
        for row in rows:
            self.assertEqual(row["title"], "Billing rewrite")
            self.assertEqual(row["workspace_dir"], "/work/billing")
            self.assertEqual(row["workspace_origin"], "webui")
            self.assertEqual(row["session_created_at"], "2026-12-02T00:00:00+00:00")
            self.assertTrue(row["message_id"])

        # The keys address exactly the two transcript lines that were appended.
        self.assertEqual(hit_keys(rows), {("s1", "000000"), ("s1", "000001")})

    def test_raw_match_query_also_hits(self) -> None:
        self.new_session("s1")
        self.store.append("s1", {"type": "user", "content": f"{PHRASE} raw match check"})
        conn = sqlite3.connect(str(self.db_path))
        try:
            found = conn.execute(
                f"SELECT session_id, message_id FROM {session_index.FTS_TABLE} "
                f"WHERE {session_index.FTS_TABLE} MATCH ?",
                (session_index.build_match_query(PHRASE),),
            ).fetchall()
        finally:
            conn.close()
        self.assertEqual(found, [("s1", "000000")])

    def test_reasoning_and_tool_result_are_not_indexed(self) -> None:
        self.new_session("s1")
        self.store.append("s1", {"type": "user", "content": "ship the report"})
        self.store.append(
            "s1", {"type": "reasoning", "content": f"hidden chain of thought about {PHRASE}"}
        )
        self.store.append(
            "s1",
            {"type": "tool_result", "call_id": "c1", "name": "read_file",
             "output": f"tool payload mentioning {PHRASE}"},
        )
        self.store.append(
            "s1", {"type": "tool_call", "call_id": "c1", "name": "read_file",
                   "args": {"path": PHRASE}}
        )
        self.store.append("s1", {"type": "turn_status", "status": "completed"})

        rows = session_index.search_session_index(self.db_path, PHRASE)
        self.assertEqual(rows, [], f"non-visible content leaked into the index: {rows}")
        self.assertEqual(session_index.count_indexed(self.db_path, "s1"), 1)
        # The transcript itself still keeps everything (audit mirror untouched).
        self.assertEqual(len(self.transcript_lines("s1")), 5)

    def test_secret_shaped_value_is_not_retrievable(self) -> None:
        self.new_session("s1")
        self.store.append(
            "s1", {"type": "user", "content": f"my key is {SECRET}, please store it"}
        )
        self.store.append("s1", {"type": "assistant", "content": "I will not store secrets"})

        for probe in (SECRET, SECRET_TAIL, "API0sVeryLongRandomStuff"):
            self.assertEqual(
                session_index.search_session_index(self.db_path, probe),
                [],
                f"secret fragment {probe!r} was retrievable through the index",
            )
        self.assertNotIn(SECRET, " ".join(raw_bodies(self.db_path)))
        # The rest of the message stays searchable.
        self.assertEqual(
            len(session_index.search_session_index(self.db_path, "please store it")), 1
        )

    def test_secret_only_message_is_skipped_entirely(self) -> None:
        self.new_session("s1")
        self.store.append("s1", {"type": "user", "content": SECRET})
        self.assertEqual(session_index.count_indexed(self.db_path, "s1"), 0)

    def test_prose_and_urls_are_not_treated_as_secrets(self) -> None:
        for text in (
            "deploy the billing-service to staging",
            "see https://example.com/api/v1/sessions for details",
            "session c401a688-5647-42bd-b0d1-214b92dc060c finished",
            "timestamp 2026-12-02T13:54:00.000Z",
        ):
            self.assertFalse(
                any(part == session_index.REDACTED
                    for part in session_index.redact_secrets(text)[0].split()),
                f"ordinary text was redacted: {text!r}",
            )


class TestRebuild(IndexFixture):
    def _populate(self, session_id: str = "s1") -> set[tuple[str, str]]:
        self.new_session(session_id)
        self.store.append(session_id, {"type": "user", "content": f"start the {PHRASE} work"})
        self.store.append(session_id, {"type": "reasoning", "content": "ignored scratch pad"})
        self.store.append(
            session_id, {"type": "assistant", "content": f"finished the {PHRASE} work"}
        )
        return hit_keys(session_index.search_session_index(self.db_path, PHRASE))

    def test_rebuild_restores_the_identical_hit_set_from_jsonl(self) -> None:
        before = self._populate()
        self.assertEqual(before, {("s1", "000000"), ("s1", "000002")})

        conn = sqlite3.connect(str(self.db_path))
        try:
            with conn:
                conn.execute(f"DELETE FROM {session_index.FTS_TABLE}")
        finally:
            conn.close()
        self.assertEqual(session_index.search_session_index(self.db_path, PHRASE), [])

        report = session_index.rebuild_session_index(self.db_path)
        self.assertEqual(report["rows"], 2, report)
        self.assertEqual(
            hit_keys(session_index.search_session_index(self.db_path, PHRASE)), before
        )

    def test_rebuild_is_idempotent(self) -> None:
        self._populate()
        first = session_index.rebuild_session_index(self.db_path)
        second = session_index.rebuild_session_index(self.db_path)
        self.assertEqual(first["rows"], second["rows"])
        self.assertEqual(session_index.count_indexed(self.db_path), 2)
        self.assertEqual(
            hit_keys(session_index.search_session_index(self.db_path, PHRASE)),
            {("s1", "000000"), ("s1", "000002")},
        )

    def test_rebuild_recovers_a_row_the_index_missed(self) -> None:
        """A crash after the JSONL write but before the index write is repaired."""
        self.new_session("s1")
        self.store.append("s1", {"type": "user", "content": f"seed the {PHRASE} index"})
        # Simulate the lost index write by appending a line straight to JSONL.
        with open(self.sessions_dir / "s1.jsonl", "a") as handle:
            handle.write(
                json.dumps({"type": "assistant", "content": f"late {PHRASE} reply"}) + "\n"
            )
        self.assertEqual(session_index.count_indexed(self.db_path, "s1"), 1)
        session_index.rebuild_session_index(self.db_path)
        self.assertEqual(session_index.count_indexed(self.db_path, "s1"), 2)


class TestReconcile(IndexFixture):
    def _populate(self) -> None:
        self.new_session("s1")
        self.store.append("s1", {"type": "user", "content": f"reconcile the {PHRASE} now"})
        self.store.append("s1", {"type": "assistant", "content": "done reconciling"})

    def test_dropped_row_is_detected_and_repaired(self) -> None:
        self._populate()
        conn = sqlite3.connect(str(self.db_path))
        try:
            with conn:
                conn.execute(
                    f"DELETE FROM {session_index.FTS_TABLE} "
                    "WHERE session_id = ? AND message_id = ?",
                    ("s1", "000000"),
                )
        finally:
            conn.close()
        self.assertEqual(session_index.search_session_index(self.db_path, PHRASE), [])

        report = session_index.reconcile_session_index(self.db_path)
        self.assertFalse(report["in_sync"], report)
        self.assertEqual(
            report["missing"],
            [{"session_id": "s1", "message_id": "000000", "role": "user"}],
        )
        self.assertEqual(report["inserted"], 1)
        self.assertEqual(report["deleted"], 0)
        # Repaired: the dropped row answers a MATCH again.
        self.assertEqual(
            hit_keys(session_index.search_session_index(self.db_path, PHRASE)),
            {("s1", "000000")},
        )
        # And a second pass has nothing left to report.
        again = session_index.reconcile_session_index(self.db_path)
        self.assertTrue(again["in_sync"], again)
        self.assertEqual(again["missing"], [])
        self.assertEqual(again["orphaned"], [])

    def test_orphaned_row_is_detected_and_removed(self) -> None:
        self._populate()
        conn = sqlite3.connect(str(self.db_path))
        try:
            with conn:
                conn.execute(
                    f"INSERT INTO {session_index.FTS_TABLE} "
                    "(session_id, message_id, run_id, role, created_at, body) "
                    "VALUES (?, ?, '', 'user', '', ?)",
                    ("s1", "000099", f"ghost row about {PHRASE}"),
                )
        finally:
            conn.close()

        report = session_index.reconcile_session_index(self.db_path)
        self.assertFalse(report["in_sync"], report)
        self.assertEqual(report["orphaned"], [{"session_id": "s1", "message_id": "000099"}])
        self.assertEqual(report["deleted"], 1)
        self.assertEqual(
            hit_keys(session_index.search_session_index(self.db_path, PHRASE)),
            {("s1", "000000")},
        )

    def test_orphan_from_a_deleted_transcript_is_removed(self) -> None:
        self._populate()
        (self.sessions_dir / "s1.jsonl").unlink()
        report = session_index.reconcile_session_index(self.db_path)
        self.assertEqual(report["deleted"], 2, report)
        self.assertEqual(session_index.count_indexed(self.db_path), 0)

    def test_reconcile_is_a_no_op_when_in_sync(self) -> None:
        self._populate()
        report = session_index.reconcile_session_index(self.db_path)
        self.assertTrue(report["in_sync"], report)
        self.assertEqual(report["inserted"], 0)
        self.assertEqual(report["deleted"], 0)


class TestDeleteBySession(IndexFixture):
    def test_deleting_a_session_removes_its_indexed_text(self) -> None:
        self.new_session("s1")
        self.new_session("s2", title="Other", workspace="/work/other")
        self.store.append("s1", {"type": "user", "content": f"delete me {PHRASE}"})
        self.store.append("s2", {"type": "user", "content": f"keep me {PHRASE}"})

        self.store.delete("s1")
        self.assertEqual(session_index.count_indexed(self.db_path, "s1"), 0)
        self.assertEqual(
            hit_keys(session_index.search_session_index(self.db_path, PHRASE)),
            {("s2", "000000")},
        )

    def test_clearing_a_session_removes_its_indexed_text(self) -> None:
        self.new_session("s1")
        self.store.append("s1", {"type": "user", "content": f"clear me {PHRASE}"})
        self.store.clear("s1")
        self.assertEqual(session_index.count_indexed(self.db_path, "s1"), 0)

    def test_delete_session_index_helper_is_idempotent(self) -> None:
        self.new_session("s1")
        self.store.append("s1", {"type": "user", "content": f"bye {PHRASE}"})
        self.assertEqual(session_index.delete_session_index(self.db_path, "s1"), 1)
        self.assertEqual(session_index.delete_session_index(self.db_path, "s1"), 0)


class TestDatabaseDeletePath(IndexFixture):
    """The async Database.delete_session path also drops indexed text."""

    def test_database_delete_session_drops_index_rows(self) -> None:
        try:
            import asyncio
            import aiosqlite  # noqa: F401  (present because db.py needs it)
        except ImportError:  # pragma: no cover - gate interpreter has aiosqlite
            self.skipTest("aiosqlite is not installed")
        from claudio_core.db import Database

        async def run() -> None:
            database = Database(self.db_path)
            await database.connect()
            try:
                await database.create_session(
                    "s1", "Billing rewrite", workspace_dir="/work/billing",
                    workspace_origin="webui",
                )
                self.store.append("s1", {"type": "user", "content": f"drop {PHRASE}"})
                self.assertEqual(session_index.count_indexed(self.db_path, "s1"), 1)
                await database.delete_session("s1")
            finally:
                await database.close()

        asyncio.run(run())
        self.assertEqual(session_index.count_indexed(self.db_path, "s1"), 0)
        self.assertEqual(session_index.search_session_index(self.db_path, PHRASE), [])


class TestSearchScope(IndexFixture):
    def test_search_can_be_scoped_to_one_session(self) -> None:
        self.new_session("s1")
        self.new_session("s2", title="Other", workspace="/work/other")
        self.store.append("s1", {"type": "user", "content": f"shared {PHRASE} phrase"})
        self.store.append("s2", {"type": "user", "content": f"shared {PHRASE} phrase"})
        self.assertEqual(len(session_index.search_session_index(self.db_path, PHRASE)), 2)
        scoped = session_index.search_session_index(self.db_path, PHRASE, session_id="s2")
        self.assertEqual(hit_keys(scoped), {("s2", "000000")})

    def test_empty_query_returns_nothing(self) -> None:
        self.new_session("s1")
        self.store.append("s1", {"type": "user", "content": PHRASE})
        self.assertEqual(session_index.search_session_index(self.db_path, "   "), [])

    def test_fts_operators_are_matched_as_text(self) -> None:
        self.new_session("s1")
        self.store.append("s1", {"type": "user", "content": "the AND OR NEAR operators"})
        self.assertEqual(
            len(session_index.search_session_index(self.db_path, 'AND OR NEAR "quoted"')), 0
        )
        self.assertEqual(len(session_index.search_session_index(self.db_path, "AND OR NEAR")), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
