"""Browser automation pack (browser.* capabilities) consolidating existing single-tab helpers."""

from orchestrator.packs.browser_pack.cdp_discovery import (
    CDP_HELP_HINT,
    ManagedBrowserSession,
    discover_cdp_endpoint,
    discover_cdp_endpoint_detailed,
    is_cdp_available,
    is_managed_browser_disabled,
)
from orchestrator.packs.browser_pack.pack import BrowserPack, extract_clean_search_query

__all__ = [
    "BrowserPack",
    "CDP_HELP_HINT",
    "ManagedBrowserSession",
    "discover_cdp_endpoint",
    "discover_cdp_endpoint_detailed",
    "extract_clean_search_query",
    "is_cdp_available",
    "is_managed_browser_disabled",
]
