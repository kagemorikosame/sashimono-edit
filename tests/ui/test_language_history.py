"""英語に切り替えた〔元に戻す〕〔やり直す〕の名前と、ショートカットの窓（#579）

取り消しの名前は AI へ送る操作の履歴と同じ値なので、どの言語でも日本語のまま持つ
画面に出す所でだけ訳すので、英語の画面に日本語が出ないことと、持っている値が日本語の
ままであることの両方を見る ショートカットの窓も同じく、表示は訳すが割り当ての鍵
（保存した割り当てと ai/ledger.py が引く名前）は日本語のまま
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QTableWidget

from sashimono.core.commands import (
    AddMarkers,
    AddTrack,
    Command,
    InsertGap,
    RemoveClips,
    SetTrackState,
    SplitClips,
)
from sashimono.core.i18n import Shelf, fill_later, scan, tr_filled, tr_later, using
from sashimono.core.model import Clip, Marker, Project, Track, TrackId, TrackKind
from sashimono.effects.sources import TEXT
from sashimono.ui.main_window import MainWindow
from sashimono.ui.shortcut_dialog import ShortcutDialog, ShortcutRow, shown_name
from sashimono.ui.subtitle.panel import SubtitlePanel
from sashimono.ui.translation import install_qt_translation
from tests.ui.test_language_settings import JAPANESE, _texts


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


def _project() -> tuple[Project, Clip]:
    """テキストのクリップ 1 本だけの作品 素材を読まずに切る・消す・割るを試せる"""
    clip = Clip(timeline_start=0, duration=60, source=TEXT.create(text="Hi"))
    project = Project.create()
    timeline = replace(project.timeline, tracks=(Track(TrackKind.VIDEO, "V1", (clip,)),))
    return project.with_timeline(timeline), clip


@pytest.fixture
def window(qt_application: QApplication) -> Iterator[tuple[MainWindow, Clip]]:
    del qt_application
    project, clip = _project()
    made = MainWindow(project, confirm_unsaved=False)
    try:
        yield made, clip
    finally:
        made.close()


def _undo_text(window: MainWindow) -> str:
    return window._undo_action.text()


def _redo_text(window: MainWindow) -> str:
    return window._redo_action.text()


class TestEnglishHistory:
    def test_the_main_edits_are_named_in_english(
        self, english: Shelf, window: tuple[MainWindow, Clip]
    ) -> None:
        # 壊れると、英語の画面の編集メニューに「元に戻す: クリップを分割」のような日本語が出る
        del english
        made, clip = window
        steps: list[tuple[Command, str, str]] = [
            (SplitClips((clip.id,), 30), tr_later("再生ヘッドで分割"), "Undo: Split at Playhead"),
            (AddMarkers((Marker(10),)), tr_later("マーカーを置く"), "Undo: Add marker"),
        ]
        for command, label, shown in steps:
            assert made.execute_all([command], label)
            assert _undo_text(made) == shown
        remove = RemoveClips((clip.id,))
        assert made.execute_all([remove], remove.label)
        assert _undo_text(made) == "Undo: Delete 1 clip(s)"
        added = AddTrack(Track(TrackKind.AUDIO, "Voice"))
        assert made.execute_all([added], added.label)
        # トラックの名前は本人が付けた物なので訳さずに埋め直す
        assert _undo_text(made) == "Undo: Add track: Voice"
        made.add_text()
        assert _undo_text(made) == "Undo: Add Text"
        made.undo()
        assert _redo_text(made) == "Redo: Add Text"
        for text in (_undo_text(made), _redo_text(made)):
            assert not JAPANESE.search(text), text

    def test_the_kept_names_stay_japanese(
        self, english: Shelf, window: tuple[MainWindow, Clip]
    ) -> None:
        # 壊れると、英語を選んだ人の履歴だけ英語の名前で積まれ、AI へ送る履歴（get_history）と
        # 操作の台帳が日本語の人と食い違う
        del english
        made, clip = window
        remove = RemoveClips((clip.id,), ripple=True)
        assert made.execute_all([remove], remove.label)
        assert made._document.undo_label == "1 本を削除（詰める）"
        assert _undo_text(made) == "Undo: Ripple delete 1 clip(s)"

    def test_an_effect_name_inside_a_name_is_translated(
        self, english: Shelf, window: tuple[MainWindow, Clip]
    ) -> None:
        # 壊れると、「Add ぼかし」のように、名前に埋めたエフェクトの名前だけ日本語で残る
        del english
        made, _clip = window
        view = made._timeline
        view.select_all()
        view._add_menus.add_effect("blur")
        assert _undo_text(made) == "Undo: Add Blur"

    def test_several_track_states_at_once_are_english(self, english: Shelf) -> None:
        # 壊れると、AI がミュートとソロを一度に変えた取り消しの名前が「ミュート、ソロ」のまま出る
        del english
        command = SetTrackState(TrackId("t"), muted=True, solo=True, locked=False)
        assert command.label == "ミュート、ソロ、ロックを解除"
        assert tr_filled(command.label) == "Mute, Solo, Unlock"

    def test_the_transcription_stream_is_english(self, english: Shelf) -> None:
        # 壊れると、音声が何本もある素材の起こしの取り消しの名前に「音声 2」が日本語で残る
        # 素材の名前は利用者が付けた物なので訳さない
        del english

        class _Source:
            def _job_source(self, job: object) -> tuple[str, int | None]:
                del job
                return "ミュート", 2

        label = SubtitlePanel._job_label(_Source(), object(), words=False)  # type: ignore[arg-type]
        assert label == "字幕を起こす: ミュート 音声 2"
        assert tr_filled(label) == "Transcribe: ミュート Audio 2"

    def test_unmarked_names_do_not_change_during_the_session(
        self, english: Shelf, window: tuple[MainWindow, Clip]
    ) -> None:
        # 壊れると、値の線を 1 度動かした（「{label}を変更」の形を使った）後だけ、プレビューの
        # ドラッグの名前が「Undo: Change プレビューで位置」に崩れる（PR #584 のレビュー）
        del english
        made, _clip = window
        fill_later("{label}を変更", label=tr_later("不透明度"))
        marker = AddMarkers((Marker(5),))
        assert made.execute_all([marker], tr_later("プレビューで位置を変更"))
        assert _undo_text(made) == "Undo: Move in preview"
        other = AddMarkers((Marker(7),))
        assert made.execute_all([other], "まだ印の無い所を変更")
        assert _undo_text(made) == "Undo: まだ印の無い所を変更"

    def test_a_refusal_through_execute_is_english(self, english: Shelf) -> None:
        # 壊れると、execute の道（素材の追加・シーン・挿入）で断られた理由が日本語のまま出る
        # execute_all の道だけ訳していた（PR #584 のレビュー）
        del english
        project, _clip = _project()
        track = replace(project.timeline.tracks[0], locked=True)
        project = project.with_timeline(replace(project.timeline, tracks=(track,)))
        made = MainWindow(project, confirm_unsaved=False)
        try:
            assert not made.execute(InsertGap(0, 10, None))
            message = made.statusBar().currentMessage()
            assert message == "Track 'V1' is locked, so the clips after it cannot be shifted"
        finally:
            made.close()


class TestJapaneseHistory:
    def test_the_names_are_the_same_as_before(self, window: tuple[MainWindow, Clip]) -> None:
        # 壊れると、日本語のままの人の〔元に戻す〕の名前が変わる
        made, clip = window
        remove = RemoveClips((clip.id,))
        assert made.execute_all([remove], remove.label)
        assert _undo_text(made) == "元に戻す: 1 本を削除"


class TestShortcutDialog:
    def test_the_dialog_is_english_but_keeps_the_japanese_keys(
        self, english: Shelf, window: tuple[MainWindow, Clip]
    ) -> None:
        # 壊れると、英語の画面のショートカットの窓に「ファイル › 新規」のような日本語が並ぶ
        # あるいは訳した名前で割り当てを返して、保存した割り当てと操作の台帳から外れる
        del english
        made, _clip = window
        rows = [
            ShortcutRow(name, action.shortcut().toString(), default)
            for name, (action, default) in made._actions.items()
        ]
        dialog = ShortcutDialog(rows)
        try:
            table = dialog.findChild(QTableWidget)
            assert table is not None
            texts = list(_texts(dialog))
            items = [table.horizontalHeaderItem(column) for column in range(2)]
            items += [table.item(row, 0) for row in range(table.rowCount())]
            for item in items:
                assert item is not None
                texts += [item.text(), item.toolTip()]
            left = sorted({text for text in texts if JAPANESE.search(text)})
            assert left == []
            assert "File › New" in texts
            assert set(dialog.bindings()) == set(made._actions)
            assert "ファイル/新規" in dialog.bindings()
        finally:
            dialog.deleteLater()

    def test_japanese_names_are_shown_as_before(self) -> None:
        # 壊れると、日本語の画面のショートカットの窓の並びの名前が変わる
        assert shown_name("ファイル/新規") == "ファイル › 新規"
        assert shown_name("再生/再生 / 停止") == "再生 › 再生 / 停止"
