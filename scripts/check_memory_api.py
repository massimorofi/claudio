#!/usr/bin/env python3
"""Stdlib-only checks for the personal-memory API, agent tool and session injection.

Run as plain ``python scripts/check_memory_api.py``. Exits non-zero on any failed
assertion. No pytest, no ruff: the gate interpreter has neither installed, so
everything here is ``unittest`` + ``asyncio`` + ``tempfile`` + ``httpx``'s
``ASGITransport`` driving the real FastAPI app.

Both ``claudio_core`` and ``claudio_backend`` are installed editable and resolve
to ``/srv/claudio`` rather than this worktree, so the worktree source paths are
inserted at ``sys.path[0]`` *before* importing them. The provenance test at the
bottom asserts the imported packages really are worktree code.

All state (the SQLite file and every workspace) lives under a temp directory.
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path
from unittest import TestCase, main as unittest_main

repo_root = Path(__file__).resolve().parents[1]
# Worktree sources first, ahead of the editable installs under /srv/claudio.
sys.path.insert(0, str(repo_root / "claudio-backend" / "src"))
sys.path.insert(0, str(repo_root / "claudio-core" / "src"))

import httpx  # noqa: E402

import claudio_core  # noqa: E402
import claudio_backend  # noqa: E402
from claudio_core import memory as mem  # noqa: E402
from claudio_core.context import ToolContext  # noqa: E402
from claudio_core.db import Database  # noqa: E402
from claudio_core.metrics import Metrics  # noqa: E402
from claudio_core.settings import AppConfig  # noqa: E402
from claudio_core.tools.memory import memory as memory_tool  # noqa: E402
from claudio_core.tools.registry import (  # noqa: E402
    TOOL_FUNCTIONS,
    TOOL_META,
    tool_inventory,
)

from claudio_backend.api.app import (  # noqa: E402
    MEMORY_PATHS,
    _walk,
    build_app,
    memory_routes,
    register_routers,
    routers,
)

AUTH_TOKEN = "gate-token"
API = "/api/v1"


class _FakeSupervisor:
    """The slice of ``Supervisor`` the memory and session routes touch.

    ``build_app`` only ever reaches for ``config``, ``db``, ``metrics``,
    ``session_store``, ``compactor`` and ``run_manager`` on these routes, so a
    plain object stands in for the real supervisor (which would start an agent
    runtime and need a live model).
    """

    def __init__(self, db: Database, config: AppConfig) -> None:
        self.db = db
        self.config = config
        self.metrics = Metrics()
        self.session_store = None
        self.compactor = None
        self.run_manager = None


class _ApiCase(TestCase):
    """Shared fixture: temp DB + real ASGI app driven over httpx."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="claudio-memory-api-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.db_path = self.tmp / "check.db"
        self.workspace = self.tmp / "ws"
        self.workspace.mkdir(parents=True, exist_ok=True)

        self.config = AppConfig()
        self.config.server.auth_token = AUTH_TOKEN
        self.config.agent.default_workspace_dir = str(self.workspace)
        self.config.agent.instructions = "You are Claudio."
        # Small budget so the overflow path is reachable without a huge payload.
        self.config.memory.char_budget = 200
        self.profile = "operator-a"
        self.other_profile = "operator-b"

        self._loop = asyncio.new_event_loop()
        self.addCleanup(self._loop.close)
        self.db = Database(self.db_path)
        # Registered last so it runs first (cleanups are LIFO): the aiosqlite
        # worker thread must be joined before the loop goes away.
        self.addCleanup(self._close_db)
        self._loop.run_until_complete(self.db.connect())

        self.supervisor = _FakeSupervisor(self.db, self.config)
        self.app = build_app(self.supervisor)
        self._client: httpx.AsyncClient | None = None
        self.addCleanup(self._close_client)

    def _close_client(self) -> None:
        if self._client is not None and not self._loop.is_closed():
            self._loop.run_until_complete(self._client.aclose())
            self._client = None

    def _close_db(self) -> None:
        if self._loop.is_closed():
            return
        self._loop.run_until_complete(self.db.close())

    def async_(self, coro):
        return self._loop.run_until_complete(coro)

    async def _request(self, method, url, **kw):
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app),
                base_url="http://memory.test",
                headers={"Authorization": f"Bearer {AUTH_TOKEN}"},
                timeout=30.0,
            )
        return await self._client.request(method, url, **kw)

    def call(self, method, url, **kw):
        """Run one request through the ASGI app and return the response."""
        return self.async_(self._request(method, url, **kw))

    def post(self, url, **kw):
        return self.call("POST", url, json=kw)

    def get(self, url):
        return self.call("GET", url)

    def patch(self, url, **kw):
        return self.call("PATCH", url, json=kw)

    def delete(self, url, **kw):
        if kw:
            return self.call("DELETE", url, json=kw)
        return self.call("DELETE", url)

    def add_fact(self, content="Prefers terse answers", profile=None, **kw):
        resp = self.post(f"{API}/memory", profile=profile or self.profile,
                         content=content, **kw)
        assert resp.status_code == 200, resp.text
        return resp.json()["entry"]

    def create_session(self, profile=None):
        body = {"workspace_dir": str(self.workspace), "title": "Gate session"}
        if profile:
            body["profile"] = profile
        resp = self.post(f"{API}/sessions", **body)
        assert resp.status_code == 200, resp.text
        return resp.json()



