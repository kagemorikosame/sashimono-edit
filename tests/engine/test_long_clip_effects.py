"""長いクリップの後ろでも止まらないエフェクト（#676）

時刻に比例する量を単精度のまま乱数の元や位相に使うと、値の種類が減って、どのフレームも同じ
絵で止まる 既定の設定で、ノイズは 90 秒、グリッチは 15 分、ランダム移動は 90 分で止まっていた
10 時間を上限に見る（60fps で 2160000 フレーム）
"""

from __future__ import annotations

import itertools
import math
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import replace
from fractions import Fraction
from functools import partial

import numpy as np
import pytest
from OpenGL import GL

from sashimono.core.model import (
    GROUP_KIND,
    GROUP_LAYERS,
    AnimatedValue,
    Clip,
    Effect,
    GeneratedSource,
    Keyframe,
    ParamValue,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects import registry
from sashimono.effects.definition import ClockMoment, EffectDefinition
from sashimono.effects.long_clip import EXACT_LIMIT, FAR_RANDOM, SPLIT_AFTER, TICK_LIMIT, whole
from sashimono.effects.spec import SelectSpec, TrackSpec
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.gpu.effects import EffectProcessor
from sashimono.engine.gpu.glutil import VERTEX_SHADER, Framebuffer, Program, ScreenQuad
from sashimono.engine.render import FrameRenderer, RenderQuality
from tests.platform_skips import APPLE_SINE, SLOW, require_not_apple_software

WIDTH, HEIGHT, FPS = 320, 180, 60
SETTINGS = ProjectSettings(width=WIDTH, height=HEIGHT, frame_rate=FrameRate(FPS))
HOUR = 3600 * FPS
#: 10 分・1 時間・10 時間
TIMES = (10 * 60 * FPS, HOUR, 10 * HOUR)
#: 1 か所で続けて描く数
RUN = 12

Values = dict[str, int | float | str | bool]


@pytest.fixture(scope="module")
def gl_context() -> Iterator[OffscreenGLContext]:
    # macOS の CPU の描き手では、描く試験 1 つに 1 分半〜3 分以上かかる（続けて描くコマが多い）
    # 乱数の番号ごとの値を画素で比べる物は、値そのものも合わない llvmpipe（Linux の CI）は通しで見る
    require_not_apple_software(f"{SLOW} {APPLE_SINE}")
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


def _effect(kind: str, values: Values) -> Effect:
    effect = registry.require(kind).create()
    params: dict[str, ParamValue] = dict(effect.params)
    for name, value in values.items():
        moves = isinstance(params[name], AnimatedValue)
        if moves or isinstance(value, float):
            params[name] = AnimatedValue(float(value))
        else:
            params[name] = value
    return replace(effect, params=params)


def _render(
    kind: str,
    values: Values,
    context: OffscreenGLContext,
    frames: Sequence[int],
    *,
    duration: int = 11 * HOUR,
    divisor: int = 1,
    keyed: Mapping[str, AnimatedValue] | None = None,
) -> list[np.ndarray]:
    """斜めのグラデーションの板に掛けた絵 一色の板では、ずれても変わらない所が多い"""
    box: dict[str, ParamValue] = {
        "shape": "rect",
        "color": (1.0, 1.0, 1.0, 1.0),
        "width": AnimatedValue(160.0),
        "height": AnimatedValue(90.0),
    }
    effect = _effect(kind, values)
    effect = replace(effect, params={**effect.params, **(keyed or {})})
    paint = _effect("brush_fill", {"pattern": "linear", "angle": 30.0, "size": 180.0})
    clip = Clip(
        timeline_start=0,
        duration=duration,
        source=GeneratedSource(kind="shape", params=box),
        effects=(paint, effect),
    )
    project = Project.create(SETTINGS)
    track = Track(TrackKind.VIDEO, "V1", (clip,))
    project = replace(project, timeline=replace(project.timeline, tracks=(track,)))
    renderer = FrameRenderer(project, context=context, quality=RenderQuality(divisor))
    try:
        return [renderer.render(frame)[..., :3].astype(np.float64) for frame in frames]
    finally:
        renderer.close()


def _clock(
    kind: str,
    frame: int,
    values: Values,
    *,
    pixel_scale: float = 1.0,
    fps: float = FPS,
) -> dict[str, list[tuple[float, ...]]]:
    """``frame`` でシェーダへ渡す、CPU で出した数"""
    definition = registry.require(kind)
    assert definition.clock is not None
    params = _effect(kind, values).params
    numbers: dict[str, float] = {}
    for spec in definition.parameters:
        if isinstance(spec, TrackSpec):
            numbers[spec.name] = spec.scaled_at(spec.coerce(params[spec.name]), frame, pixel_scale)
        elif isinstance(spec, SelectSpec):
            numbers[spec.name] = float(spec.index_of(spec.coerce(params[spec.name])))
    moment = ClockMoment(frame, frame / fps, float(WIDTH), float(HEIGHT), pixel_scale, fps)
    return {name: list(rows) for name, rows in definition.clock(numbers, moment).items()}


def _number(parts: Sequence[float]) -> int:
    return int(parts[0]) * 65536 + int(parts[1])


def _switch(happened: Callable[[int], bool], until: int = 11 * HOUR) -> int:
    """``happened`` が初めて成り立つフレーム その 1 つ前では成り立たない事も確かめる

    成り立たない所を返すと、式が移る所で絵が跳んでいても、何も起きない所を比べて通る
    """
    low, high = 0, until
    assert not happened(low)
    assert happened(high)
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (low, middle) if happened(middle) else (middle, high)
    assert happened(high)
    assert not happened(high - 1)
    return high


def _is_far(column: Sequence[float]) -> bool:
    """別の乱数で引く番号か（シェーダの ``tick_far`` と同じ）"""
    return _number(column) >= column[2]


def _picked_far(kind: str, values: Values, column: str, frame: int) -> bool:
    """別の乱数で引くか"""
    return _is_far(_clock(kind, frame, values)[column][0])


def _moves(pictures: list[np.ndarray]) -> list[float]:
    return [float(np.abs(b - a).mean()) for a, b in itertools.pairwise(pictures)]


#: 選び直す乱数のエフェクト（設定、番号の名前、選び直すまでのフレーム）
_PICKED: dict[str, tuple[str, Values, str, int]] = {
    "move": ("random_move", {"range_x": 40.0, "range_y": 30.0}, "random_column", 1),
    "interval": (
        "random_move",
        {"range_x": 40.0, "range_y": 30.0, "interval": 0.05},
        "random_column",
        3,
    ),
    "shake": ("random_move", {"range_x": 40.0, "manner": "aviutl"}, "random_column", 1),
    "tremble": (
        "random_move",
        {"range_x": 40.0, "range_y": 30.0, "manner": "aviutl_tremble", "period": 0.0},
        "random_column",
        1,
    ),
    "zoom": ("random_zoom", {"zoom": 200.0}, "random_column", 1),
    "rotate": ("random_rotate", {"angle_z": 60.0}, "random_column", 1),
    "grain": ("noise", {"strength": 60.0}, "grain_column", 1),
    "colours": ("noise", {"strength": 60.0, "monochrome": False}, "grain_column", 1),
    "glitch": ("stripe_glitch", {"rate": 60.0}, "glitch_column", 1),
}


@pytest.mark.parametrize("name", _PICKED)
def test_random_effects_keep_changing(gl_context: OffscreenGLContext, name: str) -> None:
    """乱数の元が大きくなると値の種類が減り、長いクリップの後ろで揺れや粒が止まる

    前からの式から別の乱数へ移る所でも、止まったり、同じ並びを繰り返したりしない
    """
    kind, values, column, every = _PICKED[name]
    switch = _switch(partial(_picked_far, kind, values, column))

    def run(start: int) -> list[np.ndarray]:
        return _render(kind, values, gl_context, [start + every * n for n in range(RUN)])

    head = run(0)
    usual = np.mean(_moves(head))
    assert usual > 0.0
    runs = [run(start) for start in (switch - every * RUN // 2, *TIMES)]
    for pictures in runs:
        # 前からの式の側は、単精度の丸めで 1 枚だけ前と同じ番号になる事がある
        assert len({picture.tobytes() for picture in pictures}) >= RUN - 1
        # 選び直す量は毎回違うので、12 枚の平均でも 2 倍ほどは散らばる
        assert usual / 2.5 < np.mean(_moves(pictures)) < usual * 2.5
    for first, second in itertools.combinations([head, *runs], 2):
        assert not any(np.array_equal(a, b) for a, b in zip(first, second, strict=True))


def test_the_picked_values_spread_evenly_after_hours(gl_context: OffscreenGLContext) -> None:
    """値の種類が残っていても、片側へ寄ると絵がずれたまま揺れる 位置の平均と散らばりを頭と比べる"""
    values: Values = {"range_x": 60.0, "range_y": 0.0}
    columns = np.arange(WIDTH)

    def places(start: int) -> np.ndarray:
        found = []
        for picture in _render("random_move", values, gl_context, range(start, start + 60)):
            shown = (picture.sum(axis=2) > 0.0).sum(axis=0)
            found.append((shown * columns).sum() / shown.sum())
        return np.array(found)

    for start in (0, 10 * HOUR):
        found = places(start)
        assert abs(found.mean() - WIDTH / 2) < 15.0, start
        assert 25.0 < found.std() < 45.0, start
        assert len(np.unique(found.round(1))) > 50, start


def test_the_smooth_tremble_joins_where_the_random_changes(gl_context: OffscreenGLContext) -> None:
    """間隔ごとに選んだ点を結ぶ動きは、別の乱数へ移る所でもつながる

    両端の点を時刻で一斉に移すと、間隔の途中で絵が跳ぶ
    """
    period = 20
    values: Values = {"range_x": 40.0, "manner": "aviutl_tremble", "period": float(period)}
    # 先の点だけが先に移り、1 つ後の間隔で両方が移る
    both = _switch(partial(_picked_far, "random_move", values, "random_column"))
    ahead = both - period
    assert both == TICK_LIMIT * period
    # 1 フレームのずれは、幅 80 を 20 フレームで行く余弦の一番速い所で 6.3 画素
    columns = np.arange(WIDTH)
    for start in (ahead, both, 10 * HOUR):
        shown = [
            (picture.sum(axis=2) > 0.0).sum(axis=0)
            for picture in _render(
                "random_move", values, gl_context, range(start - period, start + period)
            )
        ]
        places = np.array([(line * columns).sum() / line.sum() for line in shown])
        assert np.abs(np.diff(places)).max() < 7.5, start
        assert np.ptp(places) > 1.0, start


@pytest.fixture
def nudge(monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str, int], None]]:
    """シェーダの、番号を出す割り算の答えを ``ulp`` だけずらす

    GLSL は割り算の丸めを決めていない 手元の GPU がたまたま正しく丸めると、別の GPU で番号が
    1 つ違って跳ぶ不具合を見逃す（PR #677 の CodeRabbit）
    """
    kept: dict[str, EffectDefinition] = {}

    def apply(kind: str, ulp: int) -> None:
        definition = kept.setdefault(kind, registry.require(kind))
        shader = definition.fragment_shader
        assert shader is not None
        changed = shader
        for quotient in (
            "u_time / interval",
            "u_frame / period",
            "u_frame / n",
            "u_time * max(rate, 0.0)",
            "now * per_second",
        ):
            changed = changed.replace(quotient, f"nudged({quotient})")
        assert changed != shader
        nudged = (
            "float nudged(float x) {\n"
            f"    return x > 0.0 ? intBitsToFloat(floatBitsToInt(x) + ({ulp})) : x;\n}}\n"
        )
        changed = nudged + changed
        registry.register(replace(definition, fragment_shader=changed), replace=True)

    yield apply
    for definition in kept.values():
        registry.register(definition, replace=True)


def _places(pictures: list[np.ndarray]) -> np.ndarray:
    """絵の横の真ん中"""
    columns = np.arange(WIDTH)
    shown = [(picture.sum(axis=2) > 0.0).sum(axis=0) for picture in pictures]
    return np.array([(line * columns).sum() / line.sum() for line in shown])


@pytest.mark.parametrize(
    ("keys", "frames"),
    [
        # 周期 20 から 21 へ動かすと、171640 フレームで割り算の答えが 8192 のすぐ手前に来る
        (((0, 20.0), (180266, 21.0)), range(171625, 171655)),
        (((0, 20.0),), range(20 * TICK_LIMIT - 45, 20 * TICK_LIMIT + 45)),
        (((0, 7.3),), range(round(7.3 * TICK_LIMIT) - 30, round(7.3 * TICK_LIMIT) + 30)),
    ],
)
def test_the_tremble_joins_however_the_gpu_rounds(
    gl_context: OffscreenGLContext,
    nudge: Callable[[str, int], None],
    keys: tuple[tuple[int, float], ...],
    frames: range,
) -> None:
    """番号と、どちらの乱数で引くかと、番号の間のどこかを別々に決めると、割り算の丸めで番号が
    1 つ違った 1 枚だけ、別の乱数の値へ跳ぶ
    """
    period = AnimatedValue(keys[0][1], tuple(Keyframe(*key) for key in keys))
    values: Values = {"range_x": 40.0, "manner": "aviutl_tremble"}
    runs = []
    for ulp in (-1, 0, 1):
        nudge("random_move", ulp)
        runs.append(
            _places(_render("random_move", values, gl_context, frames, keyed={"period": period}))
        )
    # 1 フレームのずれは、幅 80 を余弦の一番速い所で行く長さまで（画素への丸めが 1 画素）
    fastest = 80.0 * math.pi / 2.0 / min(value for _, value in keys) + 1.0
    for places in runs:
        assert np.abs(np.diff(places)).max() <= fastest
        assert np.abs(places - runs[1]).max() <= 1.0
        assert np.ptp(places) > 5.0


@pytest.mark.parametrize("ulp", [-1, 0, 1])
@pytest.mark.parametrize(
    ("kind", "values", "name", "limit"),
    [
        ("random_move", {"range_x": 40.0, "range_y": 30.0}, "interval", TICK_LIMIT),
        ("random_zoom", {"zoom": 200.0}, "interval", TICK_LIMIT),
        ("random_rotate", {"angle_z": 60.0}, "interval", TICK_LIMIT),
        ("stripe_glitch", {}, "rate", 1024),
    ],
)
def test_the_picked_random_belongs_to_the_number_however_the_gpu_rounds(
    gl_context: OffscreenGLContext,
    nudge: Callable[[str, int], None],
    ulp: int,
    kind: str,
    values: Values,
    name: str,
    limit: int,
) -> None:
    """割り算の丸めで番号が 1 つ違っても、描くのはその番号の絵 番号と違う側の乱数で引くと、
    どの番号の物でもない絵が 1 枚だけ混ざる
    """

    def drawn(around: float, frames: range) -> list[np.ndarray]:
        # 真ん中のフレームで、答えがちょうど ``around`` になる間隔（回数）
        middle = 3 * limit / FPS
        given = middle / around if name == "interval" else around / middle
        return _render(kind, {**values, name: given}, gl_context, frames)

    numbers = drawn(float(limit), range(3 * limit - 8, 3 * limit + 9, 3))
    for off in (0.0, 0.4 / limit, 0.2 * limit / 2.0**23, -0.2 * limit / 2.0**23):
        nudge(kind, ulp)
        frames = range(3 * limit - 4, 3 * limit + 5)
        for frame, picture in zip(frames, drawn(limit - off, frames), strict=True):
            nearest = min(float(np.abs(picture - known).mean()) for known in numbers)
            assert nearest < 0.02, (off, frame)


@pytest.mark.parametrize("ulp", [-1, 1])
@pytest.mark.parametrize(
    ("kind", "values", "around"),
    [
        (
            "random_move",
            {"range_x": 40.0, "manner": "aviutl", "period": 3.0},
            (300, 3 * TICK_LIMIT),
        ),
        (
            "particles",
            {"rate": 60.0, "size": 10.0, "speed": 60.0, "spread": 360.0},
            (300, round(SPLIT_AFTER) * FPS, 65536),
        ),
    ],
)
def test_the_rounding_of_the_gpu_does_not_show(
    gl_context: OffscreenGLContext,
    nudge: Callable[[str, int], None],
    ulp: int,
    kind: str,
    values: Values,
    around: tuple[int, ...],
) -> None:
    """番号と一緒に使う向き・年齢・位相を別の側から取ると、丸めの違う GPU でだけ絵が変わる"""
    for middle in around:
        frames = range(middle - 8, middle + 8)
        nudge(kind, 0)
        plain = _render(kind, values, gl_context, frames)
        nudge(kind, ulp)
        moved = _render(kind, values, gl_context, frames)
        usual = np.mean(_moves(plain))
        for frame, a, b in zip(frames, plain, moved, strict=True):
            # ちょうど生まれる時の粒が 1 つ、次のフレームへ回るぶん（0.052 倍）は組の食い違いでは
            # ない 番号と年齢を別の側から取ると、全部の粒が 1 フレームぶん（1 倍ほど）動く
            assert np.abs(a - b).mean() < usual * 0.1, frame


#: 周期のある動き（設定、同じ絵に戻るフレームの数）
_REPEATED: dict[str, tuple[str, Values, int]] = {
    "move": ("repeat_move", {"move_x": 60.0, "interval": 0.7}, 42),
    "rotate": ("repeat_rotate", {"angle_z": 60.0, "interval": 0.7}, 42),
    "zoom": ("repeat_zoom", {"zoom": 160.0, "interval": 0.7}, 42),
    "opacity": ("repeat_opacity", {"opacity": 0.0, "interval": 0.7}, 42),
    "blink": (
        "repeat_opacity",
        {"manner": "aviutl", "rate": 7.0, "rise": 30.0, "fall": 30.0},
        60,
    ),
    "wave": ("wave", {"period": 0.7}, 42),
    "ripple": ("ripple", {"period": 0.7, "amplitude": 8.0}, 42),
    "jump": (
        "jump",
        {"height": 40.0, "stretch": 20.0, "distortion": 20.0, "period": 0.4, "interval": 0.3},
        42,
    ),
    "shake": ("random_move", {"range_x": 40.0, "manner": "aviutl", "random_strength": False}, 14),
}


@pytest.mark.parametrize("name", _REPEATED)
def test_periodic_effects_keep_their_phase(gl_context: OffscreenGLContext, name: str) -> None:
    """位相の桁が落ちると、何フレームも同じ所に留まってから飛ぶ

    周期のちょうど何倍か後の絵は、頭の絵と同じになる
    """
    kind, values, period = _REPEATED[name]
    if name == "shake":
        values = {**values, "period": 7.0}
    # 頭の 1 周だけは点滅の周期の数え方が違うので、2 周目から比べる
    frames = [period + n for n in range(1, period, 4)]
    first = _render(kind, values, gl_context, frames)
    assert len({picture.tobytes() for picture in first}) >= 4
    for time in TIMES:
        later = time // period * period
        after = _render(kind, values, gl_context, [later + frame for frame in frames])
        for frame, a, b in zip(frames, first, after, strict=True):
            assert np.abs(a - b).max() <= 2.0, (time, frame)


#: 退場 どれも終わりの 1 秒で動く
_LEAVING: dict[str, tuple[str, Values]] = {
    kind: (kind, {})
    for kind in (
        "inout_move",
        "inout_zoom",
        "inout_getup",
        "inout_fade",
        "inout_rotate",
        "inout_skew",
        "inout_offset",
        "inout_blur",
        "inout_wipe",
        "inout_fall",
        "inout_blink",
    )
}
_LEAVING["getup_aviutl"] = ("inout_getup", {"manner": "aviutl", "force": 2.0})


@pytest.mark.parametrize("name", _LEAVING)
def test_leaving_is_the_same_in_a_long_clip(gl_context: OffscreenGLContext, name: str) -> None:
    """終わりまでの残りを単精度で引くと 1/256 秒刻みになり、10 時間の終わりで動きが揺れる"""
    kind, values = _LEAVING[name]
    values = {**values, "effect_in": False, "effect_out": True, "effect_time": 1.0}
    ends = range(1, 61, 5)
    pictures = [
        _render(kind, values, gl_context, [duration - n for n in ends], duration=duration)
        for duration in (10 * FPS, 10 * HOUR + 7)
    ]
    assert len({picture.tobytes() for picture in pictures[0]}) >= 2
    for left, short, long in zip(ends, *pictures, strict=True):
        assert np.abs(short - long).max() <= 1.0, left


def test_the_scattered_exit_still_draws_after_hours(gl_context: OffscreenGLContext) -> None:
    """乱数が 1 種類に潰れると、AviUtl2 と同じ何処からともなく登場の退場は、絵が 1 枚も出ない"""
    values: Values = {
        "manner": "aviutl",
        "effect_in": False,
        "effect_out": True,
        "effect_time": 1.0,
        "spread": 0.5,
    }
    duration = 10 * HOUR
    assert _picked_far("inout_blur", values, "random_column", duration - 40)
    shown = _render(
        "inout_blur", values, gl_context, range(duration - 40, duration), duration=duration
    )
    drawn = [picture for picture in shown if picture.sum() > 0.0]
    assert 25 <= len(drawn) < 40
    assert len({picture.tobytes() for picture in drawn}) == len(drawn)


#: 奥行きの層の間をつながず、層が替わると模様が丸ごと入れ替わる種類 奥行きは止めて見る
_STEPPED = {"warp_voronoi", "warp_cellular", "paint_voronoi", "paint_cellular", "paint_block"}

#: 流れるノイズ（掛けるエフェクト、設定） 速いとふつうの動きに紛れて跳びが見えないので、
#: 1 段目が 1 フレームに 0.03 升ほどの速さにする
_FLOWING: dict[str, tuple[str, Values]] = {
    **{
        f"warp_{noise}": (
            "noise_displacement",
            {"noise": noise, "speed_x": 100.0, "speed_z": 30.0, "octaves": 3},
        )
        for noise in ("block", "perlin", "voronoi", "cellular")
    },
    **{
        f"paint_{noise}": (
            "brush_fill",
            {
                "pattern": "noise",
                "noise_kind": noise,
                "speed_x": 100.0,
                "speed_z": 0.6,
                "noise_octaves": 3,
            },
        )
        for noise in ("perlin", "fractal", "voronoi", "cellular", "block")
    },
}


@pytest.mark.parametrize("name", ["warp_perlin", "warp_block", "paint_perlin", "paint_block"])
def test_noise_flowing_backwards_goes_on_without_a_jump(
    gl_context: OffscreenGLContext, name: str
) -> None:
    """負の速さでは番号も負になる 切り捨ての向きや 32 ビットの符号を誤ると、升目の境で跳ぶ"""
    kind, plain = _FLOWING[name]
    values: Values = {**plain, "speed_x": -100.0, "speed_y": -70.0, "speed_z": 0.0}

    def beyond(frame: int) -> bool:
        clocks = _clock(kind, frame, values)
        return _number(clocks["cell_base"][0][:2]) <= -clocks["cell_part"][0][2]

    usual = max(_moves(_render(kind, values, gl_context, range(RUN * 2))))
    for start in (SPLIT_AFTER * FPS, _switch(beyond), 10 * HOUR):
        first = int(start) - RUN // 2
        pictures = _render(kind, values, gl_context, range(first, first + RUN))
        assert len({picture.tobytes() for picture in pictures}) == RUN, start
        assert max(_moves(pictures)) < usual * 1.8, start


@pytest.mark.parametrize("name", _FLOWING)
def test_flowing_noise_goes_on_without_a_jump(gl_context: OffscreenGLContext, name: str) -> None:
    """流れるノイズは、升目の番号が大きくなって別の乱数へ移る所でもつながり、後ろでも流れる

    乱数を時刻で一斉に移すと、その 1 フレームで模様が入れ替わる 升目ごとに移れば、見えている
    模様は変わらない
    """
    kind, values = _FLOWING[name]
    if name in _STEPPED:
        values = {**values, "speed_z": 0.0}

    def cell(frame: int, octave: int) -> tuple[int, float]:
        clocks = _clock(kind, frame, values)
        return _number(clocks["cell_base"][octave][:2]), clocks["cell_part"][octave][2]

    def layer(frame: int) -> bool:
        base = _clock(kind, frame, values)["layer_base"][0]
        return _number(base[:2]) >= base[3]

    def beyond(octave: int, frame: int) -> bool:
        number, limit = cell(frame, octave)
        return number >= limit

    switches = [
        _switch(lambda frame: _clock(kind, frame, values)["cells_split"][0][0] > 0.5),
        *(() if name in _STEPPED else (_switch(layer),)),
        *(_switch(partial(beyond, octave)) for octave in range(3)),
    ]
    assert switches[0] == SPLIT_AFTER * FPS
    head = _render(kind, values, gl_context, range(RUN * 2))
    usual = max(_moves(head))
    seen = [head]
    for start in (*(switch - RUN // 2 for switch in switches), *TIMES):
        pictures = _render(kind, values, gl_context, range(start, start + RUN))
        moves = _moves(pictures)
        assert len({picture.tobytes() for picture in pictures}) == RUN, start
        # 見えている升目の数と値で、1 枚ごとの動きは散らばる
        assert max(moves) < usual * 1.8, start
        assert np.mean(moves) > np.mean(_moves(head)) / 2.0, start
        seen.append(pictures)
    for first, second in itertools.combinations(seen, 2):
        assert not np.array_equal(first[0], second[0])


def test_still_noise_never_leaves_the_first_formula() -> None:
    """流れない模様は、升目がどれだけ細かくても前からの式のまま 移ると、作った作品の絵が変わる"""
    for kind in ("noise_displacement", "brush_fill"):
        clocks = _clock(kind, 10 * HOUR, {})
        assert clocks["cells_split"][0][0] == 0.0
        assert clocks["layer_base"][0][3] > 2.0**31
        assert all(part[2] > 2.0**31 for part in clocks["cell_part"])


def test_grains_of_the_fine_noise_keep_changing(gl_context: OffscreenGLContext) -> None:
    """画素ごとにばらばらなノイズは、升目が細かい分だけ早く番号が大きくなり、筋に潰れる"""
    cases: tuple[tuple[str, Values], ...] = (
        ("noise_displacement", {"noise": "random", "speed_x": 100.0, "speed_z": 100.0}),
        ("brush_fill", {"pattern": "noise", "noise_kind": "random", "speed_x": 100.0}),
    )
    for kind, plain in cases:
        usual = np.mean(_moves(_render(kind, plain, gl_context, range(RUN))))
        for start in TIMES:
            pictures = _render(kind, plain, gl_context, range(start, start + RUN))
            assert np.mean(_moves(pictures)) > usual * 0.7, (kind, start)
            inside = pictures[0][50:130, 90:230]
            for lines in (inside, inside.swapaxes(0, 1)):
                assert not (lines[1:] == lines[:-1]).all(axis=(1, 2)).any(), (kind, start)


def test_particles_fly_evenly_for_hours(gl_context: OffscreenGLContext) -> None:
    """粒の番号と秒の桁が落ちると、同じ向きにしか飛ばなくなり、動きも震える"""
    values: Values = {
        "rate": 200.0,
        "lifetime": 0.5,
        "size": 6.0,
        "speed": 160.0,
        "spread": 360.0,
        "turbulence": 4.0,
    }
    split = _switch(lambda frame: _clock("particles", frame, values)["newest_particle"][0][3] > 0.5)
    assert split == SPLIT_AFTER * FPS

    def newest(frame: int) -> int:
        return _number(_clock("particles", frame, values)["newest_particle"][0][:2])

    # 前からの式で引く最後の粒と、別の乱数で引く最初の粒の間
    other = _switch(lambda frame: newest(frame) >= 65536)
    head = _render("particles", values, gl_context, range(60, 60 + RUN))
    usual, light = np.mean(_moves(head)), np.mean(head)
    for start in (split - RUN // 2, other - RUN // 2, other + 30, *TIMES):
        pictures = _render("particles", values, gl_context, range(start, start + RUN))
        moves = _moves(pictures)
        assert max(moves) < usual * 1.4, start
        assert min(moves) > usual * 0.6, start
        assert light * 0.8 < np.mean(pictures) < light * 1.25, start
        # 向きが揃うと、片側の 4 分の 1 が空く
        lit = np.mean(pictures, axis=0).sum(axis=2)
        middle_y, middle_x = HEIGHT // 2, WIDTH // 2
        quarters = [
            lit[rows, columns].sum()
            for rows in (slice(None, middle_y), slice(middle_y, None))
            for columns in (slice(None, middle_x), slice(middle_x, None))
        ]
        assert min(quarters) > sum(quarters) * 0.12, start


@pytest.mark.parametrize("grouped", [False, True])
@pytest.mark.parametrize("kind", ["noise_displacement", "brush_fill"])
def test_a_speed_passing_zero_keeps_the_cells(
    gl_context: OffscreenGLContext,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    grouped: bool,
) -> None:
    """どこから別の乱数で引くかが今の速さや大きさで変わると、速さが 0 を通る 1 枚だけ模様が
    入れ替わる グループ制御に積んだ物は、そのフレームの値に止めた写しで届いていた
    """
    scale = "scale_x" if kind == "noise_displacement" else "noise_scale_x"
    effect = _effect(kind, {"pattern": "noise"} if kind == "brush_fill" else {})
    keys = {
        "speed_x": AnimatedValue(0.0, (Keyframe(0, -60.0), Keyframe(120, 60.0))),
        "speed_z": AnimatedValue(0.0, (Keyframe(0, -60.0), Keyframe(120, 60.0))),
        scale: AnimatedValue(0.0, (Keyframe(0, 100.0), Keyframe(120, 300.0))),
    }
    effect = replace(effect, params={**effect.params, **keys})
    seen = _spied(gl_context, monkeypatch, effect, range(40, 80), grouped=grouped)
    assert len(seen) == 40
    limits = {
        (tuple(part[2] for part in made["cell_part"]), made["layer_base"][0][3]) for _, made in seen
    }
    assert len(limits) == 1
    assert max(next(iter(limits))[0]) < 2.0**31


def _spied(
    context: OffscreenGLContext,
    monkeypatch: pytest.MonkeyPatch,
    effect: Effect,
    frames: Sequence[int],
    *,
    grouped: bool = False,
    start: int = 0,
    speed: int = 1,
) -> list[tuple[int, dict[str, list[tuple[float, ...]]]]]:
    """描いた時に ``effect`` へ渡った、クリップの中のフレームと CPU で出した数"""
    seen: list[tuple[int, dict[str, list[tuple[float, ...]]]]] = []
    plain = EffectProcessor._clocks

    def noted(self: EffectProcessor, definition, applied, frame, fps):  # type: ignore[no-untyped-def]
        made = plain(self, definition, applied, frame, fps)
        if definition.kind == effect.kind:
            seen.append((frame, {name: list(rows) for name, rows in made.items()}))
        return made

    monkeypatch.setattr(EffectProcessor, "_clocks", noted)
    box: dict[str, ParamValue] = {"shape": "rect", "width": AnimatedValue(90.0)}
    clip = Clip(
        timeline_start=start,
        duration=11 * HOUR,
        source=GeneratedSource(kind="shape", params=box),
        source_in=Fraction(5),
        speed=Fraction(speed),
        effects=() if grouped else (effect,),
    )
    tracks = [Track(TrackKind.VIDEO, "V2", (clip,))]
    if grouped:
        group = Clip(
            timeline_start=start,
            duration=11 * HOUR,
            source=GeneratedSource(kind=GROUP_KIND, params={GROUP_LAYERS: 1}),
            effects=(effect,),
        )
        # グループ制御は、自分より手前のトラックを受け持つ
        tracks.insert(0, Track(TrackKind.VIDEO, "V1", (group,)))
    project = Project.create(SETTINGS)
    project = replace(project, timeline=replace(project.timeline, tracks=tuple(tracks)))
    renderer = FrameRenderer(project, context=context)
    try:
        for frame in frames:
            renderer.render(frame + start)
    finally:
        renderer.close()
    return seen


@pytest.mark.parametrize(
    ("start", "speed", "grouped"), [(0, 1, False), (1000, 1, False), (0, 2, False), (77, 2, True)]
)
def test_the_numbers_go_one_by_one_wherever_the_clip_is(
    gl_context: OffscreenGLContext,
    monkeypatch: pytest.MonkeyPatch,
    start: int,
    speed: int,
    grouped: bool,
) -> None:
    """頭を切ったクリップ・速さを変えたクリップ・グループの中でも、番号は 1 つずつ進む

    飛んだり戻ったりすると、移る所の前後で同じ乱数をもう 1 度使う
    """
    effect = _effect("random_move", {"range_x": 10.0})
    frames = range(TICK_LIMIT - 5, TICK_LIMIT + 5)
    seen = _spied(
        gl_context, monkeypatch, effect, frames, grouped=grouped, start=start, speed=speed
    )
    columns = [made["random_column"][0] for _, made in seen]
    assert [_number(column) for column in columns] == list(frames)
    assert [_is_far(column) for column in columns] == [False] * 5 + [True] * 5


@pytest.mark.parametrize("fps", [24000 / 1001, 30000 / 1001, 60.0])
def test_the_numbers_do_not_skip_at_a_fractional_rate(fps: float) -> None:
    """23.976 のような端数の速さでも、区切りちょうどのフレームで番号が落ちたり飛んだりしない"""
    for every in (1, 2, 3):
        values: Values = {"interval": every / fps}
        for around in (0, TICK_LIMIT * every, round(10 * 3600 * fps)):
            first = max(around - 50, 0) // every * every
            found = [
                _clock("random_move", frame, values, fps=fps)["random_column"][0]
                for frame in range(first, first + 100)
            ]
            assert [_number(column) for column in found] == [
                (first + n) // every for n in range(100)
            ]
            assert [_is_far(column) for column in found] == sorted(map(_is_far, found))


def test_a_stopped_or_backward_rate_stays_at_the_first_number() -> None:
    """0 と負の回数で 0 割りや負の番号になると、1 枚も描けない"""
    for rate in (0.0, -5.0):
        for frame in (0, 10 * HOUR):
            assert _clock("stripe_glitch", frame, {"rate": rate})["glitch_column"][0][:2] == (
                0.0,
                0.0,
            )
            assert (
                _clock("particles", frame, {"rate": rate})["newest_particle"][0][:3] == (0.0,) * 3
            )
            assert _clock("random_move", frame, {"interval": rate})["random_column"][0][:2] == (
                whole(frame)
            )


def test_numbers_too_large_for_the_shader_are_split_from_the_head() -> None:
    """GLSL は 32 ビットに収まらない小数を整数へ直した値を決めておらず、GPU ごとに違う絵になる"""
    huge: Values = {"noise_scale_x": 1.0, "noise_x": 1e8, "noise_kind": "fractal"}
    assert _clock("brush_fill", 0, huge)["cells_split"][0][0] == 1.0
    assert _clock("brush_fill", 0, {"noise_z": 1e10})["cells_split"][0][0] == 1.0
    assert _clock("brush_fill", 0, {"noise_x": 1e5})["cells_split"][0][0] == 0.0
    particle = _clock("particles", 600, {"rate": 1e9})["newest_particle"][0]
    assert particle[3] == 1.0
    assert _number(particle[:2]) >= EXACT_LIMIT


def test_the_integer_random_is_the_same_on_every_gpu(gl_context: OffscreenGLContext) -> None:
    """整数の溢れ・符号・小数からの丸めが GPU ごとに違うと、書き出す機械で別の絵になる

    同じ計算を Python の整数で書いた物と、1 ビットも違わない事を見る
    """
    numbers = [0, 1, 65535, 65536, TICK_LIMIT, 10 * HOUR, 2**31 - 1, -1, -65537, -(2**31)]
    salts = [0.0, 1.0, 23.0, 57.0 + 0.3, 0.7, 39996.0 + 2.0]
    mask = 0xFFFFFFFF

    def mix(v: int) -> int:
        v = (v ^ (v >> 16)) * 0x85EBCA6B & mask
        v = (v ^ (v >> 13)) * 0xC2B2AE35 & mask
        return v ^ (v >> 16)

    def one(number: int, salt: float) -> int:
        which = mix(math.floor(salt * 10.0 + 0.5) + 0x5BD1)
        return mix(((number & mask) * 0x9E3779B9 + which) & mask) >> 8

    def three(x: int, y: int, z: int, salt: float) -> int:
        mixed = mix((x + 0x9E3779B9) & mask)
        mixed = mix(mixed ^ (((y & mask) * 0x85EBCA6B + 0x3C6EF372) & mask))
        return one(mixed ^ ((z & mask) * 0xC2B2AE35 & mask), salt)

    gl_context.make_current()
    program = Program(
        VERTEX_SHADER,
        "in vec2 v_uv;\nout vec4 frag_color;\n"
        "uniform vec4 parts;\nuniform float salt;\nuniform float extra;\nuniform bool three;\n"
        + FAR_RANDOM
        + """
void main() {
    int a = whole_number(parts.xy);
    int b = whole_number(parts.zw);
    float value = three ? far_hash(ivec3(a, b, a - b), salt + extra) : far_hash(a, salt + extra);
    uint bits = uint(value * 16777216.0);
    uvec3 parts8 = uvec3(bits >> 16, (bits >> 8) & 255u, bits & 255u);
    frag_color = vec4(vec3(parts8) / 255.0, 1.0);
}
""",
    )
    target = Framebuffer(1, 1, internal_format=GL.GL_RGBA8)
    quad = ScreenQuad()
    try:
        for number, other in zip(numbers, numbers[::-1], strict=True):
            for salt, cubed in itertools.product(salts, (False, True)):
                target.bind(clear=(0.0, 0.0, 0.0, 0.0))
                GL.glDisable(GL.GL_BLEND)
                program.use()
                program.set_vec4("u_rect", (-1.0, -1.0, 1.0, 1.0))
                program.set_vec4("parts", (*whole(number), *whole(other)))
                program.set_float("salt", salt - 0.3)
                program.set_float("extra", 0.3)
                program.set_bool("three", cubed)
                program.set_mat3("u_transform", (1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0))
                quad.draw()
                raw = bytes(GL.glReadPixels(0, 0, 1, 1, GL.GL_RGBA, GL.GL_UNSIGNED_BYTE))
                expected = (
                    three(number, other, number - other, salt) if cubed else one(number, salt)
                )
                assert int.from_bytes(raw[:3], "big") == expected, (number, salt, cubed)
    finally:
        quad.release()
        target.release()
        program.release()


@pytest.mark.parametrize(
    ("kind", "values"),
    [
        ("random_move", {"range_x": 40.0, "range_y": 30.0}),
        ("stripe_glitch", {"rate": 60.0, "max_width": 40.0}),
        ("noise", {"strength": 60.0}),
        ("noise_displacement", {"speed_x": 100.0, "speed_z": 30.0}),
        ("brush_fill", {"pattern": "noise", "speed_x": 100.0, "speed_z": 0.6}),
        ("particles", {"rate": 100.0, "size": 20.0, "speed": 100.0, "spread": 360.0}),
    ],
)
def test_the_half_quality_shows_the_same_picture_after_hours(
    gl_context: OffscreenGLContext, kind: str, values: Values
) -> None:
    """1/2 画質のプレビューだけ別の乱数を選ぶと、見て決めた絵と書き出しが違う

    縮めた書き出しとの差は縁の補い方の分だけある 長い時間の後ろでも、頭の差と同じほどに収まる
    別のフレームの絵との差よりは小さい
    """

    def gap(start: int) -> tuple[float, float]:
        frames = range(start, start + 4)
        full = [
            picture.reshape(HEIGHT // 2, 2, WIDTH // 2, 2, 3).mean(axis=(1, 3))
            for picture in _render(kind, values, gl_context, frames)
        ]
        half = _render(kind, values, gl_context, frames, divisor=2)
        same = np.mean([np.abs(a - b).mean() for a, b in zip(full, half, strict=True)])
        far = _render(kind, values, gl_context, [start + 5000], divisor=2)[0]
        return float(same), float(np.abs(full[0] - far).mean())

    head, _ = gap(100)
    for start in TIMES:
        same, other = gap(start)
        assert same < head * 1.5 + 0.2, start
        # ノイズは縮めると粒が均されて薄くなるので、別のフレームとの差も小さい
        assert same < other * 0.8, start


@pytest.mark.parametrize(
    ("kind", "values"),
    [
        ("random_move", {"interval": 0.05}),
        ("noise", {}),
        ("stripe_glitch", {}),
        ("particles", {}),
        ("noise_displacement", {"speed_x": 600.0, "offset_x": 30.0, "speed_z": 100.0}),
        ("brush_fill", {"pattern": "noise", "speed_x": 600.0, "speed_z": 3.0}),
    ],
)
def test_the_quality_does_not_change_the_numbers(kind: str, values: Values) -> None:
    """画質を落としたプレビューと書き出しで、選ぶ乱数と移る所が違うと、別の絵になる"""
    for frame in (0, 119, 120, 3599, 3600, 7200, TICK_LIMIT, HOUR, 10 * HOUR):
        full, half = (_clock(kind, frame, values, pixel_scale=scale) for scale in (1.0, 0.5))
        assert full.keys() == half.keys()
        for name, rows in full.items():
            for a, b in zip(rows, half[name], strict=True):
                assert a == pytest.approx(b, abs=1e-6), (frame, name)


def test_the_order_of_drawing_does_not_change_the_picture(gl_context: OffscreenGLContext) -> None:
    """飛ばして描いた絵が続けて描いた絵と違うと、止めた画面と書き出しが合わない"""
    for name in ("move", "grain", "glitch"):
        kind, values, column, every = _PICKED[name]
        assert every == 1
        switch = _switch(partial(_picked_far, kind, values, column))
        frames = [switch - 2, switch - 1, switch, switch + 1]
        going = _render(kind, values, gl_context, frames)
        jumping = _render(kind, values, gl_context, frames[::-1])[::-1]
        for a, b in zip(going, jumping, strict=True):
            assert np.array_equal(a, b)


def test_whole_numbers_survive_the_split() -> None:
    """32 ビットに分けた番号が戻らないと、升目が 1 つずれた所で模様が入れ替わる"""
    for number in (0, 1, -1, 65535, 65536, -65536, -65537, 2**31 - 1, -(2**31)):
        assert _number(whole(number)) == number
    # 収まらない番号は一周する 例外を出すと 1 枚も描けない
    assert _number(whole(2.0**40 + 5.0)) == 5
    assert math.isfinite(whole(1e300)[0])


#: 時刻をシェーダの単精度のまま使ってよい行と、その理由
_ALLOWED: tuple[tuple[str, str], ...] = (
    (r"^uniform float u_\w+;", "宣言"),
    (r"effect_in && u_time < span", "登場は頭だけ"),
    (r"ease\(\(?u_time( - wait_\))? / span|aviutl2_tilt\(u_time / span\)", "登場は頭だけ"),
    (r"1\.0 - u_time / span", "登場は頭だけ"),
    (r"hidden = max\(hidden, 1\.0 - ease\(\(u_time - wait_\) / span", "登場は頭だけ"),
    (r"near_number = interval > 0\.0 \? floor\(u_time / interval\)", "回数の少ないうちだけ使う"),
    (
        r"tick_number\(glitch_column, floor\(u_time \* max\(rate, 0\.0\)\)\)",
        "回数の少ないうちだけ使う",
    ),
    (
        r"int k = tick_number\(random_column, floor\(u_frame / (n \+ 1e-4|period)\)\);",
        "回数の少ないうちだけ使う",
    ),
    (
        r"place_after\((u_frame / period - float\(k\)|\(u_frame - float\(k\) \* n\) / n)\)",
        "回数の少ないうちだけ使う",
    ),
    (r"tick_number\(random_column, floor\(u_frame \+ 0\.5\)\)", "回数の少ないうちだけ使う"),
    (r"hash\(vec2\(floor\(u_frame( \+ 0\.5)?\) \* 0\.(731|618)", "回数の少ないうちだけ使う"),
    (r"if \(u_frame < 4096\.0\)", "回数の少ないうちだけ使う"),
    (r"tick_number\(grain_column, u_frame\)", "回数の少ないうちだけ使う"),
    (r"float now = u_time \+ max\(preroll, 0\.0\);", "頭の 1 分だけ使う"),
    (r"vec2\(speed_x, speed_y\) \* u_time", "頭の 1 分だけ使う"),
    (r"noise_z \+ speed_z \* u_time|offset_z \+ speed_z \* u_time", "頭の 1 分だけ使う"),
    (r"mod\(floor\(u_frame\), 262144\.0\)", "フレームは 77 時間まで正確な整数"),
    (r"mod\(floor\(u_frame / step_\), 2\.0\)", "フレームは 77 時間まで正確な整数"),
    (r"float when = effect_in \? u_frame", "フレームは 77 時間まで正確な整数"),
    (r"max\(u_time - start, 0\.0\)", "散り終えた後は何も描かない 始まる頃のずれは 0.33/255"),
    (r"time / max\(u_duration, 1e-4\)", "進みは 0〜1 1080p の 10 時間で 0.06 画素"),
    (r"reel_progress\(u_time", "進みは 0〜1 1080p の 10 時間で 0.06 画素"),
)


def test_shaders_do_not_grow_with_the_raw_time() -> None:
    """時刻を直に使う行を足すと、頭の数秒では気付けないまま、長いクリップの後ろで止まる

    足す時は ``EffectDefinition.clock`` で倍精度の余りにして渡す 直に使ってよい理由があれば
    ``_ALLOWED`` へ理由と一緒に足す
    """
    used: set[str] = set()
    found: list[str] = []
    for definition in registry.all():
        pieces = definition.pieces.vertex_shader if definition.pieces is not None else None
        for line in ((definition.fragment_shader or "") + (pieces or "")).splitlines():
            code = line.split("//")[0].strip()
            if re.search(r"\bu_(time|frame|duration)\b", code) is None:
                continue
            rules = [rule for rule, _ in _ALLOWED if re.search(rule, code)]
            used.update(rules)
            if not rules:
                found.append(f"{definition.kind}: {code}")
    assert not found
    # 使わなくなった許しを残すと、同じ書き方が戻っても気付けない
    assert {rule for rule, _ in _ALLOWED} == used
