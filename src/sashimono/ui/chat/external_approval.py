"""外の AI からの編集を許すかを尋ねる窓（#560）

アプリの中の AI の許可は AI のパネルの中の箱で尋ねるが、外の AI の頼みは本人が AI のパネルを
見ていなくても来る パネルを畳んでいる人には箱が見えないので、窓を出して止める

- 頼んだのがアプリの中の AI（Claude）ではなく、本人が繋いだ外の AI だと先に書く
  同じ文面だと、アプリの中の AI に頼んだ覚えの無い人が、何の頼みか分からないまま許す
- 締め切り（外の AI の時間切れより前）までの残りの秒を出し、過ぎたら自分で閉じる
  閉じずに残すと、押しても外の AI へは届かない（もう諦めている）許可のボタンが残る
- 既定のボタンは「許可しない」 Enter を押しただけで作品が変わらないように ✕ と Esc も許さない
- アプリを最小化しても、窓は閉じず頼みも断らない 本人は外の AI の画面や資料を見るために
  最小化することが多く、そのたびに断ると頼み直しを強いる 待ちは締め切り（既定 45 秒）で必ず
  終わり、出したときにタスクバーで知らせている
"""

from __future__ import annotations

import math
import time
from collections.abc import Callable

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from sashimono.ai.bridge import Approval
from sashimono.core.i18n import tr, tr_later

__all__ = [
    "ALLOW_TEXT",
    "DENY_TEXT",
    "ExternalApprovalDialog",
    "ask_external",
    "remaining_text",
]

ALLOW_TEXT = tr_later("許可する（作品を変える）")
DENY_TEXT = tr_later("許可しない")
#: 残りの秒を書き直す間隔（ミリ秒） 1 秒ごとより細かくして、閉じる遅れを短くする
_TICK_MS = 200


def remaining_text(deadline: float | None, now: float) -> str:
    """締め切りまでの残りの言い方 締め切りが無ければ空"""
    if deadline is None:
        return ""
    seconds = max(0, math.ceil(deadline - now))
    return tr(
        "あと {seconds} 秒で、許可せずに断ります（表示 → 設定… の「外の AI の頼みを待つ長さ」）",
        seconds=seconds,
    )


class ExternalApprovalDialog(QDialog):
    """外の AI の編集を許すかの窓 答えは :attr:`allowed`（閉じた・時間切れなら ``None``）"""

    def __init__(
        self,
        approval: Approval,
        parent: QWidget | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__(parent)
        self._approval = approval
        self._clock = clock
        self.allowed: bool | None = None
        self.setWindowTitle(tr("外の AI からの変更の確かめ"))
        layout = QVBoxLayout(self)
        source = approval.source or tr("名乗り無し")
        head = QLabel(tr("外の AI（{source}）が、作品を変えようとしています", source=source), self)
        font = head.font()
        font.setBold(True)
        head.setFont(font)
        head.setWordWrap(True)
        layout.addWidget(head)
        note = QLabel(
            tr(
                "アプリの中の AI アシスタント（Claude）ではなく、この PC "
                "であなたが繋いだ外の AI からの"
                "頼みです 許すと作品が変わります 変えた後は〔元に戻す〕で戻せます（取り消しの名前の"
                "頭に〔外の AI …〕と出ます）"
            ),
            self,
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        self.summary = QLabel(approval.summary, self)
        self.summary.setWordWrap(True)
        self.summary.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.summary)
        self.remaining = QLabel(remaining_text(approval.deadline, clock()), self)
        self.remaining.setWordWrap(True)
        self.remaining.setVisible(approval.deadline is not None)
        layout.addWidget(self.remaining)
        # どの欄も平文で出す 名乗りと引数は外の AI が書けるので、Qt が HTML として読むと、
        # タグで見た目を変えて文面を偽れる（PR #566 の CodeRabbit の指摘）
        for label in (head, note, self.summary, self.remaining):
            label.setTextFormat(Qt.TextFormat.PlainText)
        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.allow = QPushButton(tr(ALLOW_TEXT), self)
        self.deny = QPushButton(tr(DENY_TEXT), self)
        for button in (self.allow, self.deny):
            button.setAutoDefault(False)
            buttons.addWidget(button)
        self.deny.setDefault(True)
        self.deny.setFocus()
        self.allow.clicked.connect(lambda: self._choose(True))
        self.deny.clicked.connect(lambda: self._choose(False))
        layout.addLayout(buttons)
        self._timer = QTimer(self)
        self._timer.setInterval(_TICK_MS)
        self._timer.timeout.connect(self.tick)
        self._timer.start()
        self.setMinimumWidth(480)

    def tick(self) -> None:
        """残りの秒を書き直し、畳まれたか締め切りを過ぎたら閉じる"""
        approval = self._approval
        now = self._clock()
        if approval.done.is_set() or (approval.deadline is not None and now >= approval.deadline):
            # ブリッジが切れた・時間切れ・中断で畳んだ 押しても届かないので閉じる
            # 締め切りを窓が先に見たときは、時間切れの訳を先に付けてから閉じる 付けないと、画面が
            # 本人が閉じたと見て「許可しませんでした」と外の AI へ返す（PR #566 の CodeRabbit）
            approval.deny(tr_later("締め切りまでに許可の返事がありませんでした"))
            self._timer.stop()
            self.reject()
            return
        self.remaining.setText(remaining_text(approval.deadline, now))

    def _choose(self, allowed: bool) -> None:
        self._timer.stop()
        # 押した時に締め切りを見る 次の時計より前に押された許しも、締め切りの後なら通さない
        # （許す所 :meth:`Approval.allow` でも断る）
        deadline = self._approval.deadline
        if allowed and deadline is not None and self._clock() >= deadline:
            # 時間切れの訳を先に付ける 付けずに閉じると、画面が「許可しませんでした」と外の AI へ
            # 返す（PR #566 の CodeRabbit の指摘）
            self._approval.deny(tr_later("締め切りを過ぎてから許可が押されました"))
            self.reject()
            return
        self.allowed = allowed
        self.accept()


def ask_external(parent: QWidget | None, approval: Approval) -> bool | None:
    """窓を出して答えを返す 許可なら真、許可しないなら偽、閉じた・時間切れなら ``None``"""
    dialog = ExternalApprovalDialog(approval, parent)
    dialog.exec()
    allowed = dialog.allowed
    dialog.deleteLater()
    return allowed
