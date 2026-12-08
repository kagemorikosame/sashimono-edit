"""設定画面の表示の言語と、英語に切り替えた設定画面（#577 #578）"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QAbstractButton,
    QAbstractSpinBox,
    QApplication,
    QComboBox,
    QLabel,
    QLineEdit,
    QMessageBox,
    QSpinBox,
    QWidget,
)

from sashimono.core.i18n import Shelf, scan, using
from sashimono.core.model import Project
from sashimono.links import LANGUAGE_PACKS_URL
from sashimono.ui.language_offer import offer_language, offer_text
from sashimono.ui.main_window import MainWindow
from sashimono.ui.preferences_dialog import PreferencesDialog
from sashimono.ui.translation import install_qt_translation
from sashimono.ui.workspace import Preferences, PreferenceStore

JAPANESE = re.compile(r"[぀-ヿ一-鿿]")

#: 英語の画面でも日本語のまま出してよい文字 言語の選択肢の「日本語」は、読めない言語を選んだ人が
#: 戻り先を見つけられるよう、どの言語でも日本語で出す
ALLOWED = {"日本語"}


def _shelf(tmp_path: Path) -> Shelf:
    return scan(placed=tmp_path / "no-packs")


def _texts(dialog: QWidget) -> Iterator[str]:
    yield dialog.windowTitle()
    for widget in dialog.findChildren(QWidget):
        yield widget.toolTip()
        if isinstance(widget, (QLabel, QAbstractButton)):
            yield widget.text()
        elif isinstance(widget, QComboBox):
            yield from (widget.itemText(index) for index in range(widget.count()))
        elif isinstance(widget, QLineEdit):
            yield widget.placeholderText()
        if isinstance(widget, QSpinBox):
            yield widget.suffix()
        if isinstance(widget, QAbstractSpinBox):
            yield widget.specialValueText()


@pytest.fixture
def english(qt_application: QApplication, tmp_path: Path) -> Iterator[Shelf]:
    # 起動のときと同じく、Qt の標準の文言（OK と Cancel）も英語にそろえ、終われば日本語へ戻す
    shelf = _shelf(tmp_path)
    install_qt_translation(qt_application, "en")
    try:
        with using(shelf.catalog("en")):
            yield shelf
    finally:
        install_qt_translation(qt_application, "ja")


class TestEnglishSettings:
    def test_every_text_on_the_settings_screen_is_english(
        self, qt_application: QApplication, english: Shelf
    ) -> None:
        # 壊れると、英語を選んだ人の設定画面に日本語の項目が混ざる（#577 の目標 5）
        del qt_application
        dialog = PreferencesDialog(Preferences(), languages=english)
        left = sorted(
            {text for text in _texts(dialog) if JAPANESE.search(text) and text not in ALLOWED}
        )
        dialog.deleteLater()
        assert left == [], "\n".join(left)

    def test_the_title_and_the_language_row(
        self, qt_application: QApplication, english: Shelf
    ) -> None:
        # 壊れると、英語に切り替えても設定画面の題と言語の欄が日本語のまま
        del qt_application
        dialog = PreferencesDialog(Preferences(language="en"), languages=english)
        assert dialog.windowTitle() == "Settings"
        box = dialog._language
        assert [box.itemData(index) for index in range(box.count())] == ["ja", "en"]
        assert box.itemText(0) == "日本語"
        assert box.itemText(1) == "English"
        assert dialog.preferences().language == "en"
        dialog.deleteLater()

    def test_qt_buttons_follow_the_language(self, qt_application: QApplication) -> None:
        # 壊れると、英語の画面の確認の窓に日本語の「キャンセル」が混ざる
        try:
            assert install_qt_translation(qt_application, "en") is not None
            box = QMessageBox()
            box.setStandardButtons(QMessageBox.StandardButton.Cancel)
            cancel = box.button(QMessageBox.StandardButton.Cancel)
            assert cancel is not None
            assert cancel.text() == "Cancel"
            box.deleteLater()
        finally:
            install_qt_translation(qt_application, "ja")
        box = QMessageBox()
        box.setStandardButtons(QMessageBox.StandardButton.Cancel)
        cancel = box.button(QMessageBox.StandardButton.Cancel)
        assert cancel is not None
        assert cancel.text() == "キャンセル"
        box.deleteLater()


class TestLanguageRow:
    def test_the_chosen_language_is_kept(
        self, qt_application: QApplication, tmp_path: Path
    ) -> None:
        # 壊れると、設定画面で OK を押しただけで選んだ言語が日本語へ戻る
        del qt_application
        dialog = PreferencesDialog(Preferences(language="en"), languages=_shelf(tmp_path))
        assert dialog.preferences().language == "en"
        dialog._language.setCurrentIndex(dialog._language.findData("ja"))
        assert dialog.preferences().language == "ja"
        dialog.deleteLater()

    def test_a_missing_language_stays_chosen(
        self, qt_application: QApplication, tmp_path: Path
    ) -> None:
        # 壊れると、言語パックを一時だけ外した人の設定が、開いて OK しただけで日本語に書き換わる
        del qt_application
        dialog = PreferencesDialog(Preferences(language="fr"), languages=_shelf(tmp_path))
        assert dialog.preferences().language == "fr"
        assert "見つからない" in dialog._language.currentText()
        dialog.deleteLater()

    def test_placed_and_skipped_packs_are_shown(
        self, qt_application: QApplication, tmp_path: Path
    ) -> None:
        # 壊れると、置いた言語パックが本体の訳より先に出ていることや、読まれなかった訳が分からない
        del qt_application
        placed = tmp_path / "placed"
        placed.mkdir()
        (placed / "en.json").write_text(
            json.dumps(
                {"format": 1, "language": "en", "name": "English", "messages": {"設定": "Prefs"}}
            ),
            encoding="utf-8",
        )
        (placed / "broken.json").write_text("{", encoding="utf-8")
        dialog = PreferencesDialog(Preferences(), languages=scan(placed=placed))
        notes = dialog._language_notes.text()
        assert "置いた言語パックを使っています" in notes
        assert "en.json" in notes
        assert "broken.json" in notes
        assert "（置いた言語パック）" in dialog._language.itemText(1)
        dialog.deleteLater()

    def test_the_guide_button_opens_the_language_pack_guide(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、言語パックのフォルダは開けても、何をどう書けば読まれるかに辿り着けない
        del qt_application
        opened: list[str] = []
        warned: list[str] = []

        def open_url(url: QUrl) -> bool:
            opened.append(url.toString())
            return False

        monkeypatch.setattr(QDesktopServices, "openUrl", open_url)
        monkeypatch.setattr(QMessageBox, "warning", lambda _p, _t, text, *_a: warned.append(text))
        dialog = PreferencesDialog(Preferences(), languages=_shelf(tmp_path))
        dialog._open_language_guide()
        assert opened == [LANGUAGE_PACKS_URL]
        # 既定のブラウザが無い機械で黙ると、押しても何も起きないように見える
        # 打ち込めるよう URL を出す
        assert len(warned) == 1
        assert LANGUAGE_PACKS_URL in warned[0]
        dialog.deleteLater()


def test_the_self_check_sees_the_language_tables(qt_application: QApplication) -> None:
    """自己診断の「言語の表」が、本体の英語の表と qtbase_en を見つける

    壊れると、配る zip に表か Qt の訳を積み忘れても、zip の確かめで気付けない
    """
    del qt_application
    import sashimono.selfcheck as selfcheck

    assert "en" in selfcheck._language_tables()


def test_many_skipped_packs_are_summed_up_as_plain_text(
    qt_application: QApplication, tmp_path: Path
) -> None:
    """読まなかった言語パックが多くても設定画面のメモは数行で、文字の飾りとして読まない

    壊れると、数百置いた人の設定画面が理由で埋まり、名前の <img> や <b> が描かれる
    """
    del qt_application
    placed = tmp_path / "placed"
    placed.mkdir()
    for index in range(12):
        (placed / f"b{index}.json").write_text("{", encoding="utf-8")
    dialog = PreferencesDialog(Preferences(), languages=scan(placed=placed))
    notes = dialog._language_notes
    assert notes.textFormat() == Qt.TextFormat.PlainText
    lines = notes.text().splitlines()
    assert len(lines) == 6
    assert "7" in lines[-1]
    dialog.deleteLater()


class TestOfferedOnlyOnTheFirstStart:
    def test_no_file_means_a_first_start(self, tmp_path: Path) -> None:
        # 壊れると、初めて起動した日本語の読めない人に、英語があると勧められない
        assert PreferenceStore(tmp_path / "preferences.json").load().language_offered is False

    def test_an_older_file_is_not_offered(self, tmp_path: Path) -> None:
        # 壊れると、版を上げただけの今の利用者にまで、起動したときに言語の窓が割り込む
        path = tmp_path / "preferences.json"
        path.write_text(json.dumps({"theme": "dark"}), encoding="utf-8")
        assert PreferenceStore(path).load().language_offered is True

    def test_a_saved_answer_is_kept(self, tmp_path: Path) -> None:
        # 壊れると、初めての起動で窓より先に設定を書いた人が、勧められないまま終わる
        path = tmp_path / "preferences.json"
        path.write_text(json.dumps({"language_offered": False}), encoding="utf-8")
        assert PreferenceStore(path).load().language_offered is False


class TestOffer:
    def test_a_non_japanese_system_is_asked_once(self, tmp_path: Path) -> None:
        # 壊れると、日本語の読めない人が英語があることに気付けないか、断っても毎回尋ねられる
        asked: list[str] = []

        def ask(_parent: QWidget | None, _title: str, text: str, _yes: str, _no: str) -> bool:
            asked.append(text)
            return True

        shelf = _shelf(tmp_path)
        chosen = offer_language(None, Preferences(), system="de_DE", shelf=shelf, ask=ask)
        assert chosen is not None
        assert (chosen.language, chosen.language_offered) == ("en", True)
        assert "English" in asked[0]
        assert offer_language(None, chosen, system="de_DE", shelf=shelf, ask=ask) is None
        assert len(asked) == 1

    def test_refusing_keeps_japanese(self, tmp_path: Path) -> None:
        # 壊れると、断ったのに次の起動から英語になる
        chosen = offer_language(
            None,
            Preferences(),
            system="en_US",
            shelf=_shelf(tmp_path),
            ask=lambda *_args: False,
        )
        assert chosen is not None
        assert (chosen.language, chosen.language_offered) == ("ja", True)

    def test_a_japanese_system_is_not_asked(self, tmp_path: Path) -> None:
        # 壊れると、今の日本語の利用者全員に、起動のたびに言語の窓が出る
        def ask(*_args: object) -> bool:
            raise AssertionError("尋ねてはいけない")

        assert (
            offer_language(None, Preferences(), system="ja_JP", shelf=_shelf(tmp_path), ask=ask)
            is None
        )

    def test_the_offer_speaks_both_languages(self) -> None:
        # 壊れると、日本語の読めない人に日本語だけの窓を出し、何を尋ねているのか分からない
        title, text, yes, no = offer_text("English")
        assert "Display language" in title
        assert "Switch" in text and "画面" in text
        assert "Use English" in yes and "Keep Japanese" in no


class TestOfferDoesNotBlock:
    """勧める窓が出ていても編集画面を閉じられ、起動の段が止まらない（PR #584 の clean-machine）"""

    @pytest.fixture
    def window(self, qt_application: QApplication) -> Iterator[MainWindow]:
        del qt_application
        made = MainWindow(Project.create(), confirm_unsaved=False)
        made._preferences = replace(made._preferences, language_offered=False)
        made.show()
        try:
            yield made
        finally:
            made.close()

    def test_the_offer_does_not_block_closing(self, window: MainWindow) -> None:
        # 壊れると、英語の Windows で初めて起動した人が、勧める窓に答えるまで編集画面を閉じられず、
        # OS の終了や台本の閉じる知らせ（WM_CLOSE）でも終われない
        box = window.offer_language(system="en_US")
        assert box is not None and box.isVisible()
        assert box.windowModality() == Qt.WindowModality.NonModal
        assert QApplication.activeModalWidget() is None
        assert window.isEnabled()
        assert window.close()
        # 答えずに閉じたら覚えない 次の起動でもう 1 度勧める
        assert window._preferences.language_offered is False

    def test_an_answer_is_kept(self, window: MainWindow) -> None:
        # 壊れると、塞がない窓に変えたことで、答えても設定に入らない
        box = window.offer_language(system="en_US")
        assert isinstance(box, QMessageBox)
        switch = next(b for b in box.buttons() if "Use English" in b.text())
        switch.click()
        assert (window._preferences.language, window._preferences.language_offered) == ("en", True)
        assert window.offer_language(system="en_US") is None

    def test_refusing_keeps_a_language_chosen_meanwhile(self, window: MainWindow) -> None:
        # 壊れると、勧める窓を出したまま設定画面で言語を変えてから断ると、変えた言語が
        # 窓を出した時点の値へ戻る
        box = window.offer_language(system="en_US")
        assert isinstance(box, QMessageBox)
        window._apply_preferences(replace(window._preferences, language="en"))
        refuse = box.escapeButton()
        assert refuse is not None
        refuse.click()
        assert (window._preferences.language, window._preferences.language_offered) == ("en", True)

    def test_only_one_offer_at_a_time(self, window: MainWindow) -> None:
        # 壊れると、起動の段が重なったときに勧める窓が 2 枚出る
        assert window.offer_language(system="en_US") is not None
        assert window.offer_language(system="en_US") is None

    def test_the_startup_steps_run_before_the_offer(
        self, window: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、勧める窓に答えるまで exe の隣のスクリプトの移し替えなどの段が始まらない
        steps: list[str] = []
        monkeypatch.setattr(window._updates, "start", lambda: steps.append("updates"))
        monkeypatch.setattr(window, "offer_language", lambda **_: steps.append("offer"))
        window.start_updates()
        assert steps == ["updates", "offer"]
