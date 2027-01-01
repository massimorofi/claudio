"""Version-control helpers shared by every commit Claudio creates.

The package exists so the *identity* decision (who a commit belongs to) lives in
exactly one place — :mod:`claudio.vcs.committer` — instead of being re-derived
per backend. Non-commit git operations (``status``, ``diff``, ``log``,
``rev-parse``) carry no identity and are deliberately not routed through here.
"""
from __future__ import annotations

from .committer import (
    COMMITTER_ENV_VAR,
    DEFAULT_COMMITTER,
    CommitterIdentity,
    committer_env,
    committer_git_args,
    committer_identity,
    configured_committer,
    resolve_committer,
)

__all__ = [
    "COMMITTER_ENV_VAR",
    "DEFAULT_COMMITTER",
    "CommitterIdentity",
    "committer_env",
    "committer_git_args",
    "committer_identity",
    "configured_committer",
    "resolve_committer",
]
