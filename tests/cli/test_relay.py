"""配る zip の端末用の exe の中継役（``sashimono.cli.relay`` #505）

中継役は隣の ``Sashimono.exe --cli`` を起こして標準入出力を渡し、同じ終了コードで終わるだけ
組み立てでは標準の部品だけの別の組み立てにして、配る zip を小さく保つ
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

import pytest

from sashimono import app
from sashimono.cli import relay

RELAY_SOURCE = Path(relay.__file__)


def test_the_command_goes_to_the_app_beside_with_the_cli_flag(tmp_path: Path) -> None:
    # 別の場所の Sashimono.exe（古い版など）を起こすと、端末で打った版と違う版が答える
    # --cli を付け忘れると、端末から打つたびに編集画面が開く
    executable = tmp_path / "Sashimono" / "Sashimono-cli.exe"
    command = relay.command_for(executable, ["info", "作品 1.sme"])
    assert command == [
        str((tmp_path / "Sashimono" / "Sashimono.exe").resolve()),
        app.CLI_FLAG,
        "info",
        "作品 1.sme",
    ]


def test_the_names_match_the_app() -> None:
    # 中継役は本体を読まないので名前を写して持つ 食い違うと、起こす先か入口がずれる
    assert relay.CLI_FLAG == app.CLI_FLAG
    assert relay.APP_EXE == "Sashimono.exe"


def test_the_exit_code_and_the_output_pass_through(capfd: pytest.CaptureFixture[str]) -> None:
    # 終了コードを 0 に丸めると、バッチが断り（3）や引数の誤り（2）に気付けない
    # 出力を中継役が読み直すと、文字コードが変わって JSON が崩れる（そのまま渡す）
    code = relay.run(
        [
            sys.executable,
            "-c",
            'import sys; sys.stdout.buffer.write(\'{"status": "refused"}\\n\'.encode());'
            " sys.stderr.write('エラー\\n'); sys.exit(3)",
        ]
    )
    assert code == 3
    captured = capfd.readouterr()
    assert captured.out == '{"status": "refused"}\n'
    assert captured.err.strip()


def test_a_program_that_cannot_start_is_reported(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    # 起こせないのに黙って 0 で終わると、何も起きていないのに成功と読まれる
    code = relay.run([str(tmp_path / "無い.exe"), "--cli"])
    assert code == relay.NOT_STARTED
    assert "起こせません" in capfd.readouterr().err


def test_a_relay_without_the_app_says_to_keep_the_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfd: pytest.CaptureFixture[str]
) -> None:
    # 端末用の exe だけを取り出した人に、何が足りないかを伝える
    monkeypatch.setattr(sys, "executable", str(tmp_path / "Sashimono-cli.exe"))
    assert relay.main(["info", "a.sme"]) == relay.NOT_STARTED
    assert "Sashimono フォルダごと" in capfd.readouterr().err


def test_the_relay_reads_only_the_standard_library() -> None:
    """sashimono や Qt を読むと、組み立てが本体の書庫を中継役にもう 1 つ抱え、zip が 15 MB 増える"""
    tree = ast.parse(RELAY_SOURCE.read_text(encoding="utf-8"))
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names |= {alias.name.split(".")[0] for alias in node.names}
        elif isinstance(node, ast.ImportFrom) and node.module is not None:
            names.add(node.module.split(".")[0])
    assert names <= set(sys.stdlib_module_names) | {"__future__"}, names
