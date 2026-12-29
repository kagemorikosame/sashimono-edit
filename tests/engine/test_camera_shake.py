"""AviUtl2 と同じ効き方の手ぶれと目標中心回転（#671）

数はどれも、自分で作った見本を AviUtl2 v2.1.6a に描かせた絵から読んだ（``.work/aviutl-671``）
見本は色の違う円を奥行きを変えて 7 つ置いた 1280x720 の作品で、円の重心を比べる
乱数の並びそのものは合わせていないので、曲線と向きの試験は AviUtl2 が選んだ数に差し替えて見る
"""

from __future__ import annotations

import random
from collections.abc import Mapping
from dataclasses import replace

import numpy as np
import pytest

from sashimono.core.model import AnimatedValue, Effect
from sashimono.core.timebase import FrameRate
from sashimono.effects import registry
from sashimono.effects.sources import CAMERA
from sashimono.effects.space import DOLLY_ZOOM, ORBIT, SHAKE
from sashimono.engine import camera3d
from sashimono.engine.camera3d import CameraView, camera_view

_SIZE = (1280, 720)
#: 見本の円の中心（AviUtl2 の座標）
_WHITE = (0.0, 0.0, 0.0)
_RED = (-350.0, -180.0, -100.0)
_GREEN = (380.0, -200.0, 200.0)
_BLUE = (-420.0, 230.0, 300.0)
_YELLOW = (320.0, 190.0, -150.0)

#: レイヤー 0 のカメラで AviUtl2 が選んだ数 点の番号ごとの X・Y・Z・傾き
_PICKED = (
    (-554, 66, 577, 407),
    (-64, -469, -367, -75),
    (-440, -722, -783, 601),
    (784, -233, 249, 552),
    (-497, 51, 638, 413),
    (-832, 440, 397, 859),
    (-163, 922, 134, 168),
    (-659, 960, -885, 44),
)


def _effect(kind: str, **values: float) -> Effect:
    definition = registry.get(kind)
    assert definition is not None
    return definition.create(**values)


def _view(
    frame: int,
    *effects: Effect,
    rate: int = 30,
    start: int = 0,
    size: tuple[int, int] = _SIZE,
    manner: str = "aviutl2",
    fields: Mapping[str, float] | None = None,
    **values: float,
) -> CameraView:
    params = dict(CAMERA.create().params)
    placed = {**(fields or {}), **values}
    params.update({name: AnimatedValue(value) for name, value in placed.items()})
    params["manner"] = manner
    return camera_view(params, frame, size, effects, rate=FrameRate(rate), start=start)


@pytest.fixture
def picked(monkeypatch: pytest.MonkeyPatch) -> None:
    """乱数を AviUtl2 が選んだ数に差し替える"""

    def pick(reach: int, seed: int, axis: int, index: int) -> int:
        assert (reach, seed) == (1000, 0)
        return _PICKED[index][axis]

    monkeypatch.setattr(camera3d, "_shake_pick", pick)


def _near(view: CameraView, seen: dict[tuple[float, float, float], tuple[float, float]]) -> None:
    for point, place in seen.items():
        shown = view.project(point)
        assert shown is not None
        # 円の重心は遠近で中心の点から 1 画素ほどずれる
        assert shown == pytest.approx(place, abs=1.5)


@pytest.mark.usefixtures("picked")
@pytest.mark.parametrize(
    ("frame", "seen"),
    [
        (0, {_WHITE: (643.3, 384.0), _RED: (257.5, 185.5), _GREEN: (960.4, 217.0)}),
        (6, {_WHITE: (663.0, 397.7), _RED: (280.5, 201.0), _GREEN: (981.4, 229.9)}),
        (12, {_WHITE: (601.2, 371.6), _RED: (208.0, 169.5), _YELLOW: (972.3, 591.9)}),
        (20, {_WHITE: (675.4, 351.1), _RED: (291.5, 153.7), _GREEN: (997.6, 181.6)}),
    ],
)
def test_the_target_moves_between_the_picked_points(
    frame: int, seen: dict[tuple[float, float, float], tuple[float, float]]
) -> None:
    # r1 の a50（振幅 50・角度 0・間隔 20） 壊れると、.aup2 の手ぶれが AviUtl2 と違う大きさか
    # 速さで揺れる（前はカメラごと平行にずれ、点の間隔も 1 割長かった）
    view = _view(frame, _effect(SHAKE, amplitude=50.0, angle=0.0, interval=20.0))
    assert view.eye == (0.0, 0.0, -1024.0)
    _near(view, seen)


