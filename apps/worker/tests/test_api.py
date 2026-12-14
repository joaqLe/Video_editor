"""Pruebas del Engine API con Redis falso y la cola en modo síncrono."""

from __future__ import annotations

from pathlib import Path

import fakeredis
import pytest
from fastapi.testclient import TestClient
from rq import Queue

from shorts_worker import api, services
from shorts_worker.config import Settings, get_settings

TOKEN = "token-de-prueba-123"


@pytest.fixture()
def client(settings: Settings, make_ctx, horizontal_video: Path):  # type: ignore[no-untyped-def]
    test_settings = settings.model_copy(update={"engine_internal_token": TOKEN})
    ctx = make_ctx(horizontal_video.with_name("horizontal.words.json"))
    ctx.settings = test_settings
    services.set_context_factory(lambda: ctx)
    api._ctx_cached.cache_clear()
    queue = Queue("test", connection=fakeredis.FakeStrictRedis(), is_async=False)
    api.app.dependency_overrides[get_settings] = lambda: test_settings
    api.app.dependency_overrides[api.get_job_queue] = lambda: queue
    yield TestClient(api.app)
    api.app.dependency_overrides.clear()
    services.set_context_factory(services.default_context)
    api._ctx_cached.cache_clear()


def test_requires_token(client: TestClient) -> None:
    assert client.post("/jobs/pipeline", json={}).status_code == 401
    assert client.post("/jobs/pipeline", json={},
                       headers={"X-Internal-Token": "malo-malo"}).status_code == 401


def test_upload_process_and_download(client: TestClient, horizontal_video: Path) -> None:
    h = {"X-Internal-Token": TOKEN}
    with horizontal_video.open("rb") as fh:
        up = client.post("/uploads", headers=h,
                         files={"file": ("partida.mp4", fh, "video/mp4")})
    assert up.status_code == 201, up.text
    asset = up.json()
    assert asset["width"] == 1280 and asset["kind"] == "source"

    started = client.post("/jobs/pipeline", headers=h,
                          json={"source_asset_id": asset["id"], "prompt": "épico"})
    assert started.status_code == 202, started.text
    short_id = started.json()["short_id"]

    detail = client.get(f"/shorts/{short_id}", headers=h).json()
    assert detail["short"]["status"] == "ready", detail
    assert detail["jobs"][0]["status"] == "succeeded"
    url = detail["render_url"]
    assert url.startswith("/files/renders/")

    video = client.get(url, params={"token": TOKEN})
    assert video.status_code == 200 and len(video.content) > 10_000

    # Re-proceso con otro encuadre: versión 2.
    again = client.post("/jobs/pipeline", headers=h, json={
        "short_id": short_id, "from_stage": "render",
        "options": {"render": {"framing": "crop"}},
    })
    assert again.status_code == 202
    detail2 = client.get(f"/shorts/{short_id}", headers=h).json()
    assert detail2["short"]["version"] == 2 and detail2["short"]["status"] == "ready"
    assert detail2["render_url"] != url


def test_rejects_non_video(client: TestClient) -> None:
    r = client.post("/uploads", headers={"X-Internal-Token": TOKEN},
                    files={"file": ("nota.txt", b"hola", "text/plain")})
    assert r.status_code == 400


def test_unknown_short_is_404(client: TestClient) -> None:
    r = client.get("/shorts/00000000-0000-0000-0000-00000000ffff",
                   headers={"X-Internal-Token": TOKEN})
    assert r.status_code == 404


def test_several_videos_with_credits(client: TestClient, horizontal_video: Path,
                                     vertical_rotated_video: Path) -> None:
    h = {"X-Internal-Token": TOKEN}
    ids = []
    for video in (horizontal_video, vertical_rotated_video):
        with video.open("rb") as fh:
            up = client.post("/uploads", headers=h, files={"file": (video.name, fh, "video/mp4")})
        assert up.status_code == 201, up.text
        ids.append(up.json()["id"])

    started = client.post("/jobs/pipeline", headers=h, json={"sources": [
        {"asset_id": ids[0], "creator": "@CreadorUno", "url": "https://youtube.com/@uno"},
        {"asset_id": ids[1], "own": True},
    ]})
    assert started.status_code == 202, started.text
    detail = client.get(f"/shorts/{started.json()['short_id']}", headers=h).json()
    assert detail["short"]["status"] == "ready", detail
    assert len(detail["short"]["sources"]) == 2
    assert {p["source"] for p in detail["short"]["selection"]["segments"]} == {0, 1}
    assert "@CreadorUno: https://youtube.com/@uno" in detail["description"]
    assert detail["description"].endswith("#shorts")
