"""標準入出力で話す MCP のサーバ（JSON-RPC 2.0 1 行 1 通）

受けるのは ``initialize``・``notifications/initialized``・``ping``・``tools/list``・
``tools/call`` だけ 道具の中身は :class:`Backend` が持つ（``--mcp`` ではアプリへの中継
:mod:`sashimono.external.relay`）

``claude_agent_sdk`` にも ``mcp`` の包みにも頼らず、標準の部品だけで書く どちらも配る zip に
入っておらず、AI 連携を入れていない人の exe でも外の AI から繋げるようにするため
受ける形は MCP の仕様（2025-11-25 まで）の、道具だけを持つサーバの分

- 1 行は :data:`~sashimono.external.limits.MAX_MESSAGE_BYTES` まで 超えた行は読み捨てて
  断る（行の終わりまでは読む 途中で止めると、残りを次の 1 通として読む）
- 道具の呼び出しは別のスレッドで答える 送る前の確かめを待つ道具があっても、``ping`` と
  ほかの道具の答えは返る 答えを書くのは 1 つずつ（行が混ざらないように）
"""

from __future__ import annotations

import json
import sys
import threading
import traceback
from collections.abc import Callable
from dataclasses import dataclass
from typing import IO, Any, Protocol

from sashimono.external.limits import MAX_MESSAGE_BYTES

__all__ = [
    "CLIENT_FIELD_LIMIT",
    "INTERNAL_ERROR",
    "INVALID_PARAMS",
    "INVALID_REQUEST",
    "METHOD_NOT_FOUND",
    "PARSE_ERROR",
    "PROTOCOL_VERSIONS",
    "SERVER_BUSY",
    "UNAVAILABLE",
    "Backend",
    "BackendError",
    "McpServer",
]

#: 受ける版 新しい順 頼まれた版を持っていればそれで答え、無ければ一番新しい版で答える
#: （仕様の版の取り決め 相手が受けなければ相手が切る）
#: 2025-03-26 は束ねた要求（バッチ）を受けることを求めるが、ここは束を断るので出さない
#: 頼まれたら一番新しい版で答える 束の無い版だけを出す
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2024-11-05")

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
#: アプリへ届かない（起動していない・設定が切・別のユーザー） JSON-RPC のサーバの誤りの帯
UNAVAILABLE = -32002
#: 答えを作っている道具の呼び出しが上限に達した 少し待てば受けられる
SERVER_BUSY = -32000

#: 同時に答えを作る道具の呼び出しの数 送る前の確かめを待つ物があっても、ほかが止まらない
#: ように並べるが、上限を置かないと、答えの来ない呼び出しの引数を持ったまま積み上がる
#: 1 つの子が出すのはこれと開けたままの 1 本（``attach`` #561）で、アプリの受け口が同時に受ける数
#: （``pipe.MAX_CLIENTS`` の 16）に収まる
MAX_PENDING = 8
#: 初期化でアプリに繋がるかを確かめる上限（秒） アプリの hello は画面のスレッドを通らずに
#: すぐ答えるので、これを越えるのはアプリが固まったとき 待ち続けると標準入力の終わりも読めない
HELLO_TIMEOUT = 10.0
#: 相手が標準入力を閉じた後、答えを作っている呼び出しを待つ上限（秒） アプリが答えないまま
#: でも子を終わらせる 待つのは並べて送った呼び出しの答えを書き終えるため
EOF_GRACE = 30.0


class BackendError(Exception):
    """道具の持ち主が答えられない JSON-RPC の誤りとして返す"""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class Backend(Protocol):
    """道具の持ち主 答えられないときは :class:`BackendError` を投げる"""

    def hello(self, client: dict[str, str]) -> None:
        """繋がるかを確かめる ``initialize`` で呼ぶ

        ``client`` は相手の名乗り（``clientInfo`` の ``name`` と ``version`` 無ければ空）
        外の AI の編集（#560）を、どの接続から来たかが分かる形で窓と履歴に出すのに使う
        """

    def list_tools(self) -> list[dict[str, Any]]:
        """MCP の ``tools`` の並び（``name``・``description``・``inputSchema``）"""
        ...

    def call_tool(
        self, name: str, arguments: object, *, call_id: str | int | None = None
    ) -> dict[str, Any]:
        """MCP の道具の結果（``content`` と ``isError``） ``call_id`` は :meth:`cancel` で使う"""
        ...

    def cancel(self, call_id: str | int) -> None:
        """``call_id`` の呼び出しをやめる（外の AI の ``notifications/cancelled`` #560）

        答えを待たずに終え、持ち主の側で待っている物（許可の窓など）を畳ませる 外の AI が
        諦めた後に本人が許して、知らない間に作品が変わらないように
        """


