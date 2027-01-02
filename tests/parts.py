"""試験を何組かに分けて、その 1 組だけを走らせる（#678）

macOS の CI は GPU が無く、描く試験を CPU で描くので、全部を 1 台で回すと 2 時間を越える
何台かに分けて（数は tools/ci_matrix.py）、合わせて全部になるように走らせる
手元と Windows・Linux の CI では分けない
"""

from __future__ import annotations

import re
import zlib

#: 走らせる組（``1/2`` は 2 組に分けた 1 つ目） 立てなければ全部を走らせる
PART_VARIABLE = "SASHIMONO_TEST_PART"


def read_part(value: str) -> tuple[int, int] | None:
    """``組/組の数`` を読む 空なら ``None``（分けない）

    読めない値で全部を走らせると、分けたつもりの CI が黙って何倍も長くなり、どの組にも
    入らない番号（``3/2``）は 1 本も走らせずに通ってしまう どちらも起こす前に断る
    """
    text = value.strip()
    if not text:
        return None
    found = re.fullmatch(r"([0-9]+)/([0-9]+)", text)
    if found is None or not 1 <= int(found[1]) <= int(found[2]):
        raise ValueError(f"{PART_VARIABLE} は 1/2 のように「組/組の数」で書く: {value!r}")
    return int(found[1]), int(found[2])


def in_part(name: str, part: tuple[int, int]) -> bool:
    """``name`` の試験を ``part`` で走らせるか どの試験も、必ずどれか 1 組だけに入る

    試験の名前から決める 集めた順の番号で分けると、機械によって集まる本数が違ったときに
    （OS で分かれる試験）組ごとの割り当てがずれる 組み込みの ``hash`` は文字列では
    プロセスごとに変わるので、並べて走らせるワーカーの間で食い違う
    """
    number, count = part
    return zlib.crc32(name.encode("utf-8", "surrogatepass")) % count == number - 1
