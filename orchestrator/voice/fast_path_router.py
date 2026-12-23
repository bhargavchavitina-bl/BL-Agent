"""Sub-10ms local fast-path router for volume, media, scroll, tab, window, and stop commands."""

from __future__ import annotations

import re
import time
from typing import TYPE_CHECKING, Any

from orchestrator.core.event_types import FastPathMatch, TaskStep, ToolCallRequest, normalize_stt_text
from orchestrator.security.permission_gate import EmitCallback

if TYPE_CHECKING:
    from orchestrator.executors.universal_executor import UniversalExecutor

_PUNCT_STRIP_RE = re.compile(r"^[\s,.!?]+|[\s,.!?]+$")
_COMPOUND_CONNECTOR_RE = re.compile(r"\b(?:and|then)\b", re.IGNORECASE)

_STOP_RE = re.compile(
    r"^(?:stop|halt|cancel|abort|freeze)(?:\s+(?:now|please|it|that|typing|dictation))?$",
    re.IGNORECASE,
)
_VOL_UP_RE = re.compile(
    r"^(?:(?:please|can you)\s+)?(?:(?:increase|raise|turn up|boost)\s+(?:the\s+)?volume(?:\s+by\s+(\d{1,3}))?|volume\s+up|louder)$",
    re.IGNORECASE,
)
_VOL_DOWN_RE = re.compile(
    r"^(?:(?:please|can you)\s+)?(?:(?:decrease|lower|turn down|reduce)\s+(?:the\s+)?volume(?:\s+by\s+(\d{1,3}))?|volume\s+down|quieter)$",
    re.IGNORECASE,
)
_VOL_SET_RE = re.compile(
    r"^(?:(?:please|can you)\s+)?(?:set\s+)?(?:the\s+)?volume\s+(?:to\s+|at\s+)?(\d{1,3})%?$",
    re.IGNORECASE,
)
_MUTE_RE = re.compile(
    r"^(?:(?:please|can you)\s+)?(?:mute(?:\s+(?:the\s+)?(?:audio|sound|volume|mic))?|silence)$",
    re.IGNORECASE,
)
_UNMUTE_RE = re.compile(
    r"^(?:(?:please|can you)\s+)?unmute(?:\s+(?:the\s+)?(?:audio|sound|volume))?$",
    re.IGNORECASE,
)
_MEDIA_PLAY_PAUSE_RE = re.compile(
    r"^(?:(?:please|can you)\s+)?(?:pause|play|resume|play\s*/?\s*pause)(?:\s+(?:the\s+)?(?:music|song|video|media|audio|playback))?$",
    re.IGNORECASE,
)
_MEDIA_NEXT_RE = re.compile(
    r"^(?:(?:please|can you)\s+)?(?:(?:next|skip)\s+(?:the\s+)?(?:song|track|video)|skip)$",
    re.IGNORECASE,
)
_MEDIA_PREV_RE = re.compile(
    r"^(?:(?:please|can you)\s+)?(?:previous|prev|last)\s+(?:the\s+)?(?:song|track|video)$",
    re.IGNORECASE,
)
_BRIGHTNESS_SET_RE = re.compile(
    r"^(?:(?:please|can you)\s+)?(?:set\s+)?(?:the\s+)?(?:screen\s+)?brightness\s+(?:to\s+|at\s+)?(\d{1,3})%?$",
    re.IGNORECASE,
)
_SCROLL_RE = re.compile(
    r"^(?:(?:please|can you)\s+)?scroll\s+(down|up)(?:\s+(?:the\s+)?page)?$",
    re.IGNORECASE,
)
_TAB_RE = re.compile(
    r"^(?:(?:please|can you)\s+)?(close|new|open\s+new|next|previous|prev)\s+(?:the\s+|this\s+|that\s+)?tab$",
    re.IGNORECASE,
)
_WINDOW_RE = re.compile(
    r"^(?:(?:please|can you)\s+)?(minimize|maximize|close|switch)\s+(?:the\s+|this\s+)?window$",
    re.IGNORECASE,
)
_SCREENSHOT_RE = re.compile(
    r"^(?:(?:please|can you)\s+)?(?:take\s+(?:a\s+)?)?screenshot$",
    re.IGNORECASE,
)
_SETTINGS_RE = re.compile(
    r"^(?:(?:please|can you)\s+)?open\s+(?:windows\s+)?settings$",
    re.IGNORECASE,
)


