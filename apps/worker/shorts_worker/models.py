"""Tipos de dominio compartidos por todas las etapas del pipeline."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, Field


class Stage(StrEnum):
    INGEST = "ingest"
    ANALYZE = "analyze"
    SELECT = "select"
    RENDER = "render"


# Orden de ejecución. Las fases siguientes insertan `script` y `voice` antes de `render`.
STAGE_ORDER: list[Stage] = [Stage.INGEST, Stage.ANALYZE, Stage.SELECT, Stage.RENDER]


class JobStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


class ShortStatus(StrEnum):
    DRAFT = "draft"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


class AssetKind(StrEnum):
    SOURCE = "source"
    PROXY = "proxy"
    AUDIO = "audio"
    KEYFRAME = "keyframe"
    SUBTITLES = "subtitles"
    RENDER = "render"


# ---------- Medios ----------


class MediaInfo(BaseModel):
    duration: float
    width: int
    height: int
    fps: float
    has_audio: bool
    video_codec: str
    audio_codec: str | None = None
    rotation: int = 0

    @property
    def display_size(self) -> tuple[int, int]:
        """Tamaño tal como se ve (los videos de iPhone vienen rotados 90°)."""
        if abs(self.rotation) % 180 == 90:
            return self.height, self.width
        return self.width, self.height


class Asset(BaseModel):
    id: str
    user_id: str
    kind: AssetKind
    storage_key: str
    mime_type: str
    duration: float | None = None
    width: int | None = None
    height: int | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


# ---------- Análisis ----------


class Word(BaseModel):
    start: float
    end: float
    text: str
    probability: float = 1.0


class Transcript(BaseModel):
    language: str | None = None
    words: list[Word] = Field(default_factory=list)

    def words_between(self, start: float, end: float) -> list[Word]:
        return [w for w in self.words if w.end > start and w.start < end]


class Scene(BaseModel):
    start: float
    end: float


class Peak(BaseModel):
    time: float
    score: float  # z-score de la energía en ese punto


class Keyframe(BaseModel):
    time: float
    storage_key: str
    scene_index: int


class Analysis(BaseModel):
    duration: float
    transcript: Transcript
    scenes: list[Scene]
    peaks: list[Peak]
    keyframes: list[Keyframe] = Field(default_factory=list)
    # Energía (dB RMS) cada `energy_hop` segundos; la usa la selección.
    energy: list[float] = Field(default_factory=list)
    energy_hop: float = 0.5


# ---------- Selección y render ----------


class Selection(BaseModel):
    start: float
    end: float
    score: float
    reasons: dict[str, float] = Field(default_factory=dict)
    method: Literal["heuristic", "llm", "manual"] = "heuristic"

    @property
    def duration(self) -> float:
        return self.end - self.start


class RenderOptions(BaseModel):
    framing: Literal["blur", "crop", "blur_zoom"] | None = None
    subtitles: bool = True
    zooms: bool = True
    mute_game_audio: bool = False
    subtitle_style: Literal["neon", "clean"] = "neon"


class PipelineOptions(BaseModel):
    """Opciones que llegan con el pedido de crear un Short."""

    render: RenderOptions = Field(default_factory=RenderOptions)
    min_seconds: float | None = None
    max_seconds: float | None = None
    target_seconds: float | None = None
    # Fuerza el fragmento (útil para pruebas y para el editor manual).
    manual_start: float | None = None
    manual_end: float | None = None
    language: str | None = None


class Short(BaseModel):
    id: str
    user_id: str
    source_asset_id: str
    prompt: str = ""
    status: ShortStatus = ShortStatus.DRAFT
    options: PipelineOptions = Field(default_factory=PipelineOptions)
    media_info: MediaInfo | None = None
    proxy_asset_id: str | None = None
    audio_asset_id: str | None = None
    selection: Selection | None = None
    render_asset_id: str | None = None
    version: int = 1
    error: str | None = None


class Job(BaseModel):
    id: str
    short_id: str
    stage: Stage | None = None
    status: JobStatus = JobStatus.QUEUED
    progress: int = 0
    message: str = ""
    error: str | None = None
    attempts: int = 0
    created_at: datetime | None = None
    updated_at: datetime | None = None
