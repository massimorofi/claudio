# Agent guidance: turn a PYTHONPATH workaround into a durable fix

**Audience:** the executor and planner agents. This rule is part of the agent
guidance for running tests, alongside the codebase-lookup policy.

## The rule

When an environment-variable workaround such as `PYTHONPATH=<dir>` is what makes
`pytest` **collect** (import) the tests, the agent MUST NOT stop there. It must
**additionally propose a durable fix** so the tests collect for *everyone*, not
just in the agent's current shell.

The env-var workaround only fixes the agent's shell invocation. It is set for one
`Bash` call and evaporates immediately. It does **not** persist for:

- the next agent turn or a re-run of the same command without the prefix,
- CI, a fresh clone, or another developer's machine,
- an IDE or `make test` that never exports the variable.

A green run obtained only through `PYTHONPATH=...` is therefore **fragile
evidence**. Report it as such and pair it with a durable fix.

## Acceptable durable fixes

Propose one of these (in preference order) and explain why it is durable:

1. **The pytest `pythonpath` ini option.** Add the source directory to the
   `pythonpath` setting so pytest prepends it to `sys.path` on every run, no
   matter who invokes it or from where.

   ```toml
   # pyproject.toml
   [tool.pytest.ini_options]
   pythonpath = ["src"]
   ```

   ```ini
   # pytest.ini  (this repo already does this: pythonpath = benchmark)
   [pytest]
   pythonpath = src
   ```

   ```ini
   # tox.ini
   [pytest]
   pythonpath = src
   ```

   This is durable because it lives in the committed config: the same command
   (`python -m pytest`) collects the tests for CI, other agents and other
   developers without any shell prefix.

2. **An editable install** — `pip install -e .` — so the package is importable
   from anywhere in the environment. This is durable because the install is
   recorded in the environment (and, with a lockfile, reproducible), rather than
   being a one-off variable on a single command line.

## What the agent must say

When a `PYTHONPATH=<dir>` prefix was needed to make collection work, the agent's
output must:

- state that the workaround only fixed the agent's shell invocation, and
- propose the durable fix above (the pytest `pythonpath` ini option or an
  editable install), pointing at the concrete file to change
  (`pyproject.toml` / `pytest.ini` / `tox.ini`, or `pip install -e .`).

Do not silently rely on the workaround; do not claim the suite "passes" without
noting that the passing invocation depended on the temporary `PYTHONPATH` value.
