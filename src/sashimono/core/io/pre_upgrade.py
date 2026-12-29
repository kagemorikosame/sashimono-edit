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

import errno
import hashlib
import os
import stat
import tempfile
from pathlib import Path
from typing import NamedTuple

from sashimono.core.i18n import tr
from sashimono.core.io.atomic import (
    CopiedOut,
    Expected,
    FolderChangedError,
    TargetChangedError,
    copy_atomic,
    copy_beside_written,
    copy_out_of_folder,
    find_same_copy,
    name_fits,
    name_too_long,
    verify_folder,
)
from sashimono.core.io.bounded import read_bounded
from sashimono.core.io.folder_pin import (
    Folder,
    LeftInShelterError,
    folder_of,
    mark_of,
    verify_pinned,
)
from sashimono.core.io.serialize import (
    FORMAT_VERSION,
    LINKED_COPY,
    PRE_UPGRADE_SUFFIX,
    PROJECT_SIZE_LIMIT,
    checked_older_format,
    older_format_in,
    resolve_link,
    target_elsewhere,
)

#: 身元（装置・番号・大きさ・更新時刻）
_Identity = tuple[int, int, int, int]

__all__ = [
    "PlacedCopy",
    "keep_pre_upgrade_of_approved",
    "place_pre_upgrade_copy",
    "place_read_copy",
    "snapshot_of",
    "withdraw_copies",
]


class PlacedCopy(NamedTuple):
    """この保存で新しく作った前の版で開ける写し 本体の確かめで断った時に取り消すために覚える"""

    path: Path
    #: 置いたフォルダの身元（:meth:`~sashimono.core.io.folder_pin.Folder.identity`）
    folder: tuple[int, int]
    #: 置いた写しの印（:meth:`~sashimono.core.io.folder_pin.NameStatus.mark`）
    mark: tuple[int, int, int, int]


def _remember_placed(
    copy: Path,
    written: os.stat_result,
    made: list[PlacedCopy] | None,
    folder: tuple[int, int] | None,
) -> None:
    """新しく置いた写し ``copy`` を、書いた手の身元 ``written`` と置いたフォルダの身元と一緒に
    ``made`` へ覚える

    印は書いた手の ``fstat``（:func:`~sashimono.core.io.atomic.copy_atomic` が返す物）から取る
    置いた後に名前で引き直すと、その間に同じ名前を替えられた時に替えた物（人の写し）の印を覚え、
    取り消す時にそれを消す（#662） フォルダの身元は、置く所で照らした ``folder`` があればそれを
    使い、無ければ開いて見る 見られなければ覚えない（取り消す時に照らせない物は消さない）
    """
    if made is None:
        return
    if folder is None:
        try:
            with folder_of(copy.parent) as held:
                folder = held.identity()
        except OSError:
            return
    made.append(PlacedCopy(copy, folder, mark_of(written)))


