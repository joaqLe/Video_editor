"""Configuración del worker leída desde variables de entorno (.env)."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Infraestructura ---
    redis_url: str = "redis://localhost:6379/0"
    database_url: str = "postgresql://postgres:postgres@localhost:5432/shorts"
    queue_name: str = "shorts"
    # Token compartido entre la web (Next.js) y el Engine API.
    engine_internal_token: str = Field(default="dev-internal-token", min_length=8)
    # Usuario por defecto mientras no exista login (fase 3).
    default_user_id: str = "00000000-0000-0000-0000-000000000001"

    # --- Almacenamiento ---
    storage_driver: Literal["local", "supabase"] = "local"
    local_storage_dir: Path = Path("./data/storage")
    work_dir: Path = Path("./data/work")
    supabase_url: str = ""
    supabase_service_role_key: str = ""

    # --- Transcripción ---
    transcriber: Literal["faster-whisper", "sidecar", "none"] = "faster-whisper"
    whisper_model: str = "small"
    whisper_device: str = "auto"
    whisper_compute_type: str = "int8"
    whisper_language: str | None = None  # None = detección automática

    # --- Render ---
    output_width: int = 1080
    output_height: int = 1920
    output_fps: int = 30
    target_lufs: float = -14.0
    video_crf: int = 20
    video_preset: str = "veryfast"
    subtitle_font: str = "DejaVu Sans"
    subtitle_fonts_dir: Path | None = None
    framing: Literal["blur", "crop", "blur_zoom"] = "blur_zoom"

    # --- Selección ---
    min_clip_seconds: float = 20.0
    max_clip_seconds: float = 50.0
    target_clip_seconds: float = 32.0

    @field_validator("whisper_language", "subtitle_fonts_dir", mode="before")
    @classmethod
    def _empty_to_none(cls, value: object) -> object:
        """En el .env, `CLAVE=` (vacío) significa "sin valor"."""
        return None if isinstance(value, str) and not value.strip() else value


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
