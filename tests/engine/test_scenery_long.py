"""風景の生成物を長く描いた時の絵（#595 PR #674 のレビュー）

動いた量は時間に比例して大きくなる シェーダの単精度のまま使うと、長いクリップの後ろで
筋が帯に崩れる・雲が消える・動きが震える どれも頭の数秒だけを見ていると気付けない
10 時間を上限に見る（60fps で 2160000 フレーム）
"""

from __future__ import annotations

import itertools
import math
from collections.abc import Iterator
from dataclasses import replace

import numpy as np
import pytest

from sashimono.core.model import (
    AnimatedValue,
    Clip,
    GeneratedSource,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects import registry
from sashimono.effects.definition import ClockMoment
from sashimono.effects.scenery import (
    CLOUDS,
    FLARE,
    RAIN,
    SNOW,
    WATER,
    drawing_kind,
)
from sashimono.effects.sources import SourceDefinition
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.render import FrameRenderer
from tests.platform_skips import APPLE_SINE, require_not_apple_software

WIDTH, HEIGHT, FPS = 320, 180, 60
SETTINGS = ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(FPS))
HOUR = 3600 * FPS
TIMES = (60 * FPS, HOUR, 10 * HOUR)


@pytest.fixture(scope="module")
def gl_context() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


def _render(source: GeneratedSource, context: OffscreenGLContext, *frames: int) -> list[np.ndarray]:
    clip = Clip(timeline_start=0, duration=11 * HOUR, source=source)
    project = Project.create(SETTINGS)
    track = Track(TrackKind.VIDEO, "V1", (clip,))
    project = replace(project, timeline=replace(project.timeline, tracks=(track,)))
    renderer = FrameRenderer(project, context=context)
    try:
        return [renderer.render(frame)[..., :3].astype(np.float64) for frame in frames]
    finally:
        renderer.close()


def _clock(
    source: SourceDefinition, frame: int, **values: float
) -> dict[str, list[tuple[float, ...]]]:
    """``frame`` でシェーダへ渡す、巡らせた後の動き"""
    clock = registry.require(drawing_kind(source.kind)).clock
    assert clock is not None
    params = registry.require(drawing_kind(source.kind)).default_params()
    numbers = {n: v.static for n, v in params.items() if isinstance(v, AnimatedValue)} | values
    made = clock(numbers, ClockMoment(frame, frame / FPS, float(WIDTH), float(HEIGHT)))
    return {name: list(rows) for name, rows in made.items()}


def _fold(
    source: SourceDefinition,
    values: dict[str, float],
    number: tuple[str, int, int],
    period: float,
    per_frame: float,
) -> int:
    """番号が端から端へ戻る直前のフレーム

    ``number`` は見る番号の名前・行・列、``per_frame`` は 1 フレームで過ぎる升目の数
    速さから出した所の前後で、番号が本当に戻る所を確かめて返す 戻らない所を返すと、折り返しで
    絵が跳んでいても、何も起きない所を比べて通る
    """
    name, row, column = number
    near = math.ceil(period / abs(per_frame))
    ends = {(period - 1.0, 0.0), (0.0, period - 1.0)}
    for frame in range(max(near - 2, 0), near + 2):
        before, after = (
            _clock(source, at, **values)[name][row][column] % period for at in (frame, frame + 1)
        )
        if (before, after) in ends:
            return frame
    raise AssertionError(f"{near} フレームの前後で番号が戻らない")


def _repeated(picture: np.ndarray) -> int:
    """すぐ隣と同じ値に潰れた行と列の数 何も描かれていない行と列は数えない"""
    count = 0
    for lines in (picture, picture.swapaxes(0, 1)):
        same = (lines[1:] == lines[:-1]).all(axis=(1, 2))
        drawn = lines[1:].std(axis=(1, 2)) > 0.0
        count += int((same & drawn).sum())
    return count


#: 既定の速さと、項目の上限の速さ 上限の雨は、筋が画面より長くならないよう短くする
LOOKS: dict[str, GeneratedSource] = {
    "snow": SNOW.create(),
    "snow_fastest": SNOW.create(speed=200.0, sway_speed=100.0),
    "clouds": CLOUDS.create(),
    "clouds_fastest": CLOUDS.create(speed=500.0, change_speed=100.0, detail=8.0),
    "water": WATER.create(),
    "water_fastest": WATER.create(speed=500.0, ripple_speed=500.0),
}
for _angle in (0.0, 45.0, 90.0, -90.0):
    LOOKS[f"rain_{_angle:.0f}"] = RAIN.create(each_angle=_angle)
    LOOKS[f"rain_{_angle:.0f}_fastest"] = RAIN.create(
        each_angle=_angle, speed=100.0, spread=0.0, streak_length=0.2
    )