@pytest.mark.usefixtures("picked")
@pytest.mark.parametrize(
    ("frame", "seen"),
    [
        (0, {_WHITE: (632.1, 388.0), _GREEN: (989.3, 361.4), _BLUE: (261.8, 421.8)}),
        (5, {_WHITE: (635.5, 411.7), _GREEN: (991.8, 463.2), _BLUE: (268.0, 364.7)}),
        (11, {_WHITE: (593.2, 350.6), _GREEN: (943.4, 403.8), _BLUE: (219.2, 300.1)}),
    ],
)
def test_the_roll_is_added_to_the_camera_roll(
    frame: int, seen: dict[tuple[float, float, float], tuple[float, float]]
) -> None:
    # r12 の roll（傾き 25 のカメラに 振幅 60・角度 20・間隔 20） 壊れると、傾きが逆へ揺れる
    shake = _effect(SHAKE, amplitude=60.0, angle=20.0, interval=20.0)
    _near(_view(frame, shake, roll=25.0), seen)


@pytest.mark.usefixtures("picked")
@pytest.mark.parametrize(
    ("frame", "seen"),
    [
        (13, {_WHITE: (655.8, 409.8), _RED: (323.2, 138.3), _GREEN: (1002.1, 312.0)}),
        (29, {_WHITE: (618.2, 362.3), _RED: (267.0, 98.5), _GREEN: (957.4, 251.6)}),
    ],
)
def test_the_interval_is_counted_in_seconds(
    frame: int, seen: dict[tuple[float, float, float], tuple[float, float]]
) -> None:
    # r13 の f（60fps の作品） 間隔 20 は 0.2 秒で、壊れると 60fps の作品だけ倍の速さで揺れる
    shake = _effect(SHAKE, amplitude=60.0, angle=20.0, interval=20.0)
    _near(_view(frame, shake, rate=60), seen)


@pytest.mark.usefixtures("picked")
@pytest.mark.parametrize(
    ("frame", "mark"),
    list(enumerate([(221.0, 34.0), (226.0, 28.0), (240.0, 20.0), (253.0, 16.0), (264.0, 13.0)])),
)
def test_a_shake_above_the_target_follows_aviutl2(frame: int, mark: tuple[float, float]) -> None:
    # #664 の箱の見本 k04（真上のカメラに 振幅 5・角度 1・間隔 20 視野角 60） 前は印が 199,54 の
    # 辺りからほとんど動かなかった
    shake = _effect(SHAKE, amplitude=5.0, angle=1.0, interval=20.0)
    view = _view(frame, shake, size=(640, 360), pos_y=-100.0, pos_z=0.0, fov=60.0)
    shown = view.project((150.0, -290.0, 150.0))
    assert shown is not None
    # 印は 1 辺 60 の四角で、上の端が画面の外へ切れるので、縦は粗く見る
    assert shown[0] == pytest.approx(mark[0], abs=5.0)
    assert shown[1] == pytest.approx(mark[1], abs=16.0)


