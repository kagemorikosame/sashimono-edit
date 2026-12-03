"""HTTP の API の要求の署名（#507 PR #581 の CodeRabbit の指摘）

合言葉そのものを線に乗せずに、合言葉を知っていることを示す SDK はこちらを使う

1. 呼ぶ側は自分の乱数（client nonce）を付けて ``GET /v1/nonce`` を頼み、受け口の出した
   使い捨ての乱数（nonce）と、合言葉を知っている証し（``proof`` 呼ぶ側の乱数・受け口の乱数・
   ``Host`` を合言葉で HMAC した値）を受け取る 呼ぶ側は証しが合ってから本文を送る
   （偽の受け口へ本文を渡さない）
2. 呼ぶ側は「乱数・メソッド・繋ぐ先（``Host`` の見出し）・道（問いの部分を含む）・本文の SHA-256」を
   合言葉で HMAC-SHA256 し、``X-Sashimono-Nonce`` と ``X-Sashimono-Signature`` の見出しで送る
3. 受け口は乱数を 1 度だけ使えるように消してから、同じ式で比べる 繋ぐ先は受け口が受けた ``Host``
   （自分が結んだポートと照らして通した物）を使う
4. 受け口は答えにも、乱数・状態の番号・答えの本文の SHA-256 を合言葉で HMAC した値を
   ``X-Sashimono-Response-Signature`` で付ける 呼ぶ側は合ってから答えを使う

繋ぐ先を署名に入れるのは、アプリが同じ合言葉で別のポートへ移った後に、前のポートを取った別のプログラムが
本物から乱数を取って呼ぶ側へ渡し、署名した要求を本物へ中継する手口を断るため
中継するには ``Host`` を
本物のポートへ書き換えるしかなく、そうすると署名が合わない 答えの署名は、偽の受け口が作った答えを
呼ぶ側に使わせないため

合言葉を送る形（``Authorization: Bearer``）だと、確かめてから送るまでの間にアプリが閉じ、
同じポートを別のプログラムが取ると、そのプログラムに合言葉が渡る
署名なら渡るのはその 1 回の要求の署名だけで、
乱数は本物の受け口が出して 1 度で消すので、別の要求にも本物の受け口にも使い回せない

ここは FastAPI を読まない 試験と SDK が同じ式を確かめられるよう、式は :func:`signature` の 1 か所
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import OrderedDict
from collections.abc import Callable

__all__ = [
    "NONCE_CONTEXT",
    "NONCE_HEADER",
    "NONCE_SECONDS",
    "RESPONSE_CONTEXT",
    "RESPONSE_SIGNATURE_HEADER",
    "SIGNATURE_CONTEXT",
    "SIGNATURE_HEADER",
    "NonceBook",
    "body_digest",
    "nonce_proof",
    "response_signature",
    "signature",
]

#: 署名の見出し（小文字 ASGI の見出しの名前は小文字で届く）
NONCE_HEADER = "x-sashimono-nonce"
SIGNATURE_HEADER = "x-sashimono-signature"
RESPONSE_SIGNATURE_HEADER = "x-sashimono-response-signature"
#: 署名に混ぜる名前 ほかの用途の HMAC と取り違えないように
SIGNATURE_CONTEXT = "sashimono-http-api-request-v1"
RESPONSE_CONTEXT = "sashimono-http-api-response-v1"
NONCE_CONTEXT = "sashimono-http-api-nonce-v1"
#: 乱数の使える長さ（秒） 長いと、出した乱数を持ち続けられる
NONCE_SECONDS = 60.0
#: 覚えておく乱数の数 越えたら古い物から捨てる 上限が無いと、乱数を取り続けるだけで記憶を使い切る
MAX_NONCES = 4096


def body_digest(body: bytes) -> str:
    """本文の SHA-256 の 16 進 本文の無い要求は空のバイト列のハッシュ"""
    return hashlib.sha256(body).hexdigest()


def signature(token: str, nonce: str, method: str, host: str, target: str, body: bytes) -> str:
    """1 つの要求の署名

    ``host`` は ``Host`` の見出し（``127.0.0.1:47823`` 小文字で比べる） ``target`` は道と問いの部分
    （``/v1/jobs/abc?x=1``）を送ったままの形で 行を改行でつなぐ 本文はハッシュにして入れる
    """
    parts = (SIGNATURE_CONTEXT, nonce, method.upper(), host.lower(), target, body_digest(body))
    return _hmac(token, parts)


def nonce_proof(token: str, client_nonce: str, nonce: str, host: str) -> str:
    """乱数を出すときの、合言葉を知っている証し 呼ぶ側の乱数に結ぶので使い回せない"""
    return _hmac(token, (NONCE_CONTEXT, client_nonce, nonce, host.lower()))


def response_signature(token: str, nonce: str, status: int, body: bytes) -> str:
    """答えの署名 要求の乱数に結び付ける（ほかの要求の答えを使い回させない）"""
    return _hmac(token, (RESPONSE_CONTEXT, nonce, str(status), body_digest(body)))


def _hmac(token: str, parts: tuple[str, ...]) -> str:
    message = "\n".join(parts).encode("utf-8")
    return hmac.new(token.encode("utf-8"), message, hashlib.sha256).hexdigest()


class NonceBook:
    """受け口が出した乱数 1 度使ったら消す

    受け口のスレッド（イベントループ）からも呼ぶので鍵を持つ
    """

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._issued: OrderedDict[str, float] = OrderedDict()

    def issue(self) -> str:
        nonce = secrets.token_urlsafe(24)
        with self._lock:
            self._issued[nonce] = self._clock() + NONCE_SECONDS
            while len(self._issued) > MAX_NONCES:
                self._issued.popitem(last=False)
        return nonce

    def consume(self, nonce: str) -> bool:
        """出した乱数で、期限の中なら真 真でも偽でも、その乱数はもう使えない"""
        with self._lock:
            deadline = self._issued.pop(nonce, None)
        return deadline is not None and self._clock() <= deadline
