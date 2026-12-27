"""AI が開いた作品の欄の Lua を止めておく（#594 PR #649 の 40・41 回目のレビュー）

人が AI の開く操作で確かめるのは開く場所だけで、中の欄の Lua を走らせる事ではない
止めないと、AI の欄の Lua を許していない人の所でも、AI が選んだ作品の欄の Lua が画面の画素を
読み始める 止める値は作品が持つ（保存はしない）
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QFileDialog

from sashimono.compat.aviutl.catalog import field_lua_allowed, set_field_lua_allowed
from sashimono.core.commands import AddTrack
from sashimono.core.io import RecoveryEntry
from sashimono.core.io.locks import hold_new, others_holding
from sashimono.core.io.recovery import (
    RecoverySession,
    find_orphans,
    project_presence_dir,
)
from sashimono.core.io.serialize import load_project, save_project
from sashimono.core.model import Project, Track, TrackKind
from sashimono.ui.main_window import MainWindow
from sashimono.ui.recovery_dialog import RecoveryDialog
from sashimono.ui.workspace import Preferences


@pytest.fixture
def window(qt_application: QApplication) -> Iterator[MainWindow]:
    del qt_application
    created = MainWindow(None, confirm_unsaved=False)
    yield created
    created.close()
    created.deleteLater()
    # 許す設定はプロセスの値なので、後の試験へ持ち越さない
    set_field_lua_allowed(False)


@pytest.fixture
def saved(tmp_path: Path) -> Path:
    path = tmp_path / "作品.sme"
    save_project(Project.create(name="開く"), path)
    return path


def _person_opens(window: MainWindow, path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    window._mark_saved()
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_a, **_k: (str(path), ""))
    window.open_project()


def _refreshes(window: MainWindow, monkeypatch: pytest.MonkeyPatch) -> list[None]:
    seen: list[None] = []
    original = window._preview.refresh_all

    def counted() -> None:
        seen.append(None)
        original()

    monkeypatch.setattr(window._preview, "refresh_all", counted)
    return seen


def test_a_project_the_ai_opened_holds_its_field_lua(
    window: MainWindow, saved: Path, tmp_path: Path
) -> None:
    """許す設定が切の時に AI が開いた作品は、欄の Lua を止めて開く 止める値は保存しない

    止めないと、開いた所の 1 枚から AI が選んだ作品の欄の Lua が走る 保存すると、人が
    開き直しても止まったままになる
    """
    window.open_project_file(saved)
    assert window.document.project.field_lua_held
    copy = tmp_path / "写し.sme"
    save_project(window.document.project, copy)
    assert not load_project(copy).field_lua_held


def test_a_person_opening_again_runs_the_field_lua(
    window: MainWindow, saved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """人が〔開く…〕で開き直せば、欄の Lua は人の作品として走る

    止めたままだと、人が自分で開いた作品の欄の Lua まで走らない
    """
    window.open_project_file(saved)
    _person_opens(window, saved, monkeypatch)
    assert not window.document.project.field_lua_held


def test_reopening_the_same_file_draws_the_preview_again(
    window: MainWindow, saved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """止める値が替わる開き直し（AI が開く・人が同じファイルを開き直す）は、プレビューの
    控えのコマを描き直す（PR #649 の 41 回目のレビュー）

    止める値はクリップの差分に出ないので、同じ中身の作品へ替えると控えのコマが前の値で
    描いたまま残り、人が開き直しても止めた絵を出し続ける
    """
    seen = _refreshes(window, monkeypatch)
    window.open_project_file(saved)
    assert len(seen) == 1
    _person_opens(window, saved, monkeypatch)
    assert len(seen) == 2


def test_a_refused_ai_open_leaves_the_earlier_project_running(
    window: MainWindow, saved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AI の open_project が開いた後に断られ（外の AI の素材の範囲など）、段ごと戻ったら、前の
    作品の欄の Lua は止めない（PR #649 の 41 回目のレビュー 段を断ると
    :meth:`Document.checkpoint` が始めの作品へ戻す）

    止める値をプロセスで持つと、戻した前の作品に、断った作品の止める値が残る 戻した後に
    画面が追い付かないと、プレビューは止めた絵の控えを出し続ける
    """
    document = window.document
    start = document.project
    with pytest.raises(RuntimeError, match="範囲の外"), document.checkpoint("AI が開く"):
        window.open_project_file(saved)
        assert document.project.field_lua_held
        seen = _refreshes(window, monkeypatch)
        raise RuntimeError("範囲の外の素材")
    assert document.project is start
    assert not document.project.field_lua_held
    QApplication.processEvents()
    assert seen
    assert not window._shown_held


