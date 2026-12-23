"""Phase 4 MCPPack registering mcp.list_servers, mcp.list_tools, and mcp.call_tool."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from orchestrator.packs.mcp_pack.client import MCPClientBridge
from orchestrator.packs.mcp_pack.config import MCPServerConfig, load_mcp_servers
from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.router import CapabilityRouter


class MCPPack:
    """Declarative external MCP client bridge pack."""

    PACK_NAME = "mcp_pack"

    def __init__(
        self,
        *,
        config_path: Path | str | None = None,
        servers: list[MCPServerConfig] | None = None,
        injected_sessions: dict[str, Any] | None = None,
    ) -> None:
        if servers is not None:
            loaded, errs = list(servers), []
        else:
            loaded, errs = load_mcp_servers(config_path)
        self.config_errors = errs
        self.bridge = MCPClientBridge(loaded, injected_sessions=injected_sessions)

    @property
    def server_count(self) -> int:
        return len(self.bridge.servers)

    def register(self, router: CapabilityRouter) -> None:
        router.register("mcp.list_servers", self.PACK_NAME, self.list_servers)
        router.register("mcp.list_tools", self.PACK_NAME, self.list_tools)
        router.register("mcp.call_tool", self.PACK_NAME, self.call_tool)

    async def list_servers(self, *, job_id: str, **_kw: Any) -> TaskEnvelope:
        servers = self.bridge.list_servers()
        return TaskEnvelope(
            job_id=job_id,
            capability="mcp.list_servers",
            status="success",
            verified=True,
            evidence={"servers": servers, "count": len(servers), "config_errors": list(self.config_errors)},
            summary=f"{len(servers)} MCP server(s) configured.",
        )

    async def list_tools(self, *, job_id: str, server_name: str | None = None, **_kw: Any) -> TaskEnvelope:
        return await self.bridge.list_tools(job_id=job_id, server_name=server_name)

    async def call_tool(
        self,
        *,
        job_id: str,
        server_name: str,
        tool_name: str,
        arguments: dict[str, Any] | None = None,
        confirmed: bool = False,
        **_kw: Any,
    ) -> TaskEnvelope:
        return await self.bridge.call_tool(
            job_id=job_id,
            server_name=server_name,
            tool_name=tool_name,
            arguments=arguments,
            confirmed=confirmed,
        )

    async def close(self) -> None:
        await self.bridge.close()
