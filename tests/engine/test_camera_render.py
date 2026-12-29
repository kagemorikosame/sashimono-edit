"""カメラ制御を描く（#592 GPU で描いて画素で比べる）

比べる相手は、同じ置き方をカメラ制御なしで平らに描いた絵 既定のカメラは平らな遠近
（距離 1024）と同じ所から見るので、置いただけでは絵が変わらない AviUtl2 との突き合わせは
PR に表で書く（実物の絵はリポジトリに入れない）
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from sashimono.core.commands import AddClip, AddMedia, AddScene, AddTrack, InScene, new_scene
from sashimono.core.commands.fixed import TRANSFORM_EFFECT_KIND, with_fixed_items
from sashimono.core.model import (
    CAMERA_LAYERS,
    FILTER_KIND,
    GROUP_AS_ONE,
    GROUP_KIND,
    GROUP_LAYERS,
    AnimatedValue,
    Clip,
    Effect,
    GeneratedSource,
    Keyframe,
    MediaItem,
    ParamValue,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
)
from sashimono.core.projection import MAX_SCENE_DEPTH
from sashimono.core.timebase import FrameRate
from sashimono.effects import registry
from sashimono.effects.sources import CAMERA, FRAMEBUFFER, PREVIOUS_OBJECT, TRANSITION
from sashimono.engine.camera3d import CameraView, camera_view
from sashimono.engine.decode import probe_media
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.render import FrameRenderer

SETTINGS = ProjectSettings(width=320, height=180, frame_rate=FrameRate(30))


@pytest.fixture(scope="module")
def gl_context() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


def _image(tmp_path: Path, name: str, colour: tuple[int, int, int]) -> MediaItem:
    from PySide6.QtGui import QImage

    pixels = np.zeros((40, 40, 4), dtype=np.uint8)
    pixels[:, :] = (*colour, 255)
    data = np.ascontiguousarray(pixels)
    image = QImage(data.tobytes(), 40, 40, 40 * 4, QImage.Format.Format_RGBA8888)
    path = tmp_path / name
    assert image.save(str(path))
    return probe_media(path)


@pytest.fixture
def red(tmp_path: Path) -> MediaItem:
    return _image(tmp_path, "赤.png", (255, 0, 0))


@pytest.fixture
def green(tmp_path: Path) -> MediaItem:
    return _image(tmp_path, "緑.png", (0, 255, 0))


def _placed(clip: Clip, **values: float | str) -> Clip:
    clip = with_fixed_items(clip, picture=True)
    effects = []
    for effect in clip.effects:
        if effect.fixed and effect.kind == TRANSFORM_EFFECT_KIND:
            for name, value in values.items():
                effect = effect.with_param(
                    name, value if isinstance(value, str) else AnimatedValue(value)
                )
        effects.append(effect)
    return replace(clip, effects=tuple(effects))


def _object(media: MediaItem, **values: float | str) -> Clip:
    return _placed(
        Clip(timeline_start=0, duration=10, media_id=media.id, native_size=True), **values
    )


def _camera(layers: int = 0, **values: float | str) -> Clip:
    source = CAMERA.create()
    source = source.with_param(CAMERA_LAYERS, layers)
    for name, value in values.items():
        source = source.with_param(name, value if isinstance(value, str) else AnimatedValue(value))
    return Clip(timeline_start=0, duration=10, source=source)


def _project(
    media: tuple[MediaItem, ...],
    clips: tuple[Clip | None, ...],
    muted: frozenset[int] = frozenset(),
) -> Project:
    project = Project.create(SETTINGS)
    for item in media:
        project = AddMedia(item).apply(project)
    for index, clip in enumerate(clips):
        track = Track(kind=TrackKind.VIDEO, name=f"V{index + 1}", muted=index in muted)
        project = AddTrack(track).apply(project)
        if clip is not None:
            project = AddClip(track.id, clip).apply(project)
    return project


def _render(
    context: OffscreenGLContext,
    media: tuple[MediaItem, ...],
    *clips: Clip | None,
    camera_view: bool = True,
    muted: frozenset[int] = frozenset(),
    frame: int = 0,
) -> np.ndarray:
    return _draw(context, _project(media, clips, muted), camera_view=camera_view, frame=frame)


def _draw(
    context: OffscreenGLContext, project: Project, *, camera_view: bool = True, frame: int = 0
) -> np.ndarray:
    renderer = FrameRenderer(project, context=context)
    renderer.set_camera_view(camera_view)
    try:
        return renderer.render(frame).astype(np.int16)
    finally:
        renderer.close()


def _same(first: np.ndarray, second: np.ndarray) -> None:
    difference = np.abs(first - second)
    assert (difference > 8).mean() < 0.003, "カメラで撮った絵と平らに描いた絵が違う"
    assert first[:, :, :3].max() > 100, "何も描かれていない"


def _at(picture: np.ndarray, x: int, y: int) -> tuple[int, int, int]:
    """作品の画素（左上が原点 Y 下向き）の色"""
    r, g, b = picture[y, x, :3]
    return int(r), int(g), int(b)


def test_the_default_camera_shows_the_flat_picture(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # カメラ制御を置いただけで絵が変わると、何を変えたのか分からない
    flat = _render(gl_context, (red,), _object(red, pos_x=40.0, pos_z=200.0))
    seen = _render(gl_context, (red,), _camera(), _object(red, pos_x=40.0, pos_z=200.0))
    _same(seen, flat)


def test_depth_decides_what_is_in_front(
    gl_context: OffscreenGLContext, red: MediaItem, green: MediaItem
) -> None:
    # 後のレイヤーの緑を奥へ置くと、前のレイヤーの赤が手前に出る（平らな重ねでは緑が上）
    flat = _render(gl_context, (red, green), _object(red), _object(green, pos_z=100.0))
    assert _at(flat, 160, 90)[1] > 200
    seen = _render(gl_context, (red, green), _camera(), _object(red), _object(green, pos_z=100.0))
    assert _at(seen, 160, 90)[0] > 200 and _at(seen, 160, 90)[1] < 50


def test_the_same_depth_follows_the_layer_order_by_default(
    gl_context: OffscreenGLContext, red: MediaItem, green: MediaItem
) -> None:
    # 既定は Sashimono の決まり（後のレイヤーが前）
    seen = _render(gl_context, (red, green), _camera(), _object(red), _object(green))
    assert _at(seen, 160, 90)[1] > 200 and _at(seen, 160, 90)[0] < 50


def test_the_same_depth_can_mix_like_aviutl2(
    gl_context: OffscreenGLContext, red: MediaItem, green: MediaItem
) -> None:
    # .aup2 から読んだ物は AviUtl2 と同じく半分ずつ混ぜる（probe1 c47 で (128, 128, 0)）
    seen = _render(gl_context, (red, green), _camera(manner="aviutl"), _object(red), _object(green))
    r, g, _ = _at(seen, 160, 90)
    assert abs(r - 128) <= 3 and abs(g - 128) <= 3


def test_layers_outside_the_reach_are_drawn_flat(
    gl_context: OffscreenGLContext, red: MediaItem, green: MediaItem
) -> None:
    # 対象 1 のカメラは赤だけを撮る 緑は範囲の外なので、奥へ置いても平らな重ねで上に出る
    seen = _render(
        gl_context,
        (red, green),
        _camera(layers=1),
        _object(red),
        _object(green, pos_z=100.0),
    )
    assert _at(seen, 160, 90)[1] > 200


def test_the_front_view_ignores_the_camera(gl_context: OffscreenGLContext, red: MediaItem) -> None:
    # プレビューの「正面から見た絵」はカメラを無いものとして描く 動かしたカメラで見失った物を探す
    moved = _camera(pos_x=300.0, target_x=300.0)
    flat = _render(gl_context, (red,), _object(red))
    front = _render(gl_context, (red,), moved, _object(red), camera_view=False)
    seen = _render(gl_context, (red,), moved, _object(red))
    _same(front, flat)
    assert _at(seen, 160, 90)[0] < 50


def test_moving_the_camera_moves_the_picture_the_other_way(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # カメラを右へ 100 動かすと、絵は左へ 100 ずれる（同じ奥行きの平らな向き）
    seen = _render(gl_context, (red,), _camera(pos_x=100.0, target_x=100.0), _object(red))
    flat = _render(gl_context, (red,), _object(red, pos_x=-100.0))
    _same(seen, flat)


# --- いつもの重ねと同じ条件をカメラの板でも守る（PR #650 のレビュー） ---


def _group(as_one: bool = False, **values: float | str) -> Clip:
    source = GeneratedSource(kind=GROUP_KIND, params={GROUP_LAYERS: 0, GROUP_AS_ONE: as_one})
    return _placed(Clip(timeline_start=0, duration=10, source=source), **values)


def test_a_muted_group_does_not_move_what_the_camera_shoots(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # ミュートしたグループ制御はいつもの重ねでは効かない カメラの中でだけ効くと、
    # カメラを置いただけで絵が右へずれる
    flat = _render(gl_context, (red,), None, _group(pos_x=80.0), _object(red), muted=frozenset({1}))
    seen = _render(
        gl_context, (red,), _camera(), _group(pos_x=80.0), _object(red), muted=frozenset({1})
    )
    _same(seen, flat)


def test_a_muted_camera_hands_the_picture_to_the_camera_below(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 手前のミュートしたカメラを選ぶと、奥の動かしたカメラも撮らず、絵が平らなまま真ん中に出る
    moved = _camera(pos_x=100.0, target_x=100.0)
    seen = _render(gl_context, (red,), moved, _camera(), _object(red), muted=frozenset({1}))
    alone = _render(gl_context, (red,), moved, None, _object(red))
    _same(seen, alone)
    assert _at(seen, 160, 90)[0] < 50


def test_an_as_one_group_is_one_plane_and_is_not_drawn_again(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 受け持つ物を別に撮ると、外の重ねでグループがもう 1 度描き、絵が 2 枚出る
    flat = _render(gl_context, (red,), None, _group(as_one=True, pos_x=80.0), _object(red))
    seen = _render(gl_context, (red,), _camera(), _group(as_one=True, pos_x=80.0), _object(red))
    _same(seen, flat)
    assert _at(seen, 160, 90)[0] < 50


def test_a_clip_cut_by_the_one_below_stays_cut(
    gl_context: OffscreenGLContext, red: MediaItem, green: MediaItem
) -> None:
    # 切り抜きを外して板にすると、下の小さな形の外まで大きな絵が出る
    cut = replace(_object(red, scale=400.0), clip_to_below=True)
    flat = _render(gl_context, (red, green), None, _object(green), cut)
    seen = _render(gl_context, (red, green), _camera(), _object(green), cut)
    _same(seen, flat)
    assert _at(seen, 20, 20) == (0, 0, 0)


def test_the_front_view_keeps_the_cut_across_the_camera(
    gl_context: OffscreenGLContext, red: MediaItem, green: MediaItem
) -> None:
    # 正面から見る表示ではカメラが無いのと同じ 形と切り抜く物の間のカメラで形を捨てると、
    # 切り抜く物が何も描かれない
    cut = replace(_object(red, scale=400.0), clip_to_below=True)
    flat = _render(gl_context, (red, green), _object(green), None, cut)
    front = _render(gl_context, (red, green), _object(green), _camera(), cut, camera_view=False)
    _same(front, flat)


def _large(tmp_path: Path) -> MediaItem:
    """画面の 2 倍の絵（640x360 赤 上の 20 画素だけ青）"""
    from PySide6.QtGui import QImage

    pixels = np.zeros((360, 640, 4), dtype=np.uint8)
    pixels[:, :] = (255, 0, 0, 255)
    pixels[:20, :] = (0, 0, 255, 255)
    data = np.ascontiguousarray(pixels)
    image = QImage(data.tobytes(), 640, 360, 640 * 4, QImage.Format.Format_RGBA8888)
    path = tmp_path / "大.png"
    assert image.save(str(path))
    return probe_media(path)


def test_a_large_picture_shrunk_into_the_screen_is_not_cut(
    gl_context: OffscreenGLContext, tmp_path: Path
) -> None:
    # 素材の画素で置いた画面の 2 倍の絵を 50% で置く 先に画面の大きさで切ってから板を
    # 縮めると、外周が欠けて真ん中にしか出ない
    large = _large(tmp_path)
    flat = _render(gl_context, (large,), None, _object(large, scale=50.0))
    seen = _render(gl_context, (large,), _camera(), _object(large, scale=50.0))
    _same(seen, flat)
    assert _at(seen, 160, 3)[2] > 200


def test_the_after_image_trails_inside_the_camera(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 残像は前のフレームの絵を描き直す 板の道で抜けると、カメラを置いた時だけ跡が消える
    trail = registry.require("after_image").create(strength=90.0, samples=10)
    moving = _object(red)
    moving = replace(
        moving,
        effects=(
            trail,
            *(
                e.with_param("pos_x", AnimatedValue(0.0, (Keyframe(0, -100.0), Keyframe(9, 80.0))))
                if e.fixed and e.kind == TRANSFORM_EFFECT_KIND
                else e
                for e in moving.effects
            ),
        ),
    )
    flat = _render(gl_context, (red,), None, moving, frame=9)
    seen = _render(gl_context, (red,), _camera(), moving, frame=9)
    _same(seen, flat)
    assert _at(seen, 160, 90)[0] > 20


def test_the_after_image_of_a_blurred_picture_blurs_inside_the_camera(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 残像の板もそのときの置き方で置く 置き方の動きをブラーへ渡さないと、残像の 1 枚ずつが
    # カメラの中だけぶれない
    trail = registry.require("after_image").create(strength=90.0, samples=4)
    blur = registry.require("motion_blur").create(shutter=AnimatedValue(1.0))
    moving = _object(red)
    moving = replace(
        moving,
        effects=(
            trail,
            blur,
            *(
                e.with_param("pos_x", AnimatedValue(0.0, (Keyframe(0, -100.0), Keyframe(9, 80.0))))
                if e.fixed and e.kind == TRANSFORM_EFFECT_KIND
                else e
                for e in moving.effects
            ),
        ),
    )
    flat = _render(gl_context, (red,), None, moving, frame=9)
    seen = _render(gl_context, (red,), _camera(), moving, frame=9)
    _same(seen, flat)


def test_a_filter_inside_the_reach_leaves_the_pictures_above_it(
    gl_context: OffscreenGLContext, red: MediaItem, green: MediaItem
) -> None:
    # 赤・反転のフィルタ・緑をカメラが撮る フィルタは下に重ねた絵へ掛かるので、反転するのは
    # 赤だけ 撮った絵をまとめて重ねてからフィルタを描くと、緑まで反転する（赤紫になる）
    invert = Clip(
        timeline_start=0,
        duration=10,
        source=GeneratedSource(kind=FILTER_KIND),
        effects=(registry.require("invert").create(),),
    )
    clips = (_object(red, pos_x=-60.0), invert, _object(green, pos_x=60.0))
    flat = _render(gl_context, (red, green), None, *clips)
    seen = _render(gl_context, (red, green), _camera(), *clips)
    _same(seen, flat)
    assert _at(seen, 160 - 60, 90)[0] < 60, "赤は反転する"
    assert _at(seen, 160 + 60, 90) == pytest.approx((0, 255, 0), abs=8), "緑は反転しない"


def test_a_filter_inside_a_group_drawn_as_one_does_not_hold_back_the_pictures_above(
    gl_context: OffscreenGLContext, red: MediaItem, green: MediaItem
) -> None:
    # 1 枚にまとめるグループが緑とフィルタを受け持ち、その上に赤がある グループの中のフィルタは
    # グループの板の中で掛かり、外の重ねでは描かれない 境に数えると赤を撮る時が来ずに消える
    source = GeneratedSource(kind=GROUP_KIND, params={GROUP_LAYERS: 2, GROUP_AS_ONE: True})
    group = _placed(Clip(timeline_start=0, duration=10, source=source))
    invert = Clip(
        timeline_start=0,
        duration=10,
        source=GeneratedSource(kind=FILTER_KIND),
        effects=(registry.require("invert").create(),),
    )
    clips = (group, _object(green, pos_x=-60.0), invert, _object(red, pos_x=60.0))
    flat = _render(gl_context, (red, green), None, *clips)
    seen = _render(gl_context, (red, green), _camera(), *clips)
    _same(seen, flat)
    assert _at(seen, 160 + 60, 90)[0] > 200, "赤が描かれる"


def test_a_transition_inside_the_reach_takes_only_the_pictures_below_it(
    gl_context: OffscreenGLContext, red: MediaItem, green: MediaItem
) -> None:
    # 場面切り替えは下に重ねた絵を後の場面として取り込む 上の赤を先に重ねると、切り替えの
    # 対象外として上に置いた赤まで切り替えで動く（いつもの重ねでは切り替えの後に描く）
    switch = Clip(timeline_start=0, duration=10, source=TRANSITION.create(style="push"))
    clips = (_object(green, pos_x=-60.0), switch, _object(red, pos_x=60.0))
    flat = _render(gl_context, (red, green), None, *clips, frame=5)
    seen = _render(gl_context, (red, green), _camera(), *clips, frame=5)
    _same(seen, flat)


def test_a_script_that_does_not_read_the_screen_does_not_shoot_the_planes_again(
    gl_context: OffscreenGLContext, red: MediaItem, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 先に撮った板を重ねた画面は、スクリプトが読む時まで作らない 位置を動かすだけのスクリプトを
    # 積んだ絵が並ぶと、読まないのに板の数の二乗だけ描き直す
    from sashimono.compat.aviutl import catalog as catalog_module
    from sashimono.compat.aviutl.catalog import ScriptCatalog, set_script_catalog
    from sashimono.engine.render.camera import CameraStage

    saved = catalog_module._catalog
    catalog = ScriptCatalog(roots=())
    catalog.add_text("aviutl:試験.anm:動かす", "obj.ox = obj.ox + 1")
    set_script_catalog(catalog)
    kept: list[bool] = []
    real = CameraStage.finish

    def counted(self: CameraStage, *args: Any, keep: bool = False, **options: Any) -> None:
        kept.append(keep)
        real(self, *args, keep=keep, **options)

    monkeypatch.setattr(CameraStage, "finish", counted)
    try:
        definition = registry.get("aviutl:試験.anm:動かす")
        assert definition is not None
        moved = tuple(
            replace(
                _object(red, pos_x=x), effects=(*_object(red, pos_x=x).effects, definition.create())
            )
            for x in (-80.0, 0.0, 80.0)
        )
        seen = _render(gl_context, (red,), _camera(), *moved)
    finally:
        catalog_module._catalog = saved
        if saved is not None:
            saved.register_all()
    assert _at(seen, 161, 90)[0] > 200
    assert True not in kept, "読まないのに先に撮った板を描き直した"


@contextlib.contextmanager
def _screen_copier() -> Iterator[Clip]:
    """画面（``frm``）を丸ごと写すスクリプトのカスタムオブジェクト"""
    from sashimono.compat.aviutl import catalog as catalog_module
    from sashimono.compat.aviutl.catalog import ScriptCatalog, set_script_catalog
    from sashimono.compat.aviutl.custom_object import custom_object_clip

    saved = catalog_module._catalog
    catalog = ScriptCatalog(roots=())
    catalog.add_text("aviutl:試験/@写す.obj:画面", 'obj.copybuffer("obj", "frm")', kind="obj")
    set_script_catalog(catalog)
    try:
        definition = registry.get("aviutl:試験/@写す.obj:画面")
        assert definition is not None
        yield _placed(custom_object_clip(definition.create(), duration=10), zoom=50.0)
    finally:
        catalog_module._catalog = saved
        if saved is not None:
            saved.register_all()


def test_a_scene_inside_the_camera_does_not_read_the_outer_screen(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # シーンの中に、外のシーンのクリップと同じ ID の画面を写すスクリプトがある 画面を遅らせて
    # 作る覚えを ID で照らすので、シーンの中へ持ち込むと中のスクリプトが外の撮った画面（赤）を読む
    with _screen_copier() as copier:
        project = _project((red,), (_camera(), _object(red, pos_x=-100.0)))
        scene = new_scene(project, "中")
        project = AddScene(scene).apply(project)
        outer = Clip(timeline_start=0, duration=10, scene_id=scene.id)
        track = Track(TrackKind.VIDEO, "S1")
        project = InScene(scene.id, AddTrack(track)).apply(project)
        project = InScene(scene.id, AddClip(track.id, replace(copier, id=outer.id))).apply(project)
        track = Track(TrackKind.VIDEO, "V3")
        project = AddTrack(track).apply(project)
        project = AddClip(track.id, _placed(outer, pos_x=100.0)).apply(project)
        seen = _draw(gl_context, project)
        flat = _draw(gl_context, project, camera_view=False)
    _same(seen, flat)


def test_a_previous_object_inside_a_scene_does_not_redraw_with_the_outer_screen(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # シーンの中の直前オブジェクトが、外で 2 枚目に撮った物と同じ ID の画面を写すスクリプトを
    # 描き直す 外のカメラの撮った画面を作る物をシーンの中へ持ち込むと、ID で照らして外の画面
    # （先に撮った赤）を渡し、写しだけが外の赤を写す（#650 の CodeRabbit の 7 回目の指摘）
    with _screen_copier() as copier:
        below = _object(red, pos_x=-100.0)
        project = _project((red,), (_camera(), _object(red, pos_x=-100.0), below))
        scene = new_scene(project, "中")
        project = AddScene(scene).apply(project)
        track = Track(TrackKind.VIDEO, "S1")
        project = InScene(scene.id, AddTrack(track)).apply(project)
        project = InScene(scene.id, AddClip(track.id, replace(copier, id=below.id))).apply(project)
        copy = _placed(
            Clip(timeline_start=0, duration=10, source=PREVIOUS_OBJECT.create()), pos_x=100.0
        )
        track = Track(TrackKind.VIDEO, "S2")
        project = InScene(scene.id, AddTrack(track)).apply(project)
        project = InScene(scene.id, AddClip(track.id, copy)).apply(project)
        track = Track(TrackKind.VIDEO, "V3")
        project = AddTrack(track).apply(project)
        outer = Clip(timeline_start=0, duration=10, scene_id=scene.id)
        project = AddClip(track.id, _placed(outer, pos_x=100.0)).apply(project)
        seen = _draw(gl_context, project)
        flat = _draw(gl_context, project, camera_view=False)
    _same(seen, flat)


def test_the_previous_object_redraws_a_screen_reading_picture_with_its_screen(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 直前オブジェクトが、画面を写すスクリプトの物を描き直す カメラの中では描き直す合成先が空の
    # 板なので、下の物を撮った時の画面を渡さないと写しだけが空の画面を写す
    with _screen_copier() as copier:
        copy = _placed(
            Clip(timeline_start=0, duration=10, source=PREVIOUS_OBJECT.create()), pos_x=100.0
        )
        clips = (_object(red, pos_x=-100.0), copier, copy)
        flat = _render(gl_context, (red,), None, *clips)
        seen = _render(gl_context, (red,), _camera(), *clips)
    _same(seen, flat)


def test_a_framebuffer_inside_the_reach_copies_the_pictures_shot_before_it(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # フレームバッファはそれまでに重ねた画面を写す カメラの中でも先に撮った赤を写す 板を
    # 描く合成先の外側（カメラより下の絵だけ）を写すと、黒い画面が赤を覆う
    grab = Clip(
        timeline_start=0,
        duration=10,
        source=GeneratedSource(kind="framebuffer"),
        effects=(registry.require("invert").create(),),
    )
    clips = (_object(red, pos_x=-60.0), grab)
    flat = _render(gl_context, (red,), None, *clips)
    seen = _render(gl_context, (red,), _camera(), *clips)
    _same(seen, flat)


def _blurred_and_moving(clip: Clip) -> Clip:
    """固定の変形で 1 フレームに 20 動かし、モーションブラー（シャッター 1）を掛ける"""
    blur = registry.require("motion_blur").create(shutter=AnimatedValue(1.0))
    clip = _placed(clip)
    return replace(
        clip,
        effects=(
            blur,
            *(
                e.with_param("pos_x", AnimatedValue(0.0, (Keyframe(0, -100.0), Keyframe(9, 80.0))))
                if e.fixed and e.kind == TRANSFORM_EFFECT_KIND
                else e
                for e in clip.effects
            ),
        ),
    )


def test_a_moving_previous_object_blurs_inside_the_camera(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 直前オブジェクトの写しも、板の置き方の動きをブラーへ渡す 渡さないとカメラの中だけぶれない
    copy = _blurred_and_moving(Clip(timeline_start=0, duration=10, source=PREVIOUS_OBJECT.create()))
    clips = (_object(red, pos_y=50.0), copy)
    flat = _render(gl_context, (red,), None, *clips, frame=5)
    seen = _render(gl_context, (red,), _camera(), *clips, frame=5)
    _same(seen, flat)


def test_a_moving_framebuffer_blurs_inside_the_camera(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # フレームバッファも同じ 写した画面ごと置き方で動く絵がぶれる
    source = GeneratedSource(kind="framebuffer", params={"transparent": True})
    grab = _blurred_and_moving(Clip(timeline_start=0, duration=10, source=source))
    clips = (_object(red), grab)
    flat = _render(gl_context, (red,), None, *clips, frame=5)
    seen = _render(gl_context, (red,), _camera(), *clips, frame=5)
    _same(seen, flat)


def test_a_moving_scene_blurs_inside_the_camera(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 入れ子のシーンも同じ シーンの絵へ掛けるブラーが置き方の動きを数える
    project = _project((red,), (_camera(),))
    scene = new_scene(project, "中")
    project = AddScene(scene).apply(project)
    track = Track(TrackKind.VIDEO, "S1")
    project = InScene(scene.id, AddTrack(track)).apply(project)
    project = InScene(scene.id, AddClip(track.id, _object(red))).apply(project)
    track = Track(TrackKind.VIDEO, "V2")
    project = AddTrack(track).apply(project)
    moving = _blurred_and_moving(Clip(timeline_start=0, duration=10, scene_id=scene.id))
    project = AddClip(track.id, moving).apply(project)
    seen = _draw(gl_context, project, frame=5)
    flat = _draw(gl_context, project, camera_view=False, frame=5)
    _same(seen, flat)


def test_the_previous_object_copies_a_picture_the_camera_shot(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 板を描いた物も「すぐ下に描いた物」に数える 数えないと直前オブジェクトの写しが消える
    copy = _placed(
        Clip(timeline_start=0, duration=10, source=PREVIOUS_OBJECT.create()), pos_x=100.0
    )
    flat = _render(gl_context, (red,), None, _object(red), copy)
    seen = _render(gl_context, (red,), _camera(), _object(red), copy)
    _same(seen, flat)
    assert _at(seen, 260, 90)[0] > 200


def test_a_clipped_previous_object_copies_the_framebuffer_the_camera_shot(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # カメラが赤とフレームバッファを撮り、その上の直前オブジェクトがフレームバッファの形で切って
    # 写す 写すのはフレームバッファが撮られた時に写し取った画面（赤の板を含む） 切る形を描く時に
    # 写し取り直した画面（カメラより下の絵だけで赤が無い）で上書きすると、写しから赤が消える
    # （#650 の承認の講評）
    screen = Clip(timeline_start=0, duration=10, source=FRAMEBUFFER.create())
    copy = replace(
        _placed(Clip(timeline_start=0, duration=10, source=PREVIOUS_OBJECT.create()), pos_x=100.0),
        clip_to_below=True,
    )
    seen = _render(gl_context, (red,), _camera(), _object(red), screen, copy)
    flat = _render(gl_context, (red,), None, _object(red), screen, copy)
    _same(seen, flat)
    assert _at(seen, 260, 90)[0] > 200


def test_the_previous_object_past_the_reach_copies_what_the_camera_shot(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 対象 1 のカメラが赤を撮り、そのすぐ上（範囲の外）の直前オブジェクトが赤を写す いつもの
    # 重ねで描いた物と同じく、カメラの中で描いた物も外の一覧に残す 残さないと写しが消える
    copy = _placed(
        Clip(timeline_start=0, duration=10, source=PREVIOUS_OBJECT.create()), pos_x=100.0
    )
    flat = _render(gl_context, (red,), None, _object(red), copy)
    seen = _render(gl_context, (red,), _camera(layers=1), _object(red), copy)
    _same(seen, flat)
    assert _at(seen, 260, 90)[0] > 200


def test_a_camera_at_the_deepest_scene_leaves_its_pictures_drawn(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 入れ子の上限の深さではカメラは撮れない 受け持つ赤を束ねたままにすると、どちらの道でも
    # 描かれずに消える いつもの重ねへ戻して正面の絵で描く
    project = _project((red,), ())
    inner = None
    for level in range(MAX_SCENE_DEPTH):
        scene = new_scene(project, f"段{level}")
        project = AddScene(scene).apply(project)
        clips = (
            (_camera(), _object(red))
            if inner is None
            else (Clip(timeline_start=0, duration=10, scene_id=inner),)
        )
        for index, clip in enumerate(clips):
            track = Track(TrackKind.VIDEO, f"S{index + 1}")
            project = InScene(scene.id, AddTrack(track)).apply(project)
            project = InScene(scene.id, AddClip(track.id, clip)).apply(project)
        inner = scene.id
    track = Track(TrackKind.VIDEO, "V1")
    project = AddTrack(track).apply(project)
    project = AddClip(track.id, Clip(timeline_start=0, duration=10, scene_id=inner)).apply(project)
    seen = _draw(gl_context, project)
    assert _at(seen, 160, 90)[0] > 200


def test_a_camera_inside_a_scene_keeps_the_outer_planes(
    gl_context: OffscreenGLContext, red: MediaItem, green: MediaItem
) -> None:
    # 外のカメラが赤とシーンを撮り、シーンの中にもカメラがある 同じ係を使い回すと、中の
    # カメラが外の集めた板を消して赤が消える
    project = _project((red, green), (_camera(), _object(red, pos_x=-80.0)))
    scene = new_scene(project, "中")
    project = AddScene(scene).apply(project)
    for index, clip in enumerate((_camera(), _object(green, pos_x=80.0))):
        track = Track(TrackKind.VIDEO, f"S{index + 1}")
        project = InScene(scene.id, AddTrack(track)).apply(project)
        project = InScene(scene.id, AddClip(track.id, clip)).apply(project)
    track = Track(TrackKind.VIDEO, "V3")
    project = AddTrack(track).apply(project)
    project = AddClip(track.id, Clip(timeline_start=0, duration=10, scene_id=scene.id)).apply(
        project
    )
    seen = _draw(gl_context, project)
    front = _draw(gl_context, project, camera_view=False)
    _same(seen, front)
    assert _at(seen, 80, 90)[0] > 200
    assert _at(seen, 240, 90)[1] > 200


def test_the_scene_before_a_transition_leaves_out_later_pictures(
    gl_context: OffscreenGLContext, red: MediaItem, green: MediaItem
) -> None:
    # 前の場面は切り替えの頭より前に始まった物だけ カメラが全部の並びから撮ると、
    # 後から始まった緑まで前の場面に入る
    late = replace(_object(green), timeline_start=10, duration=20)
    switch = Clip(timeline_start=10, duration=20, source=TRANSITION.create(style="switch"))
    early = replace(_object(red), duration=30)
    camera = replace(_camera(), duration=30)
    flat = _render(gl_context, (red, green), None, early, late, switch, frame=10)
    seen = _render(gl_context, (red, green), camera, early, late, switch, frame=10)
    _same(seen, flat)
    assert _at(seen, 160, 90)[0] > 200


def test_a_cut_picture_turns_around_its_whole_box(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 左半分を切った四角を真ん中を支点に 180 度回す いつもの重ねでは残った右半分が左へ回る
    # 切った後の中身の範囲で支点を決めると、右半分がその場で回って右に残る
    crop = registry.require("crop").create(left=AnimatedValue(20.0))
    cut = _object(red, pivot_h="center", pivot_v="middle", rotation=180.0)
    cut = replace(cut, effects=(crop, *cut.effects))
    flat = _render(gl_context, (red,), None, cut)
    seen = _render(gl_context, (red,), _camera(), cut)
    _same(seen, flat)
    assert _at(seen, 150, 90)[0] > 200
    assert _at(seen, 170, 90)[0] < 50


def test_a_large_picture_with_a_partial_filter_is_not_cut(
    gl_context: OffscreenGLContext, tmp_path: Path
) -> None:
    # 縮めて描き直す変形がふつうの効果だと、部分フィルタの範囲の中でだけ縮み、範囲の外の
    # 外周（上の青い帯）は画面の端で切れたまま板になる
    large = _large(tmp_path)
    partial = registry.require("partial_filter").create(
        region_width=AnimatedValue(20.0), region_height=AnimatedValue(20.0)
    )
    placed = _object(large, scale=50.0)
    placed = replace(placed, effects=(partial, *placed.effects))
    flat = _render(gl_context, (large,), None, placed)
    seen = _render(gl_context, (large,), _camera(), placed)
    _same(seen, flat)
    assert _at(seen, 160, 3)[2] > 200


def test_a_camera_left_out_of_the_scene_before_does_not_take_the_reach(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 奥から 動かしたカメラ A・カメラ B・赤 C・場面切り替え B と切り替えは 10 から 前の場面に
    # B は入らない B を候補にすると C を A の範囲から外し、B も描かないので C が正面のまま出る
    moved = replace(_camera(pos_x=100.0, target_x=100.0), duration=30)
    late = replace(_camera(), timeline_start=10, duration=20)
    early = replace(_object(red), duration=30)
    switch = Clip(timeline_start=10, duration=20, source=TRANSITION.create(style="switch"))
    seen = _render(gl_context, (red,), moved, late, early, switch, frame=10)
    shifted = _render(gl_context, (red,), _object(red, pos_x=-100.0), frame=0)
    _same(seen, shifted)
    assert _at(seen, 160, 90)[0] < 50


def _flipped_group() -> Clip:
    group = _group()
    return replace(
        group,
        effects=tuple(
            e.with_param("horizontal", True) if e.fixed and e.kind == "flip" else e
            for e in group.effects
        ),
    )


def test_a_group_flip_turns_the_placed_child_over(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 1 本ずつに掛けるグループ制御の左右反転は、子を右へ 80 置いた後に裏返す いつもの重ねでは
    # 子が左へ 80 移る 反転を板の絵に残すと、子を置く前に裏返して右に残る
    flat = _render(gl_context, (red,), None, _flipped_group(), _object(red, pos_x=80.0))
    seen = _render(gl_context, (red,), _camera(), _flipped_group(), _object(red, pos_x=80.0))
    _same(seen, flat)
    assert _at(seen, 80, 90)[0] > 200
    assert _at(seen, 240, 90)[0] < 50


def test_a_group_flip_turns_over_the_box_grown_by_the_effects(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 領域拡張で右へ 40 広げた赤を、グループ制御の左右反転で裏返す いつもの重ねは広げた入れ物
    # （140〜220）の中心で裏返し、赤は右半分へ移る 広げる前の入れ物で裏返すとその場に残る
    grow = registry.require("expand_area").create(right=AnimatedValue(40.0))
    grown = _object(red)
    grown = replace(grown, effects=(grow, *grown.effects))
    flat = _render(gl_context, (red,), None, _flipped_group(), grown)
    seen = _render(gl_context, (red,), _camera(), _flipped_group(), grown)
    _same(seen, flat)
    assert _at(seen, 200, 90)[0] > 200
    assert _at(seen, 160, 90)[0] < 50


def test_a_moving_group_flip_reaches_a_blurred_child_at_its_own_time(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # モーションブラーを持つ子には、グループの配置をキーごと子の時刻へずらして渡す（#644）
    # 板の置き方も子の時刻で読み、反転も子を置いた後に掛ける どちらかがずれると、頭のずれた
    # 子の板がグループの動きの別の時刻の所に出る シャッター 0 でぶらさずに平らな絵と比べる
    group = _flipped_group()
    moving = AnimatedValue(0.0, (Keyframe(0, -80.0), Keyframe(9, 80.0)))
    group = replace(
        group,
        effects=tuple(
            e.with_param("pos_x", moving) if e.fixed and e.kind == TRANSFORM_EFFECT_KIND else e
            for e in group.effects
        ),
    )
    blur = registry.require("motion_blur").create(shutter=AnimatedValue(0.0))
    child = _object(red, pos_x=40.0)
    child = replace(child, timeline_start=3, duration=7, effects=(blur, *child.effects))
    flat = _render(gl_context, (red,), None, group, child, frame=6)
    seen = _render(gl_context, (red,), _camera(), group, child, frame=6)
    _same(seen, flat)


@pytest.mark.parametrize(("pivot_h", "pivot_v"), [("center", "middle"), ("origin", "origin")])
def test_a_grown_picture_turns_around_the_same_pivot_as_flat(
    gl_context: OffscreenGLContext, red: MediaItem, pivot_h: str, pivot_v: str
) -> None:
    # 右へ 40 広げた 40x40 の赤を 180 度回す 絵の中央を選ぶ支点は広げた入れ物の中央（X 180）、
    # 原点を選ぶ支点は広げる前の原点（X 160）で、いつもの重ねと同じ所に回る 板の支点を広げる前の
    # 入れ物だけで決めると、中央を選んだ物が 40 ずれる
    grow = registry.require("expand_area").create(right=AnimatedValue(40.0))
    turned = _object(red, pivot_h=pivot_h, pivot_v=pivot_v, rotation=180.0)
    turned = replace(turned, effects=(grow, *turned.effects))
    flat = _render(gl_context, (red,), None, turned)
    seen = _render(gl_context, (red,), _camera(), turned)
    _same(seen, flat)


def test_a_picture_moved_by_its_placing_blurs_inside_the_camera(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 固定の変形で 1 フレームに 20 動く赤にモーションブラー（シャッター 1）を掛ける 置き方は
    # 板の外にあるので、渡さないと板の絵に掛けるブラーからは動きが見えず、カメラの中だけぶれない
    blur = registry.require("motion_blur").create(shutter=AnimatedValue(1.0))
    moving = _object(red)
    moving = replace(
        moving,
        effects=(
            blur,
            *(
                e.with_param("pos_x", AnimatedValue(0.0, (Keyframe(0, -100.0), Keyframe(9, 80.0))))
                if e.fixed and e.kind == TRANSFORM_EFFECT_KIND
                else e
                for e in moving.effects
            ),
        ),
    )
    flat = _render(gl_context, (red,), None, moving, frame=5)
    seen = _render(gl_context, (red,), _camera(), moving, frame=5)
    _same(seen, flat)
    # ぶれた裾は半ば透ける（ぶれなければ赤が縁まで同じ濃さ）
    row = seen[90, :, 0]
    assert ((row > 30) & (row < 220)).sum() >= 10


def test_a_cut_at_the_edge_of_the_reach_keeps_the_shape_below_the_camera(
    gl_context: OffscreenGLContext, red: MediaItem, green: MediaItem
) -> None:
    # 奥から 緑・対象 1 のカメラ・緑の形で切り抜く大きな赤 赤はカメラが撮り、形はカメラの外
    # 範囲の中だけから相手を探すと、赤はどちらの道でも描かれない 正面の表示と同じ形で切る
    cut = replace(_object(red, scale=400.0), clip_to_below=True)
    front = _render(
        gl_context, (red, green), _object(green), _camera(layers=1), cut, camera_view=False
    )
    seen = _render(gl_context, (red, green), _object(green), _camera(layers=1), cut)
    _same(seen, front)
    assert _at(seen, 160, 90)[0] > 200
    assert _at(seen, 20, 20) == (0, 0, 0)


def test_a_cut_just_past_the_reach_keeps_the_shape_the_camera_shot(
    gl_context: OffscreenGLContext, red: MediaItem, green: MediaItem
) -> None:
    # 奥から 対象 1 のカメラ・緑・緑の形で切り抜く大きな赤 緑はカメラが撮り、赤は範囲の外
    # 板にした緑を相手から外すと、赤は形を失って何も描かれない
    cut = replace(_object(red, scale=400.0), clip_to_below=True)
    front = _render(
        gl_context, (red, green), _camera(layers=1), _object(green), cut, camera_view=False
    )
    seen = _render(gl_context, (red, green), _camera(layers=1), _object(green), cut)
    _same(seen, front)
    assert _at(seen, 160, 90)[0] > 200
    assert _at(seen, 20, 20) == (0, 0, 0)


def test_plane_buffers_left_over_from_a_busy_scene_are_let_go(
    gl_context: OffscreenGLContext, red: MediaItem
) -> None:
    # 板は 1 枚ごとに GPU の置き場を持つ 板の多い場面を過ぎても余りを持ち続けると、画面を
    # 広く覆う板が多い作品で GPU のメモリが減ったままになる（#650 の CodeRabbit）
    many = [replace(_object(red, pos_x=float(10 * i)), duration=5) for i in range(6)]
    one = replace(_object(red), timeline_start=5, duration=60)
    camera = replace(_camera(), duration=65)
    renderer = FrameRenderer(_project((red,), (camera, *many, one)), context=gl_context)
    renderer.set_camera_view(True)
    try:
        renderer.render(0)
        stage = renderer._cameras[0]
        assert len(stage._buffers) == 6
        for frame in range(5, 5 + 40):
            renderer.render(frame)
        # 1 枚の場面が続いた後は 1 つだけ持つ
        assert len(stage._buffers) == 1
        # また板の多い場面へ戻っても描ける
        assert renderer.render(0)[:, :, 0].max() > 100
    finally:
        renderer.close()


def test_buffers_used_every_frame_stay_however_often_the_cameras_shoot(
    gl_context: OffscreenGLContext,
) -> None:
    # 同じ深さで 1 コマに何度も撮る作品（何も撮らないカメラが 33 並ぶ など）でも、毎コマ使う
    # 置き場は残す 撮った回数で覚えると、1 コマの中の空の撮影で前の板の置き場を放し、毎コマ
    # 作り直す（#650 の CodeRabbit）
    from typing import cast

    from sashimono.engine.camera3d import camera_view
    from sashimono.engine.gpu import Compositor, Framebuffer
    from sashimono.engine.render.camera import CameraStage

    view = camera_view(CAMERA.create().params, 0, (320, 180))
    nowhere = cast(Compositor, None)
    with gl_context:
        stage = CameraStage()
        try:
            stage._buffers = [Framebuffer(1, 1) for _ in range(3)]
            for _frame in range(3):
                stage.begin()
                stage._captured = 3
                stage.finish(nowhere, view, mix=False)
                for _empty in range(33):
                    stage.begin()
                    stage.finish(nowhere, view, mix=False)
                stage.end_frame()
            assert len(stage._buffers) == 3
            # 撮るカメラの無いコマが続けば放す
            for _frame in range(40):
                stage.end_frame()
            assert stage._buffers == []
        finally:
            stage.release()


def test_buffers_shot_through_add_and_finish_stay_however_often_the_cameras_shoot(
    gl_context: OffscreenGLContext,
) -> None:
    # 上と同じ決まりを、板を本当に集めて描く道（add で撮り finish で描く）で確かめる 数を直に
    # 置くと、撮った数を数え直す所（finish の前に数を戻すなど）が崩れても気付かない
    # （#650 の承認の講評）
    from sashimono.engine.camera3d import camera_view
    from sashimono.engine.gpu import Compositor
    from sashimono.engine.render.camera import CameraStage

    resolution = (320, 180)
    view = camera_view(CAMERA.create().params, 0, resolution)
    with gl_context:
        stage = CameraStage()
        layer = Compositor(*resolution)
        target = Compositor(*resolution)
        try:
            for _frame in range(3):
                stage.begin()
                for order in range(3):
                    # 画面いっぱいの赤の板 撮るたびに置き場を 1 つ使う
                    layer.begin((1.0, 0.0, 0.0, 1.0))
                    stage.add(layer, (), 0, resolution, order, view=view)
                target.begin((0.0, 0.0, 0.0, 0.0))
                stage.finish(target, view, mix=False, resolution=resolution)
                for _empty in range(33):
                    stage.begin()
                    target.begin((0.0, 0.0, 0.0, 0.0))
                    stage.finish(target, view, mix=False, resolution=resolution)
                stage.end_frame()
                assert len(stage._buffers) == 3
            for _frame in range(40):
                stage.end_frame()
            assert stage._buffers == []
        finally:
            stage.release()
            layer.release()
            target.release()


@pytest.mark.parametrize(
    ("manner", "shown"), [("aviutl2", False), ("aviutl", True), ("native", True)]
)
def test_a_camera_straight_above_shows_nothing_only_for_aviutl2(
    gl_context: OffscreenGLContext,
    red: MediaItem,
    green: MediaItem,
    manner: str,
    shown: bool,
) -> None:
    # 壊れると、.aup2 の作品で真上をちょうど向いたコマに AviUtl2 が描かない絵が出る（#664 の
    # r04 箱の見本 c04 c10）か、作った作品の真上のカメラで絵が消える 範囲の外の緑はどちらも
    # いつもどおり描く（h01）
    camera = _camera(layers=1, manner=manner, pos_y=300.0, pos_z=0.0)
    lying = _object(red, scale=300.0, rotation_x=90.0)
    seen = _render(gl_context, (red, green), camera, lying, _object(green, pos_x=120.0))
    assert (_at(seen, 160, 90)[0] > 200) is shown
    assert _at(seen, 280, 90)[1] > 200


def test_the_renderer_tells_the_shake_the_rate_and_the_start(
    gl_context: OffscreenGLContext, red: MediaItem, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 壊れると、30fps でない .aup2 の作品だけ手ぶれの速さが変わり、間隔 0 の揺れがクリップの
    # 頭から数えた物になる（どちらも AviUtl2 と違う #671）
    from sashimono.engine.render import renderer as module

    told: list[tuple[int, FrameRate, int]] = []

    def record(
        params: Mapping[str, ParamValue],
        frame: int,
        resolution: tuple[int, int],
        effects: Sequence[Effect] = (),
        *,
        rate: FrameRate,
        start: int,
    ) -> CameraView:
        told.append((frame, rate, start))
        return camera_view(params, frame, resolution, effects, rate=rate, start=start)

    monkeypatch.setattr(module, "camera_view", record)
    monkeypatch.setitem(globals(), "SETTINGS", replace(SETTINGS, frame_rate=FrameRate(60)))
    camera, picture = (replace(clip, timeline_start=5) for clip in (_camera(), _object(red)))
    _render(gl_context, (red,), camera, picture, frame=8)
    assert told == [(3, FrameRate(60), 5)]
