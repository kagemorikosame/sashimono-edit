"""カメラ制御の数式（#592） 板の置き方とカメラの写し方

数はどれも AviUtl2 v2.1.6a に描かせた絵から決めた（``.work/aviutl-592`` の probe1〜3）
"""

from __future__ import annotations

import math
from dataclasses import replace

import numpy as np
import pytest

from sashimono.core.model import AnimatedValue, Effect
from sashimono.effects import registry
from sashimono.effects.sources import CAMERA
from sashimono.engine.camera3d import FAR, CameraView, camera_view, flat_effects, plane_pose
from sashimono.engine.gpu.projection import CAMERA_DISTANCE

_SIZE = (640, 360)


def _transform(*, fixed: bool = True, **values: float | str | bool) -> Effect:
    transform = registry.get("transform")
    assert transform is not None
    effect = transform.create(**values)
    return Effect(kind=effect.kind, params=effect.params, fixed=fixed)


def _camera(**values: float) -> CameraView:
    params = dict(CAMERA.create().params)
    params.update({name: AnimatedValue(value) for name, value in values.items()})
    return camera_view(params, 0, _SIZE)


def _point(pose: np.ndarray, x: float, y: float) -> np.ndarray:
    placed: np.ndarray = (pose @ np.array([x, y, 0.0, 1.0]))[:3]
    return placed


def test_the_default_camera_matches_the_flat_depth() -> None:
    # 変形の Z だけで奥へ置いた板と、既定のカメラで撮った板は同じ大きさになる
    view = _camera()
    assert view.focal == CAMERA_DISTANCE
    shown = view.project((100.0, 0.0, 300.0))
    assert shown is not None
    assert shown[0] - _SIZE[0] / 2 == pytest.approx(100.0 * 1024.0 / 1324.0)


def test_fov_is_the_vertical_angle_of_the_screen() -> None:
    # 視野角 60 で、画面の高さの半分が tan(30 度) の所に来る（probe1 c13）
    view = _camera(fov=60.0)
    assert view.focal == pytest.approx(180.0 / math.tan(math.radians(30.0)))


def test_roll_turns_the_picture_clockwise() -> None:
    # 傾き 30 で、右に置いた板は右下へ回る（probe1 c15 画面の Y は下が正）
    shown = _camera(roll=30.0).project((100.0, 0.0, 0.0))
    assert shown is not None
    assert shown[0] > _SIZE[0] / 2 and shown[1] > _SIZE[1] / 2


def test_camera_y_is_up_positive() -> None:
    # カメラを上へ動かすと、絵は下へずれる（数の欄はほかの Y と同じく上が正）
    shown = _camera(pos_y=100.0, target_y=100.0).project((0.0, 0.0, 0.0))
    assert shown is not None
    assert shown[1] > _SIZE[1] / 2


def test_behind_the_camera_is_not_shown() -> None:
    # 後ろの点を写すと、カメラの後ろの物が上下左右を返して画面に出る
    assert _camera().project((0.0, 0.0, -2000.0)) is None


def test_only_fixed_transforms_place_the_plane() -> None:
    # 利用者が足した変形は絵の中の動きとして残す 固定の物だけを板の置き方へ回す
    own = _transform(fixed=False, pos_x=10.0)
    fixed = _transform(pos_x=20.0)
    flat, placing = flat_effects((own, fixed))
    assert flat == (own,)
    assert placing == (fixed,)


def test_a_disabled_transform_does_not_place() -> None:
    # 無効にした変形で置くと、無効にしても板が動いたままで外した絵が見られない
    from dataclasses import replace

    fixed = replace(_transform(pos_x=20.0), enabled=False)
    flat, placing = flat_effects((fixed,))
    assert flat == () and placing == ()


def test_position_is_up_positive_and_depth_goes_away() -> None:
    # Y の符号を返し忘れると、上へ置いた物が下へ出る（ほかの Y と同じく上が正）
    pose = plane_pose((_transform(pos_x=10.0, pos_y=20.0, pos_z=30.0),), 0)
    assert _point(pose, 0.0, 0.0) == pytest.approx([10.0, -20.0, 30.0])


def test_the_tilt_order_of_aviutl2_is_y_first() -> None:
    # 3 軸とも 30 度の四角は、Y → X の順に傾けたときだけ AviUtl2 と画素まで重なった（probe3 e03）
    ours = plane_pose((_transform(rotation_x=30.0, rotation_y=30.0),), 0)
    theirs = plane_pose((_transform(rotation_x=30.0, rotation_y=30.0, manner="aviutl"),), 0)
    corner = (50.0, 50.0)
    assert not np.allclose(_point(ours, *corner), _point(theirs, *corner))
    # 片方の軸だけなら順は関係ない
    one = plane_pose((_transform(rotation_x=30.0),), 0)
    other = plane_pose((_transform(rotation_x=30.0, manner="aviutl"),), 0)
    assert np.allclose(one, other)