def test_a_step_rolled_back_by_the_document_brings_the_screen_back(window: MainWindow) -> None:
    """画面の口で当てた編集を、段を断って文書だけで戻しても、画面が文書へ追い付く
    （PR #649 の 41 回目のレビューで追った :meth:`Document.checkpoint` の戻し）

    追い付かないと、タイムラインとプレビューに戻したはずのトラックが残って見える
    """
    document = window.document
    start = document.project
    with pytest.raises(RuntimeError, match="断る"), document.checkpoint("段"):
        window.execute(AddTrack(Track(kind=TrackKind.VIDEO, name="戻す")))
        assert window._timeline.project is not start
        raise RuntimeError("断る")
    assert document.project is start
    QApplication.processEvents()
    assert window._timeline.project is window.view_project


def test_turning_on_the_allowance_runs_the_field_lua(
    window: MainWindow, saved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """許す設定を入れれば、AI が開いた作品の欄の Lua も走る（作品の値より上で効く）

    効かないと、許した後も開き直すまで欄の Lua が止まったまま 描き直さないと控えの
    コマが止めた絵のまま残る
    """
    window.open_project_file(saved)
    seen = _refreshes(window, monkeypatch)
    window._apply_preferences(replace(Preferences(), ai_field_lua=True))
    assert field_lua_allowed()
    assert seen


def test_with_the_allowance_the_ai_s_project_runs(window: MainWindow, saved: Path) -> None:
    """許す設定が入っていれば、AI が開いた作品の欄の Lua は止めない

    止めると、AI に欄の Lua を任せた人の所で AI が開いた作品が描けない
    """
    window._apply_preferences(replace(Preferences(), ai_field_lua=True))
    window.open_project_file(saved)
    assert not window.document.project.field_lua_held


def test_a_rolled_back_open_brings_back_the_earlier_place(
    window: MainWindow, saved: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """段の中で開いた作品を段ごと戻したら、作品の場所と保存の印も前の作品へ戻る
    （PR #649 の 41 回目のレビューで追った :meth:`Document.checkpoint` の戻し）

    戻さないと、前の作品に差し替えた作品の場所が残り、上書き保存が差し替えた作品の
    ファイルへ前の作品を書く
    """
    earlier = tmp_path / "前の作品.sme"
    save_project(Project.create(name="前"), earlier)
    _person_opens(window, earlier, monkeypatch)
    document = window.document
    start = document.project
    with pytest.raises(RuntimeError, match="断る"), document.checkpoint("AI が開く"):
        window.open_project_file(saved)
        assert window._path == saved
        raise RuntimeError("断る")
    assert document.project is start
    QApplication.processEvents()
    assert window._path == earlier
    assert not window.is_modified


def test_a_rolled_back_open_does_not_leave_the_replaced_draft_to_restore(
    window: MainWindow, saved: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """段の中で開いて編集し退避した作品を段ごと戻したら、次の退避で差し替え先の下書きを消す
    （PR #649 の 44 回目のレビュー）

    退避の印を差し替える前の物へ戻すと、次のタイマーが「変わっていない」として書かず、落ちた後の
    復元に、取り消した差し替え先の下書きが出る
    """
    earlier = tmp_path / "前の作品.sme"
    save_project(Project.create(name="前"), earlier)
    _person_opens(window, earlier, monkeypatch)
    window.autosave()
    document = window.document
    with pytest.raises(RuntimeError, match="断る"), document.checkpoint("AI が開く"):
        window.open_project_file(saved)
        window.execute(AddTrack(Track(kind=TrackKind.VIDEO, name="差し替え先")))
        window.autosave()
        assert window._recovery.path.is_file()
        raise RuntimeError("断る")
    QApplication.processEvents()
    assert window._path == earlier
    assert not window.is_modified
    window.autosave()
    assert not window._recovery.path.is_file()


def test_a_lost_lock_on_rollback_leaves_the_project_without_a_place(
    window: MainWindow, saved: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """段を断って前の作品へ戻す間に、別の窓が前の作品を開いていたら、錠を放して場所を外す
    （PR #649 の 42 回目のレビュー）

    場所だけ戻すと、錠は差し替えた作品の物のまま残り、上書き保存が別の窓の開いている
    作品のファイルへ書く
    """
    earlier = tmp_path / "前の作品.sme"
    save_project(Project.create(name="前"), earlier)
    _person_opens(window, earlier, monkeypatch)
    document = window.document
    other = None
    try:
        with pytest.raises(RuntimeError, match="断る"), document.checkpoint("AI が開く"):
            window.open_project_file(saved)
            # 別の窓が前の作品を開いた
            other = hold_new(project_presence_dir(earlier))
            raise RuntimeError("断る")
        QApplication.processEvents()
        assert window._path is None
        assert window._project_lock is None
        assert window.is_modified
        assert not others_holding(project_presence_dir(saved))
        # 保存先を外した作品も自動の退避に書く（PR #649 の 43 回目のレビュー）
        window.autosave()
        assert window._recovery.path.is_file()
    finally:
        if other is not None:
            other.release()


def _crashed(project: Project, source: Path | None) -> RecoveryEntry:
    """``project`` を退避したまま落ちた起動の退避"""
    crashed = RecoverySession()
    crashed.save(project, source)
    lock = crashed._lock
    assert lock is not None
    lock.abandon()
    crashed._lock = None
    (entry,) = find_orphans()
    return entry


def test_a_held_project_comes_back_held_after_a_crash(window: MainWindow, tmp_path: Path) -> None:
    """AI が開いて止めた作品を、落ちた後に退避から戻しても欄の Lua は止めたまま
    （PR #649 の 42 回目のレビュー） 止める値は本文に無いので退避のメモが運ぶ

    戻さないと、許していない欄の Lua が、落ちて戻しただけで走り出す
    """
    entry = _crashed(replace(Project.create(name="落ちた"), field_lua_held=True), None)
    assert entry.field_lua_held
    assert window.restore_recovery(entry)
    assert window.document.project.field_lua_held


def test_a_person_s_project_comes_back_running_after_a_crash(
    window: MainWindow, tmp_path: Path
) -> None:
    """人が開いた作品の退避は止めずに戻す 止めると、人の作品の欄の Lua が復元で止まる"""
    entry = _crashed(Project.create(name="人の"), None)
    assert not entry.field_lua_held
    assert window.restore_recovery(entry)
    assert not window.document.project.field_lua_held


def test_a_note_without_the_hold_comes_back_held(tmp_path: Path) -> None:
    """退避のメモに止める値が無い（前の版のメモ・壊れたメモ）なら止める側に倒す

    走らせる側に倒すと、止めていた作品の欄の Lua が、メモを読めないだけで走る
    """
    crashed = RecoverySession()
    crashed.save(Project.create(name="古い"), None)
    meta = crashed._meta_path(crashed._folder, crashed.session)
    note = json.loads(meta.read_text(encoding="utf-8"))
    del note["field_lua_held"]
    meta.write_text(json.dumps(note), encoding="utf-8")
    lock = crashed._lock
    assert lock is not None
    lock.abandon()
    crashed._lock = None
    (entry,) = find_orphans()
    assert entry.field_lua_held


def test_the_recovery_dialog_says_the_field_lua_stays_held(qt_application: QApplication) -> None:
    """止めて戻す退避を選ぶと、復元の窓が欄の Lua を止めている事を 1 行出す 許していれば出さない

    出さないと、戻した作品の絵が前と違う訳が分からない
    """
    del qt_application
    held = _crashed(replace(Project.create(name="止めた"), field_lua_held=True), None)
    running = replace(held, field_lua_held=False)
    for entries, allowed, shown in (
        ([held], False, True),
        ([held], True, False),
        ([running], False, False),
    ):
        dialog = RecoveryDialog(entries, None, field_lua_allowed=allowed)
        try:
            assert dialog._hold.isHidden() is not shown
        finally:
            dialog.deleteLater()


def test_a_held_project_restored_while_allowed_keeps_its_hold(window: MainWindow) -> None:
    """許す設定が入の時に止めた作品を戻しても、作品の止める値は書き換えない 許す設定は描く時に
    上で効く（PR #649 の 43 回目のレビュー）

    書き換えると退避し直したメモからも止める値が消え、後で許す設定を切っても止めた状態へ
    戻れない
    """
    window._apply_preferences(replace(Preferences(), ai_field_lua=True))
    entry = _crashed(replace(Project.create(name="止めた"), field_lua_held=True), None)
    assert window.restore_recovery(entry)
    assert window.document.project.field_lua_held
    note = json.loads(
        window._recovery._meta_path(window._recovery._folder, window._recovery.session).read_text(
            encoding="utf-8"
        )
    )
    assert note["field_lua_held"] is True
