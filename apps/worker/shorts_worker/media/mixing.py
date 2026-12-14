"""Audio del Short: une el audio de los cortes, arma la pista de narración y la mezcla
con el juego bajando el volumen del juego mientras habla la voz (ducking).

Todo se hace con numpy sobre WAV de 48 kHz para que el resultado sea predecible
y fácil de probar; ffmpeg solo decodifica y corta.
"""

from __future__ import annotations

import logging
import wave
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import numpy.typing as npt

from ..ai.tts import estimate_words
from ..errors import MediaError
from ..models import Word
from . import ffmpeg

log = logging.getLogger(__name__)

RATE = 48_000
Audio = npt.NDArray[np.float32]


# ------------------------------------------------------------------ E/S


def read_wav(path: Path, channels: int = 2) -> Audio:
    """Lee un WAV PCM16 como float32 (n, channels)."""
    try:
        with wave.open(str(path), "rb") as wf:
            ch = wf.getnchannels()
            raw = wf.readframes(wf.getnframes())
    except (wave.Error, FileNotFoundError) as exc:
        raise MediaError(f"WAV inválido: {exc}") from exc
    data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    data = data.reshape(-1, ch)
    if ch == channels:
        return data
    mono = data.mean(axis=1, keepdims=True)
    return np.repeat(mono, channels, axis=1) if channels > 1 else mono


def write_wav(path: Path, audio: Audio) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(audio.shape[1])
        wf.setsampwidth(2)
        wf.setframerate(RATE)
        wf.writeframes(pcm.tobytes())
    return path


def decode(src: Path, dst: Path, *, channels: int = 2, start: float | None = None,
           duration: float | None = None, tempo: float = 1.0) -> Audio:
    """Decodifica (y opcionalmente corta o acelera) cualquier audio a WAV 48 kHz."""
    args: list[str] = []
    if start is not None:
        args += ["-ss", f"{start:.3f}"]
    if duration is not None:
        args += ["-t", f"{duration:.3f}"]
    args += ["-i", str(src), "-vn"]
    if abs(tempo - 1.0) > 1e-3:
        args += ["-af", f"atempo={tempo:.4f}"]
    args += ["-ac", str(channels), "-ar", str(RATE), "-c:a", "pcm_s16le", str(dst)]
    dst.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg.run(args)
    return read_wav(dst, channels)


def _fit(audio: Audio, n: int) -> Audio:
    if len(audio) >= n:
        return audio[:n]
    pad = np.zeros((n - len(audio), audio.shape[1]), dtype=np.float32)
    return np.concatenate([audio, pad])


