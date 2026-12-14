"""Fase 2: montaje con IA, varios videos con crédito, narración, ducking y subtítulos de la voz.

Claude y los servicios de voz se reemplazan por dobles (sin red ni claves).
"""

from __future__ import annotations

import base64
import json
import types
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pytest
from conftest import USER, add_source

from shorts_worker.ai import tts as tts_mod
from shorts_worker.ai.director import (
    ClaudeDirector,
    EditPlan,
    FakeDirector,
    PlannedCut,
    PlannedLine,
    ScriptPlan,
    build_edit_content,
)
from shorts_worker.ai.tts import (
    EdgeTTS,
    ElevenLabsTTS,
    SilentTTS,
    estimate_words,
    words_from_characters,
)
from shorts_worker.config import Settings
from shorts_worker.db import new_id
from shorts_worker.errors import PipelineError
from shorts_worker.media import ffmpeg, mixing
from shorts_worker.media.render import RenderSpec, VideoPart, build_command
from shorts_worker.models import (
    Analysis,
    Asset,
    AssetKind,
    Credit,
    PipelineOptions,
    Scene,
    Script,
    Segment,
    Selection,
    Short,
    ShortStatus,
    SourceRef,
    Transcript,
    Word,
)
from shorts_worker.pipeline import direct
from shorts_worker.pipeline.credits import credit_overlays, credits_block, publish_text
from shorts_worker.pipeline.runner import run_pipeline

# ------------------------------------------------------------------ tiempos de la voz


def test_words_from_characters_groups_by_word() -> None:
    text = "Hola che"
    starts = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7]
    ends = [s + 0.1 for s in starts]
    words = words_from_characters(text, starts, ends)
    assert [w.text for w in words] == ["Hola", "che"]
    assert words[0].start == 0.0 and words[0].end == pytest.approx(0.4)
    assert words[1].start == pytest.approx(0.5) and words[1].end == pytest.approx(0.8)


def test_estimate_words_spreads_duration() -> None:
    words = estimate_words("uno dos tres", 3.0, offset=1.0)
    assert len(words) == 3 and words[0].start == 1.0
    assert words[-1].end <= 4.0
    assert all(a.end <= b.start for a, b in zip(words, words[1:], strict=False))


# ------------------------------------------------------------------ narración y mezcla


def _speech(tmp_path: Path, text: str, name: str) -> mixing.LineAudio:
    clip = SilentTTS().synthesize(text, tmp_path / name)
    return mixing.LineAudio(wanted_start=0.0, path=clip.path, words=clip.words, text=text)


def test_narration_lines_never_overlap(tmp_path: Path) -> None:
    a = _speech(tmp_path, "uno dos tres cuatro cinco seis", "a")  # ~2.3 s
    b = _speech(tmp_path, "siete ocho", "b")
    lines = [a, mixing.LineAudio(wanted_start=1.0, path=b.path, words=b.words, text=b.text)]
    track = mixing.build_narration(lines, 10.0, tmp_path)
    assert track.audio.shape == (10 * mixing.RATE, 1)
    first_end = max(w.end for w in track.words[:6])
    assert track.words[6].start >= first_end  # la segunda frase espera a la primera
    assert track.tempo == 1.0 and track.dropped_lines == 0


def test_narration_speeds_up_or_drops_when_too_long(tmp_path: Path) -> None:
    text = "una frase bastante larga para un espacio muy corto de video"
    lines = [_speech(tmp_path, text, f"l{i}") for i in range(3)]
    track = mixing.build_narration(lines, 6.0, tmp_path)
    assert track.tempo > 1.0
    assert all(w.end <= 6.0 for w in track.words)
    assert track.dropped_lines >= 1


