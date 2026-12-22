"""Phase 1 core local capability packs wired into Supervisor."""

from orchestrator.packs.browser_pack import BrowserPack
from orchestrator.packs.code_sandbox_pack import CodeSandboxPack
from orchestrator.packs.office_os_pack import OfficeOSPack

__all__ = [
    "BrowserPack",
    "CodeSandboxPack",
    "OfficeOSPack",
]
