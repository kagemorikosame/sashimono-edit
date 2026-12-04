"""HTTP の API の受け口（#507 FastAPI）

ここが受け持つのは契約の 1 と 5（要求を名前と引数に直す・:class:`Reply` を状態の番号へ直す）と、
受け口の守りだけ 編集の処理・承認・取り消しは書かない（:mod:`sashimono.http_api.service` から
ブリッジへ渡す）

守り（どれも要求ごとに見る 1 つ目で外れたら中身を読まずに断る）

1. 相手が 127.0.0.1 か（受け口も 127.0.0.1 だけで開く 二重にしておく）
2. ``Host`` が ``127.0.0.1:<ポート>`` か ``localhost:<ポート>`` か よその名前を自分へ向ける
   手口（DNS の付け替え）で、ブラウザに外のページから呼ばせないため
3. ``Origin`` と ``Sec-Fetch-Site`` が無いか（自分の PC 以外の画面が出した印） ブラウザの
   ページからの呼び出しは、合言葉を盗めなくても投げること自体を断る
4. 合言葉を知っているか 同じ PC の別のユーザーやプログラムが勝手に作品を読まないように
   示し方は 2 つ 比べるのは時間の揃う比べ方（:func:`hmac.compare_digest`）
   - 署名（:mod:`sashimono.http_api.signing` SDK はこちら） 受け口が出した使い捨ての乱数と
     要求の中身を合言葉で HMAC した値を送る 合言葉は線に乗らない 乱数を出す道（``/v1/nonce``）
     だけは合言葉を求めない（1〜3 は通す）
   - ``Authorization: Bearer <合言葉>``（手で打つ道具のため） アプリが閉じている間に同じポートを
     別のプログラムが取っていると、そのプログラムに合言葉が渡る（手順書に書いた）

仕様書（OpenAPI 3.1）は FastAPI が作る物を正にする 操作の引数は契約の JSON Schema
（:attr:`~sashimono.ai.contract.OperationSpec.input_schema`）をそのまま本文の仕様に入れる
pydantic の型に書き直すと、AI の道具と HTTP の引数が食い違う
"""

from __future__ import annotations

import copy
import hmac
import json
import re
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any, Literal
from urllib.parse import unquote

import anyio
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import Response
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from sashimono import __version__
from sashimono.ai.contract import OperationSpec, Reply, Status
from sashimono.ai.remote import APP_NAME, Caller
from sashimono.core.io.serialize import json_text
from sashimono.http_api.service import (
    API_VERSION,
    ApiService,
    Busy,
    Job,
    caller_for,
    error_body,
    result_body,
)
from sashimono.http_api.signing import (
    NONCE_HEADER,
    RESPONSE_SIGNATURE_HEADER,
    SIGNATURE_HEADER,
    NonceBook,
    nonce_proof,
    response_signature,
    signature,
)

__all__ = [
    "ALLOWED_CLIENTS",
    "BODY_SECONDS",
    "CLIENT_HEADER",
    "HTTP_DESCRIPTION_CHANGES",
    "MAX_BODY_BYTES",
    "NONCE_PATH",
    "TIMEOUT_GRACE_SECONDS",
    "create_app",
    "openapi_document",
    "openapi_text",
]

#: 受ける相手 受け口は 127.0.0.1 だけで開く ``::1`` は開いていないので通さない
ALLOWED_CLIENTS = frozenset({"127.0.0.1"})
#: 呼んだプログラムの名乗りを書く見出し 許可の窓と取り消しの名前に「外の AI HTTP 名乗り」と出る
CLIENT_HEADER = "x-sashimono-client"
#: その場で待つ呼び出しの、待つ長さ（設定「外の AI の頼みを待つ長さ」）に足す余り（秒）
#: ブリッジは待つ長さで必ず断るので、ここで切るのは UI スレッドが詰まったときだけ
#: 余りが無いと、ブリッジの断りの文（何を待っていたか）が届く前に時間切れの文で上書きする
TIMEOUT_GRACE_SECONDS = 15.0
#: 1 回の要求の本文の上限 操作の引数は名前と数と短い文が主で、名前付きパイプの 1 通の上限
#: （絵の結果を見込んだ 27 MB）は要らない 大きいと、受けている間に記憶を多く持たされる
MAX_BODY_BYTES = 4 * 1024 * 1024
#: 本文を読み終えるまでの締め切り（秒） 本文を少しずつ送って止めた相手に、受け口の作業の
#: 枠を持たせ続けないため
BODY_SECONDS = 30.0
#: 署名に使う乱数を出す道 合言葉を求めない（モジュールの説明の 4）
NONCE_PATH = "/v1/nonce"
#: 呼ぶ側の乱数の形 短すぎると前の証しを使い回され、長すぎると無駄に計算させられる
_CLIENT_NONCE = re.compile(r"[A-Za-z0-9_-]{16,128}")

