"""Orquestación del pipeline por etapas reanudables.

Cada etapa guarda su resultado (en `shorts`, `analyses` o Storage), así que se
puede volver a correr desde cualquier etapa: por ejemplo, un cambio de encuadre
solo repite `render`, y un video ya analizado no se vuelve a transcribir.
"""

from __future__ import annotations

import logging
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..ai.transcribe import Transcriber
from ..config import Settings
from ..db import Repository, new_id
from ..errors import PipelineError, TransientError
from ..media import audio as audio_mod
from ..media import ffmpeg, scenes
from ..media.render import RenderSpec, render
from ..media.subtitles import build_ass, shift_words
from ..models import (
    STAGE_ORDER,
    Analysis,
    Asset,
    AssetKind,
    JobStatus,
    Keyframe,
    Selection,
    Short,
    ShortStatus,
    Stage,
)
from ..storage import Storage
from .select import select_segment

log = logging.getLogger(__name__)

# Peso de cada etapa en la barra de progreso total.
STAGE_WEIGHTS: dict[Stage, int] = {
    Stage.INGEST: 10, Stage.ANALYZE: 40, Stage.SELECT: 5, Stage.RENDER: 45,
}
STAGE_MESSAGES: dict[Stage, str] = {
    Stage.INGEST: "Preparando el video",
    Stage.ANALYZE: "Analizando: transcripción, escenas y picos",
    Stage.SELECT: "Eligiendo el mejor fragmento",
    Stage.RENDER: "Editando: 9:16, subtítulos y zooms",
}
MAX_SOURCE_SECONDS = 2 * 60 * 60  # 2 horas


@dataclass
class PipelineContext:
    settings: Settings
    repo: Repository
    storage: Storage
    transcriber: Transcriber
    # Se llama con (etapa, progreso_total_0_100, mensaje). Útil para la CLI.
    on_event: Callable[[Stage, int, str], None] | None = None
    keep_work_dir: bool = False
    _timings: dict[str, float] = field(default_factory=dict)

    def work_dir(self, short_id: str) -> Path:
        path = (self.settings.work_dir / short_id).resolve()
        path.mkdir(parents=True, exist_ok=True)
        return path

    def fetch(self, key: str, short_id: str) -> Path:
        """Descarga un archivo al directorio de trabajo (si no está ya)."""
        local = self.work_dir(short_id) / "cache" / key.replace("/", "__")
        if not local.exists():
            self.storage.download(key, local)
        return local


# ------------------------------------------------------------------ etapas


def _register_asset(ctx: PipelineContext, short: Short, local: Path, key: str,
                    kind: AssetKind, mime: str, **extra: object) -> Asset:
    ctx.storage.put_file(local, key, mime)
    asset = Asset(id=new_id(), user_id=short.user_id, kind=kind, storage_key=key,
                  mime_type=mime, **extra)  # type: ignore[arg-type]
    return ctx.repo.create_asset(asset)


def stage_ingest(ctx: PipelineContext, short: Short, progress: Callable[[float], None]) -> Short:
    source = ctx.repo.get_asset(short.source_asset_id)
    src_local = ctx.fetch(source.storage_key, short.id)
    info = ffmpeg.probe(src_local)
    if info.duration < 3:
        raise PipelineError("El video dura menos de 3 segundos", code="too_short")
    if info.duration > MAX_SOURCE_SECONDS:
        raise PipelineError("El video dura más de 2 horas; córtalo antes de subirlo",
                            code="too_long")
    progress(0.2)

    updates: dict[str, object] = {"media_info": info}
    work = ctx.work_dir(short.id)
    base = f"work/{short.user_id}/{short.id}"
    if not short.proxy_asset_id:
        proxy = scenes.make_proxy(src_local, work / "proxy.mp4")
        updates["proxy_asset_id"] = _register_asset(
            ctx, short, proxy, f"{base}/proxy.mp4", AssetKind.PROXY, "video/mp4",
            duration=info.duration,
        ).id
    progress(0.7)
    if not short.audio_asset_id:
        wav = audio_mod.extract_wav(src_local, work / "audio.wav",
                                    has_audio=info.has_audio, duration=info.duration)
        updates["audio_asset_id"] = _register_asset(
            ctx, short, wav, f"{base}/audio.wav", AssetKind.AUDIO, "audio/wav",
            duration=info.duration,
        ).id
    progress(1.0)
    return ctx.repo.update_short(short.id, **updates)