def test_ducking_lowers_game_under_voice(tmp_path: Path) -> None:
    n = 4 * mixing.RATE
    t = np.arange(n) / mixing.RATE
    game = (0.3 * np.sin(2 * np.pi * 440 * t)).astype(np.float32)[:, None].repeat(2, axis=1)
    voice = np.zeros((n, 1), np.float32)
    voice[mixing.RATE: 2 * mixing.RATE, 0] = 0.2 * np.sin(2 * np.pi * 200 * t[:mixing.RATE])
    active = mixing.speech_activity(voice)
    gain = mixing.duck_gain(active, 14.0)
    assert gain[int(1.6 * mixing.RATE)] < 0.3  # con voz: ~-14 dB
    assert gain[int(3.8 * mixing.RATE)] > 0.9  # sin voz: vuelve a 1
    result = mixing.mix(game, voice, tmp_path / "mix.wav")
    mixed = mixing.read_wav(result.path)
    assert mixed.shape == (n, 2) and np.abs(mixed).max() <= 1.0


# ------------------------------------------------------------------ validación del montaje


def _analysis(duration: float, words: list[Word] | None = None) -> Analysis:
    return Analysis(duration=duration, transcript=Transcript(words=words or []),
                    scenes=[Scene(start=0, end=duration)], peaks=[])


def test_plan_to_selection_cleans_ai_output() -> None:
    analyses = [_analysis(30, [Word(start=9.8, end=10.4, text="hola")]), _analysis(20)]
    plan = EditPlan(summary="s", tags=["Acción"], graphic_violence_times=[3.0], cuts=[
        PlannedCut(source=0, start=10.0, end=16.0, what_happens="choque"),  # parte una palabra
        PlannedCut(source=5, start=0, end=5, what_happens="fuente inexistente"),
        PlannedCut(source=1, start=2, end=40, what_happens="demasiado largo"),
        PlannedCut(source=0, start=11.0, end=15.0, what_happens="repetido"),
        PlannedCut(source=1, start=4, end=4.5, what_happens="muy corto"),
    ])
    sel = direct.plan_to_selection(plan, analyses, min_seconds=10, max_seconds=50,
                                   max_cut_seconds=8)
    assert sel is not None and sel.method == "llm"
    assert len(sel.segments) == 2
    first, second = sel.segments
    assert first.start <= 9.8  # no corta "hola" a la mitad
    assert second.source == 1 and second.duration == pytest.approx(8.0)
    assert sel.tags == ["acción"] and sel.reasons["violence_first_7s"] == 1.0


def test_plan_to_selection_caps_total_and_rejects_empty() -> None:
    analyses = [_analysis(120)]
    plan = EditPlan(summary="", tags=[], graphic_violence_times=[], cuts=[
        PlannedCut(source=0, start=i * 20, end=i * 20 + 15, what_happens="") for i in range(5)])
    sel = direct.plan_to_selection(plan, analyses, min_seconds=20, max_seconds=40,
                                   max_cut_seconds=None)
    assert sel is not None and sel.duration == pytest.approx(40)
    empty = EditPlan(summary="", tags=[], graphic_violence_times=[], cuts=[])
    assert direct.plan_to_selection(empty, analyses, min_seconds=20, max_seconds=40,
                                    max_cut_seconds=None) is None


def test_selection_clip_time_mapping() -> None:
    sel = Selection(start=10, end=15, score=1, segments=[
        Segment(start=10, end=15, source=0), Segment(start=3, end=6, source=1)])
    assert sel.duration == 8 and sel.clip_offsets() == [0, 5]
    assert sel.to_clip_time(1, 4.0) == pytest.approx(6.0)
    assert sel.to_clip_time(0, 20) is None


# ------------------------------------------------------------------ créditos


