"""Daily-Task Skill Registry covering everyday web sites, native Windows apps, files, and OS controls."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from orchestrator.core.app_tab_registry import AppTabRegistry

SkillKind = Literal["web_site", "native_app", "os_control", "file_ops"]


@dataclass(frozen=True, slots=True)
class DailyTaskSkill:
    key: str
    kind: SkillKind
    match_aliases: tuple[str, ...]
    default_url: str = ""
    exe: str = ""
    reuse_policy: str = "reuse_existing_tab"
    supported_actions: tuple[str, ...] = field(default_factory=tuple)
    safety_tier: Literal[1, 2, 3] = 3
    verify_method: str = "live_title_and_url"


DAILY_TASK_SKILLS: tuple[DailyTaskSkill, ...] = (
    # 1. YouTube
    DailyTaskSkill(
        key="youtube.com",
        kind="web_site",
        match_aliases=("youtube", "yt", "youtube.com", "youtu.be", "video", "videos"),
        default_url="https://www.youtube.com/",
        reuse_policy="reuse_existing_tab",
        supported_actions=(
            "open",
            "search",
            "play",
            "replace_in_same_tab",
            "pause_video",
            "resume_video",
            "mute_video",
            "next_video",
            "skip_forward",
            "skip_back",
            "fullscreen",
            "close_tab",
        ),
        safety_tier=3,
        verify_method="tab_title_and_address_bar",
    ),
    # 2. Other Daily Web Sites
    DailyTaskSkill(
        key="google.com",
        kind="web_site",
        match_aliases=("google", "google.com", "google search"),
        default_url="https://www.google.com/",
        reuse_policy="explicit_or_general_lookup_only",
        supported_actions=("open", "search", "close_tab"),
        safety_tier=3,
    ),
    DailyTaskSkill(
        key="mail.google.com",
        kind="web_site",
        match_aliases=("gmail", "mail.google.com", "email", "mail"),
        default_url="https://mail.google.com/",
        reuse_policy="reuse_existing_tab",
        supported_actions=("open", "search", "compose_email", "close_tab"),
        safety_tier=2,
    ),
    DailyTaskSkill(
        key="docs.google.com",
        kind="web_site",
        match_aliases=("google docs", "docs", "docs.google.com"),
        default_url="https://docs.google.com/",
        reuse_policy="reuse_existing_tab",
        supported_actions=("open", "type", "close_tab"),
        safety_tier=3,
    ),
    DailyTaskSkill(
        key="drive.google.com",
        kind="web_site",
        match_aliases=("google drive", "drive", "drive.google.com"),
        default_url="https://drive.google.com/",
        reuse_policy="reuse_existing_tab",
        supported_actions=("open", "search", "close_tab"),
        safety_tier=3,
    ),
    DailyTaskSkill(
        key="github.com",
        kind="web_site",
        match_aliases=("github", "github.com"),
        default_url="https://github.com/",
        reuse_policy="reuse_existing_tab",
        supported_actions=("open", "search", "close_tab"),
        safety_tier=3,
    ),
    DailyTaskSkill(
        key="web.whatsapp.com",
        kind="web_site",
        match_aliases=("whatsapp web", "whatsapp", "web.whatsapp.com"),
        default_url="https://web.whatsapp.com/",
        reuse_policy="reuse_existing_tab",
        supported_actions=("open", "search", "send_message", "close_tab"),
        safety_tier=2,
    ),
    DailyTaskSkill(
        key="music.youtube.com",
        kind="web_site",
        match_aliases=("youtube music", "yt music", "music.youtube.com"),
        default_url="https://music.youtube.com/",
        reuse_policy="reuse_existing_tab",
        supported_actions=("open", "search", "play", "pause_video", "close_tab"),
        safety_tier=3,
    ),
    DailyTaskSkill(
        key="open.spotify.com",
        kind="web_site",
        match_aliases=("spotify web", "open.spotify.com"),
        default_url="https://open.spotify.com/",
        reuse_policy="reuse_existing_tab",
        supported_actions=("open", "search", "play", "close_tab"),
        safety_tier=3,
    ),
    DailyTaskSkill(
        key="wikipedia.org",
        kind="web_site",
        match_aliases=("wikipedia", "wikipedia.org", "wiki"),
        default_url="https://www.wikipedia.org/",
        reuse_policy="reuse_existing_tab",
        supported_actions=("open", "search", "close_tab"),
        safety_tier=3,
    ),
    DailyTaskSkill(
        key="amazon.in",
        kind="web_site",
        match_aliases=("amazon", "amazon.in", "amazon.com"),
        default_url="https://www.amazon.in/",
        reuse_policy="reuse_existing_tab",
        supported_actions=("open", "search", "close_tab"),
        safety_tier=2,
    ),
    DailyTaskSkill(
        key="flipkart.com",
        kind="web_site",
        match_aliases=("flipkart", "flipcart", "fk", "flipkart.com", "fkrt.it"),
        default_url="https://www.flipkart.com/",
        reuse_policy="reuse_existing_tab",
        supported_actions=("open", "search", "add_to_cart", "close_tab"),
        safety_tier=2,
    ),
    DailyTaskSkill(
        key="myntra.com",
        kind="web_site",
        match_aliases=("myntra", "myntra.com"),
        default_url="https://www.myntra.com/",
        reuse_policy="reuse_existing_tab",
        supported_actions=("open", "search", "add_to_cart", "close_tab"),
        safety_tier=2,
    ),
    DailyTaskSkill(
        key="meesho.com",
        kind="web_site",
        match_aliases=("meesho", "meesho.com"),
        default_url="https://www.meesho.com/",
        reuse_policy="reuse_existing_tab",
        supported_actions=("open", "search", "add_to_cart", "close_tab"),
        safety_tier=2,
    ),
    DailyTaskSkill(
        key="swiggy.com",
        kind="web_site",
        match_aliases=("swiggy", "swiggy.com"),
        default_url="https://www.swiggy.com/",
        reuse_policy="reuse_existing_tab",
        supported_actions=("open", "search", "close_tab"),
        safety_tier=2,
    ),
    DailyTaskSkill(
        key="zomato.com",
        kind="web_site",
        match_aliases=("zomato", "zomato.com"),
        default_url="https://www.zomato.com/",
        reuse_policy="reuse_existing_tab",
        supported_actions=("open", "search", "close_tab"),
        safety_tier=2,
    ),
    # 3. Native Desktop Apps
    DailyTaskSkill(
        key="notepad",
        kind="native_app",
        match_aliases=("notepad",),
        exe="notepad.exe",
        reuse_policy="focus_tracked_hwnd",
        supported_actions=("open", "type", "save", "close"),
        safety_tier=3,
        verify_method="hwnd_window_title",
    ),
    DailyTaskSkill(
        key="winword",
        kind="native_app",
        match_aliases=("word", "microsoft word", "winword"),
        exe="winword.exe",
        reuse_policy="focus_tracked_hwnd",
        supported_actions=("open", "type", "save", "close"),
        safety_tier=3,
    ),
    DailyTaskSkill(
        key="calculator",
        kind="native_app",
        match_aliases=("calculator", "calc"),
        exe="calc.exe",
        reuse_policy="focus_tracked_hwnd",
        supported_actions=("open", "close"),
        safety_tier=3,
    ),
    DailyTaskSkill(
        key="vscode",
        kind="native_app",
        match_aliases=("vs code", "vscode", "visual studio code"),
        exe="Code.exe",
        reuse_policy="focus_tracked_hwnd",
        supported_actions=("open", "hotkey", "type", "close"),
        safety_tier=2,
    ),
    DailyTaskSkill(
        key="explorer",
        kind="native_app",
        match_aliases=("file explorer", "explorer", "files"),
        exe="explorer.exe",
        reuse_policy="focus_tracked_hwnd",
        supported_actions=("open", "navigate_folder", "close"),
        safety_tier=3,
    ),
    DailyTaskSkill(
        key="terminal",
        kind="native_app",
        match_aliases=("terminal", "windows terminal", "cmd", "command prompt"),
        exe="wt.exe",
        reuse_policy="focus_tracked_hwnd",
        supported_actions=("open", "type", "close"),
        safety_tier=2,
    ),
    DailyTaskSkill(
        key="taskmgr",
        kind="native_app",
        match_aliases=("task manager", "taskmgr"),
        exe="taskmgr.exe",
        reuse_policy="focus_tracked_hwnd",
        supported_actions=("open", "close"),
        safety_tier=3,
    ),
    DailyTaskSkill(
        key="settings",
        kind="native_app",
        match_aliases=("settings", "windows settings", "wifi settings", "bluetooth settings"),
        exe="ms-settings:",
        reuse_policy="focus_tracked_hwnd",
        supported_actions=("open", "close"),
        safety_tier=3,
    ),
    DailyTaskSkill(
        key="paint",
        kind="native_app",
        match_aliases=("paint", "mspaint"),
        exe="mspaint.exe",
        reuse_policy="focus_tracked_hwnd",
        supported_actions=("open", "close"),
        safety_tier=3,
    ),
    DailyTaskSkill(
        key="clock",
        kind="native_app",
        match_aliases=("clock", "timer", "alarm"),
        exe="ms-clock:",
        reuse_policy="focus_tracked_hwnd",
        supported_actions=("open", "close"),
        safety_tier=3,
    ),
    # 4. File & Window Operations
    DailyTaskSkill(
        key="file_ops",
        kind="file_ops",
        match_aliases=("downloads", "documents", "desktop", "create folder", "rename", "delete", "move"),
        reuse_policy="none",
        supported_actions=("open", "list", "create_folder", "create_file", "move", "delete"),
        safety_tier=2,
        verify_method="filesystem_check",
    ),
    # 5. OS Quick Controls
    DailyTaskSkill(
        key="os_control",
        kind="os_control",
        match_aliases=("volume", "mute", "unmute", "brightness", "screenshot", "lock screen", "minimize", "maximize"),
        reuse_policy="none",
        supported_actions=(
            "volume_up",
            "volume_down",
            "volume_set",
            "mute",
            "unmute",
            "media_play_pause",
            "media_next",
            "media_prev",
            "take_screenshot",
            "lock_screen",
            "minimize_window",
            "maximize_window",
        ),
        safety_tier=3,
        verify_method="os_ack",
    ),
)

_REPLACE_IN_TAB_RE = re.compile(
    r"^(?:open|play|watch|search(?:\s+for)?)\s+(.+?)\s+instead(?:\s+of\s+.+?)?(?:\s+in\s+(?:the\s+)?(?:same|existing|current)\s+(?:(youtube|yt|github|gmail|google|wikipedia)\s+)?tab)?$",
    re.IGNORECASE,
)


def extract_replace_query(command: str) -> tuple[str | None, str | None]:
    """Parse 'open munna bhai videos instead of avenger's doomsday trailer in the same youtube tab'.

    Returns (extracted_query, site_domain_hint) or (None, None).
    """
    cleaned = str(command or "").strip().strip(".!")
    m = _REPLACE_IN_TAB_RE.match(cleaned)
    if not m:
        return None, None
    raw_query = m.group(1).strip()
    site_hint = (m.group(2) or "").strip().lower()
    if not raw_query:
        return None, None
    site_map = {
        "youtube": "youtube.com",
        "yt": "youtube.com",
        "github": "github.com",
        "gmail": "mail.google.com",
        "google": "google.com",
        "wikipedia": "wikipedia.org",
    }
    domain = site_map.get(site_hint, "")
    if not domain:
        if re.search(r"\b(?:videos?|trailer|songs?|music|movie|gaming)\b", cleaned.lower()) or "youtube" in cleaned.lower():
            domain = "youtube.com"
    return raw_query, (domain or None)


def lookup_skill(query_or_alias: str) -> DailyTaskSkill | None:
    low = str(query_or_alias or "").strip().lower()
    if not low:
        return None
    for skill in DAILY_TASK_SKILLS:
        if skill.key == low or any(alias in low for alias in skill.match_aliases):
            return skill
    return None


def load_active_registry_summary(app_tab_registry: AppTabRegistry | None) -> str:
    """Build concise active app & tab context injected into every planner and Gemini Live turn."""
    if app_tab_registry is None:
        return ""
    return app_tab_registry.format_registry_summary()
