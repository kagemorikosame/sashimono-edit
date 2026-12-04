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

import asyncio
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sashimono.ai.contract import Invoke, Operation
from sashimono.core.i18n import tr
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


#: 同時に受ける数（uvicorn の ``limit_concurrency``）
MAX_CONNECTIONS = 32
#: 繋いでから最初の要求の見出しを読み終えるまでの締め切り（秒） 見出しを途中まで送って
#: 止めた接続を残し続けないため
HEADER_SECONDS = 10.0
#: 閉じるときに、断りの答えを返し終えるのを待つ長さ（秒）
CLOSE_GRACE_SECONDS = 2


def _guarded_protocol() -> type[asyncio.Protocol]:
    """見出しの締め切りを足した h11 の受け口 uvicorn は繋いだ後の見出しを期限なく待つ"""
    from uvicorn.protocols.http.h11_impl import H11Protocol

    class GuardedH11(H11Protocol):
        _header_timer: asyncio.TimerHandle | None = None

        # uvicorn の基底と同じく、asyncio の基底より狭い型（Transport）で受ける
        def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
            super().connection_made(transport)
            self._header_timer = self.loop.call_later(HEADER_SECONDS, self._header_deadline)

        def _header_deadline(self) -> None:
            # 最初の要求が始まっていなければ切る（始まった後の待ちは uvicorn の決まりに任せる）
            if self.cycle is None and not self.transport.is_closing():
                self.transport.close()

        def connection_lost(self, exc: Exception | None) -> None:
            if self._header_timer is not None:
                self._header_timer.cancel()
            super().connection_lost(exc)

    return GuardedH11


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

    def retry(self) -> str | None:
        """開けずにいた受け口をもう 1 度開いてみる

        開けたら空、まだ前の受け口が閉じ終えていなければ ``None``、開けなかったら訳の文
        """
        wanted = self._wanted
        if wanted is None:
            return None
        return self._open(wanted)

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
        # 前の受け口が閉じ終えていないだけなら訳を出さない 合言葉の作り直しやポートの変更の
        # たびに「開けませんでした」と出すと、本人は壊れたと思う 閉じ終えたら見張りの時計が開く
        return self._open(wanted) or ""

    def _open(self, wanted: _Wanted) -> str | None:
        """開く 開けたら空、前の受け口が閉じ終えていなければ ``None``、開けなかったら訳の文"""
        previous = self._running
        if previous is not None and previous.thread.is_alive():
            return None
        # 読むのは開くときだけ 切（既定）の人の起動で FastAPI と uvicorn を読まない
        import uvicorn

        from sashimono.http_api.app import create_app
        from sashimono.http_api.service import ApiService

        try:
            sock = _bind(wanted.port)
        except OSError as exc:
            # 状態の表示へ出す文なので訳す OS の理由（strerror）は OS の言語のまま埋める
            return tr(
                "HTTP の API のポート {port} を開けませんでした（{reason}）"
                " ほかのプログラムが使っていないかを確かめるか、設定でポートを変えてください",
                port=wanted.port,
                reason=exc.strerror or exc,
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
            http=_guarded_protocol(),
            # 同時に受ける数の上限 越えた分は 503 で断る 上限が無いと、繋いだまま止めた相手が
            # 作業の枠と記憶を使い切る
            limit_concurrency=MAX_CONNECTIONS,
            loop="asyncio",
            ws="none",
            server_header=False,
            # 閉じるときは、切れた合図で断った答えを返し終えるのを少しだけ待つ ブリッジは
            # 合図を区切り（0.2 秒）ごとに見るので、これより短いと断りの答えが素の誤りに変わる
            timeout_graceful_shutdown=CLOSE_GRACE_SECONDS,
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
        # 終わりは待たない（作業のスレッドが閉じる） 待っている要求は切れた合図で断りになり、
        # uvicorn は :data:`CLOSE_GRACE_SECONDS` だけその答えを返し終えるのを待つ
        running.server.should_exit = True

    def join(self, seconds: float) -> bool:
        """閉じ終えるまで待つ（試験と道具用） 閉じ終えたら真"""
        running = self._running
        if running is None:
            return True
        running.thread.join(seconds)
        return not running.thread.is_alive()
