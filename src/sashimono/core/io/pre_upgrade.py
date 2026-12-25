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
import errno
import hashlib
import os
import stat
import tempfile
from pathlib import Path
from typing import BinaryIO, NamedTuple

from sashimono import native
from sashimono.core.i18n import tr
from sashimono.core.io.atomic import (
    CopiedOut,
    Expected,
    TargetChangedError,
    copy_atomic,
    copy_beside,
    copy_out_of_folder,
    extended_acl,
    find_same_copy,
    name_fits,
    name_too_long,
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
    resolve_link,
)

#: 身元（装置・番号・大きさ・更新時刻）
_Identity = tuple[int, int, int, int]

__all__ = [
    "PlacedCopy",
    "keep_pre_upgrade_by_name",
    "keep_pre_upgrade_of_approved",
    "place_pre_upgrade_copy",
    "place_read_copy",
    "withdraw_copies",
]


class PlacedCopy(NamedTuple):
    """この保存で新しく作った前の版で開ける写し 本体の確かめで断った時に取り消すために覚える"""

    path: Path
    #: 置いたフォルダの身元（:meth:`~sashimono.core.io.folder_pin.Folder.identity`）
    folder: tuple[int, int]
    #: 置いた写しの印（:meth:`~sashimono.core.io.folder_pin.NameStatus.mark`）
    mark: tuple[int, int, int, int]


def _remember_placed(copy: Path, made: list[PlacedCopy] | None) -> None:
    """新しく置いた写し ``copy`` を、置いたフォルダの手で見た身元と一緒に ``made`` へ覚える

    見られなければ覚えない（取り消す時に同じ物かを照らせない物は消さない）
    """
    if made is None:
        return
    try:
        with folder_of(copy.parent) as held:
            found = held.stat(copy.name)
            made.append(PlacedCopy(copy, held.identity(), found.mark()))
    except OSError:
        return


def withdraw_copies(made: list[PlacedCopy]) -> list[Path]:
    """この保存で新しく作った写し（``made``）を取り消す 消した物を返す

    本体の確かめ（許した後に書く先やフォルダが替わった）で保存を断った時に呼ぶ 断った保存の写しを
    残すと、許していないフォルダや替わった後の書く先の隣に、前の版の中身が残る（#652 の
    CodeRabbit の講評 前は同じ断り方で写しを作らなかった） 置いたフォルダと写しの身元が覚えた
    ままの物だけを、そのフォルダの手から消す 替わっていれば人の物かもしれないので触らない
    消せなかった物は残す（呼ぶ側が今ある物を知らせる）
    """
    gone: list[Path] = []
    for placed in made:
        try:
            with folder_of(placed.path.parent, steady=True) as held:
                if held.identity() != placed.folder:
                    continue
                found = held.stat(placed.path.name)
                if found.mark() != placed.mark:
                    continue
                held.unlink(placed.path.name)
        except OSError:
            continue
        gone.append(placed.path)
    return gone


def place_pre_upgrade_copy(
    snapshot: Path,
    path: Path,
    digest: bytes,
    size: int,
    origin: CopiedOut,
    *,
    folder: tuple[int, int] | None = None,
    made: list[PlacedCopy] | None = None,
) -> Path:
    """作品（``path``）の使い捨ての写し ``snapshot`` を、作品の隣へ前の版で開ける写しとして置く

    画面・AI・CLI のどの保存もこの置き方を通す ``digest``（sha256）と ``size`` は ``snapshot`` の
    中身 同じ中身の写しが隣にもうあれば新しく作らずにその場所を返す ただし使い回すのは、その写しを
    読める人と書ける人が新しく作る写しより広くない時だけ（:func:`~sashimono.core.io.atomic.find_same_copy`
    の ``origin``） ``名前.sme.bak`` が空いていればそこへ、埋まっていれば置き換えずに新しい名前
    （:func:`~sashimono.core.io.atomic.copy_beside`）へ置く 人が残していた ``.bak`` を上書きすると、
    本体の保存が後で断られたときに、その人の写しだけが失われる 置いた写しは本体の保存が断られても
    残す（今の本体の写しなので害は無く、呼ぶ側が場所を知らせる）
    写しは中身を書き切って（fsync）から名前を付ける 書き切らずに付けると、本体を置いた直後に
    電源が落ちたとき、名前だけあって中身の無い写しと新しい形式の本体が残り、前の版で開ける物が
    無くなる 名前を付けたフォルダの書き切りは、本体の保存（``save_project``）と同じく求めない
    （Rust の守りにフォルダを書き切る手が無い）
    読める人は元の作品にそろえる（``origin`` の権限 Windows は作る時から持たせるアクセス制御）
    ``folder`` は上書きを確かめた時の作品のフォルダの身元 渡すと、置く所がそのフォルダかを照らし、
    違えば :class:`~sashimono.core.io.atomic.TargetChangedError` 照らさないと、確かめた後に親の
    行き先を替えられた時、別のフォルダに写しを置く
    置けなければ ``OSError`` 呼ぶ側は保存を断る
    ``made`` を渡すと、新しく作った写し（使い回した物は除く）を身元と一緒に足す
    （:func:`withdraw_copies`） 許した後に書く先やフォルダが替わって断った時は、呼ぶ側が取り消す
    """
    expect = Expected(None, folder=folder)
    verify_folder(path, expect)
    copy = path.with_name(path.name + PRE_UPGRADE_SUFFIX)
    # 作品の名前が上限に近いと ``名前.sme.bak`` だけが上限を越える その時は短くできる別名
    # （``copy_beside`` 頭を切った時は名前全体から作る印を足し、何の写しか分かる形に残す）へ
    # 置く 置かずに断ると、普通の保存はできる長さの作品が、初めて上げる時だけ同じ名前で保存できない
    # （PR #646 の CodeRabbit の講評）
    fits = name_fits(copy.name)
    # 使い回す写しも書き切ってから返す 書き切れなければ新しく書き切った写しを作る（人の .bak は
    # 置き換えずに新しい名前へ置く）
    same = find_same_copy(path, [copy.name] if fits else [], digest, size, origin, durable=True)
    if same is not None:
        return same
    placed = _place_new_copy(snapshot, path, copy, fits, origin, folder)
    _remember_placed(placed, made)
    return placed


