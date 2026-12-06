"""Unit tests for the learning query interface (claudio.learning_query).

Covers the acceptance criteria: a learning recorded with specific context
tags and codebase is returned only when the query's tags and codebase match
it — tag filtering uses AND semantics, codebase filtering is an exact match,
and a query with no filters returns everything recorded.
"""
from __future__ import annotations

import pytest

from claudio.learning_query import (
    LearningQueryStore,
    ingest_learning_memory_entries,
)


def _contents(entries):
    return [e["content"] for e in entries]


def test_matching_learnings_returned_for_tag_set():
    store = LearningQueryStore()
    store.record(
        "run pytest with PYTHONPATH=benchmark",
        tags=["pytest", "ci"],
        codebase="acme/app",
    )
    store.record("pin the rocm driver before training", tags=["rocm"], codebase="acme/app")

    assert _contents(store.query_learnings(tags=["pytest"])) == [
        "run pytest with PYTHONPATH=benchmark"
    ]
    # AND semantics: every requested tag must be present on the entry.
    assert _contents(store.query_learnings(tags=["pytest", "ci"])) == [
        "run pytest with PYTHONPATH=benchmark"
    ]


def test_non_matching_learnings_excluded():
    store = LearningQueryStore()
    store.record("use pytest.approx for float comparisons", tags=["pytest"])
    store.record("docker build needs BuildKit", tags=["docker", "ci"])

    # Tag not present on any entry.
    assert store.query_learnings(tags=["systemd"]) == []
    # Partial overlap is not a match: "ci" alone excludes the pytest entry,
    # and the docker entry lacks "pytest" so the pair matches nothing.
    assert _contents(store.query_learnings(tags=["ci"])) == ["docker build needs BuildKit"]
    assert store.query_learnings(tags=["pytest", "ci"]) == []
    # A superset of the entry's tags still fails the AND check.
    assert store.query_learnings(tags=["docker", "ci", "buildkit"]) == []


def test_filter_by_codebase_exact_match():
    store = LearningQueryStore()
    store.record("migrations need alembic autogenerate", codebase="acme/app")
    store.record("kernel modules live in /lib/modules", codebase="acme/driver")

    assert _contents(store.query_learnings(codebase="acme/app")) == [
        "migrations need alembic autogenerate"
    ]
    assert _contents(store.query_learnings(codebase="acme/driver")) == [
        "kernel modules live in /lib/modules"
    ]
    # Exact match only: a different or partial codebase identity excludes.
    assert store.query_learnings(codebase="acme/other") == []
    assert store.query_learnings(codebase="acme") == []


def test_combined_tag_and_codebase_filters():
    store = LearningQueryStore()
    store.record("PYTHONPATH=benchmark for pytest", tags=["pytest"], codebase="acme/app")
    store.record("pytest fixtures need async marks", tags=["pytest"], codebase="other/repo")
    store.record("ci runners need docker layer caching", tags=["ci"], codebase="acme/app")

    hits = store.query_learnings(tags=["pytest"], codebase="acme/app")
    assert _contents(hits) == ["PYTHONPATH=benchmark for pytest"]
    # Matching one dimension but not the other excludes in both directions.
    assert store.query_learnings(tags=["pytest"], codebase="nobody/nothing") == []
    assert store.query_learnings(tags=["ci"], codebase="other/repo") == []


def test_no_filters_returns_all_recorded():
    store = LearningQueryStore()
    store.record("first lesson", tags=["a"], codebase="acme/app")
    store.record("second lesson", tags=["b"], codebase="other/repo")
    store.record("third lesson")

    everything = store.query_learnings()
    assert _contents(everything) == ["first lesson", "second lesson", "third lesson"]
    # Empty tag list / empty codebase behave as "no filter".
    assert store.query_learnings(tags=[]) == everything
    assert store.query_learnings(codebase="") == everything


def test_recorded_learning_returned_only_when_tags_and_codebase_match():
    """The acceptance scenario: one learning with specific tags + codebase."""
    store = LearningQueryStore()
    entry = store.record(
        "run pytest with PYTHONPATH=benchmark",
        tags=["pytest", "testing"],
        codebase="acme/app",
    )
    assert entry["id"] == 1
    assert entry["codebase"] == "acme/app"
    assert sorted(entry["tags"]) == ["pytest", "testing"]

    # Returned when both dimensions match.
    assert _contents(store.query_learnings(tags=["pytest"], codebase="acme/app")) == [
        "run pytest with PYTHONPATH=benchmark"
    ]
    # Excluded when either dimension does not match.
    assert store.query_learnings(tags=["pytest"], codebase="other/repo") == []
    assert store.query_learnings(tags=["mypy"], codebase="acme/app") == []
    assert store.query_learnings(tags=["pytest", "mypy"], codebase="acme/app") == []


def test_results_are_defensive_copies():
    store = LearningQueryStore()
    store.record("immutable results", tags=["pytest"], codebase="acme/app")
    hits = store.query_learnings(tags=["pytest"])
    hits[0]["tags"].append("injected")
    hits[0]["content"] = "mutated"
    assert store.query_learnings(codebase="acme/app")[0]["tags"] == ["pytest"]
    assert store.query_learnings()[0]["content"] == "immutable results"


def test_ingest_from_existing_learning_store_rows():
    """Rows from claudio_core.learning_memory become queryable: repo_key is
    the codebase and category is a context tag."""
    store = LearningQueryStore()
    rows = [
        {
            "id": 7,
            "repo_key": "acme/app",
            "category": "testing",
            "title": "run pytest with PYTHONPATH=benchmark",
            "content": "run pytest with PYTHONPATH=benchmark",
        },
        {
            "id": 8,
            "repo_key": "other/repo",
            "category": "docker",
            "title": "unrelated fact",
            "content": "unrelated fact",
        },
    ]
    assert ingest_learning_memory_entries(store, rows) == 2

    hits = store.query_learnings(tags=["testing"], codebase="acme/app")
    assert _contents(hits) == ["run pytest with PYTHONPATH=benchmark"]
    assert store.query_learnings(tags=["testing"], codebase="other/repo") == []
    assert store.query_learnings(codebase="acme/app")[0]["metadata"]["source_id"] == 7


def test_record_rejects_empty_content_and_tags():
    store = LearningQueryStore()
    with pytest.raises(ValueError):
        store.record("   ")
    with pytest.raises(ValueError):
        store.record("lesson", tags=["ok", "  "])
