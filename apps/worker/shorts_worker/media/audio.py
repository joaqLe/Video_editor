"""Extracción de audio y detección de picos de volumen."""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np
import numpy.typing as npt

from ..errors import MediaError
from ..models import Peak
from . import ffmpeg

SAMPLE_RATE = 16_000  # lo que espera Whisper
SILENCE_DB = -90.0


def extract_wav(src: Path, dst: Path, *, has_audio: bool, duration: float) -> Path:
    """Extrae audio mono 16 kHz. Si el video no tiene audio, crea silencio de igual duración."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    if has_audio:
        ffmpeg.run(["-i", str(src), "-vn", "-ac", "1", "-ar", str(SAMPLE_RATE),
                    "-c:a", "pcm_s16le", str(dst)])
    else:
        ffmpeg.run(["-f", "lavfi", "-i", f"anullsrc=r={SAMPLE_RATE}:cl=mono",
                    "-t", f"{duration:.3f}", "-c:a", "pcm_s16le", str(dst)])
    return dst


def read_wav_mono(path: Path) -> tuple[npt.NDArray[np.float32], int]:
    """Lee un WAV PCM16 y lo devuelve como float32 en [-1, 1]."""
    try:
        with wave.open(str(path), "rb") as wf:
            if wf.getsampwidth() != 2:
                raise MediaError("Se esperaba audio PCM de 16 bits")
            rate = wf.getframerate()
            channels = wf.getnchannels()
            raw = wf.readframes(wf.getnframes())
    except wave.Error as exc:
        raise MediaError(f"WAV inválido: {exc}") from exc
    data = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        data = data.reshape(-1, channels).mean(axis=1)
    return data, rate


def energy_profile(samples: npt.NDArray[np.float32], rate: int, hop: float = 0.5) -> list[float]:
    """Energía RMS en dB por ventana de `hop` segundos."""
    win = max(1, int(rate * hop))
    n = len(samples) // win
    if n == 0:
        return []
    frames = samples[: n * win].reshape(n, win)
    rms = np.sqrt(np.mean(frames.astype(np.float64) ** 2, axis=1))
    db = 20 * np.log10(np.maximum(rms, 1e-9))
    return [float(max(SILENCE_DB, v)) for v in db]


def find_peaks(
    energy: list[float], hop: float, *, z_threshold: float = 1.0, min_gap: float = 2.0
) -> list[Peak]:
    """Picos: máximos locales de energía (suavizada) por encima de media + z·desviación.

    Devuelve los picos ordenados por tiempo, separados al menos `min_gap` segundos
    (si dos chocan se queda el más fuerte).
    """
    if len(energy) < 3:
        return []
    arr = np.asarray(energy, dtype=np.float64)
    # Suavizado de ~1,5 s para ignorar clics sueltos.
    k = max(1, int(round(1.5 / hop)))
    kernel = np.ones(k) / k
    smooth = np.convolve(arr, kernel, mode="same")
    std = float(smooth.std())
    if std < 1e-6:
        return []
    z = (smooth - smooth.mean()) / std

    candidates = [
        i for i in range(1, len(z) - 1)
        if z[i] >= z_threshold and z[i] >= z[i - 1] and z[i] >= z[i + 1]
    ]
    candidates.sort(key=lambda i: z[i], reverse=True)
    chosen: list[int] = []
    for i in candidates:
        if all(abs(i - j) * hop >= min_gap for j in chosen):
            chosen.append(i)
    return [Peak(time=round((i + 0.5) * hop, 2), score=round(float(z[i]), 3))
            for i in sorted(chosen)]
