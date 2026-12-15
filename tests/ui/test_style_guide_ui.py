"""人が編集の方針（#343）を書く所 プロジェクト設定の窓と 表示 → 設定… の新しい作品の方針

方針は作品に付き、プロジェクト設定で変えると取り消し 1 回で戻る 新しい作品の方針は本人の
設定に付き、新しく作る作品と起動した直後の空の作品に入る AI へ同意なしで送るアプリの設定には
方針の文を載せない
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QColorDialog,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QMessageBox,
)

from sashimono.core.commands import Author
from sashimono.core.io.serialize import save_project
from sashimono.core.model import (
    STYLE_ITEMS_LIMIT,
    Clip,
    Effect,
    GeneratedSource,
    Project,
    Stroke,
    StyleGuide,
    Track,
    TrackKind,
)
from sashimono.core.model.style import STYLE_EFFECTS_LIMIT
from sashimono.ui.main_window import MainWindow
from sashimono.ui.preferences_dialog import PreferencesDialog
from sashimono.ui.project_settings_dialog import ProjectSettingsDialog
from sashimono.ui.style_guide_dialog import StyleGuideDialog, StyleGuideRow, guide_summary
from sashimono.ui.workspace import Preferences, PreferenceStore

GUIDE = StyleGuide(
    fonts=("源ノ角ゴシック",),
    colors=("#ffffff",),
    tempo="間は 0.3 秒まで",
    effects=("blur",),
    notes="方針の秘密の決まり",
)

#: 試験で並べる効果 本物の一覧は 100 を超え、印を付ける行を探すだけで遅い
EFFECTS = [("blur", "ぼかし"), ("glow", "発光")]


@pytest.fixture(autouse=True)
def no_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """試験の間に窓（方針・設定・確かめ・色・ファイル）が開いたら、その場で落とす

    開いたままだと、無人の CI では誰も閉じずに試験が止まる 開いてよい窓は、試験ごとに
    その窓の ``exec`` を答える関数へ差し替える
    """

    def refuse(*_arguments: object, **_options: object) -> int:
        raise AssertionError("試験の間に窓が開いた")

    monkeypatch.setattr(QDialog, "exec", refuse)
    for name in ("information", "warning", "critical", "question"):
        monkeypatch.setattr(QMessageBox, name, refuse)
    monkeypatch.setattr(QColorDialog, "getColor", refuse)
    for name in ("getOpenFileName", "getSaveFileName", "getExistingDirectory"):
        monkeypatch.setattr(QFileDialog, name, refuse)


@pytest.fixture
def window(qt_application: QApplication) -> Iterator[MainWindow]:
    del qt_application
    created = MainWindow(Project.create(), confirm_unsaved=False)
    yield created
    created.close()


def _answer_guide(
    monkeypatch: pytest.MonkeyPatch, fill: Callable[[StyleGuideDialog], None]
) -> list[StyleGuideDialog]:
    """方針の窓を開いた所で ``fill`` を書いて OK を押したことにする"""
    opened: list[StyleGuideDialog] = []

    def fake_exec(self: StyleGuideDialog) -> int:
        opened.append(self)
        fill(self)
        return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(StyleGuideDialog, "exec", fake_exec)
    return opened


def _write_guide(dialog: StyleGuideDialog) -> None:
    dialog.set_fields(fonts="源ノ角ゴシック", colors="#FFFFFF", tempo="間は 0.3 秒まで")
    dialog.set_fields(notes="方針の秘密の決まり")
    for index in range(dialog.effects_list.count()):
        item = dialog.effects_list.item(index)
        if item is not None and item.data(Qt.ItemDataRole.UserRole) == "blur":
            item.setCheckState(Qt.CheckState.Checked)


def _ok(dialog: StyleGuideDialog) -> bool:
    buttons = dialog.findChild(QDialogButtonBox)
    assert buttons is not None
    button = buttons.button(QDialogButtonBox.StandardButton.Ok)
    assert button is not None
    return button.isEnabled()


class TestDialog:
    def test_the_fields_become_a_guide(self, qt_application: QApplication) -> None:
        """壊れると、窓に書いた方針と違う物が作品に入る（大文字の色や空の行が残る）"""
        del qt_application
        dialog = StyleGuideDialog(StyleGuide(), effects=EFFECTS)
        _write_guide(dialog)
        assert dialog.guide() == GUIDE
        dialog.deleteLater()

    def test_a_bad_colour_stops_ok(self, qt_application: QApplication) -> None:
        """通すと、閉じてからコマンドに断られ、書いた方針が窓ごと消える"""
        del qt_application
        dialog = StyleGuideDialog(StyleGuide(), effects=EFFECTS)
        dialog.set_fields(colors="白")
        assert not _ok(dialog)
        dialog.set_fields(colors="#ffffff")
        assert _ok(dialog)
        dialog.deleteLater()

    def test_an_effect_that_is_not_here_is_kept(self, qt_application: QApplication) -> None:
        """一覧に無い効果（読み込んでいないスクリプト）を落とすと、OK を押しただけで方針が変わる"""
        del qt_application
        dialog = StyleGuideDialog(StyleGuide(effects=("aviutl:よそのスクリプト",)), effects=EFFECTS)
        assert dialog.guide().effects == ("aviutl:よそのスクリプト",)
        dialog.deleteLater()

    def test_every_effect_can_be_chosen(self, qt_application: QApplication) -> None:
        """効果の種類が上限より多いと、全部に印を付けた方針を窓が作り、閉じた後に断られて消える

        一覧は本物（今の環境のエフェクトすべて）
        """
        del qt_application
        dialog = StyleGuideDialog(StyleGuide())
        try:
            for index in range(dialog.effects_list.count()):
                item = dialog.effects_list.item(index)
                assert item is not None
                item.setCheckState(Qt.CheckState.Checked)
            assert dialog.guide().effects
            assert not dialog.guide().problems()
            assert _ok(dialog)
        finally:
            dialog.deleteLater()

    def test_too_many_effects_stop_ok(self, qt_application: QApplication) -> None:
        """印を付けたときに確かめないと、上限を越えた方針のまま OK を押せて、閉じた後に断られる"""
        del qt_application
        many = [(f"効果{n}", f"効果{n}") for n in range(STYLE_EFFECTS_LIMIT + 1)]
        dialog = StyleGuideDialog(StyleGuide(), effects=many)
        try:
            for index in range(dialog.effects_list.count()):
                item = dialog.effects_list.item(index)
                assert item is not None
                item.setCheckState(Qt.CheckState.Checked)
            assert not _ok(dialog)
            item = dialog.effects_list.item(0)
            assert item is not None
            item.setCheckState(Qt.CheckState.Unchecked)
            assert _ok(dialog)
        finally:
            dialog.deleteLater()

    def test_cancel_keeps_the_guide(
        self, qt_application: QApplication, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """取り消したのに書きかけの方針が残ると、やめたつもりの決まりで AI が編集する"""
        del qt_application

        def cancel(self: StyleGuideDialog) -> int:
            self.set_fields(notes="書きかけ")
            return int(QDialog.DialogCode.Rejected)

        monkeypatch.setattr(StyleGuideDialog, "exec", cancel)
        row = StyleGuideRow(GUIDE, title="編集の方針")
        assert not row.edit()
        assert row.guide == GUIDE
        row.deleteLater()

    @pytest.mark.skipif(
        sys.platform == "darwin",
        reason="macOS の部品は余白と書体の高さが Windows より大きい"
        " 見ているのは Windows のノート PC の画面の高さ",
    )
    def test_the_dialog_fits_a_small_screen(self, qt_application: QApplication) -> None:
        """高すぎると、1280x720 のノート PC（中身 640）で OK のボタンが画面の外に出る

        効果の一覧は本物（100 を超える） 一覧は欄の中で巻物にするので高さは変わらない
        """
        del qt_application
        dialog = StyleGuideDialog(GUIDE)
        try:
            assert dialog.sizeHint().height() <= 640
            assert dialog.minimumSizeHint().width() <= 1280
        finally:
            dialog.deleteLater()

    def test_the_summary_says_what_is_decided(self) -> None:
        """要約が中身を言わないと、窓を開くまで方針があるかどうか分からない"""
        assert "決めていない" in guide_summary(StyleGuide())
        summary = guide_summary(GUIDE)
        assert "書体 1" in summary and "テンポ" in summary
        # 要約は窓の 1 行 本人の文そのものは出さない（長い文で窓が広がる）
        assert GUIDE.notes not in summary


def _saved_work(folder: Path) -> Path:
    """書体 1 つ・色 2 つ・発光 1 つのテキストを 2 秒置いた作品を保存する"""
    source = GeneratedSource(
        "text",
        params={"text": "本文", "font": "過去の書体", "color": (1.0, 1.0, 0.0, 1.0)},
        strokes=(Stroke(params={"color": (0.0, 0.0, 0.0, 1.0)}),),
    )
    telop = Clip(timeline_start=0, duration=60, source=source, effects=(Effect("glow"),))
    project = Project.create()
    track = Track(kind=TrackKind.VIDEO, name="文字", clips=(telop,))
    project = project.with_timeline(replace(project.timeline, tracks=(track,)))
    path = folder / "過去の作品.sme"
    save_project(project, path)
    return path


class TestDraft:
    def test_a_work_fills_the_fields(self, qt_application: QApplication, tmp_path: Path) -> None:
        """壊れると、作品から下書きを作っても欄が空のままか、書いた「そのほか」が消える"""
        del qt_application
        dialog = StyleGuideDialog(StyleGuide(notes="本人の決まり"), effects=EFFECTS)
        assert dialog.load_draft(_saved_work(tmp_path))
        guide = dialog.guide()
        assert guide.fonts == ("過去の書体",)
        assert guide.colors == ("#ffff00", "#000000")
        assert guide.effects == ("glow",)
        assert "1 分あたり" in guide.tempo
        assert guide.notes == "本人の決まり"
        assert "OK で確定" in dialog.draft_note
        assert _ok(dialog)
        dialog.deleteLater()

    def test_a_broken_work_keeps_the_fields(
        self, qt_application: QApplication, tmp_path: Path
    ) -> None:
        """落ちると窓ごと閉じて、書きかけの方針が消える"""
        del qt_application
        broken = tmp_path / "壊れた.sme"
        broken.write_text("{", encoding="utf-8")
        dialog = StyleGuideDialog(GUIDE, effects=EFFECTS)
        assert not dialog.load_draft(broken)
        assert dialog.guide() == GUIDE
        assert "作れませんでした" in dialog.draft_note
        # 窓の写しを人へ見せたときに作品の名前が出ないよう、場所は書かない
        assert "壊れた" not in dialog.draft_note
        assert str(tmp_path) not in dialog.draft_note
        dialog.deleteLater()

    def test_the_button_asks_for_a_work(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ボタンが作品の選び方（.sme だけ）を出さないと、書き出した動画を選べてしまう"""
        del qt_application
        path = _saved_work(tmp_path)
        asked: list[str] = []

        def choose(*arguments: object) -> tuple[str, str]:
            asked.append(str(arguments[-1]))
            return str(path), ""

        monkeypatch.setattr(QFileDialog, "getOpenFileName", choose)
        dialog = StyleGuideDialog(StyleGuide(), effects=EFFECTS)
        buttons = dialog.findChild(QDialogButtonBox)
        assert buttons is not None
        (draft,) = [b for b in buttons.buttons() if b.text() == "作品から下書き…"]
        draft.click()
        assert asked == ["Sashimono Edit の作品 (*.sme)"]
        assert dialog.guide().fonts == ("過去の書体",)
        dialog.deleteLater()

    def test_a_confirmed_draft_is_one_undo_step(
        self, window: MainWindow, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """確定は SetStyleGuide の 1 段 戻せないと、下書きを試しただけの方針が残る"""
        path = _saved_work(tmp_path)

        def draft(dialog: StyleGuideDialog) -> None:
            assert dialog.load_draft(path)

        _answer_guide(monkeypatch, draft)

        def accept(self: ProjectSettingsDialog) -> int:
            assert self.guide_row.edit()
            return int(QDialog.DialogCode.Accepted)

        monkeypatch.setattr(ProjectSettingsDialog, "exec", accept)
        window.edit_settings()
        document = window.document
        assert document.project.style_guide.fonts == ("過去の書体",)
        window.undo()
        assert document.project.style_guide.empty


class TestProjectSettings:
    def _accept_with_guide(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _answer_guide(monkeypatch, _write_guide)

        def accept(self: ProjectSettingsDialog) -> int:
            assert self.guide_row.edit()
            return int(QDialog.DialogCode.Accepted)

        monkeypatch.setattr(ProjectSettingsDialog, "exec", accept)

    def test_the_guide_is_set_and_undone_in_one_step(
        self, window: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、方針を書いた後に Ctrl+Z 1 回で戻らないか、人の変更が AI の段に数えられる"""
        self._accept_with_guide(monkeypatch)
        window.edit_settings()
        document = window.document
        assert document.project.style_guide == GUIDE
        assert document.undo_by is Author.PERSON
        window.undo()
        assert document.project.style_guide.empty

    def test_ok_without_changes_leaves_no_step(
        self, window: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """何も変えない OK で段を積むと、人の段が増えて AI の取り消しが止まる"""
        monkeypatch.setattr(
            ProjectSettingsDialog, "exec", lambda _self: int(QDialog.DialogCode.Accepted)
        )
        window.edit_settings()
        assert not window.document.can_undo

    def test_the_dialog_shows_the_project_guide(self, qt_application: QApplication) -> None:
        """今の方針を見せずに開くと、OK を押しただけで方針が空に戻る"""
        del qt_application
        dialog = ProjectSettingsDialog(Project.create().settings, guide=GUIDE)
        assert dialog.style_guide() == GUIDE
        dialog.deleteLater()


class TestNewProjects:
    def test_a_blank_project_takes_the_default(self, qt_application: QApplication) -> None:
        """入れないと、起動した直後の空の作品に置いて保存した人の作品が方針を持たない"""
        del qt_application
        PreferenceStore().save(Preferences(new_project_style_guide=GUIDE))
        created = MainWindow(confirm_unsaved=False)
        try:
            assert created.document.project.style_guide == GUIDE
            # 方針を入れただけで「保存していない変更」にしない
            assert not created.is_modified
        finally:
            created.close()

    def test_a_new_project_takes_the_default(
        self, window: MainWindow, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """新規作成の窓が本人の方針を初めの値にしないと、作るたびに方針を書き直す"""
        window._remember_preferences(Preferences(new_project_style_guide=GUIDE))
        seen: list[StyleGuide] = []

        def accept(self: ProjectSettingsDialog) -> int:
            seen.append(self.style_guide())
            return int(QDialog.DialogCode.Accepted)

        monkeypatch.setattr(ProjectSettingsDialog, "exec", accept)
        window.new_project()
        assert seen == [GUIDE]
        assert window.document.project.style_guide == GUIDE

    def test_the_default_survives_a_restart(self, tmp_path: Path) -> None:
        """書いて読み戻すと消えると、次に起動したときに新しい作品の方針が空に戻る"""
        store = PreferenceStore(tmp_path / "preferences.json")
        store.save(Preferences(new_project_style_guide=GUIDE))
        assert PreferenceStore(tmp_path / "preferences.json").load().new_project_style_guide == (
            GUIDE
        )

    @pytest.mark.parametrize("broken", ["方針", {"fonts": 3}, {"colors": ["白"]}])
    def test_a_broken_default_falls_back(self, tmp_path: Path, broken: object) -> None:
        """壊れた値で起動を止めるか、持てない方針のまま新規作成の窓の OK を押せなくなる"""
        path = tmp_path / "preferences.json"
        path.write_text(json.dumps({"new_project_style_guide": broken}), encoding="utf-8")
        assert PreferenceStore(path).load().new_project_style_guide.empty

    def test_an_oversized_default_keeps_what_fits(self, tmp_path: Path) -> None:
        """上限を越えた方針を丸ごと捨てると、手で足しすぎた 1 つのために書いた方針が全部消える

        越えた分だけを落とし、残りの欄（文・色）はそのまま読む
        """
        fonts = [f"書体{n}" for n in range(STYLE_ITEMS_LIMIT + 5)]
        path = tmp_path / "preferences.json"
        saved = {"fonts": fonts, "colors": ["#ffffff", "白"], "notes": "残す決まり"}
        path.write_text(json.dumps({"new_project_style_guide": saved}), encoding="utf-8")
        loaded = PreferenceStore(path).load().new_project_style_guide
        assert loaded.fonts == tuple(fonts[:STYLE_ITEMS_LIMIT])
        assert loaded.colors == ("#ffffff",)
        assert loaded.notes == "残す決まり"
        assert not loaded.problems()

    def test_the_preferences_dialog_returns_the_edited_default(
        self, qt_application: QApplication, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """表示 → 設定… で書いた方針が設定に戻らないと、書いても新しい作品に入らない"""
        del qt_application
        _answer_guide(monkeypatch, _write_guide)
        dialog = PreferencesDialog(Preferences())
        try:
            rows = dialog.findChildren(StyleGuideRow)
            assert len(rows) == 1
            assert rows[0].edit()
            assert dialog.preferences().new_project_style_guide == GUIDE
        finally:
            dialog.deleteLater()


def test_app_settings_do_not_carry_the_default_text(window: MainWindow) -> None:
    """アプリの設定は同意なしで AI へ送る 方針の文を載せると、文を送らない人の文が外へ出る"""
    window._remember_preferences(Preferences(new_project_style_guide=GUIDE))
    text = json.dumps(window.app_settings(), ensure_ascii=False, default=str)
    assert GUIDE.notes not in text
    assert GUIDE.tempo not in text
    preferences = window.app_settings()["preferences"]
    assert isinstance(preferences, dict)
    assert preferences["new_project_style_guide"] is True
