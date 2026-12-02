#!/usr/bin/env python3
"""Stdlib-only checks for the profile-scoped personal-memory store.

Run as plain ``python scripts/check_personal_memory.py``. Exits non-zero on any
failed assertion. No pytest, no ruff: the gate interpreter has neither
installed, so everything here is ``unittest`` + ``asyncio`` + ``tempfile`` +
``sqlite3`` from the standard library.

The ``claudio_core`` package is installed editable and resolves to
``/srv/claudio/claudio-core/src`` rather than this worktree, so the worktree
source path is inserted at ``sys.path[0]`` *before* importing it. The last test
in this file asserts that the imported package really is worktree code.
"""
from __future__ import annotations

import asyncio
import sqlite3
import sys
import tempfile
from pathlib import Path
from unittest import TestCase, main as unittest_main

repo_root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(repo_root / "claudio-core" / "src"))

import claudio_core  # noqa: E402
from claudio_core import memory as mem  # noqa: E402
from claudio_core.db import Database  # noqa: E402
from claudio_core.settings import AppConfig  # noqa: E402

PAST = "2001-01-01T00:00:00+00:00"


class _StoreCase(TestCase):
    """Shared fixture: a real Database in a temp dir, one event loop per test."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="claudio-personal-memory-")
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "check.db"
        self._loop = asyncio.new_event_loop()
        self.addCleanup(self._loop.close)
        self.db = Database(self.db_path)
        # Registered last so it runs first (cleanups are LIFO): the aiosqlite
        # worker thread must be joined before the loop goes away, or the
        # interpreter never exits.
        self.addCleanup(self._close_db)
        self._loop.run_until_complete(self.db.connect())

    def _close_db(self) -> None:
        if self._loop.is_closed():
            return
        self._loop.run_until_complete(self.db.close())

    def async_(self, coro):
        return self._loop.run_until_complete(coro)

    def add(self, profile="p", content="Prefers terse answers", **kw):
        kw.setdefault("actor", "claudio")
        kw.setdefault("source", "agent")
        return self.async_(mem.add_entry(self.db, profile_key=profile, content=content, **kw))

    def raw(self, sql, params=()):
        """Direct sqlite3 read of the same file (bypasses the async layer)."""
        con = sqlite3.connect(str(self.db_path))
        try:
            return list(con.execute(sql, params))
        finally:
            con.close()


class TestSourceProvenance(_StoreCase):
    def test_imported_package_is_worktree_code(self):
        pkg = Path(claudio_core.__file__).resolve()
        self.assertTrue(
            str(pkg).startswith(str(repo_root.resolve())),
            f"claudio_core resolved outside the worktree: {pkg}",
        )
        mod = Path(mem.__file__).resolve()
        self.assertEqual(mod, (repo_root / "claudio-core" / "src" / "claudio_core" / "memory.py").resolve())
        self.assertTrue(str(mod).startswith(str(repo_root.resolve())), f"memory module: {mod}")

    def test_script_does_not_import_pytest_or_ruff(self):
        src = Path(__file__).resolve().read_text().splitlines()
        forbidden = ["import " + "pytest", "import " + "ruff"]
        for line in src:
            stripped = line.strip()
            for token in forbidden:
                self.assertNotIn(
                    token,
                    stripped,
                    f"the gate interpreter has no {token.split()[-1]}; "
                    f"offending line: {line!r}",
                )
            self.assertFalse(stripped.startswith("from pytest"))
            self.assertFalse(stripped.startswith("from ruff"))


class TestSchema(_StoreCase):
    def test_tables_exist_from_schema_constant(self):
        rows = self.raw(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('claudio_memory_entries','claudio_memory_audit')"
        )
        self.assertEqual({r[0] for r in rows}, {
            "claudio_memory_entries",
            "claudio_memory_audit",
        })
        cols = {r[1] for r in self.raw("PRAGMA table_info(claudio_memory_entries)")}
        for expected in (
            "id", "profile_key", "category", "content", "created_at",
            "updated_at", "expires_at", "source_session_id", "active",
        ):
            self.assertIn(expected, cols)
        acols = {r[1] for r in self.raw("PRAGMA table_info(claudio_memory_audit)")}
        for expected in (
            "entry_id", "op", "actor", "source", "changed_at",
            "before_content", "after_content",
        ):
            self.assertIn(expected, acols)

    def test_audit_op_is_constrained(self):
        entry = self.add()
        with self.assertRaises(sqlite3.IntegrityError):
            con = sqlite3.connect(str(self.db_path))
            try:
                con.execute(
                    "INSERT INTO claudio_memory_audit "
                    "(entry_id, op, actor, source, changed_at) "
                    "VALUES (?, 'delete', 'x', 'y', '2024-01-01T00:00:00+00:00')",
                    (entry["id"],),
                )
                con.commit()
            finally:
                con.close()

    def test_settings_default_budget_is_4000(self):
        self.assertEqual(AppConfig().memory.char_budget, 4000)
        self.assertEqual(mem.resolve_char_budget(None), 4000)
        self.assertEqual(mem.resolve_char_budget(120), 120)


class TestAdd(_StoreCase):
    def test_add_returns_stable_nonempty_id_retrievable_by_id(self):
        entry = self.add(content="Allergic to penicillin", category="health")
        self.assertIsInstance(entry["id"], str)
        self.assertTrue(entry["id"].strip(), "id must be a non-empty string")
        fetched = self.async_(
            mem.get_entry(self.db, profile_key="p", entry_id=entry["id"])
        )
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched["id"], entry["id"])
        self.assertEqual(fetched["content"], "Allergic to penicillin")
        self.assertEqual(fetched["category"], "health")
        self.assertEqual(fetched["active"], 1)
        again = self.async_(
            mem.get_entry(self.db, profile_key="p", entry_id=entry["id"])
        )
        self.assertEqual(again["id"], entry["id"], "id must be stable across reads")
        other = self.add(content="Lives in Lisbon")
        self.assertNotEqual(other["id"], entry["id"])
        self.assertEqual(
            self.async_(mem.list_audit(self.db, profile_key="p", op="add"))[0]["entry_id"],
            other["id"],
        )

    def test_add_writes_audit_row(self):
        entry = self.add()
        rows = self.async_(
            mem.list_audit(self.db, profile_key="p", entry_id=entry["id"])
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["op"], "add")
        self.assertEqual(rows[0]["after_content"], "Prefers terse answers")
        self.assertIsNone(rows[0]["before_content"])


class TestPatch(_StoreCase):
    def test_patch_changes_content_and_appends_exactly_one_audit_row(self):
        entry = self.add(content="Prefers terse answers")
        before = self.async_(
            mem.list_audit(self.db, profile_key="p", entry_id=entry["id"])
        )
        self.assertEqual(len(before), 1, "add writes exactly one audit row")

        patched = self.async_(
            mem.patch_entry(
                self.db,
                profile_key="p",
                entry_id=entry["id"],
                content="Prefers very terse answers",
                actor="operator",
                source="cli",
            )
        )
        self.assertEqual(patched["content"], "Prefers very terse answers")
        self.assertEqual(patched["id"], entry["id"], "patch keeps the same id")
        self.assertEqual(patched["created_at"], entry["created_at"])
        self.assertGreaterEqual(patched["updated_at"], entry["updated_at"])

        rows = self.async_(
            mem.list_audit(self.db, profile_key="p", entry_id=entry["id"])
        )
        patch_rows = [r for r in rows if r["op"] == "patch"]
        self.assertEqual(len(patch_rows), 1, "exactly one audit row with op='patch'")
        self.assertEqual(len(rows), 2, "audit is append-only: nothing overwritten")
        row = patch_rows[0]
        self.assertTrue(str(row["actor"]).strip(), "audit actor must be non-empty")
        self.assertTrue(str(row["source"]).strip(), "audit source must be non-empty")
        self.assertEqual(row["actor"], "operator")
        self.assertEqual(row["source"], "cli")
        self.assertEqual(row["before_content"], "Prefers terse answers")
        self.assertEqual(row["after_content"], "Prefers very terse answers")
        self.assertTrue(str(row["changed_at"]).strip())

    def test_patch_never_hard_deletes_and_rejects_unknown_id(self):
        entry = self.add()
        self.async_(
            mem.patch_entry(
                self.db,
                profile_key="p",
                entry_id=entry["id"],
                content="Updated",
                actor="claudio",
                source="agent",
            )
        )
        self.assertEqual(
            self.raw("SELECT COUNT(*) FROM claudio_memory_entries")[0][0], 1
        )
        with self.assertRaises(mem.MemoryEntryNotFoundError):
            self.async_(
                mem.patch_entry(
                    self.db,
                    profile_key="p",
                    entry_id="mem_does_not_exist",
                    content="x",
                    actor="claudio",
                    source="agent",
                )
            )


class TestRemove(_StoreCase):
    def test_remove_soft_deletes_audits_and_keeps_the_row(self):
        entry = self.add(content="Drives a manual car")
        removed = self.async_(
            mem.remove_entry(
                self.db,
                profile_key="p",
                entry_id=entry["id"],
                actor="user",
                source="chat",
            )
        )
        self.assertEqual(removed["active"], 0)

        # (c) the row still physically exists: no hard delete.
        physical = self.raw(
            "SELECT active, content FROM claudio_memory_entries WHERE id = ?",
            (entry["id"],),
        )
        self.assertEqual(len(physical), 1, "the entry row must not be deleted")
        self.assertEqual(physical[0][0], 0)
        self.assertEqual(physical[0][1], "Drives a manual car")

        rows = self.async_(
            mem.list_audit(self.db, profile_key="p", entry_id=entry["id"])
        )
        remove_rows = [r for r in rows if r["op"] == "remove"]
        self.assertEqual(len(remove_rows), 1, "exactly one audit row with op='remove'")
        self.assertTrue(str(remove_rows[0]["actor"]).strip())
        self.assertTrue(str(remove_rows[0]["source"]).strip())
        self.assertEqual(remove_rows[0]["before_content"], "Drives a manual car")

        listed = self.async_(mem.list_entries(self.db, profile_key="p"))
        self.assertEqual([e["id"] for e in listed], [], "removed entry leaves the active set")
        self.assertIsNone(
            self.async_(mem.get_entry(self.db, profile_key="p", entry_id=entry["id"]))
        )
        self.assertEqual(self.async_(mem.snapshot(self.db, profile_key="p")), "")
        self.assertEqual(
            len(self.async_(
                mem.list_entries(self.db, profile_key="p", include_inactive=True)
            )),
            1,
            "include_inactive still shows the soft-deleted row",
        )

    def test_remove_rejects_unknown_id(self):
        with self.assertRaises(mem.MemoryEntryNotFoundError):
            self.async_(
                mem.remove_entry(
                    self.db,
                    profile_key="p",
                    entry_id="mem_missing",
                    actor="user",
                    source="chat",
                )
            )


class TestBudget(_StoreCase):
    def test_overflow_raises_and_leaves_existing_entries_untouched(self):
        budget = 200
        first = self.add(content="A" * 80, char_budget=budget)
        second = self.add(content="B" * 60, char_budget=budget)
        before_entries = self.async_(mem.list_entries(self.db, profile_key="p"))
        before_counts = self.raw("SELECT COUNT(*) FROM claudio_memory_entries")[0][0]
        before_audit = self.raw("SELECT COUNT(*) FROM claudio_memory_audit")[0][0]
        self.assertEqual(self.async_(
            mem.active_char_count(self.db, profile_key="p")
        ), 140)

        with self.assertRaises(mem.MemoryBudgetError) as ctx:
            self.add(content="C" * 100, char_budget=budget)

        self.assertEqual(ctx.exception.budget, budget)
        self.assertEqual(ctx.exception.projected_chars, 240)
        self.assertEqual(ctx.exception.over_by, 40)

        after_entries = self.async_(mem.list_entries(self.db, profile_key="p"))
        self.assertEqual(
            [e["content"] for e in after_entries],
            [e["content"] for e in before_entries],
            "a rejected write must not change stored contents",
        )
        self.assertEqual(
            self.raw("SELECT COUNT(*) FROM claudio_memory_entries")[0][0],
            before_counts,
            "a rejected write must not change the entry count",
        )
        self.assertEqual(
            self.raw("SELECT COUNT(*) FROM claudio_memory_audit")[0][0],
            before_audit,
            "a rejected write must not even append an audit row",
        )
        # Nothing was truncated or evicted to make room.
        self.assertEqual(
            self.async_(mem.get_entry(self.db, profile_key="p", entry_id=first["id"]))["content"],
            "A" * 80,
        )
        self.assertEqual(
            self.async_(mem.get_entry(self.db, profile_key="p", entry_id=second["id"]))["content"],
            "B" * 60,
        )

    def test_budget_is_inclusive_and_applies_to_patch(self):
        budget = 100
        first = self.add(content="x" * 50, char_budget=budget)
        # Exactly at the budget is allowed (overflow means strictly greater).
        self.add(content="y" * 50, char_budget=budget)
        self.assertEqual(len(self.async_(mem.list_entries(self.db, profile_key="p"))), 2)
        with self.assertRaises(mem.MemoryBudgetError):
            self.async_(
                mem.patch_entry(
                    self.db,
                    profile_key="p",
                    entry_id=first["id"],
                    content="x" * 60,
                    actor="claudio",
                    source="agent",
                    char_budget=budget,
                )
            )
        self.assertEqual(
            self.async_(
                mem.get_entry(self.db, profile_key="p", entry_id=first["id"])
            )["content"],
            "x" * 50,
            "a rejected patch must leave the original content in place",
        )

    def test_default_budget_is_4000_chars(self):
        self.assertEqual(mem.DEFAULT_MEMORY_CHAR_BUDGET, 4000)
        with self.assertRaises(mem.MemoryBudgetError):
            self.add(content="q" * 4001)


class TestExpiry(_StoreCase):
    def test_expired_entry_is_absent_from_list_and_snapshot(self):
        live = self.add(content="Lives in Lisbon")
        dead = self.add(content="Old flat lease", expires_at=PAST)
        listed = self.async_(mem.list_entries(self.db, profile_key="p"))
        self.assertEqual([e["id"] for e in listed], [live["id"]])
        self.assertNotIn(dead["id"], [e["id"] for e in listed])
        snap = self.async_(mem.snapshot(self.db, profile_key="p"))
        self.assertIn("Lives in Lisbon", snap)
        self.assertNotIn("Old flat lease", snap)
        self.assertIsNone(
            self.async_(mem.get_entry(self.db, profile_key="p", entry_id=dead["id"]))
        )
        # Still physically stored (soft state, not a delete).
        self.assertEqual(
            self.raw("SELECT COUNT(*) FROM claudio_memory_entries WHERE id = ?", (dead["id"],))[0][0],
            1,
        )
        # An expired fact does not consume budget.
        self.assertEqual(self.async_(mem.active_char_count(self.db, profile_key="p")), len("Lives in Lisbon"))


class TestProfilePartitioning(_StoreCase):
    def test_snapshot_of_a_contains_nothing_from_b(self):
        a1 = self.add(profile="a", content="Vegetarian")
        a2 = self.add(profile="a", content="Writes in Python", category="work")
        b1 = self.add(profile="b", content="Secrets of profile b")
        b2 = self.add(profile="b", content="Another b-only fact")

        snap_a = self.async_(mem.snapshot(self.db, profile_key="a"))
        snap_b = self.async_(mem.snapshot(self.db, profile_key="b"))
        self.assertIn("Vegetarian", snap_a)
        self.assertIn("Writes in Python", snap_a)
        for content in ("Secrets of profile b", "Another b-only fact"):
            self.assertNotIn(content, snap_a, "profile a snapshot leaked profile b")
        for content in ("Vegetarian", "Writes in Python"):
            self.assertNotIn(content, snap_b, "profile b snapshot leaked profile a")

        ids_a = {e["id"] for e in self.async_(mem.list_entries(self.db, profile_key="a"))}
        ids_b = {e["id"] for e in self.async_(mem.list_entries(self.db, profile_key="b"))}
        self.assertEqual(ids_a, {a1["id"], a2["id"]})
        self.assertEqual(ids_b, {b1["id"], b2["id"]})

        # Reads cannot cross profiles.
        self.assertIsNone(self.async_(mem.get_entry(self.db, profile_key="a", entry_id=b1["id"])))
        self.assertIsNone(self.async_(mem.get_entry(self.db, profile_key="b", entry_id=a1["id"])))
        # Writes cannot cross profiles either.
        with self.assertRaises(mem.MemoryEntryNotFoundError):
            self.async_(
                mem.patch_entry(
                    self.db, profile_key="a", entry_id=b1["id"],
                    content="hijack", actor="x", source="y",
                )
            )
        with self.assertRaises(mem.MemoryEntryNotFoundError):
            self.async_(
                mem.remove_entry(
                    self.db, profile_key="a", entry_id=b2["id"], actor="x", source="y"
                )
            )
        # Budgets are per profile, not global.
        self.assertEqual(self.async_(mem.active_char_count(self.db, profile_key="a")),
                         len("Vegetarian") + len("Writes in Python"))
        self.assertEqual(self.async_(mem.active_char_count(self.db, profile_key="b")),
                         len("Secrets of profile b") + len("Another b-only fact"))
        # Audit reads are partitioned too.
        self.assertEqual(
            self.async_(mem.list_audit(self.db, profile_key="a", entry_id=b1["id"])), []
        )
        with self.assertRaises(ValueError):
            self.async_(mem.list_entries(self.db, profile_key="   "))


if __name__ == "__main__":
    unittest_main(verbosity=2)