@pytest.mark.parametrize(
    ("effects", "seen"),
    [
        # r12 の orbit_then（回してから揺らす）と then_orbit（揺らしてから回す） 6 コマ目
        (
            ("orbit", "shake"),
            {_WHITE: (707.3, 434.0), _RED: (475.9, 206.9), _GREEN: (1186.1, 349.7)},
        ),
        (
            ("shake", "orbit"),
            {_WHITE: (706.7, 437.3), _RED: (468.3, 201.7), _GREEN: (1197.6, 356.0)},
        ),
    ],
)
@pytest.mark.usefixtures("picked")
def test_a_shake_keeps_the_up_side_of_the_orbit(
    effects: tuple[str, str], seen: dict[tuple[float, float, float], tuple[float, float]]
) -> None:
    # 壊れると、目標中心回転の後ろに置いた手ぶれの傾きが 1 度ほど AviUtl2 とずれる
    made = {
        "orbit": _effect(ORBIT, horizontal=40.0, vertical=15.0, distance=100.0),
        "shake": _effect(SHAKE, amplitude=100.0, angle=20.0, interval=20.0),
    }
    view = _view(6, *(made[name] for name in effects))
    for point, place in seen.items():
        shown = view.project(point)
        assert shown is not None
        # 斜めから見る円は中心と重心が 3 画素ほど離れる
        assert shown == pytest.approx(place, abs=4.0)


@pytest.mark.parametrize(
    ("turns", "seen"),
    [
        # r16 の v180・far（目標を通り越す距離）・near1（ちょうど目標に重なる距離）・side2
        ([(0.0, 180.0, 0.0)], {_WHITE: (640.0, 360.0), _RED: (321.2, 523.9)}),
        ([(30.0, 20.0, -2000.0)], {_RED: (1076.9, 187.9), _GREEN: (164.9, 144.4)}),
        ([(30.0, 20.0, -1024.0)], {_RED: (252.2, 160.6), _GREEN: (957.9, 192.7)}),
        ([(0.0, 90.0, 0.0)], {_RED: (213.8, 481.8), _GREEN: (1113.9, 110.6)}),
    ],
)
def test_the_orbit_turns_the_up_side_with_the_camera(
    turns: list[tuple[float, float, float]],
    seen: dict[tuple[float, float, float], tuple[float, float]],
) -> None:
    # 壊れると、垂直に 90 度を越えて回したカメラの絵が AviUtl2 と上下逆になる
    orbits = [_effect(ORBIT, horizontal=h, vertical=v, distance=d) for h, v, d in turns]
    view = _view(0, *orbits)
    assert not view.blind
    for point, place in seen.items():
        shown = view.project(point)
        assert shown is not None
        assert shown == pytest.approx(place, abs=5.0)


def test_a_second_orbit_turns_around_the_turned_axis() -> None:
    # r16 の side2 壊れると、重ねた 2 つ目の目標中心回転から先の行き先が AviUtl2 と変わる
    turns = ((30.0, 20.0), (50.0, -60.0), (-10.0, 20.0))
    orbits = [_effect(ORBIT, horizontal=h, vertical=v, distance=0.0) for h, v in turns]
    view = _view(0, *orbits, pos_x=600.0, pos_y=300.0, pos_z=-900.0)
    shown = view.project(_YELLOW)
    assert shown is not None
    assert shown == pytest.approx((467.0, 633.3), abs=5.0)


def test_a_camera_above_the_target_does_not_turn_vertically() -> None:
    # r16 の above_v30 など 6 本 右の軸が決まらない真上のカメラは、垂直に回しても AviUtl2 は
    # 何も描かないまま 壊れると、AviUtl2 が描かないコマに絵が出る
    orbit = _effect(ORBIT, horizontal=40.0, vertical=30.0, distance=0.0)
    view = _view(0, orbit, pos_y=1000.0, pos_z=0.0)
    assert view.eye == (0.0, -1000.0, 0.0)
    assert view.blind


def test_without_an_interval_each_scene_frame_is_picked_anew() -> None:
    # r12 の z0 振幅 7.5 は -7..7 の整数（端数は切り捨て） 乱数はオブジェクトの頭からではなく
    # シーンのフレームで選ぶ 壊れると、間隔 0 の揺れが止まるか、振幅の外へ出る
    shake = _effect(SHAKE, amplitude=7.5, angle=7.5, interval=0.0)
    views = [_view(frame, shake, start=100) for frame in range(400)]
    values = np.array([(*view.target, view.roll) for view in views])
    assert (values == np.round(values)).all()
    assert values.min() == -7.0 and values.max() == 7.0
    assert len({tuple(row) for row in values.tolist()}) > 380
    assert _view(50, shake, start=100).target == _view(0, shake, start=150).target


