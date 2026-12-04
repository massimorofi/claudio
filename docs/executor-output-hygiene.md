# Executor guidance: keep command outputs small

**Audience:** the executor agent. This file defines mandatory output-hygiene
behavior for every command an executor runs.

Keep command outputs small to avoid transcript pruning.

Long raw dumps in the transcript get pruned by the context manager, which
silently destroys the evidence the executor needs later in the task. Every
executor MUST follow these rules:

1. **Redirect verbose output to files and print only short summaries.**
   When a command may produce large output (builds, test runs, linters,
   `git log`, `find`, `ls -R`, dependency installs), redirect it to a file
   and echo back a one-line summary instead of the raw stream:

   ```bash
   pytest -q > /tmp/opencode/pytest.log 2>&1; echo "pytest exit=$? $(grep -c FAILED /tmp/opencode/pytest.log) failures"
   ```

   The summary (exit status plus counts or the last few relevant lines) is
   what belongs in the transcript; the full log stays on disk for targeted
   follow-up reads.

2. **Use targeted grep counts instead of full dumps.** Prefer
   `grep -c` / `grep -l` / `git grep -l` to establish *whether* and *how
   often* something occurs, and only then read the specific matching lines
   (e.g. `grep -n` on one file). Never `cat` or `grep` an entire directory
   tree into the transcript to answer a yes/no question.

3. **Use inspect-style signature checks rather than reading whole files.**
   To confirm an API surface (function names, parameters, class members),
   prefer `python -c "import inspect, mod; print(inspect.signature(mod.fn))"`
   or an equivalent symbol/outline query over reading the full source. Read
   whole files only when the task genuinely requires their content.

These rules apply to every shell, tool and subcommand invocation, not just
the examples above.
