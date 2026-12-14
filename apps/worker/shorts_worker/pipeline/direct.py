"""Une la IA con el pipeline: prepara lo que ve Claude y valida lo que devuelve.

Nada de lo que devuelve el modelo se usa sin revisar: los tiempos se recortan a
lo que existe, los cortes no parten palabras, el largo total respeta los límites
y, si el montaje no sirve, se vuelve a la selección heurística.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from pathlib import Path

from ..ai.director import (
    CutBrief,
    EditPlan,
    EditRequest,
    Frame,
    ScriptPlan,
    ScriptRequest,
    SourceBrief,
)
from ..media import scenes
from ..models import Analysis, Script, ScriptLine, Segment, Selection, SourceRef
from .select import _avoid_word_cut, select_segment

log = logging.getLogger(__name__)

MIN_CUT_SECONDS = 1.2


def transcript_text(analysis: Analysis, start: float = 0.0, end: float | None = None,
                    every: float = 6.0) -> str:
    """Transcripción compacta con una marca de tiempo cada `every` segundos."""
    end = analysis.duration if end is None else end
    out: list[str] = []
    last_mark = -1e9
    for w in analysis.transcript.words_between(start, end):
        if w.start - last_mark >= every:
            out.append(f"[{w.start:.1f}]")
            last_mark = w.start
        out.append(w.text)
    return " ".join(out)


def frame_times(duration: float, count: int, start: float = 0.0) -> list[float]:
    """`count` instantes repartidos parejo (en el centro de cada tramo)."""
    count = max(1, count)
    step = duration / count
    return [round(start + step * (i + 0.5), 2) for i in range(count)]


def director_frames(proxies: Sequence[Path], durations: Sequence[float], total_frames: int,
                    work: Path) -> list[Frame]:
    """Fotogramas de todo el material, repartidos según el largo de cada video."""
    total = sum(durations) or 1.0
    frames: list[Frame] = []
    for i, (proxy, dur) in enumerate(zip(proxies, durations, strict=True)):
        n = max(4, round(total_frames * dur / total))
        for t in frame_times(dur, n):
            jpg = scenes.extract_frame(proxy, t, work / f"dir_{i:02d}_{t:09.2f}.jpg", width=384)
            frames.append(Frame(source=i, time=t, path=jpg))
    return frames


def plan_to_selection(
    plan: EditPlan,
    analyses: Sequence[Analysis],
    *,
    min_seconds: float,
    max_seconds: float,
    max_cut_seconds: float | None,
) -> Selection | None:
    """Valida el montaje de la IA. Devuelve None si no se puede usar."""
    segments: list[Segment] = []
    total = 0.0
    for cut in plan.cuts:
        if not 0 <= cut.source < len(analyses):
            log.warning("Corte con fuente inexistente: %s", cut)
            continue
        a = analyses[cut.source]
        start = max(0.0, min(cut.start, a.duration))
        end = max(0.0, min(cut.end, a.duration))
        if end <= start:
            continue
        start = _avoid_word_cut(start, a, is_start=True)
        end = _avoid_word_cut(end, a, is_start=False)
        if max_cut_seconds and end - start > max_cut_seconds * 1.25:
            end = start + max_cut_seconds
        if end - start < MIN_CUT_SECONDS:
            continue
        # Evita repetir el mismo tramo.
        if any(s.source == cut.source and min(s.end, end) - max(s.start, start)
               > 0.5 * min(s.duration, end - start) for s in segments):
            continue
        room = max_seconds - total
        if room < MIN_CUT_SECONDS:
            break
        if end - start > room:
            end = start + room
        segments.append(Segment(start=round(start, 3), end=round(end, 3), source=cut.source,
                                note=cut.what_happens.strip()[:300]))
        total += end - start

    if not segments or total < min(5.0, min_seconds):
        return None
    reasons = {"cuts": float(len(segments)), "llm_total": round(total, 2)}
    if total < min_seconds - 0.5:
        reasons["shorter_than_min"] = 1.0
    if any(t < 7.0 for t in plan.graphic_violence_times):
        log.warning("La IA marcó violencia gráfica en los primeros 7 s")
        reasons["violence_first_7s"] = 1.0
    first = segments[0]
    return Selection(start=first.start, end=first.end, score=1.0, method="llm",
                     segments=segments, reasons=reasons,
                     tags=[t.strip().lower() for t in plan.tags if t.strip()][:12],
                     summary=plan.summary.strip()[:500])


def heuristic_multi(analyses: Sequence[Analysis], *, target_seconds: float,
                    max_cut_seconds: float) -> Selection:
    """Sin IA y con varios videos: el mejor tramo de cada uno, en orden."""
    per = max(3.0, min(max_cut_seconds, target_seconds / max(1, len(analyses))))
    segments: list[Segment] = []
    for i, a in enumerate(analyses):
        if a.duration < 3.0:
            continue
        sel = select_segment(a, min_seconds=min(per, a.duration),
                             max_seconds=min(per * 1.3, a.duration), target_seconds=per)
        segments.append(Segment(start=sel.start, end=sel.end, source=i))
    first = segments[0]
    return Selection(start=first.start, end=first.end, score=0.5, method="heuristic",
                     segments=segments, reasons={"cuts": float(len(segments))})


# ------------------------------------------------------------------ guion


def cut_briefs(selection: Selection, analyses: Sequence[Analysis],
               sources: Sequence[SourceRef]) -> list[CutBrief]:
    out: list[CutBrief] = []
    for offset, p in zip(selection.clip_offsets(), selection.parts(), strict=True):
        a = analyses[p.source]
        speech = " ".join(w.text for w in a.transcript.words_between(p.start, p.end))
        credit = sources[p.source].credit
        out.append(CutBrief(clip_start=round(offset, 2), clip_end=round(offset + p.duration, 2),
                            source=p.source, creator="" if credit.own else credit.creator,
                            note=p.note, original_speech=speech))
    return out


def script_frames(selection: Selection, proxies: Sequence[Path], total_frames: int,
                  work: Path) -> list[Frame]:
    """Fotogramas de los cortes elegidos, con el tiempo del Short."""
    dur = selection.duration
    step = max(0.8, dur / max(1, total_frames))
    frames: list[Frame] = []
    for offset, p in zip(selection.clip_offsets(), selection.parts(), strict=True):
        t = 0.3
        while t < p.duration:
            src_t = p.start + t
            clip_t = round(offset + t, 2)
            jpg = scenes.extract_frame(proxies[p.source], src_t,
                                       work / f"scr_{clip_t:09.2f}.jpg", width=448)
            frames.append(Frame(source=p.source, time=clip_t, path=jpg))
            t += step
    return frames


def plan_to_script(plan: ScriptPlan, duration: float, *, language: str, style: str) -> Script:
    lines: list[ScriptLine] = []
    for ln in sorted(plan.lines, key=lambda x: x.start):
        text = " ".join(ln.text.split())
        if not text:
            continue
        start = max(0.0, min(ln.start, duration - 0.5))
        end = max(start + 0.3, min(ln.end, duration))
        lines.append(ScriptLine(start=round(start, 2), end=round(end, 2), text=text,
                                emotion=(ln.emotion or "neutral").strip().lower()))
    hashtags = [h.strip().lstrip("#").lower() for h in plan.hashtags if h.strip()][:8]
    return Script(lines=lines, language=language, style=style, title=plan.title.strip()[:100],
                  description=plan.description.strip()[:1000], hashtags=hashtags)


def build_edit_request(analyses: Sequence[Analysis], sources: Sequence[SourceRef],
                       frames: Sequence[Frame], *, min_seconds: float, max_seconds: float,
                       target_seconds: float, max_cut_seconds: float, prompt: str,
                       language: str) -> EditRequest:
    briefs = []
    for i, (a, s) in enumerate(zip(analyses, sources, strict=True)):
        briefs.append(SourceBrief(
            index=i, duration=round(a.duration, 2), creator=s.credit.creator,
            own=s.credit.own or not s.credit.creator, transcript=transcript_text(a),
            peaks=[p.time for p in sorted(a.peaks, key=lambda p: -p.score)[:20]],
            scene_cuts=[sc.start for sc in a.scenes[1:]],
        ))
    return EditRequest(sources=briefs, frames=frames, min_seconds=min_seconds,
                       max_seconds=max_seconds, target_seconds=target_seconds,
                       max_cut_seconds=max_cut_seconds, prompt=prompt, language=language)


def build_script_request(selection: Selection, analyses: Sequence[Analysis],
                         sources: Sequence[SourceRef], frames: Sequence[Frame], *,
                         language: str, prompt: str, style: str) -> ScriptRequest:
    return ScriptRequest(cuts=cut_briefs(selection, analyses, sources), frames=frames,
                         duration=round(selection.duration, 2), language=language,
                         prompt=prompt, style=style, summary=selection.summary)
