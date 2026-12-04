# Executor learnings

Running log of lessons learned by the executor agent during Clams tasks,
each with its root cause and the fix applied. See also
`docs/executor-output-hygiene.md` for the mandatory output-hygiene rules.

## Improvement #2: compact discovery to avoid transcript pruning

**Symptom:** Important details (file listings, grep hits, test failures,
commit messages) disappeared mid-task. The context manager pruned them out
of the transcript, so later steps had to re-run discovery or acted on
stale/missing evidence.

**Root cause:** Verbose command output exceeded the transcript/output
budget and caused transcript pruning of important details. Raw dumps
(`cat`, full-tree `grep`, unbounded `git log`, full test-suite streams)
filled the output window, and the pruning policy dropped the oldest and
sometimes the most relevant turns to stay within budget.

**Fix applied:** Switched to compact discovery so that only short,
high-signal summaries ever reach the transcript:

1. **Inspect for signatures instead of reading whole files.** Confirm an
   API surface with `python -c "import inspect, mod;
   print(inspect.signature(mod.fn))"` (or an equivalent symbol/outline
   query) rather than `cat`-ing the source file.
2. **Targeted grep counts.** Establish *whether* and *how often* something
   occurs with `grep -c` / `grep -l` / `git grep -l`, then read only the
   specific matching lines (`grep -n` on one file) if needed.
3. **Scratch-directory experiments.** Run throwaway probes, generated
   scripts and one-off analyses under a scratch directory
   (e.g. `/tmp/opencode/`) so their noise never enters the working tree or
   the transcript.
4. **Output redirection to files with short summaries printed.** Redirect
   verbose commands to log files and echo back a one-line summary
   (exit status plus counts or the last few relevant lines), e.g.:

   ```bash
   pytest -q > /tmp/opencode/pytest.log 2>&1; echo "pytest exit=$? $(grep -c FAILED /tmp/opencode/pytest.log) failures"
   ```

**Result:** The transcript stays within budget, pruning no longer removes
evidence needed later in the task, and full logs remain on disk for
targeted follow-up reads.
