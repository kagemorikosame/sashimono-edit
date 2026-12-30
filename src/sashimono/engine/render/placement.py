"""描いた絵が画面のどこに来るか グループ制御・まとめた 1 枚の絵・カメラ制御まで通した外枠

:mod:`sashimono.engine.render.outline` はクリップ 1 本ぶんの置き方を計算する ここはその前後で、
どのグループ制御が掛かり、どの 1 枚の絵に入り、どのカメラが撮るかの段
（:class:`~sashimono.core.model.PictureWalk` 描く側と同じ分け方）を順に通す
プレビューの外枠と、書き出し前のはみ出しの検査が同じ物を使う 別々に組むと、グループ制御の対象から
外した字幕がまとめた絵ごと動いた時に、片方だけ動く前の所を指す（#679 の審査）
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace

from sashimono.core.model import (
    Clip,
    Effect,
    EffectId,
    PictureStage,
    PictureWalk,
    Project,
    Timeline,
    Track,
)
from sashimono.engine.camera3d import CameraView, camera_view, flat_effects, plane_option
from sashimono.engine.render.groups import grouped
from sashimono.engine.render.outline import (
    Extent,
    Outline,
    camera_map,
    clip_outline,
    seen_by_camera,
)
from sashimono.engine.render.plane_map import PlaneMap
from sashimono.engine.render.region_outline import RegionFrame, framed, region_frame
from sashimono.engine.shapes3d import stands_in_3d

__all__ = [
    "canvas_map",
    "placed_outline",
    "placed_region",
    "stages_of",
    "whole_map",
]


def stages_of(
    project: Project,
    timeline: Timeline,
    track: Track,
    frame: int,
    *,
    through_camera: bool = True,
    depth: int = 0,
) -> tuple[PictureStage, ...]:
    """``timeline`` の ``frame`` で ``track`` の絵が通る段 描かれなければ空

    ``depth`` は ``timeline`` を描く入れ子の深さ（置いたシーンの中なら 1 から）
    """
    walk = PictureWalk(
        timeline.picture_tracks(),
        timeline.active_picture_tracks(),
        frame,
        stands=stands_in_3d,
        draws=project.draws_clip,
        through_camera=through_camera,
        depth=depth,
    )
    return walk.stages(track.id)


@dataclass(frozen=True, slots=True)
class _Film:
    """カメラ制御が撮るクリップの、平らな絵を作る側と 3D に置く側"""

    flat: Clip
    placing: tuple[Effect, ...]
    view: CameraView
    facing: str


def _film(project: Project, shown: Clip, camera: Clip, frame: int) -> _Film | None:
    if camera.source is None:
        return None
    flat, placing = flat_effects(shown.effects)
    settings = project.settings
    view = camera_view(
        camera.source.params,
        frame - camera.timeline_start,
        settings.resolution,
        camera.effects,
        rate=settings.frame_rate,
        start=camera.timeline_start,
    )
    # カメラ制御オプションは描く側と同じく、固定の変形でない側に残っている物を見る
    facing, _cull = plane_option(flat, frame - shown.timeline_start)
    return _Film(replace(shown, effects=flat), placing, view, facing)


def whole_map(
    project: Project, stage: PictureStage, frame: int, canvas: tuple[int, int]
) -> PlaneMap | None:
    """画面いっぱいの絵（まとめた 1 枚の絵・シーン）を ``stage`` で置いた時の、中の点の写し

    外枠の計算はこの種類のクリップには枠を出さないので、同じ配置を持つ画面いっぱいの絵として測る
    描く側の ``_draw_nested`` も画面いっぱいに置いてから配置を掛ける カメラの後ろへ回った隅が
    あっても写しは返す 見えている中の物の枠まで消さない（#679 の審査）
    """
    width, height = float(max(canvas[0], 1)), float(max(canvas[1], 1))
    stand_in = replace(stage.clip, scene_id=None, media_id=None, source=None)
    shown = grouped(stand_in, stage.groups, frame)
    film = _film(project, shown, stage.camera[1], frame) if stage.camera is not None else None
    if stage.camera is not None and film is None:
        return None
    flat = clip_outline(
        project,
        film.flat if film is not None else shown,
        frame,
        canvas=canvas,
        extent=((0.0, 0.0, width, height), canvas),
    )
    if flat is None:
        return None
    left, right, _, below = flat.corners
    placed = PlaneMap(
        (
            ((right[0] - left[0]) / width, (below[0] - left[0]) / height, left[0]),
            ((right[1] - left[1]) / width, (below[1] - left[1]) / height, left[1]),
            (0.0, 0.0, 1.0),
        )
    )
    if film is None:
        return placed
    own = frame - stage.clip.timeline_start
    return placed.then(camera_map(flat, film.placing, own, film.view, canvas, film.facing))


def canvas_map(
    project: Project, stages: Sequence[PictureStage], frame: int, canvas: tuple[int, int]
) -> PlaneMap | None:
    """画面いっぱいの絵を ``stages`` の順に置いた時の、中の点の写し 段が無ければそのまま"""
    whole = PlaneMap.identity()
    for stage in stages:
        found = whole_map(project, stage, frame, canvas)
        if found is None:
            return None
        whole = whole.then(found)
    return whole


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
    shown = grouped(clip, first.groups, frame)
    if first.camera is None:
        outline = clip_outline(project, shown, frame, canvas=canvas, extent=extent)
    else:
        film = _film(project, shown, first.camera[1], frame)
        if film is None:
            return None
        flat = clip_outline(project, film.flat, frame, canvas=canvas, extent=extent)
        if flat is None:
            return None
        own = frame - clip.timeline_start
        outline = seen_by_camera(flat, film.placing, own, film.view, canvas, film.facing)
    if outline is None:
        return None
    if first.groups:
        outline = replace(outline, approximate=True)
    if len(stages) == 1:
        return outline
    outer = canvas_map(project, stages[1:], frame, canvas)
    if outer is None:
        return None
    corners = [outer.apply(corner) for corner in outline.corners]
    first_corner, second, third, fourth = corners
    if first_corner is None or second is None or third is None or fourth is None:
        return None
    return Outline(
        corners=(first_corner, second, third, fourth),
        pivot=None if outline.pivot is None else outer.apply(outline.pivot),
        approximate=True,
    )


def placed_region(
    project: Project,
    clip: Clip,
    effect_id: EffectId,
    stages: Sequence[PictureStage],
    frame: int,
    *,
    canvas: tuple[int, int],
    extent: Extent | None = None,
) -> RegionFrame | None:
    """``clip`` に積んだ範囲の枠を ``stages`` の順に置いた物 出せなければ ``None``

    カメラで斜めに撮ると写しは射影になる 1 次の写しで近づけると、描いた角を掴んだ所が範囲の
    別の所と読まれ、少し動かしただけで幅が何倍にも飛ぶ 行きと同じ行列から戻す（#679 の審査）
    """
    if not stages:
        return region_frame(project, clip, effect_id, frame, canvas=canvas, extent=extent)
    first = stages[0]
    shown = grouped(clip, first.groups, frame)
    outer = canvas_map(project, stages[1:], frame, canvas)
    if outer is None:
        return None
    if first.camera is None:
        region = region_frame(project, shown, effect_id, frame, canvas=canvas, extent=extent)
    else:
        film = _film(project, shown, first.camera[1], frame)
        if film is None:
            return None
        region = region_frame(project, film.flat, effect_id, frame, canvas=canvas, extent=extent)
        flat = clip_outline(project, film.flat, frame, canvas=canvas, extent=extent)
        if flat is None:
            return None
        own = frame - clip.timeline_start
        seen = camera_map(flat, film.placing, own, film.view, canvas, film.facing)
        outer = seen.then(outer)
    if region is None or (first.camera is None and len(stages) == 1):
        return region
    return framed(region.to_canvas.then(outer), region.values, True)
