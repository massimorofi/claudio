"""Settings loader for the ``src/claudio`` runtime package.

Small, dependency-free configuration surface for the runtime modules that live
beside this file (:mod:`claudio.commit_discipline`, :mod:`claudio.wip_snapshot`,
...). It follows the repository's existing loader convention -- a typed model
plus a ``load_*`` entry point that layers the environment over the built-in
defaults -- and keeps the layering explicit:

    built-in defaults  <  .env (committed template: ``.env.example``)  <  process env

The process environment always wins over ``.env`` so a deployment that exports
a value (Docker Compose, CI, a shell) is never silently reverted by a stale
local ``.env`` file.

The full documented precedence for the committer identity -- explicit per-commit
committer argument > ``CLAUDIO_GIT_COMMITTER`` > built-in default
``'massimorofi'`` -- is implemented here by :func:`resolve_git_committer` and
:meth:`Settings.committer_for`: the call site that runs git passes its own
per-commit committer argument in, and this module applies the layering. It only
*reads* configuration and never runs git itself, so nothing here changes
git-executing behaviour.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path
from typing import Mapping

__all__ = [
    "DOTENV_FILENAME",
    "GIT_COMMITTER_ENV_VAR",
    "DEFAULT_GIT_COMMITTER",
    "REPO_ROOT",
    "Settings",
    "dotenv_values",
    "load_settings",
    "get_settings",
    "resolve_git_committer",
]

#: Committed template and local override share this filename convention.
DOTENV_FILENAME = ".env"

#: The environment variable this loader reads for the committer identity.
GIT_COMMITTER_ENV_VAR = "CLAUDIO_GIT_COMMITTER"

#: Last resort when neither the process environment nor ``.env`` carries the key.
DEFAULT_GIT_COMMITTER = "massimorofi"

#: ``src/claudio/settings.py`` -> ``src`` -> repository root.
REPO_ROOT = Path(__file__).resolve().parents[2]


def _strip_quotes(value: str) -> str:
    """Drop one layer of matching single/double quotes from a ``.env`` value."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
        return value[1:-1]
    return value


def _clean(value: object) -> str:
    """Return ``value`` stripped of surrounding whitespace, or ``""`` if unusable.

    A single place that decides what "unset" means (missing, non-string, blank or
    whitespace-only) so every precedence tier treats it identically.
    """
    return value.strip() if isinstance(value, str) else ""


def dotenv_values(path: Path | None = None) -> dict[str, str]:
    """Parse a ``KEY=VALUE`` dotenv file into a dict.

    Missing files yield ``{}`` -- an absent ``.env`` is the normal state of a
    fresh checkout, not an error. Blank lines, ``#`` comments and lines without
    ``=`` are skipped, ``export`` prefixes are tolerated, and surrounding
    whitespace/quotes are removed so a value written for bash sourcing reads
    back identically here.
    """
    dotenv_path = Path(path) if path is not None else REPO_ROOT / DOTENV_FILENAME
    if not dotenv_path.is_file():
        return {}

    values: dict[str, str] = {}
    for raw_line in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :].lstrip()
        key, _, value = line.partition("=")
        key = key.strip()
        if not key:
            continue
        values[key] = _strip_quotes(value.strip())
    return values

@dataclass(frozen=True)
class Settings:
    """Typed view of the runtime's environment properties."""

    # Committer identity used when the agent commits on the user's behalf.
    #
    # Precedence (highest first):
    #   explicit per-commit committer argument > CLAUDIO_GIT_COMMITTER > built-in default 'massimorofi'
    #
    # All three tiers are implemented here: this attribute resolves the
    # CLAUDIO_GIT_COMMITTER tier (process env over ``.env``, else the built-in
    # default), and :meth:`committer_for` applies the explicit per-commit
    # committer argument on top of it. The call site that runs git passes its own
    # identity in as an argument, so this module stays a pure config reader.
    git_committer: str = DEFAULT_GIT_COMMITTER

    def committer_for(self, explicit_committer: str | None = None) -> str:
        """Committer identity for a single commit, honouring the precedence above.

        ``explicit_committer`` is the per-commit committer argument a caller
        supplies (e.g. "commit this snapshot as ``claudio-wip``"). A non-blank
        argument wins; otherwise the resolved ``CLAUDIO_GIT_COMMITTER`` value is
        returned, which is itself the ``.env``/process-env value or the built-in
        default ``'massimorofi'``.
        """
        return _clean(explicit_committer) or self.git_committer


