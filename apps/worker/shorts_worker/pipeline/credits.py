"""Créditos a los creadores: rótulo en pantalla y bloque para la descripción del video."""

from __future__ import annotations

from ..models import Credit, Script, Selection, SourceRef


def credit_label(credit: Credit) -> str:
    """Texto del rótulo en pantalla, por ejemplo "Clip: @creador"."""
    name = credit.creator.strip()
    return f"Clip: {name}" if name and not credit.own else ""


def credit_overlays(selection: Selection,
                    sources: list[SourceRef]) -> list[tuple[float, float, str]]:
    """Rótulos (inicio, fin, texto) en tiempo del Short. Une cortes seguidos del mismo creador."""
    out: list[tuple[float, float, str]] = []
    for offset, part in zip(selection.clip_offsets(), selection.parts(), strict=True):
        if part.source >= len(sources):
            continue
        label = credit_label(sources[part.source].credit)
        if not label:
            continue
        start, end = round(offset, 3), round(offset + part.duration, 3)
        if out and out[-1][2] == label and abs(out[-1][1] - start) < 0.05:
            out[-1] = (out[-1][0], end, label)
        else:
            out.append((start, end, label))
    return out


def credits_block(sources: list[SourceRef], used: set[int] | None = None) -> str:
    """Bloque "Créditos" para la descripción, un creador por línea y sin repetir."""
    lines: list[str] = []
    seen: set[tuple[str, str]] = set()
    for i, src in enumerate(sources):
        c = src.credit
        if c.own or not c.creator.strip() or (used is not None and i not in used):
            continue
        key = (c.creator.strip().lower(), c.url.strip())
        if key in seen:
            continue
        seen.add(key)
        line = f"• {c.creator.strip()}"
        if c.platform.strip():
            line += f" ({c.platform.strip()})"
        if c.url.strip():
            line += f": {c.url.strip()}"
        lines.append(line)
    if not lines:
        return ""
    return "Clips originales de:\n" + "\n".join(lines)


def publish_text(script: Script | None, selection: Selection | None,
                 sources: list[SourceRef]) -> dict[str, str]:
    """Título y descripción listos para pegar en YouTube (con créditos y hashtags)."""
    used = {p.source for p in selection.parts()} if selection else None
    title = (script.title if script else "").strip()
    parts: list[str] = []
    if script and script.description.strip():
        parts.append(script.description.strip())
    block = credits_block(sources, used)
    if block:
        parts.append(block)
    tags = [t.strip().lstrip("#").replace(" ", "") for t in (script.hashtags if script else [])]
    tags = [t for t in tags if t]
    if "shorts" not in {t.lower() for t in tags}:
        tags.append("shorts")
    parts.append(" ".join(f"#{t}" for t in tags))
    return {"title": title, "description": "\n\n".join(parts)}
