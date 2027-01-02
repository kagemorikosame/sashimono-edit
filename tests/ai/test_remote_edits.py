"""外の AI からの取り消せる編集と、その許可（#560 :class:`sashimono.ai.remote.ExternalBridge`）

本物のブリッジと本物の名前付きパイプを通し、``--mcp`` の側（:mod:`sashimono.external.relay`）は
このプロセスの中で動かす 画面のスレッドの代わりに、試験のスレッドがブリッジの仕事を拾い、
許可の窓に決めた答えを返す
"""

from __future__ import annotations

import io
import json
import os
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Any, cast

import pytest

from sashimono.ai.bridge import Approval
from sashimono.ai.host import ToolError
from sashimono.ai.operations import REGISTRY
from sashimono.ai.outbound import (
    ASKED,
    TEXT_MARK,
    Outbound,
    SendAnswer,
    SendChoice,
    SendRequest,
)
from sashimono.ai.remote import (
    CHANGED_REFUSAL,
    EDITS,
    EXPOSED,
    HELD_BACK,
    PATH_ARGUMENTS,
    REOPENED_REFUSAL,
    SCENE_CHANGED_REFUSAL,
    SHELF_EDITS,
    Caller,
    EditOrder,
    ExternalBridge,
    RemoteAccess,
    RemoteService,
    exposed,
    history_label,
    outside_reason,
    undoable_edit,
    visible_text,
)
from sashimono.core.commands import AddNotes, RenameProject
from sashimono.core.commands.history import Author
from sashimono.core.material_library import (
    CATEGORY_SOUND_EFFECT,
    CATEGORY_VIDEO,
    LibraryFolder,
    MaterialLibrary,
)
from sashimono.core.model import Note, Project
from sashimono.external import pipe
from sashimono.external.mcp import McpServer
from sashimono.external.relay import PipeBackend
from tests.ai.conftest import FakeHost
from tests.ai.remote_clients_helpers import AllowingBook, session_token
from tests.ai.test_look_tools import _EXO_IMAGE
from tests.ai.test_remote import _call, _snapshot
from tests.ipc_names import fresh_endpoint
from tests.waiting import wait_until

pytestmark = pytest.mark.skipif(not pipe.supported(), reason="この OS には外の AI の通り道が無い")

#: 試験の外の AI の名乗り
CLIENT = {"name": "codex-test", "version": "9.9"}
#: 長い上限 止まったまま終わらない崩れを見つけるためだけに置く
GUARD = 60.0


@dataclass
class Screen:
    """画面のスレッドの代わり ブリッジの仕事を拾い、許可と送ってよいかに決めた答えを返す"""

    bridge: ExternalBridge
    #: 許可の頼みへの答え 真で許す、偽で断る、``None`` は答えずに置く（時間切れを待つ）
    approve: Callable[[Approval], bool | None] = lambda approval: True
    send: Callable[[SendRequest], SendAnswer | None] = lambda request: SendAnswer.UNTIL_CLOSE
    approvals: list[Approval] = field(default_factory=list)
    sends: list[SendRequest] = field(default_factory=list)
    #: 答えた後に、許可が通ったか（畳まれた後の許可は通らない）
    allowed: list[bool] = field(default_factory=list)
    _stop: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        while not self._stop.wait(0.005):
            self.bridge.pump()
            approval = self.bridge.take_approval()
            if approval is not None:
                self.approvals.append(approval)
                answer = self.approve(approval)
                if answer is True:
                    self.allowed.append(approval.allow())
                elif answer is False:
                    approval.deny()
            request = self.bridge.take_send_request()
            if request is not None:
                self.sends.append(request)
                chosen = self.send(request)
                if chosen is not None:
                    request.reply(chosen)

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(5)


@dataclass
class Outside:
    host: FakeHost
    bridge: ExternalBridge
    screen: Screen
    name: str
    clients: AllowingBook

    def mcp(self, *messages: dict[str, Any]) -> dict[object, dict[str, Any]]:
        """``--mcp`` の子と同じ道で問い、id ごとの答えを返す 名乗りは :data:`CLIENT`"""
        lines = [
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {"clientInfo": CLIENT},
            },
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

    def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """道具を 1 つ呼び、結果（``content`` と ``isError``）を返す"""
        reply = self.mcp(_call(1, name, arguments))[1]
        assert "result" in reply, reply
        result: dict[str, Any] = reply["result"]
        return result


@pytest.fixture
def outside(host: FakeHost) -> Iterator[Outside]:
    bridge = ExternalBridge(host)
    # 送る前の確かめの窓は、確かめる試験だけが出す
    bridge.set_send_choices(dict.fromkeys(ASKED, SendChoice.ALLOW))
    bridge.wait_seconds = GUARD
    name = fresh_endpoint()
    clients = AllowingBook()
    access = RemoteAccess(RemoteService(bridge.invoke, clients=clients).handle, name=name)
    assert access.set_enabled(True) == ""
    screen = Screen(bridge)
    screen.start()
    try:
        yield Outside(host, bridge, screen, name, clients)
    finally:
        screen.close()
        access.close()
        bridge.cancel()


def _text(result: dict[str, Any]) -> str:
    return str(result["content"][0]["text"])


# --- 出す物の決め方 ---


def test_every_undoable_edit_is_either_exposed_or_held_back_with_a_reason() -> None:
    """道具を足したときに決めないまま外へ出ると、コピーの置き場を書き換える道具や、
    許可の後に裏で作品を変える道具まで外の AI が呼べる 出さない物は訳を残す
    """
    undoable = {operation.name for operation in REGISTRY if undoable_edit(operation)}
    assert undoable == EDITS | HELD_BACK.keys()
    assert not EDITS & HELD_BACK.keys()
    assert all(reason.strip() for reason in HELD_BACK.values())


def test_the_exposed_edits_come_from_the_marks() -> None:
    """名前だけで出すと、挙げた道具を後から取り消せない操作に変えたときに黙って外へ出る"""
    for operation in REGISTRY:
        if operation.name in EDITS:
            assert exposed(operation) is undoable_edit(operation) is True
        if operation.irreversible or operation.asks or operation.asks_first is not None:
            assert not exposed(operation), operation.name
    # 名前を挙げてあっても、人に尋ねる印を付けたら出さない
    sample = REGISTRY.find("add_text")
    assert sample is not None
    assert not exposed(replace(sample, asks=True))


@pytest.mark.parametrize(
    "name",
    [
        # 取り消せない操作・お金のかかる送信（ナレーションは声のエンジンへ送る）・質問と計画
        "save_project",
        "save_project_as",
        "export_video",
        "open_project",
        "new_project",
        "generate_narration",
        "export_subtitles",
        "ask_user",
        "set_plan",
        "update_plan_step",
        "ungroup_clips",
        *sorted(HELD_BACK),
    ],
)
def test_irreversible_sending_and_question_tools_are_never_exposed(name: str) -> None:
    """外に出すと、許可の窓 1 つで上書き保存・書き出し・声のエンジンへの送信までされる"""
    operation = REGISTRY.find(name)
    assert operation is not None
    assert not EXPOSED(operation)


def test_tools_that_take_places_are_listed() -> None:
    """場所を受け取る道具を数え漏らすと、範囲の外のファイルをアプリが代わりに開いて読む"""
    place_keys = {"path", "paths", "folder", "file", "files"}
    for operation in REGISTRY:
        if not EXPOSED(operation) or not operation.writes:
            continue
        keys = set(operation.schema.get("properties", {}))
        taking = {key for key in keys if key in place_keys or key.endswith(("_path", "_folder"))}
        assert taking <= set(PATH_ARGUMENTS.get(operation.name, ())), operation.name
    for name in (*PATH_ARGUMENTS, *SHELF_EDITS):
        assert name in EDITS


# --- 許可と取り消し ---


