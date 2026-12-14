"""Subtítulos animados palabra por palabra en formato ASS (libass).

Se muestran grupos cortos de 1-3 palabras; la palabra que suena se resalta
con color neón y un pequeño "pop" de escala.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from ..models import Word

StyleName = Literal["neon", "clean"]

# Colores ASS en formato &HAABBGGRR (alfa, azul, verde, rojo).
WHITE = "&H00FFFFFF"
CYAN = "&H00FFF000"       # #00F0FF
PINK = "&H00882EFF"       # #FF2E88
DARK = "&H00330019"       # #190033 (morado muy oscuro)
YELLOW = "&H0000E5FF"     # #FFE500

_PUNCT_END = re.compile(r"[.!?…,;:]$")


@dataclass(frozen=True)
class _Group:
    words: list[Word]

    @property
    def start(self) -> float:
        return self.words[0].start

    @property
    def end(self) -> float:
        return self.words[-1].end


def _fmt_time(t: float) -> str:
    """Tiempo ASS: H:MM:SS.cc"""
    t = max(0.0, t)
    cs = int(round(t * 100))
    h, rem = divmod(cs, 360_000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def _escape(text: str) -> str:
    """Evita que el texto del usuario se interprete como etiquetas ASS."""
    return (text.replace("\\", "\\\\").replace("{", "(").replace("}", ")")
            .replace("\n", " ").strip())


def group_words(
    words: list[Word], *, max_words: int = 3, max_chars: int = 18, max_gap: float = 0.6
) -> list[_Group]:
    """Agrupa palabras en frases cortas cortando por pausas, puntuación y largo."""
    groups: list[_Group] = []
    current: list[Word] = []
    for w in words:
        if not w.text.strip():
            continue
        if current:
            chars = sum(len(x.text.strip()) + 1 for x in current) + len(w.text.strip())
            gap = w.start - current[-1].end
            if (len(current) >= max_words or chars > max_chars or gap > max_gap
                    or _PUNCT_END.search(current[-1].text.strip())):
                groups.append(_Group(current))
                current = []
        current.append(w)
    if current:
        groups.append(_Group(current))
    return groups


def shift_words(words: list[Word], offset: float, duration: float) -> list[Word]:
    """Pasa las palabras a tiempo relativo del clip y descarta las de fuera."""
    out: list[Word] = []
    for w in words:
        start, end = w.start - offset, w.end - offset
        if end <= 0 or start >= duration:
            continue
        out.append(Word(start=max(0.0, start), end=min(duration, end), text=w.text,
                        probability=w.probability))
    return out


def build_ass(
    words: list[Word],
    *,
    width: int = 1080,
    height: int = 1920,
    font: str = "DejaVu Sans",
    style: StyleName = "neon",
    uppercase: bool = True,
    credits: Sequence[tuple[float, float, str]] = (),
) -> str:
    """Genera el archivo .ass completo. `words` ya debe estar en tiempo del clip.

    `credits` son rótulos (inicio, fin, texto) que se muestran arriba, por ejemplo
    "Clip: @creador" mientras se ve material de otro creador.
    """
    font_size = round(height * 0.052)  # ~100 px en 1920
    margin_v = round(height * 0.26)    # zona segura sobre la interfaz de Shorts
    if style == "neon":
        primary, outline, back, active = WHITE, DARK, PINK, CYAN
        border, shadow = 7, 0
    else:
        primary, outline, back, active = WHITE, "&H00000000", "&H80000000", YELLOW
        border, shadow = 6, 3

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2
ScaledBorderAndShadow: yes
YCbCr Matrix: TV.709

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, \
Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, \
Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Main,{font},{font_size},{primary},{active},{outline},{back},-1,0,0,0,100,100,1,0,1,\
{border},{shadow},2,60,60,{margin_v},1
Style: Credit,{font},{round(height * 0.024)},{WHITE},{WHITE},&H99000000,&H99000000,-1,0,0,0,\
100,100,0,0,3,10,0,8,60,60,{round(height * 0.115)},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    lines: list[str] = []
    groups = group_words(words)
    glow = f"{{\\3c{PINK}\\bord{border + 6}\\blur8\\alpha&H60&}}" if style == "neon" else ""

    for gi, group in enumerate(groups):
        next_start = groups[gi + 1].start if gi + 1 < len(groups) else None
        group_end = group.end + 0.25
        if next_start is not None:
            group_end = min(group_end, next_start)

        texts = [_escape(w.text.upper() if uppercase else w.text) for w in group.words]
        for wi, word in enumerate(group.words):
            start = word.start if wi > 0 else group.start
            end = group.words[wi + 1].start if wi + 1 < len(group.words) else group_end
            if end - start < 0.04:
                end = start + 0.04
            parts = []
            for j, txt in enumerate(texts):
                if j == wi:
                    # Palabra activa: color neón y "pop" de 115% → 105%.
                    parts.append(
                        f"{{\\c{active}\\fscx115\\fscy115"
                        f"\\t(0,120,\\fscx105\\fscy105)}}{txt}{{\\r}}"
                    )
                else:
                    parts.append(txt)
            body = " ".join(parts)
            # Entrada del grupo con un pequeño fade solo en la primera palabra.
            intro = "{\\fad(60,0)}" if wi == 0 else ""
            if glow:
                lines.append(
                    f"Dialogue: 0,{_fmt_time(start)},{_fmt_time(end)},Main,,0,0,0,,"
                    f"{glow}{intro}{' '.join(texts)}"
                )
            lines.append(
                f"Dialogue: 1,{_fmt_time(start)},{_fmt_time(end)},Main,,0,0,0,,{intro}{body}"
            )
    for start, end, text in credits:
        if end - start < 0.3 or not text.strip():
            continue
        lines.append(
            f"Dialogue: 2,{_fmt_time(start)},{_fmt_time(end)},Credit,,0,0,0,,"
            f"{{\\fad(150,150)}}{_escape(text)}"
        )
    return header + "\n".join(lines) + "\n"