def test_the_shake_repeats_and_differs_by_layer() -> None:
    # 壊れると、描き直すたびに絵が変わるか、レイヤーの違う 2 つのカメラが同じ揺れになる
    # AviUtl2 は同じレイヤーなら、開始のフレームが違っても同じ揺れだった（r1 の a50 と long）
    def track(seed: float, start: int) -> list[tuple[float, float, float]]:
        shake = _effect(SHAKE, amplitude=50.0, angle=5.0, interval=20.0, seed=seed)
        return [_view(frame, shake, start=start).target for frame in range(30)]

    assert track(0.0, 0) == track(0.0, 300)
    assert track(0.0, 0) != track(1.0, 0)


def test_the_picked_numbers_spread_evenly() -> None:
    # AviUtl2 が選んだ 5 レイヤー 20 列 120 点は -1000..1000 に平らに散り、標準偏差は 580 ほど
    # 壊れると、揺れが片側へ寄るか、X と Y が一緒に動いて斜めの線の上だけで揺れる
    values = np.array(
        [
            [camera3d._shake_pick(1000, seed, axis, index) for index in range(2000)]
            for seed in range(5)
            for axis in range(4)
        ],
        dtype=np.float64,
    )
    assert values.min() >= -1000.0 and values.max() <= 1000.0
    assert np.abs(values.mean(axis=1)).max() < 60.0
    assert np.abs(values.std(axis=1) - 577.6).max() < 30.0
    crossed = np.corrcoef(values) - np.eye(len(values))
    assert np.abs(crossed).max() < 0.1


@pytest.mark.parametrize(
    ("points", "at", "seen"),
    [
        # obj.interpolation で測った傾き（r11） 1 軸で続く向き・1 軸の折り返し・3 軸の直角
        ([[0], [49], [188], [-258]], 1e-6, [108.686]),
        ([[407], [-75], [601], [552]], 1e-6, [0.0]),
        ([[0, 0, 0], [100, 0, 0], [100, 100, 100], [200, 100, 0]], 1e-6, [87.868, 62.132, 62.132]),
    ],
)
def test_the_curve_starts_at_the_measured_pace(
    points: list[list[int]], at: float, seen: list[float]
) -> None:
    # 壊れると、点の間の揺れが AviUtl2 より膨らむか、折り返しで行き過ぎる
    moved = camera3d._shake_curve(points, at)
    paces = [(value - base) / at for value, base in zip(moved, points[1], strict=True)]
    assert paces == pytest.approx(seen, abs=0.01)


@pytest.mark.parametrize("manner", ["native", "aviutl"])
@pytest.mark.parametrize(
    ("frame", "x", "y", "roll"),
    [
        (0, 3.484622273474147, 18.2515561204058, 2.9110160697975695),
        (7, -14.895671098161412, -0.5593356362169905, 0.3280497355312225),
        (40, 12.615423172855614, -6.833460067127239, -1.2524157218291458),
    ],
)
def test_other_manners_keep_their_shake(
    manner: str, frame: int, x: float, y: float, roll: float
) -> None:
    # 壊れると、作った作品と AviUtl1 の .exo から読んだ作品の手ぶれの見た目が変わる
    # 値は #671 より前の版が出した物
    shake = _effect(SHAKE, amplitude=20.0, angle=5.0, interval=30.0, seed=3.0)
    view = _view(frame, shake, size=(640, 360), manner=manner, start=77, rate=60)
    assert view.eye == pytest.approx((x, y, -1024.0), abs=1e-9)
    assert view.target == pytest.approx((x, y, 0.0), abs=1e-9)
    assert view.roll == pytest.approx(roll, abs=1e-9)


