r"""``Sashimono.exe --mcp`` の中身 標準入出力の MCP を、起動中のアプリへ中継する（#559）

外の AI（Claude Code・Codex）の設定にこの起動を書くと、外の AI が子として起こし、標準入出力で
MCP を話す 子は編集画面を出さず、要求を 1 つずつ名前付きパイプでアプリへ渡すだけ
道具の一覧も、呼んだ結果も、アプリが返した物をそのまま渡す（一覧を子が持つと、
アプリの版と食い違ったときに無い道具を見せる）

アプリが起動していない・設定が切・パイプが別のユーザーの物なら、``initialize`` でその訳を
返して終わる 会話の途中でアプリを閉じたら、道具の結果に訳を書いて返す（子は終わらない
アプリを開き直せば、そのまま続けられる）

開発の環境では ``.venv\Scripts\python.exe -m sashimono --mcp``
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from sashimono import __version__
from sashimono.external.mcp import (
    INTERNAL_ERROR,
    INVALID_PARAMS,
    METHOD_NOT_FOUND,
    UNAVAILABLE,
    BackendError,
    McpServer,
)
from sashimono.external.pipe import PipeError, request

__all__ = ["INSTRUCTIONS", "SERVER_NAME", "PipeBackend", "main"]

#: MCP のサーバの名前（``serverInfo.name``） アプリの中の MCP と同じにする
SERVER_NAME = "sashimono"

#: 初期化で外の AI へ渡す説明 道具を選ぶ手掛かりになる
INSTRUCTIONS = (
    "起動中の動画編集ソフト Sashimono Edit で開いている作品を読む道具です"
    " 保存していない編集も読めます 今は読むだけで、作品は変えません"
    " まず get_project で作品の情報を、list_clips でクリップの一覧を読んでください"
    " 送ってよいかを本人がアプリの窓で答えるまで、結果が返らないことがあります"
)

#: アプリが返す断りの種類 → JSON-RPC の誤りの番号
_ERROR_CODES = {
    "unknown": INVALID_PARAMS,
    "invalid": INVALID_PARAMS,
    "method": METHOD_NOT_FOUND,
    "busy": UNAVAILABLE,
}


class PipeBackend:
    """道具の持ち主 中身は起動中のアプリ ``send`` は試験がパイプの代わりを渡す口"""

    def __init__(self, send: Callable[[dict[str, Any]], dict[str, Any]] = request) -> None:
        self._send = send

    def hello(self) -> None:
        self._ask("hello", {})

    def list_tools(self) -> list[dict[str, Any]]:
        result = self._ask("tools/list", {})
        tools = result.get("tools") if isinstance(result, dict) else None
        if not isinstance(tools, list):
            raise BackendError(INTERNAL_ERROR, "アプリが道具の一覧を返しませんでした")
        return tools

    def call_tool(self, name: str, arguments: object) -> dict[str, Any]:
        try:
            result = self._ask("tools/call", {"name": name, "arguments": arguments})
        except BackendError as exc:
            if exc.code != UNAVAILABLE:
                raise
            # 会話の途中でアプリが居なくなった 道具の失敗として返すと、AI が本人に
            # 「アプリを起動してください」と伝えられる 誤りの番号で返すと AI には見えにくい
            return {"content": [{"type": "text", "text": exc.message}], "isError": True}
        if not isinstance(result, dict) or not isinstance(result.get("content"), list):
            raise BackendError(INTERNAL_ERROR, "アプリが道具の結果を返しませんでした")
        return {"content": result["content"], "isError": bool(result.get("isError"))}

    def _ask(self, method: str, params: dict[str, Any]) -> Any:
        try:
            answer = self._send({"method": method, "params": params})
        except PipeError as exc:
            raise BackendError(UNAVAILABLE, str(exc)) from None
        if answer.get("ok") is True:
            return answer.get("result")
        error = answer.get("error")
        kind = error.get("kind") if isinstance(error, dict) else None
        message = error.get("message") if isinstance(error, dict) else None
        raise BackendError(
            _ERROR_CODES.get(str(kind), INTERNAL_ERROR),
            str(message) if message else "アプリが答えられませんでした",
        )


def main() -> int:
    """標準入出力で MCP を話す 読み終えたら 0、初期化でアプリへ届かなければ 1

    標準入出力の無い起こされ方（窓の無い exe を手で起こした）なら 2 で終わる
    """
    if sys.stdin is None or sys.stdout is None:
        # 外の AI は標準入出力をパイプで渡して起こすので、ここへは来ない 手で起こした（窓の無い
        # 配布版をダブルクリック・端末から入出力を渡さずに起こした）ときだけ 話す相手がいない
        if sys.stderr is not None:
            print(
                "--mcp は外の AI（Claude Code・Codex）が標準入出力を繋いで起こす物です"
                " 手で起こしても使えません",
                file=sys.stderr,
            )
        return 2
    reader = sys.stdin.buffer
    writer = sys.stdout.buffer
    # 話す道は標準出力だけ ほかの所が print した文が混ざると、相手は JSON として読めず切る
    # 標準出力に書く物は標準エラーへ回す（外の AI はそれを記録に残す）
    sys.stdout = sys.stderr if sys.stderr is not None else Path(os.devnull).open("w")  # noqa: SIM115
    server = McpServer(
        PipeBackend(), name=SERVER_NAME, version=__version__, instructions=INSTRUCTIONS
    )
    return server.serve(reader, writer)