ErrorStatus = Literal[
    "refused",
    "invalid",
    "unknown",
    "unauthorized",
    "forbidden",
    "not_found",
    "too_large",
    "unsupported_media_type",
    "busy",
    "timeout",
]


class ApiInfo(BaseModel):
    """受け口の名前と版 SDK は ``api_version`` の頭の数で、呼べる版かを決める"""

    app: str
    version: str
    api_version: str
    #: アプリの「外の AI の頼みを待つ長さ」（秒） 許可の窓に本人が答えるまで受け口が待つ長さ
    #: SDK はこれに余りを足して待つ 短く切ると、本人が答えている最中に切れて窓が畳まれる
    wait_seconds: float
    #: 受け口が待つ長さに足す余り（秒） 待つ長さを過ぎても答えが出ないとき、受け口はここまで待つ
    grace_seconds: float


class NonceBody(BaseModel):
    """署名に使う使い捨ての乱数 1 度使うか 60 秒経つと使えない

    ``proof`` は合言葉を知っている証し
    （呼ぶ側の乱数・この乱数・Host を合言葉で HMAC-SHA256 した 16 進）
    呼ぶ側は合ってから本文を送る
    """

    nonce: str
    proof: str


class OperationInfo(BaseModel):
    """呼べる操作 1 つ（契約の :class:`OperationSpec`）"""

    name: str
    description: str
    input_schema: dict[str, Any]
    safety: Literal["read_only", "undoable", "irreversible"]
    gate: Literal["none", "undoable", "ask_first", "every_time", "question"]
    asks_to_send: list[str]


class ImageBody(BaseModel):
    """絵を返す操作の結果 PNG を base64 で持つ"""

    mime_type: Literal["image/png"]
    data_base64: str
    caption: str


class OperationResult(BaseModel):
    """動いた結果 ``value`` の形は操作ごとに違う（契約は結果の型を持たない）"""

    status: Literal["ok"]
    value: Any = None
    image: ImageBody | None = None


class ErrorBody(BaseModel):
    """断ったときの本文 ``message`` は直し方を書いた文で、そのまま人に見せてよい"""

    status: ErrorStatus
    message: str


class JobRequest(BaseModel):
    """ジョブの頼み 引数の形は ``operation`` の ``input_schema`` に従う"""

    operation: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class JobBody(BaseModel):
    """ジョブの様子 ``running`` の間は ``result`` も ``error`` も空"""

    id: str
    operation: str
    state: Literal["running", "succeeded", "failed", "cancelled"]
    cancel_requested: bool
    result: OperationResult | None
    error: ErrorBody | None


class _Json(Response):
    """日本語を読めるまま返す 読めないバイトを持つ文字は ``\\uXXXX`` へ逃がす

    素の JSON の返し方（UTF-8 へ書く）は、効果の値の読めないバイトで落ちる
    """

    media_type = "application/json"

    def render(self, content: Any) -> bytes:
        return json_text(content, indent=None, default=str).encode("utf-8")


#: 契約の終わり方と状態の番号（docs/development.md の #503 の目安） 断りは 409（作品の様子と
#: 合わない・本人が許さなかった）、形の誤りは 422、知らない名前は 404
_STATUS_CODES = {
    Status.OK: 200,
    Status.REFUSED: 409,
    Status.INVALID: 422,
    Status.UNKNOWN: 404,
}

_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    401: {"model": ErrorBody, "description": "合言葉が無いか違う"},
    403: {"model": ErrorBody, "description": "127.0.0.1 以外・Host か Origin が違う"},
    413: {"model": ErrorBody, "description": "本文が大きすぎる"},
    408: {"model": ErrorBody, "description": "本文が締め切りまでに届き終わらない"},
    415: {"model": ErrorBody, "description": "本文が JSON でない"},
}


def _client_name(request: Request) -> str | None:
    """呼んだプログラムの名乗り 見出しは ASCII しか運べないので、URL の形で逃がした値を戻す

    SDK は名乗りを ``encodeURIComponent`` で送る 戻さないと、日本語の名乗りが %E3… のまま窓に出る
    """
    value = request.headers.get(CLIENT_HEADER)
    return unquote(value, errors="replace") if value else None


