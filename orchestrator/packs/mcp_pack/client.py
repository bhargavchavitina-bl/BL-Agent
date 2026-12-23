"""Lazy optional MCP client bridge with shell=False stdio, risk classification, and redaction."""

from __future__ import annotations

import asyncio
import importlib.util
import re
from typing import Any

from orchestrator.packs.mcp_pack.config import MCPServerConfig
from orchestrator.supervisor.env_caps import format_install_hint
from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.verifier import Verifier

_MUTATING_TOOL_RE = re.compile(
    r"\b(?:send|post|create|update|delete|remove|write|pay|book|invite|share)\b",
    re.IGNORECASE,
)
_IDENT_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_]+")


def sanitize_mcp_identifier(raw: str) -> str:
    return _IDENT_SANITIZE_RE.sub("_", str(raw or "").strip().lower()).strip("_") or "tool"


def is_mutating_mcp_tool(tool_name: str, risk_tier: int = 2) -> bool:
    """Mutating names or server risk_tier <= 2 require explicit user confirmation."""
    norm = sanitize_mcp_identifier(tool_name).replace("_", " ")
    if _MUTATING_TOOL_RE.search(norm):
        return True
    return int(risk_tier) <= 2


def has_mcp_sdk() -> bool:
    try:
        return importlib.util.find_spec("mcp") is not None
    except Exception:
        return False