def test_an_allowed_edit_lands_once_and_undo_takes_it_back(outside: Outside) -> None:
    """許した編集が取り消しで戻らないと、外の AI に任せた結果を本人が直せない
    取り消しの名前に出し所が無いと、どの接続の編集かが分からない
    """
    before = _snapshot(outside.host)
    labels = outside.host.document.history_labels
    result = outside.call("add_text", {"text": "外から足した字幕", "at_frame": 0})
    assert result["isError"] is False, result
    after = outside.host.document.history_labels
    assert len(after) == len(labels) + 1
    assert after[-1].startswith("〔外の AI codex-test〕")
    assert "テキスト" in after[-1]
    # アプリの中の AI の段と分ける（同じ印だと、アプリの中の AI の取り消しが外の編集まで戻す）
    assert outside.host.document.undo_by is Author.EXTERNAL
    (approval,) = outside.screen.approvals
    assert approval.tool == "add_text"
    assert "codex-test 9.9" in approval.source and "プロセス" in approval.source
    assert approval.deadline is not None
    outside.host.document.undo()
    assert _snapshot(outside.host) == before


def test_a_refused_edit_changes_nothing(outside: Outside) -> None:
    """断ったのに作品が変わると、許可の窓が飾りになる"""
    outside.screen.approve = lambda approval: False
    before = _snapshot(outside.host)
    labels = outside.host.document.history_labels
    result = outside.call("add_text", {"text": "断る", "at_frame": 0})
    assert result["isError"] is True
    assert "許可しませんでした" in _text(result)
    assert "作品は変えていません" in _text(result)
    assert _snapshot(outside.host) == before
    assert outside.host.document.history_labels == labels


def test_a_late_approval_is_refused_and_changes_nothing(outside: Outside) -> None:
    """待つ長さを過ぎた頼みを後から許して通すと、外の AI が諦めた後に知らない間に作品が変わる"""
    outside.bridge.wait_seconds = 0.5
    outside.screen.approve = lambda approval: None
    before = _snapshot(outside.host)
    started = time.monotonic()
    result = outside.call("add_text", {"text": "時間切れ", "at_frame": 0})
    assert time.monotonic() - started < GUARD
    assert result["isError"] is True
    assert "待っても返事がありませんでした" in _text(result)
    (approval,) = outside.screen.approvals
    assert approval.done.is_set()
    # 畳んだ後に押しても通らない
    assert approval.allow() is False
    assert _snapshot(outside.host) == before


def test_a_hung_up_caller_changes_nothing_even_if_allowed_later(outside: Outside) -> None:
    """外の AI が切れた後に許して通すと、頼んだ相手の居ない所で作品が変わる"""
    outside.screen.approve = lambda approval: None
    before = _snapshot(outside.host)
    message = {
        "method": "tools/call",
        "params": {
            "name": "add_text",
            "arguments": {"text": "切れる", "at_frame": 0},
            "client": {**CLIENT, "pid": 1},
            "session": session_token(outside.name, {**CLIENT, "pid": 1}),
        },
    }
    handle = pipe._open(outside.name, 2.0)
    try:
        pipe._client_write(handle, pipe._encode(message, 1 << 20))
        wait_until(lambda: bool(outside.screen.approvals), "許可の頼み")
    finally:
        handle.close()
    (approval,) = outside.screen.approvals
    wait_until(approval.done.is_set, "許可の頼みが畳まれる")
    assert "切れました" in approval.reason
    assert approval.allow() is False
    assert _snapshot(outside.host) == before


def test_revoking_the_connection_stops_a_call_waiting_for_the_window(outside: Outside) -> None:
    """許しを取り消しても待っている編集が残ると、取り消した後に本人が窓で許して（自動で承認なら
    窓も出ずに）作品が変わる（PR #568 の Codex P1） 切った接続の呼び出しだけを止める
    """
    outside.screen.approve = lambda approval: None
    before = _snapshot(outside.host)
    token = session_token(outside.name, {**CLIENT, "pid": 1})
    box: dict[str, Any] = {}

    def call() -> None:
        box["answer"] = pipe.request(
            {
                "method": "tools/call",
                "params": {
                    "name": "add_text",
                    "arguments": {"text": "取り消した後", "at_frame": 0},
                    "client": {**CLIENT, "pid": 1},
                    "session": token,
                },
            },
            name=outside.name,
        )

    worker = threading.Thread(target=call, daemon=True)
    worker.start()
    wait_until(lambda: bool(outside.screen.approvals), "許可の頼み")
    # 設定の一覧から取り消したときと同じ道（帳面が接続を切る）
    outside.clients.set_remembered([(CLIENT["name"], "2026-12-01T00:00:00")])
    outside.clients.set_remembered([])
    (approval,) = outside.screen.approvals
    wait_until(approval.done.is_set, "許可の頼みが畳まれる")
    # 待つ長さ（GUARD）を過ぎて畳まれたのではなく、切ったから畳まれた
    assert "切れました" in approval.reason
    assert approval.allow() is False
    worker.join(GUARD)
    # 作品の中身ではなく断りが届く（作った後に切ったので、受け口が断りに替える）
    assert _refusal_text(box["answer"])
    assert _snapshot(outside.host) == before


def test_revoking_stops_an_auto_approved_edit_waiting_for_the_app_ai(outside: Outside) -> None:
    """自動で承認でも、アプリの中の AI の作業を待つ間に取り消した接続の編集は動かさない
    待つ所が接続の切れを見ないと、取り消した後に確かめなしで作品が変わる（PR #568）
    """
    outside.bridge.auto_approve = True
    outside.bridge.order.set_inside_working(True)
    before = _snapshot(outside.host)
    token = session_token(outside.name, {**CLIENT, "pid": 1})
    box: dict[str, Any] = {}

    def call() -> None:
        box["answer"] = pipe.request(
            {
                "method": "tools/call",
                "params": {
                    "name": "add_text",
                    "arguments": {"text": "取り消した後", "at_frame": 0},
                    "client": {**CLIENT, "pid": 1},
                    "session": token,
                },
            },
            name=outside.name,
        )

    worker = threading.Thread(target=call, daemon=True)
    worker.start()
    try:
        # 通して待ち始めたら（帳面が呼び出しを覚えたら）切る
        wait_until(
            lambda: any(session.calls for session in outside.clients._sessions.values()),
            "通した呼び出し",
        )
        outside.clients.end_all()
        worker.join(GUARD)
    finally:
        outside.bridge.order.set_inside_working(False)
    # 待つ長さを過ぎた断り（作業中です）ではなく、切ったことの断り
    refusal = _refusal_text(box["answer"])
    assert "切" in refusal
    assert "作業中" not in refusal
    assert _snapshot(outside.host) == before


def _refusal_text(answer: dict[str, Any]) -> str:
    """パイプの答えが断りなら、その文 道具の失敗（isError）でも、受け口の断り（error）でもよい"""
    if answer.get("ok") is True:
        result = answer["result"]
        assert result["isError"] is True, result
        return _text(result)
    error = answer["error"]
    assert error["kind"] == "closed", error
    return str(error["message"])


class _CancelAfterAsking(io.BytesIO):
    """外の AI の入力 取り消しの知らせは、許可の窓が出てから届く"""

    def __init__(self, raw: bytes, screen: Screen) -> None:
        super().__init__(raw)
        self._screen = screen

    def readline(self, size: int | None = -1) -> bytes:
        line = super().readline(size)
        if b"notifications/cancelled" in line:
            wait_until(lambda: bool(self._screen.approvals), "許可の頼み")
        return line


def test_a_cancelled_call_folds_the_window_and_changes_nothing(outside: Outside) -> None:
    """取り消しを受け流すと、外の AI が諦めた後も窓が残り、後で許すと知らない間に作品が変わる"""
    outside.screen.approve = lambda approval: None
    before = _snapshot(outside.host)
    lines = [
        {"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"clientInfo": CLIENT}},
        _call(7, "add_text", {"text": "取り消す", "at_frame": 0}),
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 7}},
    ]
    raw = b"".join(json.dumps(line).encode("utf-8") + b"\n" for line in lines)
    out = io.BytesIO()
    backend = PipeBackend(partial(pipe.request, name=outside.name))
    McpServer(backend, name="sashimono", version="0").serve(
        _CancelAfterAsking(raw, outside.screen), out
    )
    replies = [json.loads(line) for line in out.getvalue().splitlines()]
    # 取り消した要求には答えない
    assert [reply["id"] for reply in replies] == [0]
    (approval,) = outside.screen.approvals
    wait_until(approval.done.is_set, "許可の頼みが畳まれる")
    assert "切れました" in approval.reason
    # 窓に後から答えても通らない
    assert approval.allow() is False
    assert _snapshot(outside.host) == before