def test_the_dolly_zoom_after_a_shake_keeps_the_shaken_target() -> None:
    # r12 の then_dolly と dolly_then 並びの順に当てる 壊れると、揺れた目標でなく元の目標へ寄る
    shake = _effect(SHAKE, amplitude=100.0, angle=0.0, interval=20.0)
    zoom = _effect(DOLLY_ZOOM, amount=20.0)
    first, last = _view(3, shake, zoom), _view(3, zoom, shake)
    assert first.target == last.target
    assert first.eye != last.eye


def _is_a_frame(basis: np.ndarray) -> bool:
    """3 本がどれも長さ 1 で互いに直角、右・下・前がいつも同じ巻きか（数でない値があれば偽）"""
    square = bool(np.abs(basis @ basis.T - np.eye(3)).max() < 1e-9)
    return square and float(np.dot(np.cross(basis[0], basis[1]), basis[2])) > 0.0


def test_landing_on_the_target_with_the_up_side_ahead_keeps_the_frame() -> None:
    # 壊れると、上が手前へ倒れた後に距離で目標へ重なったコマで、右の長さが 0 になって組が数で
    # なくなる（PR #673 の CodeRabbit の指摘） 1000 の周りでは 0.1 の端数が丸めで消える
    turns = ((-180.0, 0.0), (90.0, -0.1))
    orbits = [_effect(ORBIT, horizontal=0.0, vertical=v, distance=d) for v, d in turns]
    place = {"pos_x": 1000.0, "pos_y": 1000.0, "pos_z": 999.9}
    view = _view(0, *orbits, fields=place, target_x=1000.0, target_y=1000.0, target_z=1000.0)
    assert view.eye == view.target
    assert _is_a_frame(view.basis())


def test_an_orbit_with_a_vanishing_sideways_gap_does_not_fail() -> None:
    # 壊れると、横のずれの 2 乗が倍精度の下限を割る値で 0 で割り、描く所が落ちる
    orbit = _effect(ORBIT, horizontal=0.0, vertical=30.0, distance=0.0)
    view = _view(0, orbit, pos_y=1000.0, pos_z=0.0, target_x=1e-170)
    assert _is_a_frame(view.basis())


@pytest.mark.parametrize("manner", ["aviutl2", "native", "aviutl"])
def test_the_frame_is_always_usable(manner: str) -> None:
    # 壊れると、位置と効果の組み合わせしだいで組が数でなくなり、カメラの撮る絵が丸ごと消える
    # 重なり・真上・真下・90 度刻みの回転・目標にちょうど着く距離を多めに混ぜる
    pick = random.Random(671)
    places = (0.0, 0.0, 1.0, -1.0, 100.0, -1024.0, 1000.0, 999.9, 1e5, -1e5, 1e-7, 1e-14, 1e-170)
    angles = (0.0, 90.0, -90.0, 180.0, -180.0, 30.0, 3600.0)
    gaps = (0.0, 0.1, -0.1, 1.0, -1.0, -100.0, -1024.0, 10000.0, -10000.0)

    def effect() -> Effect:
        kind = pick.choice((ORBIT, ORBIT, DOLLY_ZOOM, SHAKE))
        if kind == ORBIT:
            whole = pick.random() < 0.7
            return _effect(
                ORBIT,
                horizontal=pick.choice(angles) if whole else pick.uniform(-3600.0, 3600.0),
                vertical=pick.choice(angles) if whole else pick.uniform(-3600.0, 3600.0),
                distance=pick.choice(gaps),
            )
        if kind == DOLLY_ZOOM:
            return _effect(DOLLY_ZOOM, amount=pick.choice((-120.0, -1.0, 20.0, 120.0)))
        return _effect(
            SHAKE,
            amplitude=pick.choice((0.0, 5.0, 100.0)),
            angle=pick.choice((0.0, 180.0)),
            interval=pick.choice((0.0, 0.01, 20.0)),
        )

    for _ in range(1500):
        values = {f"pos_{axis}": pick.choice(places) for axis in "xyz"}
        for axis in "xyz":
            same = pick.random() < 0.6
            values[f"target_{axis}"] = values[f"pos_{axis}"] if same else pick.choice(places)
        values["fov"] = pick.choice((0.0, 1e-6, 60.0, 179.0))
        values["roll"] = pick.choice((0.0, 30.0))
        effects = [effect() for _ in range(pick.randrange(5))]
        view = _view(pick.randrange(100), *effects, manner=manner, fields=values)
        assert _is_a_frame(view.basis()), (values, effects)


