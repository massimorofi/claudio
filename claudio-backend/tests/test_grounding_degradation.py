"""Grounding-pipeline degradation tests (mocked HTTP, no network).

Proves the remote-inspection/grounding pipeline wires the retry/backoff
policy and the per-workflow call budget into the inspection client and,
when backoff is exhausted (429 storm) or the budget runs out, returns a
partial grounding result with a recorded degradation status instead of
raising mid-plan.
"""

import sys
from pathlib import Path

import pytest

# Tests live under claudio-backend/tests (exposed at the repo root via the
# ``tests`` symlink); the package under test is the root-level ``src/claudio``.
SRC = Path(__file__).resolve().parents[2] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from claudio import github_api_client as ghc  # noqa: E402
from claudio import grounding as gr  # noqa: E402

BASE = "https://api.test.example"
RAW_BASE = "https://raw.test.example"
TREE = [
    {"path": "README.md", "type": "blob", "size": 5},
    {"path": "pyproject.toml", "type": "blob", "size": 7},
    {"path": "Makefile", "type": "blob", "size": 9},
    {"path": "src/main.py", "type": "blob", "size": 1},
]
RESULT_KEYS = {"mode", "degraded", "degradation", "tree", "files",
               "steps_completed", "steps_skipped", "calls_used", "call_limit"}


class FakeResponse:
    """Minimal stand-in for ``requests.Response``."""

    def __init__(self, status_code=200, json_data=None, content=b"", headers=None):
        self.status_code = status_code
        self._json = json_data
        self.content = content
        self.headers = dict(headers or {})

    def json(self):
        if self._json is None:
            raise ValueError("no json body")
        return self._json


class ScriptedGet:
    """Transport routing responses by URL substring; the last response repeats."""

    def __init__(self):
        self.routes = {}
        self.calls = []

    def route(self, substring, *responses):
        self.routes[substring] = list(responses)
        return self

    def __call__(self, url, params=None, timeout=None, headers=None):
        self.calls.append(url)
        for substring, responses in self.routes.items():
            if substring in url:
                if len(responses) > 1:
                    return responses.pop(0)
                return responses[0]
        raise AssertionError(f"unexpected request: {url}")

    @property
    def call_count(self):
        return len(self.calls)


def ok_tree():
    return FakeResponse(200, json_data={"tree": TREE})


def ok_raw(text):
    return FakeResponse(200, content=text.encode("utf-8"))


def storm_429():
    return FakeResponse(429, json_data=None)


def no_sleep_policy(max_attempts=3):
    sleeps = []
    policy = ghc.RetryPolicy(max_attempts=max_attempts, base_delay=0.0,
                             max_delay=0.0, jitter_ratio=0.0,
                             sleep=sleeps.append)
    return policy, sleeps


def healthy_transport():
    return (ScriptedGet()
            .route("git/trees", ok_tree())
            .route(RAW_BASE, ok_raw("# hi"), ok_raw("[project]"), ok_raw("all:")))


@pytest.fixture(autouse=True)
def clean_budget_registry():
    ghc.reset_call_budgets()
    yield
    ghc.reset_call_budgets()


# --- wiring: backoff and budget reach the inspection client -------------------------

def test_pipeline_client_carries_backoff_and_budget():
    policy, _sleeps = no_sleep_policy(max_attempts=5)
    budget = ghc.CallBudget(workflow_id="wf-wire", limit=7)
    client = gr.build_inspection_client("octo", "repo", "main", base_url=BASE,
                                        raw_base_url=RAW_BASE, get=ScriptedGet(),
                                        retry=policy, budget=budget)
    assert client.retry is policy
    assert client.call_budget is budget


def test_pipeline_client_defaults_come_from_env(monkeypatch):
    monkeypatch.setenv(ghc.MAX_ATTEMPTS_ENV_VAR, "2")
    monkeypatch.setenv(ghc.CALL_BUDGET_ENV_VAR, "5")
    client = gr.build_inspection_client("octo", "repo", "main",
                                        workflow_id="wf-env")
    assert client.retry.max_attempts == 2
    assert client.call_budget is ghc.get_call_budget("wf-env")
    assert client.call_budget.limit == 5


