"""Voz con IA (texto a voz) con marcas de tiempo por palabra.

- `ElevenLabsTTS`: la más natural. Usa el endpoint `with-timestamps`, que devuelve
  el tiempo de cada carácter; con eso los subtítulos siguen la voz exacta.
- `EdgeTTS`: gratis, sin cuenta (voces neuronales de Microsoft Edge). Devuelve
  los límites de cada palabra.
- `SilentTTS`: tono suave con tiempos estimados. Solo para pruebas.

Cada proveedor sintetiza una frase y devuelve un MP3/WAV + palabras con tiempos
relativos al inicio de esa frase.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import math
import re
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx
import numpy as np

from ..config import Settings
from ..errors import PipelineError, TransientError
from ..models import Word

log = logging.getLogger(__name__)

ELEVEN_URL = "https://api.elevenlabs.io/v1/text-to-speech/{voice}/with-timestamps"

# Ajustes de voz de ElevenLabs según la emoción que pide el guion.
EMOTION_STYLE = {
    "neutral": (0.5, 0.25),
    "serio": (0.6, 0.15),
    "emocionado": (0.32, 0.55),
    "sorprendido": (0.3, 0.6),
    "gracioso": (0.35, 0.5),
    "tenso": (0.45, 0.4),
}
# Velocidad de Edge TTS según la emoción (sobre la base de EDGE_RATE).
EMOTION_RATE = {"emocionado": 6, "sorprendido": 4, "tenso": -4, "serio": -6}


@dataclass(frozen=True)
class SpeechClip:
    path: Path
    words: list[Word]  # tiempos relativos al inicio del clip


class TTSProvider(Protocol):
    name: str
    voice: str

    def synthesize(self, text: str, out: Path, *, emotion: str = "neutral",
                   previous_text: str = "", next_text: str = "") -> SpeechClip: ...


_WORD_RE = re.compile(r"\S+")


def words_from_characters(text: str, starts: Sequence[float],
                          ends: Sequence[float]) -> list[Word]:
    """Junta tiempos por carácter (ElevenLabs) en tiempos por palabra."""
    words: list[Word] = []
    n = min(len(text), len(starts), len(ends))
    for m in _WORD_RE.finditer(text):
        a, b = m.start(), min(m.end(), n) - 1
        if a >= n or b < a:
            continue
        words.append(Word(start=round(float(starts[a]), 3), end=round(float(ends[b]), 3),
                          text=m.group(0)))
    return words


def estimate_words(text: str, duration: float, offset: float = 0.0) -> list[Word]:
    """Reparte la duración entre las palabras según su largo (si el proveedor no da tiempos)."""
    tokens = text.split()
    if not tokens or duration <= 0:
        return []
    weights = [len(t) + 2 for t in tokens]
    total = sum(weights)
    out, t = [], offset
    for tok, w in zip(tokens, weights, strict=True):
        d = duration * w / total
        out.append(Word(start=round(t, 3), end=round(t + d * 0.92, 3), text=tok))
        t += d
    return out


# ------------------------------------------------------------------ ElevenLabs


class ElevenLabsTTS:
    name = "elevenlabs"

    def __init__(self, settings: Settings, voice: str | None = None,
                 client: httpx.Client | None = None) -> None:
        if not settings.elevenlabs_api_key:
            raise PipelineError("Falta ELEVENLABS_API_KEY", code="tts_no_key")
        self.settings = settings
        self.voice = voice or settings.elevenlabs_voice_id
        self.model = settings.elevenlabs_model_id
        self.client = client or httpx.Client(timeout=120)

    def _request(self, model: str, text: str, emotion: str, previous_text: str,
                 next_text: str) -> httpx.Response:
        stability, style = EMOTION_STYLE.get(emotion, (self.settings.elevenlabs_stability,
                                                       self.settings.elevenlabs_style))
        body: dict[str, Any] = {
            "text": text,
            "model_id": model,
            "voice_settings": {
                "stability": stability,
                "similarity_boost": self.settings.elevenlabs_similarity,
                "style": style,
                "use_speaker_boost": True,
            },
        }
        # Contexto para que la entonación siga entre frases sueltas.
        if previous_text:
            body["previous_text"] = previous_text
        if next_text:
            body["next_text"] = next_text
        try:
            return self.client.post(
                ELEVEN_URL.format(voice=self.voice),
                params={"output_format": "mp3_44100_128"},
                headers={"xi-api-key": self.settings.elevenlabs_api_key},
                json=body,
            )
        except httpx.HTTPError as exc:
            raise TransientError(f"Sin conexión con ElevenLabs: {exc}",
                                 code="tts_unavailable") from exc

    def synthesize(self, text: str, out: Path, *, emotion: str = "neutral",
                   previous_text: str = "", next_text: str = "") -> SpeechClip:
        resp = self._request(self.model, text, emotion, previous_text, next_text)
        fallback = self.settings.elevenlabs_fallback_model_id
        if resp.status_code in (400, 403, 422) and fallback and fallback != self.model:
            # El modelo no está en el plan o no admite timestamps: se usa el de respaldo
            # para el resto del Short.
            log.warning("ElevenLabs rechazó %s (%s); se usa %s", self.model,
                        resp.text[:200], fallback)
            self.model = fallback
            resp = self._request(self.model, text, emotion, previous_text, next_text)
        if resp.status_code == 401:
            raise PipelineError("La clave de ElevenLabs no es válida", code="tts_auth")
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientError(f"ElevenLabs no disponible ({resp.status_code})",
                                 code="tts_unavailable")
        if resp.status_code != 200:
            raise PipelineError(f"ElevenLabs falló ({resp.status_code}): {resp.text[:300]}",
                                code="tts_failed")
        data = resp.json()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(base64.b64decode(data["audio_base64"]))
        align = data.get("alignment") or data.get("normalized_alignment") or {}
        chars = "".join(align.get("characters") or [])
        words = words_from_characters(chars or text,
                                      align.get("character_start_times_seconds") or [],
                                      align.get("character_end_times_seconds") or [])
        return SpeechClip(path=out, words=words)


# ------------------------------------------------------------------ Edge TTS (gratis)


def _rate(base: str, delta: int) -> str:
    m = re.fullmatch(r"([+-]?\d+)%", base.strip())
    value = (int(m.group(1)) if m else 0) + delta
    return f"{value:+d}%"


class EdgeTTS:
    name = "edge"

    def __init__(self, settings: Settings, voice: str | None = None) -> None:
        self.settings = settings
        self.voice = voice or settings.edge_voice

    async def _run(self, text: str, out: Path, rate: str) -> list[Word]:
        try:
            import edge_tts
        except ImportError as exc:
            raise PipelineError("Falta el paquete edge-tts", code="tts_missing") from exc
        comm = edge_tts.Communicate(text, self.voice, rate=rate, boundary="WordBoundary")
        words: list[Word] = []
        out.parent.mkdir(parents=True, exist_ok=True)
        with out.open("wb") as fh:
            async for chunk in comm.stream():
                if chunk["type"] == "audio":
                    fh.write(chunk["data"])
                elif chunk["type"] == "WordBoundary":
                    start = chunk["offset"] / 10_000_000  # unidades de 100 ns
                    dur = chunk["duration"] / 10_000_000
                    words.append(Word(start=round(start, 3), end=round(start + dur, 3),
                                      text=chunk["text"]))
        return words

    def synthesize(self, text: str, out: Path, *, emotion: str = "neutral",
                   previous_text: str = "", next_text: str = "") -> SpeechClip:
        rate = _rate(self.settings.edge_rate, EMOTION_RATE.get(emotion, 0))
        try:
            words = asyncio.run(self._run(text, out, rate))
        except PipelineError:
            raise
        except Exception as exc:  # red, servicio caído, voz inexistente
            raise TransientError(f"Edge TTS falló: {exc}", code="tts_unavailable") from exc
        if not out.exists() or out.stat().st_size == 0:
            raise PipelineError("Edge TTS no devolvió audio", code="tts_failed")
        return SpeechClip(path=out, words=words)


# ------------------------------------------------------------------ silencio (pruebas)


class SilentTTS:
    """Tono suave con la duración de una lectura real. No usa red."""

    name = "silent"
    voice = "tono"

    def synthesize(self, text: str, out: Path, *, emotion: str = "neutral",
                   previous_text: str = "", next_text: str = "") -> SpeechClip:
        rate = 24_000
        duration = max(0.6, len(text.split()) / 2.6)
        t = np.arange(int(rate * duration)) / rate
        env = np.minimum(1.0, np.minimum(t, duration - t) * 20)
        samples = (0.25 * env * np.sin(2 * math.pi * 220 * t) * 32767).astype(np.int16)
        out = out.with_suffix(".wav")
        out.parent.mkdir(parents=True, exist_ok=True)
        with wave.open(str(out), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(rate)
            wf.writeframes(samples.tobytes())
        return SpeechClip(path=out, words=estimate_words(text, duration))


def build_tts(settings: Settings, provider: str | None = None,
              voice: str | None = None) -> TTSProvider:
    choice = provider or settings.tts_provider
    if choice == "auto":
        choice = "elevenlabs" if settings.elevenlabs_api_key else "edge"
    if choice == "elevenlabs":
        return ElevenLabsTTS(settings, voice)
    if choice == "silent":
        return SilentTTS()
    return EdgeTTS(settings, voice)
