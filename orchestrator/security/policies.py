"""Three-tier application and action security policies for PermissionGate."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum


class AppPolicyTier(str, Enum):
    """Granular permission tiers applied per app and per step."""

    ALWAYS_ASK = "ALWAYS_ASK"
    ASK_ON_COMMIT = "ASK_ON_COMMIT"
    AUTO_ALLOW = "AUTO_ALLOW"


# Tier 1: Restricted apps/services -> ALWAYS pause on open or interact
ALWAYS_ASK_APPS: tuple[str, ...] = (
    "google pay",
    "gpay",
    "phonepe",
    "paytm",
    "paypal",
    "stripe",
    "razorpay",
    "netbanking",
    "zerodha",
    "bitwarden",
    "1password",
    "lastpass",
    "regedit",
    "registry editor",
    "authenticator",
    "bank",
    "upi",
    "wallet",
    "crypto",
    "binance",
)

# Tier 2: Standard productivity, social, and shopping apps -> allow browse/draft, ask on commit
ASK_ON_COMMIT_APPS: tuple[str, ...] = (
    "gmail",
    "mail",
    "outlook",
    "whatsapp",
    "slack",
    "discord",
    "teams",
    "amazon",
    "flipkart",
    "file explorer",
    "explorer",
    "vs code",
    "vscode",
    "visual studio code",
    "chrome",
    "google chrome",
    "edge",
    "microsoft edge",
    "terminal",
    "powershell",
    "cmd",
)

# High-impact commit verbs / button labels / hotkeys that trigger approval in ASK_ON_COMMIT
COMMIT_INDICATORS: dict[str, tuple[str, ...]] = {
    "Payments & Financial": (
        "pay",
        "buy now",
        "place order",
        "checkout",
        "transfer",
        "purchase",
        "confirm order",
    ),
    "External Commits": (
        "send",
        "send email",
        "send mail",
        "send_immediately",
        "submit",
        "confirm",
        "ctrl+enter",
    ),
    "Destructive / System-Critical": (
        "delete",
        "remove",
        "format",
        "uninstall",
        "shutdown",
        "restart",
        "wipe",
        "regedit",
        "rm ",
        "del ",
        "rmdir",
        "remove-item",
    ),
    "Credentials & Privacy": (
        "password",
        "otp",
        "secret",
        "api key",
        ".env",
    ),
}

# Tier 3: Safe local read-only controls & tools
AUTO_ALLOW_SYSTEM_ACTIONS: frozenset[str] = frozenset(
    {
        "volume_up",
        "volume_down",
        "volume_set",
        "mute",
        "unmute",
        "media_play_pause",
        "media_next",
        "media_prev",
        "brightness_set",
        "minimize_window",
        "maximize_window",
        "switch_window",
        "take_screenshot",
        "open_settings",
    }
)

AUTO_ALLOW_BROWSER_ACTIONS: frozenset[str] = frozenset(
    {
        "navigate",
        "search",
        "open_url",
        "new_tab",
        "next_tab",
        "prev_tab",
        "scroll_down",
        "scroll_up",
    }
)

AUTO_ALLOW_APPS: tuple[str, ...] = (
    "youtube",
    "spotify",
    "notepad",
    "calculator",
    "settings",
    "paint",
)


@dataclass(slots=True)
class PolicyDecision:
    tier: AppPolicyTier
    requires_permission: bool
    category: str | None = None
    matched_keyword: str | None = None
    reason: str | None = None


def _compile_token(keyword: str) -> re.Pattern[str]:
    escaped = re.escape(keyword.strip().lower())
    if keyword.startswith("."):
        return re.compile(rf"(?<![a-z0-9]){escaped}(?![a-z0-9])", re.IGNORECASE)
    return re.compile(rf"\b{escaped}\b", re.IGNORECASE)


class PolicyEngine:
    """Evaluates per-app and per-step policy tier with custom & session overrides."""

    def __init__(self, custom_policies: dict[str, AppPolicyTier] | None = None) -> None:
        self._custom_policies: dict[str, AppPolicyTier] = {
            k.strip().lower(): v for k, v in (custom_policies or {}).items() if k.strip()
        }
        self._session_allowed_apps: set[str] = set()

    def get_custom_policies(self) -> list[dict[str, str]]:
        return [
            {"keyword": kw, "policy": tier.value}
            for kw, tier in self._custom_policies.items()
        ]

    def set_custom_policies(self, rules: list[dict[str, str]] | list[str]) -> list[dict[str, str]]:
        updated: dict[str, AppPolicyTier] = {}
        for item in rules:
            if isinstance(item, str):
                kw = item.strip().lower()
                if kw:
                    updated[kw] = AppPolicyTier.ALWAYS_ASK
            elif isinstance(item, dict):
                kw = str(item.get("keyword") or "").strip().lower()
                raw_tier = str(item.get("policy") or AppPolicyTier.ALWAYS_ASK.value).upper()
                if kw:
                    try:
                        updated[kw] = AppPolicyTier(raw_tier)
                    except ValueError:
                        updated[kw] = AppPolicyTier.ALWAYS_ASK
        self._custom_policies = updated
        return self.get_custom_policies()

    def allow_app_for_session(self, app_name: str) -> None:
        cleaned = app_name.strip().lower()
        if cleaned:
            self._session_allowed_apps.add(cleaned)

    def clear_session_allows(self) -> None:
        self._session_allowed_apps.clear()

    def is_session_allowed(self, app_context: str) -> bool:
        low = app_context.lower()
        return any(_compile_token(app).search(low) for app in self._session_allowed_apps)

    def resolve_tier(self, app_context: str) -> tuple[AppPolicyTier, str | None]:
        """Determine the governing policy tier and matching app/keyword."""
        low = app_context.lower()

        # 1. User-configured custom policies take precedence
        for kw, tier in self._custom_policies.items():
            if _compile_token(kw).search(low):
                return tier, kw

        # 2. Built-in ALWAYS_ASK restricted apps
        for restricted in ALWAYS_ASK_APPS:
            if _compile_token(restricted).search(low):
                return AppPolicyTier.ALWAYS_ASK, restricted

        # 3. Built-in ASK_ON_COMMIT apps
        for commit_app in ASK_ON_COMMIT_APPS:
            if _compile_token(commit_app).search(low):
                return AppPolicyTier.ASK_ON_COMMIT, commit_app

        # 4. Built-in safe apps
        for safe_app in AUTO_ALLOW_APPS:
            if _compile_token(safe_app).search(low):
                return AppPolicyTier.AUTO_ALLOW, safe_app

        # Unknown apps default to ASK_ON_COMMIT so browsing/focusing works while commits ask
        return AppPolicyTier.ASK_ON_COMMIT, None

    def evaluate(
        self,
        tool_name: str,
        action: str,
        app_context: str,
        step_text: str,
        *,
        is_commit_flag: bool = False,
    ) -> PolicyDecision:
        """Evaluate whether a specific step requires user approval."""
        # Safe hardware/media/read-only browser actions unless overridden by custom ALWAYS_ASK
        tier, matched_app = self.resolve_tier(app_context)

        if self.is_session_allowed(app_context) and not is_commit_flag:
            return PolicyDecision(tier=AppPolicyTier.AUTO_ALLOW, requires_permission=False)

        if tier != AppPolicyTier.ALWAYS_ASK and tool_name == "system_control" and action in AUTO_ALLOW_SYSTEM_ACTIONS:
            return PolicyDecision(tier=AppPolicyTier.AUTO_ALLOW, requires_permission=False)

        if tier != AppPolicyTier.ALWAYS_ASK and tool_name == "browser_task" and action in AUTO_ALLOW_BROWSER_ACTIONS:
            if not any(_compile_token(r).search(step_text) for r in ALWAYS_ASK_APPS):
                return PolicyDecision(tier=AppPolicyTier.AUTO_ALLOW, requires_permission=False)

        # Tier 1: ALWAYS_ASK pauses immediately on open or interact
        if tier == AppPolicyTier.ALWAYS_ASK and not self.is_session_allowed(app_context):
            return PolicyDecision(
                tier=tier,
                requires_permission=True,
                category="Restricted App (Always Ask)",
                matched_keyword=matched_app,
                reason=f"Restricted app or keyword '{matched_app}' requires approval before proceeding.",
            )

        # Check explicit commit flag (e.g., compose_email send_immediately=True or file_task delete)
        if is_commit_flag or (tool_name == "file_task" and action in {"delete", "remove"}):
            return PolicyDecision(
                tier=AppPolicyTier.ASK_ON_COMMIT,
                requires_permission=True,
                category="Destructive / System-Critical" if action in {"delete", "remove"} else "External Commits",
                matched_keyword=action,
                reason=f"High-impact action '{action}' requires user confirmation.",
            )

        # Check commit indicators in button labels, hotkeys, or command text (when not AUTO_ALLOW)
        if tier != AppPolicyTier.AUTO_ALLOW:
            # Skip matching "send" inside compose_email when send_immediately is explicitly False
            check_text = step_text
            if tool_name == "compose_email" and not is_commit_flag:
                return PolicyDecision(tier=tier, requires_permission=False)

            for category, keywords in COMMIT_INDICATORS.items():
                for kw in keywords:
                    if kw == "ctrl+enter":
                        if "ctrl+enter" in check_text.lower() or "ctrl-enter" in check_text.lower():
                            return PolicyDecision(
                                tier=tier,
                                requires_permission=True,
                                category=category,
                                matched_keyword=kw,
                                reason=f"Commit shortcut '{kw}' detected in {matched_app or 'active app'}.",
                            )
                    elif _compile_token(kw).search(check_text):
                        return PolicyDecision(
                            tier=tier,
                            requires_permission=True,
                            category=category,
                            matched_keyword=kw,
                            reason=f"High-impact commit action '{kw}' ({category}) requires approval.",
                        )

        return PolicyDecision(tier=tier, requires_permission=False)
