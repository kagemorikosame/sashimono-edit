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
    PipeServer,
    reply_error,
    reply_ok,
)
from sashimono.external.relay import EARLY_CANCELS, PipeBackend
from tests.ipc_names import fresh_endpoint

ROOT = Path(__file__).resolve().parents[2]


def _child(
    code: str, lines: list[dict[str, Any]] | None = None, *arguments: str
) -> subprocess.CompletedProcess[str]:
    environment = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONUTF8": "1"}
    command = [sys.executable, "-c", code, *arguments]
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
            PipeBackend(send).hello({"name": "codex", "version": "1"})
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

    def test_a_cancel_before_the_call_starts_is_kept(self) -> None:
        """呼び出しのスレッドが合図を作る前に届いた取り消しを捨てると、取り消された頼みが
        そのままアプリへ届き、許されて作品が変わる（PR #566 の Codex の指摘 P1）
        """
        stops: list[pipe.Cancel] = []

        def send(message: dict[str, Any], *, cancel: pipe.Cancel | None = None) -> dict[str, Any]:
            assert cancel is not None
            stops.append(cancel)
            if cancel.is_set():
                raise pipe.CancelledError(pipe.CANCELLED_MESSAGE)
            return reply_ok({"content": [{"type": "text", "text": "x"}], "isError": False})

        backend = PipeBackend(send)
        backend.cancel(5)
        result = backend.call_tool("add_text", {}, call_id=5)
        assert result["isError"] is True
        assert stops[0].is_set()
        # 覚えた取り消しは 1 度だけ効く 別の id の呼び出しには効かない
        assert backend.call_tool("add_text", {}, call_id=6)["isError"] is False
        assert not stops[1].is_set()

    def test_repeated_cancels_do_not_push_out_another(self) -> None:
        """同じ id の取り消しを何度も覚えると、呼び出しの前に届いた別の id の取り消しが列から
        押し出され、取り消された頼みがアプリへ届く（PR #566 の CodeRabbit の指摘）
        """
        stops: list[pipe.Cancel] = []

        def send(message: dict[str, Any], *, cancel: pipe.Cancel | None = None) -> dict[str, Any]:
            assert cancel is not None
            stops.append(cancel)
            return reply_ok({"content": [{"type": "text", "text": "x"}], "isError": False})

        backend = PipeBackend(send)
        backend.cancel("先")
        for _ in range(EARLY_CANCELS * 2):
            backend.cancel("後")
        backend.call_tool("add_text", {}, call_id="先")
        assert stops[0].is_set()

    def test_a_call_passes_the_name_and_arguments(self) -> None:
        """引数を詰め直すと、AI が書いた引数とアプリが受ける引数が食い違う"""
        sent: list[dict[str, Any]] = []

        def send(message: dict[str, Any]) -> dict[str, Any]:
            sent.append(message)
            return reply_ok({"content": [{"type": "text", "text": "x"}], "isError": False})

        backend = PipeBackend(send)
        backend.hello({"name": "codex-mcp-client", "version": "0.162.0"})
        assert backend.call_tool("list_clips", {"limit": 3})["isError"] is False
        # 名乗りと子の番号も渡す（#560） 渡さないと、外からの編集の窓と取り消しの名前に、
        # どの接続から来た頼みかが出ない
        client = {"name": "codex-mcp-client", "version": "0.162.0", "pid": os.getpid()}
        assert sent[1:] == [
            {
                "method": "tools/call",
                "params": {"name": "list_clips", "arguments": {"limit": 3}, "client": client},
            }
        ]


INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-06-18"},
}


#: 子の入口（``sashimono.app.main`` に ``--mcp``）を、試験ごとの名前のパイプへ向けて起こす
#: 既定の名前（ユーザーの SID）は、同じ機械で同じユーザーが走らせる物すべてで 1 つ CI の 3.12 と
#: 3.14 の組や本人のアプリと取り合い、別の送り手の hello が混ざった（PR #564 の CI） 名前を
#: 変える口は本体に足さず、子の中で名前の関数だけを差し替える
RELAY_CHILD = (
    "import sys\n"
    "from sashimono.external import pipe\n"
    "pipe.pipe_name = lambda sid=None: sys.argv[1]\n"
    "pipe._targets = lambda: [sys.argv[1]]\n"
    "from sashimono.app import main\n"
    "raise SystemExit(main(['sashimono', '--mcp']))\n"
)


def _relay(name: str, lines: list[dict[str, Any]]) -> subprocess.CompletedProcess[str]:
    return _child(RELAY_CHILD, lines, name)


def _test_name() -> str:
    return fresh_endpoint()


@pytest.fixture
def app_pipe() -> Iterator[tuple[str, list[dict[str, Any]]]]:
    """アプリの代わりの受け口 試験ごとの名前で受ける"""
    if not pipe.supported():
        pytest.skip("この OS には外の AI の通り道が無い")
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

    server = PipeServer(handle, name=_test_name())
    server.start()
    try:
        yield server.name, seen
    finally:
        server.stop()


