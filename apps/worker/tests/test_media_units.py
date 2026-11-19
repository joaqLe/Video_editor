"""Pruebas unitarias de audio, selección, subtítulos, encuadre y almacenamiento."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from shorts_worker.errors import PipelineError
from shorts_worker.media.audio import energy_profile, find_peaks
from shorts_worker.media.framing import video_filter, zoom_expression
from shorts_worker.media.render import RenderSpec, build_command
from shorts_worker.media.subtitles import _fmt_time, build_ass, group_words, shift_words
from shorts_worker.models import Analysis, Peak, Scene, Transcript, Word
from shorts_worker.pipeline.select import select_segment
from shorts_worker.storage import LocalStorage

# ------------------------------------------------------------------ audio


def test_energy_and_peaks_find_loud_section() -> None:
    rate = 16_000
    t = np.arange(rate * 30) / rate
    signal = 0.02 * np.sin(2 * np.pi * 220 * t)
    signal[rate * 12: rate * 14] *= 40  # explosión entre 12 y 14 s
    energy = energy_profile(signal.astype(np.float32), rate, hop=0.5)
    assert len(energy) == 60
    peaks = find_peaks(energy, 0.5)
    assert peaks, "debería detectar al menos un pico"
    assert any(11 <= p.time <= 15 for p in peaks)


def test_peaks_on_flat_signal_is_empty() -> None:
    assert find_peaks([-30.0] * 50, 0.5) == []


# ------------------------------------------------------------------ selección


def _analysis(duration: float = 120.0, words: list[Word] | None = None) -> Analysis:
    hop = 0.5
    energy = [-40.0] * int(duration / hop)
    for i in range(int(70 / hop), min(len(energy), int(76 / hop))):  # acción en 70-76 s
        energy[i] = -10.0
    scenes = [Scene(start=float(s), end=float(min(duration, s + 4)))
              for s in range(0, int(duration), 4)]
    return Analysis(duration=duration, transcript=Transcript(words=words or []),
                    scenes=scenes, peaks=[Peak(time=73.0, score=3.0)],
                    energy=energy, energy_hop=hop)


def test_selection_respects_bounds_and_finds_action() -> None:
    sel = select_segment(_analysis(), min_seconds=20, max_seconds=50, target_seconds=30)
    assert 20 - 0.01 <= sel.duration <= 50 + 0.01
    assert sel.start <= 70 and sel.end >= 76, sel


def test_selection_never_cuts_inside_a_word() -> None:
    words = [Word(start=60 + i * 0.5, end=60 + i * 0.5 + 0.4, text=f"w{i}") for i in range(60)]
    sel = select_segment(_analysis(words=words), min_seconds=20, max_seconds=50)
    for w in words:
        assert not (w.start < sel.start < w.end)
        assert not (w.start < sel.end < w.end)


def test_short_video_is_used_whole() -> None:
    sel = select_segment(_analysis(duration=15.0), min_seconds=20, max_seconds=50)
    assert sel.start == 0 and sel.end == 15.0


def test_too_short_video_fails() -> None:
    with pytest.raises(PipelineError):
        select_segment(_analysis(duration=2.0))


# ------------------------------------------------------------------ subtítulos


def test_time_format() -> None:
    assert _fmt_time(0) == "0:00:00.00"
    assert _fmt_time(61.239) == "0:01:01.24"
    assert _fmt_time(3725.5) == "1:02:05.50"


def test_grouping_breaks_on_pause_and_punctuation() -> None:
    words = [Word(start=0, end=0.3, text="hola,"), Word(start=0.35, end=0.6, text="que"),
             Word(start=0.65, end=0.9, text="tal"), Word(start=2.0, end=2.3, text="bien")]
    groups = group_words(words)
    assert [[w.text for w in g.words] for g in groups] == [["hola,"], ["que", "tal"], ["bien"]]


def test_ass_events_are_sequential_and_escaped() -> None:
    words = [Word(start=i * 0.4, end=i * 0.4 + 0.3, text=t)
             for i, t in enumerate(["uno", "{dos}", "tres", "cuatro", "cinco"])]
    ass = build_ass(words, style="clean")
    events = [ln for ln in ass.splitlines() if ln.startswith("Dialogue: 1")]
    assert len(events) == len(words)
    assert "{DOS}" not in ass and "(DOS)" in ass  # llaves del usuario neutralizadas
    assert "PlayResY: 1920" in ass


def test_shift_words_drops_outside_and_clamps() -> None:
    words = [Word(start=5, end=6, text="a"), Word(start=9.8, end=10.4, text="b"),
             Word(start=31, end=32, text="c")]
    out = shift_words(words, offset=10, duration=20)
    assert [w.text for w in out] == ["b"]
    assert out[0].start == 0.0


# ------------------------------------------------------------------ encuadre y comando


def test_filter_for_horizontal_uses_blur_background() -> None:
    vf = video_filter(src_w=1920, src_h=1080, out_w=1080, out_h=1920, fps=30,
                      framing="blur_zoom")
    assert "boxblur" in vf and "overlay" in vf and vf.endswith("[vout]")


def test_filter_for_vertical_source_just_crops() -> None:
    vf = video_filter(src_w=1080, src_h=1920, out_w=1080, out_h=1920, fps=30, framing="blur")
    assert "boxblur" not in vf and "crop=1080:1920" in vf


def test_zoom_expression() -> None:
    assert zoom_expression([], 30) is None
    expr = zoom_expression([5.0, 12.0], 30)
    assert expr is not None and expr.count("between") == 2


def test_command_adds_silent_track_when_muted(tmp_path: Path) -> None:
    spec = RenderSpec(source=tmp_path / "a.mp4", output=tmp_path / "o.mp4", start=1, end=21,
                      src_width=1920, src_height=1080, has_audio=True, mute_game_audio=True)
    cmd = build_command(spec)
    assert "anullsrc=r=48000:cl=stereo" in cmd
    assert cmd[cmd.index("-t") + 1] == "20.000"


# ------------------------------------------------------------------ almacenamiento


def test_local_storage_blocks_path_traversal(tmp_path: Path) -> None:
    st = LocalStorage(tmp_path)
    with pytest.raises(PipelineError):
        st.path_for("sources/../../etc/passwd")
    with pytest.raises(PipelineError):
        st.path_for("otrobucket/x.mp4")
    src = tmp_path / "x.txt"
    src.write_text("hola")
    st.put_file(src, "work/u/x.txt", "text/plain")
    assert st.exists("work/u/x.txt")
    assert st.signed_url("work/u/x.txt") == "/files/work/u/x.txt"
