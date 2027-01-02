"""タイムラインのメモ（#690）を書く窓と、一覧の窓"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from html import escape

from PySide6.QtCore import QSignalBlocker, Qt, Signal
from PySide6.QtGui import QColor, QIcon, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QColorDialog,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from sashimono.core.commands import NOTE_TEXT_LIMIT, clean_note_text
from sashimono.core.i18n import tr, tr_later
from sashimono.core.model import DEFAULT_NOTE_COLOR, Author, Note, NoteId, Project
from sashimono.core.timebase import FrameRate, format_timecode
from sashimono.ui.theme import Colors, themed_style

__all__ = ["NoteDialog", "NoteListDialog", "author_text", "first_line", "plain_tip"]

#: 押すだけで選べる色 目印（黄）・書き出し範囲（黄緑）・再生ヘッド（赤）に近い色は並べない
_COLORS: tuple[tuple[str, str], ...] = (
    (DEFAULT_NOTE_COLOR, tr_later("青緑（既定）")),
    ("#5b8def", tr_later("青")),
    ("#a777e3", tr_later("紫")),
    ("#e5739d", tr_later("桃")),
    ("#e08a3c", tr_later("橙")),
    ("#8b9099", tr_later("灰")),
)
#: 数値欄（32 ビットの整数）に入る上限
_SPIN_LIMIT = 2**31 - 1


def first_line(text: str) -> str:
    """本文の 1 行目 帯と一覧に出す"""
    return text.strip().partition("\n")[0]


def plain_tip(text: str) -> str:
    """本人の文を、そのままの字で出す説明にする

    Qt の説明は ``<`` で始まる文を HTML と読む そのまま渡すと、書いた ``<b>`` が消え、``<img>``
    と書いた人から貰った作品では、マウスを重ねただけでファイルを読みに行く
    """
    return f'<p style="white-space: pre-wrap">{escape(text)}</p>'


def author_text(author: Author) -> str:
    if author is Author.AI:
        return tr("AI アシスタントが置いたメモ")
    if author is Author.EXTERNAL:
        return tr("外の AI が置いたメモ")
    return tr("自分で置いたメモ")


def _swatch(color: str) -> QIcon:
    picture = QPixmap(14, 14)
    picture.fill(QColor(color))
    return QIcon(picture)


class NoteDialog(QDialog):
    """メモを 1 つ書く 本文が空か長すぎる間は OK を押せない（閉じてから断ると文が消える）"""

    def __init__(
        self, note: Note, rate: FrameRate, parent: QWidget | None = None, *, new: bool
    ) -> None:
        super().__init__(parent)
        self._note = note
        self._rate = rate
        self._color = note.color
        self.setWindowTitle(tr("メモを置く") if new else tr("メモを直す"))

        self._text = QPlainTextEdit(note.text, self)
        self._text.setPlaceholderText(tr("例: ここは BGM を下げたい"))
        self._text.setTabChangesFocus(True)
        self._text.setMinimumSize(360, self._text.fontMetrics().lineSpacing() * 5 + 12)

        self._swatches = QButtonGroup(self)
        colors = QHBoxLayout()
        colors.setSpacing(4)
        for color, name in _COLORS:
            button = QToolButton(self)
            button.setIcon(_swatch(color))
            button.setToolTip(tr(name))
            button.setAccessibleName(tr(name))
            button.setCheckable(True)
            button.setChecked(color == note.color.lower())
            button.clicked.connect(lambda _checked=False, value=color: self.set_color(value))
            self._swatches.addButton(button)
            # 全体のスタイルは選んだボタンの見た目を変えないので、どの色を選んだかが分からない
            themed_style(
                button,
                lambda: f"QToolButton:checked {{ border: 2px solid {Colors.ACCENT.name()}; }}",
            )
            colors.addWidget(button)
        self._other = QPushButton(tr("ほかの色…"), self)
        self._other.clicked.connect(self._ask_color)
        colors.addWidget(self._other)
        colors.addStretch(1)

        self._frame = self._spin(note.frame)
        self._duration = self._spin(note.duration)
        self._duration.setToolTip(tr("0 なら 1 か所を指すメモ 1 以上なら範囲のメモ"))
        self._place = QLabel(self)
        self._readable = QCheckBox(tr("AI アシスタントに読ませる"), self)
        self._readable.setChecked(note.ai_readable)
        self._readable.setToolTip(
            tr("切ると自分だけのメモになり、AI には本文を渡さない（帯に鍵の印が付く）")
        )
        self._problem = QLabel(self)
        self._problem.setWordWrap(True)
        themed_style(self._problem, lambda: f"color: {Colors.WARNING.name()};")

        form = QFormLayout()
        form.addRow(tr("色"), colors)
        form.addRow(tr("位置（フレーム）"), self._frame)
        form.addRow(tr("長さ（フレーム）"), self._duration)
        form.addRow("", self._place)
        form.addRow("", self._readable)
        if note.author is not Author.PERSON:
            form.addRow("", QLabel(author_text(note.author), self))

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel, self
        )
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)
        # 本文の欄では Enter が改行になるので、手をマウスへ移さずに決められるようにする
        for key in ("Ctrl+Return", "Ctrl+Enter"):
            QShortcut(QKeySequence(key), self).activated.connect(self._accept_by_key)

        layout = QVBoxLayout(self)
        layout.addWidget(self._text, 1)
        layout.addLayout(form)
        layout.addWidget(self._problem)
        layout.addWidget(self._buttons)
        self._text.textChanged.connect(self._sync)
        self._frame.valueChanged.connect(self._sync)
        self._duration.valueChanged.connect(self._sync)
        self.set_color(note.color)
        self._sync()
        self._text.setFocus()

    def _spin(self, value: int) -> QSpinBox:
        spin = QSpinBox(self)
        spin.setRange(0, _SPIN_LIMIT)
        spin.setValue(min(max(value, 0), _SPIN_LIMIT))
        return spin

    @property
    def text_box(self) -> QPlainTextEdit:
        return self._text

    @property
    def readable_box(self) -> QCheckBox:
        return self._readable

    @property
    def duration_box(self) -> QSpinBox:
        return self._duration

    @property
    def can_accept(self) -> bool:
        button = self._buttons.button(QDialogButtonBox.StandardButton.Ok)
        return button is not None and button.isEnabled()

    def note(self) -> Note:
        """書いたメモ ID と作者は渡された物のまま"""
        return replace(
            self._note,
            frame=self._frame.value(),
            duration=self._duration.value(),
            text=clean_note_text(self._text.toPlainText()),
            color=self._color,
            ai_readable=self._readable.isChecked(),
        )

    def set_color(self, color: str) -> None:
        self._color = color
        known = False
        # 並びに無い色の間は、どの色も選ばれていない形にする（1 つに絞る組のままでは外せない）
        self._swatches.setExclusive(False)
        for button, (value, _) in zip(self._swatches.buttons(), _COLORS, strict=True):
            button.setChecked(value == color.lower())
            known = known or button.isChecked()
        self._swatches.setExclusive(True)
        self._other.setIcon(QIcon() if known else _swatch(color))

    def _ask_color(self) -> None:
        chosen = QColorDialog.getColor(QColor(self._color), self, tr("メモの色"))
        if chosen.isValid():
            self.set_color(chosen.name())

    def _accept_by_key(self) -> None:
        if self.can_accept:
            self.accept()

    def _sync(self) -> None:
        count = len(clean_note_text(self._text.toPlainText()))
        over = count > NOTE_TEXT_LIMIT
        self._problem.setText(
            tr("本文が長すぎます（{count} 文字 上限 {limit}）", count=count, limit=NOTE_TEXT_LIMIT)
            if over
            else ""
        )
        self._problem.setVisible(over)
        start, length = self._frame.value(), self._duration.value()
        place = format_timecode(start, self._rate)
        if length:
            place = tr(
                "{start} 〜 {end}", start=place, end=format_timecode(start + length, self._rate)
            )
        self._place.setText(place)
        ok = self._buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok is not None:
            ok.setEnabled(count > 0 and not over)


class NoteListDialog(QDialog):
    """メモの一覧 選ぶとその位置へ再生ヘッドが動く 開いたまま編集を続けられる

    自分ではプロジェクトを変えない 置く・直す・消すは知らせるだけで、行うのは
    :class:`~sashimono.ui.timeline.notes.NoteEditor`
    """

    jump_requested = Signal(int)
    place_requested = Signal()
    edit_requested = Signal(str)
    delete_requested = Signal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("メモの一覧"))
        self.resize(460, 360)
        self._project: Project | None = None
        self._search = QLineEdit(self)
        self._search.setPlaceholderText(tr("本文で絞り込む"))
        self._search.setClearButtonEnabled(True)
        self._search.textChanged.connect(lambda _text: self._fill())

        self._table = QTableWidget(0, 3, self)
        self._table.setHorizontalHeaderLabels([tr("時刻"), tr("メモ"), tr("印")])
        self._table.verticalHeader().hide()
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._table.setWordWrap(False)
        header = self._table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self._table.itemSelectionChanged.connect(self._on_selected)
        # 同じ行をもう 1 度押しても飛ぶ 選び直しの知らせだけでは、再生ヘッドを動かした後に
        # 選んだままの行を押しても戻れない
        self._table.cellClicked.connect(lambda _row, _column: self._jump())
        self._table.cellDoubleClicked.connect(lambda _row, _column: self._edit())

        place = self._button(tr("再生ヘッドに置く…"), self.place_requested.emit)
        self._edit_button = self._button(tr("直す…"), self._edit)
        self._delete_button = self._button(tr("削除"), self._delete)
        close = self._button(tr("閉じる"), self.close)
        self._empty = QLabel(self)
        self._empty.setWordWrap(True)

        buttons = QHBoxLayout()
        for button in (place, self._edit_button, self._delete_button):
            buttons.addWidget(button)
        buttons.addStretch(1)
        buttons.addWidget(close)
        layout = QVBoxLayout(self)
        layout.addWidget(self._search)
        layout.addWidget(self._table, 1)
        layout.addWidget(self._empty)
        layout.addLayout(buttons)
        self._on_selected()

    def _button(self, text: str, slot: Callable[[], object]) -> QPushButton:
        button = QPushButton(text, self)
        # 絞り込みの欄の Enter が、先頭のボタン（置く）を押したことにならないようにする
        button.setAutoDefault(False)
        button.clicked.connect(lambda _checked=False: slot())
        return button

    @property
    def table(self) -> QTableWidget:
        return self._table

    @property
    def search_box(self) -> QLineEdit:
        return self._search

    def set_project(self, project: Project) -> None:
        """今のタイムライン（開いているシーン）のメモを並べる 変わっていなければ作り直さない"""
        before, self._project = self._project, project
        if (
            before is not None
            and before.timeline.notes is project.timeline.notes
            and before.rate == project.rate
        ):
            return
        self._fill()

    def selected(self) -> tuple[NoteId, ...]:
        rows = sorted({index.row() for index in self._table.selectedIndexes()})
        return tuple(NoteId(str(self._data(row, Qt.ItemDataRole.UserRole))) for row in rows)

    def _data(self, row: int, role: Qt.ItemDataRole) -> object:
        item = self._table.item(row, 0)
        return item.data(role) if item is not None else None

    def _fill(self) -> None:
        if self._project is None:
            return
        words = self._search.text().casefold().split()
        every = self._project.timeline.notes
        notes = [n for n in every if all(word in n.text.casefold() for word in words)]
        kept = set(self.selected())
        # 作り直しで選び直しの知らせを出さない 出すと、編集のたびに再生ヘッドが飛ぶ
        with QSignalBlocker(self._table):
            self._table.clearSelection()
            self._table.setRowCount(len(notes))
            for row, note in enumerate(notes):
                self._put_row(row, note, self._project.rate)
            self._table.setSelectionMode(QAbstractItemView.SelectionMode.MultiSelection)
            for row, note in enumerate(notes):
                if note.id in kept:
                    self._table.selectRow(row)
            self._table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self._empty.setVisible(not notes)
        self._empty.setText(
            tr("当てはまるメモがありません")
            if every
            else tr("メモはまだありません 目盛りの上の帯をダブルクリックしても置けます")
        )
        self._sync_buttons()

    def _put_row(self, row: int, note: Note, rate: FrameRate) -> None:
        place = format_timecode(note.frame, rate)
        if note.duration > 0:
            place = tr("{start} 〜 {end}", start=place, end=format_timecode(note.end, rate))
        marks = []
        if note.author is not Author.PERSON:
            marks.append("AI")
        if not note.ai_readable:
            marks.append(tr("AI に読ませない"))
        for column, text in enumerate((place, first_line(note.text), tr("・").join(marks))):
            item = QTableWidgetItem(text)
            item.setToolTip(plain_tip(note.text))
            self._table.setItem(row, column, item)
        first = self._table.item(row, 0)
        if first is not None:
            first.setIcon(_swatch(note.color))
            first.setData(Qt.ItemDataRole.UserRole, str(note.id))

    def _on_selected(self) -> None:
        # 上下の矢印キーで選んだときも飛ぶ
        self._sync_buttons()
        self._jump()

    def _sync_buttons(self) -> None:
        count = len(self.selected())
        self._edit_button.setEnabled(count == 1)
        self._delete_button.setEnabled(count > 0)

    def _jump(self) -> None:
        chosen = self.selected()
        if self._project is None or len(chosen) != 1:
            return
        for note in self._project.timeline.notes:
            if note.id == chosen[0]:
                self.jump_requested.emit(note.frame)

    def _edit(self) -> None:
        chosen = self.selected()
        if len(chosen) == 1:
            self.edit_requested.emit(str(chosen[0]))

    def _delete(self) -> None:
        chosen = self.selected()
        if chosen:
            self.delete_requested.emit(chosen)
