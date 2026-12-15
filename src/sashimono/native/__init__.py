"""Rust で書いた部品（拡張モジュール :mod:`sashimono.native._ext`）の薄い包み（#607）

crate は ``native/`` にあり、``tools/build_native.py`` が組んでここへ ``_ext`` を置く
拡張は呼んだ時に初めて読む（このモジュールを import しただけでは読まない） 起動の頭で
読むと、Rust の部品を使わない作業（設定の画面・プロジェクトを開くだけ）まで読み込みを待つ

呼ぶ側は ``_ext`` を直に import せず、ここの関数を使う 組まれていないときに、何をすれば
直るかを言う例外（:class:`ExtensionMissingError`）に変えるため 型は ``_ext.pyi`` に書く
（mypy は拡張の中を読めない） 関数を足したら、写しの名前と引数の名前を試験が照らす
（``tests/test_native_build.py``）

配列は numpy の物を C の並びのまま渡す Rust の側は GIL を放して計算するので、渡した配列を
呼んでいる間に別のスレッドから書き換えない
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np

__all__ = [
    "ExtensionMissingError",
    "limiter_limit",
    "limiter_reduction",
    "memory_parse_status",
    "memory_usage",
]

#: 拡張のモジュール名 :func:`_loading` は ModuleNotFoundError の ``name`` がこれと同じときだけ
#: 言い換える 拡張が読む別のモジュールが無いときまで「組まれていない」と言うと、直す所を取り違える
EXTENSION = "sashimono.native._ext"


class ExtensionMissingError(ImportError):
    """拡張が組まれていない（開発の環境）か、配る zip に積み忘れた"""


@contextmanager
def _loading() -> Iterator[None]:
    try:
        yield
    except ModuleNotFoundError as exc:
        if exc.name != EXTENSION:
            raise
        raise ExtensionMissingError(
            "Rust の部品（sashimono.native._ext）が無い 開発の環境なら "
            ".venv\\Scripts\\python.exe tools\\build_native.py で組む 配った zip で出たときは"
            "組み立ての誤りなので報告してほしい",
            name=EXTENSION,
        ) from exc


def limiter_limit(
    samples: np.ndarray, out: np.ndarray, ceiling: float, decay: float, keep: int
) -> bool:
    """リミッター（:func:`sashimono.effects.limiter.limit`）の本体 越えた山が無ければ偽

    ``samples`` と ``out`` は同じ形（標本, チャンネル）の float32 で、C の並びで連続している
    ``decay`` は 1 標本で戻る割合 ``keep`` より前は ``out`` に 0 を書く
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.limiter_limit(samples, out, ceiling, decay, keep)


def limiter_reduction(wanted: np.ndarray, out: np.ndarray, decay: float) -> None:
    """絞る量を均す（:func:`sashimono.effects.limiter.reduction`） どちらも float64 の 1 次元"""
    with _loading():
        import sashimono.native._ext as _ext
    _ext.limiter_reduction(wanted, out, decay)


def memory_usage() -> tuple[int, int] | None:
    """このプロセスの（載っている分, 自分だけの分）のバイト 測れなければ ``None``

    値の意味は :mod:`sashimono.memory_usage` に書いた 3 つの OS で同じ意味にそろえてある
    """
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.memory_usage()


def memory_parse_status(text: str) -> tuple[int, int] | None:
    """Linux の ``/proc/self/status`` の文から :func:`memory_usage` と同じ 2 つを読む（試験の口）"""
    with _loading():
        import sashimono.native._ext as _ext
    return _ext.memory_parse_status(text)
