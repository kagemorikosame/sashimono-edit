"""カメラ制御の光とカメラの動きの数式（#592 GL を使わない）

決まりは AviUtl2 に描かせて測った値（:mod:`sashimono.engine.lighting` の冒頭）
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from sashimono.core.model import AnimatedValue, Effect
from sashimono.effects import registry
from sashimono.effects.sources import CAMERA
from sashimono.engine.camera3d import CameraView, camera_view, plane_option
from sashimono.engine.lighting import gloss_of, scene_bloom, scene_lighting


def _effect(kind: str, **values: float | str | bool | tuple[float, ...]) -> Effect:
    definition = registry.get(kind)
    assert definition is not None
    params = definition.default_params()
    for name, value in values.items():
        params[name] = AnimatedValue(value) if isinstance(value, float) else value
    return Effect(kind=kind, params=params)


def test_no_lights_means_unlit() -> None:
    # 壊れると、カメラ制御を置いただけ（光源なし）で絵が暗くなる
    assert scene_lighting((), 0) is None
    assert scene_lighting((_effect("light_bloom"),), 0) is None


def test_the_unlit_floor_multiplies_without_ambient() -> None:
    # 2 つの 50 で 0.25（足すと 0 大きい方だけだと 0.5 AviUtl2 の 238 に合うのは掛ける形）
    lighting = scene_lighting(
        (_effect("light_directional", longitude=-45.0), _effect("light_directional")), 0
    )
    assert lighting is not None
    assert lighting.base == pytest.approx((0.25, 0.25, 0.25))


def test_ambient_light_replaces_the_floor() -> None:
    # 壊れると、環境光の色が光の当たらない所に出ない
    lighting = scene_lighting(
        (
            _effect("light_ambient", brightness=30.0, color=(0.0, 0.0, 1.0, 1.0)),
            _effect("light_directional"),
        ),
        0,
    )
    assert lighting is not None
    assert lighting.base == pytest.approx((0.0, 0.0, 0.3))


def test_directions_of_latitude_and_longitude() -> None:
    # 緯度は正で上から（Y 下向きの空間で Y が負の側） 経度は正で右から 壊れて符号が逆になると、
    # 光が反対側から当たり、上や右から照らしたつもりの板の下や左が明るくなる
    lighting = scene_lighting(
        (
            _effect("light_directional", latitude=90.0),
            _effect("light_directional", longitude=90.0),
        ),
        0,
    )
    assert lighting is not None
    above, right = lighting.lights
    assert above.towards == pytest.approx((0.0, -1.0, 0.0), abs=1e-9)
    assert right.towards == pytest.approx((1.0, 0.0, 0.0), abs=1e-9)


def test_decay_and_spot_cone() -> None:
    # 壊れると、スポットの照らす範囲や遠くの暗さが AviUtl2 とずれる
    lighting = scene_lighting(
        (_effect("light_spot", decay=20.0, range=15.0, blur=2.0, pos_y=100.0),), 0
    )
    assert lighting is not None
    (spot,) = lighting.lights
    # 減衰 20 で距離 256 のときに半分（1 / (1 + (256 × 400 / 102400)²)）
    assert 1.0 / (1.0 + (256.0 * spot.decay) ** 2) == pytest.approx(0.5)
    assert spot.cone_inner == pytest.approx(math.cos(math.radians(14.0)))
    assert spot.cone_outer == pytest.approx(math.cos(math.radians(16.0)))
    # 欄の Y は上向き 空間は下向き
    assert spot.position[1] == -100.0
    assert spot.shadow


@pytest.mark.parametrize("kind", ["light_point", "light_spot"])
def test_a_huge_saved_decay_is_held_to_the_range(kind: str) -> None:
    # 保存した作品の減衰はそのまま入るので、有限でも大きな値（1e200）を二乗すると
    # OverflowError でカメラのコマの描画ごと落ちる 欄の範囲（0〜100）に収めて描く（#653 の
    # CodeRabbit） 範囲の中の値は今までどおり
    normal = scene_lighting((_effect(kind, decay=20.0),), 0)
    assert normal is not None
    assert normal.lights[0].decay == pytest.approx(400.0 / 102400.0)
    huge = scene_lighting((_effect(kind, decay=1e200),), 0)
    assert huge is not None
    top = scene_lighting((_effect(kind, decay=100.0),), 0)
    assert top is not None
    assert huge.lights[0].decay == top.lights[0].decay


def test_point_lights_cast_no_shadow() -> None:
    # 壊れると、AviUtl2 に無い点光源の影が出る
    lighting = scene_lighting((_effect("light_point"),), 0)
    assert lighting is not None
    assert not lighting.lights[0].shadow


def test_bloom_and_gloss() -> None:
    # 壊れると、ブルームの強さや光沢度の既定が AviUtl2 と食い違う
    bloom = scene_bloom((_effect("light_bloom", strength=50.0, spread=100.0),), 0)
    assert bloom is not None
    assert (bloom.strength, bloom.spread) == (0.5, 100.0)
    assert scene_bloom((_effect("light_bloom", strength=0.0),), 0) is None
    assert gloss_of((), 0) == 70.0
    assert gloss_of((_effect("material_3d", gloss=20.0),), 0) == 20.0


def test_plane_option_defaults() -> None:
    # 壊れると、オプションを積んでいない板まで向きや裏面の扱いが変わる
    assert plane_option((), 0) == ("standard", False)
    option = _effect("camera_option", facing="yaw", cull=True)
    assert plane_option((option,), 0) == ("yaw", True)


def _view(*effects: Effect) -> CameraView:
    return camera_view(CAMERA.create().params, 0, (640, 360), effects)


def test_orbit_moves_the_camera_around_the_target() -> None:
    # 壊れると、目標中心回転でカメラが逆向きへ回るか、距離がずれる
    view = _view(_effect("camera_orbit", horizontal=90.0))
    # 水平 90 度で真右から目標を見る 距離は変わらない
    assert view.eye == pytest.approx((1024.0, 0.0, 0.0), abs=1e-6)
    closer = _view(_effect("camera_orbit", distance=-300.0))
    assert closer.eye == pytest.approx((0.0, 0.0, -724.0))
    above = _view(_effect("camera_orbit", vertical=30.0))
    # 垂直は正で上へ（Y 下向きの空間で Y が負）
    assert above.eye[1] < 0.0


@pytest.mark.parametrize(
    ("vertical", "eye"),
    [
        (90.0, (0.0, -1024.0, 0.0)),
        (180.0, (0.0, 0.0, 1024.0)),
        (270.0, (0.0, 1024.0, 0.0)),
        (360.0, (0.0, 0.0, -1024.0)),
        (-90.0, (0.0, 1024.0, 0.0)),
    ],
)
def test_the_vertical_orbit_goes_past_the_poles(vertical: float, eye: tuple[float, ...]) -> None:
    # 壊れると、垂直に 90 度を越えて回した値がどれも真上（真下）に止まり、180 度で反対側へ
    # 回らず 360 度で元へ戻らない キーフレームで回しても極で止まる（#653 の CodeRabbit）
    view = _view(_effect("camera_orbit", vertical=vertical))
    assert view.eye == pytest.approx(eye, abs=1e-6)
    # 真上・真下でもカメラの向きの組は崩れない
    rows = view.basis()
    assert np.isfinite(rows).all()
    assert rows @ rows.T == pytest.approx(np.eye(3), abs=1e-9)


def test_dolly_zoom_keeps_the_target_size() -> None:
    # 壊れると、目標サイズ固定視野角で目標の大きさが変わる
    plain = _view()
    zoomed = _view(_effect("camera_dolly_zoom", amount=30.0))
    before = plain.focal / float(np.linalg.norm(np.subtract(plain.target, plain.eye)))
    after = zoomed.focal / float(np.linalg.norm(np.subtract(zoomed.target, zoomed.eye)))
    assert after == pytest.approx(before)
    assert zoomed.fov > 30.0


def test_shake_is_bounded_and_repeatable() -> None:
    # 壊れると、手ぶれが振幅を超えて揺れるか、同じコマを描き直すたびに違う絵になる
    shake = _effect("camera_shake", amplitude=20.0, angle=5.0, interval=30.0)
    offsets = []
    for frame in range(120):
        view = camera_view(CAMERA.create().params, frame, (640, 360), (shake,))
        offsets.append((view.eye[0], view.eye[1], view.roll))
        again = camera_view(CAMERA.create().params, frame, (640, 360), (shake,))
        assert again == view
    values = np.array(offsets)
    assert np.abs(values[:, :2]).max() <= 20.0 + 1e-9
    assert np.abs(values[:, 2]).max() <= 5.0 + 1e-9
    # 振れ幅は振幅の 4 割ほど（AviUtl2 の 振幅 20 で標準偏差 10 と 7）
    assert 4.0 < values[:, 0].std() < 14.0
