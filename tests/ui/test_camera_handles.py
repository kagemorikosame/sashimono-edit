"""プレビューの上でカメラ制御を回す・寄せる取っ手（#592）"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import replace

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from sashimono.core.commands import AddClip, AddMedia, AddTrack, SetKeyframe, SetParam
from sashimono.core.commands.fixed import TRANSFORM_EFFECT_KIND
from sashimono.core.model import (
    AnimatedValue,
    Clip,
    Effect,
    Keyframe,
    ParamValue,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects.sources import CAMERA
from sashimono.ui.camera_handles import (
    ORBIT_DEGREES_PER_PIXEL,
    camera_commands,
    camera_start,
    dolly_values,
    orbit_values,
)
from sashimono.ui.preview_handles import KEYFRAME_DRAG_SHIFT_ALL
from sashimono.ui.workspace import Preferences
from tests.ui.test_preview_handles import (
    MakeWidget,
    _apply,
    _clip,
    _drag,
    _media,
    _Recorder,
    _send,
    make_widget,
)
from tests.ui.test_preview_handles import _project as _tracks_of

# 窓を作る係（fixture）は配置の取っ手の試験から借りる
__all__ = ["make_widget"]


def _start() -> dict[str, float]:
    return camera_start(CAMERA.create().params, 0)


def _distance(values: dict[str, float], start: dict[str, float]) -> float:
    return math.dist(
        (values["pos_x"], values["pos_y"], values["pos_z"]),
        (start["target_x"], start["target_y"], start["target_z"]),
    )


def _project(camera: Clip) -> Project:
    track = Track(kind=TrackKind.VIDEO, name="V1")
    return AddClip(track.id, camera).apply(AddTrack(track).apply(Project.create()))


def test_it_is_off_by_default() -> None:
    # 入れている間はプレビューで別のクリップを選べないので、知らない人が戸惑わない側
    assert Preferences().camera_handles is False


def test_the_start_is_the_default_camera() -> None:
    # 欄の無いカメラを既定で読まないと、掴んだ途端にカメラが原点へ飛ぶ
    start = _start()
    assert (start["pos_x"], start["pos_y"], start["pos_z"]) == (0.0, 0.0, -1024.0)


def test_orbit_keeps_the_distance_to_the_target() -> None:
    # 回すたびに距離が変わると、回しただけで寄ったり離れたりする
    start = _start()
    turned = orbit_values(start, 120.0, -60.0)
    assert _distance(turned, start) == pytest.approx(1024.0)


def test_dragging_right_turns_the_picture_right() -> None:
    # カメラは目標の左へ回る 絵を手で掴んで回す向き
    turned = orbit_values(_start(), 90.0 / ORBIT_DEGREES_PER_PIXEL, 0.0)
    assert turned["pos_x"] == pytest.approx(-1024.0)
    assert turned["pos_z"] == pytest.approx(0.0, abs=1e-6)


def test_dragging_down_looks_from_above() -> None:
    # Y は上が正（数の欄と同じ）
    turned = orbit_values(_start(), 0.0, 30.0 / ORBIT_DEGREES_PER_PIXEL)
    assert turned["pos_y"] == pytest.approx(1024.0 * math.sin(math.radians(30.0)))


def test_it_stops_short_of_straight_above() -> None:
    # 真上まで回すと、カメラの上向きが決まらず絵が急に回る
    turned = orbit_values(_start(), 0.0, 10_000.0)
    assert turned["pos_y"] < 1024.0
    assert math.hypot(turned["pos_x"], turned["pos_z"]) > 1.0


def test_dragging_up_comes_closer() -> None:
    # 向きが逆だと手の動きと反対に寄る 寄りすぎて目標を越えると向きが裏返る
    start = _start()
    assert _distance(dolly_values(start, -100.0), start) < 1024.0
    assert _distance(dolly_values(start, 100.0), start) > 1024.0
    # どれだけ寄っても目標を越えない
    assert _distance(dolly_values(start, -100_000.0), start) >= 1.0


def test_commands_set_the_source_params() -> None:
    # 命令を通さずに書き換えると取り消せない 変わらない欄まで積むと履歴が読みにくくなる
    camera = Clip(timeline_start=0, duration=30, source=CAMERA.create())
    project = _project(camera)
    commands = camera_commands(project, camera.id, {"pos_x": 50.0, "pos_z": -1024.0}, 0)
    # 変わらない欄は命令を作らない（取り消しの段に何も変わらない物が並ぶ）
    assert len(commands) == 1
    (command,) = commands
    assert isinstance(command, SetParam)
    changed = command.apply(project)
    located = changed.timeline.locate_clip(camera.id)
    assert located is not None and located[1].source is not None
    assert located[1].source.params["pos_x"] == AnimatedValue(50.0)


def test_a_moving_camera_gets_a_keyframe() -> None:
    # 動くカメラに止まった値を入れると、キーフレームが全部消える
    moving = AnimatedValue(0.0, keyframes=(Keyframe(0, 0.0), Keyframe(20, 100.0)))
    source = CAMERA.create().with_param("pos_x", moving)
    camera = Clip(timeline_start=0, duration=30, source=source)
    project = _project(camera)
    (command,) = camera_commands(project, camera.id, {"pos_x": 70.0}, 10)
    assert isinstance(command, SetKeyframe)
    shifted = camera_commands(
        project, camera.id, {"pos_x": 70.0}, 10, keyframes=KEYFRAME_DRAG_SHIFT_ALL
    )
    assert len(shifted) == 2


def test_other_clips_are_not_touched() -> None:
    # カメラ制御でない物に命令を作ると、無い欄を書いて断られる
    camera = replace(Clip(timeline_start=0, duration=30, source=CAMERA.create()), source=None)
    assert camera_commands(_project(camera), camera.id, {"pos_x": 1.0}, 0) == []


class TestDraggingOnThePreview:
    """選んだカメラ制御をプレビューの上で掴む 設定で入れたときだけ"""

    def _camera(self) -> tuple[Project, Clip]:
        camera = Clip(timeline_start=0, duration=30, source=CAMERA.create())
        return _project(camera), camera

    def test_nothing_happens_while_it_is_off(self, make_widget: MakeWidget) -> None:
        # 切っているのに回ると、プレビューで別の物を選ぼうとしてカメラが動く
        project, camera = self._camera()
        widget = make_widget(project, camera.id)
        seen = _Recorder(widget)
        _drag(widget, (160, 90), (200, 90))
        assert seen.committed == []

    def test_dragging_orbits_in_one_step(self, make_widget: MakeWidget) -> None:
        # 途中ごとに積むと、1 回のドラッグで取り消しの段が何十も並ぶ
        project, camera = self._camera()
        widget = make_widget(project, camera.id)
        widget.set_camera_handles(True)
        seen = _Recorder(widget)
        _drag(widget, (160, 90), (180, 90), (200, 90))
        # 途中は履歴に積まずに見せ、離したときに 1 段だけ積む
        assert len(seen.previewed) == 2
        assert len(seen.committed) == 1
        commands, label = seen.committed[0]
        assert label == "カメラを回す"
        moved = _apply(project, commands)
        located = moved.timeline.locate_clip(camera.id)
        assert located is not None and located[1].source is not None
        assert located[1].source.params["pos_x"].at(0) < 0.0  # type: ignore[union-attr]

    def test_shift_dragging_dollies(self, make_widget: MakeWidget) -> None:
        # 寄せられないと、数の欄でしか近づけない
        project, camera = self._camera()
        widget = make_widget(project, camera.id)
        widget.set_camera_handles(True)
        seen = _Recorder(widget)
        _drag(widget, (160, 90), (160, 40), modifiers=Qt.KeyboardModifier.ShiftModifier)
        commands, label = seen.committed[0]
        assert label == "カメラを寄せる"
        moved = _apply(project, commands)
        located = moved.timeline.locate_clip(camera.id)
        assert located is not None and located[1].source is not None
        assert located[1].source.params["pos_z"].at(0) > -1024.0  # type: ignore[union-attr]

    def test_a_camera_outside_its_span_is_not_grabbed(self, make_widget: MakeWidget) -> None:
        # 区間の外のカメラを掴めると、画面に何も出ないまま値が変わり、その区間へ戻った時に
        # 初めて現れる（#650 の CodeRabbit）
        project, camera = self._camera()
        widget = make_widget(project, camera.id)
        widget.set_camera_handles(True)
        widget.set_frame(camera.timeline_end + 5)
        seen = _Recorder(widget)
        _drag(widget, (160, 90), (200, 90))
        assert seen.committed == []

    def test_a_muted_camera_is_not_grabbed(self, make_widget: MakeWidget) -> None:
        # 映っていないカメラを掴めると、見えない所で値が変わる（#650 の CodeRabbit）
        project, camera = self._camera()
        track = project.timeline.tracks[0]
        project = replace(
            project,
            timeline=replace(project.timeline, tracks=(replace(track, muted=True),)),
        )
        widget = make_widget(project, camera.id)
        widget.set_camera_handles(True)
        seen = _Recorder(widget)
        _drag(widget, (160, 90), (200, 90))
        assert seen.committed == []

    def test_choosing_another_clip_lets_go_of_the_camera(self, make_widget: MakeWidget) -> None:
        # 掴んだまま選びが替わってもカメラを放さないと、離した時にもう選んでいない前のカメラへの
        # 命令が確定する（#650 の CodeRabbit）
        project, camera = self._camera()
        widget = make_widget(project, camera.id)
        widget.set_camera_handles(True)
        seen = _Recorder(widget)
        _send(widget, QEvent.Type.MouseButtonPress, (160, 90))
        _send(widget, QEvent.Type.MouseMove, (200, 90))
        widget.set_selection(None)
        _send(widget, QEvent.Type.MouseButtonRelease, (200, 90))
        assert seen.committed == []
        assert seen.previewed[-1] == []

    def test_escape_puts_it_back(self, make_widget: MakeWidget) -> None:
        # 戻らないと、やめたつもりの途中の絵がプレビューに残る
        project, camera = self._camera()
        widget = make_widget(project, camera.id)
        widget.set_camera_handles(True)
        seen = _Recorder(widget)
        _send(widget, QEvent.Type.MouseButtonPress, (160, 90))
        _send(widget, QEvent.Type.MouseMove, (200, 90))
        escape = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
        QApplication.sendEvent(widget, escape)
        _send(widget, QEvent.Type.MouseButtonRelease, (200, 90))
        assert seen.committed == []
        assert seen.previewed[-1] == []


def test_the_outline_follows_the_camera_that_draws(make_widget: MakeWidget) -> None:
    # 奥から 動かしたカメラ A・ミュートしたカメラ B・文字 描く側は B を飛ばして A で撮る
    # 近いカメラを選んでから映るかを見ると、B が A を隠し、描いた絵と違う平らな枠が出る
    from sashimono.effects.sources import TEXT

    moved = Clip(timeline_start=0, duration=60, source=CAMERA.create())
    muted = Clip(timeline_start=0, duration=60, source=CAMERA.create())
    text = Clip(timeline_start=0, duration=60, source=TEXT.create())
    project = Project.create()
    for index, (clip, silent) in enumerate(((moved, False), (muted, True), (text, False))):
        track = Track(kind=TrackKind.VIDEO, name=f"V{index + 1}", muted=silent)
        project = AddClip(track.id, clip).apply(AddTrack(track).apply(project))
    widget = make_widget(project)
    widget.set_camera_view(True)
    (stage,) = widget._stages(text)
    assert stage.camera is not None and stage.camera[1].id == moved.id


@pytest.mark.parametrize("anchor", ["center", "top_left"])
def test_aligning_a_filmed_clip_moves_it_on_its_own_plane(
    make_widget: MakeWidget, anchor: str
) -> None:
    # 2048 奥から撮ると、板の上の X 100 は画面の 50 にしかならない 画面のずれをそのまま X へ
    # 足すと、中央へ寄せても X は 50 にしかならず、絵は 25 ずれたまま残る（#653 の CodeRabbit）
    source = CAMERA.create()
    source = replace(source, params={**source.params, "pos_z": AnimatedValue(-2048.0)})
    camera = Clip(timeline_start=0, duration=60, source=source)
    picture = _clip(_media())
    effects = tuple(
        replace(e, params={**e.params, "pos_x": AnimatedValue(100.0)})
        if e.fixed and e.kind == TRANSFORM_EFFECT_KIND
        else e
        for e in picture.effects
    )
    picture = replace(picture, effects=effects)
    project, _tracks = _tracks_of(camera, picture)
    widget = make_widget(project, picture.id)
    widget.set_camera_view(True)
    commands = widget.alignment_commands(picture.id, anchor)
    assert commands
    moved = _apply(project, commands)
    located = moved.timeline.locate_clip(picture.id)
    assert located is not None
    widget.set_project(moved)
    outline = widget.outline_of(located[1])
    assert outline is not None
    xs = [x for x, _ in outline.corners]
    ys = [y for _, y in outline.corners]
    if anchor == "center":
        # 写った枠の中央が画面（320 × 180）の中央へ来る
        assert (min(xs) + max(xs)) / 2.0 == pytest.approx(160.0, abs=0.05)
        assert (min(ys) + max(ys)) / 2.0 == pytest.approx(90.0, abs=0.05)
    else:
        assert (min(xs), min(ys)) == pytest.approx((0.0, 0.0), abs=0.05)


def test_a_pivot_behind_the_camera_keeps_moving_but_not_scaling(make_widget: MakeWidget) -> None:
    # 固定の変形の中心 Z だけを -2000 にした絵を既定のカメラで撮る 板は見えたまま支点だけが
    # カメラの後ろへ回る 外枠と選ぶ判定は残し、真ん中を掴めば動かせる 支点の要る拡大と回転は
    # 掴めない（軸が決まらない #653 の CodeRabbit）
    camera = Clip(timeline_start=0, duration=60, source=CAMERA.create())
    picture = _clip(_media())
    effects = tuple(
        replace(e, params={**e.params, "anchor_z": AnimatedValue(-2000.0)})
        if e.fixed and e.kind == TRANSFORM_EFFECT_KIND
        else e
        for e in picture.effects
    )
    picture = replace(picture, effects=effects)
    project, _tracks = _tracks_of(camera, picture)
    widget = make_widget(project, picture.id)
    widget.set_camera_view(True)
    located = project.timeline.locate_clip(picture.id)
    assert located is not None
    outline = widget.outline_of(located[1])
    assert outline is not None and outline.pivot is None
    recorder = _Recorder(widget)
    # 右下の隅（拡大の掴み）を引いても何もしない
    _drag(widget, (240.0, 135.0), (280.0, 160.0))
    assert recorder.committed == []
    # 真ん中を引けば動く
    _drag(widget, (160.0, 90.0), (180.0, 90.0))
    assert recorder.committed


def test_the_outline_shakes_with_the_drawn_picture(
    make_widget: MakeWidget, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 壊れると、30fps でない .aup2 の作品で、手ぶれのカメラが撮る絵と選択の枠がずれて動く（#671）
    from sashimono.engine import camera3d
    from sashimono.engine.render import placement

    told: list[tuple[int, FrameRate, int]] = []

    def record(
        params: Mapping[str, ParamValue],
        frame: int,
        resolution: tuple[int, int],
        effects: Sequence[Effect] = (),
        *,
        rate: FrameRate,
        start: int,
    ) -> camera3d.CameraView:
        told.append((frame, rate, start))
        return camera3d.camera_view(params, frame, resolution, effects, rate=rate, start=start)

    monkeypatch.setattr(placement, "camera_view", record)
    # カメラと絵の始まりを変える 同じだと、絵の始まりや 0 を渡していても通ってしまう
    camera = Clip(timeline_start=5, duration=60, source=CAMERA.create())
    media = _media()
    picture = _clip(media)
    project = AddMedia(media).apply(Project.create(ProjectSettings(frame_rate=FrameRate(60))))
    for index, clip in enumerate((camera, picture)):
        track = Track(kind=TrackKind.VIDEO, name=f"V{index + 1}")
        project = AddClip(track.id, clip).apply(AddTrack(track).apply(project))
    widget = make_widget(project, picture.id)
    widget.set_camera_view(True)
    widget.set_frame(8)
    assert widget.outline_of(picture) is not None
    assert told and set(told) == {(3, FrameRate(60), 5)}


@pytest.mark.parametrize("gap", [0.0, 1e-170, 1e-10, 1e-7])
def test_dragging_a_camera_next_to_the_target_gives_numbers(gap: float) -> None:
    # 壊れると、目標に重なったカメラを掴んだ時に 0 で割って落ちるか、数でない値が欄に入る
    for axis in ("pos_x", "pos_y", "pos_z"):
        start = {**_start(), "pos_x": 0.0, "pos_y": 0.0, "pos_z": 0.0, axis: gap}
        for changed in (orbit_values(start, 300.0, 900.0), dolly_values(start, -900.0)):
            assert all(math.isfinite(value) for value in changed.values())
