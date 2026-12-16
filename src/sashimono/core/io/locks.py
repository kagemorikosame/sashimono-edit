"""「いま使っている」を錠のファイルで示す

自動退避（:mod:`sashimono.core.io.recovery`）と、プロジェクトを 2 つの窓で開いたことの
検出が同じ仕組みを使う

生きているかどうかは、持ち主が開いたままにしているファイルで見分ける 中身
（プロセス番号）は読まない 番号は使い回されるうえ、書き終わる前の空の中身を読むと
「持ち主は終わっている」と取り違えて、作ったばかりの錠を消してしまう（PR #13）

- Windows: 開いているファイルは消せない 「消せたら持ち主はもういない」
- それ以外: カーネルのファイルロック（``flock``）を掛けたまま持つ 掛けられたら
  持ち主はもういない プロセスが終わるとロックは自然に外れる

OS ごとの作り方・見分け方・片付け方は Rust の拡張（``native/src/safe_io.rs`` #610）にある
ここに残すのは、消す途中の名前の扱いと試し直しの決まり（どの OS でも同じ）
"""

from __future__ import annotations

import uuid
from pathlib import Path

from sashimono import native

__all__ = ["HeldLock", "hold_new", "is_held", "others_holding", "try_hold"]


class HeldLock:
    """開いたままにしている錠 :meth:`release` を呼ぶか、プロセスが終わるまで効く"""

    def __init__(self, path: Path, handle: int) -> None:
        self.path = path
        #: 持っている錠の手（Windows のハンドルか記述子）
        self._handle: int | None = handle

    def release(self) -> None:
        """手放して錠のファイルを片付ける 片付けるのは自分が持っている錠だけ

        手放してから名前で消すと、その間に待っていた相手が同じ名前で取り直した錠を消す
        POSIX では 3 人目も入れてしまい、Windows では相手が開いているので消せずに上がり、
        錠の中で済ませた仕事（書き終えた保存）まで失敗に見える 手放した後（:meth:`abandon`）
        や 2 度目に呼んだときは、もう自分の錠ではないので何もしない
        """
        handle, self._handle = self._handle, None
        if handle is not None:
            native.safe_io_lock_release(str(self.path), handle)

    def abandon(self) -> None:
        """錠のファイルを片付けずに手放す プロセスが落ちたときと同じ状態になる

        落ちたあとに残った錠を正しく扱えるかを確かめるための入口 テストが
        中身の持ち方（``_handle``）に触らずに済むように置いてある
        """
        if self._handle is not None:
            native.safe_io_lock_abandon(self._handle)
            self._handle = None


def is_held(path: Path) -> bool:
    """誰かが持っているか 持ち主が終わっていれば錠を片付けて偽を返す"""
    if not path.exists():
        return False
    return native.safe_io_lock_held(str(path))


def try_hold(path: Path) -> HeldLock | None:
    """空いていれば押さえる 誰かが持っていれば ``None``

    1 回の操作で押さえる 「空いているか見てから作る」の 2 段だと、2 つの窓を同時に
    開いたときに両方が錠を取れてしまう 既にあった錠の持ち主が終わっていれば、
    :func:`is_held` が片付けるので 1 度だけ取り直す
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        handle = _create(path)
        if handle is not None:
            return HeldLock(path, handle)
        if is_held(path):
            return None
    return None


def hold_new(folder: Path) -> HeldLock:
    """``folder`` の中に、自分だけの錠を 1 つ作る 名前が重ならないので必ず取れる

    同じものを使っている相手を全員数えたいときに使う（:func:`others_holding`）
    """
    while True:
        lock = try_hold(folder / f"{uuid.uuid4().hex}.lock")
        if lock is not None:
            return lock


def others_holding(folder: Path, mine: Path | None = None) -> bool:
    """``folder`` の中に、自分（``mine``）以外の生きた錠があるか

    終わった持ち主の錠は :func:`is_held` がついでに片付ける
    """
    if not folder.is_dir():
        return False
    return any(path != mine and is_held(path) for path in folder.glob("*.lock"))


def _create(path: Path) -> int | None:
    """新しく作って持つ 誰かの錠が既にあれば ``None``

    消す途中の錠（Windows）を「持たれている」と読むのは Rust の拡張の中で行う 書けない置き場は
    どの OS でも ``PermissionError`` のまま上げる 持たれていると読むと、:func:`hold_new` が
    取れるまで回り続けて戻らない（PR #638 の CodeRabbit の指摘）
    """
    return native.safe_io_lock_create(str(path))
