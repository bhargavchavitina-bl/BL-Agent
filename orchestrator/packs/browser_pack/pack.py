"""Phase 1 Browser Pack wrapping direct search URLs, protected-tab reuse, and in-tab DOM/UIA loops."""

from __future__ import annotations

import logging
import re
from typing import Any, Awaitable, Callable

from orchestrator.core.app_tab_registry import AppTabRegistry
from orchestrator.core.event_types import build_navigation_url
from orchestrator.core.workflow_memory import (
    browser_display_name,
    extract_domain,
    is_protected_app_tab,
    match_tab_to_site,
)
from orchestrator.engine.agent_loop import build_runtime_agent_loop_runner
from orchestrator.packs.browser_pack.cdp_discovery import (
    CDP_HELP_HINT,
    ManagedBrowserSession,
    discover_cdp_endpoint,
    discover_cdp_endpoint_detailed,
    is_managed_browser_disabled,
)
from orchestrator.supervisor.artifact_bus import ArtifactBus
from orchestrator.supervisor.env_caps import format_install_hint
from orchestrator.supervisor.envelope import TaskEnvelope
from orchestrator.supervisor.router import CapabilityRouter

logger = logging.getLogger(__name__)

_EXPLICIT_NEW_TAB_RE = re.compile(
    r"\b(?:new\s+tab|another\s+tab|separate\s+tab|new\s+window)\b",
    re.IGNORECASE,
)
_CLAUSE_SPLIT_RE = re.compile(
    r"\s*[,;]\s*(?=(?:click|select|choose|pick|tap|open|add|put|buy|order|play|pause|scroll|verify|check|press|type|enter|then|if\s+available)\b)",
    re.IGNORECASE,
)
_LEADING_SITE_NAMES = r"(?:flipkart|flipcart|fk|amazon|amzon|youtube|yt|myntra|meesho|swiggy|zomato|github|wikipedia)"
_LEADING_ACTION_RE = re.compile(
    rf"^(?:please\s+)?(?:"
    rf"(?:open|go\s+to|visit|launch)\s+(?:the\s+)?{_LEADING_SITE_NAMES}\s+(?:and\s+)?|"
    rf"(?:on|in)\s+(?:the\s+)?{_LEADING_SITE_NAMES}\s*[,:]?\s*|"
    rf"{_LEADING_SITE_NAMES}\s*[,:]\s*|"
    rf"search\s+(?:for\s+|on\s+{_LEADING_SITE_NAMES}\s+(?:for\s+)?)?|"
    rf"find\s+|look\s+up\s+|show\s+(?:me\s+)?|add\s+|put\s+|buy\s+|order\s+|play\s+|open\s+"
    rf")",
    re.IGNORECASE,
)
_TRAILING_CLAUSE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\s+\bon\s+the\s+current\b.*$", re.IGNORECASE),
    re.compile(r"\s+\bin\s+the\s+same\b.*$", re.IGNORECASE),
    re.compile(r"\s+\bon\s+(?:this|the)\s+(?:page|tab|screen|site|website)\b.*$", re.IGNORECASE),
    re.compile(r"\s+\band\s+(?:click|select|choose|pick|add|put|buy|order|play|verify|open)\b.*$", re.IGNORECASE),
    re.compile(r"\s+\bif\s+available\b.*$", re.IGNORECASE),
    re.compile(rf"\s+(?:on|in|into|from|to)\s+(?:the\s+|my\s+)?{_LEADING_SITE_NAMES}(?:\s+(?:search\s+)?(?:page|site|tab|cart))?\s*$", re.IGNORECASE),
    re.compile(rf"\s+(?:to|into|in)\s+(?:the\s+|my\s+)?(?:{_LEADING_SITE_NAMES}\s+)?cart\s*$", re.IGNORECASE),
    re.compile(r"\s+\b(?:variant|option|listing|product)\s*$", re.IGNORECASE),
)


