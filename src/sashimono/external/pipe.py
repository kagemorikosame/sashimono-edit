"""起動中のアプリと ``--mcp`` の子をつなぐ通り道（#559 #611）

通り道そのもの（作る・繋ぐ・読み書きする・相手を確かめる）は Rust の拡張
（``native/src/ipc/`` 包みは :mod:`sashimono.native.ipc`）にある Windows は名前付きパイプ、
Linux と macOS は Unix ドメインソケット 名前は今のユーザーごと（Windows は
``\\\\.\\pipe\\SashimonoEdit-mcp-<ユーザーの SID>`` Unix は今のユーザーだけの置き場の ``mcp.sock``）

守り（3 つの OS で同じ 詳しくは ``native/src/ipc/mod.rs``）

- 受け口は今のユーザーだけが開ける Windows は DACL に今のユーザーの SID だけを書く Unix は
  0700 の置き場に 0600 のソケットを置き、繋いできた相手のユーザーも確かめる
- アプリは名前を横取りされない Windows は最初の 1 本を ``FILE_FLAG_FIRST_PIPE_INSTANCE`` で
  作る Unix は名前の錠を取れた 1 つだけが受ける 先にあれば :class:`PipeInUseError`
- ``--mcp`` の側は、繋いだ相手のプロセスが今のユーザーで動いているかを見てから送る 別の
  ユーザーの受け口へ作品の問いを送らない Windows は相手に自分の権限を借りさせない
  （``SECURITY_IDENTIFICATION``）
- 別の PC からの接続は断る（Windows は ``PIPE_REJECT_REMOTE_CLIENTS`` Unix ドメインソケットは
  その PC の中だけ）
- 1 通は長さを先に送り、:data:`~sashimono.external.limits.MAX_MESSAGE_BYTES` を超える物は
  中身を読まずに断る

1 回の接続で 1 往復だけする 繋いだまま持つと、アプリを閉じて開き直したときに子が古い
接続を掴んだまま止まる

1 通の中身は JSON の object で、答えは ``{"ok": true, "result": ...}`` か
``{"ok": false, "error": {"kind": ..., "message": ...}}`` 中身の意味（``method`` と
``params``）はアプリの側（:mod:`sashimono.ai.remote`）と ``--mcp`` の側
（:mod:`sashimono.external.relay`）が決める ここは運ぶだけ

Qt を読まない ``--mcp`` の子もここを使う（:mod:`sashimono.external` の説明）
"""

from __future__ import annotations

import contextlib
import json
import struct
import sys
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

from sashimono.external.limits import MAX_MESSAGE_BYTES
from sashimono.native import ipc

if TYPE_CHECKING:
    from sashimono.native._ext import IpcConnection, IpcEvent, IpcListener

__all__ = [
    "Cancel",
    "CancelledError",
    "NotRunningError",
    "OtherUserError",
    "PipeError",
    "PipeInUseError",
    "PipeServer",
    "canonical_user",
    "connection_closed",
    "current_user",
    "pipe_name",
    "reply_error",
    "reply_ok",
    "request",
    "server_is_same_user",
    "supported",
]

#: 1 通の頭に付ける長さ（4 バイトの符号なし 小さい方が先）
_HEADER = struct.Struct("<I")
#: 繋いでから 1 通目が届くまで待つ上限（秒） 繋いだまま黙る相手で受け口を塞がせない
READ_TIMEOUT = 30.0
#: 答えを書き終えて、相手が受け取って閉じるまで待つ上限（秒）
WRITE_TIMEOUT = 60.0
#: 同時に受ける接続の数 Claude Code と Codex を両方つないでも、道具は 1 つずつ動く
#: （ブリッジが編集画面のスレッドで順に動かす） 送る前の確かめを待つ呼び出しがあっても、
#: ほかの道具の答えが返るよう少し多めに取る
#: 外の AI の接続はそれぞれ 1 本を開けたままにする（#561 ``attach`` 接続の数の上限は
#: :data:`sashimono.ai.remote_clients.MAX_SESSIONS` の 8） その 8 本で埋まっても、道具の呼び出しの
#: 分が残るよう 8 本を足す ここは答えを作る接続（``_slots``）の数で、満員で待つ接続と次を待つ
#: 1 本は別に数える
MAX_CLIENTS = 16
#: 満員のとき、席が空くのを待ってから断るまでの上限（秒） 答えを受け取った相手が閉じてから
#: 席が返るまでには少し間があり、すぐ断ると、答えを受け取ってすぐ次を呼んだ外の AI が訳の
#: 分からない満員で断られる（CI の遅い機械で起きた）
SLOT_WAIT = 1.0  #: アプリが別の呼び出しの答えを書いている間、``--mcp`` の側が空きを待つ上限（秒）
CONNECT_TIMEOUT = 5.0
#: 1 回で読む上限（バイト） 1 回で届くのは OS の溜め（Windows のパイプは 64 KiB）の分までなので、
#: それより大きく取っても回数は減らず、受け皿を取るたびに大きなメモリを取り直して遅くなる
#: （#611 で 1 MiB にしたら上限に近い 1 通が 7% 遅くなった）
_READ_CHUNK = 64 * 1024
#: 1 回で書く量（バイト） 書いている途中で切ったら残りを書かない（:meth:`PipeServer._write_all`）
#: ので、確かめる間を空けすぎないよう OS の溜め（Windows のパイプは 64 KiB）と同じにする
_WRITE_CHUNK = 64 * 1024


