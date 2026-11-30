"""互換の読み込み（AviUtl の ``.exo`` ``.exa`` とスクリプト・YMM4 の ``.ymmt``）の大きさの上限

どれもまるごと読んで文字や JSON にする 上限が無いと、巨大なファイルや小さく詰めた ZIP 爆弾
（中身を展開すると何 GB にもなる ``.ymmt``）を棚の走査が読むだけで、メモリを使い切って落ちる（#515）

上限の値は手元の実物の配布物で数えて決めた（2026-11-30） 一番大きかったのは ``.ymmt`` の
中の ``catalog.json`` を展開した 1.1 MB で、ファイルそのものは ``.ymmt`` が 0.3 MB、AviUtl の
スクリプトが 48 KB、``.exa`` が 8 KB だった 64 MB はその 50 倍を超える 本人が手で作る物や、
1 本の動画まるごとを書き出した ``.exo`` でも届かない値で、届く物は人の作った物ではないと見なせる

超えたときは ``OSError``（``errno.EFBIG``）で断る 読む所はどれもファイルの側の事情として
``OSError`` を受け、読めない物として並べたり飛ばしたりする 棚の走査は残りのファイルを続ける
"""

from __future__ import annotations

import errno
import zipfile
from pathlib import Path

from sashimono.core.io.bounded import read_bounded

__all__ = ["FILE_LIMIT", "read_limited", "read_member"]

#: 1 つのファイル（ZIP なら展開した中身 1 つ）の上限
FILE_LIMIT = 64 << 20


def _too_large(name: str, limit: int) -> OSError:
    return OSError(errno.EFBIG, f"大きすぎるので読みません（{limit >> 20} MB まで）", name)


def read_limited(path: Path, limit: int | None = None) -> bytes:
    """ファイルを上限まで読む 超えれば ``OSError`` で断る

    大きさを先に見ず、上限の 1 つ先までだけ読む 見てから読むまでの間に伸ばされても、
    それ以上は手元に置かない
    """
    bound = FILE_LIMIT if limit is None else limit
    with Path(path).open("rb") as reader:
        data = read_bounded(reader, bound)
    if len(data) > bound:
        raise _too_large(str(path), bound)
    return data


def read_member(archive: zipfile.ZipFile, name: str, limit: int | None = None) -> bytes:
    """ZIP の中身 1 つを上限まで読む 超えれば ``OSError`` で断る

    見出しの大きさは細工できるので、先に見出しで断り、読むときも上限の 1 つ先までしか
    展開しない（見出しが小さく偽っていても、それ以上は展開しない）
    """
    bound = FILE_LIMIT if limit is None else limit
    if archive.getinfo(name).file_size > bound:
        raise _too_large(name, bound)
    with archive.open(name) as reader:
        data = read_bounded(reader, bound)
    if len(data) > bound:
        raise _too_large(name, bound)
    return data
