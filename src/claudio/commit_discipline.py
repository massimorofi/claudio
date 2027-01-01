"""Runtime: own commit discipline on the success path (#319, #327).

Two defects, one policy, enforced in code — never in prompt text:

1. **Commit before complete (#327).** An executor that finishes its work
   without committing leaves the task branch with no commit beyond base,
   and the completion gate refuses the attempt with ``no commit on
   branch``. The runtime now closes this gap itself: at task completion,
   *before the gate runs*, it inspects the attempt working tree; if the
   tree is dirty it commits the changes on the task branch with the
   deterministic message ``task(<id>): executor work``. The commit
   policy is chosen and enforced unconditionally — there is no opt-out
   flag; a clean tree needs no commit, a dirty tree always gets one.

2. **Intent-only narration (#62, merged into #319).** A turn that only
   *announces* file writes or commits ("I will write the module and
   commit it") but performed no write/commit tool action is narration,
   not work. Yielding such a turn to the completion gate wastes the
   attempt; the runtime detects it and continues the turn instead.

The two halves meet in :func:`advance_turn`, the single runtime entry
point a turn finishes through: a narration-only turn continues (the gate
never runs), any other turn completes through :func:`complete_task`,
which applies :func:`commit_before_complete` and only then runs the
:func:`completion_gate`.

Like the sibling runtime modules this is vendor-free: git is driven
through ``subprocess`` so the policy is testable against real scratch
repositories, and the commit identity is resolved by the one shared helper
(:mod:`claudio.vcs.committer`) and passed on the commit invocation, so the
policy never depends on the container's git config. The failure path
counterpart lives in :mod:`claudio.wip_snapshot`.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from .vcs.committer import committer_env, committer_git_args
from .wip_snapshot import (
    _git,
    ensure_attempt_branch,
    is_working_tree_dirty,
)

__all__ = [
    "CommitDisciplineError",
    "task_commit_message",
    "commit_before_complete",
    "completion_gate",
    "CompletionOutcome",
    "complete_task",
    "announces_write_or_commit",
    "performed_write_or_commit",
    "is_narration_only_turn",
    "TurnOutcome",
    "advance_turn",
]


class CommitDisciplineError(RuntimeError):
    """A git operation the commit-discipline policy depends on failed."""


#: The deterministic completion message. Same task id -> same message, so
#: tooling (and the next attempt) can match the commit the runtime made.
def task_commit_message(task_id: str) -> str:
    """The deterministic commit message: ``task(<id>): executor work``."""
    return f"task({task_id}): executor work"


# ---------------------------------------------------------------------------
# Half 1 — commit before complete (#327)
# ---------------------------------------------------------------------------

def commit_before_complete(cwd: Path | str, branch: str, task_id: str,
                           base_ref: str = "main",
                           committer: str | None = None) -> dict[str, str] | None:
    """Enforce the commit policy at task completion, before the gate runs.

    Make *branch* current, inspect the working tree and, when it is dirty,
    commit every change on the task branch with the deterministic message
    :func:`task_commit_message`. Returns ``{"message", "sha"}`` when a
    commit was made, ``None`` when the tree was already clean. The policy
    is unconditional: a dirty tree always produces a commit; a failing git
    operation raises :class:`CommitDisciplineError` rather than being
    swallowed.

    *committer* is the optional explicit per-commit identity. It is resolved by
    the one shared helper (:func:`claudio.vcs.committer.resolve_committer`:
    explicit argument > ``settings.git_committer`` > built-in default) and
    applied to this commit invocation through ``GIT_COMMITTER_NAME`` /
    ``GIT_COMMITTER_EMAIL`` plus the matching ``user.name`` / ``user.email``
    overrides, so the completion commit is never attributed to the container's
    ambient git identity.
    """
    ensure_attempt_branch(cwd, branch, base_ref)
    if not is_working_tree_dirty(cwd):
        return None
    message = task_commit_message(task_id)
    env = committer_env(committer)
    _git(cwd, "add", "-A", env=env)
    _git(cwd, *committer_git_args(committer), "commit", "-q", "-m", message,
         env=env)
    return {"message": message, "sha": _git(cwd, "rev-parse", "HEAD", env=env)}


def completion_gate(cwd: Path | str, branch: str,
                    base_ref: str = "main") -> dict[str, Any]:
    """The completion gate's branch check, as the runtime sees it.

    Passes when *branch* carries at least one commit beyond *base_ref*;
    otherwise refuses with the exact reason ``no commit on branch``.
    """
    ahead = _git(cwd, "rev-list", "--count", f"{base_ref}..{branch}")
    if int(ahead) == 0:
        return {"ok": False, "reason": "no commit on branch"}
    return {"ok": True, "reason": ""}


@dataclass
class CompletionOutcome:
    """Result of running one task completion through the runtime."""

    status: str  # completed | refused
    commit: dict[str, str] | None
    gate: dict[str, Any]


def complete_task(cwd: Path | str, branch: str, task_id: str,
                  base_ref: str = "main",
                  gate: Callable[..., dict[str, Any]] | None = None,
                  committer: str | None = None,
                  ) -> CompletionOutcome:
    """Complete a task: commit first, then the gate — in that order.

    :func:`commit_before_complete` always runs before the gate, so a dirty
    working tree can no longer reach the gate as ``no commit on branch``.
    *gate* is injectable for tests and defaults to :func:`completion_gate`.
    *committer* is the optional explicit per-commit identity forwarded to the
    commit (resolved by the shared committer helper when ``None``).
    """
    commit = commit_before_complete(cwd, branch, task_id, base_ref, committer)
    verdict = (gate or completion_gate)(cwd, branch, base_ref)
    status = "completed" if verdict.get("ok") else "refused"
    return CompletionOutcome(status=status, commit=commit, gate=verdict)


# ---------------------------------------------------------------------------
# Half 2 — intent-only narration detection (#62, merged into #319)
# ---------------------------------------------------------------------------

#: Tool names that write to the working tree (compared lowercased).
WRITE_TOOLS = frozenset({
    "write", "edit", "multiedit", "notebookedit", "searchreplace",
    "str_replace_editor", "create_file", "save_file", "apply_patch",
})

#: Command substrings that make a tool action a commit action.
COMMIT_COMMAND_MARKERS = ("git commit", "git add")

#: An announcement of intent to write or commit: a first-person future /
#: immediate intent phrase followed by a write/commit verb stem. Matching
#: on stems (``writ``, ``commit``, ...) covers writes/writing,
#: commits/committing and similar inflections.
_INTENT_PHRASE = re.compile(
    r"\b(?:i(?:'ll| will)|we(?:'ll| will)|let me|i(?:'m| am) going to)"
    r"[^.!?\n]*?\b(?:writ|creat|add|updat|edit|patch|commit|push)\w*",
    re.IGNORECASE,
)


def _action_text(action: Any) -> str:
    """Flatten one tool action to the text the detectors inspect."""
    if isinstance(action, str):
        return action
    if isinstance(action, dict):
        parts = [str(action.get("tool", ""))]
        for key in ("command", "input", "args", "description"):
            value = action.get(key)
            if value is not None:
                parts.append(str(value))
        return " ".join(parts)
    return str(getattr(action, "tool", action))


def announces_write_or_commit(text: str) -> bool:
    """True when *text* announces an intent to write files or commit."""
    return bool(_INTENT_PHRASE.search(text or ""))


def performed_write_or_commit(tool_actions: Iterable[Any]) -> bool:
    """True when the turn actually executed a write or commit tool action."""
    for action in tool_actions or ():
        flat = _action_text(action)
        name = flat.split(" ", 1)[0].strip().lower()
        if name in {t.lower() for t in WRITE_TOOLS}:
            return True
        lowered = flat.lower()
        if any(marker in lowered for marker in COMMIT_COMMAND_MARKERS):
            return True
    return False


def is_narration_only_turn(text: str, tool_actions: Iterable[Any]) -> bool:
    """True when the turn only *talks about* writing/committing.

    The turn announces file writes or commits but performed no write or
    commit tool action — narration, not work. Such a turn must continue
    instead of yielding to the completion gate.
    """
    return announces_write_or_commit(text) and not performed_write_or_commit(
        tool_actions)


@dataclass
class TurnOutcome:
    """Runtime verdict for a finishing turn."""

    action: str  # continue | complete
    reason: str
    commit: dict[str, str] | None = None
    gate: dict[str, Any] | None = None


def advance_turn(text: str, tool_actions: Iterable[Any],
                 cwd: Path | str, branch: str, task_id: str,
                 base_ref: str = "main",
                 gate: Callable[..., dict[str, Any]] | None = None,
                 committer: str | None = None,
                 ) -> TurnOutcome:
    """Drive one finishing turn through the runtime.

    A narration-only turn continues — the gate is never reached and no
    commit is made. Any other turn completes through
    :func:`complete_task` (commit-before-complete, then the gate).
    *committer* is the optional explicit per-commit identity used for the
    completion commit; ``None`` falls back to ``settings.git_committer``.
    """
    if is_narration_only_turn(text, tool_actions):
        return TurnOutcome(
            action="continue",
            reason=("narration-only turn: announced writes/commits with no "
                    "write/commit tool action; continuing instead of "
                    "yielding to the gate"),
        )
    outcome = complete_task(cwd, branch, task_id, base_ref=base_ref,
                            gate=gate, committer=committer)
    return TurnOutcome(
        action="complete",
        reason=outcome.status,
        commit=outcome.commit,
        gate=outcome.gate,
    )