@pytest.mark.parametrize("name", LOOKS)
def test_a_long_clip_keeps_its_look(gl_context: OffscreenGLContext, name: str) -> None:
    """動いた量の桁が落ちると、筋や粒が帯に崩れ、雲は 1 時間で丸ごと消える"""
    first, *later = _render(LOOKS[name], gl_context, 0, *TIMES)
    assert first.std() > 1.0
    for frame, picture in zip(TIMES, later, strict=True):
        assert _repeated(picture) <= _repeated(first), frame
        assert first.mean() * 0.5 < picture.mean() < first.mean() * 1.6, frame
        assert first.std() * 0.6 < picture.std() < first.std() * 1.5, frame


def _assert_falls(
    source: GeneratedSource, context: OffscreenGLContext, step: int, frames: tuple[int, ...]
) -> None:
    """1 フレームでちょうど ``step`` 画素だけ下へずれる"""
    for frame in frames:
        before, after = _render(source, context, frame, frame + 1)
        assert before.std() > 1.0
        # 画素の割り切れない所の丸めで 1 段だけ違いうる
        assert np.abs(after[step:] - before[:-step]).max() <= 2.0, frame


def test_snow_falls_evenly_for_hours(gl_context: OffscreenGLContext) -> None:
    """時刻の桁が落ちると、動く幅がフレームごとに変わって震える 乱数の周期と違う所で動きを
    巡らせると、折り返しの 1 フレームで粒が全部入れ替わる"""
    require_not_apple_software(APPLE_SINE)
    speed = 2.0 * FPS / 112.5
    values = {"count": 480.0, "speed": speed, "depth": 0.0, "sway_width": 0.0}
    cell = math.sqrt(WIDTH * HEIGHT / (values["count"] / 12.0))
    turn = _fold(SNOW, values, ("fallen", 0, 1), 4096.0, 2.0 / cell)
    _assert_falls(SNOW.create(**values), gl_context, 2, (0, *TIMES, turn))


@pytest.mark.parametrize("angle", [0.0, 45.0, 90.0, -90.0])
def test_turned_rain_falls_evenly_for_hours(gl_context: OffscreenGLContext, angle: float) -> None:
    """筋を回した雨は升目の横へも動く 横を巡らせないと、長く描いた所で行がまとまって帯になる"""
    require_not_apple_software(APPLE_SINE)
    values = {
        "count": 200.0,
        "speed": 4.0 / 28.0,
        "direction": 0.0,
        "spread": 0.0,
        "depth": 0.0,
        "streak_length": 40.0,
        "each_angle": angle,
        "spread_peak": 0.0,
    }
    width, height, _, rows = _clock(RAIN, 0, **values)["rain_cells"][0]
    folds = []
    for axis, size, period, way in (
        (0, width, 4096.0, -math.sin(math.radians(angle))),
        (1, height, rows, math.cos(math.radians(angle))),
    ):
        if abs(way) < 1e-6:
            continue
        folds.append(_fold(RAIN, values, ("rain_moved", 0, axis), period, 4.0 * way / size))
    assert folds
    shown = {name: value for name, value in values.items() if name != "spread_peak"}
    _assert_falls(RAIN.create(**shown), gl_context, 4, (0, *TIMES, *folds))


@pytest.mark.parametrize(
    ("source", "across", "through"),
    [(CLOUDS, 8.0 * 0.3, 4.0 * 0.3), (WATER, 5.0 * 0.3, 0.2)],
    ids=lambda value: value.kind if isinstance(value, SourceDefinition) else "",
)
def test_the_noise_does_not_jump_where_it_folds(
    gl_context: OffscreenGLContext, source: SourceDefinition, across: float, through: float
) -> None:
    """揺らぎは段ごとに升目が違う 1 段目の周期だけで巡らせると、2 段目からの模様が 1 フレームで
    入れ替わる 時間の向きの番号（512 ごとに別の所を読む）も、境目でつながっていないと跳ぶ

    ``across`` と ``through`` は、既定の速さで 1 段目が 1 秒に過ぎる升目の数
    """
    values = {"direction": 90.0}
    folds = [
        _fold(source, values, ("drift_cell", octave, axis), period, speed * 2.03**octave / FPS)
        for octave in range(4)
        for axis, period, speed in ((0, 4096.0, across), (2, 512.0, through), (2, 4096.0, through))
    ]
    folds = [fold for fold in folds if fold < 10 * HOUR]
    assert len(folds) >= 11
    for fold in folds:
        pictures = _render(source.create(**values), gl_context, *range(fold - 3, fold + 5))
        moves = [np.abs(b - a).mean() for a, b in itertools.pairwise(pictures)]
        usual = max(moves[:3] + moves[4:])
        assert usual > 0.0
        assert moves[3] <= usual * 1.25, fold


