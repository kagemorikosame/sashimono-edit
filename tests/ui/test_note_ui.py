"""タイムラインのメモの画面（#690） 帯・右クリック・書く窓・一覧・設定"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import replace

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, Qt
from PySide6.QtGui import QColor, QImage, QMouseEvent, QPainter
from PySide6.QtWidgets import QApplication, QDialog, QMenu

from sashimono.core.commands import (
    NOTE_TEXT_LIMIT,
    AddNotes,
    Author,
    Command,
    RemoveNotes,
    UpdateNote,
)
from sashimono.core.model import Clip, Note, Project, Track, TrackKind
from sashimono.effects.sources import TEXT
from sashimono.engine.cache import MediaAnalyzer
from sashimono.fault_log import ERRORS_NAME, diagnostics_folder
from sashimono.ui import theme
from sashimono.ui.diagnostic_dialog import DiagnosticDialog
from sashimono.ui.main_window import MainWindow
from sashimono.ui.note_dialogs import NoteDialog, NoteListDialog, plain_tip
from sashimono.ui.theme import Colors, Metrics
from sashimono.ui.timeline import TimelineArea, TimelineView
from sashimono.ui.timeline.notes import (
    AI_READABLE_TEXT,
    DELETE_TEXT,
    EDIT_TEXT,
    LIST_TEXT,
    PLACE_TEXT,
    STRIP_HEIGHT,
    WORK_AREA_TEXT,
    NoteStrip,
    note_at,
)
from sashimono.ui.workspace import Preferences


def _project(*notes: Note) -> Project:
    clip = Clip(timeline_start=0, duration=300, source=TEXT.create())
    project = Project.create()
    return project.with_timeline(
        replace(project.timeline, tracks=(Track(TrackKind.VIDEO, "V1", (clip,)),), notes=notes)
    )


@pytest.fixture(autouse=True)
def answers(monkeypatch: pytest.MonkeyPatch) -> list[Callable[[NoteDialog], bool]]:
    """書く窓を開かずに答える 答えを用意していない所で開いたら落とす（人を待って止まらない）"""
    queued: list[Callable[[NoteDialog], bool]] = []

    def answer(dialog: NoteDialog) -> int:
        assert queued, "試験の途中で窓が開いた"
        accepted = queued.pop(0)(dialog)
        return int(QDialog.DialogCode.Accepted if accepted else QDialog.DialogCode.Rejected)

    def refuse(*_arguments: object) -> None:
        raise AssertionError("試験の途中で窓が開いた")

    monkeypatch.setattr(QDialog, "exec", refuse)
    monkeypatch.setattr(QMenu, "exec", refuse)
    monkeypatch.setattr(NoteDialog, "exec", answer)
    return queued


@pytest.fixture
def area(qt_application: QApplication) -> Iterator[TimelineArea]:
    del qt_application
    analyzer = MediaAnalyzer(sample_rate=48000, channels=2)
    created = TimelineArea(TimelineView(_project(), analyzer))
    created.resize(900, 300)
    created.grab()
    yield created
    analyzer.close()


def _write(text: str, **changes: object) -> Callable[[NoteDialog], bool]:
    def answer(dialog: NoteDialog) -> bool:
        dialog.text_box.setPlainText(text)
        if "readable" in changes:
            dialog.readable_box.setChecked(bool(changes["readable"]))
        assert dialog.can_accept
        return True

    return answer


def _received(view: TimelineView) -> list[Command]:
    received: list[Command] = []

    def take(commands: list[Command], _label: str) -> None:
        # 1 回の操作で取り消しが 2 段に分かれない
        assert len(commands) == 1
        received.append(commands[0])
        view.set_project(commands[0].apply(view.project))

    view.commands_requested.connect(take)
    return received


def _x(strip: NoteStrip, area: TimelineArea, frame: float) -> float:
    del strip
    return area.view.view_layout.frame_to_x(frame)


def _mouse(strip: NoteStrip, kind: QEvent.Type, x: float) -> None:
    position = QPointF(x, STRIP_HEIGHT / 2)
    button = Qt.MouseButton.NoButton if kind == QEvent.Type.MouseMove else Qt.MouseButton.LeftButton
    event = QMouseEvent(
        kind, position, position, button, Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier
    )
    QApplication.sendEvent(strip, event)


def _drag(strip: NoteStrip, start: float, end: float) -> None:
    _mouse(strip, QEvent.Type.MouseButtonPress, start)
    _mouse(strip, QEvent.Type.MouseMove, end)
    _mouse(strip, QEvent.Type.MouseButtonRelease, end)


def _click(menu: QMenu, text: str) -> None:
    action = next((a for a in menu.actions() if a.text() == text), None)
    assert action is not None, f"右クリックに {text} が無い"
    action.trigger()


def _picture(strip: NoteStrip) -> QImage:
    image = QImage(strip.size(), QImage.Format.Format_RGB32)
    painter = QPainter(image)
    strip.paint(painter)
    painter.end()
    return image


def _near(image: QImage, x: float, color: QColor) -> bool:
    """``x`` のあたりに ``color`` に近い画素があるか"""
    return any(
        max(
            abs(pixel.red() - color.red()),
            abs(pixel.green() - color.green()),
            abs(pixel.blue() - color.blue()),
        )
        <= 12
        for column in range(max(0, int(x) - 1), min(image.width(), int(x) + 7))
        for row in range(image.height())
        for pixel in (image.pixelColor(column, row),)
    )


class TestStrip:
    @pytest.mark.parametrize("mode", ["dark", "light"])
    def test_notes_show_in_both_themes(
        self, area: TimelineArea, qt_application: QApplication, mode: str
    ) -> None:
        """壊れると、置いたメモが帯に見えず、どこに何を書いたか分からない"""
        try:
            theme.apply_theme(qt_application, mode)
            area.view.set_project(
                _project(Note(30, 0, "点", "#ff00aa"), Note(100, 60, "範囲", "#00aaff"))
            )
            image = _picture(area.note_strip)
            assert _near(image, _x(area.note_strip, area, 30), QColor("#ff00aa"))
            assert _near(image, _x(area.note_strip, area, 100), QColor("#00aaff"))
            assert not _near(image, _x(area.note_strip, area, 30), QColor("#00aaff"))
            # 範囲の地の上の字 選んだ色に負けずに読める
            left = _x(area.note_strip, area, 100)
            assert _near(image, left + 6, Colors.TEXT) or _near(image, left + 12, Colors.TEXT)
        finally:
            theme.apply_theme(qt_application, "dark")

    def test_marks_tell_ai_notes_and_hidden_notes_apart(self, area: TimelineArea) -> None:
        """壊れると、AI が置いたメモと自分のメモ、AI に読ませないメモが同じ見た目になる"""
        pictures = []
        for note in (
            Note(30, 0, "文"),
            Note(30, 0, "文", author=Author.AI),
            Note(30, 0, "文", ai_readable=False),
        ):
            area.view.set_project(_project(note))
            pictures.append(_picture(area.note_strip))
        assert pictures[0] != pictures[1] != pictures[2] != pictures[0]

    def test_the_strip_lines_up_with_the_ruler(self, area: TimelineArea) -> None:
        """壊れると、帯のメモが目盛りの時刻からずれて見える"""
        assert area.note_strip.x() == area.view.x()
        assert area.note_strip.width() == area.view.width()
        assert area.note_strip.geometry().bottom() < area.view.y()

    def test_only_what_matters_repaints_the_strip(
        self, area: TimelineArea, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、スクロールに帯が付いてこないか、マウスを動かすたびに数百のメモを描き直す"""
        strip = area.note_strip
        area.view.grab()
        updates: list[None] = []
        monkeypatch.setattr(strip, "update", lambda: updates.append(None))
        area.view.grab()
        assert not updates
        area.view.set_playhead(77)
        area.view.grab()
        assert len(updates) == 1

    def test_a_double_click_places_and_edits(
        self, area: TimelineArea, answers: list[Callable[[NoteDialog], bool]]
    ) -> None:
        """壊れると、帯からメモを置く・直すことができない"""
        strip, received = area.note_strip, _received(area.view)
        answers += [_write("置く"), _write("直す", readable=False)]
        x = _x(strip, area, 50)
        _mouse(strip, QEvent.Type.MouseButtonDblClick, x)
        _mouse(strip, QEvent.Type.MouseButtonDblClick, x + 3)
        assert [type(command) for command in received] == [AddNotes, UpdateNote]
        (note,) = area.view.project.timeline.notes
        assert (note.frame, note.duration, note.text) == (50, 0, "直す")
        assert not note.ai_readable and note.author is Author.PERSON

    def test_cancelling_places_nothing(
        self, area: TimelineArea, answers: list[Callable[[NoteDialog], bool]]
    ) -> None:
        """壊れると、取りやめた文がメモとして残る"""
        received = _received(area.view)

        def cancel(dialog: NoteDialog) -> bool:
            dialog.text_box.setPlainText("やめる")
            return False

        answers.append(cancel)
        _mouse(
            area.note_strip,
            QEvent.Type.MouseButtonDblClick,
            _x(area.note_strip, area, 50),
        )
        assert received == []

    def test_dragging_an_empty_place_makes_a_range(
        self, area: TimelineArea, answers: list[Callable[[NoteDialog], bool]]
    ) -> None:
        """壊れると、範囲のメモを帯から置けない"""
        strip = area.note_strip
        _received(area.view)
        answers.append(_write("範囲"))
        # 右から左へ引いても同じ範囲になる
        _drag(strip, _x(strip, area, 90), _x(strip, area, 40))
        (note,) = area.view.project.timeline.notes
        assert (note.frame, note.duration) == (40, 50)

    @pytest.mark.parametrize(
        ("grabbed", "dropped", "expected"),
        [(80, 90, (60, 50)), (50, 30, (30, 70)), (100, 130, (50, 80)), (50, 200, (99, 1))],
    )
    def test_dragging_moves_or_resizes(
        self, area: TimelineArea, grabbed: int, dropped: int, expected: tuple[int, int]
    ) -> None:
        """壊れると、メモを掴んでも動かないか、端を引いた時に長さの代わりに位置が変わる"""
        strip = area.note_strip
        area.view.set_project(_project(Note(50, 50, "範囲")))
        received = _received(area.view)
        _drag(strip, _x(strip, area, grabbed), _x(strip, area, dropped))
        assert [type(command) for command in received] == [UpdateNote]
        (note,) = area.view.project.timeline.notes
        assert (note.frame, note.duration) == expected

    def test_a_click_moves_nothing(self, area: TimelineArea) -> None:
        """壊れると、メモを押しただけで手ぶれの分だけ動き、取り消しの段が増える"""
        strip = area.note_strip
        area.view.set_project(_project(Note(50, 50, "範囲")))
        received = _received(area.view)
        x = _x(strip, area, 75)
        _drag(strip, x, x + 2)
        assert received == []

    def test_a_point_inside_a_range_can_be_reached(self, area: TimelineArea) -> None:
        """壊れると、長い範囲の中に置いた点のメモを、直すことも消すこともできない"""
        project = _project(Note(0, 200, "範囲"), Note(50, 0, "点"))
        area.view.set_project(project)
        x = _x(area.note_strip, area, 50) + 2
        found = note_at(area.view.view_layout, project.timeline, x)
        assert [note.text for note in found] == ["点", "範囲"]
        menu = area.note_strip.build_menu(x)
        branches = [b for a in menu.actions() if isinstance(b := a.menu(), QMenu)]
        assert [branch.title() for branch in branches] == ["点", "範囲"]
        received = _received(area.view)
        _click(branches[1], DELETE_TEXT)
        assert isinstance(received[0], RemoveNotes)
        assert [note.text for note in area.view.project.timeline.notes] == ["点"]

    def test_the_menu_of_a_note(
        self, area: TimelineArea, answers: list[Callable[[NoteDialog], bool]]
    ) -> None:
        """壊れると、右クリックから直す・AI に読ませるかの切り替え・消すができない"""
        strip = area.note_strip
        area.view.set_project(_project(Note(50, 50, "範囲")))
        _received(area.view)
        x = _x(strip, area, 75)
        answers.append(_write("直した"))
        _click(strip.build_menu(x), EDIT_TEXT)
        assert area.view.project.timeline.notes[0].text == "直した"
        _click(strip.build_menu(x), AI_READABLE_TEXT)
        assert not area.view.project.timeline.notes[0].ai_readable
        _click(strip.build_menu(x), DELETE_TEXT)
        assert area.view.project.timeline.notes == ()

    def test_the_tooltip_shows_what_was_written(self) -> None:
        """壊れると、< で始まる覚え書きが HTML と読まれて消え、貰った作品では絵を読みに行く"""
        assert "&lt;img src=" in plain_tip("<img src='file:///x.png'>")