def _fade_edges(audio: Audio, seconds: float = 0.015) -> Audio:
    k = min(len(audio) // 2, int(RATE * seconds))
    if k <= 1:
        return audio
    ramp = np.linspace(0.0, 1.0, k, dtype=np.float32)[:, None]
    audio = audio.copy()
    audio[:k] *= ramp
    audio[-k:] *= ramp[::-1]
    return audio


# ------------------------------------------------------------------ audio de los cortes


@dataclass(frozen=True)
class AudioPart:
    source: Path
    start: float
    duration: float
    has_audio: bool


def game_audio(parts: Sequence[AudioPart], work: Path) -> Audio:
    """Une el audio de cada corte, con fundidos de 15 ms para que no haya clics."""
    chunks: list[Audio] = []
    for i, p in enumerate(parts):
        n = int(round(p.duration * RATE))
        if p.has_audio:
            a = decode(p.source, work / f"part_{i:02d}.wav", start=p.start, duration=p.duration)
        else:
            a = np.zeros((n, 2), dtype=np.float32)
        chunks.append(_fade_edges(_fit(a, n)))
    if not chunks:
        return np.zeros((0, 2), dtype=np.float32)
    return np.concatenate(chunks)


# ------------------------------------------------------------------ narración


@dataclass(frozen=True)
class LineAudio:
    """Una frase ya sintetizada, con el momento deseado en que debe empezar."""

    wanted_start: float
    path: Path
    words: list[Word]  # relativos al inicio del clip de voz
    text: str = ""


@dataclass(frozen=True)
class NarrationTrack:
    audio: Audio  # mono (n, 1)
    words: list[Word]  # en tiempo del Short
    tempo: float
    dropped_lines: int


def _layout(durations: Sequence[float], wanted: Sequence[float], gap: float) -> list[float]:
    starts: list[float] = []
    prev_end = 0.0
    for d, w in zip(durations, wanted, strict=True):
        t = max(w, prev_end + (gap if starts else 0.0))
        starts.append(t)
        prev_end = t + d
    return starts


def build_narration(lines: Sequence[LineAudio], total: float, work: Path, *,
                    gap: float = 0.12, max_tempo: float = 1.25,
                    tail: float = 0.35) -> NarrationTrack:
    """Coloca cada frase en su momento sin que se pisen.

    Si la voz no entra en el Short, primero junta las frases, después acelera la voz
    (hasta `max_tempo`, sin cambiar el tono) y, como último recurso, quita las
    últimas frases.
    """
    n_total = int(round(total * RATE))
    if not lines:
        return NarrationTrack(np.zeros((n_total, 1), np.float32), [], 1.0, 0)

    clips = [decode(ln.path, work / f"voice_{i:02d}.wav", channels=1)
             for i, ln in enumerate(lines)]
    durations = [len(c) / RATE for c in clips]
    wanted = [ln.wanted_start for ln in lines]
    limit = total - tail

    tempo = 1.0
    starts = _layout(durations, wanted, gap)
    if starts[-1] + durations[-1] > limit:
        speech = sum(durations) + gap * (len(lines) - 1)
        available = max(0.1, limit - wanted[0])
        tempo = min(max_tempo, max(1.0, speech / available))
        if tempo > 1.0:
            clips = [decode(ln.path, work / f"voice_{i:02d}_fast.wav", channels=1, tempo=tempo)
                     for i, ln in enumerate(lines)]
            durations = [len(c) / RATE for c in clips]
        starts = _layout(durations, wanted, gap)

    keep = len(lines)
    while keep > 1 and starts[keep - 1] + durations[keep - 1] > limit:
        keep -= 1
    if keep < len(lines):
        log.warning("La narración no entraba: se quitaron %d frases", len(lines) - keep)

    track = np.zeros((n_total, 1), dtype=np.float32)
    words: list[Word] = []
    for i in range(keep):
        a = int(round(starts[i] * RATE))
        clip = clips[i][: max(0, n_total - a)]
        track[a:a + len(clip)] += clip
        line_words = lines[i].words or estimate_words(lines[i].text, len(clips[i]) / RATE * tempo)
        for w in line_words:
            ws, we = starts[i] + w.start / tempo, starts[i] + w.end / tempo
            if ws < total:
                words.append(Word(start=round(ws, 3), end=round(min(we, total), 3),
                                  text=w.text, probability=w.probability))
    return NarrationTrack(track, words, round(tempo, 3), len(lines) - keep)


# ------------------------------------------------------------------ mezcla


def _rms_db(audio: Audio, active: npt.NDArray[np.bool_] | None = None) -> float:
    x = audio if active is None else audio[active]
    if x.size == 0:
        return -120.0
    return float(20 * np.log10(max(1e-9, float(np.sqrt(np.mean(x.astype(np.float64) ** 2))))))


def _gain_to(audio: Audio, current_db: float, target_db: float, max_boost_db: float = 18) -> Audio:
    if current_db < -90:
        return audio
    return audio * np.float32(10 ** (min(max_boost_db, target_db - current_db) / 20))


def speech_activity(voice: Audio, *, frame: float = 0.01, threshold_db: float = -42) -> (
        npt.NDArray[np.bool_]):
    """Por cada muestra: ¿está hablando la voz? (con 150 ms de margen antes y después)."""
    hop = int(RATE * frame)
    n = len(voice)
    frames = max(1, n // hop)
    x = voice[: frames * hop, 0].reshape(frames, hop)
    db = 20 * np.log10(np.maximum(1e-9, np.sqrt(np.mean(x.astype(np.float64) ** 2, axis=1))))
    active = db > threshold_db
    pad = int(0.15 / frame)
    if pad and active.any():
        kernel = np.ones(2 * pad + 1)
        active = np.convolve(active.astype(float), kernel, mode="same") > 0
    per_sample = np.repeat(active, hop)
    return _fit(per_sample[:, None].astype(np.float32), n)[:, 0] > 0.5


def duck_gain(active: npt.NDArray[np.bool_], duck_db: float, *, attack: float = 0.08,
              release: float = 0.4, frame: float = 0.01) -> npt.NDArray[np.float32]:
    """Curva de ganancia del juego: baja rápido cuando entra la voz y sube lento al salir."""
    hop = int(RATE * frame)
    n = len(active)
    frames = max(1, int(np.ceil(n / hop)))
    act = np.zeros(frames * hop, dtype=bool)
    act[:n] = active
    act_f = act.reshape(frames, hop).any(axis=1)
    low = 10 ** (-duck_db / 20)
    a_coef = np.exp(-frame / attack)
    r_coef = np.exp(-frame / release)
    g = np.empty(frames, dtype=np.float32)
    cur = 1.0
    for i, on in enumerate(act_f):
        target = low if on else 1.0
        coef = a_coef if target < cur else r_coef
        cur = target + (cur - target) * coef
        g[i] = cur
    return np.repeat(g, hop)[:n]


@dataclass(frozen=True)
class MixResult:
    path: Path
    voice_db: float
    game_db: float


def mix(game: Audio, voice: Audio | None, out: Path, *, duck_db: float = 14.0,
        mute_game: bool = False, voice_db: float = -16.0, game_db: float = -25.0) -> MixResult:
    """Mezcla final en estéreo. La normalización a -14 LUFS se hace después, en el render."""
    n = len(game)
    game = np.zeros_like(game) if mute_game else game
    if voice is None or not np.any(voice):
        out_audio = game
        return MixResult(write_wav(out, _soft_limit(out_audio)), -120.0, _rms_db(game))

    voice = _fit(voice, n)
    active = speech_activity(voice)
    voice = _gain_to(voice, _rms_db(voice, active), voice_db)
    if not mute_game:
        game = _gain_to(game, _rms_db(game), game_db, max_boost_db=6)
        game = game * duck_gain(active, duck_db)[:, None]
    out_audio = game + np.repeat(voice, 2, axis=1)
    return MixResult(write_wav(out, _soft_limit(out_audio)), voice_db, _rms_db(game))


def _soft_limit(audio: Audio, knee: float = 0.9) -> Audio:
    """Evita recortes duros: por encima de `knee` comprime suavemente hacia 1.0."""
    x = audio.astype(np.float32)
    over = np.abs(x) > knee
    if over.any():
        sign = np.sign(x[over])
        excess = np.abs(x[over]) - knee
        x[over] = sign * (knee + (1 - knee) * np.tanh(excess / (1 - knee)))
    return x
