"""Learning support: turn observed run behaviour into reusable knowledge.

Submodules:

- :mod:`learning.env_fix` — detect when a previously failing test command
  turns green after an environment change, and extract the env delta that
  explains the fix.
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

__all__ = [
    "EnvDiff",
    "EnvFixDetection",
    "EnvFixDetector",
    "STATUS_FAIL",
    "STATUS_PASS",
    "TestRun",
    "detect_env_fix",
    "detect_env_fixes",
    "diff_env",
]