class FastPathRouter:
    """Matches single-intent local commands in <10ms without invoking an LLM."""

    def match(self, transcript: str) -> FastPathMatch | None:
        cleaned = _PUNCT_STRIP_RE.sub("", normalize_stt_text(transcript)).strip()
        if not cleaned:
            return None

        if _STOP_RE.match(cleaned):
            return FastPathMatch(intent="stop", executor="control", action="stop", raw_text=cleaned)

        if _COMPOUND_CONNECTOR_RE.search(cleaned):
            return None

        if m := _VOL_UP_RE.match(cleaned):
            step = int(m.group(1)) if m.group(1) else 10
            return FastPathMatch(
                intent="volume_up",
                executor="system",
                action="volume_up",
                params={"value": step},
                raw_text=cleaned,
            )

        if m := _VOL_DOWN_RE.match(cleaned):
            step = int(m.group(1)) if m.group(1) else 10
            return FastPathMatch(
                intent="volume_down",
                executor="system",
                action="volume_down",
                params={"value": step},
                raw_text=cleaned,
            )

        if m := _VOL_SET_RE.match(cleaned):
            level = max(0, min(100, int(m.group(1))))
            return FastPathMatch(
                intent="volume_set",
                executor="system",
                action="volume_set",
                params={"value": level},
                raw_text=cleaned,
            )

        if _MUTE_RE.match(cleaned):
            return FastPathMatch(intent="mute", executor="system", action="mute", raw_text=cleaned)

        if _UNMUTE_RE.match(cleaned):
            return FastPathMatch(intent="unmute", executor="system", action="unmute", raw_text=cleaned)

        if _MEDIA_PLAY_PAUSE_RE.match(cleaned):
            return FastPathMatch(
                intent="media_play_pause",
                executor="system",
                action="media_play_pause",
                raw_text=cleaned,
            )

        if _MEDIA_NEXT_RE.match(cleaned):
            return FastPathMatch(intent="media_next", executor="system", action="media_next", raw_text=cleaned)

        if _MEDIA_PREV_RE.match(cleaned):
            return FastPathMatch(intent="media_prev", executor="system", action="media_prev", raw_text=cleaned)

        if m := _BRIGHTNESS_SET_RE.match(cleaned):
            level = max(0, min(100, int(m.group(1))))
            return FastPathMatch(
                intent="brightness_set",
                executor="system",
                action="brightness_set",
                params={"value": level},
                raw_text=cleaned,
            )

        if m := _SCROLL_RE.match(cleaned):
            action = "scroll_down" if m.group(1).lower() == "down" else "scroll_up"
            return FastPathMatch(intent=action, executor="browser", action=action, raw_text=cleaned)

        if m := _TAB_RE.match(cleaned):
            verb = m.group(1).lower()
            action = (
                "close_tab"
                if "close" in verb
                else "new_tab"
                if "new" in verb
                else "next_tab"
                if "next" in verb
                else "prev_tab"
            )
            return FastPathMatch(intent=action, executor="browser", action=action, raw_text=cleaned)

        if m := _WINDOW_RE.match(cleaned):
            verb = m.group(1).lower()
            return FastPathMatch(
                intent=f"{verb}_window",
                executor="system",
                action=f"{verb}_window",
                raw_text=cleaned,
            )

        if _SCREENSHOT_RE.match(cleaned):
            return FastPathMatch(
                intent="take_screenshot",
                executor="system",
                action="take_screenshot",
                raw_text=cleaned,
            )

        if _SETTINGS_RE.match(cleaned):
            return FastPathMatch(
                intent="open_settings",
                executor="system",
                action="open_settings",
                raw_text=cleaned,
            )

        return None

    async def execute_match(
        self,
        match: FastPathMatch,
        executor: UniversalExecutor,
        *,
        emit: EmitCallback | None = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        if match.executor == "system":
            res = await executor.system_control(
                match.action,
                value=match.params.get("value"),
                emit=emit,
            )
            return {**res, "fast_path": True, "latency_ms": (time.perf_counter() - t0) * 1000.0}

        if match.executor == "browser":
            res = await executor.browser_task(action=match.action, emit=emit)
            return {**res, "fast_path": True, "latency_ms": (time.perf_counter() - t0) * 1000.0}

        raise ValueError(f"Unsupported fast-path executor: {match.executor}")


def _build_leave_letter(recipient: str, topic: str) -> tuple[str, str]:
    subject = "Leave Application" if "leave" in topic.lower() else f"Regarding: {topic.strip().capitalize()}"
    if "leave" in topic.lower():
        body = (
            "Dear Sir/Madam,\n\n"
            "I am writing to request leave due to personal reasons. "
            "I will ensure all pending tasks are updated and will remain reachable for urgent matters.\n\n"
            "Thank you for your understanding.\n\n"
            "Best regards,"
        )
    else:
        body = (
            "Hello,\n\n"
            f"I am writing regarding {topic.strip()}.\n\n"
            "Best regards,"
        )
    return subject, body


from orchestrator.core.target_resolver import detect_target_overrides
from orchestrator.core.workflow_memory import (
    ActiveTabContext,
    RecentContext,
    extract_domain,
    resolve_target_site,
)
from orchestrator.skills.daily_tasks import extract_replace_query

_NEW_TAB_RE = re.compile(
    r"\b(?:in\s+)?(?:a\s+|an\s+)?(?:new|another|separate)\s+(?:tab|window)\b",
    re.IGNORECASE,
)
_SAME_TAB_RE = re.compile(
    r"\b(?:in\s+)?(?:the\s+|this\s+)?(?:same|current|existing)\s+tab\b",
    re.IGNORECASE,
)


def _extract_context_fields(
    recent_context: RecentContext | dict[str, Any] | None,
    active_tab_context: ActiveTabContext | dict[str, Any] | None = None,
) -> tuple[str, str, str, str, bool]:
    """Return (last_domain, last_url, last_app, last_window_title, opened_by_agent)."""
    dom = ""
    url = ""
    app = ""
    title = ""
    opened_by_agent = False

    if isinstance(recent_context, RecentContext):
        dom = recent_context.last_domain.lower()
        url = recent_context.last_url
        app = recent_context.last_app.lower()
        title = recent_context.last_browser_window_title.lower()
    elif isinstance(recent_context, dict):
        dom = str(recent_context.get("last_domain") or "").lower()
        url = str(recent_context.get("last_url") or "")
        app = str(recent_context.get("last_app") or "").lower()
        title = str(recent_context.get("last_browser_window_title") or "").lower()

    if isinstance(active_tab_context, ActiveTabContext):
        if active_tab_context.last_domain:
            dom = active_tab_context.last_domain.lower()
        if active_tab_context.last_url:
            url = active_tab_context.last_url
        if active_tab_context.last_tab_title:
            title = active_tab_context.last_tab_title.lower()
        if active_tab_context.opened_by_agent:
            opened_by_agent = True
    elif isinstance(active_tab_context, dict):
        if active_tab_context.get("last_domain"):
            dom = str(active_tab_context["last_domain"]).lower()
        if active_tab_context.get("last_url"):
            url = str(active_tab_context["last_url"])
        if active_tab_context.get("last_tab_title"):
            title = str(active_tab_context["last_tab_title"]).lower()
        if active_tab_context.get("opened_by_agent"):
            opened_by_agent = True

    return dom, url, app, title, opened_by_agent


def _resolve_new_tab(
    text: str,
    target_site_or_url: str,
    recent_context: RecentContext | dict[str, Any] | None,
    active_tab_context: ActiveTabContext | dict[str, Any] | None = None,
) -> bool:
    """Reuse single agent tab by default; open new tab ONLY when user explicitly asks for one."""
    if _NEW_TAB_RE.search(text):
        return True
    if _SAME_TAB_RE.search(text):
        return False
    ctx_domain, _ctx_url, _ctx_app, ctx_title, opened_by_agent = _extract_context_fields(
        recent_context,
        active_tab_context,
    )
    if opened_by_agent:
        return False
    target_domain = extract_domain(target_site_or_url)
    if ctx_domain and target_domain and (
        ctx_domain == target_domain or ctx_domain.endswith(f".{target_domain}") or target_domain.endswith(f".{ctx_domain}")
    ):
        return False
    if target_site_or_url and ctx_title and target_site_or_url.split(".")[0].lower() in ctx_title:
        return False
    return False


def _strip_tab_qualifier(text: str) -> str:
    cleaned = _NEW_TAB_RE.sub("", text)
    cleaned = _SAME_TAB_RE.sub("", cleaned)
    return re.sub(r"\s+", " ", cleaned).strip(" ,.")


def fallback_plan_from_text(
    text: str,
    recent_context: RecentContext | dict[str, Any] | None = None,
    active_tab_context: ActiveTabContext | dict[str, Any] | None = None,
) -> list[ToolCallRequest]:
    """Deterministic multi-step local planner when Gemini API is offline or unavailable."""
    cleaned = normalize_stt_text(text)
    cleaned_no_tab = _strip_tab_qualifier(cleaned)
    low = cleaned_no_tab.lower()
    ctx_domain, _ctx_url, ctx_app, ctx_title, _opened = _extract_context_fields(
        recent_context,
        active_tab_context,
    )
    resolved_site, explicit_new_tab = resolve_target_site(cleaned, active_tab_context)
    on_youtube = (
        resolved_site == "youtube.com"
        or ctx_domain == "youtube.com"
        or "youtube" in ctx_title
        or ctx_app == "youtube"
    )

    # YouTube in-tab playback controls (check open YouTube tab even with empty active_tab_context!)
    if on_youtube and not explicit_new_tab:
        yt_control_map: list[tuple[str, str, str]] = [
            (r"^(?:pause)(?:\s+(?:the\s+)?video)?$", "pause_video", "Pause video"),
            (r"^(?:resume)(?:\s+(?:the\s+)?video)?$", "resume_video", "Resume video"),
            (r"^mute(?:\s+(?:the\s+)?video)$", "mute_video", "Mute video"),
            (r"^unmute(?:\s+(?:the\s+)?video)$", "unmute_video", "Unmute video"),
            (r"^(?:next\s+video|play\s+next\s+video)$", "next_video", "Next video"),
            (r"^(?:skip\s+(?:ahead|forward))$", "skip_forward", "Skip forward"),
            (r"^(?:skip\s+back(?:ward)?|rewind)$", "skip_back", "Skip back"),
            (r"^(?:fullscreen|full\s+screen)$", "fullscreen", "Toggle fullscreen"),
        ]
        for pat, action_name, desc in yt_control_map:
            if re.fullmatch(pat, low):
                return [
                    ToolCallRequest(
                        id=f"yt-{action_name}",
                        name="browser_task",
                        app_name="YouTube",
                        description=desc,
                        args={
                            "action": action_name,
                            "site": "youtube",
                            "new_tab": False,
                            "reuse_active_tab": True,
                        },
                    )
                ]

    # Multi-step in-page shopping / booking / add-to-cart / on-this-page goals -> ONE run_agent_loop call!
    if re.search(
        r"\b(?:on\s+this\s+page|fill\s+this\s+form|book\s+(?:a\s+|the\s+)?(?:flight|train|bus|hotel|movie|ticket|cab|table|appointment)|"
        r"(?:buy|order|shop|find)\s+.+?\s+under\s+(?:rs\.?|inr|₹|\$)?\s*\d|"
        r"(?:add|put)\s+.+?\s+(?:to|into|in)\s+(?:the\s+|my\s+)?(?:\w+\s+)?cart|add\s+to\s+cart|"
        r"search\s+(?:for\s+)?.+?\s+(?:and|then)\s+(?:add|buy|order|put))\b",
        cleaned,
        re.IGNORECASE,
    ):
        return [
            ToolCallRequest(
                id="agent-loop-goal",
                name="run_agent_loop",
                app_name="Flipkart" if "flipkart" in low else "Amazon" if "amazon" in low else "Browser",
                description=f"Multi-step plan: {cleaned}",
                args={"goal": cleaned},
            )
        ]

    # Two-step WhatsApp confirmation / cancel resume when a staged draft is waiting
    from orchestrator.adapters.whatsapp_sender import (
        discard_pending_whatsapp_draft,
        get_pending_whatsapp_draft,
    )

    pending_wa = get_pending_whatsapp_draft()
    if pending_wa is not None:
        if re.fullmatch(
            r"(?:yes|yeah|yep|yup|sure|ok|okay|confirm|go\s+ahead|send|send\s+it|send\s+the\s+message|yes\s*,?\s*send(?:\s+it|\s+the\s+message)?|please\s+send(?:\s+it|\s+the\s+message)?)",
            low,
        ):
            return [
                ToolCallRequest(
                    id="social-whatsapp-confirm",
                    name="social_message",
                    app_name="WhatsApp",
                    description=f"Send drafted WhatsApp message to {pending_wa.recipient}",
                    args={
                        "platform": "whatsapp",
                        "action": "send_file" if pending_wa.attachment_path else "send_text",
                        "recipient": pending_wa.recipient,
                        "text": pending_wa.text,
                        "file_path": pending_wa.attachment_path,
                        "confirmed": True,
                    },
                )
            ]
        if re.fullmatch(r"(?:no|nope|cancel|don'?t\s+send|do\s+not\s+send|never\s*mind|abort)", low):
            discard_pending_whatsapp_draft()
            return []

    # Social messaging & file/image sharing ("send hi to Rahul on whatsapp", "send latest screenshot to Priya on instagram")
    m_social = re.match(
        r"^(?:send|message|dm|text)\s+(?:(latest\s+screenshot|last\s+screenshot|.+?)\s+)?to\s+(.+?)\s+on\s+(whatsapp|instagram|facebook|twitter|x)(?:\s+with\s+caption\s+(.+))?$",
        cleaned,
        re.IGNORECASE,
    )
    if m_social:
        payload_text = (m_social.group(1) or "").strip()
        recipient = m_social.group(2).strip()
        soc_plat = m_social.group(3).strip().lower()
        caption = (m_social.group(4) or "").strip()
        is_media = bool(
            re.search(r"\b(?:screenshot|image|photo|pic|picture|file|pdf|doc|docx)\b|\.[a-z0-9]{2,5}$", payload_text, re.IGNORECASE)
        )
        action_name = (
            "send_media_with_caption" if (is_media and caption)
            else "send_image" if (is_media and re.search(r"\b(?:screenshot|image|photo|pic|picture)\b", payload_text, re.IGNORECASE))
            else "send_file" if is_media
            else "send_text"
        )
        return [
            ToolCallRequest(
                id=f"social-{soc_plat}",
                name="social_message",
                app_name=soc_plat.capitalize(),
                description=f"{action_name} to {recipient} on {soc_plat.capitalize()}",
                args={
                    "platform": soc_plat,
                    "action": action_name,
                    "recipient": recipient,
                    "text": "" if is_media else payload_text,
                    "file_path": payload_text if is_media else None,
                    "caption": caption,
                    "confirmed": False,
                },
            )
        ]

    # Document writer: "open notepad and write ...", "write ... in notepad", "write ... in word"
    m_doc_open_write = re.match(
        r"^(?:open|launch)\s+(notepad|microsoft\s+word|word)\s*,?\s+(?:and\s+)?write\s+(.+)$",
        cleaned,
        re.IGNORECASE,
    )
    if m_doc_open_write:
        doc_app = "word" if "word" in m_doc_open_write.group(1).lower() else "notepad"
        doc_text = m_doc_open_write.group(2).strip()
        return [
            ToolCallRequest(
                id=f"write-{doc_app}",
                name="write_document_text",
                app_name="Microsoft Word" if doc_app == "word" else "Notepad",
                description=f"Write text in {'Word' if doc_app == 'word' else 'Notepad'}",
                args={"app": doc_app, "content": doc_text, "mode": "append"},
            )
        ]

    # Strict video-intent routing: "open any video", "play any video", "play a video", "open a video"
    # ALWAYS routes strictly to youtube.com (NEVER google.com/search)!
    if (
        (
            re.fullmatch(
                r"(?:now\s+)?(?:open|play|watch|start)\s+(?:any|a|some|the\s+first|first|next|the|that|it|this|one)?\s*(?:music\s+)?(?:video|trailer|song|track|one)",
                low,
            )
            and "google" not in low
        )
        or (on_youtube and low in {"play it", "open it", "watch it", "start it"})
    ):
        desc_match = re.search(r"\b(trailer|song|track|video)\b", low)
        return [
            ToolCallRequest(
                id="ctx-yt-play",
                name="browser_task",
                app_name="YouTube",
                description="Play a video on YouTube",
                args={
                    "action": "play_first_video",
                    "action_intent": "search_and_play",
                    "site": "youtube",
                    "new_tab": explicit_new_tab,
                    "reuse_active_tab": not explicit_new_tab,
                    "target_description": desc_match.group(1) if desc_match else "first video",
                },
            )
        ]

    # Named tab close: "close youtube tab", "close github tab", "close gmail tab"
    # MUST run before generic blind Ctrl+W so the agent locates & verifies the named tab first!
    m_close_site = re.match(
        r"^(?:(?:please|can you)\s+)?close\s+(?:the\s+|this\s+|that\s+)?(youtube|yt|google|gmail|github|reddit|wikipedia|whatsapp|spotify|docs|drive|flipkart|flipcart|amazon|instagram|facebook|twitter|x|bing)\s+tab$",
        cleaned_no_tab,
        re.IGNORECASE,
    )
    if m_close_site:
        raw_site = m_close_site.group(1).strip().lower()
        site_norm = "youtube" if raw_site == "yt" else raw_site
        return [
            ToolCallRequest(
                id=f"close-site-{site_norm}",
                name="browser_task",
                app_name=site_norm.capitalize(),
                description=f"Close {site_norm} tab",
                args={"action": "close_tab", "site": site_norm},
            )
        ]

    # Replace-in-same-tab: "open munna bhai videos instead of avenger's doomsday trailer in the same youtube tab"
    # MUST run before generic m_open / m_play_watch / m_videos_topic!
    replace_query, replace_site_dom = extract_replace_query(cleaned)
    if replace_query:
        target_dom = replace_site_dom or (ctx_domain if ctx_domain else "youtube.com")
        site_label = "youtube" if target_dom == "youtube.com" else target_dom
        wants_play = bool(re.match(r"^(?:play|watch)\b", cleaned.lower()))
        return [
            ToolCallRequest(
                id="replace-in-tab",
                name="browser_task",
                app_name="YouTube" if target_dom == "youtube.com" else site_label.capitalize(),
                description=f"Open '{replace_query}' in the same {site_label} tab",
                args={
                    "action": "search",
                    "action_intent": "search_and_play" if (wants_play and target_dom == "youtube.com") else "search_only",
                    "site": site_label,
                    "query": replace_query,
                    "auto_play": wants_play and target_dom == "youtube.com",
                    "new_tab": False,
                    "reuse_active_tab": True,
                    "target_description": replace_query,
                },
            )
        ]

    # Compound "open <query> and play it" (e.g. "open salaar trailer and play it")
    m_open_query_play = re.match(
        r"^(?:open|search(?:\s+for)?)\s+(.+?)\s*,?\s+and\s+(?:play|watch)(?:\s+it)?$",
        cleaned_no_tab,
        re.IGNORECASE,
    )
    if m_open_query_play and not re.match(r"^(?:youtube|yt|google|github|gmail)$", m_open_query_play.group(1).strip(), re.IGNORECASE):
        yt_query = m_open_query_play.group(1).strip()
        return [
            ToolCallRequest(
                id="yt-open-query-play",
                name="browser_task",
                app_name="YouTube",
                description=f"Search YouTube for '{yt_query}' and play it",
                args={
                    "action": "search",
                    "action_intent": "search_and_play",
                    "site": "youtube",
                    "query": yt_query,
                    "auto_play": True,
                    "new_tab": explicit_new_tab,
                    "reuse_active_tab": not explicit_new_tab,
                    "target_description": yt_query,
                },
            )
        ]

    # Collapsed single-step "open youtube and play/watch <query>" -> ONE browser_task targeting ONE tab!
    # MUST run BEFORE generic m_videos_topic regex so "open youtube and play X video" parses cleanly!
    m_open_play = re.match(
        r"^(?:open|go to)\s+(youtube|yt)\s*,?\s*(?:and\s+)?(?:play|watch)\s+(.+)$",
        cleaned_no_tab,
        re.IGNORECASE,
    )
    if m_open_play:
        yt_query = m_open_play.group(2).strip()
        return [
            ToolCallRequest(
                id="yt-open-and-play",
                name="browser_task",
                app_name="YouTube",
                description=f"Open YouTube and play '{yt_query}'",
                args={
                    "action": "search",
                    "site": "youtube",
                    "query": yt_query,
                    "auto_play": True,
                    "new_tab": explicit_new_tab,
                    "reuse_active_tab": not explicit_new_tab,
                    "target_description": yt_query,
                },
            )
        ]

    # Route video queries ("play lo-fi music", "watch python tutorial", "funny cat videos") strictly to YouTube
    m_play_watch = re.match(r"^(?:play|watch)\s+(.+)$", cleaned_no_tab, re.IGNORECASE)
    if m_play_watch and not re.search(r"\b(?:spotify|vlc|netflix|prime|music\s+app)\b", low):
        yt_query = m_play_watch.group(1).strip()
        if yt_query.lower() not in {"music", "audio", "pause", "next", "previous"}:
            return [
                ToolCallRequest(
                    id="yt-play-query",
                    name="browser_task",
                    app_name="YouTube",
                    description=f"Search YouTube for '{yt_query}'",
                    args={
                        "action": "search",
                        "site": "youtube",
                        "query": yt_query,
                        "new_tab": explicit_new_tab,
                        "reuse_active_tab": not explicit_new_tab,
                    },
                )
            ]

    m_videos_topic = re.match(r"^(?:search\s+(?:for\s+)?)?(.+?\s+videos?)$", cleaned_no_tab, re.IGNORECASE)
    if m_videos_topic and "google" not in low:
        vid_query = m_videos_topic.group(1).strip()
        return [
            ToolCallRequest(
                id="yt-videos-query",
                name="browser_task",
                app_name="YouTube",
                description=f"Search YouTube for '{vid_query}'",
                args={
                    "action": "search",
                    "site": "youtube",
                    "query": vid_query,
                    "new_tab": explicit_new_tab,
                    "reuse_active_tab": not explicit_new_tab,
                },
            )
        ]

    m_email = re.search(
        r"(?:write|draft|compose|send)\s+(?:an?\s+)?(.+?)\s+to\s+([A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,})",
        cleaned,
        re.IGNORECASE,
    )
    if m_email:
        topic = m_email.group(1).strip()
        recipient = m_email.group(2).strip()
        subject, body = _build_leave_letter(recipient, topic)
        and_send = bool(re.search(r"\band\s+send(?:\s+it)?\b", low))
        steps = [
            TaskStep(
                tool="compose_email",
                app_name="Gmail",
                description=f"Draft email to {recipient}",
                args={
                    "to": recipient,
                    "subject": subject,
                    "body": body,
                    "send_immediately": False,
                },
            ).model_dump(),
        ]
        if and_send or low.startswith("send "):
            steps.append(
                TaskStep(
                    tool="app_ui_action",
                    app_name="Gmail",
                    description="Send email",
                    args={
                        "action": "hotkey",
                        "hotkey": "ctrl+enter",
                        "target_description": "Send",
                        "app_name": "Gmail",
                    },
                ).model_dump()
            )
        return [
            ToolCallRequest(
                id="seq-email",
                name="execute_task_sequence",
                args={"goal": cleaned, "steps": steps},
            )
        ]

    m_yt = re.match(
        r"^(?:open|go to)\s+(youtube|google|github)\s*,?\s*(?:and\s+)?search(?:\s+for)?\s+(.+)$",
        cleaned_no_tab,
        re.IGNORECASE,
    )
    if m_yt:
        site = m_yt.group(1).strip().lower()
        rest = m_yt.group(2).strip()
        clauses = [c.strip() for c in re.split(r",?\s+and\s+", rest, flags=re.IGNORECASE) if c.strip()]
        query = clauses[0]
        use_new_tab = _resolve_new_tab(cleaned, site, recent_context, active_tab_context)
        wants_play = site == "youtube" and any("play" in c.lower() for c in clauses[1:])
        wants_mute = any("mute" in c.lower() for c in clauses[1:])
        # Collapse single-site search (+ optional auto_play) into ONE browser_task!
        if not wants_mute:
            return [
                ToolCallRequest(
                    id="yt-single-search",
                    name="browser_task",
                    app_name=site.capitalize(),
                    description=f"Search {site} for '{query}'",
                    args={
                        "action": "search",
                        "site": site,
                        "query": query,
                        "auto_play": wants_play,
                        "new_tab": use_new_tab,
                        "reuse_active_tab": not use_new_tab,
                    },
                )
            ]
        steps: list[dict[str, Any]] = [
            TaskStep(
                tool="browser_task",
                app_name=site.capitalize(),
                description=f"Search {site} for '{query}'",
                args={
                    "action": "search",
                    "site": site,
                    "query": query,
                    "auto_play": wants_play,
                    "new_tab": use_new_tab,
                    "reuse_active_tab": not use_new_tab,
                },
            ).model_dump()
        ]
        for extra in clauses[1:]:
            if "mute" in extra.lower():
                steps.append(
                    TaskStep(
                        tool="system_control",
                        app_name="System",
                        description="Mute audio",
                        args={"action": "mute"},
                    ).model_dump()
                )
        return [
            ToolCallRequest(
                id="seq-web",
                name="execute_task_sequence",
                args={"goal": cleaned, "steps": steps},
            )
        ]

    m_vscode = re.match(
        r"^(?:open|launch)\s+(?:vs\s*code|vscode|visual studio code)\s*,?\s*(?:and\s+)?open\s+(?:the\s+)?terminal\s*,?\s*(?:and\s+)?run\s+(.+)$",
        cleaned,
        re.IGNORECASE,
    )
    if m_vscode:
        cmd_text = m_vscode.group(1).strip()
        steps = [
            TaskStep(
                tool="launch_or_focus_app",
                app_name="Visual Studio Code",
                description="Open VS Code",
                args={"app_name": "VS Code"},
            ).model_dump(),
            TaskStep(
                tool="app_ui_action",
                app_name="Visual Studio Code",
                description="Open integrated terminal",
                args={"action": "hotkey", "hotkey": "ctrl+`", "app_name": "VS Code"},
            ).model_dump(),
            TaskStep(
                tool="app_ui_action",
                app_name="Visual Studio Code",
                description=f"Run '{cmd_text}'",
                args={"action": "type", "text": cmd_text, "enter_after": True, "app_name": "VS Code"},
            ).model_dump(),
        ]
        return [
            ToolCallRequest(
                id="seq-vscode",
                name="execute_task_sequence",
                args={"goal": cleaned, "steps": steps},
            )
        ]

    m_gpay = re.match(
        r"^(?:open|launch)\s+(google pay|gpay|phonepe|paytm|paypal|bitwarden)\s*,?\s+and\s+(.+)$",
        cleaned,
        re.IGNORECASE,
    )
    if m_gpay:
        app_target = m_gpay.group(1).strip()
        follow = m_gpay.group(2).strip()
        steps = [
            TaskStep(
                tool="launch_or_focus_app",
                app_name=app_target,
                description=f"Open {app_target}",
                args={"app_name": app_target},
            ).model_dump(),
            TaskStep(
                tool="app_ui_action",
                app_name=app_target,
                description=follow,
                args={"action": "click", "target_description": follow, "app_name": app_target},
            ).model_dump(),
        ]
        return [
            ToolCallRequest(
                id="seq-restricted",
                name="execute_task_sequence",
                args={"goal": cleaned, "steps": steps},
            )
        ]

    if low in {"send it", "send email", "send the email", "send mail", "send the mail"}:
        return [
            ToolCallRequest(
                id="local-send-1",
                name="app_ui_action",
                app_name="Gmail",
                description="Send active email",
                args={"action": "hotkey", "hotkey": "ctrl+enter", "target_description": "Send", "app_name": "Gmail"},
            )
        ]

    m_search = re.match(
        r"^search(?:\s+(?:on\s+)?(youtube|google|github|gmail))?\s+(?:for\s+)?(.+)$",
        cleaned_no_tab,
        re.IGNORECASE,
    )
    if m_search:
        explicit_site = (m_search.group(1) or "").strip().lower()
        query = m_search.group(2).strip()
        inferred_site = explicit_site
        if not inferred_site:
            if on_youtube or re.search(r"\bvideos?\b", query.lower()):
                inferred_site = "youtube"
            elif ctx_domain == "github.com":
                inferred_site = "github"
            elif ctx_domain == "mail.google.com":
                inferred_site = "gmail"
            elif ctx_domain and ctx_domain != "google.com":
                inferred_site = ctx_domain
            else:
                inferred_site = "google"
        use_new_tab = _resolve_new_tab(cleaned, inferred_site, recent_context, active_tab_context)
        return [
            ToolCallRequest(
                id="local-1",
                name="browser_task",
                app_name=inferred_site.capitalize(),
                args={
                    "action": "search",
                    "site": inferred_site,
                    "query": query,
                    "new_tab": use_new_tab,
                    "reuse_active_tab": not use_new_tab,
                },
            )
        ]

    m_folder_open = re.match(
        r"^open\s+(downloads|documents|desktop|pictures|music|videos)(?:\s+folder)?$",
        low,
    )
    if m_folder_open:
        return [
            ToolCallRequest(
                id="local-1",
                name="file_task",
                app_name="File Explorer",
                args={"action": "open", "path": m_folder_open.group(1)},
            )
        ]

    m_mkdir = re.match(r"^(?:create|make)\s+(?:a\s+)?folder\s+(?:named\s+|called\s+)?(.+)$", cleaned, re.IGNORECASE)
    if m_mkdir:
        return [
            ToolCallRequest(
                id="local-1",
                name="file_task",
                app_name="File Explorer",
                args={"action": "create_folder", "path": f"desktop/{m_mkdir.group(1).strip()}"},
            )
        ]

    m_delete = re.match(r"^(?:delete|remove)\s+(?:files?\s+(?:in\s+)?)?(.+)$", cleaned, re.IGNORECASE)
    if m_delete:
        return [
            ToolCallRequest(
                id="local-1",
                name="file_task",
                app_name="File Explorer",
                args={"action": "delete", "path": m_delete.group(1).strip()},
            )
        ]

    if re.search(r"\bstart\s+dictation\b|\bdictate\b", low):
        return [ToolCallRequest(id="local-1", name="dictate_text", args={})]

    shortcut_aliases = {
        "copy": "ctrl+c",
        "paste": "ctrl+v",
        "save": "ctrl+s",
        "undo": "ctrl+z",
        "select all": "ctrl+a",
    }
    if low in shortcut_aliases:
        return [
            ToolCallRequest(
                id="local-1",
                name="app_ui_action",
                args={"action": "hotkey", "hotkey": shortcut_aliases[low]},
            )
        ]

    if low in {"lock screen", "lock computer", "lock pc"}:
        return [ToolCallRequest(id="local-1", name="system_control", args={"action": "lock_screen"})]

    m_open = re.match(r"^(?:open|launch|focus|switch to|start)\s+(.+)$", cleaned_no_tab, re.IGNORECASE)
    if m_open:
        raw_target = m_open.group(1).strip()
        force_native, force_web, _ = detect_target_overrides(cleaned)
        target = re.sub(
            r"\b(?:not\s+in\s+(?:a\s+|the\s+)?(?:web\s*)?(?:browser|webbrowser)|in\s+(?:a\s+|the\s+)?(?:web\s*)?(?:browser|webbrowser)|desktop\s+app|native\s+app|web\s+version|web\s+app|in\s+edge|in\s+chrome|in\s+firefox|in\s+brave)\b",
            "",
            raw_target,
            flags=re.IGNORECASE,
        ).strip(" ,.-")
        low_target = target.lower()
        if not force_native and (
            low_target in {"youtube", "google", "gmail", "github", "reddit", "wikipedia"}
            or "." in low_target
            or (force_web and low_target in {"whatsapp", "instagram", "facebook", "twitter", "x", "spotify", "discord", "telegram", "slack", "notion"})
        ):
            use_new_tab = _resolve_new_tab(cleaned, low_target, recent_context, active_tab_context)
            site_arg = (
                "web.whatsapp.com" if low_target == "whatsapp"
                else "instagram.com" if low_target == "instagram"
                else "facebook.com" if low_target == "facebook"
                else "x.com" if low_target in {"twitter", "x"}
                else "open.spotify.com" if low_target == "spotify"
                else target
            )
            return [
                ToolCallRequest(
                    id="local-1",
                    name="browser_task",
                    app_name=target.capitalize(),
                    args={
                        "action": "navigate",
                        "action_intent": "open_only",
                        "site": site_arg,
                        "new_tab": use_new_tab,
                        "reuse_active_tab": not use_new_tab,
                    },
                )
            ]
        return [
            ToolCallRequest(
                id="local-1",
                name="launch_or_focus_app",
                app_name=target or raw_target,
                args={"app_name": target or raw_target},
            )
        ]

    m_type = re.match(r"^type\s+(.+)$", cleaned, re.IGNORECASE)
    if m_type:
        return [
            ToolCallRequest(
                id="local-1",
                name="dictate_text",
                args={"text": m_type.group(1)},
            )
        ]

    return []
