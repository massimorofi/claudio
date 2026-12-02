"""Native MCP/skills materialization for the CLI engines."""
from __future__ import annotations

import asyncio
import json
import stat
from pathlib import Path

from claudio_core.engine import ModelSpec, RunRequest, ToolPolicy
from claudio_core.settings import AppConfig
from claudio_backend.engine.base import EngineContext
from claudio_backend.engine.claude_code import ClaudeCodeEngine
from claudio_backend.engine.opencode import OpenCodeEngine


def _write_fake_cli(tmp_path: Path, name: str) -> str:
    script = tmp_path / name
    script.write_text("#!/usr/bin/env python3\nprint('1.0.0')\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return str(script)


def _write_skill(root: Path, name: str) -> Path:
    directory = root / name
    directory.mkdir(parents=True)
    (directory / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Test skill {name}\n---\nBody\n",
        encoding="utf-8",
    )
    return directory


def _request(tmp_path: Path) -> RunRequest:
    return RunRequest(
        run_id="r1", session_id="s1", workspace=tmp_path, instructions="",
        user_input="hi", model=ModelSpec(model="m"), tools=ToolPolicy(),
    )


def _mcp_servers() -> list[dict]:
    return [
        {
            "id": "local-tools",
            "transport": "stdio",
            "command": ["npx", "-y", "test-server"],
        },
        {
            "id": "SkillMD.com",
            "transport": "streamable_http",
            "url": "https://api.example/mcp",
            "headers": {"Authorization": "Bearer test"},
        },
        {
            "id": "disabled-tools",
            "transport": "stdio",
            "command": ["disabled"],
            "enabled": False,
        },
    ]


def test_opencode_writes_mcp_and_skills_config(tmp_path):
    skills = tmp_path / "skills"
    _write_skill(skills, "demo")
    cfg = AppConfig.model_validate({
        "agent": {"skills_dir": str(skills)},
        "engine": {
            "kind": "opencode",
            "opencode": {"binary": _write_fake_cli(tmp_path, "opencode.py"),
                         "config_dir": str(tmp_path / "oc")},
        },
        "mcp": {"servers": _mcp_servers()},
    })
    eng = OpenCodeEngine(EngineContext(config=cfg, db=None))
    asyncio.run(eng.start())

    path = tmp_path / "oc" / ".config" / "opencode" / "opencode.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["mcp"]["local-tools"] == {
        "type": "local", "command": ["npx", "-y", "test-server"], "enabled": True,
    }
    assert data["mcp"]["SkillMD_com"] == {
        "type": "remote",
        "url": "https://api.example/mcp",
        "headers": {"Authorization": "Bearer test"},
        "enabled": True,
    }
    assert "disabled-tools" not in data["mcp"]
    assert data["skills"] == {"paths": [str(skills)]}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_opencode_omits_disabled_native_config(tmp_path):
    cfg = AppConfig.model_validate({
        "agent": {"skills_enabled": False},
        "engine": {
            "kind": "opencode",
            "opencode": {"binary": _write_fake_cli(tmp_path, "opencode.py"),
                         "config_dir": str(tmp_path / "oc")},
        },
    })
    eng = OpenCodeEngine(EngineContext(config=cfg, db=None))
    asyncio.run(eng.start())

    path = tmp_path / "oc" / ".config" / "opencode" / "opencode.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert "mcp" not in data
    assert "skills" not in data


def test_claude_writes_mcp_config_and_links_skills(tmp_path):
    skills = tmp_path / "skills"
    _write_skill(skills, "demo")
    cfg = AppConfig.model_validate({
        "agent": {"skills_dir": str(skills)},
        "engine": {
            "kind": "claude_code",
            "claude_code": {"binary": _write_fake_cli(tmp_path, "claude.py"),
                            "config_dir": str(tmp_path / "cc")},
        },
        "mcp": {"servers": _mcp_servers()},
    })
    eng = ClaudeCodeEngine(EngineContext(config=cfg, db=None))
    argv = eng._argv(_request(tmp_path))

    path = tmp_path / "cc" / "claudio-mcp.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["mcpServers"]["local-tools"] == {
        "type": "stdio", "command": "npx", "args": ["-y", "test-server"],
    }
    assert data["mcpServers"]["SkillMD_com"] == {
        "type": "http",
        "url": "https://api.example/mcp",
        "headers": {"Authorization": "Bearer test"},
    }
    assert "disabled-tools" not in data["mcpServers"]
    assert "--mcp-config" in argv
    assert argv[argv.index("--mcp-config") + 1] == str(path)
    assert "--strict-mcp-config" in argv

    link = tmp_path / "cc" / "skills" / "demo"
    assert link.is_symlink()
    assert link.resolve() == (skills / "demo").resolve()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_claude_omits_mcp_flag_without_servers_and_removes_links(tmp_path):
    skills = tmp_path / "skills"
    _write_skill(skills, "demo")
    cfg = AppConfig.model_validate({
        "agent": {"skills_dir": str(skills)},
        "engine": {
            "kind": "claude_code",
            "claude_code": {"binary": _write_fake_cli(tmp_path, "claude.py"),
                            "config_dir": str(tmp_path / "cc")},
        },
        "mcp": {"servers": _mcp_servers()},
    })
    eng = ClaudeCodeEngine(EngineContext(config=cfg, db=None))
    eng._argv(_request(tmp_path))
    link = tmp_path / "cc" / "skills" / "demo"
    assert link.is_symlink()

    disabled = AppConfig.model_validate({
        "agent": {"skills_enabled": False},
        "engine": {
            "kind": "claude_code",
            "claude_code": {"binary": cfg.engine.claude_code.binary,
                            "config_dir": str(tmp_path / "cc")},
        },
    })
    eng.reload_config(disabled)
    argv = eng._argv(_request(tmp_path))
    assert "--mcp-config" not in argv
    assert not (tmp_path / "cc" / "claudio-mcp.json").exists()
    assert not link.exists()


def test_claude_maps_sse_transport(tmp_path):
    cfg = AppConfig.model_validate({
        "agent": {"skills_enabled": False},
        "engine": {
            "kind": "claude_code",
            "claude_code": {"binary": _write_fake_cli(tmp_path, "claude.py"),
                            "config_dir": str(tmp_path / "cc")},
        },
        "mcp": {"servers": [
            {"id": "legacy", "transport": "sse", "url": "https://api.example/sse"},
        ]},
    })
    eng = ClaudeCodeEngine(EngineContext(config=cfg, db=None))
    eng._argv(_request(tmp_path))
    data = json.loads((tmp_path / "cc" / "claudio-mcp.json").read_text(encoding="utf-8"))
    assert data["mcpServers"]["legacy"]["type"] == "sse"
