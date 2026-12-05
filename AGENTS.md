# AGENTS.md — agent & planner guidance

## Built-in workspace exploration fallback (do not re-implement)

Filesystem exploration has a **built-in GitHub API fallback**. The entry
points in `src/claudio/exploration.py` (`WorkspaceExplorer.list_dir`,
`WorkspaceExplorer.lookup`, `WorkspaceExplorer.read_file`, or the
`open_workspace()` factory) classify the configured workspace once with
`claudio.workspace_state.detect`:

- **POPULATED** → mode `local`: listings, path lookups and file reads are
  served from the local filesystem. **No HTTP request is ever made.**
- **MISSING** or **EMPTY** (bare/never-populated checkout, `.git` metadata
  ignored) with a resolvable `origin` remote → mode `remote_fallback`: the
  same calls are served transparently from the GitHub API via
  `claudio.github_api_client.GitHubInspectionClient`, with an identical
  result shape (`"mode"` included), so callers are source-agnostic.

The selected mode (`local` vs `remote_fallback`) is logged **once per
session** (`claudio.exploration` logger) and surfaced via
`exploration.session_mode()` so the planner and logs can see the strategy.

### The three fallback endpoints

Remote fallback is served exclusively from these GitHub REST endpoints:

1. **Recursive tree listing** (directory listing):
   `GET /repos/{owner}/{repo}/git/trees/{ref}?recursive=1`
2. **Contents metadata** (path lookup):
   `GET /repos/{owner}/{repo}/contents/{path}?ref={ref}`
3. **Raw file content** (file reads):
   `GET https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{path}`

The repository identity (`owner`/`name`/default `ref`) is resolved by
`workspace_state.parse_repo_identity` from the configured `origin` remote
URL or `path/.git/config`. Authentication uses `GITHUB_TOKEN` / `GH_TOKEN`.

### Rules for agents and planners

- Do **not** pre-clone or manually populate a workspace just to list or read
  files — the fallback already serves MISSING/EMPTY workspaces remotely.
- Do **not** re-implement emptiness detection or GitHub calls per workflow;
  call the exploration entry points and read the reported `mode`.
- The HTTP transport is injectable (`get=`) for tests; never hit the real
  network from tests.

## Executor guidance

### Telemetry assertions: derive expected values from source quantities

When asserting on telemetry values (ratios, rates, totals, averages) in tests,
the expected value MUST be computed from the same source quantities the
implementation uses, never hand-typed as a rounded decimal.

Rule:

- Write the expected value as an expression over the original inputs, wrapped
  in `pytest.approx` (with an explicit tolerance if the implementation rounds).
- Do not copy a rounded constant (e.g. `0.5417`) out of the implementation or
  a previous test run; rounded constants silently drift when the source
  quantities change and hide off-by-rounding defects.

Example — cache hit ratio for 650 cached / 1200 prompt tokens:

```python
# Wrong: hand-typed rounded decimal
assert acc.usage_totals("r1")["cache_hit_ratio"] == pytest.approx(0.5417, abs=1e-4)

# Right: derived from the same source quantities the implementation uses
cached, prompt = 650, 1200
acc.record_llm_call(LlmCallRecord(..., input_tokens=prompt, cached_input_tokens=cached))
assert acc.usage_totals("r1")["cache_hit_ratio"] == pytest.approx(cached / prompt, abs=1e-4)
```

Here `pytest.approx(650/1200)` makes the assertion self-documenting: the
source quantities (650 cached / 1200 prompt tokens) appear in the test, and
the expected value is derived from them rather than rounded by hand.
