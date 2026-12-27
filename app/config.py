from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from PIL import ImageColor
from pydantic import field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

# Settings from before models moved behind LiteLLM. Starting with any of them set is an error,
# so a stale .env can't silently send calls somewhere you didn't mean.
REMOVED = {
    "CLOUD_API_KEY": "the review model's key now lives in LiteLLM; set LLM_API_KEY to the wardrobe key",
    "CLOUD_REVIEW_MODEL": "use REVIEW_MODEL (a LiteLLM model name, e.g. wardrobe-review)",
    "CLOUD_BASE_URL": "use LLM_BASE_URL (LiteLLM, e.g. http://litellm:4000/v1)",
    "CLOUD_EXTRA_BODY": "provider settings live in LiteLLM's routes",
    "LOCAL_BASE_URL": "use LLM_BASE_URL (LiteLLM, e.g. http://litellm:4000/v1)",
    "LOCAL_API_KEY": "use LLM_API_KEY (the wardrobe LiteLLM key)",
    "LOCAL_VISION_MODEL": "use VISION_MODEL (e.g. wardrobe-vision)",
    "LOCAL_TEXT_MODEL": "use TEXT_MODEL (e.g. wardrobe-text)",
    "LOCAL_EXTRA_BODY": "thinking is switched off in LiteLLM's routes; the app sends no model settings",
    "FALLBACK_TO_CLOUD": "use FALLBACK_MODEL (a LiteLLM model name; empty = off)",
    "BROWSER_WS_URL": "use BROWSERLESS_URL",
}


class ConfigError(RuntimeError):
    pass


class Settings(BaseSettings):
    # extra="allow" so removed names found in .env show up in model_extra and can be refused
    model_config = SettingsConfigDict(env_file=".env", extra="allow")

    # Immich (published port on the host, like ShotListed)
    immich_url: str = "http://host.docker.internal:2283"
    immich_api_key: str = ""
    wardrobe_album_id: str = ""

    # Postgres
    database_url: str = "postgresql://wardrobe:wardrobe@postgres:5432/wardrobe"

    # Models: every call goes through LiteLLM
    llm_base_url: str = "http://litellm:4000/v1"
    llm_api_key: str = ""
    vision_model: str = "wardrobe-vision"   # catalogue, buy_or_skip
    text_model: str = "wardrobe-text"       # gaps, outfits
    review_model: str = "wardrobe-review"   # buy_review (empty = no second opinion)
    fallback_model: str = ""                # empty = off; retries vision/text stages when their route fails
    llm_timeout_s: float = 180.0
    max_images_per_call: int = 6

    # Defaults
    default_location: str = "Dublin"
    default_lat: float = 53.3498
    default_lon: float = -6.2603
    tz: str = "Europe/Dublin"
    sync_cron: str = "0 */6 * * *"
    auto_accept_confidence: float = 0.7
    max_candidate_images: int = 6

    cutout_model: str = "birefnet-general"  # a local rembg model; its weights are baked into the image
    cutout_max_memory_mb: int = 10240       # the cut-out process is stopped above this

    collage_background: str = "#F4F0E8"     # any CSS colour
    collage_labels: bool = False             # caption each collage with the outfit's name

    # Fetcher (outside content: every URL goes through app.safefetch)
    fetch_blocked_domains: Annotated[list[str], NoDecode] = []
    browserless_url: str = ""
    browserless_token: str = ""

    # Service
    api_token: str = ""  # required: the service refuses to start without it
    public_base_url: str = "http://wardrobe-engine:8000"
    notify_webhook_url: str = ""
    prompts_dir: Path = Path(__file__).resolve().parent.parent / "prompts"
    cache_dir: Path = Path("/app/data")

    @field_validator("collage_background")
    @classmethod
    def _colour(cls, v):
        ImageColor.getrgb(v)  # raises on a typo, at startup rather than at the first collage
        return v

    @field_validator("fetch_blocked_domains", mode="before")
    @classmethod
    def _domains(cls, v):
        if isinstance(v, str):
            v = v.split(",")
        return [d.strip().lower().lstrip(".") for d in (v or []) if d and d.strip()]

    def check_removed(self) -> None:
        found = [k for k in REMOVED if k in os.environ]
        found += [k.upper() for k in (self.model_extra or {}) if k.upper() in REMOVED and k.upper() not in found]
        if found:
            lines = "\n".join(f"  {k}: {REMOVED[k]}" for k in found)
            raise ConfigError(f"These settings are no longer used. Remove them from .env:\n{lines}")

    def check_required(self) -> None:
        """Called at startup (not under tests that skip the app's lifespan)."""
        self.check_removed()
        missing = [name for name, val in (("API_TOKEN", self.api_token), ("LLM_API_KEY", self.llm_api_key))
                   if not val]
        if missing:
            raise ConfigError(f"Set {', '.join(missing)} in .env before starting "
                              "(API_TOKEN: openssl rand -hex 32; LLM_API_KEY: the wardrobe LiteLLM key)")


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    s.check_removed()
    return s