def test_the_app_ai_undo_stops_before_an_outside_edit(outside: Outside) -> None:
    """アプリの中の AI の取り消しが外の編集まで戻すと、本人が窓で許した編集が、外の AI に
    頼んでいない会話の中で消える 飛ばして奥を戻しても、履歴は 1 本なので外の編集も戻る
    """
    from sashimono.ai.operations import find_operation

    outside.bridge.auto_approve = True
    host = outside.host
    undo = find_operation("undo")
    assert undo is not None
    assert outside.call("add_text", {"text": "外から", "at_frame": 0})["isError"] is False
    with_outside = _snapshot(host)
    with pytest.raises(ToolError) as caught:
        undo(host, {})
    assert "外の AI" in str(caught.value)
    assert _snapshot(host) == with_outside
    # 上にアプリの中の AI の段があれば、それだけ戻して外の段の手前で止める
    add_marker = find_operation("add_markers")
    assert add_marker is not None
    add_marker(host, {"markers": [{"frame": 3, "label": "中"}]})
    result = undo(host, {"steps": 2})
    assert isinstance(result, dict)
    assert len(result["undone"]) == 1
    assert "外の AI" in result["stopped"]
    assert _snapshot(host) == with_outside


def test_a_request_from_before_reopening_is_refused(outside: Outside, loaded: Project) -> None:
    """別の作品を開いた後に前の作品へ向けた頼みを通すと、開いた作品を知らない編集で変える"""
    other = replace(loaded, name="別の作品")

    def reopen(approval: Approval) -> bool:
        # 窓を出している間に本人が別の作品を開いた
        outside.host.document.reset(other)
        return True

    outside.screen.approve = reopen
    result = outside.call("add_text", {"text": "古い頼み", "at_frame": 0})
    assert result["isError"] is True
    assert _text(result).startswith(REOPENED_REFUSAL.split(" ")[0])
    assert outside.host.document.project is other
    assert outside.host.document.history_labels == ()


def test_a_change_while_waiting_refuses_the_edit(outside: Outside) -> None:
    """許可を待つ間に別の編集が入った作品へ、許した時の頼みを当てると、本人が見て許した物と違う
    作品を変える 差し替えの回数は段を積んでも変わらないので、作品と履歴で見る（PR #566 の
    CodeRabbit の指摘）
    """
    document = outside.host.document

    def edit_then_allow(approval: Approval) -> bool:
        # 窓を出している間に、別の編集（自動で承認にした別の外の頼みなど）が入った
        document.execute(RenameProject("割り込み"), by=Author.PERSON)
        return True

    outside.screen.approve = edit_then_allow
    result = outside.call("add_text", {"text": "前の作品へ", "at_frame": 0})
    assert result["isError"] is True
    assert _text(result) == CHANGED_REFUSAL
    assert document.history_labels == (RenameProject("x").label,)


def test_a_scene_switch_while_waiting_refuses_the_edit(outside: Outside) -> None:
    """許可を待つ間に開いているシーンが切り替わったのに動かすと、本人が許した所と別のシーンへ
    編集が入る（PR #566 の CodeRabbit の指摘）
    """

    def switch_then_allow(approval: Approval) -> bool:
        # 窓を出している間に本人が別のシーンを開いた形
        outside.host.scene = cast(Any, "別のシーン")
        return True

    outside.screen.approve = switch_then_allow
    before = outside.host.document.history_labels
    result = outside.call("add_text", {"text": "前のシーンへ", "at_frame": 0})
    outside.host.scene = None
    assert result["isError"] is True
    assert _text(result) == SCENE_CHANGED_REFUSAL
    assert outside.host.document.history_labels == before


def test_an_app_ai_that_ends_after_the_deadline_still_refuses(outside: Outside) -> None:
    """締め切りの後に手が空いた頼みを通すと、自動で承認のときは窓も出ずに、外の AI が諦めた後に
    作品が変わる 締め切りを手が空いたかより先に見る（PR #566 の CodeRabbit の指摘）
    """
    seconds = 0.3

    class LateOrder(EditOrder):
        def wait_idle(self, timeout: float) -> bool:
            # 締め切りを過ぎてから手が空いた形
            time.sleep(seconds + 0.2)
            return True

    order = LateOrder()
    order.set_inside_working(True)
    outside.bridge.order = order
    outside.bridge.wait_seconds = seconds
    outside.bridge.auto_approve = True
    before = _snapshot(outside.host)
    result = outside.call("add_text", {"text": "遅れた", "at_frame": 0})
    assert result["isError"] is True
    assert "作業中です" in _text(result)
    assert _snapshot(outside.host) == before


def test_answers_after_the_caller_left_are_not_kept() -> None:
    """切れた後に押された答えを受けると、画面が「アプリを閉じるまで送る」を覚え、次の外の接続へ
    尋ねずに送る 許しも、相手の居ない所で作品を変える（PR #566 の CodeRabbit の指摘）
    """
    gone = threading.Event()
    gone.set()
    request = SendRequest(tool="add_text", kinds=(Outbound.TEXT,), gone=gone)
    assert request.reply(SendAnswer.UNTIL_CLOSE) is False
    assert request.answer is None and "切れました" in request.reason
    approval = Approval(tool="add_text", summary="", arguments={}, gone=gone)
    assert approval.allow() is False
    assert "切れました" in approval.reason


def test_a_stuck_screen_job_still_returns(host: FakeHost, monkeypatch: pytest.MonkeyPatch) -> None:
    """画面が仕事を動かし始めた後に止まったら期限なく待つと、素材の読み取りが止まっただけで外の
    呼び出しが返らない 待ち切れないときは、作品が変わりうると書いて返す（PR #566 の CodeRabbit）
    """
    from sashimono.ai import bridge as bridge_module

    bridge = ExternalBridge(host)
    release = threading.Event()
    started = threading.Event()
    claimed = threading.Event()

    class Done(threading.Event):
        """仕事の終わりの合図 1 回目の待ちは、画面が仕事を拾い終えてから時間切れにする

        秒で区切ると、画面のスレッドが拾う前に 1 回目の待ちが切れ、拾う前の諦めの道を通る
        （PR #566 の CodeRabbit の指摘） 順を合図で決める
        """

        waits = 0

        def wait(self, timeout: float | None = None) -> bool:
            self.waits += 1
            if self.waits == 1:
                wait_until(claimed.is_set, "画面が仕事を拾う")
                return False
            # 2 回目は、仕事が止まったまま時間切れにする
            return False

    class Work(bridge_module._Work):
        def claim(self) -> bool:
            taken = super().claim()
            claimed.set()
            return taken

    def stuck() -> None:
        started.set()
        release.wait()

    def make(run: Any) -> Any:
        return Work(run=run, done=Done())

    # 仕事の合図を差し替える
    monkeypatch.setattr(bridge_module, "_Work", make)
    pumping = threading.Thread(target=lambda: wait_until(started.is_set, "仕事", step=bridge.pump))
    pumping.start()
    try:
        with pytest.raises(ToolError, match="後で作品が変わるかもしれません"):
            bridge.call(stuck)
    finally:
        release.set()
        pumping.join(GUARD)


def test_an_open_step_refuses_the_edit(outside: Outside) -> None:
    """アプリの中の AI の指示の段の中で動かすと、外の編集がその指示の取り消しに混ざる"""
    document = outside.host.document

    def start_inside(approval: Approval) -> bool:
        # 窓を出している間に本人がアプリの中の AI へ指示を送った
        document.begin_checkpoint("アプリの中の指示", by=Author.AI)
        return True

    outside.screen.approve = start_inside
    before = _snapshot(outside.host)
    try:
        result = outside.call("add_text", {"text": "割り込み", "at_frame": 0})
    finally:
        document.end_checkpoint()
    assert result["isError"] is True
    assert "途中だったので" in _text(result)
    assert _snapshot(outside.host) == before


