"""Local sanitized workflow/skill memory stored in OS standard user data directory."""

from __future__ import annotations

import json
import os
import re
import sys
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from adapters.base import get_app_paths

_SENSITIVE_ARG_KEYS = frozenset(
    {
        "password",
        "token",
        "bridge_token",
        "api_key",
        "secret",
        "otp",
        "image_b64",
        "content",
        "body",
    }
)
_GOAL_CLEAN_RE = re.compile(r"[^a-z0-9\s]+")

_SITE_DOMAINS: dict[str, str] = {
    "youtube": "youtube.com",
    "yt": "youtube.com",
    "gmail": "mail.google.com",
    "mail": "mail.google.com",
    "google": "google.com",
    "github": "github.com",
    "reddit": "reddit.com",
    "wikipedia": "wikipedia.org",
    "gpay": "pay.google.com",
    "google pay": "pay.google.com",
}

_BROWSER_APP_HINTS = ("chrome", "edge", "msedge", "firefox", "brave", "opera", "safari", "browser")

_DASHBOARD_TAB_MARKERS = (
    "bl-agent.onrender.com",
    "voice command center",
    "desktop agent",
    "localhost:5173",
    "127.0.0.1:5173",
    "localhost:8765",
    "127.0.0.1:8765",
)


def is_protected_dashboard_tab(title: str | None = "", url: str | None = "") -> bool:
    """Return True if a browser tab/window belongs to this app's dashboard and must never be overwritten."""
    combined = f"{title or ''} {url or ''}".lower()
    return any(marker in combined for marker in _DASHBOARD_TAB_MARKERS)


def extract_domain(url_or_site: str | None) -> str:
    """Extract normalized bare domain from a URL, hostname, or common site alias."""
    raw = str(url_or_site or "").strip().lower()
    if not raw:
        return ""
    if raw in _SITE_DOMAINS:
        return _SITE_DOMAINS[raw]
    candidate = raw if "://" in raw else f"https://{raw}" if "." in raw else ""
    if candidate:
        try:
            host = (urllib.parse.urlparse(candidate).hostname or "").lower()
            if host.startswith("www."):
                host = host[4:]
            return host
        except Exception:
            pass
    if re.fullmatch(r"[a-z0-9-]+", raw):
        return _SITE_DOMAINS.get(raw, f"{raw}.com")
    return ""


def _infer_domain_from_window_title(window_title: str) -> str:
    low = (window_title or "").lower()
    for token, domain in (
        ("youtube", "youtube.com"),
        ("gmail", "mail.google.com"),
        ("github", "github.com"),
        ("reddit", "reddit.com"),
        ("wikipedia", "wikipedia.org"),
        ("google", "google.com"),
    ):
        if token in low:
            return domain
    return ""