def _reply_response(reply: Reply) -> _Json:
    if reply.ok:
        return _Json(result_body(reply.value), status_code=200)
    return _Json(
        error_body(str(reply.status), reply.message), status_code=_STATUS_CODES[reply.status]
    )


def _error(code: int, status: str, message: str, **headers: str) -> _Json:
    return _Json(error_body(status, message), status_code=code, headers=headers or None)


class _Guard:
    """要求ごとの守り（モジュールの説明の 1〜4） 外れたら中身を読まずに断る

    署名の要求だけは、乱数を確かめて消してから本文を読み（本文のハッシュが署名に入る）、読んだ本文を
    そのまま中の受け口へ渡し直す
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        token: str,
        port: int,
        clients: Iterable[str],
        nonces: NonceBook,
    ) -> None:
        self._app = app
        self._token = token
        self._secret = token.encode("utf-8")
        self._hosts = frozenset({f"127.0.0.1:{port}".encode(), f"localhost:{port}".encode()})
        self._clients = frozenset(clients)
        self._nonces = nonces

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            # websocket は開いていない（uvicorn に ws="none"） 寿命の知らせはそのまま通す
            await self._app(scope, receive, send)
            return
        headers: dict[bytes, list[bytes]] = {}
        for key, value in scope.get("headers", ()):
            headers.setdefault(bytes(key).lower(), []).append(bytes(value))
        refusal = self._refusal(scope, headers)
        if refusal is None and NONCE_HEADER.encode() in headers:
            # 署名した要求の答えには、答えの署名も付ける（偽の受け口の答えを呼ぶ側に使わせない）
            nonce = headers[NONCE_HEADER.encode()][0].decode("ascii", errors="replace")
            send = self._signing_send(send, nonce)
            refusal, receive = await self._signed(scope, headers, receive)
        if refusal is not None:
            await refusal(scope, receive, send)
            return
        await self._app(scope, receive, send)

    def _refusal(self, scope: Scope, headers: dict[bytes, list[bytes]]) -> _Json | None:
        client = scope.get("client")
        if client is None or client[0] not in self._clients:
            return _error(403, "forbidden", "この PC の中（127.0.0.1）からだけ受け付けます")
        hosts = headers.get(b"host", [])
        if len(hosts) != 1 or hosts[0].lower() not in self._hosts:
            return _error(
                403,
                "forbidden",
                "Host が違います http://127.0.0.1:<ポート> か"
                " http://localhost:<ポート> で呼んでください",
            )
        if b"origin" in headers or headers.get(b"sec-fetch-site", [b"none"]) != [b"none"]:
            # ブラウザのページからの呼び出し 合言葉が無くても投げられる（送るだけなら CORS は
            # 止めない）ので、中身を読む前に断る
            return _error(403, "forbidden", "ブラウザのページからの呼び出しは受け付けません")
        if scope.get("path") == NONCE_PATH:
            # 署名に使う乱数を出す道 合言葉を求めると、署名の前に合言葉を渡すことになる
            return None
        if NONCE_HEADER.encode() in headers:
            # 署名は本文を読んでから確かめる（:meth:`_signed`）
            return None
        given = headers.get(b"authorization", [])
        scheme, _, secret = given[0].partition(b" ") if len(given) == 1 else (b"", b"", b"")
        if scheme.lower() != b"bearer" or not hmac.compare_digest(secret.strip(), self._secret):
            return _unauthorized()
        return None

    async def _signed(
        self, scope: Scope, headers: dict[bytes, list[bytes]], receive: Receive
    ) -> tuple[_Json | None, Receive]:
        """署名を確かめる 合えば、読んだ本文を渡し直す口を返す"""
        nonces = headers.get(NONCE_HEADER.encode(), [])
        signatures = headers.get(SIGNATURE_HEADER.encode(), [])
        if len(nonces) != 1 or len(signatures) != 1:
            return _unauthorized(), receive
        nonce = nonces[0].decode("ascii", errors="replace")
        # 乱数は本文を読む前に消す 読む前に断る相手にも、同じ乱数をもう 1 度使わせない
        if not self._nonces.consume(nonce):
            return _error(
                401,
                "unauthorized",
                "署名の乱数が古いか、もう使われています /v1/nonce で取り直してください",
            ), receive
        body = bytearray()
        too_large = f"本文が大きすぎます（上限 {MAX_BODY_BYTES} バイト）"
        with anyio.move_on_after(BODY_SECONDS) as reading:
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return _error(400, "invalid", "本文の途中で切れました"), receive
                body += message.get("body", b"")
                if len(body) > MAX_BODY_BYTES:
                    return _error(413, "too_large", too_large), receive
                if not message.get("more_body", False):
                    break
        if reading.cancelled_caught:
            return _error(
                408, "timeout", f"本文が {BODY_SECONDS:g} 秒で届き終わりませんでした"
            ), receive
        target = bytes(scope.get("raw_path") or scope["path"].encode("utf-8")).decode("latin-1")
        query = bytes(scope.get("query_string", b"")).decode("latin-1")
        if query:
            target += "?" + query
        # 繋ぐ先は受けた Host（:meth:`_refusal` が自分のポートと照らして通した物）
        host = headers[b"host"][0].decode("latin-1")
        expected = signature(self._token, nonce, scope["method"], host, target, bytes(body))
        # バイトのまま比べる 文字に直すと、ASCII でない値（読めない文字に置き換わる）で
        # compare_digest が型の誤りを投げ、断り（401）ではなく素の 500 になる
        given = signatures[0].strip().lower()
        if not hmac.compare_digest(given, expected.encode("ascii")):
            return _unauthorized(), receive
        replayed = False

        async def replay() -> Message:
            nonlocal replayed
            if not replayed:
                replayed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}
            return await receive()

        return None, replay

    def _signing_send(self, send: Send, nonce: str) -> Send:
        """答えを溜め、本文が揃ったら答えの署名の見出しを足して送る 答えは小さいので溜めてよい"""
        start: Message | None = None
        chunks: list[bytes] = []

        async def signed(message: Message) -> None:
            nonlocal start
            if message["type"] == "http.response.start":
                start = message
                return
            if message["type"] != "http.response.body" or start is None:
                await send(message)
                return
            chunks.append(bytes(message.get("body", b"")))
            if message.get("more_body", False):
                return
            body = b"".join(chunks)
            value = response_signature(self._token, nonce, int(start["status"]), body)
            headers = [
                *start.get("headers", ()),
                (RESPONSE_SIGNATURE_HEADER.encode(), value.encode()),
            ]
            await send({**start, "headers": headers})
            await send({"type": "http.response.body", "body": body, "more_body": False})

        return signed


def _unauthorized() -> _Json:
    return _error(
        401,
        "unauthorized",
        "合言葉を確かめられません 設定画面の「HTTP の API」の合言葉で署名するか"
        "（TypeScript の SDK が行う）、Authorization: Bearer <合言葉> で送ってください",
        **{"WWW-Authenticate": "Bearer"},
    )


async def _read_json(request: Request) -> object | _Json:
    """本文を JSON として読む 大きすぎる・遅すぎる・JSON でない物は読む途中で断る

    上限（:data:`MAX_BODY_BYTES`）が無いと、外のプログラムが送り続けるだけで記憶を使い切る
    締め切り（:data:`BODY_SECONDS`）が無いと、少しずつ送って止めた相手が作業の枠を持ち続ける
    """
    too_large = f"本文が大きすぎます（上限 {MAX_BODY_BYTES} バイト）"
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return _error(413, "too_large", too_large)
    body = bytearray()
    with anyio.move_on_after(BODY_SECONDS) as reading:
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY_BYTES:
                return _error(413, "too_large", too_large)
    if reading.cancelled_caught:
        return _error(408, "timeout", f"本文が {BODY_SECONDS:g} 秒で届き終わりませんでした")
    if not body:
        # 引数の無い操作は空の本文でも呼べるようにする（{} を書かせない）
        return {}
    kind = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if kind != "application/json":
        # 本文の種類を見る ブラウザのフォームが送れる種類（form や text/plain）を JSON として
        # 読まないため（Origin の守りの二重目）
        return _error(415, "unsupported_media_type", "本文は application/json で送ってください")
    try:
        parsed: object = json.loads(body.decode("utf-8"))
    except ValueError as exc:
        # 読めないバイト（UnicodeDecodeError）・JSON の誤り（JSONDecodeError）に加えて、桁の多すぎる
        # 整数（Python の整数へ直す桁の上限）もここへ来る どれも ValueError の仲間 捕まえないと
        # 素の 500 になり、呼ぶ側は直し方が分からない
        return _error(422, "invalid", f"本文を JSON として読めません: {exc}")
    except RecursionError:
        # 入れ子の深い配列（[[[[…）は読む所が再帰の上限で落ちる 素の 500 にせず、形の誤りとして返す
        return _error(422, "invalid", "本文の入れ子が深すぎます")
    return parsed


async def _wait_reply(
    request: Request, caller: Caller, work: Callable[[], Reply], limit: float
) -> Reply | None:
    """``work`` を受け口のスレッドの外で動かし、答えを待つ 時間切れなら ``None``

    待つ間に相手が切れたら、切れた合図を立てる ブリッジは合図を見た所から先
    （許可の窓・動かす直前）で、作品を変えずに断る（答えは届かないが、切った後に許した
    編集が入らないように）
    ただし、切れた知らせを受け口が処理する前に画面のスレッドが編集を始めていたら、その編集は残る
    （相手はいつでも切れるので無くせない） そのときも 1 つの段に出し所の名前で積まれ、
    取り消し 1 回で戻る
    時間切れのときも合図を立てる 立てないと、断ったと返した後に UI スレッドで編集が動く
    """
    answer: list[Reply] = []

    async def run(group: anyio.abc.TaskGroup) -> None:
        answer.append(await anyio.to_thread.run_sync(work, abandon_on_cancel=True))
        group.cancel_scope.cancel()

    async def watch() -> None:
        # 切れた知らせ（http.disconnect）を待ち受け、届いたその場で合図を立てる 間を置いて
        # 調べると、切れてから次に調べるまでの間に UI スレッドが編集を始めうる
        # 本文は読み終えているので、ここで受けるのは切れた知らせだけ
        while True:
            message = await request.receive()
            if message.get("type") == "http.disconnect":
                caller.gone.set()
                return

    with anyio.move_on_after(limit):
        async with anyio.create_task_group() as group:
            group.start_soon(run, group)
            group.start_soon(watch)
    if not answer:
        caller.gone.set()
        return None
    return answer[0]


def _operation_route(
    service: ApiService, wait_seconds: Callable[[], float], name: str
) -> Callable[[Request], Awaitable[Response]]:
    async def endpoint(request: Request) -> Response:
        arguments = await _read_json(request)
        if isinstance(arguments, Response):
            return arguments
        caller = caller_for(_client_name(request), started=time.monotonic())
        limit = wait_seconds() + TIMEOUT_GRACE_SECONDS
        reply = await _wait_reply(
            request, caller, lambda: service.call(name, arguments, caller), limit
        )
        if reply is None:
            return _error(
                504,
                "timeout",
                f"{round(limit)} 秒待っても答えが出ませんでした すでに操作を始めていた場合は"
                "作品が変わることがあります 作品を読み直してから頼み直してください",
            )
        return _reply_response(reply)

    endpoint.__name__ = f"call_{name}"
    return endpoint


def _job_response(job: Job, status_code: int = 200) -> _Json:
    return _Json(job.as_json(), status_code=status_code)


def create_app(
    service: ApiService,
    *,
    token: str,
    port: int,
    wait_seconds: Callable[[], float],
    clients: Iterable[str] = ALLOWED_CLIENTS,
) -> FastAPI:
    """受け口を作る ``port`` は開いたポート（Host を確かめるのに使う）"""
    if not token:
        # 空の合言葉で開くと、誰でも呼べる受け口になる 設定画面は必ず作るので、ここへは来ない
        raise ValueError("合言葉が空です")
    #: 署名に使う乱数（:mod:`sashimono.http_api.signing`） 受け口ごとに持つ
    #: 開き直すと前の乱数は使えない
    nonces = NonceBook()
    app = FastAPI(
        title=f"{APP_NAME} HTTP API",
        version=API_VERSION,
        description=(
            "同じ PC の中のプログラムから、起動中の Sashimono Edit の作品を読み、"
            "取り消せる編集を行う 編集は本人がアプリの画面で許したときだけ行う"
            "（HTTP の API だけの設定「HTTP の API の変更を自動で承認する」で省ける"
            " 外の AI の「外の AI の変更を自動で承認する」とは別の設定）"
        ),
        openapi_url="/v1/openapi.json",
        # 説明の画面は外の置き場（CDN）から台本を読むので出さない 手元で閉じた受け口にする
        docs_url=None,
        redoc_url=None,
    )

    async def not_found(request: Request, exc: Exception) -> Response:
        del request
        assert isinstance(exc, StarletteHTTPException)
        status = "not_found" if exc.status_code == 404 else "invalid"
        return _error(exc.status_code, status, f"その道はありません（{exc.detail}）")

    async def invalid_request(request: Request, exc: Exception) -> Response:
        # 問いの部分（client_nonce）の欠けを FastAPI の既定の形（detail）で返すと、形の違い
        # （短すぎる値）は ErrorBody で返すのと食い違い、SDK と仕様書が 2 つの形を持つことになる
        del request
        assert isinstance(exc, RequestValidationError)
        where = "、".join(
            ".".join(str(part) for part in error.get("loc", ())) for error in exc.errors()
        )
        return _error(422, "invalid", f"頼みの形が違います（{where}）")

    app.add_exception_handler(StarletteHTTPException, not_found)
    app.add_exception_handler(RequestValidationError, invalid_request)

    @app.get(
        "/v1/info", operation_id="api_info", response_model=ApiInfo, responses=_ERROR_RESPONSES
    )
    async def info() -> Response:
        return _Json(
            {
                "app": APP_NAME,
                "version": __version__,
                "api_version": API_VERSION,
                "wait_seconds": wait_seconds(),
                "grace_seconds": TIMEOUT_GRACE_SECONDS,
            }
        )

    @app.get(
        NONCE_PATH,
        operation_id="issue_nonce",
        response_model=NonceBody,
        responses={
            403: {"model": ErrorBody, "description": "127.0.0.1 以外・Host か Origin が違う"},
            422: {"model": ErrorBody, "description": "client_nonce が無いか形が違う"},
        },
        # 署名の前に取る道なので、仕様書の上でも合言葉を求めない
        openapi_extra={"security": []},
    )
    async def issue_nonce(request: Request, client_nonce: str) -> Response:
        """署名に使う使い捨ての乱数を出し、合言葉を知っている証しを付ける

        合言葉を知らない物が取っても署名は作れない 証しは呼ぶ側の乱数に結ぶので、偽の受け口が
        前に見た証しを使い回して本物を装えない Host は守りが自分のポートと照らして通した物
        """
        if not _CLIENT_NONCE.fullmatch(client_nonce):
            return _error(
                422, "invalid", "client_nonce は英数字と - _ の 16〜128 文字で送ってください"
            )
        nonce = nonces.issue()
        host = request.headers.get("host", "")
        return _Json({"nonce": nonce, "proof": nonce_proof(token, client_nonce, nonce, host)})

    @app.get(
        "/v1/operations",
        operation_id="list_operations",
        response_model=list[OperationInfo],
        responses=_ERROR_RESPONSES,
    )
    async def operations() -> Response:
        return _Json([spec.as_json() for spec in service.registry.specs(service.exposed)])

    for spec in service.registry.specs(service.exposed):
        _add_operation(app, service, wait_seconds, spec)

    @app.post("/v1/operations/{name}", include_in_schema=False)
    async def unknown(request: Request, name: str) -> Response:
        # 出していない名前も契約に渡し、知らない名前と同じ文で断らせる（名前を探り当てられない）
        del request
        return _reply_response(service.registry.call(name, {}, _never, service.exposed))

    @app.post(
        "/v1/jobs",
        operation_id="submit_job",
        status_code=202,
        response_model=JobBody,
        responses={
            **_ERROR_RESPONSES,
            404: {"model": ErrorBody, "description": "知らない操作"},
            422: {"model": ErrorBody, "description": "頼みの形が違う"},
            429: {"model": ErrorBody, "description": "走っているジョブが多すぎる"},
        },
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/json": {"schema": {"$ref": "#/components/schemas/JobRequest"}}
                },
            }
        },
    )
    async def submit(request: Request) -> Response:
        parsed = await _read_json(request)
        if isinstance(parsed, Response):
            return parsed
        try:
            asked = JobRequest.model_validate(parsed)
        except ValueError as exc:
            return _error(422, "invalid", f"頼みの形が違います: {exc}")
        caller = caller_for(_client_name(request), started=time.monotonic())
        try:
            job = service.submit(asked.operation, asked.arguments, caller)
        except Busy as exc:
            return _error(429, "busy", str(exc))
        if isinstance(job, Reply):
            return _reply_response(job)
        return _job_response(job, 202)

    job_errors: dict[int | str, dict[str, Any]] = {
        **_ERROR_RESPONSES,
        404: {
            "model": ErrorBody,
            "description": "知らないジョブ（終えてから時間が経って消えた物も）",
        },
    }

    @app.get(
        "/v1/jobs/{job_id}", operation_id="get_job", response_model=JobBody, responses=job_errors
    )
    async def read_job(job_id: str) -> Response:
        job = service.job(job_id)
        if job is None:
            return _error(404, "not_found", f"そんなジョブはありません: {job_id}")
        return _job_response(job)

    @app.delete(
        "/v1/jobs/{job_id}", operation_id="cancel_job", response_model=JobBody, responses=job_errors
    )
    async def cancel_job(job_id: str) -> Response:
        job = service.cancel(job_id)
        if job is None:
            return _error(404, "not_found", f"そんなジョブはありません: {job_id}")
        return _job_response(job)

    def document() -> dict[str, Any]:
        if app.openapi_schema is None:
            app.openapi_schema = _document(app)
        return app.openapi_schema

    # FastAPI の書き方どおりに差し替える（仕様書に合言葉の書き方とジョブの頼みの型を足す）
    app.openapi = document  # type: ignore[method-assign]
    app.add_middleware(_Guard, token=token, port=port, clients=tuple(clients), nonces=nonces)
    return app


def _never(operation: object, arguments: dict[str, Any], /) -> object:
    """知らない名前の呼び出しにだけ渡す口 契約は知らない名前では口を呼ばない"""
    del arguments
    raise AssertionError(f"知らない名前のはずの操作が呼ばれました: {operation}")


#: HTTP の仕様書でだけ説明を言い換える所（操作の名前 → 元の言い方と HTTP での言い方の組）
#: 契約の説明は外の AI と共通で、HTTP から呼べない操作（preview_frame・search_library など）へ
#: 案内する所がある そのまま載せると、SDK の使い手が呼べない操作を探す 言い換え先は HTTP で
#: 呼べる操作かアプリの画面 元の言い方が無くなったり、呼べない操作の名前が新しく入ったりしたら
#: 試験（tests/http_api/test_openapi.py）で分かる
HTTP_DESCRIPTION_CHANGES: dict[str, tuple[tuple[str, str], ...]] = {
    "auto_color": (("掛けた後は preview_frame で確かめる", "掛けた後はアプリの画面で確かめる"),),
    "add_custom_object": (
        ("鍵と名前は list_custom_objects で分かる", "鍵と名前はアプリの〔追加〕の一覧で分かる"),
    ),
    "cut_fillers": (
        (
            "語の時刻が要る（無ければ transcribe の words_only）",
            "語の時刻が要る（無ければアプリの画面で字幕を起こす）",
        ),
        (
            "切った後は check_output の word_cut で言葉の途中になっていないかを確かめる",
            "切った後はアプリの画面で言葉の途中になっていないかを確かめる",
        ),
    ),
    "freeze_frame": (
        (
            "重ねた絵ごと止めるなら snapshot_to_media",
            "重ねた絵ごと止めるのはアプリの画面で行う",
        ),
    ),
    "import_media": (
        (
            "library_file_ids（search_library の file_id）で登録したフォルダの素材も読み込める",
            "library_file_ids（登録したフォルダの素材の番号 HTTP からは探せない）で"
            "登録したフォルダの素材も読み込める",
        ),
    ),
    "jet_cut": (
        (
            "threshold_db は当てずっぽうで振らず、先に analyze_audio の jet_cut が勧める値と"
            "切れる見込みを読む",
            "threshold_db は当てずっぽうで振らず、アプリの画面の無音カットで勧める値と"
            "切れる見込みを確かめてから渡す",
        ),
    ),
    "place_media": (
        (
            "library_file_id（search_library の file_id）を渡すと",
            "library_file_id（登録したフォルダの素材の番号 HTTP からは探せない）を渡すと",
        ),
    ),
    "place_sound": (
        (
            "library_file_id（search_library の file_id）を渡すと",
            "library_file_id（登録したフォルダの素材の番号 HTTP からは探せない）を渡すと",
        ),
    ),
    "place_subtitles": (
        (
            "（素材と音声と、separate_speakers で付けた話者）",
            "（素材と音声と、アプリの画面で付けた話者）",
        ),
        ("選べる物は list_looks で読める", "選べる物はアプリの棚で確かめる"),
    ),
    "set_project_settings": (
        (
            "編集の方針は変えない（本人の決まり get_style_guide で読む）",
            "編集の方針は変えない（本人の決まり アプリの画面で確かめる）",
        ),
    ),
}


def _http_description(spec: OperationSpec) -> str:
    description = spec.description
    for before, after in HTTP_DESCRIPTION_CHANGES.get(spec.name, ()):
        description = description.replace(before, after)
    return description


def _add_operation(
    app: FastAPI, service: ApiService, wait_seconds: Callable[[], float], spec: OperationSpec
) -> None:
    errors: dict[int | str, dict[str, Any]] = {
        **_ERROR_RESPONSES,
        404: {"model": ErrorBody, "description": "知らない操作"},
        409: {
            "model": ErrorBody,
            # 断りでも作品が変わりうる形がある（ブリッジが画面の編集を始めた後に待ち切れなかった）
            # 書かないと、呼ぶ側は作品が変わっていないと見て同じ編集を頼み直し、2 回入る
            "description": (
                "操作が断った（本人が許さなかった・作品と合わない・待ち切れなかった）"
                " ふつうは作品は変わっていない ただし message に「頼んだ操作は動き始めていて」と"
                "あるときは、後で作品が変わりうるので、頼み直す前に作品を読み直す"
            ),
        },
        422: {"model": ErrorBody, "description": "引数の形がスキーマに合わない"},
        504: {
            "model": ErrorBody,
            "description": "待つ長さを過ぎた すでに始めていた操作は後で作品を変えうる",
        },
    }
    app.add_api_route(
        f"/v1/operations/{spec.name}",
        _operation_route(service, wait_seconds, spec.name),
        methods=["POST"],
        operation_id=spec.name,
        summary=spec.name,
        description=_http_description(spec),
        tags=["読み取り" if not spec.writes else "編集"],
        response_model=OperationResult,
        responses=errors,
        openapi_extra={
            # 写しを渡す 仕様書を組む所が辞書を書き換えても、AI の道具のスキーマは変わらない
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": copy.deepcopy(spec.input_schema)}},
            },
            "x-sashimono-safety": str(spec.safety),
            "x-sashimono-gate": str(spec.gate),
            "x-sashimono-asks-to-send": [str(kind) for kind in spec.asks_to_send],
        },
    )


def _document(app: FastAPI) -> dict[str, Any]:
    """FastAPI の仕様書に、合言葉の書き方とジョブの頼みの型を足す"""
    document = get_openapi(
        title=app.title,
        version=app.version,
        openapi_version=app.openapi_version,
        description=app.description,
        routes=app.routes,
    )
    components = document.setdefault("components", {})
    schemas = components.setdefault("schemas", {})
    request_schema = JobRequest.model_json_schema(ref_template="#/components/schemas/{model}")
    schemas["JobRequest"] = request_schema
    components["securitySchemes"] = {
        "signature": {
            "type": "apiKey",
            "in": "header",
            "name": "X-Sashimono-Signature",
            "description": (
                "/v1/nonce で取った乱数を X-Sashimono-Nonce に入れる"
                " 署名は次の 6 行を改行（\\n）でつなぎ、合言葉を鍵に HMAC-SHA256 した 16 進"
                "（全体の手順は sashimono.http_api.signing）"
                " 1 sashimono-http-api-request-v1（署名の種類の名前）"
                " 2 乱数 3 メソッド（大文字） 4 繋ぐ先（Host の見出し 小文字 例 127.0.0.1:47823）"
                " 5 道（問いの部分を含む 送ったままの形） 6 本文の SHA-256 の 16 進"
                "（本文が無ければ空のバイト列の物） 合言葉は送らない"
                " 答えの X-Sashimono-Response-Signature も確かめる"
            ),
        },
        "bearer": {
            "type": "http",
            "scheme": "bearer",
            "description": (
                "設定画面の「HTTP の API」の合言葉 手で打つ道具のため"
                " アプリが閉じている間に同じポートを"
                "別のプログラムが取っていると、合言葉が渡る"
            ),
        },
    }
    document["security"] = [{"signature": []}, {"bearer": []}]
    return document


def openapi_document(service: ApiService | None = None) -> dict[str, Any]:
    """仕様書を作る（受け口を開かずに） TypeScript の型の元（``sdk/typescript/openapi.json``）

    ``service`` を省けば、本物の操作の一覧から作る 合言葉とポートは仕様書に出ないので仮の値
    """
    if service is None:
        service = ApiService(_never)
    app = create_app(service, token="-", port=0, wait_seconds=lambda: 0.0)
    return app.openapi()


def openapi_text(document: dict[str, Any] | None = None) -> str:
    """仕様書を書き出す形 日本語を読めるまま、差分を読めるよう字下げし、最後は改行で閉じる

    書き出す道具（``tools/http_api_openapi.py``）と、写しが最新かを見る試験が同じ形を使う
    """
    return (
        json.dumps(
            openapi_document() if document is None else document, ensure_ascii=False, indent=2
        )
        + "\n"
    )
