"""グループ制御の受け持つ範囲をタイムラインで見せる（利用者の要望）

受け持つトラックの、グループ制御の時間の幅に薄い色を敷き、グループ制御の頭から括弧を引く
対象レイヤー数が 0（手前のすべて）なら並びの端まで 窓は表示しない（オフスクリーン）
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

import pytest
from PySide6.QtWidgets import QApplication

from sashimono.core.model import (
    GROUP_AS_ONE,
    GROUP_KIND,
    GROUP_LAYERS,
    Clip,
    GeneratedSource,
    LayerMode,
    PictureStage,
    PictureWalk,
    Project,
    ProjectSettings,
    Track,
    TrackId,
    TrackKind,
)
from sashimono.effects.sources import TEXT
from sashimono.engine.cache import MediaAnalyzer
from sashimono.ui.timeline import TimelineView
from sashimono.ui.timeline.group_reach import GroupReach, group_reach
from sashimono.ui.timeline.layout import TimelineLayout


def _group(layers: int) -> Clip:
    return Clip(
        timeline_start=20,
        duration=40,
        source=GeneratedSource(kind=GROUP_KIND, params={GROUP_LAYERS: layers}),
    )


def _text() -> Clip:
    return Clip(timeline_start=0, duration=120, source=TEXT.create())


@pytest.fixture
def views(qt_application: QApplication) -> Iterator[list[TimelineView]]:
    del qt_application
    made: list[TimelineView] = []
    yield made
    for view in made:
        view.deleteLater()


def _view(views: list[TimelineView], *tracks: Track, mode: str = LayerMode.MIXED) -> TimelineView:
    base = Project.create(ProjectSettings(layer_mode=mode))
    project = base.with_timeline(replace(base.timeline, tracks=tracks))
    view = TimelineView(project, MediaAnalyzer(sample_rate=48000, channels=2))
    view.resize(900, 400)
    view._layout = TimelineLayout(pixels_per_frame=4.0)
    views.append(view)
    return view


def _band(view: TimelineView, name: str) -> tuple[int, int]:
    band = next(b for b in view.view_layout.bands(view.project.timeline) if b.track.name == name)
    return band.top, band.bottom


def _reach(view: TimelineView) -> list[GroupReach]:
    return group_reach(view.view_layout, view.project.timeline, view.width(), view.height())


def test_one_layer_in_front_is_marked(views: list[TimelineView]) -> None:
    # 何を受け持つのかが見えないと、対象レイヤー数を変えても何が動くのか分からない
    view = _view(
        views,
        Track(TrackKind.MIXED, "レイヤー 1", (_group(1),)),
        Track(TrackKind.MIXED, "レイヤー 2", (_text(),)),
        Track(TrackKind.MIXED, "レイヤー 3", (_text(),)),
    )
    (reach,) = _reach(view)
    (area,) = reach.areas
    assert (area.top(), area.bottom() + 1) == _band(view, "レイヤー 2")
    # 横はグループ制御の時間の幅だけ
    assert area.left() == int(view.view_layout.frame_to_x(20))
    assert area.right() + 1 == int(view.view_layout.frame_to_x(60))
    assert reach.bracket_top == _band(view, "レイヤー 1")[0]
    assert reach.bracket_bottom == _band(view, "レイヤー 2")[1]


def test_zero_reaches_to_the_end(views: list[TimelineView]) -> None:
    # 0（手前のすべて）のときも、どこまで受け持つかが見えるように並びの端まで
    view = _view(
        views,
        Track(TrackKind.MIXED, "レイヤー 1", ()),
        Track(TrackKind.MIXED, "レイヤー 2", (_group(0),)),
        Track(TrackKind.MIXED, "レイヤー 3", ()),
        Track(TrackKind.MIXED, "レイヤー 4", ()),
    )
    (reach,) = _reach(view)
    assert [area.top() for area in reach.areas] == [
        _band(view, "レイヤー 3")[0],
        _band(view, "レイヤー 4")[0],
    ]
    assert reach.bracket_bottom == _band(view, "レイヤー 4")[1]


def test_separated_video_tracks_mark_the_track_drawn_in_front(views: list[TimelineView]) -> None:
    # 分ける方式では手前の V は画面で上にある 括弧も上へ伸びる
    view = _view(
        views,
        Track(TrackKind.VIDEO, "V1", (_group(1),)),
        Track(TrackKind.VIDEO, "V2", (_text(),)),
        mode=LayerMode.SEPARATED,
    )
    (reach,) = _reach(view)
    (area,) = reach.areas
    assert area.top() == _band(view, "V2")[0]
    assert reach.bracket_top == _band(view, "V2")[0]
    assert reach.bracket_bottom == _band(view, "V1")[1]


def test_the_tint_is_painted(views: list[TimelineView]) -> None:
    # 計算だけあって描かれていないと、見ても分からない
    view = _view(
        views,
        Track(TrackKind.MIXED, "レイヤー 1", (_group(1),)),
        Track(TrackKind.MIXED, "レイヤー 2", ()),
    )
    image = view.grab().toImage()
    top, bottom = _band(view, "レイヤー 2")
    y = (top + bottom) // 2
    inside = image.pixelColor(int(view.view_layout.frame_to_x(40)), y)
    outside = image.pixelColor(int(view.view_layout.frame_to_x(100)), y)
    assert inside != outside


def test_a_disabled_group_has_no_reach(views: list[TimelineView]) -> None:
    # 描画へ効かないグループの範囲を残すと、有効な制御に見える
    disabled = replace(_group(1), enabled=False)
    view = _view(
        views,
        Track(TrackKind.MIXED, "レイヤー 1", (disabled,)),
        Track(TrackKind.MIXED, "レイヤー 2", (_text(),)),
    )
    assert _reach(view) == []


def _camera(layers: int, start: int = 20) -> Clip:
    from sashimono.core.model import CAMERA_KIND, CAMERA_LAYERS

    return Clip(
        timeline_start=start,
        duration=40,
        source=GeneratedSource(kind=CAMERA_KIND, params={CAMERA_LAYERS: layers}),
    )


def test_a_camera_control_is_marked_too(views: list[TimelineView]) -> None:
    # カメラ制御も下のトラックを受け持つ（#592） どれを撮るのかが見えないと、対象レイヤー数を
    # 変えても何がカメラに入ったのか分からない
    view = _view(
        views,
        Track(TrackKind.MIXED, "レイヤー 1", (_camera(0),)),
        Track(TrackKind.MIXED, "レイヤー 2", (_text(),)),
        Track(TrackKind.MIXED, "レイヤー 3", (_text(),)),
    )
    (reach,) = _reach(view)
    assert [area.top() for area in reach.areas] == [
        _band(view, "レイヤー 2")[0],
        _band(view, "レイヤー 3")[0],
    ]


def test_a_nearer_camera_cuts_the_reach(views: list[TimelineView]) -> None:
    # 手前にもう 1 つカメラ制御があると、そこから先はそちらが撮る（AviUtl2 と同じ）
    view = _view(
        views,
        Track(TrackKind.MIXED, "レイヤー 1", (_camera(0),)),
        Track(TrackKind.MIXED, "レイヤー 2", (_text(),)),
        Track(TrackKind.MIXED, "レイヤー 3", (_camera(0),)),
        Track(TrackKind.MIXED, "レイヤー 4", (_text(),)),
    )
    first, second = sorted(_reach(view), key=lambda reach: reach.bracket_top)
    assert [area.top() for area in first.areas] == [_band(view, "レイヤー 2")[0]]
    assert [area.top() for area in second.areas] == [_band(view, "レイヤー 4")[0]]


def test_what_is_off_target_is_left_unmarked(views: list[TimelineView]) -> None:
    # 動かない物の上まで色が付くと、外したのに受け持っているように見える
    view = _view(
        views,
        Track(TrackKind.MIXED, "レイヤー 1", (_group(1),)),
        Track(
            TrackKind.MIXED,
            "レイヤー 2",
            (
                Clip(timeline_start=30, duration=10, source=TEXT.create(), group_target=False),
                Clip(timeline_start=40, duration=50, source=TEXT.create()),
            ),
        ),
    )
    (reach,) = _reach(view)
    x = view.view_layout.frame_to_x
    assert [(a.left(), a.right() + 1) for a in reach.areas] == [
        (int(x(20)), int(x(30))),
        (int(x(40)), int(x(60))),
    ]


def test_an_inner_group_off_target_cuts_the_outer_reach(views: list[TimelineView]) -> None:
    # 内のグループを外すと、その受け持つ物も外のグループでは動かない 色を残すと逆に読める
    view = _view(
        views,
        Track(TrackKind.MIXED, "レイヤー 1", (_group(0),)),
        Track(TrackKind.MIXED, "レイヤー 2", (replace(_group(1), group_target=False),)),
        Track(TrackKind.MIXED, "レイヤー 3", (_text(),)),
        Track(TrackKind.MIXED, "レイヤー 4", (_text(),)),
    )
    outer, inner = sorted(_reach(view), key=lambda reach: reach.bracket_top)
    assert [area.top() for area in outer.areas] == [_band(view, "レイヤー 4")[0]]
    assert [area.top() for area in inner.areas] == [_band(view, "レイヤー 3")[0]]


@pytest.mark.parametrize(("as_one", "left"), [(False, 0), (True, 1)])
def test_one_picture_carries_what_is_off_target(
    views: list[TimelineView], as_one: bool, left: int
) -> None:
    # まとめた絵に入った物は、外してあっても絵ごと動く 色を抜くと動かない物に見える
    composite = _group(1)
    assert composite.source is not None
    composite = replace(composite, source=composite.source.with_param(GROUP_AS_ONE, as_one))
    view = _view(
        views,
        Track(TrackKind.MIXED, "レイヤー 1", (_group(0),)),
        Track(TrackKind.MIXED, "レイヤー 2", (composite,)),
        Track(TrackKind.MIXED, "レイヤー 3", (replace(_text(), group_target=False),)),
    )
    outer, inner = sorted(_reach(view), key=lambda reach: reach.bracket_top)
    band = _band(view, "レイヤー 3")[0]
    assert [area.top() for area in outer.areas].count(band) == left
    assert len(inner.areas) == left


def _asked(monkeypatch: pytest.MonkeyPatch) -> list[TrackId]:
    """段をたどったトラック（たどるたびに 1 つ増える）"""
    asked: list[TrackId] = []
    stages = PictureWalk.stages

    def counted(self: PictureWalk, track_id: TrackId) -> tuple[PictureStage, ...]:
        asked.append(track_id)
        return stages(self, track_id)

    monkeypatch.setattr(PictureWalk, "stages", counted)
    return asked


def test_groups_over_the_same_track_share_the_answer(
    views: list[TimelineView], monkeypatch: pytest.MonkeyPatch
) -> None:
    # グループごとにたどり直すと、重ねたグループの数だけ掛け算で重くなり、再生ヘッドが引っ掛かる
    text = replace(_text(), group_target=False)
    view = _view(
        views,
        *(Track(TrackKind.MIXED, f"グループ {n}", (_group(0),)) for n in range(6)),
        *(Track(TrackKind.MIXED, f"字幕 {n}", (text,)) for n in range(6)),
    )
    asked = _asked(monkeypatch)
    assert len(_reach(view)) == 6
    # 受け持たれるトラック（奥の 1 本を除く）ごとに 1 度
    assert len(asked) == len(set(asked)) == 11


def test_only_what_is_on_the_screen_is_asked(
    views: list[TimelineView], monkeypatch: pytest.MonkeyPatch
) -> None:
    # 再生ヘッドが動くたびに呼ばれる グループの全部の時間を見ると、4000 本で 1 回に 1 秒を超えた
    clips = tuple(
        Clip(timeline_start=n * 10, duration=10, source=TEXT.create(), group_target=n > 0)
        for n in range(500)
    )
    group = replace(_group(0), timeline_start=0, duration=5000)
    view = _view(
        views,
        Track(TrackKind.MIXED, "レイヤー 1", (group,)),
        Track(TrackKind.MIXED, "レイヤー 2", clips),
    )
    asked = _asked(monkeypatch)
    (reach,) = _reach(view)
    # 900 画素に 1 フレーム 4 画素 見えるのは 225 フレームまで
    assert len(asked) <= 24
    x = view.view_layout.frame_to_x
    assert [area.left() for area in reach.areas] == [int(x(10))]
