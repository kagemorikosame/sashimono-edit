"""標準入出力の MCP の JSON-RPC（#559 :mod:`sashimono.external.mcp`）

道具の持ち主は偽物にして、話し方だけを見る 繋ぎ先のアプリとの中継は ``test_relay.py``
"""

from __future__ import annotations

import io
import json
import threading
from collections.abc import Callable
from typing import IO, Any

import pytest

from sashimono.external.mcp import (
    CLIENT_FIELD_LIMIT,
    INTERNAL_ERROR,
    INVALID_PARAMS,
    INVALID_REQUEST,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    PROTOCOL_VERSIONS,
    SERVER_BUSY,
    UNAVAILABLE,
    BackendError,
    McpServer,
)
from tests.waiting import wait_until

TOOL = {"name": "get_project", "description": "作品", "inputSchema": {"type": "object"}}


class FakeBackend:
    def __init__(self, *, reachable: bool = True) -> None:
        self.reachable = reachable
        self.calls: list[tuple[str, object]] = []
        self.hellos = 0
        self.clients: list[dict[str, str]] = []
        self.cancelled: list[str | int] = []

    def hello(self, client: dict[str, str]) -> None:
        self.hellos += 1
        self.clients.append(client)
        if not self.reachable:
            raise BackendError(UNAVAILABLE, "Sashimono Edit が起動していません")

    def list_tools(self) -> list[dict[str, Any]]:
        return [TOOL]

    def cancel(self, call_id: str | int) -> None:
        self.cancelled.append(call_id)

    def call_tool(
        self, name: str, arguments: object, *, call_id: str | int | None = None
    ) -> dict[str, Any]:
        self.calls.append((name, arguments))
        if name == "boom":
            raise RuntimeError("壊れた")
        if name == "missing":
            raise BackendError(INVALID_PARAMS, "そんな操作はありません: missing")
        return {"content": [{"type": "text", "text": "読んだ"}], "isError": False}


def _serve(
    lines: list[object | bytes], backend: FakeBackend, *, max_bytes: int = 10_000
) -> tuple[int, list[dict[str, Any]]]:
    raw = b"".join(
        (line if isinstance(line, bytes) else json.dumps(line).encode("utf-8")) + b"\n"
        for line in lines
    )
    out = io.BytesIO()
    code = McpServer(backend, name="sashimono", version="0.0.0", max_bytes=max_bytes).serve(
        io.BytesIO(raw), out
    )
    return code, [json.loads(line) for line in out.getvalue().splitlines()]


def _serve_apart(
    server: McpServer,
    raw: bytes,
    out: IO[bytes],
    *blocked: threading.Event,
    before_release: Callable[[], None] | None = None,
) -> int:
    """``serve`` を別のスレッドで走らせ、終わりの合図を待つ 止まったまま終わらなければ
    スレッドの居場所を書いて落とす 道具を止めている合図（``blocked``）は最後に必ず放す
    待つ作りが崩れて ``serve`` が道具を待ち続けても、試験は放す所まで進んで終われる
    ``before_release`` は放す前に見る物 ``serve`` が投げたら、その物をこのスレッドで投げ直す
    """
    box: dict[str, Any] = {}
    done = threading.Event()

    def run() -> None:
        try:
            box["code"] = server.serve(io.BytesIO(raw), out)
        except BaseException as exc:  # 試験のスレッドへ渡し直す
            box["error"] = exc
        finally:
            done.set()

    threading.Thread(target=run, daemon=True).start()
    try:
        wait_until(done.is_set, "serve の終わり")
        if "error" in box:
            raise box["error"]
        if before_release is not None:
            before_release()
    finally:
        for event in blocked:
            event.set()
    code = box["code"]
    assert isinstance(code, int)
    return code


def _request(request_id: int, method: str, params: dict[str, Any] | None = None) -> object:
    message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        message["params"] = params
    return message


def _by_id(replies: list[dict[str, Any]]) -> dict[object, dict[str, Any]]:
    return {reply.get("id"): reply for reply in replies}


