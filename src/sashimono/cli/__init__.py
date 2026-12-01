r"""画面を出さずに作品を作り、編集する CLI（#505）

.venv\Scripts\python.exe -m sashimono.cli info 作品.sme
Sashimono-cli.exe info 作品.sme      （配る zip の端末用の exe）
Sashimono.exe --cli info 作品.sme    （窓の exe パイプで呼ぶ道具のために残す）

ここでは何も読まない 中身（:mod:`sashimono.cli.commands`）は操作の一覧と Qt の部品まで読むので、
アプリの入口（:mod:`sashimono.app`）が ``--cli`` を見たときに初めて読む
"""

from __future__ import annotations

__all__ = ["main"]


def main(argv: list[str] | None = None) -> int:
    """CLI を 1 回走らせて終了コードを返す

    ``argv`` はコマンドの名前より後ろ（省けば ``sys.argv``）
    """
    from sashimono.cli.commands import main as run

    return run(argv)