@pytest.mark.parametrize("manner", ["aviutl2", "native", "aviutl"])
def test_places_past_the_range_still_give_numbers(manner: str) -> None:
    # 桁の大きな値の .exo は範囲の外の位置を持てる 直角までは求めないが、数でなくなると絵が消える
    far = {"pos_x": 1e40, "pos_y": -1e40, "pos_z": 1e100, "target_y": 1e40}
    orbit = _effect(ORBIT, horizontal=30.0, vertical=90.0, distance=-1.0)
    shake = _effect(SHAKE, amplitude=100.0, angle=180.0, interval=0.0)
    for effects in ((), (orbit,), (shake, orbit), (orbit, shake, orbit)):
        assert np.isfinite(_view(0, *effects, manner=manner, fields=far).basis()).all()


def test_a_turned_up_side_along_the_view_keeps_the_frame_square() -> None:
    # PR #673 の CodeRabbit の指摘の値 壊れると、回した上に手ぶれの向きが重なった 1 コマだけ、
    # 丸めの誤差で決まった右を使い、直角でない組で絵が歪む
    orbit = _effect(ORBIT, horizontal=0.0, vertical=53.13010235415598, distance=0.0)
    shake = _effect(SHAKE, amplitude=100.0, angle=0.0, interval=0.0, seed=2902.0)
    views = [
        _view(frame, orbit, shake, pos_x=60.0, pos_y=0.0, pos_z=80.0) for frame in range(40, 53)
    ]
    assert views[6].target == (24.0, -95.0, 32.0)
    assert all(_is_a_frame(view.basis()) for view in views)
    # 上を回した後なら、AviUtl2 は重なったコマも描いた（下の試験）
    assert not any(view.blind for view in views)


@pytest.mark.parametrize(
    ("place", "turns", "shift", "right"),
    [
        # r17 の v180・v-180・v180b・v540・v360・v180h90 と r18 の two180_180・two0_180
        ((-8, 1000, -98), ((0, 180),), (8, 89, 98), (0.9967, -0.0814)),
        ((-22, 1000, 31), ((0, -180),), (22, -18, -31), (0.8155, 0.5788)),
        ((-16, -1000, -72), ((0, 180),), (16, 36, 72), (-0.9762, 0.2169)),
        ((-48, 1000, -61), ((0, 540),), (48, -36, 61), (0.7859, -0.6184)),
        ((12, 1000, 53), ((0, 360),), (12, 26, 53), (-0.9753, 0.2208)),
        ((-94, 1000, -46), ((-90, 180),), (46, 51, -94), (-0.8982, -0.4396)),
        ((-64, 1000, -78), ((0, 180), (0, 180)), (-64, 69, -78), (0.7731, -0.6343)),
        ((11, 1000, -32), ((0, 0), (0, 180)), (-11, 44, 32), (0.9457, 0.3251)),
    ],
)
def test_a_shake_onto_a_turned_up_side_is_drawn_like_aviutl2(
    monkeypatch: pytest.MonkeyPatch,
    place: tuple[int, int, int],
    turns: tuple[tuple[int, int], ...],
    shift: tuple[int, int, int],
    right: tuple[float, float],
) -> None:
    # 壊れると、垂直に 180 度回したカメラの手ぶれで、前と上がちょうど重なった 1 コマだけ絵が消えるか
    # 違う向きになる AviUtl2 は丸めで残った向きに描いた OS で変わらない事も、この値で見る
    monkeypatch.setattr(camera3d, "_shake_pick", lambda _r, _s, axis, _i: (*shift, 0)[axis])
    orbits = [_effect(ORBIT, horizontal=h, vertical=v, distance=0.0) for h, v in turns]
    shake = _effect(SHAKE, amplitude=100.0, angle=0.0, interval=0.0)
    x, y, z = place
    # 欄は上が正
    view = _view(0, *orbits, shake, pos_x=float(x), pos_y=float(-y), pos_z=float(z))
    assert not view.blind
    basis = view.basis()
    assert _is_a_frame(basis)
    assert basis[0] == pytest.approx((right[0], 0.0, right[1]), abs=0.003)


