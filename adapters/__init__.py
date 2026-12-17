"""Cross-platform OS adapter abstraction layer for BeamLeap."""

from adapters.base import (
    BeamLeapPaths,
    EnvironmentCapabilities,
    MonitorInfo,
    OSAdapter,
    ScreenCapture,
    ScriptResult,
    SemanticElement,
    execute_script_isolated,
    get_beamleap_paths,
)
from adapters.factory import create_os_adapter

__all__ = [
    "BeamLeapPaths",
    "EnvironmentCapabilities",
    "MonitorInfo",
    "OSAdapter",
    "ScreenCapture",
    "ScriptResult",
    "SemanticElement",
    "create_os_adapter",
    "execute_script_isolated",
    "get_beamleap_paths",
]
