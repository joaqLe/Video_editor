"""Fixtures: videos sintéticos generados con ffmpeg (no hace falta material real)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from shorts_worker.ai.transcribe import SidecarTranscriber
from shorts_worker.config import Settings
from shorts_worker.db import InMemoryRepository, new_id
from shorts_worker.models import Asset, AssetKind, PipelineOptions, Short
from shorts_worker.pipeline.runner import PipelineContext
from shorts_worker.storage import LocalStorage

USER = "00000000-0000-0000-0000-000000000001"


def _ffmpeg(*args: str) -> None:
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args], check=True)


@pytest.fixture(scope="session")
def media_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("media")


@pytest.fixture(scope="session")
def horizontal_video(media_dir: Path) -> Path:
    """60 s, 1280x720, con 3 "escenas" de color y un pico de volumen entre 25 y 29 s."""
    out = media_dir / "horizontal.mp4"
    _ffmpeg(
        "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=20",
        "-f", "lavfi", "-i", "color=c=red:size=1280x720:rate=30:duration=20",
        "-f", "lavfi", "-i", "color=c=blue:size=1280x720:rate=30:duration=20",
        "-f", "lavfi", "-i", "sine=frequency=300:duration=60:sample_rate=48000",
        "-filter_complex",
        "[0:v][1:v][2:v]concat=n=3:v=1:a=0[v];"
        "[3:a]volume='if(between(t,25,29),1.0,0.06)':eval=frame[a]",
        "-map", "[v]", "-map", "[a]", "-c:v", "libx264", "-preset", "ultrafast",
        "-c:a", "aac", str(out),
    )
    words = []
    t = 22.0
    texto = ["mira", "esto", "compadre", "el", "auto", "salió", "volando", "por", "los",
             "aires", "qué", "locura"]
    for w in texto:
        words.append({"start": round(t, 2), "end": round(t + 0.35, 2), "text": w})
        t += 0.45
    (media_dir / "horizontal.words.json").write_text(
        json.dumps({"language": "es", "words": words}), "utf-8"
    )
    return out


@pytest.fixture(scope="session")
def vertical_rotated_video(media_dir: Path) -> Path:
    """Como un video de iPhone: guardado 1280x720 con metadato de rotación 90°, sin audio."""
    raw = media_dir / "raw_vertical.mp4"
    _ffmpeg("-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=30:duration=25",
            "-c:v", "libx264", "-preset", "ultrafast", str(raw))
    out = media_dir / "vertical.mp4"
    _ffmpeg("-display_rotation", "90", "-i", str(raw), "-c", "copy", str(out))
    return out


@pytest.fixture()
def settings(tmp_path: Path) -> Settings:
    return Settings(
        local_storage_dir=tmp_path / "storage",
        work_dir=tmp_path / "work",
        transcriber="sidecar",
        video_preset="ultrafast",
        default_user_id=USER,
    )


@pytest.fixture()
def make_ctx(settings: Settings):  # type: ignore[no-untyped-def]
    def _make(sidecar: Path | None = None) -> PipelineContext:
        return PipelineContext(
            settings=settings,
            repo=InMemoryRepository(),
            storage=LocalStorage(settings.local_storage_dir),
            transcriber=SidecarTranscriber(sidecar),
        )
    return _make


def add_source(ctx: PipelineContext, video: Path, options: PipelineOptions | None = None) -> Short:
    asset = Asset(id=new_id(), user_id=USER, kind=AssetKind.SOURCE,
                  storage_key=f"sources/{USER}/{video.name}", mime_type="video/mp4")
    ctx.storage.put_file(video, asset.storage_key, asset.mime_type)
    ctx.repo.create_asset(asset)
    return ctx.repo.create_short(Short(id=new_id(), user_id=USER, source_asset_id=asset.id,
                                       options=options or PipelineOptions()))
