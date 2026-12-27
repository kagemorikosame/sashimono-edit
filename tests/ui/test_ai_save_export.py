"""AI の保存と書き出し（B1 #327）を、本物の窓と本物の書き出しで確かめる

窓を組み、AI パネルの「変更を自動で承認」を入れ、AI のスレッドのつもりで道具を呼ぶ
確かめは AI パネルの欄に出たものを読み、〔許す〕のボタンを押して答える（人の代わり）

- 取り消せない操作の確かめは、自動で承認でも出て、取り消せないと書いてある
- 許した場所（作品のフォルダ）に書け、許していない場所は確かめの前に断る
- 書き出しは画面を固めずに裏で進み、小さい作品で実際に動画ができる 止められる
- 書き出し先へ置くときに場所を差し替えられても、確かめていない所や元の素材へは書かない
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import av
import pytest
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

from sashimono import native
from sashimono.ai import operations, safety
from sashimono.ai.bridge import EditorBridge
from sashimono.ai.host import EXPORT_RUNNING, ToolError
from sashimono.ai.operations import Operation, find_operation
from sashimono.ai.safety import pin_holds_the_folder
from sashimono.core.commands import AddClip, AddTrack, SetTrackState
from sashimono.core.io import atomic as atomic_module
from sashimono.core.io import pre_upgrade as pre_upgrade_module
from sashimono.core.io import subtitles as subtitles_module
from sashimono.core.io.atomic import CopiedOut, copy_atomic, expect_now
from sashimono.core.io.serialize import (
    FORMAT_VERSION,
    PRE_UPGRADE_SUFFIX,
    SUFFIX,
    load_project,
    save_project,
)
from sashimono.core.model import (
    Clip,
    MediaItem,
    Project,
    ProjectSettings,
    Track,
    TrackKind,
    Transcript,
)
from sashimono.core.projection import project_timeline
from sashimono.core.timebase import FrameRate
from sashimono.engine.encode import (
    ExportError,
    ExportSettings,
    available_video_codecs,
    export_project,
)
from sashimono.ui import ai_export, main_window
from sashimono.ui.ai_export import scratch_folder
from sashimono.ui.backup_settings import recovery_roots, state_root_for
from sashimono.ui.chat.panel import IRREVERSIBLE_ALLOW_TEXT, IRREVERSIBLE_HEAD
from sashimono.ui.main_window import MainWindow
from tests.ai.conftest import allow_sending, make_loaded
from tests.ai.test_bridge import call_in_thread
from tests.waiting import GUARD_SECONDS, wait_until

#: AI がファイルを書けるのは、書く先のフォルダを書き終えるまで押さえられる所だけ（Windows・Linux・
#: macOS #610 :func:`~sashimono.ai.safety.pin_holds_the_folder` 押さえられない所では確かめの箱を
#: 出す前に断る） 書けること・確かめの箱が出た後の振る舞いを見る試験はこの印を付ける 断る試験には
#: 付けない（断ることは test_save_and_export.py の TestOtherSystemsAreRefused が見る）
HELD_WRITES = pytest.mark.skipif(
    not pin_holds_the_folder(), reason="この OS では書く先のフォルダを押さえられない"
)


@pytest.fixture(autouse=True)
def no_popups(monkeypatch: pytest.MonkeyPatch) -> None:
    """窓が開いたらその場で落とす AI の保存と書き出しは、確かめの欄のほかに窓を出さない"""

    def popped(*_args: object, **_kwargs: object) -> object:
        pytest.fail("試験の途中で窓が開いた")

    for name in ("question", "warning", "information", "critical"):
        monkeypatch.setattr(QMessageBox, name, popped)
    monkeypatch.setattr(QDialog, "exec", popped)
    monkeypatch.setattr(QFileDialog, "getSaveFileName", popped)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", popped)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", popped)


def _operation(name: str) -> Operation:
    found = find_operation(name)
    assert found is not None
    return found


def _small_project(frames: int = 30, media: tuple[MediaItem, ...] = ()) -> Project:
    """320x240 の作品に、frames コマのクリップを 1 本置く 書き出しを速く終えるため"""
    track = Track(TrackKind.VIDEO, "V1")
    project = Project.create(
        ProjectSettings(width=320, height=240, frame_rate=FrameRate(30)), media=media
    )
    project = AddTrack(track).apply(project)
    return AddClip(track.id, Clip(timeline_start=0, duration=frames)).apply(project)


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    created = tmp_path / "作品"
    created.mkdir()
    return created


def _open(project: Project, folder: Path) -> MainWindow:
    window = MainWindow(project, path=folder / "作品.sme", confirm_unsaved=False)
    # 人が〔自動で承認〕を入れた（取り消せる編集は確かめずに進む）
    window._chat._auto.setChecked(True)
    # 外へ送る物（#342）は尋ねずに送る 送る前の確かめは tests/ai/test_outbound.py と
    # tests/ui/test_send_consent.py が見る ここで見たいのは保存と書き出しの確かめ
    allow_sending(window._chat._bridge)
    return window


@pytest.fixture
def window(qt_application: QApplication, folder: Path) -> Iterator[MainWindow]:
    del qt_application
    created = _open(_small_project(), folder)
    yield created
    created.close()
    created.deleteLater()


class _Asked:
    """AI パネルの確かめの欄に出た物"""

    def __init__(self) -> None:
        self.texts: list[str] = []
        self.always_hidden: list[bool] = []
        self.allow_texts: list[str] = []


def _drive(
    window: MainWindow,
    operation: Operation,
    arguments: dict[str, Any],
    *,
    allow: bool = True,
    meanwhile: Callable[[], None] | None = None,
) -> tuple[_Asked, dict[str, object]]:
    """AI のスレッドのつもりで道具を呼ぶ 画面のイベントを回し、確かめの欄が出たら答える

    確かめを出すのも答えを受け取るのも AI パネルの本物の仕組み（見張りのタイマー）
    書き出しが道具の待つ秒（``wait_seconds``）で終わらず途中を返したら、終わりの知らせを
    待って、道具が待った後に返すのと同じ様子（:meth:`MainWindow.export_status`）に替える
    遅い機械では書き出しが秒に収まらず、途中の様子で落ちる（#405） 書き出しは取り消せない
    操作なので、呼び直して続きを受け取ることはできない
    """
    bridge: EditorBridge = window._chat._bridge
    asked = _Asked()
    done, box = call_in_thread(bridge, operation, arguments)
    panel = window._chat

    def turn() -> None:
        QApplication.processEvents()
        if not panel._approval_box.isHidden() and panel._approval is not None:
            asked.texts.append(panel._approval_text.text())
            asked.always_hidden.append(panel._approval_always.isHidden())
            asked.allow_texts.append(panel._approval_allow.text())
            if allow:
                panel._approval_allow.click()
            else:
                # 〔拒否〕のボタンは名前で持っていないので、押したときと同じ所を呼ぶ
                panel._answer(False)
        if meanwhile is not None:
            meanwhile()

    wait_until(done.is_set, "道具", step=turn)
    QApplication.processEvents()
    result = box.get("result")
    if isinstance(result, dict) and result.get("state") in EXPORT_RUNNING:
        finished = window.export_waiter()
        wait_until(lambda: finished(0.01), "書き出し", step=turn, pause=0.0)
        QApplication.processEvents()
        box["result"] = window.export_status()
    return asked, box


def _assert_irreversible_request(asked: _Asked) -> None:
    assert len(asked.texts) == 1, "取り消せない操作なのに確かめが出なかった（または 2 度出た）"
    assert asked.texts[0].startswith(IRREVERSIBLE_HEAD)
    assert asked.always_hidden == [True]
    assert asked.allow_texts == [IRREVERSIBLE_ALLOW_TEXT]


def _wait_until(condition: Callable[[], bool]) -> None:
    """画面の仕事を拾いながら ``condition`` を待つ 秒で区切らない（待ち方は tests/waiting.py）"""
    wait_until(condition, "書き出しの様子", step=QApplication.processEvents, pause=0.01)


# --- 保存 ---


class TestSave:
    @HELD_WRITES
    def test_auto_approve_still_asks_and_the_project_is_saved(
        self, window: MainWindow, folder: Path
    ) -> None:
        # 壊れると、自動で承認の人の作品を AI が黙って上書きするか、許しても保存されない
        track = window._document.project.timeline.tracks[0]
        window.apply_commands([SetTrackState(track.id, muted=True)], "ミュート")
        assert window.is_modified

        asked, box = _drive(window, _operation("save_project"), {})

        _assert_irreversible_request(asked)
        assert str((folder / "作品.sme").resolve()) in asked.texts[0]
        assert box.get("error") is None
        saved = load_project(folder / "作品.sme")
        assert saved.timeline == window._document.project.timeline
        assert not window.is_modified

    @HELD_WRITES
    def test_denying_writes_nothing(self, window: MainWindow, folder: Path) -> None:
        # 壊れると、拒否しても作品が書かれ、前の中身は取り消しでも戻らない
        asked, box = _drive(window, _operation("save_project"), {}, allow=False)
        assert len(asked.texts) == 1
        assert isinstance(box.get("error"), ToolError)
        assert not (folder / "作品.sme").exists()

    @HELD_WRITES
    def test_save_as_in_the_project_folder_switches_the_project(
        self, window: MainWindow, folder: Path
    ) -> None:
        # 壊れると、AI が名前を付けて保存しても、題や次の保存先が前の場所のまま
        target = folder / "第二稿.sme"
        asked, box = _drive(window, _operation("save_project_as"), {"path": str(target)})
        _assert_irreversible_request(asked)
        assert box.get("error") is None
        assert window.project_path == target.resolve()
        assert load_project(target).timeline == window._document.project.timeline
        assert "第二稿" in window.windowTitle()
        # 書いた場所は伏せ字の表へ入る（#342） 作品を開き直した後も、名前と場所を断った人の
        # 所で、知らせに残ったこの場所を伏せる
        assert str(target.resolve()) in window.remembered_names()

    @HELD_WRITES
    @pytest.mark.parametrize("name", ["save_project", "save_project_as"])
    def test_a_folder_swapped_while_saving_keeps_the_project_unsaved(
        self,
        window: MainWindow,
        folder: Path,
        monkeypatch: pytest.MonkeyPatch,
        name: str,
    ) -> None:
        # 壊れると、書いている間に書く先のフォルダを差し替えられ（Linux と macOS は止められない）
        # 保存は断られたのに保存済みの印が付き、閉じるときに未保存の確かめが出ない
        # （PR #638 の CodeRabbit の指摘）
        track = window._document.project.timeline.tracks[0]
        window.apply_commands([SetTrackState(track.id, muted=True)], "ミュート")
        previous = window.project_path
        swapped: list[bool] = []
        real_save = save_project
        real_is = native.safe_io_folder_is

        def save_then_swap(project: Project, path: Path, **options: Any) -> None:
            real_save(project, path, **options)
            swapped.append(True)

        def folder_is(handle: int, path: str) -> bool:
            # 書き終えた後は、その場所に別のフォルダがあるように見せる
            return not swapped and real_is(handle, path)

        monkeypatch.setattr(main_window, "save_project", save_then_swap)
        monkeypatch.setattr(native, "safe_io_folder_is", folder_is)
        arguments = {"path": str(folder / "第二稿.sme")} if name == "save_project_as" else {}
        _asked, box = _drive(window, _operation(name), arguments)
        assert swapped
        assert isinstance(box.get("error"), ToolError)
        assert window.is_modified
        assert window.project_path == previous

    @HELD_WRITES
    def test_generations_are_not_touched_by_a_save_refused_at_the_last_check(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、最後の照らしで断る保存のために世代の控えを足し、正しい古い世代を片付ける
        # （PR #638 の CodeRabbit の指摘）
        # 上書きの道を通す（初めての保存では置き換える前の作品が無く、控えを取る所まで来ない）
        window._preferences = replace(window._preferences, backup=True, backup_generations=3)
        save_project(window._document.project, folder / "作品.sme")
        swapped: list[bool] = []
        backed_up: list[Path] = []
        real_save = save_project
        real_is = native.safe_io_folder_is

        def save_then_swap(project: Project, path: Path, **options: Any) -> None:
            real_save(project, path, **options)
            swapped.append(True)

        def folder_is(handle: int, path: str) -> bool:
            return not swapped and real_is(handle, path)

        def back_up_kept(path: Path, kept: Path) -> str:
            backed_up.append(kept)
            return ""

        monkeypatch.setattr(main_window, "save_project", save_then_swap)
        monkeypatch.setattr(native, "safe_io_folder_is", folder_is)
        monkeypatch.setattr(window, "_back_up_kept", back_up_kept)
        _asked, box = _drive(window, _operation("save_project"), {})
        assert swapped
        assert isinstance(box.get("error"), ToolError)
        assert backed_up == []
        # 照らしを通る保存では控えを取る（上の空が、控えを取る所まで来なかったせいではない）
        swapped.clear()
        monkeypatch.setattr(native, "safe_io_folder_is", real_is)
        monkeypatch.setattr(main_window, "save_project", real_save)
        _asked, box = _drive(window, _operation("save_project"), {})
        assert box.get("error") is None
        assert len(backed_up) == 1

    @HELD_WRITES
    @pytest.mark.parametrize("name", ["save_project", "save_project_as"])
    def test_a_save_whose_folder_was_not_synced_is_saved_and_told(
        self,
        window: MainWindow,
        folder: Path,
        monkeypatch: pytest.MonkeyPatch,
        name: str,
    ) -> None:
        # 壊れると、置けたのにフォルダを書き切れないだけで保存の失敗として返し、別名の保存は
        # 置いた作品の場所と錠を戻す 戻すと、置いた中身があるのに未保存のまま前の場所を指す
        # 世代の控えも、名前が電源断で消えうる保存のために足さない（#666 の CodeRabbit）
        from sashimono.core.io.folder_pin import Folder

        window._preferences = replace(window._preferences, backup=True, backup_generations=3)
        save_project(window._document.project, folder / "作品.sme")
        track = window._document.project.timeline.tracks[0]
        window.apply_commands([SetTrackState(track.id, muted=True)], "ミュート")
        backed_up: list[Path] = []

        def back_up_kept(path: Path, kept: Path) -> str:
            backed_up.append(kept)
            return ""

        def refuse(_self: Folder) -> None:
            raise OSError(5, "書き切れない")

        monkeypatch.setattr(window, "_back_up_kept", back_up_kept)
        monkeypatch.setattr(Folder, "sync", refuse)
        target = folder / ("第二稿.sme" if name == "save_project_as" else "作品.sme")
        arguments = {"path": str(target)} if name == "save_project_as" else {}
        _asked, box = _drive(window, _operation(name), arguments)
        assert box.get("error") is None, box.get("error")
        assert "書き切れない" in json.dumps(box.get("result"), ensure_ascii=False)
        assert not window.is_modified
        assert window.project_path == target.resolve()
        assert load_project(target).timeline == window._document.project.timeline
        assert backed_up == []

    @HELD_WRITES
    def test_no_copy_is_taken_when_generations_are_off(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、世代の控えを取らない設定でも、置き換えた作品を毎回丸ごと使い捨ての所へ写す
        # （PR #638 の CodeRabbit の指摘）
        # 上書きの道を通す（初めての保存では置き換える前の作品が無く、写す所まで来ない）
        save_project(window._document.project, folder / "作品.sme")
        window._preferences = replace(window._preferences, backup=False)
        copied: list[Path] = []

        def watched(source: Path, destination: Path, **options: Any) -> CopiedOut:
            copied.append(source)
            return CopiedOut(b"", 0)

        monkeypatch.setattr(main_window, "copy_out_of_folder", watched)
        _asked, box = _drive(window, _operation("save_project"), {})
        assert box.get("error") is None
        assert copied == []
        # 控えを取る設定なら写す（上の空が、写す所まで来なかったせいではない）
        window._preferences = replace(window._preferences, backup=True, backup_generations=3)
        _asked, box = _drive(window, _operation("save_project"), {})
        assert box.get("error") is None
        assert len(copied) == 1

    def test_outside_is_refused_without_asking(
        self, window: MainWindow, folder: Path, tmp_path: Path
    ) -> None:
        # 壊れると、AI が人の選んでいない場所（デスクトップなど）へ作品を書く
        outside = tmp_path / "外"
        outside.mkdir()
        asked, box = _drive(window, _operation("save_project_as"), {"path": str(outside / "a.sme")})
        assert asked.texts == []
        assert isinstance(box.get("error"), ToolError)
        assert not (outside / "a.sme").exists()
        assert window.project_path == folder / "作品.sme"


# --- 字幕の書き出しと静止画 ---


class TestSubtitlesAndSnapshot:
    @HELD_WRITES
    def test_subtitles_are_the_same_file_the_panel_writes(
        self,
        qt_application: QApplication,
        folder: Path,
        video_media: MediaItem,
        transcript: Transcript,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 壊れると、AI が書いた字幕が画面の〔書き出し…〕と違う形式になるか、自動で承認の
        # 人の字幕のファイルを確かめずに上書きする
        del qt_application
        window = _open(make_loaded(video_media, transcript), folder)
        try:
            asked, box = _drive(
                window, _operation("export_subtitles"), {"path": str(folder / "AI.srt")}
            )
            _assert_irreversible_request(asked)
            assert "字幕を書き出します" in asked.texts[0]
            assert box.get("error") is None, box.get("error")

            # 人が字幕パネルの〔書き出し…〕で同じ所へ書いた物と比べる
            by_hand = folder / "人.srt"
            monkeypatch.setattr(QFileDialog, "getSaveFileName", lambda *_args: (str(by_hand), ""))
            window._subtitles.export_file()
            ai_text = (folder / "AI.srt").read_text(encoding="utf-8")
            assert ai_text == by_hand.read_text(encoding="utf-8")
            assert "今日は" in ai_text
        finally:
            window.close()
            window.deleteLater()

    def test_subtitles_outside_are_refused_without_asking(
        self, window: MainWindow, tmp_path: Path
    ) -> None:
        # 壊れると、AI が人の選んでいない場所へ字幕を書く
        outside = tmp_path / "外"
        outside.mkdir()
        asked, box = _drive(
            window, _operation("export_subtitles"), {"path": str(outside / "a.srt")}
        )
        assert asked.texts == []
        assert isinstance(box.get("error"), ToolError)
        assert list(outside.iterdir()) == []

    @HELD_WRITES
    @pytest.mark.usefixtures("gpu")
    def test_a_snapshot_is_drawn_like_the_screen(self, window: MainWindow, folder: Path) -> None:
        # 壊れると、AI の静止画が画面の〔静止画を保存…〕と違う描き方になるか、確かめずに書く
        asked, box = _drive(window, _operation("save_snapshot"), {"path": "AI.png", "frame": 10})
        _assert_irreversible_request(asked)
        assert "静止画を保存します" in asked.texts[0]
        assert box.get("result") == {"saved": str((folder / "AI.png").resolve()), "frame": 10}
        window.seek(10)
        by_hand = window.save_snapshot(folder / "人.png")
        assert by_hand is not None
        ai_image = QImage(str(folder / "AI.png"))
        assert not ai_image.isNull()
        assert (ai_image.width(), ai_image.height()) == (320, 240)
        assert ai_image == QImage(str(by_hand))

    def test_a_snapshot_outside_is_refused_without_asking(
        self, window: MainWindow, tmp_path: Path
    ) -> None:
        # 壊れると、AI が人の選んでいない場所へ絵を書く
        outside = tmp_path / "外"
        outside.mkdir()
        asked, box = _drive(window, _operation("save_snapshot"), {"path": str(outside / "a.png")})
        assert asked.texts == []
        assert isinstance(box.get("error"), ToolError)
        assert list(outside.iterdir()) == []


# --- 書き出し ---


@pytest.fixture
def libx264() -> str:
    if "libx264" not in available_video_codecs():
        pytest.skip("libx264 が使えない")
    return "libx264"


def _frames(path: Path) -> int:
    with av.open(str(path)) as container:
        return sum(1 for _ in container.decode(video=0))


def _scratch_files() -> list[Path]:
    folder = scratch_folder()
    return list(folder.iterdir()) if folder.exists() else []


@pytest.mark.usefixtures("gpu")
class TestExport:
    @HELD_WRITES
    def test_a_small_project_becomes_a_video_without_holding_the_editor(
        self, window: MainWindow, folder: Path, libx264: str
    ) -> None:
        # 壊れると、AI が書き出しを頼めないか、確かめずに書き出すか、書き出しの間に画面が固まる
        seen_running: list[str] = []

        def look() -> None:
            # 書き出しの間も画面のイベントが回り、右端に進み具合が出ている
            indicator = window._assistant_export_indicator
            if not indicator.isHidden():
                seen_running.append(indicator.text)

        asked, box = _drive(
            window,
            _operation("export_video"),
            {"path": "完成.mp4", "codec": libx264, "bitrate_mbps": 2, "wait_seconds": 120},
            meanwhile=look,
        )
        _assert_irreversible_request(asked)
        assert "動画を書き出します" in asked.texts[0]
        assert box.get("error") is None, box.get("error")
        result = box.get("result")
        assert isinstance(result, dict)
        assert result["state"] == "done", result
        output = folder / "完成.mp4"
        assert _frames(output) == 30
        assert seen_running and seen_running[0].startswith("AI の")
        # 仮のファイルは残らない 書き出し先のフォルダにも書きかけを残さない
        assert _scratch_files() == []
        assert sorted(path.name for path in folder.iterdir()) == ["完成.mp4"]
        assert window._assistant_export_indicator.isHidden()
        # AI が書き出しても、人が窓で選んだ場所としては覚えない（書ける場所が勝手に増えない）
        assert window.export_folder is None

    def test_outside_is_refused_without_asking(
        self, window: MainWindow, tmp_path: Path, libx264: str
    ) -> None:
        # 壊れると、AI が人の選んでいない場所へ動画を書く
        outside = tmp_path / "外"
        outside.mkdir()
        asked, box = _drive(
            window, _operation("export_video"), {"path": str(outside / "a.mp4"), "codec": libx264}
        )
        assert asked.texts == []
        assert isinstance(box.get("error"), ToolError)
        assert list(outside.iterdir()) == []

    @HELD_WRITES
    def test_the_export_can_be_stopped_and_keeps_the_old_file(
        self,
        qt_application: QApplication,
        folder: Path,
        libx264: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 壊れると、AI が要らない書き出しを止められないか、止めた後に書き出し先が壊れて残る
        del qt_application
        _slow_export(monkeypatch)
        window = _open(_small_project(frames=300), folder)
        try:
            target = folder / "完成.mp4"
            target.write_bytes(b"previous")
            _asked, box = _drive(
                window, _operation("export_video"), {"path": str(target), "codec": libx264}
            )
            assert box.get("error") is None
            _wait_until(lambda: window.export_status()["progress"] not in (0, 0.0))
            asked, box = _drive(window, _operation("cancel_export"), {})
            # 止めるのは取り消せる側 自動で承認なら確かめない
            assert asked.texts == []
            assert box.get("error") is None
            _wait_until(lambda: window.export_status()["state"] not in EXPORT_RUNNING)
            assert window.export_status()["state"] == "cancelled"
            assert target.read_bytes() == b"previous"
            assert _scratch_files() == []
        finally:
            window.close()
            window.deleteLater()

    @HELD_WRITES
    def test_the_stop_button_in_the_status_bar_stops_it(
        self,
        qt_application: QApplication,
        folder: Path,
        libx264: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 壊れると、AI が始めた書き出しを人が止められない（書き出しの窓が無いので止め方が無い）
        del qt_application
        _slow_export(monkeypatch)
        window = _open(_small_project(frames=300), folder)
        try:
            _drive(window, _operation("export_video"), {"path": "a.mp4", "codec": libx264})
            indicator = window._assistant_export_indicator
            _wait_until(lambda: not indicator.isHidden())
            button = indicator.cancel_button
            assert button is not None
            button.click()
            _wait_until(lambda: window.export_status()["state"] == "cancelled")
            assert not (folder / "a.mp4").exists()
        finally:
            window.close()
            window.deleteLater()

    @HELD_WRITES
    def test_closing_the_window_stops_the_export(
        self,
        qt_application: QApplication,
        folder: Path,
        libx264: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 壊れると、書き出しのスレッドを持ったまま窓が壊れて落ちるか、書きかけが残る
        del qt_application
        _slow_export(monkeypatch)
        window = _open(_small_project(frames=300), folder)
        _drive(window, _operation("export_video"), {"path": "a.mp4", "codec": libx264})
        _wait_until(lambda: window.export_status()["state"] == "rendering")
        window.close()
        window.deleteLater()
        assert not (folder / "a.mp4").exists()
        assert _scratch_files() == []


@HELD_WRITES
class TestTheTargetChangingAfterApproval:
    """許した後、書く前に書き出し先の名前が現れたり中身が変わったりしたら、置かずに断る

    書き出しは描くのに数分かかり、その間に別のアプリが同じ名前のファイルを作れる
    保存・静止画・字幕も、書く途中（描く・控えを取る・字幕を並べる）の間に同じことが起こりうる
    許したときに無かった名前は置き換えず、あった名前は許したときの中身のままかを照らす
    （Codex の P1）
    """

    def _fake_export(
        self, monkeypatch: pytest.MonkeyPatch, meanwhile: Callable[[], object]
    ) -> None:
        def fake(project: Project, settings: ExportSettings, **_options: Any) -> Path:
            settings.path.write_bytes(b"new video")
            # 描いている数分の間に、別のアプリが書き出し先へ手を出した
            meanwhile()
            return settings.path

        monkeypatch.setattr(ai_export, "run_export", fake)

    def test_a_name_that_appears_while_rendering_is_kept(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、許したときは無かった名前のファイル（別のアプリが作った物）を、確かめずに
        # 書き出しで置き換えて消す
        target = folder / "完成.mp4"
        self._fake_export(monkeypatch, lambda: target.write_bytes(b"other app"))
        asked, box = _drive(
            window, _operation("export_video"), {"path": str(target), "wait_seconds": 60}
        )
        assert "置き換えます" not in asked.texts[0]
        result = box.get("result")
        assert isinstance(result, dict)
        assert result["state"] == "failed", result
        assert "前のファイルを残しました" in str(result["message"])
        assert target.read_bytes() == b"other app"
        assert _scratch_files() == []

    def test_a_file_changed_while_rendering_is_kept(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、人が置き換えを許したときの中身ではなく、その後に書き換わった中身を消す
        target = folder / "完成.mp4"
        target.write_bytes(b"previous")
        self._fake_export(monkeypatch, lambda: target.write_bytes(b"changed meanwhile!"))
        asked, box = _drive(
            window, _operation("export_video"), {"path": str(target), "wait_seconds": 60}
        )
        assert "置き換えます" in asked.texts[0]
        result = box.get("result")
        assert isinstance(result, dict)
        assert result["state"] == "failed", result
        assert target.read_bytes() == b"changed meanwhile!"

    def test_an_unchanged_file_is_replaced(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると（照らし方が厳しすぎると）、許した置き換えまで毎回断られる
        target = folder / "完成.mp4"
        target.write_bytes(b"previous")
        self._fake_export(monkeypatch, lambda: None)
        _asked, box = _drive(
            window, _operation("export_video"), {"path": str(target), "wait_seconds": 60}
        )
        result = box.get("result")
        assert isinstance(result, dict)
        assert result["state"] == "done", result
        assert target.read_bytes() == b"new video"

    def test_an_export_whose_folder_was_not_synced_is_done_and_told(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、置けたのに名前を書き切れたかを確かめられなかった事を黙り、電源断で名前ごと
        # 消えうるのを人も AI も知らない 置けた事は成功のまま（#666 の CodeRabbit の講評）
        from sashimono.core.io.folder_pin import Folder

        def refuse(_self: Folder) -> None:
            raise OSError(5, "書き切れない")

        target = folder / "完成.mp4"
        target.write_bytes(b"previous")
        self._fake_export(monkeypatch, lambda: None)
        monkeypatch.setattr(Folder, "sync", refuse)
        _asked, box = _drive(
            window, _operation("export_video"), {"path": str(target), "wait_seconds": 60}
        )
        result = box.get("result")
        assert isinstance(result, dict)
        assert result["state"] == "done", result
        assert "書き切れない" in json.dumps(result, ensure_ascii=False)
        assert target.read_bytes() == b"new video"

    @HELD_WRITES
    def test_the_copy_for_older_versions_exists_before_the_new_project_is_placed(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、新しい形式の本体を置いてから前の版で開ける写し（.bak）を作るので、その間に
        # 止まると、前の版へ戻しても開ける作品が残らない（PR #638 の CodeRabbit の指摘）
        # また AI の保存が親フォルダを作り直すと、押さえた後に上のフォルダを差し替えられたとき、
        # 許した範囲の外にフォルダを作る
        project_file = folder / "作品.sme"
        old_format = json.dumps({"format": "sashimono-project", "version": FORMAT_VERSION - 1})
        project_file.write_text(old_format, encoding="utf-8")
        pre_upgrade = folder / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        seen: list[tuple[str | None, object]] = []
        real_save = save_project

        def watch(project: Project, path: Path, **options: Any) -> None:
            copied = pre_upgrade.read_text(encoding="utf-8") if pre_upgrade.exists() else None
            seen.append((copied, options.get("make_parents", True)))
            real_save(project, path, **options)

        monkeypatch.setattr(main_window, "save_project", watch)
        _asked, box = _drive(window, _operation("save_project"), {})
        assert box.get("error") is None
        assert seen == [(old_format, False)]
        assert pre_upgrade.read_text(encoding="utf-8") == old_format

    @HELD_WRITES
    def test_a_project_without_a_version_keeps_the_copy_for_older_versions(
        self, window: MainWindow, folder: Path
    ) -> None:
        # 壊れると、版の番号の無い作品（開く所は版 0 として読む）を AI が上書きしたとき、
        # 前の版で開ける写しを作らずに今の形式で置き、前の版へ戻した人が開けない（#639）
        project_file = folder / "作品.sme"
        old_format = json.dumps({"format": "sashimono-project"})
        project_file.write_text(old_format, encoding="utf-8")
        _asked, box = _drive(window, _operation("save_project"), {})
        assert box.get("error") is None
        pre_upgrade = folder / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        assert pre_upgrade.read_text(encoding="utf-8") == old_format
        assert json.loads(project_file.read_text(encoding="utf-8"))["version"] == FORMAT_VERSION

    def test_a_screen_save_stops_when_the_bak_cannot_be_placed(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、版の番号の無い作品で .bak を置けない（名前の長さの上限など）ときも上書きを
        # 済ませ、世代の控えを取らない設定なら前の版で開ける最後の中身がどこにも残らない
        # （#650 の CodeRabbit の指摘） 止めて理由を出し、作業は保存していないまま残す
        project_file = folder / "作品.sme"
        old_format = json.dumps({"format": "sashimono-project"})
        project_file.write_text(old_format, encoding="utf-8")
        window._preferences = replace(window._preferences, backup=False)

        def cannot_place(*_args: Any, **_options: Any) -> Path | None:
            # 名前が長い失敗（ENAMETOOLONG）は短い別名へ切り替えるので、空きが無い失敗で断らせる
            raise OSError(errno.ENOSPC, "空きが無い")

        monkeypatch.setattr(pre_upgrade_module, "copy_atomic", cannot_place)
        with pytest.raises(OSError, match="名前を付けて保存") as caught:
            window._write_project_file(project_file)
        assert "空きが無い" in str(caught.value)
        assert project_file.read_text(encoding="utf-8") == old_format
        # 別の名前（上書きする古い形式が無い）なら写しは要らず、そのまま保存できる
        monkeypatch.undo()
        other = folder / "別の名前.sme"
        window._write_project_file(other)
        assert json.loads(other.read_text(encoding="utf-8"))["version"] == FORMAT_VERSION

    def test_a_screen_save_stops_when_the_format_cannot_be_read(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、形式を確かめるために読めない作品（読む権限を失った物など）を古い形式でない
        # と見て、前の版で開ける写しを取らずに新しい形式で置き換える（#650 の CodeRabbit の指摘）
        project_file = folder / "作品.sme"
        old_format = json.dumps({"format": "sashimono-project", "version": FORMAT_VERSION - 1})
        project_file.write_text(old_format, encoding="utf-8")
        window._preferences = replace(window._preferences, backup=False)

        def cannot_read(*_args: Any, **_options: Any) -> CopiedOut:
            raise PermissionError(13, "読めない")

        monkeypatch.setattr(pre_upgrade_module, "copy_out_of_folder", cannot_read)
        with pytest.raises(OSError, match="名前を付けて保存") as caught:
            window._write_project_file(project_file)
        assert "読めない" in str(caught.value)
        assert project_file.read_text(encoding="utf-8") == old_format
        # 無い保存先（別の名前）は写しが要らないので、読めなくても書ける
        other = folder / "別の名前.sme"
        window._write_project_file(other)
        assert json.loads(other.read_text(encoding="utf-8"))["version"] == FORMAT_VERSION

    def test_a_backup_placed_only_for_the_saver_is_shown_in_the_save_note(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 棚の許しを確かめられず持ち主だけで置いた控えは、置けても保存の知らせに添える 黙ると、
        # 戻す人が別の人の時に読めない控えしか無いと後で分かる（#654 の CodeRabbit の講評）
        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        window._preferences = replace(window._preferences, backup=True, backup_generations=3)
        from sashimono.core.io.recovery import backup_with_shelf as plain

        def privately(*args: Any, **kwargs: Any) -> Any:
            made = plain(*args, **kwargs)
            return None if made is None else made._replace(private=True)

        monkeypatch.setattr(main_window, "backup_with_shelf", privately)
        note = window._back_up(project_file)
        assert "自分だけが読める形になった" in note
        assert "共有の読む許しがある古い控えは消していない" in note

    def test_a_screen_save_placed_only_for_the_saver_keeps_the_readable_generation(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 持ち主だけで置いた新しい控えは世代に数えず、画面の保存の入れ替えでも読める古い控えを
        # 消さない 消すと、戻す人が読める最後の世代を失う（#654 の CodeRabbit の講評）
        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        if sys.platform != "win32":
            # 前からある控えを共有の読む許しのある物にする 控えは作品の数字を写すので、umask が
            # 077 の機械では持ち主だけの控えになり、持ち主だけの世代として数えられて消える
            project_file.chmod(0o644)
        window._preferences = replace(window._preferences, backup=True, backup_generations=1)
        window._back_up(project_file)
        backups = state_root_for(window._preferences) / "backups"

        def snapshot() -> dict[str, bytes]:
            return {str(path): path.read_bytes() for path in backups.rglob("*") if path.is_file()}

        before = snapshot()
        assert before
        project_file.write_text(project_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        from sashimono.core.io.recovery import backup_with_shelf as plain

        def privately(*args: Any, **kwargs: Any) -> Any:
            made = plain(*args, **kwargs)
            return None if made is None else made._replace(private=True)

        monkeypatch.setattr(main_window, "backup_with_shelf", privately)
        # 容量の上限の整理も、その保存では回さない（古い順に消すと読める世代を失う）
        window._preferences = replace(window._preferences, state_limit_mb=1)
        trimmed: list[object] = []

        def counted(*args: Any, **_options: Any) -> list[object]:
            trimmed.append(args)
            return []

        monkeypatch.setattr(main_window, "trim_state", counted)
        window._write_project_file(project_file)
        after = snapshot()
        assert before.items() <= after.items()
        assert len(after) == len(before) + 1
        assert trimmed == []

    def test_a_screen_save_that_fails_keeps_the_oldest_generation(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、本体を書く前に世代の控えを回し、上限を超えた一番古い控えを消してから本体の
        # 保存が断られ、過去の戻り先だけを失う（#650 の CodeRabbit の 5 回目の指摘）
        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        window._preferences = replace(window._preferences, backup=True, backup_generations=1)
        window._back_up(project_file)
        backups = state_root_for(window._preferences) / "backups"

        def snapshot() -> dict[str, bytes]:
            return {str(path): path.read_bytes() for path in backups.rglob("*") if path.is_file()}

        before = snapshot()
        assert before
        # 控えの後にはその保存が新しい中身を書いている 一番新しい控えと同じ中身のままだと、画面の
        # 保存は断られた後の保存と見て控えを使い回す（#652 と同じ）
        project_file.write_text(project_file.read_text(encoding="utf-8") + "\n", encoding="utf-8")

        def refused(*_args: Any, **_options: Any) -> None:
            raise OSError(27, "作品が大きすぎる")

        monkeypatch.setattr(main_window, "save_project", refused)
        with pytest.raises(OSError, match="大きすぎる"):
            window._write_project_file(project_file)
        # 直前の版の控えは置く前に足すが、古い控えは消さない
        after = snapshot()
        assert before.items() <= after.items()
        assert len(after) == len(before) + 1

    def test_a_screen_save_takes_the_generation_from_the_replaced_project(
        self, window: MainWindow, folder: Path
    ) -> None:
        # 世代の控えは置き換えた前の中身から取り、退けた前の作品は横に残さない（前と同じ見た目）
        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        before = project_file.read_bytes()
        window._preferences = replace(window._preferences, backup=True, backup_generations=3)
        window._write_project_file(project_file)
        backups = state_root_for(window._preferences) / "backups"
        assert [path.read_bytes() for path in backups.rglob("*") if path.is_file()] == [before]
        assert sorted(path.name for path in folder.iterdir()) == ["作品.sme"]

    def test_a_screen_save_backs_up_the_previous_version_before_replacing(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、世代の控えを本体を置き換えた後に取り、置き換えた直後に止まると直前の版が
        # 控えに残らない（#650 の CodeRabbit の 7 回目の講評） 置き換える前に書き切る
        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        before = project_file.read_bytes()
        window._preferences = replace(window._preferences, backup=True, backup_generations=3)
        backups = state_root_for(window._preferences) / "backups"
        real = save_project
        seen: list[list[bytes]] = []

        def watched(*args: Any, **options: Any) -> None:
            seen.append([path.read_bytes() for path in backups.rglob("*") if path.is_file()])
            real(*args, **options)

        monkeypatch.setattr(main_window, "save_project", watched)
        window._write_project_file(project_file)
        assert seen == [[before]]

    def test_a_screen_save_does_not_replace_what_another_window_saved_after_the_check(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、名前で身元を照らした後、置き換えるまでの間に別の窓が保存した物を、照らさずに
        # 置き換えて消す（#650 の CodeRabbit の 7 回目の指摘） 照らすのは置き換える物そのもの
        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        window._preferences = replace(window._preferences, backup=False)
        meanwhile = json.dumps(
            {"format": "sashimono-project", "version": FORMAT_VERSION, "name": "別の窓"}
        )
        real_save = save_project
        real_expect_in = atomic_module._expect_in
        saving: list[bool] = []

        def checked_then_written(path: Path) -> atomic_module.Expected:
            found = real_expect_in(path)
            if saving and saving.pop():
                # 照らした直後に、別の窓が同じ名前へ保存する
                project_file.write_text(meanwhile, encoding="utf-8")
            return found

        def watched(*args: Any, **options: Any) -> None:
            saving.append(True)
            real_save(*args, **options)

        monkeypatch.setattr(atomic_module, "_expect_in", checked_then_written)
        monkeypatch.setattr(main_window, "save_project", watched)
        with pytest.raises(OSError):
            window._write_project_file(project_file)
        assert project_file.read_text(encoding="utf-8") == meanwhile

    def test_a_refused_screen_save_tells_where_the_copy_is(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、前の版で開ける写しを置いた後に本体の保存が断られても、断りの文に写しの場所が
        # 出ず、新しい名前へ置いた写しを人が見つけられない（#650 の CodeRabbit の 7 回目の指摘）
        project_file = folder / "作品.sme"
        older = {"format": "sashimono-project", "version": FORMAT_VERSION - 1, "name": "前"}
        project_file.write_text(json.dumps(older), encoding="utf-8")
        human = project_file.with_name(project_file.name + ".bak")
        human.write_text("人の控え", encoding="utf-8")
        window._preferences = replace(window._preferences, backup=False)

        def refused(*_args: Any, **_options: Any) -> None:
            raise OSError(28, "空きが無い")

        monkeypatch.setattr(main_window, "save_project", refused)
        with pytest.raises(OSError, match="空きが無い") as raised:
            window._write_project_file(project_file)
        copies = [path for path in folder.iterdir() if ".pre-upgrade-" in path.name]
        assert len(copies) == 1
        assert copies[0].name in str(raised.value)
        assert human.read_text(encoding="utf-8") == "人の控え"

    def test_a_screen_save_tells_the_old_file_it_could_not_delete(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、画面の保存で置き換えた前の本体（.replaced）を消せずに残した時に黙り、書きかけの
        # 片付けにもかからない物が作品の横に知らないまま溜まる 保存そのものは済ませる（#652 と同じ）
        from sashimono.core.io import folder_pin

        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        window._preferences = replace(window._preferences, backup=False)
        real_unlink = folder_pin.Folder.unlink

        def stuck(self: Any, name: str) -> None:
            if name.endswith(atomic_module.ASIDE_SUFFIX):
                raise PermissionError(13, "消せない", name)
            real_unlink(self, name)

        monkeypatch.setattr(folder_pin.Folder, "unlink", stuck)
        note = window._write_project_file(project_file)
        left = list(folder.glob(f"*{atomic_module.ASIDE_SUFFIX}"))
        assert len(left) == 1
        assert left[0].name in note
        assert json.loads(project_file.read_text(encoding="utf-8"))["version"] == FORMAT_VERSION

    def test_a_screen_save_refused_at_the_last_check_keeps_the_oldest_backup(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、画面の保存が最後の照らしで断られた時に古い世代の控えを先に消しており、断られた
        # 保存のために過去の戻り先だけを失う 置けた保存では 1 本入れ替える（#652 と同じ）
        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        window._preferences = replace(window._preferences, backup=True, backup_generations=1)
        window._back_up(project_file)
        backups = state_root_for(window._preferences) / "backups"

        def generations() -> list[Path]:
            return sorted(path for path in backups.rglob(f"*{SUFFIX}") if path.is_file())

        first = generations()
        assert len(first) == 1
        changed = json.dumps({"format": "sashimono-project", "version": FORMAT_VERSION, "外": 1})
        original = pre_upgrade_module.keep_pre_upgrade_of_approved

        def then_changed(*args: Any, **options: Any) -> Path | None:
            found = original(*args, **options)
            project_file.write_text(changed, encoding="utf-8")
            return found

        with monkeypatch.context() as changing:
            changing.setattr(main_window, "keep_pre_upgrade_of_approved", then_changed)
            with pytest.raises(OSError):
                window._write_project_file(project_file)
        assert set(first) <= set(generations())
        window._write_project_file(project_file)
        assert not set(first) & set(generations())

    def test_a_screen_save_through_a_link_into_another_folder_narrows_the_copy(
        self, window: MainWindow, folder: Path
    ) -> None:
        # 壊れると、画面から別のフォルダを指すリンクの名前のまま版を上げて保存した時に、元の権限の
        # まま写しをリンクの隣へ置き、元のフォルダへ入れない人が前の版の中身を読める Windows は
        # 読める人を絞れないので写しを作らずに止める（#652 #646 と同じ）
        inner = folder / "閉じた所"
        inner.mkdir()
        real = inner / "本物.sme"
        older = {"format": "sashimono-project", "version": FORMAT_VERSION - 1, "name": "前"}
        real.write_text(json.dumps(older), encoding="utf-8")
        link = folder / "作品.sme"
        try:
            link.symlink_to(real)
        except OSError:
            pytest.skip("この機械ではリンクを作れない")
        window._preferences = replace(window._preferences, backup=False)
        copy = folder / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        if sys.platform == "win32":
            with pytest.raises(OSError, match="別のフォルダ"):
                window._write_project_file(link)
            assert not copy.exists()
            assert link.is_symlink()
            return
        real.chmod(0o644)
        window._write_project_file(link)
        assert copy.exists()
        assert stat.S_IMODE(copy.stat().st_mode) & 0o077 == 0
        assert json.loads(copy.read_text(encoding="utf-8")) == older

    def test_a_save_without_a_previous_file_does_not_rotate_backups(
        self, window: MainWindow, folder: Path
    ) -> None:
        """前の作品が無い（控えを作らなかった）保存では、古い控えを入れ替えない

        控えを書いたかを見ずに入れ替えると、新しい控えが無いまま、世代数を超えた古い控えを 1 本
        消す（#652 と同じ）
        """
        from sashimono.core.io.recovery import backup_folder

        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        window._preferences = replace(window._preferences, backup=True, backup_generations=5)
        for _round in range(3):
            window._back_up(project_file)
        shelf = backup_folder(project_file, state_root_for(window._preferences))
        before = sorted(shelf.glob(f"*{SUFFIX}"))
        assert len(before) == 3
        project_file.unlink()
        window._preferences = replace(window._preferences, backup_generations=1)
        window._write_project_file(project_file)
        assert sorted(shelf.glob(f"*{SUFFIX}")) == before

    def test_a_save_through_a_link_rotates_the_shelf_it_wrote_to(
        self, window: MainWindow, folder: Path
    ) -> None:
        """リンクの名前で保存したら、控えを書いた棚（行き先から決めた棚）の古い控えを入れ替える

        置けた後に書く先から棚を決め直すと、本体の保存でリンクがファイルに替わった後の別の棚を
        入れ替え、今回足した棚は詰まらず、足していない棚の古い控えを消す（#652 と同じ）
        """
        from sashimono.core.io.recovery import backup_folder

        root = state_root_for(window._preferences)
        window._preferences = replace(window._preferences, backup=True, backup_generations=5)
        link = folder / "作品.sme"
        # リンクがファイルに替わった後の棚に、世代数を超える控えを置いておく
        save_project(window._document.project, link)
        window._back_up(link)
        window._back_up(link)
        plain_shelf = backup_folder(link, root)
        plain = sorted(plain_shelf.glob(f"*{SUFFIX}"))
        link.unlink()
        real = folder / "本物.sme"
        save_project(window._document.project, real)
        try:
            link.symlink_to(real)
        except OSError as exc:
            pytest.skip(f"リンクを作れない: {exc}")
        window._back_up(link)
        written_shelf = backup_folder(link, root)
        assert written_shelf != plain_shelf
        first = sorted(written_shelf.glob(f"*{SUFFIX}"))
        assert len(first) == 1
        # 控えの後に行き先の中身が変わった（同じ中身なら控えを使い回し、入れ替えが起きない）
        real.write_text(real.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        window._preferences = replace(window._preferences, backup_generations=1)
        window._write_project_file(link)
        assert not link.is_symlink()
        after = sorted(written_shelf.glob(f"*{SUFFIX}"))
        assert len(after) == 1 and after != first
        assert sorted(plain_shelf.glob(f"*{SUFFIX}")) == plain

    def test_refused_screen_saves_do_not_pile_up_backups(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """画面の普通の保存が断られ続けても、同じ中身の控えを積まない（古い世代も消さない）

        入れ替えを置けた後へ回したので、断られるたびに控えを足すと、世代数も容量の上限も効かずに
        置き場が膨らむ（#652 と同じ）
        """
        from sashimono.core.io.recovery import backup_folder

        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        window._preferences = replace(window._preferences, backup=True, backup_generations=5)
        window._back_up(project_file)
        shelf = backup_folder(project_file, state_root_for(window._preferences))
        before = sorted(shelf.glob(f"*{SUFFIX}"))

        def refused(*_args: Any, **_options: Any) -> None:
            raise OSError("断られた")

        with monkeypatch.context() as refusing:
            refusing.setattr(main_window, "save_project", refused)
            for _round in range(3):
                with pytest.raises(OSError):
                    window._write_project_file(project_file)
        assert sorted(shelf.glob(f"*{SUFFIX}")) == before

    def test_a_reused_backup_does_not_rotate_the_generations(
        self, window: MainWindow, folder: Path
    ) -> None:
        """一番新しい控えを使い回した保存では、古い世代を入れ替えない

        使い回しは控えを足していないので、入れ替えると、保存が済んだだけで世代の総数が減る
        （別の窓の設定などで世代数を超えている棚で起きる #652 の CodeRabbit の講評）
        """
        from sashimono.core.io.recovery import backup_folder

        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        window._preferences = replace(window._preferences, backup=True, backup_generations=5)
        base = project_file.read_bytes()
        for extra in (b"\n", b"\n\n"):
            project_file.write_bytes(base + extra)
            window._back_up(project_file)
        project_file.write_bytes(base)
        window._back_up(project_file)
        shelf = backup_folder(project_file, state_root_for(window._preferences))
        before = sorted(shelf.glob(f"*{SUFFIX}"))
        assert len(before) == 3
        window._preferences = replace(window._preferences, backup_generations=1)
        window._write_project_file(project_file)
        assert sorted(shelf.glob(f"*{SUFFIX}")) == before

    def test_a_reused_backup_still_keeps_the_size_limit(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """一番新しい控えを使い回した保存でも、置けた後に容量の上限の整理を行う

        世代の入れ替えと一緒に飛ばすと、ほかの棚や退避で上限を超えていても、使い回しで済む
        保存では整理されない（#652 の CodeRabbit の講評）
        """
        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        window._preferences = replace(window._preferences, backup=True, backup_generations=5)
        window._back_up(project_file)
        calls: list[int] = []

        def counted() -> str:
            calls.append(1)
            return ""

        monkeypatch.setattr(window, "_trim_state", counted)
        window._write_project_file(project_file)
        assert calls

    @pytest.mark.parametrize(
        ("backup", "approved"),
        [(True, False), (False, False), (True, True)],
        ids=["控えを取る設定", "控えを取らない設定", "許した保存"],
    )
    def test_a_save_to_a_new_name_still_keeps_the_size_limit(
        self,
        window: MainWindow,
        folder: Path,
        monkeypatch: pytest.MonkeyPatch,
        backup: bool,
        approved: bool,
    ) -> None:
        """前のファイルが無い名前への保存（控えを作らない保存）でも、置けた後に容量の上限を整理する

        控えの結果が無いからと整理を飛ばすと、退避やほかの棚で上限を超えていても、新しい名前への
        保存のたびに整理されない（#652 の CodeRabbit の講評）
        """
        project_file = folder / "新しい作品.sme"
        window._preferences = replace(window._preferences, backup=backup, backup_generations=5)
        calls: list[int] = []

        def counted() -> str:
            calls.append(1)
            return ""

        monkeypatch.setattr(window, "_trim_state", counted)
        expect = atomic_module.expect_now(project_file) if approved else None
        window._write_project_file(project_file, expect=expect)
        assert project_file.is_file()
        assert calls == [1]

    def test_a_reused_backup_keeps_its_shelf_the_one_to_open(
        self, window: MainWindow, folder: Path, tmp_path: Path
    ) -> None:
        """控えを使い回した棚より、ほかの置き場の棚の控えが新しければ、使い回さずに新しく控える

        使い回した控えは名前の時刻が進まないので、〔バックアップのフォルダを開く〕が直前の保存の
        控えの無い棚を開く（#652 の CodeRabbit の指摘）
        """
        from sashimono.core.io.recovery import (
            backup_before_save,
            backup_folder,
            default_state_root,
            latest_backup_folder,
        )

        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        window._preferences = replace(
            window._preferences,
            backup=True,
            backup_generations=5,
            state_folder=str(tmp_path / "選んだ置き場"),
        )
        chosen = state_root_for(window._preferences)
        default = default_state_root()
        assert chosen != default
        window._back_up(project_file)
        before = project_file.read_bytes()
        # 選んだ置き場へ書けずに既定の置き場へ控えた別の中身が、後から既定の側にある
        project_file.write_bytes(before + b"\n")
        backup_before_save(project_file, default)
        project_file.write_bytes(before)
        window._write_project_file(project_file)
        roots = recovery_roots(window._preferences)
        assert latest_backup_folder(project_file, roots) == backup_folder(project_file, chosen)

    def test_the_shelf_is_the_one_the_backup_was_placed_in(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """控えを置いた直後に棚が同じ場所の別の棚へ替わっても、その棚を整理しない

        棚の身元を置いた後に名前で親から取ると、替えた後の控えの無い棚の身元を覚え、本体を
        置けた後の整理がその棚の古い世代を消す（#652 の CodeRabbit の講評）
        """
        from sashimono.core.io import recovery as recovery_module
        from sashimono.core.io.recovery import backup_folder

        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        window._preferences = replace(window._preferences, backup=True, backup_generations=1)
        shelf = backup_folder(project_file, state_root_for(window._preferences))
        plain_place = recovery_module._place_exclusive
        others: list[Path] = []

        def placed_then_swapped(*args: Any) -> Any:
            placed = plain_place(*args)
            if placed is not None and not others:
                try:
                    shelf.rename(shelf.with_name(shelf.name + "-退けた"))
                except PermissionError as exc:
                    pytest.skip(f"控えを置いた手を持つ間は棚を移せない: {exc}")
                shelf.mkdir()
                for number in range(2):
                    other = shelf / f"20200101-000000-00000{number}-000{SUFFIX}"
                    other.write_text("別の棚の世代", encoding="utf-8")
                    others.append(other)
            return placed

        monkeypatch.setattr(recovery_module, "_place_exclusive", placed_then_swapped)
        window._write_project_file(project_file)
        assert others and all(other.exists() for other in others)

    def test_a_shelf_swapped_during_the_save_is_not_trimmed(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """控えを書いてから本体を置くまでに棚が同じ場所の別の棚へ替わったら、その棚を整理しない

        照らさずに整理すると、今回の控えが無い棚の古い世代を消す（#652 と同じ）
        """
        from sashimono.core.io.recovery import backup_folder

        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        window._preferences = replace(window._preferences, backup=True, backup_generations=1)
        shelf = backup_folder(project_file, state_root_for(window._preferences))
        real_save = save_project
        others: list[Path] = []

        def swapping(*args: Any, **options: Any) -> None:
            shelf.rename(shelf.with_name(shelf.name + "-退けた"))
            shelf.mkdir()
            for number in range(2):
                other = shelf / f"20200101-000000-00000{number}-000{SUFFIX}"
                other.write_text("別の棚の世代", encoding="utf-8")
                others.append(other)
            real_save(*args, **options)

        monkeypatch.setattr(main_window, "save_project", swapping)
        window._write_project_file(project_file)
        assert others and all(other.exists() for other in others)

    def test_a_screen_save_does_not_tidy_the_projects_kept_beside(
        self, window: MainWindow, folder: Path
    ) -> None:
        # 壊れると、手動の保存も作品の隣に残した前の作品を世代数で片付け、世代の控えに失敗して
        # 残した唯一の写しまで消しうる（#650 の CodeRabbit の 6 回目の講評）
        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        # AI の保存などで退けて残した前の作品
        save_project(
            window._document.project, project_file, expect=replace(expect_now(project_file), keep=5)
        )
        kept = sorted(path.name for path in folder.iterdir() if ".before-" in path.name)
        assert len(kept) == 1
        window._preferences = replace(window._preferences, backup=True, backup_generations=1)
        for _ in range(2):
            window._write_project_file(project_file)
        assert sorted(path.name for path in folder.iterdir() if ".before-" in path.name) == kept

    def test_a_screen_save_stops_when_another_window_wrote_after_the_check(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、写しが要らないと判定した後に別の窓が同じ作品を書き直しても、身元を照らさずに
        # 置き換える（#650 の CodeRabbit の 5 回目の指摘）
        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        window._preferences = replace(window._preferences, backup=False)
        real = pre_upgrade_module.keep_pre_upgrade_of_approved
        meanwhile = json.dumps(
            {"format": "sashimono-project", "version": FORMAT_VERSION - 1, "name": "別の窓"}
        )

        def then_written(*args: Any, **options: Any) -> Path | None:
            copy = real(*args, **options)
            assert copy is None
            project_file.write_text(meanwhile, encoding="utf-8")
            return copy

        monkeypatch.setattr(main_window, "keep_pre_upgrade_of_approved", then_written)
        with pytest.raises(OSError):
            window._write_project_file(project_file)
        assert project_file.read_text(encoding="utf-8") == meanwhile

    def test_a_screen_save_stops_when_another_window_wrote_after_the_copy(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、写しを取った後に別の窓が同じ作品を古い形式のまま書き直しても気付かず、新しい
        # 形式で置き換える 写しは書き直す前の中身なので、前の版で開ける最後の中身を失う
        # （#650 の CodeRabbit の指摘） 写しを取った身元と照らして、変わっていれば止める
        project_file = folder / "作品.sme"
        old_format = json.dumps({"format": "sashimono-project", "version": FORMAT_VERSION - 1})
        project_file.write_text(old_format, encoding="utf-8")
        window._preferences = replace(window._preferences, backup=False)
        real = pre_upgrade_module.keep_pre_upgrade_of_approved
        meanwhile = json.dumps(
            {"format": "sashimono-project", "version": FORMAT_VERSION - 1, "name": "別の窓"}
        )

        def then_written(*args: Any, **options: Any) -> Path | None:
            copy = real(*args, **options)
            project_file.write_text(meanwhile, encoding="utf-8")
            return copy

        monkeypatch.setattr(main_window, "keep_pre_upgrade_of_approved", then_written)
        with pytest.raises(OSError):
            window._write_project_file(project_file)
        assert project_file.read_text(encoding="utf-8") == meanwhile

    @HELD_WRITES
    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX の権限の話")
    def test_the_generation_backup_keeps_the_projects_mode(
        self, window: MainWindow, folder: Path
    ) -> None:
        # 壊れると、AI の保存の世代の控えが、作品の権限（0440）ではなく、使い捨ての写しに足した
        # 権限（0640）で残る（PR #640 の CodeRabbit の指摘）
        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        project_file.chmod(0o440)
        window._preferences = replace(window._preferences, backup=True, backup_generations=3)
        _asked, box = _drive(window, _operation("save_project"), {})
        assert box.get("error") is None
        backups = state_root_for(window._preferences) / "backups"
        made = [path for path in backups.rglob("*") if path.is_file()]
        assert made
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o440 for path in made)

    @HELD_WRITES
    def test_a_kept_project_that_cannot_be_recorded_is_told(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、残した前の作品をアプリの物として覚えられず、片付けで消さないまま溜まるのに
        # 保存の知らせで黙る 保存は済んでいるので止めない（PR #640 の CodeRabbit の指摘）
        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        monkeypatch.setattr(atomic_module, "_remember_kept", lambda *_args: False)
        _asked, box = _drive(window, _operation("save_project"), {})
        assert box.get("error") is None
        assert "覚えられなかった" in window.statusBar().currentMessage()

    @HELD_WRITES
    def test_a_save_that_cannot_keep_the_copy_for_older_versions_is_refused(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、前の版で開ける写しを作れないのに新しい形式で上書きし、前の版へ戻した人が
        # 作品を開けない 同じ保存を繰り返しても新しい形式からは写しが作られない
        # （PR #638 の CodeRabbit の指摘）
        project_file = folder / "作品.sme"
        old_format = json.dumps({"format": "sashimono-project", "version": FORMAT_VERSION - 1})
        project_file.write_text(old_format, encoding="utf-8")

        def cannot_copy(*args: Any, **options: Any) -> os.stat_result:
            raise PermissionError(13, "書けない")

        monkeypatch.setattr(pre_upgrade_module, "copy_atomic", cannot_copy)
        _asked, box = _drive(window, _operation("save_project"), {})
        assert isinstance(box.get("error"), ToolError)
        assert project_file.read_text(encoding="utf-8") == old_format

    @HELD_WRITES
    def test_a_save_whose_format_cannot_be_read_is_refused(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、読めない作品を「古くない」と読み、前の版で開ける写しを取らずに古い形式の
        # 作品を上書きしうる（PR #638 の CodeRabbit の指摘）
        project_file = folder / "作品.sme"
        old_format = json.dumps({"format": "sashimono-project", "version": FORMAT_VERSION - 1})
        project_file.write_text(old_format, encoding="utf-8")

        def cannot_read(*args: Any, **options: Any) -> None:
            raise PermissionError(13, "読めない")

        monkeypatch.setattr(pre_upgrade_module, "copy_out_of_folder", cannot_read)
        _asked, box = _drive(window, _operation("save_project"), {})
        error = box.get("error")
        assert isinstance(error, ToolError)
        assert "形式" in str(error)
        assert project_file.read_text(encoding="utf-8") == old_format

    @HELD_WRITES
    def test_an_existing_copy_for_older_versions_is_never_overwritten(
        self, window: MainWindow, folder: Path
    ) -> None:
        # 壊れると、前の写し（.bak）を退けて戻す間に、ほかの書き手が置いた写しと競り合って
        # 潰す 自分が作っていない物は上書きも削除もせず、新しい名前で写しを置く
        # （PR #638 の CodeRabbit の指摘）
        project_file = folder / "作品.sme"
        old_format = json.dumps({"format": "sashimono-project", "version": FORMAT_VERSION - 1})
        project_file.write_text(old_format, encoding="utf-8")
        pre_upgrade_copy = folder / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        pre_upgrade_copy.write_text("前の控え", encoding="utf-8")
        _asked, box = _drive(window, _operation("save_project"), {})
        assert box.get("error") is None
        assert pre_upgrade_copy.read_text(encoding="utf-8") == "前の控え"
        copies = folder.glob("作品.pre-upgrade-*.sme")
        beside = [item.read_text(encoding="utf-8") for item in copies]
        assert old_format in beside
        assert not list(folder.glob("*.previous"))

    @HELD_WRITES
    def test_the_copy_beside_survives_later_saves(self, window: MainWindow, folder: Path) -> None:
        # 壊れると、.bak が埋まっていて別の名前に置いた前の版で開ける写しが、今の形式での上書きを
        # 続けるうちに世代として片付き、前の版で開ける最後の写しを失う（次の保存は本体がもう今の
        # 形式なので写しを作り直さない PR #638 の CodeRabbit の指摘）
        window._preferences = replace(window._preferences, backup_generations=1)
        project_file = folder / "作品.sme"
        old_format = json.dumps({"format": "sashimono-project", "version": FORMAT_VERSION - 1})
        project_file.write_text(old_format, encoding="utf-8")
        (folder / f"作品.sme{PRE_UPGRADE_SUFFIX}").write_text("前の控え", encoding="utf-8")
        for _round in range(3):
            _asked, box = _drive(window, _operation("save_project"), {})
            assert box.get("error") is None
        copies = folder.glob("作品.pre-upgrade-*.sme")
        beside = [item.read_text(encoding="utf-8") for item in copies]
        assert beside == [old_format]

    @HELD_WRITES
    def test_a_refused_body_leaves_the_new_copy_for_older_versions(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、本体の保存が断られたときに写しを戻そうとして、ほかの書き手の物と競り合う
        # 写しは変わっていない本体の写しなので、残して害は無い
        project_file = folder / "作品.sme"
        old_format = json.dumps({"format": "sashimono-project", "version": FORMAT_VERSION - 1})
        project_file.write_text(old_format, encoding="utf-8")
        pre_upgrade_copy = folder / f"作品.sme{PRE_UPGRADE_SUFFIX}"

        def refuse(project: Project, path: Path, **options: Any) -> None:
            raise OSError(5, "断った", str(path))

        monkeypatch.setattr(main_window, "save_project", refuse)
        _asked, box = _drive(window, _operation("save_project"), {})
        error = box.get("error")
        assert isinstance(error, ToolError)
        assert project_file.read_text(encoding="utf-8") == old_format
        assert pre_upgrade_copy.read_text(encoding="utf-8") == old_format
        # 断られても、写しをどこに置いたかを知らせる
        assert pre_upgrade_copy.name in str(error)
        # 繰り返し断られても、同じ中身の写しは増えない
        _asked, box = _drive(window, _operation("save_project"), {})
        assert isinstance(box.get("error"), ToolError)
        assert sorted(item.name for item in folder.iterdir()) == sorted(
            [project_file.name, pre_upgrade_copy.name]
        )

    def test_a_copy_tidied_away_during_the_save_is_not_announced(self, tmp_path: Path) -> None:
        # 壊れると、世代の数が 1 のときに本体を置く片付けで消えた写しの名前を、残っているかの
        # ように知らせる（PR #638 の CodeRabbit の指摘）
        path = tmp_path / "作品.sme"
        path.write_text("{}", encoding="utf-8")
        gone = tmp_path / "作品.before-20261015-101500-123456-000.sme"
        assert main_window._copy_note(path, gone) == ""
        gone.write_text("{}", encoding="utf-8")
        assert gone.name in main_window._copy_note(path, gone)
        # .bak に置いたときは知らせない（いつもの場所）
        assert main_window._copy_note(path, tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}") == ""

    def test_a_refused_save_leaves_the_backups_and_the_pre_upgrade_copy_alone(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、最後の照らし合わせの後に外のアプリが古い形式の作品を書き換えたとき、
        # 保存そのものは断られても、許していない中身から控え（.bak と世代のバックアップ）を
        # 作り、前の控えと古い世代を失う（Codex の P2）
        project_file = folder / "作品.sme"
        old_format = json.dumps({"format": "sashimono-project", "version": FORMAT_VERSION - 1})
        project_file.write_text(old_format, encoding="utf-8")
        pre_upgrade = folder / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        pre_upgrade.write_text("前の控え", encoding="utf-8")
        window._back_up(project_file)
        backups = state_root_for(window._preferences) / "backups"

        def snapshot() -> dict[str, bytes]:
            return {str(path): path.read_bytes() for path in backups.rglob("*") if path.is_file()}

        before = snapshot()
        assert before
        real_pin = safety.pinned_place

        @contextlib.contextmanager
        def change_then_pin(host: Any, raw: str) -> Iterator[Path]:
            # 照らし合わせが済み、書く処理へ入る所で、外のアプリが古い形式のまま書き換えた
            outside = json.dumps(
                {
                    "format": "sashimono-project",
                    "version": FORMAT_VERSION - 1,
                    "外": "許していない",
                },
                ensure_ascii=False,
            )
            project_file.write_text(outside, encoding="utf-8")
            with real_pin(host, raw) as path:
                yield path

        monkeypatch.setattr(operations, "pinned_place", change_then_pin)
        _asked, box = _drive(window, _operation("save_project"), {})
        assert isinstance(box.get("error"), ToolError)
        assert "許していない" in project_file.read_text(encoding="utf-8")
        assert pre_upgrade.read_text(encoding="utf-8") == "前の控え"
        assert snapshot() == before

    def test_a_save_as_name_that_appears_while_writing_is_kept(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、名前を付けて保存の途中（作品を書く間）に現れた同じ名前のファイルを潰す
        target = folder / "第二稿.sme"
        real = save_project

        def appear_then_save(project: Project, path: Path, **options: Any) -> None:
            if path == target.resolve():
                target.write_text("other app", encoding="utf-8")
            real(project, path, **options)

        monkeypatch.setattr(main_window, "save_project", appear_then_save)
        _asked, box = _drive(window, _operation("save_project_as"), {"path": str(target)})
        assert isinstance(box.get("error"), ToolError)
        assert target.read_text(encoding="utf-8") == "other app"

    def test_a_subtitle_name_that_appears_while_writing_is_kept(
        self,
        qt_application: QApplication,
        folder: Path,
        video_media: MediaItem,
        transcript: Transcript,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 壊れると、字幕を並べている間に現れた同じ名前のファイルを潰す
        del qt_application
        target = folder / "字幕.srt"
        real = project_timeline

        def appear_then_list(project: Project) -> Any:
            target.write_text("other app", encoding="utf-8")
            return real(project)

        window = _open(make_loaded(video_media, transcript), folder)
        try:
            # 字幕の書き出し（save_subtitles）が字幕を並べる所で名前を現す 確かめの中身を
            # 作る所（道具の側）は別の並べ方なので、許したときには名前は無い
            monkeypatch.setattr(subtitles_module, "project_timeline", appear_then_list)
            _asked, box = _drive(window, _operation("export_subtitles"), {"path": str(target)})
            assert isinstance(box.get("error"), ToolError)
            assert target.read_text(encoding="utf-8") == "other app"
        finally:
            window.close()
            window.deleteLater()

    @pytest.mark.usefixtures("gpu")
    def test_a_snapshot_name_that_appears_while_drawing_is_kept(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、絵を描いている間に現れた同じ名前のファイルを潰す
        target = folder / "表紙.png"
        real = window.snapshot_image

        def appear_then_draw(frame: int | None = None) -> QImage:
            target.write_bytes(b"other app")
            return real(frame)

        monkeypatch.setattr(window, "snapshot_image", appear_then_draw)
        _asked, box = _drive(window, _operation("save_snapshot"), {"path": str(target)})
        assert isinstance(box.get("error"), ToolError)
        assert target.read_bytes() == b"other app"

    def test_a_save_by_another_window_after_the_backup_is_not_replaced(
        self, window: MainWindow, folder: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """画面の普通の保存で、控えを取った後に別の窓が同じ作品を保存していたら置き換えない

        控えを取った作品の身元を本体の置き換えに渡さないと、控えに無い最新の版を黙って置き換え、
        置き換えた版への戻り先が残らない（PR #646 の CodeRabbit の講評）
        """
        project_file = folder / "作品.sme"
        save_project(window._document.project, project_file)
        window._preferences = replace(window._preferences, backup=True)
        other = folder / "別の窓.sme"
        save_project(window._document.project, other)
        newest = other.read_bytes().replace(b"{", '{"marker": "別の窓",'.encode(), 1)
        real = window._back_up_before

        def then_another_window(*args: Any, **options: Any) -> str:
            note = real(*args, **options)
            # 別の窓の保存（新しいファイルを置いて名前を替える）
            other.write_bytes(newest)
            other.replace(project_file)
            return note

        monkeypatch.setattr(window, "_back_up_before", then_another_window)
        with pytest.raises(OSError):
            window._write_project_file(project_file)
        assert project_file.read_bytes() == newest
        # 隣に退けた物を残さない
        assert sorted(item.name for item in folder.iterdir()) == ["作品.sme"]


@HELD_WRITES
class TestStoppingWhilePlacing:
    """書き出し先へ置き始めた後の中止は断る（#327 CodeRabbit の指摘）

    画面のスレッドの様子（rendering か placing か）は、ワーカーの知らせが届いてから変わる
    その間に止めると、止めると答えたのに置き換えはそのまま終わり、前のファイルが消える
    """

    def test_a_stop_after_placing_began_is_refused_and_the_file_is_placed(
        self, qt_application: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、AI は「止めています」を受け取るのに、書き出し先の前のファイルが置き換わる
        del qt_application
        entered = threading.Event()
        release = threading.Event()

        def fake_export(project: Project, settings: ExportSettings, **_options: Any) -> Path:
            settings.path.write_bytes(b"new video")
            return settings.path

        def held_copy(source: Path, path: Path, **options: Any) -> os.stat_result:
            entered.set()
            release.wait(GUARD_SECONDS)
            return copy_atomic(source, path, **options)

        monkeypatch.setattr(ai_export, "run_export", fake_export)
        monkeypatch.setattr(ai_export, "copy_atomic", held_copy)
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"previous")
        job = ai_export.AssistantExport()
        try:
            job.start(
                _small_project(),
                ExportSettings(path=target),
                lambda: target.resolve(),
            )
            # 画面のイベントは回さない 置き始めた知らせがまだ画面へ届いていない所を作る
            assert entered.wait(GUARD_SECONDS)
            assert job.status()["state"] == "rendering"
            assert job.cancel() is False
            release.set()
            _wait_until(lambda: job.status()["state"] not in EXPORT_RUNNING)
            assert job.status()["state"] == "done"
            assert "止めています" not in str(job.status()["message"])
            assert target.read_bytes() == b"new video"
        finally:
            release.set()
            job.shutdown()
            job.deleteLater()


def _slow_export(monkeypatch: pytest.MonkeyPatch) -> None:
    """本物の書き出しを、1 コマごとに少し待たせる 止める前に終わってしまわないように"""
    real = export_project

    def slow(project: Project, settings: ExportSettings, **options: Any) -> Path:
        should_cancel = options["should_cancel"]

        def gated() -> bool:
            time.sleep(0.02)
            return bool(should_cancel())

        return real(project, settings, progress=options["progress"], should_cancel=gated)

    monkeypatch.setattr(ai_export, "run_export", slow)


@pytest.mark.usefixtures("gpu")
@HELD_WRITES
class TestPlacingIsGuarded:
    def test_the_folder_cannot_be_swapped_while_the_video_is_placed(
        self,
        window: MainWindow,
        folder: Path,
        tmp_path: Path,
        libx264: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 壊れると、書き出し先へ置く直前にフォルダをリンクへ差し替えられ、確かめていない所へ書く
        outside = tmp_path / "外"
        outside.mkdir()
        refused: list[str] = []
        real_copy = copy_atomic

        def swap_then_copy(source: Path, path: Path, **options: Any) -> os.stat_result:
            try:
                folder.rename(tmp_path / "退けた")
            except OSError as exc:
                refused.append(str(exc))
            else:
                folder.symlink_to(outside, target_is_directory=True)
            return real_copy(source, path, **options)

        monkeypatch.setattr(ai_export, "copy_atomic", swap_then_copy)
        _asked, box = _drive(
            window,
            _operation("export_video"),
            {"path": "完成.mp4", "codec": libx264, "wait_seconds": 120},
        )
        result = box.get("result")
        assert isinstance(result, dict)
        assert list(outside.iterdir()) == []
        if sys.platform == "win32":
            # 持っている間はフォルダの名前を変えられない 書き出しは作品のフォルダへ届く
            assert refused
            assert result["state"] == "done"
            assert (folder / "完成.mp4").exists()
        else:
            assert result["state"] == "failed"

    def test_a_hard_link_to_an_original_made_during_the_export_is_not_replaced(
        self,
        qt_application: QApplication,
        folder: Path,
        video_media: MediaItem,
        libx264: str,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        # 壊れると、書いている数分の間に書き出し先を元の素材へのハードリンクにされ、素材の
        # 名前の 1 つが書き出しに置き換わる（書き出しの出力が素材と同じ実体になる）
        del qt_application
        original = folder.parent / "素材置き場" / "素材.mp4"
        original.parent.mkdir()
        original.write_bytes(b"original")
        media = replace(video_media, path=original)
        target = folder / "完成.mp4"
        # 作れるかを先に試す 書き出しのスレッドの中で飛ばすと、飛ばしではなく失敗に見える
        probe = folder.parent / "試し"
        try:
            os.link(original, probe)
        except OSError as exc:
            pytest.skip(f"ハードリンクを作れない: {exc}")
        probe.unlink()
        real = export_project

        def export_then_link(project: Project, settings: ExportSettings, **options: Any) -> Path:
            # 子へ回すかの指定と範囲の見張りは書き出しそのもの（export_project）には無い
            options.pop("separate_process", None)
            options.pop("guard", None)
            written = real(project, settings, **options)
            os.link(original, target)
            return written

        monkeypatch.setattr(ai_export, "run_export", export_then_link)
        window = _open(_small_project(media=(media,)), folder)
        try:
            _asked, box = _drive(
                window,
                _operation("export_video"),
                {"path": str(target), "codec": libx264, "wait_seconds": 120},
            )
            result = box.get("result")
            assert isinstance(result, dict)
            assert result["state"] == "failed"
            assert "元の素材" in str(result["message"])
            assert original.read_bytes() == b"original"
            assert target.read_bytes() == b"original"
            assert _scratch_files() == []
        finally:
            window.close()
            window.deleteLater()


class TestTheMatchedBitrate:
    """素材に合わせたビットレートは書き出すスレッドで求める（PR #451 の CodeRabbit の指摘）"""

    def _settings(self, tmp_path: Path) -> ExportSettings:
        return ExportSettings(path=tmp_path / "a.mp4", video_bitrate=20_000_000)

    # 壊れると、素材に合わせると決めた人の AI の書き出しが、いつも上限の大きさになる
    def test_the_worker_lowers_the_bitrate_to_the_material(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from sashimono.engine.encode import choices

        monkeypatch.setattr(choices, "matched_bitrate_mbps", lambda *_a, **_k: 6)
        worker = ai_export._Worker(Project.create(), self._settings(tmp_path), Path, None, True)
        matched = worker._matched(self._settings(tmp_path))
        assert matched is not None
        assert matched.video_bitrate == 6_000_000

    def test_an_unreadable_material_keeps_the_cap(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """読めなくても書き出しは止めない 上限で出す"""
        from sashimono.engine.encode import choices

        def unreadable(*_args: object, **_kwargs: object) -> int:
            raise OSError("応えない共有")

        monkeypatch.setattr(choices, "matched_bitrate_mbps", unreadable)
        worker = ai_export._Worker(Project.create(), self._settings(tmp_path), Path, None, True)
        matched = worker._matched(self._settings(tmp_path))
        assert matched is not None
        assert matched.video_bitrate == 20_000_000

    def test_the_matched_bitrate_reaches_the_export(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """求めた値を書き出しへ渡す 壊れると、求めても上限の大きさで書き出す（CodeRabbit）"""
        from sashimono.engine.encode import choices

        monkeypatch.setattr(choices, "matched_bitrate_mbps", lambda *_a, **_k: 6)
        used: list[ExportSettings] = []

        def export(_project: Project, settings: ExportSettings, **_kwargs: object) -> None:
            used.append(settings)
            raise ExportError("ここで止める")

        monkeypatch.setattr(ai_export, "run_export", export)
        worker = ai_export._Worker(Project.create(), self._settings(tmp_path), Path, None, True)
        worker._export(tmp_path / "scratch.mp4")
        assert [s.video_bitrate for s in used] == [6_000_000]

    def test_a_stuck_estimate_can_be_cancelled(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """応えない共有で止まった見積もりを待たずに中止する

        壊れると、中止しても書き出しが「書いている」のまま終わらず、アプリを閉じても待ち続ける
        """
        from sashimono.engine.encode import choices

        release = threading.Event()
        started = threading.Event()

        def stuck(*_args: object, **_kwargs: object) -> int:
            started.set()
            release.wait(10)
            return 6

        monkeypatch.setattr(choices, "matched_bitrate_mbps", stuck)
        worker = ai_export._Worker(Project.create(), self._settings(tmp_path), Path, None, True)
        cancelled: list[bool] = []
        # 書き出しのスレッドから出る知らせを、ここでそのまま受ける（画面のスレッドの順番を待たない）
        worker.cancelled.connect(lambda: cancelled.append(True), Qt.ConnectionType.DirectConnection)
        runner = threading.Thread(target=worker._export, args=(tmp_path / "scratch.mp4",))
        runner.start()
        try:
            assert started.wait(5)
            assert worker.cancel()
            runner.join(5)
            assert not runner.is_alive()
            assert cancelled == [True]
        finally:
            release.set()

    def test_full_slots_keep_the_cap(self, tmp_path: Path) -> None:
        """止まった見積もりが枠を埋めていたら、待たずに上限で書く

        壊れると、止まったスレッドが書き出すたびに増えるか、次の書き出しが始まらない
        """
        slots = ai_export._ESTIMATE_SLOTS
        held = 0
        while slots.acquire(blocking=False):
            held += 1
        try:
            worker = ai_export._Worker(Project.create(), self._settings(tmp_path), Path, None, True)
            matched = worker._matched(self._settings(tmp_path))
            assert matched is not None
            assert matched.video_bitrate == 20_000_000
        finally:
            for _ in range(held):
                slots.release()

    # 壊れると、AI が決めた数や決め打ちの設定を、書き出すスレッドで黙って下げる
    def test_a_fixed_bitrate_is_kept(self, tmp_path: Path) -> None:
        worker = ai_export._Worker(Project.create(), self._settings(tmp_path), Path, None)
        matched = worker._matched(self._settings(tmp_path))
        assert matched is not None
        assert matched.video_bitrate == 20_000_000


class TestTheScopeBeforeCopying:
    """外の AI の書き出しは、エンジンが仕上げた後に画面の側が書き出し先へ写す 写す前にも、外の AI に
    使わせる場所が狭まっていないかを見る（#654 の CodeRabbit の講評）
    """

    def test_an_export_is_not_copied_when_the_scope_narrows_after_it_is_made(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、エンジンが仕上げた後に本人が場所を取り消しても、取り消した素材を含む動画を
        # 書き出し先へ写す
        from sashimono.core.model_scope import ModelScope, set_scope_source
        from sashimono.engine.encode import export_job
        from tests.engine.test_model_access import _TRIANGLE, _outside_model_project

        shared = tmp_path / "共有"
        shared.mkdir()
        obj = shared / "形.obj"
        obj.write_text(f"{_TRIANGLE}f 1 2 3\n", encoding="utf-8")
        current = [ModelScope(folders=((str(shared), "効果音"),), ai_categories=("効果音",))]

        def fake(_job: object, kwargs: dict[str, Any], **_options: Any) -> Any:
            written = kwargs["settings"].path
            written.write_bytes(b"made")
            return export_job.ExportOutcome(path=str(written), notes=(), cancelled=False)

        real = export_job.export_anywhere

        def made_then_narrowed(*args: Any, **options: Any) -> Path:
            written = real(*args, **options)
            # エンジンが仕上げた後、画面の側が写す前に、本人が場所を取り消した
            current[0] = ModelScope(project_folder=str(tmp_path / "作品"))
            return written

        monkeypatch.setattr(export_job, "run_in_process", fake)
        monkeypatch.setattr(ai_export, "run_export", made_then_narrowed)
        target = tmp_path / "出力.mp4"
        worker = ai_export._Worker(
            _outside_model_project(obj),
            ExportSettings(path=target, video_codec="libx264"),
            lambda: target,
            separate_process=True,
        )
        failed: list[object] = []
        finished: list[str] = []
        worker.failed.connect(failed.append)
        worker.finished.connect(finished.append)
        scratch = tmp_path / "仮.mp4"
        scratch.write_bytes(b"")
        set_scope_source(lambda: current[0])
        try:
            worker._export(scratch)
        finally:
            set_scope_source(None)
        assert finished == []
        assert len(failed) == 1 and "狭まった" in str(failed[0])
        assert not target.exists()
