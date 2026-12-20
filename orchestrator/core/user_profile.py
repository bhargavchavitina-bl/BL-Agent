"""Local-only non-sensitive user profile vault with strict sensitive-data blocklist.

Never stores, logs, or sends passwords, passcodes, API keys, card numbers, CVV/CVC,
expiry dates, bank account numbers, OTPs, Aadhaar/PAN/government IDs, or UPI PINs.
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# Hard security blocklist — key substrings that MUST be rejected on write and never sent to an LLM
BLOCKED_KEY_TERMS: tuple[str, ...] = (
    "password",
    "passwd",
    "passcode",
    "api_key",
    "apikey",
    "secret",
    "token",
    "card_number",
    "cardnumber",
    "credit_card",
    "debit_card",
    "cc_num",
    "cvv",
    "cvc",
    "expiry",
    "exp_date",
    "bank_account",
    "account_number",
    "routing_number",
    "ifsc",
    "otp",
    "one_time_password",
    "aadhaar",
    "aadhar",
    "pan",
    "pan_card",
    "ssn",
    "passport",
    "gov_id",
    "government_id",
    "upi_pin",
    "mpin",
    "pin",
)

# Value-shape detectors catching accidental secrets pasted inside allowed note/text values
_VALUE_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api_key", re.compile(r"(?:AIza[0-9A-Za-z_-]{16,}|AQ\.[0-9A-Za-z._-]{16,}|sk-[0-9A-Za-z]{20,})")),
    ("card_number", re.compile(r"\b(?:\d[ -]*?){13,19}\b")),
    ("pan", re.compile(r"\b[A-Z]{5}\d{4}[A-Z]\b")),
    ("aadhaar", re.compile(r"\b\d{4}\s\d{4}\s\d{4}\b")),
)

ALLOWED_TOP_LEVEL_FIELDS = frozenset(
    {"full_name", "email", "phone", "default_city", "default_address", "preferences", "notes"}
)
ALLOWED_ADDRESS_FIELDS = frozenset({"street", "landmark", "city", "state", "pincode"})
ALLOWED_PREFERENCE_FIELDS = frozenset(
    {
        "default_budget_currency",
        "preferred_sites",
        "clothing_size",
        "seat_preference",
        "dietary_preference",
        "delivery_note",
    }
)


class SensitiveFieldError(ValueError):
    """Raised when attempting to persist a blocked sensitive field or secret-shaped value."""


def default_user_profile_path() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        return Path(base) / "bl-agent" / "user_profile.json"
    xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(xdg) / "bl-agent" / "user_profile.json"


def _is_blocked_key(key: str) -> str | None:
    low = re.sub(r"[^a-z0-9_]+", "_", str(key or "").strip().lower()).strip("_")
    for term in BLOCKED_KEY_TERMS:
        if low == term or low.startswith(f"{term}_") or low.endswith(f"_{term}") or f"_{term}_" in low:
            return term
        # Catch concatenated forms like 'cardnumber', 'upipin', 'apikey'
        if term.replace("_", "") in low.replace("_", "") and term not in {"pan", "pin"}:
            return term
    return None


def _is_secret_value(key: str, value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    val = value.strip()
    if not val:
        return None
    # Allow normal phone numbers (7-12 digits, optionally +country code) in 'phone'
    low_key = str(key or "").lower()
    for label, pat in _VALUE_SECRET_PATTERNS:
        if label == "card_number" and low_key == "phone":
            continue
        if pat.search(val):
            return label
    return None


def _default_profile_data() -> dict[str, Any]:
    return {
        "full_name": "",
        "email": "",
        "phone": "",
        "default_city": "",
        "default_address": {
            "street": "",
            "landmark": "",
            "city": "",
            "state": "",
            "pincode": "",
        },
        "preferences": {
            "default_budget_currency": "INR",
            "preferred_sites": {},
            "clothing_size": "",
            "seat_preference": "",
            "dietary_preference": "",
            "delivery_note": "",
        },
        "notes": {},
    }


def sanitize_profile_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Strip any blocked/unknown sensitive keys when loading or preparing data for LLM context."""
    clean = _default_profile_data()
    for k, v in (data or {}).items():
        if _is_blocked_key(k):
            continue
        if k in {"full_name", "email", "phone", "default_city"} and isinstance(v, str):
            if _is_secret_value(k, v) is None:
                clean[k] = v.strip()
        elif k == "default_address" and isinstance(v, dict):
            for ak, av in v.items():
                if ak in ALLOWED_ADDRESS_FIELDS and isinstance(av, str) and _is_secret_value(ak, av) is None:
                    clean["default_address"][ak] = av.strip()
        elif k == "preferences" and isinstance(v, dict):
            for pk, pv in v.items():
                if pk in ALLOWED_PREFERENCE_FIELDS and not _is_blocked_key(pk):
                    if pk == "preferred_sites" and isinstance(pv, dict):
                        clean["preferences"]["preferred_sites"] = {
                            str(sk): str(sv)
                            for sk, sv in pv.items()
                            if not _is_blocked_key(str(sk)) and _is_secret_value(str(sk), str(sv)) is None
                        }
                    elif isinstance(pv, str) and _is_secret_value(pk, pv) is None:
                        clean["preferences"][pk] = pv.strip()
        elif k == "notes" and isinstance(v, dict):
            for nk, nv in v.items():
                if not _is_blocked_key(str(nk)) and _is_secret_value(str(nk), nv) is None:
                    clean["notes"][str(nk)] = str(nv).strip()
    return clean


