"""HTTP の API の要求の署名（#507 PR #581 の CodeRabbit の指摘）

合言葉そのものを線に乗せずに、合言葉を知っていることを示す SDK はこちらを使う

1. 呼ぶ側は ``GET /v1/nonce`` で受け口の出した使い捨ての乱数（nonce）を受け取る
2. 呼ぶ側は「乱数・メソッド・道（問いの部分を含む）・本文の SHA-256」を合言葉で HMAC-SHA256 し、
   ``X-Sashimono-Nonce`` と ``X-Sashimono-Signature`` の見出しで送る
3. 受け口は乱数を 1 度だけ使えるように消してから、同じ式で比べる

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
    "NONCE_HEADER",
    "NONCE_SECONDS",
    "SIGNATURE_CONTEXT",
    "SIGNATURE_HEADER",
    "NonceBook",
    "body_digest",
    "signature",
]

#: 署名の見出し（小文字 ASGI の見出しの名前は小文字で届く）
NONCE_HEADER = "x-sashimono-nonce"
SIGNATURE_HEADER = "x-sashimono-signature"
#: 署名に混ぜる名前 ほかの用途の HMAC と取り違えないように
SIGNATURE_CONTEXT = "sashimono-http-api-request-v1"
#: 乱数の使える長さ（秒） 長いと、出した乱数を持ち続けられる
NONCE_SECONDS = 60.0
#: 覚えておく乱数の数 越えたら古い物から捨てる 上限が無いと、乱数を取り続けるだけで記憶を使い切る
MAX_NONCES = 4096


def body_digest(body: bytes) -> str:
    """本文の SHA-256 の 16 進 本文の無い要求は空のバイト列のハッシュ"""
    return hashlib.sha256(body).hexdigest()


def signature(token: str, nonce: str, method: str, target: str, body: bytes) -> str:
    """1 つの要求の署名 ``target`` は道と問いの部分（``/v1/jobs/abc?x=1``）を送ったままの形で

    行を改行でつなぐ 本文はハッシュにして入れる（本文を変えると署名が合わない）
    """
    message = "\n".join(
        (SIGNATURE_CONTEXT, nonce, method.upper(), target, body_digest(body))
    ).encode("utf-8")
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
