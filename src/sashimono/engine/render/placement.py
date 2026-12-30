"""描いた絵が画面のどこに来るか グループ制御・まとめた 1 枚の絵・カメラ制御まで通した外枠

:mod:`sashimono.engine.render.outline` はクリップ 1 本ぶんの置き方を計算する ここはその前後で、
どのグループ制御が掛かり、どの 1 枚の絵に入り、どのカメラが撮るかの段
（:func:`~sashimono.core.model.picture_stages` 描く側と同じ分け方）を順に通す
プレビューの外枠と、書き出し前のはみ出しの検査が同じ物を使う 別々に組むと、グループ制御の対象から
外した字幕がまとめた絵ごと動いた時に、片方だけ動く前の所を指す（#679 の審査）
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace

import numpy as np

from sashimono.core.model import Clip, PictureStage, Project, Timeline, Track, picture_stages
from sashimono.engine.camera3d import camera_view, flat_effects, plane_option
from sashimono.engine.render.groups import grouped
from sashimono.engine.render.outline import Extent, Outline, Point, clip_outline, seen_by_camera
from sashimono.engine.render.region_outline import RegionFrame

__all__ = [
    "PointMap",
    "canvas_map",
    "placed_outline",
    "placed_region",
    "stages_of",
    "whole_map",
]

#: 絵の中の点（合成の画素）を、置いた先の画素へ写す カメラの後ろへ回った点は ``None``
type PointMap = Callable[[Point], Point | None]


def stages_of(
    project: Project,
    timeline: Timeline,
    track: Track,
    frame: int,
    *,
    through_camera: bool = True,
) -> tuple[PictureStage, ...]:
    """``timeline`` の ``frame`` で ``track`` の絵が通る段 描かれなければ空"""
    return picture_stages(
        timeline.picture_tracks(),
        timeline.active_picture_tracks(),
        track.id,
        frame,
        draws=project.draws_clip,
        through_camera=through_camera,
    )


def _stage_outline(
    project: Project,
    clip: Clip,
    stage: PictureStage,
    frame: int,
    canvas: tuple[int, int],
    extent: Extent | None,
) -> Outline | None:
    """``clip`` を ``stage`` の置き方で置いた外枠"""
    shown = grouped(clip, stage.groups, frame)
    if stage.camera is None:
        return clip_outline(project, shown, frame, canvas=canvas, extent=extent)
    camera = stage.camera[1]
    if camera.source is None:
        return None
    flat, placing = flat_effects(shown.effects)
    outline = clip_outline(
        project, replace(shown, effects=flat), frame, canvas=canvas, extent=extent
    )
    if outline is None:
        return None
    settings = project.settings
    view = camera_view(
        camera.source.params,
        frame - camera.timeline_start,
        settings.resolution,
        camera.effects,
        rate=settings.frame_rate,
        start=camera.timeline_start,
    )
    own = frame - clip.timeline_start
    # カメラ制御オプションは描く側と同じく、固定の変形でない側に残っている物を見る
    facing, _cull = plane_option(flat, own)
    return seen_by_camera(outline, placing, own, view, canvas, facing)


def whole_map(
    project: Project, stage: PictureStage, frame: int, canvas: tuple[int, int]
) -> PointMap | None:
    """画面いっぱいの絵（まとめた 1 枚の絵・シーン）を ``stage`` で置いた時の、中の点の写し

    外枠の計算はこの種類のクリップには枠を出さないので、同じ配置を持つ画面いっぱいの絵として測る
    描く側の ``_draw_nested`` も画面いっぱいに置いてから配置を掛ける カメラで撮ると遠近が付くので、
    四隅の割合ではなく四隅から決まる射影で写す 枠を出せない置き方なら ``None``
    """
    width, height = float(max(canvas[0], 1)), float(max(canvas[1], 1))
    stand_in = replace(stage.clip, scene_id=None, media_id=None, source=None)
    outline = _stage_outline(
        project, stand_in, stage, frame, canvas, ((0.0, 0.0, width, height), canvas)
    )
    if outline is None:
        return None
    source = ((0.0, 0.0), (width, 0.0), (width, height), (0.0, height))
    rows: list[list[float]] = []
    wanted: list[float] = []
    for (x, y), (u, v) in zip(source, outline.corners, strict=True):
        rows.append([x, y, 1.0, 0.0, 0.0, 0.0, -x * u, -y * u])
        rows.append([0.0, 0.0, 0.0, x, y, 1.0, -x * v, -y * v])
        wanted += [u, v]
    try:
        a, b, c, d, e, f, g, h = (float(n) for n in np.linalg.solve(rows, wanted))
    except np.linalg.LinAlgError:
        # 真横から見た板は線に潰れ、中の点の行き先が決まらない
        return None

    def mapped(point: Point) -> Point | None:
        x, y = point
        depth = g * x + h * y + 1.0
        if depth <= 1e-9:
            return None
        return (a * x + b * y + c) / depth, (d * x + e * y + f) / depth

    return mapped


def canvas_map(
    project: Project, stages: Sequence[PictureStage], frame: int, canvas: tuple[int, int]
) -> PointMap | None:
    """画面いっぱいの絵を ``stages`` の順に置いた時の、中の点の写し 段が無ければそのまま"""
    maps: list[PointMap] = []
    for stage in stages:
        found = whole_map(project, stage, frame, canvas)
        if found is None:
            return None
        maps.append(found)

    def mapped(point: Point) -> Point | None:
        at: Point | None = point
        for step in maps:
            if at is None:
                return None
            at = step(at)
        return at

    return mapped


def placed_outline(
    project: Project,
    clip: Clip,
    stages: Sequence[PictureStage],
    frame: int,
    *,
    canvas: tuple[int, int],
    extent: Extent | None = None,
) -> Outline | None:
    """``clip`` を ``stages`` の順に置いた外枠 出せなければ ``None``

    ``clip`` は初めの段のクリップ（揃える計算が位置だけを変えた写しを渡せるように、別に受け取る）
    グループ制御・まとめた絵・カメラを通した枠は点線（``approximate``）にする 掴んで動かすのは
    クリップ自身の配置なので、指と絵の動きが合わない
    """
    if not stages:
        return clip_outline(project, clip, frame, canvas=canvas, extent=extent)
    first = stages[0]
    outline = _stage_outline(project, clip, first, frame, canvas, extent)
    if outline is None:
        return None
    if first.groups:
        outline = replace(outline, approximate=True)
    if len(stages) == 1:
        return outline
    outer = canvas_map(project, stages[1:], frame, canvas)
    if outer is None:
        return None
    corners = [outer(corner) for corner in outline.corners]
    first_corner, second, third, fourth = corners
    if first_corner is None or second is None or third is None or fourth is None:
        return None
    return Outline(
        corners=(first_corner, second, third, fourth),
        pivot=None if outline.pivot is None else outer(outline.pivot),
        approximate=True,
    )


def placed_region(
    project: Project,
    region: RegionFrame,
    stages: Sequence[PictureStage],
    frame: int,
    canvas: tuple[int, int],
) -> RegionFrame | None:
    """範囲の枠を、クリップの入ったまとめた絵の置き方で動かす 入っていなければそのまま"""
    if len(stages) < 2:
        return region
    outer = canvas_map(project, stages[1:], frame, canvas)
    if outer is None:
        return None
    a, b, c, d, e, f = region.to_canvas
    # 値の座標の 原点・右へ 1・上へ 1 の行き先から写しを組み直す
    corners = [outer(corner) for corner in region.corners]
    origin, right, up = outer((c, f)), outer((a + c, d + f)), outer((b + c, e + f))
    first, second, third, fourth = corners
    if first is None or second is None or third is None or fourth is None:
        return None
    if origin is None or right is None or up is None:
        return None
    return replace(
        region,
        corners=(first, second, third, fourth),
        to_canvas=(
            right[0] - origin[0],
            up[0] - origin[0],
            origin[0],
            right[1] - origin[1],
            up[1] - origin[1],
            origin[1],
        ),
        approximate=True,
    )
