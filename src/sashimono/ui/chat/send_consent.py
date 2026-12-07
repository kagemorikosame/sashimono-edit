"""AI が外（Anthropic）へ送る前に、送ってよいかを尋ねる窓（#342 D4）

何がどこへ送られるかを、送る前に言葉で出す 答えは 3 つ

- 送る 次からは尋ねない（設定の「AI へ送る物」に覚える）
- アプリを閉じるまで送る（設定には書かない 次に起動したらまた尋ねる）
  呼び出しごとに尋ねる設定なら「今回は送る」（この 1 回だけ）
- 送らない（アプリを閉じるまで尋ねない 設定で変えればまた尋ねる）

既定のボタンは「送らない」にする Enter を押しただけで絵が外へ出ると、読まずに
押した人が取り返せない ✕ と Esc は送らず、答えも覚えない（次に送るときにまた尋ねる）

送る物の中身の下見（#425）は種類ごとの件数をいつも出し、行と絵は「詳細を見る」で開く
字幕の多い作品で全部を開いて出すと、窓が画面に収まらず、出すのも重くなる 中身は開いた
ときに初めて作る

外の AI（#560 :attr:`SendRequest.source`）が尋ねるときは、送り先がアプリの中の Claude ではなく、
本人が繋いだ AI の会社だと問いと説明に書き、締め切りまでの残りを出して、過ぎたら自分で閉じる
"""

from __future__ import annotations

import math
import time
from collections.abc import Iterable

from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from sashimono.ai.outbound import (
    SAMPLE_HEAD,
    Outbound,
    Sample,
    SendAnswer,
    SendRequest,
    clip_line,
)
from sashimono.core.i18n import tr, tr_filled, tr_later
from sashimono.ui.flow_layout import FlowLayout

__all__ = [
    "SEND_ALWAYS_TEXT",
    "SEND_DENY_TEXT",
    "SEND_ONCE_TEXT",
    "SEND_THIS_TIME_TEXT",
    "THUMBNAIL_WIDTH",
    "SampleView",
    "SendConsentDialog",
    "ask_send",
]

SEND_ALWAYS_TEXT = tr_later("送る（次からは尋ねない）")
SEND_ONCE_TEXT = tr_later("アプリを閉じるまで送る")
SEND_THIS_TIME_TEXT = tr_later("今回は送る")
SEND_DENY_TEXT = tr_later("送らない")
#: 詳細を開くボタンの文
SHOW_DETAILS_TEXT = tr_later("詳細を見る")
HIDE_DETAILS_TEXT = tr_later("詳細を閉じる")

#: 絵の下見の大きさ（画素） 何枚並んでも窓の幅に収まり、映っている物は見分けられる大きさ
THUMBNAIL_WIDTH = 240
THUMBNAIL_HEIGHT = 160
#: 窓が使う画面の高さの割合 これより高い中身は巻物で読む
SCREEN_SHARE = 0.85
#: 窓の幅の下限（画素） 狭い画面でも収まり、説明の文が 1 行に 30 文字ほど入る幅
MINIMUM_WIDTH = 560
#: 行の下見の高さ（行） これより長い分は欄の中で巻いて読む 窓が画面からはみ出さないように
LINES_VISIBLE = 8


def _remaining(deadline: float | None) -> str:
    """締め切りまでの残りの言い方 締め切りが無ければ空"""
    if deadline is None:
        return ""
    seconds = max(0, math.ceil(deadline - time.monotonic()))
    return tr(
        "あと {seconds} 秒で、送らずに断ります（表示 → 設定… の「外の AI の頼みを待つ長さ」）",
        seconds=seconds,
    )