class TestSourceProvenance(_ApiCase):
    """The checks must exercise worktree code, not the /srv/claudio install."""

    def test_imported_packages_are_worktree_code(self):
        for mod, label in ((claudio_core, "claudio_core"),
                           (claudio_backend, "claudio_backend"),
                           (mem, "claudio_core.memory")):
            path = Path(mod.__file__).resolve()
            self.assertTrue(
                str(path).startswith(str(repo_root.resolve())),
                f"{label} resolved outside the worktree: {path}",
            )

    def test_script_does_not_import_pytest_or_ruff(self):
        src = Path(__file__).resolve().read_text().splitlines()
        # Built by concatenation so this line is not itself a match.
        forbidden = ["import " + "pytest", "import " + "ruff",
                     "from " + "pytest", "from " + "ruff"]
        for line in src:
            stripped = line.strip()
            for token in forbidden:
                self.assertNotIn(
                    token,
                    stripped,
                    f"the gate interpreter has no {token.split()[-1]}; "
                    f"offending line: {line!r}",
                )


class TestToolRegistration(TestCase):
    """The agent must be able to see and be given the memory tool."""

    def test_memory_in_tool_inventory(self):
        names = {item["name"] for item in tool_inventory()}
        self.assertIn("memory", names)

    def test_memory_in_tool_functions(self):
        self.assertIn("memory", TOOL_FUNCTIONS)
        self.assertTrue(asyncio.iscoroutinefunction(TOOL_FUNCTIONS["memory"]))

    def test_memory_meta_is_state_mutating_and_not_read_only(self):
        meta = TOOL_META["memory"]
        self.assertEqual(meta.concurrency, "state_mutating")
        self.assertFalse(meta.is_read_only)

    def test_memory_in_default_enabled_tools(self):
        self.assertIn("memory", AppConfig().agent.tools.enabled)


