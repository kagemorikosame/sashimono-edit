"""英語に切り替えた設定パネル エフェクトの項目の名前と、パネルが出す取り消しの名前（#583）

項目の名前は日本語のまま持つ（AviUtl・YMM4 の名前と照らす値で、AI へ渡す説明にも使う）
画面に出す所でだけ訳すので、英語の画面に日本語が出ないことと、持っている値が日本語の
ままであることの両方を見る AviUtl のスクリプトが付けた名前は、本体の名前とたまたま同じ
日本語でも訳さない
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
import shiboken6
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QFontComboBox, QLabel

from sashimono.compat.aviutl.catalog import PREFIX
from sashimono.core.commands import AddEffect, Command
from sashimono.core.i18n import Shelf, scan, tr_filled, using
from sashimono.core.model import Clip, Project, Track, TrackKind
from sashimono.effects import EffectDefinition, TrackSpec, registry
from sashimono.effects.sources import TEXT
from sashimono.ui.inspector.panel import InspectorPanel, _Section
from sashimono.ui.translation import install_qt_translation
from tests.ui.test_language_settings import JAPANESE, _texts

#: 本人が打った文字 訳さずにそのまま出す
TYPED = "Hi"

#: 試験で足す AviUtl のスクリプト 名前も項目の名前も、本体の名前とたまたま同じ日本語にする
SCRIPT_KIND = f"{PREFIX}試験/ぼかし.anm:ぼかし"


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
def panel(qt_application: QApplication) -> Iterator[InspectorPanel]:
    del qt_application
    created = InspectorPanel()
    yield created
    created.close()
    shiboken6.delete(created)


@pytest.fixture
def script() -> Iterator[EffectDefinition]:
    definition = EffectDefinition(
        kind=SCRIPT_KIND,
        label="ぼかし",
        category="AviUtl",
        parameters=(TrackSpec("strength", "範囲", 0, 100, 10),),
    )
    registry.register(definition, replace=True)
    try:
        yield definition
    finally:
        registry.unregister(SCRIPT_KIND)


def _text_clip(*kinds: str) -> tuple[Project, Clip]:
    """``kinds`` のエフェクトを積んだテキストのクリップ 1 本だけの作品"""
    clip = Clip(timeline_start=0, duration=60, source=TEXT.create(text=TYPED))
    project = Project.create()
    timeline = replace(project.timeline, tracks=(Track(TrackKind.VIDEO, "V1", (clip,)),))
    project = project.with_timeline(timeline)
    for kind in kinds:
        project = AddEffect(clip.id, registry.require(kind).create()).apply(project)
    return project, clip


def _picture_kinds() -> list[str]:
    """テキストに積める本体のエフェクトすべて 音のエフェクトはテキストに積めない"""
    return [
        definition.kind
        for definition in registry.all()
        if definition.audio_process is None and not definition.kind.startswith(PREFIX)
    ]


def _shown(panel: InspectorPanel, project: Project, clip: Clip) -> list[str]:
    """設定パネルに出た文字 書体の名前（OS に入った書体の名前で、日本語の物もある）は除く"""
    panel.set_project(project)
    panel.set_clip(clip.id)
    fonts = {
        box.itemText(index)
        for box in panel.findChildren(QFontComboBox)
        for index in range(box.count())
    }
    return [text for text in _texts(panel) if text and text not in fonts]


def _section(panel: InspectorPanel, heading: str) -> _Section:
    return next(s for s in panel._body.findChildren(_Section) if s.heading == heading)


def _row_names(section: _Section) -> list[str]:
    grid = section._grid
    names = []
    for row in range(1, grid.rowCount()):
        item = grid.itemAtPosition(row, 0)
        widget = item.widget() if item is not None else None
        if isinstance(widget, QLabel):
            names.append(widget.text())
    return names


def _requests(panel: InspectorPanel) -> list[tuple[list[Command], str]]:
    sent: list[tuple[list[Command], str]] = []
    panel.commands_requested.connect(lambda commands, label: sent.append((commands, label)))
    return sent


class TestEnglishInspector:
    def test_every_effect_item_is_english(self, english: Shelf, panel: InspectorPanel) -> None:
        # 壊れると、英語を選んだ人が設定パネルを開いたときに項目の名前・選択肢・単位・補足が
        # 日本語で並ぶ（#583 の目標 1）
        del english
        project, clip = _text_clip(*_picture_kinds())
        left = sorted({t for t in _shown(panel, project, clip) if JAPANESE.search(t)})
        assert left == []

    def test_the_unlock_notes_name_the_rows_in_english(
        self, english: Shelf, panel: InspectorPanel
    ) -> None:
        # 壊れると、AviUtl2 の組み方の灰色の欄の案内が「The switch button is under "折り返しの幅"」
        # のように、行に出した英語の名前と違う日本語の名前を指す（PR #591 のレビュー）
        del english
        clip = Clip(timeline_start=0, duration=60, source=TEXT.create(text=TYPED, layout="aviutl"))
        project = Project.create()
        timeline = replace(project.timeline, tracks=(Track(TrackKind.VIDEO, "V1", (clip,)),))
        texts = _shown(panel, project.with_timeline(timeline), clip)
        assert any("The switch button is under" in text for text in texts)
        assert sorted({text for text in texts if JAPANESE.search(text)}) == []

    def test_the_kept_names_stay_japanese(self, english: Shelf, panel: InspectorPanel) -> None:
        # 壊れると、英語の人だけ項目の名前の値が英語になり、AviUtl・YMM4 の名前と照らせず、
        # AI へ渡す説明も日本語の人と食い違う（#583 の目標 3）
        del english
        project, clip = _text_clip("blur")
        _shown(panel, project, clip)
        assert _row_names(_section(panel, "Blur"))[0] == "Range"
        assert registry.require("blur").parameters[0].label == "範囲"

    def test_a_script_name_is_not_translated(
        self, english: Shelf, panel: InspectorPanel, script: EffectDefinition
    ) -> None:
        # 壊れると、「ぼかし」という名前のスクリプトが本体の Blur と同じ名前で並び、作者の
        # 付けた名前でも項目の名前でも見分けられない（#583 の目標 4）
        del english
        clip = Clip(timeline_start=0, duration=60, source=TEXT.create(text=TYPED))
        project = Project.create()
        timeline = replace(project.timeline, tracks=(Track(TrackKind.VIDEO, "V1", (clip,)),))
        project = project.with_timeline(timeline)
        project = AddEffect(clip.id, script.create()).apply(project)
        _shown(panel, project, clip)
        assert _row_names(_section(panel, "ぼかし")) == ["範囲"]

    def test_the_added_effect_is_named_in_the_language_shown(
        self, english: Shelf, panel: InspectorPanel, script: EffectDefinition
    ) -> None:
        # 壊れると、言語を切り替えても〔元に戻す〕の名前が作った時の言語のまま残るか、
        # スクリプトの名前が取り消しの名前の中で英語に化ける
        del english
        project, clip = _text_clip()
        _shown(panel, project, clip)
        sent = _requests(panel)
        for kind in ("blur", script.kind):
            action = QAction()
            action.setData((kind, False))
            panel._add_chosen_effect(action)
        (_, builtin), (_, scripted) = sent
        assert (builtin, scripted) == ("ぼかしを追加", "ぼかしを追加")
        assert (tr_filled(builtin), tr_filled(scripted)) == ("Add Blur", "Add ぼかし")
        with using(None):
            assert tr_filled(builtin) == "ぼかしを追加"


class TestJapaneseInspector:
    def test_the_names_are_the_same_as_before(self, panel: InspectorPanel) -> None:
        # 壊れると、日本語のままの人の設定パネルの項目の名前が変わる
        project, clip = _text_clip("blur")
        _shown(panel, project, clip)
        assert _row_names(_section(panel, "ぼかし"))[0] == "範囲"


class TestTimelineScriptNames:
    def test_the_timeline_adds_a_script_without_translating_its_name(
        self, english: Shelf, script: EffectDefinition
    ) -> None:
        # 壊れると、タイムラインの〔エフェクトを追加〕から「ぼかし」という名前のスクリプトを
        # 足した取り消しの名前が「Add Blur」になり、本体のぼかしと見分けが付かない（#583）
        del english
        from sashimono.ui.main_window import MainWindow

        project, clip = _text_clip()
        made = MainWindow(project, confirm_unsaved=False)
        try:
            del clip
            made._timeline.select_all()
            made._timeline._add_menus.add_effect(script.kind)
            assert made._undo_action.text() == "Undo: Add ぼかし"
            made._timeline._add_menus.add_effect("blur")
            assert made._undo_action.text() == "Undo: Add Blur"
        finally:
            made.close()