def _place_new_copy(
    snapshot: Path,
    path: Path,
    copy: Path,
    fits: bool,
    origin: CopiedOut,
    folder: tuple[int, int] | None,
) -> Path:
    """使い回せる写しが無い時に、写しを新しく置く（:func:`place_pre_upgrade_copy` の後半）"""
    expect = Expected(None, folder=folder)
    if not fits:
        return copy_beside(snapshot, path, origin=origin, durable=True, folder=folder)
    # 権限は使い捨ての写し（持ち主の読み書きを足した物）ではなく、元の作品の物を改めて付ける
    # 付けないと、作品の隣に残る写しの権限が作品と食い違い、作品では断っていた書き換えを
    # 写しでは許す（#639）
    try:
        copy_atomic(snapshot, copy, durable=True, keep_stat=True, expect=expect, origin=origin)
    except TargetChangedError:
        # 照らしたフォルダが替わっていれば新しい名前でも置けない 上げて断る
        verify_folder(path, expect)
        # 前の写しがある 上書きせず、新しい名前で置く
        return copy_beside(snapshot, path, origin=origin, durable=True, folder=folder)
    except OSError as exc:
        # 上限が 255 より短いファイルシステムでも同じに、短くできる別名へ切り替える
        if not name_too_long(exc):
            raise
        verify_folder(path, expect)
        return copy_beside(snapshot, path, origin=origin, durable=True, folder=folder)
    return copy


def place_read_copy(
    raw: bytes,
    status: os.stat_result,
    path: Path,
    origin: CopiedOut,
    *,
    folder: tuple[int, int] | None = None,
    made: list[PlacedCopy] | None = None,
) -> Path:
    """読んだ作品の中身 ``raw`` を、作品（``path``）の隣へ前の版で開ける写しとして置く

    ``status`` は読んだ物の ``fstat``（写しの時刻にする） 版を照らしたのと同じ中身を写す 名前で
    読み直すと、照らした物と写した物が違いうる 中身は呼ぶ側だけの使い捨ての所へ一度置いてから
    :func:`place_pre_upgrade_copy` で置く 時刻は元の作品の物にする（写しの時刻は、前の版の作品が
    いつの物かを人が見分ける手がかり）
    ``folder`` と ``made`` は :func:`place_pre_upgrade_copy` と同じ
    """
    with tempfile.TemporaryDirectory(
        prefix="sashimono-before-", ignore_cleanup_errors=True
    ) as scratch:
        snapshot = Path(scratch) / path.name
        snapshot.write_bytes(raw)
        # umask が持ち主の読みを落とす（0444 など）と、書いた使い捨ての写しを自分で読めずに写せない
        # 使い捨ての所（持ち主だけのフォルダ）の中なので持ち主の読み書きに整える（広げない）
        snapshot.chmod(0o600)
        os.utime(snapshot, ns=(status.st_atime_ns, status.st_mtime_ns))
        return place_pre_upgrade_copy(
            snapshot,
            path,
            hashlib.sha256(raw).digest(),
            len(raw),
            origin,
            folder=folder,
            made=made,
        )