@dataclass(slots=True)
class RecentContext:
    """Lightweight per-session active/recent app & browser context for follow-up commands."""

    last_app: str = ""
    last_browser_window_title: str = ""
    last_domain: str = ""
    last_url: str = ""
    last_tab_title: str = ""
    last_entity: str = ""
    last_query: str = ""
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_app": self.last_app,
            "last_browser_window_title": self.last_browser_window_title,
            "last_domain": self.last_domain,
            "last_url": self.last_url,
            "last_tab_title": self.last_tab_title,
            "last_entity": self.last_entity,
            "last_query": self.last_query,
            "updated_at": self.updated_at,
        }

    def update(
        self,
        *,
        app_name: str | None = None,
        window_title: str | None = None,
        url: str | None = None,
        site: str | None = None,
        tab_title: str | None = None,
        entity: str | None = None,
        query: str | None = None,
    ) -> None:
        if app_name:
            self.last_app = str(app_name).strip()
        if window_title:
            wt = str(window_title).strip()
            if any(h in wt.lower() for h in _BROWSER_APP_HINTS) or _infer_domain_from_window_title(wt):
                self.last_browser_window_title = wt
                if not tab_title:
                    self.last_tab_title = wt.split(" - ")[0].strip()
        if url:
            clean_url = str(url).strip()
            self.last_url = clean_url
            dom = extract_domain(clean_url)
            if dom:
                self.last_domain = dom
        elif site:
            dom = extract_domain(site)
            if dom:
                self.last_domain = dom
        if tab_title:
            self.last_tab_title = str(tab_title).strip()
        if entity:
            self.last_entity = str(entity).strip()
        if query:
            self.last_query = str(query).strip()
        if not self.last_domain and self.last_browser_window_title:
            inferred = _infer_domain_from_window_title(self.last_browser_window_title)
            if inferred:
                self.last_domain = inferred
        self.updated_at = time.time()

    def update_from_tool_result(
        self,
        tool_name: str,
        args: dict[str, Any] | None,
        result_data: dict[str, Any] | None = None,
        *,
        window_title: str = "",
        app_hint: str = "",
    ) -> None:
        a = dict(args or {})
        d = dict(result_data or {})
        res_url = str(d.get("url") or a.get("url") or "").strip()
        res_site = str(a.get("site") or "").strip()
        res_query = str(a.get("query") or "").strip()
        res_title = str(d.get("window_title") or d.get("title") or window_title or "").strip()
        res_app = str(a.get("app_name") or app_hint or "").strip()

        if tool_name == "browser_task":
            self.update(
                app_name=res_app or self.last_app or "Browser",
                window_title=res_title or (f"{res_site.capitalize()} - Browser" if res_site else ""),
                url=res_url or None,
                site=res_site or None,
                tab_title=str(d.get("tab_title") or "").strip() or None,
                entity=res_site.capitalize() if res_site else (extract_domain(res_url) or self.last_entity),
                query=res_query or None,
            )
            return

        if tool_name == "compose_email":
            self.update(
                app_name="Gmail",
                window_title=res_title or "Gmail - Compose",
                url=res_url or "https://mail.google.com",
                site="gmail",
                entity=str(a.get("to") or "Gmail"),
                query=str(a.get("subject") or "") or None,
            )
            return

        if tool_name == "launch_or_focus_app":
            self.update(
                app_name=res_app or str(d.get("matched_app") or "").strip(),
                window_title=res_title or None,
                entity=res_app or None,
            )
            return

        if tool_name in {"app_ui_action", "desktop_interact"}:
            target = str(a.get("target_description") or "").strip()
            self.update(
                app_name=res_app or None,
                window_title=res_title or None,
                entity=target or None,
            )
            return

        if res_title or res_url:
            self.update(
                app_name=res_app or None,
                window_title=res_title or None,
                url=res_url or None,
            )

    def format_summary(self, max_age_s: float = 1800.0) -> str:
        """Return a compact single-line summary for LLM/vision planning turns."""
        if not self.updated_at or (time.time() - self.updated_at) > max_age_s:
            return ""
        parts: list[str] = []
        if self.last_app:
            parts.append(f"app={self.last_app}")
        if self.last_domain:
            parts.append(f"domain={self.last_domain}")
        if self.last_url:
            parts.append(f"url={self.last_url[:140]}")
        if self.last_tab_title:
            parts.append(f"tab={self.last_tab_title[:80]}")
        elif self.last_browser_window_title:
            parts.append(f"window={self.last_browser_window_title[:80]}")
        if self.last_entity:
            parts.append(f"entity={self.last_entity[:60]}")
        if self.last_query:
            parts.append(f"query={self.last_query[:60]}")
        return ", ".join(parts)


def _normalize_goal(goal: str) -> str:
    return " ".join(_GOAL_CLEAN_RE.sub(" ", goal.lower()).split())


def _sanitize_args(args: dict[str, Any]) -> dict[str, Any]:
    """Strip sensitive values and long raw contents before persisting workflow templates."""
    cleaned: dict[str, Any] = {}
    for k, v in args.items():
        if k.lower() in _SENSITIVE_ARG_KEYS:
            cleaned[k] = f"<{k}>"
        elif isinstance(v, str) and len(v) > 200:
            cleaned[k] = v[:120] + "..."
        elif isinstance(v, dict):
            cleaned[k] = _sanitize_args(v)
        else:
            cleaned[k] = v
    return cleaned


@dataclass(slots=True)
class SavedWorkflow:
    id: str
    goal: str
    normalized_goal: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    layers_used: list[str] = field(default_factory=list)
    run_count: int = 1
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "goal": self.goal,
            "normalized_goal": self.normalized_goal,
            "steps": self.steps,
            "layers_used": self.layers_used,
            "run_count": self.run_count,
            "updated_at": self.updated_at,
        }