def extract_clean_search_query(raw_text: str | None, site: str | None = None) -> str:
    """Extract ONLY the clean product/search phrase (strip instruction prose & action clauses)."""
    text = str(raw_text or "").strip()
    if not text:
        return ""
    # 1. Cut off comma/semicolon-separated imperative follow-up instructions first
    text = _CLAUSE_SPLIT_RE.split(text, maxsplit=1)[0].strip(" ,.;")
    # 2. Strip leading verb phrase and trailing site/instruction clauses (iteratively)
    for _ in range(5):
        prev = text
        text = _LEADING_ACTION_RE.sub("", text).strip(" ,.;")
        for pat in _TRAILING_CLAUSE_RES:
            text = pat.sub("", text).strip(" ,.;")
        if text == prev:
            break
    # 3. Also strip standalone site name suffix when passed explicitly
    if site:
        site_low = str(site).strip().lower().replace(".com", "").replace(".in", "")
        if site_low:
            text = re.sub(rf"\s+(?:on|in|from)\s+{re.escape(site_low)}\b.*$", "", text, flags=re.IGNORECASE).strip()
    return re.sub(r"\s+", " ", text).strip(" ,.;")


def _has_explicit_new_tab(utterance: str) -> bool:
    return bool(_EXPLICIT_NEW_TAB_RE.search(str(utterance or "")))


