"""Pydantic v2 event, state, UI snapshot, workflow, permission, and tool schemas."""

from __future__ import annotations

import re
import time
import urllib.parse
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field

_STT_REPLACEMENTS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bg[\s-]+mail\b", re.IGNORECASE), "gmail"),
    (re.compile(r"\byou[\s-]+tube\b", re.IGNORECASE), "youtube"),
    (re.compile(r"\bv\.?\s*s\.?\s+code\b", re.IGNORECASE), "vscode"),
    (re.compile(r"\bg[\s-]+pay\b", re.IGNORECASE), "gpay"),
    (re.compile(r"\bwhat'?s[\s-]+app\b", re.IGNORECASE), "whatsapp"),
    (re.compile(r"\bnote[\s-]+pad\b", re.IGNORECASE), "notepad"),
    (re.compile(r"\binsta\b", re.IGNORECASE), "instagram"),
    (re.compile(r"\bfb\b", re.IGNORECASE), "facebook"),
    (re.compile(r"\bms\s+word\b", re.IGNORECASE), "microsoft word"),
    (re.compile(r"\bflip[\s-]*cart\b", re.IGNORECASE), "flipkart"),
    (re.compile(r"\bamzon\b", re.IGNORECASE), "amazon"),
]


def normalize_stt_text(text: str) -> str:
    """Normalize common speech-to-text spacing/hyphenation artifacts before routing."""
    out = text.strip()
    for pattern, repl in _STT_REPLACEMENTS:
        out = pattern.sub(repl, out)
    return out


def build_gmail_compose_url(to: str, subject: str, body: str) -> str:
    """Build a pre-filled Gmail compose URL."""
    q_to = urllib.parse.quote(to.strip(), safe="@.")
    q_su = urllib.parse.quote(subject.strip(), safe="")
    q_body = urllib.parse.quote(body.strip(), safe="")
    return f"https://mail.google.com/mail/?view=cm&fs=1&to={q_to}&su={q_su}&body={q_body}"


def build_navigation_url(
    url: str | None = None,
    query: str | None = None,
    site: str | None = None,
) -> str:
    """Resolve a target URL from explicit URL, site name, and optional search query."""
    if url:
        cleaned = url.strip()
        if not cleaned.startswith(("http://", "https://", "about:", "file://")):
            return f"https://{cleaned}"
        return cleaned

    site_key = (site or "").strip().lower()
    encoded_q = urllib.parse.quote_plus(query.strip()) if query else ""

    if site_key in {"flipkart", "flipcart", "fk", "flipkart.com"}:
        return (
            f"https://www.flipkart.com/search?q={encoded_q}&marketplace=FLIPKART"
            if encoded_q
            else "https://www.flipkart.com/"
        )
    if site_key in {"amazon", "amzon", "amazon.in", "amazon.com"}:
        return (
            f"https://www.amazon.in/s?k={encoded_q}"
            if encoded_q
            else "https://www.amazon.in/"
        )
    if site_key in {"myntra", "myntra.com"}:
        return (
            f"https://www.myntra.com/{urllib.parse.quote(query.strip().replace(' ', '-'))}"
            if encoded_q
            else "https://www.myntra.com/"
        )
    if site_key in {"meesho", "meesho.com"}:
        return (
            f"https://www.meesho.com/search?q={encoded_q}"
            if encoded_q
            else "https://www.meesho.com/"
        )
    if site_key in {"swiggy", "swiggy.com"}:
        return (
            f"https://www.swiggy.com/search?query={encoded_q}"
            if encoded_q
            else "https://www.swiggy.com/"
        )
    if site_key in {"zomato", "zomato.com"}:
        return (
            f"https://www.zomato.com/search?q={encoded_q}"
            if encoded_q
            else "https://www.zomato.com/"
        )
    if site_key in {"wikipedia", "wiki", "wikipedia.org"}:
        return (
            f"https://en.wikipedia.org/wiki/Special:Search?search={encoded_q}"
            if encoded_q
            else "https://www.wikipedia.org/"
        )
    if site_key in {"youtube", "yt", "you tube", "youtube.com"}:
        return (
            f"https://www.youtube.com/results?search_query={encoded_q}"
            if encoded_q
            else "https://www.youtube.com/"
        )
    if site_key in {"gmail", "mail"}:
        return (
            f"https://mail.google.com/mail/u/0/#search/{encoded_q}"
            if encoded_q
            else "https://mail.google.com/mail/u/0/#inbox?compose=new"
            if query == "compose"
            else "https://mail.google.com"
        )
    if site_key == "github":
        return (
            f"https://github.com/search?q={encoded_q}"
            if encoded_q
            else "https://github.com"
        )
    if site_key in {"google pay", "gpay"}:
        return "https://pay.google.com"
    if site_key == "google":
        return (
            f"https://www.google.com/search?q={encoded_q}"
            if encoded_q
            else "https://www.google.com"
        )
    if not site_key:
        if encoded_q:
            return f"https://www.google.com/search?q={encoded_q}"
        raise ValueError("Cannot build navigation URL without an explicit url, site, or query.")

    domain = site_key if "." in site_key else f"{site_key}.com"
    if encoded_q:
        return f"https://www.google.com/search?q=site:{urllib.parse.quote_plus(domain)}+{encoded_q}"
    return f"https://{domain}"


