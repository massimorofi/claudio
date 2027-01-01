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

### Survey the API surface and dependent tests before fixing shared behavior (issue #322)

Before designing a fix that changes shared behavior (a public function, a
shared helper, a common utility), survey its actual API surface and every
dependent caller and test first. Do not design the fix from the single failing
test you happened to see.

Rule:

- Enumerate dependents with targeted greps (`git grep -n "helper_name"`, plus
  the tests that reference it) and confirm signatures with
  `python -c "import inspect, mod; print(inspect.signature(mod.fn))"` before
  choosing the fix.
- A fix designed from one failing test silently breaks sibling behavior that
  other dependents rely on; keep the existing contract and add new behavior
  beside it when dependents disagree.

Example — a new caller needs a dict, existing callers expect a bare int:

```python
# Wrong: change the shared helper's return shape for one caller; every other
# dependent silently breaks
def parse_retries(raw):
    return {"value": int(raw)}

# Right: survey dependents first (git grep -n parse_retries), keep the shared
# contract, and add the new shape as a separate function
def parse_retries(raw):          # unchanged contract for existing dependents
    return int(raw)

def parse_retries_config(raw):   # new behavior, no dependents to break
    return {"value": int(raw)}
```

Here the survey (`git grep` + `inspect.signature`) is what reveals that the
return shape is shared behavior, so the fix extends the surface instead of
mutating it.

### Default to compact command output (issue #284)

Keep command outputs small by default. Verbose raw dumps get pruned from the
transcript, which silently destroys the evidence the executor needs later in
the task.

Rule:

- Inspect for signatures instead of reading whole files
  (`python -c "import inspect, mod; print(inspect.signature(mod.fn))"` or an
  equivalent symbol/outline query).
- Use targeted grep counts (`grep -c` / `grep -l` / `git grep -l`) to establish
  *whether* and *how often* something occurs, and only then read the matching
  lines.
- Run throwaway probes and generated scripts under a scratch directory (e.g.
  `/tmp/opencode/`) so their noise never enters the working tree or the
  transcript.
- Redirect verbose output to files and echo back a one-line summary (exit
  status plus counts or the last few relevant lines).

Example — running the test suite:

```bash
# Wrong: stream the whole run into the transcript; the context manager prunes
# the failures you need later
pytest -q

# Right: redirect to a scratch file, print a short summary
pytest -q > /tmp/opencode/pytest.log 2>&1; echo "pytest exit=$? $(grep -c FAILED /tmp/opencode/pytest.log) failures"
```

Here the summary line (exit status + failure count) is what belongs in the
transcript; the full log stays on disk for targeted follow-up reads.

### Prefer minimal diffs: surgical edits over full rewrites (issue #278)

When changing a working script, make the smallest edit that implements the fix
— an exact string replacement of the lines that are actually wrong — never a
full rewrite of the file.

Rule:

- Use exact old-string → new-string edits on the defective lines; do not
  regenerate or overwrite a working file to change a few lines.
- A full rewrite silently re-introduces deleted behavior (flags, guards,
  cleanup) and makes the diff unauditable; a surgical diff shows exactly what
  changed.

Example — raising one timeout in a working build script:

```bash
# Wrong: rewrite the whole 300-line script to change one value
python3 -c "open('scripts/build.sh','w').write(entirely_new_script_text)"

# Right: surgical edit of the single defective line
#   old_string: timeout=30
#   new_string: timeout=120
```

Here the one-line diff is reviewable at a glance and provably cannot disturb
the rest of the script, which a regenerated file cannot promise.

### Use pipefail in piped verification commands (issue #326)

A pipeline reports only the **last** command's exit status, so a failing
producer masked by a succeeding consumer looks green. Piped verification
commands MUST use `set -o pipefail` or check `${PIPESTATUS[0]}`; a masked
non-zero exit must never pass as green.

Rule:

- Prefix piped checks with `set -o pipefail` (bash/zsh), or test
  `${PIPESTATUS[0]}` explicitly when you need the first command's status.
- Never treat `cmd | grep ...`, `cmd | tail`, or `cmd | head` exiting 0 as
  proof that `cmd` succeeded.

Example — verifying a test run through a filter:

```bash
# Wrong: pytest failures are masked because tail/grep exit 0
pytest -q | tail -5; echo "exit=$?"

# Right: the pipeline fails if pytest fails
set -o pipefail; pytest -q | tail -5; echo "exit=$?"
# or, without changing shell options:
pytest -q | tail -5; [ "${PIPESTATUS[0]}" -eq 0 ] && echo "pytest green"
```

Here `pipefail`/`${PIPESTATUS[0]}` makes the pipeline's exit status reflect the
real producer, so a red run can no longer be reported as green evidence.

### A HEAD failure is not proof an endpoint is down (issue #321)

Some HTTP endpoints reject `HEAD` with `405 Method Not Allowed` while serving
`GET` correctly. Do not conclude an endpoint is down from a failed `HEAD`
probe; fall back to a ranged `GET` before drawing that conclusion.

Rule:

