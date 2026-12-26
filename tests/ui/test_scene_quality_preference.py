"""カメラ制御の 3D の品質の設定（#592）

影の細かさと深度ぼけの滑らかさは、速さと品質の釣り合いなので本人の設定に出す 既定は標準
（編集中のプレビューを重くしない） 書き出しは設定によらずいつも高で描く
"""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from sashimono.core.model import Project
from sashimono.engine.gpu import GLContextError
from sashimono.engine.render import FrameRenderer
from sashimono.ui.preferences_dialog import PreferencesDialog
from sashimono.ui.workspace import Preferences, PreferenceStore


def test_standard_by_default_and_high_survives_a_restart(tmp_path: Path) -> None:
    # 既定が高だと、カメラ制御を置いただけで編集中のプレビューが重くなる 保存した「高」が
    # 読み戻せないと、選んだ人のプレビューが次の起動で粗い影に戻る
    assert Preferences().scene_quality == "standard"
    store = PreferenceStore(tmp_path / "preferences.json")
    store.save(Preferences(scene_quality="high"))
    assert store.load().scene_quality == "high"


def test_a_broken_value_falls_back_to_standard(tmp_path: Path) -> None:
    # 壊れると、手で書き換えた設定の壊れた値で起動が失敗するか、重い高になる
    path = tmp_path / "preferences.json"
    path.write_text('{"scene_quality": "最高"}', encoding="utf-8")
    assert PreferenceStore(path).load().scene_quality == "standard"


def test_the_dialog_keeps_what_was_chosen(qt_application: QApplication) -> None:
    # 壊れると、設定画面で〔OK〕を押しただけで選んだ品質が戻る
    del qt_application
    dialog = PreferencesDialog(Preferences(scene_quality="high"))
    try:
        assert dialog.preferences().scene_quality == "high"
        dialog._scene_quality.setCurrentIndex(dialog._scene_quality.findData("standard"))
        assert dialog.preferences().scene_quality == "standard"
    finally:
        dialog.deleteLater()


def test_the_renderer_draws_high_unless_told() -> None:
    # 書き出しのレンダラは設定を受け取らない 既定が標準だと、書き出しの影が粗くなる
    # レンダラは作るときに GL を取る 4.3 が取れない機械（CI の Windows と macOS）では見られない
    try:
        renderer = FrameRenderer(Project.create())
    except GLContextError as exc:
        pytest.skip(f"OpenGL コンテキストを作れない: {exc}")
    try:
        assert renderer.scene_quality == "high"
        renderer.set_scene_quality("standard")
        assert renderer.scene_quality == "standard"
    finally:
        renderer.close()
