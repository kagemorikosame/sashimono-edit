"""CLI（#505）の結果を画面（MainWindow）で開いたときと比べる

CLI は画面を作らずに同じ操作を動かす 本人の設定は読まず、設定画面の既定で動く
（:mod:`sashimono.cli.host`） ここでは、既定の設定の画面と CLI で、作る作品・読む答え・
操作が使う既定の値が食い違わないことを見る 食い違うと、CLI で作った作品を画面で開いた人が
「頼んだのと違う」と困り、バッチで再現した編集が画面の編集と合わない
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from PySide6.QtWidgets import QApplication

from sashimono.ai.contract import read_only
from sashimono.ai.operations import REGISTRY
from sashimono.cli import commands
from sashimono.cli.commands import Context, execute
from sashimono.cli.host import HeadlessHost
from sashimono.core.io.serialize import load_project
from sashimono.core.model import Project
from sashimono.engine.cache.store import CacheStore
from sashimono.ui.main_window import MainWindow
from tests.media_fixtures import SampleMedia


@pytest.fixture(autouse=True)
def forget_the_gui_application() -> Iterator[None]:
    yield
    commands.gui_application.cache_clear()


def _cli(tmp_path: Path, *argv: str | Path) -> commands.Outcome:
    outcome, _ = execute([str(entry) for entry in argv], Context(cache=CacheStore(tmp_path / "c")))
    assert outcome.status == "ok", outcome.message
    return outcome


def _window(project: Project | None, path: Path | None = None) -> MainWindow:
    return MainWindow(project, path=path, confirm_unsaved=False)


@pytest.fixture
def closing(qt_application: QApplication) -> Iterator[list[MainWindow]]:
    del qt_application
    opened: list[MainWindow] = []
    yield opened
    for window in opened:
        window.close()
        window.deleteLater()


#: 本人の設定から読む窓口の値 画面と CLI で同じでないと、同じ操作が別の既定で動く
PREFERENCE_BACKED = (
    "ripple_follows_layers",
    "splits_media",
    "insert_paste_all_tracks",
    "subtitle_wrap_share",
    "look_rules",
    "auto_color_strength",
    "denoise_reduction",
    "loudness_target",
    "ai_transcribe_model",
    "word_timestamps",
    "subtitle_timing",
    "loudness_depth",
    "loudness_limiter",
    "export_bitrate",
    "fix_rounds",
    "duck_shape",
    "emphasis_style",
    "direction_taste",
    "seam_style",
    "narration_settings",
    "reframe_style",
    "image_edge",
    "still_frames",
)


def test_the_defaults_match_the_screen_with_default_settings(
    closing: list[MainWindow],
) -> None:
    # CLI の既定を手で写すと、設定画面の既定を変えたときに CLI だけ古い既定で動く
    window = _window(None)
    closing.append(window)
    headless = HeadlessHost(window.document.project)
    for name in PREFERENCE_BACKED:
        assert getattr(headless, name) == getattr(window, name), name


def test_a_new_project_matches_a_new_project_on_the_screen(
    tmp_path: Path, closing: list[MainWindow]
) -> None:
    # 画面の新規は混合の方式で作る CLI がモデルの既定（分ける）で作ると、同じ素材を置いても
    # トラックの数が画面で作った作品と違う
    path = tmp_path / "新規.sme"
    _cli(tmp_path, "new", path)
    window = _window(None)
    closing.append(window)
    made = load_project(path)
    blank = window.document.project
    assert made.settings == blank.settings
    assert made.style_guide == blank.style_guide


def _read(host: Any, name: str) -> object:
    operation = REGISTRY.find(name)
    assert operation is not None and read_only(operation)
    return operation(host, {})


def test_an_edited_project_reads_the_same_on_the_screen(
    tmp_path: Path, sample_av: SampleMedia, closing: list[MainWindow]
) -> None:
    # 画面で開いた作品の中身（素材・トラック・クリップ）が CLI の答えと違うと、CLI の答えを
    # 見て組んだ次の編集が画面の作品に合わない 開き方は起動の引数で渡したときと同じ
    path = tmp_path / "編集.sme"
    _cli(tmp_path, "new", path)
    _cli(tmp_path, "import", path, sample_av.path, "--overwrite")
    _cli(tmp_path, "run", path, "add_track", "--overwrite")
    window = _window(load_project(path), path)
    closing.append(window)
    for name in ("get_project", "list_media", "list_tracks", "list_clips"):
        answer = _cli(tmp_path, "run", path, name)
        assert answer.value == _read(window, name), name
    assert window.document.project == load_project(path)
    assert not window.is_modified
