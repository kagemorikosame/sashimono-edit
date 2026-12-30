"""配置のテンプレート（設定パネルの「揃える」 左上・上の中央・中央など 9 か所）

X・Y の数を打たずに、見えている範囲ごと画面の端や中央へ寄せる（利用者の要望）
大きさは描く側の枠から取る 数を自分で出すと、画素で置いた素材や回した絵で端がずれる
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

import pytest
from PySide6.QtWidgets import QApplication, QToolButton

from sashimono.core.commands.fixed import with_fixed_items
from sashimono.core.model import (
    GROUP_AS_ONE,
    GROUP_KIND,
    GROUP_LAYERS,
    AnimatedValue,
    Clip,
    GeneratedSource,
    Project,
)
from sashimono.effects.sources import CAMERA
from sashimono.engine.render.region_outline import region_corners
from sashimono.ui.main_window import MainWindow
from sashimono.ui.preview_handles import ALIGNMENTS, Grip, Hit, bounding_box
from sashimono.ui.region_handles import region_changes, to_region
from tests.ui.test_preview_handles import (
    MakeWidget,
    _apply,
    _clip,
    _drag,
    _media,
    _project,
    _Recorder,
    _value,
    make_widget,
)
from tests.ui.test_preview_snap import _placed_at
from tests.ui.test_region_handles import _number, _region, _with
from tests.ui.test_region_handles import _placed as _moved

__all__ = ["make_widget"]


class TestThePreview:
    @pytest.mark.parametrize(
        ("anchor", "x", "y"),
        [
            # 160 × 90 の絵を 320 × 180 の画面へ 左上なら中心は (80, 45) で、X -80・Y +45
            ("top_left", -80.0, 45.0),
            ("top", 0.0, 45.0),
            ("bottom_right", 80.0, -45.0),
            ("left", -80.0, 0.0),
        ],
    )
    def test_it_puts_the_edges_on_the_screen(
        self, make_widget: MakeWidget, anchor: str, x: float, y: float
    ) -> None:
        # Y は上が正 上へ寄せたら Y が増える 逆だと上の中央を選んで下へ行く
        clip = _clip(_media())
        project, _ = _project(clip)
        widget = make_widget(project, clip.id)
        seen = _Recorder(widget)
        assert widget.align_selected(anchor)
        moved = _apply(project, seen.committed[0][0])
        assert _value(moved, clip.id, "pos_x") == pytest.approx(x)
        assert _value(moved, clip.id, "pos_y") == pytest.approx(y)

    def test_the_middle_brings_it_back(self, make_widget: MakeWidget) -> None:
        # 中央へ揃えても位置が 0 に戻らないと、
        # ずらした絵を画面の真ん中へ戻す手段が手で数字を打つしかない
        clip = _clip(_media())
        project, _ = _project(clip)
        project = _placed_at(project, clip, 30.0)
        widget = make_widget(project, clip.id)
        seen = _Recorder(widget)
        assert widget.align_selected("center")
        moved = _apply(project, seen.committed[0][0])
        assert _value(moved, clip.id, "pos_x") == pytest.approx(0.0)

    def test_nothing_is_done_without_a_picture(self, make_widget: MakeWidget) -> None:
        # 今のコマに映っていない物は大きさが分からない 寄せずに断る
        clip = _clip(_media(), start=100)
        project, _ = _project(clip)
        widget = make_widget(project, clip.id)
        seen = _Recorder(widget)
        assert not widget.align_selected("center")
        assert seen.committed == []

    @pytest.mark.parametrize("hidden_by", ["disabled", "muted", "other_solo"])
    def test_a_clip_not_on_the_screen_is_not_aligned(
        self, make_widget: MakeWidget, hidden_by: str
    ) -> None:
        # 壊れると、AI の〔揃える〕が無効・ミュート・ほかのソロで映っていない絵を動かして
        # 「揃えた」と答える 画面では外枠が出ず人は揃えられないので、人と AI の相手が食い違う
        clip = _clip(_media())
        if hidden_by == "disabled":
            clip = replace(clip, enabled=False)
        project, _ = _project(clip, _clip(_media("ソロ.png")))
        timeline = project.timeline
        first, second = timeline.tracks
        if hidden_by == "muted":
            first = replace(first, muted=True)
        elif hidden_by == "other_solo":
            second = replace(second, solo=True)
        project = project.with_timeline(replace(timeline, tracks=(first, second)))
        widget = make_widget(project, clip.id)
        seen = _Recorder(widget)
        assert widget.alignment_commands(clip.id, "top_left") is None
        assert not widget.align_selected("top_left")
        assert seen.committed == []


class TestTheInspector:
    def test_the_nine_buttons_reach_the_clip(self, qt_application: QApplication) -> None:
        # 設定パネルの 9 つのボタンから窓を通ってプレビューまで届き、1 段で積まれる
        del qt_application
        clip = _clip(_media())
        project, _ = _project(clip)
        window = MainWindow(project, confirm_unsaved=False)
        try:
            window._timeline.select(clip.id)
            names = {
                button.objectName()
                for button in window._inspector.findChildren(QToolButton)
                if button.objectName().startswith("align_")
            }
            assert names == {f"align_{name}" for name, *_ in ALIGNMENTS}
            button = window._inspector.findChild(QToolButton, "align_top_left")
            assert button is not None
            before = window.document.project
            button.click()
            assert _value(window.document.project, clip.id, "pos_x") == pytest.approx(-80.0)
            window.undo()
            assert window.document.project == before
        finally:
            window.close()

    def test_a_text_without_placement_shows_none(self, qt_application: QApplication) -> None:
        # 置く位置を持たない物（空のプロジェクト）では出さない
        del qt_application
        window = MainWindow(Project.create(), confirm_unsaved=False)
        try:
            assert window._inspector.findChild(QToolButton, "align_center") is None
        finally:
            window.close()


def _carrying(as_one: bool, **values: float) -> Clip:
    source = GeneratedSource(kind=GROUP_KIND, params={GROUP_LAYERS: 0, GROUP_AS_ONE: as_one})
    clip = with_fixed_items(Clip(timeline_start=0, duration=60, source=source), picture=True)
    return _moved(clip, **values)


@pytest.mark.parametrize("target", [True, False])
def test_a_clip_in_one_picture_lands_on_the_middle(make_widget: MakeWidget, target: bool) -> None:
    # まとめた絵が 60 右へ動いて半分になる 枠が動く前の所のままだと、中央へ揃えても X が 0 のまま
    # で、画面の絵は右へ 60 ずれて残る
    clip = replace(_clip(_media()), group_target=target)
    project, _ = _project(_carrying(True, pos_x=60.0, scale=50.0), clip)
    widget = make_widget(project, clip.id)
    outline = widget.outline_of(clip)
    assert outline is not None
    assert outline.corners[0] == pytest.approx((180.0, 67.5))
    assert outline.corners[2] == pytest.approx((260.0, 112.5))
    seen = _Recorder(widget)
    assert widget.align_selected("center")
    moved = _apply(project, seen.committed[0][0])
    assert _value(moved, clip.id, "pos_x") == pytest.approx(-120.0, abs=0.05)


@pytest.mark.parametrize("as_one", [True, False])
def test_the_region_frame_moves_with_the_picture(make_widget: MakeWidget, as_one: bool) -> None:
    # 範囲の枠だけ動く前の所に出ると、掴んで動かした範囲と、画面のぼかしの場所が合わない
    clip = _with(_clip(_media()), region := _region())
    project, _ = _project(_carrying(as_one, pos_x=60.0, scale=50.0), clip)
    widget = make_widget(project, clip.id)
    assert widget.region_effect == region.id
    found = widget._region()
    assert found is not None
    assert found[3].corners[0] == pytest.approx((220.0, 80.0))
    assert found[3].corners[2] == pytest.approx((240.0, 90.0))


def _tilted_camera() -> Clip:
    source = CAMERA.create()
    for name, value in (("pos_x", 600.0), ("pos_y", 150.0), ("pos_z", -500.0), ("roll", 10.0)):
        source = source.with_param(name, AnimatedValue(value))
    return Clip(timeline_start=0, duration=60, source=source)


#: 斜めに撮る並び まとめた絵ごと撮る・クリップを直に撮る・まとめた絵の中で撮る
TILTED: dict[str, Callable[[], tuple[Clip, ...]]] = {
    "絵ごと": lambda: (_tilted_camera(), _carrying(True, rotation_y=-25.0)),
    "直に": lambda: (_tilted_camera(),),
    "中で": lambda: (_carrying(True, pos_x=20.0, scale=80.0), _tilted_camera()),
}


@pytest.mark.parametrize("way", list(TILTED))
@pytest.mark.parametrize("corner", range(4))
def test_a_seen_corner_of_a_region_is_where_it_is_grabbed(
    make_widget: MakeWidget, way: str, corner: int
) -> None:
    # 斜めの写しを 1 次で近づけて戻すと、角を 1 画素動かしただけで幅が何倍にも飛ぶ
    region = _region(center_x=30.0, region_width=60.0, region_height=30.0)
    clip = _with(_clip(_media()), region)
    project, _ = _project(*TILTED[way](), clip)
    widget = make_widget(project, clip.id)
    found = widget._region()
    assert found is not None
    frame = found[3]
    wanted = region_corners(frame.values)[corner]
    assert to_region(frame, frame.corners[corner]) == pytest.approx(wanted, abs=1e-6)
    grabbed = frame.corners[corner]
    hit = Hit(Grip.SCALE, corner)
    still = region_changes(frame, hit, grabbed, grabbed)
    assert still == pytest.approx({name: frame.values[name] for name in still}, abs=1e-6)
    # 描いた所へ来る値の角まで引けば、ちょうどその大きさになる
    x, y = wanted
    side = (1.0 if corner in (1, 2) else -1.0, 1.0 if corner < 2 else -1.0)
    target = frame.to_canvas.apply((x + 7.0 * side[0], y + 4.0 * side[1]))
    assert target is not None
    grown = region_changes(frame, hit, grabbed, target)
    assert grown["region_width"] == pytest.approx(67.0)
    assert grown["region_height"] == pytest.approx(34.0)


@pytest.mark.parametrize("way", list(TILTED))
def test_dragging_a_seen_region_goes_through_the_window(make_widget: MakeWidget, way: str) -> None:
    # 計算が合っていても、窓が別の枠を掴んでいれば範囲は飛ぶ
    region = _region(center_x=30.0, region_width=60.0, region_height=30.0)
    clip = _with(_clip(_media()), region)
    project, _ = _project(*TILTED[way](), clip)
    widget = make_widget(project, clip.id)
    found = widget._region()
    assert found is not None
    frame = found[3]
    target = frame.to_canvas.apply((70.0, -9.0))
    assert target is not None
    seen = _Recorder(widget)
    _drag(widget, frame.corners[2], target)
    moved = _apply(project, seen.committed[0][0])
    assert _number(moved, clip.id, region.id, "region_width") == pytest.approx(70.0, abs=0.01)
    assert _number(moved, clip.id, region.id, "region_height") == pytest.approx(34.0, abs=0.01)


@pytest.mark.parametrize("way", list(TILTED))
def test_a_filmed_clip_lands_on_the_middle(make_widget: MakeWidget, way: str) -> None:
    # 画面のずれをそのまま足すと、遠近の分だけ寄せ過ぎる 揃えた後の枠が真ん中に来るかで見る
    clip = _moved(_clip(_media()), pos_x=25.0, scale=40.0)
    project, _ = _project(*TILTED[way](), clip)
    widget = make_widget(project, clip.id)
    seen = _Recorder(widget)
    assert widget.align_selected("center")
    moved = _apply(project, seen.committed[0][0])
    placed = moved.timeline.locate_clip(clip.id)
    assert placed is not None
    outline = make_widget(moved, clip.id).outline_of(placed[1])
    assert outline is not None
    left, top, right, bottom = bounding_box(outline.corners)
    assert (left + right) / 2.0 == pytest.approx(160.0, abs=0.05)
    assert (top + bottom) / 2.0 == pytest.approx(90.0, abs=0.05)


@pytest.mark.parametrize("way", list(TILTED))
@pytest.mark.parametrize("corner", [None, 0, 2])
def test_a_small_drag_of_a_filmed_clip_stays_small(
    make_widget: MakeWidget, way: str, corner: int | None
) -> None:
    # 掴んだ所を絶対の座標として読むと、触っただけで位置や大きさが飛ぶ
    clip = _moved(_clip(_media()), scale=40.0)
    project, _ = _project(*TILTED[way](), clip)
    widget = make_widget(project, clip.id)
    # 画面の中央への磁石は、わざと大きく動かす
    widget.set_snap(False, 1)
    outline = widget.outline_of(clip)
    assert outline is not None
    left, top, right, bottom = bounding_box(outline.corners)
    x, y = (
        ((left + right) / 2.0, (top + bottom) / 2.0) if corner is None else outline.corners[corner]
    )
    seen = _Recorder(widget)
    _drag(widget, (x, y), (x + 1.0, y + 1.0))
    moved = _apply(project, seen.committed[0][0])
    assert abs(_value(moved, clip.id, "pos_x")) <= 1.5
    assert abs(_value(moved, clip.id, "scale") - 40.0) <= 3.0
