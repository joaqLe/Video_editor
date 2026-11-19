"""Transcripción con marcas de tiempo por palabra.

- `FasterWhisperTranscriber`: el real. Descarga el modelo la primera vez
  (queda en caché en ~/.cache/huggingface).
- `SidecarTranscriber`: lee `<video>.words.json` si existe. Sirve para pruebas
  y para corregir una transcripción a mano.
- `NullTranscriber`: sin transcripción (video sin voz o sin modelo disponible).
"""

from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any, Protocol

from ..config import Settings
from ..errors import PipelineError
from ..models import Transcript, Word

log = logging.getLogger(__name__)


class Transcriber(Protocol):
    def transcribe(self, audio: Path, *, language: str | None = None) -> Transcript: ...


class NullTranscriber:
    def transcribe(self, audio: Path, *, language: str | None = None) -> Transcript:
        return Transcript(language=language, words=[])


class SidecarTranscriber:
    """Busca un JSON con palabras junto al archivo original.

    Formato: {"language": "es", "words": [{"start": 0.1, "end": 0.4, "text": "hola"}]}
    """

    def __init__(self, sidecar: Path | None = None) -> None:
        self.sidecar = sidecar

    def transcribe(self, audio: Path, *, language: str | None = None) -> Transcript:
        path = self.sidecar or audio.with_suffix(".words.json")
        if not path.exists():
            log.warning("No hay transcripción sidecar en %s; se sigue sin subtítulos", path)
            return Transcript(language=language, words=[])
        try:
            return Transcript.model_validate(json.loads(path.read_text("utf-8")))
        except (json.JSONDecodeError, ValueError) as exc:
            raise PipelineError(f"Transcripción sidecar inválida: {exc}") from exc


class FasterWhisperTranscriber:
    """faster-whisper con VAD y marcas por palabra. El modelo se carga una vez por proceso."""

    _model: Any = None
    _model_key: tuple[str, str, str] | None = None
    _lock = threading.Lock()

    def __init__(self, model: str, device: str = "auto", compute_type: str = "int8") -> None:
        self.model_name = model
        self.device = device
        self.compute_type = compute_type

    def _load(self) -> Any:
        key = (self.model_name, self.device, self.compute_type)
        with self._lock:
            cls = FasterWhisperTranscriber
            if cls._model is None or cls._model_key != key:
                try:
                    from faster_whisper import WhisperModel
                except ImportError as exc:
                    raise PipelineError("faster-whisper no está instalado") from exc
                log.info("Cargando faster-whisper '%s' (%s/%s)", *key)
                try:
                    FasterWhisperTranscriber._model = WhisperModel(
                        self.model_name, device=self.device, compute_type=self.compute_type
                    )
                except Exception as exc:  # descarga fallida, modelo inexistente, etc.
                    raise PipelineError(
                        f"No se pudo cargar el modelo de Whisper '{self.model_name}': {exc}",
                        code="whisper_unavailable",
                    ) from exc
                FasterWhisperTranscriber._model_key = key
            return FasterWhisperTranscriber._model

    def transcribe(self, audio: Path, *, language: str | None = None) -> Transcript:
        model = self._load()
        try:
            segments, info = model.transcribe(
                str(audio),
                language=language,
                word_timestamps=True,
                vad_filter=True,
                vad_parameters={"min_silence_duration_ms": 400},
                beam_size=5,
                condition_on_previous_text=False,
            )
            words: list[Word] = []
            for seg in segments:
                for w in seg.words or []:
                    text = w.word.strip()
                    if text:
                        words.append(Word(start=round(w.start, 3), end=round(w.end, 3),
                                          text=text, probability=round(w.probability, 3)))
        except Exception as exc:
            raise PipelineError(f"Falló la transcripción: {exc}", code="whisper_failed") from exc
        return Transcript(language=info.language, words=words)


def build_transcriber(settings: Settings) -> Transcriber:
    if settings.transcriber == "sidecar":
        return SidecarTranscriber()
    if settings.transcriber == "none":
        return NullTranscriber()
    return FasterWhisperTranscriber(
        settings.whisper_model, settings.whisper_device, settings.whisper_compute_type
    )
