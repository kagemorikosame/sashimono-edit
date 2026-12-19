"""カメラ制御を描く（#592 GPU で描いて画素で比べる）

比べる相手は、同じ置き方をカメラ制御なしで平らに描いた絵 既定のカメラは平らな遠近
（距離 1024）と同じ所から見るので、置いただけでは絵が変わらない AviUtl2 との突き合わせは
PR に表で書く（実物の絵はリポジトリに入れない）
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from sashimono.core.commands import AddClip, AddMedia, AddTrack
from sashimono.core.commands.fixed import TRANSFORM_EFFECT_KIND, with_fixed_items
from sashimono.core.model import (
    CAMERA_LAYERS,
    AnimatedValue,
    Clip,
    MediaItem,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects.sources import CAMERA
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


def _project(media: tuple[MediaItem, ...], clips: tuple[Clip | None, ...]) -> Project:
    project = Project.create(SETTINGS)
    for item in media:
        project = AddMedia(item).apply(project)
    for index, clip in enumerate(clips):
        track = Track(kind=TrackKind.VIDEO, name=f"V{index + 1}")
        project = AddTrack(track).apply(project)
        if clip is not None:
            project = AddClip(track.id, clip).apply(project)
    return project


def _render(
    context: OffscreenGLContext,
    media: tuple[MediaItem, ...],
    *clips: Clip | None,
    camera_view: bool = True,
) -> np.ndarray:
    renderer = FrameRenderer(_project(media, clips), context=context)
    renderer.set_camera_view(camera_view)
    try:
        return renderer.render(0).astype(np.int16)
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
    seen = _render(
        gl_context, (red, green), _camera(same_depth="mix"), _object(red), _object(green)
    )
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
