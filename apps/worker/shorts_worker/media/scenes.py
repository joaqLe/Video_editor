"""Detección de cortes de escena (PySceneDetect) y extracción de fotogramas clave."""

from __future__ import annotations

import logging
from pathlib import Path

from ..errors import MediaError
from ..models import Scene
from . import ffmpeg

log = logging.getLogger(__name__)


def detect_scenes(
    video: Path, duration: float, *, threshold: float = 27.0, min_scene_seconds: float = 0.6
) -> list[Scene]:
    """Devuelve escenas contiguas que cubren todo el video.

    Se corre sobre el proxy de baja resolución para que sea rápido.
    """
    try:
        from scenedetect import ContentDetector, detect
    except ImportError as exc:  # pragma: no cover - dependencia obligatoria
        raise MediaError("PySceneDetect no está instalado") from exc

    try:
        # min_scene_len va en fotogramas; el proxy es de 15 fps.
        detector = ContentDetector(threshold=threshold,
                                   min_scene_len=max(1, int(min_scene_seconds * 15)))
        raw = detect(str(video), detector, show_progress=False)
    except Exception as exc:  # PySceneDetect lanza excepciones genéricas de OpenCV
        raise MediaError(f"Falló la detección de escenas: {exc}") from exc

    scenes = [Scene(start=round(s.get_seconds(), 3), end=round(e.get_seconds(), 3))
              for s, e in raw]
    if not scenes:
        return [Scene(start=0.0, end=round(duration, 3))]
    # Asegura cobertura total aunque el proxy redondee la duración.
    scenes[0] = Scene(start=0.0, end=scenes[0].end)
    scenes[-1] = Scene(start=scenes[-1].start, end=round(max(scenes[-1].end, duration), 3))
    return scenes


def make_proxy(src: Path, dst: Path) -> Path:
    """Video liviano (360 px de alto, 15 fps, sin audio) para análisis rápido."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg.run([
        "-i", str(src), "-an",
        "-vf", "scale=-2:360:flags=fast_bilinear,fps=15",
        "-c:v", "libx264", "-preset", "ultrafast", "-crf", "30", "-pix_fmt", "yuv420p",
        str(dst),
    ])
    return dst


def extract_frame(video: Path, time: float, dst: Path, *, width: int = 512) -> Path:
    """Guarda un JPG del fotograma en `time` segundos."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg.run([
        "-ss", f"{max(0.0, time):.3f}", "-i", str(video), "-frames:v", "1",
        "-vf", f"scale={width}:-2", "-q:v", "3", str(dst),
    ])
    if not dst.exists():
        raise MediaError(f"No se pudo extraer el fotograma en {time:.2f} s")
    return dst


def keyframe_times(scenes: list[Scene], max_frames: int = 24) -> list[tuple[int, float]]:
    """Un fotograma en el centro de cada escena; si hay demasiadas, las más largas."""
    indexed = list(enumerate(scenes))
    if len(indexed) > max_frames:
        indexed = sorted(indexed, key=lambda p: p[1].end - p[1].start, reverse=True)[:max_frames]
        indexed.sort(key=lambda p: p[0])
    return [(i, round((s.start + s.end) / 2, 3)) for i, s in indexed]