class TestRuler:
    def _menu(self, view: TimelineView, frame: int) -> QMenu:
        x = round(view.view_layout.frame_to_x(frame))
        return view.build_context_menu(QPoint(x, Metrics.RULER_HEIGHT // 2))

    def test_the_ruler_places_a_note(
        self, area: TimelineArea, answers: list[Callable[[NoteDialog], bool]]
    ) -> None:
        """壊れると、帯を隠した人がタイムラインからメモを置けない"""
        _received(area.view)
        answers.append(_write("目盛りから"))
        _click(self._menu(area.view, 60), PLACE_TEXT)
        assert area.view.project.timeline.notes[0].frame == 60

    def test_the_export_range_becomes_a_note(
        self, area: TimelineArea, answers: list[Callable[[NoteDialog], bool]]
    ) -> None:
        """壊れると、I と O で取った範囲をメモにできず、同じ範囲をもう 1 度引くことになる"""
        project = _project()
        area.view.set_project(project.with_timeline(replace(project.timeline, work_area=(20, 90))))
        _received(area.view)
        answers.append(_write("範囲"))
        _click(self._menu(area.view, 200), WORK_AREA_TEXT)
        (note,) = area.view.project.timeline.notes
        assert (note.frame, note.duration) == (20, 70)
        # 範囲が無い時は項目を出さない
        area.view.set_project(project)
        texts = {action.text() for action in self._menu(area.view, 200).actions()}
        assert WORK_AREA_TEXT not in texts and LIST_TEXT in texts

    def test_tracks_do_not_offer_notes(self, area: TimelineArea) -> None:
        """壊れると、トラックの右クリックにもメモが並び、クリップに貼れる物に見える"""
        x = round(area.view.view_layout.frame_to_x(50))
        menu = area.view.build_context_menu(QPoint(x, Metrics.RULER_HEIGHT + 20))
        assert PLACE_TEXT not in {action.text() for action in menu.actions()}


class TestEditing:
    def test_what_was_written_survives_changes_underneath(
        self, area: TimelineArea, answers: list[Callable[[NoteDialog], bool]]
    ) -> None:
        """壊れると、書いている間に AI がカットした時、メモが古い位置へ戻るか、文ごと消える"""
        note = Note(50, 50, "元")
        area.view.set_project(_project(note))
        _received(area.view)

        def moved(dialog: NoteDialog) -> bool:
            area.view.set_project(_project(replace(note, frame=10, duration=20)))
            dialog.text_box.setPlainText("書いた")
            return True

        def removed(dialog: NoteDialog) -> bool:
            area.view.set_project(_project())
            dialog.text_box.setPlainText("残す")
            return True

        answers += [moved, removed]
        area.view.notes.edit(note.id)
        (after,) = area.view.project.timeline.notes
        assert (after.frame, after.duration, after.text) == (10, 20, "書いた")
        area.view.notes.edit(note.id)
        assert [n.text for n in area.view.project.timeline.notes] == ["残す"]

    def test_an_ai_note_stays_an_ai_note(
        self, area: TimelineArea, answers: list[Callable[[NoteDialog], bool]]
    ) -> None:
        """壊れると、AI のメモを少し直しただけで、誰の気付きだったかが分からなくなる"""
        note = Note(50, 0, "元", author=Author.AI)
        area.view.set_project(_project(note))
        _received(area.view)
        answers.append(_write("直した"))
        area.view.notes.edit(note.id)
        assert area.view.project.timeline.notes[0].author is Author.AI


class TestDialog:
    def test_blank_and_too_long_cannot_be_accepted(self, qt_application: QApplication) -> None:
        """壊れると、OK を押した後に断られ、書いた長い文が窓ごと消える"""
        del qt_application
        dialog = NoteDialog(Note(0), Project.create().rate, new=True)
        assert not dialog.can_accept
        dialog.text_box.setPlainText(" \n ")
        assert not dialog.can_accept
        dialog.text_box.setPlainText("あ" * NOTE_TEXT_LIMIT)
        assert dialog.can_accept
        dialog.text_box.setPlainText("あ" * (NOTE_TEXT_LIMIT + 1))
        assert not dialog.can_accept

    def test_the_colour_and_the_length_are_taken(self, qt_application: QApplication) -> None:
        """壊れると、選んだ色や長さが置いたメモに入らない"""
        del qt_application
        before = Note(5, 0, "文", ai_readable=False, author=Author.AI)
        dialog = NoteDialog(before, Project.create().rate, new=False)
        dialog.set_color("#123456")
        dialog.duration_box.setValue(40)
        assert dialog.note() == replace(before, color="#123456", duration=40)


class TestList:
    def _listed(self, *notes: Note) -> tuple[NoteListDialog, list[int]]:
        dialog = NoteListDialog()
        jumps: list[int] = []
        dialog.jump_requested.connect(jumps.append)
        dialog.set_project(_project(*notes))
        return dialog, jumps

    def test_choosing_a_row_jumps(self, qt_application: QApplication) -> None:
        """壊れると、一覧でメモを選んでも、その場所へ行けない"""
        del qt_application
        dialog, jumps = self._listed(Note(10, 0, "一"), Note(90, 5, "二"))
        dialog.table.selectRow(1)
        assert jumps == [90]

    def test_edits_do_not_move_the_playhead(self, qt_application: QApplication) -> None:
        """壊れると、一覧を開いたまま編集するたびに、再生ヘッドが選んだメモへ飛ぶ"""
        del qt_application
        first, second = Note(10, 0, "一"), Note(90, 5, "二")
        dialog, jumps = self._listed(first, second)
        dialog.table.selectRow(1)
        jumps.clear()
        dialog.set_project(_project(Note(1, 0, "零"), first, second))
        assert jumps == []
        assert dialog.selected() == (second.id,)

    def test_filtering(self, qt_application: QApplication) -> None:
        """壊れると、何百もあるメモから、覚えている言葉で探せない"""
        del qt_application
        dialog, _ = self._listed(Note(10, 0, "BGM を下げる"), Note(90, 5, "切る"))
        dialog.search_box.setText("bgm")
        assert dialog.table.rowCount() == 1


class TestWindow:
    @pytest.fixture
    def window(self, qt_application: QApplication) -> Iterator[MainWindow]:
        del qt_application
        created = MainWindow(_project(Note(30, 0, "ZZNOTE 覚え")), confirm_unsaved=False)
        yield created
        created.close()

    def test_the_menu_hides_and_remembers_the_strip(self, window: MainWindow) -> None:
        """壊れると、帯を切っても次に開いた時に戻るか、設定画面と食い違う"""
        strip = window._timeline_area.note_strip
        assert Preferences().note_strip and not strip.isHidden()
        window._actions["表示/メモの帯"][0].trigger()
        assert strip.isHidden() and not window._preferences.note_strip
        window._apply_preferences(replace(window._preferences, note_strip=True))
        assert not strip.isHidden()
        assert window._actions["表示/メモの帯"][0].isChecked()

    def test_placing_at_the_playhead(
        self, window: MainWindow, answers: list[Callable[[NoteDialog], bool]]
    ) -> None:
        """壊れると、再生しながら気付いた所に、メニューからメモを置けない"""
        window._seek(120)
        answers.append(_write("ここ"))
        window._actions["編集/再生ヘッドにメモを置く…"][0].trigger()
        assert [n.frame for n in window._document.project.timeline.notes] == [30, 120]
        window._document.undo()
        assert [n.frame for n in window._document.project.timeline.notes] == [30]

    def test_the_list_follows_the_project(
        self, window: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、一覧に消したメモが残るか、飛んだ先へ再生ヘッドが動かない"""
        for name in ("show", "raise_", "activateWindow"):
            monkeypatch.setattr(NoteListDialog, name, lambda _self: None)
        window._actions["表示/メモの一覧…"][0].trigger()
        listed = window._note_list
        assert listed is not None and listed.table.rowCount() == 1
        listed.table.selectRow(0)
        assert window._timeline.playhead == 30
        listed.delete_requested.emit(listed.selected())
        assert listed.table.rowCount() == 0

    def test_the_diagnostic_report_hides_the_text(
        self, window: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、人に渡す診断情報のエラーの文に、メモの本文がそのまま載る"""
        shown: list[DiagnosticDialog] = []

        def keep(dialog: DiagnosticDialog) -> int:
            shown.append(dialog)
            return int(QDialog.DialogCode.Rejected)

        monkeypatch.setattr(DiagnosticDialog, "exec", keep)
        errors = diagnostics_folder() / ERRORS_NAME
        errors.parent.mkdir(parents=True, exist_ok=True)
        errors.write_text("OSError: ZZNOTE 覚え を読めない\n", encoding="utf-8")
        window.create_diagnostics()
        assert "OSError" in shown[0].current_text()
        assert "ZZNOTE" not in shown[0].current_text()