def test_the_mcp_flag_relays_to_the_app(app_pipe: tuple[str, list[dict[str, Any]]]) -> None:
    """入口が --mcp を受けないと、外の AI が起こすたびに編集画面がもう 1 つ出る
    標準出力に JSON 以外が混ざると、外の AI は読めずに切る 子がアプリへ送る hello は初期化の 1 回
    """
    name, seen = app_pipe
    completed = _relay(
        name,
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
    # hello は初期化の 1 回で、ほかより先（初期化に答えるまで次の行を読まない） 残りの 2 つは
    # 別のスレッドで送るので、届く順は決まらない
    methods = [message["method"] for message in seen]
    assert methods[0] == "hello"
    assert sorted(methods[1:]) == ["tools/call", "tools/list"]


@pytest.mark.skipif(not pipe.supported(), reason="この OS には外の AI の通り道が無い")
def test_the_mcp_flag_without_the_app_says_so_and_ends() -> None:
    """アプリが無いのに待ち続けると、外の AI の起動が上限まで止まる"""
    completed = _relay(
        _test_name(), [INITIALIZE, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}]
    )
    assert completed.returncode == 1, completed.stderr
    (reply,) = map(json.loads, completed.stdout.splitlines())
    assert reply["id"] == 1
    assert reply["error"]["code"] == UNAVAILABLE
    assert "外の AI からの接続を受け付ける" in reply["error"]["message"]


@pytest.mark.skipif(
    sys.platform != "win32", reason="受け継いだハンドルから開き直すのは Windows だけ"
)
def test_missing_std_streams_are_reopened_from_inherited_handles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """窓のアプリの Python が標準入出力を作らずに起きても、親が継がせたパイプのハンドルから
    開き直さないと、外の AI がパイプを渡して起こしても --mcp が答えずに終わる
    """
    import msvcrt

    from sashimono.external.relay import standard_streams

    read_in, write_in = os.pipe()
    read_out, write_out = os.pipe()
    handles = {
        0xFFFFFFF6: msvcrt.get_osfhandle(read_in),  # type: ignore[attr-defined,unused-ignore]
        0xFFFFFFF5: msvcrt.get_osfhandle(write_out),  # type: ignore[attr-defined,unused-ignore]
    }
    monkeypatch.setattr(sys, "stdin", None)
    monkeypatch.setattr(sys, "stdout", None)
    streams = standard_streams(get_handle=handles.get)
    assert streams is not None
    reader, writer = streams
    try:
        os.write(write_in, b"ping\n")
        assert reader.readline() == b"ping\n"
        writer.write(b"pong\n")
        writer.flush()
        assert os.read(read_out, 5) == b"pong\n"
    finally:
        reader.close()
        writer.close()
        os.close(write_in)
        os.close(read_out)


def test_no_handles_means_no_streams(monkeypatch: pytest.MonkeyPatch) -> None:
    """受け継いだハンドルも無い（ダブルクリック）ときに開いたことにすると、話す相手の無いまま待つ"""
    from sashimono.external.relay import standard_streams

    monkeypatch.setattr(sys, "stdin", None)
    monkeypatch.setattr(sys, "stdout", None)
    assert standard_streams(get_handle=lambda _: None) is None


def test_calls_side_by_side_share_one_reconnection() -> None:
    """並べて呼んだ道具がそれぞれ名乗り直すと、後の名乗り直しが先に張った 1 本を閉じ、先の
    呼び出しの新しい接続まで切る（PR #568 の Codex の指摘） 名乗り直しは 1 回で、札を分け合う
    """
    import threading

    valid: set[str] = set()
    hellos: list[str] = []
    attaches: dict[str, Any] = {}
    stale_calls = threading.Barrier(2, timeout=60)
    lock = threading.Lock()

    def send(message: dict[str, Any], cancel: Any = None) -> dict[str, Any]:
        method = message["method"]
        params = message["params"]
        if method == "hello":
            with lock:
                token = f"t{len(hellos) + 1}"
                hellos.append(token)
                valid.add(token)
            return reply_ok({"session": token})
        if method == "attach":
            attaches[params["session"]] = cancel
            cancel_event = cancel
            while not cancel_event.is_set():
                threading.Event().wait(0.01)
            raise pipe.CancelledError(pipe.CANCELLED_MESSAGE)
        session = params.get("session")
        if session not in valid:
            # 2 つの呼び出しがそろって古い札で断られるようにする
            stale_calls.wait()
            return reply_error("session", "札が古い")
        return reply_ok({"content": [{"type": "text", "text": session}], "isError": False})

    backend = PipeBackend(send)
    backend.hello({"name": "codex", "version": "1"})
    valid.discard("t1")  # アプリを起動し直した
    results: list[dict[str, Any]] = []

    def call() -> None:
        results.append(backend.call_tool("get_project", {}))

    threads = [threading.Thread(target=call) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    backend.close()
    assert hellos == ["t1", "t2"]
    assert [result["content"][0]["text"] for result in results] == ["t2", "t2"]


def test_a_connection_cut_by_the_app_is_a_tool_failure_and_not_retried() -> None:
    """アプリが接続を切った（許しを取り消した）断りで名乗り直して呼び直すと、取り消した後に同じ
    編集をもう 1 度頼む 中の失敗として返すと、AI が本人に訳を伝えられない（PR #568）
    """
    sent: list[str] = []

    def send(message: dict[str, Any]) -> dict[str, Any]:
        sent.append(message["method"])
        return reply_error("closed", pipe.CUT_MESSAGE)

    result = PipeBackend(send).call_tool("add_text", {})
    assert result["isError"] is True
    assert "切りました" in result["content"][0]["text"]
    assert sent == ["tools/call"]
