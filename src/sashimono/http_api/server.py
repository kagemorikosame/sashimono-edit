"""HTTP の API の受け口を開け閉めする（#507）

uvicorn は Qt の UI スレッドと別のスレッドで動かす 要求は FastAPI の作業のスレッドで
ブリッジへ渡り、ブリッジが UI スレッドの順番に並べる（名前付きパイプの外の AI と同じ）
UI スレッドで uvicorn を回すと、待っている要求が画面を止める

ポートはこちらで先に 127.0.0.1 へ結んでから uvicorn へ渡す 渡せば

- 開けなかった訳（ほかのプログラムが使っている）を、開く呼び出しの中で受け取れる
  uvicorn に結ばせると、作業のスレッドの中で ``sys.exit`` して黙って終わる
- Windows の ``SO_EXCLUSIVEADDRUSE`` を付けられる 付けないと、同じポートへ別のプログラムが
  重ねて結び、こちらへ来るはずの要求（合言葉付き）を横取りできる

設定が切（既定）のときはポートを結ばない 外からはアプリが起動していないのと同じに見える
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sashimono.ai.contract import Invoke, Operation
from sashimono.external.limits import HTTP_API_DEFAULT_PORT, HTTP_API_PORT_RANGE

if TYPE_CHECKING:
    import uvicorn

    from sashimono.http_api.service import ApiService

__all__ = ["DEFAULT_PORT", "HOST", "PORT_RANGE", "HttpAccess"]

#: 受けるのは 127.0.0.1 だけ 外のネットワークへは開かない
HOST = "127.0.0.1"
#: 既定のポートと選べる範囲（設定も読むので :mod:`sashimono.external.limits` に置く）
DEFAULT_PORT = HTTP_API_DEFAULT_PORT
PORT_RANGE = HTTP_API_PORT_RANGE


@dataclass(frozen=True, slots=True)
class _Wanted:
    port: int
    token: str


@dataclass(slots=True)
class _Running:
    wanted: _Wanted
    port: int
    server: uvicorn.Server
    service: ApiService
    thread: threading.Thread


def _bind(port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        exclusive = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)
        if exclusive is not None:
            sock.setsockopt(socket.SOL_SOCKET, exclusive, 1)
        sock.bind((HOST, port))
        sock.listen(64)
    except OSError:
        sock.close()
        raise
    return sock


class HttpAccess:
    """設定「HTTP の API を受け付ける」の入切とポートと合言葉に合わせて、受け口を開け閉めする

    ``invoke`` はブリッジの口（:meth:`~sashimono.ai.remote.ExternalBridge.invoke`）
    呼ぶたびに読む関数で渡す ブリッジは設定を切るたびに取り替わるので、作った時の物を
    持ち続けると、中断した古いブリッジへ渡り続ける
    """

    def __init__(
        self,
        invoke: Callable[[], Invoke],
        wait_seconds: Callable[[], float],
    ) -> None:
        self._invoke = invoke
        self._wait_seconds = wait_seconds
        self._wanted: _Wanted | None = None
        self._running: _Running | None = None

    @property
    def listening(self) -> bool:
        running = self._running
        return (
            running is not None
            and running.thread.is_alive()
            and not running.server.should_exit
            and running.server.started
        )

    @property
    def port(self) -> int | None:
        """開いているポート（設定で 0 を渡した試験は、OS が選んだ番号） 閉じていれば ``None``"""
        running = self._running
        return running.port if running is not None and not running.server.should_exit else None

    @property
    def waiting_to_open(self) -> bool:
        """入れたのに開けずにいる（前の受け口が閉じ終えていない・ポートが塞がっている）"""
        running = self._running
        return self._wanted is not None and (running is None or running.server.should_exit)

    def retry(self) -> bool:
        """開けずにいた受け口をもう 1 度開いてみる 開けたら真"""
        wanted = self._wanted
        return wanted is not None and self._open(wanted) == ""

    def set_enabled(self, enabled: bool, *, port: int, token: str) -> str:
        """入切を当てる 開けなかったときは訳の文を返す（開けたか切ったなら空）

        開けなかったときも入れたことは覚え、:attr:`waiting_to_open` を立てる 画面が時々
        :meth:`retry` を呼ぶ ポートか合言葉が変わったら閉じて開き直す 古い合言葉の受け口を
        残すと、作り直す前の合言葉を知る物がまだ呼べる
        """
        if not enabled:
            self._wanted = None
            self.close()
            return ""
        if not token:
            self._wanted = None
            self.close()
            return (
                "HTTP の API の合言葉が空なので、受け口を開いていません"
                " 設定画面で作り直してください"
            )
        wanted = _Wanted(port, token)
        running = self._running
        if running is not None and running.wanted == wanted and not running.server.should_exit:
            self._wanted = wanted
            return ""
        self.close()
        self._wanted = wanted
        return self._open(wanted)

    def _open(self, wanted: _Wanted) -> str:
        previous = self._running
        if previous is not None and previous.thread.is_alive():
            return "前の HTTP の受け口を閉じている途中です 閉じ終えたら開きます"
        # 読むのは開くときだけ 切（既定）の人の起動で FastAPI と uvicorn を読まない
        import uvicorn

        from sashimono.http_api.app import create_app
        from sashimono.http_api.service import ApiService

        try:
            sock = _bind(wanted.port)
        except OSError as exc:
            return (
                f"HTTP の API のポート {wanted.port} を開けませんでした（{exc.strerror or exc}）"
                " ほかのプログラムが使っていないかを確かめるか、設定でポートを変えてください"
            )
        port = int(sock.getsockname()[1])
        service = ApiService(self._call_bridge)
        app = create_app(service, token=wanted.token, port=port, wait_seconds=self._wait_seconds)
        config = uvicorn.Config(
            app,
            # 記録の設定を uvicorn に書き換えさせない 窓のアプリ（標準出力が無い）で落ちる
            log_config=None,
            access_log=False,
            lifespan="off",
            http="h11",
            loop="asyncio",
            ws="none",
            server_header=False,
            timeout_graceful_shutdown=1,
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(
            target=server.run, kwargs={"sockets": [sock]}, name="sashimono-http-api", daemon=True
        )
        self._running = _Running(wanted, port, server, service, thread)
        thread.start()
        return ""

    def _call_bridge(self, operation: Operation, arguments: dict[str, Any], /) -> object:
        return self._invoke()(operation, arguments)

    def wait_started(self, seconds: float) -> bool:
        """開き終えるまで待つ（試験と道具用） 画面は待たない（開くのは作業のスレッド）"""
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            running = self._running
            if running is None or not running.thread.is_alive():
                return False
            if running.server.started:
                return True
            time.sleep(0.01)
        return False

    def close(self) -> None:
        """受け付けをやめる UI スレッドから呼ぶので、答えを作っている要求は待たない

        待っている呼び出しとジョブの切れた合図を先に立てる 立てないと、閉じた後も許可の窓が
        出て、許すと閉じた受け口からの編集が入る
        """
        running = self._running
        if running is None:
            return
        running.service.close()
        running.server.should_exit = True
        # 繋がっている相手が答えを待っていても待たない（答えは切れた合図で断りになる）
        running.server.force_exit = True

    def join(self, seconds: float) -> bool:
        """閉じ終えるまで待つ（試験と道具用） 閉じ終えたら真"""
        running = self._running
        if running is None:
            return True
        running.thread.join(seconds)
        return not running.thread.is_alive()