class UserProfileVault:
    """Manages local-only non-sensitive user profile data for forms, shopping, and bookings."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_user_profile_path()
        self._session_overrides: dict[str, Any] = {}

    def load(self) -> dict[str, Any]:
        if not self.path.is_file():
            return _default_profile_data()
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return _default_profile_data()
            return sanitize_profile_dict(raw)
        except Exception as exc:
            logger.debug("Failed loading user profile (%s); using defaults", exc)
            return _default_profile_data()

    def _validate_field_write(self, key: str, value: Any) -> None:
        blocked = _is_blocked_key(key)
        if blocked is not None:
            raise SensitiveFieldError(
                f"Refused to store sensitive field '{key}' (matched blocked term '{blocked}')."
            )
        if isinstance(value, dict):
            for sub_k, sub_v in value.items():
                self._validate_field_write(str(sub_k), sub_v)
            return
        secret_hit = _is_secret_value(key, value)
        if secret_hit is not None:
            raise SensitiveFieldError(
                f"Refused to store secret-shaped value in '{key}' (detected {secret_hit})."
            )

    def set_field(
        self,
        key: str,
        value: Any,
        *,
        persist: bool = True,
        section: str | None = None,
    ) -> dict[str, Any]:
        """Validate & store one non-sensitive field locally (or in session memory only)."""
        clean_key = str(key or "").strip().lower().replace(" ", "_")
        self._validate_field_write(clean_key, value)

        if not persist:
            self._session_overrides[clean_key] = value
            return self.get_effective_profile()

        data = self.load()
        if section == "default_address" or clean_key in ALLOWED_ADDRESS_FIELDS:
            if clean_key not in ALLOWED_ADDRESS_FIELDS:
                raise ValueError(f"Unknown address field: {clean_key}")
            data["default_address"][clean_key] = str(value).strip()
        elif section == "preferences" or clean_key in ALLOWED_PREFERENCE_FIELDS:
            if clean_key not in ALLOWED_PREFERENCE_FIELDS:
                raise ValueError(f"Unknown preference field: {clean_key}")
            data["preferences"][clean_key] = value if clean_key == "preferred_sites" else str(value).strip()
        elif clean_key in {"full_name", "email", "phone", "default_city"}:
            data[clean_key] = str(value).strip()
        else:
            data["notes"][clean_key] = str(value).strip()

        self.save_dict(data)
        return self.get_effective_profile()

    def save_dict(self, data: dict[str, Any]) -> Path:
        """Validate every key/value strictly against blocklist, then write locally (0600 on POSIX)."""
        if not isinstance(data, dict):
            raise ValueError("Profile data must be a dict.")
        for k, v in data.items():
            self._validate_field_write(str(k), v)
        clean = sanitize_profile_dict(data)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(clean, indent=2), encoding="utf-8")
        if sys.platform != "win32":
            try:
                os.chmod(self.path, 0o600)
            except OSError:
                pass
        return self.path

    def get_effective_profile(self) -> dict[str, Any]:
        merged = self.load()
        for k, v in self._session_overrides.items():
            if _is_blocked_key(k) or _is_secret_value(k, v):
                continue
            if k in {"full_name", "email", "phone", "default_city"}:
                merged[k] = str(v).strip()
            elif k in ALLOWED_ADDRESS_FIELDS:
                merged["default_address"][k] = str(v).strip()
            elif k in ALLOWED_PREFERENCE_FIELDS:
                merged["preferences"][k] = v
            else:
                merged["notes"][k] = str(v).strip()
        return merged

    def format_safe_summary(self) -> str:
        """Return compact non-sensitive profile summary safe to pass to planner prompts."""
        p = self.get_effective_profile()
        parts: list[str] = []
        for field in ("full_name", "email", "phone", "default_city"):
            if p.get(field):
                parts.append(f"{field}={p[field]}")
        addr = p.get("default_address") or {}
        addr_vals = [addr.get(k, "") for k in ("street", "landmark", "city", "state", "pincode") if addr.get(k)]
        if addr_vals:
            parts.append("address=" + ", ".join(addr_vals))
        prefs = p.get("preferences") or {}
        for pk in ("default_budget_currency", "clothing_size", "seat_preference", "dietary_preference", "delivery_note"):
            if prefs.get(pk):
                parts.append(f"{pk}={prefs[pk]}")
        notes = p.get("notes") or {}
        for nk, nv in list(notes.items())[:8]:
            if nv:
                parts.append(f"note.{nk}={nv}")
        return "; ".join(parts)

    def apply_voice_remember(self, utterance: str) -> tuple[bool, str]:
        """Handle 'remember my default city is Hyderabad' or 'use name Rahul Sharma for this booking'."""
        text = str(utterance or "").strip().strip(".!")
        m_rem = re.match(
            r"^remember\s+(?:my\s+)?(full\s+name|name|email|phone|default\s+city|city|pincode|clothing\s+size|seat\s+preference|dietary\s+preference|delivery\s+note|password|card\s+number|cvv|otp|upi\s+pin|pan|aadhaar)\s+(?:is\s+|as\s+)(.+)$",
            text,
            re.IGNORECASE,
        )
        if m_rem:
            raw_k = m_rem.group(1).strip().lower()
            val = m_rem.group(2).strip()
            key_map = {
                "name": "full_name",
                "full name": "full_name",
                "city": "default_city",
                "default city": "default_city",
            }
            norm_k = key_map.get(raw_k, raw_k.replace(" ", "_"))
            try:
                self.set_field(norm_k, val, persist=True)
                return True, f"Saved {norm_k} locally: {val}."
            except SensitiveFieldError as exc:
                return True, str(exc)

        m_use = re.match(
            r"^use\s+(name|full\s+name|email|phone|city|pincode)\s+(.+?)(?:\s+for\s+this\s+\w+)?$",
            text,
            re.IGNORECASE,
        )
        if m_use:
            raw_k = m_use.group(1).strip().lower()
            val = m_use.group(2).strip()
            key_map = {"name": "full_name", "full name": "full_name", "city": "default_city"}
            norm_k = key_map.get(raw_k, raw_k.replace(" ", "_"))
            try:
                self.set_field(norm_k, val, persist=False)
                return True, f"Using {norm_k}='{val}' for this session."
            except SensitiveFieldError as exc:
                return True, str(exc)

        return False, ""
