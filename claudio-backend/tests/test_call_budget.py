"""Per-workflow call-budget tests for claudio.github_api_client (no network).

Proves the budget layer around the tree/contents/raw endpoints:

* every remote call (retries included) consumes exactly one unit;
* the budget size is configurable (explicit / env) with a sane default;
* exhaustion raises the distinct :class:`GitHubCallBudgetExhaustedError`
  without issuing any further HTTP request;
* budgets are scoped per workflow, never shared across workflows.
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

BASE = "https://api.test.example"
RAW_BASE = "https://raw.test.example"
TREE = [{"path": "README.md", "type": "blob", "sha": "a" * 40}]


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


class RecordingGet:
    """Stand-in for ``requests.get`` recording every issued request."""

    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls = []

    def __call__(self, url, params=None, timeout=None, headers=None):
        self.calls.append({"url": url, "params": params})
        if len(self.responses) > 1:
            return self.responses.pop(0)
        return self.responses[0] if self.responses else FakeResponse(
            200, json_data={"tree": TREE})

    @property
    def call_count(self):
        return len(self.calls)


def ok_tree():
    return FakeResponse(200, json_data={"tree": TREE})


def ok_contents():
    return FakeResponse(200, json_data={"type": "file", "size": 3,
                                        "content": "aGk="})


def ok_raw():
    return FakeResponse(200, content=b"hello")


@pytest.fixture(autouse=True)
def clean_budget_registry():
    ghc.reset_call_budgets()
    yield
    ghc.reset_call_budgets()


# --- configuration ---------------------------------------------------------------

def test_default_budget_is_sane():
    assert isinstance(ghc.DEFAULT_CALL_BUDGET, int)
    assert ghc.DEFAULT_CALL_BUDGET > 0
    assert ghc.resolve_call_budget_limit() == ghc.DEFAULT_CALL_BUDGET


def test_budget_size_configurable_explicit_and_env(monkeypatch):
    assert ghc.resolve_call_budget_limit(7) == 7

    monkeypatch.setenv(ghc.CALL_BUDGET_ENV_VAR, "42")
    assert ghc.resolve_call_budget_limit() == 42
    # An explicit value always wins over the environment.
    assert ghc.resolve_call_budget_limit(3) == 3

    monkeypatch.setenv(ghc.CALL_BUDGET_ENV_VAR, "not-a-number")
    assert ghc.resolve_call_budget_limit() == ghc.DEFAULT_CALL_BUDGET
    monkeypatch.setenv(ghc.CALL_BUDGET_ENV_VAR, "-5")
    assert ghc.resolve_call_budget_limit() == ghc.DEFAULT_CALL_BUDGET


def test_workflow_id_resolution(monkeypatch):
    monkeypatch.delenv(ghc.WORKFLOW_ID_ENV_VAR, raising=False)
    assert ghc.resolve_workflow_id() == ghc.DEFAULT_WORKFLOW_ID
    assert ghc.resolve_workflow_id("wf-x") == "wf-x"
    monkeypatch.setenv(ghc.WORKFLOW_ID_ENV_VAR, "wf-env")
    assert ghc.resolve_workflow_id() == "wf-env"
    assert ghc.resolve_workflow_id("wf-x") == "wf-x"


# --- every remote call consumes one unit -------------------------------------------

def test_each_remote_call_consumes_one_unit():
    fake = RecordingGet()
    budget = ghc.CallBudget(workflow_id="wf1", limit=10)
    client = ghc.GitHubInspectionClient("octo", "repo", "main", base_url=BASE,
                                        raw_base_url=RAW_BASE, get=fake,
                                        budget=budget)

    assert budget.used == 0
    assert budget.remaining == 10

    fake.responses = [ok_tree()]
    client.list_tree()
    assert budget.used == 1

    fake.responses = [ok_contents()]
    client.get_contents("README.md")
    assert budget.used == 2

    fake.responses = [ok_raw()]
    client.get_raw_text("README.md")
    assert budget.used == 3
    assert budget.remaining == 7
    assert fake.call_count == 3


def test_default_branch_lookup_is_charged():
    fake = RecordingGet([
        FakeResponse(200, json_data={"default_branch": "trunk"}),
        ok_tree(),
    ])
    budget = ghc.CallBudget(workflow_id="wf1", limit=10)
    client = ghc.GitHubInspectionClient("octo", "repo", base_url=BASE,
                                        get=fake, budget=budget)
    client.list_tree()
    # One call for the default-branch lookup + one for the tree.
    assert budget.used == 2
    assert fake.call_count == 2


def test_cached_tree_does_not_consume():
    fake = RecordingGet([ok_tree()])
    budget = ghc.CallBudget(workflow_id="wf1", limit=10)
    client = ghc.GitHubInspectionClient("octo", "repo", "main", base_url=BASE,
                                        get=fake, budget=budget)
    client.list_tree()
    client.list_tree()  # served from the in-memory tree cache
    assert budget.used == 1
    assert fake.call_count == 1


def test_module_level_fetch_helpers_honour_budget():
    fake = RecordingGet([ok_tree(), ok_tree()])
    budget = ghc.CallBudget(workflow_id="wf1", limit=1)
    ghc.fetch_tree("octo", "repo", "main", base_url=BASE, get=fake,
                   budget=budget)
    assert budget.used == 1
    with pytest.raises(ghc.GitHubCallBudgetExhaustedError):
        ghc.fetch_tree("octo", "repo", "main", base_url=BASE, get=fake,
                       budget=budget)
    assert fake.call_count == 1  # second call never hit the network


def test_each_retry_attempt_consumes_one_unit():
    fake = RecordingGet([
        FakeResponse(429, json_data=None, headers={"Retry-After": "0"}),
        ok_tree(),
    ])
    budget = ghc.CallBudget(workflow_id="wf1", limit=5)
    policy = ghc.RetryPolicy(max_attempts=3, sleep=lambda _s: None)
    client = ghc.GitHubInspectionClient("octo", "repo", "main", base_url=BASE,
                                        get=fake, retry=policy, budget=budget)
    assert client.list_tree() == TREE
    # Two HTTP attempts (first 429 + retry) => two units.
    assert budget.used == 2
    assert fake.call_count == 2


# --- exhaustion: distinct signal, zero further HTTP ---------------------------------

def test_exhaustion_raises_distinct_signal_without_http():
    fake = RecordingGet([ok_tree(), ok_contents(), ok_raw()])
    budget = ghc.CallBudget(workflow_id="wf1", limit=2)
    client = ghc.GitHubInspectionClient("octo", "repo", "main", base_url=BASE,
                                        raw_base_url=RAW_BASE, get=fake,
                                        budget=budget)
    client.list_tree()
    client.get_contents("README.md")
    assert fake.call_count == 2

    with pytest.raises(ghc.GitHubCallBudgetExhaustedError) as exc_info:
        client.get_raw_text("README.md")

    # The rejected call never reached the transport.
    assert fake.call_count == 2
    assert budget.used == 2
    err = exc_info.value
    assert err.workflow_id == "wf1"
    assert err.limit == 2
    assert err.used == 2


def test_exhausted_error_is_distinct_from_http_errors():
    assert issubclass(ghc.GitHubCallBudgetExhaustedError, ghc.GitHubAPIError)
    assert not issubclass(ghc.GitHubCallBudgetExhaustedError,
                          ghc.GitHubHTTPError)
    err = ghc.GitHubCallBudgetExhaustedError("boom", workflow_id="w",
                                             limit=0, used=0)
    assert not isinstance(err, ghc.GitHubRateLimitError)
    assert not isinstance(err, ghc.GitHubNotFoundError)


def test_exhaustion_mid_retry_issues_no_further_http():
    fake = RecordingGet([FakeResponse(429, json_data=None,
                                      headers={"Retry-After": "0"})])
    budget = ghc.CallBudget(workflow_id="wf1", limit=1)
    policy = ghc.RetryPolicy(max_attempts=3, sleep=lambda _s: None)
    client = ghc.GitHubInspectionClient("octo", "repo", "main", base_url=BASE,
                                        get=fake, retry=policy, budget=budget)
    with pytest.raises(ghc.GitHubCallBudgetExhaustedError):
        client.list_tree()
    # First attempt consumed the budget; the retry was refused pre-flight.
    assert fake.call_count == 1
    assert budget.used == 1


def test_zero_budget_refuses_every_call():
    fake = RecordingGet([ok_tree()])
    budget = ghc.CallBudget(workflow_id="wf1", limit=0)
    client = ghc.GitHubInspectionClient("octo", "repo", "main", base_url=BASE,
                                        get=fake, budget=budget)
    with pytest.raises(ghc.GitHubCallBudgetExhaustedError):
        client.list_tree()
    assert fake.call_count == 0


# --- per-workflow scoping -------------------------------------------------------------

def test_budgets_are_scoped_per_workflow_not_global():
    a = ghc.get_call_budget("wf-a", limit=3)
    b = ghc.get_call_budget("wf-b", limit=3)
    assert a is not b
    assert a.workflow_id == "wf-a"
    assert b.workflow_id == "wf-b"

    a.consume()
    a.consume()
    a.consume()
    assert a.remaining == 0
    # Workflow b is untouched by a's consumption.
    assert b.used == 0
    assert b.remaining == 3

    with pytest.raises(ghc.GitHubCallBudgetExhaustedError):
        a.consume()
    b.consume()  # still fine


def test_same_workflow_shares_one_budget_across_clients():
    first = ghc.get_call_budget("wf-shared", limit=2)
    fake_a = RecordingGet([ok_tree()])
    client_a = ghc.GitHubInspectionClient("octo", "repo", "main",
                                          base_url=BASE, get=fake_a,
                                          workflow_id="wf-shared")
    assert client_a.call_budget is first
    client_a.list_tree()

    fake_b = RecordingGet([ok_tree()])
    client_b = ghc.GitHubInspectionClient("octo", "other", "main",
                                          base_url=BASE, get=fake_b,
                                          workflow_id="wf-shared")
    assert client_b.call_budget is first
    client_b.list_tree()
    assert first.used == 2

    fake_c = RecordingGet([ok_tree()])
    client_c = ghc.GitHubInspectionClient("octo", "third", "main",
                                          base_url=BASE, get=fake_c,
                                          workflow_id="wf-shared")
    with pytest.raises(ghc.GitHubCallBudgetExhaustedError):
        client_c.list_tree()
    assert fake_c.call_count == 0


def test_two_workflows_run_independently_through_clients():
    fake_a = RecordingGet([ok_tree(), ok_tree(), ok_raw()])
    fake_b = RecordingGet([ok_tree()])
    # Workflow a gets a budget of 2; workflow b keeps the default.
    ghc.get_call_budget("wf-a", limit=2)
    client_a = ghc.GitHubInspectionClient("octo", "repo-a", "main",
                                          base_url=BASE,
                                          raw_base_url=RAW_BASE,
                                          get=fake_a, workflow_id="wf-a")
    client_b = ghc.GitHubInspectionClient("octo", "repo-b", "main",
                                          base_url=BASE, get=fake_b,
                                          workflow_id="wf-b")
    client_a.list_tree()
    client_a.list_files()  # cached tree: no new call
    client_a.get_raw_text("README.md")
    with pytest.raises(ghc.GitHubCallBudgetExhaustedError):
        client_a.get_raw_text("README.md")
    assert fake_a.call_count == 2

    # Workflow b keeps its own untouched budget.
    assert client_b.call_budget is not client_a.call_budget
    assert client_b.list_tree() == TREE
    assert fake_b.call_count == 1


def test_env_workflow_id_scopes_the_registry(monkeypatch):
    monkeypatch.setenv(ghc.WORKFLOW_ID_ENV_VAR, "wf-env")
    monkeypatch.setenv(ghc.CALL_BUDGET_ENV_VAR, "1")
    fake_env = RecordingGet([ok_tree(), ok_tree()])
    client_env = ghc.GitHubInspectionClient("octo", "repo", "main",
                                            base_url=BASE, get=fake_env)
    assert client_env.call_budget.workflow_id == "wf-env"
    assert client_env.call_budget.limit == 1
    client_env.list_tree()
    with pytest.raises(ghc.GitHubCallBudgetExhaustedError):
        client_env.get_raw_text("README.md")
    assert fake_env.call_count == 1

    # A different workflow id gets its own fresh budget.
    fake_other = RecordingGet([ok_tree()])
    client_other = ghc.GitHubInspectionClient("octo", "repo", "main",
                                              base_url=BASE, get=fake_other,
                                              workflow_id="wf-other")
    assert client_other.call_budget.workflow_id == "wf-other"
    client_other.list_tree()
    assert fake_other.call_count == 1


def test_reset_call_budgets_clears_scoped_state():
    a = ghc.get_call_budget("wf-a", limit=1)
    b = ghc.get_call_budget("wf-b", limit=1)
    a.consume()
    b.consume()
    ghc.reset_call_budgets("wf-a")
    fresh_a = ghc.get_call_budget("wf-a", limit=5)
    assert fresh_a is not a
    assert fresh_a.used == 0
    assert fresh_a.limit == 5
    # wf-b was not reset: same object, still exhausted, limit kept.
    assert ghc.get_call_budget("wf-b") is b
    assert b.used == 1
    assert b.limit == 1