INITIALIZE = _request(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})


class TestHandshake:
    def test_initialize_answers_the_asked_version_and_tools_only(self) -> None:
        """版を取り違えると、Claude Code や Codex が繋いだ直後に切る"""
        code, replies = _serve([INITIALIZE], FakeBackend())
        assert code == 0
        result = replies[0]["result"]
        assert result["protocolVersion"] == "2025-06-18"
        assert result["capabilities"] == {"tools": {"listChanged": False}}
        assert result["serverInfo"]["name"] == "sashimono"

    def test_the_batch_version_is_not_offered(self) -> None:
        """2025-03-26 は束を受けることを求める 束を断るのにその版で答えると、
        束で送った相手は答えを受け取れない
        """
        message = _request(1, "initialize", {"protocolVersion": "2025-03-26"})
        _, replies = _serve([message], FakeBackend())
        assert replies[0]["result"]["protocolVersion"] == PROTOCOL_VERSIONS[0]
        assert "2025-03-26" not in PROTOCOL_VERSIONS

    def test_the_clients_name_reaches_the_backend(self) -> None:
        """名乗りを渡さないと、外からの編集の窓と取り消しの名前に、どの AI の頼みかが出ない（#560）
        名乗りは相手が好きに書けるので、文字でない欄と長すぎる名前は落とす
        """
        backend = FakeBackend()
        message = _request(
            1,
            "initialize",
            {"clientInfo": {"name": "codex-mcp-client", "version": "0.162.0"}},
        )
        odd = _request(1, "initialize", {"clientInfo": {"name": "x" * 500, "version": 3}})
        _serve([message], backend)
        _serve([odd], backend)
        _serve([_request(1, "initialize", {})], backend)
        assert backend.clients[0] == {"name": "codex-mcp-client", "version": "0.162.0"}
        assert backend.clients[1] == {"name": "x" * CLIENT_FIELD_LIMIT, "version": ""}
        assert backend.clients[2] == {"name": "", "version": ""}

    def test_an_unknown_version_gets_the_newest(self) -> None:
        """知らない版をそのまま返すと、受けていない形で話すことになる"""
        message = _request(1, "initialize", {"protocolVersion": "1999-01-01"})
        _, replies = _serve([message], FakeBackend())
        assert replies[0]["result"]["protocolVersion"] == PROTOCOL_VERSIONS[0]

    def test_an_unreachable_app_is_reported_and_the_server_ends(self) -> None:
        """アプリが居ないのに繋がったふりをすると、外の AI が空の一覧のまま探し回る"""
        code, replies = _serve(
            [INITIALIZE, _request(2, "tools/list")], FakeBackend(reachable=False)
        )
        assert code == 1
        assert len(replies) == 1
        assert replies[0]["error"]["code"] == UNAVAILABLE
        assert "起動していません" in replies[0]["error"]["message"]

    def test_notifications_and_ping(self) -> None:
        """知らせに答えると、相手は知らない id の答えとして会話を切る"""
        _, replies = _serve(
            [
                INITIALIZE,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {}},
                _request(2, "ping"),
            ],
            FakeBackend(),
        )
        assert [reply["id"] for reply in replies] == [1, 2]
        assert replies[1]["result"] == {}


