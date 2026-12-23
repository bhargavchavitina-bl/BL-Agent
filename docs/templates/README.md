# MCP Starter Config Templates

`orchestrator/packs/mcp_pack/config.py` loads optional external Model Context Protocol (MCP) servers from:
- `MCP_SERVERS_CONFIG` (if set), otherwise
- `<app_data_dir>/mcp_servers.json` resolved dynamically via `orchestrator/supervisor/env_caps.py`:
  - **Windows:** `%LOCALAPPDATA%\bl-agent\mcp_servers.json`
  - **macOS:** `~/Library/Application Support/bl-agent/mcp_servers.json`
  - **Linux:** `$XDG_DATA_HOME/bl-agent/mcp_servers.json` (fallback `~/.local/share/bl-agent/mcp_servers.json`)

## Setup Steps
1. Copy [`mcp_servers.example.json`](mcp_servers.example.json) to your local `<app_data_dir>/mcp_servers.json`.
2. Replace the placeholder commands/args (`@example/...`) or URL (`https://mcp.example.invalid/v1`) with your chosen official MCP server.
3. Flip `"enabled": true` only for servers you actually want connected.
4. Set required credentials strictly as local environment variables (listed by name in `env_allowlist`) — **never** paste tokens or API keys into JSON files or commit `mcp_servers.json` to Git.
5. Note: `shell: true` is rejected by the loader for safety; stdio servers always execute with argument lists.
6. Verify schema loading without exposing secrets:
   ```bash
   python scripts/doctor.py
   ```
   Confirm `mcp_servers=<count>` reflects the enabled servers you expect.
