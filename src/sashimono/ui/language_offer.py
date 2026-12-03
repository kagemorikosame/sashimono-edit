"""表示の言語を勧める・変えたら再起動を促す（#577）

既定の言語は日本語で固定する OS の言語に黙って合わせると、版を上げただけで今の利用者の
画面が変わる 代わりに、初めて起動したときに OS の言語が日本語でなければ、使える言語への
切り替えを 1 度だけ勧める 勧める窓の文は日本語と英語を並べる（日本語の読めない人が読む窓で、
まだどの言語の表も引いていない）
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from PySide6.QtCore import QLocale, Qt
from PySide6.QtWidgets import QMessageBox, QWidget

from sashimono.core.i18n import Shelf, scan, suggested_language, tr
from sashimono.ui.workspace import Preferences

__all__ = ["ask_switch", "offer_language", "offer_text", "tell_restart"]

#: 尋ねる窓 ``(親, 題, 文, 切り替えるボタン, 断るボタン)`` を受け、切り替えるなら真 試験で差し替える
Ask = Callable[[QWidget | None, str, str, str, str], bool]


def offer_text(name: str) -> tuple[str, str, str, str]:
    """勧める窓の ``(題, 文, 切り替えるボタン, 断るボタン)`` 日本語と英語を並べる"""
    title = "表示の言語 / Display language"
    text = (
        f"Sashimono Edit の画面を {name} にしますか 再起動すると切り替わります\n"
        "後から設定の「表示の言語」で変えられます\n\n"
        f"Switch the Sashimono Edit interface to {name}? It takes effect after a restart.\n"
        "You can change it later with the display language in the settings."
    )
    return title, text, f"{name} にする / Use {name}", "日本語のまま / Keep Japanese"


def ask_switch(parent: QWidget | None, title: str, text: str, yes: str, no: str) -> bool:
    """勧める窓を出す 切り替えるなら真"""
    box = QMessageBox(QMessageBox.Icon.Question, title, text, QMessageBox.StandardButton.NoButton)
    # 言語の名前は言語パックから来る 文字の飾り（<b> や <img>）として読ませない
    box.setTextFormat(Qt.TextFormat.PlainText)
    if parent is not None:
        box.setParent(parent, box.windowFlags())
    switch = box.addButton(yes, QMessageBox.ButtonRole.AcceptRole)
    box.addButton(no, QMessageBox.ButtonRole.RejectRole)
    box.exec()
    chosen = box.clickedButton() is switch
    box.deleteLater()
    return chosen


def offer_language(
    parent: QWidget | None,
    preferences: Preferences,
    *,
    system: str | None = None,
    shelf: Shelf | None = None,
    ask: Ask = ask_switch,
) -> Preferences | None:
    """勧めるなら尋ね、変えた設定を返す 尋ねなかったら ``None``

    勧めたら、切り替えても断っても「勧めた」と覚える 断った人に起動のたびに尋ねない
    OS が日本語のとき・勧める言語が無いときは覚えない（後で言語パックを置いたら勧められる）
    """
    if preferences.language_offered:
        return None
    found = shelf if shelf is not None else scan()
    names = dict(found.languages())
    language = suggested_language(system if system is not None else QLocale.system().name(), names)
    if language is None:
        return None
    switch = ask(parent, *offer_text(names[language]))
    return replace(
        preferences,
        language_offered=True,
        language=language if switch else preferences.language,
    )


def tell_restart(parent: QWidget | None) -> None:
    """表示の言語を変えたら、再起動で切り替わると知らせる"""
    QMessageBox.information(
        parent, tr("表示の言語"), tr("表示の言語は、Sashimono を再起動すると切り替わります")
    )
