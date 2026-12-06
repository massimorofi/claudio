"""Task prompt composition for the orchestrator, with learning retrieval.

The orchestrator builds the prompt an executor receives for one task. Each
task carries the codebase it operates on and the context tags describing the
work (test framework, subsystem, ...). The learning query API
(:mod:`claudio.learning_query`) stores validated lessons earned by past
runs against a codebase and tag set; this module closes the loop: when a
task prompt is composed, the learnings applicable to that task's codebase
and context tags are fetched through the query API and rendered into a
dedicated learnings section of the prompt, so the executor starts from what
already worked instead of rediscovering it.

Retrieval degrades gracefully:

* when no recorded learning matches the task, the composed prompt is
  exactly the base task prompt — no learnings section, no placeholder;
* a store that raises during the query is treated as "no learnings" rather
  than failing prompt composition.

A task with no codebase and no context tags imposes no filter, so every
recorded learning applies (same semantics as
:meth:`claudio.learning_query.LearningQueryStore.query_learnings`).
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable

from .learning_query import LearningQueryStore, get_default_store

#: Header introducing the learnings section in a composed prompt.
LEARNINGS_HEADER = "## Learnings"

#: Line shown under the header explaining where the bullets come from.
LEARNINGS_INTRO = "Validated lessons from past runs applicable to this task:"


@dataclass(frozen=True)
class OrchestratorTask:
    """One unit of work as the orchestrator sees it.

    ``prompt`` is the base instruction written for the executor;
    ``codebase`` is the codebase identity the task operates on (``None``
    means codebase-agnostic) and ``context_tags`` describe the task's
    context. Both are used to select applicable learnings.
    """

    prompt: str
    codebase: str | None = None
    context_tags: tuple[str, ...] = field(default_factory=tuple)
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "context_tags", tuple(self.context_tags))


def applicable_learnings(
    task: OrchestratorTask,
    store: LearningQueryStore | None = None,
) -> list[dict[str, Any]]:
    """Learnings from ``store`` applicable to ``task``'s codebase and tags.

    Delegates filtering to :meth:`LearningQueryStore.query_learnings`
    (AND tag semantics, exact codebase match). Falls back to the
    process-wide default store when ``store`` is omitted, and returns an
    empty list when the query itself fails, so prompt composition never
    breaks because of the learning store.
    """
    resolved = store if store is not None else get_default_store()
    try:
        return resolved.query_learnings(
            tags=list(task.context_tags) or None,
            codebase=task.codebase,
        )
    except Exception:
        return []


def render_learnings_section(learnings: Iterable[dict[str, Any]]) -> str:
    """The learnings block for a prompt, or ``""`` when there are none."""
    entries = list(learnings)
    if not entries:
        return ""
    lines = [LEARNINGS_HEADER, "", LEARNINGS_INTRO, ""]
    lines.extend(f"- {entry['content']}" for entry in entries)
    return "\n".join(lines)


def compose_task_prompt(
    task: OrchestratorTask,
    store: LearningQueryStore | None = None,
) -> str:
    """Compose the executor prompt for ``task``.

    The base task prompt is returned unchanged when no learning matches;
    otherwise the applicable learnings are appended as a dedicated
    learnings section.
    """
    base = str(task.prompt).strip()
    section = render_learnings_section(applicable_learnings(task, store))
    if not section:
        return base
    return f"{base}\n\n{section}"


def build_task_prompt(
    prompt: str,
    *,
    codebase: str | None = None,
    context_tags: Iterable[str] | None = None,
    store: LearningQueryStore | None = None,
) -> str:
    """Convenience wrapper: compose a prompt from its parts."""
    task = OrchestratorTask(
        prompt=prompt,
        codebase=codebase,
        context_tags=tuple(context_tags or ()),
    )
    return compose_task_prompt(task, store=store)