def test_every_grounding_call_charges_the_budget():
    fake = healthy_transport()
    budget = ghc.CallBudget(workflow_id="wf-charge", limit=10)
    result = gr.ground_remote("octo", "repo", "main", base_url=BASE,
                              raw_base_url=RAW_BASE, get=fake,
                              retry=no_sleep_policy()[0], budget=budget)
    assert result["degraded"] is False
    assert result["calls_used"] == budget.used == fake.call_count == 4
    assert result["call_limit"] == 10


# --- healthy path ---------------------------------------------------------------------

def test_happy_path_returns_full_grounding():
    fake = healthy_transport()
    result = gr.ground_remote("octo", "repo", "main", base_url=BASE,
                              raw_base_url=RAW_BASE, get=fake,
                              retry=no_sleep_policy()[0],
                              budget=ghc.CallBudget(limit=10))
    assert set(result) == RESULT_KEYS
    assert result["mode"] == gr.MODE_REMOTE_FALLBACK
    assert result["degraded"] is False
    assert result["degradation"] is None
    assert [entry["path"] for entry in result["tree"]] == \
        [entry["path"] for entry in TREE]
    assert result["files"] == {"README.md": "# hi",
                               "pyproject.toml": "[project]",
                               "Makefile": "all:"}
    assert result["steps_completed"] == ["tree", "read:README.md",
                                         "read:pyproject.toml",
                                         "read:Makefile"]
    assert result["steps_skipped"] == []


def test_missing_key_file_is_not_a_degradation():
    fake = (ScriptedGet()
            .route("git/trees", ok_tree())
            .route(RAW_BASE, ok_raw("# hi"), FakeResponse(404, json_data={}),
                   ok_raw("all:")))
    result = gr.ground_remote("octo", "repo", "main", base_url=BASE,
                              raw_base_url=RAW_BASE, get=fake,
                              retry=no_sleep_policy()[0],
                              budget=ghc.CallBudget(limit=10))
    assert result["degraded"] is False
    assert "pyproject.toml" not in result["files"]
    assert "read:pyproject.toml" in result["steps_completed"]


def test_backoff_recovers_within_the_policy():
    fake = (ScriptedGet()
            .route("git/trees", ok_tree())
            .route(RAW_BASE, storm_429(), ok_raw("# hi"), ok_raw("[project]"),
                   ok_raw("all:")))
    policy, sleeps = no_sleep_policy(max_attempts=3)
    result = gr.ground_remote("octo", "repo", "main", base_url=BASE,
                              raw_base_url=RAW_BASE, get=fake, retry=policy,
                              budget=ghc.CallBudget(limit=10))
    assert result["degraded"] is False
    assert result["files"]["README.md"] == "# hi"
    assert len(sleeps) == 1  # one backoff sleep before the successful retry


# --- 429 storm: backoff exhausted -> partial result, no exception ---------------------

def test_429_storm_degrades_instead_of_raising():
    fake = (ScriptedGet()
            .route("git/trees", ok_tree())
            .route(RAW_BASE, ok_raw("# hi"), storm_429()))
    policy, sleeps = no_sleep_policy(max_attempts=3)
    result = gr.ground_remote("octo", "repo", "main", base_url=BASE,
                              raw_base_url=RAW_BASE, get=fake, retry=policy,
                              budget=ghc.CallBudget(limit=100))

    assert result["degraded"] is True
    status = result["degradation"]
    assert status["reason"] == gr.DEGRADED_BY_RATE_LIMIT
    assert status["step"] == "read:pyproject.toml"
    assert status["status_code"] == 429

    # Partial picture: full tree, only the files read before the storm.
    assert len(result["tree"]) == len(TREE)
    assert result["files"] == {"README.md": "# hi"}
    assert result["steps_completed"] == ["tree", "read:README.md"]
    assert result["steps_skipped"] == ["read:Makefile"]

    # Backoff ran its course (2 sleeps between 3 tries) and nothing after.
    assert len(sleeps) == 2
    assert fake.call_count == 5  # tree + README + 3 exhausted tries
    assert result["calls_used"] == 5


