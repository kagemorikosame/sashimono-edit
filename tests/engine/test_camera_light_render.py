"""カメラ制御の光・影・深度ぼけ・ブルーム・向きを描く（#592 GPU で描いて画素で比べる）

値の決まりは AviUtl2 に描かせて測った（:mod:`sashimono.engine.lighting` と
:mod:`sashimono.engine.gpu.post3d` の冒頭） ここでは向きと大小だけを確かめる
llvmpipe でも同じに出るよう、境目から離れた所の値と、数えた割合で比べる
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from sashimono.core.model import AnimatedValue, Clip, Effect, MediaItem
from sashimono.effects import registry
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.render import FrameRenderer
from tests.engine.test_camera_render import (
    _at,
    _camera,
    _flipped_group,
    _image,
    _object,
    _project,
    _render,
)


@pytest.fixture(scope="module")
def gl_context() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


@pytest.fixture
def red(tmp_path: Path) -> MediaItem:
    return _image(tmp_path, "赤.png", (255, 0, 0))


@pytest.fixture
def white(tmp_path: Path) -> MediaItem:
    return _image(tmp_path, "白.png", (255, 255, 255))


def _effect(kind: str, **values: float | str | bool) -> Effect:
    definition = registry.get(kind)
    assert definition is not None
    params = definition.default_params()
    for name, value in values.items():
        params[name] = AnimatedValue(value) if isinstance(value, float) else value
    return Effect(kind=kind, params=params)


def _with(clip: Clip, *effects: Effect) -> Clip:
    return replace(clip, effects=(*clip.effects, *effects))


def test_without_lights_the_colours_stay(gl_context: OffscreenGLContext, white: MediaItem) -> None:
    # 光源を 1 つも置かなければ光を当てない（AviUtl2 と同じ） 置いただけで暗くなると困る
    seen = _render(gl_context, (white,), _camera(), _object(white, scale=200.0))
    assert _at(seen, 160, 90)[0] >= 250


def test_ambient_light_scales_the_brightness(
    gl_context: OffscreenGLContext, white: MediaItem
) -> None:
    # 壊れると、環境光の明るさで .aup2 の作品が AviUtl2 より明るくか暗く出る
    camera = _with(_camera(), _effect("light_ambient", brightness=50.0))
    seen = _render(gl_context, (white,), camera, _object(white, scale=200.0))
    # キャンバスはリニアでも、光は sRGB の値に掛ける（AviUtl2 の 50 で 127）
    assert 120 <= _at(seen, 160, 90)[0] <= 135


def test_a_directional_light_darkens_tilted_planes(
    gl_context: OffscreenGLContext, white: MediaItem
) -> None:
    # 壊れると、傾けた板の陰影が付かないか、正面の板まで暗くなる
    camera = _with(_camera(), _effect("light_directional", brightness=50.0, shadow=False))
    front = _render(gl_context, (white,), camera, _object(white, scale=200.0))
    tilted = _render(gl_context, (white,), camera, _object(white, scale=200.0, rotation_y=60.0))
    # 正面は光の当たる量が最大、60 度傾けた板は cos 60 の分だけ暗い（AviUtl2 で 189）
    assert _at(front, 160, 90)[0] >= 245
    assert 175 <= _at(tilted, 160, 90)[0] <= 205


def test_the_longitude_turns_the_light_to_the_right(
    gl_context: OffscreenGLContext, white: MediaItem
) -> None:
    # 経度は正で右から当たる 右を向いた板（Y 軸回転が正 右端が奥）が明るくなる
    camera = _with(
        _camera(), _effect("light_directional", brightness=100.0, longitude=60.0, shadow=False)
    )
    right = _render(gl_context, (white,), camera, _object(white, scale=200.0, rotation_y=50.0))
    left = _render(gl_context, (white,), camera, _object(white, scale=200.0, rotation_y=-50.0))
    assert _at(right, 160, 90)[0] > _at(left, 160, 90)[0] + 40


def test_a_directional_light_casts_a_shadow(
    gl_context: OffscreenGLContext, white: MediaItem, red: MediaItem
) -> None:
    # 壊れると、影を付けた光源で影が落ちない（落ちる向きが逆なら左右が入れ替わる）
    def scene(shadow: bool) -> np.ndarray:
        camera = _with(
            _camera(),
            _effect("light_directional", brightness=50.0, longitude=20.0, shadow=shadow),
        )
        back = _object(white, scale=1000.0, pos_z=200.0)
        front = _object(red, pos_x=-30.0, pos_z=-100.0)
        return _render(gl_context, (white, red), camera, back, front)

    lit, shaded = scene(False), scene(True)
    # 光は右から 影は板の左へ落ちる（AviUtl2 で経度 20 の影が左へ伸びた）
    # 300 奥の板の上で 300 × tan 20 = 109 左 奥の板は 1024 / 1224 倍に写る
    x, y = round(160 + (-30 - 109) * 1024 / 1224), 90
    assert _at(shaded, x, y)[0] < _at(lit, x, y)[0] - 50
    # 影の外は変わらない
    assert abs(_at(shaded, 230, 40)[0] - _at(lit, 230, 40)[0]) <= 4


def test_cull_hides_the_back_side(gl_context: OffscreenGLContext, red: MediaItem) -> None:
    # 壊れると、裏面を表示しないを入れても裏を向いた板が見える
    back = _object(red, scale=200.0, rotation_y=150.0)
    shown = _render(gl_context, (red,), _camera(), back)
    option = _effect("camera_option", cull=True)
    hidden = _render(gl_context, (red,), _camera(), _with(back, option))
    assert _at(shown, 160, 90)[0] > 200
    assert _at(hidden, 160, 90)[0] < 10


def test_facing_the_camera_undoes_the_tilt(gl_context: OffscreenGLContext, red: MediaItem) -> None:
    # 壊れると、カメラの方を向かせた板が傾いたまま細く写る
    tilted = _object(red, scale=200.0, rotation_y=70.0)
    plain = _render(gl_context, (red,), _camera(), _object(red, scale=200.0))
    facing = _render(
        gl_context, (red,), _camera(), _with(tilted, _effect("camera_option", facing="face"))
    )
    # カメラの方を向けた板は、傾けていない板と同じ幅に写る
    assert abs(int((facing[90, :, 0] > 128).sum()) - int((plain[90, :, 0] > 128).sum())) <= 2


def test_depth_blur_softens_far_planes(gl_context: OffscreenGLContext, red: MediaItem) -> None:
    # 壊れると、深度ぼけを入れても奥の物がくっきりしたまま出る
    def edge(blur: float) -> int:
        far = _object(red, scale=200.0, pos_z=600.0)
        seen = _render(gl_context, (red,), _camera(depth_blur=blur), far)
        row = seen[90, :, 0]
        return int(((row > 20) & (row < 235)).sum())

    # 焦点（目標）から離れた板の縁は、ぼけて中間の濃さの画素が増える
    assert edge(20.0) > edge(0.0) + 6


def test_depth_blur_reaches_translucent_planes(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 前後を決める深さは不透明な所だけで作る それで半径を決めると、不透明度 99% 以下の
    # 板だけの場面でぼけが消える（ぼけ用の奥行きには半透明の所も入れる）
    def edge(blur: float) -> int:
        far = replace(_object(red, scale=200.0, pos_z=600.0), opacity=AnimatedValue(0.5))
        seen = _render(gl_context, (red,), _camera(depth_blur=blur), far)
        row = seen[90, :, 0]
        # 黒の上の半分の赤は 128 前後 ぼけた縁はそれより暗い所が増える
        return int(((row > 15) & (row < 110)).sum())

    assert edge(20.0) > edge(0.0) + 6


def test_bloom_spreads_light_outside(gl_context: OffscreenGLContext, white: MediaItem) -> None:
    # 壊れると、ライトブルームを積んでも明るい所がにじまない
    camera = _with(_camera(), _effect("light_directional", brightness=50.0, shadow=False))
    plain = _render(gl_context, (white,), camera, _object(white))
    bloomed = _render(gl_context, (white,), _with(camera, _effect("light_bloom")), _object(white))
    # 照り返しで 1 を超えた白い板（40 画素）の外 10 画素の所が明るくなる
    assert _at(bloomed, 160 + 30, 90)[0] > _at(plain, 160 + 30, 90)[0] + 20


def test_bloom_needs_light_over_one(
    gl_context: OffscreenGLContext, white: MediaItem, red: MediaItem
) -> None:
    # AviUtl2 では光源の無い板と、光を当てても 1 を超えない板（赤）はにじまなかった
    bloom = _effect("light_bloom")
    unlit = _render(gl_context, (white,), _with(_camera(), bloom), _object(white))
    assert _at(unlit, 160 + 30, 90)[0] < 5
    light = _effect("light_directional", brightness=50.0, shadow=False)
    dim = _render(gl_context, (red,), _with(_camera(), light, bloom), _object(red))
    assert _at(dim, 160 + 30, 90)[0] < 5


def test_bloom_keeps_the_alpha_within_one(gl_context: OffscreenGLContext, white: MediaItem) -> None:
    # にじみの透明度まで足すと 1 を超えた透明度が残り、カメラ制御の不透明度を 25% に
    # しても板が薄くならない
    camera = _with(
        _camera(),
        _effect("light_directional", brightness=50.0, shadow=False),
        _effect("light_bloom"),
    )
    camera = replace(camera, opacity=AnimatedValue(0.25))
    renderer = FrameRenderer(_project((white,), (camera, _object(white))), context=gl_context)
    renderer.set_camera_view(True)
    try:
        seen = renderer.render(0, transparent=True).astype(np.int16)
    finally:
        renderer.close()
    assert abs(int(seen[90, 160, 3]) - 64) <= 6
    # 板の外のにじみも薄くなる
    assert seen[90, 160 + 30, 3] < 40


def test_planes_larger_than_the_screen_are_not_cut(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 画面より大きな板を奥へ置くと、画面に収まる大きさで写る 合成先の端で切れると細くなる
    huge = _object(red, scale=1200.0, pos_z=2048.0)
    seen = _render(gl_context, (red,), _camera(), huge)
    width = int((seen[90, :, 0] > 128).sum())
    # 480 画素の板を 1024 / 3072 倍で撮ると 160 画素
    assert 150 <= width <= 170


def test_cull_keeps_a_picture_flipped_by_its_group(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # グループ制御の左右反転は板の置き方に入る 四隅の並びが裏返ったまま表の向きを決めると、
    # 反転しただけの正面の板が裏を向いたことになり、裏面を表示しないで消える
    option = _effect("camera_option", cull=True)
    child = _with(_object(red, scale=200.0, pos_x=40.0), option)
    flat = _render(gl_context, (red,), None, _flipped_group(), child)
    seen = _render(gl_context, (red,), _camera(), _flipped_group(), child)
    assert _at(flat, 120, 90)[0] > 200
    assert _at(seen, 120, 90)[0] > 200
