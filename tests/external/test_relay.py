"""``--mcp`` の中継（#559 :mod:`sashimono.external.relay`）

入口の起動は別のプロセスで確かめる（このプロセスはもう Qt を読んでいる）
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

import pytest

from sashimono.external import pipe
from sashimono.external.mcp import INTERNAL_ERROR, INVALID_PARAMS, UNAVAILABLE, BackendError
from sashimono.external.pipe import (
    NotRunningError,
    PipeInUseError,
    PipeServer,
    reply_error,
    reply_ok,
)
from sashimono.external.relay import PipeBackend

ROOT = Path(__file__).resolve().parents[2]


def _child(
    code: str | None, lines: list[dict[str, Any]] | None = None
) -> subprocess.CompletedProcess[str]:
    environment = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUTF8": "1"}
    command = [sys.executable, "-c", code] if code else [sys.executable, "-m", "sashimono", "--mcp"]
    text = "".join(json.dumps(line, ensure_ascii=False) + "\n" for line in lines or [])
    return subprocess.run(
        command,
        input=text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        cwd=ROOT,
        env=environment,
        timeout=300,
        check=False,
    )


def test_the_relay_does_not_load_qt_or_the_ai_parts() -> None:
    """外の AI は道具を使うたびに子を起こしうる 編集画面の部品を読むと 1 回ごとに 1 秒以上待つ"""
    completed = _child(
        "import sys, sashimono.app, sashimono.external.relay\n"
        "print('PySide6' in sys.modules, 'sashimono.ai' in sys.modules)"
    )
    assert completed.stdout.strip() == "False False", completed.stderr


def _answer(answer: dict[str, Any], message: dict[str, Any]) -> dict[str, Any]:
    return answer


class TestBackend:
    def test_an_unreachable_app_is_unavailable(self) -> None:
        """繋がらない訳を誤りの番号で分けないと、初期化で終わるべきか分からない"""

        def send(message: dict[str, Any]) -> dict[str, Any]:
            raise NotRunningError(pipe.NOT_RUNNING_MESSAGE)

        with pytest.raises(BackendError) as caught:
            PipeBackend(send).hello()
        assert caught.value.code == UNAVAILABLE
        assert "起動していない" in caught.value.message

    def test_a_vanished_app_during_a_call_is_a_tool_failure(self) -> None:
        """誤りの番号で返すと、AI が本人に「アプリを起動して」と伝えられない"""

        def send(message: dict[str, Any]) -> dict[str, Any]:
            raise NotRunningError(pipe.NOT_RUNNING_MESSAGE)

        result = PipeBackend(send).call_tool("get_project", {})
        assert result["isError"] is True
        assert "起動していない" in result["content"][0]["text"]

    def test_the_apps_refusals_keep_their_kind(self) -> None:
        """知らない道具を中の失敗にすると、AI は名前の誤りに気付かず同じ名前で呼び続ける"""
        answers = {
            "unknown": reply_error("unknown", "そんな操作はありません: split_clip"),
            "odd": reply_error("odd", ""),
        }
        for kind, code in (("unknown", INVALID_PARAMS), ("odd", INTERNAL_ERROR)):
            backend = PipeBackend(partial(_answer, answers[kind]))
            with pytest.raises(BackendError) as caught:
                backend.call_tool("split_clip", {})
            assert caught.value.code == code
            assert caught.value.message

    def test_a_call_passes_the_name_and_arguments(self) -> None:
        """引数を詰め直すと、AI が書いた引数とアプリが受ける引数が食い違う"""
        sent: list[dict[str, Any]] = []

        def send(message: dict[str, Any]) -> dict[str, Any]:
            sent.append(message)
            return reply_ok({"content": [{"type": "text", "text": "x"}], "isError": False})

        assert PipeBackend(send).call_tool("list_clips", {"limit": 3})["isError"] is False
        assert sent == [
            {"method": "tools/call", "params": {"name": "list_clips", "arguments": {"limit": 3}}}
        ]


INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18"},
}


@pytest.fixture
def default_pipe() -> Iterator[list[dict[str, Any]]]:
    """``--mcp`` の子が繋ぐ既定の名前で受ける 本人のアプリが受けていれば飛ばす"""
    if not pipe.supported():
        pytest.skip("名前付きパイプは Windows だけ")
    seen: list[dict[str, Any]] = []

    def handle(message: dict[str, Any]) -> dict[str, Any]:
        seen.append(message)
        if message["method"] == "tools/list":
            return reply_ok(
                {"tools": [{"name": "get_project", "description": "", "inputSchema": {}}]}
            )
        if message["method"] == "tools/call":
            return reply_ok({"content": [{"type": "text", "text": "作品"}], "isError": False})
        return reply_ok({"app": "Sashimono Edit"})

    server = PipeServer(handle)
    try:
        server.start()
    except PipeInUseError:
        pytest.skip("本人の Sashimono Edit が外の AI からの接続を受け付けている")
    try:
        yield seen
    finally:
        server.stop()


#: 既定の名前のパイプを使う試験を同じワーカーに並べる 並べて走らせると、片方の試験が
#: アプリの有無を確かめる hello がもう片方の受け口へ届き、届いた要求の数が揺れる
#: （CI の 3.14 で起きた）
DEFAULT_PIPE = pytest.mark.xdist_group("default-pipe")


@DEFAULT_PIPE
@pytest.mark.skipif(not pipe.supported(), reason="名前付きパイプは Windows だけ")
def test_the_mcp_flag_relays_to_the_app(default_pipe: list[dict[str, Any]]) -> None:
    """入口が --mcp を受けないと、外の AI が起こすたびに編集画面がもう 1 つ出る
    標準出力に JSON 以外が混ざると、外の AI は読めずに切る
    """
    completed = _child(
        None,
        [
            INITIALIZE,
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "get_project"}},
        ],
    )
    assert completed.returncode == 0, completed.stderr
    replies = {reply["id"]: reply for reply in map(json.loads, completed.stdout.splitlines())}
    assert replies[1]["result"]["serverInfo"]["name"] == "sashimono"
    assert replies[2]["result"]["tools"][0]["name"] == "get_project"
    assert replies[3]["result"]["content"][0]["text"] == "作品"
    assert [message["method"] for message in default_pipe] == ["hello", "tools/list", "tools/call"]


@DEFAULT_PIPE
@pytest.mark.skipif(not pipe.supported(), reason="名前付きパイプは Windows だけ")
def test_the_mcp_flag_without_the_app_says_so_and_ends() -> None:
    """アプリが無いのに待ち続けると、外の AI の起動が上限まで止まる"""
    try:
        pipe.request({"method": "hello"})
    except NotRunningError:
        pass
    else:
        pytest.skip("本人の Sashimono Edit が外の AI からの接続を受け付けている")
    completed = _child(None, [INITIALIZE, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}])
    assert completed.returncode == 1
    (reply,) = map(json.loads, completed.stdout.splitlines())
    assert reply["id"] == 1
    assert reply["error"]["code"] == UNAVAILABLE
    assert "外の AI からの接続を受け付ける" in reply["error"]["message"]