def test_credits_overlay_and_description() -> None:
    sources = [SourceRef(asset_id="a", credit=Credit(creator="@Uno", url="https://yt/uno")),
               SourceRef(asset_id="b", credit=Credit(own=True)),
               SourceRef(asset_id="c", credit=Credit(creator="@Uno", url="https://yt/uno")),
               SourceRef(asset_id="d", credit=Credit(creator="@NoUsado"))]
    sel = Selection(start=0, end=4, score=1, segments=[
        Segment(start=0, end=4, source=0), Segment(start=0, end=3, source=2),
        Segment(start=0, end=2, source=1)])
    overlays = credit_overlays(sel, sources)
    assert overlays == [(0.0, 7.0, "Clip: @Uno")]  # dos cortes seguidos del mismo creador
    block = credits_block(sources, {0, 1, 2})
    assert block.count("@Uno") == 1 and "@NoUsado" not in block
    text = publish_text(Script(title="Título", description="Desc", hashtags=["#GTA6"]), sel,
                        sources)
    assert text["title"] == "Título"
    assert "Clips originales de:" in text["description"]
    assert text["description"].endswith("#GTA6 #shorts")


# ------------------------------------------------------------------ Claude (cliente falso)


class _FakeMessages:
    def __init__(self, parsed: Any, stop_reason: str = "end_turn") -> None:
        self.parsed = parsed
        self.stop_reason = stop_reason
        self.calls: list[dict[str, Any]] = []

    def parse(self, **kwargs: Any) -> Any:
        self.calls.append(kwargs)
        return types.SimpleNamespace(parsed_output=self.parsed, stop_reason=self.stop_reason)


def _fake_client(messages: _FakeMessages) -> Any:
    return types.SimpleNamespace(beta=types.SimpleNamespace(messages=messages))


def test_claude_director_request_shape(tmp_path: Path, settings: Settings) -> None:
    jpg = tmp_path / "f.jpg"
    jpg.write_bytes(b"\xff\xd8fake")
    plan = EditPlan(summary="s", tags=[], graphic_violence_times=[], cuts=[])
    msgs = _FakeMessages(plan)
    director = ClaudeDirector(settings, client=_fake_client(msgs))
    req = direct.build_edit_request(
        [_analysis(30)], [SourceRef(asset_id="a", credit=Credit(creator="@x"))],
        [direct.Frame(source=0, time=1.5, path=jpg)], min_seconds=20, max_seconds=50,
        target_seconds=30, max_cut_seconds=8, prompt="gracioso", language="es")
    assert director.plan_edit(req) is plan
    call = msgs.calls[0]
    assert call["model"] == "claude-opus-5-5"
    assert call["output_format"] is EditPlan
    assert call["fallbacks"] == "default" and call["betas"] == ["server-side-fallback-2026-07-01"]
    assert call["output_config"] == {"effort": "high"}
    content = call["messages"][0]["content"]
    assert any(b["type"] == "image" for b in content)
    assert "Pedido del usuario: gracioso" in content[0]["text"]
    assert "de @x" in content[0]["text"]


def test_claude_director_refusal_is_an_error(settings: Settings) -> None:
    msgs = _FakeMessages(None, stop_reason="refusal")
    director = ClaudeDirector(settings, client=_fake_client(msgs))
    with pytest.raises(PipelineError) as err:
        director._call("s", [], EditPlan)
    assert err.value.code == "ai_refusal"


def test_edit_content_mentions_cut_limit_with_several_videos(tmp_path: Path) -> None:
    req = direct.build_edit_request(
        [_analysis(30), _analysis(40)], [SourceRef(asset_id="a"), SourceRef(asset_id="b")], [],
        min_seconds=20, max_seconds=50, target_seconds=30, max_cut_seconds=6, prompt="",
        language="es")
    text = build_edit_content(req)[0]["text"]
    assert "como máximo 6 s" in text and "Video 2" in text


# ------------------------------------------------------------------ ElevenLabs y Edge (sin red)


def _eleven_payload(text: str) -> dict[str, Any]:
    n = len(text)
    return {
        "audio_base64": base64.b64encode(b"ID3fake-mp3").decode(),
        "alignment": {"characters": list(text),
                      "character_start_times_seconds": [i * 0.05 for i in range(n)],
                      "character_end_times_seconds": [i * 0.05 + 0.05 for i in range(n)]},
    }


