# `surgical_edit` — exact-string replacement edit tool

Source: `claudio-core/src/claudio_core/tools/edit_tool.py`

## Purpose

`surgical_edit` is the executor-facing edit tool for applying **surgical
exact-string patches** to files. It replaces one exact string with another
only when the string occurs an expected number of times, and returns a
unified-diff preview of the change.

Use it instead of writing ad-hoc patch scripts:

- **Count guard** — the edit is refused when `old_string` does not occur
  exactly `expected_count` times, so ambiguous or missing matches fail loudly
  instead of silently patching the wrong place.
- **Diff preview** — every successful call carries a unified diff of the
  change, so the edit is reviewable.
- **Atomic write + backup** — the write is atomic and the previous content is
  backed up, so `rewind_files` can undo it.
- **Structured errors** — failures come back as data (`ok=False` plus a
  machine-readable `error_kind` such as `zero_match`, `multiple_matches`,
  `count_mismatch`, `file_not_found`, `invalid_arguments`,
  `outside_workspace`), never as crashes.

## Parameters

| Parameter | Type | Default | Meaning |
| --- | --- | --- | --- |
| `path` | `str` | required | File path, relative to the workspace or absolute. |
| `old_string` | `str` | required | Exact text to find. Must not be empty. |
| `new_string` | `str` | required | Replacement text. |
| `expected_count` | `int` | `1` | Required number of occurrences of `old_string`. The edit is refused when the actual count differs. |
| `dry_run` | `bool` | `False` | When true, compute the diff preview without writing. |

## Dry-run behavior

With `dry_run=True` the tool runs the full count guard and produces the
unified-diff preview, but **the file is not touched** and no backup is taken.
The result reports `"dry_run": true` and `"changed": false`. This is the
recommended first step: preview the patch, then re-issue the same call with
`dry_run=False` to apply it.

## Example invocation (static)

Given a file `notes.txt` containing:

```text
hello world
```

Invoke the tool with:

```json
{
  "tool": "surgical_edit",
  "arguments": {
    "path": "notes.txt",
    "old_string": "hello world",
    "new_string": "hello claudio",
    "expected_count": 1,
    "dry_run": false
  }
}
```

Expected result (static illustration of the success payload):

```json
{
  "ok": true,
  "error_kind": null,
  "edited": "notes.txt",
  "changed": true,
  "dry_run": false,
  "occurrences": 1,
  "expected_count": 1,
  "diff": "--- notes.txt\n+++ notes.txt\n@@ -1 +1 @@\n-hello world\n+hello claudio\n"
}
```

After the call, `notes.txt` contains `hello claudio`. If `old_string`
occurred zero or several times instead of exactly `expected_count`, the call
would return `ok=False` with `error_kind` set to `zero_match` or
`multiple_matches` and an empty `diff`, and the file would be left untouched.
