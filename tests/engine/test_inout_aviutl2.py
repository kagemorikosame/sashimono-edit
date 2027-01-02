"""AviUtl2 と同じ効き方にした登場の効果（#606）

起き上がって登場 と 何処からともなく登場 は、AviUtl2 v2.1.6a に 200x100 の四角を描かせて
測った（``tools/aviutl_motion_probes.py`` の m6gu m6ap m7gu） ここの数はその実測から取った物
何処からともなく登場 は乱数の並びを合わせられないので、フレームを通して数えた量で比べる
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

import numpy as np
import pytest

from sashimono.core.model import (
    Clip,
    Effect,
    GeneratedSource,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects import registry
from sashimono.effects.sources import SHAPE
from sashimono.effects.spec import ParamInput
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.render import FrameRenderer

WIDTH, HEIGHT = 640, 360
#: AviUtl2 で測ったときと同じ 60fps 時間 0.6 秒は 36 フレーム
RATE = 60
DURATION = 60


@pytest.fixture(scope="module")
def gl() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


@pytest.fixture
def draw(gl: OffscreenGLContext) -> Iterator[Callable[[Effect, int], np.ndarray]]:
    """真ん中の 200x100 の白い四角へ効果を掛け、``frame`` の絵を返す

    1 本の試験の中では同じレンダラを使い回す（プレビューと同じ） コマごとに作り直すと、36 コマを
    数える試験がシェーダを 36 回組み直し、macOS の CI で 1 本 5 分かかった（#687）
    """
    renderer = FrameRenderer(
        Project.create(ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(RATE))),
        context=gl,
    )

    def run(effect: Effect, frame: int) -> np.ndarray:
        source: GeneratedSource = SHAPE.create(
            shape="rect", width=200, height=100, color=(1.0, 1.0, 1.0, 1.0)
        )
        project = Project.create(
            ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(RATE))
        )
        track = Track(
            kind=TrackKind.VIDEO,
            clips=(Clip(timeline_start=0, duration=DURATION, source=source, effects=(effect,)),),
        )
        project = project.with_timeline(
            project.timeline.__class__(rate=project.rate, tracks=(track,))
        )
        renderer.set_project(project)
        return renderer.render(frame)

    try:
        yield run
    finally:
        renderer.close()


def _lit(image: np.ndarray) -> np.ndarray:
    lit: np.ndarray = image[:, :, :3].max(axis=2) >= 64
    return lit


def _getup(force: float, *, aviutl2: bool = True) -> Effect:
    params: dict[str, ParamInput] = {
        "effect_time": 0.6,
        "manner": "aviutl" if aviutl2 else "native",
        "force": force,
    }
    return registry.require("inout_getup").create(**params)


class TestGetUp:
    """起き上がって登場 奥へ寝た所から立ち上がる"""

    @pytest.mark.parametrize(
        ("force", "frame", "area"),
        [
            # AviUtl2 の 200x100 の四角の光った画素の数
            (0.0, 12, 14364.0),
            (2.0, 4, 14364.0),
        ],
    )
    def test_the_lit_area_follows_the_measured_tilt(
        self, draw: Callable[[Effect, int], np.ndarray], force: float, frame: int, area: float
    ) -> None:
        # 寝かせる向きや時間の曲線を取り違えると、映る面積が実物から何千画素も外れる
        lit = float(_lit(draw(_getup(force), frame)).sum())
        assert lit == pytest.approx(area, rel=0.1)

    def test_it_lies_away_from_the_camera(self, draw: Callable[[Effect, int], np.ndarray]) -> None:
        # AviUtl2 は上の辺が遠ざかり、下の辺の幅（200）が変わらない 手前へ寝かせると下が広がる
        rows, columns = np.where(_lit(draw(_getup(0.0), 6)))
        widest = max(int((rows == row).sum()) for row in np.unique(rows))
        assert widest <= 202
        assert columns.max() - columns.min() + 1 <= 202

    def test_momentum_overshoots(self, draw: Callable[[Effect, int], np.ndarray]) -> None:
        # 勢い 2 は 7 フレームで立ち上がり、手前へ行き過ぎる（AviUtl2 は 11 フレームで幅 208）
        # 勢いを捨てると、行き過ぎずに立ったまま止まる
        upright = float(_lit(draw(_getup(2.0), 7)).sum())
        _, columns = np.where(_lit(draw(_getup(2.0), 11)))
        assert upright == pytest.approx(20000.0, rel=0.03)
        assert columns.max() - columns.min() + 1 >= 204

    def test_coming_in_wins_over_going_out_at_the_start(
        self, draw: Callable[[Effect, int], np.ndarray]
    ) -> None:
        # 登場と退場が重なる短いクリップで退場の角度が上書きすると、頭から立った絵が出る
        effect = registry.require("inout_getup").create(
            effect_time=1.2, effect_out=True, manner="aviutl", force=0.0
        )
        assert float(_lit(draw(effect, 1)).sum()) < 5000.0

    def test_the_default_keeps_the_old_look(
        self, draw: Callable[[Effect, int], np.ndarray]
    ) -> None:
        # 既定の切は今までの絵のまま 手前へ寝るので、下の辺が 200 より広がる
        _, columns = np.where(_lit(draw(_getup(0.0, aviutl2=False), 6)))
        assert columns.max() - columns.min() + 1 > 205


def _scatter(spread: float, radius: float = 0.0) -> Effect:
    params: dict[str, ParamInput] = {
        "effect_time": 0.6,
        "manner": "aviutl",
        "spread": spread,
        "radius": radius,
    }
    return registry.require("inout_blur").create(**params)


def _count(draw: Callable[[Effect, int], np.ndarray], effect: Effect) -> dict[str, float]:
    """時間のあいだの 36 フレームで数える 出たフレーム・横の帯・ずれの散らばり"""
    shown = 0
    across = 0
    shifts: list[tuple[float, float]] = []
    for frame in range(36):
        rows, columns = np.where(_lit(draw(effect, frame)))
        if len(rows) == 0:
            continue
        shown += 1
        if columns.max() - columns.min() + 1 >= 199:
            across += 1
        shifts.append((columns.mean() - WIDTH / 2 + 0.5, rows.mean() - HEIGHT / 2 + 0.5))
    spread = np.sqrt(np.mean(np.square(shifts), axis=0)) if shifts else np.zeros(2)
    return {"shown": shown, "across": across, "x": float(spread[0]), "y": float(spread[1])}


class TestFromNowhere:
    """何処からともなく登場 フレームごとにばらばらの帯が出る"""

    def test_strips_flicker_where_the_object_is(
        self, draw: Callable[[Effect, int], np.ndarray]
    ) -> None:
        # AviUtl2 は 36 フレームのうち 28〜33 で帯が出て、横と縦がほぼ半々だった
        counted = _count(draw, _scatter(0.0))
        assert 24 <= counted["shown"] <= 35
        assert 0.3 <= counted["across"] / counted["shown"] <= 0.7
        assert counted["x"] < 1.0 and counted["y"] < 1.0

    def test_position_scatters_the_strips(self, draw: Callable[[Effect, int], np.ndarray]) -> None:
        # 位置 1.5 のずれの散らばりは AviUtl2 で横 79・縦 43 画素 0 にするとその場で出る
        counted = _count(draw, _scatter(1.5))
        assert counted["x"] == pytest.approx(79.0, rel=0.35)
        assert counted["y"] == pytest.approx(43.0, rel=0.35)

    def test_the_strips_do_not_follow_the_easing(
        self, draw: Callable[[Effect, int], np.ndarray]
    ) -> None:
        # 標準で選んだ曲線が残っていても、時間のあいだは帯だけが出る 曲線で 0 になると絵が全部出る
        effect = registry.require("inout_blur").create(
            effect_time=0.6, manner="aviutl", spread=0.0, easing="jump", easing_mode="out"
        )
        whole = [float(_lit(draw(effect, frame)).sum()) for frame in range(0, 36, 5)]
        assert all(area < 15000.0 for area in whole)

    def test_after_the_time_the_object_is_whole(
        self, draw: Callable[[Effect, int], np.ndarray]
    ) -> None:
        # 時間を過ぎても帯のままだと、登場した後の字幕や絵が欠けたまま残る
        assert float(_lit(draw(_scatter(1.5), 40)).sum()) == pytest.approx(20000.0, rel=0.01)
