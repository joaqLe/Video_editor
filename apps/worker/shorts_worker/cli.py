"""CLI para procesar un video sin web, base de datos ni Redis.

Ejemplos:
    shorts-worker procesar mi_partida.mp4
    shorts-worker procesar mi_partida.mp4 --salida short.mp4 --encuadre crop --duracion 30
    shorts-worker procesar clip.mp4 --palabras clip.words.json   # transcripción propia
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
import tempfile
from pathlib import Path

from .ai.transcribe import NullTranscriber, SidecarTranscriber, Transcriber, build_transcriber
from .config import get_settings
from .db import InMemoryRepository, new_id
from .errors import PipelineError
from .media import ffmpeg
from .models import (
    Asset,
    AssetKind,
    PipelineOptions,
    RenderOptions,
    Short,
    ShortStatus,
    Stage,
)
from .pipeline.runner import PipelineContext, run_pipeline
from .storage import LocalStorage


def _cmd_procesar(args: argparse.Namespace) -> int:
    src = Path(args.video).expanduser().resolve()
    if not src.exists():
        print(f"No existe el archivo: {src}", file=sys.stderr)
        return 2

    settings = get_settings()
    tmp_root = Path(tempfile.mkdtemp(prefix="shorts-cli-"))
    settings = settings.model_copy(update={
        "local_storage_dir": tmp_root / "storage", "work_dir": tmp_root / "work",
    })
    storage = LocalStorage(settings.local_storage_dir)
    repo = InMemoryRepository()

    transcriber: Transcriber
    if args.palabras:
        transcriber = SidecarTranscriber(Path(args.palabras))
    elif args.sin_transcripcion:
        transcriber = NullTranscriber()
    else:
        transcriber = build_transcriber(settings)

    info = ffmpeg.probe(src)
    user_id = settings.default_user_id
    asset = Asset(id=new_id(), user_id=user_id, kind=AssetKind.SOURCE,
                  storage_key=f"sources/{user_id}/{src.name}", mime_type="video/mp4",
                  duration=info.duration)
    storage.put_file(src, asset.storage_key, asset.mime_type)
    repo.create_asset(asset)

    options = PipelineOptions(
        render=RenderOptions(framing=args.encuadre, subtitles=not args.sin_subtitulos,
                             zooms=not args.sin_zoom, mute_game_audio=args.silenciar_juego,
                             subtitle_style=args.estilo),
        target_seconds=args.duracion,
        manual_start=args.inicio,
        manual_end=(args.inicio + args.duracion) if args.inicio is not None and args.duracion
        else None,
        language=args.idioma,
    )
    short = repo.create_short(Short(id=new_id(), user_id=user_id, source_asset_id=asset.id,
                                    prompt=args.prompt or "", options=options))
    job = repo.create_job(short.id, user_id)

    def on_event(stage: Stage, pct: int, msg: str) -> None:
        print(f"\r[{pct:3d}%] {msg:<50}", end="", flush=True)

    ctx = PipelineContext(settings=settings, repo=repo, storage=storage,
                          transcriber=transcriber, on_event=on_event)
    try:
        result = run_pipeline(ctx, short.id, job.id)
    except PipelineError as exc:
        print(f"\nError: {exc.message}", file=sys.stderr)
        return 1
    print()
    if result.status != ShortStatus.READY or not result.render_asset_id:
        print(f"Falló: {result.error}", file=sys.stderr)
        return 1

    render_key = repo.get_asset(result.render_asset_id).storage_key
    out = Path(args.salida or src.with_name(f"{src.stem}_short.mp4")).resolve()
    shutil.copyfile(storage.path_for(render_key), out)
    analysis = repo.get_analysis(asset.id)
    sel = result.selection
    summary = {
        "salida": str(out),
        "fragmento": {"inicio": sel.start, "fin": sel.end, "duracion": round(sel.duration, 2),
                      "metodo": sel.method, "puntaje": sel.score} if sel else None,
        "palabras_transcritas": len(analysis.transcript.words) if analysis else 0,
        "escenas": len(analysis.scenes) if analysis else 0,
        "picos": len(analysis.peaks) if analysis else 0,
        "tiempos_s": ctx._timings,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    shutil.rmtree(tmp_root, ignore_errors=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="shorts-worker", description="Worker de Shorts de GTA 6")
    p.add_argument("-v", "--verbose", action="store_true", help="Más detalle en los logs")
    sub = p.add_subparsers(dest="cmd", required=True)

    pr = sub.add_parser("procesar", help="Convierte un video en un Short 9:16")
    pr.add_argument("video", help="Ruta del video original")
    pr.add_argument("--salida", help="Archivo de salida (por defecto <video>_short.mp4)")
    pr.add_argument("--prompt", help="Prompt del usuario (se usa desde la fase 2)")
    pr.add_argument("--encuadre", choices=["blur", "crop", "blur_zoom"], default=None)
    pr.add_argument("--estilo", choices=["neon", "clean"], default="neon")
    pr.add_argument("--duracion", type=float, default=None, help="Duración objetivo (20-50 s)")
    pr.add_argument("--inicio", type=float, default=None,
                    help="Fuerza el inicio del fragmento (requiere --duracion)")
    pr.add_argument("--idioma", default=None, help="Código de idioma, ej. es (por defecto auto)")
    pr.add_argument("--palabras", help="JSON con palabras ya transcritas")
    pr.add_argument("--sin-transcripcion", action="store_true")
    pr.add_argument("--sin-subtitulos", action="store_true")
    pr.add_argument("--sin-zoom", action="store_true")
    pr.add_argument("--silenciar-juego", action="store_true")
    pr.set_defaults(func=_cmd_procesar)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
