"""AI の保存で、前の版で開ける写しを本体より先に、置き換えずに新しい名前で置く（#610）

古い形式の作品を新しい形式で上書きする前に、前の版で開ける写しを残す（手で保存するときは
:func:`~sashimono.core.io.serialize.keep_pre_upgrade_copy`） AI の保存では次の決まりで扱う
（PR #638 の CodeRabbit の指摘）

- 写しは本体を置く前に、人が許した作品から押さえた手で写して取る 置いてから取ると、その間に
  止まったとき、前の版へ戻しても開ける物が残らない
- 写しは置き換えない付け方で置く ``名前.sme.bak`` が空いていればそこへ、埋まっていれば新しい
  名前（``名前.pre-upgrade-<時刻>-<連番>.sme``）へ 自分が作っていない物は上書きも削除も戻しも
  しない 退けて後で戻す作りにすると、戻す間に別の書き手が置いた物と競り合い、直すたびに新しい
  隙間ができた 本体の保存が断られても、写しは今の本体の写しなので残して害は無い 同じ中身の
  写しが隣にもうあれば新しく作らない 新しい名前の写しは、残した前のファイル（``.before-``）の
  世代の片付けにかけない かけると、今の形式での上書きを続けるうちに片付き、前の版で開ける
  最後の写しを失う（次の保存は本体がもう今の形式なので写しを作り直さない）
- 形式を確かめられなければ保存しない 読めない・大きすぎる作品を「古くない」と読むと、写しを
  取らずに古い形式の作品を上書きしうる 今の形式の作品でも、読むのを断られる保存先では AI は
  上書きしない（形式が分からないと、写しが要るかを決められない）
- 写しを作れなければ保存しない 写しが無いまま新しい形式で上書きすると、前の版へ戻した人が
  作品を開けず、同じ保存を繰り返しても新しい形式からは写しが作られない

全体の守る範囲は docs/development.md の「守る範囲」
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path
from typing import BinaryIO

from sashimono.core.i18n import tr
from sashimono.core.io.atomic import (
    CopiedOut,
    Expected,
    TargetChangedError,
    copy_atomic,
    copy_beside,
    copy_out_of_folder,
    find_same_copy,
    verify_folder,
)
from sashimono.core.io.bounded import read_bounded
from sashimono.core.io.folder_pin import folder_of, verify_pinned
from sashimono.core.io.serialize import (
    FORMAT_VERSION,
    PRE_UPGRADE_SUFFIX,
    PROJECT_SIZE_LIMIT,
    checked_older_format,
    older_format_in,
)

__all__ = ["keep_pre_upgrade_of_approved", "place_pre_upgrade_copy", "place_read_copy"]


def place_pre_upgrade_copy(
    snapshot: Path, path: Path, digest: bytes, size: int, origin: CopiedOut
) -> Path:
    """作品（``path``）の使い捨ての写し ``snapshot`` を、作品の隣へ前の版で開ける写しとして置く

    画面・AI・CLI のどの保存もこの置き方を通す ``digest``（sha256）と ``size`` は ``snapshot`` の
    中身 同じ中身の写しが隣にもうあれば新しく作らずにその場所を返す ``名前.sme.bak`` が空いて
    いればそこへ、埋まっていれば置き換えずに新しい名前（:func:`~sashimono.core.io.atomic.copy_beside`）
    へ置く 人が残していた ``.bak`` を上書きすると、本体の保存が後で断られたときに、その人の写し
    だけが失われる 置いた写しは本体の保存が断られても残す（今の本体の写しなので害は無く、呼ぶ側が
    場所を知らせる）
    写しは中身を書き切って（fsync）から名前を付ける 書き切らずに付けると、本体を置いた直後に
    電源が落ちたとき、名前だけあって中身の無い写しと新しい形式の本体が残り、前の版で開ける物が
    無くなる 名前を付けたフォルダの書き切りは、本体の保存（``save_project``）と同じく求めない
    （Rust の守りにフォルダを書き切る手が無い）
    読める人は元の作品にそろえる（``origin`` の権限 Windows はアクセス制御）
    置けなければ ``OSError`` 呼ぶ側は保存を断る
    """
    copy = path.with_name(path.name + PRE_UPGRADE_SUFFIX)
    same = find_same_copy(path, [copy.name], digest, size)
    if same is not None:
        return same
    # 権限は使い捨ての写し（持ち主の読み書きを足した物）ではなく、元の作品の物を改めて付ける
    # 付けないと、作品の隣に残る写しの権限が作品と食い違い、作品では断っていた書き換えを
    # 写しでは許す（#639）
    try:
        copy_atomic(
            snapshot, copy, durable=True, keep_stat=True, expect=Expected(None), origin=origin
        )
    except TargetChangedError:
        # 前の写しがある 上書きせず、新しい名前で置く
        return copy_beside(snapshot, path, origin=origin, durable=True)
    return copy


def place_read_copy(raw: bytes, status: os.stat_result, path: Path, origin: CopiedOut) -> Path:
    """読んだ作品の中身 ``raw`` を、作品（``path``）の隣へ前の版で開ける写しとして置く

    ``status`` は読んだ物の ``fstat``（写しの時刻にする） 版を照らしたのと同じ中身を写す 名前で
    読み直すと、照らした物と写した物が違いうる 中身は呼ぶ側だけの使い捨ての所へ一度置いてから
    :func:`place_pre_upgrade_copy` で置く 時刻は元の作品の物にする（写しの時刻は、前の版の作品が
    いつの物かを人が見分ける手がかり）
    """
    with tempfile.TemporaryDirectory(
        prefix="sashimono-before-", ignore_cleanup_errors=True
    ) as scratch:
        snapshot = Path(scratch) / path.name
        snapshot.write_bytes(raw)
        os.utime(snapshot, ns=(status.st_atime_ns, status.st_mtime_ns))
        return place_pre_upgrade_copy(
            snapshot, path, hashlib.sha256(raw).digest(), len(raw), origin
        )


def _approved_is_older(path: Path, approved: Expected, writing: int) -> bool:
    """許した作品（``path``）が書く版 ``writing`` より古い形式か 一時の所を使わずに確かめる

    押さえたフォルダの手から開き、読む前と読んだ後の身元が許した物と同じかを照らす 違えば
    :class:`~sashimono.core.io.atomic.TargetChangedError`
    """
    with folder_of(path.parent) as folder, folder.open_read(path.name) as reader:
        _check_same(reader, approved, path)
        raw = read_bounded(reader, PROJECT_SIZE_LIMIT)
        # 読んでいる間の書き換えも見る 読んだ後に照らさないと、書き換えた別の版で決める
        _check_same(reader, approved, path)
    return older_format_in(raw, writing, path, PROJECT_SIZE_LIMIT)


def _check_same(reader: BinaryIO, approved: Expected, path: Path) -> None:
    """開いた物の身元が許した物と同じか 違えば :class:`TargetChangedError`"""
    status = os.fstat(reader.fileno())
    found = (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)
    if found != approved.identity:
        raise TargetChangedError(f"許した後に中身が変わったので保存しません: {path}")


def keep_pre_upgrade_of_approved(
    path: Path, approved: Expected, *, writing: int = FORMAT_VERSION, strict: bool = True
) -> Path | None:
    """許した作品（``path``）が書く版 ``writing`` より古い形式なら、本体を置く前に前の版で開ける
    写しを置く ``writing`` は書く作品の版（:func:`~sashimono.core.io.serialize.project_version`）

    写しの場所を返す 要らなければ ``None`` 同じ中身の写しが隣にもうあれば新しく作らず、
    その場所を返す（本体の保存が断られるたびに、作品の大きさの写しが増えない）
    許した後に作品やフォルダが変われば :class:`~sashimono.core.io.atomic.TargetChangedError`
    形式を確かめられない・写しを作れなければ ``OSError`` どれも保存を断る
    ``strict`` を偽にすると（CLI）、一番低い版で書く時は形式を読めなくても写さずに ``None``
    CLI は前から読めない作品も置き換えていた 止めると、読む権限を足せない人が同じ名前へ書けない
    AI は人が許した物だけを書くので、読めなければこれまでどおり断る
    """
    if approved.identity is None:
        return None
    # 許したときのフォルダと、押さえたフォルダが同じか 違えば写しにも触らない
    verify_folder(path, approved)
    verify_pinned(path.parent)
    # 版の照合を先にする 上げない上書き（いつもの保存）でも一時の所へ作品を丸ごと写すと、一時の所に
    # 空きが無いだけで保存が止まる 照合は許した物と同じ物を押さえたフォルダの手から読む（名前で
    # 読むと、差し替えた別の物の版で決める） 上げる時は下で写した中身でもう一度確かめる
    try:
        if not _approved_is_older(path, approved, writing):
            return None
    except TargetChangedError:
        raise
    except OSError as exc:
        if not strict and writing <= FORMAT_VERSION:
            return None
        raise OSError(
            exc.errno,
            tr(
                "作品の形式を確かめるために読めないので保存しません 形式が分からないと、"
                "前の版で開ける写しが要るかを決められません: {error}",
                error=exc,
            ),
        ) from exc
    with tempfile.TemporaryDirectory(
        prefix="sashimono-before-", ignore_cleanup_errors=True
    ) as scratch:
        snapshot = Path(scratch) / path.name
        try:
            # 写す前は許したときの大きさで、写す間も作品の上限で止める
            copied = copy_out_of_folder(
                path, snapshot, identity=approved.identity, limit=PROJECT_SIZE_LIMIT
            )
            older = checked_older_format(snapshot, writing)
        except TargetChangedError:
            raise
        except OSError as exc:
            raise OSError(
                exc.errno,
                tr(
                    "作品の形式を確かめるために読めないので保存しません 形式が分からないと、"
                    "前の版で開ける写しが要るかを決められません: {error}",
                    error=exc,
                ),
            ) from exc
        if not older:
            return None
        copy = path.with_name(path.name + PRE_UPGRADE_SUFFIX)
        try:
            return place_pre_upgrade_copy(
                snapshot, path, copied.digest, approved.identity[2], copied
            )
        except OSError as exc:
            raise OSError(
                exc.errno,
                tr(
                    "前の版で開ける写し（{name}）を作れないので、新しい形式では保存しません:"
                    " {error}",
                    name=copy.name,
                    error=exc,
                ),
            ) from exc