@dataclass(frozen=True, slots=True)
class _Info:
    name: str
    version: str
    instructions: str


class McpServer:
    """1 本の標準入出力で 1 つの相手と話す"""

    def __init__(
        self,
        backend: Backend,
        *,
        name: str,
        version: str,
        instructions: str = "",
        max_bytes: int = MAX_MESSAGE_BYTES,
    ) -> None:
        self._backend = backend
        self._info = _Info(name, version, instructions)
        self._max_bytes = max_bytes
        self._write_lock = threading.Lock()
        self._writer: IO[bytes] | None = None
        #: 答えている途中の道具の呼び出しと、外の AI が取り消した物 錠で並べる
        #: 取り消した物の答えは書かない（仕様は取り消した要求に答えないよう求める）
        self._calls_lock = threading.Lock()
        self._running: set[str | int] = set()
        self._cancelled: set[str | int] = set()
        #: 初期化で繋がらなかった 答えを返したら終わる
        self._closing = False
        self._slots = threading.BoundedSemaphore(MAX_PENDING)
        #: 答えを作っている呼び出しの数 読み終えた後に待つ
        self._active = 0
        self._idle = threading.Condition()

    def serve(self, reader: IO[bytes], writer: IO[bytes]) -> int:
        """読み終えるまで答える 終わりの番号を返す（初期化でアプリへ届かなければ 1）

        呼び出しの答えは子のスレッドが作る スレッドは裏の物（daemon）にしてあり、相手が
        標準入力を閉じたら :data:`EOF_GRACE` だけ待って戻る アプリが答えないままでも、子の
        プロセスは終われる
        """
        self._writer = writer
        while not self._closing:
            line = self._read_line(reader)
            if line is None:
                break
            if not line.strip():
                continue
            self._dispatch(line, self._submit)
        # 標準入力の終わりでは取り消さない 要求を流し込んで閉じる使い方（試験・手で流す）では、
        # 答えを待つ途中で入力が終わる 待ち切れずに戻れば子は終わり、パイプが閉じるので、
        # アプリはそれを相手が切れたと見て窓を畳む（#560）
        with self._idle:
            self._idle.wait_for(lambda: self._active == 0, EOF_GRACE)
        return 1 if self._closing else 0

    def _cancel(self, call_id: object) -> None:
        if not isinstance(call_id, (str, int)) or isinstance(call_id, bool):
            return
        with self._calls_lock:
            if call_id not in self._running:
                # 答え終えた物か、知らない id 知らせは答えと行き違うことがある（仕様）
                return
            if call_id in self._cancelled:
                # 同じ id の取り消しは 1 度だけ渡す 繰り返し渡すと、持ち主が呼び出しの前に届いた
                # 取り消しを覚えておく列から、別の id の取り消しを押し出す（PR #566 の CodeRabbit）
                return
            self._cancelled.add(call_id)
        self._backend.cancel(call_id)

    def _submit(self, request_id: str | int, work: Callable[[], dict[str, Any]]) -> None:
        if not self._slots.acquire(blocking=False):
            # 受けなかった呼び出しは走っている物に数えない 数えたままだと、同じ id の取り消しを
            # 答えの来ない物として持ち続ける
            with self._calls_lock:
                self._running.discard(request_id)
            self._error(
                request_id,
                SERVER_BUSY,
                f"答えを作っている呼び出しが {MAX_PENDING} 件あります"
                " 答えが返ってから呼び直してください",
            )
            return
        with self._idle:
            self._active += 1
        threading.Thread(
            target=self._run, args=(request_id, work), name="sashimono-mcp-call", daemon=True
        ).start()

    def _run(self, request_id: str | int, work: Callable[[], dict[str, Any]]) -> None:
        try:
            self._guard(request_id, work)
        finally:
            self._slots.release()
            with self._idle:
                self._active -= 1
                self._idle.notify_all()

    def _read_line(self, reader: IO[bytes]) -> bytes | None:
        """1 行を読む 上限を越えた行は行の終わりまで読み捨て、断りを返して次へ進む"""
        while True:
            line = reader.readline(self._max_bytes + 1)
            if not line:
                return None
            # 改行で終わる行は上限 + 1 バイトに収まった物 改行の無い短い行はファイルの終わり
            if line.endswith(b"\n") or len(line) <= self._max_bytes:
                return line
            # 上限を越えた 残りを捨てる 捨てずに次を読むと、途中から読んだ JSON を断り続ける
            while not line.endswith(b"\n"):
                line = reader.readline(1024 * 1024)
                if not line:
                    break
            self._error(
                None,
                INVALID_REQUEST,
                f"1 通が大きすぎます（上限 {self._max_bytes} バイト） 読まずに断りました",
            )

    def _dispatch(self, line: bytes, submit: Callable[..., Any]) -> None:
        # Windows の道具（PowerShell など）は流し込む頭に UTF-8 の BOM を付ける 付いたまま読むと
        # 最初の initialize が読めず、繋がらない
        line = line.removeprefix(b"\xef\xbb\xbf")
        try:
            message = json.loads(line.decode("utf-8"), parse_constant=_refuse_constant)
        except (UnicodeDecodeError, ValueError, RecursionError) as exc:
            self._error(None, PARSE_ERROR, f"JSON として読めません: {exc}")
            return
        if isinstance(message, list):
            # 束ねた要求は 2025-06-18 で仕様から外れた 受けると版によって答え方が変わる
            self._error(None, INVALID_REQUEST, "束ねた要求は受けません 1 通ずつ送ってください")
            return
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            self._error(_id_of(message), INVALID_REQUEST, "JSON-RPC 2.0 の要求ではありません")
            return
        method = message.get("method")
        if "method" not in message and ("result" in message or "error" in message):
            # こちらが出していない問いへの答え 何も返さない 返すと相手が知らない id の答えとして断る
            return
        if "id" not in message:
            if isinstance(method, str):
                # 知らせ（initialized・cancelled など） 答えは返さない 取り消し（#560）だけは
                # その呼び出しを止める
                if method == "notifications/cancelled":
                    params = message.get("params")
                    if isinstance(params, dict):
                        self._cancel(params.get("requestId"))
                return
            # method の無い・文字でない物は知らせではなく壊れた要求（JSON-RPC の決まり）
            self._error(None, INVALID_REQUEST, "method がありません")
            return
        request_id = message["id"]
        if not isinstance(request_id, (str, int)) or isinstance(request_id, bool):
            self._error(None, INVALID_REQUEST, "id は文字か整数で送ってください")
            return
        params = message.get("params", {})
        if not isinstance(method, str):
            self._error(request_id, INVALID_REQUEST, "method がありません")
            return
        if params is not None and not isinstance(params, dict):
            self._error(request_id, INVALID_PARAMS, "params は object で送ってください")
            return
        params = params or {}
        if method == "initialize":
            self._initialize(request_id, params)
        elif method == "ping":
            self._result(request_id, {})
        elif method == "tools/list":
            submit(request_id, self._list_tools)
        elif method == "tools/call":
            # 走っている印は読む所で付ける 並べて答えるスレッドが始まる前に取り消しが届いても
            # 拾えるように
            with self._calls_lock:
                self._running.add(request_id)
            submit(request_id, lambda: self._call_tool(request_id, params))
        else:
            self._error(request_id, METHOD_NOT_FOUND, f"知らない method です: {method}")

    def _initialize(self, request_id: str | int, params: dict[str, Any]) -> None:
        try:
            self._hello(_client_info(params.get("clientInfo")))
        except BackendError as exc:
            # 仕様どおり、繋げないことを返して終わる 繋がったふりをすると、道具の一覧が
            # 空のまま会話が進み、AI がアプリの在りかを探し回る
            self._error(request_id, exc.code, exc.message)
            self._closing = True
            return
        asked = params.get("protocolVersion")
        version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
        result: dict[str, Any] = {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": self._info.name, "version": self._info.version},
        }
        if self._info.instructions:
            result["instructions"] = self._info.instructions
        self._result(request_id, result)

    def _hello(self, client: dict[str, str]) -> None:
        """アプリへ繋がるかを、上限を決めて確かめる 確かめは裏のスレッドで行う"""
        box: dict[str, BaseException | None] = {}

        def run() -> None:
            try:
                self._backend.hello(client)
                box["error"] = None
            except BaseException as exc:  # 投げた物はこのスレッドへ渡し直す
                box["error"] = exc

        thread = threading.Thread(target=run, name="sashimono-mcp-hello", daemon=True)
        thread.start()
        thread.join(HELLO_TIMEOUT)
        if "error" not in box:
            raise BackendError(
                UNAVAILABLE,
                "Sashimono Edit が答えません（固まっているかもしれません）"
                " 様子を見て繋ぎ直してください",
            )
        error = box["error"]
        if error is not None:
            raise error

    def _list_tools(self) -> dict[str, Any]:
        return {"tools": self._backend.list_tools()}

    def _call_tool(self, request_id: str | int, params: dict[str, Any]) -> dict[str, Any]:
        name = params.get("name")
        if not isinstance(name, str):
            raise BackendError(INVALID_PARAMS, "tools/call には道具の name を文字で送ってください")
        arguments = params.get("arguments", {})
        return self._backend.call_tool(
            name, {} if arguments is None else arguments, call_id=request_id
        )

    def _guard(self, request_id: str | int, work: Callable[[], dict[str, Any]]) -> None:
        try:
            result = work()
        except BackendError as exc:
            if not self._finish(request_id):
                self._error(request_id, exc.code, exc.message)
            return
        except Exception as exc:
            # 作りの誤り 答えを返さないと、相手は答えの来ない問いで待ち続ける 並べて答える
            # スレッドで投げ直しても誰も拾わないので、跡は標準エラーへ書く（外の AI の記録に残る）
            if not self._finish(request_id):
                self._error(request_id, INTERNAL_ERROR, f"Sashimono Edit の中で失敗しました: {exc}")
            traceback.print_exc(file=sys.stderr)
            return
        if not self._finish(request_id):
            self._result(request_id, result)

    def _finish(self, request_id: str | int) -> bool:
        """答え終えた印を付ける 取り消されていた（答えを書かない）なら真"""
        with self._calls_lock:
            self._running.discard(request_id)
            if request_id in self._cancelled:
                self._cancelled.discard(request_id)
                return True
        return False

    def _result(self, request_id: str | int, result: dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "id": request_id, "result": result})

    def _error(self, request_id: object, code: int, message: str) -> None:
        self._write(
            {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
        )

    def _write(self, message: dict[str, Any]) -> None:
        writer = self._writer
        if writer is None:
            return
        # 1 行 1 通なので、文の中の改行は JSON の \n にする（ensure_ascii を切っても変わらない）
        # 単独のサロゲート（JSON の \udcff で届いた id や、効果の値の読めないバイト）は UTF-8 に
        # できない その時だけ全部を \uXXXX で書く 投げると答えが返らず会話が止まる
        try:
            data = json.dumps(message, ensure_ascii=False).encode("utf-8") + b"\n"
        except UnicodeEncodeError:
            data = json.dumps(message).encode("ascii") + b"\n"
        with self._write_lock:
            try:
                writer.write(data)
                writer.flush()
            except (OSError, ValueError):
                # 相手が閉じた後（猶予を過ぎて serve が戻った後）に答えが出来上がった 書く先は
                # もう無い 投げると、裏のスレッドの失敗として終わり際に記録が残るだけになる
                pass


def _refuse_constant(name: str) -> object:
    """JSON に無い数（NaN・Infinity）を読まない Python の既定は読んでしまい、壊れた要求が通る"""
    raise ValueError(f"JSON に無い数です: {name}")


#: 名乗りの 1 つの欄の上限（文字） 名乗りは窓と履歴の名前に出すだけなので、長い物は切る
CLIENT_FIELD_LIMIT = 64


def _client_info(value: object) -> dict[str, str]:
    """相手の名乗りから、文字の ``name`` と ``version`` だけを取り出す 無い欄は空

    中身を信じてよいわけではない（相手が好きに書ける） 見せる所で「外の AI」と必ず添える
    """
    found: dict[str, str] = {}
    if not isinstance(value, dict):
        return {"name": "", "version": ""}
    for key in ("name", "version"):
        field = value.get(key)
        found[key] = field[:CLIENT_FIELD_LIMIT] if isinstance(field, str) else ""
    return found


def _id_of(message: object) -> object:
    """壊れた要求の id 読めれば同じ id で断る"""
    if isinstance(message, dict):
        value = message.get("id")
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            return value
    return None
