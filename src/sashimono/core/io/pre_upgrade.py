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

import contextlib
import stat
import tempfile
from pathlib import Path
from typing import NamedTuple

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
from sashimono.core.io.folder_pin import folder_of, verify_pinned
from sashimono.core.io.serialize import (
    FORMAT_VERSION,
    LINKED_COPY,
    PRE_UPGRADE_SUFFIX,
    PROJECT_SIZE_LIMIT,
    checked_older_format,
    linked_elsewhere,
)

#: 身元（装置・番号・大きさ・更新時刻）
_Identity = tuple[int, int, int, int]

__all__ = [
    "PlacedCopy",
    "keep_pre_upgrade_of_approved",
    "keep_pre_upgrade_placed",
    "place_pre_upgrade_copy",
    "snapshot_of",
    "withdraw_pre_upgrade_copy",
]


class PlacedCopy(NamedTuple):
    """置いた前の版で開ける写し（:func:`place_pre_upgrade_copy`）"""

    #: 写しの場所
    path: Path
    #: 今回新しく置いた物の身元（装置・番号） 隣にもうあった同じ中身の写しを使ったなら ``None``
    #: 本体の保存が断られたときに、自分の置いた物だけを片付けるのに使う
    placed: tuple[int, int] | None


def _is_approved_link(path: Path, approved: Expected) -> bool:
    """``path`` が、許したときと同じ身元のリンクか"""
    try:
        status = path.lstat()
    except OSError:
        return False
    found = (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)
    return stat.S_ISLNK(status.st_mode) and found == approved.identity


def _snapshot_of(path: Path, approved: Expected, snapshot: Path) -> CopiedOut:
    """許した作品（``path``）の中身を ``snapshot`` へ写す 写す前は許したときの大きさで、写す間も
    作品の上限で止める

    ``path`` がリンクなら、指す先の中身を写す 本体の保存はリンクそのものを置き換えるので、上書きで
    前の版から開けなくなるのは、その名前で開いていた指す先の中身 リンクを辿らずに開く所
    （``O_NOFOLLOW``）で読むと開けずに、リンクへの上書きがどれも断られる 許した身元はリンク
    そのものの物なので、写す前と後にリンクの身元と指す先を照らす（写す間に付け替えられていれば
    :class:`TargetChangedError`） 指す先が別のフォルダなら、写しは持ち主だけが読み書きできる
    物にする（Windows は断る :func:`linked_elsewhere`）
    """
    assert approved.identity is not None
    if not _is_approved_link(path, approved):
        return copy_out_of_folder(
            path, snapshot, identity=approved.identity, limit=PROJECT_SIZE_LIMIT
        )
    target = path.resolve(strict=True)
    elsewhere = linked_elsewhere(path)
    copied = copy_out_of_folder(target, snapshot, limit=PROJECT_SIZE_LIMIT)
    # 写している間にリンクを付け替えられていれば、許していない物の写しになる
    if not _is_approved_link(path, approved) or path.resolve(strict=True) != target:
        raise TargetChangedError(f"許した後にリンクが変わったので写しません: {path}")
    if elsewhere:
        # 指す先のフォルダの権限（通れる人を絞る など）は、リンクの隣へ写すと効かない 元の権限を
        # そのまま付けると、元のフォルダを通れなかった人がリンクの隣の写しを読める
        copied = copied._replace(mode=LINKED_COPY.mode)
    return copied


def snapshot_of(path: Path, approved: Expected, snapshot: Path) -> CopiedOut:
    """許した作品（``path``）の中身を ``snapshot`` へ写す（:func:`_snapshot_of`）

    画面の手動の保存が、世代の控えのために本体を置く前の中身を押さえるのに使う
    """
    return _snapshot_of(path, approved, snapshot)