def test_the_centre_moves_onto_the_position_when_asked() -> None:
    # AviUtl2 の中心 X 50 は、回さなくても四角を 50 画素左へ寄せた（probe3 e14）
    box = (-50.0, -50.0, 50.0, 50.0)
    pose = plane_pose(
        (_transform(anchor_x=50.0, pivot_h="center", pivot_v="middle", move_to_pivot=True),),
        0,
        box,
    )
    assert _point(pose, 0.0, 0.0) == pytest.approx([-50.0, 0.0, 0.0])


def test_the_centre_z_brings_the_plane_forward() -> None:
    # 中心 Z 100 の点を位置の Z へ置く 板そのものは 100 だけ手前に来る（probe3 e04）
    box = (-50.0, -50.0, 50.0, 50.0)
    pose = plane_pose(
        (_transform(anchor_z=100.0, pivot_h="center", pivot_v="middle", move_to_pivot=True),),
        0,
        box,
    )
    assert _point(pose, 0.0, 0.0) == pytest.approx([0.0, 0.0, -100.0])


def test_the_scale_does_not_move_a_plane_with_a_centre_z() -> None:
    # 中心 Z 100・拡大率 50 の板（回さない 中心へ寄せない）は、カメラを通さない絵と同じく奥行きを
    # 変えない 立体の奥行きの拡大を板にも掛けると、支点の奥行きまで縮んで 50 奥へずれ、既定の
    # カメラでも小さく写る（#654 の CodeRabbit） 立体は奥行きも拡大率どおりに縮む
    placing = (_transform(anchor_z=100.0, scale=50.0),)
    assert _point(plane_pose(placing, 0), 0.0, 0.0)[2] == pytest.approx(0.0)
    solid = plane_pose(placing, 0, solid=True)
    assert solid[2, 2] == pytest.approx(0.5)
    assert plane_pose(placing, 0)[2, 2] == pytest.approx(1.0)


def test_groups_wrap_the_clip_from_outside() -> None:
    # 1 つ目がクリップ自身、後ろがグループ制御 グループの回転はクリップの位置ごと回す
    pose = plane_pose((_transform(pos_x=100.0), _transform(rotation=90.0)), 0)
    moved = _point(pose, 0.0, 0.0)
    assert moved[0] == pytest.approx(0.0, abs=1e-9)
    assert abs(moved[1]) == pytest.approx(100.0)


@pytest.mark.parametrize("height", [-1024.0, 1024.0])
def test_an_upright_plane_faces_a_camera_right_above_or_below(height: float) -> None:
    # 壊れると、縦横方向のみでカメラの方を向かせた板が、真上か真下のカメラでは向きを決められずに
    # 寝たまま残り、カメラには線にしか映らず絵が消える（#653 の CodeRabbit）
    from sashimono.engine.camera3d import facing_turn

    view = CameraView(
        eye=(0.0, height, 0.0),
        target=(0.0, 0.0, 0.0),
        roll=0.0,
        fov=0.0,
        width=float(_SIZE[0]),
        height=float(_SIZE[1]),
    )
    turn = facing_turn("upright", view, np.zeros(3))
    # 板の奥（3 列目）はカメラから板への向き 右と下はそれに直交する
    forward = -np.asarray(view.eye) / abs(height)
    assert turn[:, 2] == pytest.approx(forward)
    assert turn.T @ turn == pytest.approx(np.eye(3), abs=1e-9)


def _aviutl(eye: tuple[float, float, float], **values: float) -> CameraView:
    """.aup2 から読んだカメラ（効き方が AviUtl2） ``eye`` は AviUtl2 の座標（Y は下が正）"""
    params = dict(CAMERA.create().params)
    params.update({"manner": "aviutl2", "pos_x": AnimatedValue(eye[0])})
    params["pos_y"] = AnimatedValue(-eye[1])
    params["pos_z"] = AnimatedValue(eye[2])
    params.update({name: AnimatedValue(value) for name, value in values.items()})
    return camera_view(params, 0, _SIZE)


@pytest.mark.parametrize(
    "eye",
    [
        (0.0, 0.01, 0.0),  # c04
        (0.0, -0.01, 0.0),  # c05
        (0.0, 1.0, 0.0),  # c10
        (0.0, 10000.0, 0.0),  # g03
    ],
)
def test_aviutl2_shows_nothing_when_looking_straight_up_or_down(
    eye: tuple[float, float, float],
) -> None:
    # 壊れると、.aup2 の作品で真上か真下をちょうど向いたコマに、AviUtl2 が描かない絵が出る
    # （#664 の見本 r04 は 30 コマのうち 29 コマがそう 箱の見本では面が 1 色で画面を埋めた）
    assert _aviutl(eye).blind
    # 標準の効き方は今までどおり描く（作った作品の見た目を変えない）
    native = replace(_aviutl(eye), manner="native")
    assert not native.blind


