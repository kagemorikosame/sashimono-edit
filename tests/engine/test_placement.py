"""描いた絵の位置と、外枠・はみ出しの検査が使う位置が合うこと（#679 の審査）

グループ制御・1 枚の絵にまとめるグループ制御・カメラ制御を奥から 3 段に並べた全部の組を
GPU で描き、色の付いた範囲と :func:`placed_outline` の外枠を比べる 並びを選んで試すと、選ばなかった
入れ子（まとめた絵の中のまとめた絵など）で枠だけが動く前の所に残っていても気付けない
"""

from __future__ import annotations

import itertools
from collections.abc import Callable, Iterator
from dataclasses import replace
from typing import cast

import numpy as np
import pytest

from sashimono.core.commands.fixed import TRANSFORM_EFFECT_KIND, with_fixed_items
from sashimono.core.model import (
    GROUP_AS_ONE,
    GROUP_KIND,
    GROUP_LAYERS,
    MAX_SCENE_DEPTH,
    AnimatedValue,
    Clip,
    GeneratedSource,
    LayerMode,
    PictureStage,
    PictureWalk,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects import registry
from sashimono.effects.sources import CAMERA, SHAPE, TEXT
from sashimono.effects.space import CUBE
from sashimono.engine.checks.overflow import OverflowScan
from sashimono.engine.checks.scan import CheckLimits
from sashimono.engine.gpu import GLContextError, OffscreenGLContext
from sashimono.engine.render import FrameRenderer
from sashimono.engine.render.placement import placed_outline, stages_of
from sashimono.engine.shapes3d import stands_in_3d

SIZE = (320, 180)


@pytest.fixture(scope="module")
def gl_context() -> Iterator[OffscreenGLContext]:
    try:
        context = OffscreenGLContext()
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    yield context
    context.release()


def _placed(clip: Clip, **values: float) -> Clip:
    clip = with_fixed_items(clip, picture=True)
    return replace(
        clip,
        effects=tuple(
            replace(
                effect,
                params={**effect.params, **{k: AnimatedValue(v) for k, v in values.items()}},
            )
            if effect.fixed and effect.kind == TRANSFORM_EFFECT_KIND
            else effect
            for effect in clip.effects
        ),
    )


def _group(layers: int, *, as_one: bool = False, target: bool = True, **values: float) -> Clip:
    source = GeneratedSource(kind=GROUP_KIND, params={GROUP_LAYERS: layers, GROUP_AS_ONE: as_one})
    clip = Clip(timeline_start=0, duration=10, source=source, group_target=target)
    return _placed(clip, **values)


def _camera() -> Clip:
    # 横へずらして寄り、斜めから傾けて撮る 目標を見たまま回り込むだけだと中央の物はほとんど
    # 動かず、撮られたかどうかの食い違いがずれに出ない 正面からだと遠近の取り違えも出ない
    source = CAMERA.create()
    params = {
        **source.params,
        "pos_x": AnimatedValue(-325.0),
        "target_x": AnimatedValue(-25.0),
        "pos_z": AnimatedValue(-760.0),
        "roll": AnimatedValue(12.0),
    }
    return Clip(timeline_start=0, duration=10, source=replace(source, params=params))


#: 1 段に置く物 動きは段ごとに変え、どの段が抜けても足した位置が偶然そろわない数にする
PARTS: dict[str, Callable[[int], Clip]] = {
    "グループ": lambda n: _group(0, pos_x=11.0 * (n + 1), rotation=20.0),
    "グループ1": lambda n: _group(1, pos_y=-7.0 * (n + 1)),
    "外グループ": lambda n: _group(0, target=False, pos_x=-13.0 * (n + 1)),
    "合成": lambda n: _group(0, as_one=True, pos_x=9.0 * (n + 1), scale=80.0),
    "合成1": lambda n: _group(1, as_one=True, pos_y=8.0 * (n + 1)),
    "合成2": lambda n: _group(2, as_one=True, pos_x=-10.0 * (n + 1), rotation=-15.0),
    "外合成": lambda n: _group(0, as_one=True, target=False, pos_y=-9.0 * (n + 1), scale=115.0),
    "カメラ": lambda n: _camera(),
}


def _project(*clips: Clip) -> Project:
    base = Project.create(
        ProjectSettings(
            width=SIZE[0], height=SIZE[1], frame_rate=FrameRate(30), layer_mode=LayerMode.MIXED
        )
    )
    tracks = tuple(
        Track(TrackKind.VIDEO, f"V{number + 1}", (clip,)) for number, clip in enumerate(clips)
    )
    return base.with_timeline(replace(base.timeline, tracks=tracks))


def _shape(target: bool) -> Clip:
    source = SHAPE.create(shape="rectangle", width=44.0, height=26.0)
    clip = Clip(timeline_start=0, duration=10, source=source, group_target=target)
    return _placed(clip, pos_x=5.0, pos_y=3.0)


def _gap(renderer: FrameRenderer, project: Project) -> float | None:
    """描いた絵の範囲と外枠の、4 辺のずれの一番大きい値（画素） 画面に出ていなければ ``None``"""
    renderer.set_project(project)
    image = renderer.render(0)
    track = project.timeline.tracks[-1]
    clip = track.clips[0]
    outline = placed_outline(
        project,
        clip,
        stages_of(project, project.timeline, track, 0),
        0,
        canvas=SIZE,
        extent=renderer.object_extent(clip, 0),
    )
    ys, xs = np.nonzero(image[..., :3].max(axis=2) > 100)
    if not len(xs):
        return None
    assert outline is not None
    found = (xs.min(), ys.min(), xs.max() + 1, ys.max() + 1)
    corners = np.array(outline.corners)
    wanted = (*corners.min(axis=0), *corners.max(axis=0))
    return max(abs(float(a) - float(b)) for a, b in zip(found, wanted, strict=True))


@pytest.mark.parametrize("target", [True, False], ids=["対象", "対象外"])
def test_the_outline_is_where_the_picture_is_drawn(
    gl_context: OffscreenGLContext, target: bool
) -> None:
    # 壊れると、まとめた絵ごと動いた字幕の外枠が動く前の所に残り、掴む所とはみ出しの検査がずれる
    shape = _shape(target)
    renderer = FrameRenderer(_project(shape), context=gl_context)
    apart: list[str] = []
    seen = 0
    try:
        for names in itertools.product(PARTS, repeat=3):
            clips = [PARTS[name](number) for number, name in enumerate(names)]
            gap = _gap(renderer, _project(*clips, shape))
            seen += gap is not None
            if gap is None or gap > 1.75:
                apart.append(f"{'→'.join(names)}: {gap}")
    finally:
        renderer.close()
    assert not apart, f"{len(apart)} 組\n" + "\n".join(apart[:40])
    assert seen == len(PARTS) ** 3


class _Measured:
    """字の範囲だけを答える、描かないレンダラ 書体が無い環境でも同じ数で測れる"""

    def content_extent(
        self, clip: Clip, frame: int
    ) -> tuple[tuple[float, float, float, float], tuple[int, int]]:
        del clip, frame
        return (120.0, 80.0, 200.0, 100.0), SIZE


def _overflow(*clips: Clip) -> list[dict[str, float | int | str | bool]]:
    scan = OverflowScan(_project(*clips), 0, 10, CheckLimits())
    for frame in scan.frames:
        scan.measure(cast(FrameRenderer, _Measured()), frame, SIZE)
    return [dict(run.values) for run in scan.runs()]


@pytest.mark.parametrize("target", [True, False])
def test_a_caption_carried_off_the_screen_is_found(target: bool) -> None:
    # 対象から外した字幕も、まとめた絵ごと動く 直に掛かる物だけを見ると、画面の外へ出た字幕を
    # 見つけられない
    caption = _placed(
        Clip(timeline_start=0, duration=10, source=TEXT.create(), group_target=target)
    )
    assert not _overflow(caption)
    (found,) = _overflow(_group(0, as_one=True, pos_x=150.0), caption)
    assert found["overflow_px"] == 30
    assert found["sides"] == "右"
    # まとめない物は、外した字幕を動かさない 動いたと数えると、直す所の無い字幕を指す
    assert len(_overflow(_group(0, pos_x=150.0), caption)) == target


def test_a_caption_behind_the_camera_is_not_measured() -> None:
    # カメラより手前へ回った字は画面に出ない 無限遠の隅で測ると、途方もない量を返す
    caption = _placed(Clip(timeline_start=0, duration=10, source=TEXT.create()), pos_z=-900.0)
    assert not _overflow(_camera(), caption)


def _box(*clips: Clip) -> tuple[PictureStage, ...]:
    tracks = _project(*clips).timeline.tracks
    return PictureWalk(tracks, tracks, 0, stands=stands_in_3d).stages(tracks[-1].id)


def test_what_is_not_drawn_has_no_stages() -> None:
    # 無効の物に外の段だけを返すと、別の絵の枠を自分の枠として出す
    hidden = replace(_shape(True), enabled=False)
    assert _box(_group(0, as_one=True), hidden) == ()
    shown = _box(_group(0, pos_x=1.0), _group(0, as_one=True), _shape(False))
    # 内から 図形そのもの（何も掛からない）、まとめた絵（奥のグループが掛かる）
    assert [len(stage.groups) for stage in shown] == [0, 1]


def _solid(clip: Clip) -> Clip:
    """立方体の効果を積んだ物 カメラ制御が無くても立体として撮る"""
    return replace(clip, effects=(registry.require(CUBE).create(), *clip.effects))


def test_a_solid_group_does_not_take_what_is_above(gl_context: OffscreenGLContext) -> None:
    # 立体のまとめる物は、カメラ制御が撮らなければ中を集めない 集めたことにすると、描く側は手前の
    # まとめる物の組を見つけられずに止まり、外枠は受けない配置を受ける（#679 の審査）
    shape = _shape(True)
    renderer = FrameRenderer(_project(shape), context=gl_context)
    parts = ["グループ", "合成", "合成1", "外合成"]
    apart: list[str] = []
    try:
        for at, reach, names in itertools.product(
            range(3), (0, 1, 2), itertools.product(parts, repeat=2)
        ):
            clips = [PARTS[name](number) for number, name in enumerate(names)]
            clips.insert(at, _solid(_group(reach, as_one=True, pos_x=40.0)))
            gap = _gap(renderer, _project(*clips, shape))
            if gap is None or gap > 1.75:
                apart.append(f"{at} {reach} {'→'.join(names)}: {gap}")
    finally:
        renderer.close()
    assert not apart, "\n".join(apart[:20])


def test_a_filmed_solid_group_takes_what_is_above() -> None:
    # カメラ制御が撮ると、集めた絵を立方体の面に貼る 集めないことにすると、面に貼った字の外枠が
    # 平らに描いた所に出る
    solid = _solid(_group(0, as_one=True))
    alone = _box(solid, _shape(True))
    filmed = _box(_camera(), solid, _shape(True))
    assert [stage.clip.id == solid.id for stage in alone] == [False]
    assert [stage.clip.id == solid.id for stage in filmed] == [False, True]
    assert filmed[1].camera is not None


def test_nothing_past_the_depth_limit_has_stages() -> None:
    # 描く側は深さの上限で、まとめる物も中の物も描かない 段を返すと、見えない絵を掴める
    groups = [_group(0, as_one=True) for _ in range(MAX_SCENE_DEPTH)]
    assert len(_box(*groups, _shape(True))) == MAX_SCENE_DEPTH + 1
    assert _box(_group(0, as_one=True), *groups, _shape(True)) == ()


@pytest.mark.parametrize("side", [-1.0, 1.0])
def test_a_picture_partly_behind_the_camera_keeps_its_parts(
    gl_context: OffscreenGLContext, side: float
) -> None:
    # まとめた絵の画面の隅がカメラの後ろへ回っても、見えている中の物は描かれる 四隅から写しを
    # 作ると、外枠が消えて掴めず、はみ出しの検査も黙って測らない（#679 の審査）
    camera = _camera()
    assert camera.source is not None
    close = {"pos_x": 0.0, "target_x": 0.0, "roll": 0.0, "pos_z": -90.0}
    params = {**camera.source.params, **{k: AnimatedValue(v) for k, v in close.items()}}
    camera = replace(camera, source=replace(camera.source, params=params))
    group = _group(0, as_one=True, rotation_y=60.0 * side)
    shape = _placed(
        Clip(
            timeline_start=0,
            duration=10,
            source=SHAPE.create(shape="rectangle", width=8.0, height=5.0),
        )
    )
    project = _project(camera, group, shape)
    renderer = FrameRenderer(project, context=gl_context)
    try:
        gap = _gap(renderer, project)
    finally:
        renderer.close()
    # 10 倍ほどに広がるので、絵の縁のにじみも同じだけ広がる
    assert gap is not None and gap < 6.0
