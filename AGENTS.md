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
