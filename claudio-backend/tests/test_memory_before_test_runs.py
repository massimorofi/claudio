"""Memory retrieved before test runs (root ``src/claudio/run_tests``).

The test-run path must retrieve the repository's project memory
(``claudio.project_memory.load_repo_memory``) immediately before invoking
the test command, so a stored learning such as ``run pytest with
PYTHONPATH=benchmark`` is applied to the command environment instead of
being rediscovered through a failed collection. These tests prove the
contract against the real improvement #8 store
(``claudio_core.learning_memory``):

* with a stored learning, the test command is invoked with the learned
  environment (``PYTHONPATH`` set);
* without learnings, the invocation is unchanged (same command, same
  environment object);
* scope isolation, ``PYTHONPATH`` merging, retrieval-failure degradation
  and injectable invocation all hold.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# The package under test is the root-level ``src/claudio``; make it importable
# regardless of rootdir/PYTHONPATH (same bootstrap as test_project_memory).
_HERE = Path(__file__).resolve()
for _ancestor in _HERE.parents:
    _src = _ancestor / "src"
    if (_src / "claudio" / "run_tests.py").is_file():
        if str(_src) not in sys.path:
            sys.path.insert(0, str(_src))
        break

from claudio.run_tests import TestRun, run_tests  # noqa: E402
from claudio_core.db import Database  # noqa: E402
from claudio_core.learning_memory import save_actioned_learning  # noqa: E402

LEARNING = "run pytest with PYTHONPATH=benchmark"
COMMAND = "python -m pytest tests -q"


def _recording_invoker():
    """Invoker double: records (command, env) instead of running anything."""
    calls: list[tuple] = []

    def invoke(command, env):
        calls.append((command, env))
        return "invoked"

    return calls, invoke


async def _open(tmp_path, name="claudio.db"):
    db = Database(tmp_path / name)
    await db.connect()
    return db


@pytest.mark.asyncio
async def test_stored_learning_is_applied_to_the_test_command_env(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING)
    calls, invoke = _recording_invoker()

    run = await run_tests(
        "acme/app", COMMAND, db=db, env={"PATH": "/usr/bin"}, invoker=invoke
    )
    await db.close()

    assert len(calls) == 1
    command, env = calls[0]
    assert command == COMMAND
    assert env is not None and env["PYTHONPATH"] == "benchmark"
    assert env["PATH"] == "/usr/bin"
    assert isinstance(run, TestRun)
    assert run.env == env
    assert run.result == "invoked"
    assert LEARNING in run.project_memory


@pytest.mark.asyncio
async def test_learning_applied_over_the_process_environment(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING)
    calls, invoke = _recording_invoker()

    await run_tests("acme/app", COMMAND, db=db, env=None, invoker=invoke)
    await db.close()

    env = calls[0][1]
    assert env is not None
    assert "benchmark" in env["PYTHONPATH"].split(os.pathsep)


@pytest.mark.asyncio
async def test_no_learning_invocation_is_unchanged(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING)
    calls, invoke = _recording_invoker()

    run = await run_tests("other/repo", COMMAND, db=db, env=None, invoker=invoke)
    await db.close()

    assert calls == [(COMMAND, None)]
    assert run.env is None
    assert run.project_memory == ""


@pytest.mark.asyncio
async def test_no_learning_passes_the_caller_env_through_untouched(tmp_path):
    db = await _open(tmp_path)
    base_env = {"HOME": "/root", "PATH": "/usr/bin"}
    calls, invoke = _recording_invoker()

    await run_tests("acme/app", COMMAND, db=db, env=base_env, invoker=invoke)
    await db.close()

    assert calls[0][1] is base_env


@pytest.mark.asyncio
async def test_learning_for_another_repo_never_reaches_the_invocation(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING)
    mine_calls, mine_invoke = _recording_invoker()
    theirs_calls, theirs_invoke = _recording_invoker()

    await run_tests(
        "acme/app", COMMAND, db=db, env={"PATH": "/usr/bin"}, invoker=mine_invoke
    )
    await run_tests("someone/else", COMMAND, db=db, env=None, invoker=theirs_invoke)
    await db.close()

    assert mine_calls[0][1]["PYTHONPATH"] == "benchmark"
    assert theirs_calls == [(COMMAND, None)]


@pytest.mark.asyncio
async def test_learned_pythonpath_is_merged_with_the_existing_value(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING)
    calls, invoke = _recording_invoker()

    await run_tests(
        "acme/app", COMMAND, db=db, env={"PYTHONPATH": "existing"}, invoker=invoke
    )
    await db.close()

    assert calls[0][1]["PYTHONPATH"] == f"existing{os.pathsep}benchmark"


@pytest.mark.asyncio
async def test_existing_pythonpath_entry_is_not_duplicated(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING)
    calls, invoke = _recording_invoker()

    await run_tests(
        "acme/app", COMMAND, db=db, env={"PYTHONPATH": "benchmark"}, invoker=invoke
    )
    await db.close()

    assert calls[0][1]["PYTHONPATH"] == "benchmark"


@pytest.mark.asyncio
async def test_multiple_learned_variables_are_all_applied(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(
        db, repo="acme/app", learning="export CI=1 PYTHONPATH=benchmark"
    )
    calls, invoke = _recording_invoker()

    await run_tests(
        "acme/app", COMMAND, db=db, env={"PATH": "/usr/bin"}, invoker=invoke
    )
    await db.close()

    env = calls[0][1]
    assert env["CI"] == "1"
    assert env["PYTHONPATH"] == "benchmark"


@pytest.mark.asyncio
async def test_later_learning_wins_for_the_same_variable(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(db, repo="acme/app", learning="PYTHONPATH=first")
    await save_actioned_learning(db, repo="acme/app", learning="PYTHONPATH=second")
    calls, invoke = _recording_invoker()

    await run_tests("acme/app", COMMAND, db=db, env={}, invoker=invoke)
    await db.close()

    assert calls[0][1]["PYTHONPATH"] == "second"


@pytest.mark.asyncio
async def test_lowercase_prose_assignments_are_not_applied(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(
        db, repo="acme/app", learning="the fix x=1 and pythonpath=benchmark worked"
    )
    calls, invoke = _recording_invoker()

    await run_tests("acme/app", COMMAND, db=db, env=None, invoker=invoke)
    await db.close()

    assert calls == [(COMMAND, None)]


@pytest.mark.asyncio
async def test_command_is_passed_through_unchanged(tmp_path):
    db = await _open(tmp_path)
    command = ["python", "-m", "pytest", "tests", "-q"]
    calls, invoke = _recording_invoker()

    await run_tests("acme/app", command, db=db, invoker=invoke)
    await db.close()

    assert calls[0][0] == command


@pytest.mark.asyncio
async def test_lookup_failure_degrades_to_unchanged_invocation(tmp_path):
    db = await _open(tmp_path)
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING)
    await db.close()  # closed handle: the retrieval cannot serve the read
    calls, invoke = _recording_invoker()

    run = await run_tests("acme/app", COMMAND, db=db, env=None, invoker=invoke)

    assert calls == [(COMMAND, None)]
    assert run.project_memory == ""


@pytest.mark.asyncio
async def test_run_tests_from_db_path(tmp_path):
    path = tmp_path / "claudio.db"
    db = await _open(tmp_path, "claudio.db")
    await save_actioned_learning(db, repo="acme/app", learning=LEARNING)
    await db.close()

    calls, invoke = _recording_invoker()
    await run_tests(
        "acme/app", COMMAND, db_path=path, env={"PATH": "/usr/bin"}, invoker=invoke
    )
    assert calls[0][1]["PYTHONPATH"] == "benchmark"

    empty_calls, empty_invoke = _recording_invoker()
    await run_tests("other/repo", COMMAND, db_path=path, env=None, invoker=empty_invoke)
    assert empty_calls == [(COMMAND, None)]


@pytest.mark.asyncio
async def test_run_tests_requires_a_database_source():
    with pytest.raises(ValueError):
        await run_tests("acme/app", COMMAND)
