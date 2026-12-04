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
