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


class ActionClass(str, Enum):
    """Hybrid action-class risk classification applied alongside app tiers."""

    AUTO_ALLOW = "auto_allow"
    ASK_ON_COMMIT = "ask_on_commit"
    ALWAYS_ASK = "always_ask"


# Tier 1: Restricted apps/services -> ALWAYS pause on open or interact
ALWAYS_ASK_APPS: tuple[str, ...] = (
    "google pay",
    "pay.google.com",
    "payments.google.com",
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
    action_class: ActionClass = ActionClass.AUTO_ALLOW
    category: str | None = None
    matched_keyword: str | None = None
    reason: str | None = None


_HIGH_RISK_PATTERNS: tuple[str, ...] = (
    "sudo ",
    "runas",
    "regedit",
    "registry",
    "format ",
    "uninstall",
    "shutdown",
    "restart",
    "wipe",
    "chmod 777",
    "rm -rf",
)

_PACKAGE_INSTALL_PATTERNS: tuple[str, ...] = (
    "pip install",
    "pip3 install",
    "npm install",
    "winget install",
    "choco install",
    "brew install",
    "apt install",
    "apt-get install",
)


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

    def classify_action_class(
        self,
        tool_name: str,
        action: str,
        app_context: str,
        step_text: str,
        *,
        is_commit_flag: bool = False,
    ) -> ActionClass:
        """Classify the action independently of app tier for unfamiliar apps/scripts."""
        low_text = step_text.lower()
        tier, _ = self.resolve_tier(app_context)
        if tier == AppPolicyTier.ALWAYS_ASK:
            return ActionClass.ALWAYS_ASK
        if any(pat in low_text for pat in _HIGH_RISK_PATTERNS):
            return ActionClass.ALWAYS_ASK
        if tool_name in {"run_approved_script", "run_script"}:
            return ActionClass.ASK_ON_COMMIT
        if any(pat in low_text for pat in _PACKAGE_INSTALL_PATTERNS):
            return ActionClass.ASK_ON_COMMIT
        if tool_name == "file_task" and action in {"create_file", "create_folder", "move", "delete", "remove"}:
            return ActionClass.ASK_ON_COMMIT if action != "delete" else ActionClass.ALWAYS_ASK
        if is_commit_flag:
            return ActionClass.ASK_ON_COMMIT
        for keywords in COMMIT_INDICATORS.values():
            for kw in keywords:
                if kw == "ctrl+enter" and ("ctrl+enter" in low_text or "ctrl-enter" in low_text):
                    return ActionClass.ASK_ON_COMMIT
                if kw != "ctrl+enter" and _compile_token(kw).search(step_text):
                    return ActionClass.ASK_ON_COMMIT
        return ActionClass.AUTO_ALLOW

    def requires_screenshot_approval(self, active_window_title: str) -> tuple[bool, str | None]:
        """Sensitive Screen Protection: block unapproved screenshots when Tier 1 app is focused."""
        if not active_window_title.strip():
            return False, None
        tier, matched = self.resolve_tier(active_window_title)
        if tier == AppPolicyTier.ALWAYS_ASK:
            return True, matched
        return False, None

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
        tier, matched_app = self.resolve_tier(app_context)
        action_class = self.classify_action_class(
            tool_name, action, app_context, step_text, is_commit_flag=is_commit_flag
        )

        # Tier 1: ALWAYS_ASK pauses immediately on open or interact (even session allow asks on commits)
        if tier == AppPolicyTier.ALWAYS_ASK and not self.is_session_allowed(app_context):
            return PolicyDecision(
                tier=tier,
                requires_permission=True,
                action_class=ActionClass.ALWAYS_ASK,
                category="Restricted App (Always Ask)",
                matched_keyword=matched_app,
                reason=f"Restricted app or keyword '{matched_app}' requires approval before proceeding.",
            )

        if tool_name in {"run_approved_script", "run_script"}:
            return PolicyDecision(
                tier=tier,
                requires_permission=True,
                action_class=ActionClass.ASK_ON_COMMIT,
                category="Generated Local Script",
                matched_keyword=action or "run_script",
                reason="Running a generated local script requires explicit user approval.",
            )

        if any(pat in step_text.lower() for pat in _HIGH_RISK_PATTERNS):
            return PolicyDecision(
                tier=AppPolicyTier.ALWAYS_ASK,
                requires_permission=True,
                action_class=ActionClass.ALWAYS_ASK,
                category="High Risk Lock",
                matched_keyword="system_critical",
                reason="Registry/admin/irreversible action requires explicit user approval.",
            )

        if any(pat in step_text.lower() for pat in _PACKAGE_INSTALL_PATTERNS):
            return PolicyDecision(
                tier=tier,
                requires_permission=True,
                action_class=ActionClass.ASK_ON_COMMIT,
                category="Package Installation",
                matched_keyword="install",
                reason="Installing packages requires user confirmation.",
            )

        if self.is_session_allowed(app_context) and not is_commit_flag:
            return PolicyDecision(
                tier=AppPolicyTier.AUTO_ALLOW,
                requires_permission=False,
                action_class=action_class,
            )

        if tier != AppPolicyTier.ALWAYS_ASK and tool_name == "system_control" and action in AUTO_ALLOW_SYSTEM_ACTIONS:
            return PolicyDecision(
                tier=AppPolicyTier.AUTO_ALLOW,
                requires_permission=False,
                action_class=ActionClass.AUTO_ALLOW,
            )

        if tier != AppPolicyTier.ALWAYS_ASK and tool_name == "browser_task" and action in AUTO_ALLOW_BROWSER_ACTIONS:
            if not any(_compile_token(r).search(step_text) for r in ALWAYS_ASK_APPS):
                return PolicyDecision(
                    tier=AppPolicyTier.AUTO_ALLOW,
                    requires_permission=False,
                    action_class=ActionClass.AUTO_ALLOW,
                )

        # File modifications/creates/moves are side-effect commits
        if tool_name == "file_task" and action in {"create_file", "create_folder", "move"}:
            return PolicyDecision(
                tier=AppPolicyTier.ASK_ON_COMMIT,
                requires_permission=True,
                action_class=ActionClass.ASK_ON_COMMIT,
                category="File Modification",
                matched_keyword=action,
                reason=f"File side-effect action '{action}' requires user confirmation.",
            )

        # Check explicit commit flag (e.g., compose_email send_immediately=True or file_task delete)
        if is_commit_flag or (tool_name == "file_task" and action in {"delete", "remove"}):
            return PolicyDecision(
                tier=AppPolicyTier.ASK_ON_COMMIT,
                requires_permission=True,
                action_class=(
                    ActionClass.ALWAYS_ASK if action in {"delete", "remove"} else ActionClass.ASK_ON_COMMIT
                ),
                category="Destructive / System-Critical" if action in {"delete", "remove"} else "External Commits",
                matched_keyword=action,
                reason=f"High-impact action '{action}' requires user confirmation.",
            )

        # Check commit indicators in button labels, hotkeys, or command text (when not AUTO_ALLOW)
        if tier != AppPolicyTier.AUTO_ALLOW:
            check_text = step_text
            if tool_name == "compose_email" and not is_commit_flag:
                return PolicyDecision(tier=tier, requires_permission=False, action_class=ActionClass.ASK_ON_COMMIT)

            for category, keywords in COMMIT_INDICATORS.items():
                for kw in keywords:
                    if kw == "ctrl+enter":
                        if "ctrl+enter" in check_text.lower() or "ctrl-enter" in check_text.lower():
                            return PolicyDecision(
                                tier=tier,
                                requires_permission=True,
                                action_class=ActionClass.ASK_ON_COMMIT,
                                category=category,
                                matched_keyword=kw,
                                reason=f"Commit shortcut '{kw}' detected in {matched_app or 'active app'}.",
                            )
                    elif _compile_token(kw).search(check_text):
                        return PolicyDecision(
                            tier=tier,
                            requires_permission=True,
                            action_class=ActionClass.ASK_ON_COMMIT,
                            category=category,
                            matched_keyword=kw,
                            reason=f"High-impact commit action '{kw}' ({category}) requires approval.",
                        )

        return PolicyDecision(tier=tier, requires_permission=False, action_class=action_class)