def withdraw_copies(
    made: list[PlacedCopy],
    left: list[Path] | None = None,
    leftovers: list[Path] | None = None,
    occupied: list[Path] | None = None,
    failures: list[tuple[Path, str]] | None = None,
) -> list[Path]:
    """この保存で新しく作った写し（``made``）を取り消す 消した物を返す

    本体の確かめ（許した後に書く先やフォルダが替わった）で保存を断った時に呼ぶ 断った保存の写しを
    残すと、許していないフォルダや替わった後の書く先の隣に、前の版の中身が残る（#652 の
    CodeRabbit の講評 前は同じ断り方で写しを作らなかった） 置いたフォルダと写しの身元が覚えた
    ままの物だけを、そのフォルダの手から消す 替わっていれば人の物かもしれないので触らない
    消せなかった物は残す（呼ぶ側が今ある物を知らせる）
    照らした後に名前が替わり、替わった物を元の名前へ戻せずに仮のフォルダへ残した時は、残した
    場所を ``left`` へ足す 呼ぶ側は断りの文に添える 元の名前に今ある物は写しではないので、
    写しとして案内しない（#667 の CodeRabbit の指摘）
    前に照らして消す途中で落ちて残った仮のフォルダ（:meth:`Folder.find_leftovers`）の場所は
    ``leftovers`` へ分けて足す ``left`` に混ぜると、今回の写しを消せずに元の名前へ残した時も
    呼ぶ側が写しの案内を抑え、今ある写しの場所が知らされない（2 回目の講評）
    照らすと写しと違う物が元の名前にあった時（照らす前に替わっていたか、照らした後に替わって
    Linux と macOS で元の名前へ戻した）は、消さずにその名前を ``occupied`` へ足す 呼ぶ側は
    その名前の物を前の版で開ける写しとして案内しない 消した写しの名前（返す物）も同じ Windows
    では照らした後に改名された写しを開いた手で消し、元の名前には別の物が残りうる（3 回目の講評）
    入出力の失敗で取り消せなかった写しは、名前と訳を ``failures`` へ足す 呼ぶ側は写しの案内に
    訳を添える 黙ると、何を直せば取り消せるのか分からない（4 回目の講評）
    """
    gone: list[Path] = []
    for placed in made:
        try:
            with folder_of(placed.path.parent, steady=True) as held:
                if held.identity() != placed.folder:
                    continue
                # 前に照らして消す途中で落ちて残った物があれば、場所を断りの文へ渡す（#667）
                if leftovers is not None:
                    found = held.find_leftovers()
                    leftovers.extend(path for path in found if path not in leftovers)
                # 照らすのと消すのは 1 つの手で行う 照らしてから名前で消すと、その間に同じ名前へ
                # 替えられた別の物（人の写し）を消す（#662）
                if not held.remove_verified(placed.path.name, placed.mark):
                    if occupied is not None:
                        occupied.append(placed.path)
                    continue
        except LeftInShelterError as exc:
            if left is not None:
                left.append(Path(exc.filename))
            continue
        except FileNotFoundError:
            continue
        except OSError as exc:
            if failures is not None:
                failures.append((placed.path, exc.strerror or str(exc)))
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

    画面・AI・CLI のどの保存もこの置き方を通す（#646 と同じ名前と形） ``digest``（sha256）と
    ``size`` は ``snapshot`` の中身 同じ中身の写しが隣にもうあれば新しく作らずにその場所を返す
    ただし元の作品（``origin``）から新しく作る写しより書ける人や読める人が広い物は使い回さない
    （:func:`~sashimono.core.io.atomic.find_same_copy`） 使い回すと、元の作品を書き換えられない人が
    保存の後に戻る写しを書き換えられる ``名前.sme.bak`` が空いていればそこへ、埋まっていれば
    置き換えずに新しい名前（:func:`~sashimono.core.io.atomic.copy_beside`）へ置く 人が残していた
    ``.bak`` を上書きすると、本体の保存が後で断られたときに、その人の写しだけが失われる
    置いた写しは本体の保存が断られても残す（今の本体の写しなので害は無く、呼ぶ側が場所を知らせる）
    ただし許した後に書く先やフォルダが替わって断った時は、呼ぶ側が新しく作った物を取り消す
    （``made`` と :func:`withdraw_copies`）
    写しは中身を書き切って（fsync）から名前を付ける 書き切らずに付けると、本体を置いた直後に
    電源が落ちたとき、名前だけで中身の無い写しと新しい形式の本体が残り、前の版で開ける物が
    無くなる 付けた名前も、本体の保存（``save_project``）と同じくフォルダごと書き切る
    （:meth:`~sashimono.core.io.folder_pin.Folder.sync` Windows は何もしない） 読める人は
    元の作品にそろえる（``origin`` の権限 Windows はアクセス制御）
    置けなければ ``OSError`` 呼ぶ側は保存を断る
    ``folder`` は保存の始めに覚えた作品のフォルダの身元（:attr:`Expected.folder`） 渡すと、写しを
    置く所がそのフォルダかを照らし、違えば置かずに :class:`FolderChangedError` 照らさないと、
    確かめた後に親の行き先を替えられた時、本体の置き換えは断れても写しだけを別のフォルダに残す
    （#646 の CodeRabbit の講評 #646 と同じ）
    ``made`` を渡すと、新しく作った写し（使い回した物は除く）を身元と一緒に足す
    （:func:`withdraw_copies`）
    """
    copy = path.with_name(path.name + PRE_UPGRADE_SUFFIX)
    # 使い回す写しも書き切ってから返す 書き切れなければ新しく書き切った写しを作る（人の .bak は
    # 置き換えずに新しい名前へ置く）
    # 作品の名前が上限に近いと ``名前.sme.bak`` だけが上限を越える その時は短くできる別名
    # （``copy_beside`` 頭を切った時は名前全体から作る印を足し、何の写しか分かる形に残す）へ
    # 置く 置かずに断ると、普通の保存はできる長さの作品が、初めて上げる時だけ同じ名前で保存できない
    # （PR #646 の CodeRabbit の講評 #646 と同じ形）
    fits = name_fits(copy.name)
    same = find_same_copy(
        path, [copy.name] if fits else [], digest, size, origin, durable=True, folder=folder
    )
    if same is not None:
        return same
    placed, written = _place_new_copy(snapshot, path, copy, fits, origin, folder)
    _remember_placed(placed, written, made, folder)
    return placed


def _place_new_copy(
    snapshot: Path,
    path: Path,
    copy: Path,
    fits: bool,
    origin: CopiedOut,
    folder: tuple[int, int] | None,
) -> tuple[Path, os.stat_result]:
    """使い回せる写しが無い時に、写しを新しく置く（:func:`place_pre_upgrade_copy` の後半）

    置いた場所と書いた手の身元（:func:`_remember_placed` が印に使う）を返す
    """
    if not fits:
        return copy_beside_written(snapshot, path, origin=origin, durable=True, folder=folder)
    # 権限は使い捨ての写し（持ち主の読み書きを足した物）ではなく、元の作品の物を改めて付ける
    # 付けないと、作品の隣に残る写しの権限が作品と食い違い、作品では断っていた書き換えを
    # 写しでは許す（#639）
    try:
        written = copy_atomic(
            snapshot,
            copy,
            durable=True,
            keep_stat=True,
            expect=Expected(None, folder=folder),
            origin=origin,
        )
    except FolderChangedError:
        raise
    except TargetChangedError:
        # 前の写しがある 上書きせず、新しい名前で置く
        return copy_beside_written(snapshot, path, origin=origin, durable=True, folder=folder)
    except OSError as exc:
        # 上限が 255 より短いファイルシステムでも同じに、短くできる別名へ切り替える
        if not name_too_long(exc):
            raise
        return copy_beside_written(snapshot, path, origin=origin, durable=True, folder=folder)
    return copy, written


def place_read_copy(
    raw: bytes,
    status: os.stat_result,
    path: Path,
    origin: CopiedOut,
    *,
    folder: tuple[int, int] | None = None,
) -> Path:
    """読んだ作品の中身 ``raw`` を、作品（``path``）の隣へ前の版で開ける写しとして置く

    ``status`` は読んだ物の ``fstat``（写しの時刻にする） 版を照らしたのと同じ中身を写す 名前で
    読み直すと、照らした物と写した物が違いうる 中身は呼ぶ側だけの使い捨ての所へ一度置いてから
    :func:`place_pre_upgrade_copy` で置く 時刻は元の作品の物にする（写しの時刻は、前の版の作品が
    いつの物かを人が見分ける手がかり） ``folder`` は :func:`place_pre_upgrade_copy` と同じ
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
            snapshot, path, hashlib.sha256(raw).digest(), len(raw), origin, folder=folder
        )


