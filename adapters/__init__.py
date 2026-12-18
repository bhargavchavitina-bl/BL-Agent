"""Cross-platform OS adapter abstraction layer for Desktop Agent (bl-agent)."""

from adapters.base import (
    APP_NAME,
    APP_SLUG,
    AppPaths,
    BeamLeapPaths,
    EnvironmentCapabilities,
    MonitorInfo,
    OSAdapter,
    ScreenCapture,
    ScriptResult,
    SemanticElement,
    execute_script_isolated,
    get_app_paths,
    get_beamleap_paths,
)
from adapters.factory import create_os_adapter

__all__ = [
    "APP_NAME",
    "APP_SLUG",
    "AppPaths",
    "BeamLeapPaths",
    "EnvironmentCapabilities",
    "MonitorInfo",
    "OSAdapter",
    "ScreenCapture",
    "ScriptResult",
    "SemanticElement",
    "create_os_adapter",
    "execute_script_isolated",
    "get_app_paths",
    "get_beamleap_paths",
]
