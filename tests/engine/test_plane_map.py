"""平らな絵の写し（:mod:`sashimono.engine.render.plane_map`）の行きと戻り"""

from __future__ import annotations

import pytest

from sashimono.engine.render.plane_map import PlaneMap

#: 右へ行くほど奥へ傾いた板 x が -1000 で奥行き 0、-900 より左は写さない（near 100）
TILTED = PlaneMap.seen(((800.0, 0.0, 0.0), (0.0, 800.0, 0.0), (1.0, 0.0, 1000.0)), 100.0)
MOVED = PlaneMap.through((30.0, 20.0), (32.0, 20.5), (30.0, 18.0))


@pytest.mark.parametrize("point", [(0.0, 0.0), (400.0, -120.0), (-300.0, 60.0), (5000.0, 900.0)])
@pytest.mark.parametrize(
    "plane",
    [TILTED, MOVED, MOVED.then(TILTED), TILTED.then(MOVED), TILTED.then(MOVED).then(TILTED)],
)
def test_what_is_sent_comes_back(plane: PlaneMap, point: tuple[float, float]) -> None:
    # 戻りを別の近い写しで作ると、描いた角を掴んだだけで範囲の大きさが何倍にも飛ぶ
    there = plane.apply(point)
    assert there is not None
    assert plane.back(there) == pytest.approx(point, rel=1e-6, abs=1e-6)


def test_a_point_behind_the_camera_is_refused_alone() -> None:
    # 後ろの点を割り算のまま写すと、反対の側に絵があるように見える 前の点まで断ると枠が消える
    assert TILTED.apply((-901.0, 0.0)) is None
    assert TILTED.apply((-899.0, 0.0)) is not None
    # 地平線（x' = 800）の向こうは、板のどこも写っていない
    assert TILTED.back((801.0, 0.0)) is None
    # 重ねた写しでも、途中のカメラの後ろの点を断る 2 回割ると符号が戻って、前に見える
    twice = TILTED.then(PlaneMap.through((0.0, 0.0), (1.0, 0.0), (0.0, 1.0))).then(TILTED)
    assert twice.apply((-1500.0, 0.0)) is None
    # 1 度目は写るが、2 度目のカメラに近すぎる所（1 度目の行き先が -939）
    assert TILTED.apply((-540.0, 0.0)) is not None
    assert twice.apply((-540.0, 0.0)) is None
    assert twice.apply((0.0, 0.0)) == TILTED.apply((0.0, 0.0))


def test_a_flat_plane_has_no_way_back() -> None:
    # 線に潰れた板で割ると、途方もない値が欄に入る
    line = PlaneMap.through((0.0, 0.0), (1.0, 0.0), (2.0, 0.0))
    assert line.back((3.0, 0.0)) is None