def stage_analyze(ctx: PipelineContext, short: Short, progress: Callable[[float], None]) -> Short:
    if ctx.repo.get_analysis(short.source_asset_id) is not None:
        log.info("Análisis reutilizado para el asset %s", short.source_asset_id)
        progress(1.0)
        return short
    if not (short.media_info and short.proxy_asset_id and short.audio_asset_id):
        raise PipelineError("Falta la etapa ingest antes de analizar", code="bad_state")

    duration = short.media_info.duration
    wav = ctx.fetch(ctx.repo.get_asset(short.audio_asset_id).storage_key, short.id)
    proxy = ctx.fetch(ctx.repo.get_asset(short.proxy_asset_id).storage_key, short.id)

    language = short.options.language or ctx.settings.whisper_language
    transcript = ctx.transcriber.transcribe(wav, language=language)
    progress(0.55)

    samples, rate = audio_mod.read_wav_mono(wav)
    energy = audio_mod.energy_profile(samples, rate, hop=0.5)
    peaks = audio_mod.find_peaks(energy, 0.5)
    progress(0.65)

    scene_list = scenes.detect_scenes(proxy, duration)
    progress(0.85)

    keyframes: list[Keyframe] = []
    kf_dir = ctx.work_dir(short.id) / "keyframes"
    for idx, t in scenes.keyframe_times(scene_list):
        jpg = scenes.extract_frame(proxy, t, kf_dir / f"{idx:04d}.jpg")
        key = f"work/{short.user_id}/{short.source_asset_id}/keyframes/{idx:04d}.jpg"
        ctx.storage.put_file(jpg, key, "image/jpeg")
        keyframes.append(Keyframe(time=t, storage_key=key, scene_index=idx))

    analysis = Analysis(duration=duration, transcript=transcript, scenes=scene_list,
                        peaks=peaks, keyframes=keyframes, energy=energy, energy_hop=0.5)
    ctx.repo.save_analysis(short.source_asset_id, analysis)
    progress(1.0)
    return short


def _get_analysis(ctx: PipelineContext, short: Short) -> Analysis:
    analysis = ctx.repo.get_analysis(short.source_asset_id)
    if analysis is None:
        raise PipelineError("Falta la etapa analyze", code="bad_state")
    return analysis


def stage_select(ctx: PipelineContext, short: Short, progress: Callable[[float], None]) -> Short:
    analysis = _get_analysis(ctx, short)
    opts = short.options
    if opts.manual_start is not None and opts.manual_end is not None:
        start = max(0.0, opts.manual_start)
        end = min(analysis.duration, opts.manual_end)
        if end - start < 3:
            raise PipelineError("El fragmento manual debe durar al menos 3 s", code="bad_range")
        selection = Selection(start=start, end=end, score=1.0, method="manual")
    else:
        s = ctx.settings
        selection = select_segment(
            analysis,
            min_seconds=opts.min_seconds or s.min_clip_seconds,
            max_seconds=opts.max_seconds or s.max_clip_seconds,
            target_seconds=opts.target_seconds or s.target_clip_seconds,
        )
    progress(1.0)
    return ctx.repo.update_short(short.id, selection=selection)


def stage_render(ctx: PipelineContext, short: Short, progress: Callable[[float], None]) -> Short:
    if not short.selection or not short.media_info:
        raise PipelineError("Falta elegir el fragmento antes de renderizar", code="bad_state")
    analysis = _get_analysis(ctx, short)
    sel, info, ropts, s = short.selection, short.media_info, short.options.render, ctx.settings
    work = ctx.work_dir(short.id)
    src_local = ctx.fetch(ctx.repo.get_asset(short.source_asset_id).storage_key, short.id)

    subtitles_path: Path | None = None
    if ropts.subtitles:
        words = shift_words(analysis.transcript.words_between(sel.start, sel.end),
                            sel.start, sel.duration)
        if words:
            subtitles_path = work / f"subs_v{short.version}.ass"
            subtitles_path.write_text(
                build_ass(words, width=s.output_width, height=s.output_height,
                          font=s.subtitle_font, style=ropts.subtitle_style),
                encoding="utf-8",
            )

    zoom_peaks: list[float] = []
    if ropts.zooms:
        strong = sorted((p for p in analysis.peaks
                         if sel.start + 1 < p.time < sel.end - 1 and p.score >= 1.2),
                        key=lambda p: p.score, reverse=True)[:4]
        zoom_peaks = sorted(round(p.time - sel.start, 2) for p in strong)

    src_w, src_h = info.display_size
    out = work / f"render_v{short.version}.mp4"
    spec = RenderSpec(
        source=src_local, output=out, start=sel.start, end=sel.end,
        src_width=src_w, src_height=src_h, has_audio=info.has_audio,
        out_width=s.output_width, out_height=s.output_height, fps=s.output_fps,
        framing=ropts.framing or s.framing, zoom_peaks=zoom_peaks,
        subtitles_path=subtitles_path, fonts_dir=s.subtitle_fonts_dir,
        mute_game_audio=ropts.mute_game_audio, target_lufs=s.target_lufs,
        crf=s.video_crf, preset=s.video_preset,
    )
    render(spec, on_progress=lambda f: progress(f * 0.95))

    out_info = ffmpeg.probe(out)
    asset = _register_asset(
        ctx, short, out, f"renders/{short.user_id}/{short.id}/v{short.version}.mp4",
        AssetKind.RENDER, "video/mp4", duration=out_info.duration,
        width=out_info.width, height=out_info.height,
        metadata={"selection": sel.model_dump(), "zoom_peaks": zoom_peaks,
                  "subtitles": subtitles_path is not None},
    )
    progress(1.0)
    return ctx.repo.update_short(short.id, render_asset_id=asset.id)


