"""Universal Local Portability eval suite simulating fresh laptops, bare envs, and non-Windows hosts."""

from __future__ import annotations

import builtins
import re
import sys
from pathlib import Path
from typing import Any

import pytest

from orchestrator.packs.browser_pack import (
    BrowserPack,
    ManagedBrowserSession,
    discover_cdp_endpoint_detailed,
    extract_clean_search_query,
)
from orchestrator.supervisor import (
    Supervisor,
    format_install_hint,
    get_app_data_dir,
    get_browser_profile_dir,
    get_workspace_dir,
    probe_local_capabilities,
)


# ---------------------------------------------------------------------------
# 1. Static check: zero hardcoded user paths or Python314 in supervisor/packs
# ---------------------------------------------------------------------------
def test_01_no_hardcoded_user_paths_in_supervisor_or_packs() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    scan_dirs = [repo_root / "orchestrator" / "supervisor", repo_root / "orchestrator" / "packs"]
    bad_patterns = (
        re.compile(r"C:\\Users\\", re.IGNORECASE),
        re.compile(r"\bbharg\b", re.IGNORECASE),
        re.compile(r"C:\\Python314", re.IGNORECASE),
    )
    hits: list[str] = []
    for base in scan_dirs:
        for py_file in base.rglob("*.py"):
            content = py_file.read_text(encoding="utf-8")
            for pat in bad_patterns:
                if pat.search(content):
                    hits.append(f"{py_file.relative_to(repo_root)} matched {pat.pattern}")
    assert not hits, f"Hardcoded local paths found: {hits}"


# ---------------------------------------------------------------------------
# 2. Simulated fresh Windows laptop (Chrome default, two-line DevToolsActivePort,
#    Tier 2 managed persistent Playwright launch when no CDP port exists)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_02_fresh_windows_laptop_chrome_devtools_and_tier2_managed_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_local = tmp_path / "AnotherUser" / "AppData" / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(fake_local))
    monkeypatch.delenv("AGENT_WORKSPACE_DIR", raising=False)
    monkeypatch.delenv("CDP_ENDPOINT", raising=False)
    monkeypatch.delenv("DISABLE_MANAGED_BROWSER", raising=False)
    monkeypatch.setattr(sys, "platform", "win32")

    assert get_workspace_dir() == fake_local / "bl-agent" / "workspace"
    assert get_browser_profile_dir() == fake_local / "bl-agent" / "browser_profile"

    # Two-line DevToolsActivePort parsing (port + /devtools/browser/... path)
    chrome_dir = fake_local / "Google" / "Chrome" / "User Data"
    chrome_dir.mkdir(parents=True)
    (chrome_dir / "DevToolsActivePort").write_text("9444\n/devtools/browser/abc-def-123\n", encoding="utf-8")

    found_ep, reason = discover_cdp_endpoint_detailed(
        None,
        user_data_dirs=[chrome_dir],
        probe_fn=lambda ep: ep.startswith("ws://127.0.0.1:9444/devtools/browser/"),
    )
    assert reason == "ok"
    assert found_ep == "ws://127.0.0.1:9444/devtools/browser/abc-def-123"

    # Tier 2 managed persistent browser launch when no CDP port exists (mocked Playwright)
    launched_channels: list[str | None] = []
    launched_dirs: list[str] = []

    class _FakePage:
        url = "about:blank"

        def is_closed(self) -> bool:
            return False

    class _FakeContext:
        def __init__(self) -> None:
            self.pages = [_FakePage()]

        async def close(self) -> None:
            pass

    class _FakeChromium:
        async def launch_persistent_context(self, user_data_dir: str, **kwargs: Any) -> _FakeContext:
            launched_dirs.append(user_data_dir)
            launched_channels.append(kwargs.get("channel"))
            return _FakeContext()

    class _FakePW:
        chromium = _FakeChromium()

        async def stop(self) -> None:
            pass

    async def _fake_pw_factory() -> _FakePW:
        return _FakePW()

    session = ManagedBrowserSession(
        profile_dir=get_browser_profile_dir(),
        preferred_channel="chrome",
        playwright_factory=_fake_pw_factory,
    )
    page1, note1 = await session.ensure_page()
    page2, _note2 = await session.ensure_page()
    assert page1 is not None and page1 is page2
    assert launched_channels == ["chrome"]
    assert launched_dirs == [str(fake_local / "bl-agent" / "browser_profile")]
    assert "Google Chrome" in note1
    assert "no manual remote-debugging" in note1.lower()
    await session.close()