class TestRouterRegistration(TestCase):
    """The memory router is registered in ``api/app.py``, next to the others."""

    def test_memory_router_is_registered_alongside_the_existing_ones(self):
        registered = routers()
        from claudio_backend.api import memory as memory_api
        from claudio_backend.api import sessions as sessions_api
        from claudio_backend.api import tasks as tasks_api

        self.assertIn(memory_api.router, registered)
        # "alongside the existing routers": the pre-existing ones are listed too.
        self.assertIn(sessions_api.router, registered)
        self.assertIn(tasks_api.router, registered)
        self.assertGreaterEqual(len(registered), 14)

    def test_built_app_serves_all_five_memory_routes(self):
        app = build_app(_FakeSupervisor.__new__(_FakeSupervisor))
        served = memory_routes(app)
        self.assertEqual(
            served,
            [
                "/api/v1/memory",
                "/api/v1/memory",
                "/api/v1/memory/audit/{entry_id}",
                "/api/v1/memory/{entry_id}",
                "/api/v1/memory/{entry_id}",
            ],
        )

    def test_register_routers_is_idempotent(self):
        app = build_app(_FakeSupervisor.__new__(_FakeSupervisor))
        before = len(app.routes)
        self.assertEqual(register_routers(app), ())
        self.assertEqual(len(app.routes), before)

    def test_deployed_app_serves_memory_through_the_sessions_router(self):
        """``claudio_backend/app.py`` is untouched, so /memory rides on sessions.

        The deployed factory includes ``sessions.router``; ``api/sessions.py``
        mounts the memory routes onto that router, so the running server serves
        them without an edit to a file outside this task's writable paths.
        """
        from claudio_backend.api import sessions as sessions_api

        self.assertEqual(
            memory_routes(sessions_api.router),
            ["/memory", "/memory", "/memory/audit/{entry_id}",
             "/memory/{entry_id}", "/memory/{entry_id}"],
        )
        # ... and the deployed factory really does produce an app that serves them.
        from claudio_backend.app import build_app as deployed_build_app

        deployed = deployed_build_app(_FakeSupervisor.__new__(_FakeSupervisor))
        self.assertEqual(
            memory_routes(deployed),
            [
                "/api/v1/memory",
                "/api/v1/memory",
                "/api/v1/memory/audit/{entry_id}",
                "/api/v1/memory/{entry_id}",
                "/api/v1/memory/{entry_id}",
            ],
        )

    def test_declared_memory_paths_match_the_router(self):
        from claudio_backend.api import memory as memory_api

        self.assertEqual(
            sorted(MEMORY_PATHS),
            sorted({path for path, _ in _walk(memory_api.router.routes)}),
        )


class TestMemoryApiRoundTrip(_ApiCase):
    def test_post_then_get_round_trips_an_entry(self):
        created = self.add_fact("Lives in Turin", category="location")
        self.assertEqual(created["profile_key"], self.profile)
        self.assertEqual(created["content"], "Lives in Turin")
        self.assertEqual(created["category"], "location")

        resp = self.get(f"{API}/memory?profile={self.profile}")
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload["profile_key"], self.profile)
        contents = [e["content"] for e in payload["entries"]]
        self.assertIn("Lives in Turin", contents)

    def test_profile_is_required_and_never_inferred_from_the_token(self):
        self.assertEqual(self.get(f"{API}/memory").status_code, 422)
        self.assertEqual(
            self.post(f"{API}/memory", content="orphan fact").status_code, 422
        )

    def test_entries_are_partitioned_between_profiles(self):
        self.add_fact("Prefers metric units", profile=self.profile)
        resp = self.get(f"{API}/memory?profile={self.other_profile}")
        self.assertEqual(resp.json()["entries"], [])

    def test_patch_on_another_profiles_id_is_refused(self):
        entry = self.add_fact("Drinks espresso only")
        resp = self.patch(
            f"{API}/memory/{entry['id']}",
            profile=self.other_profile,
            content="Drinks filter coffee",
        )
        self.assertEqual(resp.status_code, 404)
        # The original is untouched.
        listing = self.get(f"{API}/memory?profile={self.profile}").json()
        self.assertEqual(listing["entries"][0]["content"], "Drinks espresso only")

    def test_delete_on_another_profiles_id_is_refused(self):
        entry = self.add_fact("Drinks espresso only")
        resp = self.delete(
            f"{API}/memory/{entry['id']}", profile=self.other_profile
        )
        self.assertEqual(resp.status_code, 404)
        listing = self.get(f"{API}/memory?profile={self.profile}").json()
        self.assertEqual(len(listing["entries"]), 1)

    def test_unauthenticated_request_is_refused(self):
        resp = self.call("GET", f"{API}/memory", headers={"Authorization": ""})
        self.assertEqual(resp.status_code, 401)


