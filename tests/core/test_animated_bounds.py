"""動く値が範囲の中で取る値の幅（:meth:`AnimatedValue.bounds`）

雨の組の数を決める拡散の山や、描く回数の見込みに使う 幅がフレームの値を 1 つでも外すと、
そのフレームで組の数が変わって筋が跳ぶ 範囲の外のキーまで入れると、見えている所より広い
幅になり、プレビューの雨を要らないのに狭める
"""

from __future__ import annotations

import random

import pytest

from sashimono.core.model import AnimatedValue, Interpolation, Keyframe
from sashimono.core.model.easing import CURVES


def _values(value: AnimatedValue, start: int, end: int) -> list[float]:
    return [value.at(frame) for frame in range(start, end + 1)]


def test_a_bezier_peak_between_the_samples_is_kept() -> None:
    """制御点 (0, -1, 0, 0) で 100 から 0 へ 6000F 掛けると、151F が 141.42134 ほどの山になる
    決まった 1024 点で曲線を読むと、点の間のこの山を取り逃す"""
    value = AnimatedValue(
        keyframes=(
            Keyframe(0, 100.0, Interpolation.BEZIER, (0.0, -1.0, 0.0, 0.0)),
            Keyframe(6000, 0.0),
        )
    )
    _, high = value.bounds(0, 6000)
    assert high >= value.at(151) > 141.4213


def test_a_held_value_outside_the_clip_is_left_out() -> None:
    """120F のクリップで 0F:100 から 200F:0 へ保持 0〜119F はずっと 100"""
    value = AnimatedValue(
        keyframes=(Keyframe(0, 100.0, Interpolation.HOLD), Keyframe(200, 0.0)),
    )
    assert value.bounds(0, 119) == (100.0, 100.0)


def test_a_line_outside_the_clip_is_left_out() -> None:
    """直線も、見えている所の端の値までしか動かない"""
    value = AnimatedValue(keyframes=(Keyframe(0, 0.0), Keyframe(200, 200.0)))
    low, high = value.bounds(0, 119)
    assert low == 0.0
    assert high == pytest.approx(119.0)


def test_a_curve_cut_by_the_clip_keeps_its_overshoot_inside() -> None:
    """区間の途中でクリップが切れても、見えている所の行き過ぎは囲む"""
    value = AnimatedValue(
        keyframes=(
            Keyframe(0, 10.0, Interpolation.EASE_IN, curve="back"),
            Keyframe(200, 100.0),
        )
    )
    low, high = value.bounds(0, 119)
    values = _values(value, 0, 119)
    assert low <= min(values) < 10.0
    assert high >= max(values)
    assert high < 100.0


def test_every_frame_is_inside_the_bounds() -> None:
    """名前の付いた曲線・ベジェ・保持・直線をまぜた値で、幅がどのフレームの値も外さない"""
    chooser = random.Random(595)
    shapes = [*sorted(CURVES), "", "bezier", "wild bezier", "held", "straight"]
    for _ in range(400):
        shape = chooser.choice(shapes)
        interpolation = chooser.choice(
            (Interpolation.EASE_IN, Interpolation.EASE_OUT, Interpolation.EASE_IN_OUT)
        )
        points = None
        curve = shape if shape in CURVES else ""
        if shape in ("bezier", "wild bezier"):
            interpolation = Interpolation.BEZIER
            low_x, high_x = (0.0, 1.0) if shape == "bezier" else (-1.5, 2.5)
            points = (
                chooser.uniform(low_x, high_x),
                chooser.uniform(-1.5, 2.5),
                chooser.uniform(low_x, high_x),
                chooser.uniform(-1.5, 2.5),
            )
        elif shape == "held":
            interpolation = Interpolation.HOLD
        elif shape == "straight":
            interpolation = Interpolation.LINEAR
        frames = sorted(chooser.sample(range(300), chooser.randint(2, 5)))
        value = AnimatedValue(
            keyframes=tuple(
                Keyframe(frame, chooser.uniform(-100.0, 100.0), interpolation, points, curve)
                for frame in frames
            )
        )
        start = chooser.randint(-20, 250)
        end = start + chooser.randint(0, 120)
        low, high = value.bounds(start, end)
        values = _values(value, start, end)
        assert low <= min(values) + 1e-9, (shape, interpolation, points)
        assert high >= max(values) - 1e-9, (shape, interpolation, points)


