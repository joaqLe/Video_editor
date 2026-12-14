"""Construcción del filtro de video 9:16: encuadre, fondo desenfocado y zooms."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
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


def frame_chain(
    *,
    src_w: int,
    src_h: int,
    out_w: int,
    out_h: int,
    fps: int,
    framing: Framing,
    in_label: str = "0:v",
    out_label: str = "base",
) -> list[str]:
    """Encuadre 9:16 de una entrada: de [in_label] a [out_label] (out_w x out_h)."""
    src_aspect = src_w / src_h
    out_aspect = out_w / out_h
    sfx = "" if out_label == "base" else f"_{out_label}"
    chain: list[str] = []

    # Un video que ya es vertical (o casi) solo se recorta a pantalla completa.
    if framing == "crop" or src_aspect <= out_aspect * 1.15:
        chain.append(
            f"[{in_label}]fps={fps},scale={out_w}:{out_h}:force_original_aspect_ratio=increase,"
            f"crop={out_w}:{out_h},setsar=1[{out_label}]"
        )
        return chain
    if framing == "blur_zoom":
        # Primer plano más grande: 45% del alto, recortando los costados.
        fg_h = _even(out_h * 0.45)
        fg_w_scaled = _even(fg_h * src_aspect)
        fg = (f"scale={fg_w_scaled}:{fg_h},crop={min(out_w, fg_w_scaled)}:{fg_h}")
    else:
        fg = f"scale={out_w}:-2"
    small_w, small_h = _even(out_w / 4), _even(out_h / 4)
    chain.append(f"[{in_label}]fps={fps},split=2[bgsrc{sfx}][fgsrc{sfx}]")
    chain.append(
        f"[bgsrc{sfx}]scale={small_w}:{small_h}:force_original_aspect_ratio=increase,"
        f"crop={small_w}:{small_h},boxblur=12:3,eq=brightness=-0.08:saturation=1.2,"
        f"scale={out_w}:{out_h},setsar=1[bg{sfx}]"
    )
    chain.append(f"[fgsrc{sfx}]{fg},setsar=1[fg{sfx}]")
    chain.append(f"[bg{sfx}][fg{sfx}]overlay=(W-w)/2:(H-h)/2[{out_label}]")
    return chain


def finish_chain(
    *,
    in_label: str,
    out_w: int,
    out_h: int,
    fps: int,
    zoom_peaks: Sequence[float] = (),
    duration: float = 0.0,
    subtitles_path: str | None = None,
    fonts_dir: str | None = None,
) -> list[str]:
    """Zooms en los picos, subtítulos y formato final: de [in_label] a [vout]."""
    chain: list[str] = []
    current = in_label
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
    return chain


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
    chain = frame_chain(src_w=src_w, src_h=src_h, out_w=out_w, out_h=out_h, fps=fps,
                        framing=framing)
    chain += finish_chain(in_label="base", out_w=out_w, out_h=out_h, fps=fps,
                          zoom_peaks=zoom_peaks, duration=duration,
                          subtitles_path=subtitles_path, fonts_dir=fonts_dir)
    return ";".join(chain)


@dataclass(frozen=True)
class PartGeometry:
    src_w: int
    src_h: int


def multi_video_filter(
    parts: Sequence[PartGeometry],
    *,
    out_w: int,
    out_h: int,
    fps: int,
    framing: Framing,
    zoom_peaks: Sequence[float] = (),
    duration: float = 0.0,
    subtitles_path: str | None = None,
    fonts_dir: str | None = None,
) -> str:
    """Varios cortes (entradas 0..n-1), cada uno con su encuadre, unidos con concat."""
    if len(parts) == 1:
        p = parts[0]
        return video_filter(src_w=p.src_w, src_h=p.src_h, out_w=out_w, out_h=out_h, fps=fps,
                            framing=framing, zoom_peaks=zoom_peaks, duration=duration,
                            subtitles_path=subtitles_path, fonts_dir=fonts_dir)
    chain: list[str] = []
    for i, p in enumerate(parts):
        chain += frame_chain(src_w=p.src_w, src_h=p.src_h, out_w=out_w, out_h=out_h, fps=fps,
                             framing=framing, in_label=f"{i}:v", out_label=f"p{i}")
    chain.append("".join(f"[p{i}]" for i in range(len(parts)))
                 + f"concat=n={len(parts)}:v=1:a=0[base]")
    chain += finish_chain(in_label="base", out_w=out_w, out_h=out_h, fps=fps,
                          zoom_peaks=zoom_peaks, duration=duration,
                          subtitles_path=subtitles_path, fonts_dir=fonts_dir)
    return ";".join(chain)


def _escape_filter_path(path: str) -> str:
    """Escapa una ruta para usarla dentro de un filtro de ffmpeg entre comillas simples."""
    return path.replace("\\", "/").replace("'", r"'\''").replace(":", r"\:")
