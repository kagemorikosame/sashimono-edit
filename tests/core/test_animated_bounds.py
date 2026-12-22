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