class _Read(NamedTuple):
    """版を確かめるために読んだ物（:func:`_read_approved`）"""

    #: 中身（作品の上限の 1 バイト先まで） リンクの行き先が無ければ ``None``
    raw: bytes | None
    #: リンクなら 1 度だけ解いた行き先 リンクでなければ ``None``
    target: Path | None
    #: 読んだ行き先の身元 行き先が無い・リンクでなければ ``None``
    pointed: _Identity | None


def _read_approved(path: Path, approved: Expected) -> _Read:
    """許した作品（``path``）の中身を作品の上限の 1 バイト先まで読む

    押さえたフォルダの手から、待たずに（``O_NONBLOCK``）普通のファイルだけを開く 名前で開くと、
    書き手のいない FIFO に置き換えられていたとき、版を確かめるだけで待ち続ける リンクでなければ
    開いた物の身元を許した物と照らす 違えば :class:`TargetChangedError`
    リンクなら行き先をここで 1 度だけ解き、写すのも権限を絞るかを決めるのもその行き先で行う
    行き先が無ければ（行き先の無いリンクへ明示して上書きする）写しは要らない 前のように通す
    読めない（権限が無い など）のとは分ける 分けないと、行き先の無いリンクへの上書きが断られる
    """
    assert approved.identity is not None
    if not _is_approved_link(path, approved):
        with folder_of(path.parent) as folder, folder.open_read(path.name) as reader:
            status = os.fstat(reader.fileno())
            found = (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)
            if found != approved.identity:
                raise TargetChangedError(f"許した後に中身が変わったので書きません: {path}")
            return _Read(read_bounded(reader, PROJECT_SIZE_LIMIT), None, None)
    target = resolve_link(path)
    try:
        with folder_of(target.parent) as folder, folder.open_read(target.name) as reader:
            status = os.fstat(reader.fileno())
            raw = read_bounded(reader, PROJECT_SIZE_LIMIT)
    except FileNotFoundError:
        return _Read(None, target, None)
    return _Read(raw, target, (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns))


