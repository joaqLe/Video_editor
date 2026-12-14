"""Engine API (FastAPI): punto de entrada interno que usa la web para encolar trabajo.

Todas las rutas, salvo /health, exigen la cabecera `X-Internal-Token`.
Arranque: `uvicorn shorts_worker.api:app --port 8000`
"""

from __future__ import annotations

import hmac
import logging
import mimetypes
import shutil
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from rq import Queue

from . import __version__
from .config import Settings, get_settings
from .db import Repository, new_id
from .errors import MediaError, NotFoundError, PipelineError, TransientError
from .media import ffmpeg
from .models import (
    Asset,
    AssetKind,
    Credit,
    Job,
    PipelineOptions,
    Short,
    ShortStatus,
    SourceRef,
    Stage,
)
from .pipeline.credits import publish_text
from .queue import enqueue_pipeline, get_queue
from .services import context_factory
from .storage import LocalStorage, Storage, split_key

log = logging.getLogger(__name__)

ALLOWED_VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi"}

app = FastAPI(title="GTA6 Shorts Engine", version=__version__)


# ------------------------------------------------------------------ dependencias


@lru_cache(maxsize=1)
def _ctx_cached() -> Any:
    return context_factory()


def get_repo() -> Repository:
    return _ctx_cached().repo  # type: ignore[no-any-return]


def get_storage() -> Storage:
    return _ctx_cached().storage  # type: ignore[no-any-return]


def get_job_queue() -> Queue:
    return get_queue()


def require_token(
    settings: Annotated[Settings, Depends(get_settings)],
    x_internal_token: Annotated[str | None, Header()] = None,
    token: Annotated[str | None, Query()] = None,
) -> None:
    """Compara en tiempo constante. `?token=` se acepta solo para reproducir archivos."""
    supplied = x_internal_token or token or ""
    if not hmac.compare_digest(supplied, settings.engine_internal_token):
        raise HTTPException(status_code=401, detail="Token interno inválido")


Auth = Depends(require_token)


# ------------------------------------------------------------------ errores


@app.exception_handler(NotFoundError)
async def _not_found(_: Request, exc: NotFoundError) -> JSONResponse:
    return JSONResponse(status_code=404, content={"error": exc.code, "message": exc.message})


@app.exception_handler(TransientError)
async def _transient(_: Request, exc: TransientError) -> JSONResponse:
    return JSONResponse(status_code=503, content={"error": exc.code, "message": exc.message})


@app.exception_handler(PipelineError)
async def _pipeline(_: Request, exc: PipelineError) -> JSONResponse:
    return JSONResponse(status_code=400, content={"error": exc.code, "message": exc.message})


# ------------------------------------------------------------------ esquemas


class RegisterAssetIn(BaseModel):
    """Para archivos que la web ya subió directo a Storage."""

    storage_key: str
    mime_type: str = "video/mp4"
    user_id: str | None = None
    kind: AssetKind = AssetKind.SOURCE


class SourceIn(BaseModel):
    """Un video para el montaje y de quién es (para el crédito)."""

    asset_id: str
    creator: str = ""
    url: str = ""
    platform: str = ""
    own: bool = False


class PipelineIn(BaseModel):
    source_asset_id: str | None = None
    sources: list[SourceIn] | None = Field(
        None, description="Varios videos para un mismo Short (con crédito a cada creador)")
    short_id: str | None = Field(None, description="Para re-procesar un Short existente")
    user_id: str | None = None
    prompt: str = ""
    options: PipelineOptions | None = None
    from_stage: Stage | None = None


class PipelineOut(BaseModel):
    short_id: str
    job_id: str
    rq_job_id: str


class ShortOut(BaseModel):
    short: Short
    jobs: list[Job]
    render_url: str | None = None
    # Listos para pegar en YouTube: título y descripción con créditos y hashtags.
    title: str = ""
    description: str = ""


# ------------------------------------------------------------------ rutas


@app.get("/health")
def health(settings: Annotated[Settings, Depends(get_settings)]) -> dict[str, Any]:
    checks: dict[str, Any] = {"version": __version__, "ffmpeg": shutil.which("ffmpeg") is not None}
    try:
        checks["redis"] = bool(get_queue(settings).connection.ping())
    except Exception as exc:  # health nunca debe lanzar
        checks["redis"] = False
        checks["redis_error"] = str(exc)[:200]
    checks["storage"] = settings.storage_driver
    checks["transcriber"] = settings.transcriber
    checks["ai"] = "claude" if settings.anthropic_api_key else "sin clave (cortes automáticos)"
    checks["voice"] = ("elevenlabs" if settings.elevenlabs_api_key and
                       settings.tts_provider in ("auto", "elevenlabs") else settings.tts_provider
                       if settings.tts_provider != "auto" else "edge")
    checks["ok"] = bool(checks["ffmpeg"] and checks["redis"])
    return checks


