from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="VISIONAGENT_", env_file=".env", extra="ignore")

    model: str = "gemini-3.7-flash"
    adb_path: str = "adb"
    max_turns: int = 120
    turn_timeout_s: int = 1800
    action_timeout_s: int = 30
    settle_poll_interval_s: float = 0.3
    settle_max_wait_s: float = 5.0
    max_text_length: int = 500
    runs_dir: str = "runs"
    projects_dir: str = "projects"

    # Comma-separated package allowlist. Empty means "any package the device reports"
    # is a valid launch/stop target -- still subject to package-name syntax validation.
    allowed_packages: str = ""

    @property
    def allowed_packages_list(self) -> list[str]:
        return [p.strip() for p in self.allowed_packages.split(",") if p.strip()]


class GeminiSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="", env_file=".env", extra="ignore")

    gemini_api_key: str = ""
    openai_api_key: str = ""


# Available models for the web UI model picker
AVAILABLE_MODELS = [
    {"id": "gemini-3.7-flash", "provider": "gemini"},
    {"id": "gemini-3.1-flash-live-preview", "provider": "gemini"},
    {"id": "gemini-robotics-er-2-streaming-preview", "provider": "gemini"},
    {"id": "gpt-5.6-luna", "provider": "openai"},
    {"id": "gpt-5.6-sol", "provider": "openai"},
]

# Model ids routed through llm/live.py (Gemini Live API / BidiGenerateContent
# websocket transport). Live-family ids contain "live" (or "native-audio");
# the robotics ER streaming model speaks the same protocol without either.
_LIVE_TRANSPORT_MARKERS = ("live", "native-audio", "streaming")


def uses_live_transport(model_id: str) -> bool:
    return any(marker in model_id for marker in _LIVE_TRANSPORT_MARKERS)