def test_elevenlabs_parses_alignment_and_falls_back_model(tmp_path: Path,
                                                          settings: Settings) -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append(body)
        assert request.headers["xi-api-key"] == "clave"
        if body["model_id"] == "eleven_v4":
            return httpx.Response(400, json={"detail": "model not available"})
        return httpx.Response(200, json=_eleven_payload(body["text"]))

    s = settings.model_copy(update={"elevenlabs_api_key": "clave"})
    tts = ElevenLabsTTS(s, client=httpx.Client(transport=httpx.MockTransport(handler)))
    clip = tts.synthesize("Mira esto", tmp_path / "x.mp3", emotion="emocionado",
                          previous_text="Antes", next_text="Después")
    assert [w.text for w in clip.words] == ["Mira", "esto"]
    assert clip.path.read_bytes() == b"ID3fake-mp3"
    assert [b["model_id"] for b in seen] == ["eleven_v4", "eleven_multilingual_v2"]
    assert seen[-1]["previous_text"] == "Antes" and seen[-1]["voice_settings"]["style"] > 0.5
    assert tts.model == "eleven_multilingual_v2"


def test_edge_tts_collects_word_boundaries(tmp_path: Path, settings: Settings,
                                           monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeCommunicate:
        def __init__(self, text: str, voice: str, **kw: Any) -> None:
            assert kw["boundary"] == "WordBoundary" and kw["rate"] == "+14%"

        async def stream(self) -> Any:
            yield {"type": "audio", "data": b"mp3"}
            yield {"type": "WordBoundary", "offset": 1_000_000, "duration": 3_000_000,
                   "text": "Hola"}

    monkeypatch.setitem(__import__("sys").modules, "edge_tts",
                        types.SimpleNamespace(Communicate=FakeCommunicate))
    clip = EdgeTTS(settings).synthesize("Hola", tmp_path / "e.mp3", emotion="emocionado")
    assert clip.words == [Word(start=0.1, end=0.4, text="Hola")]


def test_build_tts_prefers_elevenlabs_when_key(settings: Settings) -> None:
    assert tts_mod.build_tts(settings).name == "edge"
    with_key = settings.model_copy(update={"elevenlabs_api_key": "k"})
    assert tts_mod.build_tts(with_key).name == "elevenlabs"
    assert tts_mod.build_tts(with_key, "edge").name == "edge"


# ------------------------------------------------------------------ render con varios cortes


def test_command_concats_several_sources(tmp_path: Path) -> None:
    parts = [VideoPart(tmp_path / "a.mp4", 5, 4, 1920, 1080),
             VideoPart(tmp_path / "b.mp4", 1, 3, 1080, 1920)]
    spec = RenderSpec(source=tmp_path / "a.mp4", output=tmp_path / "o.mp4", start=5, end=9,
                      src_width=1920, src_height=1080, has_audio=True, parts=parts,
                      audio_path=tmp_path / "mix.wav")
    cmd = build_command(spec)
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "[p0][p1]concat=n=2:v=1:a=0[base]" in graph
    assert "[2:a]aresample" in graph  # el audio mezclado es la tercera entrada
    assert cmd.count("-i") == 3 and cmd[cmd.index("-t", cmd.index("-map")) + 1] == "7.000"


# ------------------------------------------------------------------ de punta a punta


def _add_multi(ctx: Any, videos: list[tuple[Path, Credit]],
               options: PipelineOptions | None = None) -> Short:
    refs = []
    for i, (video, credit) in enumerate(videos):
        asset = Asset(id=new_id(), user_id=USER, kind=AssetKind.SOURCE,
                      storage_key=f"sources/{USER}/{i}_{video.name}", mime_type="video/mp4")
        ctx.storage.put_file(video, asset.storage_key, asset.mime_type)
        ctx.repo.create_asset(asset)
        refs.append(SourceRef(asset_id=asset.id, credit=credit))
    return ctx.repo.create_short(Short(id=new_id(), user_id=USER, source_asset_id=refs[0].asset_id,
                                       options=options or PipelineOptions(), sources=refs,
                                       prompt="explica la jugada"))


def test_multi_source_short_with_ai_and_voice(make_ctx, horizontal_video: Path,  # type: ignore[no-untyped-def]
                                              vertical_rotated_video: Path) -> None:
    ctx = make_ctx(horizontal_video.with_name("horizontal.words.json"))
    director = FakeDirector(cuts_per_source=2)
    ctx.director = director
    ctx.tts_factory = lambda provider, voice: SilentTTS()
    ctx.keep_work_dir = True
    short = _add_multi(ctx, [
        (horizontal_video, Credit(creator="@CreadorUno", url="https://youtube.com/@uno",
                                  platform="YouTube")),
        (vertical_rotated_video, Credit(own=True)),
    ])
    job = ctx.repo.create_job(short.id, USER)

    result = run_pipeline(ctx, short.id, job.id)

    assert result.status == ShortStatus.READY, result.error
    sel = result.selection
    assert sel and sel.method == "llm" and len(sel.segments) == 4
    assert {p.source for p in sel.parts()} == {0, 1}
    assert all(p.duration <= 8 * 1.25 + 0.01 for p in sel.parts())  # margen para no partir frases

    # La IA vio fotogramas de los dos videos y recibió el pedido del usuario.
    edit_req = director.edit_requests[0]
    assert {f.source for f in edit_req.frames} == {0, 1}
    assert edit_req.prompt == "explica la jugada"
    script_req = director.script_requests[0]
    assert script_req.frames and max(f.time for f in script_req.frames) <= sel.duration

    assert result.script and len(result.script.lines) == 4
    assert result.narration and result.narration.provider == "silent"
    assert result.narration.words and max(w.end for w in result.narration.words) <= sel.duration

    out = ctx.storage.path_for(ctx.repo.get_asset(result.render_asset_id).storage_key)
    info = ffmpeg.probe(out)
    assert (info.width, info.height) == (1080, 1920) and info.has_audio
    assert abs(info.duration - sel.duration) < 0.4

    # Subtítulos de la narración y rótulo del creador.
    subs = (ctx.settings.work_dir / short.id / f"subs_v{result.version}.ass").read_text("utf-8")
    assert "Clip: @CreadorUno" in subs and "VISTE" in subs

    meta = ctx.repo.get_asset(result.render_asset_id).metadata
    assert "@CreadorUno (YouTube): https://youtube.com/@uno" in meta["description"]
    assert meta["narrated"] is True


def test_narration_on_without_ai_fails_clearly(make_ctx, horizontal_video: Path) -> None:  # type: ignore[no-untyped-def]
    ctx = make_ctx(horizontal_video.with_name("horizontal.words.json"))
    short = add_source(ctx, horizontal_video, PipelineOptions(narration="on"))
    result = run_pipeline(ctx, short.id, ctx.repo.create_job(short.id, USER).id)
    assert result.status == ShortStatus.FAILED
    assert result.error and "ANTHROPIC_API_KEY" in result.error


def test_ai_failure_falls_back_to_heuristic(make_ctx, horizontal_video: Path) -> None:  # type: ignore[no-untyped-def]
    class BrokenDirector(FakeDirector):
        def plan_edit(self, request: Any) -> EditPlan:
            raise PipelineError("respuesta rara", code="ai_incomplete")

        def write_script(self, request: Any) -> ScriptPlan:
            return ScriptPlan(lines=[PlannedLine(start=0.2, end=3, text="Mira esto",
                                                 emotion="neutral")],
                              title="t", description="d", hashtags=[])

    ctx = make_ctx(horizontal_video.with_name("horizontal.words.json"))
    ctx.director = BrokenDirector()
    ctx.tts_factory = lambda provider, voice: SilentTTS()
    short = add_source(ctx, horizontal_video)
    result = run_pipeline(ctx, short.id, ctx.repo.create_job(short.id, USER).id)
    assert result.status == ShortStatus.READY, result.error
    assert result.selection and result.selection.method == "heuristic"
    assert result.narration is not None
