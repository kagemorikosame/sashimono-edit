"""HTTP の API の受け口を開け閉めする（#507 :class:`sashimono.http_api.server.HttpAccess`）

本物のポートを開き、標準の部品（urllib と socket）で叩く
"""

from __future__ import annotations

import json
import socket
import threading
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any

import pytest

from sashimono.ai.contract import Operation
from sashimono.ai.outbound import ASKED, SendChoice
from sashimono.ai.remote import ExternalBridge
from sashimono.http_api import server as server_module
from sashimono.http_api.server import HOST, HttpAccess
from tests.ai.conftest import FakeHost
from tests.waiting import GUARD_SECONDS, wait_until

TOKEN = "server-test-token"


def _echo(operation: Operation, arguments: dict[str, Any], /) -> object:
    return {"name": operation.name}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((HOST, 0))
        return int(probe.getsockname()[1])


def _connects(port: int) -> bool:
    try:
        with socket.create_connection((HOST, port), timeout=1.0):
            return True
    except OSError:
        return False


def _get(port: int, path: str, token: str = TOKEN) -> tuple[int, dict[str, Any]]:
    request = urllib.request.Request(
        f"http://{HOST}:{port}{path}", headers={"Authorization": f"Bearer {token}"}
    )
    try:
        with urllib.request.urlopen(request, timeout=GUARD_SECONDS) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read())


@pytest.fixture
def access() -> Iterator[HttpAccess]:
    opened = HttpAccess(lambda: _echo, lambda: 5.0)
    try:
        yield opened
    finally:
        opened.close()
        opened.join(GUARD_SECONDS)


def test_the_port_stays_closed_while_the_setting_is_off(access: HttpAccess) -> None:
    """切（既定）のまま開くと、頼んでいないプログラムが作品を読める受け口が知らない間にできる"""
    port = _free_port()
    assert access.set_enabled(False, port=port, token=TOKEN) == ""
    assert not access.listening
    assert access.port is None
    assert not _connects(port)


def test_the_api_opens_only_on_127_0_0_1(access: HttpAccess) -> None:
    """外のネットワークへ開くと、同じ LAN の機械から作品を読める"""
    assert access.set_enabled(True, port=0, token=TOKEN) == ""
    assert access.wait_started(GUARD_SECONDS)
    port = access.port
    assert port is not None
    assert access.listening
    running = access._running
    assert running is not None
    for server in running.server.servers:
        for sock in server.sockets:
            assert sock.getsockname()[0] == HOST
    status, body = _get(port, "/v1/info")
    assert status == 200
    assert body["app"] == "Sashimono Edit"


def test_turning_off_closes_the_port(access: HttpAccess) -> None:
    """切ってもポートが残ると、設定の見た目と違って外から呼べ続ける"""
    assert access.set_enabled(True, port=0, token=TOKEN) == ""
    assert access.wait_started(GUARD_SECONDS)
    port = access.port
    assert port is not None
    assert access.set_enabled(False, port=port, token=TOKEN) == ""
    assert access.join(GUARD_SECONDS)
    wait_until(lambda: not _connects(port), "ポートが閉じない")
    assert not access.listening


def test_a_new_token_replaces_the_old_one(access: HttpAccess) -> None:
    """作り直す前の合言葉で呼べ続けると、漏れた合言葉を作り直しても止められない"""
    port = _free_port()
    assert access.set_enabled(True, port=port, token=TOKEN) == ""
    assert access.wait_started(GUARD_SECONDS)
    access.set_enabled(True, port=port, token="new-token")
    wait_until(lambda: access.listening or access.retry() == "", "開き直せない")
    assert access.wait_started(GUARD_SECONDS)
    assert _get(port, "/v1/info", token=TOKEN)[0] == 401
    assert _get(port, "/v1/info", token="new-token")[0] == 200


