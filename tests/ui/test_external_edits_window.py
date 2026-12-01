"""外の AI の編集を本物の窓で確かめる（#560）

外から足した編集が、人の〔元に戻す〕1 回で戻り、メニューの「元に戻す: 〜」に出し所が出ること
段の中で断った編集を戻したとき、タイムラインも文書に追い付くこと
"""

from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

from sashimono.ai.outbound import ASKED, SendChoice
from sashimono.ai.remote import ExternalBridge, RemoteService
from sashimono.ai.remote_clients import Session
from sashimono.core.commands import AddClip, AddTrack
from sashimono.core.model import Clip, MediaItem, Project, ProjectSettings, Track, TrackKind
from sashimono.core.timebase import FrameRate
from sashimono.ui.main_window import MainWindow
from tests.ai.remote_clients_helpers import AllowingBook
from tests.waiting import wait_until


def _small_project() -> Project:
    track = Track(TrackKind.VIDEO, "V1")
    project = Project.create(ProjectSettings(width=320, height=240, frame_rate=FrameRate(30)))
    project = AddTrack(track).apply(project)
    return AddClip(track.id, Clip(timeline_start=0, duration=90)).apply(project)


@pytest.fixture
def window(qt_application: QApplication) -> Iterator[MainWindow]:
    del qt_application
    created = MainWindow(_small_project(), confirm_unsaved=False)
    yield created
    created.close()
    created.deleteLater()


def _from_outside(window: MainWindow, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """外の AI と同じ受け口で 1 つ呼ぶ 画面のスレッド（この試験のスレッド）で仕事を拾う"""
    bridge = ExternalBridge(window)
    bridge.auto_approve = True
    bridge.set_send_choices(dict.fromkeys(ASKED, SendChoice.ALLOW))
    clients = AllowingBook()
    service = RemoteService(bridge.invoke, clients=clients)
    client = {"name": "codex", "version": "1", "pid": 3}
    session = clients.hello(client)
    assert isinstance(session, Session)
    box: dict[str, Any] = {}
    done = threading.Event()

    def call() -> None:
        try:
            box["answer"] = service.handle(
                {
                    "method": "tools/call",
                    "params": {
                        "name": tool,
                        "arguments": arguments,
                        "client": client,
                        "session": session.token,
                    },
                }
            )
        finally:
            done.set()

    threading.Thread(target=call, daemon=True).start()

    def step() -> None:
        # 画面のスレッドの代わり ブリッジの仕事と画面の出来事を拾う
        bridge.pump()
        QApplication.processEvents()

    wait_until(done.is_set, "外の呼び出しの答え", step=step)
    answer: dict[str, Any] = box["answer"]
    return answer


def _clips(window: MainWindow) -> int:
    return sum(len(track.clips) for track in window._timeline.project.timeline.tracks)


def test_an_outside_edit_is_one_undo_step_named_after_the_caller(window: MainWindow) -> None:
    """編集画面のコマンドの段の印（AI）と外の段が食い違うと、1 つの頼みが 2 段に割れ、出し所の
    名前の無い段が残る 人の〔元に戻す〕で戻らないと、外の AI に任せた結果を直せない
    """
    before = _clips(window)
    answer = _from_outside(window, "add_text", {"text": "外から", "at_frame": 0})
    assert answer["result"]["isError"] is False, answer
    assert _clips(window) == before + 1
    assert window._undo_action.text().startswith("元に戻す: 〔外の AI codex〕")
    window.undo()
    assert _clips(window) == before
    assert window.document.history_labels == ()


def test_a_refused_edit_inside_the_step_leaves_the_screen_matching(
    window: MainWindow, tmp_path: Path, video_media: MediaItem
) -> None:
    """段の中で断った編集を文書だけで戻すと、タイムラインに置いたはずのクリップが残って見える"""
    window._path = tmp_path / "作品.sme"
    inside = tmp_path / "素材.mp4"
    inside.write_bytes(b"x")
    before = _clips(window)

    def elsewhere(path: Path) -> MediaItem:
        # 道具が範囲の外の場所を作品に入れた形 引数は範囲の中
        return replace(video_media, path=tmp_path.parent / "外の素材.mp4")

    window.probe = elsewhere  # type: ignore[method-assign]
    answer = _from_outside(window, "import_media", {"paths": [str(inside)]})
    assert answer["result"]["isError"] is True
    assert "外のファイルは使えません" in answer["result"]["content"][0]["text"]
    assert _clips(window) == before
    assert window.document.history_labels == ()
    # 断った編集はやり直しにも残らない 残すと Ctrl+Y で確かめを通らずに戻り、メニューも
    # その名前を出す（PR #566 の Codex の指摘）
    assert not window.document.can_redo
    assert not window._redo_action.isEnabled()
    assert window._redo_action.text() == "やり直す"
