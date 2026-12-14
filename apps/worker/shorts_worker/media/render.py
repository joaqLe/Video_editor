"""Render final: recorte del fragmento, 9:16, zooms, subtítulos y audio normalizado."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from . import ffmpeg
from .framing import Framing, PartGeometry, multi_video_filter


@dataclass(frozen=True)
class VideoPart:
    """Un corte del montaje: tramo de un video fuente con su tamaño visible."""

    source: Path
    start: float
    duration: float
    src_width: int
    src_height: int


@dataclass(frozen=True)
class RenderSpec:
    source: Path
    output: Path
    start: float
    end: float
    src_width: int
    src_height: int
    has_audio: bool
    out_width: int = 1080
    out_height: int = 1920
    fps: int = 30
    framing: Framing = "blur_zoom"
    zoom_peaks: Sequence[float] = ()  # relativos al inicio del clip
    subtitles_path: Path | None = None
    fonts_dir: Path | None = None
    mute_game_audio: bool = False
    target_lufs: float = -14.0
    crf: int = 20
    preset: str = "veryfast"
    # Montaje con varios cortes (si está vacío: un solo tramo [start, end) de `source`).
    parts: Sequence[VideoPart] = ()
    # Audio ya mezclado (juego + voz) del largo del Short. Reemplaza al del video.
    audio_path: Path | None = None

    def video_parts(self) -> list[VideoPart]:
        if self.parts:
            return list(self.parts)
        return [VideoPart(self.source, self.start, self.end - self.start,
                          self.src_width, self.src_height)]

    @property
    def duration(self) -> float:
        if self.parts:
            return sum(p.duration for p in self.parts)
        return self.end - self.start


def measure_loudness(spec: RenderSpec) -> dict[str, float] | None:
    """Primera pasada de loudnorm sobre el fragmento. None si es silencio."""
    if spec.audio_path is not None:
        source = ["-i", str(spec.audio_path)]
    else:
        source = ["-ss", f"{spec.start:.3f}", "-t", f"{spec.duration:.3f}",
                  "-i", str(spec.source)]
    stderr = ffmpeg.run([
        *source,
        "-vn", "-af", f"loudnorm=I={spec.target_lufs}:TP=-1.5:LRA=11:print_format=json",
        "-f", "null", "-",
    ])
    match = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", stderr, re.S)
    if not match:
        return None
    data = json.loads(match.group(0))
    try:
        values = {k: float(data[k]) for k in
                  ("input_i", "input_tp", "input_lra", "input_thresh", "target_offset")}
    except (KeyError, ValueError):
        return None
    if not all(math.isfinite(v) for v in values.values()) or values["input_i"] < -70:
        return None
    return values


def _loudnorm_filter(target: float, measured: dict[str, float] | None) -> str:
    if measured is None:
        return f"loudnorm=I={target}:TP=-1.5:LRA=11"
    # Segunda pasada lineal: aplica una ganancia constante, sin "bombeo".
    return (f"loudnorm=I={target}:TP=-1.5:LRA=11"
            f":measured_I={measured['input_i']}:measured_TP={measured['input_tp']}"
            f":measured_LRA={measured['input_lra']}:measured_thresh={measured['input_thresh']}"
            f":offset={measured['target_offset']}:linear=true")


def build_command(spec: RenderSpec, loudness: dict[str, float] | None = None) -> list[str]:
    """Arma los argumentos de ffmpeg (sin el binario). Separado para poder probarlo."""
    parts = spec.video_parts()
    vf = multi_video_filter(
        [PartGeometry(p.src_width, p.src_height) for p in parts],
        out_w=spec.out_width,
        out_h=spec.out_height,
        fps=spec.fps,
        framing=spec.framing,
        zoom_peaks=spec.zoom_peaks,
        duration=spec.duration,
        subtitles_path=str(spec.subtitles_path) if spec.subtitles_path else None,
        fonts_dir=str(spec.fonts_dir) if spec.fonts_dir else None,
    )
    args: list[str] = []
    for p in parts:
        # -ss antes de -i: búsqueda rápida y los tiempos de cada corte empiezan en 0.
        args += ["-ss", f"{p.start:.3f}", "-t", f"{p.duration:.3f}", "-i", str(p.source)]
    audio_index = len(parts)
    if spec.audio_path is not None:
        args += ["-i", str(spec.audio_path)]
        af = (f"[{audio_index}:a]aresample=48000,{_loudnorm_filter(spec.target_lufs, loudness)},"
              f"aresample=48000,aformat=channel_layouts=stereo[aout]")
    elif spec.has_audio and not spec.mute_game_audio and len(parts) == 1:
        af = (f"[0:a]aresample=48000,{_loudnorm_filter(spec.target_lufs, loudness)},"
              f"aresample=48000,aformat=channel_layouts=stereo[aout]")
    else:
        # Pista silenciosa para que el MP4 siempre tenga audio (las plataformas lo esperan).
        args += ["-f", "lavfi", "-t", f"{spec.duration:.3f}",
                 "-i", "anullsrc=r=48000:cl=stereo"]
        af = f"[{audio_index}:a]anull[aout]"

    args += [
        "-filter_complex", f"{vf};{af}",
        "-map", "[vout]", "-map", "[aout]",
        "-c:v", "libx264", "-preset", spec.preset, "-crf", str(spec.crf),
        "-profile:v", "high", "-pix_fmt", "yuv420p", "-r", str(spec.fps),
        "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
        "-t", f"{spec.duration:.3f}",
        "-movflags", "+faststart",
        str(spec.output),
    ]
    return args


def render(spec: RenderSpec, on_progress: Callable[[float], None] | None = None) -> Path:
    spec.output.parent.mkdir(parents=True, exist_ok=True)
    needs_loudness = spec.audio_path is not None or (spec.has_audio and not spec.mute_game_audio)
    loudness = measure_loudness(spec) if needs_loudness else None
    ffmpeg.run(build_command(spec, loudness), duration=spec.duration, on_progress=on_progress,
               timeout=max(600.0, spec.duration * 40))
    return spec.output