class PipeError(Exception):
    """通り道で運べなかった 文は人と AI にそのまま見せる"""


class NotRunningError(PipeError):
    """アプリが起動していないか、設定で受け付けていない"""


class OtherUserError(PipeError):
    """受け口の向こうが今のユーザーではない"""


class PipeInUseError(PipeError):
    """同じ名前の受け口が先にある（別の Sashimono か、名前を横取りした物）"""


class _StoppedError(Exception):
    """受け口を止めた 待っている読み書きをやめる"""


class _WatchSetupError(PipeError):
    """1 通の相手が切れたかの見張りを始められない 頼みは動かさずに断る

    答えを作る所（``answer_with``）が投げた :class:`PipeError` と分ける 同じに受けると、
    作りの誤りが見張れなかった訳として返り、記録の係へ届かない（PR #566 の CodeRabbit）
    """


#: 見張りが読みを出し終えるのを待つ上限（秒） 見張りのスレッドはすぐ読みを出すので、これを
#: 越えるのは機械が止まりかけているとき 待ち続けると、受け口の 1 本を塞いだままになる
WATCH_READY_TIMEOUT = 5.0


#: いま答えている 1 通の相手が切れた合図 :class:`PipeServer` が ``handle`` を呼ぶ間だけ立てる
#: 受け口の形（``handle`` の引数）を変えずに、待つ側（許可の窓 #560）へ渡すため
_CONNECTION: ContextVar[threading.Event | None] = ContextVar("pipe_connection", default=None)


def connection_closed() -> threading.Event | None:
    """いま答えている 1 通の相手が切れたら立つ合図 受け口の外から呼べば ``None``"""
    return _CONNECTION.get()


#: 通り道を使える OS（``sys.platform``） 実装と試験で支える 3 つだけ ほかの Unix（FreeBSD
#: など）は守り（置き場の権限・相手のユーザーの確かめ・横取りの錠）を試していないので開けない
#: （PR #637 の Copilot） Rust の側も同じ 3 つでだけ通り道を組む
SUPPORTED_PLATFORMS = ("win32", "linux", "darwin")


def supported() -> bool:
    """この OS で通り道を使えるか Windows・Linux・macOS だけ"""
    return sys.platform in SUPPORTED_PLATFORMS


def reply_ok(result: object) -> dict[str, Any]:
    return {"ok": True, "result": result}


def reply_error(kind: str, message: str) -> dict[str, Any]:
    return {"ok": False, "error": {"kind": kind, "message": message}}


#: 断りの文 アプリが起動していないのと設定が切なのは、通り道からは見分けられない
NOT_RUNNING_MESSAGE = (
    "Sashimono Edit が起動していないか、表示 → 設定… の「外の AI からの接続を受け付ける」が"
    "切になっています アプリを起動して設定を入にしてから、繋ぎ直してください"
)
OTHER_USER_MESSAGE = (
    "Sashimono Edit の受け口が今のユーザーの物ではないので、繋ぎませんでした"
    " 別のユーザーのアプリへ作品の問いを送らないためです"
)
UNSUPPORTED_MESSAGE = "外の AI からの接続は、この OS では使えません"


def _fail(what: str, exc: BaseException) -> PipeError:
    return PipeError(f"{what}に失敗しました（{exc}）")


def current_user() -> str:
    """今のユーザー Windows は SID Unix は uid"""
    return ipc.current_user()


def canonical_user(text: str) -> str:
    """ユーザーの書き方をそろえる Windows は SDDL の別名（``LA`` など）を ``S-1-5-…`` へ直す

    Windows は SDDL へ書き戻すとき、よく知られた SID を別名で書く 組み込みの Administrator で
    動かすと今のユーザーが ``LA`` になる（CI の機械） 文字のまま比べると、正しい権限を違うと見誤る
    """
    return ipc.canonical_user(text)


def pipe_name(tag: str | None = None) -> str:
    """今のユーザーの受け口の名前 ``tag`` を渡すと同じ置き場の別の名前（試験が使う）"""
    try:
        return ipc.endpoint(tag)
    except OSError as exc:
        raise _fail("受け口の名前を決めるの", exc) from None


def server_is_same_user(connection: IpcConnection) -> bool:
    """繋いだ相手のプロセスが、今のユーザーで動いているか 確かめられなければ偽

    Windows はパイプの持ち主（owner）では見ない 管理者として動かしたアプリの物は持ち主が
    Administrators の組になり、同じ人のアプリを別のユーザーと見誤る
    """
    return connection.peer_is_same_user()


def _new_event() -> IpcEvent:
    """止める・取り消す合図 試験が作れない場合を真似る口"""
    return ipc.event()


def _encode(message: object, limit: int) -> bytes:
    body = dump_json(message)
    if len(body) > limit:
        raise PipeError(
            f"1 通が大きすぎます（{len(body)} バイト 上限 {limit} バイト）"
            " offset と limit、言葉や時刻で絞ってください"
        )
    return _HEADER.pack(len(body)) + body


