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


def test_a_clear_model_casts_no_shadow(
    gl_context: OffscreenGLContext, white: MediaItem, tmp_path: Path
) -> None:
    # 不透明度 0 のモデルは影も落とさない 影が絵の濃さだけを見ると、見えないモデルの影が奥の板に
    # 落ちる（#654 の CodeRabbit）
    from sashimono.core.model import GeneratedSource
    from sashimono.effects.sources import MODEL
    from tests.engine.test_camera_render import _placed

    obj = tmp_path / "板.obj"
    obj.write_text(
        "v -1 -1 0\nv 1 -1 0\nv 1 1 0\nv -1 1 0\nvn 0 0 -1\nf 1//1 2//1 3//1 4//1\n",
        encoding="utf-8",
    )
    source = GeneratedSource(kind=MODEL.kind, params={**MODEL.default_params(), "file": str(obj)})

    def scene(opacity: float, shadow: bool) -> np.ndarray:
        camera = _with(
            _camera(), _effect("light_directional", brightness=50.0, longitude=30.0, shadow=shadow)
        )
        back = _object(white, scale=1000.0, pos_z=300.0)
        model = replace(
            _placed(Clip(timeline_start=0, duration=10, source=source), pos_z=-100.0),
            opacity=AnimatedValue(opacity),
        )
        return _render(gl_context, (white,), camera, back, model)

    # 影の付く場面で、見えるモデルは影を落とす（試験が影を見ている事の確かめ）
    lit, shaded = scene(1.0, False), scene(1.0, True)
    assert (np.abs(shaded - lit)[:, :, :3].max(axis=2) > 40).sum() > 50
    hidden_lit, hidden_shaded = scene(0.0, False), scene(0.0, True)
    assert (np.abs(hidden_shaded - hidden_lit)[:, :, :3].max(axis=2) > 40).sum() == 0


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


