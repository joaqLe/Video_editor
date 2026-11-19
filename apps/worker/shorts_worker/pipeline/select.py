"""Selección heurística del mejor fragmento de 20-50 s (sin LLM).

Puntúa ventanas candidatas por:
- acción: energía media relativa y picos de volumen dentro de la ventana;
- ritmo: cortes de escena por segundo (ni estático ni caótico);
- habla: porcentaje de la ventana con voz transcrita;
- gancho: energía en los primeros 2 s (el gancho de 0-2 s es lo que retiene).
Los bordes se ajustan a cortes de escena o pausas para no cortar a mitad de frase.
En la fase 2 el LLM reemplaza esta etapa y la heurística queda de respaldo.
"""

from __future__ import annotations

import bisect

import numpy as np

from ..errors import PipelineError
from ..models import Analysis, Selection

WEIGHTS = {"action": 0.35, "peaks": 0.2, "pace": 0.15, "speech": 0.15, "hook": 0.15}


def _boundaries(analysis: Analysis) -> list[float]:
    """Puntos "naturales" de corte: cortes de escena y pausas largas entre palabras."""
    points = {0.0, round(analysis.duration, 3)}
    points.update(round(s.start, 3) for s in analysis.scenes)
    words = analysis.transcript.words
    for a, b in zip(words, words[1:], strict=False):
        if b.start - a.end >= 0.5:
            points.add(round((a.end + b.start) / 2, 3))
    return sorted(points)


def _inside_word(t: float, analysis: Analysis) -> bool:
    return any(w.start < t < w.end for w in analysis.transcript.words)


def _avoid_word_cut(t: float, analysis: Analysis, *, is_start: bool) -> float:
    """Si `t` cae dentro de una palabra, lo mueve al borde de esa palabra
    (al inicio si es el comienzo del clip, al final si es el cierre)."""
    for w in analysis.transcript.words:
        if w.start < t < w.end:
            return max(0.0, w.start - 0.05) if is_start else min(analysis.duration, w.end + 0.05)
    return t


def _snap(t: float, points: list[float], max_shift: float) -> float:
    i = bisect.bisect_left(points, t)
    best = t
    best_d = max_shift + 1e-9
    for j in (i - 1, i):
        if 0 <= j < len(points) and abs(points[j] - t) <= best_d:
            best, best_d = points[j], abs(points[j] - t)
    return best


def _energy_slice(analysis: Analysis, start: float, end: float) -> np.ndarray:
    hop = analysis.energy_hop
    e = np.asarray(analysis.energy, dtype=np.float64)
    a, b = int(start / hop), max(int(start / hop) + 1, int(end / hop))
    return e[a:b]


def _normalize(values: list[float]) -> list[float]:
    lo, hi = min(values), max(values)
    if hi - lo < 1e-9:
        return [0.5] * len(values)
    return [(v - lo) / (hi - lo) for v in values]


def select_segment(
    analysis: Analysis,
    *,
    min_seconds: float = 20.0,
    max_seconds: float = 50.0,
    target_seconds: float = 32.0,
    step: float = 1.0,
) -> Selection:
    duration = analysis.duration
    if duration < 3.0:
        raise PipelineError("El video es demasiado corto (menos de 3 s)", code="too_short")

    # Video más corto que el mínimo: se usa entero.
    if duration <= min_seconds:
        return Selection(start=0.0, end=round(duration, 3), score=1.0,
                         reasons={"whole_video": 1.0})

    max_len = min(max_seconds, duration)
    target = min(max(target_seconds, min_seconds), max_len)
    lengths = sorted({round(min(max_len, max(min_seconds, x)), 1)
                      for x in (min_seconds, target, (target + max_len) / 2, max_len)})

    points = _boundaries(analysis)
    peaks = analysis.peaks
    words = analysis.transcript.words
    cut_times = [s.start for s in analysis.scenes[1:]]
    has_energy = len(analysis.energy) > 0
    global_mean = float(np.mean(analysis.energy)) if has_energy else 0.0
    global_std = float(np.std(analysis.energy)) if has_energy else 1.0

    raw: list[tuple[float, float, dict[str, float]]] = []
    t = 0.0
    while t + min_seconds <= duration + 1e-6:
        for length in lengths:
            if t + length > duration + 1e-6:
                continue
            start = _avoid_word_cut(_snap(t, points, 1.5), analysis, is_start=True)
            end = _snap(start + length, points, 2.0)
            end = _avoid_word_cut(min(end, duration), analysis, is_start=False)
            if not (min_seconds - 0.01 <= end - start <= max_seconds + 0.01):
                continue
            seg_len = end - start

            e = _energy_slice(analysis, start, end) if has_energy else np.zeros(1)
            action = (float(e.mean()) - global_mean) / (global_std or 1.0) if e.size else 0.0
            peak_score = sum(max(0.0, p.score) for p in peaks if start <= p.time <= end)
            cuts = sum(1 for c in cut_times if start < c < end)
            cps = cuts / seg_len
            # Ritmo ideal ~1 corte cada 2-5 s.
            pace = 1.0 - min(1.0, abs(cps - 0.3) / 0.3)
            speech = sum(min(w.end, end) - max(w.start, start)
                         for w in words if w.end > start and w.start < end) / seg_len
            hook_e = _energy_slice(analysis, start, start + 2.0) if has_energy else np.zeros(1)
            hook = (float(hook_e.mean()) - global_mean) / (global_std or 1.0) if hook_e.size else 0
            # Penaliza cortar en mitad de una palabra.
            clean = 0.0 if (_inside_word(start, analysis) or _inside_word(end, analysis)) else 1.0
            # Leve preferencia por la duración objetivo.
            length_fit = 1.0 - min(1.0, abs(seg_len - target) / max(1.0, max_len - min_seconds))
            raw.append((start, end, {
                "action": action, "peaks": peak_score, "pace": pace, "speech": speech,
                "hook": hook, "clean": clean, "length_fit": length_fit,
            }))
        t += step

    if not raw:
        end = min(duration, max_len)
        return Selection(start=0.0, end=round(end, 3), score=0.0, reasons={"fallback": 1.0})

    # Normaliza cada criterio entre candidatos para combinarlos con pesos.
    keys = list(WEIGHTS)
    normalized = {k: _normalize([r[2][k] for r in raw]) for k in keys}
    best_i, best_score = 0, -1.0
    for i, (_, _, reasons) in enumerate(raw):
        score = sum(WEIGHTS[k] * normalized[k][i] for k in keys)
        score += 0.08 * reasons["clean"] + 0.05 * reasons["length_fit"]
        if score > best_score:
            best_i, best_score = i, score

    start, end, reasons = raw[best_i]
    return Selection(
        start=round(start, 3), end=round(end, 3), score=round(best_score, 4),
        reasons={k: round(v, 4) for k, v in reasons.items()}, method="heuristic",
    )
