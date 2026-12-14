"""Orquestación del pipeline por etapas reanudables.

Cada etapa guarda su resultado (en `shorts`, `analyses` o Storage), así que se
puede volver a correr desde cualquier etapa: por ejemplo, un cambio de encuadre
solo repite `render`, y un video ya analizado no se vuelve a transcribir.
"""

from __future__ import annotations

import logging
import shutil
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from ..ai.director import STYLES, Director
from ..ai.transcribe import Transcriber
from ..ai.tts import TTSProvider, build_tts
from ..config import Settings
from ..db import Repository, new_id
from ..errors import PipelineError, TransientError
from ..media import audio as audio_mod
from ..media import ffmpeg, mixing, scenes
from ..media.mixing import LineAudio
from ..media.render import RenderSpec, VideoPart, render
from ..media.subtitles import build_ass, shift_words
from ..models import (
    STAGE_ORDER,
    Analysis,
    Asset,
    AssetKind,
    JobStatus,
    Keyframe,
    Narration,
    Selection,
    Short,
    ShortStatus,
    SourceRef,
    Stage,
    Word,
)
from ..storage import Storage
from . import direct
from .credits import credit_overlays, publish_text
from .select import select_segment

log = logging.getLogger(__name__)

# Peso de cada etapa en la barra de progreso total.
STAGE_WEIGHTS: dict[Stage, int] = {
    Stage.INGEST: 10, Stage.ANALYZE: 35, Stage.SELECT: 8, Stage.SCRIPT: 7, Stage.VOICE: 8,
    Stage.RENDER: 32,
}
STAGE_MESSAGES: dict[Stage, str] = {
    Stage.INGEST: "Preparando los videos",
    Stage.ANALYZE: "Analizando: transcripción, escenas y picos",
    Stage.SELECT: "La IA está mirando el material y armando los cortes",
    Stage.SCRIPT: "Escribiendo la narración",
    Stage.VOICE: "Grabando la voz",
    Stage.RENDER: "Editando: 9:16, subtítulos, voz y zooms",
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
    # IA que arma el montaje y escribe el guion (None = sin IA: selección heurística).
    director: Director | None = None
    # Crea el proveedor de voz: (proveedor, voz) -> TTSProvider.
    tts_factory: Callable[[str | None, str | None], TTSProvider] | None = None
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
    refs = short.source_refs()
    work = ctx.work_dir(short.id)
    updated: list[SourceRef] = []
    for i, ref in enumerate(refs):
        source = ctx.repo.get_asset(ref.asset_id)
        src_local = ctx.fetch(source.storage_key, short.id)
        info = ffmpeg.probe(src_local)
        label = f"El video {i + 1}" if len(refs) > 1 else "El video"
        if info.duration < 3:
            raise PipelineError(f"{label} dura menos de 3 segundos", code="too_short")
        if info.duration > MAX_SOURCE_SECONDS:
            raise PipelineError(f"{label} dura más de 2 horas; córtalo antes de subirlo",
                                code="too_long")
        base = f"work/{short.user_id}/{short.id}/src{i}"
        ref = ref.model_copy(update={"media_info": info})
        if not ref.proxy_asset_id:
            proxy = scenes.make_proxy(src_local, work / f"proxy_{i}.mp4")
            ref.proxy_asset_id = _register_asset(
                ctx, short, proxy, f"{base}/proxy.mp4", AssetKind.PROXY, "video/mp4",
                duration=info.duration,
            ).id
        if not ref.audio_asset_id:
            wav = audio_mod.extract_wav(src_local, work / f"audio_{i}.wav",
                                        has_audio=info.has_audio, duration=info.duration)
            ref.audio_asset_id = _register_asset(
                ctx, short, wav, f"{base}/audio.wav", AssetKind.AUDIO, "audio/wav",
                duration=info.duration,
            ).id
        updated.append(ref)
        progress((i + 1) / len(refs))
    first = updated[0]
    return ctx.repo.update_short(short.id, sources=updated, media_info=first.media_info,
                                 proxy_asset_id=first.proxy_asset_id,
                                 audio_asset_id=first.audio_asset_id)


def _analyze_one(ctx: PipelineContext, short: Short, ref: SourceRef, index: int,
                 progress: Callable[[float], None]) -> None:
    if ctx.repo.get_analysis(ref.asset_id) is not None:
        log.info("Análisis reutilizado para el asset %s", ref.asset_id)
        return
    if not (ref.media_info and ref.proxy_asset_id and ref.audio_asset_id):
        raise PipelineError("Falta la etapa ingest antes de analizar", code="bad_state")

    duration = ref.media_info.duration
    wav = ctx.fetch(ctx.repo.get_asset(ref.audio_asset_id).storage_key, short.id)
    proxy = ctx.fetch(ctx.repo.get_asset(ref.proxy_asset_id).storage_key, short.id)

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
    kf_dir = ctx.work_dir(short.id) / f"keyframes_{index}"
    for idx, t in scenes.keyframe_times(scene_list):
        jpg = scenes.extract_frame(proxy, t, kf_dir / f"{idx:04d}.jpg")
        key = f"work/{short.user_id}/{ref.asset_id}/keyframes/{idx:04d}.jpg"
        ctx.storage.put_file(jpg, key, "image/jpeg")
        keyframes.append(Keyframe(time=t, storage_key=key, scene_index=idx))

    analysis = Analysis(duration=duration, transcript=transcript, scenes=scene_list,
                        peaks=peaks, keyframes=keyframes, energy=energy, energy_hop=0.5)
    ctx.repo.save_analysis(ref.asset_id, analysis)


def stage_analyze(ctx: PipelineContext, short: Short, progress: Callable[[float], None]) -> Short:
    refs = short.source_refs()
    for i, ref in enumerate(refs):
        def sub(frac: float, i: int = i) -> None:
            progress((i + frac) / len(refs))
        _analyze_one(ctx, short, ref, i, sub)
        sub(1.0)
    return short


def _analyses(ctx: PipelineContext, short: Short) -> list[Analysis]:
    out = []
    for ref in short.source_refs():
        analysis = ctx.repo.get_analysis(ref.asset_id)
        if analysis is None:
            raise PipelineError("Falta la etapa analyze", code="bad_state")
        out.append(analysis)
    return out


def _get_analysis(ctx: PipelineContext, short: Short) -> Analysis:
    return _analyses(ctx, short)[0]


def _proxies(ctx: PipelineContext, short: Short) -> list[Path]:
    paths = []
    for ref in short.source_refs():
        if not ref.proxy_asset_id:
            raise PipelineError("Falta la etapa ingest", code="bad_state")
        paths.append(ctx.fetch(ctx.repo.get_asset(ref.proxy_asset_id).storage_key, short.id))
    return paths


def _narration_language(ctx: PipelineContext, short: Short) -> str:
    return short.options.narration_language or ctx.settings.narration_language


def stage_select(ctx: PipelineContext, short: Short, progress: Callable[[float], None]) -> Short:
    analyses = _analyses(ctx, short)
    opts, s = short.options, ctx.settings
    min_s = opts.min_seconds or s.min_clip_seconds
    max_s = opts.max_seconds or s.max_clip_seconds
    target = opts.target_seconds or s.target_clip_seconds
    max_cut = opts.max_cut_seconds or s.max_cut_seconds
    multi = len(analyses) > 1

    selection: Selection | None = None
    if opts.manual_start is not None and opts.manual_end is not None:
        analysis = analyses[0]
        start = max(0.0, opts.manual_start)
        end = min(analysis.duration, opts.manual_end)
        if end - start < 3:
            raise PipelineError("El fragmento manual debe durar al menos 3 s", code="bad_range")
        selection = Selection(start=start, end=end, score=1.0, method="manual")
    elif ctx.director is not None:
        refs = short.source_refs()
        frames = direct.director_frames(_proxies(ctx, short), [a.duration for a in analyses],
                                        s.director_frames, ctx.work_dir(short.id) / "ai")
        progress(0.3)
        request = direct.build_edit_request(
            analyses, refs, frames, min_seconds=min_s, max_seconds=max_s,
            target_seconds=target, max_cut_seconds=max_cut, prompt=short.prompt,
            language=_narration_language(ctx, short))
        try:
            plan = ctx.director.plan_edit(request)
        except TransientError:
            raise
        except PipelineError as exc:
            if exc.code in ("ai_auth", "ai_denied"):
                raise
            log.warning("La IA no pudo armar el montaje (%s); se usa la heurística", exc.message)
            plan = None
        if plan is not None:
            selection = direct.plan_to_selection(
                plan, analyses, min_seconds=min_s, max_seconds=max_s,
                max_cut_seconds=max_cut if multi else None)
            if selection is None:
                log.warning("El montaje de la IA no era válido; se usa la heurística")
    if selection is None:
        if multi:
            selection = direct.heuristic_multi(analyses, target_seconds=target,
                                               max_cut_seconds=max_cut)
        else:
            selection = select_segment(analyses[0], min_seconds=min_s, max_seconds=max_s,
                                       target_seconds=target)
    progress(1.0)
    return ctx.repo.update_short(short.id, selection=selection)


def _narration_wanted(ctx: PipelineContext, short: Short) -> bool:
    mode = short.options.narration
    if mode == "auto":
        mode = ctx.settings.narration
    if mode == "off":
        return False
    if ctx.director is None:
        if mode == "on":
            raise PipelineError(
                "Para narrar hace falta la clave de Claude (ANTHROPIC_API_KEY en .env)",
                code="ai_no_key")
        return False
    return True


def stage_script(ctx: PipelineContext, short: Short, progress: Callable[[float], None]) -> Short:
    if not short.selection:
        raise PipelineError("Falta elegir los cortes antes del guion", code="bad_state")
    if not _narration_wanted(ctx, short):
        progress(1.0)
        return ctx.repo.update_short(short.id, script=None)
    assert ctx.director is not None
    analyses = _analyses(ctx, short)
    sel = short.selection
    frames = direct.script_frames(sel, _proxies(ctx, short), ctx.settings.script_frames,
                                  ctx.work_dir(short.id) / "ai")
    progress(0.3)
    # Estilo rotativo para que los Shorts no suenen todos igual.
    style = STYLES[zlib.crc32(f"{short.id}:{short.version}".encode()) % len(STYLES)]
    language = _narration_language(ctx, short)
    request = direct.build_script_request(sel, analyses, short.source_refs(), frames,
                                          language=language, prompt=short.prompt, style=style)
    plan = ctx.director.write_script(request)
    script = direct.plan_to_script(plan, sel.duration, language=language, style=style)
    if not script.lines:
        raise PipelineError("La IA devolvió un guion vacío", code="ai_empty_script")
    progress(1.0)
    return ctx.repo.update_short(short.id, script=script)


def _tts(ctx: PipelineContext, provider: str | None, voice: str | None) -> TTSProvider:
    if ctx.tts_factory is not None:
        return ctx.tts_factory(provider, voice)
    return build_tts(ctx.settings, provider, voice)


def stage_voice(ctx: PipelineContext, short: Short, progress: Callable[[float], None]) -> Short:
    if not short.script or not short.script.lines:
        progress(1.0)
        return ctx.repo.update_short(short.id, narration=None)
    if not short.selection:
        raise PipelineError("Falta elegir los cortes antes de la voz", code="bad_state")
    work = ctx.work_dir(short.id) / "voice"
    lines = short.script.lines
    tts = _tts(ctx, short.options.tts_provider, short.options.voice)

    rendered: list[LineAudio] = []
    for i, line in enumerate(lines):
        prev_text = lines[i - 1].text if i > 0 else ""
        next_text = lines[i + 1].text if i + 1 < len(lines) else ""
        out = work / f"line_{i:02d}.mp3"
        try:
            clip = tts.synthesize(line.text, out, emotion=line.emotion,
                                  previous_text=prev_text, next_text=next_text)
        except PipelineError as exc:
            if tts.name != "elevenlabs" or isinstance(exc, TransientError) \
                    or exc.code == "tts_auth":
                raise
            log.warning("ElevenLabs falló (%s); se sigue con la voz gratis", exc.message)
            tts = _tts(ctx, "edge", None)
            clip = tts.synthesize(line.text, out, emotion=line.emotion)
        rendered.append(LineAudio(wanted_start=line.start, path=clip.path, words=clip.words,
                                  text=line.text))
        progress(0.8 * (i + 1) / len(lines))

    track = mixing.build_narration(rendered, short.selection.duration, work)
    wav = mixing.write_wav(work / f"narration_v{short.version}.wav", track.audio)
    asset = _register_asset(
        ctx, short, wav, f"work/{short.user_id}/{short.id}/narration_v{short.version}.wav",
        AssetKind.NARRATION, "audio/wav", duration=short.selection.duration,
        metadata={"provider": tts.name, "voice": tts.voice},
    )
    narration = Narration(asset_id=asset.id, provider=tts.name, voice=tts.voice,
                          duration=round(short.selection.duration, 3), words=track.words,
                          tempo=track.tempo)
    progress(1.0)
    return ctx.repo.update_short(short.id, narration=narration)


def _clip_words(sel: Selection, analyses: list[Analysis]) -> list[Word]:
    """Palabras habladas en los videos, pasadas al tiempo del Short."""
    words: list[Word] = []
    for offset, p in zip(sel.clip_offsets(), sel.parts(), strict=True):
        part = shift_words(analyses[p.source].transcript.words_between(p.start, p.end),
                           p.start, p.duration)
        words += [w.model_copy(update={"start": w.start + offset, "end": w.end + offset})
                  for w in part]
    return words


def stage_render(ctx: PipelineContext, short: Short, progress: Callable[[float], None]) -> Short:
    if not short.selection:
        raise PipelineError("Falta elegir el fragmento antes de renderizar", code="bad_state")
    analyses = _analyses(ctx, short)
    refs = short.source_refs()
    if any(r.media_info is None for r in refs):
        raise PipelineError("Falta la etapa ingest", code="bad_state")
    sel, ropts, s = short.selection, short.options.render, ctx.settings
    work = ctx.work_dir(short.id)
    sources = [ctx.fetch(ctx.repo.get_asset(r.asset_id).storage_key, short.id) for r in refs]
    narration = short.narration

    # Subtítulos: siguen la voz si hay narración; si no, lo que se habla en el video.
    words = narration.words if narration else _clip_words(sel, analyses)
    overlays = credit_overlays(sel, refs) if ropts.show_credits else []
    subtitles_path: Path | None = None
    if (ropts.subtitles and words) or overlays:
        subtitles_path = work / f"subs_v{short.version}.ass"
        subtitles_path.write_text(
            build_ass(words if ropts.subtitles else [], width=s.output_width,
                      height=s.output_height, font=s.subtitle_font,
                      style=ropts.subtitle_style, credits=overlays),
            encoding="utf-8",
        )

    zoom_peaks: list[float] = []
    if ropts.zooms:
        candidates: list[tuple[float, float]] = []
        for i, a in enumerate(analyses):
            for pk in a.peaks:
                t = sel.to_clip_time(i, pk.time)
                if t is not None and 1 < t < sel.duration - 1 and pk.score >= 1.2:
                    candidates.append((pk.score, t))
        zoom_peaks = sorted(round(t, 2) for _, t in sorted(candidates, reverse=True)[:4])

    # Audio: une el audio de los cortes y, si hay voz, la mezcla bajando el juego.
    parts = sel.parts()
    game = mixing.game_audio(
        [mixing.AudioPart(sources[p.source], p.start, p.duration,
                          bool(refs[p.source].media_info.has_audio))  # type: ignore[union-attr]
         for p in parts], work / "audio")
    voice = None
    if narration:
        voice_wav = ctx.fetch(ctx.repo.get_asset(narration.asset_id).storage_key, short.id)
        voice = mixing.read_wav(voice_wav, channels=1)
    mix = mixing.mix(game, voice, work / f"mix_v{short.version}.wav",
                     duck_db=ropts.duck_db, mute_game=ropts.mute_game_audio)
    progress(0.1)

    video_parts = []
    for p in parts:
        w, h = refs[p.source].media_info.display_size  # type: ignore[union-attr]
        video_parts.append(VideoPart(sources[p.source], p.start, p.duration, w, h))
    first = video_parts[0]
    out = work / f"render_v{short.version}.mp4"
    spec = RenderSpec(
        source=first.source, output=out, start=first.start, end=first.start + first.duration,
        src_width=first.src_width, src_height=first.src_height, has_audio=True,
        out_width=s.output_width, out_height=s.output_height, fps=s.output_fps,
        framing=ropts.framing or s.framing, zoom_peaks=zoom_peaks,
        subtitles_path=subtitles_path, fonts_dir=s.subtitle_fonts_dir,
        mute_game_audio=ropts.mute_game_audio, target_lufs=s.target_lufs,
        crf=s.video_crf, preset=s.video_preset, parts=video_parts, audio_path=mix.path,
    )
    render(spec, on_progress=lambda f: progress(0.1 + f * 0.85))

    out_info = ffmpeg.probe(out)
    text = publish_text(short.script, sel, refs)
    asset = _register_asset(
        ctx, short, out, f"renders/{short.user_id}/{short.id}/v{short.version}.mp4",
        AssetKind.RENDER, "video/mp4", duration=out_info.duration,
        width=out_info.width, height=out_info.height,
        metadata={"selection": sel.model_dump(), "zoom_peaks": zoom_peaks,
                  "subtitles": subtitles_path is not None, "narrated": narration is not None,
                  "title": text["title"], "description": text["description"]},
    )
    progress(1.0)
    return ctx.repo.update_short(short.id, render_asset_id=asset.id)


STAGES: dict[Stage, Callable[[PipelineContext, Short, Callable[[float], None]], Short]] = {
    Stage.INGEST: stage_ingest,
    Stage.ANALYZE: stage_analyze,
    Stage.SELECT: stage_select,
    Stage.SCRIPT: stage_script,
    Stage.VOICE: stage_voice,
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