@pytest.mark.parametrize(
    "eye",
    [
        (0.01, 100.0, 0.0),  # t01 横へ 0.01 ずれれば描く
        (0.0, 100.0, 0.01),  # t05
        (0.01, 1_000_000.0, 0.0),  # g02 割合で 1e-8 でも描く
        (0.0, 0.0, 0.0),  # c00 ちょうど重なれば奥を向いて描く
        (0.0, 0.0, -100.0),  # c03
    ],
)
def test_aviutl2_shows_the_picture_when_off_the_vertical(eye: tuple[float, float, float]) -> None:
    # 壊れると、真上の近くや目標と重なるコマまで消える
    assert not _aviutl(eye).blind


def test_a_shaking_camera_still_shows_the_picture() -> None:
    # AviUtl2 は真上を向いても手ぶれの振幅があれば描き（#664 の k01）、
    # 角度だけでは描かなかった（k02）
    from sashimono.effects.space import SHAKE

    def shaken(amplitude: float, angle: float) -> CameraView:
        params = dict(CAMERA.create().params)
        params.update(manner="aviutl2", pos_y=AnimatedValue(-100.0), pos_z=AnimatedValue(0.0))
        definition = registry.get(SHAKE)
        assert definition is not None
        shake = definition.create(amplitude=amplitude, angle=angle)
        return camera_view(params, 0, _SIZE, (shake,))

    assert not shaken(5.0, 0.0).blind
    assert shaken(0.0, 1.0).blind


@pytest.mark.parametrize(
    ("eye", "mark", "seen"),
    [
        # AviUtl2 の座標の カメラ・面の印・AviUtl2 が描いた印の中心（視野角 60 #664 の o01〜o07）
        # o08 は描いた印の画素の中心が印の真ん中から 50 画素ほど離れていて、
        # 点で比べられないので外した
        ((0.01, 100.0, 0.0), (150.0, -290.0, 150.0), (439.0, 60.0)),
        ((-0.01, 100.0, 0.0), (150.0, -290.0, 150.0), (200.0, 299.0)),
        ((0.0, 100.0, 0.01), (150.0, -290.0, 150.0), (200.0, 60.0)),
        ((0.0, 100.0, -0.01), (150.0, -290.0, 150.0), (439.0, 299.0)),
        ((0.01, -100.0, 0.0), (150.0, 290.0, 150.0), (439.0, 299.0)),
        ((0.0, -100.0, -0.01), (150.0, 290.0, 150.0), (439.0, 60.0)),
        ((10.0, 100.0, 0.0), (150.0, -290.0, 150.0), (445.0, 31.0)),
    ],
)
def test_near_the_vertical_aviutl2_keeps_the_up_side(
    eye: tuple[float, float, float],
    mark: tuple[float, float, float],
    seen: tuple[float, float],
) -> None:
    # 壊れると、真上の少し手前で画面が 90 度か 180 度回る（上を選び直すと o01 の印が
    # 右上ではなく左上に出た） AviUtl2 は横へ 0.01 しかずれなくても、ずれた向きを上に合わせた
    point = _aviutl(eye, fov=60.0).project(mark)
    assert point is not None
    # 印は 1 辺 60 の四角で、描いた画素の中心は遠近で中心の点から少しずれる
    assert point == pytest.approx(seen, abs=4.0)


def test_turning_a_camera_above_the_target_sideways_keeps_it_above() -> None:
    # 壊れると、真上のカメラを目標中心回転で横に回しただけで cos(90 度) の端数だけ横へずれ、
    # AviUtl2 が何も描かないコマ（#664 の k06 k07）に絵が出る
    from sashimono.effects.space import ORBIT

    definition = registry.get(ORBIT)
    assert definition is not None
    params = dict(CAMERA.create().params)
    params.update(manner="aviutl2", pos_y=AnimatedValue(-100.0), pos_z=AnimatedValue(0.0))
    orbit = definition.create(horizontal=30.0, vertical=0.0, distance=50.0)
    view = camera_view(params, 0, _SIZE, (orbit,))
    assert view.eye == (0.0, 150.0, 0.0)
    assert view.blind


