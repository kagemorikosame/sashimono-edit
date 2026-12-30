"""裏の仕事の終わりを待つ試験の、共通の待ち方（#405 #406）

CI の機械は回ごとに速さが違う 「10 秒で終わるはず」「60 秒で終わるはず」と区切ると、
遅い機械に当たったときに中身が正しくても落ちる ここは終わりの知らせ（条件が真になる・
待つ関数が真を返す）を待ち、上限は止まったまま終わらない作りの崩れを見つけるためだけに置く
速い機械では終わればすぐ戻るので、上限を長くしても待ちは増えない
"""

from __future__ import annotations

import sys
import threading
import time
import traceback
from collections.abc import Callable

import pytest

__all__ = ["GUARD_SECONDS", "STALL_SECONDS", "dump_threads", "wait_until"]

#: 止まったまま終わらない崩れを見分ける上限（秒） 終わりを待つ試験はみなこれを使う
#: CI で pytest を並べると、画面のスレッドで GL のコンテキストを作る所が、ほかの試験の
#: 描画と GPU を取り合って数十秒止まることがある（#386） 試験が見るのは結果で速さではない
GUARD_SECONDS = 600.0

#: 待つ間の 1 回の仕事（画面の仕事を拾うなど）がこの秒だけ返らなければ、居場所を書き残す
#: 落とすためではなく記録のためなので、使う人へ「編集画面が応答しません」と出る 60 秒と同じにする
STALL_SECONDS = 60.0


def wait_until(
    done: Callable[[], bool],
    what: str,
    *,
    step: Callable[[], None] | None = None,
    pause: float = 0.005,
) -> None:
    """``done`` が真になるまで待つ 間に ``step``（画面の仕事を拾うなど）を回す

    :data:`GUARD_SECONDS` を越えたら、全部のスレッドの居場所を書き残して落とす
    書き残さないと、どこで止まったかが記録から分からない（#405）

    1 回の仕事が :data:`STALL_SECONDS` 返らない時も、止まっている間に別のスレッドから書き残す
    （#665） 上限を見るのは仕事が返った後なので、画面のスレッドが仕事の中で止まると、書き残す
    頃にはもう止まった所を抜けていて、記録にはこの関数しか残らない
    """
    if step is None:
        _wait(done, what, None, pause)
        return
    with _StallRecorder(what, step) as recorder:
        _wait(done, what, recorder.step, pause)


class _StallRecorder:
    """待つ間の 1 回の仕事が長く返らなければ、その最中に全部のスレッドの居場所を書き残す

    書くのは 1 つの待ちで 1 度だけ 標準エラーへ書くので、試験が通れば表に出ない
    """

    def __init__(
        self, what: str, step: Callable[[], None], clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._what = what
        self._step = step
        #: 試験が偽の時計を渡し、機械の速さに頼らずに秒を進める
        self._clock = clock
        #: 今の 1 回を始めた時刻 仕事の外にいる間は ``None``（次の仕事までの待ちは数えない）
        self._began: float | None = None
        #: 始まりと終わりを、書くスレッドへ知らせる 書いている間は仕事の終わりも待たせる
        self._changed = threading.Condition()
        self._over = False
        self._thread = threading.Thread(target=self._watch, name="stall-recorder", daemon=True)

    def __enter__(self) -> _StallRecorder:
        self._thread.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        # 終わりを待ってから戻る 残すと、残ったスレッドを数える試験に混ざる
        with self._changed:
            self._over = True
            self._changed.notify()
        self._thread.join()

    def step(self) -> None:
        """1 回の仕事をする 見張るのは呼んでいる間だけ

        返った後も時刻を残すと、次の仕事までの待ちを止まったと書き、1 度きりの記録を使い切って
        本当に止まった所を書けない（PR #675 のレビュー）
        """
        with self._changed:
            self._began = self._clock()
            self._changed.notify()
        try:
            self._step()
        finally:
            with self._changed:
                self._began = None

    def _watch(self) -> None:
        with self._changed:
            while not self._over and not self.look():
                left = None
                if self._began is not None:
                    left = max(0.0, self._began + STALL_SECONDS - self._clock())
                self._changed.wait(left)

    def look(self) -> bool:
        """今の 1 回が長く返っていなければ書き残す 書いたら真"""
        # 鍵を持ったまま書く 書く間に仕事が返って先へ進むと、抜けた後の居場所が残る
        with self._changed:
            if self._began is None or self._clock() < self._began + STALL_SECONDS:
                return False
            print(f"--- {self._what}を待つ間の仕事が {STALL_SECONDS:g} 秒返らない", file=sys.stderr)
            dump_threads()
            return True


def _wait(
    done: Callable[[], bool],
    what: str,
    step: Callable[[], None] | None,
    pause: float,
) -> None:
    deadline = time.monotonic() + GUARD_SECONDS
    while not done():
        if step is not None:
            step()
        # 上限を見る前にもう 1 度確かめる ``step`` の間に終わった物を、上限の間際に落とさない
        if time.monotonic() > deadline and not done():
            dump_threads()
            pytest.fail(f"{what}が {GUARD_SECONDS:g} 秒で終わらなかった")
        time.sleep(pause)


def dump_threads() -> None:
    """全部のスレッドの今の呼び出しの並びを標準エラーへ書く（pytest が落ちた試験に添える）

    ``faulthandler`` は使わない pytest の取り込み方によっては標準エラーがファイルの
    番号を持たず、書けずに例外で落ちる Qt のスレッド（検査の走り係）も、Python を
    動かしている間はここに出る
    """
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    for ident, frame in sys._current_frames().items():
        print(f"--- スレッド {names.get(ident, ident)}", file=sys.stderr)
        traceback.print_stack(frame, file=sys.stderr)
