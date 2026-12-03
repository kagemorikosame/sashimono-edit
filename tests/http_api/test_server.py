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
from sashimono.http_api.server import HOST, HttpAccess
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
    wait_until(lambda: access.retry() or access.listening, "開き直せない")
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
    wait_until(access.retry, "開き直せない")
    assert access.wait_started(GUARD_SECONDS)


def test_an_empty_token_does_not_open(access: HttpAccess) -> None:
    """空の合言葉で開くと、誰でも呼べる受け口になる"""
    port = _free_port()
    problem = access.set_enabled(True, port=port, token="")
    assert "合言葉" in problem
    assert not _connects(port)
