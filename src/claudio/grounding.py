"""Grounding pipeline over the remote-inspection stack, with graceful degradation.

Grounding is the first picture a planner builds of a workspace: the file
tree, the contents of a few key files (README, manifests, Makefile) and any
explicitly requested paths. When the local checkout is populated everything
is read from disk; when it is missing/empty the same picture is assembled
remotely through :class:`claudio.github_api_client.GitHubInspectionClient`,
using the same detection rule as :mod:`claudio.exploration`.

The pipeline **wires the backoff policy and the per-workflow call budget**
into that client: the retry policy comes from
:func:`claudio.github_api_client.default_retry_policy` (or an explicit
``retry=``), the budget from :func:`claudio.github_api_client.get_call_budget`
(or an explicit ``budget=``), so every grounding request honours the same
knobs (``CLAUDIO_GITHUB_MAX_ATTEMPTS`` / ``CLAUDIO_GITHUB_CALL_BUDGET``) as
the rest of the inspection layer.

Degradation contract
--------------------

Grounding runs mid-plan, so it must never explode in the planner's face.
When a step's backoff is exhausted (:class:`GitHubRateLimitError` after a
429/403 storm) or the call budget runs out
(:class:`GitHubCallBudgetExhaustedError`), the pipeline does **not** raise:
it stops, keeps everything collected so far and records a degradation
status on the result:

* ``degraded`` — ``True`` when a rate-limit/budget failure stopped the run;
* ``degradation`` — ``None`` when healthy, else a dict with ``reason``
  (:data:`DEGRADED_BY_RATE_LIMIT` / :data:`DEGRADED_BY_CALL_BUDGET`), the
  ``step`` that failed and the facts of the failure (status code, workflow
  id, budget limit/used);
* ``tree`` / ``files`` — whatever was collected before the stop (partial);
* ``steps_completed`` / ``steps_skipped`` — per-step audit trail.

A 404 on a key file is an ordinary absence, not a degradation: the step
completes with the file simply missing from ``files``.

Result shape::

    {"mode": "local" | "remote_fallback",
     "degraded": bool,
     "degradation": None | {"reason": ..., "step": ..., ...},
     "tree": None | [{"path": ..., "type": "file", "size": ...}, ...],
     "files": {"rel/path": "<text>", ...},
     "steps_completed": ["tree", "read:README.md", ...],
     "steps_skipped": ["read:Makefile", ...],
     "calls_used": int | None, "call_limit": int | None}
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

from . import workspace_state
from .github_api_client import (
    DEFAULT_BASE_URL,
    DEFAULT_RAW_BASE_URL,
    CallBudget,
    Get,
    GitHubCallBudgetExhaustedError,
    GitHubInspectionClient,
    GitHubNotFoundError,
    GitHubRateLimitError,
    RetryPolicy,
    default_retry_policy,
    get_call_budget,
)
from .repos import IGNORED_DIRECTORIES, PathLike, iter_local_files

__all__ = [
    "MODE_LOCAL",
    "MODE_REMOTE_FALLBACK",
    "DEGRADED_BY_RATE_LIMIT",
    "DEGRADED_BY_CALL_BUDGET",
    "DEFAULT_KEY_FILES",
    "DEGRADABLE_ERRORS",
    "build_inspection_client",
    "GroundingPipeline",
    "ground_remote",
    "ground_workspace",
]

MODE_LOCAL = "local"
MODE_REMOTE_FALLBACK = "remote_fallback"

#: Backoff exhausted on a rate-limited (403/429) response.
DEGRADED_BY_RATE_LIMIT = "rate_limit_backoff_exhausted"
#: The workflow's remote call budget ran out mid-grounding.
DEGRADED_BY_CALL_BUDGET = "call_budget_exhausted"

#: Errors that degrade grounding instead of propagating mid-plan.
DEGRADABLE_ERRORS = (GitHubRateLimitError, GitHubCallBudgetExhaustedError)

#: Files the pipeline grounds by default, when the tree says they exist.
DEFAULT_KEY_FILES = (
    "README.md", "README.rst", "README", "pyproject.toml",
    "package.json", "setup.py", "Makefile",
)

logger = logging.getLogger("claudio.grounding")


def _degradation_status(step: str, exc: Exception) -> Dict[str, Any]:
    """Classify a degradable error into a recorded degradation status."""
    if isinstance(exc, GitHubCallBudgetExhaustedError):
        return {
            "reason": DEGRADED_BY_CALL_BUDGET,
            "step": step,
            "workflow_id": exc.workflow_id,
            "limit": exc.limit,
            "used": exc.used,
            "detail": str(exc),
        }
    return {
        "reason": DEGRADED_BY_RATE_LIMIT,
        "step": step,
        "status_code": getattr(exc, "status_code", None),
        "path": getattr(exc, "path", None),
        "detail": str(exc),
    }


def _new_result(mode: str) -> Dict[str, Any]:
    return {
        "mode": mode,
        "degraded": False,
        "degradation": None,
        "tree": None,
        "files": {},
        "steps_completed": [],
        "steps_skipped": [],
        "calls_used": None,
        "call_limit": None,
    }


def build_inspection_client(owner: str, repo: str, ref: Optional[str] = None, *,
                            token: Optional[str] = None,
                            base_url: str = DEFAULT_BASE_URL,
                            raw_base_url: str = DEFAULT_RAW_BASE_URL,
                            get: Optional[Get] = None,
                            retry: Optional[RetryPolicy] = None,
                            budget: Optional[CallBudget] = None,
                            workflow_id: Optional[str] = None) -> GitHubInspectionClient:
    """Build the inspection client with backoff and call budget wired in.

    ``retry`` defaults to :func:`default_retry_policy` (env-honouring
    exponential backoff with jitter) and ``budget`` to the shared
    per-workflow budget from :func:`get_call_budget`, so grounding
    requests are retried and charged exactly like every other remote
    inspection call.
    """
    return GitHubInspectionClient(
        owner, repo, ref,
        token=token, base_url=base_url, raw_base_url=raw_base_url, get=get,
        retry=retry if retry is not None else default_retry_policy(),
        budget=budget if budget is not None else get_call_budget(workflow_id))


class GroundingPipeline:
    """Assembles the grounding picture from one inspection client.

    The client must already carry the retry policy and call budget (see
    :func:`build_inspection_client`); the pipeline only decides what to
    fetch and how failures degrade the result.
    """

    def __init__(self, client: GitHubInspectionClient, *,
                 key_files: Iterable[str] = DEFAULT_KEY_FILES) -> None:
        self.client = client
        self.key_files = tuple(key_files)

    def _plan(self, blobs: Optional[List[Dict[str, Any]]],
              paths: Iterable[str]) -> List[str]:
        """Key files present in the tree (or explicit ``paths`` when the
        tree is unknown), followed by any extra explicit paths."""
        plan: List[str] = []
        if blobs is None:
            plan.extend(paths)
        else:
            present = {entry.get("path", "") for entry in blobs}
            plan.extend(name for name in self.key_files if name in present)
        merged: List[str] = []
        for path in list(plan) + list(paths):
            if path not in merged:
                merged.append(path)
        return merged

    def run(self, paths: Iterable[str] = ()) -> Dict[str, Any]:
        """Ground the repository; never raises on rate-limit/budget failures."""
        result = _new_result(MODE_REMOTE_FALLBACK)
        budget = getattr(self.client, "call_budget", None)
        if budget is not None:
            result["call_limit"] = budget.limit

        # -- step 1: recursive tree -------------------------------------------
        blobs: Optional[List[Dict[str, Any]]] = None
        plan = self._plan(None, paths)
        try:
            tree = self.client.list_tree()
        except DEGRADABLE_ERRORS as exc:
            self._degrade(result, "tree", exc,
                          skipped=[f"read:{p}" for p in plan])
            return result
        blobs = [entry for entry in tree if entry.get("type") == "blob"]
        result["tree"] = [{"path": entry.get("path", ""), "type": "file",
                           "size": entry.get("size", 0)} for entry in blobs]
        result["steps_completed"].append("tree")

        # -- step 2: key-file reads --------------------------------------------
        plan = self._plan(blobs, paths)
        for index, path in enumerate(plan):
            step = f"read:{path}"
            try:
                result["files"][path] = self.client.get_raw_text(path)
            except GitHubNotFoundError:
                # Absent file is an ordinary grounding fact, not a degradation.
                result["steps_completed"].append(step)
                continue
            except DEGRADABLE_ERRORS as exc:
                self._degrade(result, step, exc,
                              skipped=[f"read:{p}" for p in plan[index + 1:]])
                return result
            result["steps_completed"].append(step)

        if budget is not None:
            result["calls_used"] = budget.used
        return result

    def _degrade(self, result: Dict[str, Any], step: str, exc: Exception, *,
                 skipped: List[str]) -> None:
        """Record the degradation, keep the partial picture, stop the run."""
        result["degraded"] = True
        result["degradation"] = _degradation_status(step, exc)
        result["steps_skipped"].extend(skipped)
        budget = getattr(self.client, "call_budget", None)
        if budget is not None:
            result["calls_used"] = budget.used
        logger.warning("grounding degraded at %s: %s", step,
                       result["degradation"]["reason"])


def ground_remote(owner: str, repo: str, ref: Optional[str] = None, *,
                  token: Optional[str] = None,
                  base_url: str = DEFAULT_BASE_URL,
                  raw_base_url: str = DEFAULT_RAW_BASE_URL,
                  get: Optional[Get] = None,
                  retry: Optional[RetryPolicy] = None,
                  budget: Optional[CallBudget] = None,
                  workflow_id: Optional[str] = None,
                  key_files: Iterable[str] = DEFAULT_KEY_FILES,
                  paths: Iterable[str] = ()) -> Dict[str, Any]:
    """Ground ``owner``/``repo`` remotely with backoff and budget wired in."""
    client = build_inspection_client(
        owner, repo, ref, token=token, base_url=base_url,
        raw_base_url=raw_base_url, get=get, retry=retry, budget=budget,
        workflow_id=workflow_id)
    return GroundingPipeline(client, key_files=key_files).run(paths=paths)


def _ground_local(root: PathLike, *,
                  key_files: Iterable[str],
                  paths: Iterable[str]) -> Dict[str, Any]:
    """Ground a populated checkout from disk (never degraded by HTTP limits)."""
    result = _new_result(MODE_LOCAL)
    base = Path(root)
    entries = []
    for candidate in iter_local_files(base):
        rel = candidate.relative_to(base).as_posix()
        try:
            size = candidate.stat().st_size
        except OSError:
            size = 0
        entries.append({"path": rel, "type": "file", "size": size})
    result["tree"] = entries
    result["steps_completed"].append("tree")
    present = {entry["path"] for entry in entries}
    plan: List[str] = [name for name in key_files if name in present]
    for path in list(plan) + list(paths):
        if path not in plan:
            plan.append(path)
    for path in plan:
        step = f"read:{path}"
        target = base / path
        if target.is_file():
            result["files"][path] = target.read_bytes().decode(
                "utf-8", errors="replace")
        result["steps_completed"].append(step)
    return result


def ground_workspace(root: PathLike, *,
                     remote_url: Optional[str] = None,
                     ref: Optional[str] = None,
                     token: Optional[str] = None,
                     base_url: str = DEFAULT_BASE_URL,
                     raw_base_url: str = DEFAULT_RAW_BASE_URL,
                     get: Optional[Get] = None,
                     retry: Optional[RetryPolicy] = None,
                     budget: Optional[CallBudget] = None,
                     workflow_id: Optional[str] = None,
                     key_files: Iterable[str] = DEFAULT_KEY_FILES,
                     paths: Iterable[str] = (),
                     ignored=IGNORED_DIRECTORIES) -> Dict[str, Any]:
    """Ground the workspace at ``root`` (detector decides local vs remote).

    Same selection rule as :func:`claudio.exploration.open_workspace`:
    a populated checkout is grounded from disk; a missing/empty one with a
    resolvable ``origin`` remote is grounded through the GitHub inspection
    client with backoff and call budget wired in.
    """
    status = workspace_state.detect(root, remote_url=remote_url)
    identity = status.repo
    if status.should_use_remote_fallback and identity is not None:
        return ground_remote(
            identity.owner, identity.name, ref or identity.ref,
            token=token, base_url=base_url, raw_base_url=raw_base_url,
            get=get, retry=retry, budget=budget, workflow_id=workflow_id,
            key_files=key_files, paths=paths)
    return _ground_local(root, key_files=key_files, paths=paths)
