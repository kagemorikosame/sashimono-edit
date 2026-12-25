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


def test_the_pivot_is_the_one_of_the_fixed_transform() -> None:
    # 640x360 の画面で既定のカメラ、中心 X 50・拡大率 200% の支点は (370, 180)
    # 壊れると、固定の変形を外して求めた画面の中央を変形した (270, 180) を支点に出し、
    # 拡大・回転のドラッグがずれた所を中心に回る（#653 の CodeRabbit）
    seen = seen_by_camera(_FLAT, _placing(anchor_x=50.0, scale=200.0), 0, _view(), (640, 360))
    assert seen is not None
    assert seen.pivot == pytest.approx((370.0, 180.0), abs=1e-6)


def test_a_pivot_behind_the_camera_keeps_the_outline() -> None:
    # 既定のカメラで固定の変形の中心 Z だけを -2000 にした 変形は恒等なので板は Z 0 に見えたまま
    # 支点だけがカメラの後ろへ回る 支点を写せないのを理由に外枠ごと無くすと、板は見えているのに
    # 選べない 外枠は残し、支点だけを無しにする（#653 の CodeRabbit）
    seen = seen_by_camera(_FLAT, _placing(anchor_z=-2000.0), 0, _view(), (640, 360))
    assert seen is not None
    for got, want in zip(seen.corners, _FLAT.corners, strict=True):
        assert got == pytest.approx(want, abs=1e-6)
    assert seen.pivot is None


def test_a_plane_facing_the_camera_drops_its_tilt() -> None:
    # 描く側はカメラの方を向かせるとき傾きを外す 壊れると、外枠だけ 60 度傾いたまま細く出て、
    # 見えている板の端を押しても選べない（#653 の CodeRabbit）
    placing = _placing(rotation_y=60.0)
    seen = seen_by_camera(_FLAT, placing, 0, _view(), (640, 360), "face")
    assert seen is not None
    for got, want in zip(seen.corners, _FLAT.corners, strict=True):
        assert got == pytest.approx(want, abs=1e-3)
    # 標準の向きなら今までどおり傾いて写る
    standard = seen_by_camera(_FLAT, placing, 0, _view(), (640, 360))
    assert standard is not None
    assert standard.corners[1][0] - standard.corners[0][0] < 60.0


def test_the_origin_is_the_box_before_the_effects(tmp_path: Path) -> None:
    # 固定でない変形で X を 50 動かし、固定の変形で原点を中心に 200% にする 描く側の原点は
    # エフェクトを掛ける前の入れ物の中央（X 0）で、絵の中心は X 100 へ行く 壊れると、動かした
    # 後の角の範囲の中央（X 50）を原点にして、外枠が絵から 50 ずれる（#653 の CodeRabbit）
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
    move = registry.require("transform").create(pos_x=AnimatedValue(50.0))
    effects = []
    for effect in clip.effects:
        if effect.fixed and effect.kind == "transform":
            params = {**effect.params, "pivot_h": "origin", "scale": AnimatedValue(200.0)}
            effect = replace(effect, params=params)
        effects.append(effect)
    clip = replace(clip, effects=(move, *effects))
    flat, placing = flat_effects(clip.effects)
    whole = clip_outline(project, clip, 0)
    drawn = clip_outline(project, replace(clip, effects=flat), 0)
    assert whole is not None and drawn is not None
    seen = seen_by_camera(drawn, placing, 0, _view(), (640, 360))
    assert seen is not None
    for got, want in zip(seen.corners, whole.corners, strict=True):
        assert got == pytest.approx(want, abs=1e-6)
    # 80 画素の絵の中心が X 100（画面の 420）
    assert (seen.corners[0][0] + seen.corners[1][0]) / 2.0 == pytest.approx(420.0)