class TestMemoryAudit(_ApiCase):
    """Every mutation leaves a visible audit row, reachable by entry id."""

    def test_patch_produces_a_visible_audit_row(self):
        entry = self.add_fact("Allergic to penicillin")
        resp = self.patch(
            f"{API}/memory/{entry['id']}",
            profile=self.profile,
            content="Allergic to penicillin and aspirin",
        )
        self.assertEqual(resp.status_code, 200)

        audit = self.get(
            f"{API}/memory/audit/{entry['id']}?profile={self.profile}"
        )
        self.assertEqual(audit.status_code, 200)
        rows = audit.json()["audit"]
        ops = [r["op"] for r in rows]
        self.assertIn("patch", ops)
        patch_row = next(r for r in rows if r["op"] == "patch")
        self.assertEqual(patch_row["before_content"], "Allergic to penicillin")
        self.assertEqual(
            patch_row["after_content"], "Allergic to penicillin and aspirin"
        )
        self.assertTrue(patch_row["changed_at"])

    def test_delete_produces_a_visible_audit_row(self):
        entry = self.add_fact("Drives a diesel van")
        resp = self.delete(f"{API}/memory/{entry['id']}?profile={self.profile}")
        self.assertEqual(resp.status_code, 200)

        audit = self.get(
            f"{API}/memory/audit/{entry['id']}?profile={self.profile}"
        )
        self.assertEqual(audit.status_code, 200)
        rows = audit.json()["audit"]
        self.assertIn("remove", [r["op"] for r in rows])
        remove_row = next(r for r in rows if r["op"] == "remove")
        self.assertEqual(remove_row["before_content"], "Drives a diesel van")
        self.assertIsNone(remove_row["after_content"])
        # The row is soft-deleted, never hard-deleted.
        self.assertEqual(
            self.get(f"{API}/memory?profile={self.profile}&include_inactive=true")
            .json()["entries"][0]["active"],
            0,
        )

    def test_audit_is_not_readable_across_profiles(self):
        entry = self.add_fact("Private fact")
        resp = self.get(
            f"{API}/memory/audit/{entry['id']}?profile={self.other_profile}"
        )
        self.assertEqual(resp.status_code, 404)


class TestMemoryBudget(_ApiCase):
    """An over-budget write fails loudly and names the budget."""

    def test_over_budget_post_returns_4xx_naming_the_budget(self):
        self.add_fact("x" * 150)
        resp = self.post(f"{API}/memory", profile=self.profile, content="y" * 150)
        self.assertGreaterEqual(resp.status_code, 400)
        self.assertLess(resp.status_code, 500)
        body = resp.text.lower()
        self.assertIn("budget", body)
        err = resp.json()["error"]
        self.assertEqual(err["code"], "memory_budget_exceeded")
        self.assertEqual(err["details"]["budget"], 200)
        # Not a silent no-op: the overflowing fact was not stored.
        listing = self.get(f"{API}/memory?profile={self.profile}").json()
        self.assertEqual([e["content"] for e in listing["entries"]], ["x" * 150])

    def test_over_budget_patch_is_also_visible(self):
        entry = self.add_fact("short fact")
        resp = self.patch(
            f"{API}/memory/{entry['id']}", profile=self.profile, content="z" * 400
        )
        self.assertEqual(resp.status_code, 413)
        self.assertIn("budget", resp.text.lower())


