"""The one shared committer-resolution helper for every commit Claudio creates.

Claudio creates commits from more than one place: the success-path commit
discipline (:mod:`claudio.commit_discipline`) and the failure-path wip snapshot
(:mod:`claudio.wip_snapshot`). Each used to assemble its own ``git -c
user.name=... commit`` argument list from a hard-coded identity tuple, so the
identity drifted per call site and a container without git config could produce
an unattributed commit.

This module is the single place that decides *who* a commit is attributed to:

* :func:`resolve_committer` returns an explicitly supplied committer when a
  caller passes one, otherwise the configured ``settings.git_committer`` value
  (``CLAUDIO_GIT_COMMITTER``, itself defaulting to ``massimorofi``).
* :func:`committer_git_args` and :func:`committer_env` turn that name into the
  ``user.name`` / ``user.email`` command-line overrides and the equivalent
  ``GIT_COMMITTER_NAME`` / ``GIT_COMMITTER_EMAIL`` environment.
* every commit-invoking call site (:mod:`claudio.commit_discipline` and
  :mod:`claudio.wip_snapshot`) obtains its identity from these functions rather
  than assembling its own ``-c user.name=...`` list, so no backend commits with
  an ambient or hard-coded identity.

Non-commit git operations (``status``, ``diff``, ``log``) deliberately do not
live here: they carry no commit identity and stay where they already are.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Mapping

#: Fallback committer when ``CLAUDIO_GIT_COMMITTER`` is unset. Mirrors
#: ``claudio.settings.DEFAULT_GIT_COMMITTER``; kept as a local literal so this
#: module stays importable even when the settings loader is not on the path.
DEFAULT_COMMITTER: str = "massimorofi"

#: The flat environment variable the configured committer is read from.
COMMITTER_ENV_VAR: str = "CLAUDIO_GIT_COMMITTER"

#: Domain used to synthesise an address when only a name is configured.
NO_REPLY_DOMAIN: str = "users.noreply.github.com"


@dataclass(frozen=True)
class CommitterIdentity:
    """A resolved ``name`` + ``email`` pair for one commit."""

    name: str
    email: str

    @classmethod
    def parse(cls, value: str | None) -> "CommitterIdentity":
        """Accept ``Name``, ``name@example.com`` or ``Name <email>``.

        Blank/None input falls back to :data:`DEFAULT_COMMITTER` — never to the
        container's ambient git identity.
        """
        raw = (value or "").strip() or DEFAULT_COMMITTER
        if raw.endswith(">") and "<" in raw:
            head, _, tail = raw.partition("<")
            email = tail[:-1].strip()
            name = head.strip() or email
            return cls(name, email or f"{name}@{NO_REPLY_DOMAIN}")
        if "@" in raw:
            return cls(raw, raw)
        return cls(raw, f"{raw}@{NO_REPLY_DOMAIN}")


def _committer_from_settings(env: Mapping[str, str] | None = None) -> str:
    """``settings.git_committer`` from the project settings loader ("" if absent).

    The loader owns the layering (built-in default < ``.env`` < process env), so
    it is asked first. Import and read failures degrade to ``""`` rather than
    failing a commit: a config problem must not strand an executor's work.
    """
    try:
        from ..settings import load_settings
    except Exception:  # pragma: no cover - settings module always importable here
        return ""
    try:
        settings = load_settings() if env is None else load_settings(env=dict(env))
        return (getattr(settings, "git_committer", "") or "").strip()
    except Exception:  # pragma: no cover - defensive: never break a commit
        return ""


def configured_committer(env: Mapping[str, str] | None = None) -> str:
    """The committer named by configuration — never an ambient git identity.

    ``settings.git_committer`` wins; the raw ``CLAUDIO_GIT_COMMITTER`` variable
    is the fallback for a process whose settings loader is unavailable, and the
    built-in :data:`DEFAULT_COMMITTER` is the last resort.
    """
    environ = os.environ if env is None else env
    from_settings = _committer_from_settings(environ)
    if from_settings:
        return from_settings
    return (environ.get(COMMITTER_ENV_VAR) or "").strip() or DEFAULT_COMMITTER


def resolve_committer(committer: str | None = None, *,
                      env: Mapping[str, str] | None = None,
                      settings: object | None = None) -> str:
    """The committer for one commit: *committer* when supplied, else config.

    This is the single decision point every commit backend calls.

    * ``committer`` — the optional, explicit per-commit override. A non-blank
      value takes precedence over everything else.
    * ``settings`` — a loaded settings object (``claudio.settings.Settings``);
      its ``git_committer`` is the configured default when no override is given.
    * ``env`` — the mapping the configured value is read from (defaults to the
      process environment) when no ``settings`` object is supplied.

    With neither an override nor configuration the built-in default
    ``massimorofi`` is used, so a commit is never attributed to whatever identity
    happens to be configured in the container.
    """
    explicit = (committer or "").strip()
    if explicit:
        return explicit
    if settings is not None:
        configured = getattr(settings, "committer_for", None)
        if callable(configured):
            return (configured(None) or "").strip() or DEFAULT_COMMITTER
        return (getattr(settings, "git_committer", "") or "").strip() or DEFAULT_COMMITTER
    return configured_committer(env)


def committer_identity(committer: str | None = None, *,
                       env: Mapping[str, str] | None = None,
                       settings: object | None = None) -> CommitterIdentity:
    """The resolved committer as a ``name`` / ``email`` pair."""
    return CommitterIdentity.parse(
        resolve_committer(committer, env=env, settings=settings)
    )


def committer_git_args(committer: str | None = None, *,
                       env: Mapping[str, str] | None = None,
                       settings: object | None = None) -> list[str]:
    """``git -c`` overrides that pin the commit identity on the invocation.

    Passed *before* ``commit`` so the command never depends on the container's
    ``user.name`` / ``user.email``. Signing stays off: an un-interactive runtime
    cannot answer a gpg prompt.
    """
    identity = committer_identity(committer, env=env, settings=settings)
    return [
        "-c", f"user.name={identity.name}",
        "-c", f"user.email={identity.email}",
        "-c", "commit.gpgsign=false",
    ]


def committer_env(committer: str | None = None, *,
                  base: Mapping[str, str] | None = None,
                  env: Mapping[str, str] | None = None,
                  settings: object | None = None) -> dict[str, str]:
    """Environment carrying the resolved ``GIT_COMMITTER_*`` (and author) values.

    ``GIT_COMMITTER_NAME`` / ``GIT_COMMITTER_EMAIL`` are what git uses for the
    *committer* field; the matching ``GIT_AUTHOR_*`` pair keeps author and
    committer identical for a runtime-made commit. Values already present in
    *base* are overwritten, so an ambient ``GIT_COMMITTER_NAME`` in the process
    environment cannot re-attribute the commit.
    """
    identity = committer_identity(committer, env=env, settings=settings)
    environ = dict(os.environ if base is None else base)
    environ["GIT_COMMITTER_NAME"] = identity.name
    environ["GIT_COMMITTER_EMAIL"] = identity.email
    environ["GIT_AUTHOR_NAME"] = identity.name
    environ["GIT_AUTHOR_EMAIL"] = identity.email
    return environ