def test_a_shake_straight_above_without_an_orbit_is_still_blind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # r17 の plain 同じ重なりでも、上を回していなければ AviUtl2 は何も描かなかった
    monkeypatch.setattr(camera3d, "_shake_pick", lambda _r, _s, axis, _i: (-64, 69, -78, 0)[axis])
    shake = _effect(SHAKE, amplitude=100.0, angle=0.0, interval=0.0)
    assert _view(0, shake, pos_x=-64.0, pos_y=-1000.0, pos_z=-78.0).blind


_LEANS = [
    digit * 10.0**power * sign
    for power in range(-18, -1)
    for digit in (1.0, 2.0, 5.0)
    for sign in (1.0, -1.0)
]


@pytest.mark.parametrize("size", [1.0, 25.0, 1000.0, 1e5])
def test_a_nearly_parallel_up_side_keeps_the_frame_square(size: float) -> None:
    # 上と前のずれを 1e-18 から 0.05 まで細かく刻む 壊れると、どこかの幅で組が直角でなくなる
    pick = random.Random(203)
    for lean in _LEANS:
        for _ in range(12):
            up = np.array([pick.gauss(0.0, 1.0) for _ in range(3)])
            up /= np.linalg.norm(up)
            aside = np.cross(up, [pick.gauss(0.0, 1.0) for _ in range(3)])
            aside /= np.linalg.norm(aside)
            ahead = (up + aside * lean) * size * pick.choice((1.0, -1.0))
            view = replace(
                _view(0, roll=pick.choice((0.0, 30.0))),
                eye=(0.0, 0.0, 0.0),
                target=(float(ahead[0]), float(ahead[1]), float(ahead[2])),
                up=(float(up[0]), float(up[1]), float(up[2])),
            )
            assert _is_a_frame(view.basis()), (lean, view)
            turned = camera3d._orbit_aviutl2(
                view, _effect(ORBIT, horizontal=20.0, vertical=40.0, distance=0.0).params, 0
            )
            assert _is_a_frame(turned.basis()), (lean, view)


@pytest.mark.parametrize("lean", [abs(lean) for lean in _LEANS])
def test_the_smallest_sideways_gap_still_decides_the_untouched_up_side(lean: float) -> None:
    # 壊れると、真上からわずかにずれたカメラの向きが変わる AviUtl2 は 0.01 画素（#664 の
    # o01〜o06）でも、割合で 1e-15（r4）でも、ずれた向きに画面の上を合わせて描いた
    view = _view(0, pos_x=lean * 1000.0, pos_y=1000.0, pos_z=0.0)
    assert not view.blind
    assert view.basis()[1] == pytest.approx((1.0, 0.0, 0.0), abs=0.06)


def test_a_small_gap_from_a_turned_up_side_is_not_parallel() -> None:
    # 壊れると、回した上でも 0.01 画素のずれを平行と見て、描く物を消す
    up = (0.0, 0.0, 1.0)
    view = replace(_view(0), eye=(0.01, 0.0, -1000.0), target=(0.0, 0.0, 0.0), up=up)
    assert not view.blind
    assert _is_a_frame(view.basis())
    assert abs(view.basis()[1][0]) == pytest.approx(1.0, abs=1e-4)