def test_snow_sways_the_same_after_hours(gl_context: OffscreenGLContext) -> None:
    """ゆらぎの位相の桁が落ちると、大きく揺れる粒がフレームごとに数十画素ずれて震える"""
    require_not_apple_software(APPLE_SINE)
    # 60 フレームでちょうど 1 往復する速さ
    swaying = SNOW.create(speed=0.0, sway_width=100.0, sway_speed=math.tau / 1.5)
    first, later = _render(swaying, gl_context, 7, 10 * HOUR + 7)
    assert first.std() > 1.0
    assert np.abs(later - first).max() <= 2.0


def test_rays_turn_evenly_for_hours(gl_context: OffscreenGLContext) -> None:
    """光芒の角の桁が落ちると、筋が進んだり止まったりして見える"""
    require_not_apple_software(APPLE_SINE)
    flare = FLARE.create(
        size=100.0,
        ray_count=1.0,
        ray_length=400.0,
        ray_change=10.0,
        ray_strength=1.0,
        streak_count=0.0,
    )
    rows, columns = np.mgrid[0:HEIGHT, 0:WIDTH]
    x, y = columns - WIDTH / 2 + 0.5, HEIGHT / 2 - 0.5 - rows
    ring = np.abs(np.hypot(x, y) - 60.0) < 20.0

    def steps(start: int) -> np.ndarray:
        angles = []
        for picture in _render(flare, gl_context, *range(start, start + 8)):
            shown = picture.sum(axis=2)
            # にじみは中心から同じだけ広がるので、反対側との差を取れば筋だけが残る
            ray = np.where(ring, np.maximum(shown - shown[::-1, ::-1], 0.0), 0.0)
            angles.append(np.arctan2((ray * y).sum(), (ray * x).sum()))
        return np.diff(np.unwrap(angles))

    usual = steps(0).mean()
    assert abs(usual) > 0.01
    # 周の数を 12 ビットずつに分けた、上の桁へ繰り上がる所 この筋の速さは 12 ビットに収まるので、
    # 上の桁の掛け算そのものの誤りはここでは見えない 見るのは、下の桁が 0 へ戻る時に跳ばない事
    per_frame = 10.0 / math.tau / FPS
    fold = _fold(FLARE, {"ray_change": 10.0}, ("ray_clock", 0, 1), 4096.0, per_frame)
    for frame in (*TIMES, fold - 3):
        assert np.abs(steps(frame) / usual - 1.0).max() < 0.05, frame


def test_the_blink_keeps_changing_after_hours(gl_context: OffscreenGLContext) -> None:
    """乱数の元が粗くなると、長いクリップの後ろで点滅が止まる"""
    blinking = FLARE.create(blink=1.0)
    # 4096 フレームは、乱数の列を移る所
    for frame in (*TIMES, 4096 - 15):
        shown = _render(blinking, gl_context, *range(frame, frame + 30))
        assert len({round(picture.mean(), 1) for picture in shown}) >= 10, frame
    # 列を移らずに番号だけ戻すと、4096 フレームごとに同じ点滅を繰り返す
    still = FLARE.create(blink=1.0, ray_change=0.0)
    first, second = (_render(still, gl_context, *range(n, n + 8)) for n in (4096, 8192))
    assert max(np.abs(a - b).mean() for a, b in zip(first, second, strict=True)) > 1.0


def test_ripples_keep_their_phase() -> None:
    """波紋の位相も 1 周の中へ巡らせる 大きいまま渡すと、輪の間隔が崩れて震える"""
    for frame in (0, *(time + 7 for time in TIMES)):
        turned = _clock(WATER, frame, ripple_speed=500.0)["ripple_turned"][0][0]
        assert 0.0 <= turned < math.tau
        # 1 フレームで 2.5 ラジアン進む フレームの整数から直に出した角と比べる
        assert math.cos(turned - 2.5 * frame) == pytest.approx(1.0, abs=1e-6)


@pytest.mark.parametrize("value", [math.inf, -math.inf, 1e308, -1e308])
@pytest.mark.parametrize("source", [SNOW, RAIN, CLOUDS, WATER, FLARE], ids=lambda s: s.kind)
def test_huge_speeds_give_finite_clocks(source: SourceDefinition, value: float) -> None:
    """壊れた作品の大きな数で例外を出すと、プレビューも書き出しも止まる"""
    names = [name for name in source.create().params if "speed" in name or name == "ray_change"]
    assert names
    made = _clock(source, 10 * HOUR, **dict.fromkeys(names, value))
    assert all(math.isfinite(number) for rows in made.values() for row in rows for number in row)