@dataclass(slots=True)
class ActiveTabContext:
    """Dedicated per-session handle for the single agent-managed browser tab."""

    hwnd: int | None = None
    browser_process: str = ""
    cdp_target_id: str = ""
    page_id: str = ""
    last_url: str = ""
    last_domain: str = ""
    last_tab_title: str = ""
    last_entity: str = ""
    last_query: str = ""
    opened_by_agent: bool = False
    updated_at: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "hwnd": self.hwnd,
            "browser_process": self.browser_process,
            "cdp_target_id": self.cdp_target_id,
            "page_id": self.page_id,
            "last_url": self.last_url,
            "last_domain": self.last_domain,
            "last_tab_title": self.last_tab_title,
            "last_entity": self.last_entity,
            "last_query": self.last_query,
            "opened_by_agent": self.opened_by_agent,
            "updated_at": self.updated_at,
        }

    def clear(self) -> None:
        self.hwnd = None
        self.browser_process = ""
        self.cdp_target_id = ""
        self.page_id = ""
        self.last_url = ""
        self.last_domain = ""
        self.last_tab_title = ""
        self.last_entity = ""
        self.last_query = ""
        self.opened_by_agent = False
        self.updated_at = 0.0

    def update(
        self,
        *,
        hwnd: int | None = None,
        browser_process: str | None = None,
        cdp_target_id: str | None = None,
        page_id: str | None = None,
        url: str | None = None,
        site: str | None = None,
        tab_title: str | None = None,
        entity: str | None = None,
        query: str | None = None,
        opened_by_agent: bool | None = None,
    ) -> None:
        # Never bind active_tab_context to the app's own dashboard tab
        if is_protected_dashboard_tab(tab_title or "", url or ""):
            return
        if hwnd is not None:
            self.hwnd = int(hwnd)
        if browser_process:
            self.browser_process = str(browser_process).strip().lower()
        if cdp_target_id is not None and cdp_target_id:
            self.cdp_target_id = str(cdp_target_id).strip()
        if page_id is not None and page_id:
            self.page_id = str(page_id).strip()
        if url:
            clean_url = str(url).strip()
            self.last_url = clean_url
            dom = extract_domain(clean_url)
            if dom:
                self.last_domain = dom
        elif site:
            dom = extract_domain(site)
            if dom:
                self.last_domain = dom
        if tab_title:
            clean_title = str(tab_title).strip()
            self.last_tab_title = clean_title
            if not self.last_domain:
                inferred = _infer_domain_from_window_title(clean_title)
                if inferred:
                    self.last_domain = inferred
        if entity:
            self.last_entity = str(entity).strip()
        if query:
            self.last_query = str(query).strip()
        if opened_by_agent is not None:
            self.opened_by_agent = bool(opened_by_agent)
        self.updated_at = time.time()

    def update_from_tool_result(
        self,
        tool_name: str,
        args: dict[str, Any] | None,
        result_data: dict[str, Any] | None = None,
        *,
        window_title: str = "",
        app_hint: str = "",
    ) -> None:
        d = dict(result_data or {})
        nested_ctx = d.get("active_tab_context")
        if isinstance(nested_ctx, dict):
            self.update(
                hwnd=nested_ctx.get("hwnd"),
                browser_process=nested_ctx.get("browser_process") or None,
                cdp_target_id=nested_ctx.get("cdp_target_id") or None,
                page_id=nested_ctx.get("page_id") or None,
                url=nested_ctx.get("last_url") or None,
                tab_title=nested_ctx.get("last_tab_title") or None,
                entity=nested_ctx.get("last_entity") or None,
                query=nested_ctx.get("last_query") or None,
                opened_by_agent=nested_ctx.get("opened_by_agent"),
            )
            return

        if tool_name not in {"browser_task", "compose_email"}:
            return
        a = dict(args or {})
        res_url = str(d.get("url") or d.get("compose_url") or a.get("url") or "").strip()
        res_site = str(a.get("site") or ("gmail" if tool_name == "compose_email" else "")).strip()
        res_title = str(d.get("tab_title") or d.get("title") or d.get("window_title") or window_title or "").strip()
        if is_protected_dashboard_tab(res_title, res_url):
            return
        self.update(
            hwnd=d.get("hwnd"),
            browser_process=str(d.get("browser_process") or "") or None,
            cdp_target_id=str(d.get("cdp_target_id") or "") or None,
            page_id=str(d.get("page_id") or "") or None,
            url=res_url or None,
            site=res_site or None,
            tab_title=res_title or (res_site.capitalize() if res_site else None),
            entity=res_site.capitalize() if res_site else (extract_domain(res_url) or app_hint or self.last_entity),
            query=str(a.get("query") or a.get("subject") or "") or None,
            opened_by_agent=True if (res_url or res_site or d.get("opened")) else self.opened_by_agent,
        )

    def format_summary(self, max_age_s: float = 1800.0) -> str:
        """Return a compact single-line summary for planner, fast-path, and Live turns."""
        if not self.updated_at or (time.time() - self.updated_at) > max_age_s:
            return ""
        parts: list[str] = []
        if self.opened_by_agent:
            parts.append("opened_by_agent=true")
        if self.browser_process:
            parts.append(f"browser={self.browser_process}")
        if self.hwnd is not None:
            parts.append(f"hwnd={self.hwnd}")
        if self.last_domain:
            parts.append(f"domain={self.last_domain}")
        if self.last_url:
            parts.append(f"url={self.last_url[:140]}")
        if self.last_tab_title:
            parts.append(f"tab_title={self.last_tab_title[:80]}")
        if self.last_entity:
            parts.append(f"entity={self.last_entity[:60]}")
        if self.last_query:
            parts.append(f"query={self.last_query[:60]}")
        return ", ".join(parts)