def dump_json(message: object) -> bytes:
    """JSON の UTF-8 のバイト列 単独のサロゲートを含む文字も送れる形にする

    効果の値には読めないバイトを持つ文字（surrogateescape）が入りうる そのまま UTF-8 にすると
    投げて、1 通が届かずに接続が切れる その時だけ全部を ``\\uXXXX`` で書く（ふだんの日本語は
    そのまま書く） 上限は書いた後のバイト数で見る
    """
    try:
        return json.dumps(message, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        return json.dumps(message).encode("ascii")


def _refuse_constant(name: str) -> object:
    """JSON に無い数（NaN・Infinity）を読まない Python の既定は読んでしまい、壊れた 1 通が通る"""
    raise ValueError(f"JSON に無い数です: {name}")


def _decode(body: bytes) -> dict[str, Any]:
    try:
        value = json.loads(body.decode("utf-8"), parse_constant=_refuse_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise PipeError(f"読めない 1 通でした（JSON ではありません: {exc}）") from None
    if not isinstance(value, dict):
        raise PipeError("読めない 1 通でした（JSON の object ではありません）")
    return value


def _read_io(
    connection: IpcConnection, size: int, timeout: float | None, cancel: list[IpcEvent]
) -> bytes:
    """``size`` バイトまで読む 相手が閉じていれば空 合図が立てば :class:`_StoppedError`

    待つこと自体の失敗は、取り消し（合図）と取り違えずに訳を返す（取り消していないのに
    取り消したと外の AI へ返さない PR #566 の CodeRabbit）
    """
    try:
        data = connection.read(size, timeout, cancel)
    except TimeoutError:
        raise PipeError("相手が時間内に何も送りませんでした") from None
    except OSError as exc:
        raise _fail("読み書き", exc) from None
    if data is None:
        raise _StoppedError
    return data


def _write_io(
    connection: IpcConnection, data: bytes, timeout: float | None, cancel: list[IpcEvent]
) -> int:
    """書けたバイト数 相手が閉じていれば 0 合図が立てば :class:`_StoppedError`"""
    try:
        sent = connection.write(data, timeout, cancel)
    except TimeoutError:
        raise PipeError("相手が答えを受け取りませんでした") from None
    except OSError as exc:
        raise _fail("読み書き", exc) from None
    if sent is None:
        raise _StoppedError
    return sent


# --- アプリの側 ---


class PipeServer:
    """アプリの受け口 1 通ごとに ``handle`` を別のスレッドで呼び、答えを返す

    ``handle`` は要求の object を受け取り、答えの object（:func:`reply_ok` か
    :func:`reply_error`）を返す 長く待ってよい（送る前の確かめの窓など） ほかの接続は
    別のスレッドで受けるので塞がらない
    """

    def __init__(
        self,
        handle: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        name: str | None = None,
        max_bytes: int = MAX_MESSAGE_BYTES,
        max_clients: int = MAX_CLIENTS,
        read_timeout: float = READ_TIMEOUT,
    ) -> None:
        if not supported():
            raise PipeError(UNSUPPORTED_MESSAGE)
        self._handle = handle
        self.name = name if name is not None else pipe_name()
        self._max_bytes = max_bytes
        self._read_timeout = read_timeout
        self._slots = threading.BoundedSemaphore(max_clients)
        self._max_clients = max_clients
        #: 止める合図 受け口を作り直しても同じ物を使う 止めた後も答えを待つ呼び出し（送る前の
        #: 確かめ）のスレッドが合図を見るので、止めるたびに作り直すと、古い合図を待たせることになる
        try:
            self._stop_event = _new_event()
        except OSError as exc:
            raise _fail("止める合図を作るの", exc) from None
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        #: 作ったまま繋がるのを待っている受け口 止めるときに閉じる
        self._listening: IpcListener | None = None
        self._clients: set[threading.Thread] = set()
        #: 接続ごとの 1 通目の期限（受けた時に決める :meth:`_spawn`）
        self._deadlines: dict[IpcConnection, float] = {}
        #: 作った接続のスレッド（終わったものは wait_clients が外す）
        self._spawned: list[threading.Thread] = []
        #: 止めたか 止めた後に出来上がった答えは送らない（切る前の問いの結果が後から外へ出ない）
        self._stopped = threading.Event()
        #: 開いた回数 接続は受けた時の世代を覚え、答える時に違えば送らない
        self._generation = 0
        #: 満員の時に席が空くのを待つ接続の数 これも越えたら断らずに閉じる（受け口を使い切らない）
        self._waiters = threading.BoundedSemaphore(max_clients)
        #: 答えを作っている接続の切れた合図 止めたらその場で全部立てる 見張りが止めの合図で
        #: 読みを終えて立てるのを待つと、その間に外の AI の編集が始まりうる（PR #637 の CodeRabbit）
        self._watched: set[threading.Event] = set()

    @property
    def running(self) -> bool:
        """受け付けているか 止めるよう頼んだ後、まだ終わっていない間は偽"""
        thread = self._thread
        return thread is not None and thread.is_alive() and not self._stopped.is_set()

    @property
    def stopping(self) -> bool:
        """止めるよう頼んだ受け付けのスレッドが、まだ終わっていない この間は開き直せない"""
        thread = self._thread
        return thread is not None and thread.is_alive() and self._stopped.is_set()

    def start(self, handle: Callable[[dict[str, Any]], dict[str, Any]] | None = None) -> None:
        """受け付けを始める 受け口はここで作るので、名前が先にあればここで投げる

        ``handle`` を渡すと、これから受ける接続はそれで答える 前に受けた接続は、受けた時の
        物のまま答える（切って入れ直した後に、前の接続が新しいブリッジへ問いを渡さないように）
        """
        if self.running:
            return
        if self.stopping:
            # 前の受け付けのスレッドがまだ片付けている 重ねて立てると、2 本が同じ名前で受ける
            raise PipeError("前の受け口を閉じている途中です 少し待ってから設定を入れ直してください")
        with self._lock:
            leftover = bool(self._clients)
        if leftover:
            # 前に止めた時の接続がまだ残っている 残りが終わってから開き直す（呼ぶ側が後でまた
            # 試す） Windows は残った接続が名前を持ち続けるので作れず、Unix は作れてしまう
            # どちらでも同じに断り、前の世代の接続と新しい受け口が並ぶ時を作らない
            raise PipeError("前の接続を閉じている途中です 少し待ってから設定を入れ直してください")
        if handle is not None:
            self._handle = handle
        first = self._create()
        # 世代を進める 前の世代の接続が開き直した後に答えを作り終えても、その答えは送らない
        self._generation += 1
        self._stopped.clear()
        self._stop_event.clear()
        self._listening = first
        thread = threading.Thread(
            target=self._accept, args=(first,), name="sashimono-mcp-pipe", daemon=True
        )
        try:
            thread.start()
        except RuntimeError as exc:
            # 立てられなければ、作った待ち受けを閉じて元へ戻す 残すと、次に開くときに自分の
            # 待ち受けを「先にある」と見て開けない
            self._release_listening(first)
            raise PipeError(f"外の AI の受け口を開けませんでした: {exc}") from None
        self._thread = thread

    def stop(self, timeout: float = 5.0) -> None:
        """受け付けをやめる 待つのは受け付けのスレッドだけで、答えを作っている接続は待たない

        画面のスレッドから呼ぶので、送る前の確かめを待つ接続を待つと画面が止まる 答えを
        作っている接続は、出来上がっても答えを送らずに閉じる 呼ぶ側は先にブリッジを中断させる
        （:meth:`~sashimono.ai.bridge.EditorBridge.cancel`） 残った接続の終わりを待つのは
        :meth:`wait_clients` 待っている呼び出しには相手が切れた合図（:func:`connection_closed`）
        も立てる 外の AI の許可の待ち（#560）はそれを見て、作品を変えずに断る
        """
        thread = self._thread
        if thread is None:
            return
        self._stopped.set()
        self._stop_event.set()
        with self._lock:
            for gone in self._watched:
                gone.set()
        thread.join(timeout)
        if not thread.is_alive():
            # 終わり切っていない受け付けのスレッドは持ったままにする 手放すと、開き直した後に
            # 古いスレッドがまだ動いている（running が偽に見えて 2 本目が立つ）
            self._thread = None

    def wait_clients(self, timeout: float) -> bool:
        """接続のスレッドが終わるまで待つ 上限までに終われば真

        スレッドは自分を一覧から外した後にも、投げた物を記録の係（``threading.excepthook``）へ
        渡す 一覧だけを見ると、渡し終える前に終わったと見なすので、作ったスレッドを全部覚えて
        終わりまで待つ
        """
        deadline = time.monotonic() + timeout
        with self._lock:
            spawned = list(self._spawned)
        for thread in spawned:
            thread.join(max(0.0, deadline - time.monotonic()))
        with self._lock:
            self._spawned = [thread for thread in self._spawned if thread.is_alive()]
            return not self._spawned

    def _create(self) -> IpcListener:
        """受け口を作る 名前が先にあれば :class:`PipeInUseError`"""
        try:
            return ipc.listen(self.name)
        except FileExistsError:
            raise PipeInUseError(
                "外の AI の受け口を開けませんでした 同じ名前の受け口が先にあります"
                "（別の Sashimono Edit が受け付けているかもしれません）",
            ) from None
        except (OSError, ValueError) as exc:
            # 置き場が今のユーザーだけの物でない（PermissionError）もここ 作らずに訳を見せる
            raise PipeError(f"外の AI の受け口を開けませんでした: {exc}") from None

    def _accept(self, first: IpcListener) -> None:
        # 自分が持つ待ち受けは手元の変数で持つ 共有の _listening は開き直した後の新しい受け付けの
        # 物を指しうるので、終わりの片付けで触るのは自分の物だけにする
        # 繋ぐ途中で相手が消えたときの作り直しは Rust の側（次の 1 本を作ってから失敗した物を
        # 閉じる 名前のパイプが 1 本も無い時を作らない）
        listening = first
        try:
            while True:
                try:
                    connected = listening.accept(self._stop_event)
                except OSError as exc:
                    raise _fail("外の AI の接続を受けるの", exc) from None
                if connected is None:
                    return
                if self._stopped.is_set():
                    # 繋がった時には止めるよう頼まれていた 受けた接続は閉じる
                    connected.close()
                    return
                if not self._slots.acquire(blocking=False):
                    if not self._waiters.acquire(blocking=False):
                        # 待つ接続まで満ちた 断りも返さずに閉じる（相手は繋ぎ直す）
                        connected.close()
                        continue
                    # 席が空くのを少し待ち、空かなければ断る どちらも別のスレッドで行い、待つ間も
                    # 次の接続を塞がない
                    # 受けた時の世代と答え方を渡す 待つ間に切って入れ直しても、前の世代の問いは
                    # 動かさず、新しい答え方（新しいブリッジ）へも渡さない
                    self._spawn(
                        self._serve_when_free, connected, "sashimono-mcp-busy", self._waiters
                    )
                    continue
                self._spawn(self._serve, connected, "sashimono-mcp-client", self._slots)
        finally:
            self._release_listening(listening)

    def _after_check(self) -> None:
        """世代を照らした後、答え始める前 何もしない（試験が差し替えて、この間で止める）"""

    def _release_listening(self, listener: IpcListener) -> None:
        """自分の待ち受けを閉じる 共有の印が同じ物を指すときだけ印を外す"""
        with self._lock:
            if self._listening is listener:
                self._listening = None
        listener.close()

    def _spawn(
        self,
        target: Callable[[IpcConnection, int, Callable[[dict[str, Any]], dict[str, Any]]], None],
        connection: IpcConnection,
        name: str,
        seat: threading.BoundedSemaphore,
    ) -> bool:
        """接続を受け持つスレッドを立てる 立ててから一覧に載せる（立つ前の物を待たせない）

        立てられなければ、取った枠を返して接続を閉じる
        """
        thread = threading.Thread(
            target=target,
            args=(connection, self._generation, self._handle),
            name=name,
            daemon=True,
        )
        with self._lock:
            # 1 通目の期限は受けた時に決める 席の空きを待った後に決めると、繋いでから期限を
            # 過ぎて届いた問いでも動かすことになる
            self._deadlines[connection] = time.monotonic() + self._read_timeout
            try:
                thread.start()
            except RuntimeError:
                self._deadlines.pop(connection, None)
                seat.release()
                connection.close()
                return False
            self._clients.add(thread)
            # 終わった物はここで外す wait_clients を誰も呼ばない（アプリ）と、接続のたびに増える
            self._spawned = [item for item in self._spawned if item.is_alive()]
            self._spawned.append(thread)
        return True

    def _serve_when_free(
        self,
        connection: IpcConnection,
        generation: int,
        answer: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> None:
        got = self._slots.acquire(timeout=SLOT_WAIT)
        if got:
            self._waiters.release()
            # 席を取れた 答えを返す所（_serve）が席と接続の印を返す
            self._serve(connection, generation, answer)
            return
        try:
            self._refuse_busy(connection)
        finally:
            # 断り終えて閉じてから枠を返す 先に返すと、送らずに黙る相手で断りの接続が上限を
            # 越えて増える
            self._waiters.release()
            with self._lock:
                self._clients.discard(threading.current_thread())

    def _refuse_busy(self, connection: IpcConnection) -> None:
        """満員の断りを返す 中身は動かさないが、送り終えるまでは読む 読まずに閉じると、相手の
        送る所が切れて、断りの答えを受け取れない（アプリが居ないように見える）
        """
        try:
            with contextlib.suppress(PipeError):
                self._receive(connection)
            self._answer(
                connection,
                reply_error(
                    "busy", "Sashimono Edit が別の問いに答えています 少し待って呼び直してください"
                ),
            )
        except _StoppedError:
            pass
        finally:
            connection.close()

    def _serve(
        self,
        connection: IpcConnection,
        generation: int,
        answer_with: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> None:
        try:
            try:
                message = self._receive(connection)
            except _StoppedError:
                return
            except PipeError as exc:
                # 大きすぎる・壊れた 1 通は、中身を動かさずに訳を返す
                self._answer(connection, reply_error("invalid", str(exc)))
                return
            if self._stopped.is_set() or generation != self._generation:
                # 受けた後に切って入れ直した 前の世代の問いは動かさずに閉じる
                return
            # 照らした後に切って入れ直しても、答えるのは受けた時の答え方（answer_with） 試験が
            # この間で止めるための口
            self._after_check()
            try:
                answer, gone = self._answer_watching(connection, message, answer_with)
                if self._stopped.is_set() or generation != self._generation:
                    # 答えを作る間に止めた（設定を切った） 切った後に作品の中身を外へ出さない
                    return
            except _WatchSetupError as exc:
                # 切れたかを見張れない（合図を作れない・見張りが始まらない） 動かさずに訳を返す
                # 作りの誤りではない 答えを作る所が投げた物はここで受けず、下で答えてから記録へ回す
                self._answer(connection, reply_error("internal", str(exc)))
                return
            except Exception as exc:
                # 作りの誤り 答えを返してから投げ直す（記録の係が拾う） 返さないと、
                # 外の AI が答えの来ない問いで待ち続ける
                self._answer(
                    connection,
                    reply_error("internal", f"Sashimono Edit の中で失敗しました: {exc}"),
                )
                raise
            # 答えを作った後に相手が切れたか、アプリがこの接続を切った（外の AI の許しを取り消した
            # #561）なら、作った答えの代わりに断りを送る 確かめるのは書き込みを始める直前
            # （:meth:`_answer` の ``cut``）
            self._answer(connection, answer, cut=gone)
        finally:
            connection.close()
            self._slots.release()
            with self._lock:
                self._clients.discard(threading.current_thread())

    def _answer_watching(
        self,
        connection: IpcConnection,
        message: dict[str, Any],
        answer_with: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> tuple[dict[str, Any], threading.Event]:
        """``answer_with`` を呼ぶ 呼んでいる間、相手が切れたら :func:`connection_closed` の
        合図を立てる 答えと、その合図を返す（送る直前にもう 1 度見る）

        外の AI の編集（#560）は、本人が許可の窓に答えるまで待つ その間に外の AI が終わったり
        時間切れで諦めたりしたら、許可されても編集してはいけない（頼んだ相手はもう結果を
        受け取らず、知らない間に作品が変わる） 1 通を読んだ後の相手は答えを待つだけで何も
        送らないので、1 バイトの読みを出しておけば、相手が閉じたときにだけ終わる
        """
        gone = threading.Event()
        # 見張りに要る合図は、答えを作る前に全部そろえる 作れないまま答えると、相手が切れても
        # 合図が立たず、許した編集が相手の居ない所で動く（PR #566 の CodeRabbit の指摘）
        try:
            finished = _new_event()
            # 見張りが読みを出し終えた合図 Rust の側が読みを出した所で立てる（Python で立てると、
            # 立ててから読みを出すまでの間に切れた相手を、答えを作り始める前に拾えない
            # PR #637 の CodeRabbit）
            ready = _new_event()
        except OSError as exc:
            raise _WatchSetupError(str(_fail("切れたかを見張る合図を作るの", exc))) from None
        watcher = threading.Thread(
            target=self._watch,
            args=(connection, gone, finished, ready),
            name="sashimono-mcp-watch",
            daemon=True,
        )
        with self._lock:
            # 止めた後に来た 1 通は、見張りを待たずに切れたと見る（stop が立てる所と同じ錠の中）
            self._watched.add(gone)
            if self._stopped.is_set():
                gone.set()
        watcher.start()
        token = _CONNECTION.set(gone)
        try:
            # 見張りが読みを出し終えるのを待ってから答えを作る 待たずに作ると、送ってすぐ切った
            # 相手の切れを見張りが拾う前に、自動で承認の編集が動く（PR #566 の CodeRabbit の指摘）
            # 読みを出せずに終わった（すでに切れていた）なら、待ち終えた時には切れた合図も立っている
            try:
                started = ready.wait(WATCH_READY_TIMEOUT)
            except OSError:
                started = False
            if not started:
                raise _WatchSetupError("切れたかの見張りが始まらないので、頼みを動かしませんでした")
            if gone.is_set():
                # 見張りを始めた時にはもう切れていた・止めていた 答えを作らない 作ると、頼んだ
                # 相手の居ない所で承認済みの編集が動く（PR #637 の CodeRabbit） 返す物は
                # _answer が cut を見て同じ断りに替える
                return reply_error("closed", CUT_MESSAGE), gone
            return answer_with(message), gone
        finally:
            _CONNECTION.reset(token)
            finished.set()
            watcher.join()
            with self._lock:
                self._watched.discard(gone)

    def _watch(
        self,
        connection: IpcConnection,
        gone: threading.Event,
        finished: IpcEvent,
        ready: IpcEvent,
    ) -> None:
        """相手が閉じるか、受け口を止めたら ``gone`` を立てる ``finished`` が立ったらやめる

        ``ready`` は読みを OS に登録し終え、待たずに見て読めなかった所で Rust の側が立てる
        （Unix で見てから待ち始めるまでの間に切れた相手を見落とさない PR #637 の CodeRabbit）
        その場で読めた（相手がもう閉じていた・何かを送っていた）ときは ``gone`` を先に立ててから
        立てる 見張れなくなったとき（相手が決まりの外で何かを送った・待つのに失敗した）も
        ``gone`` を立てる 見張れないまま答えを作ると、相手が切れても気付けない
        """
        try:
            try:
                got = connection.read(1, None, [finished, self._stop_event], ready)
            except OSError:
                gone.set()
                return
            if got is None:
                if not finished.is_set():
                    # 受け口を止めた（設定を切った・アプリを閉じる） 答えはもう届けられない
                    gone.set()
                return
            # 読みが終わった 相手が閉じた（空）か、答えを待つ間に何かを送った（決まりの外）の
            # どちらも、この先は見張れないので切れたと見る 送ってきたときに見逃すと、見張りが
            # 終わったまま、後の切断に気付けない（PR #566 の CodeRabbit の指摘）
            gone.set()
        finally:
            # どの終わり方でも待つ側を放す（切れたと分かったときは gone を立てた後）
            ready.set()

    def _before_write(self, cut: threading.Event | None) -> None:
        """答えを符号化した後、書き込みを始める前 何もしない（試験がこの間で接続を切る）"""

    def _answer(
        self,
        connection: IpcConnection,
        answer: dict[str, Any],
        cut: threading.Event | None = None,
    ) -> None:
        """答えを送る ``cut`` が立っていたら、作った答えの代わりに断り（``closed``）を送る

        確かめは符号化を済ませた後、最初の書き込みの直前に置く 前に置くと、符号化している間に
        切った接続へ作品の中身を送る（PR #568 の CodeRabbit の指摘 2 回） 書き込みの途中で
        切ったら残りを書かずに閉じる 書き始めた分は戻せないので、残る窓は最初の書き込みを
        始めてから終わるまでの間だけ
        """
        try:
            self._send(connection, answer, cut)
            # 相手が読み終えて閉じるまで待つ 先にこちらを閉じると、まだ読まれていない答えが
            # 捨てられうる
            self._read(connection, 1, WRITE_TIMEOUT)
        except (PipeError, _StoppedError):
            pass

    def _send(
        self,
        connection: IpcConnection,
        answer: dict[str, Any],
        cut: threading.Event | None = None,
    ) -> None:
        try:
            data = _encode(answer, self._max_bytes)
        except PipeError as exc:
            data = _encode(reply_error("too_large", str(exc)), self._max_bytes)
        self._before_write(cut)
        if cut is not None and cut.is_set():
            data = _encode(reply_error("closed", CUT_MESSAGE), self._max_bytes)
            cut = None
        self._write_all(connection, data, cut)

    def _receive(self, connection: IpcConnection) -> dict[str, Any]:
        # 頭と中身で 1 つの期限 読むたびに上限を数え直すと、少しずつ送る相手に受け口を
        # いつまでも占められる
        with self._lock:
            deadline = self._deadlines.pop(connection, None)
        if deadline is None:
            deadline = time.monotonic() + self._read_timeout
        header = self._read_exactly(connection, _HEADER.size, deadline)
        (size,) = _HEADER.unpack(header)
        if size > self._max_bytes:
            raise PipeError(f"1 通が大きすぎます（{size} バイト 上限 {self._max_bytes} バイト）")
        return _decode(self._read_exactly(connection, size, deadline))

    def _read_exactly(self, connection: IpcConnection, size: int, deadline: float) -> bytes:
        chunks = bytearray()
        while len(chunks) < size:
            want = min(size - len(chunks), _READ_CHUNK)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise PipeError("相手が時間内に 1 通を送り終えませんでした")
            got = self._read(connection, want, remaining)
            if not got:
                raise PipeError("相手が 1 通の途中で切れました")
            if time.monotonic() > deadline:
                # 読めた後にも見る 最後のかけらが期限の後に届いた物を受けると、期限を過ぎても
                # 少しずつ送り終えた相手の問いを動かすことになる
                raise PipeError("相手が時間内に 1 通を送り終えませんでした")
            chunks += got
        return bytes(chunks)

    def _write_all(
        self, connection: IpcConnection, data: bytes, cut: threading.Event | None = None
    ) -> None:
        view = memoryview(data)
        while view:
            if cut is not None and cut.is_set():
                # 書いている途中で切った 残りを書かずに閉じる（相手は途中で切れた 1 通として断る）
                raise PipeError("答えを書いている途中で接続を切りました")
            sent = self._write(connection, bytes(view[:_WRITE_CHUNK]), WRITE_TIMEOUT)
            if sent == 0:
                raise PipeError("相手が答えを受け取りませんでした")
            view = view[sent:]

    def _read(self, connection: IpcConnection, size: int, timeout: float | None) -> bytes:
        """読みを 1 つ待つ 止める合図で :class:`_StoppedError`（試験が数える口）"""
        return _read_io(connection, size, timeout, [self._stop_event])

    def _write(self, connection: IpcConnection, data: bytes, timeout: float | None) -> int:
        """書き込みを 1 つ待つ 止める合図で :class:`_StoppedError`"""
        return _write_io(connection, data, timeout, [self._stop_event])


# --- ``--mcp`` の側 ---


def request(
    message: dict[str, Any],
    *,
    name: str | None = None,
    max_bytes: int = MAX_MESSAGE_BYTES,
    connect_timeout: float = CONNECT_TIMEOUT,
    same_user: Callable[[IpcConnection], bool] | None = None,
    cancel: Cancel | None = None,
) -> dict[str, Any]:
    """アプリへ 1 通送り、答えの 1 通を返す

    アプリが居なければ :class:`NotRunningError`、相手が別のユーザーなら
    :class:`OtherUserError` を投げる ``cancel`` が立ったら答えを待たずに接続を閉じ、
    :class:`CancelledError` を投げる（アプリは相手が切れたと見て、待っている窓を畳む #560）
    ``same_user`` は試験が別のユーザーの相手を真似るための口
    """
    if not supported():
        raise NotRunningError(UNSUPPORTED_MESSAGE)
    targets = [name] if name is not None else _targets()
    check = same_user if same_user is not None else server_is_same_user
    data = _encode(message, max_bytes)
    stop = cancel if cancel is not None else Cancel()
    if stop.is_set():
        raise CancelledError(CANCELLED_MESSAGE)
    connection = _open_first(targets, connect_timeout)
    try:
        if not check(connection):
            raise OtherUserError(OTHER_USER_MESSAGE)
        _client_write(connection, data, stop)
        (size,) = _HEADER.unpack(_client_read(connection, _HEADER.size, stop))
        if size > max_bytes:
            raise PipeError(f"アプリの答えが大きすぎます（{size} バイト 上限 {max_bytes} バイト）")
        return _decode(_client_read(connection, size, stop))
    finally:
        connection.close()


#: 答えを作った後にアプリが接続を切ったときに、作った答えの代わりに送る断り
CUT_MESSAGE = (
    "Sashimono Edit がこの接続を切りました（外の AI の許しを取り消したか、設定を切りました）"
    " 結果は返しません"
)

CANCELLED_MESSAGE = "外の AI が問いを取り消したので、答えを待たずに接続を閉じました"


class CancelledError(PipeError):
    """外の AI が問いを取り消した（``notifications/cancelled`` #560）"""


class Cancel:
    """1 回の問いを途中でやめる合図 ``--mcp`` の側が、外の AI の取り消しを受けて立てる

    答えを待つ読みを止めて接続を閉じる アプリはそれを相手が切れたと見て、許可の窓などを
    畳み、作品を変えずに終える 外の AI が諦めた後に本人が許して、知らない間に作品が
    変わらないように 待つのは通り道の合図（読み書きと一緒に待てる物）
    """

    def __init__(self) -> None:
        try:
            self._event: IpcEvent | None = _new_event() if supported() else None
        except OSError as exc:
            # 作れないまま待つと、取り消していないのに取り消しと見誤るか、取り消しても止まらない
            # 読み書きを始める前に訳を返す（PR #566 の CodeRabbit の指摘）
            raise _fail("取り消しの合図を作るの", exc) from None
        self._set = threading.Event()

    @property
    def events(self) -> list[IpcEvent]:
        """読み書きと一緒に待つ合図（この OS で通り道を使えなければ空）"""
        return [self._event] if self._event is not None else []

    def set(self) -> None:
        self._set.set()
        if self._event is not None:
            self._event.set()

    def is_set(self) -> bool:
        return self._set.is_set()


def _targets() -> list[str]:
    """既定で繋ぎに行く名前 アプリの置き場は環境で変わりうるので、選びうる物を順に試す

    Linux はアプリに ``XDG_RUNTIME_DIR`` があり、外の AI が起こした子に無いと、それぞれが別の
    置き場を選ぶ（PR #637 の CodeRabbit） どの名前も、繋ぐ時に置き場と相手の持ち主を確かめる
    試験は子の中でこれを差し替える
    """
    try:
        return ipc.endpoints()
    except OSError as exc:
        raise _fail("受け口の名前を決めるの", exc) from None


class _BusyError(PipeError):
    """受け口が満員のまま、繋ぐ上限の時間を過ぎた"""


def _open_first(targets: list[str], connect_timeout: float) -> IpcConnection:
    """名前を順に試し、最初に繋がった物を返す 置き場が別のユーザーの物だった名前と、満員の
    まま空かなかった名前は飛ばし、どれにも繋がらなかったときに訳を返す（満員の物があったなら
    それを、無ければ別のユーザーの物があったならそちらを言う）
    """
    busy: _BusyError | None = None
    refused: OtherUserError | None = None
    missing: NotRunningError | None = None
    for target in targets:
        try:
            return _open(target, connect_timeout)
        except _BusyError as exc:
            # 満員のまま空かない受け口 次の置き場にアプリが居るかもしれないので試し続ける
            # ここで止めると、/tmp に詰まった受け口があるだけで、systemd の置き場で受けている
            # アプリへ届かない（PR #637 の CodeRabbit）
            busy = busy or exc
        except OtherUserError as exc:
            refused = refused or exc
        except NotRunningError as exc:
            missing = missing or exc
    # 今のユーザーのアプリが居た（満員）なら、それを言うのが一番当たっている
    if busy is not None:
        raise busy
    if refused is not None:
        raise refused
    raise missing if missing is not None else NotRunningError(NOT_RUNNING_MESSAGE)


def _open(target: str, connect_timeout: float) -> IpcConnection:
    try:
        return ipc.connect(target, connect_timeout)
    except FileNotFoundError:
        raise NotRunningError(NOT_RUNNING_MESSAGE) from None
    except PermissionError:
        # 権限で断られた・置き場が今のユーザーの物ではない 受け口は今のユーザーの物ではない
        raise OtherUserError(OTHER_USER_MESSAGE) from None
    except TimeoutError:
        raise _BusyError(
            "Sashimono Edit が別の問いに答えています 少し待って呼び直してください"
        ) from None
    except (OSError, ValueError) as exc:
        raise _fail("アプリの受け口を開くの", exc) from None


def _raise_if_cancelled(stop: Cancel) -> None:
    if stop.is_set():
        raise CancelledError(CANCELLED_MESSAGE)


#: 答える前にアプリが閉じたときの断り
_CLOSED_EARLY = "Sashimono Edit が答える前に接続を閉じました " + NOT_RUNNING_MESSAGE


def _client_write(connection: IpcConnection, data: bytes, stop: Cancel | None = None) -> None:
    """``--mcp`` の側の書き込み 取り消されたら :class:`CancelledError`"""
    stop = stop if stop is not None else Cancel()
    view = memoryview(data)
    while view:
        # 読み書きを始める前と、結果を使う前に取り消しを見る 通り道は読み書きが出来るときに
        # 合図より先にそれを返すので、取り消した後の問いをアプリへ送ったり、取り消した後に
        # 届いた答えを使ったりしうる（PR #637 の CodeRabbit）
        _raise_if_cancelled(stop)
        try:
            sent = _write_io(connection, bytes(view[:_WRITE_CHUNK]), None, stop.events)
        except _StoppedError:
            raise CancelledError(CANCELLED_MESSAGE) from None
        _raise_if_cancelled(stop)
        if sent == 0:
            # 答える前にアプリが閉じた（設定を切った・終了した）
            raise NotRunningError(_CLOSED_EARLY)
        view = view[sent:]


def _client_read(connection: IpcConnection, size: int, stop: Cancel | None = None) -> bytes:
    """``--mcp`` の側の読み 取り消されたら :class:`CancelledError`"""
    stop = stop if stop is not None else Cancel()
    chunks = bytearray()
    while len(chunks) < size:
        _raise_if_cancelled(stop)
        try:
            got = _read_io(connection, min(size - len(chunks), _READ_CHUNK), None, stop.events)
        except _StoppedError:
            raise CancelledError(CANCELLED_MESSAGE) from None
        _raise_if_cancelled(stop)
        if not got:
            raise NotRunningError(_CLOSED_EARLY)
        chunks += got
    return bytes(chunks)
