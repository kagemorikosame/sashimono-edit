"""試験を繰り返す道具（tools/repeat_tests.py #656）が、落ちた回を見落とさないこと"""

from __future__ import annotations

import importlib.util
import itertools
import sys
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("repeat_tests", ROOT / "tools/repeat_tests.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_one_broken_run_in_many_is_counted_and_shown(
    tool: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    """最後の回の結果だけを見ると、50 回に 1 回の落ち方を捕まえても通ったと言う"""
    number = itertools.count(1)

    def run(_tests: Sequence[str]) -> tuple[int, str]:
        broken = next(number) == 3
        return (1, "FAILED 壊れた所") if broken else (0, "2 passed in 0.1s")

    assert tool.repeat(["x"], 10, 1, run) == 1
    shown = capsys.readouterr().out
    assert "FAILED 壊れた所" in shown
    assert "10 回のうち 1 回落ちた" in shown


def test_a_run_that_only_skipped_is_not_a_pass(tool: ModuleType) -> None:
    """飛ばしただけの回も pytest は 0 で終わる 通ったと数えると、1 度も走っていない試験を
    「何回回しても落ちない」と書いてしまう
    """
    assert tool.repeat(["x"], 2, 2, lambda _tests: (0, "2 skipped in 0.1s")) == 2


def test_the_real_pytest_is_run(tool: ModuleType, tmp_path: Path) -> None:
    """pytest の起こし方が壊れると、どの試験を渡しても「落ちた」になり、捕まえた物と
    見分けられない
    """
    (tmp_path / "test_good.py").write_text("def test_good():\n    pass\n", encoding="utf-8")
    (tmp_path / "test_bad.py").write_text("def test_bad():\n    assert 0\n", encoding="utf-8")
    # 範囲を区切らないと、pytest は親の一時フォルダの中身まで並べる 並んで走る別のプロセスが
    # 自分のフォルダを消すのと重なると、集める所で止まり終了コードが 2 になる
    files = [str(tmp_path / "test_good.py"), str(tmp_path / "test_bad.py")]
    code, output = tool.run_once([f"--confcutdir={tmp_path}", *files])
    assert code == 1, output
    assert "1 failed, 1 passed" in output, output


def test_a_run_that_never_ends_is_stopped_and_counted(
    tool: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """たまに固まる試験を待ち続けると、残りの回も、どこで固まったかも出ないまま時間が切れる"""
    stuck = tmp_path / "test_stuck.py"
    stuck.write_text("import time\ndef test_stuck():\n    time.sleep(600)\n", encoding="utf-8")
    tests = [f"--confcutdir={tmp_path}", str(stuck)]
    assert tool.repeat(tests, 1, 1, lambda each: tool.run_once(each, limit=5)) == 1
    assert "終わらないので止めた" in capsys.readouterr().out