class BrowserPack:
    """Consolidates browser.* capabilities onto CapabilityRouter with fail-closed HUD protection."""

    PACK_NAME = "browser_pack"

    def __init__(
        self,
        *,
        executor: Any = None,
        agent_loop_runner: Callable[..., Awaitable[Any]] | None = None,
        artifact_bus: ArtifactBus | None = None,
        app_tab_registry: AppTabRegistry | None = None,
        managed_browser: ManagedBrowserSession | None = None,
    ) -> None:
        self.executor = executor
        self.artifact_bus = artifact_bus
        self.managed_browser = managed_browser or ManagedBrowserSession()
        self.app_tab_registry = app_tab_registry or (
            getattr(executor, "app_tab_registry", None) if executor is not None else AppTabRegistry()
        )
        if agent_loop_runner is not None:
            self.agent_loop_runner = agent_loop_runner
        elif executor is not None:
            self.agent_loop_runner = build_runtime_agent_loop_runner(executor)
        else:
            self.agent_loop_runner = None

    def register(self, router: CapabilityRouter) -> None:
        router.register("browser.navigate", self.PACK_NAME, self.navigate)
        router.register("browser.search", self.PACK_NAME, self.search)
        router.register("browser.play_video", self.PACK_NAME, self.play_video)
        router.register("browser.close_tab", self.PACK_NAME, self.close_tab)
        router.register("browser.list_tabs", self.PACK_NAME, self.list_tabs)
        if self.agent_loop_runner is not None:
            router.register("browser.run_loop", self.PACK_NAME, self.run_loop)

    def attach_runner(self, router: CapabilityRouter, runner: Callable[..., Awaitable[Any]] | None) -> None:
        self.agent_loop_runner = runner
        if runner is not None:
            router.register("browser.run_loop", self.PACK_NAME, self.run_loop)

    @staticmethod
    def resolve_direct_url(
        *,
        site: str | None = None,
        url: str | None = None,
        query: str | None = None,
        action_intent: str | None = None,
    ) -> str:
        """Build direct site/search URLs (never rewriting known sites to google.com/search?q=site:)."""
        intent = str(action_intent or "").strip().lower()
        site_dom = extract_domain(site or "") or extract_domain(url or "")
        # Plain "open youtube" must ALWAYS open the clean homepage with no search query or video ID
        if intent == "open_only" and site_dom == "youtube.com":
            return "https://www.youtube.com/"
        cleaned_query = (
            None
            if intent == "open_only"
            else (extract_clean_search_query(query, site=site) or None if query else None)
        )
        return build_navigation_url(url=url, query=cleaned_query, site=site)

    async def navigate(
        self,
        *,
        job_id: str,
        site: str | None = None,
        url: str | None = None,
        query: str | None = None,
        action_intent: str | None = None,
        new_tab: bool = False,
        raw_utterance: str = "",
        session_id: str = "",
        emit: Any = None,
        **_kwargs: Any,
    ) -> TaskEnvelope:
        target_url = self.resolve_direct_url(
            site=site,
            url=url,
            query=query,
            action_intent=action_intent,
        )
        # Never honor hallucinated new_tab=True unless raw user utterance requested it
        allow_new_tab = bool(new_tab) and _has_explicit_new_tab(raw_utterance)

        if self.executor is None:
            return TaskEnvelope(
                job_id=job_id,
                capability="browser.navigate",
                status="blocked",
                verified=False,
                evidence={"url": target_url, "explicit_new_tab": allow_new_tab},
                error="Browser executor is unavailable in this runtime.",
                summary=f"Resolved direct URL {target_url}, but no local browser executor is attached.",
            )

        raw = await self.executor.browser_task(
            action="navigate",
            url=target_url if not query or action_intent == "open_only" else None,
            query=None if action_intent == "open_only" else query,
            site=site,
            new_tab=allow_new_tab,
            reuse_active_tab=not allow_new_tab,
            action_intent=action_intent,
            raw_utterance=raw_utterance,
            emit=emit,
            skip_permission=True,
        )
        env = TaskEnvelope.from_legacy_result("browser.navigate", raw, job_id=job_id)
        env.evidence.setdefault("resolved_url", target_url)
        env.evidence["explicit_new_tab"] = allow_new_tab
        if session_id and self.artifact_bus and env.evidence.get("verified_url"):
            art = self.artifact_bus.register(
                session_id,
                "browser_page",
                str(env.evidence.get("verified_title") or target_url),
                str(env.evidence["verified_url"]),
                metadata={"browser": str(env.evidence.get("browser_or_app") or "")},
            )
            env.artifacts.append({"id": art["id"], "kind": art["kind"], "label": art["label"], "ref": art["ref"]})
        return env

    async def search(
        self,
        *,
        job_id: str,
        site: str | None = None,
        query: str = "",
        new_tab: bool = False,
        raw_utterance: str = "",
        session_id: str = "",
        emit: Any = None,
        **_kwargs: Any,
    ) -> TaskEnvelope:
        target_url = self.resolve_direct_url(site=site, query=query, action_intent="search_only")
        allow_new_tab = bool(new_tab) and _has_explicit_new_tab(raw_utterance)
        if self.executor is None:
            return TaskEnvelope(
                job_id=job_id,
                capability="browser.search",
                status="blocked",
                verified=False,
                evidence={"url": target_url, "query": query},
                error="Browser executor is unavailable in this runtime.",
                summary=f"Resolved direct search URL {target_url}, but no local browser executor is attached.",
            )
        raw = await self.executor.browser_task(
            action="search",
            site=site,
            query=query,
            new_tab=allow_new_tab,
            reuse_active_tab=not allow_new_tab,
            action_intent="search_only",
            raw_utterance=raw_utterance,
            emit=emit,
            skip_permission=True,
        )
        env = TaskEnvelope.from_legacy_result("browser.search", raw, job_id=job_id)
        env.evidence.setdefault("resolved_url", target_url)
        env.evidence["explicit_new_tab"] = allow_new_tab
        if session_id and self.artifact_bus and env.evidence.get("verified_url"):
            art = self.artifact_bus.register(
                session_id,
                "browser_page",
                str(env.evidence.get("verified_title") or query or target_url),
                str(env.evidence["verified_url"]),
            )
            env.artifacts.append({"id": art["id"], "kind": art["kind"], "label": art["label"], "ref": art["ref"]})
        return env

    async def play_video(
        self,
        *,
        job_id: str,
        site: str = "youtube",
        query: str | None = None,
        raw_utterance: str = "",
        emit: Any = None,
        **_kwargs: Any,
    ) -> TaskEnvelope:
        if self.executor is None:
            return TaskEnvelope(
                job_id=job_id,
                capability="browser.play_video",
                status="blocked",
                verified=False,
                error="Browser executor is unavailable in this runtime.",
                summary="Cannot play video without a local browser executor.",
            )
        raw = await self.executor.browser_task(
            action="play_first_video",
            site=site,
            query=query,
            auto_play=True,
            action_intent="search_and_play",
            raw_utterance=raw_utterance,
            emit=emit,
            skip_permission=True,
        )
        return TaskEnvelope.from_legacy_result("browser.play_video", raw, job_id=job_id)

    async def close_tab(
        self,
        *,
        job_id: str,
        site: str | None = None,
        target_description: str | None = None,
        url: str | None = None,
        title: str | None = None,
        raw_utterance: str = "",
        emit: Any = None,
        **_kwargs: Any,
    ) -> TaskEnvelope:
        extra_hosts = getattr(self.executor, "extra_protected_hosts", None) if self.executor is not None else None
        if (url or title) and is_protected_app_tab(url, title, extra_hosts):
            return TaskEnvelope(
                job_id=job_id,
                capability="browser.close_tab",
                status="blocked",
                verified=False,
                evidence={"url": url or "", "tab_title": title or ""},
                error="Refused to close protected application/dashboard tab.",
                summary=f"Blocked close_tab on protected tab: {title or url}",
            )
        if self.executor is None:
            return TaskEnvelope(
                job_id=job_id,
                capability="browser.close_tab",
                status="blocked",
                verified=False,
                error="Browser executor is unavailable in this runtime.",
                summary="Cannot close browser tab without a local browser executor.",
            )
        raw = await self.executor.browser_task(
            action="close_tab",
            site=site,
            target_description=target_description,
            url=url,
            raw_utterance=raw_utterance,
            emit=emit,
            skip_permission=True,
        )
        return TaskEnvelope.from_legacy_result("browser.close_tab", raw, job_id=job_id)

    async def list_tabs(
        self,
        *,
        job_id: str,
        tabs: list[dict[str, Any]] | None = None,
        filter_site: str | None = None,
        **_kwargs: Any,
    ) -> TaskEnvelope:
        """Normalize open tab metadata with real browser display names and protection flags."""
        extra_hosts = getattr(self.executor, "extra_protected_hosts", None) if self.executor is not None else None
        source_tabs = tabs
        if source_tabs is None and self.executor is not None:
            wm = getattr(self.executor, "window_manager", None)
            if wm is not None and hasattr(wm, "list_open_browser_tabs"):
                source_tabs = list(wm.list_open_browser_tabs() or [])
        source_tabs = list(source_tabs or [])
        site_dom = extract_domain(filter_site or "") if filter_site else ""

        items: list[dict[str, Any]] = []
        for tab in source_tabs:
            t_url = str(tab.get("url") or "")
            t_title = str(tab.get("tab_title") or tab.get("title") or "")
            proc = str(tab.get("browser_process") or tab.get("process") or "")
            b_name = browser_display_name(proc or str(tab.get("browser_name") or ""))
            protected = is_protected_app_tab(t_url, t_title, extra_hosts)
            if site_dom:
                matched, _score = match_tab_to_site(t_title, t_url, site_dom)
                if not matched:
                    continue
            items.append(
                {
                    "hwnd": tab.get("hwnd"),
                    "tab_index": tab.get("tab_index"),
                    "browser_name": b_name,
                    "browser_process": proc.lower(),
                    "title": t_title,
                    "url": t_url,
                    "protected": protected,
                }
            )
        return TaskEnvelope(
            job_id=job_id,
            capability="browser.list_tabs",
            status="success",
            verified=True,
            evidence={"tabs": items, "count": len(items)},
            summary=f"Found {len(items)} browser tab(s).",
        )

    async def run_loop(
        self,
        *,
        job_id: str,
        goal: str = "",
        user_reply: str = "",
        max_steps: int | None = None,
        cdp_required: bool = False,
        session_id: str = "",
        emit: Any = None,
        workflow_id: str | None = None,
        **_kwargs: Any,
    ) -> TaskEnvelope:
        if self.agent_loop_runner is None:
            return TaskEnvelope(
                job_id=job_id,
                capability="browser.run_loop",
                status="blocked",
                verified=False,
                error="run_agent_loop is not attached in this Supervisor.",
                summary="Multi-step browser loop is currently blocked (runner not attached).",
            )
        # Tier 1 -> Tier 2 -> Tier 3 DOM readiness when caller explicitly requires DOM control
        if cdp_required and self.executor is not None:
            explicit_ep = getattr(self.executor, "cdp_endpoint", None)
            found_ep, reason = discover_cdp_endpoint_detailed(explicit_ep, timeout_s=1.0)
            if not found_ep:
                if is_managed_browser_disabled():
                    return TaskEnvelope(
                        job_id=job_id,
                        capability="browser.run_loop",
                        status="blocked",
                        verified=False,
                        evidence={"cdp_detected": False, "cdp_reason": reason, "managed_browser": "disabled"},
                        error=f"No reachable CDP endpoint ({reason}) and DISABLE_MANAGED_BROWSER=true. {CDP_HELP_HINT}",
                        summary=f"Blocked: CDP unavailable ({reason}) and managed browser is disabled. {CDP_HELP_HINT}",
                    )
                page, note = await self.managed_browser.ensure_page()
                if page is None:
                    hint = (
                        f"Install with: {format_install_hint('playwright')}"
                        if "not installed" in note.lower()
                        else CDP_HELP_HINT
                    )
                    return TaskEnvelope(
                        job_id=job_id,
                        capability="browser.run_loop",
                        status="blocked",
                        verified=False,
                        evidence={"cdp_detected": False, "cdp_reason": reason},
                        error=f"{note} {hint}".strip(),
                        summary=f"Blocked: browser DOM control unavailable ({note}).",
                    )
                # Managed persistent browser page is ready (Tier 2 zero-setup)
                _kwargs["managed_note"] = note

        raw = await self.agent_loop_runner(
            goal,
            user_reply=user_reply,
            max_steps=max_steps,
            emit=emit,
            workflow_id=workflow_id or job_id,
        )
        raw_dict = raw.to_dict() if hasattr(raw, "to_dict") else dict(raw)
        pending = raw_dict.get("pending_state")
        if (
            isinstance(pending, dict)
            and pending.get("awaiting_type") == "confirmation"
            and str(raw_dict.get("status") or "").lower() in {"awaiting_user", "awaiting_confirmation"}
        ):
            raw_dict = {**raw_dict, "status": "awaiting_approval"}

        env = TaskEnvelope.from_legacy_result("browser.run_loop", raw_dict, job_id=job_id)
        for extra_key in ("steps_taken", "extracted_options", "pending_state", "plan"):
            if extra_key in raw_dict and raw_dict[extra_key] is not None:
                env.evidence[extra_key] = raw_dict[extra_key]

        # Register extracted options / active page in ArtifactBus for cross-step handoff
        if session_id and self.artifact_bus:
            if env.evidence.get("verified_url"):
                art = self.artifact_bus.register(
                    session_id,
                    "browser_page",
                    str(env.evidence.get("verified_title") or goal[:40] or "Active Page"),
                    str(env.evidence["verified_url"]),
                )
                env.artifacts.append({"id": art["id"], "kind": art["kind"], "label": art["label"], "ref": art["ref"]})
            opts = env.evidence.get("extracted_options")
            if isinstance(opts, list) and opts:
                art = self.artifact_bus.register(
                    session_id,
                    "extracted_options",
                    f"Options for {goal[:40]}",
                    str(env.evidence.get("verified_url") or ""),
                    metadata={"count": len(opts)},
                )
                env.artifacts.append({"id": art["id"], "kind": art["kind"], "label": art["label"], "ref": art["ref"]})
        return env