- When a `HEAD` probe (`curl -sI`) returns 4xx/5xx, retry with a 1-byte ranged
  `GET` (`curl -fsSL -o /dev/null -r 0-0 <url>`) before declaring the endpoint
  down.
- Only after the ranged `GET` also fails may the endpoint be called down;
  report which method produced which status.

Example — probing a builds API:

```bash
# Wrong: declares the endpoint down on a 405 from HEAD
curl -sI https://api.example.com/v1/builds | head -1   # HTTP/1.1 405 → "endpoint is down"

# Right: fall back to a ranged GET before concluding
curl -sI https://api.example.com/v1/builds | head -1
curl -fsSL -o /dev/null -r 0-0 https://api.example.com/v1/builds \
  && echo "endpoint up (GET works; HEAD rejected)"
```

Here the ranged `GET` distinguishes "endpoint down" from "endpoint refuses
HEAD", so a 405 on `HEAD` no longer produces a false outage report.

### Verify the install chain instead of aborting on EBADENGINE (issue #320)

`npm` `EBADENGINE` warnings are non-fatal: the install still succeeds. When
`npm install`, the compile step and the tests all exit 0, the warning is not a
failure — verify the chain's exit statuses instead of aborting on the warning.

Rule:

- Check the exit status of each link in the chain (install → compile → tests);
  treat `EBADENGINE` as a note to report in the summary, not a stop condition.
- Only a non-zero exit in one of those steps is a real failure; do not grep the
  warning text and treat a hit as fatal.

Example — Node toolchain setup:

```bash
# Wrong: abort on the warning text, even though everything would work
npm install 2>&1 | grep -q EBADENGINE && { echo "toolchain unsupported"; exit 1; }

# Right: verify the chain's exit statuses
npm install && npm run build && npm test; echo "chain exit=$?"
# EBADENGINE printed but chain exit 0 → proceed and mention the warning
```

Here the evidence that matters is the three exit codes (install, compile,
tests); the warning text alone says nothing about whether the chain works.

### Resolve a symlinked target directory before writing, and track exactly one copy

When the target directory of a write is a symlink, the write follows the link and
lands at the resolved physical path while the path you typed still looks correct,
so git can end up tracking the same file twice: once at the symlink path and once
at the physical path. Resolve the symlink first, write at the resolved physical
path, and verify with `git status --porcelain` that exactly one copy of the file
is tracked.

Rule:

- Resolve the destination before writing (`readlink -f <dir>`, or
  `Path(dir).resolve()`) and write at the resolved physical path, never at the
  symlink path you happened to be handed.
- After the write, run `git status --porcelain` and confirm exactly one path for
  that file is listed; two entries (symlink path plus physical path) means the
  same bytes are about to be committed twice and the checkout will disagree with
  itself.
- Do not "fix" a duplicate by deleting one copy blindly: keep the physical path as
  the single tracked copy and turn the symlink path back into a link (or drop it),
  so the tree has one source of truth.

Example — writing a report into a linked directory:

```bash
# Wrong: writes through the link, leaving both paths as tracking candidates
mkdir -p reports && ln -s reports linked_reports
python3 gen_report.py --out linked_reports/run.md
git add -A && git status --porcelain    # reports/run.md AND linked_reports/run.md

# Right: resolve first, write at the physical path, then verify one tracked copy
dir=$(readlink -f linked_reports)       # -> /repo/reports
python3 gen_report.py --out "$dir/run.md"
git add -A && git status --porcelain    # exactly one copy of run.md tracked
```

Here `readlink -f` makes the write land on the physical path the repository
actually tracks, and the `git status --porcelain` check is what proves exactly one
copy — not two — is staged before the commit lands.

# Contributor guide

## Running the tests

The test environment is derived, not hand-set. `scripts/derive_test_env.py`
scans the repository configuration files (`pytest.ini`, `Makefile`,
`pyproject.toml`, `tox.ini`, `setup.cfg`, `.github/workflows/*.yml`) and emits
the `PYTHONPATH` entries, install steps and recommended pytest command the
suite needs.

Before running pytest, evaluate the derived environment (plus any derived
install steps it prints):

    eval "$(python3 scripts/derive_test_env.py --export)"
    python3 -m pytest tests -q

Use the Makefile entry point, which does exactly that:

    make test

`make test` evaluates `python3 scripts/derive_test_env.py --export`, runs any
install steps the script detects, and then invokes the recommended pytest
command from the same output. Inspect what it would apply with:

    make test-env

The root `conftest.py` also bootstraps the derived `PYTHONPATH` entries (e.g.
`benchmark`) onto `sys.path` when the derived config requires them, so
collection still works if the environment was not eval'd first.

Do not export `PYTHONPATH` by hand. When a new source tree needs to be
importable from the tests, add it to the `PYTHONPATH` variable in the
`Makefile` so the derivation script keeps every entry point in sync.

Root collection ignores `claudio-core/tests/test_issue58_{accounting,bench,tier1}.py`
(see `collect_ignore` in the root `conftest.py`): they share basenames with
`claudio-backend/tests/test_issue58_*.py` and would otherwise abort collection
with `import file mismatch` errors. Run them per-package instead:
`cd claudio-core && python3 -m pytest tests -q`.
