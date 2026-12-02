"""Materialize Claudio MCP servers and skills for CLI engines.

The ADK engine consumes :class:`~claudio_core.settings.MCPServerEntry` objects
and the configured skills directory directly. The OpenCode and Claude Code
adapters run separate CLIs, so their private config directories must be
populated with native equivalents before a run.

Nothing here writes into a user workspace. MCP files may contain bearer tokens,
so they are written with owner-only permissions.
"""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from claudio_core.settings import AppConfig, MCPServerEntry
from claudio_core.skill_loader import scan_skills

from ..paths import resolve_skills_dir

logger = logging.getLogger("claudio.engine.native_config")

_HTTP_TRANSPORTS = {"sse", "streamable_http", "streamable-http", "streamablehttp", "http"}
_SKILL_MANIFEST = ".claudio-managed.json"
_SAFE_SERVER_NAME = re.compile(r"[^A-Za-z0-9_-]+")


def _safe_server_name(raw: str) -> str:
    cleaned = _SAFE_SERVER_NAME.sub("_", raw or "").strip("_")
    if not cleaned:
        cleaned = "mcp"
    if not cleaned[0].isalnum():
        cleaned = f"mcp_{cleaned}"
    return cleaned


def _named_entries(config: AppConfig) -> list[tuple[str, MCPServerEntry]]:
    used: set[str] = set()
    named: list[tuple[str, MCPServerEntry]] = []
    for entry in config.mcp.servers:
        if not entry.enabled:
            continue
        base = _safe_server_name(entry.id)
        name = base
        suffix = 2
        while name in used:
            name = f"{base}_{suffix}"
            suffix += 1
        used.add(name)
        named.append((name, entry))
    return named


def opencode_mcp_config(config: AppConfig) -> dict[str, dict[str, Any]]:
    """Return the V1 OpenCode ``mcp`` mapping for enabled servers."""
    servers: dict[str, dict[str, Any]] = {}
    for name, entry in _named_entries(config):
        transport = (entry.transport or "stdio").strip().lower()
        if transport == "stdio":
            if not entry.command:
                logger.warning("MCP server %s: stdio transport needs a command", entry.id)
                continue
            servers[name] = {
                "type": "local",
                "command": list(entry.command),
                "enabled": True,
            }
            continue
        if transport in _HTTP_TRANSPORTS:
            if not entry.url:
                logger.warning("MCP server %s: %s transport needs a url", entry.id, transport)
                continue
            server: dict[str, Any] = {
                "type": "remote",
                "url": entry.url,
                "enabled": True,
            }
            if entry.headers:
                server["headers"] = dict(entry.headers)
            if transport == "sse":
                logger.warning(
                    "MCP server %s uses SSE; OpenCode remote MCP expects Streamable HTTP",
                    entry.id,
                )
            servers[name] = server
            continue
        logger.warning("MCP server %s: unknown transport %r", entry.id, entry.transport)
    return servers


def claude_mcp_config(config: AppConfig) -> dict[str, dict[str, Any]]:
    """Return Claude Code's ``mcpServers`` mapping for enabled servers."""
    servers: dict[str, dict[str, Any]] = {}
    for name, entry in _named_entries(config):
        transport = (entry.transport or "stdio").strip().lower()
        if transport == "stdio":
            if not entry.command:
                logger.warning("MCP server %s: stdio transport needs a command", entry.id)
                continue
            servers[name] = {
                "type": "stdio",
                "command": entry.command[0],
                "args": list(entry.command[1:]),
            }
            continue
        if transport in _HTTP_TRANSPORTS:
            if not entry.url:
                logger.warning("MCP server %s: %s transport needs a url", entry.id, transport)
                continue
            server: dict[str, Any] = {
                "type": "sse" if transport == "sse" else "http",
                "url": entry.url,
            }
            if entry.headers:
                server["headers"] = dict(entry.headers)
            servers[name] = server
            continue
        logger.warning("MCP server %s: unknown transport %r", entry.id, entry.transport)
    return servers


def write_private_json(path: Path, payload: dict[str, Any]) -> bool:
    """Write owner-only JSON config; never raise into an engine run."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        os.chmod(path, 0o600)
        return True
    except OSError as exc:
        logger.warning("failed to write native config %s: %s", path, exc)
        return False


def _link_matches(link: Path, source: Path) -> bool:
    try:
        return link.is_symlink() and link.resolve(strict=False) == source.resolve(strict=False)
    except OSError:
        return False


def sync_skill_links(config: AppConfig, target_dir: Path) -> list[str]:
    """Expose Claudio's valid skills under a CLI's discovery directory.

    Claude Code only reads skills from ``$CLAUDE_CONFIG_DIR/skills`` (or a
    project tree), so each valid skill is symlinked there. The manifest keeps
    stale Claudio-managed links removable without clobbering unrelated entries.
    """
    try:
        target_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("failed to create skills dir %s: %s", target_dir, exc)
        return []

    desired: dict[str, Path] = {}
    if config.agent.skills_enabled:
        source_dir = resolve_skills_dir(config)
        try:
            scan = scan_skills(source_dir)
        except (OSError, ValueError) as exc:
            logger.warning("skill scan failed: %s", exc)
        else:
            try:
                if target_dir.resolve(strict=False) == source_dir.resolve(strict=False):
                    return list(scan.skills)
            except OSError:
                pass
            desired = {name: skill.directory for name, skill in scan.skills.items()}

    manifest_path = target_dir / _SKILL_MANIFEST
    try:
        previous = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        previous = {}
    old_names = previous.get("skills") if isinstance(previous, dict) else []
    for name in old_names if isinstance(old_names, list) else []:
        if not isinstance(name, str) or not name or "/" in name or name in (".", ".."):
            continue
        link = target_dir / name
        if name in desired and _link_matches(link, desired[name]):
            continue
        if link.is_symlink():
            try:
                link.unlink()
            except OSError as exc:
                logger.warning("failed to remove stale skill link %s: %s", link, exc)

    linked: list[str] = []
    for name, source in desired.items():
        link = target_dir / name
        if _link_matches(link, source):
            linked.append(name)
            continue
        if link.is_symlink():
            try:
                link.unlink()
            except OSError as exc:
                logger.warning("failed to replace skill link %s: %s", link, exc)
                continue
        elif link.exists():
            logger.warning("skill target already exists, leaving it alone: %s", link)
            continue
        try:
            os.symlink(source, link, target_is_directory=True)
        except OSError as exc:
            logger.warning("failed to link skill %s: %s", source, exc)
            continue
        linked.append(name)

    try:
        manifest_path.write_text(
            json.dumps({"skills": linked}, indent=2) + "\n", encoding="utf-8"
        )
    except OSError as exc:
        logger.warning("failed to write skill manifest %s: %s", manifest_path, exc)
    return linked


__all__ = [
    "claude_mcp_config",
    "opencode_mcp_config",
    "sync_skill_links",
    "write_private_json",
]
