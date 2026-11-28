"""素材の既定（#524）の入口の足し 分類ごとの置くときの音量（#555）と設定パネルの入口（#556）

覚える・置く中身は tests/core/test_media_defaults.py と tests/ui/test_media_defaults_ui.py で見る
ここでは分類の音量が読み込みで付くか、設定パネルのボタンが右クリックと同じ口を通るかを見る
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from sashimono.core.commands import (
    SetMediaDefaults,
    SetTrackState,
    insert_media,
    volume_defaults,
)
from sashimono.core.commands.volume import clip_volume
from sashimono.core.io.media_memory import fingerprint
from sashimono.core.material_library import (
    CATEGORY_IMAGE,
    CATEGORY_MUSIC,
    CATEGORY_SOUND_EFFECT,
    SOUND_CATEGORIES,
    LibraryFolder,
    chosen_volumes,
    parse_place_volumes,
    place_volume_of,
)
from sashimono.core.mixing import DuckShape, plan_ducking
from sashimono.core.model import (
    AnimatedValue,
    Clip,
    MediaDefaults,
    MediaItem,
    Project,
    Track,
    TrackKind,
    new_media_id,
)
from sashimono.effects.sources import TEXT
from sashimono.ui import main_window as main_window_module
from sashimono.ui.inspector import InspectorPanel
from sashimono.ui.main_window import MainWindow
from sashimono.ui.preferences_dialog import PreferencesDialog
from sashimono.ui.workspace import Preferences, PreferenceStore


def _placed(media: MediaItem) -> Project:
    project = Project.create(media=())
    for command in insert_media(project, media):
        project = command.apply(project)
    return project


def _sound_volume(defaults: MediaDefaults | None, stream: int) -> float | None:
    if defaults is None:
        return None
    effects = defaults.sound_for(stream)
    if not effects:
        return None
    value = effects[0].params["volume"]
    assert isinstance(value, AnimatedValue)
    return value.static


# --- #555 分類ごとの置くときの音量（中身） ---


class TestVolumeDefaults:
    def test_every_stream_gets_the_volume(self, video_media: MediaItem) -> None:
        # 壊れると、音が何本もある素材の 2 本目以降だけ分類の音量にならない
        two = replace(
            video_media,
            audio_streams=(
                video_media.audio_streams[0],
                replace(video_media.audio_streams[0], index=2),
            ),
        )
        defaults = volume_defaults(two, 30)
        assert _sound_volume(defaults, 1) == 30
        assert _sound_volume(defaults, 2) == 30

    def test_plain_volume_and_silent_media_get_nothing(
        self, audio_media: MediaItem, video_media: MediaItem
    ) -> None:
        # 何も変えない既定を付けると、素材一覧に「既定あり」が出て覚えた物があるように見える
        assert volume_defaults(audio_media, 100) is None
        silent = replace(video_media, audio_streams=())
        assert volume_defaults(silent, 30) is None

    def test_placing_uses_the_volume(self, audio_media: MediaItem) -> None:
        # 置いたクリップの音量が分類の音量にならないと、付けた既定が効かない
        media = replace(audio_media, defaults=volume_defaults(audio_media, 30))
        project = _placed(media)
        (clip,) = [c for t in project.timeline.tracks for c in t.clips]
        assert clip_volume(clip).static == 30

    def test_ducking_works_from_the_placed_volume(self, audio_media: MediaItem) -> None:
        # 100% を基準に下げると、30% で置いた BGM が話していない所で 100% まで上がる
        media = replace(audio_media, defaults=volume_defaults(audio_media, 30))
        project = _placed(media)
        (clip,) = [c for t in project.timeline.tracks for c in t.clips]
        plan = plan_ducking([clip], [(60, 120)], shape=DuckShape(depth_db=12.0), rate=project.rate)
        ((_, curve),) = plan.curves
        assert max(k.value for k in curve.keyframes) == pytest.approx(30)
        assert min(k.value for k in curve.keyframes) < 30


class TestPlaceVolumes:
    def test_the_deepest_folder_decides(self, tmp_path: Path) -> None:
        # BGM の中に効果音を登録した人は、効果音の音量で置きたい 外の物は変えない
        music = tmp_path / "BGM"
        effects = music / "効果音"
        folders = (
            LibraryFolder(str(music), CATEGORY_MUSIC),
            LibraryFolder(str(effects), CATEGORY_SOUND_EFFECT),
        )
        volumes = ((CATEGORY_SOUND_EFFECT, 80), (CATEGORY_MUSIC, 30))
        assert place_volume_of(folders, volumes, music / "曲.mp3") == 30
        assert place_volume_of(folders, volumes, effects / "ポン.wav") == 80
        assert place_volume_of(folders, volumes, tmp_path / "外.wav") == 100

    def test_plain_values_are_not_written(self) -> None:
        # 100 を書くと、既定のままの人の設定のファイルに要らない行が増える 並びは分類の表の順
        assert chosen_volumes({CATEGORY_MUSIC: 30, CATEGORY_SOUND_EFFECT: 100}) == (
            (CATEGORY_MUSIC, 30),
        )
        assert chosen_volumes({CATEGORY_MUSIC: 30, CATEGORY_SOUND_EFFECT: 70}) == (
            (CATEGORY_SOUND_EFFECT, 70),
            (CATEGORY_MUSIC, 30),
        )

    def test_broken_rows_are_dropped_one_by_one(self) -> None:
        # 1 つの行を手で壊しただけで、ほかの分類の音量まで失わない
        assert parse_place_volumes(
            [
                [CATEGORY_MUSIC, 30],
                [CATEGORY_SOUND_EFFECT, 900],
                [CATEGORY_IMAGE, 50],
                ["video", True],
                "music",
                [1, 2],
            ]
        ) == ((CATEGORY_MUSIC, 30),)
        assert parse_place_volumes({CATEGORY_MUSIC: 40}) == ((CATEGORY_MUSIC, 40),)
        assert parse_place_volumes("music") == ()

    def test_images_have_no_volume(self) -> None:
        # 画像は音を持たない 欄を並べても効かない
        assert CATEGORY_IMAGE not in SOUND_CATEGORIES


class TestPreference:
    def test_the_default_changes_nothing(self) -> None:
        # 既定で音量を変えると、知らない人の置き方が変わる
        assert Preferences().explorer_place_volumes == ()

    def test_the_store_round_trips(self, tmp_path: Path) -> None:
        # 壊れると、決めた音量が次の起動で 100% へ戻る
        store = PreferenceStore(tmp_path / "preferences.json")
        store.save(Preferences(explorer_place_volumes=((CATEGORY_MUSIC, 30),)))
        loaded = PreferenceStore(tmp_path / "preferences.json").load()
        assert loaded.explorer_place_volumes == ((CATEGORY_MUSIC, 30),)
        written = json.loads((tmp_path / "preferences.json").read_text(encoding="utf-8"))
        assert written["explorer_place_volumes"] == [[CATEGORY_MUSIC, 30]]

    def test_the_dialog_carries_it(self, qt_application: QApplication) -> None:
        # 画面が値を返さないと、設定を開いて OK を押しただけで 100% へ戻る
        del qt_application
        chosen = ((CATEGORY_SOUND_EFFECT, 60), (CATEGORY_MUSIC, 30))
        dialog = PreferencesDialog(Preferences(explorer_place_volumes=chosen))
        try:
            assert dialog.preferences().explorer_place_volumes == chosen
            dialog._explorer_place_boxes[CATEGORY_MUSIC].setValue(100)
            dialog._explorer_place_boxes["video"].setValue(150)
            assert dialog.preferences().explorer_place_volumes == (
                (CATEGORY_SOUND_EFFECT, 60),
                ("video", 150),
            )
        finally:
            dialog.deleteLater()


# --- #555 読み込みで付くか（窓） ---


@pytest.fixture
def library(tmp_path: Path, audio_media: MediaItem) -> tuple[Path, MediaItem]:
    """BGM の分類で登録するフォルダと、その中の曲（本物のファイル 中身で見分けるため）"""
    folder = tmp_path / "BGM"
    folder.mkdir()
    path = folder / "曲.wav"
    path.write_bytes(bytes(range(256)) * 64)
    return folder, replace(audio_media, path=path)


@pytest.fixture
def window(
    qt_application: QApplication, video_media: MediaItem, monkeypatch: pytest.MonkeyPatch
) -> Iterator[MainWindow]:
    del qt_application
    created = MainWindow(_placed(video_media), confirm_unsaved=False)
    monkeypatch.setattr(created, "_request_proxy", lambda _media: None)
    monkeypatch.setattr(created._analyzer, "request", lambda _media, **_kwargs: None)
    yield created
    created.close()


def _import(
    window: MainWindow, path: Path, media: MediaItem, monkeypatch: pytest.MonkeyPatch
) -> MediaItem:
    monkeypatch.setattr(
        main_window_module,
        "probe_media",
        lambda found: replace(media, path=found, id=new_media_id(), defaults=None),
    )
    window.import_media([path])
    assert window.wait_for_imports()
    return window.document.project.media[-1]


def _with_library(window: MainWindow, folder: Path, volume: int) -> None:
    window._apply_preferences(
        replace(
            window._preferences,
            explorer_folders=(LibraryFolder(str(folder), CATEGORY_MUSIC),),
            explorer_place_volumes=((CATEGORY_MUSIC, volume),),
        )
    )


class TestImport:
    def test_a_file_in_the_folder_gets_the_volume(
        self,
        window: MainWindow,
        library: tuple[Path, MediaItem],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 壊れると、BGM の分類を 30% にしても置いた曲が 100% で鳴る
        folder, media = library
        _with_library(window, folder, 30)
        imported = _import(window, media.path, media, monkeypatch)
        assert _sound_volume(imported.defaults, 0) == 30

    def test_a_file_outside_is_unchanged(
        self,
        window: MainWindow,
        library: tuple[Path, MediaItem],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 登録の外の素材まで下げると、声の録音が分類の音量で小さくなる
        folder, media = library
        _with_library(window, folder, 30)
        outside = tmp_path / "声.wav"
        outside.write_bytes(b"voice" * 100)
        imported = _import(window, outside, media, monkeypatch)
        assert imported.defaults is None

    def test_plain_volume_attaches_nothing(
        self,
        window: MainWindow,
        library: tuple[Path, MediaItem],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 100% のままなら今と同じ動き（既定あり の印も出さない）
        folder, media = library
        _with_library(window, folder, 100)
        assert _import(window, media.path, media, monkeypatch).defaults is None

    def test_the_files_own_defaults_win(
        self,
        window: MainWindow,
        library: tuple[Path, MediaItem],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 1 曲ずつ決めた音量を分類でまとめて上書きすると、覚えた既定が効かなくなる
        folder, media = library
        own = volume_defaults(media, 55)
        assert own is not None
        _with_library(window, folder, 30)
        window._media_memory.remember(fingerprint(media.path) or "", media.name, own)
        imported = _import(window, media.path, media, monkeypatch)
        assert _sound_volume(imported.defaults, 0) == 55


# --- #556 設定パネルの入口 ---


def _text_project() -> tuple[Project, Clip]:
    base = Project.create()
    text = Clip(timeline_start=0, duration=30, source=TEXT.create())
    track = Track(TrackKind.VIDEO, "V1", (text,))
    return base.with_timeline(replace(base.timeline, tracks=(track,))), text


def _media_clip(project: Project) -> Clip:
    return next(c for t in project.timeline.tracks for c in t.clips if c.media_id is not None)


class TestPanel:
    def test_shown_only_for_media_clips(
        self, qt_application: QApplication, video_media: MediaItem
    ) -> None:
        # テキスト・図形・シーンは素材を持たず、押しても覚える先が無い
        del qt_application
        panel = InspectorPanel()
        project, text = _text_project()
        panel.set_project(project)
        panel.set_selection((text.id,))
        assert panel.defaults_bar.isHidden()
        placed = _placed(video_media)
        panel.set_project(placed)
        panel.set_selection((_media_clip(placed).id,))
        assert not panel.defaults_bar.isHidden()
        panel.set_selection(())
        assert panel.defaults_bar.isHidden()

    def test_the_mark_follows_the_media(
        self, qt_application: QApplication, video_media: MediaItem
    ) -> None:
        # 覚えても消してもクリップは変わらない 素材の変化を見ないと「既定あり」が古いまま残る
        del qt_application
        panel = InspectorPanel()
        project = _placed(video_media)
        clip = _media_clip(project)
        panel.set_project(project)
        panel.set_selection((clip.id,))
        bar = panel.defaults_bar
        assert not bar.has_mark()
        assert not bar.clear_button.isEnabled()
        remembered = SetMediaDefaults(video_media.id, MediaDefaults(opacity=0.5)).apply(project)
        panel.set_project(remembered)
        assert bar.has_mark()
        assert bar.clear_button.isEnabled()
        # 選びを外して隠したときも印を戻す 壊れると、入口が無いのに前の素材の「既定あり」が残る
        panel.set_selection(())
        assert bar.isHidden()
        assert not bar.has_mark()
        assert not bar.clear_button.isEnabled()

    def test_the_buttons_name_the_clip_and_the_media(
        self, qt_application: QApplication, video_media: MediaItem
    ) -> None:
        # 窓へ渡す ID を取り違えると、別のクリップの置き方を覚える
        del qt_application
        panel = InspectorPanel()
        project = SetMediaDefaults(video_media.id, MediaDefaults(opacity=0.5)).apply(
            _placed(video_media)
        )
        clip = _media_clip(project)
        panel.set_project(project)
        panel.set_selection((clip.id,))
        remembered: list[str] = []
        cleared: list[str] = []
        panel.media_defaults_requested.connect(remembered.append)
        panel.media_defaults_cleared.connect(cleared.append)
        panel.defaults_bar.remember_button.click()
        panel.defaults_bar.clear_button.click()
        assert remembered == [str(clip.id)]
        assert cleared == [str(video_media.id)]


class TestPanelWindow:
    def test_remembering_from_the_panel_matches_the_menu(self, window: MainWindow) -> None:
        # 右クリックと別の道を通ると、取り消しやほかの作品の分の扱いが食い違う
        clip = _media_clip(window.document.project)
        window.select_clips([clip.id])
        window._inspector.defaults_bar.remember_button.click()
        assert window.document.project.media[0].defaults is not None
        assert window._inspector.defaults_bar.has_mark()
        window.undo()
        assert window.document.project.media[0].defaults is None
        assert not window._inspector.defaults_bar.has_mark()

    def test_clearing_from_the_panel(self, window: MainWindow) -> None:
        # 壊れると、設定パネルの〔素材の既定を消す〕を押しても既定が残る
        clip = _media_clip(window.document.project)
        window.select_clips([clip.id])
        window._inspector.defaults_bar.remember_button.click()
        window._inspector.defaults_bar.clear_button.click()
        assert window.document.project.media[0].defaults is None
        assert not window._inspector.defaults_bar.clear_button.isEnabled()

    def test_a_locked_track_can_still_remember(self, window: MainWindow) -> None:
        # クリップは変えないので、ロックしたトラックでも覚えられる 断ると、整え終えて
        # ロックした立ち絵の置き方を既定にできない
        project = window.document.project
        clip = _media_clip(project)
        for track in project.timeline.tracks:
            assert window.execute(SetTrackState(track.id, locked=True))
        window.select_clips([clip.id])
        window._inspector.defaults_bar.remember_button.click()
        assert window.document.project.media[0].defaults is not None
