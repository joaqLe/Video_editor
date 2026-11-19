"""Construcción del filtro de video 9:16: encuadre, fondo desenfocado y zooms."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal

Framing = Literal["blur", "crop", "blur_zoom"]


def _even(n: float) -> int:
    v = int(round(n))
    return v - (v % 2)


def zoom_expression(peaks: Sequence[float], duration: float, *, amount: float = 0.12,
                    width: float = 1.6) -> str | None:
    """Expresión de zoompan: un "golpe" suave (seno) alrededor de cada pico.

    Devuelve None si no hay picos útiles. Los tiempos son relativos al clip.
    """
    terms: list[str] = []
    for t in peaks:
        a = max(0.0, t - width / 2)
        b = min(duration, t + width / 2)
        if b - a < 0.4:
            continue
        terms.append(f"between(it\\,{a:.2f}\\,{b:.2f})*sin(PI*(it-{a:.2f})/{b - a:.2f})")
    if not terms:
        return None
    return f"1+{amount}*({'+'.join(terms)})"


def video_filter(
    *,
    src_w: int,
    src_h: int,
    out_w: int,
    out_h: int,
    fps: int,
    framing: Framing,
    zoom_peaks: Sequence[float] = (),
    duration: float = 0.0,
    subtitles_path: str | None = None,
    fonts_dir: str | None = None,
) -> str:
    """Devuelve un filter_complex que toma [0:v] y produce [vout]."""
    src_aspect = src_w / src_h
    out_aspect = out_w / out_h
    chain: list[str] = []

    # Un video que ya es vertical (o casi) solo se recorta a pantalla completa.
    if framing == "crop" or src_aspect <= out_aspect * 1.15:
        chain.append(
            f"[0:v]fps={fps},scale={out_w}:{out_h}:force_original_aspect_ratio=increase,"
            f"crop={out_w}:{out_h},setsar=1[base]"
        )
    else:
        if framing == "blur_zoom":
            # Primer plano más grande: 45% del alto, recortando los costados.
            fg_h = _even(out_h * 0.45)
            fg_w_scaled = _even(fg_h * src_aspect)
            fg = (f"scale={fg_w_scaled}:{fg_h},crop={min(out_w, fg_w_scaled)}:{fg_h}")
        else:
            fg = f"scale={out_w}:-2"
        small_w, small_h = _even(out_w / 4), _even(out_h / 4)
        chain.append(f"[0:v]fps={fps},split=2[bgsrc][fgsrc]")
        chain.append(
            f"[bgsrc]scale={small_w}:{small_h}:force_original_aspect_ratio=increase,"
            f"crop={small_w}:{small_h},boxblur=12:3,eq=brightness=-0.08:saturation=1.2,"
            f"scale={out_w}:{out_h},setsar=1[bg]"
        )
        chain.append(f"[fgsrc]{fg},setsar=1[fg]")
        chain.append("[bg][fg]overlay=(W-w)/2:(H-h)/2[base]")

    current = "base"
    z = zoom_expression(zoom_peaks, duration) if zoom_peaks else None
    if z:
        chain.append(
            f"[{current}]zoompan=z='{z}':d=1:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
            f":s={out_w}x{out_h}:fps={fps}[zoomed]"
        )
        current = "zoomed"

    if subtitles_path:
        opts = f"filename='{_escape_filter_path(subtitles_path)}'"
        if fonts_dir:
            opts += f":fontsdir='{_escape_filter_path(fonts_dir)}'"
        chain.append(f"[{current}]ass={opts}[subbed]")
        current = "subbed"

    chain.append(f"[{current}]format=yuv420p[vout]")
    return ";".join(chain)


def _escape_filter_path(path: str) -> str:
    """Escapa una ruta para usarla dentro de un filtro de ffmpeg entre comillas simples."""
    return path.replace("\\", "/").replace("'", r"'\''").replace(":", r"\:")