def sample_heading(sample: Sample) -> str:
    """種類 1 つの見出し 件数と、詳細を開かずに見せる頭の数行"""
    heading = tr("{label}: {amount}", label=tr(sample.kind.label), amount=tr_filled(sample.amount))
    # 絵の説明はコマの位置だけなので、頭の行には出さず詳細で絵と並べる
    head = list(sample.lines[:SAMPLE_HEAD]) if sample.kind is not Outbound.FRAMES else []
    if head:
        more = len(sample.lines) - len(head) + sample.omitted
        heading += "\n" + "\n".join(f"  {clip_line(line)}" for line in head)
        if more > 0:
            heading += tr("\n  …ほか {more_text} 件", more_text=more)
    if sample.note:
        heading += "\n  " + tr_filled(sample.note)
    return heading


class SampleView(QWidget):
    """種類 1 つの下見の中身 行の一覧と絵（設定画面の「最後に送った物」でも使う）"""

    def __init__(self, sample: Sample, parent: QWidget | None = None) -> None:
        """見出し・注意・絵・行の順に並べる"""
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        title = QLabel(
            tr("{label}: {amount}", label=tr(sample.kind.label), amount=tr_filled(sample.amount)),
            self,
        )
        font = title.font()
        font.setBold(True)
        title.setFont(font)
        layout.addWidget(title)
        if sample.note:
            note = QLabel(tr_filled(sample.note), self)
            note.setWordWrap(True)
            layout.addWidget(note)
        if sample.images:
            layout.addWidget(_thumbnails(sample.images, self))
        lines = list(sample.lines)
        if sample.omitted:
            lines.append(
                tr(
                    "…ほか {omitted} 件（下見に出すのは先頭の {count} 件）",
                    omitted=sample.omitted,
                    count=len(sample.lines),
                )
            )
        if lines:
            text = QPlainTextEdit(self)
            text.setReadOnly(True)
            text.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
            text.setPlainText("\n".join(lines))
            height = text.fontMetrics().lineSpacing() * min(len(lines), LINES_VISIBLE) + 12
            text.setFixedHeight(height)
            layout.addWidget(text)
        if not lines and not sample.images:
            layout.addWidget(QLabel(tr("中身はありません"), self))