STAGES: dict[Stage, Callable[[PipelineContext, Short, Callable[[float], None]], Short]] = {
    Stage.INGEST: stage_ingest,
    Stage.ANALYZE: stage_analyze,
    Stage.SELECT: stage_select,
    Stage.RENDER: stage_render,
}


# ------------------------------------------------------------------ orquestador


def run_pipeline(
    ctx: PipelineContext, short_id: str, job_id: str, from_stage: Stage | None = None
) -> Short:
    """Ejecuta las etapas en orden. Actualiza `jobs` y `shorts` en cada paso.

    Errores definitivos dejan el Short en `failed` con el mensaje; los temporales
    se relanzan para que RQ reintente.
    """
    short = ctx.repo.get_short(short_id)
    job = ctx.repo.get_job(job_id)
    stages = STAGE_ORDER[STAGE_ORDER.index(from_stage):] if from_stage else STAGE_ORDER
    total = sum(STAGE_WEIGHTS[s] for s in stages)

    short = ctx.repo.update_short(short_id, status=ShortStatus.PROCESSING, error=None)
    ctx.repo.update_job(job_id, status=JobStatus.RUNNING, attempts=job.attempts + 1,
                        error=None)
    done = 0
    try:
        for stage in stages:
            weight = STAGE_WEIGHTS[stage]
            last = {"pct": -1}

            def progress(frac: float, stage: Stage = stage, weight: int = weight,
                         base: int = done, last: dict[str, int] = last) -> None:
                pct = int((base + weight * max(0.0, min(1.0, frac))) * 100 / total)
                if pct != last["pct"]:  # evita escribir en la BD por cada línea de ffmpeg
                    last["pct"] = pct
                    ctx.repo.update_job(job_id, progress=pct)
                    if ctx.on_event:
                        ctx.on_event(stage, pct, STAGE_MESSAGES[stage])

            ctx.repo.update_job(job_id, stage=stage, message=STAGE_MESSAGES[stage])
            t0 = time.monotonic()
            short = STAGES[stage](ctx, short, progress)
            ctx._timings[stage.value] = round(time.monotonic() - t0, 2)
            log.info("Etapa %s lista en %.1f s", stage.value, ctx._timings[stage.value])
            done += weight
    except TransientError as exc:
        ctx.repo.update_job(job_id, status=JobStatus.QUEUED, error=exc.message,
                            message="Reintentando por un error temporal")
        raise
    except PipelineError as exc:
        log.warning("Pipeline falló en %s: %s", short_id, exc.message)
        ctx.repo.update_job(job_id, status=JobStatus.FAILED, error=exc.message,
                            message="Falló el procesamiento")
        return ctx.repo.update_short(short_id, status=ShortStatus.FAILED, error=exc.message)
    except Exception as exc:  # error inesperado: se registra y se marca como fallido
        log.exception("Error inesperado en el pipeline de %s", short_id)
        msg = f"Error inesperado: {exc}"
        ctx.repo.update_job(job_id, status=JobStatus.FAILED, error=msg,
                            message="Falló el procesamiento")
        return ctx.repo.update_short(short_id, status=ShortStatus.FAILED, error=msg)

    ctx.repo.update_job(job_id, status=JobStatus.SUCCEEDED, progress=100, message="Listo")
    short = ctx.repo.update_short(short_id, status=ShortStatus.READY)
    if not ctx.keep_work_dir:
        shutil.rmtree(ctx.settings.work_dir / short_id, ignore_errors=True)
    return short
