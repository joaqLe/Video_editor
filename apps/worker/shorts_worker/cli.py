"""CLI para crear Shorts sin web, base de datos ni Redis.

Ejemplos:
    shorts-worker procesar mi_partida.mp4
    shorts-worker procesar clip1.mp4 clip2.mp4 clip3.mp4 \\
        --creador "@CreadorUno" --creador "@CreadorDos" --creador propio
    shorts-worker procesar --lista clips.json --prompt "tono gracioso, explica la jugada"
    shorts-worker procesar carpeta_de_clips/ --por-separado     # un Short por video
    shorts-worker procesar mi_partida.mp4 --sin-narracion --encuadre crop --duracion 30

Con ANTHROPIC_API_KEY, Claude mira los videos, arma los cortes y escribe la narración.
Con ELEVENLABS_API_KEY la voz es de ElevenLabs; si no, se usa Edge TTS (gratis).
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Literal

from .ai.director import build_director
from .ai.transcribe import NullTranscriber, SidecarTranscriber, Transcriber, build_transcriber
from .config import Settings, get_settings
from .db import InMemoryRepository, new_id
from .errors import PipelineError
from .media import ffmpeg
from .models import (
    Asset,
    AssetKind,
    Credit,
    PipelineOptions,
    RenderOptions,
    Short,
    ShortStatus,
    SourceRef,
    Stage,
)
from .pipeline.credits import publish_text
from .pipeline.runner import PipelineContext, run_pipeline
from .storage import LocalStorage

VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi"}
OWN_WORDS = {"", "propio", "mio", "mío", "yo", "own"}


def _expand_inputs(items: list[str]) -> list[Path]:
    """Archivos sueltos o carpetas (se toman los videos de adentro, en orden alfabético)."""
    out: list[Path] = []
    for item in items:
        p = Path(item).expanduser().resolve()
        if p.is_dir():
            out += sorted(f for f in p.iterdir() if f.suffix.lower() in VIDEO_EXT)
        else:
            out.append(p)
    return out


def _load_list(path: Path) -> list[tuple[Path, Credit]]:
    """Lee una lista JSON: [{"archivo": "...", "creador": "@x", "enlace": "...", ...}]."""
    try:
        data = json.loads(path.read_text("utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SystemExit(f"No se pudo leer la lista {path}: {exc}") from exc
    items = data.get("videos", data) if isinstance(data, dict) else data
    out = []
    for item in items:
        if isinstance(item, str):
            item = {"archivo": item}
        file = (path.parent / str(item.get("archivo") or item.get("file") or "")).resolve()
        creator = str(item.get("creador") or item.get("creator") or "").strip()
        out.append((file, Credit(
            creator="" if creator.lower() in OWN_WORDS else creator,
            url=str(item.get("enlace") or item.get("url") or ""),
            platform=str(item.get("plataforma") or item.get("platform") or ""),
            own=bool(item.get("propio")) or creator.lower() in OWN_WORDS,
        )))
    return out


def _inputs(args: argparse.Namespace) -> list[tuple[Path, Credit]]:
    pairs: list[tuple[Path, Credit]] = []
    if args.lista:
        pairs += _load_list(Path(args.lista).expanduser().resolve())
    files = _expand_inputs(args.videos)
    creators = args.creador or []
    links = args.enlace or []
    for i, f in enumerate(files):
        name = creators[i].strip() if i < len(creators) else ""
        own = name.lower() in OWN_WORDS
        pairs.append((f, Credit(creator="" if own else name,
                                url=links[i] if i < len(links) else "",
                                platform=args.plataforma or "", own=own)))
    return pairs


def _settings_for_cli(settings: Settings, tmp_root: Path) -> Settings:
    return settings.model_copy(update={
        "local_storage_dir": tmp_root / "storage", "work_dir": tmp_root / "work",
    })


def _make_short(args: argparse.Namespace, pairs: list[tuple[Path, Credit]], out: Path,
                settings: Settings, transcriber: Transcriber) -> int:
    tmp_root = Path(tempfile.mkdtemp(prefix="shorts-cli-"))
    settings = _settings_for_cli(settings, tmp_root)
    storage = LocalStorage(settings.local_storage_dir)
    repo = InMemoryRepository()
    user_id = settings.default_user_id

    refs: list[SourceRef] = []
    for i, (src, credit) in enumerate(pairs):
        info = ffmpeg.probe(src)
        asset = Asset(id=new_id(), user_id=user_id, kind=AssetKind.SOURCE,
                      storage_key=f"sources/{user_id}/{i:02d}_{src.name}",
                      mime_type="video/mp4", duration=info.duration)
        storage.put_file(src, asset.storage_key, asset.mime_type)
        repo.create_asset(asset)
        refs.append(SourceRef(asset_id=asset.id, credit=credit))

    narration: Literal["auto", "on", "off"] = (
        "off" if args.sin_narracion else ("on" if args.narracion else "auto"))
    options = PipelineOptions(
        render=RenderOptions(framing=args.encuadre, subtitles=not args.sin_subtitulos,
                             zooms=not args.sin_zoom, mute_game_audio=args.silenciar_juego,
                             subtitle_style=args.estilo, show_credits=not args.sin_rotulos),
        target_seconds=args.duracion,
        max_cut_seconds=args.corte_max,
        manual_start=args.inicio,
        manual_end=(args.inicio + args.duracion) if args.inicio is not None and args.duracion
        else None,
        language=args.idioma,
        narration=narration,
        narration_language=args.idioma_voz,
        tts_provider=args.tts,
        voice=args.voz,
    )
    short = repo.create_short(Short(id=new_id(), user_id=user_id, source_asset_id=refs[0].asset_id,
                                    prompt=args.prompt or "", options=options, sources=refs))
    job = repo.create_job(short.id, user_id)

    def on_event(stage: Stage, pct: int, msg: str) -> None:
        print(f"\r[{pct:3d}%] {msg:<60}", end="", flush=True)

    director = None if args.sin_ia else build_director(settings)
    if director is None and narration != "off":
        print("Aviso: sin ANTHROPIC_API_KEY no hay narración ni cortes con IA "
              "(se usa la selección automática).", file=sys.stderr)
    ctx = PipelineContext(settings=settings, repo=repo, storage=storage,
                          transcriber=transcriber, on_event=on_event, director=director)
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
    out.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(storage.path_for(render_key), out)
    text = publish_text(result.script, result.selection, result.source_refs())
    txt = out.with_suffix(".txt")
    txt.write_text(f"{text['title']}\n\n{text['description']}\n", encoding="utf-8")

    sel = result.selection
    summary: dict[str, Any] = {
        "salida": str(out),
        "descripcion": str(txt),
        "titulo": text["title"],
        "metodo": sel.method if sel else None,
        "duracion": round(sel.duration, 2) if sel else None,
        "cortes": [
            {"video": pairs[p.source][0].name, "inicio": p.start, "fin": p.end,
             "que_pasa": p.note}
            for p in sel.parts()
        ] if sel else [],
        "narracion": [ln.text for ln in result.script.lines] if result.script else [],
        "voz": f"{result.narration.provider} ({result.narration.voice})"
        if result.narration else None,
        "tiempos_s": ctx._timings,
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    shutil.rmtree(tmp_root, ignore_errors=True)
    return 0


def _cmd_procesar(args: argparse.Namespace) -> int:
    pairs = _inputs(args)
    if not pairs:
        print("Indica al menos un video (o --lista).", file=sys.stderr)
        return 2
    for src, _ in pairs:
        if not src.exists():
            print(f"No existe el archivo: {src}", file=sys.stderr)
            return 2
    others = [c for _, c in pairs if c.creator and not c.own]
    if others:
        print("Recuerda: el crédito no reemplaza el permiso del creador. Usa clips cortos, "
              "comenta encima y, si puedes, pide permiso.", file=sys.stderr)

    settings = get_settings()
    transcriber: Transcriber
    if args.palabras:
        transcriber = SidecarTranscriber(Path(args.palabras))
    elif args.sin_transcripcion:
        transcriber = NullTranscriber()
    else:
        transcriber = build_transcriber(settings)

    if args.por_separado:
        code = 0
        out_dir = Path(args.salida).expanduser().resolve() if args.salida else None
        for src, credit in pairs:
            out = (out_dir / f"{src.stem}_short.mp4") if out_dir else \
                src.with_name(f"{src.stem}_short.mp4")
            print(f"== {src.name}")
            code = max(code, _make_short(args, [(src, credit)], out, settings, transcriber))
        return code

    first = pairs[0][0]
    default_name = f"{first.stem}_short.mp4" if len(pairs) == 1 else "montaje_short.mp4"
    out = Path(args.salida).expanduser().resolve() if args.salida else first.with_name(default_name)
    return _make_short(args, pairs, out, settings, transcriber)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="shorts-worker", description="Worker de Shorts de GTA 6")
    p.add_argument("-v", "--verbose", action="store_true", help="Más detalle en los logs")
    sub = p.add_subparsers(dest="cmd", required=True)

    pr = sub.add_parser("procesar", help="Convierte uno o varios videos en un Short 9:16")
    pr.add_argument("videos", nargs="*", help="Videos o carpetas con videos")
    pr.add_argument("--lista", help="JSON con videos y créditos: "
                    '[{"archivo": "a.mp4", "creador": "@x", "enlace": "https://..."}]')
    pr.add_argument("--creador", action="append",
                    help="Creador de cada video, en el mismo orden (\"propio\" si es tuyo)")
    pr.add_argument("--enlace", action="append", help="Enlace al canal o video original")
    pr.add_argument("--plataforma", help="YouTube, TikTok, Twitch... (para la descripción)")
    pr.add_argument("--salida", help="Archivo de salida (o carpeta con --por-separado)")
    pr.add_argument("--por-separado", action="store_true", help="Un Short por cada video")
    pr.add_argument("--prompt", help="Indicaciones para la IA (tono, qué destacar...)")
    pr.add_argument("--sin-narracion", action="store_true", help="Sin voz con IA")
    pr.add_argument("--narracion", action="store_true",
                    help="Exige narración (falla si no hay clave de Claude)")
    pr.add_argument("--sin-ia", action="store_true", help="No usa Claude (cortes automáticos)")
    pr.add_argument("--tts", choices=["elevenlabs", "edge", "silent"], default=None,
                    help="Proveedor de voz (por defecto ElevenLabs si hay clave, si no Edge)")
    pr.add_argument("--voz", help="ID de voz de ElevenLabs o nombre de voz de Edge")
    pr.add_argument("--idioma-voz", default=None, help="Idioma de la narración (por defecto es)")
    pr.add_argument("--encuadre", choices=["blur", "crop", "blur_zoom"], default=None)
    pr.add_argument("--estilo", choices=["neon", "clean"], default="neon")
    pr.add_argument("--duracion", type=float, default=None, help="Duración objetivo (20-50 s)")
    pr.add_argument("--corte-max", type=float, default=None,
                    help="Largo máximo de cada corte al mezclar varios videos (por defecto 8 s)")
    pr.add_argument("--inicio", type=float, default=None,
                    help="Fuerza el inicio del fragmento (requiere --duracion)")
    pr.add_argument("--idioma", default=None, help="Idioma del audio original, ej. es")
    pr.add_argument("--palabras", help="JSON con palabras ya transcritas")
    pr.add_argument("--sin-transcripcion", action="store_true")
    pr.add_argument("--sin-subtitulos", action="store_true")
    pr.add_argument("--sin-rotulos", action="store_true",
                    help="No muestra \"Clip: @creador\" en pantalla")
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