def keep_pre_upgrade_by_name(
    path: Path,
    writing: int,
    *,
    folder: tuple[int, int] | None = None,
    made: list[PlacedCopy] | None = None,
) -> Path | None:
    """名前（``path``）で開く作品が書く版 ``writing`` より古ければ、隣へ前の版で開ける写しを置く

    画面の保存（:func:`~sashimono.core.io.serialize.keep_pre_upgrade_copy`）と、CLI でリンクへ書く
    時の道が使う 置いた写しの場所を返す（要らなければ ``None``）

    ``path`` がリンクなら行き先を 1 度だけ解き、解いた行き先をそのフォルダの手から（リンクを
    辿らずに）開いて、中身・権限・アクセス制御を同じ手から読む 名前で読んでから解き直すと、その
    間にリンクを差し替えられた時、読んだ中身に別の行き先の権限や置き場の判定を組み合わせ、元より
    広く読める写しを置きうる（PR #646 の CodeRabbit の指摘）

    行き先が別のフォルダにあると、そのフォルダの権限で読める人を絞っていたかもしれない 元の
    ファイルの権限のまま隣へ置くと絞りが外れるので、Linux と macOS は持ち主の読み書きだけにする
    （持ち主は行き先を読めた自分なので広げない） Windows は親のフォルダの絞りを写しへ移せないので、
    写しを作らずに ``OSError`` で断る（画面も CLI も同じ PR #646 の CodeRabbit の講評）

    無い所（新しい保存・行き先の無いリンク）は ``None`` 在る物を読めない・大きすぎる時は、版を
    上げる（``writing`` が一番低い版より上）なら ``OSError`` 一番低い版で書く時は前のように
    写さずに ``None``（読む権限を足せない人が同じ名前へ保存できなくなる） 読める人（Windows の
    アクセス制御）は写しが要る時だけ問い合わせる 版を上げない保存はその問い合わせで止めない
    """
    path = Path(path)
    with contextlib.ExitStack() as stack:
        try:
            target = resolve_link(path, strict=True)
            opened = stack.enter_context(folder_of(target.parent))
            reader = stack.enter_context(opened.open_read(target.name))
            status = os.fstat(reader.fileno())
            raw = read_bounded(reader, PROJECT_SIZE_LIMIT)
            older = older_format_in(raw, writing, path, PROJECT_SIZE_LIMIT)
        except FileNotFoundError:
            return None
        except OSError:
            if writing <= FORMAT_VERSION:
                return None
            raise
        if not older:
            return None
        access = native.safe_io_read_access(reader.fileno())
        # 元が ACL で読める人を決めていれば、写しは持ち主の分だけにする（:func:`placed_mode`
        # #652 と同じ）
        extended = extended_acl(reader)
    elsewhere = target.parent != resolve_link(path.parent, strict=True)
    if elsewhere and os.name == "nt":
        raise OSError(
            errno.EPERM,
            tr(
                "リンクの指す先が別のフォルダにあり、前の版で開ける写しを読める人を元と同じに"
                "絞れません: {target}",
                target=target,
            ),
        )
    # 同じフォルダなら元の権限（持ち主やグループが違えば持ち主だけ placed_mode）
    mode = stat.S_IFREG | 0o600 if elsewhere else status.st_mode
    origin = CopiedOut(b"", mode, status.st_uid, status.st_gid, access, extended)
    return place_read_copy(raw, status, path, origin, folder=folder, made=made)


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
    path: Path,
    approved: Expected,
    *,
    writing: int = FORMAT_VERSION,
    strict: bool = True,
    made: list[PlacedCopy] | None = None,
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
    写しを置く所も許した時のフォルダ（``approved.folder``）かを照らす 始めだけ照らすと、読んだ後に
    親の行き先を替えられた時、写しだけを許していないフォルダへ置く（#652 の CodeRabbit の講評）
    ``made`` は :func:`place_pre_upgrade_copy` と同じ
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
            # 写す前は許したときの大きさで、写す間も作品の上限で止める ここへは版を上げる時だけ
            # 来るので、読める人（Windows のアクセス制御）も同じ手から覚える
            copied = copy_out_of_folder(
                path,
                snapshot,
                identity=approved.identity,
                limit=PROJECT_SIZE_LIMIT,
                with_access=True,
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
                snapshot,
                path,
                copied.digest,
                approved.identity[2],
                copied,
                folder=approved.folder,
                made=made,
            )
        except TargetChangedError:
            # 置く所が許した時のフォルダでない 写しを作れない失敗と分ける（呼ぶ側が断りとして扱う）
            raise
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
