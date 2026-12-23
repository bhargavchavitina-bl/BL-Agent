"""Phase 1, 2, 3 & 4 local capability packs wired into Supervisor."""

from orchestrator.packs.browser_pack import BrowserPack
from orchestrator.packs.code_sandbox_pack import CodeSandboxPack
from orchestrator.packs.comms_pack import CommsPack
from orchestrator.packs.mcp_pack import MCPPack
from orchestrator.packs.media_pack import MediaPack
from orchestrator.packs.office_os_pack import OfficeOSPack
from orchestrator.packs.vision_fallback_pack import VisionFallbackPack

__all__ = [
    "BrowserPack",
    "CodeSandboxPack",
    "CommsPack",
    "MCPPack",
    "MediaPack",
    "OfficeOSPack",
    "VisionFallbackPack",
]
