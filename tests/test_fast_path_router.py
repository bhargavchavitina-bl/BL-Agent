"""Tests verifying <10ms local fast-path routing and execution."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Literal

import pytest

from orchestrator.core.app_indexer import AppIndexer
from orchestrator.core.event_types import AgentMode, AppEntry, UINode, UITreeSnapshot
from orchestrator.core.interrupt_bus import InterruptBus
from orchestrator.core.state_machine import AgentStateMachine
from orchestrator.executors.universal_executor import (
    UniversalExecutor,
    VK_MEDIA_NEXT_TRACK,
    VK_MEDIA_PLAY_PAUSE,
    VK_MEDIA_PREV_TRACK,
    VK_VOLUME_DOWN,
    VK_VOLUME_MUTE,
    VK_VOLUME_UP,
)
from orchestrator.voice.fast_path_router import FastPathRouter


class MockPlatformAdapter:
    def __init__(self) -> None:
        self.vk_taps: list[int] = []
        self.hotkeys: list[list[str]] = []
        self.opened_urls: list[str] = []
        self.launched_apps: list[str] = []
        self.typed_chunks: list[str] = []
        self.window_ops: list[str] = []

    def tap_vk(self, vk_code: int, extended: bool = True) -> None:
        self.vk_taps.append(vk_code)

    def send_hotkey(self, keys: list[str]) -> None:
        self.hotkeys.append(keys)

    def set_brightness(self, level: int) -> int:
        return level

    def window_action(self, action: str) -> bool:
        self.window_ops.append(action)
        return True

    def lock_screen(self) -> bool:
        return True

    def take_screenshot(self, save_path: Path) -> str:
        return str(save_path)

    def get_active_window_info(self) -> tuple[str, str]:
        return "Desktop", "explorer.exe"

    def focus_matching_window(self, candidates: list[str]) -> str | None:
        return None

    def launch_entry(self, entry: AppEntry) -> bool:
        self.launched_apps.append(entry.name)
        return True

    def open_url_default_browser(self, url: str) -> bool:
        self.opened_urls.append(url)
        return True

    def capture_ui_tree(self, max_nodes: int = 80, max_depth: int = 8) -> UITreeSnapshot:
        return UITreeSnapshot()

    def is_editable_focused(self) -> tuple[bool, str | None]:
        return True, "Editor"

    def click_ui_node(self, node: UINode) -> bool:
        return True

    def focus_ui_node(self, node: UINode) -> bool:
        return True

    def type_chunk(self, chunk: str) -> None:
        self.typed_chunks.append(chunk)

    def press_enter(self) -> None:
        self.typed_chunks.append("\n")

    def scroll_active(self, direction: Literal["up", "down"]) -> None:
        pass

    def open_path(self, path: Path) -> bool:
        return True


@pytest.mark.parametrize(
    ("utterance", "expected_action", "expected_value"),
    [
        ("increase volume", "volume_up", 10),
        ("turn up the volume by 15", "volume_up", 15),
        ("decrease volume", "volume_down", 10),
        ("volume 50", "volume_set", 50),
        ("set volume to 85%", "volume_set", 85),
        ("mute", "mute", None),
        ("unmute", "unmute", None),
        ("pause music", "media_play_pause", None),
        ("play", "media_play_pause", None),
        ("next song", "media_next", None),
        ("previous track", "media_prev", None),
        ("set brightness to 70", "brightness_set", 70),
        ("scroll down", "scroll_down", None),
        ("close tab", "close_tab", None),
        ("minimize window", "minimize_window", None),
        ("take screenshot", "take_screenshot", None),
        ("stop", "stop", None),
    ],
)
def test_fast_path_matches_under_10ms(
    utterance: str,
    expected_action: str,
    expected_value: int | None,
) -> None:
    router = FastPathRouter()
    t0 = time.perf_counter()
    match = router.match(utterance)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert match is not None, f"Failed to match {utterance!r}"
    assert match.action == expected_action
    assert match.params.get("value") == expected_value
    assert elapsed_ms < 10.0


@pytest.mark.parametrize(
    "utterance",
    [
        "open YouTube and search for Python tutorials",
        "open Google Pay",
        "increase volume and open Spotify",
        "open VS Code",
    ],
)
def test_compound_or_natural_commands_bypass_fast_path(utterance: str) -> None:
    router = FastPathRouter()
    assert router.match(utterance) is None


@pytest.mark.asyncio
async def test_fast_path_executes_win32_vk_events() -> None:
    bus = InterruptBus()
    sm = AgentStateMachine(AgentMode.LISTENING)
    indexer = AppIndexer(include_builtins=True)
    indexer.build_index_sync(include_system_scan=False)
    platform = MockPlatformAdapter()
    executor = UniversalExecutor(bus, sm, indexer, platform=platform)
    router = FastPathRouter()

    for cmd in ("increase volume", "decrease volume", "mute", "pause music", "next song", "previous track"):
        match = router.match(cmd)
        assert match is not None
        res = await router.execute_match(match, executor)
        assert res["fast_path"] is True

    assert VK_VOLUME_UP in platform.vk_taps
    assert VK_VOLUME_DOWN in platform.vk_taps
    assert VK_VOLUME_MUTE in platform.vk_taps
    assert VK_MEDIA_PLAY_PAUSE in platform.vk_taps
    assert VK_MEDIA_NEXT_TRACK in platform.vk_taps
    assert VK_MEDIA_PREV_TRACK in platform.vk_taps
