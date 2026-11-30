"""上限の 1 つ先までだけ読む（#515）

作品・持ち出し用パッケージの目録と作品・互換の読み込みは、どれも中身をまるごと読んで JSON や
文字にする 大きさは先に見ず、読みながら上限で止める 見てから読むまでの間に伸ばされても、
上限より先は手元に置かない

1 度の ``read(上限 + 1)`` にしない CPython の ``BufferedReader.read(n)`` は中身の大きさに関係なく
先に ``n`` バイトの領域を取るので、小さな作品を開くだけで上限（512 MB）の領域を求め、使える
メモリが少ない機械では ``MemoryError`` になる（#563 の CodeRabbit の指摘） 小さく分けて読む
"""

from __future__ import annotations

from typing import Protocol

__all__ = ["CHUNK", "read_bounded"]

#: 1 度に読む大きさの上限
CHUNK = 1 << 20


class _Reader(Protocol):
    def read(self, size: int = -1, /) -> bytes: ...


def read_bounded(reader: _Reader, limit: int) -> bytes:
    """``reader`` から読む 上限を超えていれば ``limit + 1`` バイトで止めて返す（呼び手が断る）

    どの 1 回の読みも、残りの ``limit + 1`` までと :data:`CHUNK` の小さい方しか求めない
    """
    data = bytearray()
    while len(data) <= limit:
        chunk = reader.read(min(CHUNK, limit + 1 - len(data)))
        if not chunk:
            break
        data += chunk
    return bytes(data)
