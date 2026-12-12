"""Qwen Code must be selectable at every TUI engine enumeration point.

The backend factory registration is covered by ``tests/engine/test_qwen_engine.py``;
this file covers the operator-facing places *outside* the factory where engines
are enumerated:

1. ``claudio_tui.config_schema.ENUM_CHOICES["engine.kind"]`` — the allowed-engine
   list the config TUI renders as a Select, and the ``build_fields`` choice
   field derived from it.
2. ``claudio_tui.docker_build.discover_engines`` — the buildable engine-image
   list, which derives from ``ENUM_CHOICES`` and the factory source and must
   offer ``qwen_code`` wherever it offers ``claude_code``.
3. The backend factory itself (``create_engine``) accepting both the canonical
   ``qwen_code`` id and the ``qwen`` short alias, so a value the TUI offers is
   actually constructible.

A config selecting qwen must validate through the schema's own allow-list and
round-trip through the save pipeline's value handling. The end-to-end
``AppConfig`` gate is asserted separately (see the xfail at the bottom): the
``EngineConfig._validate_kind`` allow-list lives in ``claudio_core.settings``,
outside this task's writable paths, and does not list ``qwen_code`` yet.
"""
from __future__ import annotations

import pytest

from claudio_core.settings import AppConfig
from claudio_tui import config_schema, docker_build

QWEN_ID = "qwen_code"
EXISTING_ENGINES = ["adk", "opencode", "claude_code"]


# ---------------------------------------------------------------------------
# 1. config schema: the allowed-engine enumeration
# ---------------------------------------------------------------------------

def test_engine_kind_choices_include_qwen_alongside_existing_engines():
    choices = config_schema.ENUM_CHOICES["engine.kind"]
    for engine in EXISTING_ENGINES:
        assert engine in choices, f"{engine!r} must stay selectable"
    assert QWEN_ID in choices, "qwen_code must be selectable wherever claude is"


def test_build_fields_engine_kind_offers_qwen():
    specs = {s.path: s for s in config_schema.build_fields()}
    spec = specs["engine.kind"]
    assert spec.kind == "choice"
    assert QWEN_ID in spec.choices
    for engine in EXISTING_ENGINES:
        assert engine in spec.choices


def test_build_fields_surfaces_current_qwen_selection():
    # A config that already selects qwen_code must render it as the current
    # value of a choice field (never dropped or turned into free text).
    config = {"engine": {"kind": QWEN_ID}}
    specs = {s.path: s for s in config_schema.build_fields(config)}
    spec = specs["engine.kind"]
    assert spec.kind == "choice"
    assert spec.value == QWEN_ID
    assert QWEN_ID in spec.choices


def test_config_selecting_qwen_validates_against_schema_allow_list():
    """The schema accepts a qwen selection and it round-trips into the dict
    that ``save_config`` would write."""
    base = AppConfig().model_dump()
    specs = config_schema.build_fields(base)
    values = {"engine.kind": QWEN_ID}
    # The chosen value is one of the field's allowed choices (the schema's
    # own allow-list contract).
    kind_spec = next(s for s in specs if s.path == "engine.kind")
    assert QWEN_ID in kind_spec.choices
    data = config_schema.collect_values(base, specs, values)
    assert config_schema.get_path(data, "engine.kind") == QWEN_ID


# ---------------------------------------------------------------------------
# 2. docker build: the buildable-engine enumeration
# ---------------------------------------------------------------------------

def test_discover_engines_offers_qwen_wherever_claude_code_is():
    ids = {e.engine_id for e in docker_build.discover_engines()}
    assert "claude_code" in ids  # baseline: the comparison engine exists
    assert QWEN_ID in ids, "qwen_code must be buildable wherever claude_code is"


def test_qwen_image_build_uses_engine_build_arg():
    engine = docker_build.get_engine(QWEN_ID)
    assert engine.build_args.get("ENGINE") == QWEN_ID
    cmd = docker_build.build_command(engine)
    assert f"ENGINE={QWEN_ID}" in cmd
    assert docker_build.image_tag(engine) == f"claudio/agent:{QWEN_ID}-latest"


# ---------------------------------------------------------------------------
# 3. factory: the value the TUI offers is actually constructible
# ---------------------------------------------------------------------------

def test_factory_constructs_qwen_engine_for_canonical_id_and_alias():
    from claudio_backend.engine.factory import create_engine
    from claudio_backend.engine.qwen_code import QwenCodeEngine

    for selector in (QWEN_ID, "qwen"):
        engine = create_engine(AppConfig(), db=None, kind=selector)
        assert isinstance(engine, QwenCodeEngine), selector


# ---------------------------------------------------------------------------
# Known gap (outside this task's writable paths): the settings validator.
# ---------------------------------------------------------------------------

@pytest.mark.xfail(
    strict=True,
    reason=(
        "claudio_core.settings.EngineConfig._validate_kind (claudio-core, "
        "outside this task's writable paths) does not allow 'qwen_code' yet, "
        "so save_config's AppConfig gate rejects a qwen selection. When that "
        "allow-list is updated, this xfail flips to a hard failure: delete "
        "this marker so the end-to-end assertion runs for real."
    ),
)
def test_appconfig_accepts_qwen_kind_end_to_end():
    cfg = AppConfig.model_validate({"engine": {"kind": QWEN_ID}})
    assert cfg.engine.kind == QWEN_ID