def load_settings(
    env: Mapping[str, str] | None = None,
    dotenv_path: Path | None = None,
) -> Settings:
    """Build :class:`Settings` from ``.env`` plus the process environment.

    ``env`` replaces the process environment (tests pass a dict); ``dotenv_path``
    replaces the ``.env`` file that is read. Empty or whitespace-only values are
    treated as unset so an uncommented template line never shadows a real value.
    """
    source = os.environ if env is None else env
    layers: dict[str, str] = {}
    layers.update(dotenv_values(dotenv_path))
    layers.update({k: v for k, v in source.items()})

    raw = layers.get(GIT_COMMITTER_ENV_VAR)
    committer = _clean(raw)
    settings = Settings(git_committer=committer or DEFAULT_GIT_COMMITTER)

    # Guard against a stray non-string reaching the dataclass: fall back to the
    # default rather than propagating an untyped value.
    if not isinstance(settings.git_committer, str):  # pragma: no cover - defensive
        settings = replace(settings, git_committer=DEFAULT_GIT_COMMITTER)
    return settings


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Process-wide settings, read once from ``.env`` + the real environment."""
    return load_settings()


def resolve_git_committer(
    explicit_committer: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
    dotenv_path: Path | None = None,
    settings: Settings | None = None,
) -> str:
    """Resolve the committer identity for one commit.

    Implements the documented precedence end to end:

        explicit per-commit committer argument > CLAUDIO_GIT_COMMITTER > built-in default 'massimorofi'

    ``explicit_committer`` is the per-commit committer argument the caller
    supplies; a non-blank value wins outright. Otherwise ``CLAUDIO_GIT_COMMITTER``
    is read from ``.env`` plus the process environment (pass ``settings`` to reuse
    an already-loaded :class:`Settings`, e.g. :func:`get_settings`). With the
    variable absent everywhere the built-in default ``'massimorofi'`` is used.

    This is a pure lookup: it never runs git, it only decides which identity a
    call site would pass to its own commit command.
    """
    target = (
        settings
        if settings is not None
        else load_settings(env=env, dotenv_path=dotenv_path)
    )
    return target.committer_for(explicit_committer)


def _self_check() -> int:
    """Standalone, pytest-free guard for the git-committer contract.

    Run with ``PYTHONPATH=src python -m claudio.settings``. It needs no test
    runner, no network and no git: it only asserts the documented precedence --
    explicit per-commit committer argument > CLAUDIO_GIT_COMMITTER > built-in
    default 'massimorofi' -- against this module and the committed template.
    """
    import tempfile

    template = REPO_ROOT / ".env.example"
    lines = template.read_text(encoding="utf-8").splitlines() if template.is_file() else []
    assert lines.count("CLAUDIO_GIT_COMMITTER=massimorofi") == 1, (
        f"{template} must contain exactly one CLAUDIO_GIT_COMMITTER=massimorofi line"
    )

    source = Path(__file__).read_text(encoding="utf-8")
    assert "explicit per-commit committer argument > CLAUDIO_GIT_COMMITTER" in source, (
        "the precedence rule must be stated in a comment in this module"
    )

    with tempfile.TemporaryDirectory() as tmp:
        missing = Path(tmp) / "absent.env"
        assert load_settings(env={}, dotenv_path=missing).git_committer == "massimorofi"

        dotenv = Path(tmp) / DOTENV_FILENAME
        dotenv.write_text(
            f"# comment\nexport {GIT_COMMITTER_ENV_VAR}='dotenv-user'\n\n", encoding="utf-8"
        )
        assert dotenv_values(dotenv)[GIT_COMMITTER_ENV_VAR] == "dotenv-user"
        assert load_settings(env={}, dotenv_path=dotenv).git_committer == "dotenv-user"
        assert (
            load_settings(env={GIT_COMMITTER_ENV_VAR: "process"}, dotenv_path=dotenv)
            .git_committer
            == "process"
        )

        blank = Path(tmp) / "blank.env"
        blank.write_text(f"{GIT_COMMITTER_ENV_VAR}=   \n", encoding="utf-8")
        assert load_settings(env={}, dotenv_path=blank).git_committer == "massimorofi"

        assert resolve_git_committer("explicit", env={}, dotenv_path=dotenv) == "explicit"
        assert resolve_git_committer("   ", env={}, dotenv_path=dotenv) == "dotenv-user"
        assert resolve_git_committer(env={}, dotenv_path=missing) == "massimorofi"

    return len(lines)


if __name__ == "__main__":
    _n = _self_check()
    print(f"settings self-check OK ({_n} lines in .env.example)")