class TestSessionSnapshotInjection(_ApiCase):
    """A session freezes the profile's facts at creation time."""

    def test_create_session_returns_a_non_empty_snapshot_with_the_fact(self):
        fact = "Prefers terse answers"
        self.add_fact(fact)
        payload = self.create_session(self.profile)
        snapshot = payload["memory_snapshot"]
        self.assertTrue(snapshot.strip(), "snapshot must not be empty")
        self.assertIn(fact, snapshot)
        # Persisted on the session row, not just returned.
        self.assertIn(fact, payload["session"]["memory_snapshot"])
        # Prepended to the instruction context as its own labelled block, kept
        # distinct from the project/base instructions.
        ctx = payload["instruction_context"]
        self.assertIn("Personal memory", ctx)
        self.assertIn(fact, ctx)
        self.assertIn("You are Claudio.", ctx)
        self.assertLess(ctx.index(fact), ctx.index("You are Claudio."))

    def test_snapshot_is_frozen_against_a_later_patch(self):
        self.add_fact("Team lead on the payments squad")
        before = self.create_session(self.profile)
        entry = self.get(f"{API}/memory?profile={self.profile}").json()["entries"][0]

        patched = self.patch(
            f"{API}/memory/{entry['id']}",
            profile=self.profile,
            content="Team lead on the platform squad",
        )
        self.assertEqual(patched.status_code, 200)

        # The already-created session is untouched.
        old = self.get(f"{API}/sessions/{before['session']['id']}").json()
        self.assertEqual(old["memory_snapshot"], before["memory_snapshot"])
        self.assertIn("payments squad", old["memory_snapshot"])
        self.assertNotIn("platform squad", old["memory_snapshot"])

        # A new session sees the new state.
        after = self.create_session(self.profile)
        self.assertIn("platform squad", after["memory_snapshot"])
        self.assertNotIn("payments squad", after["memory_snapshot"])
        self.assertNotEqual(
            after["memory_snapshot"], before["memory_snapshot"]
        )

    def test_snapshot_is_frozen_against_a_later_remove(self):
        self.add_fact("Has a dog called Briciola")
        before = self.create_session(self.profile)
        entry = self.get(f"{API}/memory?profile={self.profile}").json()["entries"][0]

        removed = self.delete(f"{API}/memory/{entry['id']}?profile={self.profile}")
        self.assertEqual(removed.status_code, 200)

        old = self.get(f"{API}/sessions/{before['session']['id']}").json()
        self.assertEqual(old["memory_snapshot"], before["memory_snapshot"])
        self.assertIn("Briciola", old["memory_snapshot"])

        after = self.create_session(self.profile)
        self.assertNotIn("Briciola", after["memory_snapshot"])

    def test_session_for_a_profile_without_facts_has_an_empty_snapshot(self):
        payload = self.create_session("nobody-has-facts-here")
        self.assertEqual(payload["memory_snapshot"], "")


class TestMemoryToolBehaviour(_ApiCase):
    """The agent-facing tool drives the same store as the HTTP API."""

    def _ctx(self) -> ToolContext:
        return ToolContext(
            config=self.config,
            session_id="run-1",
            workspace=self.workspace,
            approval_mode="off",
            db=self.db,
        )

    def test_add_patch_list_remove_round_trip(self):
        ctx = self._ctx()
        added = self.async_(memory_tool(ctx, "add", content="Vegetarian",
                                        profile=self.profile, category="diet"))
        self.assertTrue(added["ok"], added)
        self.assertEqual(added["entry"]["category"], "diet")

        listed = self.async_(memory_tool(ctx, "list", profile=self.profile))
        self.assertTrue(listed["ok"])
        self.assertEqual(listed["count"], 1)
        entry_id = listed["entries"][0]["id"]

        patched = self.async_(memory_tool(ctx, "patch", entry_id=entry_id,
                                          content="Vegetarian and gluten-free",
                                          profile=self.profile))
        self.assertTrue(patched["ok"], patched)

        removed = self.async_(memory_tool(ctx, "remove", entry_id=entry_id,
                                          profile=self.profile))
        self.assertTrue(removed["ok"], removed)
        self.assertEqual(
            self.async_(memory_tool(ctx, "list", profile=self.profile))["count"], 0
        )

    def test_tool_reports_budget_overflow_as_an_error(self):
        ctx = self._ctx()
        self.async_(memory_tool(ctx, "add", content="a" * 150, profile=self.profile))
        over = self.async_(memory_tool(ctx, "add", content="b" * 150,
                                       profile=self.profile))
        self.assertFalse(over["ok"])
        self.assertEqual(over["code"], "memory_budget_exceeded")
        self.assertIn("budget", over["error"].lower())

    def test_tool_refuses_another_profiles_entry(self):
        ctx = self._ctx()
        entry_id = self.async_(memory_tool(ctx, "add", content="Secret",
                                           profile=self.profile))["entry"]["id"]
        other = self.async_(memory_tool(ctx, "patch", entry_id=entry_id,
                                        content="Overwritten",
                                        profile=self.other_profile))
        self.assertFalse(other["ok"])
        self.assertEqual(other["code"], "not_found")

    def test_tool_rejects_an_unknown_action(self):
        self.assertFalse(
            self.async_(memory_tool(self._ctx(), "frobnicate"))["ok"]
        )