def _thumbnails(images: Iterable[bytes], parent: QWidget) -> QWidget:
    """絵の縮小を横に並べる 並びきらない分は横に巻いて見る"""
    row = QWidget(parent)
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    for png in images:
        label = QLabel(row)
        pixmap = QPixmap()
        if pixmap.loadFromData(png):
            label.setPixmap(
                pixmap.scaled(
                    THUMBNAIL_WIDTH,
                    THUMBNAIL_HEIGHT,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
        else:
            label.setText(tr("（絵を読めませんでした）"))
        layout.addWidget(label)
    layout.addStretch(1)
    scroll = QScrollArea(parent)
    scroll.setWidget(row)
    scroll.setWidgetResizable(True)
    scroll.setFrameShape(QScrollArea.Shape.NoFrame)
    scroll.setFixedHeight(THUMBNAIL_HEIGHT + 24)
    return scroll


class SendConsentDialog(QDialog):
    """送ってよいかの窓 答えは :attr:`answer`（✕・Esc なら ``None``）"""

    def __init__(self, request: SendRequest, parent: QWidget | None = None) -> None:
        """問いと説明、見出し、詳細のボタン、答えのボタンを並べる"""
        super().__init__(parent)
        self._request = request
        self.answer: SendAnswer | None = None
        self.setWindowTitle(tr("AI へ送る物の確かめ"))
        outer = QVBoxLayout(self)
        self._outer = outer
        # ボタンのほかは全部を 1 つの巻物に入れる 大きな字や長い見出し、開いた詳細で中身が
        # 画面より高くなっても、窓は画面に収め、ボタンはいつも見えるようにする
        body = QWidget(self)
        layout = QVBoxLayout(body)
        layout.setContentsMargins(0, 0, 0, 0)
        # 外の AI（#559 #560）の確かめは、送り先がアプリの中の Claude ではないと
        # 問いの頭から分かるように
        asked = (
            tr("外の AI（{source}）へ、次の物を送ってよいですか？", source=request.source)
            if request.source
            else tr("AI アシスタントへ、次の物を送ってよいですか？")
        )
        question = QLabel(asked, body)
        question.setWordWrap(True)
        font = question.font()
        font.setBold(True)
        question.setFont(font)
        layout.addWidget(question)
        self.info = QLabel(request.text(), body)
        self.info.setWordWrap(True)
        self.info.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.info)
        # 名乗り（外の AI が書ける #560）と下見の本文は平文で出す Qt が HTML として読むと、
        # タグで見た目を変えて送り先の文を偽れる（PR #566 の CodeRabbit の指摘と同じ穴）
        for label in (question, self.info):
            label.setTextFormat(Qt.TextFormat.PlainText)
        self.headings: list[QLabel] = []
        for sample in request.samples:
            heading = QLabel(sample_heading(sample), body)
            heading.setTextFormat(Qt.TextFormat.PlainText)
            heading.setWordWrap(True)
            heading.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.headings.append(heading)
            layout.addWidget(heading)
        self.toggle = QToolButton(body)
        self.toggle.setText(tr(SHOW_DETAILS_TEXT))
        self.toggle.setCheckable(True)
        self.toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.toggle.setArrowType(Qt.ArrowType.RightArrow)
        self.toggle.setVisible(bool(request.samples))
        self.toggle.toggled.connect(self._show_details)
        layout.addWidget(self.toggle)
        #: 締め切りまでの残り（外の AI #560） 締め切りの無い確かめでは出さない
        self.remaining = QLabel(_remaining(request.deadline), body)
        self.remaining.setWordWrap(True)
        self.remaining.setVisible(request.deadline is not None)
        layout.addWidget(self.remaining)
        layout.addStretch(1)
        #: 開いたときに作る 開かない人の所で絵を読み込まない
        self.details: QWidget | None = None
        self._layout = layout
        self._body = body
        self._scroller = QScrollArea(self)
        self._scroller.setWidget(body)
        self._scroller.setWidgetResizable(True)
        self._scroller.setFrameShape(QScrollArea.Shape.NoFrame)
        outer.addWidget(self._scroller)
        # 狭い画面ではボタンを折り返す 横に並べたままだと、窓が画面より広くなり端のボタンを押せない
        self._buttons = QWidget(self)
        buttons = FlowLayout(self._buttons)
        self.always = QPushButton(tr(SEND_ALWAYS_TEXT), self)
        self.once = QPushButton(
            tr(SEND_THIS_TIME_TEXT) if request.each_call else tr(SEND_ONCE_TEXT), self
        )
        self.deny = QPushButton(tr(SEND_DENY_TEXT), self)
        for button, answer in (
            (self.always, SendAnswer.ALWAYS),
            (self.once, SendAnswer.UNTIL_CLOSE),
            (self.deny, SendAnswer.DENY),
        ):
            button.setAutoDefault(False)
            button.clicked.connect(lambda _checked=False, chosen=answer: self._choose(chosen))
            button.setParent(self._buttons)
            buttons.addWidget(button)
        self.deny.setDefault(True)
        self.deny.setFocus()
        # ボタンの並びも巻物に入れる 折り返しても 1 つのボタンが画面より広い（大きな字で狭い画面）
        # ときは、横に巻いて全体を押せるようにする 巻物に入れないと、窓の最小の幅がボタンの幅に
        # 引っ張られ、画面からはみ出す
        self._button_scroller = QScrollArea(self)
        self._button_scroller.setWidget(self._buttons)
        self._button_scroller.setWidgetResizable(True)
        self._button_scroller.setFrameShape(QScrollArea.Shape.NoFrame)
        self._button_scroller.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        outer.addWidget(self._button_scroller)
        self._fit_to_screen()
        if request.deadline is not None:
            # 外の AI は自分の時間切れで諦める 締め切りを過ぎた・切れたなどで畳まれた確かめを
            # 出したままにすると、押しても届かない答えのボタンが残る
            self._timer = QTimer(self)
            self._timer.setInterval(200)
            self._timer.timeout.connect(self.tick)
            self._timer.start()

    def tick(self) -> None:
        """締め切りまでの残りを書き直し、畳まれたか締め切りを過ぎたら閉じる（外の AI）"""
        request = self._request
        deadline = request.deadline
        if request.done.is_set() or (deadline is not None and time.monotonic() >= deadline):
            # 締め切りを窓が先に見たときは、時間切れの訳を先に付けてから閉じる 付けないと、画面が
            # 本人が閉じたと見て「送らずに窓を閉じました」と残す（PR #566 の CodeRabbit の指摘）
            request.give_up(tr_later("締め切りまでに送ってよいかの返事がありませんでした"))
            self._timer.stop()
            self.reject()
            return
        self.remaining.setText(_remaining(deadline))

    def changeEvent(self, event: QEvent) -> None:  # noqa: N802  Qt の名前に合わせる
        """字の大きさが変わったら測り直す ボタンの並びの高さは字の大きさで決まる"""
        super().changeEvent(event)
        if event.type() == QEvent.Type.FontChange and hasattr(self, "_button_scroller"):
            self._fit_to_screen()

    def _choose(self, answer: SendAnswer) -> None:
        """押したボタンの答えを持って閉じる"""
        self.answer = answer
        self.accept()

    def _show_details(self, shown: bool) -> None:
        """詳細を開け閉めする 初めて開いたときに中身を作る"""
        self.toggle.setText(tr(HIDE_DETAILS_TEXT) if shown else tr(SHOW_DETAILS_TEXT))
        self.toggle.setArrowType(Qt.ArrowType.DownArrow if shown else Qt.ArrowType.RightArrow)
        if self.details is None and shown:
            self.details = self._build_details()
            self._layout.insertWidget(self._layout.indexOf(self.toggle) + 1, self.details)
        if self.details is not None:
            self.details.setVisible(shown)
        self._fit_to_screen()

    def _build_details(self) -> QWidget:
        """種類ごとの下見の中身（行と絵）を並べる"""
        details = QWidget(self._body)
        column = QVBoxLayout(details)
        column.setContentsMargins(0, 0, 0, 0)
        for sample in self._request.samples:
            column.addWidget(SampleView(sample, details))
        return details

    def _fit_to_screen(self) -> None:
        """中身の大きさで開く ただし画面に収める（残りは巻物で読む ボタンは巻物の外）

        幅は :data:`MINIMUM_WIDTH` を目安にするが、画面より狭い所では画面に合わせる
        説明の文が細く折れて縦に伸びるのは巻物で読めるが、画面からはみ出した所は押せない
        """
        wanted = self._body.sizeHint()
        bar = self._scroller.verticalScrollBar().sizeHint().width()
        margins = self._outer.contentsMargins()
        extra = margins.top() + margins.bottom() + margins.left() + margins.right()
        width = max(MINIMUM_WIDTH, wanted.width() + bar + 24)
        height_limit: int | None = None
        screen = self.screen()
        if screen is not None:
            available = screen.availableGeometry()
            width = min(width, int(available.width() * 0.9))
            height_limit = int(available.height() * SCREEN_SHARE)
        self.setMinimumWidth(min(MINIMUM_WIDTH, width))
        inner = max(1, width - extra)
        flow = self._buttons.layout()
        buttons = flow.heightForWidth(inner) if flow is not None else 0
        widest = max(button.sizeHint().width() for button in (self.always, self.once, self.deny))
        if widest > inner:
            # 1 つのボタンも入らない幅 横の巻物の棒の分だけ高くして、棒がボタンに重ならないように
            buttons += self._button_scroller.horizontalScrollBar().sizeHint().height()
        self._button_scroller.setFixedHeight(buttons)
        height = wanted.height() + buttons + extra + 16
        if height_limit is not None:
            height = min(height, height_limit)
        self.resize(width, height)


def ask_send(parent: QWidget | None, request: SendRequest) -> SendAnswer | None:
    """窓を出して答えを返す 閉じるボタン（✕・Esc）で閉じたら ``None``（送らない 覚えない）"""
    dialog = SendConsentDialog(request, parent)
    dialog.exec()
    answer = dialog.answer
    dialog.deleteLater()
    return answer
