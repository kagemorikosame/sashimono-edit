"""英語に切り替えたタイムライン・再生の操作・シーンのバー・素材の一覧と右クリック（#579）

英語を選んだ人が編集の土台の画面で日本語の項目に出会わないことを確かめる 作品の中身（素材の
名前・シーンの名前・トラックの名前）は本人が付けた物なので、試験では英字で付けて混ぜない
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from PySide6.QtCore import QPoint
from PySide6.QtWidgets import QApplication, QMenu

from sashimono.core.commands import AddScene
from sashimono.core.i18n import Shelf, tr, using
from sashimono.core.io.aliases import AliasStore
from sashimono.core.io.presets import PresetStore
from sashimono.core.model import (
    AudioStreamInfo,
    Clip,
    Marker,
    MediaItem,
    Project,
    Scene,
    Timeline,
    Track,
    TrackKind,
    VideoStreamInfo,
)
from sashimono.core.timebase import FrameRate
from sashimono.engine.cache import MediaAnalyzer
from sashimono.ui.hdr_notice import describe_outside_sdr
from sashimono.ui.media_pool import MediaPoolWidget
from sashimono.ui.scene_bar import SceneBar
from sashimono.ui.theme import Metrics
from sashimono.ui.timeline import TimelineView
from sashimono.ui.timeline.add_menu import AddSources
from sashimono.ui.timeline.painter import clip_summary
from sashimono.ui.translation import install_qt_translation
from sashimono.ui.transport import TransportBar
from tests.ui.test_language_settings import ALLOWED, JAPANESE, _shelf, _texts


@pytest.fixture
def english(qt_application: QApplication, tmp_path: Path) -> Iterator[Shelf]:
    # 設定画面の試験と同じく、Qt の標準の文言も英語にそろえ、終われば日本語へ戻す
    shelf = _shelf(tmp_path)
    install_qt_translation(qt_application, "en")
    try:
        with using(shelf.catalog("en")):
            yield shelf
    finally:
        install_qt_translation(qt_application, "ja")


def _sound() -> MediaItem:
    return MediaItem(
        path=Path("C:/media/voice.wav"),
        duration=Fraction(10),
        audio_streams=tuple(
            AudioStreamInfo(
                index=index,
                sample_rate=48000,
                channels=2,
                time_base=Fraction(1, 48000),
                codec="pcm_s16le",
            )
            for index in (0, 1)
        ),
    )


def _project() -> Project:
    """クリップ・空いた所・目印・シーンのどれの右クリックも出せる作品"""
    base = Project.create()
    sound = _sound()
    scene = Scene("Intro", Timeline(rate=base.rate))
    project = AddScene(scene).apply(base.with_media((sound,)))
    clips = (
        Clip(timeline_start=0, duration=30, media_id=sound.id),
        Clip(timeline_start=40, duration=30, scene_id=scene.id),
    )
    tracks = (Track(TrackKind.VIDEO, "V1", (clips[1],)), Track(TrackKind.AUDIO, "A1", clips[:1]))
    timeline = replace(project.timeline, tracks=tracks, markers=(Marker(90, "Chapter"),))
    return project.with_timeline(timeline)


def _menu_texts(menu: QMenu) -> Iterator[str]:
    """メニューの項目と補足を、サブメニューの中まで集める 開いたときに作る段も作らせる

    〔エフェクトを追加〕の中（エフェクトの名前と分類）も見る 名前は定義の側で日本語のまま持ち、
    メニューに出す所で訳す（#579）
    """
    menu.aboutToShow.emit()
    yield menu.title()
    for action in menu.actions():
        yield action.text()
        yield action.toolTip()
        sub = action.menu()
        if isinstance(sub, QMenu):
            yield from _menu_texts(sub)


def _left(texts: Iterator[str]) -> list[str]:
    return sorted({text for text in texts if JAPANESE.search(text) and text not in ALLOWED})


@pytest.fixture
def view(qt_application: QApplication, tmp_path: Path) -> Iterator[TimelineView]:
    del qt_application
    analyzer = MediaAnalyzer(sample_rate=48000, channels=2)
    created = TimelineView(_project(), analyzer)
    # 本人の AviUtl の置き場やテンプレートの棚を読みに行かない
    created.add_sources = AddSources(
        custom_objects=lambda: (),
        templates=lambda: (),
        aliases=AliasStore(root=tmp_path / "aliases"),
        presets=PresetStore(root=tmp_path / "presets"),
    )
    created.resize(900, 300)
    yield created
    analyzer.close()


def _track_point(view: TimelineView, track: int, frame: int) -> QPoint:
    band = view._layout.bands(view.project.timeline)[track]
    return QPoint(int(view._layout.frame_to_x(frame)), band.top + band.height // 2)


class TestEnglishTimeline:
    def test_the_clip_menu_is_english(self, english: Shelf, view: TimelineView) -> None:
        # 壊れると、英語の画面でクリップを右クリックしたときに日本語の項目が混ざる
        del english
        view.select_all()
        menu = view.build_context_menu(_track_point(view, 1, 10))
        texts = set(_menu_texts(menu))
        assert _left(iter(texts)) == []
        # 〔エフェクトを追加〕の中が出ていないと、日本語の検査が空のまま通るので確かめる
        # 音のクリップなので、音の分類と音のエフェクトが並ぶ
        assert {"Add effect", "Audio", "Volume", "Reverb"} <= texts, sorted(texts)
        assert tr("{name} をミュート", name="A1") == "Mute A1"
        menu.deleteLater()

    def test_the_empty_area_and_scene_menus_are_english(
        self, english: Shelf, view: TimelineView
    ) -> None:
        # 壊れると、空いた所の〔追加〕やシーンのクリップの右クリックが日本語のまま
        del english
        seen: set[str] = set()
        for point in (_track_point(view, 0, 200), _track_point(view, 0, 50)):
            menu = view.build_context_menu(point)
            texts = set(_menu_texts(menu))
            assert _left(iter(texts)) == []
            seen |= texts
            menu.deleteLater()
        assert {"Add", "Text", "Open scene", "Intro"} <= seen

    def test_the_ruler_menus_are_english(self, english: Shelf, view: TimelineView) -> None:
        # 壊れると、目盛りの右クリック（目印と書き出し範囲）が日本語のまま
        del english
        y = Metrics.RULER_HEIGHT // 2
        seen: set[str] = set()
        for frame in (90, 150):
            menu = view.build_context_menu(QPoint(int(view._layout.frame_to_x(frame)), y))
            texts = set(_menu_texts(menu))
            assert _left(iter(texts)) == []
            seen |= texts
            menu.deleteLater()
        # 項目が出ていないと日本語の検査が空のまま通るので、出ていることも確かめる
        assert {"Rename marker…", "Delete marker", "Add marker here"} <= seen

    def test_the_timeline_names_and_tips_are_english(
        self, english: Shelf, view: TimelineView
    ) -> None:
        # 壊れると、読み上げソフトの名前や細い帯の補足が日本語で出る
        del english
        assert view.accessibleName() == "Timeline"
        assert not JAPANESE.search(view.accessibleDescription())
        sound = view.project.media[0]
        clip = view.project.timeline.tracks[1].clips[0]
        summary = clip_summary(clip, sound, view.project.rate)
        assert not JAPANESE.search(summary), summary
        scene_clip = view.project.timeline.tracks[0].clips[0]
        assert clip_summary(scene_clip, None, view.project.rate, "Intro").startswith(
            "Scene: Intro\nDuration"
        )


class TestEnglishBars:
    def test_the_transport_bar_is_english(self, english: Shelf) -> None:
        # 壊れると、再生の操作の補足と画質の欄が日本語のまま
        del english
        bar = TransportBar(FrameRate(30, 1))
        texts = list(_texts(bar))
        texts += [button.accessibleName() for button in (bar._play, bar._to_start)]
        assert _left(iter(texts)) == []
        bar.set_playing(True)
        assert bar._play.accessibleName() == "Pause"
        bar.deleteLater()

    def test_the_scene_bar_is_english(self, english: Shelf) -> None:
        # 壊れると、シーンの切り替えと磁石のボタンの補足が日本語のまま
        del english
        bar = SceneBar()
        bar.set_project(_project(), None)
        assert _left(_texts(bar)) == []
        assert bar._combo.itemText(0) == "Main"
        bar.snap_button.setChecked(False)
        assert bar.snap_button.toolTip().startswith("Snapping: Off")
        bar.deleteLater()

    def test_the_media_pool_and_its_menu_are_english(self, english: Shelf) -> None:
        # 壊れると、素材の一覧のボタン・行の説明・右クリックが日本語のまま
        del english
        project = _project()
        pool = MediaPoolWidget(project)
        media = project.media[0]
        row = pool.row_text(media.id)
        assert row is not None and "Audio ×2" in row
        menu = pool.build_menu(media.id)
        assert _left(_texts(pool)) == []
        assert _left(_menu_texts(menu)) == []
        menu.deleteLater()
        pool.deleteLater()

    def test_the_hdr_notice_is_english(self, english: Shelf) -> None:
        # 壊れると、HDR の素材を読み込んだときの知らせが日本語のまま 素材の呼び名（HDR（PQ））は
        # 素材の型が持つ物で、この画面の文言ではないので、ここでは英字の呼び名の物を渡す
        del english
        hdr = cast(MediaItem, SimpleNamespace(name="clip.mp4", color_outside_sdr="HDR"))
        text = describe_outside_sdr([hdr] * 10)
        assert not JAPANESE.search(text), text
        assert "and 2 more" in text

    def test_the_hdr_kind_of_the_media_is_english(self, english: Shelf) -> None:
        # 壊れると、素材の一覧と HDR の知らせに「HDR（PQ）」「広色域（BT.2020）」が日本語で出る
        # 呼び名は素材の型が日本語のまま持つ（AI へ渡す素材の情報と同じ） 出す所でだけ訳す
        del english
        rate = FrameRate(30, 1)
        kinds = [
            VideoStreamInfo(
                0, 1920, 1080, rate, Fraction(1, 30), "hevc", color_transfer="smpte2084"
            ),
            VideoStreamInfo(0, 1920, 1080, rate, Fraction(1, 30), "hevc", color_primaries="bt2020"),
        ]
        assert [kind.color_outside_sdr for kind in kinds] == ["HDR（PQ）", "広色域（BT.2020）"]
        media = [
            cast(
                MediaItem,
                SimpleNamespace(name="clip.mp4", color_outside_sdr=kind.color_outside_sdr),
            )
            for kind in kinds
        ]
        text = describe_outside_sdr(media)
        assert "HDR (PQ)" in text and "Wide gamut (BT.2020)" in text, text
        assert not JAPANESE.search(text), text


class TestJapaneseStaysTheSame:
    def test_the_menus_keep_the_japanese_names(self, view: TimelineView) -> None:
        # 壊れると、日本語の画面のままでも右クリックの名前が変わり、手順書と食い違う
        view.select_all()
        menu = view.build_context_menu(_track_point(view, 1, 10))
        labels = {action.text() for action in menu.actions()}
        assert {"コピー（2 本）", "再生ヘッドで分割", "A1 をミュート"} <= labels
        menu.deleteLater()
