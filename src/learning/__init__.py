"""Learning support: turn observed run behaviour into reusable knowledge.

Submodules:

- :mod:`learning.env_fix` — detect when a previously failing test command
  turns green after an environment change, and extract the env delta that
  explains the fix.
- :mod:`learning.env_fix_learning` — wire that detection into the command
  execution pipeline: each env-driven fail→green transition is persisted as
  a deduplicated repo-scoped learning through the learnings store.
"""
from __future__ import annotations

from .env_fix import (
    EnvDiff,
    EnvFixDetection,
    EnvFixDetector,
    STATUS_FAIL,
    STATUS_PASS,
    TestRun,
    detect_env_fix,
    detect_env_fixes,
    diff_env,
)
from .env_fix_learning import (
    FINGERPRINT_MARKER,
    LEARNING_CATEGORY,
    EnvFixLearningRecorder,
    fingerprint,
    format_env_delta,
    learning_from_detection,
)

__all__ = [
    "EnvDiff",
    "EnvFixDetection",
    "EnvFixDetector",
    "EnvFixLearningRecorder",
    "FINGERPRINT_MARKER",
    "LEARNING_CATEGORY",
    "STATUS_FAIL",
    "STATUS_PASS",
    "TestRun",
    "detect_env_fix",
    "detect_env_fixes",
    "diff_env",
    "fingerprint",
    "format_env_delta",
    "learning_from_detection",
]
