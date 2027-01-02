"""タイムラインのメモ（#690） 目盛りの上の細い帯に見せ、置く・直す・動かす・消す

メモは動画にも書き出しにも出ない覚え書き 目盛りの旗（目印 :mod:`.markers`）は名前を付けると
動画のチャプターに埋まるので、置く所も形も分ける 帯を目盛りの外の別の部品にしたのは、
目盛りの上のドラッグ（再生ヘッドと書き出し範囲）と取り合わないため

- :class:`NoteEditor` どの入口（帯・目盛りの右クリック・編集メニュー・一覧）も通る操作
- :class:`NoteStrip` 帯の描き方と、掴む・動かす
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import Enum, auto
from typing import TYPE_CHECKING

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QContextMenuEvent,
    QFont,
    QFontMetrics,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QPolygonF,
    QWheelEvent,
)
from PySide6.QtWidgets import QDialog, QMenu, QToolButton, QWidget

from sashimono.core.commands import AddNotes, Command, RemoveNotes, UpdateNote, find_note
from sashimono.core.i18n import tr, tr_later
from sashimono.core.model import Author, Note, NoteId, Project, Timeline
from sashimono.core.timebase import FrameRate, format_timecode
from sashimono.ui.note_dialogs import NoteDialog, author_text, first_line, plain_tip
from sashimono.ui.theme import Colors, Metrics
from sashimono.ui.timeline.layout import TimelineLayout

if TYPE_CHECKING:
    from sashimono.ui.timeline.view import TimelineView

__all__ = [
    "AI_READABLE_TEXT",
    "DELETE_TEXT",
    "EDIT_TEXT",
    "LIST_TEXT",
    "PLACE_TEXT",
    "STRIP_HEIGHT",
    "WORK_AREA_TEXT",
    "NoteEditor",
    "NoteStrip",
    "note_at",
]

#: 右クリックに出す名前 テストもこの名前で探す
PLACE_TEXT = tr_later("ここにメモを置く…")
WORK_AREA_TEXT = tr_later("書き出し範囲をメモにする…")
EDIT_TEXT = tr_later("メモを直す…")
DELETE_TEXT = tr_later("メモを削除")
AI_READABLE_TEXT = tr_later("AI に読ませる")
LIST_TEXT = tr_later("メモの一覧…")

#: 帯の高さ（画素） トラックの見える縦を減らすので、8pt の字 1 行がちょうど入る高さに留める
STRIP_HEIGHT = 17
#: 点のメモの旗の幅（画素）
_FLAG_WIDTH = 9
#: 範囲の端を掴める幅（画素） これの 4 倍より狭い範囲は、端を掴ませずに全体を動かす
_GRAB = 5
#: 動かす・範囲を引くと決めるまでの距離（画素） クリックの手ぶれでメモが動かないようにする
_DRAG_THRESHOLD = 4
#: 帯に描く文字の数の上限 長い本文を丸ごと測ると、メモの数だけ描画が重くなる
_LABEL_CHARS = 60


def note_at(layout: TimelineLayout, timeline: Timeline, x: float) -> list[Note]:
    """``x`` にあるメモ 短い物から、同じ長さなら後に描いた（上に見えている）物から

    長い範囲の中に置いた点のメモを先にする 範囲を先にすると、中の点をどこから押しても
    範囲の方が当たり、直すことも消すこともできない
    """
    found = [
        (note.duration, -index, note)
        for index, note in enumerate(timeline.notes)
        if _span(layout, note)[0] - 1 <= x <= _span(layout, note)[1] + 1
    ]
    return [note for _, _, note in sorted(found, key=lambda entry: entry[:2])]


def _span(layout: TimelineLayout, note: Note) -> tuple[float, float]:
    """メモを描く左右の x 引いた表示で範囲が 1 画素に満たなくても、旗の幅は持たせる"""
    left = layout.frame_to_x(note.frame)
    return left, max(left + _FLAG_WIDTH, layout.frame_to_x(note.end))


class NoteEditor:
    """メモの操作 どの入口もここを通り、コマンドを 1 つだけ出す（取り消し 1 回で戻る）"""

    def __init__(
        self,
        request: Callable[[list[Command], str], None],
        project: Callable[[], Project],
        parent: QWidget,
        *,
        open_list: Callable[[], None],
    ) -> None:
        self._request = request
        #: 今のプロジェクト 窓を開いている間に AI が編集することがあるので、渡された物を
        #: 覚えずに、出すときに引き直す
        self._project = project
        self._parent = parent
        self._open_list = open_list

    def _send(self, command: Command) -> None:
        self._request([command], command.label)

    def place(self, frame: int, duration: int = 0) -> None:
        """本文を尋ねて置く 取りやめたら何も置かない"""
        note = self._ask(Note(max(0, frame), max(0, duration)), new=True)
        if note is not None:
            self._send(AddNotes((note,)))

    def edit(self, note_id: NoteId) -> None:
        before = find_note(self._project().timeline, note_id)
        if before is None:
            return
        after = self._ask(before, new=False)
        if after is None or after == before:
            return
        current = find_note(self._project().timeline, note_id)
        if current is None:
            # 書いている間に AI か取り消しがメモを消した 断ると書いた文が窓ごと消える
            self._send(AddNotes((after,)))
            return
        # 変えた欄だけを当てる 書いている間に動いた位置を、開いた時の値へ戻さない
        changes = {
            name: getattr(after, name)
            for name in ("frame", "duration", "text", "color", "ai_readable")
            if getattr(after, name) != getattr(before, name)
        }
        self.update(replace(current, **changes))

    def update(self, note: Note) -> None:
        if note != find_note(self._project().timeline, note.id):
            self._send(UpdateNote(note))

    def delete(self, note_ids: tuple[NoteId, ...]) -> None:
        if note_ids:
            self._send(RemoveNotes(note_ids))

    def _set_readable(self, note_id: NoteId, readable: bool) -> None:
        current = find_note(self._project().timeline, note_id)
        if current is not None:
            self.update(replace(current, ai_readable=readable))

    def open_list(self) -> None:
        self._open_list()

    def _ask(self, note: Note, *, new: bool) -> Note | None:
        dialog = NoteDialog(note, self._project().rate, self._parent, new=new)
        answer = dialog.exec()
        written = dialog.note()
        # 開くたびに作る窓 閉じたら捨てる
        dialog.deleteLater()
        return written if answer == QDialog.DialogCode.Accepted else None

    # --- 右クリック ---

    def add_place_actions(self, menu: QMenu, frame: int) -> None:
        """何も無い所（目盛りの上と、帯の空いた所）の項目"""
        place = menu.addAction(tr(PLACE_TEXT))
        place.triggered.connect(lambda _checked=False: self.place(frame))
        area = self._project().timeline.work_area
        if area is not None:
            ranged = menu.addAction(tr(WORK_AREA_TEXT))
            ranged.triggered.connect(lambda _checked=False: self.place(area[0], area[1] - area[0]))

    def add_note_actions(self, menu: QMenu, note: Note) -> None:
        edit = menu.addAction(tr(EDIT_TEXT))
        edit.triggered.connect(lambda _checked=False: self.edit(note.id))
        readable = menu.addAction(tr(AI_READABLE_TEXT))
        readable.setCheckable(True)
        readable.setChecked(note.ai_readable)
        readable.triggered.connect(lambda checked=False: self._set_readable(note.id, checked))
        delete = menu.addAction(tr(DELETE_TEXT))
        delete.triggered.connect(lambda _checked=False: self.delete((note.id,)))

    def add_list_action(self, menu: QMenu) -> None:
        menu.addSeparator()
        listed = menu.addAction(tr(LIST_TEXT))
        listed.triggered.connect(lambda _checked=False: self.open_list())


class _Grab(Enum):
    NEW = auto()
    MOVE = auto()
    HEAD = auto()
    TAIL = auto()


@dataclass(slots=True)
class _Drag:
    grab: _Grab
    #: 押した所の x と、そこに一番近いフレームの境目
    x: float
    frame: int
    #: 掴んだメモ 空いた所から引いているときは ``None``
    note: Note | None = None
    current: int = 0
    moved: bool = False

    def shown(self) -> tuple[int, int]:
        """いまの位置と長さ"""
        if self.note is None:
            start, end = sorted((self.frame, self.current))
            return start, end - start
        delta = self.current - self.frame
        note = self.note
        if self.grab is _Grab.MOVE:
            return max(0, note.frame + delta), note.duration
        if self.grab is _Grab.HEAD:
            # 1 フレームは残す 0 まで縮めると、範囲のメモが黙って点に変わる
            start = min(max(0, note.frame + delta), note.end - 1)
            return start, note.end - start
        return note.frame, max(1, note.duration + delta)


class NoteStrip(QWidget):
    """目盛りの上のメモの帯 横の位置はビューの座標変換をそのまま使う

    自分では拡大もスクロールも持たない 持つと、目盛りと帯で時刻がずれうる
    """

    def __init__(self, view: TimelineView, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._view = view
        self._drag: _Drag | None = None
        #: 前に描いたときの見え方 ビューは何かあるたびに描き直すので、帯に関わる物が
        #: 変わったときだけ描く（マウスを動かすだけで数百のメモを描き直さない）
        self._seen: tuple[object, ...] = ()
        self.setFixedHeight(STRIP_HEIGHT)
        self.setMouseTracking(True)
        self.setAccessibleName(tr("メモの帯"))
        self._button = QToolButton(self)
        self._button.setText(tr("メモ"))
        self._button.setToolTip(tr("メモの一覧を開く メモは動画にも書き出しにも出ない"))
        self._button.setAutoRaise(True)
        self._button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._button.setGeometry(0, 0, Metrics.TRACK_HEADER_WIDTH, STRIP_HEIGHT)
        # 全体のスタイルの余白のままだと、17 画素の帯では字の上下が欠ける
        self._button.setStyleSheet("padding: 0; border: none;")
        self._button.clicked.connect(view.notes.open_list)
        view.painted.connect(self._follow)

    @property
    def list_button(self) -> QToolButton:
        return self._button

    def _follow(self) -> None:
        view = self._view
        seen = (view.view_layout, view.project.timeline.notes, view.playhead, view.project.rate)
        if seen != self._seen:
            self._seen = seen
            self.update()

    # --- 描画 ---

    def paintEvent(self, event: QPaintEvent) -> None:  # noqa: N802 - Qt の命名規約
        del event
        painter = QPainter(self)
        self.paint(painter)
        painter.end()

    def paint(self, painter: QPainter) -> None:
        width, layout = self.width(), self._view.view_layout
        painter.fillRect(self.rect(), Colors.TIMELINE_RULER)
        painter.setPen(QPen(Colors.BORDER, 1))
        painter.drawLine(0, STRIP_HEIGHT - 1, width, STRIP_HEIGHT - 1)
        font = QFont(painter.font())
        font.setPointSizeF(8.0)
        painter.setFont(font)
        header = Metrics.TRACK_HEADER_WIDTH
        # ヘッダの下へ潜る所は描かない 〔メモ〕のボタンに色が重なる
        painter.setClipRect(QRectF(header, 0, width - header, STRIP_HEIGHT))
        notes = self._shown_notes()
        if not notes:
            painter.setPen(Colors.TEXT_MUTED)
            hint = tr("ダブルクリックでメモを置く ドラッグで範囲のメモ（動画には出ない）")
            painter.drawText(
                QRectF(header + 6, 0, width - header - 6, STRIP_HEIGHT - 1),
                Qt.AlignmentFlag.AlignVCenter,
                hint,
            )
        self._paint_notes(painter, layout, width, notes)
        x = layout.frame_to_x(self._view.playhead)
        painter.setPen(QPen(Colors.PLAYHEAD, 1))
        painter.drawLine(QPointF(x, 0), QPointF(x, STRIP_HEIGHT))

    def _shown_notes(self) -> list[Note]:
        """描くメモ ドラッグの途中は、掴んだ物を動かした先に置いて見せる"""
        notes = list(self._view.project.timeline.notes)
        drag = self._drag
        if drag is None or not drag.moved:
            return notes
        frame, duration = drag.shown()
        if drag.note is None:
            return [*notes, Note(frame, duration)]
        held = drag.note.id
        return sorted(
            (
                replace(note, frame=frame, duration=duration) if note.id == held else note
                for note in notes
            ),
            key=lambda note: note.frame,
        )

    def _paint_notes(
        self, painter: QPainter, layout: TimelineLayout, width: int, notes: list[Note]
    ) -> None:
        metrics = QFontMetrics(painter.font())
        spans = [_span(layout, note) for note in notes]
        # 範囲を先に、点を後に描く 長い範囲の帯が、中に置いた点の旗を塗りつぶさない
        for ranged in (True, False):
            for index, note in enumerate(notes):
                left, right = spans[index]
                if (note.duration > 0) is not ranged or right < Metrics.TRACK_HEADER_WIDTH:
                    continue
                if left > width:
                    break
                color = QColor(note.color)
                if not color.isValid():
                    # 手で書いた作品などで色が読めなくても、メモそのものは見せる
                    color = QColor(Colors.TEXT_MUTED)
                if ranged:
                    _paint_range(painter, left, right, color)
                else:
                    _paint_flag(painter, left, color)
                # 字は次のメモの手前まで 隣のメモに重ねると、どちらの文か読めない
                following = spans[index + 1][0] if index + 1 < len(spans) else float(width)
                text_left = max(left, Metrics.TRACK_HEADER_WIDTH) + (
                    4 if ranged else _FLAG_WIDTH + 2
                )
                text_right = min(following, right if ranged else width) - 2
                _paint_label(painter, metrics, note, text_left + 1, text_right)

    # --- 操作 ---

    def _edge(self, x: float) -> int:
        """``x`` に一番近いフレームの境目（書き出し範囲と同じ決まり）"""
        return max(0, round(self._view.view_layout.x_to_frame(x)))

    def _found(self, x: float) -> list[Note]:
        if x < Metrics.TRACK_HEADER_WIDTH:
            return []
        return note_at(self._view.view_layout, self._view.project.timeline, x)

    def _grab_at(self, note: Note, x: float) -> _Grab:
        left, right = _span(self._view.view_layout, note)
        if note.duration > 0 and right - left >= _GRAB * 4:
            if x - left <= _GRAB:
                return _Grab.HEAD
            if right - x <= _GRAB:
                return _Grab.TAIL
        return _Grab.MOVE

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt の命名規約
        x = event.position().x()
        if event.button() != Qt.MouseButton.LeftButton or x < Metrics.TRACK_HEADER_WIDTH:
            return
        found = self._found(x)
        frame = self._edge(x)
        if found:
            self._drag = _Drag(self._grab_at(found[0], x), x, frame, found[0], frame)
        else:
            self._drag = _Drag(_Grab.NEW, x, frame, None, frame)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt の命名規約
        x = event.position().x()
        drag = self._drag
        if drag is None:
            self._hover(x)
            return
        if not drag.moved and abs(x - drag.x) < _DRAG_THRESHOLD:
            return
        drag.moved = True
        drag.current = self._edge(min(max(x, Metrics.TRACK_HEADER_WIDTH), self.width()))
        self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt の命名規約
        drag, self._drag = self._drag, None
        if event.button() != Qt.MouseButton.LeftButton or drag is None or not drag.moved:
            return
        self.update()
        frame, duration = drag.shown()
        if drag.note is None:
            if duration > 0:
                self._view.notes.place(frame, duration)
            return
        current = find_note(self._view.project.timeline, drag.note.id)
        if current is not None:
            self._view.notes.update(replace(current, frame=frame, duration=duration))

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:  # noqa: N802 - Qt の命名規約
        x = event.position().x()
        self._drag = None
        if event.button() != Qt.MouseButton.LeftButton or x < Metrics.TRACK_HEADER_WIDTH:
            return
        found = self._found(x)
        if found:
            self._view.notes.edit(found[0].id)
        else:
            self._view.notes.place(self._edge(x))

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 - Qt の命名規約
        # 横の位置はビューと同じなので、そのまま渡せば拡大もスクロールもここの位置で効く
        self._view.wheelEvent(event)

    def contextMenuEvent(self, event: QContextMenuEvent) -> None:  # noqa: N802 - Qt の命名規約
        menu = self.build_menu(event.pos().x())
        menu.exec(event.globalPos())
        menu.deleteLater()

    def build_menu(self, x: float) -> QMenu:
        """右クリックの中身 重なったメモは 1 つずつの段に分ける（下の物にも届くように）"""
        menu = QMenu(self)
        editor = self._view.notes
        found = self._found(x)
        if len(found) == 1:
            editor.add_note_actions(menu, found[0])
            menu.addSeparator()
        elif found:
            for note in found:
                # & はメニューの下線の印になるので重ねる
                title = first_line(note.text)[:20].replace("&", "&&") or tr("（本文なし）")
                branch = QMenu(title, menu)
                menu.addMenu(branch)
                editor.add_note_actions(branch, note)
            menu.addSeparator()
        editor.add_place_actions(menu, self._edge(max(x, Metrics.TRACK_HEADER_WIDTH)))
        editor.add_list_action(menu)
        return menu

    def _hover(self, x: float) -> None:
        found = self._found(x)
        self.setToolTip(note_tip(found[0], self._view.project.rate) if found else "")
        if found and self._grab_at(found[0], x) is not _Grab.MOVE:
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        else:
            self.setCursor(Qt.CursorShape.OpenHandCursor if found else Qt.CursorShape.ArrowCursor)


def note_tip(note: Note, rate: FrameRate) -> str:
    """マウスを重ねたときの説明 時刻・印の意味・本文"""
    place = format_timecode(note.frame, rate)
    if note.duration > 0:
        place = tr("{start} 〜 {end}", start=place, end=format_timecode(note.end, rate))
    lines = [place]
    if note.author is not Author.PERSON:
        lines.append(author_text(note.author))
    if not note.ai_readable:
        lines.append(tr("鍵: AI に読ませないメモ"))
    return plain_tip("\n".join([*lines, "", note.text]))


def _paint_range(painter: QPainter, left: float, right: float, color: QColor) -> None:
    # 地は薄く敷く 濃く塗ると、選んだ色によって上の字が読めなくなる
    fill = QColor(color)
    fill.setAlpha(70)
    painter.fillRect(QRectF(left, 2, right - left, STRIP_HEIGHT - 4), fill)
    painter.fillRect(QRectF(left, 2, 2, STRIP_HEIGHT - 4), color)
    painter.fillRect(QRectF(right - 2, 2, 2, STRIP_HEIGHT - 4), color)
    # 縁を付ける 明るいテーマの白や暗いテーマの黒を選ぶと、色だけでは地に溶けて見えない
    painter.setPen(QPen(Colors.TEXT_MUTED, 1))
    painter.drawRect(QRectF(left + 0.5, 2.5, right - left - 1, STRIP_HEIGHT - 5))


def _paint_flag(painter: QPainter, x: float, color: QColor) -> None:
    """点のメモ 目印の下向きの三角と見分けが付くよう、竿の付いた横向きの旗にする"""
    painter.fillRect(QRectF(x, 2, 1.5, STRIP_HEIGHT - 3), color)
    # 縁は範囲と同じ訳（選んだ色が地に溶けても形が見える）
    painter.setPen(QPen(Colors.TEXT_MUTED, 1))
    painter.setBrush(color)
    tip, top, bottom = x + _FLAG_WIDTH, 2.0, 11.0
    middle = (top + bottom) / 2
    painter.drawPolygon(
        QPolygonF(
            [
                QPointF(x, top),
                QPointF(tip, top),
                QPointF(tip - 3, middle),
                QPointF(tip, bottom),
                QPointF(x, bottom),
            ]
        )
    )
    painter.setBrush(Qt.BrushStyle.NoBrush)


def _paint_label(
    painter: QPainter, metrics: QFontMetrics, note: Note, left: float, right: float
) -> None:
    """鍵と AI の印と、本文の 1 行目 入らない分は描かない（全部はマウスを重ねて読む）"""
    if not note.ai_readable and right - left >= 8:
        _paint_lock(painter, left)
        left += 10
    painter.setPen(Colors.TEXT)
    if note.author is not Author.PERSON:
        # 文字の印にする 色だけで分けると、色を選べるメモでは見分けにならない
        mark = "AI"
        mark_width = metrics.horizontalAdvance(mark) + 4
        if right - left >= mark_width:
            box = QRectF(left, 2.5, mark_width, STRIP_HEIGHT - 6)
            painter.drawRect(box)
            painter.drawText(box, Qt.AlignmentFlag.AlignCenter, mark)
            left += mark_width + 3
    if right - left < 10:
        return
    text = metrics.elidedText(
        first_line(note.text)[:_LABEL_CHARS], Qt.TextElideMode.ElideRight, int(right - left)
    )
    painter.drawText(
        QRectF(left, 0, right - left, STRIP_HEIGHT - 1), Qt.AlignmentFlag.AlignVCenter, text
    )


def _paint_lock(painter: QPainter, x: float) -> None:
    """AI に読ませないメモの鍵 絵文字は書体によって色や大きさが変わるので自分で描く"""
    painter.fillRect(QRectF(x, 7, 7, 6), Colors.TEXT)
    painter.setPen(QPen(Colors.TEXT, 1.2))
    painter.drawArc(QRectF(x + 1.2, 3, 4.6, 7), 0, 180 * 16)