def place_pre_upgrade_copy(
    snapshot: Path, path: Path, digest: bytes, size: int, origin: CopiedOut
) -> PlacedCopy:
    """作品（``path``）の使い捨ての写し ``snapshot`` を、作品の隣へ前の版で開ける写しとして置く

    ``digest``（sha256）と ``size`` は ``snapshot`` の中身 同じ中身の写しが隣にもうあれば新しく
    作らない ``名前.sme.bak`` が空いていればそこへ、埋まっていれば置き換えずに新しい名前
    （:func:`~sashimono.core.io.atomic.copy_beside`）へ置く 人が残していた ``.bak`` を上書きすると、
    本体の保存が後で断られたときに、その人の写しだけが失われる
    写しは中身を書き切って（fsync）から名前を付ける 書き切らずに付けると、本体を置いた直後に
    電源が落ちたとき、名前だけあって中身の無い写しと新しい形式の本体が残り、前の版で開ける物が
    無くなる 名前を付けたフォルダの書き切りは、本体の保存（``save_project``）と同じく求めない
    置けなければ ``OSError`` 呼ぶ側は保存を断る
    """
    copy = path.with_name(path.name + PRE_UPGRADE_SUFFIX)
    same = find_same_copy(path, [copy.name], digest, size)
    if same is not None:
        return PlacedCopy(same, None)
    # 権限は使い捨ての写し（持ち主の読み書きを足した物）ではなく、元の作品の物を改めて付ける
    # 付けないと、作品の隣に残る写しの権限が作品と食い違い、作品では断っていた書き換えを
    # 写しでは許す（#639）
    try:
        try:
            written = copy_atomic(
                snapshot, copy, durable=True, keep_stat=True, expect=Expected(None), origin=origin
            )
        except TargetChangedError:
            # 前の写しがある 上書きせず、新しい名前で置く
            copy, written = copy_beside(snapshot, path, origin=origin, durable=True)
    except OSError as exc:
        raise OSError(
            exc.errno,
            tr(
                "前の版で開ける写し（{name}）を作れないので、新しい形式では保存しません: {error}",
                name=copy.name,
                error=exc,
            ),
        ) from exc
    return PlacedCopy(copy, (written.st_dev, written.st_ino))


def withdraw_pre_upgrade_copy(placed: PlacedCopy) -> None:
    """本体の保存が断られたときに、今回新しく置いた写し（``placed``）だけを片付ける

    前からあった写しや、置いた後に別の物へ替わった名前には触らない（身元で照らす） 片付けられ
    なくても黙る 残っても今の本体と同じ中身の写しで、次の保存で同じ中身として使い回す
    """
    if placed.placed is None:
        return
    with contextlib.suppress(OSError), folder_of(placed.path.parent) as folder:
        found = folder.stat(placed.path.name)
        if (found.device, found.inode) == placed.placed:
            folder.unlink(placed.path.name)


def keep_pre_upgrade_placed(
    path: Path, approved: Expected, *, writing: int = FORMAT_VERSION
) -> PlacedCopy | None:
    """:func:`keep_pre_upgrade_of_approved` と同じ 置いた写しの身元も返す（本体の保存が断られた
    ときに :func:`withdraw_pre_upgrade_copy` で片付けるため）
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
            copied = _snapshot_of(path, approved, snapshot)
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
        # 大きさは写した中身の物 許した身元の大きさは、リンクならリンクそのものの大きさ
        return place_pre_upgrade_copy(
            snapshot, path, copied.digest, snapshot.stat().st_size, copied
        )


def keep_pre_upgrade_of_approved(
    path: Path, approved: Expected, *, writing: int = FORMAT_VERSION
) -> Path | None:
    """許した作品（``path``）が書く版 ``writing`` より古い形式なら、本体を置く前に前の版で開ける
    写しを置く ``writing`` は書く作品の版（:func:`~sashimono.core.io.serialize.project_version`）

    写しの場所を返す 要らなければ ``None`` 同じ中身の写しが隣にもうあれば新しく作らず、
    その場所を返す（本体の保存が断られるたびに、作品の大きさの写しが増えない）
    許した後に作品やフォルダが変われば :class:`~sashimono.core.io.atomic.TargetChangedError`
    形式を確かめられない・写しを作れなければ ``OSError`` どれも保存を断る
    ``path`` がリンクなら指す先の中身を写す（:func:`_snapshot_of`）
    """
    placed = keep_pre_upgrade_placed(path, approved, writing=writing)
    return placed.path if placed is not None else None
