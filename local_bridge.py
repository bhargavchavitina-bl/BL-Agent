"""Local Windows bridge daemon connecting the cloud orchestrator to UniversalExecutor."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from urllib.parse import urlencode

import websockets

from orchestrator.config import get_settings
from orchestrator.core.app_indexer import AppIndexer
from orchestrator.core.event_types import AgentMode, ToolCallRequest
from orchestrator.core.interrupt_bus import InterruptBus
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.executors.universal_executor import UniversalExecutor
from orchestrator.tools.dispatcher import ToolDispatcher

logger = logging.getLogger("local_bridge")


async def run_bridge(server_url: str, token: str = "") -> None:
    settings = get_settings()
    interrupt_bus = InterruptBus()
    state_machine = AgentStateMachine(AgentMode.LISTENING)
    app_indexer = AppIndexer(
        extra_dirs=settings.extra_app_dir_paths,
        match_threshold=settings.app_match_threshold,
    )
    count = await app_indexer.build_index(include_system_scan=True)
    logger.info("Indexed %d local applications", count)

    executor = UniversalExecutor(
        interrupt_bus=interrupt_bus,
        state_machine=state_machine,
        app_indexer=app_indexer,
        permission_gate=None,  # Cloud PermissionGate verifies before dispatching
        cdp_endpoint=settings.cdp_endpoint,
        typing_chunk_size=settings.typing_chunk_size,
        typing_interval_ms=settings.typing_interval_ms,
    )
    dispatcher = ToolDispatcher(interrupt_bus, state_machine, executor)

    connect_url = server_url
    if token:
        sep = "&" if "?" in server_url else "?"
        connect_url = f"{server_url}{sep}{urlencode({'token': token})}"

    while True:
        try:
            logger.info("Connecting to cloud bridge at %s ...", server_url)
            async with websockets.connect(connect_url, ping_interval=20, ping_timeout=20) as ws:
                await ws.send(
                    json.dumps(
                        {
                            "type": "BRIDGE_HELLO",
                            "indexed_apps": count,
                            "platform": sys.platform,
                        }
                    )
                )
                logger.info("Connected to cloud server; awaiting remote steps")

                async def _handle_step(payload: dict) -> None:
                    exec_id = str(payload.get("exec_id") or "")
                    wait_for_window = str(payload.get("wait_for_window") or "").strip()
                    call = ToolCallRequest.model_validate(payload["call"])
                    try:
                        interrupt_bus.reset()
                        data = await dispatcher._dispatch_atomic(call)
                        if wait_for_window:
                            await executor.window_manager.wait_for_window_ready(
                                wait_for_window,
                                timeout_s=1.2,
                                poll_interval_s=0.06,
                            )
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "BRIDGE_STEP_RESULT",
                                    "exec_id": exec_id,
                                    "success": True,
                                    "data": data,
                                }
                            )
                        )
                    except Exception as exc:
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "BRIDGE_STEP_RESULT",
                                    "exec_id": exec_id,
                                    "success": False,
                                    "error": str(exc),
                                }
                            )
                        )

                async for raw in ws:
                    msg = json.loads(raw)
                    mtype = str(msg.get("type") or "").upper()

                    if mtype == "BRIDGE_ABORT":
                        await interrupt_bus.abort(str(msg.get("reason") or "remote_stop"))
                        interrupt_bus.reset()
                        continue

                    if mtype == "BRIDGE_GET_FOREGROUND":
                        exec_id = str(msg.get("exec_id") or "")
                        title, proc = await executor.window_manager.get_foreground_context()
                        await ws.send(
                            json.dumps(
                                {
                                    "type": "BRIDGE_FOREGROUND",
                                    "exec_id": exec_id,
                                    "title": title,
                                    "process": proc,
                                }
                            )
                        )
                        continue

                    if mtype == "BRIDGE_EXECUTE_STEP":
                        interrupt_bus.register_task(asyncio.create_task(_handle_step(msg)))

        except (OSError, websockets.WebSocketException) as exc:
            logger.warning("Bridge connection closed (%s); retrying in 2s...", exc)
            await asyncio.sleep(2.0)


def main() -> None:
    parser = argparse.ArgumentParser(description="Local Windows execution bridge for Voice Computer-Use Agent")
    parser.add_argument(
        "--server",
        default=os.environ.get("CLOUD_WS_URL", "ws://127.0.0.1:8765/ws/bridge"),
        help="Cloud orchestrator bridge WebSocket URL (e.g. wss://your-app.onrender.com/ws/bridge)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("BRIDGE_TOKEN", ""),
        help="Optional shared BRIDGE_TOKEN secret",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    asyncio.run(run_bridge(args.server, args.token))


if __name__ == "__main__":
    main()
