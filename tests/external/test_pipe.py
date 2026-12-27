"""起動中のアプリと ``--mcp`` の子をつなぐ名前付きパイプ（#559 :mod:`sashimono.external.pipe`）

本物のパイプを作って確かめる 名前は試験ごとに変え、本人が起こしているアプリの受け口と
ぶつからないようにする
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import stat
import sys
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

from sashimono.external import pipe
from sashimono.external.pipe import (
    NotRunningError,
    OtherUserError,
    PipeInUseError,
    PipeServer,
    reply_ok,
    request,
)
from tests.ipc_names import fresh_endpoint
from tests.waiting import GUARD_SECONDS, wait_until

if TYPE_CHECKING:
    from sashimono.native._ext import IpcConnection, IpcEvent, IpcListener

pytestmark = pytest.mark.skipif(not pipe.supported(), reason="この OS には通り道が無い")


def _name() -> str:
    return fresh_endpoint()


class Recorder:
    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    def __call__(self, message: dict[str, Any]) -> dict[str, Any]:
        self.seen.append(message)
        return reply_ok({"echo": message})


class Silent:
    """何も起きない接続の真似 読みは合図で止まったことにする"""

    def read(
        self, size: int, timeout: float | None, cancel: list[Any], started: Any = None
    ) -> bytes | None:
        return None

    def write(self, data: bytes, timeout: float | None, cancel: list[Any]) -> int | None:
        return len(data)

    def close(self) -> None:
        pass


@pytest.fixture
def served() -> Iterator[tuple[PipeServer, Recorder]]:
    recorder = Recorder()
    server = PipeServer(recorder, name=_name(), max_bytes=4096)
    server.start()
    try:
        yield server, recorder
    finally:
        server.stop()


def test_a_message_goes_there_and_back(served: tuple[PipeServer, Recorder]) -> None:
    """往復できないと、外の AI からは何も読めない 日本語も崩さずに運ぶ"""
    server, recorder = served
    answer = request({"method": "hello", "params": {"字": "あ"}}, name=server.name)
    assert answer == reply_ok({"echo": {"method": "hello", "params": {"字": "あ"}}})
    # 2 回目も繋がる（1 往復ごとに接続し直す）
    request({"method": "again"}, name=server.name)
    assert [message["method"] for message in recorder.seen] == ["hello", "again"]


def test_only_the_current_user_may_open_it(served: tuple[PipeServer, Recorder]) -> None:
    """既定の権限のままだと、別のユーザーが受け口を開いて作品を読める

    Windows の既定の DACL は Everyone に読み取りを許す Unix の既定の umask はソケットと置き場を
    ほかのユーザーにも開く（0755・0775 など）
    """
    server, _ = served
    listening = server._listening
    assert listening is not None
    if sys.platform == "win32":
        sddl = listening.security()
        # 親から受け継がない（P） 1 つだけの許しが今のユーザー
        assert sddl.startswith("D:P"), sddl
        aces = re.findall(r"\(([^)]*)\)", sddl)
        assert len(aces) == 1, sddl
        kind, _flags, rights, _object, _inherited, trustee = aces[0].split(";")
        assert kind == "A", sddl
        # 書き戻すと SID は別名（組み込みの Administrator なら LA）になりうるので、解いて比べる
        assert pipe.canonical_user(trustee) == pipe.current_user(), sddl
        # 作るときに渡した GA（すべて）は、パイプの決まりの対応でファイルの FA（すべて）へ直って残る
        assert rights == "FA", sddl
        return
    # Unix ソケットも置き場も今のユーザーの物で、組とほかのユーザーの権限が無い
    socket_stat = Path(server.name).lstat()
    folder_stat = Path(server.name).parent.lstat()
    assert stat.S_ISSOCK(socket_stat.st_mode)
    assert stat.S_ISDIR(folder_stat.st_mode)
    for item in (socket_stat, folder_stat):
        assert str(item.st_uid) == pipe.current_user()
        assert item.st_mode & 0o077 == 0, oct(item.st_mode)
    assert f"uid={os.geteuid()}" in listening.security()  # type: ignore[attr-defined,unused-ignore]


def test_no_app_means_not_running() -> None:
    """起動していないのに固まると、外の AI の道具が上限まで待つ"""
    with pytest.raises(NotRunningError, match="起動していない"):
        request({"method": "hello"}, name=_name())


def test_another_users_pipe_gets_nothing(served: tuple[PipeServer, Recorder]) -> None:
    """相手を確かめずに送ると、名前を横取りした別のユーザーへ作品の問いが渡る"""
    server, recorder = served
    with pytest.raises(OtherUserError, match="今のユーザーの物ではない"):
        request({"method": "hello"}, name=server.name, same_user=lambda handle: False)
    assert recorder.seen == []


def test_the_real_server_check_accepts_our_own_app(served: tuple[PipeServer, Recorder]) -> None:
    """自分のアプリを別のユーザーと見誤ると、設定を入れても繋がらない"""
    server, _ = served
    checked: list[bool] = []

    def check(connection: IpcConnection) -> bool:
        checked.append(pipe.server_is_same_user(connection))
        return checked[-1]

    request({"method": "hello"}, name=server.name, same_user=check)
    assert checked == [True]


def test_an_oversized_message_is_refused_unread(served: tuple[PipeServer, Recorder]) -> None:
    """長さを確かめずに読むと、1 通で数 GB を取らせられる"""
    server, recorder = served
    answer = request({"method": "big", "params": {"x": "a" * 5000}}, name=server.name)
    assert answer["ok"] is False
    assert answer["error"]["kind"] == "invalid"
    assert "大きすぎます" in answer["error"]["message"]
    assert recorder.seen == []
    # 断った後も受け口は動いている
    assert request({"method": "hello"}, name=server.name)["ok"] is True


def test_broken_json_is_refused_and_the_server_lives(served: tuple[PipeServer, Recorder]) -> None:
    """壊れた 1 通で受け口のスレッドが落ちると、次から誰も繋がらない"""
    server, recorder = served
    handle = pipe._open(server.name, 2.0)
    try:
        body = b"{broken"
        pipe._client_write(handle, pipe._HEADER.pack(len(body)) + body)
        (size,) = pipe._HEADER.unpack(pipe._client_read(handle, pipe._HEADER.size))
        answer = pipe._decode(pipe._client_read(handle, size))
    finally:
        handle.close()
    assert answer["error"]["kind"] == "invalid"
    assert recorder.seen == []
    assert request({"method": "hello"}, name=server.name)["ok"] is True


def test_a_second_server_with_the_same_name_is_refused(
    served: tuple[PipeServer, Recorder],
) -> None:
    """名前が先にあるのに受けると、横取りした物と同じ名前で並び、どちらへ繋がるか分からない"""
    server, _ = served
    other = PipeServer(Recorder(), name=server.name)
    with pytest.raises(PipeInUseError, match="先にあります"):
        other.start()
    assert not other.running


def test_stopping_closes_the_pipe_even_with_a_silent_client() -> None:
    """繋いだまま黙る相手がいても止められないと、設定を切ってもパイプが残る"""
    server = PipeServer(Recorder(), name=_name())
    server.start()
    handle = pipe._open(server.name, 2.0)
    try:
        stopped = threading.Event()

        def stop() -> None:
            server.stop()
            stopped.set()

        threading.Thread(target=stop, daemon=True).start()
        wait_until(stopped.is_set, "stopped の合図")
        assert not server.running
        with pytest.raises(NotRunningError):
            request({"method": "hello"}, name=server.name)
    finally:
        handle.close()


def test_a_server_can_start_again_after_stopping() -> None:
    """切って入れ直したときに作り直せないと、アプリを起動し直すまで繋がらない"""
    server = PipeServer(Recorder(), name=_name())
    server.start()
    server.stop()
    server.start()
    try:
        assert request({"method": "hello"}, name=server.name)["ok"] is True
    finally:
        server.stop()


def test_a_failing_handler_still_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """答えずに落ちると、外の AI は答えの来ない問いで待ち続ける 落ちた訳は記録の係
    （``threading.excepthook`` 診断情報の #516）へ届く 握りつぶすと作りの誤りに気付けない
    """
    caught: list[BaseException | None] = []
    monkeypatch.setattr(threading, "excepthook", lambda args: caught.append(args.exc_value))

    def broken(message: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("壊れた")

    server = PipeServer(broken, name=_name())
    server.start()
    try:
        answer = request({"method": "hello"}, name=server.name)
        assert answer["error"]["kind"] == "internal"
        assert "壊れた" in answer["error"]["message"]
        # 接続のスレッドは答えた後に投げる 記録の係へ渡し終えるのを待ってから見る
        wait_until(lambda: server.wait_clients(0.05), "接続のスレッドの終わり")
    finally:
        server.stop()
    assert [str(error) for error in caught] == ["壊れた"]


def test_a_full_server_refuses_and_recovers() -> None:
    """満員の時に受け付けのスレッドが終わると、空いた後も誰も繋がれない"""
    release = threading.Event()
    entered = threading.Event()

    def slow(message: dict[str, Any]) -> dict[str, Any]:
        if message["method"] == "slow":
            entered.set()
            release.wait()
        return reply_ok({"method": message["method"]})

    server = PipeServer(slow, name=_name(), max_clients=1)
    server.start()
    box: dict[str, Any] = {}
    waiting = threading.Thread(
        target=lambda: box.update(answer=request({"method": "slow"}, name=server.name)),
        daemon=True,
    )
    try:
        waiting.start()
        wait_until(entered.is_set, "entered の合図")
        busy = request({"method": "hello"}, name=server.name)
        assert busy["error"]["kind"] == "busy"
        assert server.running
        release.set()
        wait_until(lambda: not waiting.is_alive(), "waiting の終わり")
        assert box["answer"]["ok"] is True
        # 席を返し終えた合図（接続のスレッドの終わり）を待ってから次を呼ぶ 返す前の隙間に
        # 来た呼び出しは、本体が席の空きを少し待って受ける（SLOT_WAIT）
        wait_until(lambda: server.wait_clients(0.05), "接続のスレッドの終わり")
        assert request({"method": "hello"}, name=server.name)["ok"] is True
    finally:
        release.set()
        server.stop()


def test_a_call_right_after_an_answer_waits_for_the_seat() -> None:
    """答えを受け取ってすぐ次を呼んだ外の AI が、席が返る前の隙間で満員と断られると、
    訳が分からない 前の接続を席を返す直前で止め、次の問いが席の空きを待ち始めてから放す
    """
    server = PipeServer(Recorder(), name=_name(), max_clients=1)

    class HeldSeat:
        """席を返す所を、試験が放すまで止める"""

        def __init__(self, seat: threading.BoundedSemaphore) -> None:
            self.seat = seat
            self.returning = threading.Event()
            self.go = threading.Event()

            #: 席の空きを待ち始めた（上限つきで取りに来た）合図と、その上限
            self.waiting = threading.Event()
            self.timeouts: list[float | None] = []

        def acquire(self, blocking: bool = True, timeout: float | None = None) -> bool:
            if timeout is not None:
                # 席の空きを待つ所 合図を出し、試験が前の接続を放して席が返るまで待ってから取る
                # 実時間の上限に順番を頼らない（上限の値は別に確かめる）
                self.timeouts.append(timeout)
                self.waiting.set()
                self.go.wait()
                return self.seat.acquire(True)
            return self.seat.acquire(blocking)

        def release(self) -> None:
            if not self.go.is_set():
                self.returning.set()
                self.go.wait()
            self.seat.release()

    held = HeldSeat(server._slots)
    server._slots = held  # type: ignore[assignment]  # 席を返す時と、席を待つ時を止める
    waiting = held.waiting
    server.start()
    box: dict[str, Any] = {}
    try:
        assert request({"method": "first"}, name=server.name)["ok"] is True
        wait_until(held.returning.is_set, "前の接続が席を返し始める")
        second = threading.Thread(
            target=lambda: box.update(answer=request({"method": "second"}, name=server.name)),
            daemon=True,
        )
        second.start()
        wait_until(waiting.is_set, "次の問いが席の空きを待ち始める")
        held.go.set()
        wait_until(lambda: not second.is_alive(), "次の問いの終わり")
        assert box["answer"]["ok"] is True, box["answer"]
        assert held.timeouts == [pipe.SLOT_WAIT]
    finally:
        held.go.set()
        server.stop()


def test_refusals_held_open_do_not_stop_the_server() -> None:
    """断りを待たせた接続でパイプを使い切ると、受け付けのスレッドが終わって以後誰も繋がれない"""
    release = threading.Event()
    entered = threading.Event()

    def slow(message: dict[str, Any]) -> dict[str, Any]:
        if message["method"] == "slow":
            entered.set()
            release.wait()
        return reply_ok({})

    server = PipeServer(slow, name=_name(), max_clients=1)
    server.start()
    held: list[IpcConnection] = []
    waiting = threading.Thread(
        target=lambda: request({"method": "slow"}, name=server.name), daemon=True
    )
    try:
        waiting.start()
        wait_until(entered.is_set, "entered の合図")
        # 黙ったまま繋いで、満員の断りの側を塞ぐ
        for _ in range(3):
            held.append(pipe._open(server.name, 2.0))
        assert server.running
        release.set()
        wait_until(lambda: not waiting.is_alive(), "waiting の終わり")
        for handle in held:
            handle.close()
        held.clear()
        wait_until(lambda: server.wait_clients(0.05), "接続のスレッドの終わり")
        assert server.running
        assert request({"method": "hello"}, name=server.name)["ok"] is True
    finally:
        release.set()
        for handle in held:
            handle.close()
        server.stop()


def test_stopping_does_not_wait_for_a_call_and_drops_its_answer() -> None:
    """止めるときに答えを作る接続を待つと、画面が止まる
    切った後に出来た答えを送ると、作品の中身が外へ出る
    """
    release = threading.Event()
    entered = threading.Event()

    def slow(message: dict[str, Any]) -> dict[str, Any]:
        entered.set()
        release.wait()
        return reply_ok({"secret": "作品"})

    server = PipeServer(slow, name=_name())
    server.start()
    box: dict[str, Any] = {}

    def call() -> None:
        try:
            box["answer"] = request({"method": "slow"}, name=server.name)
        except NotRunningError as exc:
            box["error"] = exc

    caller = threading.Thread(target=call, daemon=True)
    try:
        caller.start()
        wait_until(entered.is_set, "entered の合図")
        # 答えを作る接続を放す前に stop が戻ること stop の中で接続のスレッドを待とうとしたら、
        # 待つ前にその場で記録して落とす（上限まで待ってから戻る作りも見分ける）
        stopped = threading.Event()
        joined: list[str] = []
        real_join = threading.Thread.join

        def watched_join(thread: threading.Thread, timeout: float | None = None) -> None:
            if thread.name != "sashimono-mcp-pipe":
                joined.append(thread.name)
                return
            real_join(thread, timeout)

        def stop() -> None:
            server.stop()
            stopped.set()

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(threading.Thread, "join", watched_join)
            stopper = threading.Thread(target=stop, daemon=True)
            stopper.start()
            wait_until(stopped.is_set, "stopped の合図")
        assert joined == []
        assert not release.is_set()
        release.set()
        wait_until(lambda: not caller.is_alive(), "caller の終わり")
        assert "answer" not in box
        assert isinstance(box["error"], NotRunningError)
        # 残った接続が終われば、同じ受け口を開き直せる
        wait_until(lambda: server.wait_clients(0.05), "接続のスレッドの終わり")
        server.start()
        assert request({"method": "hello"}, name=server.name)["ok"] is True
    finally:
        release.set()
        server.stop()


def test_a_lone_surrogate_crosses_the_pipe(served: tuple[PipeServer, Recorder]) -> None:
    """UTF-8 にできない文字で送る所が投げると、効果の値を読んだ答えが届かない"""
    server, _ = served
    answer = request({"method": "x", "params": {"value": "\udcffあ"}}, name=server.name)
    assert answer["result"]["echo"]["params"]["value"] == "\udcffあ"


def test_a_slow_sender_cannot_hold_a_slot_past_one_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """頭と中身で上限を数え直すと、少しずつ送る相手に受け口を占められ続ける
    期限は頭を読む前に 1 つだけ決まり、中身の途中で過ぎたら断る 時計は試験が進める
    """

    class Clock:
        def __init__(self) -> None:
            self.now = 1000.0
            self.server_reads = 0

        def monotonic(self) -> float:
            if threading.current_thread().name == "sashimono-mcp-client":
                self.server_reads += 1
            return self.now

    clock = Clock()
    monkeypatch.setattr(pipe, "time", clock)
    recorder = Recorder()
    server = PipeServer(recorder, name=_name(), read_timeout=30.0)
    received: list[int] = []
    original_read = server._read

    reading_rest = threading.Event()

    def counted(connection: IpcConnection, size: int, timeout: float | None) -> bytes:
        server_side = threading.current_thread().name == "sashimono-mcp-client"
        if server_side and sum(received) >= pipe._HEADER.size + 5:
            # 9 バイトを読んだ後、残りを読む前（残りの時間はもう計り終えている）
            reading_rest.set()
        got = original_read(connection, size, timeout)
        if server_side:
            received.append(len(got))
        return got

    server._read = counted  # type: ignore[method-assign]  # 読んだバイト数の合図を取る
    server.start()
    handle = pipe._open(server.name, 2.0)
    try:
        body = b'{"method": "late"}'
        # 受け口が期限を決めて頭を待ち始めたら 20 秒進め、頭と中身の頭 5 バイトを送る
        # 受け口が 9 バイトを読み、残りの時間を計って残りを読み始めた合図を待ってから、もう
        # 20 秒進めて残りを送る どちらの間も上限（30 秒）より短く、合わせると越える 中身の
        # 初めに期限を決め直す作りや、読めた後に期限を見ない作りなら、残りを受けて道具を呼ぶ
        # 期限は受けた時に決まる（受け付けのスレッド） 受け口は頭の前に残りを見て（1 回目）待つ
        wait_until(lambda: clock.server_reads >= 1, "受け口が頭を待ち始める")
        clock.now += 20.0
        pipe._client_write(handle, pipe._HEADER.pack(len(body)) + body[:5])
        wait_until(reading_rest.is_set, "受け口が 9 バイトを読み、残りを読み始める")
        clock.now += 20.0
        # 送る所が先に切られても試験は落とさない（どちらでも道具は呼ばれない）
        with contextlib.suppress(pipe.PipeError):
            pipe._client_write(handle, body[5:])
            (size,) = pipe._HEADER.unpack(pipe._client_read(handle, pipe._HEADER.size))
            answer = pipe._decode(pipe._client_read(handle, size))
            assert answer["error"]["kind"] == "invalid"
            assert "時間内" in answer["error"]["message"]
    finally:
        handle.close()
        server.stop()
    assert recorder.seen == []


def test_silent_refusals_are_capped_and_the_server_recovers() -> None:
    """断りの枠を、断り終える前に返すと、黙った相手で断りの接続とスレッドが限り無く増える"""
    release = threading.Event()
    entered = threading.Event()

    def slow(message: dict[str, Any]) -> dict[str, Any]:
        if message["method"] == "slow":
            entered.set()
            release.wait()
        return reply_ok({})

    server = PipeServer(slow, name=_name(), max_clients=1)
    refusing = threading.Event()
    original = server._refuse_busy

    def refuse(connection: IpcConnection) -> None:
        refusing.set()
        original(connection)

    server._refuse_busy = refuse  # type: ignore[method-assign]  # 断りに入った合図を取る
    server.start()
    held: list[IpcConnection] = []
    waiting = threading.Thread(
        target=lambda: request({"method": "slow"}, name=server.name), daemon=True
    )
    try:
        waiting.start()
        wait_until(entered.is_set, "entered の合図")
        # 黙った相手 1 つが、席の空きを待ってから断りに入り、断りの枠（1 つ）を持つ
        held.append(pipe._open(server.name, 2.0))
        wait_until(refusing.is_set, "断りに入った合図")
        # 枠が無いので、次の相手は断りも受けずに閉じられる
        with pytest.raises(NotRunningError):
            request({"method": "hello"}, name=server.name)
        assert server.running
        release.set()
        wait_until(lambda: not waiting.is_alive(), "waiting の終わり")
        for handle in held:
            handle.close()
        held.clear()
        wait_until(lambda: server.wait_clients(0.05), "接続のスレッドの終わり")
        assert request({"method": "hello"}, name=server.name)["ok"] is True
    finally:
        release.set()
        for handle in held:
            handle.close()
        server.stop()


def test_a_call_waiting_for_a_seat_across_a_restart_never_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """席の空きを待つ間に切って入れ直すと、前の世代の問いが新しい世代として動き、答えも返る"""
    monkeypatch.setattr(pipe, "SLOT_WAIT", GUARD_SECONDS)
    release = threading.Event()
    entered = threading.Event()
    seen: list[str] = []

    def slow(message: dict[str, Any]) -> dict[str, Any]:
        seen.append(message["method"])
        if message["method"] == "slow":
            entered.set()
            release.wait()
        return reply_ok({})

    server = PipeServer(slow, name=_name(), max_clients=1)
    server.start()
    box: dict[str, Any] = {}

    def old_call() -> None:
        try:
            box["answer"] = request({"method": "old"}, name=server.name)
        except NotRunningError as exc:
            box["error"] = exc

    def slow_call() -> None:
        # 止めて入れ直したので、この呼び出しの答えは送られない（前の世代）
        with contextlib.suppress(NotRunningError):
            request({"method": "slow"}, name=server.name)

    waiting = threading.Thread(target=slow_call, daemon=True)
    old = threading.Thread(target=old_call, daemon=True)
    try:
        waiting.start()
        wait_until(entered.is_set, "entered の合図")
        old.start()
        wait_until(lambda: server._waiters._value == 0, "前の問いが席を待ち始める")
        server.stop()
        # 前の接続が残っている間は開き直さない（名前を持ち続けられない間に作り直すと、
        # 同じユーザーの別のアプリと同じ名前で受けうる）
        with pytest.raises(pipe.PipeError, match="閉じている途中"):
            server.start()
        release.set()
        wait_until(lambda: not old.is_alive(), "old の終わり")
        assert "answer" not in box
        assert isinstance(box["error"], NotRunningError)
        assert "old" not in seen
        wait_until(lambda: server.wait_clients(0.05), "接続のスレッドの終わり")
        server.start()
        assert request({"method": "hello"}, name=server.name)["ok"] is True
    finally:
        release.set()
        server.stop()


def test_an_old_connection_answers_with_the_old_handler() -> None:
    """世代を照らした直後・答え始める前に切って入れ直したとき、前の接続が新しい答え方（新しい
    ブリッジ）へ問いを渡すと、切ったはずの問いに新しいブリッジが作品を読んで答える
    """
    paused = threading.Event()
    release = threading.Event()
    used: list[str] = []

    def old(message: dict[str, Any]) -> dict[str, Any]:
        used.append("old")
        return reply_ok({})

    def new(message: dict[str, Any]) -> dict[str, Any]:
        used.append("new")
        return reply_ok({})

    server = PipeServer(old, name=_name())

    def after_check() -> None:
        # 前の接続だけを、照らした後・答え始める前で止める
        if not paused.is_set():
            paused.set()
            release.wait()

    server._after_check = after_check  # type: ignore[method-assign]  # この間で止める口
    server.start()
    box: dict[str, Any] = {}

    def call() -> None:
        try:
            box["answer"] = request({"method": "x"}, name=server.name)
        except NotRunningError as exc:
            box["error"] = exc

    caller = threading.Thread(target=call, daemon=True)
    try:
        caller.start()
        wait_until(paused.is_set, "前の接続が照らし終える")
        server.stop()
        # 前の接続が残る間は開き直せない その後で開き直しても、前の接続は受けた時の答え方の
        # まま（開き直しを先に許す作りに変えても、新しい答え方へは渡らない）
        with pytest.raises(pipe.PipeError, match="閉じている途中"):
            server.start(new)
        release.set()
        wait_until(lambda: not caller.is_alive(), "前の接続の終わり")
        # 前の接続は新しい答え方を呼ばない 止めた後なので受けた時の答え方も呼ばない（止めた時に
        # 切れた合図を立てるので、見張りが始まっても答えを作らない PR #637 の CodeRabbit）
        assert used == []
        assert "answer" not in box
        wait_until(lambda: server.wait_clients(0.05), "接続のスレッドの終わり")
        server.start(new)
        assert request({"method": "y"}, name=server.name)["ok"] is True
        assert used == ["new"]
    finally:
        release.set()
        server.stop()


def test_a_stop_that_has_not_finished_blocks_reopening() -> None:
    """止めた受け付けのスレッドがまだ片付けている間に開いたと返すと、新しい受け付けが立たないまま
    入れたことになり、外の AI から繋がらない 終われば開き直せる
    """
    server = PipeServer(Recorder(), name=_name())
    finishing = threading.Event()
    let_go = threading.Event()
    original = server._release_listening

    def slow_release(listener: IpcListener) -> None:
        if not finishing.is_set():
            finishing.set()
            let_go.wait()
        original(listener)

    server._release_listening = slow_release  # type: ignore[method-assign]  # 片付けを止める
    server.start()
    try:
        server.stop(timeout=0.01)
        wait_until(finishing.is_set, "受け付けのスレッドが片付け始める")
        assert server.stopping and not server.running
        with pytest.raises(pipe.PipeError, match="閉じている途中"):
            server.start()
        let_go.set()
        wait_until(lambda: not server.stopping, "受け付けのスレッドの終わり")
        server.start()
        assert request({"method": "hello"}, name=server.name)["ok"] is True
    finally:
        let_go.set()
        server.stop()


def test_non_json_numbers_are_refused(served: tuple[PipeServer, Recorder]) -> None:
    """JSON に無い数（NaN）を読むと、壊れた 1 通が道具まで届く"""
    server, recorder = served
    handle = pipe._open(server.name, 2.0)
    try:
        body = b'{"method": "hello", "params": {"x": NaN}}'
        pipe._client_write(handle, pipe._HEADER.pack(len(body)) + body)
        (size,) = pipe._HEADER.unpack(pipe._client_read(handle, pipe._HEADER.size))
        answer = pipe._decode(pipe._client_read(handle, size))
    finally:
        handle.close()
    assert answer["error"]["kind"] == "invalid"
    assert recorder.seen == []


def test_the_first_deadline_starts_when_the_call_is_accepted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """席の空きを待った後に期限を決めると、繋いでから期限を過ぎて届いた問いでも動かす"""

    class Clock:
        now = 1000.0

        def monotonic(self) -> float:
            return self.now

    clock = Clock()
    monkeypatch.setattr(pipe, "time", clock)
    monkeypatch.setattr(pipe, "SLOT_WAIT", GUARD_SECONDS)
    release = threading.Event()
    entered = threading.Event()
    seen: list[str] = []

    def slow(message: dict[str, Any]) -> dict[str, Any]:
        seen.append(message["method"])
        if message["method"] == "slow":
            entered.set()
            release.wait()
        return reply_ok({})

    server = PipeServer(slow, name=_name(), max_clients=1, read_timeout=30.0)
    server.start()
    waiting = threading.Thread(
        target=lambda: request({"method": "slow"}, name=server.name), daemon=True
    )
    handle: IpcConnection | None = None
    try:
        waiting.start()
        wait_until(entered.is_set, "前の問いが席を取る")
        handle = pipe._open(server.name, 2.0)
        wait_until(lambda: bool(server._deadlines), "受けた時に期限が決まる")
        clock.now += 31.0
        body = b'{"method": "late"}'
        pipe._client_write(handle, pipe._HEADER.pack(len(body)) + body)
        release.set()
        (size,) = pipe._HEADER.unpack(pipe._client_read(handle, pipe._HEADER.size))
        answer = pipe._decode(pipe._client_read(handle, size))
        assert answer["error"]["kind"] == "invalid"
        assert "late" not in seen
    finally:
        release.set()
        if handle is not None:
            handle.close()
        server.stop()


def test_a_listener_that_cannot_start_leaves_nothing_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """受け付けのスレッドを立てられないまま待ち受けを残すと、次に開くときに自分の物を
    「先にある」と見て開けない
    """
    server = PipeServer(Recorder(), name=_name())
    real_start = threading.Thread.start

    def failing_start(thread: threading.Thread) -> None:
        if thread.name == "sashimono-mcp-pipe":
            raise RuntimeError("立てられない")
        real_start(thread)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(threading.Thread, "start", failing_start)
        with pytest.raises(pipe.PipeError, match="開けませんでした"):
            server.start()
    assert not server.running
    assert server._listening is None
    server.start()
    try:
        assert request({"method": "hello"}, name=server.name)["ok"] is True
    finally:
        server.stop()


def test_callers_that_come_and_go_never_free_the_name() -> None:
    """相手が繋いですぐ切るのを繰り返しても、受け口は名前を手放さない 繋ぐ途中で相手が消えた
    待ち受けを先に閉じてから作り直すと、名前の最後の 1 本が無い間に同じユーザーの別のアプリが
    名前を取り、2 つのアプリが同じ名前で受ける（Windows） Unix は錠を持ち続ける
    """
    server = PipeServer(Recorder(), name=_name())
    server.start()
    stop = threading.Event()

    def churn() -> None:
        while not stop.is_set():
            with contextlib.suppress(pipe.PipeError):
                pipe._open(server.name, 2.0).close()

    churners = [threading.Thread(target=churn, daemon=True) for _ in range(4)]
    try:
        for thread in churners:
            thread.start()
        for _ in range(200):
            other = PipeServer(Recorder(), name=server.name)
            with pytest.raises(PipeInUseError):
                other.start()
        assert server.running
    finally:
        stop.set()
        for thread in churners:
            thread.join(GUARD_SECONDS)
    try:
        # 繋いですぐ切った相手の接続のスレッドが席と断りの枠を持っている間は、次の相手が答えを
        # 受けずに閉じられる（決まりどおりの断り） 席が空くのを待ってから確かめる 受け口が
        # まだ受けていない切った相手が後から席を取りうるので、答えが返るまで繋ぎ直す
        # （Ubuntu の CI で 1 度 _CLOSED_EARLY で落ちた #654）
        wait_until(lambda: server.wait_clients(0.05), "接続のスレッドの終わり")
        wait_until(lambda: _hello_answered(server), "受け口が答える")
    finally:
        server.stop()


def _hello_answered(server: PipeServer) -> bool:
    """受け口が hello に答えたか 席が埋まっていて答えずに閉じられたら偽"""
    try:
        return request({"method": "hello"}, name=server.name)["ok"] is True
    except NotRunningError:
        return False


def test_a_stale_socket_left_by_a_crash_is_replaced(tmp_path: Any) -> None:
    """落ちたアプリが残したソケットで次のアプリが開けないと、外の AI からずっと繋がらない
    錠を取れた受け口は、残ったソケットを消して作り直す（Unix だけ Windows のパイプは名前が残らない）
    """
    if sys.platform == "win32":
        pytest.skip("Windows のパイプは持ち主が終われば名前が消える")
    import socket

    name = _name()
    Path(name).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    leftover = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # type: ignore[attr-defined,unused-ignore]
    leftover.bind(name)
    leftover.close()
    assert Path(name).exists()
    with pytest.raises(NotRunningError):
        request({"method": "hello"}, name=name)
    server = PipeServer(Recorder(), name=name)
    server.start()
    try:
        assert request({"method": "hello"}, name=name)["ok"] is True
    finally:
        server.stop()
    # 閉じたら自分のソケットを消す
    assert not Path(name).exists()


def test_a_full_queue_is_not_taken_for_an_app_that_is_not_running() -> None:
    """受け口の待ちの列が満ちただけで「アプリが起動していない」と答えると、繋ぎが重なったときに
    外の AI が諦める macOS は満ちたときも、誰も受けていない残りのソケットと同じ ECONNREFUSED を
    返すので、受け口の錠で見分ける（#611 の macOS の試験の揺れ） 錠を持つ物が居なければ、残った
    ソケットなので起動していないと答える
    """
    if sys.platform == "win32":
        pytest.skip("Windows の名前付きパイプは待ちの列を持たない")
    import fcntl
    import socket

    from sashimono.native import ipc

    name = _name()
    Path(name).parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = os.open(name + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # type: ignore[attr-defined,unused-ignore]
    queued: list[socket.socket] = []
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        listener.bind(name)
        listener.listen(1)
        # 受けずに繋ぎを溜めて列を満たす
        for _ in range(16):
            waiting = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # type: ignore[attr-defined,unused-ignore]
            waiting.setblocking(False)
            try:
                waiting.connect(name)
            except OSError:
                waiting.close()
                break
            queued.append(waiting)
        else:
            pytest.fail("待ちの列が満ちない")
        # 受け付けているアプリが居る 空くのを待って、期限で諦める
        with pytest.raises(TimeoutError):
            ipc.connect(name, 0.2)
        fcntl.flock(lock, fcntl.LOCK_UN)
        if sys.platform == "darwin":
            # 錠を持つ物が居ない（落ちたアプリの残り）
            with pytest.raises(FileNotFoundError):
                ipc.connect(name, 0.2)
    finally:
        for waiting in queued:
            waiting.close()
        listener.close()
        os.close(lock)


def test_a_folder_open_to_others_is_refused() -> None:
    """置き場がほかのユーザーにも開いている・別のユーザーの物だと、置いたソケットを他人に
    差し替えられ、作品の問いを他人の受け口へ送る どちらの側も使わずに断る（Unix だけ）
    """
    if sys.platform == "win32":
        pytest.skip("Windows のパイプは置き場を持たない")
    import tempfile

    folder = tempfile.mkdtemp()
    try:
        Path(folder).chmod(0o755)
        name = str(Path(folder) / "mcp-open.sock")
        with pytest.raises(pipe.PipeError, match="今のユーザーだけ"):
            PipeServer(Recorder(), name=name).start()
        with pytest.raises(OtherUserError):
            request({"method": "hello"}, name=name)
    finally:
        Path(folder).rmdir()


def _send_and_hang_up(name: str, message: dict[str, Any]) -> None:
    """1 通を送り、答えを読まずに切る（外の AI が待ち切れずに終わった形）"""
    handle = pipe._open(name, 2.0)
    try:
        pipe._client_write(handle, pipe._encode(message, 4096))
    finally:
        handle.close()


def _waiting_handler(entered: threading.Event, noticed: threading.Event) -> Any:
    """相手が切れた合図を待つ受け手 合図が無ければ印を残さない"""

    def handle(message: dict[str, Any]) -> dict[str, Any]:
        gone = pipe.connection_closed()
        entered.set()
        if gone is not None and gone.wait(30):
            noticed.set()
        return reply_ok({})

    return handle


def test_a_hung_up_caller_is_noticed_while_answering() -> None:
    """答えを待つ間に相手が切れても気付かないと、許可の窓で許された外の編集が、頼んだ相手の
    居ない所で作品を変える（#560） 切るのは答えを作り始めた後 送ってすぐ切ると、受ける前に
    切れた接続を捨てる OS（macOS）では答えを作る所まで来ない（下の試験）
    """
    entered = threading.Event()
    noticed = threading.Event()
    server = PipeServer(_waiting_handler(entered, noticed), name=_name())
    server.start()
    try:
        handle = pipe._open(server.name, 2.0)
        try:
            pipe._client_write(handle, pipe._encode({"method": "tools/call"}, 4096))
            assert entered.wait(GUARD_SECONDS)
        finally:
            handle.close()
        assert noticed.wait(GUARD_SECONDS)
    finally:
        server.stop()
    # 受け口の外から呼べば合図は無い（答えている 1 通の物だけを見せる）
    assert pipe.connection_closed() is None


def test_a_caller_that_hangs_up_right_after_sending_is_never_answered_unwatched() -> None:
    """送ってすぐ切った相手の頼みを、切れに気付かないまま動かすと、頼んだ相手の居ない所で作品が
    変わる（#560） 受ける前に切れた接続は、捨てる（macOS）か、渡して見張りが切れを拾う
    （Linux・Windows）のどちらか 送ってすぐ切ると macOS で答えを作る所まで来ずに、前の試験が
    30 秒待って落ちた（#611）
    """
    calls: list[bool] = []
    lock = threading.Lock()

    def handle(message: dict[str, Any]) -> dict[str, Any]:
        if message.get("method") == "tools/call":
            gone = pipe.connection_closed()
            noticed = gone is not None and gone.wait(GUARD_SECONDS)
            with lock:
                calls.append(noticed)
        return reply_ok({})

    server = PipeServer(handle, name=_name())
    server.start()
    try:
        for _ in range(20):
            _send_and_hang_up(server.name, {"method": "tools/call"})
        # 受け口は来た順に受けるので、後の問いに答えが来れば、先の 20 本はどれも受け終えている
        assert request({"method": "hello"}, name=server.name)["ok"] is True
        assert server.wait_clients(GUARD_SECONDS)
    finally:
        server.stop()
    assert all(calls)


class _HeldWatch(PipeServer):
    """見張りの始まりを試験の合図（``release``）まで止める受け口 止まった所で ``held`` を立てる"""

    def __init__(
        self,
        handler: Any,
        *,
        name: str,
        held: threading.Event,
        release: threading.Event,
    ) -> None:
        super().__init__(handler, name=name)
        self.held = held
        self.release = release

    def _watch(
        self,
        connection: IpcConnection,
        gone: threading.Event,
        finished: IpcEvent,
        ready: IpcEvent,
    ) -> None:
        self.held.set()
        self.release.wait(GUARD_SECONDS)
        super()._watch(connection, gone, finished, ready)


def test_the_handler_is_not_called_until_the_watch_has_started() -> None:
    """見張りが始まる前に答えを作ると、送ってすぐ切った相手の切れを拾う前に、自動で承認の編集が
    動く（#560） 見張りを止めている間は答えを作らず、始めさせた後は正常な接続に答える
    切れた合図が後から立つかを見るだけだと、先に答えを作っても通ってしまう（PR #637 の CodeRabbit）
    """
    calls: list[object] = []
    held = threading.Event()
    release = threading.Event()

    def handle(message: dict[str, Any]) -> dict[str, Any]:
        calls.append(message.get("method"))
        return reply_ok({})

    server = _HeldWatch(handle, name=_name(), held=held, release=release)
    server.start()
    answers: list[dict[str, Any]] = []
    caller = threading.Thread(
        target=lambda: answers.append(request({"method": "tools/call"}, name=server.name)),
        daemon=True,
    )
    try:
        caller.start()
        assert held.wait(GUARD_SECONDS)
        # 見張りが止まっている間に答えを作るなら、この間に作る（見張りの始まりを待つ上限より短く）
        threading.Event().wait(0.3)
        assert calls == []
        release.set()
        caller.join(GUARD_SECONDS)
        assert not caller.is_alive()
        assert calls == ["tools/call"]
        assert answers[0]["ok"] is True
    finally:
        release.set()
        server.stop()


class _GoneAtWatch(PipeServer):
    """見張りを始めた時にはもう相手が切れていた形 見張りは gone を立ててから ready を立てる"""

    def _watch(
        self,
        connection: IpcConnection,
        gone: threading.Event,
        finished: IpcEvent,
        ready: IpcEvent,
    ) -> None:
        gone.set()
        ready.set()


def test_a_caller_gone_when_the_watch_starts_is_not_answered() -> None:
    """見張りを始めた時に切れていたのに答えを作ると、頼んだ相手の居ない所で承認済みの編集が
    動く 送るのを止めるだけでは足りない（PR #637 の CodeRabbit）
    """
    calls: list[object] = []

    def handle(message: dict[str, Any]) -> dict[str, Any]:
        calls.append(message.get("method"))
        return reply_ok({})

    server = _GoneAtWatch(handle, name=_name())
    server.start()
    try:
        answer = request({"method": "tools/call"}, name=server.name)
    finally:
        server.stop()
    assert calls == []
    assert answer["error"]["kind"] == "closed"


def _ask_ignoring_failure(name: str) -> None:
    """1 通を送る 止めた受け口が断っても、試験が見るのは受け手の側なので構わない"""
    with contextlib.suppress(pipe.PipeError):
        request({"method": "tools/call"}, name=name)


def test_a_stop_before_the_watch_starts_never_runs_the_handler() -> None:
    """1 通を受けた後、見張りが始まる前に止めると、止めた後に外の AI の編集が始まりうる
    止めた時に答えを作っている接続の合図をその場で立て、見張りが始まっても答えを作らない
    （PR #637 の CodeRabbit）
    """
    calls: list[object] = []
    held = threading.Event()
    release = threading.Event()

    def handle(message: dict[str, Any]) -> dict[str, Any]:
        calls.append(message.get("method"))
        return reply_ok({})

    server = _HeldWatch(handle, name=_name(), held=held, release=release)
    server.start()
    caller = threading.Thread(target=_ask_ignoring_failure, args=(server.name,), daemon=True)
    try:
        caller.start()
        assert held.wait(GUARD_SECONDS)
        server.stop()
        release.set()
        assert server.wait_clients(GUARD_SECONDS)
    finally:
        release.set()
        server.stop()
        caller.join(GUARD_SECONDS)
    assert calls == []


def test_a_stop_gives_the_answering_call_its_cut_signal_at_once() -> None:
    """止めた後に見張りが読みを終えて合図を立てるのを待つと、その間に外の AI の編集が始まりうる
    止めた呼び出しの中で、答えを作っている接続の合図はもう立っている（PR #637 の CodeRabbit）
    """
    entered = threading.Event()
    proceed = threading.Event()
    seen: list[bool] = []

    def handle(message: dict[str, Any]) -> dict[str, Any]:
        gone = pipe.connection_closed()
        entered.set()
        proceed.wait(GUARD_SECONDS)
        seen.append(gone is not None and gone.is_set())
        return reply_ok({})

    server = PipeServer(handle, name=_name())
    server.start()
    caller = threading.Thread(target=_ask_ignoring_failure, args=(server.name,), daemon=True)
    try:
        caller.start()
        assert entered.wait(GUARD_SECONDS)
        server.stop()
        # 止めた呼び出しが戻った時点で立っていることを、見張りのスレッドを待たずに見る
        proceed.set()
        assert server.wait_clients(GUARD_SECONDS)
    finally:
        proceed.set()
        server.stop()
        caller.join(GUARD_SECONDS)
    assert seen == [True]


def test_a_caller_gone_before_being_taken_is_handled_the_same_way_each_time() -> None:
    """受ける前に相手が閉じきった接続 macOS は SO_NOSIGPIPE の印を断るので、渡さずに捨てる
    （印を付けずに渡すと、答えを書いたときの SIGPIPE でアプリごと落ちうる） Linux は渡し、
    届いた 1 通と終わりを読める どちらでも、後から来た接続は受けられる（#611）
    """
    if sys.platform == "win32":
        pytest.skip("Windows の名前付きパイプは受ける前から繋がっている（受けた後に切れを見る）")
    from sashimono.native import ipc

    name = _name()
    listener = ipc.listen(name)
    stop = ipc.event()
    try:
        gone = ipc.connect(name, 2.0)
        assert gone.write(b"gone", GUARD_SECONDS, []) == 4
        gone.close()
        alive = ipc.connect(name, 2.0)
        try:
            assert alive.write(b"alive", GUARD_SECONDS, []) == 5
            first = listener.accept(stop)
            assert first is not None
            try:
                got = first.read(16, GUARD_SECONDS, [])
                if sys.platform == "darwin":
                    assert got == b"alive"
                else:
                    assert got == b"gone"
                    assert first.read(16, GUARD_SECONDS, []) == b""
            finally:
                first.close()
        finally:
            alive.close()
    finally:
        listener.close()


def test_a_caller_that_sends_more_while_waiting_is_taken_for_gone() -> None:
    """答えを待つ間に相手が何かを送ると見張りの読みが終わる そこで切れたと見ないと、見張りが
    終わったまま、後の切断に気付けない（PR #566 の CodeRabbit の指摘）
    """
    entered = threading.Event()
    noticed = threading.Event()
    server = PipeServer(_waiting_handler(entered, noticed), name=_name())
    server.start()
    handle = pipe._open(server.name, 2.0)
    try:
        pipe._client_write(handle, pipe._encode({"method": "tools/call"}, 4096))
        assert entered.wait(30)
        # 見張りが読みを出した後に、決まりの外の 1 バイトを送る
        pipe._client_write(handle, b"x")
        assert noticed.wait(30)
    finally:
        handle.close()
        server.stop()


def test_a_caller_that_waits_is_not_taken_for_gone() -> None:
    """答えを待っているだけの相手を切れたと見ると、外の AI の編集がいつも断られる"""
    flags: list[bool] = []

    def handle(message: dict[str, Any]) -> dict[str, Any]:
        gone = pipe.connection_closed()
        assert gone is not None
        # 少し待つ間に立たなければ、待っている相手を切れたと見ていない
        flags.append(gone.wait(0.5))
        return reply_ok({"waited": True})

    server = PipeServer(handle, name=_name())
    server.start()
    try:
        assert request({"method": "hello"}, name=server.name) == reply_ok({"waited": True})
    finally:
        server.stop()
    assert flags == [False]


def test_stopping_tells_the_waiting_calls() -> None:
    """設定を切った・アプリを閉じた後も答えを待ち続けると、届かない答えのために窓が残る"""
    entered = threading.Event()
    noticed = threading.Event()
    server = PipeServer(_waiting_handler(entered, noticed), name=_name())
    server.start()

    def call() -> None:
        # 止めた後の答えは届かない 届かなかった訳は見ない
        with contextlib.suppress(pipe.PipeError):
            request({"method": "x"}, name=server.name)

    caller = threading.Thread(target=call, daemon=True)
    caller.start()
    try:
        assert entered.wait(30)
    finally:
        server.stop()
    assert noticed.wait(30)
    caller.join(30)


def test_a_request_that_cannot_be_watched_is_not_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    """切れたかを見張る合図を作れないまま答えを作ると、相手が切れても気付かず、許した編集が
    相手の居ない所で動く 答えを作る前に断る（PR #566 の CodeRabbit の指摘）
    """
    server = PipeServer(Recorder(), name=_name())
    called: list[dict[str, Any]] = []

    def answer(message: dict[str, Any]) -> dict[str, Any]:
        called.append(message)
        return reply_ok({})

    def broken_event() -> Any:
        raise OSError("合図を作れない")

    monkeypatch.setattr(pipe, "_new_event", broken_event)
    with pytest.raises(pipe.PipeError):
        server._answer_watching(Silent(), {"method": "x"}, answer)  # type: ignore[arg-type]
    assert called == []


def test_a_failed_wait_is_not_taken_for_a_cancel() -> None:
    """待つこと自体の失敗を取り消しと見ると、本人が取り消していないのに、外の AI へ取り消したと
    返す 訳を書いて返す（PR #566 の CodeRabbit の指摘） Rust の側は待つのに失敗したら OSError を
    投げ、合図が立ったときだけ None を返す
    """

    class FailingWait(Silent):
        def read(
            self, size: int, timeout: float | None, cancel: list[Any], started: Any = None
        ) -> bytes | None:
            raise OSError("パイプの読み書きを待つのに失敗しました（Windows のエラー 6）")

    stop = pipe.Cancel()
    with pytest.raises(pipe.PipeError) as caught:
        pipe._client_read(FailingWait(), 4, stop)  # type: ignore[arg-type]
    assert not isinstance(caught.value, pipe.CancelledError)
    assert "待つの" in str(caught.value)
    # 合図が立ったときだけ取り消し
    stop.set()
    with pytest.raises(pipe.CancelledError):
        pipe._client_read(Silent(), 4, stop)  # type: ignore[arg-type]


def test_an_answer_is_not_sent_when_the_call_was_cut_after_it_was_made() -> None:
    """答えを作った後・送る前に接続を切った（外の AI の許しを取り消した #561）のに送ると、取り消した
    接続へ作品の中身が届く（PR #568 の CodeRabbit の指摘）
    """

    def answer(message: dict[str, Any]) -> dict[str, Any]:
        gone = pipe.connection_closed()
        assert gone is not None
        made = reply_ok({"secret": "作品の中身"})
        gone.set()  # 作った後に切られた
        return made

    server = PipeServer(answer, name=_name())
    server.start()
    try:
        got = pipe.request({"method": "x"}, name=server.name)
    finally:
        server.stop()
    # 中身の代わりに断りが届く（外の AI は訳を本人へ伝えられる）
    assert "secret" not in json.dumps(got, ensure_ascii=False)
    assert got["error"]["kind"] == "closed"


def test_a_cut_between_encoding_and_writing_sends_no_contents() -> None:
    """答えを符号化した後・書き込みを始める前に接続を切ったのに書くと、取り消した接続へ作品の
    中身が届く 確かめを書き込みの直前に置く（PR #568 の CodeRabbit の 2 回目の指摘）
    """

    def answer(message: dict[str, Any]) -> dict[str, Any]:
        return reply_ok({"secret": "作品の中身"})

    server = PipeServer(answer, name=_name())

    def cut_now(cut: threading.Event | None) -> None:
        assert cut is not None
        cut.set()

    server._before_write = cut_now  # type: ignore[method-assign]  # この間で切る口
    server.start()
    try:
        got = pipe.request({"method": "x"}, name=server.name)
    finally:
        server.stop()
    assert "secret" not in json.dumps(got, ensure_ascii=False)
    assert got["error"]["kind"] == "closed"


def test_a_cancel_that_finished_first_stops_the_write_before_it_starts() -> None:
    """取り消した後に問いをアプリへ送ると、取り消した編集がアプリで動きうる 通り道は書ける時に
    合図より先に書くので、書く前に取り消しを見る（PR #637 の CodeRabbit）
    """

    class Recording(Silent):
        def __init__(self) -> None:
            self.written: list[bytes] = []

        def write(self, data: bytes, timeout: float | None, cancel: list[Any]) -> int | None:
            self.written.append(data)
            return len(data)

    stop = pipe.Cancel()
    stop.set()
    connection = Recording()
    with pytest.raises(pipe.CancelledError):
        pipe._client_write(connection, b"hello", stop)  # type: ignore[arg-type]
    assert connection.written == []


def test_an_answer_that_arrives_after_a_cancel_is_not_used() -> None:
    """取り消した後に届いた答えを使うと、外の AI へ取り消した問いの答えを返す 読めた後にも
    取り消しを見る（PR #637 の CodeRabbit）
    """
    stop = pipe.Cancel()

    class Answering(Silent):
        def read(
            self, size: int, timeout: float | None, cancel: list[Any], started: Any = None
        ) -> bytes | None:
            stop.set()  # 読みの途中で取り消された
            return b"x" * size

    with pytest.raises(pipe.CancelledError):
        pipe._client_read(Answering(), 4, stop)  # type: ignore[arg-type]


def test_the_next_place_is_tried_when_the_first_has_no_app(
    served: tuple[PipeServer, Recorder],
) -> None:
    """アプリと外の AI の子が別の置き場を選ぶ（Linux で XDG_RUNTIME_DIR が片方にだけある）と、
    アプリが起きていても繋がらない 選びうる置き場を順に試す（PR #637 の CodeRabbit）
    """
    server, _ = served
    connection = pipe._open_first([_name(), server.name], 2.0)
    connection.close()
    with pytest.raises(NotRunningError):
        pipe._open_first([_name(), _name()], 2.0)


def test_the_places_to_try_start_with_the_default_name() -> None:
    """既定の名前を先に試さないと、アプリの受け口があるのに古い置き場の別の物へ繋ぎうる"""
    places = pipe._targets()
    assert places[0] == pipe.pipe_name()
    assert len(set(places)) == len(places)


def test_a_timeout_too_long_to_count_is_refused_without_crashing(
    served: tuple[PipeServer, Recorder],
) -> None:
    """表せない長さの上限（1e30 秒）で Rust の側が落ちると、外の AI の子ごと終わる 値の誤りとして
    断る 表せるが時計を越える長さ（1e19 秒）は限り無く待つのと同じに扱う（PR #637 の CodeRabbit）
    """
    from sashimono.native import ipc

    server, _ = served
    with pytest.raises(ValueError, match="timeout"):
        ipc.connect(server.name, 1e30)
    connection = ipc.connect(server.name, 1e19)
    try:
        with pytest.raises(ValueError, match="timeout"):
            connection.read(1, 1e30, [])
        # 途方も無い大きさを頼んでも、受け皿を取れずに落ちない（届いた分を返す読み）
        with pytest.raises(TimeoutError):
            connection.read(2**63, 0, [])
    finally:
        connection.close()


def test_an_event_raised_again_after_lowering_wakes_the_waiter() -> None:
    """下ろした直後に立て直した合図で待つ所が起きないと、止めたのに見張りや受け付けが終わらない
    （PR #637 の CodeRabbit） 立て下ろしを何度繰り返しても、立っている間は待つ所が起きる
    """
    from sashimono.native import ipc

    event = ipc.event()
    for _ in range(200):
        event.set()
        event.clear()
        event.set()
        assert event.wait(GUARD_SECONDS)
        event.clear()
        assert not event.wait(0)
    waker = threading.Timer(0.05, event.set)
    waker.start()
    try:
        assert event.wait(GUARD_SECONDS)
    finally:
        waker.join()


@contextlib.contextmanager
def _stop_once_started(started: IpcEvent, stop: IpcEvent) -> Iterator[list[bool]]:
    """見張りの読みが started を立てた後に stop を立てる 時間で立てると、読みを始める前に
    stop が立つことがあり、止めた後は started を立てない守りで正しい作りでも落ちる
    （PR #637 の CodeRabbit） 中で読みが started を立てたかを渡された並びに入れる
    """

    def wake() -> None:
        if started.wait(GUARD_SECONDS):
            stop.set()

    waker = threading.Thread(target=wake, daemon=True)
    waker.start()
    seen: list[bool] = []
    try:
        yield seen
    finally:
        # 立てずに戻ったときも待つスレッドを放す 結果は呼ぶ側が seen で見る
        started.set()
        waker.join()


def test_the_started_signal_is_raised_once_the_read_is_waiting(
    served: tuple[PipeServer, Recorder],
) -> None:
    """見張りは読みを出し終えてから答えを作る 出す前に相手が切れていたら、立てずに読みが終わる
    （その時は答えを作らずに切れたと見る PR #637 の CodeRabbit）
    """
    from sashimono.native import ipc

    server, _ = served
    connection = ipc.connect(server.name, 2.0)
    try:
        started = ipc.event()
        stop = ipc.event()
        with _stop_once_started(started, stop) as seen:
            assert connection.read(1, GUARD_SECONDS, [stop], started) is None
            seen.append(started.is_set())
        assert seen == [True]
    finally:
        connection.close()


def test_a_short_wait_is_not_taken_for_a_glance() -> None:
    """1 ミリ秒に満たない上限をミリ秒へ切り捨てると、待たずに見るだけになる（Windows の 0 は
    待たない PR #637 の CodeRabbit） 正の端数は切り上げ、0 は待たずに見る 実時間で測ると
    Windows の時計の分解能で揺れるので、OS へ渡す値を確かめる
    """
    from sashimono.native import ipc

    assert ipc.wait_milliseconds(0) == 0
    assert ipc.wait_milliseconds(0.0005) == 1
    assert ipc.wait_milliseconds(1e-9) == 1
    assert ipc.wait_milliseconds(0.001) == 1
    assert ipc.wait_milliseconds(0.0011) == 2
    assert ipc.wait_milliseconds(None) == (0xFFFFFFFF if sys.platform == "win32" else -1)
    event = ipc.event()
    assert not event.wait(0.0005)
    assert not event.wait(0)
    event.set()
    assert event.wait(0.0005)
    assert event.wait(0)
    assert event.wait(None)


def _private_folder(path: Path, uid: str) -> bool:
    try:
        info = path.stat()
    except OSError:
        return False
    return stat.S_ISDIR(info.st_mode) and str(info.st_uid) == uid and info.st_mode & 0o077 == 0


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="XDG_RUNTIME_DIR は Linux の置き場"
)
def test_the_session_folder_is_tried_without_xdg_runtime_dir(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """外の AI が環境を絞って子を起こすと、子に XDG_RUNTIME_DIR が無い アプリが systemd の置き場で
    受けていても、子が /tmp だけを試すと「起動していない」と答える（PR #637 の CodeRabbit）
    """
    from sashimono.native import ipc

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    places = ipc.endpoints()
    uid = ipc.current_user()
    fallback = f"/tmp/sashimono-edit-{uid}/mcp.sock"
    # 環境変数が無ければ既定は /tmp の置き場 続けて systemd の置き場（今のユーザーだけの物のとき）
    assert places[0] == ipc.endpoint() == fallback
    session = Path(f"/run/user/{uid}")
    expected = f"{session}/sashimono-edit/mcp.sock"
    assert places == ([fallback, expected] if _private_folder(session, uid) else [fallback])


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="XDG_RUNTIME_DIR は Linux の置き場"
)
def test_an_unusable_runtime_folder_falls_back_to_tmp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """XDG_RUNTIME_DIR の下のソケットの名前が 107 バイトを越える・文字にならないと、値の誤りで
    候補が全部止まり /tmp を試さない（PR #637 の CodeRabbit） アプリも子も /tmp の置き場を選ぶ
    """
    from sashimono.native import ipc

    fallback = f"/tmp/sashimono-edit-{ipc.current_user()}/mcp.sock"
    deep = tmp_path / ("d" * 60) / ("e" * 60)
    deep.mkdir(parents=True)
    undecodable = tmp_path / os.fsdecode(b"\xff")
    undecodable.mkdir()
    for folder in (deep, undecodable):
        folder.chmod(0o700)
        monkeypatch.setenv("XDG_RUNTIME_DIR", os.fspath(folder))
        places = ipc.endpoints()
        assert fallback in places
        assert all(not place.startswith(os.fspath(folder)) for place in places)
        assert all(len(os.fsencode(place)) <= 107 for place in places)
        assert ipc.endpoint() == fallback


def test_a_read_with_a_signal_given_twice_still_watches(
    served: tuple[PipeServer, Recorder],
) -> None:
    """同じ合図を 2 つ渡すと、Linux の epoll は同じ fd を 2 度足せずに見張りの読みが落ちる
    （PR #637 の CodeRabbit） 重ねて渡しても、合図で止まる
    """
    from sashimono.native import ipc

    server, _ = served
    connection = ipc.connect(server.name, 2.0)
    try:
        started = ipc.event()
        stop = ipc.event()
        with _stop_once_started(started, stop) as seen:
            assert connection.read(1, GUARD_SECONDS, [stop, stop], started) is None
            seen.append(started.is_set())
        assert seen == [True]
    finally:
        connection.close()


def test_a_watch_asked_after_a_stop_does_not_say_it_started(
    served: tuple[PipeServer, Recorder],
) -> None:
    """止めの合図が立った後に見張りの読みを始めて started を立てると、止めた後に見張りが
    始まったと取られ、外の AI の編集が始まりうる（PR #637 の CodeRabbit）
    """
    from sashimono.native import ipc

    server, _ = served
    connection = ipc.connect(server.name, 2.0)
    try:
        started = ipc.event()
        stop = ipc.event()
        stop.set()
        assert connection.read(1, GUARD_SECONDS, [stop], started) is None
        assert not started.is_set()
    finally:
        connection.close()


def test_a_busy_place_does_not_stop_the_search(monkeypatch: pytest.MonkeyPatch) -> None:
    """先の置き場（/tmp）の受け口が満員で空かないだけで止めると、次の置き場（systemd の置き場）で
    受けているアプリへ届かない（PR #637 の CodeRabbit） 全部だめなら満員の案内を返す
    """
    tried: list[str] = []
    sentinel = object()

    def fake_open(target: str, connect_timeout: float) -> Any:
        tried.append(target)
        if target == "busy":
            raise pipe._BusyError(
                "Sashimono Edit が別の問いに答えています 少し待って呼び直してください"
            )
        if target == "missing":
            raise NotRunningError(pipe.NOT_RUNNING_MESSAGE)
        return sentinel

    monkeypatch.setattr(pipe, "_open", fake_open)
    assert pipe._open_first(["busy", "app"], 1.0) is sentinel
    assert tried == ["busy", "app"]
    with pytest.raises(pipe.PipeError, match="別の問いに答えています"):
        pipe._open_first(["busy", "missing"], 1.0)


@pytest.mark.parametrize("platform", ["freebsd14", "openbsd7", "sunos5", "cygwin"])
def test_untried_systems_are_refused(monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    """守り（置き場の権限・相手のユーザーの確かめ・横取りの錠）を試していない OS で受け口を
    開くと、試していない守りのまま作品を外へ出す 支える 3 つのほかは、受け口も繋ぎも断る
    （PR #637 の Copilot）
    """
    monkeypatch.setattr(sys, "platform", platform)
    assert not pipe.supported()
    with pytest.raises(pipe.PipeError, match="この OS では使えません"):
        PipeServer(Recorder(), name="unused")
    with pytest.raises(NotRunningError, match="この OS では使えません"):
        request({"method": "hello"}, name="unused")


@pytest.mark.parametrize("platform", ["win32", "linux", "darwin"])
def test_the_supported_systems_are_the_three(
    monkeypatch: pytest.MonkeyPatch, platform: str
) -> None:
    """支える OS は Windows・Linux・macOS の 3 つ

    壊れて支える OS を誤って断ると、その OS の利用者が外の AI から
    Sashimono へ繋げなくなる 逆に試していない OS を通すと、守り（置き場の権限・相手の
    ユーザーの確かめ・横取りの錠）を確かめていない通り道が開く（後者は上の試験が見る）
    （PR #637 の CodeRabbit）
    """
    monkeypatch.setattr(sys, "platform", platform)
    assert pipe.supported()