class AgentMode(str, Enum):
    """Operational states shared between orchestrator and desktop HUD."""

    IDLE = "IDLE"
    LISTENING = "LISTENING"
    EXECUTING = "EXECUTING"
    AWAITING_PERMISSION = "AWAITING_PERMISSION"
    DICTATING = "DICTATING"
    STOPPED = "STOPPED"


class ClientMessageType(str, Enum):
    """Inbound WebSocket message types sent by the client HUD."""

    START_LISTENING = "START_LISTENING"
    STOP_LISTENING = "STOP_LISTENING"
    STOP = "STOP"
    AUDIO_PCM = "AUDIO_PCM"
    TRANSCRIPT_PARTIAL = "TRANSCRIPT_PARTIAL"
    TRANSCRIPT_FINAL = "TRANSCRIPT_FINAL"
    TEXT_COMMAND = "TEXT_COMMAND"
    SET_API_KEY = "set_api_key"
    PAIR_SESSION = "pair_session"
    PERMISSION_RESPONSE = "permission_response"
    GUARDRAILS_UPDATE = "guardrails_update"
    WORKFLOW_MEMORY_LIST = "workflows_list"
    WORKFLOW_MEMORY_CLEAR = "workflows_clear"
    LOCAL_BRIDGE_STATUS = "LOCAL_BRIDGE_STATUS"
    LOCAL_BRIDGE_RESPONSE = "LOCAL_BRIDGE_RESPONSE"
    PING = "PING"


class ServerMessageType(str, Enum):
    """Outbound WebSocket event types sent to the client HUD."""

    STATE_CHANGE = "STATE_CHANGE"
    TELEMETRY = "TELEMETRY"
    TTS_AUDIO = "TTS_AUDIO"
    TTS_TURN_COMPLETE = "TTS_TURN_COMPLETE"
    TTS_FLUSH = "TTS_FLUSH"
    TRANSCRIPT = "TRANSCRIPT"
    WORKFLOW_START = "WORKFLOW_START"
    WORKFLOW_COMPLETE = "WORKFLOW_COMPLETE"
    TOOL_CALL = "TOOL_CALL"
    TOOL_RESULT = "TOOL_RESULT"
    FAST_PATH_EXECUTED = "FAST_PATH_EXECUTED"
    PERMISSION_REQUIRED = "permission_required"
    PERMISSION_RESOLVED = "permission_resolved"
    CLIENT_WEB_ACTION = "client_web_action"
    CLIENT_BRIDGE_REQUEST = "CLIENT_BRIDGE_REQUEST"
    GUARDRAILS_STATE = "guardrails_state"
    WORKFLOW_MEMORY = "workflows_state"
    ABORTED = "ABORTED"
    ERROR = "ERROR"
    PONG = "PONG"