def test_429_storm_from_the_start_degrades_tree_step():
    fake = (ScriptedGet()
            .route("git/trees", storm_429())
            .route(RAW_BASE, ok_raw("# hi")))
    result = gr.ground_remote("octo", "repo", "main", base_url=BASE,
                              raw_base_url=RAW_BASE, get=fake,
                              retry=no_sleep_policy(max_attempts=2)[0],
                              budget=ghc.CallBudget(limit=100))
    assert result["degraded"] is True
    assert result["degradation"]["reason"] == gr.DEGRADED_BY_RATE_LIMIT
    assert result["degradation"]["step"] == "tree"
    assert result["tree"] is None
    assert result["files"] == {}


# --- call budget exhaustion -> partial result, no exception ---------------------------

def test_budget_exhaustion_degrades_instead_of_raising():
    fake = healthy_transport()
    budget = ghc.CallBudget(workflow_id="wf-ground", limit=3)
    result = gr.ground_remote("octo", "repo", "main", base_url=BASE,
                              raw_base_url=RAW_BASE, get=fake,
                              retry=no_sleep_policy()[0], budget=budget)

    assert result["degraded"] is True
    status = result["degradation"]
    assert status["reason"] == gr.DEGRADED_BY_CALL_BUDGET
    assert status["step"] == "read:Makefile"
    assert status["workflow_id"] == "wf-ground"
    assert status["limit"] == 3
    assert status["used"] == 3

    # Partial picture: tree + the two files the budget still covered.
    assert len(result["tree"]) == len(TREE)
    assert result["files"] == {"README.md": "# hi",
                               "pyproject.toml": "[project]"}
    assert result["steps_completed"] == ["tree", "read:README.md",
                                         "read:pyproject.toml"]
    # The rejected call never reached the transport.
    assert fake.call_count == 3
    assert result["calls_used"] == 3
    assert result["call_limit"] == 3


def test_zero_budget_degrades_without_any_http():
    fake = healthy_transport()
    result = gr.ground_remote("octo", "repo", "main", base_url=BASE,
                              raw_base_url=RAW_BASE, get=fake,
                              retry=no_sleep_policy()[0],
                              budget=ghc.CallBudget(workflow_id="wf-zero",
                                                    limit=0))
    assert result["degraded"] is True
    assert result["degradation"]["reason"] == gr.DEGRADED_BY_CALL_BUDGET
    assert result["degradation"]["step"] == "tree"
    assert fake.call_count == 0
    assert result["tree"] is None
    assert result["files"] == {}
    assert result["calls_used"] == 0


# --- workspace-level entry point --------------------------------------------------------

def test_ground_workspace_empty_checkout_degrades_on_budget(tmp_path):
    empty = tmp_path / "workspace"
    empty.mkdir()
    fake = healthy_transport()
    result = gr.ground_workspace(empty,
                                 remote_url="https://github.com/octo/repo.git",
                                 base_url=BASE, raw_base_url=RAW_BASE,
                                 get=fake, retry=no_sleep_policy()[0],
                                 budget=ghc.CallBudget(limit=1))
    assert result["mode"] == gr.MODE_REMOTE_FALLBACK
    assert result["degraded"] is True
    assert result["degradation"]["reason"] == gr.DEGRADED_BY_CALL_BUDGET
    assert len(result["tree"]) == len(TREE)  # tree grounded, reads were not


def test_ground_workspace_populated_is_local_and_never_degraded(tmp_path):
    (tmp_path / "README.md").write_text("# local")
    (tmp_path / "Makefile").write_text("all:")
    result = gr.ground_workspace(tmp_path)
    assert result["mode"] == gr.MODE_LOCAL
    assert result["degraded"] is False
    assert result["degradation"] is None
    assert result["files"] == {"README.md": "# local", "Makefile": "all:"}