def test_the_values_between_frames_are_inside_too() -> None:
    """粒はフレームの間にも生まれる 整数のフレームだけの幅で寿命を見ると、右のキーの手前の
    山で生まれた粒を、まだ生きているのに終わったと読む"""
    chooser = random.Random(674)
    outside = 0
    for _ in range(300):
        points = tuple(chooser.uniform(low, high) for low, high in ((0, 1), (-1.5, 2.5)) * 2)
        first = chooser.randint(0, 5)
        frames = (first, first + chooser.randint(1, 4), first + chooser.randint(5, 9))
        value = AnimatedValue(
            keyframes=tuple(
                Keyframe(
                    frame,
                    chooser.uniform(-100.0, 100.0),
                    Interpolation.BEZIER,
                    (points[0], points[1], points[2], points[3]),
                )
                for frame in frames
            )
        )
        start = chooser.randint(0, 12)
        end = start + chooser.randint(0, 6)
        inside = [value.at(start + (end - start) * step / 200.0) for step in range(201)]
        low, high = value.bounds(start, end, between=True)
        assert low <= min(inside) + 1e-9
        assert high >= max(inside) - 1e-9
        narrow_low, narrow_high = value.bounds(start, end)
        outside += min(inside) < narrow_low - 1e-6 or max(inside) > narrow_high + 1e-6
    # 既定の幅で足りるなら、この試験は何も見ていない
    assert outside > 10


def test_a_sum_with_the_time_is_bounded_together() -> None:
    """粒の消える時刻（生まれた時刻 + 寿命）の幅が実際の値を外すと、生きている粒が消える
    値と時刻の幅を別々に足しただけの広さだと、同時に消える粒を 1 つずつ調べることになる"""
    chooser = random.Random(675)
    shapes = [*sorted(CURVES), "", "bezier", "wild bezier", "held", "straight"]
    for _ in range(600):
        shape = chooser.choice(shapes)
        interpolation = chooser.choice(
            (Interpolation.EASE_IN, Interpolation.EASE_OUT, Interpolation.EASE_IN_OUT)
        )
        points = None
        if shape in ("bezier", "wild bezier"):
            interpolation = Interpolation.BEZIER
            reach = (0.0, 1.0) if shape == "bezier" else (-1.5, 2.5)
            points = (
                chooser.uniform(*reach),
                chooser.uniform(-1.5, 2.5),
                chooser.uniform(*reach),
                chooser.uniform(-1.5, 2.5),
            )
        elif shape in ("held", "straight"):
            interpolation = Interpolation.HOLD if shape == "held" else Interpolation.LINEAR
        curve = shape if shape in CURVES else ""
        frames = sorted(chooser.sample(range(300), chooser.randint(0, 4)))
        value = AnimatedValue(
            5.0,
            tuple(
                Keyframe(f, chooser.uniform(-9, 9), interpolation, points, curve) for f in frames
            ),
        )
        start = chooser.uniform(-20.0, 280.0)
        end = start + chooser.uniform(0.0, 90.0)
        drift = chooser.choice((-0.2, 0.01, 1.0))
        low, high = value.bounds(start, end, between=True, drift=drift)
        times = [start + (end - start) * step / 200.0 for step in range(201)]
        sums = [value.at(min(f, end)) + drift * min(f, end) for f in times]
        assert low <= min(sums) + 1e-9, (shape, interpolation, points)
        assert high >= max(sums) - 1e-9, (shape, interpolation, points)
    # 値が 1 フレームに 1 ずつ減るので、和はどこも同じ
    for shape_of_line in (
        Keyframe(0, 100.0),
        Keyframe(0, 100.0, Interpolation.BEZIER, (1 / 3, 1 / 3, 2 / 3, 2 / 3)),
        Keyframe(0, 100.0, Interpolation.EASE_IN, curve="linear"),
    ):
        value = AnimatedValue(keyframes=(shape_of_line, Keyframe(100, 0.0)))
        low, high = value.bounds(3.5, 97.25, between=True, drift=1.0)
        assert low == pytest.approx(100.0, abs=1e-3)
        assert high == pytest.approx(100.0, abs=1e-3)


def test_a_key_beyond_the_floats_does_not_stop_the_sum() -> None:
    """保存した作品は float に収まらない時刻のキーを持てる 例外が出ると、その作品を描けない"""
    value = AnimatedValue(keyframes=(Keyframe(-(10**400), 5.0), Keyframe(10**400, 1.0)))
    low, high = value.bounds(2.5, 7.5, between=True, drift=1.0)
    assert low <= value.at(2.5) + 2.5 < value.at(7.5) + 7.5 <= high


def test_the_work_does_not_grow_with_the_clip() -> None:
    """名前の付いた曲線やベジェは式で囲むので、区間の長さによらず at() を読まない"""
    value = AnimatedValue(
        keyframes=tuple(
            Keyframe(index * 60, float(index % 7), Interpolation.EASE_IN_OUT, curve="elastic")
            for index in range(601)
        )
    )
    reads = [0]
    original = AnimatedValue.at

    def counting(self: AnimatedValue, frame: float) -> float:
        reads[0] += 1
        return original(self, frame)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(AnimatedValue, "at", counting)
        value.bounds(0, 36000)
    assert reads[0] == 0


def test_a_bezier_with_huge_control_points_keeps_its_peak() -> None:
    """0F:0 から 60F:1e-16 へ制御点 (1/3, 1e18, 2/3, 1e18) で動かすと 30F は 75 になる
    根の公式をそのまま使うと 1 と 1e18 の桁の差で 0.5 の根が 0 に丸まり、山を取り逃す"""
    value = AnimatedValue(
        keyframes=(
            Keyframe(0, 0.0, Interpolation.BEZIER, (1.0 / 3.0, 1e18, 2.0 / 3.0, 1e18)),
            Keyframe(60, 1e-16),
        )
    )
    low, high = value.bounds(0, 60)
    values = _values(value, 0, 60)
    assert value.at(30) == pytest.approx(75.0)
    assert low <= min(values)
    assert high >= max(values)