def test_a_busy_port_is_explained(access: HttpAccess) -> None:
    """塞がったポートで黙ると、設定を入れたのに繋がらない訳が分からない"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as other:
        other.bind((HOST, 0))
        other.listen(1)
        port = int(other.getsockname()[1])
        problem = access.set_enabled(True, port=port, token=TOKEN)
    assert str(port) in problem
    assert "ポート" in problem
    assert access.waiting_to_open
    # 塞いでいた物が居なくなれば、開き直せる
    wait_until(lambda: access.retry() == "", "開き直せない")
    assert access.wait_started(GUARD_SECONDS)


def test_an_empty_token_does_not_open(access: HttpAccess) -> None:
    """空の合言葉で開くと、誰でも呼べる受け口になる"""
    port = _free_port()
    problem = access.set_enabled(True, port=port, token="")
    assert "合言葉" in problem
    assert not _connects(port)


def test_changing_the_token_does_not_report_a_problem(access: HttpAccess) -> None:
    """作り直すたびに「開けませんでした」と出すと、本人は壊れたと思う（前の受け口を閉じる途中なだけ）"""
    port = _free_port()
    assert access.set_enabled(True, port=port, token=TOKEN) == ""
    assert access.wait_started(GUARD_SECONDS)
    assert access.set_enabled(True, port=port, token="renewed") == ""


def test_a_half_sent_header_is_cut(access: HttpAccess, monkeypatch: pytest.MonkeyPatch) -> None:
    """見出しを途中まで送って止めた接続を残し続けると、繋ぐだけで受け口の枠と記憶を使い切る"""
    monkeypatch.setattr(server_module, "HEADER_SECONDS", 0.3)
    assert access.set_enabled(True, port=0, token=TOKEN) == ""
    assert access.wait_started(GUARD_SECONDS)
    port = access.port
    assert port is not None
    with socket.create_connection((HOST, port), timeout=GUARD_SECONDS) as half:
        half.sendall(b"GET /v1/info HTTP/1.1\r\nHost: 127.0.0.1")
        # 受け口が切れば、読みは空で戻る（締め切りが無ければ GUARD_SECONDS まで待って落ちる）
        assert half.recv(1024) == b""


def _read_answer(sock: socket.socket) -> bytes:
    """答えを 1 つ読み切る（見出しの Content-Length の分まで） 接続は開けたまま"""
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        assert chunk, "答えの途中で切れた"
        data += chunk
    head, _, body = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip())
    while len(body) < length:
        chunk = sock.recv(4096)
        assert chunk, "答えの本文の途中で切れた"
        body += chunk
    return head


def test_a_half_sent_header_on_a_reused_connection_is_cut(
    access: HttpAccess, monkeypatch: pytest.MonkeyPatch
) -> None:
    """1 つ目の要求を通した後の接続で、次の見出しを途中で止めた相手を切らないと、繋いだまま
    受け口の枠（同時に 32）を使い切られ、SDK の新しい呼び出しが 503 で断られる
    """
    monkeypatch.setattr(server_module, "HEADER_SECONDS", 1.0)
    assert access.set_enabled(True, port=0, token=TOKEN) == ""
    assert access.wait_started(GUARD_SECONDS)
    port = access.port
    assert port is not None
    with socket.create_connection((HOST, port), timeout=GUARD_SECONDS) as reused:
        reused.sendall(
            f"GET /v1/info HTTP/1.1\r\nHost: {HOST}:{port}\r\n"
            f"Authorization: Bearer {TOKEN}\r\n\r\n".encode()
        )
        assert _read_answer(reused).startswith(b"HTTP/1.1 200")
        reused.sendall(b"GET /v1/info HTTP/1.1\r\nHost: 127.0.0.1")
        # 締め切りが要求ごとでなければ、GUARD_SECONDS まで待って socket.timeout で落ちる
        assert reused.recv(1024) == b""


def test_a_start_that_failed_can_be_retried(
    access: HttpAccess, monkeypatch: pytest.MonkeyPatch
) -> None:
    """uvicorn が起動の途中で落ちた受け口を開いていると見ると、同じ設定を当て直しても
    見張りの時計が開き直しても開かず、設定は入なのにいつまでも繋がらない
    落ちたときにポートを放さないと、開き直しても「ポートを開けません」になる
    """
    import uvicorn

    original = uvicorn.Server.startup
    failures = [1]

    async def startup(self: uvicorn.Server, sockets: list[socket.socket] | None = None) -> None:
        if failures:
            failures.pop()
            # uvicorn は起動に失敗すると作業のスレッドの中で sys.exit する（ここでは同じ形で落とす）
            raise SystemExit(3)
        await original(self, sockets=sockets)

    monkeypatch.setattr(uvicorn.Server, "startup", startup)
    port = _free_port()
    assert access.set_enabled(True, port=port, token=TOKEN) == ""
    assert not access.wait_started(GUARD_SECONDS)
    running = access._running
    assert running is not None
    running.thread.join(GUARD_SECONDS)
    assert not access.listening
    assert access.port is None
    assert access.waiting_to_open
    # 同じ設定を当て直すと開き直す（同じポートで開けるのは、落ちた方がポートを放したから）
    assert access.set_enabled(True, port=port, token=TOKEN) == ""
    assert access.wait_started(GUARD_SECONDS)
    assert access.port == port
    assert _get(port, "/v1/info")[0] == 200


def test_a_start_that_failed_is_reopened_by_retry(
    access: HttpAccess, monkeypatch: pytest.MonkeyPatch
) -> None:
    """設定画面を開き直さなくても、見張りの時計（retry）が落ちた受け口を開き直す"""
    import uvicorn

    original = uvicorn.Server.startup
    failures = [1]

    async def startup(self: uvicorn.Server, sockets: list[socket.socket] | None = None) -> None:
        if failures:
            failures.pop()
            raise SystemExit(3)
        await original(self, sockets=sockets)

    monkeypatch.setattr(uvicorn.Server, "startup", startup)
    port = _free_port()
    assert access.set_enabled(True, port=port, token=TOKEN) == ""
    running = access._running
    assert running is not None
    running.thread.join(GUARD_SECONDS)
    assert access.waiting_to_open
    assert access.retry() == ""
    assert access.wait_started(GUARD_SECONDS)
    assert _get(port, "/v1/info")[0] == 200


def test_closing_answers_a_waiting_read_with_a_refusal(access: HttpAccess, host: FakeHost) -> None:
    """閉じるときに、画面の順番を待つ読み取りが素の誤り（500）で切れると、呼ぶ側は何が起きたか
    分からない 切れた合図で決めた断りの形（409）を返してから閉じる
    """
    bridge = ExternalBridge(host)
    bridge.set_send_choices(dict.fromkeys(ASKED, SendChoice.ALLOW))
    opened = HttpAccess(lambda: bridge.invoke, lambda: 30.0)
    try:
        assert opened.set_enabled(True, port=0, token=TOKEN) == ""
        assert opened.wait_started(GUARD_SECONDS)
        port = opened.port
        assert port is not None
        answers: list[tuple[int, dict[str, Any]]] = []

        def read() -> None:
            request = urllib.request.Request(
                f"http://{HOST}:{port}/v1/operations/get_project",
                data=b"{}",
                headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(request, timeout=GUARD_SECONDS) as response:
                    answers.append((response.status, json.loads(response.read())))
            except urllib.error.HTTPError as error:
                answers.append((error.code, json.loads(error.read())))

        import threading

        thread = threading.Thread(target=read)
        thread.start()
        # 画面のスレッドは仕事を拾わない（ブリッジを回さない） 読み取りは順番を待ち続ける
        wait_until(lambda: not bridge._work.empty(), "読み取りが画面の順番に並ばない")
        opened.close()
        thread.join(GUARD_SECONDS)
        ((status, body),) = answers
        assert status == 409
        assert body["status"] == "refused"
    finally:
        opened.close()
        opened.join(GUARD_SECONDS)


def test_a_caller_that_hangs_up_is_marked_gone(access: HttpAccess) -> None:
    """切れた相手を見逃すと、許可の窓が残り、許すと頼んだ相手の居ない所で作品が変わる
    切れた知らせを待ち受けて、届いたその場で合図を立てる（間を置いて調べると、その間に編集が始まる）
    """
    import threading

    from sashimono.ai.remote import _CALLER

    seen: list[threading.Event] = []
    finished = threading.Event()

    def invoke(operation: Operation, arguments: dict[str, Any], /) -> object:
        caller = _CALLER.get()
        assert caller is not None
        seen.append(caller.gone)
        caller.gone.wait(GUARD_SECONDS)
        finished.set()
        return None

    opened = HttpAccess(lambda: invoke, lambda: 30.0)
    try:
        assert opened.set_enabled(True, port=0, token=TOKEN) == ""
        assert opened.wait_started(GUARD_SECONDS)
        port = opened.port
        assert port is not None
        with socket.create_connection((HOST, port), timeout=GUARD_SECONDS) as sock:
            sock.sendall(
                (
                    "POST /v1/operations/get_project HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\nAuthorization: Bearer {TOKEN}\r\n"
                    "Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}"
                ).encode("ascii")
            )
            wait_until(lambda: bool(seen), "呼び出しが届かない")
        # 切った後、合図が立ち、待っていた呼び出しが終わる
        wait_until(finished.is_set, "切れた合図が立たない")
        assert seen[0].is_set()
    finally:
        opened.close()
        opened.join(GUARD_SECONDS)


def _post_and_hang_up(port: int, body: bytes, *, read_answer: bool) -> bytes:
    """署名せずに合言葉で 1 つ頼む ``read_answer`` が偽なら答えを待たずに切る"""
    with socket.create_connection((HOST, port), timeout=GUARD_SECONDS) as sock:
        sock.sendall(
            (
                "POST /v1/operations/add_text HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\nAuthorization: Bearer {TOKEN}\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
            ).encode("ascii")
            + body
        )
        return sock.recv(65536) if read_answer else b""


def test_a_hang_up_processed_before_the_edit_refuses_it(host: FakeHost) -> None:
    """切れた知らせが画面のスレッドより先に処理されたら、編集は始めずに断る
    断らないと、頼んだ相手の居ない所で作品が変わる 画面のスレッドは、呼び出しが終わるまで仕事を
    拾わない（知らせの処理を編集の始まりより必ず先にする）
    """
    bridge = ExternalBridge(host)
    bridge.auto_approve = True
    bridge.set_send_choices(dict.fromkeys(ASKED, SendChoice.ALLOW))
    called: list[str] = []

    def invoke(operation: Operation, arguments: dict[str, Any], /) -> object:
        called.append(operation.name)
        return bridge.invoke(operation, arguments)

    opened = HttpAccess(lambda: invoke, lambda: 30.0)
    try:
        assert opened.set_enabled(True, port=0, token=TOKEN) == ""
        assert opened.wait_started(GUARD_SECONDS)
        port = opened.port
        assert port is not None
        running = opened._running
        assert running is not None
        service = running.service
        labels = host.document.history_labels
        body = '{"text": "切った後", "at_frame": 0}'.encode()
        with socket.create_connection((HOST, port), timeout=GUARD_SECONDS) as sock:
            sock.sendall(
                (
                    "POST /v1/operations/add_text HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\nAuthorization: Bearer {TOKEN}\r\n"
                    f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n"
                ).encode("ascii")
                + body
            )
            # 頼みがブリッジへ届き、画面の順番に並んでから切る（画面のスレッドはまだ拾わない）
            wait_until(lambda: bool(called) and not bridge._work.empty(), "頼みが並ばない")
        # 切れた知らせが処理され、呼び出しが断って終わるまで、画面のスレッドは仕事を拾わない
        wait_until(lambda: not service._calling, "呼び出しが終わらない")
        # その後に画面のスレッドが仕事を拾っても、編集は始まらない（積まれた仕事は捨てられている）
        for _ in range(50):
            bridge.pump()
        assert host.document.history_labels == labels
    finally:
        opened.close()
        opened.join(GUARD_SECONDS)


def test_a_hang_up_after_the_edit_started_leaves_one_undoable_step(host: FakeHost) -> None:
    """画面のスレッドが先に編集を始めた後に切れた知らせが届いたら、編集は入る（止められない）
    そのときも 1 つの段に出し所の名前で積まれ、取り消し 1 回で戻る 戻せないと、本人が直せない
    """
    bridge = ExternalBridge(host)
    bridge.auto_approve = True
    bridge.set_send_choices(dict.fromkeys(ASKED, SendChoice.ALLOW))
    opened = HttpAccess(lambda: bridge.invoke, lambda: 30.0)
    stop = threading.Event()

    def screen() -> None:
        while not stop.wait(0.005):
            bridge.pump()

    pumping = threading.Thread(target=screen, daemon=True)
    pumping.start()
    try:
        assert opened.set_enabled(True, port=0, token=TOKEN) == ""
        assert opened.wait_started(GUARD_SECONDS)
        port = opened.port
        assert port is not None
        before = host.document.project
        labels = host.document.history_labels
        # 答えを読んでから切る（編集が先に入り、切れた知らせは後で処理される）
        answer = _post_and_hang_up(
            port, '{"text": "先に入る", "at_frame": 0}'.encode(), read_answer=True
        )
        assert answer.startswith(b"HTTP/1.1 200")
        after = host.document.history_labels
        assert len(after) == len(labels) + 1
        assert after[-1].startswith("〔外の AI HTTP〕")
        host.document.undo()
        assert host.document.project == before
    finally:
        stop.set()
        pumping.join(GUARD_SECONDS)
        opened.close()
        opened.join(GUARD_SECONDS)
