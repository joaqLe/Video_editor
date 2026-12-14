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
    SCRIPT = "script"
    VOICE = "voice"
    RENDER = "render"


# Orden de ejecución. `script` y `voice` no hacen nada si la narración está apagada.
STAGE_ORDER: list[Stage] = [
    Stage.INGEST, Stage.ANALYZE, Stage.SELECT, Stage.SCRIPT, Stage.VOICE, Stage.RENDER,
]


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
    NARRATION = "narration"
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


class Segment(BaseModel):
    """Un corte: el tramo [start, end) del video fuente `source` (índice en `Short.sources`)."""

    start: float
    end: float
    source: int = 0
    note: str = ""  # qué pasa en el tramo (lo escribe la IA)

    @property
    def duration(self) -> float:
        return self.end - self.start


class Selection(BaseModel):
    """El montaje: uno o varios cortes, en el orden en que se ven.

    `start`/`end` describen el primer corte (compatibilidad con la fase 1, que
    solo tenía un tramo). Si `segments` está vacío, el montaje es [start, end)
    del primer video.
    """

    start: float
    end: float
    score: float
    reasons: dict[str, float] = Field(default_factory=dict)
    method: Literal["heuristic", "llm", "manual"] = "heuristic"
    segments: list[Segment] = Field(default_factory=list)
    # Etiquetas de visión: acción, humor, violencia gráfica, etc.
    tags: list[str] = Field(default_factory=list)
    summary: str = ""

    def parts(self) -> list[Segment]:
        return self.segments or [Segment(start=self.start, end=self.end, source=0)]

    @property
    def duration(self) -> float:
        return sum(p.duration for p in self.parts())

    def clip_offsets(self) -> list[float]:
        """Inicio de cada corte en el tiempo del Short."""
        out, t = [], 0.0
        for p in self.parts():
            out.append(t)
            t += p.duration
        return out

    def to_clip_time(self, source: int, t: float) -> float | None:
        """Pasa un instante del video fuente al tiempo del Short (None si quedó fuera)."""
        for offset, p in zip(self.clip_offsets(), self.parts(), strict=True):
            if p.source == source and p.start <= t < p.end:
                return offset + (t - p.start)
        return None


# ---------- Créditos, guion y narración ----------


class Credit(BaseModel):
    """De quién es un video fuente. Se muestra en pantalla y en la descripción."""

    creator: str = ""
    url: str = ""
    platform: str = ""
    # Video propio: no lleva crédito.
    own: bool = False


class SourceRef(BaseModel):
    """Un video fuente del Short y lo que ya se preparó de él."""

    asset_id: str
    credit: Credit = Field(default_factory=Credit)
    media_info: MediaInfo | None = None
    proxy_asset_id: str | None = None
    audio_asset_id: str | None = None


class ScriptLine(BaseModel):
    """Una frase de la narración, anclada al momento del Short en que debe sonar."""

    start: float
    end: float
    text: str
    emotion: str = "neutral"
    pause: float = 0.0  # silencio extra después de la frase


class Script(BaseModel):
    lines: list[ScriptLine] = Field(default_factory=list)
    language: str = "es"
    style: str = ""
    title: str = ""
    description: str = ""
    hashtags: list[str] = Field(default_factory=list)

    @property
    def text(self) -> str:
        return " ".join(line.text for line in self.lines)


class Narration(BaseModel):
    """Voz generada: archivo de audio y palabras con tiempos (en tiempo del Short)."""

    asset_id: str
    provider: str
    voice: str
    duration: float
    words: list[Word] = Field(default_factory=list)
    # Si la voz no cabía, el montaje se alargó o se aceleró la voz.
    tempo: float = 1.0


class RenderOptions(BaseModel):
    framing: Literal["blur", "crop", "blur_zoom"] | None = None
    subtitles: bool = True
    zooms: bool = True
    mute_game_audio: bool = False
    subtitle_style: Literal["neon", "clean"] = "neon"
    # Cuántos dB baja el audio del juego mientras habla la voz.
    duck_db: float = 14.0
    # Muestra "Clip: @creador" arriba durante cada corte de otro creador.
    show_credits: bool = True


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
    # Narración con IA: auto = si hay clave de Claude; on = obligatoria; off = sin voz.
    narration: Literal["auto", "on", "off"] = "auto"
    narration_language: str | None = None
    tts_provider: Literal["auto", "elevenlabs", "edge", "silent"] | None = None
    voice: str | None = None
    # Largo máximo de cada corte cuando se mezclan varios videos.
    max_cut_seconds: float | None = None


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
    # Fase 2: varios videos fuente, guion y voz.
    sources: list[SourceRef] = Field(default_factory=list)
    script: Script | None = None
    narration: Narration | None = None

    def source_refs(self) -> list[SourceRef]:
        """Fuentes del Short; un Short de la fase 1 tiene solo `source_asset_id`."""
        if self.sources:
            return self.sources
        return [SourceRef(asset_id=self.source_asset_id, media_info=self.media_info,
                          proxy_asset_id=self.proxy_asset_id,
                          audio_asset_id=self.audio_asset_id)]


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
