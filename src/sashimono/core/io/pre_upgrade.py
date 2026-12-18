"""AI の保存で、前の版で開ける写しを本体より先に、置き換えずに新しい名前で置く（#610）

古い形式の作品を新しい形式で上書きする前に、前の版で開ける写しを残す（手で保存するときは
:func:`~sashimono.core.io.serialize.keep_pre_upgrade_copy`） AI の保存では次の決まりで扱う
（PR #638 の CodeRabbit の指摘）

- 写しは本体を置く前に、人が許した作品から押さえた手で写して取る 置いてから取ると、その間に
  止まったとき、前の版へ戻しても開ける物が残らない
- 写しは置き換えない付け方で置く ``名前.sme.bak`` が空いていればそこへ、埋まっていれば残した
  前のファイルと同じ形の新しい名前（``名前.before-<時刻>-<連番>.sme``）へ 自分が作っていない
  物は上書きも削除も戻しもしない 退けて後で戻す作りにすると、戻す間に別の書き手が置いた物と
  競り合い、直すたびに新しい隙間ができた 本体の保存が断られても、写しは今の本体の写しなので
  残して害は無い 同じ中身の写しが隣にもうあれば新しく作らない 世代の数への片付けと知らせは、
  残した前のファイルと同じ仕組みに乗る
- 形式を確かめられなければ保存しない 読めない・大きすぎる作品を「古くない」と読むと、写しを
  取らずに古い形式の作品を上書きしうる 今の形式の作品でも、読むのを断られる保存先では AI は
  上書きしない（形式が分からないと、写しが要るかを決められない）
- 写しを作れなければ保存しない 写しが無いまま新しい形式で上書きすると、前の版へ戻した人が
  作品を開けず、同じ保存を繰り返しても新しい形式からは写しが作られない

守る範囲 退けた前の本体を別の書き手が書き換え続ける場合に、別の名前に置いた写しが片付く
ことは守る対象の外（docs/development.md の「守る範囲」）
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from sashimono.core.i18n import tr
from sashimono.core.io.atomic import (
    Expected,
    TargetChangedError,
    copy_atomic,
    copy_beside,
    copy_out_of_folder,
    find_same_copy,
    verify_folder,
)
from sashimono.core.io.folder_pin import verify_pinned
from sashimono.core.io.serialize import (
    PRE_UPGRADE_SUFFIX,
    PROJECT_SIZE_LIMIT,
    checked_older_format,
)

__all__ = ["keep_pre_upgrade_of_approved"]


def keep_pre_upgrade_of_approved(path: Path, approved: Expected) -> Path | None:
    """許した作品（``path``）が古い形式なら、本体を置く前に前の版で開ける写しを置く

    写しの場所を返す 要らなければ ``None`` 同じ中身の写しが隣にもうあれば新しく作らず、
    その場所を返す（本体の保存が断られるたびに、作品の大きさの写しが増えない）
    許した後に作品やフォルダが変われば :class:`~sashimono.core.io.atomic.TargetChangedError`
    形式を確かめられない・写しを作れなければ ``OSError`` どれも保存を断る
    """
    if approved.identity is None:
        return None
    # 許したときのフォルダと、押さえたフォルダが同じか 違えば写しにも触らない
    verify_folder(path, approved)
    verify_pinned(path.parent)
    with tempfile.TemporaryDirectory(
        prefix="sashimono-before-", ignore_cleanup_errors=True
    ) as scratch:
        snapshot = Path(scratch) / path.name
        try:
            # 写す前は許したときの大きさで、写す間も作品の上限で止める
            digest = copy_out_of_folder(
                path, snapshot, identity=approved.identity, limit=PROJECT_SIZE_LIMIT
            )
            older = checked_older_format(snapshot)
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
        same = find_same_copy(path, [copy.name], digest, approved.identity[2])
        if same is not None:
            return same
        try:
            try:
                copy_atomic(snapshot, copy, keep_stat=True, expect=Expected(None))
            except TargetChangedError:
                # 前の写しがある 上書きせず、新しい名前で置く
                return copy_beside(snapshot, path)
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
    return copy
