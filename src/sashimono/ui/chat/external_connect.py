"""外の AI の接続を許すかを尋ねる窓（#561）

外の AI（Claude Code・Codex）が初めて道具を呼んだときに出す 許し方は「この接続の間だけ」と
「次からも」の 2 つ（:class:`~sashimono.ai.remote_clients.ConnectAnswer`）

- 名乗りは外の AI が自分で書く物で、確かな見分けにならないと書く 同じ PC の今のユーザーの
  プログラムなら同じ名前を名乗れる 「次からも」は名乗りで覚えるので、それを知って選べるように
- 締め切り（外の AI の時間切れより前）までの残りの秒を出し、過ぎたら自分で閉じる
- 既定のボタンは「断る」 Enter を押しただけで作品が読まれないように ✕ と Esc も許さない
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from sashimono.ai.remote_clients import ConnectAnswer, ConnectRequest
from sashimono.core.i18n import tr, tr_later

__all__ = [
    "ALWAYS_TEXT",
    "DENY_TEXT",
    "IDENTITY_NOTE",
    "ONCE_TEXT",
    "ExternalConnectDialog",
    "ask_connect",
]

ONCE_TEXT = tr_later("この接続の間だけ許す")
ALWAYS_TEXT = tr_later("次からも許す")
DENY_TEXT = tr_later("断る")
#: 名乗りが確かな見分けにならないことの説明 窓と設定画面で同じ文を使う
IDENTITY_NOTE = tr_later(
    "名乗りは外の AI が自分で書く名前で、確かな見分けにはなりません この PC の今のユーザーの"
    "プログラムなら、同じ名前を名乗れます 「次からも許す」はこの名乗りで覚え、表示 → 設定… の"
    "「許した外の AI」から取り消せます"
)
#: 残りの秒を書き直す間隔（ミリ秒）
_TICK_MS = 200


def remaining_text(deadline: float, now: float) -> str:
    seconds = max(0, math.ceil(deadline - now))
    return tr(
        "あと {seconds} 秒で、許さずに断ります（表示 → 設定… の「外の AI の頼みを待つ長さ」）",
        seconds=seconds,
    )


class ExternalConnectDialog(QDialog):
    """外の AI の接続を許すかの窓 答えは :attr:`answer`（断った・閉じた・時間切れなら ``None``）"""

    def __init__(
        self,
        request: ConnectRequest,
        parent: QWidget | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(parent)
        self._request = request
        self._clock = clock
        self.answer: ConnectAnswer | None = None
        #: 本人がボタンで断った（閉じた・時間切れとは分ける 同じ接続からはもう尋ねない）
        self.denied = False
        self.setWindowTitle(tr("外の AI からの接続の確かめ"))
        layout = QVBoxLayout(self)
        head = QLabel(
            tr(
                "外の AI（{label_text}）が、このアプリに繋ごうとしています",
                label_text=_shown_label(request),
            ),
            self,
        )
        font = head.font()
        font.setBold(True)
        head.setFont(font)
        head.setWordWrap(True)
        layout.addWidget(head)
        note = QLabel(
            tr(
                "アプリの中の AI アシスタント（Claude）ではなく、この PC で動いている外の AI"
                "（Claude Code・Codex など）からの接続です 許すと、開いている作品（保存していない"
                "編集も含む）を読めるようになります "
                "作品を変えるときと外へ送る物は、設定（「外の AI の"
                "変更を自動で承認する」と「AI へ送る物」）に従い、確かめる設定なら別の窓で尋ねます"
                " 覚えのない接続なら断ってください"
            ),
            self,
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        identity = QLabel(tr(IDENTITY_NOTE), self)
        identity.setWordWrap(True)
        layout.addWidget(identity)
        self.remaining = QLabel(remaining_text(request.deadline, clock()), self)
        self.remaining.setWordWrap(True)
        layout.addWidget(self.remaining)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.once = QPushButton(tr(ONCE_TEXT), self)
        self.always = QPushButton(tr(ALWAYS_TEXT), self)
        self.deny = QPushButton(tr(DENY_TEXT), self)
        for button in (self.once, self.always, self.deny):
            button.setAutoDefault(False)
            buttons.addWidget(button)
        self.deny.setDefault(True)
        self.deny.setFocus()
        self.once.clicked.connect(lambda: self._choose(ConnectAnswer.ONCE))
        self.always.clicked.connect(lambda: self._choose(ConnectAnswer.ALWAYS))
        self.deny.clicked.connect(lambda: self._choose(None))
        layout.addLayout(buttons)
        self._timer = QTimer(self)
        self._timer.setInterval(_TICK_MS)
        self._timer.timeout.connect(self.tick)
        self._timer.start()
        self.setMinimumWidth(480)

    def tick(self) -> None:
        """残りの秒を書き直し、畳まれたか締め切りを過ぎたら閉じる"""
        request = self._request
        now = self._clock()
        if request.done.is_set() or now >= request.deadline:
            # 外の AI が切れた・時間切れ・設定を切った 押しても届かないので閉じる
            self._timer.stop()
            self.reject()
            return
        self.remaining.setText(remaining_text(request.deadline, now))

    def _choose(self, answer: ConnectAnswer | None) -> None:
        self._timer.stop()
        self.answer = answer
        self.denied = answer is None
        self.accept()


def ask_connect(parent: QWidget | None, request: ConnectRequest) -> ConnectAnswer | bool | None:
    """窓を出して答えを返す 許し方、断ったなら偽、閉じた・時間切れなら ``None``"""
    dialog = ExternalConnectDialog(request, parent)
    dialog.exec()
    answer: ConnectAnswer | bool | None = dialog.answer
    if answer is None and dialog.denied:
        answer = False
    dialog.deleteLater()
    return answer


def _shown_label(request: ConnectRequest) -> str:
    """窓に書く出し所 名乗りと版は外の AI が書いた物なので訳さず、アプリが足す言葉だけを訳す

    :attr:`ConnectRequest.label` は日本語のまま覚えて記録にも書く値なので、窓では組み直す
    """
    parts = [request.name or tr("名乗り無し")]
    if request.version:
        parts.append(request.version)
    if request.pid is not None:
        parts.append(tr("プロセス {pid}", pid=request.pid))
    return " ".join(parts)
