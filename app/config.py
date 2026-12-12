from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Immich
    immich_url: str = "http://immich_server:2283"
    immich_api_key: str = ""
    wardrobe_album_id: str = ""

    # Postgres
    database_url: str = "postgresql://wardrobe:wardrobe@postgres:5432/wardrobe"

    # Local models (OpenAI-compatible)
    local_base_url: str = "http://ai-box:11434/v1"
    local_api_key: str = "ollama"
    local_vision_model: str = "qwen3-vl"
    local_text_model: str = "qwen3-vl"
    local_extra_body: dict = {}  # e.g. {"think": false} or {"reasoning_effort": "none"}

    # Cloud second opinion
    cloud_base_url: str = "https://openrouter.ai/api/v1"
    cloud_api_key: str = ""
    cloud_review_model: str = ""
    cloud_extra_body: dict = {}
    fallback_to_cloud: bool = False

    # Defaults
    default_location: str = "Dublin"
    default_lat: float = 53.3498
    default_lon: float = -6.2603
    tz: str = "Europe/Dublin"
    sync_cron: str = "0 */6 * * *"
    auto_accept_confidence: float = 0.7
    max_candidate_images: int = 6
    llm_timeout_s: float = 300.0

    # Fetcher
    browserless_url: str = ""  # e.g. http://browserless:3000
    browserless_token: str = ""

    # Service
    api_token: str = ""  # if set, every request needs "Authorization: Bearer <token>"
    public_base_url: str = "http://wardrobe-engine:8000"  # how YETI reaches /files
    notify_webhook_url: str = ""  # Discord webhook for scheduled sync reports
    prompts_dir: Path = Path(__file__).resolve().parent.parent / "prompts"
    cache_dir: Path = Path("/app/cache")

    @field_validator("local_extra_body", "cloud_extra_body", mode="before")
    @classmethod
    def _parse_json(cls, v):
        if isinstance(v, str):
            return json.loads(v) if v.strip() else {}
        return v or {}


@lru_cache
def get_settings() -> Settings:
    return Settings()