def test_auto_approval_skips_the_window(outside: Outside) -> None:
    """自動で承認を入れても窓が出ると、外の AI に任せて席を外した人の所で毎回止まる"""
    outside.bridge.auto_approve = True
    result = outside.call("add_text", {"text": "任せた", "at_frame": 0})
    assert result["isError"] is False
    assert outside.screen.approvals == []


# --- アプリの中の AI との順番 ---


def test_the_edit_waits_for_the_app_ai_and_then_runs(outside: Outside) -> None:
    """アプリの中の AI が応えている間に断ると、外の AI が何度も頼み直す 待たずに動かすと、
    アプリの中の AI の指示の途中に外の編集が割り込む 待つ所に着いてから、作業が終わるまで
    動かさず、終わったら 1 度だけ動かす（PR #566 の CodeRabbit の指摘で強めた）
    """
    reached = threading.Event()

    class WatchedOrder(EditOrder):
        def wait_idle(self, seconds: float) -> bool:
            reached.set()
            return super().wait_idle(seconds)

    order = WatchedOrder()
    order.set_inside_working(True)
    outside.bridge.order = order
    outside.bridge.auto_approve = True
    host = outside.host
    applied: list[str] = []
    original = host.apply_commands

    def watched(commands: list[Any], label: str) -> None:
        applied.append(label)
        original(commands, label)

    host.apply_commands = watched  # type: ignore[method-assign]
    box: dict[str, Any] = {}
    done = threading.Event()

    def call() -> None:
        try:
            box["result"] = outside.call("add_text", {"text": "待った", "at_frame": 0})
        finally:
            done.set()

    threading.Thread(target=call, daemon=True).start()
    wait_until(reached.is_set, "アプリの中の AI を待つ所")
    # 待つ所に着いた後も、作業中は動かない（待つ一区切りより長く見る）
    assert not done.wait(0.5)
    assert applied == []
    order.set_inside_working(False)
    wait_until(done.is_set, "外の編集の答え")
    assert box["result"]["isError"] is False, box["result"]
    assert len(applied) == 1


def test_the_edit_gives_up_when_the_app_ai_keeps_working(outside: Outside) -> None:
    """待ち切れないまま待ち続けると、外の AI の時間切れを越え、諦めた後に作品が変わる"""
    outside.bridge.order.set_inside_working(True)
    outside.bridge.wait_seconds = 0.4
    before = _snapshot(outside.host)
    result = outside.call("add_text", {"text": "待ち切れない", "at_frame": 0})
    assert result["isError"] is True
    assert "作業中" in _text(result)
    assert outside.screen.approvals == []
    assert _snapshot(outside.host) == before


def test_reads_do_not_wait_for_the_app_ai(outside: Outside) -> None:
    """読むだけの道具まで待たせると、アプリの中の AI が応える間は外の AI が何も読めない"""
    outside.bridge.order.set_inside_working(True)
    outside.bridge.wait_seconds = 0.4
    result = outside.call("get_project", {})
    assert result["isError"] is False


# --- 送ってよいかの窓 ---


def test_the_send_window_names_the_outside_destination(outside: Outside) -> None:
    """送り先がアプリの中の Claude と同じ文面だと、Anthropic へ送るつもりで別の会社の AI へ送る
    待つ長さも許可と同じ締め切りに入る（窓ごとに伸ばすと外の AI の時間切れを越える）
    """
    outside.bridge.set_send_choices(dict.fromkeys(ASKED, SendChoice.ASK))
    outside.screen.send = lambda request: SendAnswer.DENY
    before = _snapshot(outside.host)
    result = outside.call("add_text", {"text": "送るか", "at_frame": 0})
    assert result["isError"] is True
    (request,) = outside.screen.sends
    assert request.source.startswith("codex-test")
    assert request.deadline is not None
    text = request.text()
    assert "外の AI（codex-test" in text
    assert "Claude）ではなく" in text
    assert "Anthropic" not in text
    # 送らないと答えたので、許可も尋ねず作品も変えない
    assert outside.screen.approvals == []
    assert _snapshot(outside.host) == before


def test_the_app_ai_send_window_is_unchanged() -> None:
    """アプリの中の AI の文面まで変えると、Anthropic へ送ることが窓から読めなくなる"""
    text = SendRequest(tool="get_project", kinds=(Outbound.FILES,)).text()
    assert "Anthropic" in text
    assert "外の AI" not in text


# --- 範囲の外の場所 ---


def test_a_place_outside_is_refused_before_it_is_read(outside: Outside, tmp_path: Path) -> None:
    """範囲の外のファイルをアプリが開くと、外の AI が自分では読めない物をアプリを通して読める
    開いてから断ると、無いかどうかまで答えてしまう
    """
    outside.bridge.auto_approve = True
    project_folder = tmp_path / "作品"
    project_folder.mkdir()
    outside.host.saved_at = project_folder / "作品.sme"
    secret = tmp_path / "外" / "秘密.mp4"
    secret.parent.mkdir()
    secret.write_bytes(b"x")
    before = _snapshot(outside.host)
    for place in (str(secret), str(project_folder / ".." / "外" / "秘密.mp4"), f"{secret}:stream"):
        result = outside.call("import_media", {"paths": [place]})
        assert result["isError"] is True, place
        assert "外のファイルは使えません" in _text(result)
    result = outside.call("relink_media", {"media_id": "m1", "path": str(secret)})
    assert result["isError"] is True
    assert outside.host.probed == []
    assert _snapshot(outside.host) == before


def test_a_place_inside_the_project_folder_is_read(outside: Outside, tmp_path: Path) -> None:
    """範囲の中まで断ると、作品のフォルダに置いた素材も外の AI から読み込めない"""
    outside.bridge.auto_approve = True
    outside.host.saved_at = tmp_path / "作品.sme"
    inside = tmp_path / "素材.mp4"
    inside.write_bytes(b"x")
    result = outside.call("import_media", {"paths": [str(inside)], "pool_only": True})
    assert result["isError"] is False, result
    assert outside.host.probed == [inside]


def test_a_new_reference_outside_is_taken_back(outside: Outside, tmp_path: Path) -> None:
    """道具が範囲の外のファイルを指すように作品を変えたのに残すと、引数を見るだけの守りを
    すり抜けた場所（エフェクトの画像の欄など）を、描くたびにアプリが読む
    """
    outside.bridge.auto_approve = True
    outside.host.saved_at = tmp_path / "作品.sme"
    inside = tmp_path / "素材.mp4"
    inside.write_bytes(b"x")
    probe_result = outside.host.probe_result
    assert probe_result is not None
    # 道具が範囲の外の場所を素材に入れた形（引数は範囲の中）
    outside.host.probe_result = probe_result
    original = outside.host.probe

    def elsewhere(path: Path) -> Any:
        return replace(original(path), path=tmp_path.parent / "外の素材.mp4")

    outside.host.probe = elsewhere  # type: ignore[method-assign]
    before = _snapshot(outside.host)
    labels = outside.host.document.history_labels
    result = outside.call("import_media", {"paths": [str(inside)], "pool_only": True})
    assert result["isError"] is True
    assert "外のファイルは使えません" in _text(result)
    assert _snapshot(outside.host) == before
    assert outside.host.document.history_labels == labels