def _copy_target(
    path: Path,
    approved: Expected,
    snapshot: Path | None,
    read: _Read,
    *,
    with_access: bool = False,
    into: tuple[Folder, str] | None = None,
) -> CopiedOut:
    """許した作品の中身を ``snapshot`` へ写す 写す物が版を確かめた物（``read``）と違えば
    :class:`TargetChangedError`

    リンクなら、版を確かめた時に解いた行き先の中身を、確かめた時の身元（``read.pointed``）と
    照らしながら写す（写す前後の身元と中身の要約
    :func:`~sashimono.core.io.atomic.copy_out_of_folder`）
    身元を渡さないと、写す間に行き先を書き換えられたとき、前後の混じった中身を写しとして
    受け取る（#650 の CodeRabbit の 7 回目の指摘） 写した後にリンクの身元と行き先も照らす
    ``with_access`` は :func:`~sashimono.core.io.atomic.copy_out_of_folder` と同じ（読める人を
    問い合わせるのは前の版で開ける写しを作る時だけ） ``into`` も同じ（押さえたフォルダの手から
    写す ``snapshot`` も ``into`` も無ければ照らして要約だけを返す）
    """
    assert approved.identity is not None
    if read.target is None:
        copied = copy_out_of_folder(
            path,
            snapshot,
            identity=approved.identity,
            limit=PROJECT_SIZE_LIMIT,
            with_access=with_access,
            into=into,
        )
        _verify_same_content(path, read, copied)
        return copied
    target = read.target
    if read.pointed is None:
        raise TargetChangedError(f"許した後にリンクの行き先が変わったので写しません: {path}")
    copied = copy_out_of_folder(
        target,
        snapshot,
        identity=read.pointed,
        limit=PROJECT_SIZE_LIMIT,
        with_access=with_access,
        into=into,
    )
    # 写している間にリンクを付け替えられていれば、許していない物の写しになる
    if not _is_approved_link(path, approved) or resolve_link(path, strict=True) != target:
        raise TargetChangedError(f"許した後にリンクが変わったので写しません: {path}")
    _verify_same_content(path, read, copied)
    return copied