class WorkflowMemory:
    """Stores abstract successful multi-step workflows locally without sensitive payloads."""

    def __init__(self, storage_path: Path | None = None, *, max_entries: int = 100) -> None:
        self.storage_path = storage_path or get_app_paths().workflows_file
        self.max_entries = max_entries
        self.recent_context = RecentContext()
        self.active_tab_context = ActiveTabContext()

    def get_active_tab_context(self) -> ActiveTabContext:
        return self.active_tab_context

    def format_tab_context_summary(self, max_age_s: float = 1800.0) -> str:
        return self.active_tab_context.format_summary(max_age_s=max_age_s)

    def get_recent_context(self) -> RecentContext:
        return self.recent_context

    def update_recent_context(
        self,
        tool_name: str,
        args: dict[str, Any] | None,
        result_data: dict[str, Any] | None = None,
        *,
        window_title: str = "",
        app_hint: str = "",
    ) -> RecentContext:
        self.recent_context.update_from_tool_result(
            tool_name,
            args,
            result_data,
            window_title=window_title,
            app_hint=app_hint,
        )
        return self.recent_context

    def format_context_summary(self, max_age_s: float = 1800.0) -> str:
        return self.recent_context.format_summary(max_age_s=max_age_s)

    def _load_raw(self) -> list[dict[str, Any]]:
        if not self.storage_path.is_file():
            return []
        try:
            data = json.loads(self.storage_path.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _save_raw(self, entries: list[dict[str, Any]]) -> None:
        self.storage_path.parent.mkdir(parents=True, exist_ok=True)
        self.storage_path.write_text(json.dumps(entries[: self.max_entries], indent=2), encoding="utf-8")
        if sys.platform != "win32":
            try:
                os.chmod(self.storage_path, 0o600)
            except OSError:
                pass

    def list_workflows(self) -> list[dict[str, Any]]:
        return self._load_raw()

    def clear_workflows(self) -> None:
        self._save_raw([])

    def delete_workflow(self, workflow_id: str) -> bool:
        entries = self._load_raw()
        filtered = [e for e in entries if e.get("id") != workflow_id]
        if len(filtered) == len(entries):
            return False
        self._save_raw(filtered)
        return True

    def save_workflow(
        self,
        goal: str,
        steps: list[dict[str, Any]],
        layers_used: list[str] | None = None,
    ) -> dict[str, Any]:
        norm = _normalize_goal(goal)
        sanitized_steps = [
            {
                "tool": str(s.get("tool") or ""),
                "app_name": s.get("app_name"),
                "description": s.get("description"),
                "args": _sanitize_args(dict(s.get("args") or {})),
            }
            for s in steps
        ]
        entries = self._load_raw()
        for entry in entries:
            if entry.get("normalized_goal") == norm:
                entry["steps"] = sanitized_steps
                entry["layers_used"] = list(dict.fromkeys(layers_used or []))
                entry["run_count"] = int(entry.get("run_count") or 1) + 1
                entry["updated_at"] = time.time()
                self._save_raw(entries)
                return entry

        record = SavedWorkflow(
            id=uuid.uuid4().hex[:10],
            goal=goal,
            normalized_goal=norm,
            steps=sanitized_steps,
            layers_used=list(dict.fromkeys(layers_used or [])),
        ).to_dict()
        entries.insert(0, record)
        self._save_raw(entries)
        return record

    def find_matching(self, goal: str) -> dict[str, Any] | None:
        norm = _normalize_goal(goal)
        if not norm:
            return None
        for entry in self._load_raw():
            if entry.get("normalized_goal") == norm:
                return entry
        return None
