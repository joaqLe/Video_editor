"""Prueba del repositorio Postgres contra una base real.

Se salta si no existe TEST_DATABASE_URL. La base debe tener aplicados
supabase/local/00_auth_shim.sql, las migraciones y supabase/local/99_dev_user.sql.
"""

from __future__ import annotations

import os

import pytest

from shorts_worker.db import PostgresRepository, new_id
from shorts_worker.models import (
    Analysis,
    Asset,
    AssetKind,
    JobStatus,
    PipelineOptions,
    Scene,
    Selection,
    Short,
    ShortStatus,
    Stage,
    Transcript,
)

USER = "00000000-0000-0000-0000-000000000001"
DSN = os.environ.get("TEST_DATABASE_URL")

pytestmark = [pytest.mark.postgres,
              pytest.mark.skipif(not DSN, reason="TEST_DATABASE_URL no definido")]


def test_round_trip() -> None:
    assert DSN
    repo = PostgresRepository(DSN)
    asset = repo.create_asset(Asset(id=new_id(), user_id=USER, kind=AssetKind.SOURCE,
                                    storage_key=f"sources/{USER}/{new_id()}.mp4",
                                    mime_type="video/mp4", duration=60.0,
                                    metadata={"original_name": "x.mp4"}))
    assert repo.get_asset(asset.id).metadata["original_name"] == "x.mp4"

    short = repo.create_short(Short(id=new_id(), user_id=USER, source_asset_id=asset.id,
                                    prompt="gracioso", options=PipelineOptions(target_seconds=25)))
    sel = Selection(start=1.0, end=26.0, score=0.7)
    updated = repo.update_short(short.id, status=ShortStatus.READY, selection=sel)
    assert updated.status == ShortStatus.READY
    assert updated.selection == sel
    assert repo.get_short(short.id).options.target_seconds == 25

    job = repo.create_job(short.id, USER)
    repo.update_job(job.id, stage=Stage.RENDER, status=JobStatus.RUNNING, progress=40)
    jobs = repo.list_jobs(short.id)
    assert jobs[0].stage == Stage.RENDER and jobs[0].progress == 40

    analysis = Analysis(duration=60, transcript=Transcript(language="es"),
                        scenes=[Scene(start=0, end=60)], peaks=[])
    repo.save_analysis(asset.id, analysis)
    repo.save_analysis(asset.id, analysis)  # upsert
    assert repo.get_analysis(asset.id) == analysis
