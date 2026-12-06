"""Wire env-fix detection into the command-execution pipeline.

:mod:`learning.env_fix` detects *that* a failing test invocation turned green
because of an environment change. This module closes the loop: every command
the pipeline executes is fed through the detector, and each detected
fail→green-with-env-change transition is persisted as a repo-scoped learning
through the existing learnings store
(:func:`claudio_core.learning_memory.save_actioned_learning`), so the next
session on the same repository is told the working invocation instead of
rediscovering it.

Integration point
-----------------

The pipeline's command executor is wrapped once with
:meth:`EnvFixLearningRecorder.instrument`. The wrapper is transparent — it
returns the executor's result unchanged — and observes every execution:
command, effective environment and exit code. No pipeline module needs to
know about learnings; it only needs to run through the wrapper.

Deduplication
-------------

Repeated identical transitions must create exactly one learning. A
transition is fingerprinted (repository scope + command + normalized env
delta) and checked twice: against an in-process set, and against the
persisted learnings of the repository (the fingerprint marker is embedded
in the learning content). A second identical transition — even from a fresh
recorder in a later process — is therefore never stored twice.
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any, Awaitable, Callable, Mapping, Optional

from claudio_core.learning_memory import (
    REPO_STATUS_DONE,
    list_actioned_learnings,
    normalize_repo_key,
    save_actioned_learning,
)

from .env_fix import EnvFixDetection, EnvFixDetector, TestRun

logger = logging.getLogger(__name__)

#: Category recorded for env-fix learnings in the repo-scoped store.
LEARNING_CATEGORY = "env_fix"

#: Marker embedded in the learning content carrying the transition
#: fingerprint; the dedup check scans persisted entries for it.
FINGERPRINT_MARKER = "[env-fix-fp:{fp}]"


def format_env_delta(detection: EnvFixDetection) -> str:
    """Human-readable one-line description of the env delta.

    Added variables are rendered ``KEY=value`` (e.g. ``PYTHONPATH=benchmark``),
    removed ones ``-KEY`` and changed ones ``KEY=old -> new``.
    """
    diff = detection.env_diff
    parts: list[str] = []
    for key in sorted(diff.added):
        parts.append(f"added {key}={diff.added[key]}")
    for key in sorted(diff.removed):
        parts.append(f"removed {key}={diff.removed[key]}")
    for key in sorted(diff.changed):
        old, new = diff.changed[key]
        parts.append(f"changed {key}: {old} -> {new}")
    return "; ".join(parts)


def fingerprint(repo_key: str, detection: EnvFixDetection) -> str:
    """Stable digest identifying one (repo, command, env-delta) transition.

    Two identical transitions — same scope, same command, same key-level env
    difference — always produce the same fingerprint, regardless of when or
    in which process they were observed.
    """
    payload = json.dumps(
        {
            "repo": repo_key,
            "command": detection.command,
            "env_diff": detection.env_diff.as_dict(),
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def learning_from_detection(
    detection: EnvFixDetection, *, fp: str
) -> dict[str, str]:
    """Build the store payload (category/title/content) for a detection.

    The content carries everything a later session needs to reuse the fix:
    the test command, the env delta that explains it and the before/after
    outcomes, plus the dedup fingerprint marker.
    """
    delta = format_env_delta(detection)
    title = f"Test command turned green after env change: {detection.command}"
    content = (
        f"Command `{detection.command}` went "
        f"{detection.before_status} -> {detection.after_status} "
        f"after an environment change.\n"
        f"Before: {detection.before_status}. "
        f"After: {detection.after_status}.\n"
        f"Env delta: {delta}.\n"
        f"Run the command with that environment applied.\n"
        f"{FINGERPRINT_MARKER.format(fp=fp)}"
    )
    return {"category": LEARNING_CATEGORY, "title": title, "content": content}


class EnvFixLearningRecorder:
    """Observe command executions and persist env-fix learnings for one repo.

    Feed executions through :meth:`observe` directly, or wrap the pipeline's
    executor with :meth:`instrument` so every command is observed
    automatically. Detected transitions are stored via the repo-scoped
    learnings store, deduplicated by fingerprint.
    """

    def __init__(
        self,
        db: Any,
        *,
        repo: str,
        repo_status: str = REPO_STATUS_DONE,
        session_id: str | None = None,
        run_id: str | None = None,
    ) -> None:
        self._db = db
        self._repo = repo
        self._repo_key = normalize_repo_key(repo)
        self._repo_status = repo_status
        self._session_id = session_id
        self._run_id = run_id
        self._detector = EnvFixDetector()
        self._seen: set[str] = set()

    @property
    def repo_key(self) -> str:
        return self._repo_key

    @property
    def detector(self) -> EnvFixDetector:
        return self._detector

    async def observe(
        self,
        command: str,
        env: Mapping[str, str] | None,
        exit_code: int,
    ) -> Optional[dict[str, Any]]:
        """Record one execution; persist and return a learning if one is due.

        Returns the stored row when a *new* env-fix learning was persisted,
        ``None`` when the execution produced no detection, the transition was
        a duplicate, or the store refused the write.
        """
        run = TestRun(command=command, env=dict(env or {}), exit_code=int(exit_code))
        detection = self._detector.record(run)
        if detection is None:
            return None
        fp = fingerprint(self._repo_key, detection)
        if fp in self._seen:
            logger.debug("skipping duplicate env-fix learning %s", fp)
            return None
        if await self._already_recorded(fp):
            self._seen.add(fp)
            logger.debug("env-fix learning %s already persisted", fp)
            return None
        row = await save_actioned_learning(
            self._db,
            repo=self._repo,
            learning=learning_from_detection(detection, fp=fp),
            repo_status=self._repo_status,
            session_id=self._session_id,
            run_id=self._run_id,
        )
        if row is not None:
            self._seen.add(fp)
        return row

    async def observe_result(
        self,
        command: str,
        env: Mapping[str, str] | None,
        result: Mapping[str, Any],
    ) -> Optional[dict[str, Any]]:
        """Observe a pipeline result dict (``exit_code`` or ``ok``)."""
        exit_code = result.get("exit_code")
        if exit_code is None:
            exit_code = 0 if result.get("ok") else 1
        return await self.observe(command, env, int(exit_code))

    def instrument(
        self,
        execute: Callable[..., Awaitable[dict[str, Any]]],
    ) -> Callable[..., Awaitable[dict[str, Any]]]:
        """Wrap a command executor so every run is observed automatically.

        The wrapped callable keeps the executor's call signature
        (``command`` first, optional ``env`` mapping) and returns its result
        unchanged; observation is a side effect.
        """

        async def wrapped(
            command: str,
            env: Mapping[str, str] | None = None,
            *args: Any,
            **kwargs: Any,
        ) -> dict[str, Any]:
            result = await execute(command, env, *args, **kwargs)
            try:
                await self.observe_result(command, env, result)
            except Exception:  # never break command execution over learning I/O
                logger.exception("env-fix learning observation failed")
            return result

        return wrapped

    async def _already_recorded(self, fp: str) -> bool:
        marker = FINGERPRINT_MARKER.format(fp=fp)
        entries = await list_actioned_learnings(self._db, repo=self._repo)
        return any(marker in str(entry.get("content", "")) for entry in entries)
