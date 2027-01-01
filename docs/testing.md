# Testing code-generated docs

Some files under `docs/` are not hand-written: their content mirrors
**tool/schema output that lives in code** (the tool registry, parameter
signatures, defaults). Those docs are kept in sync by tests, not by a generator
command someone has to remember to run.

The one rule: **code is the source of truth, and the check runs in-process.**

## The standard

| Concern | Where it lives |
| --- | --- |
| Which docs are generated, and from which module | `tests/helpers/generated_docs.py` (the manifest) |
| Rendering the expected text and diffing it | `tests/helpers/schema_sync.py` (renderer + differ) |
| One byte-exact sync test per manifest entry | `tests/test_generated_docs_sync.py` |
| Manifest shape + completeness gate | `tests/test_generated_docs_inventory.py` |
| The generic renderer/differ themselves | `tests/test_schema_sync_helper.py` |

1. **Generated docs are rendered in-process from code by
   `tests/helpers/schema_sync.py`.** The renderer imports the source module
   (`claudio_core.tools.registry`) with `importlib.import_module`, reads the
   tool's live signature and annotations, and rebuilds the code-derived lines —
   the `# \`tool_name\`` H1 and the `## Parameters` table. Hand-written prose is
   carried over verbatim; the renderer only owns the lines it derives from code.
2. **Drift is caught by plain unit tests.** `test_generated_docs_sync.py`
   parametrizes one test per manifest entry and compares raw bytes of the
   committed file with the fresh render. A failure prints a unified diff. There
   is no "regenerate the docs" step to run and no CI job that rewrites files:
   if the doc drifted, the test is red and the diff tells you what to paste.
3. **Doc tasks must never capture live generator output via subprocess.** This is
   the `#316` failure class. A task that shells out to a generator and pastes its
   stdout produces a doc whose content depends on the environment of that one
   run — `PYTHONPATH`, installed extras, the working directory, the network. The
   captured text looks authoritative, so it gets committed, and nothing ever
   re-renders it: the doc silently rots while every test stays green, because no
   test can see the subprocess that produced the file. Captured output is also
   non-deterministic (dict ordering, paths, versions) and unavailable in
   sandboxes that forbid spawning. `tests/test_generated_docs_inventory.py`
   enforces this: it asserts that neither `tests/helpers/generated_docs.py` nor
   `tests/helpers/schema_sync.py` contains `subprocess`, `check_output`,
   `Popen` or `os.system`.

## Adding a new generated doc

Two edits, no new test file.

**1. Declare it in the manifest** — add one entry to `GENERATED_DOCS` in
`tests/helpers/generated_docs.py`:

```python
GeneratedDoc(
    doc="docs/my_tool.md", tool="my_tool",
    source_module="claudio_core.tools.registry",
),
```

That is the two-line snippet (the `doc=`/`tool=` line and the `source_module=`
line) inside a new `GeneratedDoc(...)` entry. The generic `renderer` and
`differ` defaults come from `schema_sync`, so nothing else needs wiring:
`test_generated_docs_sync.py` picks the entry up automatically and gives it its
own collected case, and the coverage gate in that file fails if the entry is
listed but not collected.

**2. Give the file the generator banner** so the completeness guard can find it.
Any one of these, at the start of a line, counts:

```markdown
Source: `claudio-core/src/claudio_core/tools/my_tool.py`
Generated from `claudio_core.tools.registry`
Auto-generated — do not edit by hand.
```

Alternatively the doc simply carries the code-derived shape — a
`## Parameters` heading or a `| Parameter | Type | Default |` table header, or an
H1 naming a registered tool — and the guard detects it that way.

Two scoping rules keep the guard from flagging hand-written prose:

* **Banners are read from the document header only** (the first 20 lines). A
  banner declares provenance, so it belongs at the top; a mention further down
  is discussion, not provenance.
* **Fenced code blocks are sample content.** A banner or a parameter table shown
  inside ``` fences is an example, not the document's own structure — which is
  what lets this very file quote every banner without being mistaken for a
  generated doc.

Then create the doc with the banner plus prose, run the gate, and paste the
rendered table from the diff it prints:

```bash
python -m pytest tests/test_generated_docs_inventory.py \
  tests/test_generated_docs_sync.py tests/test_schema_sync_helper.py -q
```

## The completeness guard

`tests/test_generated_docs_inventory.py` scans `docs/` in the direction the
manifest cannot: file → manifest. Any file carrying a generator banner or
otherwise mirroring registry/tool schema output that is **absent** from
`GENERATED_DOCS` fails the run, so a new generated doc cannot ship without a
sync test. The gate is covered from both sides:

* `test_every_generated_doc_on_disk_is_in_the_manifest` — the gate itself.
* `test_the_guard_actually_sees_the_generated_docs_on_disk` — non-vacuity: the
  scan must find `docs/edit_tool.md`, or it would be green for the wrong reason.
* `test_the_guard_leaves_hand_written_docs_alone` — prose that merely *mentions*
  reports being "generated" is not flagged; banners are line-anchored for
  exactly this reason.
* `test_guard_flags_a_banner_doc_that_is_not_in_the_manifest` and
  `test_guard_flags_a_registry_table_without_a_banner` — detection works on
  synthetic docs, with and without a banner.
* `test_guard_fails_when_a_manifest_entry_is_removed` — the negative case: drop
  `docs/edit_tool.md` from a copy of the manifest and the guard raises, naming
  both the doc and the manifest file to fix.

## Out of scope

`docs/tui.md` and `docs/mcp-codegraph.md` contain option tables, but they
document operator configuration (`settings.py`, MCP config entries), not the
tool registry, so they are not manifest entries. A doc belongs in the manifest
only when its text is derivable from code that a test can import.
