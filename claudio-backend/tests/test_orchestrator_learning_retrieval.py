"""Orchestrator task-prompt composition pulls learnings from the query API.

Covers the acceptance criteria: a recorded learning whose codebase and
context tags match the task appears in the composed prompt, a learning
that does not match is excluded, and when nothing matches the prompt
degrades gracefully to the base task prompt with no learnings section.
"""
from __future__ import annotations

import pytest

from claudio import orchestrator
from claudio.learning_query import LearningQueryStore
from claudio.orchestrator import (
    LEARNINGS_HEADER,
    OrchestratorTask,
    applicable_learnings,
    build_task_prompt,
    compose_task_prompt,
)


def _store_with(*records):
    store = LearningQueryStore()
    for content, tags, codebase in records:
        store.record(content, tags=tags, codebase=codebase)
    return store


def test_matching_learning_appears_in_composed_prompt():
    store = _store_with(
        ("run pytest with PYTHONPATH=benchmark", ["pytest", "ci"], "acme/app"),
    )
    task = OrchestratorTask(
        prompt="Fix the failing CI job.",
        codebase="acme/app",
        context_tags=["pytest", "ci"],
    )

    prompt = compose_task_prompt(task, store=store)

    assert "Fix the failing CI job." in prompt
    assert "run pytest with PYTHONPATH=benchmark" in prompt
    assert LEARNINGS_HEADER in prompt


def test_non_matching_learning_excluded_from_prompt():
    store = _store_with(
        # Wrong tag set for the task.
        ("pin the rocm driver before training", ["rocm"], "acme/app"),
        # Right tag, wrong codebase.
        ("always rebase before merging", ["pytest"], "other/repo"),
    )
    task = OrchestratorTask(
        prompt="Make the test suite green.",
        codebase="acme/app",
        context_tags=["pytest"],
    )

    prompt = compose_task_prompt(task, store=store)

    assert "Make the test suite green." in prompt
    assert "pin the rocm driver before training" not in prompt
    assert "always rebase before merging" not in prompt


def test_only_matching_learning_included_when_both_present():
    store = _store_with(
        ("MATCH use pytest -q for fast feedback", ["pytest"], "acme/app"),
        ("NOMATCH deploy with docker compose on staging", ["docker"], "acme/app"),
    )
    task = OrchestratorTask(
        prompt="Speed up the test loop.",
        codebase="acme/app",
        context_tags=["pytest"],
    )

    prompt = compose_task_prompt(task, store=store)

    assert "MATCH use pytest -q for fast feedback" in prompt
    assert "NOMATCH deploy with docker compose on staging" not in prompt


def test_graceful_degradation_when_nothing_matches():
    store = _store_with(
        ("unrelated lesson", ["rocm"], "other/repo"),
    )
    task = OrchestratorTask(
        prompt="Do the thing.",
        codebase="acme/app",
        context_tags=["pytest"],
    )

    prompt = compose_task_prompt(task, store=store)

    assert prompt == "Do the thing."
    assert LEARNINGS_HEADER not in prompt


def test_empty_store_degrades_to_base_prompt():
    task = OrchestratorTask(
        prompt="Plain task.",
        codebase="acme/app",
        context_tags=["pytest"],
    )

    assert compose_task_prompt(task, store=LearningQueryStore()) == "Plain task."


def test_default_store_used_when_none_passed(monkeypatch):
    store = _store_with(
        ("remembered via the default store", ["ci"], "acme/app"),
    )
    monkeypatch.setattr(orchestrator, "get_default_store", lambda: store)
    task = OrchestratorTask(prompt="Continue CI work.", context_tags=["ci"])

    prompt = compose_task_prompt(task)

    assert "remembered via the default store" in prompt


def test_store_failure_degrades_to_no_learnings():
    class BrokenStore:
        def query_learnings(self, **kwargs):
            raise RuntimeError("store offline")

    task = OrchestratorTask(
        prompt="Carry on.",
        codebase="acme/app",
        context_tags=["pytest"],
    )

    assert compose_task_prompt(task, store=BrokenStore()) == "Carry on."
    assert applicable_learnings(task, store=BrokenStore()) == []


def test_build_task_prompt_convenience_wrapper():
    store = _store_with(
        ("export PYTHONPATH before pytest", ["pytest"], "acme/app"),
    )

    prompt = build_task_prompt(
        "Run the suite.",
        codebase="acme/app",
        context_tags=["pytest"],
        store=store,
    )

    assert "Run the suite." in prompt
    assert "export PYTHONPATH before pytest" in prompt
