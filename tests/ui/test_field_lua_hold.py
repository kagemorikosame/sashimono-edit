"""AI が開いた作品の欄の Lua を止めておく（#594 PR #649 の 40 回目のレビュー）

人が AI の開く操作で確かめるのは開く場所だけで、中の欄の Lua を走らせる事ではない
止めないと、AI の欄の Lua を許していない人の所でも、AI が選んだ作品の欄の Lua が画面の画素を
読み始める
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QFileDialog

from sashimono.compat.aviutl.catalog import field_lua_held, set_field_lua_held
from sashimono.core.io.serialize import save_project
from sashimono.core.model import Project
from sashimono.ui.main_window import MainWindow
from sashimono.ui.workspace import Preferences


@pytest.fixture
def window(qt_application: QApplication) -> Iterator[MainWindow]:
    del qt_application
    created = MainWindow(None, confirm_unsaved=False)
    yield created
    created.close()
    created.deleteLater()
    # プロセスの値なので、後の試験へ持ち越さない
    set_field_lua_held(False)


@pytest.fixture
def saved(tmp_path: Path) -> Path:
    path = tmp_path / "作品.sme"
    save_project(Project.create(name="開く"), path)
    return path


def test_a_project_the_ai_opened_holds_its_field_lua(window: MainWindow, saved: Path) -> None:
    """許す設定が切の時に AI が開いた作品は、欄の Lua を止めて開く

    止めないと、開いた所の 1 枚から AI が選んだ作品の欄の Lua が走る
    """
    window.open_project_file(saved)
    assert field_lua_held()


def test_a_person_opening_again_runs_the_field_lua(
    window: MainWindow, saved: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """人が〔開く…〕で開き直せば、欄の Lua は人の作品として走る

    止めたままだと、人が自分で開いた作品の欄の Lua まで走らない
    """
    window.open_project_file(saved)
    window._mark_saved()
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_a, **_k: (str(saved), ""))
    window.open_project()
    assert not field_lua_held()


def test_turning_on_the_allowance_runs_the_field_lua(window: MainWindow, saved: Path) -> None:
    """許す設定を入れれば、AI が開いた作品の欄の Lua も走る

    外さないと、許した後も開き直すまで欄の Lua が止まったまま
    """
    window.open_project_file(saved)
    window._apply_preferences(replace(Preferences(), ai_field_lua=True))
    assert not field_lua_held()


def test_with_the_allowance_the_ai_s_project_runs(window: MainWindow, saved: Path) -> None:
    """許す設定が入っていれば、AI が開いた作品の欄の Lua は止めない

    止めると、AI に欄の Lua を任せた人の所で AI が開いた作品が描けない
    """
    window._apply_preferences(replace(Preferences(), ai_field_lua=True))
    window.open_project_file(saved)
    assert not field_lua_held()
