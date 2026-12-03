"""HTTP の API の受け口を開け閉めする（#507 :class:`sashimono.http_api.server.HttpAccess`）

本物のポートを開き、標準の部品（urllib と socket）で叩く
"""

from __future__ import annotations

import json
import socket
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