def test_a_strong_depth_blur_does_not_leave_a_sharp_picture(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 等倍・深度ぼけ 100・焦点 1024（既定のカメラ）・板の奥行き 100（カメラから 100 手前の所）
    # ぼけの半径は 3.66 × 100 × 924 / 100 で 3000 画素を超え、拾う半径（256）より大きい 重みに
    # 使う半径を抑えないと、届く重みがわずかで元の画素が 99% 残り、板がくっきり出る（#653 の Codex）
    near = _object(red, scale=15.0, pos_z=-924.0)
    sharp = _render(gl_context, (red,), _camera(), near)
    blurred = _render(gl_context, (red,), _camera(depth_blur=100.0), near)
    # 板（画面で約 60 画素）は、ぼけなければ真ん中が赤い ぼければ 512 画素の円へ広がって薄い
    assert _at(sharp, 160, 90)[0] > 200
    assert _at(blurred, 160, 90)[0] < 128


def test_depth_blur_reaches_a_cube_centred_on_the_focus(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 中心が焦点（既定のカメラで奥行き 1024）にある立方体でも、手前の面は焦点から外れてぼける
    # 中心の奥行きだけで半径を決めると 0 になり、深度ぼけそのものを飛ばす（#654 の CodeRabbit）
    def edge(blur: float) -> int:
        cube = _with(_object(red, scale=100.0), _effect("shape_cube_3d", size=60.0))
        seen = _render(gl_context, (red,), _camera(depth_blur=blur), cube)
        row = seen[90, :, 0]
        return int(((row > 20) & (row < 235)).sum())

    assert edge(100.0) > edge(0.0) + 6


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


def _transparent(gl_context: OffscreenGLContext, media: MediaItem, *clips: Clip) -> np.ndarray:
    """透明な背景の上に描いた絵（透明度まで見る）"""
    renderer = FrameRenderer(_project((media,), clips), context=gl_context)
    renderer.set_camera_view(True)
    try:
        return renderer.render(0, transparent=True).astype(np.int16)
    finally:
        renderer.close()


@pytest.mark.parametrize("far_off", [False, True])
def test_depth_blur_thins_the_inside_of_a_blurred_edge(
    gl_context: OffscreenGLContext, red: MediaItem, far_off: bool
) -> None:
    # 透明な背景の上でぼけた板の輪郭は、内側も外の透明な所の分だけ薄くなる 壊れると、届かない
    # 分を元の不透明な画素で埋め、輪郭の内側の透明度が 1 のまま残って段差になる 画面の外の
    # 手前に別の板（ぼけの半径の最大が 256）があっても同じ 壊れると、拾う点が中心から遠すぎて
    # 板のぼけが消えるか、重みが 1 を超えて透明度が 1 を超え、不透明度を下げても薄くならない
    # （#653 の CodeRabbit）
    camera = replace(_camera(depth_blur=20.0), opacity=AnimatedValue(0.5))
    clips: list[Clip] = [camera, _object(red, scale=200.0, pos_z=600.0)]
    if far_off:
        clips.append(_object(red, pos_x=5000.0, pos_z=-1000.0))
    seen = _transparent(gl_context, red, *clips)
    # 板（画面で約 50 画素）の輪郭（x=185）の 2 画素内側は、半分の不透明度の 128 より十分薄い
    assert seen[90, 183, 3] < 100
    # 板の中は不透明度 50% のまま（1 を超えた透明度を後へ渡さない）
    assert seen[90, 160, 3] <= 128 + 4
    assert seen[90, 160, 3] > 90
    # 外へもにじむ
    assert seen[90, 192, 3] > 10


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


def test_a_target_that_could_not_be_built_is_not_reused(
    gl_context: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 影の絵と深度ぼけ用の奥行きの描画先は、完成を確かめてから控える 壊れると、作れなかった後に
    # 前の影の品質へ戻すと放した名前を返し、深度ぼけ用の物は確かめずに作りかけを使い回して、同じ
    # 描画器では描き直せない（#653 の CodeRabbit）
    from OpenGL import GL

    from sashimono.engine.gpu import scene3d
    from sashimono.engine.gpu.glutil import ShaderError

    gl_context.make_current()
    scene = scene3d.DepthScene()
    real = scene3d._check_complete

    def broken() -> None:
        raise ShaderError("作れない")

    try:
        framebuffer, texture = scene._shadow_target(0, 256)
        monkeypatch.setattr(scene3d, "_check_complete", broken)
        with pytest.raises(ShaderError):
            scene._shadow_target(0, 512)
        # 前の大きさの物はまだ生きている
        assert scene._shadow_target(0, 256) == (framebuffer, texture)
        assert GL.glIsFramebuffer(framebuffer) and GL.glIsTexture(texture)
        # 放した名前は作りかけの物に使い回されうるので、中身が前の大きさのままかも見る
        GL.glBindTexture(GL.GL_TEXTURE_2D, texture)
        assert GL.glGetTexLevelParameteriv(GL.GL_TEXTURE_2D, 0, GL.GL_TEXTURE_WIDTH) == 256
        GL.glBindTexture(GL.GL_TEXTURE_2D, 0)
        scene._size = (64, 64)
        with pytest.raises(ShaderError):
            scene._prepare_soft()
        assert scene._soft_framebuffer == 0 and scene._soft == 0
        monkeypatch.setattr(scene3d, "_check_complete", real)
        scene._prepare_soft()
        assert GL.glIsFramebuffer(scene._soft_framebuffer)
    finally:
        scene.release()


def test_a_wide_spot_light_casts_a_shadow_at_its_edge(
    gl_context: OffscreenGLContext, white: MediaItem, red: MediaItem
) -> None:
    # 範囲 90 度のスポットは、光の軸から 80 度を越えた所にも光が届く 影の絵もそこまで写す
    # 壊れると、そこは影の絵の外になり、遮る物があっても明るいまま残る（#653 の CodeRabbit）
    # 光は画面の左寄り・手前から右へ向け、軸と直角に立てた板（カメラからは縁しか見えない）で
    # 奥の白い板への光を遮る
    def scene(shadow: bool, *, wall: bool = True) -> np.ndarray:
        spot = _effect(
            "light_spot",
            brightness=100.0,
            pos_x=-150.0,
            pos_z=-100.0,
            target_x=1000.0,
            target_z=-100.0,
            range=90.0,
            blur=0.0,
            shadow=shadow,
        )
        back = _object(white, scale=800.0)
        clips = [_with(_camera(), spot), back]
        if wall:
            clips.append(_object(red, scale=250.0, pos_x=-145.0, pos_z=-50.0, rotation_y=90.0))
        return _render(gl_context, (white, red), *clips)

    lit, shaded = scene(False), scene(True)
    # 奥の板の x = -140（画面の 20）は光の軸から 84 度 遮る板の向こうなので影になる
    assert _at(lit, 20, 90)[0] > 100
    assert _at(shaded, 20, 90)[0] < _at(lit, 20, 90)[0] / 2
    # 遮る物が無ければ、影を付けても明るいまま（分けた写し方の継ぎ目で自分に影を落とさない）
    open_air, unshaded = scene(True, wall=False), scene(False, wall=False)
    for x in (20, 40, 80, 160):
        assert abs(_at(open_air, x, 90)[0] - _at(unshaded, x, 90)[0]) <= 8


def test_a_cut_clip_keeps_its_camera_option(
    gl_context: OffscreenGLContext, red: MediaItem, white: MediaItem
) -> None:
    # 下の形で切り抜く物にも、カメラ制御オプションの向きを渡す 壊れると、カメラの方を向かせても
    # 切り抜いた板は斜めのまま細く写る（材質設定も同じ道で落ちる #653 の CodeRabbit）
    def width(*effects: Effect) -> int:
        cut = replace(_with(_object(red, scale=400.0), *effects), clip_to_below=True)
        seen = _render(gl_context, (red, white), _camera(pos_x=1000.0), _object(white), cut)
        return int((seen[90, :, 0] > 128).sum())

    slanted = width()
    facing = width(_effect("camera_option", facing="face"))
    # カメラから 1431 離れた 40 画素の板は、向かせると 40 × 1024 / 1431 = 28.6 画素に写る
    # 斜めのままなら cos 44 度の分だけ細い
    assert facing >= 27
    assert slanted < facing - 5


def test_finish_buffers_that_failed_to_rebuild_are_rebuilt_at_the_same_size(
    gl_context: OffscreenGLContext, monkeypatch: pytest.MonkeyPatch
) -> None:
    """仕上げの写し（``_copy_of``）とブルームの置き場（``_small``）の作り直しに 1 度失敗しても、
    同じ大きさでもう 1 度頼めば使える物になる

    失敗した物は大きさだけ新しく資源が無いまま残る 大きさだけで作り直しを省くと、後は黙って
    何も描かない（#653 の CodeRabbit）
    """
    from sashimono.engine.gpu import glutil
    from sashimono.engine.gpu.glutil import Framebuffer
    from sashimono.engine.gpu.post3d import _BLOOM_DOWN, SceneFinish

    plain = glutil.Framebuffer._build
    failing: list[int] = []

    def build(buffer: Framebuffer) -> None:
        if buffer.width in failing:
            raise glutil.ShaderError("作り直しに失敗した")
        plain(buffer)

    with gl_context:
        finish = SceneFinish()
        first = Framebuffer(8, 8)
        canvas = Framebuffer(256, 128)
        glow = Framebuffer(256, 128)
        try:
            # 前のコマの大きさで写しとブルームの置き場を作っておく
            finish.bloom(first, first.color, strength=1.0, spread=1.0, scale=1.0)
            monkeypatch.setattr(glutil.Framebuffer, "_build", build)
            failing[:] = [256]
            with pytest.raises(glutil.ShaderError):
                finish._copy_of(canvas)
            failing[:] = []
            assert finish._copy_of(canvas).handle != 0
            failing[:] = [256 // _BLOOM_DOWN]
            with pytest.raises(glutil.ShaderError):
                finish.bloom(canvas, glow.color, strength=1.0, spread=1.0, scale=1.0)
            failing[:] = []
            finish.bloom(canvas, glow.color, strength=1.0, spread=1.0, scale=1.0)
            assert finish._small and all(buffer.handle for buffer in finish._small)
        finally:
            for buffer in (first, canvas, glow):
                buffer.release()
            finish.release()
