"""英語に切り替えたメニュー・起動画面・復元と見つからない素材の窓・更新の知らせ（#579）

英語の表から引いた文言に日本語が残っていないこと、日本語に戻せば今までと同じ文言に
なること、訳してもショートカットの名前（保存した割り当てと操作の台帳が引く名前）が
日本語のまま変わらないことを確かめる
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
from fractions import Fraction
from pathlib import Path

import pytest
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QDockWidget,
    QLabel,
    QListWidget,
    QMenu,
    QWidget,
)

from sashimono.core.i18n import Shelf, scan, using
from sashimono.core.io import RecoveryEntry
from sashimono.core.model import PackedSpan, Project
from sashimono.engine.decode import probe_media
from sashimono.ui import updates
from sashimono.ui.main_window import MainWindow, about_text
from sashimono.ui.missing_media import MissingMediaDialog
from sashimono.ui.recovery_dialog import RecoveryDialog
from sashimono.ui.splash import STEP_PARTS, StartupSplash
from sashimono.ui.translation import install_qt_translation
from sashimono.update.portable import ScriptMove
from tests.media_fixtures import SampleMedia

JAPANESE = re.compile(r"[぀-ヿ一-鿿]")


def _left(texts: Iterator[str]) -> list[str]:
    """日本語が残った文言 並べて出すと、どこが抜けたかが失敗の知らせで分かる"""
    return sorted({text for text in texts if JAPANESE.search(text)})


def _texts(widget: QWidget) -> Iterator[str]:
    yield widget.windowTitle()
    for child in widget.findChildren(QWidget):
        yield child.toolTip()
        if isinstance(child, (QLabel, QAbstractButton)):
            yield child.text()
        elif isinstance(child, QListWidget):
            yield from (child.item(row).text() for row in range(child.count()))


def _menu_texts(menu: QMenu) -> Iterator[str]:
    yield menu.title()
    for action in menu.actions():
        yield action.text()
        sub = action.menu()
        if isinstance(sub, QMenu):
            yield from _menu_texts(sub)


@pytest.fixture
def english(qt_application: QApplication, tmp_path: Path) -> Iterator[Shelf]:
    # 起動のときと同じく Qt の標準の文言もそろえ、終われば日本語へ戻す
    shelf = scan(placed=tmp_path / "no-packs")
    install_qt_translation(qt_application, "en")
    try:
        with using(shelf.catalog("en")):
            yield shelf
    finally:
        install_qt_translation(qt_application, "ja")


@pytest.fixture
def window(qt_application: QApplication) -> Iterator[MainWindow]:
    del qt_application
    made = MainWindow(Project.create(), confirm_unsaved=False)
    try:
        yield made
    finally:
        made.close()


def _menus(window: MainWindow) -> list[QMenu]:
    bar = window.menuBar()
    return [menu for action in bar.actions() if isinstance(menu := action.menu(), QMenu)]


class TestEnglishMainWindow:
    def test_menus_docks_and_the_first_message_are_english(
        self, english: Shelf, qt_application: QApplication
    ) -> None:
        # 壊れると、英語を選んだ人のメニューやパネルの題に日本語が混ざる（#579 の目標 2）
        del english
        made = MainWindow(Project.create(), confirm_unsaved=False)
        try:
            texts = [text for menu in _menus(made) for text in _menu_texts(menu)]
            texts += [dock.windowTitle() for dock in made.findChildren(QDockWidget)]
            texts.append(made.statusBar().currentMessage())
            left = _left(iter(texts))
            titles = [menu.title() for menu in _menus(made)]
        finally:
            made.close()
        del qt_application
        assert left == [], "\n".join(left)
        assert titles[:3] == ["File", "Edit", "Object"]

    def test_shortcut_names_stay_japanese(
        self, english: Shelf, qt_application: QApplication
    ) -> None:
        # 壊れると、言語を切り替えただけで保存したショートカットが外れ、操作の台帳
        # （ai/ledger.py の「メニュー/ファイル/新規」）とも照らせなくなる
        del english, qt_application
        made = MainWindow(Project.create(), confirm_unsaved=False)
        try:
            action, _default = made._actions["ファイル/新規"]
            assert action.text() == "New"
            assert "編集/元に戻す" in made._actions
            made._apply_shortcuts({"ファイル/新規": "Ctrl+Alt+F9"})
            assert action.shortcut().toString() == "Ctrl+Alt+F9"
        finally:
            made.close()

    def test_about_text_is_english(self, english: Shelf) -> None:
        # 壊れると、英語の人が不具合の報告へ写すバージョン情報に日本語の見出しが混ざる
        del english
        assert _left(iter(about_text().splitlines())) == []


class TestJapaneseIsUnchanged:
    def test_menus_are_the_same_as_before(self, window: MainWindow) -> None:
        # 壊れると、日本語のままの人のメニューの名前が変わり、手順書や台帳と合わなくなる
        titles = [menu.title() for menu in _menus(window)]
        assert titles == [
            "ファイル",
            "編集",
            "オブジェクト",
            "シーン",
            "字幕",
            "互換",
            "AI",
            "表示",
            "再生",
            "ヘルプ",
        ]
        action, _default = window._actions["ファイル/新規"]
        assert action.text() == "新規"
        assert window.statusBar().currentMessage() == "素材を読み込んでください"


class TestEnglishDialogs:
    def test_the_recovery_dialog(self, english: Shelf, qt_application: QApplication) -> None:
        # 壊れると、落ちた後に初めて出る窓が英語の人に読めない
        del english, qt_application
        entry = RecoveryEntry(
            session="s",
            path=Path("x.sme"),
            source=None,
            name="Untitled",
            saved_at=datetime(2026, 12, 4, 9, 30),
        )
        dialog = RecoveryDialog([entry])
        try:
            assert _left(_texts(dialog)) == []
            # 日時は表に載せた書式の指定で埋まる 壊れると日時が書式の文字のまま出る
            assert dialog._list.item(0).text().startswith("Untitled  autosaved 12/04 09:30")
            # 英語は長くなる ボタンが切れずに並ぶ幅に収まっていること
            assert dialog.minimumSizeHint().width() <= dialog.width()
        finally:
            dialog.deleteLater()

    def test_the_missing_media_dialog(
        self, english: Shelf, qt_application: QApplication, tmp_path: Path, sample_av: SampleMedia
    ) -> None:
        # 壊れると、作品を別の PC へ移した人が、何が見つからないのかを英語で読めない
        del english, qt_application
        lost = replace(probe_media(Path(sample_av.path)), path=tmp_path / "gone.mp4")
        project = Project.create(media=(lost,))
        dialog = MissingMediaDialog(lambda: project, lambda _id, _path: "")
        try:
            assert _left(_texts(dialog)) == []
        finally:
            dialog.deleteLater()

    def test_the_packed_range_is_english(
        self, english: Shelf, qt_application: QApplication, sample_av: SampleMedia
    ) -> None:
        # 壊れると、パッケージから開いた作品の範囲が「0.0〜2.0 秒」と日本語の単位で残る
        del english, qt_application
        packed = replace(
            probe_media(Path(sample_av.path)),
            packed=(PackedSpan(Fraction(0), Fraction(2)), PackedSpan(Fraction(3), Fraction(4))),
        )
        dialog = MissingMediaDialog(lambda: Project.create(media=(packed,)), lambda _id, _path: "")
        try:
            assert "Contains only a range (0.0–2.0 s, 3.0–4.0 s)" in dialog._list.item(0).text()
            assert _left(_texts(dialog)) == []
        finally:
            dialog.deleteLater()

    def test_the_splash_message(self, english: Shelf, qt_application: QApplication) -> None:
        # 壊れると、英語を選んでも起動画面の進み具合だけ日本語で出る
        del english, qt_application
        splash = StartupSplash(motion=True, steps=3)
        try:
            assert splash.message() == "Starting up"
            splash.step(STEP_PARTS)
            assert splash.message() == "Loading editor components (1/3)"
        finally:
            splash.deleteLater()


class TestEnglishUpdateTexts:
    def test_the_script_move_texts(self, english: Shelf) -> None:
        # 壊れると、更新の後に出る「スクリプトを移した」知らせが英語の人に読めない
        del english
        result = ScriptMove(
            moved=(Path("a.anm"),),
            kept=(Path("b.anm"),),
            held=(Path("c/d.lua"),),
            left=(Path("e.anm"),),
            failed=((Path("f.anm"), "denied"),),
        )
        texts = [
            updates.move_summary(result, Path("target")),
            updates.portable_scripts_text(2),
            updates.synced_scripts_text(2),
        ]
        assert _left(iter(texts)) == []
