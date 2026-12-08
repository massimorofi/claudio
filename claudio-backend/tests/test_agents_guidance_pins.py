"""Guard the six pinned executor rules committed in AGENTS.md.

Mirrors how the durable-fix guidance rule is pinned in
``tests/test_durable_pytest_path_guidance.py``: locate the in-repo guidance
file and assert each rule's heading and key phrase survive, so a rule cannot
silently regress. Each pin is identified by the source issue that produced the
lesson:

- issue #322 — survey the API surface and dependent tests before fixing
  shared behavior
- issue #284 — default to compact command output
- issue #278 — prefer minimal diffs: surgical edits over full rewrites
- issue #326 — use pipefail in piped verification commands
- issue #321 — a HEAD failure is not proof an endpoint is down
- issue #320 — verify the install chain instead of aborting on EBADENGINE

Run:  pytest tests/test_agents_guidance_pins.py -q
"""
from __future__ import annotations

from pathlib import Path

import pytest

GUIDANCE_NAME = "AGENTS.md"

# issue number -> key phrase that must appear verbatim in the guidance file
RULE_PINS = {
    "#322": "survey its actual API surface",
    "#284": "Keep command outputs small by default",
    "#278": "smallest edit that implements the fix",
    "#326": "set -o pipefail",
    "#321": "405 Method Not Allowed",
    "#320": "the install still succeeds",
}

# issue number -> the rule's heading line, which carries the issue reference;
# pinning it too means deleting a whole rule section also fails its pin
RULE_HEADINGS = {
    "#322": "### Survey the API surface and dependent tests before fixing shared behavior (issue #322)",
    "#284": "### Default to compact command output (issue #284)",
    "#278": "### Prefer minimal diffs: surgical edits over full rewrites (issue #278)",
    "#326": "### Use pipefail in piped verification commands (issue #326)",
    "#321": "### A HEAD failure is not proof an endpoint is down (issue #321)",
    "#320": "### Verify the install chain instead of aborting on EBADENGINE (issue #320)",
}


def _ancestor_dirs() -> list[Path]:
    """Ancestor dirs of the test file, via both the symlinked and real paths.

    ``tests`` is a symlink into ``claudio-backend/tests`` while ``AGENTS.md``
    lives at the workspace root, so the unresolved path must also be
    considered.
    """
    dirs: list[Path] = []
    for base in (Path(__file__).parent, Path(__file__).resolve().parent):
        for ancestor in (base, *base.parents):
            if ancestor not in dirs:
                dirs.append(ancestor)
    return dirs


def _locate_guidance_file() -> Path:
    for ancestor in _ancestor_dirs():
        expected = ancestor / GUIDANCE_NAME
        if expected.is_file():
            return expected
    raise AssertionError(f"no {GUIDANCE_NAME} found in any ancestor directory")


def test_guidance_file_exists():
    assert _locate_guidance_file().is_file()


@pytest.mark.parametrize("issue", sorted(RULE_PINS))
def test_rule_key_phrase_pinned(issue):
    """Each rule's pin fails individually if its key phrase is removed."""
    content = _locate_guidance_file().read_text(encoding="utf-8")
    key_phrase = RULE_PINS[issue]
    assert key_phrase in content, (
        f"guidance rule from issue {issue} is no longer pinned: "
        f"key phrase {key_phrase!r} missing from AGENTS.md"
    )


@pytest.mark.parametrize("issue", sorted(RULE_HEADINGS))
def test_rule_heading_pinned(issue):
    """Each rule's heading (carrying its issue reference) must survive too."""
    content = _locate_guidance_file().read_text(encoding="utf-8")
    heading = RULE_HEADINGS[issue]
    assert heading in content, (
        f"guidance rule from issue {issue} is no longer pinned: "
        f"heading {heading!r} missing from AGENTS.md"
    )