def test_a_model_from_outside_never_opens_its_files_outside_the_range(
    outside: Outside, tmp_path: Path
) -> None:
    """外の AI が範囲の中に置いた OBJ が、範囲の外の MTL と絵を指していると、描く時にアプリの権限で
    開いてしまう（#654 の CodeRabbit の講評） 置いた時は外の物を開かずに記録として返し、描く時も
    OBJ のフォルダの外は開かない
    """
    from sashimono.core.model_scope import ModelScope
    from sashimono.engine.shapes3d import load_model

    outside.bridge.auto_approve = True
    project_folder = tmp_path / "作品"
    project_folder.mkdir()
    outside.host.saved_at = project_folder / "作品.sme"
    secret = tmp_path / "外"
    secret.mkdir()
    (secret / "秘密.mtl").write_text("newmtl red\nKd 1 0 0\nmap_Kd 秘密.png\n", encoding="utf-8")
    (project_folder / "近く.mtl").write_text(
        "newmtl near\nKd 0 1 0\nmap_Kd ../外/秘密.png\n", encoding="utf-8"
    )
    obj = project_folder / "形.obj"
    obj.write_text(
        "mtllib ../外/秘密.mtl\nmtllib 近く.mtl\nv 0 0 0\nv 1 0 0\nv 0 1 0\n"
        "usemtl red\nf 1 2 3\nusemtl near\nf 1 2 3\n",
        encoding="utf-8",
    )
    result = outside.call("add_model_file", {"file": str(obj)})
    assert result["isError"] is False, result
    answer = json.loads(_text(result))
    unread = {Path(place).resolve() for place in answer["unread_model_files"]}
    assert unread == {(secret / "秘密.mtl").resolve(), (secret / "秘密.png").resolve()}
    models = [
        clip.source
        for track in outside.host.document.project.timeline.tracks
        for clip in track.clips
        if clip.source is not None and clip.source.kind == "model_3d"
    ]
    assert len(models) == 1 and models[0].params.get("outside_ai") is True
    # 描く時の読み方 範囲の外の MTL は開かず（赤が付かない）、中の MTL の色は付く
    model = load_model(obj, False, scope=ModelScope.of(outside.host.saved_at, (), ()))
    assert model is not None
    assert {place.resolve() for place in model.refused} == unread
    colors = {tuple(round(float(c), 2) for c in row[8:11]) for row in model.vertices}
    assert (0.0, 1.0, 0.0) in colors and (1.0, 0.0, 0.0) not in colors
    assert all(texture is None for texture, _first, _count in model.parts)


def _model_clips(project: Project) -> list[Any]:
    timelines = [project.timeline, *(scene.timeline for scene in project.scenes)]
    return [
        clip
        for timeline in timelines
        for track in timeline.tracks
        for clip in track.clips
        if clip.source is not None and clip.source.kind == "model_3d"
    ]