class TestTools:
    def test_list_and_call(self) -> None:
        """一覧と呼び出しの形が仕様と違うと、外の AI が道具を見つけられない"""
        backend = FakeBackend()
        _, replies = _serve(
            [
                INITIALIZE,
                _request(2, "tools/list"),
                _request(3, "tools/call", {"name": "get_project", "arguments": {"a": 1}}),
                _request(4, "tools/call", {"name": "get_project"}),
            ],
            backend,
        )
        answers = _by_id(replies)
        assert answers[2]["result"] == {"tools": [TOOL]}
        assert answers[3]["result"]["content"][0]["text"] == "読んだ"
        # 引数を省いたら空の object で呼ぶ（仕様では省ける）
        # 2 つは別のスレッドで動くので、届いた順は決まらない
        assert sorted(backend.calls, key=repr) == sorted(
            [("get_project", {"a": 1}), ("get_project", {})], key=repr
        )

    def test_an_unknown_tool_is_an_invalid_params_error(self) -> None:
        """知らない道具を結果として返すと、名前の誤りが道具の失敗に見える"""
        _, replies = _serve(
            [INITIALIZE, _request(2, "tools/call", {"name": "missing"})], FakeBackend()
        )
        assert _by_id(replies)[2]["error"]["code"] == INVALID_PARAMS

    def test_a_call_without_a_name_is_refused(self) -> None:
        """名前の無い呼び出しを通すと、持ち主へ None の名前が渡って落ちる"""
        backend = FakeBackend()
        _, replies = _serve([INITIALIZE, _request(2, "tools/call", {})], backend)
        assert _by_id(replies)[2]["error"]["code"] == INVALID_PARAMS
        assert backend.calls == []

    def test_a_broken_backend_answers_and_keeps_serving(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """答えずに落ちると、外の AI は答えの来ない問いで待ち続ける"""
        _, replies = _serve(
            [
                INITIALIZE,
                _request(2, "tools/call", {"name": "boom"}),
                _request(3, "tools/call", {"name": "get_project"}),
            ],
            FakeBackend(),
        )
        answers = _by_id(replies)
        assert answers[2]["error"]["code"] == INTERNAL_ERROR
        assert "result" in answers[3]
        assert "壊れた" in capsys.readouterr().err


class TestBrokenInput:
    def test_broken_json_is_a_parse_error_and_the_next_line_is_read(self) -> None:
        """壊れた 1 行で終わると、外の AI の誤り 1 つで繋ぎ直しになる"""
        _, replies = _serve([INITIALIZE, b"{broken", _request(2, "ping")], FakeBackend())
        assert replies[1] == {
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": PARSE_ERROR, "message": replies[1]["error"]["message"]},
        }
        assert replies[2]["id"] == 2

    def test_a_leading_bom_is_ignored(self) -> None:
        """PowerShell から流すと頭に BOM が付く 読めないと最初の initialize で繋がらない"""
        line = "﻿" + json.dumps(INITIALIZE)
        _, replies = _serve([line.encode("utf-8")], FakeBackend())
        assert replies[0]["result"]["protocolVersion"] == "2025-06-18"

    def test_a_line_over_the_limit_is_skipped_whole(self) -> None:
        """途中で読むのをやめると、残りの半分を次の 1 通として読んで断り続ける"""
        huge = _request(2, "tools/call", {"name": "get_project", "arguments": {"x": "あ" * 5000}})
        backend = FakeBackend()
        _, replies = _serve([INITIALIZE, huge, _request(3, "ping")], backend, max_bytes=1000)
        assert replies[1]["id"] is None
        assert replies[1]["error"]["code"] == INVALID_REQUEST
        assert "大きすぎます" in replies[1]["error"]["message"]
        assert replies[2]["id"] == 3
        # 大きすぎた呼び出しは道具を動かしていない
        assert backend.calls == []

    def test_batches_and_non_rpc_messages_are_refused(self) -> None:
        """束を受けると、仕様の版によって答え方が変わる"""
        _, replies = _serve(
            [INITIALIZE, [_request(2, "ping")], {"id": 3, "method": "ping"}, _request(4, "nope")],
            FakeBackend(),
        )
        assert replies[1]["error"]["code"] == INVALID_REQUEST
        assert replies[2] == {
            "jsonrpc": "2.0",
            "id": 3,
            "error": {"code": INVALID_REQUEST, "message": replies[2]["error"]["message"]},
        }
        assert replies[3]["error"]["code"] == METHOD_NOT_FOUND

    def test_params_must_be_an_object(self) -> None:
        """配列の params を通すと、名前を引く所で落ちる"""
        _, replies = _serve(
            [INITIALIZE, {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": [1]}],
            FakeBackend(),
        )
        assert replies[1]["error"]["code"] == INVALID_PARAMS


def test_a_slow_call_does_not_hold_up_ping() -> None:
    """送る前の確かめを待つ道具が、ほかの答え（ping）まで止めると、外の AI が切る"""
    release = threading.Event()
    answered = threading.Event()

    class SlowBackend(FakeBackend):
        def call_tool(
            self, name: str, arguments: object, *, call_id: str | int | None = None
        ) -> dict[str, Any]:
            # 秒で区切らず合図を待つ 合図は ping の答えを書いた時と、試験の終わり（finally）
            release.wait()
            return super().call_tool(name, arguments, call_id=call_id)

    class Stream(io.BytesIO):
        def write(self, data: Any) -> int:
            written = super().write(data)
            if b'"id": 3' in bytes(data):
                answered.set()
                release.set()
            return written

    lines = [INITIALIZE, _request(2, "tools/call", {"name": "get_project"}), _request(3, "ping")]
    raw = b"".join(json.dumps(line).encode() + b"\n" for line in lines)
    out = Stream()
    _serve_apart(McpServer(SlowBackend(), name="s", version="0"), raw, out, release)
    assert answered.is_set()
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    # ping は待っている呼び出しより先に、成功で答えている（断りの答えでも合図は立つので中身も見る）
    assert [reply["id"] for reply in replies] == [1, 3, 2]
    assert replies[1]["result"] == {}
    assert replies[2]["result"]["content"][0]["text"] == "読んだ"


def test_a_lone_surrogate_in_an_id_is_still_answered() -> None:
    """UTF-8 にできない id で書く所が投げると、答えが返らず会話が止まる"""
    # JSON の文字の中では \udcff と書いて届く（読むと単独のサロゲートになる）
    raw = '{"jsonrpc": "2.0", "id": "\\udcffあ", "method": "ping"}\n'.encode()
    out = io.BytesIO()
    McpServer(FakeBackend(), name="s", version="0").serve(io.BytesIO(raw), out)
    (reply,) = map(json.loads, out.getvalue().splitlines())
    assert reply["id"] == "\udcffあ"
    assert reply["result"] == {}


def test_waiting_calls_are_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    """上限が無いと、答えの来ない呼び出しの引数を持ったまま積み上がる 空いたらまた受ける"""
    from sashimono.external import mcp

    monkeypatch.setattr(mcp, "MAX_PENDING", 2)
    release = threading.Event()

    class SlowBackend(FakeBackend):
        def call_tool(
            self, name: str, arguments: object, *, call_id: str | int | None = None
        ) -> dict[str, Any]:
            if name == "slow":
                release.wait()
            return super().call_tool(name, arguments, call_id=call_id)

    class Stream(io.BytesIO):
        def write(self, data: Any) -> int:
            written = super().write(data)
            if b'"id": 4' in bytes(data):
                release.set()
            return written

    lines = [
        INITIALIZE,
        _request(2, "tools/call", {"name": "slow"}),
        _request(3, "tools/call", {"name": "slow"}),
        _request(4, "tools/call", {"name": "get_project"}),
    ]
    raw = b"".join(json.dumps(line).encode() + b"\n" for line in lines)
    out = Stream()
    _serve_apart(McpServer(SlowBackend(), name="s", version="0"), raw, out, release)
    answers = _by_id([json.loads(line) for line in out.getvalue().splitlines()])
    assert answers[4]["error"]["code"] == SERVER_BUSY
    assert "result" in answers[2] and "result" in answers[3]


def test_a_hung_app_does_not_keep_the_child_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    """相手が標準入力を閉じても答えを待ち続けると、外の AI を閉じた後も子が残る"""
    from sashimono.external import mcp

    monkeypatch.setattr(mcp, "EOF_GRACE", 0.2)
    never = threading.Event()

    class HungBackend(FakeBackend):
        def call_tool(
            self, name: str, arguments: object, *, call_id: str | int | None = None
        ) -> dict[str, Any]:
            never.wait()
            return super().call_tool(name, arguments, call_id=call_id)

    lines = [INITIALIZE, _request(2, "tools/call", {"name": "get_project"})]
    raw = b"".join(json.dumps(line).encode() + b"\n" for line in lines)
    out = io.BytesIO()

    def only_the_handshake() -> None:
        # 放す前に見る 放した後だと、止めていた呼び出しが答えを書きうる
        assert [json.loads(line)["id"] for line in out.getvalue().splitlines()] == [1]

    code = _serve_apart(
        McpServer(HungBackend(), name="s", version="0"),
        raw,
        out,
        never,
        before_release=only_the_handshake,
    )
    assert code == 0


def test_a_call_that_ends_within_the_grace_is_answered() -> None:
    """標準入力の終わりを読んですぐ戻ると、並べて送った呼び出しの答えを書かずに子が終わる
    猶予の待ちに入った合図の後で道具を放し、答えを書いてから戻ることを見る
    """
    release = threading.Event()
    waiting = threading.Event()

    class SlowBackend(FakeBackend):
        def call_tool(
            self, name: str, arguments: object, *, call_id: str | int | None = None
        ) -> dict[str, Any]:
            release.wait()
            return super().call_tool(name, arguments, call_id=call_id)

    server = McpServer(SlowBackend(), name="s", version="0")

    class Idle:
        """猶予の待ちに入ったら道具を放す"""

        def __init__(self, inner: threading.Condition) -> None:
            self.inner = inner

        def __enter__(self) -> bool:
            return self.inner.__enter__()

        def __exit__(self, *exc: Any) -> None:
            self.inner.__exit__(*exc)

        def notify_all(self) -> None:
            self.inner.notify_all()

        def wait_for(self, predicate: Callable[[], bool], timeout: float | None = None) -> bool:
            waiting.set()
            release.set()
            return self.inner.wait_for(predicate, timeout)

    server._idle = Idle(server._idle)  # type: ignore[assignment]  # 猶予の待ちに入った合図
    lines = [INITIALIZE, _request(2, "tools/call", {"name": "get_project"})]
    raw = b"".join(json.dumps(line).encode() + b"\n" for line in lines)
    out = io.BytesIO()
    assert _serve_apart(server, raw, out, release) == 0
    assert waiting.is_set()
    replies = _by_id([json.loads(line) for line in out.getvalue().splitlines()])
    assert replies[2]["result"]["content"][0]["text"] == "読んだ"


def test_a_hung_hello_does_not_keep_the_child_alive(monkeypatch: pytest.MonkeyPatch) -> None:
    """初期化の確かめで固まると、標準入力の終わりも読めず、外の AI を閉じた後も子が残る"""
    from sashimono.external import mcp

    monkeypatch.setattr(mcp, "HELLO_TIMEOUT", 0.2)
    never = threading.Event()

    class HungBackend(FakeBackend):
        def hello(self, client: dict[str, str]) -> None:
            never.wait()

    out = io.BytesIO()
    raw = json.dumps(INITIALIZE).encode() + b"\n"
    code = _serve_apart(McpServer(HungBackend(), name="s", version="0"), raw, out, never)
    assert code == 1
    (reply,) = map(json.loads, out.getvalue().splitlines())
    assert reply["error"]["code"] == UNAVAILABLE


def test_an_answer_after_the_end_is_dropped_quietly(monkeypatch: pytest.MonkeyPatch) -> None:
    """猶予を過ぎて戻った後に出来た答えを、閉じた出力へ書いて投げると、終わり際に裏のスレッドの
    失敗が残る（記録の係が拾い、作りの誤りと見分けが付かない）
    """
    from sashimono.external import mcp

    monkeypatch.setattr(mcp, "EOF_GRACE", 0.0)
    release = threading.Event()
    finished = threading.Event()
    caught: list[BaseException | None] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: caught.append(args.exc_value))

    class SlowBackend(FakeBackend):
        def call_tool(
            self, name: str, arguments: object, *, call_id: str | int | None = None
        ) -> dict[str, Any]:
            release.wait()
            try:
                return super().call_tool(name, arguments, call_id=call_id)
            finally:
                finished.set()

    lines = [INITIALIZE, _request(2, "tools/call", {"name": "get_project"})]
    raw = b"".join(json.dumps(line).encode() + b"\n" for line in lines)
    out = io.BytesIO()
    server = McpServer(SlowBackend(), name="s", version="0")
    try:
        assert _serve_apart(server, raw, out) == 0
        out.close()
        # 呼び出しのスレッドを掴んでおき、記録の係へ渡し終える（スレッドが終わる）まで待つ
        workers = [item for item in threading.enumerate() if item.name == "sashimono-mcp-call"]
    finally:
        release.set()
    wait_until(finished.is_set, "遅れた呼び出しの終わり")
    wait_until(lambda: not any(item.is_alive() for item in workers), "呼び出しのスレッドの終わり")
    assert workers
    assert caught == []


def test_non_json_numbers_are_a_parse_error() -> None:
    """JSON に無い数（NaN）を読むと、壊れた要求が成功の答えを受ける 次の行はいつもどおり"""
    _, replies = _serve(
        [
            INITIALIZE,
            b'{"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {"x": NaN}}',
            _request(3, "ping"),
        ],
        FakeBackend(),
    )
    assert replies[1]["id"] is None
    assert replies[1]["error"]["code"] == PARSE_ERROR
    assert replies[2] == {"jsonrpc": "2.0", "id": 3, "result": {}}


def test_a_request_without_id_or_method_is_invalid_not_a_notice() -> None:
    """method の無い・文字でない物を知らせとして捨てると、壊れた要求に何も返らない
    正しい知らせと、こちらが出していない問いへの答えには返さない
    """
    _, replies = _serve(
        [
            INITIALIZE,
            {"jsonrpc": "2.0", "method": 1},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 9, "result": {}},
            _request(2, "ping"),
        ],
        FakeBackend(),
    )
    assert [reply["id"] for reply in replies] == [1, None, 2]
    assert replies[1]["error"]["code"] == INVALID_REQUEST


def test_a_cancelled_call_is_stopped_and_not_answered() -> None:
    """取り消しを受け流すと、外の AI が諦めた後も許可の窓が残り、後で許すと知らない間に
    作品が変わる（#560） 取り消した要求に答えると、相手は知らない id の答えとして切りうる
    """
    release = threading.Event()
    started = threading.Event()

    class WaitingBackend(FakeBackend):
        def cancel(self, call_id: str | int) -> None:
            super().cancel(call_id)
            release.set()

        def call_tool(
            self, name: str, arguments: object, *, call_id: str | int | None = None
        ) -> dict[str, Any]:
            assert call_id == 2
            started.set()
            assert release.wait(30)
            return super().call_tool(name, arguments, call_id=call_id)

    class Lines(io.BytesIO):
        """取り消しの知らせは、呼び出しが始まってから届く"""

        def readline(self, size: int | None = -1) -> bytes:
            line = super().readline(size)
            if b"notifications/cancelled" in line:
                assert started.wait(30)
            return line

    backend = WaitingBackend()
    lines = [
        INITIALIZE,
        _request(2, "tools/call", {"name": "add_text"}),
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}},
        # 同じ id の取り消しは 1 度だけ持ち主へ渡す（PR #566 の CodeRabbit の指摘）
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}},
        # 知らない id と答え終えた id の取り消しは何もしない
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 99}},
        _request(3, "ping"),
    ]
    raw = b"".join(json.dumps(line).encode() + b"\n" for line in lines)
    out = io.BytesIO()
    McpServer(backend, name="s", version="0").serve(Lines(raw), out)
    ids = [json.loads(line)["id"] for line in out.getvalue().splitlines()]
    assert ids == [1, 3]
    assert backend.cancelled == [2]