def _verify_same_content(path: Path, read: _Read, copied: CopiedOut) -> None:
    """写した中身が、版を確かめた時に読んだ中身と同じか 違えば :class:`TargetChangedError`

    身元（大きさと更新時刻）だけで照らすと、版を確かめた直後に同じ大きさの別の中身へ書き換え
    られた時に見落とす 更新時刻は時計の刻み（Windows で 0.5〜16 ミリ秒）でしか進まないので、
    刻みの間の書き換えは前と同じ時刻になる（#665 Windows の CI で見落とした） 中身を読んで
    いない時（世代の控えの :func:`snapshot_of`）は、比べる物が無いので身元だけで照らす
    """
    if read.raw is not None and hashlib.sha256(read.raw).digest() != copied.digest:
        raise TargetChangedError(f"許した後に中身が変わったので写しません: {path}")


def _snapshot_of(path: Path, approved: Expected, snapshot: Path, read: _Read) -> CopiedOut:
    """前の版で開ける写しのために、許した作品（``path``）の中身を ``snapshot`` へ写す

    ``path`` がリンクなら、版を確かめた時に解いた行き先（``read.target``）の中身を写す 本体の
    保存はリンクそのものを置き換えるので、上書きで前の版から開けなくなるのは、その名前で開いて
    いた行き先の中身 行き先が別のフォルダなら、写しは持ち主だけが読み書きできる物にする
    （Windows は断る :func:`~sashimono.core.io.serialize.target_elsewhere`） 絞るかを決めるのは
    写しが要る時だけ 版を上げない上書きは、写しを作らないので断らない（#650 の 7 回目の講評）
    """
    elsewhere = read.target is not None and target_elsewhere(path, read.target)
    # ここへは版を上げて写しが要る時だけ来るので、読める人（Windows のアクセス制御）も同じ手から
    # 覚える 世代の控え（:func:`snapshot_of`）でも問い合わせると、アクセス制御を返さない所への
    # 版を上げない保存まで止まる（#646 と同じ）
    copied = _copy_target(path, approved, snapshot, read, with_access=True)
    if elsewhere:
        # 行き先のフォルダの権限（通れる人を絞る など）は、リンクの隣へ写すと効かない 写しは
        # 持ち主（自分 元を読めた人）だけが読み書きできる物にする 元の権限をそのまま付けると、
        # 元のフォルダを通れなかった人がリンクの隣の写しを読める
        copied = copied._replace(mode=LINKED_COPY.mode, access=None)
    return copied


def snapshot_of(
    path: Path,
    approved: Expected,
    snapshot: Path | None,
    *,
    into: tuple[Folder, str] | None = None,
) -> CopiedOut:
    """許した作品（``path``）の中身を ``snapshot`` へ写す 画面の手動の保存が世代の控えのために
    使う（控えの置き場へ写すので、行き先のフォルダの権限の話は無く、Windows でも断らない）

    リンクなら行き先の中身を写す 前の版で開ける写しが要るかを決めた時の行き先の身元
    （``approved.pointed`` :func:`keep_pre_upgrade_of_approved` が入れる）があれば、それと
    照らしながら写す 行き先が無ければ ``FileNotFoundError``
    ``into`` を渡すと、押さえた控えの棚の手からその名前へ写す（持ち主だけのまま 元の権限は返す
    :class:`~sashimono.core.io.atomic.CopiedOut` で渡す） ``snapshot`` も ``into`` も無ければ、
    どこにも書かずに照らして要約だけを返す（同じ中身の控えを使い回せるかを、新しく作る前に見る）
    """
    assert approved.identity is not None
    if not _is_approved_link(path, approved):
        return _copy_target(path, approved, snapshot, _Read(None, None, None), into=into)
    target = resolve_link(path)
    if approved.pointed:
        pointed = approved.pointed[-1]
        if pointed is None and not os.path.lexists(target):
            # 許した時も今も行き先が無い 控える中身が無いだけなので、行き先が変わった扱い
            # （TargetChangedError）にせず決まりどおり FileNotFoundError にする そうしないと、
            # 世代の控えを取る設定の時だけ、行き先の無いリンクへの保存が止まる 許した後に
            # 行き先が現れた時は、許していない物なので下の照らしで断る（#650 の CodeRabbit）
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), str(target))
    else:
        status = target.stat()
        pointed = (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)
    return _copy_target(path, approved, snapshot, _Read(None, target, pointed), into=into)


