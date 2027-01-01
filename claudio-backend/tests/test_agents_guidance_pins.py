"""Guard the seven pinned executor rules committed in AGENTS.md.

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
- "symlink" — resolve a symlinked target directory before writing, and track
  exactly one copy (the rule carries no issue number in its heading, so it is
  keyed by name instead)

Run:  pytest claudio-backend/tests/test_agents_guidance_pins.py -q
"""
from __future__ import annotations

from pathlib import Path

import pytest

GUIDANCE_NAME = "AGENTS.md"

# rule id -> key phrase that must appear verbatim in the guidance file
RULE_PINS = {
    "#322": "survey its actual API surface",
    "#284": "Keep command outputs small by default",
    "#278": "smallest edit that implements the fix",
    "#326": "set -o pipefail",
    "#321": "405 Method Not Allowed",
    "#320": "the install still succeeds",
    # the symlink rule carries no issue number, so it is keyed by name
    "symlink": "Resolve the symlink first, write at the resolved physical",
}

# rule id -> the rule's heading line; pinning it too means deleting a whole
# rule section also fails its pin. Six of the headings carry an issue
# reference; the symlink rule does not.
RULE_HEADINGS = {
    "#322": "### Survey the API surface and dependent tests before fixing shared behavior (issue #322)",
    "#284": "### Default to compact command output (issue #284)",
    "#278": "### Prefer minimal diffs: surgical edits over full rewrites (issue #278)",
    "#326": "### Use pipefail in piped verification commands (issue #326)",
    "#321": "### A HEAD failure is not proof an endpoint is down (issue #321)",
    "#320": "### Verify the install chain instead of aborting on EBADENGINE (issue #320)",
    "symlink": "### Resolve a symlinked target directory before writing, and track exactly one copy",
}

# The symlink rule is the newest lesson and its two operative halves must both
# survive: (a) resolve the link and write at the resolved physical path, and
# (b) verify with `git status --porcelain` that exactly one copy is tracked.
# Keyed separately so a regression in either half names itself in the failure.
SYMLINK_RULE_PINS = {
    "resolved physical-path write": "write at the resolved physical path",
    "single tracked copy check": "git status --porcelain",
    "exactly one copy tracked": "exactly one copy of the file",
}



def _ancestor_dirs() -> list[Path]:
    """Ancestor dirs of the test file, via both the invocation and real paths.

    ``AGENTS.md`` lives at the workspace root; the unresolved and resolved
    paths are both considered so the lookup works however pytest is
    invoked (including through the repository's ``tests`` symlink).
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


@pytest.mark.parametrize("part", sorted(SYMLINK_RULE_PINS))
def test_symlink_rule_pinned(part):
    """The symlink rule must keep both halves: resolved-path write + one copy."""
    content = _locate_guidance_file().read_text(encoding="utf-8")
    phrase = SYMLINK_RULE_PINS[part]
    assert phrase in content, (
        "the symlinked-target-directory guidance rule is no longer pinned: "
        f"{part} phrase {phrase!r} missing from AGENTS.md"
    )


def test_symlink_rule_is_a_heading_level_executor_lesson():
    """The symlink rule sits under `## Executor guidance` like the other six."""
    content = _locate_guidance_file().read_text(encoding="utf-8")
    lines = content.splitlines()
    heading = RULE_HEADINGS["symlink"]
    assert heading in lines, f"{heading!r} is not a standalone heading line"
    idx = lines.index(heading)
    sections = [
        (i, line)
        for i, line in enumerate(lines)
        if line.startswith("## ") or line.startswith("### ")
    ]
    parent = [line for i, line in sections if i < idx and line.startswith("## ")]
    assert parent and parent[-1] == "## Executor guidance", (
        "the symlink rule must live under '## Executor guidance', "
        f"found it under {parent[-1] if parent else None!r}"
    )
