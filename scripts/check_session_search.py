#!/usr/bin/env python3
"""Checks for the read-only ``session_search`` tool and GET /sessions/search.

Stdlib only (``unittest``), so the gate interpreter needs neither a linter nor a
test runner:

    python scripts/check_session_search.py

Every piece of state -- the per-profile databases, the JSONL transcripts and the
index built from them -- lives under a ``tempfile`` directory that is removed
afterwards. Nothing here touches a real ``~/.claudio`` or any ``*.db`` file.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
for _sub in ("claudio-core/src", "claudio-backend/src"):
    _p = str(REPO / _sub)
    if _p not in sys.path:
        sys.path.insert(0, _p)

from claudio_core import db as core_db                # noqa: E402
from claudio_core import session_index               # noqa: E402
from claudio_core.settings import DEFAULT_ENABLED_TOOLS  # noqa: E402
from claudio_core.tools import session_search as ss  # noqa: E402
from claudio_core.tools.registry import (            # noqa: E402
    TOOL_FUNCTIONS,
    TOOL_META,
    tool_inventory,
)

#: The character bound a snippet must stay within. Stated here (rather than read
#: from the module) so the module cannot satisfy the check by moving the goalpost.
SNIPPET_BOUND = 300

#: Long enough that a whole body could never fit inside a snippet.
LONG_FILLER = "The quick brown fox jumps over the lazy dog. " * 120


def make_instance(base_dir: Path, profile: str, sessions: list[dict]) -> Path:
    """Create one profile/instance's data dir and index the given sessions.

    Each session is ``{"id", "title", "created_at", "workspace_dir",
    "entries": [...]}``. The entries are written to the JSONL transcript and fed
    through the real task-3 indexing path, so what is searchable is exactly what
    task 3 decided is human-visible.
    """
    data_dir = base_dir / "profiles" / profile
    (data_dir / "sessions").mkdir(parents=True, exist_ok=True)
    db_path = data_dir / "claudio.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(core_db.SCHEMA)
    try:
        for session in sessions:
            conn.execute(
                "INSERT INTO claudio_sessions (id, title, created_at, updated_at,"
                " workspace_dir, workspace_origin) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    session["id"],
                    session.get("title", ""),
                    session["created_at"],
                    session["created_at"],
                    session.get("workspace_dir", ""),
                    "test",
                ),
            )
        conn.commit()
    finally:
        conn.close()
    # Indexing opens its own connection, so it must run after the metadata
    # transaction above has been committed and released.
    for session in sessions:
        entries = session["entries"]
        lines = "\n".join(json.dumps(e) for e in entries)
        (data_dir / "sessions" / f"{session['id']}.jsonl").write_text(
            lines + "\n", encoding="utf-8"
        )
        session_index.index_transcript_lines(db_path, session["id"], entries)
    return data_dir


def user(text: str, ts: str) -> dict:
    return {"type": "user", "content": text, "ts": ts}


def assistant(text: str, ts: str) -> dict:
    return {"type": "assistant", "content": text, "ts": ts}


def ids(outcome: dict) -> list[str]:
    return [r["session_id"] for r in outcome["results"]]


class SessionSearchTests(unittest.TestCase):
    """The agent-facing search surface."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        make_instance(
            self.base,
            "alice",
            [
                {
                    "id": "sess-old",
                    "title": "Garden planning",
                    "created_at": "2026-01-05T09:00:00+00:00",
                    "workspace_dir": str(self.base / "proj-garden"),
                    "entries": [
                        user(
                            "Let's talk about the greenhouse. "
                            + LONG_FILLER
                            + " The rare orchid called Vanda coerulea needs cool nights.",
                            "2026-01-05T09:01:00+00:00",
                        ),
                        {"type": "reasoning", "content": "hidden reasoning marker XYZZY-THOUGHT"},
                        {"type": "tool_call", "content": "hidden tool payload marker XYZZY-TOOL"},
                        assistant("Noted: Vanda coerulea needs cool nights.", "2026-01-05T09:02:00+00:00"),
                    ],
                },
                {
                    "id": "sess-new",
                    "title": "Spring follow-up",
                    "created_at": "2026-03-05T09:00:00+00:00",
                    "workspace_dir": str(self.base / "proj-garden"),
                    "entries": [user("The orchid again: Vanda coerulea.", "2026-03-05T09:01:00+00:00")],
                },
                {
                    "id": "sess-other",
                    "title": "Unrelated",
                    "created_at": "2026-03-06T09:00:00+00:00",
                    "workspace_dir": str(self.base / "proj-kitchen"),
                    "entries": [user("Totally different subject.", "2026-03-06T09:01:00+00:00")],
                },
            ],
        )
        make_instance(
            self.base,
            "bob",
            [
                {
                    "id": "sess-bob",
                    "title": "Bob's private note",
                    "created_at": "2026-01-09T09:00:00+00:00",
                    "workspace_dir": "",
                    "entries": [user("Bob's passphrase is BluefinTuna99.", "2026-01-09T09:01:00+00:00")],
                }
            ],
        )

    def search(self, query, **kwargs):
        kwargs.setdefault("base_dir", self.base)
        return ss.search_session_messages(query, **kwargs)

    def test_finds_phrase_in_older_session(self):
        out = self.search("Vanda coerulea", profile="alice")
        self.assertTrue(out["ok"], out)
        self.assertIn("sess-old", ids(out))
        hit = next(r for r in out["results"] if r["session_id"] == "sess-old")
        self.assertEqual(hit["session_title"], "Garden planning")
        self.assertTrue(hit["date"].startswith("2026-01-05"), hit["date"])
        self.assertEqual(hit["session_id"], "sess-old")
        self.assertLessEqual(len(hit["snippet"]), SNIPPET_BOUND)
        self.assertIn("Vanda", hit["snippet"])

    def test_max_results_honoured_and_oversized_limit_clamped(self):
        many = [
            {
                "id": f"sess-{n}",
                "title": f"S{n}",
                "created_at": "2026-01-05T09:00:00+00:00",
                "workspace_dir": "",
                "entries": [user(f"recurring keyword alpha {n}", "2026-01-05T09:01:00+00:00")],
            }
            for n in range(30)
        ]
        make_instance(self.base, "many", many)
        self.assertEqual(self.search("alpha", profile="many")["count"], ss.DEFAULT_MAX_RESULTS)
        self.assertEqual(self.search("alpha", profile="many", max_results=2)["count"], 2)
        big = self.search("alpha", profile="many", max_results=5000)
        self.assertEqual(big["max_results"], ss.HARD_MAX_RESULTS)
        self.assertTrue(big["clamped"])
        self.assertLessEqual(len(big["results"]), ss.HARD_MAX_RESULTS)
        self.assertEqual(ss.clamp_max_results(999), ss.HARD_MAX_RESULTS)

    def test_since_until_window(self):
        out = self.search("orchid", profile="alice", since="2026-03-01T00:00:00+00:00",
                          until="2026-03-31T23:59:59+00:00")
        self.assertIn("sess-new", ids(out))
        self.assertNotIn("sess-old", ids(out))

    def test_session_id_filter(self):
        out = self.search("orchid", profile="alice", session_id="sess-new")
        self.assertEqual(set(ids(out)), {"sess-new"})

    def test_workspace_filter(self):
        out = self.search("orchid", profile="alice", workspace=str(self.base / "proj-garden"))
        self.assertTrue(ids(out))
        self.assertEqual(self.search("orchid", profile="alice",
                                     workspace=str(self.base / "proj-kitchen"))["count"], 0)

    def test_profile_isolation(self):
        self.assertEqual(self.search("BluefinTuna99", profile="alice")["count"], 0)
        self.assertEqual(self.search("BluefinTuna99", profile="bob")["count"], 1)

    def test_profile_a_sees_nothing_that_lives_only_under_profile_b(self):
        make_instance(self.base, "a", [{
            "id": "sa", "title": "A", "created_at": "2026-01-02T09:00:00+00:00",
            "workspace_dir": "",
            "entries": [user("Profile a text about kites.", "2026-01-02T09:01:00+00:00")],
        }])
        make_instance(self.base, "b", [{
            "id": "sb", "title": "B", "created_at": "2026-01-03T09:00:00+00:00",
            "workspace_dir": "",
            "entries": [user("Profile b text about zeppelins.", "2026-01-03T09:01:00+00:00")],
        }])
        self.assertEqual(self.search("zeppelins", profile="a")["count"], 0)
        self.assertEqual(self.search("kites", profile="b")["count"], 0)
        self.assertEqual(self.search("zeppelins", profile="b")["count"], 1)

    def test_reasoning_and_tool_payload_not_searchable(self):
        self.assertEqual(self.search("XYZZY-THOUGHT", profile="alice")["count"], 0)
        self.assertEqual(self.search("XYZZY-TOOL", profile="alice")["count"], 0)

    def test_no_full_message_body_returned(self):
        out = self.search("Vanda coerulea", profile="alice")
        blob = json.dumps(out)
        self.assertNotIn(LONG_FILLER, blob)
        for r in out["results"]:
            self.assertLessEqual(len(r["snippet"]), SNIPPET_BOUND)
            self.assertNotIn("content", r)
            self.assertNotIn("body", r)

    def test_bad_timestamp_rejected(self):
        with self.assertRaises(ValueError):
            self.search("orchid", profile="alice", since="not-a-date")

    def test_registered_as_read_only(self):
        names = {i["name"] for i in tool_inventory()}
        self.assertIn("session_search", names)
        entry = next(i for i in tool_inventory() if i["name"] == "session_search")
        self.assertTrue(entry["is_read_only"])
        self.assertFalse(entry["is_destructive"])
        self.assertEqual(TOOL_META["session_search"].concurrency, "read_only")
        self.assertIn("session_search", TOOL_FUNCTIONS)
        self.assertIn("session_search", DEFAULT_ENABLED_TOOLS)