@pytest.mark.parametrize(
    "points",
    [(0.25, 0.1, 0.25, 1.0), (0.42, 0.0, 0.58, 1.0), (0.3, -0.8, 0.7, 1.9), (0.1, 2.0, 0.9, -1.0)],
)
def test_an_ordinary_bezier_is_enclosed(points: tuple[float, float, float, float]) -> None:
    """ふだんの制御点でも、桁をそろえて解いた後に幅がどのフレームの値も囲む"""
    value = AnimatedValue(
        keyframes=(Keyframe(0, 10.0, Interpolation.BEZIER, points), Keyframe(90, 50.0)),
    )
    low, high = value.bounds(0, 90)
    values = _values(value, 0, 90)
    assert low <= min(values)
    assert high >= max(values)


def test_a_wild_bezier_is_not_read_frame_by_frame() -> None:
    """x の制御点が 0..1 の外のベジェも、区間のフレームの数だけ曲線を読まない

    雨の見積もりはクリップ全体で幅を取る フレームごとに読むと、長い雨のクリップで描く前の
    見積もりが返らず、読んだ値を全部持つのでメモリも増える 返す幅はどのフレームの値も外さない
    """
    from sashimono.core.model import effect as effect_module

    value = AnimatedValue(
        keyframes=(
            Keyframe(0, 10.0, Interpolation.BEZIER, (-0.6, 1.8, 1.7, -0.9)),
            Keyframe(20000, 90.0),
        )
    )
    reads = [0]
    original = effect_module._ease

    def counting(*args: object) -> float:
        reads[0] += 1
        return original(*args)  # type: ignore[arg-type]

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(effect_module, "_ease", counting)
        low, high = value.bounds(0, 20000)
    assert reads[0] < 100
    values = [value.at(frame) for frame in range(0, 20001, 7)]
    assert low <= min(values) and high >= max(values)


def test_the_key_at_the_end_of_the_range_is_read_as_is() -> None:
    """1e20 から 1 へ動く直線の終わり（60F）は 1 補間の式で組み直すと丸めで 0 になる"""
    value = AnimatedValue(keyframes=(Keyframe(0, 1e20), Keyframe(60, 1.0)))
    assert value.at(60) == 1.0
    assert value.bounds(60, 60) == (1.0, 1.0)


def test_huge_control_points_with_a_tiny_change_keep_their_peak() -> None:
    """制御点の y が 1e308 だと、桁をそろえずに係数を作ると溢れて山を捨てる

    0 から 1e-305 へ動く値の 30F は 750 ほど 山を捨てると上の端が 1e-305 ほどになる
    """
    value = AnimatedValue(
        keyframes=(
            Keyframe(0, 0.0, Interpolation.BEZIER, (1 / 3, 1e308, 2 / 3, 1e308)),
            Keyframe(60, 1e-305),
        )
    )
    _, high = value.bounds(0, 60)
    assert high >= value.at(30) > 700.0


def test_a_progress_rounded_to_one_inside_the_span_keeps_the_real_value() -> None:
    """-1e20F の 1e20 から 60F の 1 への直線は、0〜59F の進み具合が丸めで 1 になる

    :meth:`AnimatedValue.at` はその所で式の値（0）を返す 進み具合が 1 ならキーの値と読むと、
    幅が (1, 1) になって実際の 0 を外す 本当のキーの時刻（60F）はキーの値 1 のまま
    """
    value = AnimatedValue(keyframes=(Keyframe(-(10**20), 1e20), Keyframe(60, 1.0)))
    values = _values(value, 0, 59)
    low, high = value.bounds(0, 59)
    assert low <= min(values) and high >= max(values)
    assert value.at(60) == 1.0
    assert value.bounds(60, 60) == (1.0, 1.0)


def test_a_hold_far_from_its_key_keeps_the_left_value() -> None:
    """-1e20F から 60F まで保つ 100 は、0〜59F の進み具合が丸めで 1 になっても 100 のまま

    :meth:`AnimatedValue.at` は保っている間は左の値を返す 進み具合で保つかを決めると、幅が
    右の値 0 だけになり、雨の筋の山を取り逃す 本当のキーの時刻（60F）は右の値 0
    """
    value = AnimatedValue(
        keyframes=(Keyframe(-(10**20), 100.0, Interpolation.HOLD), Keyframe(60, 0.0))
    )
    assert _values(value, 0, 59) == [100.0] * 60
    assert value.bounds(0, 59) == (100.0, 100.0)
    assert value.at(60) == 0.0
    assert value.bounds(60, 60) == (0.0, 0.0)
    assert value.bounds(0, 60) == (0.0, 100.0)