@app.post("/uploads", dependencies=[Auth], response_model=Asset, status_code=201)
async def upload_video(
    settings: Annotated[Settings, Depends(get_settings)],
    repo: Annotated[Repository, Depends(get_repo)],
    storage: Annotated[Storage, Depends(get_storage)],
    file: Annotated[UploadFile, File(description="Video original")],
    user_id: Annotated[str | None, Form()] = None,
) -> Asset:
    """Sube un video al almacenamiento (útil en desarrollo y para el Atajo vía la web)."""
    ext = Path(file.filename or "video.mp4").suffix.lower()
    if ext not in ALLOWED_VIDEO_EXT:
        raise HTTPException(400, f"Formato no soportado: {ext or 'sin extensión'}")
    uid = user_id or settings.default_user_id
    asset_id = new_id()
    with tempfile.TemporaryDirectory() as tmp:
        local = Path(tmp) / f"upload{ext}"
        with local.open("wb") as out:
            while chunk := await file.read(4 * 1024 * 1024):
                out.write(chunk)
        try:
            info = ffmpeg.probe(local)
        except MediaError as exc:
            raise HTTPException(400, exc.message) from exc
        key = f"sources/{uid}/{asset_id}{ext}"
        mime = mimetypes.guess_type(local.name)[0] or "video/mp4"
        storage.put_file(local, key, mime)
    w, h = info.display_size
    asset = Asset(id=asset_id, user_id=uid, kind=AssetKind.SOURCE, storage_key=key,
                  mime_type=mime, duration=info.duration, width=w, height=h,
                  metadata={"original_name": file.filename, "has_audio": info.has_audio})
    return repo.create_asset(asset)


@app.post("/assets/register", dependencies=[Auth], response_model=Asset, status_code=201)
def register_asset(
    body: RegisterAssetIn,
    settings: Annotated[Settings, Depends(get_settings)],
    repo: Annotated[Repository, Depends(get_repo)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> Asset:
    split_key(body.storage_key)
    if not storage.exists(body.storage_key):
        raise HTTPException(404, f"No existe {body.storage_key} en el almacenamiento")
    asset = Asset(id=new_id(), user_id=body.user_id or settings.default_user_id,
                  kind=body.kind, storage_key=body.storage_key, mime_type=body.mime_type)
    return repo.create_asset(asset)


@app.post("/jobs/pipeline", dependencies=[Auth], response_model=PipelineOut, status_code=202)
def start_pipeline(
    body: PipelineIn,
    settings: Annotated[Settings, Depends(get_settings)],
    repo: Annotated[Repository, Depends(get_repo)],
    queue: Annotated[Queue, Depends(get_job_queue)],
) -> PipelineOut:
    """Crea un Short nuevo (con `source_asset_id`) o re-procesa uno (con `short_id`)."""
    if body.short_id:
        short = repo.get_short(body.short_id)
        # Cada re-proceso genera una versión nueva del render (las anteriores se conservan).
        updates: dict[str, Any] = {"version": short.version + 1}
        if body.options is not None:
            updates["options"] = body.options
        if body.prompt:
            updates["prompt"] = body.prompt
        short = repo.update_short(short.id, **updates)
    elif body.source_asset_id or body.sources:
        items = body.sources or [SourceIn(asset_id=body.source_asset_id or "", own=True)]
        if len(items) > 12:
            raise HTTPException(400, "Máximo 12 videos por Short")
        refs: list[SourceRef] = []
        for item in items:
            source = repo.get_asset(item.asset_id)
            if source.kind != AssetKind.SOURCE:
                raise HTTPException(400, f"El asset {item.asset_id} no es un video fuente")
            refs.append(SourceRef(asset_id=source.id, credit=Credit(
                creator=item.creator.strip(), url=item.url.strip(),
                platform=item.platform.strip(), own=item.own or not item.creator.strip())))
        first = repo.get_asset(refs[0].asset_id)
        short = repo.create_short(Short(
            id=new_id(), user_id=body.user_id or first.user_id or settings.default_user_id,
            source_asset_id=first.id, prompt=body.prompt, sources=refs,
            options=body.options or PipelineOptions(), status=ShortStatus.DRAFT,
        ))
    else:
        raise HTTPException(400, "Indica source_asset_id, sources o short_id")

    job = repo.create_job(short.id, short.user_id)
    rq_job = enqueue_pipeline(queue, short.id, job.id, body.from_stage)
    repo.update_job(job.id, rq_job_id=rq_job.id)
    return PipelineOut(short_id=short.id, job_id=job.id, rq_job_id=rq_job.id)


@app.get("/shorts/{short_id}", dependencies=[Auth], response_model=ShortOut)
def get_short(
    short_id: str,
    repo: Annotated[Repository, Depends(get_repo)],
    storage: Annotated[Storage, Depends(get_storage)],
) -> ShortOut:
    short = repo.get_short(short_id)
    url = None
    if short.render_asset_id:
        url = storage.signed_url(repo.get_asset(short.render_asset_id).storage_key)
    text = publish_text(short.script, short.selection, short.source_refs())
    return ShortOut(short=short, jobs=repo.list_jobs(short_id), render_url=url,
                    title=text["title"], description=text["description"])


@app.get("/files/{key:path}", dependencies=[Auth])
def get_file(key: str, storage: Annotated[Storage, Depends(get_storage)]) -> FileResponse:
    """Solo con STORAGE_DRIVER=local: sirve archivos guardados (con soporte de Range)."""
    if not isinstance(storage, LocalStorage):
        raise HTTPException(404, "Con Supabase usa la URL firmada")
    path = storage.path_for(key)
    if not path.exists():
        raise HTTPException(404, "Archivo no encontrado")
    return FileResponse(path, media_type=mimetypes.guess_type(path.name)[0])