@pytest.mark.parametrize(
    ("fov", "hidden", "shown"),
    [
        # AviUtl2 が写さなかった距離と写した距離（#664 の r13 r14 画面までの距離の 1/20 の前後）
        (0.0, 51.15, 51.25),
        (60.0, 15.55, 15.6),
        (90.0, 8.9, 9.0),
    ],
)
def test_aviutl2_does_not_show_what_is_too_close(fov: float, hidden: float, shown: float) -> None:
    # 壊れると、.aup2 の作品でカメラのすぐ前を通る物が、AviUtl2 では消えるのに大きく写る
    def seen(distance: float) -> bool:
        return _aviutl((0.0, 0.0, -distance), fov=fov).project((0.0, 0.0, 0.0)) is not None

    assert not seen(hidden)
    assert seen(shown)
    # 標準の効き方は今までどおり 1 画素の所まで写す
    native = replace(_aviutl((0.0, 0.0, -hidden), fov=fov), manner="native")
    assert native.project((0.0, 0.0, 0.0)) is not None


@pytest.mark.parametrize(
    ("eye_x", "target_x", "ahead"),
    [
        # 0 の周りの端数は残り、端数の向きを見る（#664 の r10 sx_0_100 は +X の面）
        (-1.4210854715202004e-14, 0.0, False),
        # 10 の周りの端数は単精度で消え、重なったときと同じ奥を見る（sx_10_110 など 7 本）
        (10.0 - 1.4210854715202004e-14, 10.0, True),
        (100.0 + 1.4210854715202004e-14, 100.0, True),
    ],
)
def test_aviutl2_aims_with_single_precision(eye_x: float, target_x: float, ahead: bool) -> None:
    # 壊れると、.aup2 の 回転 でカメラが目標に戻るコマで、AviUtl2 と違う面を写す
    view = replace(_aviutl((eye_x, 0.0, 0.0)), target=(target_x, 0.0, 0.0))
    forward = view.basis()[2]
    assert bool(abs(forward[2] - 1.0) < 1e-12) is ahead


def test_turning_a_made_camera_above_the_target_keeps_its_old_look() -> None:
    # 壊れると、作った作品の真上のカメラを目標中心回転で 2 度回したときの行き先が変わる
    # （前は横に回した経度が次の回転へ残った PR #670 の CodeRabbit の指摘）
    from sashimono.effects.space import ORBIT

    definition = registry.get(ORBIT)
    assert definition is not None
    params = dict(CAMERA.create().params)
    params.update(pos_y=AnimatedValue(-100.0), pos_z=AnimatedValue(0.0))
    first = definition.create(horizontal=90.0, vertical=0.0, distance=0.0)
    second = definition.create(horizontal=0.0, vertical=45.0, distance=0.0)
    view = camera_view(params, 0, _SIZE, (first, second))
    assert view.eye == pytest.approx((-70.71, 70.71, 0.0), abs=0.01)


@pytest.mark.parametrize("fov", [0.01, 1e-6])
def test_a_very_narrow_aviutl2_camera_keeps_a_depth_range(fov: float) -> None:
    # 壊れると、視野角がとても狭いと近い側の限りが遠い側の限りを越え、奥行きの区間が裏返って
    # 何も写らない（PR #670 の CodeRabbit の指摘） AviUtl2 の位置は ±100000 で止まるので、
    # カメラから届く物は遠くても約 35 万 それより先に近い側の限りを置いても写る物は変わらない
    view = replace(_aviutl((0.0, 0.0, -1000.0)), fov=fov, height=4320.0)
    assert view.near < FAR
    matrix = view.clip_matrix()
    assert np.isfinite(matrix).all()


def test_an_aviutl2_camera_beyond_single_precision_keeps_a_direction() -> None:
    # 壊れると、単精度に入らない位置（.exo の 40 桁の値）で向きが無限になり、画素の座標が
    # 数でなくなる
    # （PR #670 の CodeRabbit の指摘） 単精度の上限へ寄せると、位置と目標が重なって向きを失う
    view = replace(_aviutl((0.0, 0.0, -1e39)), target=(0.0, 0.0, -2e39))
    assert np.isfinite(view.basis()).all()
    assert view.basis()[2] == pytest.approx((0.0, 0.0, -1.0))


@pytest.mark.parametrize(("fov", "ahead"), [(0.01, 10.0), (0.01, -5.0), (60.0, 0.5), (0.0, 30.0)])
def test_a_shot_is_put_back_where_the_scene_can_draw_it(fov: float, ahead: float) -> None:
    # 壊れると、近い面をまたいで撮った立体の絵を戻すとき、視野角がとても狭いと画面までの距離が
    # 遠い側の限りを越え、撮った絵が丸ごと消える（PR #670 の CodeRabbit の指摘）
    view = replace(_aviutl((0.0, 0.0, -1000.0)), fov=fov)
    depth = view.shot_depth(ahead)
    assert view.near < depth < FAR


def test_a_made_camera_puts_a_shot_back_as_before() -> None:
    # 壊れると、作った作品で撮った物を戻す奥行きが変わり、ほかの板との前後が入れ替わる
    view = _camera()
    assert view.shot_depth(300.0) == 300.0
    assert view.shot_depth(0.5) == view.focal
