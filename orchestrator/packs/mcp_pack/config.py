"""MCP server config loader reading MCP_SERVERS_CONFIG or <app_data_dir>/mcp_servers.json."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from orchestrator.supervisor.env_caps import get_app_data_dir

_VALID_TRANSPORTS: frozenset[str] = frozenset({"stdio", "http"})
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,48}$")


@dataclass(slots=True)
class MCPServerConfig:
    name: str
    transport: Literal["stdio", "http"]
    command: str = ""
    args: list[str] = field(default_factory=list)
    url: str = ""
    enabled: bool = True
    risk_tier: int = 2
    env_allowlist: list[str] = field(default_factory=list)

    def to_public_dict(self) -> dict[str, Any]:
        """Return secret-free public server summary."""
        return {
            "name": self.name,
            "transport": self.transport,
            "enabled": self.enabled,
            "risk_tier": self.risk_tier,
            "has_url": bool(self.url),
            "has_command": bool(self.command),
        }


def default_mcp_config_path() -> Path:
    override = os.environ.get("MCP_SERVERS_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    return get_app_data_dir() / "mcp_servers.json"


def load_mcp_servers(config_path: Path | str | None = None) -> tuple[list[MCPServerConfig], list[str]]:
    """Load & validate MCP server configs cleanly (missing file -> 0 servers, zero errors)."""
    path = Path(config_path).expanduser() if config_path else default_mcp_config_path()
    if not path.is_file():
        return [], []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        return [], [f"Invalid MCP config JSON at {path.name}: {exc}"]

    entries = raw.get("servers") if isinstance(raw, dict) else raw
    if not isinstance(entries, list):
        return [], ["MCP config must be a JSON list or {'servers': [...] } object."]

    configs: list[MCPServerConfig] = []
    errors: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(entries):
        if not isinstance(item, dict):
            errors.append(f"Server entry #{idx} must be an object.")
            continue
        name = str(item.get("name") or "").strip()
        if not _SAFE_NAME_RE.match(name):
            errors.append(f"Server entry #{idx} has invalid name '{name}'.")
            continue
        if name.lower() in seen:
            errors.append(f"Duplicate MCP server name '{name}'.")
            continue
        transport = str(item.get("transport") or "").strip().lower()
        if transport not in _VALID_TRANSPORTS:
            errors.append(f"Server '{name}' has unsupported transport '{transport}'.")
            continue
        if item.get("shell") is True:
            errors.append(f"Server '{name}' rejected: shell=True is forbidden.")
            continue
        command = str(item.get("command") or "").strip()
        args = item.get("args") or []
        url = str(item.get("url") or "").strip()
        if transport == "stdio":
            if not command or not isinstance(args, list):
                errors.append(f"Server '{name}' (stdio) requires command and list args.")
                continue
        elif not url.startswith(("http://", "https://")):
            errors.append(f"Server '{name}' (http) requires an http(s) URL.")
            continue
        risk_tier = int(item.get("risk_tier") if item.get("risk_tier") is not None else 2)
        env_allow = [str(k) for k in (item.get("env_allowlist") or []) if isinstance(k, str)]
        seen.add(name.lower())
        configs.append(
            MCPServerConfig(
                name=name,
                transport=transport,  # type: ignore[arg-type]
                command=command,
                args=[str(a) for a in args],
                url=url,
                enabled=bool(item.get("enabled", True)),
                risk_tier=max(1, min(3, risk_tier)),
                env_allowlist=env_allow,
            )
        )
    return configs, errors
