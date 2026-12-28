"""点を足しても形を変えない（:meth:`AnimatedValue.with_keyframe_at`）

タイムラインの線の Ctrl+クリックで使う 足しただけで形が変わると、フェードの途中へ点を
打って後半だけ直す、ということができない（打った瞬間に前半まで別の動きになる）
"""

from __future__ import annotations

import pytest

from sashimono.core.model import AnimatedValue, Interpolation, Keyframe
from sashimono.core.model import effect as effect_module


def _fade(first: Keyframe) -> AnimatedValue:
    return AnimatedValue(0.0, (first, Keyframe(60, 1.0), Keyframe(90, 0.3)))


@pytest.mark.parametrize(
    "first",
    [
        Keyframe(0, 0.0),
        Keyframe(0, 0.0, Interpolation.HOLD),
        Keyframe(0, 0.0, Interpolation.EASE_IN),
        Keyframe(0, 0.0, Interpolation.EASE_OUT),
        Keyframe(0, 0.0, Interpolation.EASE_IN_OUT),
        Keyframe(0, 0.0, Interpolation.BEZIER, (0.1, 0.9, 0.3, -0.2)),
    ],
    ids=["linear", "hold", "ease_in", "ease_out", "ease_in_out", "bezier"],
)
@pytest.mark.parametrize("frame", [7, 30, 55])
def test_every_frame_keeps_its_value(first: Keyframe, frame: int) -> None:
    # 新しい点を直線で足すと、瞬間移動は途中から動き出し、イージングは直線に変わる
    before = _fade(first)
    after = before.with_keyframe_at(frame)
    assert frame in [k.frame for k in after.keyframes]
    for sample in range(-5, 100):
        assert after.at(sample) == pytest.approx(before.at(sample), abs=1e-4), sample


@pytest.mark.parametrize("frame", [-3, 95])
def test_outside_the_points_the_value_stays(frame: int) -> None:
    # 端の外は値が止まっている 同じ値の点を足すだけで形は変わらない
    before = _fade(Keyframe(0, 0.0, Interpolation.EASE_IN))
    after = before.with_keyframe_at(frame)
    for sample in range(-10, 100):
        assert after.at(sample) == pytest.approx(before.at(sample), abs=1e-9)


def test_a_frame_that_already_has_a_point_is_left_alone() -> None:
    # 同じ所へ足し直すと、点の出方（イージング）が既定の直線で上書きされる
    before = _fade(Keyframe(0, 0.0, Interpolation.EASE_IN))
    assert before.with_keyframe_at(0) is before


def test_a_static_value_gets_one_point_at_the_same_value() -> None:
    # 別の値で点を打つと、動かしていない線へ点を足しただけで、クリップ全体の値が変わる
    assert AnimatedValue(0.4).with_keyframe_at(12).keyframes == (Keyframe(12, 0.4),)


def test_a_value_with_many_points_is_not_searched_from_the_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """頭から探すと、1 時間の焼いた動きをフレームごとに読む読み込みが 20 秒を越えて止まって見える"""
    value = AnimatedValue(keyframes=tuple(Keyframe(at * 2, float(at)) for at in range(4096)))
    reads = 0
    original = effect_module._frame_of

    def counted(key: Keyframe) -> int:
        nonlocal reads
        reads += 1
        return original(key)

    monkeypatch.setattr(effect_module, "_frame_of", counted)
    assert value.at(8001) == 4000.5
    # 4096 点は 12 回ほどの比べで見つかる 1 回も通らないのは、別の探し方に戻った印
    assert 0 < reads < 20