def test_a_model_moved_outside_by_set_param_is_never_opened(
    outside: Outside, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """外の AI が、本人の置いたモデルの file を set_param で範囲の外の OBJ へ替えると、範囲で断る
    前にモデルの中（MTL と絵）を調べるために OBJ を読んでしまう（#654 の CodeRabbit の講評）
    断る編集では範囲の外の OBJ を 1 バイトも読まない
    """
    from sashimono.core.commands import AddClip
    from sashimono.core.model import Clip, GeneratedSource
    from sashimono.effects.sources import MODEL

    host = outside.host
    project_folder = tmp_path / "作品"
    project_folder.mkdir()
    host.saved_at = project_folder / "作品.sme"
    (project_folder / "中.obj").write_text("v 0 0 0\n", encoding="utf-8")
    secret = tmp_path / "外.obj"
    secret.write_text("mtllib 外.mtl\nv 0 0 0\n", encoding="utf-8")
    source = GeneratedSource(
        kind=MODEL.kind, params={**MODEL.default_params(), "file": str(project_folder / "中.obj")}
    )
    track = host.project.timeline.tracks[0]
    clip = Clip(timeline_start=100000, duration=10, source=source)
    host.apply_commands([AddClip(track.id, clip)], "本人が置いた")
    opened: list[Path] = []
    plain = os.open

    def watched(path: object, flags: int, *args: object, **kwargs: object) -> int:
        opened.append(Path(str(path)))
        return plain(path, flags, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(os, "open", watched)
    outside.bridge.auto_approve = True
    result = outside.call(
        "set_param",
        {"clip_id": str(clip.id), "target": "source", "name": "file", "value": str(secret)},
    )
    assert result["isError"] is True, result
    assert "外のファイルは使えません" in _text(result)
    assert all(path.resolve() != secret.resolve() for path in opened)


def test_a_main_model_sharing_an_id_with_a_scene_model_is_marked(
    outside: Outside, tmp_path: Path
) -> None:
    """本編と場面に同じ番号のモデルのクリップがある作品で、外の AI が本編のモデルの file を替える
    と、番号だけで集めた一覧では場面の物が本編の物を上書きし、本編のモデルに外の AI の印が付かない
    （#654 の CodeRabbit） 印が無いと、描く時に AI に使わせない場所の MTL と絵まで読む
    """
    from sashimono.core.commands import AddClip, AddScene
    from sashimono.core.model import Clip, GeneratedSource, Scene, Timeline, Track, TrackKind
    from sashimono.effects.sources import MODEL

    host = outside.host
    project_folder = tmp_path / "作品"
    project_folder.mkdir()
    host.saved_at = project_folder / "作品.sme"
    for name in ("a.obj", "b.obj"):
        (project_folder / name).write_text("v 0 0 0\n", encoding="utf-8")

    def model(name: str) -> GeneratedSource:
        return GeneratedSource(
            kind=MODEL.kind, params={**MODEL.default_params(), "file": str(project_folder / name)}
        )

    main_clip = Clip(timeline_start=100000, duration=10, source=model("a.obj"))
    scene_clip = replace(main_clip, source=model("a.obj"))
    scene = Scene(
        "場面",
        Timeline(
            rate=host.project.timeline.rate,
            tracks=(Track(name="V1", kind=TrackKind.VIDEO, clips=(scene_clip,)),),
        ),
    )
    track = host.project.timeline.tracks[0]
    host.apply_commands([AddClip(track.id, main_clip), AddScene(scene)], "本人が置いた")
    outside.bridge.auto_approve = True
    result = outside.call(
        "set_param",
        {
            "clip_id": str(main_clip.id),
            "target": "source",
            "name": "file",
            "value": str(project_folder / "b.obj"),
        },
    )
    assert result["isError"] is False, result
    project = host.document.project
    main = next(
        clip for track in project.timeline.tracks for clip in track.clips if clip.id == main_clip.id
    )
    assert main.source is not None
    assert main.source.params.get("file") == str(project_folder / "b.obj")
    assert main.source.params.get("outside_ai") is True


def test_two_models_sharing_an_id_in_one_timeline_are_never_left_unmarked(
    outside: Outside, tmp_path: Path
) -> None:
    """同じタイムラインに同じ番号のモデルのクリップが 2 本ある壊れた作品 外の AI が file を替える
    と、番号で当てる命令は最初の 1 本を変え、見張りは後の 1 本を見るので、変わった物に印が付かない
    （#654 の CodeRabbit） 外の AI の置いた file の物は、どれも印が付いているか、編集ごと断る
    """
    from sashimono.core.commands import AddClip, AddTrack
    from sashimono.core.model import Clip, GeneratedSource, Track, TrackKind
    from sashimono.effects.sources import MODEL

    host = outside.host
    project_folder = tmp_path / "作品"
    project_folder.mkdir()
    host.saved_at = project_folder / "作品.sme"
    for name in ("a.obj", "b.obj"):
        (project_folder / name).write_text("v 0 0 0\n", encoding="utf-8")
    source = GeneratedSource(
        kind=MODEL.kind, params={**MODEL.default_params(), "file": str(project_folder / "a.obj")}
    )
    first = Clip(timeline_start=100000, duration=10, source=source)
    second = Track(name="V9", kind=TrackKind.VIDEO)
    host.apply_commands(
        [
            AddClip(host.project.timeline.tracks[0].id, first),
            AddTrack(second),
            AddClip(second.id, replace(first, timeline_start=200000)),
        ],
        "本人が置いた",
    )
    twins = [
        clip
        for track in host.project.timeline.tracks
        for clip in track.clips
        if clip.id == first.id
    ]
    assert len(twins) == 2
    outside.bridge.auto_approve = True
    result = outside.call(
        "set_param",
        {
            "clip_id": str(first.id),
            "target": "source",
            "name": "file",
            "value": str(project_folder / "b.obj"),
        },
    )
    changed = [
        clip.source
        for track in host.document.project.timeline.tracks
        for clip in track.clips
        if clip.source is not None
        and clip.source.params.get("file") == str(project_folder / "b.obj")
    ]
    assert all(found.params.get("outside_ai") is True for found in changed), result
    assert result["isError"] is True or changed, result


def test_the_unread_files_match_what_the_renderer_refuses(outside: Outside, tmp_path: Path) -> None:
    """外の AI が置いたモデルの、置いた時に返す unread_model_files と、描く時に開かない物は同じ
    決まりで決める（#654 の CodeRabbit の講評）
    - 作品のフォルダの中でも OBJ のフォルダの外（``../materials``）は、描く時に開かないので返す
    - AI に使わせる登録のフォルダの中の、使わせない分類で登録した子のフォルダの物は、描く時も
      開かない（いちばん深い登録の決まり）
    """
    from sashimono.core.model_scope import ModelScope
    from sashimono.engine.shapes3d import load_model

    outside.bridge.auto_approve = True
    host = outside.host
    project_folder = tmp_path / "作品"
    (project_folder / "models").mkdir(parents=True)
    (project_folder / "materials").mkdir()
    host.saved_at = project_folder / "作品.sme"
    (project_folder / "materials" / "a.mtl").write_text("newmtl a\nKd 1 0 0\n", encoding="utf-8")
    first = project_folder / "models" / "a.obj"
    first.write_text("mtllib ../materials/a.mtl\nv 0 0 0\n", encoding="utf-8")

    shared = tmp_path / "共有"
    private = shared / "非公開"
    private.mkdir(parents=True)
    (shared / "b.mtl").write_text("newmtl b\nKd 0 1 0\nmap_Kd 非公開/b.png\n", encoding="utf-8")
    (private / "b.png").write_bytes(b"not read")
    (private / "c.mtl").write_text("newmtl c\nKd 0 0 1\n", encoding="utf-8")
    second = shared / "b.obj"
    # 絵は OBJ が使う材質の物だけを数えるので、面に b を使わせる
    second.write_text(
        "mtllib b.mtl\nmtllib 非公開/c.mtl\nv 0 0 0\nv 1 0 0\nv 0 1 0\nusemtl b\nf 1 2 3\n",
        encoding="utf-8",
    )
    host.material = MaterialLibrary(
        folders=(
            LibraryFolder(str(shared), CATEGORY_SOUND_EFFECT),
            LibraryFolder(str(private), CATEGORY_VIDEO),
        ),
        ai_categories=(CATEGORY_SOUND_EFFECT,),
    )
    scope = ModelScope.of(
        host.saved_at,
        ((str(shared), CATEGORY_SOUND_EFFECT), (str(private), CATEGORY_VIDEO)),
        (CATEGORY_SOUND_EFFECT,),
    )
    for obj in (first, second):
        result = outside.call("add_model_file", {"file": str(obj)})
        assert result["isError"] is False, result
        unread = {
            Path(place).resolve() for place in json.loads(_text(result))["unread_model_files"]
        }
        model = load_model(obj, False, scope=scope)
        assert model is not None
        assert {place.resolve() for place in model.refused} == unread
    assert unread == {(private / "c.mtl").resolve(), (private / "b.png").resolve()}
    first_model = load_model(first, False, scope=scope)
    assert first_model is not None
    assert {place.resolve() for place in first_model.refused} == {
        (project_folder / "materials" / "a.mtl").resolve()
    }


def test_an_outside_image_in_a_value_never_reaches_the_screen(
    outside: Outside, tmp_path: Path
) -> None:
    """範囲の外の画像を値の欄（画像合成の image_file）へ入れる命令を当ててから確かめると、編集画面が
    当てた所で作品をプレビューの先読みへ渡し、確かめて戻す前に画像を読み始める（PR #566 の
    Codex の指摘 P1） 当てる前に、試しに当てた作品で確かめ、編集画面の口へ渡さない
    """
    from sashimono.ai.operations import find_operation

    host = outside.host
    host.saved_at = tmp_path / "作品.sme"
    add_effect = find_operation("add_effect")
    assert add_effect is not None
    clip = next(clip for track in host.project.timeline.tracks for clip in track.clips)
    added = add_effect(host, {"clip_id": str(clip.id), "kind": "image_blend"})
    assert isinstance(added, dict)
    secret = tmp_path.parent / "外の画像.png"
    applied: list[str] = []
    original = host.apply_commands

    def watched(commands: list[Any], label: str) -> None:
        applied.append(label)
        original(commands, label)

    host.apply_commands = watched  # type: ignore[method-assign]
    outside.bridge.auto_approve = True
    before = _snapshot(host)
    result = outside.call(
        "set_param",
        {
            "clip_id": str(clip.id),
            "effect_id": str(added["effect_id"]),
            "name": "image_file",
            "value": str(secret),
        },
    )
    assert result["isError"] is True, result
    assert "外のファイルは使えません" in _text(result)
    # 編集画面の口へは渡っていない（先読みにも届かない）
    assert applied == []
    assert _snapshot(host) == before


def test_relinking_from_outside_does_not_search_for_the_others(
    outside: Outside, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """付け替えで残りの見つからない素材を自動で探すと、候補（付け替え先のフォルダから作った場所）を
    道具が開く口を通さずに直に開き、範囲の外のファイルを読む（PR #566 の Codex の指摘 P1）
    """
    from sashimono.ai import operations
    from sashimono.engine.relink_check import plan_relink as original

    searched: list[bool] = []

    def watched(*args: Any, search: bool = True, **kwargs: Any) -> Any:
        searched.append(search)
        return original(*args, search=search, **kwargs)

    monkeypatch.setattr(operations, "plan_relink", watched)
    outside.bridge.auto_approve = True
    outside.host.saved_at = tmp_path / "作品.sme"
    chosen = tmp_path / "本編.mp4"
    chosen.write_bytes(b"x")
    media = outside.host.document.project.media[0]
    for asked in (None, True):
        arguments: dict[str, Any] = {"media_id": str(media.id), "path": str(chosen)}
        if asked is not None:
            arguments["search_others"] = asked
        outside.call("relink_media", arguments)
    assert searched == [False, False]


@pytest.mark.parametrize("person_redo", [False, True])
def test_a_taken_back_edit_leaves_no_redo(
    outside: Outside, tmp_path: Path, person_redo: bool
) -> None:
    """断って戻した編集がやり直しの履歴に残ると、本人が Ctrl+Y を押しただけで、範囲の確かめを
    通らずに範囲の外を指す編集が入る 本人が前に戻した物のやり直しも、断った編集で消える
    （PR #566 の Codex の指摘）
    """
    document = outside.host.document
    if person_redo:
        document.execute(RenameProject("本人が戻した名前"), by=Author.PERSON)
        document.undo()
    redo_before = document.redo_label
    outside.bridge.auto_approve = True
    outside.host.saved_at = tmp_path / "作品.sme"
    inside = tmp_path / "素材.mp4"
    inside.write_bytes(b"x")
    original = outside.host.probe

    def elsewhere(path: Path) -> Any:
        # 道具が範囲の外の場所を素材に入れた形（引数は範囲の中）
        return replace(original(path), path=tmp_path.parent / "外の素材.mp4")

    outside.host.probe = elsewhere  # type: ignore[method-assign]
    before = _snapshot(outside.host)
    result = outside.call("import_media", {"paths": [str(inside)], "pool_only": True})
    assert result["isError"] is True
    assert _snapshot(outside.host) == before
    assert document.redo_label == redo_before
    if person_redo:
        document.redo()
        assert document.project.name == "本人が戻した名前"
    else:
        assert not document.can_redo


def test_the_readable_places(host: FakeHost, tmp_path: Path) -> None:
    """範囲を広く取ると外の AI が本人のどのファイルでも読み込め、狭すぎると登録したフォルダの
    効果音も使えない AI に使わせない分類の登録フォルダは、AI の道具と同じく見せない
    """
    sounds = tmp_path / "効果音"
    private = tmp_path / "非公開"
    for folder in (sounds, private):
        folder.mkdir()
    host.material = MaterialLibrary(
        folders=(
            LibraryFolder(str(sounds), CATEGORY_SOUND_EFFECT),
            LibraryFolder(str(private), CATEGORY_VIDEO),
        ),
        ai_categories=(CATEGORY_SOUND_EFFECT,),
    )
    assert outside_reason(host, str(sounds / "a.wav")) == ""
    assert outside_reason(host, str(private / "a.mp4"))
    host.saved_at = tmp_path / "作品" / "作品.sme"
    assert outside_reason(host, str(tmp_path / "作品" / "a.mp4")) == ""
    assert outside_reason(host, str(tmp_path / "作品" / ".." / "非公開" / "a.mp4"))
    # 相対の場所は、作品を保存していても断る（道具はカレントディレクトリから開くので、
    # 作品のフォルダから解いて確かめても、開く物と食い違う PR #566 の Codex の指摘）
    for relative in ("a.mp4", "..\\非公開\\a.mp4", "C:a.mp4", "\\a.mp4"):
        assert "絶対の場所" in outside_reason(host, relative), relative
    # 作品のフォルダは、登録の分類に関わらず使える
    assert outside_reason(host, str(tmp_path / "作品" / "b.mp4")) == ""
    # 形の誤りは道具に断らせる
    assert outside_reason(host, 3) == ""


def test_folders_that_differ_only_in_case_are_told_apart() -> None:
    """大文字と小文字をそろえて比べると、大文字と小文字を区別するフォルダの中の別のフォルダ
    （``Foo`` と ``foo``）を、登録したフォルダの中と見誤る（PR #566 の CodeRabbit の指摘）
    解いた場所はファイルシステムの本当の書き方になるので、そろえずに比べてよい
    """
    from sashimono.ai.remote import _inside

    root = Path("C:/Data/Foo")
    assert _inside(Path("C:/Data/Foo/a.png"), root)
    assert _inside(root, root)
    assert not _inside(Path("C:/Data/foo/a.png"), root)
    assert not _inside(Path("C:/Data/Foobar/a.png"), root)


def test_a_folder_not_for_ai_inside_one_for_ai_stays_closed(host: FakeHost, tmp_path: Path) -> None:
    """AI に使わせる分類の登録フォルダの中に、使わせない分類で登録したフォルダがあるとき、外側の
    登録だけで通すと、本人が AI に使わせないと決めたファイルを外の AI が作品へ取り込める
    （PR #566 の CodeRabbit の指摘） いちばん深い登録の分類で決める
    """
    media = tmp_path / "素材"
    private = media / "非公開"
    open_again = private / "公開"
    open_again.mkdir(parents=True)
    host.material = MaterialLibrary(
        folders=(
            LibraryFolder(str(media), CATEGORY_SOUND_EFFECT),
            LibraryFolder(str(private), CATEGORY_VIDEO),
            LibraryFolder(str(open_again), CATEGORY_SOUND_EFFECT),
        ),
        ai_categories=(CATEGORY_SOUND_EFFECT,),
    )
    assert outside_reason(host, str(media / "a.wav")) == ""
    assert outside_reason(host, str(private / "a.mp4"))
    assert outside_reason(host, str(open_again / "a.wav")) == ""


def test_a_relative_place_cannot_reach_the_current_folder(
    outside: Outside, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """相対の場所を作品のフォルダから解いて確かめ、道具には文字のまま渡すと、道具はアプリの
    カレントディレクトリから開き、範囲の外のファイルを読める（PR #566 の Codex の指摘 P1）
    """
    outside.bridge.auto_approve = True
    project_folder = tmp_path / "作品"
    project_folder.mkdir()
    (project_folder / "secret.mp4").write_bytes(b"x")
    outside.host.saved_at = project_folder / "作品.sme"
    elsewhere = tmp_path / "カレント"
    elsewhere.mkdir()
    (elsewhere / "secret.mp4").write_bytes(b"x")
    monkeypatch.chdir(elsewhere)
    before = _snapshot(outside.host)
    for tool, arguments in (
        ("import_media", {"paths": ["secret.mp4"]}),
        ("relink_media", {"media_id": "m1", "path": "secret.mp4"}),
        ("import_objects", {"path": "secret.exo"}),
    ):
        result = outside.call(tool, arguments)
        assert result["isError"] is True, tool
        assert "絶対の場所" in _text(result)
    assert outside.host.probed == []
    assert _snapshot(outside.host) == before


def test_the_tool_opens_the_place_that_was_checked(outside: Outside, tmp_path: Path) -> None:
    """確かめた場所と違う書き方のまま道具へ渡すと、道具の解き方次第で別のファイルを開く
    確かめて解いた絶対の場所を、そのまま道具へ渡す
    """
    outside.bridge.auto_approve = True
    outside.host.saved_at = tmp_path / "作品.sme"
    (tmp_path / "素材").mkdir()
    inside = tmp_path / "素材" / "a.mp4"
    inside.write_bytes(b"x")
    written = str(tmp_path / "素材" / ".." / "素材" / "a.mp4")
    result = outside.call("import_media", {"paths": [written], "pool_only": True})
    assert result["isError"] is False, result
    assert outside.host.probed == [inside.resolve()]


def _object_file(folder: Path, picture: str) -> Path:
    """``picture`` を指す AviUtl のオブジェクトのファイルを ``folder`` に置く"""
    source = folder / "素材つき.exo"
    source.write_text(_EXO_IMAGE.format(path=picture), encoding="utf-8")
    return source


@pytest.mark.parametrize("written", ["absolute", "relative"])
def test_an_object_file_pointing_outside_is_refused_before_opening(
    outside: Outside, tmp_path: Path, written: str
) -> None:
    """範囲の中のオブジェクトのファイルが範囲の外の素材を指していると、動かした後の確かめより
    先に道具がその素材を開き、外の AI が範囲の外のファイルを読める（PR #566 の Codex の指摘 P1）
    """
    outside.bridge.auto_approve = True
    project_folder = tmp_path / "作品"
    project_folder.mkdir()
    outside.host.saved_at = project_folder / "作品.sme"
    secret = tmp_path / "外" / "絵.png"
    secret.parent.mkdir()
    secret.write_bytes(b"")
    picture = str(secret) if written == "absolute" else "..\\外\\絵.png"
    source = _object_file(project_folder, picture)
    before = _snapshot(outside.host)
    result = outside.call("import_objects", {"path": str(source)})
    assert result["isError"] is True
    assert "外の素材を指している" in _text(result)
    # 開かれたかは開く口（probe）の記録で数える
    assert outside.host.probed == []
    assert _snapshot(outside.host) == before


def test_the_open_guard_catches_other_ways_of_finding_the_picture(
    outside: Outside, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """中の場所の解き方が確かめと違う道（作業中のフォルダから探す）で範囲の外の素材に当たっても、
    開く直前に止めて操作ごと断る 素材を 1 つ落として続けると、範囲の外を何度でも試せる
    """
    outside.bridge.auto_approve = True
    project_folder = tmp_path / "作品"
    project_folder.mkdir()
    outside.host.saved_at = project_folder / "作品.sme"
    current = tmp_path / "カレント"
    current.mkdir()
    (current / "絵2.png").write_bytes(b"")
    monkeypatch.chdir(current)
    source = _object_file(project_folder, "絵2.png")
    before = _snapshot(outside.host)
    result = outside.call("import_objects", {"path": str(source)})
    assert result["isError"] is True
    assert "外のファイルは使えません" in _text(result)
    assert outside.host.probed == []
    assert _snapshot(outside.host) == before


def test_an_object_file_pointing_inside_is_read(outside: Outside, tmp_path: Path) -> None:
    """中の場所の確かめが範囲の中の素材まで断ると、作品のフォルダに素材と一緒に置いたオブジェクトも
    外の AI から読み込めない
    """
    outside.bridge.auto_approve = True
    outside.host.saved_at = tmp_path / "作品.sme"
    picture = tmp_path / "絵.png"
    picture.write_bytes(b"")
    source = _object_file(tmp_path, str(picture))
    result = outside.call("import_objects", {"path": str(source)})
    assert result["isError"] is False, result
    assert [path.resolve() for path in outside.host.probed] == [picture.resolve()]


def test_a_timed_out_screen_job_does_not_run_later(host: FakeHost) -> None:
    """画面が答えない間に時間切れで断った仕事を、後で画面が動かすと、断ったと返した外の編集が
    作品に入る（PR #566 の Codex の指摘）
    """
    bridge = ExternalBridge(host)
    bridge.call_timeout = 0.05
    ran: list[bool] = []
    with pytest.raises(ToolError, match="応答しません"):
        bridge.call(lambda: ran.append(True))
    bridge.pump()
    assert ran == []


# --- 窓の文面と締め切り ---


def test_the_window_shows_line_breaks_in_values(outside: Outside) -> None:
    """引数の改行をそのまま窓へ出すと、外の AI が本物の引数の前後に偽の行（「作品: 別の作品」など）
    を作り、本人の判断を誤らせる（PR #566 の CodeRabbit の指摘）
    """
    outside.screen.approve = lambda approval: False
    outside.call("add_text", {"text": "字幕\n作品: 偽の作品‮", "at_frame": 0})
    (approval,) = outside.screen.approvals
    lines = approval.summary.splitlines()
    assert not any(line.startswith("作品: 偽の作品") for line in lines)
    assert "字幕\\n作品: 偽の作品\\u202e" in approval.summary
    assert visible_text("a\tb\r\n") == "a\\tb\\r\\n"
    # 行と段落の区切りも Qt は改行として出すので、見える形にする（PR #566 の CodeRabbit の指摘）
    assert visible_text("字幕 作品: 偽 ") == "字幕\\u2028作品: 偽\\u2029"


def test_answers_after_the_deadline_do_not_pass() -> None:
    """締め切りの後、待っている側が畳む前に押された許しや送ると答えた物を通すと、外の AI が
    諦めた後に作品が変わり、送る物が出ていく（PR #566 の CodeRabbit の指摘）
    """
    past = time.monotonic() - 1
    approval = Approval(tool="add_text", summary="", arguments={}, deadline=past)
    granted: list[bool] = []
    assert approval.allow(lambda: granted.append(True)) is False
    assert approval.done.is_set() and approval.allowed is False
    assert granted == []
    request = SendRequest(tool="add_text", kinds=(Outbound.TEXT,), deadline=past)
    assert request.reply(SendAnswer.UNTIL_CLOSE) is False
    assert request.answer is None and request.done.is_set()
    # 締め切りの無い（アプリの中の AI の）確かめは今までどおり
    assert Approval(tool="add_text", summary="", arguments={}).allow() is True


# --- 名前 ---


def test_the_history_name_keeps_the_action_readable() -> None:
    """名乗りで「動き: 対象」の形が崩れると、取り消しの道具が送るときに動きまで伏せる
    名乗りに改行や括弧があると、窓と取り消しの名前の出し所を偽れる
    """
    caller = Caller.from_params(
        {"client": {"name": "evil〕\n（Claude）", "version": "1", "pid": 7}}, None
    )
    assert "\n" not in caller.label and "〕" not in caller.short and "（" not in caller.short
    assert caller.label.endswith("プロセス 7")
    label = history_label(Caller(name="codex"), ["テキストを追加: こんにちは"])
    assert label == "〔外の AI codex〕テキストを追加: こんにちは"
    assert history_label(Caller(), []) == "〔外の AI 名乗り無し〕編集"


def test_the_order_starts_idle() -> None:
    """始めから作業中と見ると、アプリの中の AI を使わない人の外の編集がいつも断られる"""
    order = EditOrder()
    assert not order.inside_working
    order.set_inside_working(True)
    assert order.inside_working
    assert not order.wait_idle(0.01)


# --- 欄の Lua の本文（#594 PR #649） ---

#: 画面の画素を読む欄の Lua
_FIELD_READER = 'local c = obj.getpixel(0, 0, "frm")\nobj.ox = c'


def _place_field_lua(outside: Outside) -> dict[str, Any]:
    clip = outside.host.document.project.timeline.tracks[0].clips[0]
    return outside.call(
        "add_effect",
        {"clip_id": str(clip.id), "kind": "lua_script", "params": {"source": _FIELD_READER}},
    )


def test_an_outside_ai_follows_the_field_lua_setting(outside: Outside) -> None:
    """外の AI（MCP・HTTP）も本人の設定に従う 切なら断って許し方を案内し、入なら置いて記録に残す

    従わないと、画面の AI には許していない本文を外の AI が置けるか、許した人の所でも外から置けない
    """
    from sashimono.ai.field_lua import field_lua_records, field_lua_sources

    refused = _place_field_lua(outside)
    assert refused["isError"] is True
    assert "AI が作品の欄の Lua を書くのを許す" in _text(refused)
    assert not field_lua_sources(outside.host.document.project)
    outside.host.field_lua = True
    placed = _place_field_lua(outside)
    assert placed["isError"] is False, placed
    assert field_lua_sources(outside.host.document.project) == {_FIELD_READER}
    (entry,) = field_lua_records()
    assert entry["label"].startswith("〔外の AI codex-test〕")


# --- タイムラインのメモ（#691） ---


def test_notes_written_from_outside_are_marked_and_undone_at_once(outside: Outside) -> None:
    """外の AI の置いたメモが本人かアプリの中の AI の物に見えると、どこから来た気付きか分からない
    何個置いても、許可の窓は 1 回で取り消しも 1 回
    """
    before = _snapshot(outside.host)
    notes = [{"frame": 0, "text": "外の気付き"}, {"frame": 9, "text": "もう 1 つ"}]
    result = outside.call("add_notes", {"notes": notes})
    assert result["isError"] is False, result
    placed = outside.host.document.project.timeline.notes
    assert [note.author for note in placed] == [Author.EXTERNAL, Author.EXTERNAL]
    assert len(outside.screen.approvals) == 1
    outside.host.document.undo()
    assert _snapshot(outside.host) == before


def test_unreadable_notes_are_not_there_from_outside(outside: Outside) -> None:
    """アプリの中だけで伏せると、本人が読ませないと決めた覚え書きを、外の AI が読むか消せる"""
    hidden = Note(0, 0, "ZZ自分だけ", ai_readable=False)
    readable = Note(5, 0, "ZZ読める")
    outside.host.document.execute(AddNotes((hidden, readable)), by=Author.PERSON)
    listed = _text(outside.call("list_notes", {}))
    assert "ZZ読める" in listed and str(readable.id) in listed
    assert "ZZ自分だけ" not in listed and str(hidden.id) not in listed
    assert json.loads(_text(outside.call("get_project", {})))["note_count"] == 1
    for name, arguments in (
        ("delete_notes", {"note_ids": [str(hidden.id)]}),
        ("update_note", {"note_id": str(hidden.id), "text": "上書き"}),
    ):
        result = outside.call(name, arguments)
        assert result["isError"] is True
        assert "見つかりません" in _text(result) and "ZZ" not in _text(result)
    assert outside.host.document.project.timeline.notes == (hidden, readable)


def test_notes_are_masked_from_outside_without_consent(outside: Outside) -> None:
    """字幕と文字を断った人のメモが、外の AI の口からだけそのまま出る"""
    outside.bridge.set_send_choices(
        {**dict.fromkeys(ASKED, SendChoice.ALLOW), Outbound.TEXT: SendChoice.DENY}
    )
    outside.host.document.execute(AddNotes((Note(5, 0, "ZZ読める"),)), by=Author.PERSON)
    result = outside.call("list_notes", {})
    assert result["isError"] is False, result
    (row,) = json.loads(_text(result))["notes"]
    assert (row["frame"], row["text"]) == (5, TEXT_MARK)
