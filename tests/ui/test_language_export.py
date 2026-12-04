"""英語に切り替えた書き出しまわりの窓と知らせ（#579）

書き出し・持ち出し用パッケージ・プロジェクト設定・診断情報の窓と、進み具合や HDR の知らせに
日本語が残っていないかを、窓の部品の文字を全部集めて見る 日本語に戻したときの見た目は、
それぞれの窓の既存の試験が見ている
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QWidget

from sashimono.core.commands import AddClip, AddCredits, AddScene, AddTrack, SetWorkArea
from sashimono.core.i18n import Shelf, scan, using
from sashimono.core.model import (
    Blending,
    Clip,
    MediaId,
    Project,
    ProjectSettings,
    Scene,
    Timeline,
    Track,
    TrackKind,
)
from sashimono.core.timebase import FrameRate
from sashimono.engine.cache.progress import JobBoard
from sashimono.engine.package.archive import PackResult
from sashimono.engine.package.remux import Reencoded
from sashimono.ui import hdr_notice
from sashimono.ui.diagnostic_dialog import DiagnosticDialog
from sashimono.ui.export_dialog import ExportDialog
from sashimono.ui.package_dialog import PackageExportDialog, packed_summary
from sashimono.ui.package_job import PackageJob
from sashimono.ui.progress_display import (
    describe_background,
    describe_import,
    finished_message,
    row_notes,
)
from sashimono.ui.project_presets import ProjectPreset, ProjectPresetStore
from sashimono.ui.project_settings_dialog import ProjectSettingsDialog
from sashimono.ui.translation import install_qt_translation
from sashimono.ui.workspace import Preferences
from tests.ui.export_codecs import pin_codecs, settled
from tests.ui.test_language_settings import JAPANESE, _texts

#: 英語の窓の幅の上限 1280 の画面に横へはみ出さずに出せる幅 越えると、英語は日本語より
#: 長いので、折り返さない欄や釦が画面の外へ切れる
WIDTH_LIMIT = 1100

#: 上限を決めた時の字の平均の幅（Windows の Yu Gothic UI 9pt） 画面の部品が違う所
#: （QT_QPA_PLATFORM=offscreen は字が倍ほど広い既定の書体になる）では、字の幅の比で上限を
#: 広げる 広げないと、同じ窓が試験を走らせる環境しだいで落ちる
REFERENCE_CHAR_WIDTH = 6


def _fits(dialog: QWidget) -> bool:
    scale = max(1.0, dialog.fontMetrics().averageCharWidth() / REFERENCE_CHAR_WIDTH)
    return dialog.sizeHint().width() <= WIDTH_LIMIT * scale


@pytest.fixture
def english(qt_application: QApplication, tmp_path: Path) -> Iterator[Shelf]:
    # 起動のときと同じく、Qt の標準の文言（OK と Cancel）も英語にそろえ、終われば日本語へ戻す
    shelf = scan(placed=tmp_path / "no-packs")
    install_qt_translation(qt_application, "en")
    try:
        with using(shelf.catalog("en")):
            yield shelf
    finally:
        install_qt_translation(qt_application, "ja")


def _left(dialog: QWidget) -> list[str]:
    """窓に残った日本語の文言"""
    return sorted({text for text in _texts(dialog) if JAPANESE.search(text)})


def _project() -> Project:
    """書き出す物があり、範囲とシーンがあり、声の表記を持つ作品 窓の欄がすべて埋まる形"""
    track = Track(TrackKind.VIDEO, "V1")
    project = AddTrack(track).apply(Project.create())
    project = AddClip(track.id, Clip(timeline_start=0, duration=30)).apply(project)
    project = SetWorkArea((5, 20)).apply(project)
    scene_track = Track(TrackKind.VIDEO, "V1", (Clip(timeline_start=0, duration=12),))
    project = AddScene(Scene("OP", Timeline(rate=project.rate, tracks=(scene_track,)))).apply(
        project
    )
    return AddCredits(("VOICEVOX:Zundamon",)).apply(project)


class TestExportDialog:
    def test_every_text_is_english(self, english: Shelf, monkeypatch: pytest.MonkeyPatch) -> None:
        # 壊れると、英語を選んだ人の書き出しの窓に日本語の欄や選択肢が混ざる
        del english
        pin_codecs(monkeypatch, ("libx264", "h264_nvenc"))
        dialog = settled(ExportDialog(_project(), scene_name="Intro"))
        try:
            assert dialog.windowTitle() == "Export"
            assert _left(dialog) == []
            # 音声だけの形式へ替えると出る欄と断りも英語
            dialog.select_format("mp3")
            assert _left(dialog) == []
            assert _fits(dialog)
        finally:
            dialog.deleteLater()

    def test_an_empty_project_explains_in_english(
        self, english: Shelf, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、空の作品で書き出せない理由と、範囲の決め方の案内が日本語で出る
        del english
        pin_codecs(monkeypatch)
        dialog = settled(ExportDialog(Project.create()))
        try:
            assert _left(dialog) == []
            assert dialog._empty.text() == "The timeline is empty, so there is nothing to export"
        finally:
            dialog.deleteLater()


class TestOtherDialogs:
    def test_the_package_dialog(self, english: Shelf, tmp_path: Path) -> None:
        # 壊れると、持ち出し用パッケージの窓の選択肢と断りが日本語のまま出る
        del english
        for editing in ((), ("intro.mov (ProRes)",)):
            dialog = PackageExportDialog(Preferences(), tmp_path / "a.smex", editing=editing)
            try:
                assert _left(dialog) == []
                assert _fits(dialog)
            finally:
                dialog.deleteLater()

    def test_the_project_settings_dialog(self, english: Shelf, tmp_path: Path) -> None:
        # 壊れると、新規作成とプロジェクト設定の窓の解像度・フレームレート・重ね合わせが日本語で出る
        del english
        store = ProjectPresetStore(tmp_path / "presets.json")
        store.put(ProjectPreset("Mine", 1280, 720, FrameRate(60), Blending.LINEAR))
        for new in (True, False):
            dialog = ProjectSettingsDialog(ProjectSettings(), new=new, presets=store)
            try:
                # 奇数の縦横の断りと、保存した組み合わせの表示名も見る
                dialog._width.setValue(1281)
                assert _left(dialog) == []
                dialog._preset.setCurrentIndex(dialog._preset.findData("saved:Mine"))
                assert _left(dialog) == []
                assert "Saved: Mine (1280×720, 60 fps, Linear)" in [
                    dialog._preset.itemText(i) for i in range(dialog._preset.count())
                ]
                assert _fits(dialog)
            finally:
                dialog.deleteLater()

    def test_the_diagnostic_dialog(self, english: Shelf) -> None:
        # 壊れると、診断情報の窓の説明と釦が日本語のまま出て、何を保存するのか読めない
        del english
        dialog = DiagnosticDialog("report")
        try:
            assert dialog.windowTitle() == "Diagnostic Info"
            assert _left(dialog) == []
        finally:
            dialog.deleteLater()


class TestMessages:
    def test_progress(self, english: Shelf) -> None:
        # 壊れると、英語の画面のステータスバーと素材一覧の行に日本語の進み具合が出る
        del english
        media = MediaId("m")
        proxy, analysis = JobBoard(), JobBoard()
        proxy.start("p", media)
        proxy.start("q", MediaId("n"))
        analysis.start("a", media)
        analysis.finish("a", "cannot open")
        analysis.start("b", media)
        texts = [
            describe_import(1, 3, 2),
            describe_background(proxy.poll(), analysis.poll()),
            finished_message(proxy.poll(), analysis.poll()),
            *(word for word, _ in row_notes(proxy.poll(), analysis.poll()).values()),
        ]
        assert [text for text in texts if JAPANESE.search(text)] == []
        assert texts[1] == "Proxies 0/2 0% (2 left), Analysis 1/2 50% Failed: 1"

    def test_package_summary_and_progress(self, english: Shelf, tmp_path: Path) -> None:
        # 壊れると、パッケージを書き出した後の知らせとステータスバーの文が日本語で出る
        del english
        result = PackResult(
            path=tmp_path / "a.smex",
            size=3 << 20,
            media_count=2,
            file_count=3,
            fonts=("Font",),
            scripts=("@script.anm",),
            metadata_kept=("a.mp4",),
            whole_instead=("b.mp4",),
            missing_files=("c.png",),
            unused_media=("d.mp4",),
            reencoded=(("e.mov", Reencoded("prores", "h264", "yuv422p10le", 52.0, 100, 30)),),
            not_reencoded=("f.mov",),
        )
        summary = packed_summary(result)
        assert not JAPANESE.search(summary), summary
        assert "e.mov (52.0 dB, 30% of the size)" in summary
        job = PackageJob()
        job._kind = "export"
        job._text = "a.mp4"
        assert job.progress_text()[0] == "Exporting portable package: a.mp4"
        job.deleteLater()

    def test_hdr_notice(self, english: Shelf) -> None:
        # 壊れると、HDR の素材を読み込んだときの知らせが日本語で出る
        del english
        text = hdr_notice.describe_outside_sdr([])
        assert not JAPANESE.search(text), text