class TestToolMutationsKeepFrozenSnapshots(_ApiCase):
    """The agent tool is the same store, so it must respect the freeze too.

    The freeze is only meaningful if *every* write path leaves an existing
    session's prompt alone, not just the operator-facing HTTP routes.
    """

    def _ctx(self) -> ToolContext:
        return ToolContext(
            config=self.config,
            session_id="run-1",
            workspace=self.workspace,
            approval_mode="off",
            db=self.db,
        )

    def test_tool_patch_leaves_an_existing_session_untouched(self):
        self.add_fact("Team lead on the payments squad")
        before = self.create_session(self.profile)
        entry_id = self.get(
            f"{API}/memory?profile={self.profile}"
        ).json()["entries"][0]["id"]

        patched = self.async_(
            memory_tool(self._ctx(), "patch", entry_id=entry_id,
                        content="Team lead on the platform squad",
                        profile=self.profile)
        )
        self.assertTrue(patched["ok"], patched)

        old = self.get(f"{API}/sessions/{before['session']['id']}").json()
        self.assertEqual(old["memory_snapshot"], before["memory_snapshot"])
        self.assertIn("payments squad", old["memory_snapshot"])
        self.assertNotIn("platform squad", old["memory_snapshot"])

        after = self.create_session(self.profile)
        self.assertIn("platform squad", after["memory_snapshot"])
        self.assertNotIn("payments squad", after["memory_snapshot"])

    def test_tool_remove_leaves_an_existing_session_untouched(self):
        self.add_fact("Has a dog called Briciola")
        before = self.create_session(self.profile)
        entry_id = self.get(
            f"{API}/memory?profile={self.profile}"
        ).json()["entries"][0]["id"]

        removed = self.async_(
            memory_tool(self._ctx(), "remove", entry_id=entry_id,
                        profile=self.profile)
        )
        self.assertTrue(removed["ok"], removed)

        old = self.get(f"{API}/sessions/{before['session']['id']}").json()
        self.assertEqual(old["memory_snapshot"], before["memory_snapshot"])
        self.assertIn("Briciola", old["memory_snapshot"])

        after = self.create_session(self.profile)
        self.assertNotIn("Briciola", after["memory_snapshot"])


class TestSnapshotDegradesInsteadOfFailing(_ApiCase):
    """A budget lowered after facts were saved must not break session creation."""

    def test_session_creation_survives_an_already_over_budget_profile(self):
        fact = "This fact is comfortably longer than the budget we will set next"
        self.add_fact(fact)
        # The stored set is now bigger than the budget, so rendering a snapshot
        # refuses to truncate it. Session creation must degrade, not 500.
        self.config.memory.char_budget = 10

        resp = self.post(
            f"{API}/sessions",
            workspace_dir=str(self.workspace),
            title="Budget-lowered session",
            profile=self.profile,
        )
        self.assertEqual(resp.status_code, 200, resp.text)
        payload = resp.json()
        self.assertEqual(payload["memory_snapshot"], "")
        self.assertIn("budget", payload.get("memory_snapshot_warning", "").lower())

        # The write path still reports the overflow loudly (4xx naming the budget).
        over = self.post(f"{API}/memory", profile=self.profile, content="one more fact")
        self.assertEqual(over.status_code, 413)
        self.assertIn("budget", over.text.lower())


if __name__ == "__main__":
    unittest_main(verbosity=2)