class InboundMessage(BaseModel):
    """Typed schema for JSON messages arriving from the client."""

    type: str
    timestamp_ms: float = Field(default_factory=lambda: time.time() * 1000.0)
    text: str | None = None
    pcm_b64: str | None = None
    sample_rate: int = 16000
    seq: int | None = None
    reason: str | None = None
    request_id: str | None = None
    approved: bool | None = None
    allow_for_session: bool = False
    rules: list[Any] | None = None
    api_key: str | None = None
    pair_code: str | None = None
    connected: bool | None = None
    indexed_apps: int | None = None
    platform: str | None = None
    capabilities: dict[str, Any] | None = None
    bridge_payload: dict[str, Any] | None = None


class OutboundMessage(BaseModel):
    """Typed schema for JSON messages pushed to the client."""

    type: str
    mode: AgentMode | None = None
    timestamp_ms: float = Field(default_factory=lambda: time.time() * 1000.0)
    text: str | None = None
    speaker: Literal["user", "assistant", "system"] | None = None
    is_final: bool = True
    audio_b64: str | None = None
    sample_rate: int = 24000
    turn_id: int | None = None
    workflow_id: str | None = None
    goal: str | None = None
    step_index: int | None = None
    total_steps: int | None = None
    app_name: str | None = None
    action_preview: str | None = None
    tool_name: str | None = None
    tool_args: dict[str, Any] | None = None
    args: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    latency_ms: float | None = None
    detail: str | None = None
    request_id: str | None = None
    category: str | None = None
    reason: str | None = None
    approved: bool | None = None
    rules: list[Any] | None = None
    telemetry: dict[str, Any] | None = None
    url: str | None = None
    action_type: str | None = None
    action_label: str | None = None
    action_url: str | None = None
    layer: str | None = None
    verified: bool | None = None
    action_class: str | None = None
    script_preview: str | None = None
    risk_summary: str | None = None
    execution_history: list[dict[str, Any]] | None = None
    saved_workflows: list[dict[str, Any]] | None = None
    bridge_payload: dict[str, Any] | None = None


class TaskStep(BaseModel):
    """Single step inside an ordered multi-step workflow."""

    id: str | None = None
    tool: str
    args: dict[str, Any] = Field(default_factory=dict)
    app_name: str | None = None
    description: str | None = None


class ToolCallRequest(BaseModel):
    """Normalized representation of a composable tool invocation."""

    id: str = ""
    name: str
    args: dict[str, Any] = Field(default_factory=dict)
    app_name: str | None = None
    description: str | None = None


class ToolResult(BaseModel):
    """Execution outcome returned to the orchestrator and Gemini Live session."""

    id: str = ""
    name: str
    success: bool
    message: str
    data: dict[str, Any] = Field(default_factory=dict)
    aborted: bool = False
    denied: bool = False
    duration_ms: float = 0.0
    step_index: int | None = None
    total_steps: int | None = None
    workflow_id: str | None = None
    layer: str | None = None
    verified: bool | None = None


class AppEntry(BaseModel):
    """Indexed desktop application entry for sub-10ms fuzzy matching."""

    name: str
    normalized_name: str
    launch_target: str
    launch_type: Literal["lnk", "exe", "uwp", "uri", "custom"] = "exe"
    source: str = "start_menu"
    aliases: list[str] = Field(default_factory=list)
    process_hint: str | None = None


class UINode(BaseModel):
    """Pruned interactive accessibility node from browser DOM or Windows UIA."""

    name: str
    role: str
    control_id: str | None = None
    value: str | None = None
    focused: bool = False
    enabled: bool = True
    bounds: tuple[int, int, int, int] | None = None
    source: Literal["browser", "desktop"] = "desktop"


class UITreeSnapshot(BaseModel):
    """Compact accessibility snapshot of the currently focused window/page."""

    window_title: str = ""
    process_name: str = ""
    is_browser: bool = False
    nodes: list[UINode] = Field(default_factory=list)
    captured_at_ms: float = Field(default_factory=lambda: time.time() * 1000.0)


class FastPathMatch(BaseModel):
    """Deterministic sub-10ms local fast-path match result."""

    intent: str
    executor: Literal["system", "browser", "control"]
    action: str
    params: dict[str, Any] = Field(default_factory=dict)
    raw_text: str = ""
