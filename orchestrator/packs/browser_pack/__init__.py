"""Browser automation pack (browser.* capabilities) consolidating existing single-tab helpers."""

from orchestrator.packs.browser_pack.cdp_discovery import (
    CDP_HELP_HINT,
    discover_cdp_endpoint,
    is_cdp_available,
)
from orchestrator.packs.browser_pack.pack import BrowserPack, extract_clean_search_query

__all__ = [
    "BrowserPack",
    "CDP_HELP_HINT",
    "discover_cdp_endpoint",
    "extract_clean_search_query",
    "is_cdp_available",
]
