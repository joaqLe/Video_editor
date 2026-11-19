"""Pruebas de punta a punta del pipeline con videos sintéticos."""

from __future__ import annotations

from pathlib import Path

from conftest import USER, add_source

from shorts_worker.db import new_id
from shorts_worker.media import ffmpeg
from shorts_worker.models import (
    Asset,
    AssetKind,
    JobStatus,
    PipelineOptions,
    RenderOptions,
    Short,
    ShortStatus,
    Stage,
)
from shorts_worker.pipeline.runner import run_pipeline


def _render_path(ctx, short: Short) -> Path:  # type: ignore[no-untyped-def]
    assert short.render_asset_id
    return ctx.storage.path_for(ctx.repo.get_asset(short.render_asset_id).storage_key)


def test_full_pipeline_horizontal(make_ctx, horizontal_video: Path) -> None:  # type: ignore[no-untyped-def]
    ctx = make_ctx(horizontal_video.with_name("horizontal.words.json"))
    short = add_source(ctx, horizontal_video)
    job = ctx.repo.create_job(short.id, USER)

    result = run_pipeline(ctx, short.id, job.id)

    assert result.status == ShortStatus.READY, result.error
    info = ffmpeg.probe(_render_path(ctx, result))
    assert (info.width, info.height) == (1080, 1920)
    assert info.has_audio
    assert 19.5 <= info.duration <= 50.5
    assert result.selection and 20 - 0.01 <= result.selection.duration <= 50.01

    analysis = ctx.repo.get_analysis(short.source_asset_id)
    assert analysis and len(analysis.transcript.words) == 12
    assert len(analysis.scenes) >= 3, analysis.scenes
    assert analysis.keyframes and all(ctx.storage.exists(k.storage_key)
                                      for k in analysis.keyframes)

    final_job = ctx.repo.get_job(job.id)
    assert final_job.status == JobStatus.SUCCEEDED and final_job.progress == 100


def test_rerender_from_render_stage_reuses_analysis(make_ctx, horizontal_video: Path) -> None:  # type: ignore[no-untyped-def]
    ctx = make_ctx(horizontal_video.with_name("horizontal.words.json"))
    short = add_source(ctx, horizontal_video, PipelineOptions(
        manual_start=10, manual_end=31, render=RenderOptions(framing="crop", zooms=False)))
    run_pipeline(ctx, short.id, ctx.repo.create_job(short.id, USER).id)
    first = ctx.repo.get_short(short.id)
    assert first.selection and first.selection.method == "manual"

    # Cambio de encuadre: solo se repite render y se crea la versión 2.
    calls = {"n": 0}
    original = ctx.transcriber.transcribe

    def counting(*a, **k):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        return original(*a, **k)

    ctx.transcriber.transcribe = counting  # type: ignore[method-assign]
    ctx.repo.update_short(short.id, version=2,
                          options=first.options.model_copy(
                              update={"render": RenderOptions(framing="blur")}))
    second = run_pipeline(ctx, short.id, ctx.repo.create_job(short.id, USER).id, Stage.RENDER)

    assert second.status == ShortStatus.READY
    assert second.render_asset_id != first.render_asset_id
    assert calls["n"] == 0
    assert abs(ffmpeg.probe(_render_path(ctx, second)).duration - 21) < 0.2


def test_vertical_iphone_video_without_audio(make_ctx, vertical_rotated_video: Path) -> None:  # type: ignore[no-untyped-def]
    ctx = make_ctx()
    short = add_source(ctx, vertical_rotated_video)
    result = run_pipeline(ctx, short.id, ctx.repo.create_job(short.id, USER).id)
    assert result.status == ShortStatus.READY, result.error
    assert result.media_info and result.media_info.display_size == (720, 1280)
    info = ffmpeg.probe(_render_path(ctx, result))
    assert (info.width, info.height) == (1080, 1920)
    assert info.has_audio  # pista silenciosa agregada


def test_corrupt_file_marks_short_failed(make_ctx, tmp_path: Path) -> None:  # type: ignore[no-untyped-def]
    ctx = make_ctx()
    bad = tmp_path / "roto.mp4"
    bad.write_bytes(b"esto no es un video")
    asset = Asset(id=new_id(), user_id=USER, kind=AssetKind.SOURCE,
                  storage_key=f"sources/{USER}/roto.mp4", mime_type="video/mp4")
    ctx.storage.put_file(bad, asset.storage_key, asset.mime_type)
    ctx.repo.create_asset(asset)
    short = ctx.repo.create_short(Short(id=new_id(), user_id=USER, source_asset_id=asset.id))
    job = ctx.repo.create_job(short.id, USER)

    result = run_pipeline(ctx, short.id, job.id)

    assert result.status == ShortStatus.FAILED
    assert result.error and "válido" in result.error
    assert ctx.repo.get_job(job.id).status == JobStatus.FAILED