class SessionSearchToolInvocationTests(unittest.TestCase):
    """The registered coroutine, driven the way the engine drives it."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        make_instance(self.base, "alice", [
            {
                "id": "sess-a",
                "title": "Notes",
                "created_at": "2026-01-05T09:00:00+00:00",
                "workspace_dir": "",
                "entries": [user("The passphrase is BluefinTuna99.", "2026-01-05T09:01:00+00:00")],
            }
        ])
        make_instance(self.base, "bob", [
            {
                "id": "sess-b",
                "title": "Other",
                "created_at": "2026-01-06T09:00:00+00:00",
                "workspace_dir": "",
                "entries": [user("Something else entirely.", "2026-01-06T09:01:00+00:00")],
            }
        ])
        self.ctx = types.SimpleNamespace(
            db_path=str(self.base / "claudio.db"),
            config=types.SimpleNamespace(
                memory=types.SimpleNamespace(default_profile="alice")
            ),
        )

    def test_tool_returns_bounded_hit(self):
        out = asyncio.run(ss.session_search(self.ctx, "BluefinTuna99", profile="alice"))
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["count"], 1)
        self.assertEqual(out["results"][0]["session_id"], "sess-a")
        self.assertLessEqual(len(out["results"][0]["snippet"]), SNIPPET_BOUND)

    def test_tool_cannot_cross_profiles(self):
        out = asyncio.run(ss.session_search(self.ctx, "BluefinTuna99", profile="bob"))
        self.assertEqual(out["count"], 0)

    def test_search_requires_an_explicit_profile(self):
        out = ss.search_session_messages("BluefinTuna99", profile="", base_dir=self.base)
        self.assertFalse(out["ok"])
        self.assertIn("profile", out["error"])

    def test_unknown_profile_finds_nothing_rather_than_everything(self):
        # No profiles/carol directory: the search must come back empty instead
        # of falling through to the shared data directory.
        out = ss.search_session_messages("BluefinTuna99", profile="carol", base_dir=self.base)
        self.assertTrue(out["ok"])
        self.assertEqual(out["results"], [])


class SessionSearchEndpointTests(unittest.TestCase):
    """GET /sessions/search: auth, explicit profile, empty-list behaviour."""

    @classmethod
    def setUpClass(cls) -> None:
        from fastapi import FastAPI
        from fastapi.responses import JSONResponse
        from fastapi.testclient import TestClient
        from claudio_backend.api import sessions as sessions_api
        from claudio_backend.errors import ApiError, error_envelope

        cls._tmp = tempfile.TemporaryDirectory()
        cls.base = Path(cls._tmp.name)
        make_instance(cls.base, "alice", [
            {
                "id": "sess-a",
                "title": "Alice",
                "created_at": "2026-01-05T09:00:00+00:00",
                "workspace_dir": "",
                "entries": [user("Alice's phrase is PlumPudding42.", "2026-01-05T09:01:00+00:00")],
            }
        ])
        make_instance(cls.base, "bob", [
            {
                "id": "sess-b",
                "title": "Bob",
                "created_at": "2026-01-06T09:00:00+00:00",
                "workspace_dir": "",
                "entries": [user("Bob's phrase is CustardCream7.", "2026-01-06T09:01:00+00:00")],
            }
        ])
        config = types.SimpleNamespace(
            server=types.SimpleNamespace(auth_token="tok"),
            memory=types.SimpleNamespace(default_profile="default"),
        )
        app = FastAPI()
        # The real app renders ApiError into the standard envelope; a bare
        # FastAPI() would turn it into a 500 instead of the documented status.
        @app.exception_handler(ApiError)
        async def _api_error(request, exc):  # noqa: ANN001
            return JSONResponse(
                status_code=exc.status,
                content=error_envelope(exc.code, exc.message, exc.retryable, exc.details),
            )

        app.include_router(sessions_api.router, prefix="/api")
        app.state.supervisor = types.SimpleNamespace(config=config, data_dir=cls.base)
        app.state.data_dir = cls.base
        cls.client = TestClient(app)
        cls.headers = {"Authorization": "Bearer tok"}

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmp.cleanup()

    def get(self, **params):
        return self.client.get("/api/sessions/search", params=params, headers=self.headers)

    def test_non_matching_query_is_200_with_empty_list(self):
        r = self.get(q="definitely-no-such-phrase-xyz", profile="alice")
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["results"], [])

    def test_matching_query_returns_hit(self):
        r = self.get(q="PlumPudding42", profile="alice")
        self.assertEqual(r.status_code, 200)
        body = r.json()
        self.assertEqual([h["session_id"] for h in body["results"]], ["sess-a"])
        self.assertLessEqual(len(body["results"][0]["snippet"]), SNIPPET_BOUND)

    def test_profile_is_required(self):
        r = self.client.get("/api/sessions/search", params={"q": "PlumPudding42"},
                            headers=self.headers)
        self.assertEqual(r.status_code, 422)

    def test_auth_required(self):
        r = self.client.get("/api/sessions/search", params={"q": "x", "profile": "alice"})
        self.assertEqual(r.status_code, 401)

    def test_endpoint_cannot_read_another_profile(self):
        self.assertEqual(self.get(q="CustardCream7", profile="alice").json()["results"], [])
        self.assertEqual(self.get(q="PlumPudding42", profile="bob").json()["results"], [])

    def test_bad_window_is_rejected_not_ignored(self):
        r = self.get(q="PlumPudding42", profile="alice", since="yesterday")
        self.assertEqual(r.status_code, 422)


if __name__ == "__main__":
    unittest.main(verbosity=2)
