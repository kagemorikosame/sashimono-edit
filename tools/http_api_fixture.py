r"""画面を出さずに HTTP の API（#507）を立てる 試験の相手（TypeScript の SDK の往復の試験）

    .venv\Scripts\python.exe tools\http_api_fixture.py

空の作品を 1 つ持ち、本物の受け口（:class:`~sashimono.http_api.server.HttpAccess`）と本物の
外の AI のブリッジ（:class:`~sashimono.ai.remote.ExternalBridge`）を通す 違うのは次の 3 つだけ

- 画面の代わりに、画面を出さない窓口（:class:`~sashimono.cli.host.HeadlessHost`）を使う
- 許可の窓は出せないので、「外の AI の変更を自動で承認する」を入れた形で動かす
- 送ってよいかは尋ねずに送る（試験の作品は空で、本人の物ではない）

UI スレッドの代わりにこのプロセスの主のスレッドがブリッジの仕事を拾う（アプリの見張りの時計と同じ）
開いたら 1 行の JSON（``port`` と ``token``）を標準出力へ書く 標準入力が閉じたら終わる
（試験が先に落ちても、子が残り続けないように）
"""

from __future__ import annotations

import json
import secrets
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))


def main() -> int:
    from sashimono.ai.outbound import ASKED, SendChoice
    from sashimono.ai.remote import ExternalBridge
    from sashimono.cli.commands import gui_application
    from sashimono.cli.host import HeadlessHost, blank_project
    from sashimono.http_api.server import HttpAccess
    from sashimono.ui.workspace import Preferences

    # 字の幅を測る操作（テキストを置く）は Qt の GUI の土台が無いとプロセスごと落ちる（CLI と同じ）
    gui_application()
    preferences = Preferences()
    host = HeadlessHost(blank_project(preferences), preferences=preferences)
    bridge = ExternalBridge(host)
    bridge.auto_approve = True
    bridge.set_send_choices(dict.fromkeys(ASKED, SendChoice.ALLOW))
    bridge.wait_seconds = 30.0

    token = secrets.token_urlsafe(24)
    access = HttpAccess(lambda: bridge.invoke, lambda: bridge.wait_seconds)
    problem = access.set_enabled(True, port=0, token=token)
    if problem or not access.wait_started(30):
        print(json.dumps({"error": problem or "開けませんでした"}, ensure_ascii=False), flush=True)
        return 1
    print(json.dumps({"port": access.port, "token": token}), flush=True)

    finished = threading.Event()

    def watch_stdin() -> None:
        sys.stdin.read()
        finished.set()

    threading.Thread(target=watch_stdin, daemon=True).start()
    while not finished.wait(0.005):
        bridge.pump()
    access.close()
    access.join(5)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