def _unreadable(exc: OSError) -> OSError:
    """形式を確かめるために読めなかった時に、保存を断る理由"""
    return OSError(
        exc.errno,
        tr(
            "作品の形式を確かめるために読めないので保存しません 形式が分からないと、"
            "前の版で開ける写しが要るかを決められません: {error}",
            error=exc,
        ),
    )


def _is_approved_link(path: Path, approved: Expected) -> bool:
    """``path`` が、許したときと同じ身元のリンクか"""
    try:
        status = path.lstat()
    except OSError:
        return False
    found = (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)
    return stat.S_ISLNK(status.st_mode) and found == approved.identity


def keep_pre_upgrade_of_approved(
    path: Path,
    approved: Expected,
    *,
    writing: int = FORMAT_VERSION,
    made: list[PlacedCopy] | None = None,
) -> Path | None:
    """許した作品（``path``）が書く版 ``writing`` より古い形式なら、本体を置く前に前の版で開ける
    写しを置く ``writing`` は書く作品の版（:func:`~sashimono.core.io.serialize.project_version`）

    写しの場所を返す 要らなければ ``None`` 同じ中身の写しが隣にもうあれば新しく作らず、
    その場所を返す（本体の保存が断られるたびに、作品の大きさの写しが増えない）
    許した後に作品やフォルダが変われば :class:`~sashimono.core.io.atomic.TargetChangedError`
    形式を確かめられない・写しを作れなければ ``OSError`` どれも保存を断る
    本体の保存が後で断られても写しは片付けない 今の本体と同じ中身なので残して害は無く、
    呼ぶ側が場所を知らせる（PR #638 で決めた形 画面・AI・CLI とも同じ） ただし本体の確かめで
    断った時（:class:`~sashimono.core.io.atomic.TargetChangedError`）は、呼ぶ側が ``made`` に
    覚えた新しく作った写しを取り消す（:func:`withdraw_copies`）
    写しを置く所も許した時のフォルダ（``approved.folder``）かを照らす 始めだけ照らすと、読んだ後に
    親の行き先を替えられた時、写しだけを許していないフォルダへ置く（#652 の CodeRabbit の講評）
    ``made`` は :func:`place_pre_upgrade_copy` と同じ
    """
    if approved.identity is None:
        return None
    # 許したときのフォルダと、押さえたフォルダが同じか 違えば写しにも触らない
    verify_folder(path, approved)
    verify_pinned(path.parent)
    # 版を先に照らす 使い捨ての所へ作品を丸ごと写すのは、版を上げて写しが要る時だけ 先に写すと、
    # 版を上げない上書きまで、使い捨ての所に空きが無いだけで止まる 版を上げる時は、写した中身で
    # 改めて照らす リンクなら確かめた行き先の身元（無ければ無い事）を覚え、本体を置く前に照らす
    # （:class:`Expected`）
    try:
        read = _read_approved(path, approved)
        older = read.raw is not None and older_format_in(
            read.raw, path, writing, limit=PROJECT_SIZE_LIMIT
        )
    except TargetChangedError:
        raise
    except OSError as exc:
        raise _unreadable(exc) from exc
    approved.pointed[:] = [] if read.target is None else [read.pointed]
    if not older:
        return None
    with tempfile.TemporaryDirectory(
        prefix="sashimono-before-", ignore_cleanup_errors=True
    ) as scratch:
        snapshot = Path(scratch) / path.name
        try:
            copied = _snapshot_of(path, approved, snapshot, read)
            older = checked_older_format(snapshot, writing)
        except TargetChangedError:
            raise
        except OSError as exc:
            raise _unreadable(exc) from exc
        if not older:
            return None
        copy = path.with_name(path.name + PRE_UPGRADE_SUFFIX)
        try:
            # 大きさは写した中身の物 許した身元の大きさは、リンクならリンクそのものの大きさ
            return place_pre_upgrade_copy(
                snapshot,
                path,
                copied.digest,
                snapshot.stat().st_size,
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
