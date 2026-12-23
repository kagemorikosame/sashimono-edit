"""カメラ制御で撮った物のプレビューの外枠（#592 GL を使わない）

外枠は描く側と同じく、固定の変形を外した枠を 3D に置いてカメラから写した形にする
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import numpy as np
import pytest

from sashimono.core.commands import AddMedia
from sashimono.core.commands.fixed import with_fixed_items
from sashimono.core.model import AnimatedValue, Clip, Effect, Project, ProjectSettings
from sashimono.effects import registry
from sashimono.effects.sources import CAMERA
from sashimono.engine.camera3d import camera_view, flat_effects
from sashimono.engine.decode import probe_media
from sashimono.engine.render.outline import Outline, clip_outline, seen_by_camera

_FLAT = Outline(
    corners=((270.0, 130.0), (370.0, 130.0), (370.0, 230.0), (270.0, 230.0)),
    pivot=(320.0, 180.0),
    approximate=False,
)


def _placing(**values: float) -> tuple[Effect, ...]:
    definition = registry.get("transform")
    assert definition is not None
    params = definition.default_params()
    for name, value in values.items():
        params[name] = AnimatedValue(value)
    return (Effect(kind="transform", params=params, fixed=True),)


def _view(**values: float):  # type: ignore[no-untyped-def]
    params = dict(CAMERA.create().params)
    for name, value in values.items():
        params[name] = AnimatedValue(value)
    return camera_view(params, 0, (640, 360))


def test_the_default_camera_keeps_the_flat_outline() -> None:
    # 壊れると、置いただけのカメラ制御で外枠が絵からずれる
    seen = seen_by_camera(_FLAT, _placing(), 0, _view(), (640, 360))
    assert seen is not None
    for got, want in zip(seen.corners, _FLAT.corners, strict=True):
        assert got == pytest.approx(want, abs=1e-6)
    # 掴んで動かすのはクリップの配置で、枠のとおりには動かないので点線
    assert seen.approximate


def test_a_far_plane_shrinks_toward_the_centre() -> None:
    # 壊れると、奥へ置いた物の外枠が縮まず、絵より大きく出る
    seen = seen_by_camera(_FLAT, _placing(pos_z=1024.0), 0, _view(), (640, 360))
    assert seen is not None
    assert seen.corners[0] == pytest.approx((295.0, 155.0))


def test_a_tilted_plane_becomes_a_trapezoid() -> None:
    # 壊れると、傾けた板の外枠が四角いままで、写った台形と合わない
    seen = seen_by_camera(_FLAT, _placing(rotation_y=40.0), 0, _view(), (640, 360))
    assert seen is not None
    left = seen.corners[3][1] - seen.corners[0][1]
    right = seen.corners[2][1] - seen.corners[1][1]
    assert abs(left - right) > 3.0


def test_planes_behind_the_camera_have_no_outline() -> None:
    # 壊れると、カメラの後ろの物の外枠が画面の外の遠くへ伸びて出る
    assert seen_by_camera(_FLAT, _placing(pos_z=-2000.0), 0, _view(), (640, 360)) is None


def test_a_flip_after_placing_turns_over_the_grown_box(tmp_path: Path) -> None:
    # 領域拡張で右へ 40 広げた 40x40 の絵を、置いた後の反転（グループ制御の物）で裏返す
    # 描く側は広げた入れ物の中心で裏返す 枠が広げる前の範囲で裏返すと、既定のカメラでも
    # 外枠が描いた絵から 40 ずれる
    from PySide6.QtGui import QImage

    pixels = np.full((40, 40, 4), 255, dtype=np.uint8)
    image = QImage(pixels.tobytes(), 40, 40, 40 * 4, QImage.Format.Format_RGBA8888)
    path = tmp_path / "白.png"
    assert image.save(str(path))
    media = probe_media(path)
    project = AddMedia(media).apply(Project.create(ProjectSettings(width=640, height=360)))
    clip = with_fixed_items(
        Clip(timeline_start=0, duration=10, media_id=media.id, native_size=True), picture=True
    )
    grow = registry.require("expand_area").create(right=AnimatedValue(40.0))
    flip = registry.require("flip").create(horizontal=True)
    clip = replace(clip, effects=(grow, *clip.effects, replace(flip, fixed=True)))
    flat, placing = flat_effects(clip.effects)
    assert [effect.kind for effect in placing] == ["transform", "flip"]
    whole = clip_outline(project, clip, 0)
    drawn = clip_outline(project, replace(clip, effects=flat), 0)
    assert whole is not None and drawn is not None
    seen = seen_by_camera(drawn, placing, 0, _view(), (640, 360))
    assert seen is not None
    for got, want in zip(seen.corners, whole.corners, strict=True):
        assert got == pytest.approx(want, abs=1e-6)
    # 裏返した絵は広げた入れ物（300〜380）の右半分
    assert min(x for x, _ in seen.corners) == pytest.approx(340.0)
