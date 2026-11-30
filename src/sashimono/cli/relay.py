"""配る zip の端末用の exe（``Sashimono-cli.exe``）の中身 隣の ``Sashimono.exe --cli`` へ中継する

窓のアプリの ``Sashimono.exe`` は、端末から打つと端末が終わりを待たず、標準出力も届かない
端末用の exe はコンソールのアプリとして組み、受けた引数のまま ``Sashimono.exe --cli`` を起こし、
標準入出力をそのまま渡して、終わりを待って同じ終了コードで終わる

**標準の部品だけを読む**（sashimono も Qt も読まない） PyInstaller は exe ごとに中の書庫（PYZ）を
抱えるので、本体と同じ物を読むと書庫がもう 1 つ増え、配る zip が 15 MB 増えた 中継役の exe は
2 MB ほどで収まる（本体と同じ物を読んだときは 15 MB）

本体と同じ入口（:mod:`sashimono.app` の ``--cli``）を通すので、CLI の決まりはどちらから
呼んでも同じになる
"""

from __future__ import annotations

import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import IO

__all__ = ["APP_EXE", "CLI_FLAG", "INTERRUPTED", "NOT_STARTED", "command_for", "main", "run"]

#: 中継する先 同じフォルダの窓のアプリ 名前は tools/build_package.py の APP_NAME と同じ
APP_EXE = "Sashimono.exe"
#: 本体の CLI の入口（:data:`sashimono.app.CLI_FLAG` と同じ 本体を読まないので写して持つ）
CLI_FLAG = "--cli"
#: Ctrl+C で止めたときの終了コード 端末が Ctrl+C の終わりと見分ける慣わしの数
INTERRUPTED = 130
#: 本体が見つからない・起こせないときの終了コード 本体の CLI は 1 を使わない（不具合の番号）
#: ので、中継役が起こせなかったことと本体の答えを見分けられる
NOT_STARTED = 1
#: 子の終わりを待つ 1 回の長さ（秒） Ctrl+C が効くまでの遅れの上限になる
WAIT_SLICE = 0.2


def command_for(executable: Path, arguments: Sequence[str]) -> list[str]:
    """中継役の場所と受けた引数から、起こす本体のコマンドを作る"""
    return [str(executable.resolve().with_name(APP_EXE)), CLI_FLAG, *arguments]


def _handle(stream: IO[str] | None) -> IO[str] | None:
    """子へ渡す標準入出力 ファイルの番号を持たない物（差し替えた出力）は渡さずに受け継がせる"""
    if stream is None:
        return None
    try:
        stream.fileno()
    except (AttributeError, OSError, ValueError):
        return None
    return stream


def run(command: Sequence[str]) -> int:
    """``command`` を起こし、標準入出力を渡して終わりを待つ 本体の終了コードを返す

    標準入出力は明示して渡す 窓のアプリの子は、渡さないと端末の入出力を受け継がず、結果の JSON が
    どこにも届かない Ctrl+C は窓のアプリの子へは届かない（子は端末に付いていない）ので、ここで
    受けて子を止める 止めずに戻ると、端末は返ったのに子が裏で作品を書き続ける 書きかけは
    書いてから名前を付ける書き方なので、止めても元の作品は残る
    """
    try:
        child = subprocess.Popen(
            list(command),
            stdin=_handle(sys.stdin),
            stdout=_handle(sys.stdout),
            stderr=_handle(sys.stderr),
        )
    except OSError as exc:
        print(f"Sashimono を起こせません: {command[0]} ({exc})", file=sys.stderr)
        return NOT_STARTED
    try:
        while True:
            # 区切って待つ Windows で区切らずに待つと、待つ間は Ctrl+C が届かず、子が自分で
            # 終わるまで止められない（2 時間の音の無音カットで、押してから 20 秒余り戻らなかった）
            try:
                return child.wait(timeout=WAIT_SLICE)
            except subprocess.TimeoutExpired:
                continue
    except KeyboardInterrupt:
        child.terminate()
        child.wait()
        return INTERRUPTED


def main(argv: Sequence[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    target = command_for(Path(sys.executable), arguments)
    if not Path(target[0]).is_file():
        # 端末用の exe だけを取り出して置いた人へ、zip のフォルダごと置くように伝える
        print(
            f"隣に {APP_EXE} がありません: {target[0]} zip の Sashimono フォルダごと置いてください",
            file=sys.stderr,
        )
        return NOT_STARTED
    return run(target)


if __name__ == "__main__":
    raise SystemExit(main())
