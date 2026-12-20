"""Typed configuration with explicit root & orchestrator .env loading and hot-reload."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv, set_key
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

ORCHESTRATOR_DIR = Path(__file__).resolve().parent
REPO_ROOT = ORCHESTRATOR_DIR.parent
ROOT_ENV_PATH = REPO_ROOT / ".env"
ORCHESTRATOR_ENV_PATH = ORCHESTRATOR_DIR / ".env"
APP_SLUG = "bl-agent"
APP_NAME = os.environ.get("APP_NAME", "").strip() or "Desktop Agent"
DEFAULT_GEMINI_LIVE_MODEL = "gemini-4-live"
RETIRED_GEMINI_LIVE_MODELS = frozenset(
    {
        "gemini-2.0-flash-live-001",
        "gemini-live-2.5-flash-preview",
        "gemini-3.1-flash-live-preview",
        "gemini-2.5-flash-native-audio-preview-12-2025",
    }
)


def load_env_files() -> list[Path]:
    """Explicitly load .env from repository root and orchestrator/ directory."""
    loaded: list[Path] = []
    for candidate in (ROOT_ENV_PATH, ORCHESTRATOR_ENV_PATH, Path.cwd() / ".env"):
        if candidate.is_file():
            load_dotenv(candidate, override=False)
            if candidate not in loaded:
                loaded.append(candidate)
    return loaded


load_env_files()


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables and .env."""

    model_config = SettingsConfigDict(
        env_file=(str(ROOT_ENV_PATH), str(ORCHESTRATOR_ENV_PATH)),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    gemini_api_key: str = Field(default="", description="Google Gemini API key")
    google_api_key: str = Field(default="", description="Alternate Google API key env var")
    gemini_live_model: str = Field(
        default=DEFAULT_GEMINI_LIVE_MODEL,
        description="Gemini Live bidirectional streaming model ID",
    )
    gemini_text_model: str = Field(
        default="gemini-2.5-flash",
        description="Gemini text & tool-calling model ID",
    )

    orchestrator_host: str = Field(default="127.0.0.1")
    orchestrator_port: int = Field(default=8765)

    cdp_endpoint: str = Field(default="http://127.0.0.1:9222")
    cdp_port: int = Field(default=9222)

    audio_sample_rate: int = Field(default=16000)
    typing_chunk_size: int = Field(default=4)
    typing_interval_ms: int = Field(default=12)
    abort_grace_ms: int = Field(default=50)

    app_match_threshold: float = Field(default=62.0)
    extra_app_dirs: str = Field(default="")
    enable_on_demand_screen_frame: bool = Field(
        default=False,
        description="Optional <=1 FPS JPEG screen frame attachment for non-Tier-1 windows (off by default for privacy/quota).",
    )
    enable_smart_transcribe: bool = Field(
        default=False,
        description="Optional flag to route dictation-only sessions to gemini-transcribe-live-1 (mode='SMART'). Off by default to preserve free-tier quota.",
    )
    max_steps: int = Field(
        default=20,
        description="Maximum iterations for the multi-step Skydive agent loop (MAX_STEPS).",
    )
    max_wall_time_s: float = Field(
        default=120.0,
        description="Maximum wall-clock seconds per multi-step agent loop run (MAX_WALL_TIME_S).",
    )
    task_planner_model: str = Field(
        default="gemini-4-hydrogen",
        description="Planner model ID for step-by-step action selection (TASK_PLANNER_MODEL).",
    )
    enable_computer_use_fallback: bool = Field(
        default=False,
        description="Optional paid visual fallback using types.ComputerUse when DOM/UIA stalls (ENABLE_COMPUTER_USE_FALLBACK).",
    )
    computer_use_model: str = Field(
        default="gemini-3.8-flash",
        description="Gemini Computer Use model ID when visual fallback is enabled (COMPUTER_USE_MODEL).",
    )
    log_level: str = Field(default="INFO")

    @model_validator(mode="after")
    def _resolve_api_key(self) -> "Settings":
        if not self.gemini_api_key.strip() and self.google_api_key.strip():
            self.gemini_api_key = self.google_api_key.strip()
        if not self.gemini_api_key.strip():
            env_fallback = (
                os.environ.get("GEMINI_API_KEY")
                or os.environ.get("GOOGLE_API_KEY")
                or ""
            ).strip()
            if env_fallback:
                self.gemini_api_key = env_fallback
        live_model = (self.gemini_live_model or "").strip()
        if not live_model or live_model.lower() in RETIRED_GEMINI_LIVE_MODELS:
            self.gemini_live_model = DEFAULT_GEMINI_LIVE_MODEL
        return self

    @property
    def effective_api_key(self) -> str:
        key = self.gemini_api_key.strip()
        if not key or key == "your_gemini_api_key_here":
            return ""
        return key

    @property
    def extra_app_dir_paths(self) -> list[Path]:
        if not self.extra_app_dirs.strip():
            return []
        sep = ";" if ";" in self.extra_app_dirs else ","
        return [
            Path(p.strip())
            for p in self.extra_app_dirs.split(sep)
            if p.strip()
        ]


def persist_api_key(api_key: str, target_env: Path | None = None) -> Path:
    """Persist GEMINI_API_KEY to .env and update current process environment."""
    cleaned = api_key.strip()
    env_path = target_env or ROOT_ENV_PATH
    if not env_path.exists():
        env_path.parent.mkdir(parents=True, exist_ok=True)
        env_path.write_text("", encoding="utf-8")
    set_key(str(env_path), "GEMINI_API_KEY", cleaned)
    os.environ["GEMINI_API_KEY"] = cleaned
    get_settings.cache_clear()
    return env_path


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached singleton Settings instance."""
    load_env_files()
    return Settings()