# ---------------------------------------------------------------------------
# 3. Bare laptop missing playwright, python-docx, openpyxl, python-pptx
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_03_bare_laptop_missing_optional_libs_dynamic_hint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real_import = builtins.__import__

    def _block_optional(name: str, *a: Any, **kw: Any) -> Any:
        if name in {"playwright", "playwright.async_api", "docx", "openpyxl", "pptx"}:
            raise ImportError(f"No module named '{name}'")
        return real_import(name, *a, **kw)

    monkeypatch.setattr(builtins, "__import__", _block_optional)
    sup = Supervisor(workspace_dir=tmp_path / "ws", log_startup=False)

    e_docx = await sup.dispatch("office.write_word", content="Hi", target_file=str(tmp_path / "a.docx"))
    e_xlsx = await sup.dispatch("office.write_excel", sheets={"S": [["A"]]}, target_file=str(tmp_path / "a.xlsx"))
    e_pptx = await sup.dispatch("office.write_pptx", slides=[{"title": "T"}], target_file=str(tmp_path / "a.pptx"))

    for env, pkg in ((e_docx, "python-docx"), (e_xlsx, "openpyxl"), (e_pptx, "python-pptx")):
        assert env.status == "blocked"
        assert env.verified is False
        assert format_install_hint(pkg) in (env.error or "")
        assert "Python314" not in (env.error or "")

    # Managed browser also returns clean sys.executable install hint when playwright missing
    monkeypatch.delenv("DISABLE_MANAGED_BROWSER", raising=False)
    session = ManagedBrowserSession(profile_dir=tmp_path / "bp")
    page, note = await session.ensure_page()
    assert page is None
    assert format_install_hint("playwright") in note
    assert "Python314" not in note


# ---------------------------------------------------------------------------
# 4. Simulated non-Windows hosts (darwin / linux)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_04_non_windows_hosts_paths_and_safe_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_home = tmp_path / "home"
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))

    monkeypatch.setattr(sys, "platform", "darwin")
    assert get_app_data_dir() == fake_home / "Library" / "Application Support" / "bl-agent"

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    assert get_app_data_dir() == fake_home / ".local" / "share" / "bl-agent"

    sup = Supervisor(workspace_dir=tmp_path / "ws", log_startup=False)
    e_bat = await sup.dispatch("os.system_control", action="battery")
    e_bri = await sup.dispatch("os.system_control", action="brightness_set", value=50)
    assert e_bat.status == "not_implemented"
    assert e_bri.status == "not_implemented"


# ---------------------------------------------------------------------------
# 5. Query extraction regression for leading site/action prefix leaks
# ---------------------------------------------------------------------------
def test_05_leading_prefix_query_extraction_regression() -> None:
    s1 = "Flipkart, search for iPhone 17 black 256gb"
    s2 = "open flipcart and add iphone 17 black 256gb variant"

    assert extract_clean_search_query(s1, site="flipkart") == "iPhone 17 black 256gb"
    assert extract_clean_search_query(s2, site="flipkart") == "iphone 17 black 256gb"

    u1 = BrowserPack.resolve_direct_url(site="flipkart", query=s1)
    u2 = BrowserPack.resolve_direct_url(site="flipkart", query=s2)
    assert u1 == "https://www.flipkart.com/search?q=iPhone+17+black+256gb&marketplace=FLIPKART"
    assert u2.lower() == "https://www.flipkart.com/search?q=iphone+17+black+256gb&marketplace=flipkart"
    assert "search+for" not in u1.lower()
    assert "flipkart%2c" not in u1.lower()


# ---------------------------------------------------------------------------
# 6. No secrets in capability manifest & DISABLE_MANAGED_BROWSER kill-switch
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_06_no_secrets_in_caps_and_disable_managed_browser(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSyTESTSECRETVALUE1234567890")
    monkeypatch.setenv("BRIDGE_TOKEN", "SUPERSECRETBRIDGETOKEN123456")
    caps = probe_local_capabilities(force_refresh=True, cdp_endpoint="http://127.0.0.1:59999", cdp_timeout_s=0.1)
    caps_text = str(caps)
    assert "AIzaSyTESTSECRETVALUE" not in caps_text
    assert "SUPERSECRETBRIDGETOKEN" not in caps_text
    assert "python_executable" in caps
    assert "workspace_dir" in caps

    monkeypatch.setenv("DISABLE_MANAGED_BROWSER", "true")
    called = False

    async def _should_not_run() -> Any:
        nonlocal called
        called = True
        return None

    session = ManagedBrowserSession(profile_dir=tmp_path / "bp", playwright_factory=_should_not_run)
    page, note = await session.ensure_page()
    assert page is None
    assert called is False
    assert "DISABLE_MANAGED_BROWSER" in note