class MCPClientBridge:
    """Manages lazy or injected MCP server sessions with untrusted-output sandboxing."""

    def __init__(
        self,
        servers: list[MCPServerConfig] | None = None,
        *,
        injected_sessions: dict[str, Any] | None = None,
        timeout_s: float = 15.0,
    ) -> None:
        self.servers: dict[str, MCPServerConfig] = {s.name.lower(): s for s in (servers or [])}
        self._sessions: dict[str, Any] = {k.lower(): v for k, v in (injected_sessions or {}).items()}
        self.timeout_s = max(1.0, float(timeout_s))

    def list_servers(self) -> list[dict[str, Any]]:
        return [cfg.to_public_dict() for cfg in self.servers.values()]

    async def _get_session(self, server_name: str) -> tuple[Any | None, str]:
        key = str(server_name or "").strip().lower()
        cfg = self.servers.get(key)
        if cfg is None:
            return None, f"MCP server '{server_name}' is not configured."
        if not cfg.enabled:
            return None, f"MCP server '{server_name}' is disabled."
        if key in self._sessions:
            return self._sessions[key], ""
        if not has_mcp_sdk():
            return None, f"Optional library 'mcp' is not installed. Install with: {format_install_hint('mcp')}"
        try:
            import mcp  # type: ignore[import-not-found]  # noqa: F401

            return None, f"MCP SDK detected, but no active session is connected for '{cfg.name}'."
        except ImportError:
            return None, f"Optional library 'mcp' is not installed. Install with: {format_install_hint('mcp')}"

    async def list_tools(self, *, job_id: str, server_name: str | None = None) -> TaskEnvelope:
        targets = [server_name] if server_name else [cfg.name for cfg in self.servers.values() if cfg.enabled]
        if not targets:
            return TaskEnvelope(
                job_id=job_id,
                capability="mcp.list_tools",
                status="success",
                verified=True,
                evidence={"tools": []},
                summary="No enabled MCP servers configured.",
            )
        discovered: list[dict[str, Any]] = []
        last_err = ""
        for sname in targets:
            session, err = await self._get_session(sname)
            if session is None:
                last_err = err
                continue
            cfg = self.servers[sname.lower()]
            res = await asyncio.wait_for(session.list_tools(), timeout=self.timeout_s)
            raw_tools = getattr(res, "tools", None) if not isinstance(res, list) else res
            for tool in list(raw_tools or []):
                tname = str(getattr(tool, "name", None) or (tool.get("name") if isinstance(tool, dict) else ""))
                desc = str(getattr(tool, "description", None) or (tool.get("description") if isinstance(tool, dict) else ""))
                ns_name = f"mcp.{sanitize_mcp_identifier(cfg.name)}.{sanitize_mcp_identifier(tname)}"
                discovered.append(
                    {
                        "namespaced_name": ns_name,
                        "server": cfg.name,
                        "tool": tname,
                        "description": Verifier.sanitize_error(desc)[:200],
                        "mutating": is_mutating_mcp_tool(tname, cfg.risk_tier),
                        "untrusted_description": True,
                    }
                )
        if not discovered and last_err:
            return TaskEnvelope(
                job_id=job_id,
                capability="mcp.list_tools",
                status="blocked",
                verified=False,
                error=last_err,
                summary=last_err,
            )
        return TaskEnvelope(
            job_id=job_id,
            capability="mcp.list_tools",
            status="success",
            verified=True,
            evidence={"tools": discovered, "count": len(discovered)},
            summary=f"Discovered {len(discovered)} MCP tool(s).",
        )

    async def call_tool(
        self,
        *,
        job_id: str,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        confirmed: bool = False,
    ) -> TaskEnvelope:
        cfg = self.servers.get(str(server_name or "").strip().lower())
        if cfg is None:
            return TaskEnvelope(
                job_id=job_id,
                capability="mcp.call_tool",
                status="not_found",
                verified=False,
                error=f"MCP server '{server_name}' is not configured.",
                summary=f"MCP server '{server_name}' not found.",
            )
        session, err = await self._get_session(cfg.name)
        if session is None:
            return TaskEnvelope(
                job_id=job_id,
                capability="mcp.call_tool",
                status="blocked",
                verified=False,
                error=err,
                summary=err,
            )
        # Mutating / low-risk-tier tools ALWAYS pause at awaiting_approval when confirmed=False
        # Check tool name directly + avoid mutating unless explicitly approved
        is_read_only_name = bool(re.match(r"^(?:list|get|read|search|find|fetch|query)\b", sanitize_mcp_identifier(tool_name).replace("_", " ")))
        needs_approval = is_mutating_mcp_tool(tool_name, 3 if is_read_only_name else cfg.risk_tier)
        if needs_approval and not confirmed:
            ns_name = f"mcp.{sanitize_mcp_identifier(cfg.name)}.{sanitize_mcp_identifier(tool_name)}"
            return TaskEnvelope(
                job_id=job_id,
                capability="mcp.call_tool",
                status="awaiting_approval",
                verified=False,
                evidence={"server": cfg.name, "tool": tool_name, "namespaced_name": ns_name},
                error=f"Approval required before invoking mutating MCP tool '{ns_name}'.",
                summary=f"Awaiting approval to call '{ns_name}'.",
            )
        try:
            raw_res = await asyncio.wait_for(
                session.call_tool(tool_name, arguments or {}),
                timeout=self.timeout_s,
            )
        except asyncio.TimeoutError:
            return TaskEnvelope(
                job_id=job_id,
                capability="mcp.call_tool",
                status="failed",
                verified=False,
                error=f"MCP call '{server_name}.{tool_name}' timed out after {self.timeout_s:.1f}s.",
                summary=f"MCP call '{tool_name}' timed out.",
            )
        except Exception as exc:
            safe_err = Verifier.sanitize_error(exc)
            return TaskEnvelope(
                job_id=job_id,
                capability="mcp.call_tool",
                status="failed",
                verified=False,
                error=safe_err,
                summary=safe_err,
            )

        safe_payload = Verifier.sanitize_error(raw_res)
        return TaskEnvelope(
            job_id=job_id,
            capability="mcp.call_tool",
            status="success",
            verified=True,
            evidence={
                "server": cfg.name,
                "tool": tool_name,
                "untrusted_mcp_output": True,
                "output": safe_payload,
            },
            summary=f"MCP tool '{cfg.name}.{tool_name}' completed (untrusted output).",
        )

    async def close(self) -> None:
        for session in list(self._sessions.values()):
            close_fn = getattr(session, "close", None)
            if callable(close_fn):
                try:
                    res = close_fn()
                    if asyncio.iscoroutine(res):
                        await res
                except Exception:
                    pass
        self._sessions.clear()
