"""Envoltorio de ffmpeg/ffprobe con errores claros y lectura de progreso."""

from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from fractions import Fraction
from pathlib import Path

from ..errors import MediaError
from ..models import MediaInfo

log = logging.getLogger(__name__)

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"

_TIME_RE = re.compile(r"out_time_us=(\d+)")


def run(
    args: Sequence[str],
    *,
    timeout: float = 3600,
    duration: float | None = None,
    on_progress: Callable[[float], None] | None = None,
) -> str:
    """Ejecuta ffmpeg. Si se da `duration`, reporta progreso 0..1 vía `on_progress`.

    Devuelve stderr (útil para filtros que imprimen datos, como ebur128).
    """
    cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", *args]
    if on_progress and duration:
        cmd[1:1] = ["-progress", "pipe:1", "-nostats"]
    log.debug("ffmpeg: %s", " ".join(cmd))
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace"
        )
    except FileNotFoundError as exc:
        raise MediaError("ffmpeg no está instalado o no está en el PATH") from exc

    if on_progress and duration and proc.stdout:
        for line in proc.stdout:
            m = _TIME_RE.match(line.strip())
            if m:
                on_progress(min(1.0, int(m.group(1)) / 1_000_000 / duration))
    try:
        _, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        proc.kill()
        raise MediaError(f"ffmpeg tardó más de {timeout:.0f} s y se canceló") from exc
    if proc.returncode != 0:
        tail = "\n".join(stderr.strip().splitlines()[-15:])
        raise MediaError(f"ffmpeg falló (código {proc.returncode}): {tail}", stderr=stderr)
    return stderr


def _parse_rate(rate: str | None) -> float:
    if not rate or rate in ("0/0", "0"):
        return 0.0
    try:
        return float(Fraction(rate))
    except (ValueError, ZeroDivisionError):
        return 0.0


def probe(path: Path) -> MediaInfo:
    """Lee duración, tamaño, fps, rotación y si hay audio."""
    cmd = [
        FFPROBE, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    except FileNotFoundError as exc:
        raise MediaError("ffprobe no está instalado o no está en el PATH") from exc
    if out.returncode != 0:
        raise MediaError(f"El archivo no es un video válido: {out.stderr.strip()[:300]}")

    data = json.loads(out.stdout or "{}")
    streams = data.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    if video is None:
        raise MediaError("El archivo no tiene pista de video")

    duration = float(data.get("format", {}).get("duration") or video.get("duration") or 0)
    if duration <= 0:
        raise MediaError("No se pudo leer la duración del video")

    rotation = 0
    tags_rot = video.get("tags", {}).get("rotate")
    if tags_rot:
        rotation = int(float(tags_rot))
    for side in video.get("side_data_list", []) or []:
        if "rotation" in side:
            rotation = int(float(side["rotation"]))

    fps = _parse_rate(video.get("avg_frame_rate")) or _parse_rate(video.get("r_frame_rate"))
    return MediaInfo(
        duration=duration,
        width=int(video["width"]),
        height=int(video["height"]),
        fps=fps or 30.0,
        has_audio=audio is not None,
        video_codec=str(video.get("codec_name", "")),
        audio_codec=str(audio.get("codec_name")) if audio else None,
        rotation=rotation,
    )
