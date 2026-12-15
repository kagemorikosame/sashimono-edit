"""外の AI からの問いに答えるアプリの側の受け口（#559 :mod:`sashimono.ai.remote`）

本物のブリッジと本物の名前付きパイプを通し、``--mcp`` の側（:mod:`sashimono.external.relay`）は
このプロセスの中で動かす 画面のスレッドの代わりに、試験のスレッドがブリッジの仕事を拾う
"""

from __future__ import annotations

import io
import json
import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from functools import partial
from typing import Any

import pytest

from sashimono.ai.bridge import EditorBridge
from sashimono.ai.operations import QUIET_READS, REGISTRY
from sashimono.ai.outbound import ASKED, SendChoice
from sashimono.ai.remote import EDITS, EXPOSED, ExternalBridge, RemoteAccess, RemoteService
from sashimono.ai.safety import Safety
from sashimono.core.io.serialize import json_text
from sashimono.external import pipe
from sashimono.external.limits import MAX_MESSAGE_BYTES
from sashimono.external.mcp import INVALID_PARAMS, McpServer
from sashimono.external.relay import PipeBackend
from tests.ai.conftest import FakeHost
from tests.ai.remote_clients_helpers import AllowingBook


def _snapshot(host: FakeHost) -> str:
    """作品の中身の写し 断った問いで作品が変わっていないかを比べる"""
    return json_text(host.project, default=str)


class Pumping:
    """画面のスレッドの代わり 止めるまでブリッジの仕事を拾い続ける"""

    def __init__(self, bridge: EditorBridge) -> None:
        self._bridge = bridge
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        #: 画面のスレッド役の番号
        self.ident = self._thread.ident

    def _run(self) -> None:
        while not self._stop.wait(0.005):
            self._bridge.pump()

    def close(self) -> None:
        self._stop.set()
        self._thread.join(5)


@dataclass
class Linked:
    host: FakeHost
    bridge: EditorBridge
    name: str
    invoked: list[str]
    #: 画面のスレッド役の番号
    pumping: int | None

    def mcp(self, *messages: dict[str, Any]) -> dict[object, dict[str, Any]]:
        """``--mcp`` の子と同じ道で問い、id ごとの答えを返す"""
        lines = [
            {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}},
            *messages,
        ]
        raw = b"".join(json.dumps(line).encode("utf-8") + b"\n" for line in lines)
        out = io.BytesIO()
        backend = PipeBackend(partial(pipe.request, name=self.name))
        try:
            McpServer(backend, name="sashimono", version="0").serve(io.BytesIO(raw), out)
        finally:
            backend.close()
        return {reply["id"]: reply for reply in map(json.loads, out.getvalue().splitlines())}


def _call(request_id: int, name: str, arguments: object = None) -> dict[str, Any]:
    params: dict[str, Any] = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": params}


@pytest.fixture
def linked(host: FakeHost) -> Iterator[Linked]:
    if not pipe.supported():
        pytest.skip("この OS には外の AI の通り道が無い")
    bridge = ExternalBridge(host)
    # 送る前の確かめの窓はこの試験では出さない（窓の道は test_external_access で見る）
    bridge.set_send_choices(dict.fromkeys(ASKED, SendChoice.ALLOW))
    invoked: list[str] = []

    def invoke(operation: Any, arguments: dict[str, Any]) -> object:
        invoked.append(operation.name)
        return bridge.invoke(operation, arguments)

    name = pipe.pipe_name(f"test-{uuid.uuid4().hex[:12]}")
    access = RemoteAccess(RemoteService(invoke, clients=AllowingBook()).handle, name=name)
    assert access.set_enabled(True) == ""
    pumping = Pumping(bridge)
    try:
        yield Linked(host, bridge, name, invoked, pumping.ident)
    finally:
        pumping.close()
        access.close()


def test_the_list_holds_reading_tools_and_undoable_edits(linked: Linked) -> None:
    """取り消せない操作が一覧に出ると、外の AI が許可の窓 1 つで上書き保存や書き出しまでする
    読み取りの印を付け違えると、外の AI が作品を変える道具を確かめずに呼ぶ（#560）
    """
    replies = linked.mcp({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    tools = replies[1]["result"]["tools"]
    names = [tool["name"] for tool in tools]
    assert names == [spec.name for spec in REGISTRY.specs(EXPOSED)]
    assert set(names) == QUIET_READS | EDITS
    # 区分が読み取りでも、人と分け合う置き場（コピー・選択・再生位置）を変える道具と、
    # 人に尋ねる道具（外からは答えの来ない問いになる）は出さない 取り消せない操作も出さない
    for hidden in ("save_project", "copy_clips", "select_clips", "seek", "ask_user", "undo"):
        assert hidden not in names
    for tool in tools:
        operation = REGISTRY.find(tool["name"])
        assert operation is not None
        assert operation.safety in (Safety.READ_ONLY, Safety.UNDOABLE)
        # スキーマは書き換えずに渡す（契約の約束）
        assert tool["inputSchema"] == operation.schema
        hints = tool["annotations"]
        assert hints["readOnlyHint"] is (operation.safety is Safety.READ_ONLY)
        # 外の AI の道具が触るのは起動中のアプリの作品だけ 真のままだと、Codex は読み取りでない
        # 道具をネットに触れる物として確かめる（#561）
        assert hints["openWorldHint"] is False


def test_the_project_and_its_clips_can_be_read(linked: Linked) -> None:
    """読めないと、外の AI は保存していない作品の様子を何も知らずに答える"""
    before = _snapshot(linked.host)
    replies = linked.mcp(_call(1, "get_project"), _call(2, "list_clips", {}))
    project = json.loads(replies[1]["result"]["content"][0]["text"])
    assert replies[1]["result"]["isError"] is False
    assert project["fps"]
    clips = json.loads(replies[2]["result"]["content"][0]["text"])
    assert clips, "クリップの一覧が空"
    # 2 つは別のスレッドで呼ぶので、届く順は決まらない
    assert sorted(linked.invoked) == ["get_project", "list_clips"]
    assert _snapshot(linked.host) == before


def test_the_calls_run_on_the_pumping_thread(linked: Linked) -> None:
    """パイプのスレッドで操作を動かすと、画面の描画と取り合ってアプリが落ちる"""
    seen: list[int] = []
    original = type(linked.host).selected_clips

    def selected_clips(host: FakeHost) -> tuple[Any, ...]:
        seen.append(threading.get_ident())
        return original.fget(host)  # type: ignore[no-any-return,attr-defined]

    # どのスレッドで読まれたかを見る
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(type(linked.host), "selected_clips", property(selected_clips))
        replies = linked.mcp(_call(1, "get_selection"))
    assert replies[1]["result"]["isError"] is False
    assert seen and set(seen) == {linked.pumping}


@pytest.mark.parametrize(
    "name",
    [operation.name for operation in REGISTRY if not EXPOSED(operation)] + ["x"],
)
def test_hidden_tools_cannot_be_called_by_name(linked: Linked, name: str) -> None:
    """名前を知っていれば呼べると、一覧から外しても上書き保存・書き出し・外へ送る道具や、
    人と分け合う置き場を変える道具を外から動かせる 知らない名前と同じ文で断る
    （違う文にすると、出していない道具の名前を外から探り当てられる）
    """
    before = _snapshot(linked.host)
    history = linked.host.document.history_labels
    replies = linked.mcp(_call(1, name, {"clip_id": "c1", "frame": 10}))
    error = replies[1]["error"]
    assert error["code"] == INVALID_PARAMS
    assert error["message"] == f"そんな操作はありません: {name}"
    assert linked.invoked == []
    assert _snapshot(linked.host) == before
    assert linked.host.document.history_labels == history


def test_bad_arguments_are_a_tool_failure_that_changes_nothing(linked: Linked) -> None:
    """引数の誤りを中の失敗にすると、AI が直し方を読めず同じ呼び方を続ける"""
    before = _snapshot(linked.host)
    replies = linked.mcp(_call(1, "get_clip", {"nope": 1}), _call(2, "get_project", [1, 2]))
    for request_id in (1, 2):
        result = replies[request_id]["result"]
        assert result["isError"] is True
        assert result["content"][0]["type"] == "text"
    assert "引数" in replies[1]["result"]["content"][0]["text"]
    assert linked.invoked == []
    assert _snapshot(linked.host) == before


def test_broken_and_oversized_messages_leave_the_app_serving(linked: Linked) -> None:
    """壊れた 1 通や大きすぎる 1 通で受け口が落ちると、本人がアプリを起動し直すまで繋がらない"""
    before = _snapshot(linked.host)
    handle = pipe._open(linked.name, 2.0)
    try:
        pipe._client_write(handle, pipe._HEADER.pack(MAX_MESSAGE_BYTES + 1))
        (size,) = pipe._HEADER.unpack(pipe._client_read(handle, pipe._HEADER.size))
        answer = pipe._decode(pipe._client_read(handle, size))
    finally:
        handle.close()
    assert answer["error"]["kind"] == "invalid"
    assert "大きすぎます" in answer["error"]["message"]
    replies = linked.mcp(_call(1, "get_selection"))
    assert replies[1]["result"]["isError"] is False
    assert _snapshot(linked.host) == before


def test_turned_off_means_no_pipe(host: FakeHost) -> None:
    """切っても受け口が残ると、設定で断ったつもりの人の作品が外から読める"""
    if not pipe.supported():
        pytest.skip("この OS には外の AI の通り道が無い")
    name = pipe.pipe_name(f"test-{uuid.uuid4().hex[:12]}")
    access = RemoteAccess(
        RemoteService(EditorBridge(host).invoke, clients=AllowingBook()).handle, name=name
    )
    assert access.set_enabled(False) == ""
    with pytest.raises(pipe.NotRunningError):
        pipe.request({"method": "hello"}, name=name)
    assert access.set_enabled(True) == ""
    assert access.listening
    assert pipe.request({"method": "hello"}, name=name)["result"]["app"] == "Sashimono Edit"
    assert access.set_enabled(False) == ""
    assert not access.listening
    with pytest.raises(pipe.NotRunningError):
        pipe.request({"method": "hello"}, name=name)


def test_a_taken_name_is_reported(host: FakeHost) -> None:
    """2 つ目の Sashimono が黙って開けずにいると、設定を入れたのに繋がらない訳が分からない"""
    if not pipe.supported():
        pytest.skip("この OS には外の AI の通り道が無い")
    name = pipe.pipe_name(f"test-{uuid.uuid4().hex[:12]}")
    first = RemoteAccess(
        RemoteService(EditorBridge(host).invoke, clients=AllowingBook()).handle, name=name
    )
    second = RemoteAccess(
        RemoteService(EditorBridge(host).invoke, clients=AllowingBook()).handle, name=name
    )
    try:
        assert first.set_enabled(True) == ""
        assert "先にあります" in second.set_enabled(True)
        assert not second.listening
    finally:
        first.close()
        second.close()
