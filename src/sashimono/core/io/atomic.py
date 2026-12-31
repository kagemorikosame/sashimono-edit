"""書いてから置き換える書き込みと、読んでから書き戻す所の錠

設定・プリセット・プロジェクトなど、途中で落ちても元のファイルを壊したくない物は、
隣の仮のファイルへ書き切ってから名前を付け替える その仮のファイルの名前を 1 か所で決める

Qt を使わない コア層の保存（プロジェクト・プリセット・エイリアス・退避）からも呼ぶため
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import stat
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import BinaryIO, NamedTuple, cast

from sashimono import native
from sashimono.core import userdirs
from sashimono.core.io.folder_pin import Folder, Moved, NameStatus, folder_of, mark_of
from sashimono.core.io.locks import try_hold

__all__ = [
    "STALE_WRITING_SECONDS",
    "WRITING_SUFFIX",
    "AsideRestoreError",
    "CopiedOut",
    "Expected",
    "FolderChangedError",
    "TargetChangedError",
    "copy_atomic",
    "copy_beside",
    "copy_beside_written",
    "copy_out_of_folder",
    "describe_waiting",
    "expect_now",
    "extended_acl",
    "fill_atomic",
    "find_aside",
    "find_same_copy",
    "held_for_update",
    "name_fits",
    "name_too_long",
    "restore_aside",
    "verify_folder",
    "write_atomic",
    "write_atomic_bytes",
]

#: 書きかけの仮のファイルの名前の後ろ 置き場の引き継ぎ（``core/userdirs.py``）は、
#: これで終わる物を書きかけとして移さない 名前の形を変えるときは、そちらも合わせる
WRITING_SUFFIX = ".writing"

#: 控えの写しの仮のファイルを作る、自分だけの仮のフォルダの名前の後ろ（Linux と macOS）
#: 仮のファイルの名前の ``.writing`` と入れ替えるので、名前の長さは変わらない
#: （:func:`sashimono.native.safe_io_create_private`）
SHELTER_SUFFIX = ".private"

#: 書き手ごとの印の形（``uuid4`` の頭 8 桁）
_MARK = re.compile(r"[0-9a-f]{8}")

#: 置き換えの途中で退けた物の名前の印のうち、保存の順を表す形（``s`` と 7 桁の番号）
#: 印の長さは書き手ごとの印と同じ 8 字にして、名前の長さの見積もり（:data:`_SCRATCH_TAIL`）を
#: 変えない ``s`` は 16 進に無い字なので、前の版が付けた乱数の印と取り違えない
_ASIDE_ORDER = re.compile(r"s([0-9]{7})")

#: 保存の順の番号の上限（7 桁）
_ASIDE_ORDER_LIMIT = 10**7

#: ファイルの名前の長さの上限（Windows は UTF-16 の 255 字 Linux などは 255 バイト）
_NAME_MAX = 255


def name_fits(name: str) -> bool:
    """ファイルの名前 ``name`` が名前の長さの上限（:data:`_NAME_MAX`）に収まるか

    Windows は UTF-16 の字数、ほかの OS は UTF-8 のバイト数で数える Windows でバイトで数えると、
    収まる日本語の名前まで長すぎると見る
    """
    if sys.platform == "win32":
        return len(name.encode("utf-16-le")) // 2 <= _NAME_MAX
    return len(name.encode("utf-8")) <= _NAME_MAX


#: 名前が長すぎる時に Windows が返す失敗（ERROR_FILENAME_EXCED_RANGE）
_ERROR_FILENAME_EXCED_RANGE = 206


def name_too_long(error: OSError) -> bool:
    """``error`` が名前の長さの上限を越えた失敗か（ファイルシステムの上限が 255 より短い所）"""
    return (
        error.errno == errno.ENAMETOOLONG
        or getattr(error, "winerror", None) == _ERROR_FILENAME_EXCED_RANGE
    )


#: 仮のファイルの名前で、元の名前の頭の後ろに足す長さ（``.<印 8 桁>.writing``）
_SCRATCH_TAIL = len(".") + 8 + len(WRITING_SUFFIX)

#: 落ちた書き手が残した仮のファイルを片付けるまでの古さ（秒）
#: 書いている最中の物は書くたびに更新時刻が進むので、これより古いのは持ち主がもういない
#: 短くすると、遅いドライブで大きなプロジェクトを書いている別の窓の仮のファイルを消してしまう
STALE_WRITING_SECONDS = 60 * 60

#: 置き換えが「使用中」で断られたときに試し直す長さ（秒） 相手の置き換えは一瞬で終わる
#: 長くすると、本当に開いたままのファイル（エディタで掴んでいる など）で保存が長く止まる
_REPLACE_WAIT = 1.0

#: 大きな物を写すときに 1 度に読む長さ 手元に動画を丸ごと抱えないように
_COPY_CHUNK = 1 << 20

#: 錠を待つ長さ（秒） 読んで書き戻すのは一瞬で終わるので、これだけ待っても取れないのは
#: 持ち主が止まっているとき 保存を長く止めない
_LOCK_WAIT = 2.0


def write_atomic(
    path: Path, text: str, *, durable: bool = False, expect: Expected | None = None
) -> OSError | None:
    """``path`` へ ``text`` を UTF-8 で書く 書き終えるまで元のファイルは無傷で残る

    仮のファイルの名前に書き手ごとの印を混ぜる（``<名前>.<印>.writing``） 同じ名前だと、
    2 つの窓が同時に同じファイルを書いたときに、片方が相手の書きかけを上書きしたり、
    相手が先に置き換えて仮のファイルが消え、もう片方の置き換えが落ちたりする
    名前の上限に近い長い名前は、頭を切って収める（:func:`_scratch_head`）

    書くか置き換えるのに失敗したら、仮のファイルを片付けてから上げ直す 片付けないと、
    印が書き手ごとに違うので、落ちるたびに書きかけが積もる

    ``durable`` を真にすると、名前を付ける前にディスクへ書き切る（fsync） 電源が切れても
    中身の無いファイルに置き換わらない 付けた後にフォルダも書き切り、名前ごと消えないようにする
    作り直せない物（プロジェクト）だけに使う
    数十秒おきの退避や設定まで待たせると、遅いドライブで編集が引っかかる

    フォルダを書き切れなかった時は投げずに、その理由を返す（``expect`` があれば
    :attr:`Expected.unsynced` にも入れる） 名前はもう置いてあるので、投げると呼ぶ側が保存できな
    かったと見て、同じ編集をもう 1 度重ねるか、置いた作品の場所と錠を戻してしまう（#666 の
    CodeRabbit） 呼ぶ側は「保存したが書き切りを確かめられなかった」と知らせる 書き切れた時と
    ``durable`` が偽の時は ``None``

    改行は ``\\n`` のまま書く OS ごとに書く物が変わらないように
    """
    return _write(path, text.encode("utf-8"), durable=durable, expect=expect)


def write_atomic_bytes(
    path: Path, data: bytes, *, durable: bool = False, expect: Expected | None = None
) -> None:
    """:func:`write_atomic` のバイト列の版 絵（PNG）のように文字ではない物を書く

    仮のファイルの名前・片付け・置き換えの決まりは :func:`write_atomic` と同じ 見本の絵
    （``ui/library_thumbnails.py``）が使う
    """
    _write(path, data, durable=durable, expect=expect)


def copy_atomic(
    source: Path,
    path: Path,
    *,
    durable: bool = False,
    expect: Expected | None = None,
    keep_stat: bool = False,
    origin: CopiedOut | None = None,
) -> os.stat_result:
    """``source`` の中身を ``path`` へ写す 書き終えるまで元のファイルは無傷で残る

    仮のファイルの名前・片付け・置き換えの決まりは :func:`write_atomic` と同じ 大きな物
    （書き出した動画）を手元へ読み込まずに少しずつ写す 書いた仮のファイルの身元
    （:func:`os.fstat`）を返す 置き換えた後に、名前の先が自分の書いた物かを照らすため

    ``keep_stat`` を真にすると、時刻と権限（Windows は時刻だけ）を ``source`` に合わせてから
    名前を付ける 合わせるのは開いた仮のファイルの記述子で、名前は通さない 名前で合わせると、
    押さえたフォルダ（#610）を差し替えられたとき、差し替えた先の同じ名前の物の時刻と権限を
    変える 返す身元は合わせた後の物
    ``origin`` を渡すと、権限は ``source`` ではなく元の作品の物（:func:`placed_mode`）にする
    使い捨ての写し（:func:`copy_out_of_folder`）は自分で読めるよう持ち主の読み書きを足してあるので、
    元の作品の権限は呼ぶ側が覚えて渡す（#639）
    ``keep_stat`` のときは、仮のファイルを持ち主だけが読み書きできる権限で作り、書き終えてから
    権限を付ける 普通の権限で作って後から絞ると、書いている間に開いた人は絞った後も読める
    Windows は権限の代わりに、元の作品のアクセス制御（``CopiedOut.access``）を持たせて仮の
    ファイルを作る（:func:`sashimono.native.safe_io_create` #646 と同じ） 持たせられなければ
    ``OSError``
    """
    source = Path(source)
    with source.open("rb") as reader:
        status = os.fstat(reader.fileno())
        # ``origin`` が無ければ ``source`` 自身を元の作品として :func:`placed_mode` の決まりを
        # 通す 数字の権限をそのまま付けると、持ち主やグループの違う写しで、元を読めなかった人が
        # 写しなら読める（画面と CLI の .bak PR #640 の CodeRabbit の指摘）
        like = origin or CopiedOut(
            b"",
            status.st_mode,
            status.st_uid,
            status.st_gid,
            native.safe_io_read_access(reader.fileno()) if keep_stat else None,
        )
        written, _unsynced = _fill(
            Path(path),
            lambda handle: shutil.copyfileobj(reader, handle, _COPY_CHUNK),
            durable,
            expect,
            _stat_like(status, like) if keep_stat else None,
            private=keep_stat,
            access=like.access if keep_stat else None,
        )
        # 写しと書き出しは、フォルダを書き切れなくても置けた物として返す（``expect`` があれば
        # :attr:`Expected.unsynced` に入る） 書き切りは本体の保存より前に無かった守りで、写しの
        # 名前を書き切れないだけで本体の保存まで止めない
        return written


def placed_mode(origin: CopiedOut, placed: os.stat_result) -> int:
    """元の作品（``origin``）の控えとして置いた物（``placed``）へ付ける権限

    持ち主とグループが元と同じなら元の権限のまま 違うなら持ち主の読み書きだけにする 元の権限の
    グループとほかの人の分を、持ち主やグループの違う物へそのまま付けると、元の作品を読めなかった
    人（元のグループの外の人や、置いた先のグループの人）が控えなら読める（#639 PR #640 の
    CodeRabbit の指摘） 持ち主は自分で、元を読めた人なので、読み書きを足しても広げない
    元が ACL で読める人を決めていれば（``origin.extended``）、持ち主の分だけにする ACL を持つ
    ファイルの数字のグループの欄は ACL の上限（mask）で、グループそのものの許しではない ACL を
    持たない写しへ同じ数字を付けると、元では ACL で外されていたグループの人が写しを読める
    （Linux #652 の CodeRabbit の講評） macOS の ACL は断る許しも持てるので同じく絞る
    """
    mode = stat.S_IMODE(origin.mode)
    if origin.extended or (placed.st_uid, placed.st_gid) != (origin.uid, origin.gid):
        mode = (mode & stat.S_IRWXU) | stat.S_IRUSR | stat.S_IWUSR
    return mode


def extended_acl(reader: BinaryIO) -> bool:
    """開いた元の作品が、権限の数字の外の許し（Linux と macOS の ACL）を持つか Windows は偽

    Windows はアクセス制御そのもの（``CopiedOut.access``）を写すので、ここでは見ない
    """
    if sys.platform == "win32":
        return False
    return native.safe_io_has_acl(reader.fileno())


def _extended_or_unknown(reader: BinaryIO) -> bool:
    """:func:`extended_acl` 判らなければ真（写しを持ち主だけにする側）"""
    try:
        return extended_acl(reader)
    except OSError:
        return True


def _stat_like(
    status: os.stat_result, origin: CopiedOut | None = None
) -> Callable[[BinaryIO], None]:
    """開いた仮のファイルの権限と時刻を ``status`` に合わせる関数（:func:`copy_atomic`）

    ``origin`` を渡すと権限だけは :func:`placed_mode` にする
    """

    def finish(handle: BinaryIO) -> None:
        chosen = (
            status.st_mode if origin is None else placed_mode(origin, os.fstat(handle.fileno()))
        )
        native.safe_io_set_stat(handle.fileno(), chosen, status.st_atime_ns, status.st_mtime_ns)

    return finish


class _HashingWriter:
    """書いた中身の hash を取りながら書く ``limit`` を超えたら止めて ``OSError``（EFBIG）"""

    def __init__(self, writer: BinaryIO, limit: int | None) -> None:
        self._writer = writer
        self._limit = limit
        self._written = 0
        self.digest = hashlib.sha256()

    @property
    def written(self) -> int:
        """書いた大きさ"""
        return self._written

    def write(self, data: bytes) -> int:
        self._written += len(data)
        if self._limit is not None and self._written > self._limit:
            raise OSError(errno.EFBIG, f"上限（{self._limit >> 20} MB）を超えたので写しません")
        self.digest.update(data)
        return self._writer.write(data)


class _Discard:
    """書いた物を捨てる書き先 写さずに照らして要約だけを取る時（:func:`copy_out_of_folder`）"""

    def write(self, data: bytes) -> int:
        return len(data)

    def flush(self) -> None:
        return None


class CopiedOut(NamedTuple):
    """:func:`copy_out_of_folder` が写した物の覚え"""

    #: 写した中身の sha256
    digest: bytes
    #: 元の権限（``st_mode``） 使い捨ての写しには持ち主の読み書きを足すので、写しから置く物
    #: （前の版で開ける写しと世代の控え）へは、これを改めて付ける（:func:`placed_mode`）
    mode: int
    #: 元の持ち主とグループ 置いた物と違えば、元の権限を広げて付けない
    uid: int = 0
    gid: int = 0
    #: 元のアクセス制御（Windows だけ :func:`sashimono.native.safe_io_read_access`） Windows の
    #: 写しは置く所のフォルダから読み書きの許しを受け継ぐので、元の作品が自分だけ読めるよう
    #: 絞っていても、写しは親の広い読み取りで読める 前の版で開ける写しへは、これを写す
    access: bytes | None = None
    #: 元が権限の数字の外の許し（Linux の POSIX ACL・macOS の拡張の ACL）を持つか
    #: （:func:`extended_acl`） 持てば写しは持ち主の分だけにする（:func:`placed_mode`）
    extended: bool = False
    #: 写した大きさと、写しへ付けた更新時刻（元の物） 中身を読み戻せない置き場（Windows で書く
    #: 許しだけがある棚）で、置く前に写した物かを照らす（:func:`copy_out_of_folder` の ``into``）
    size: int | None = None
    written_ns: int | None = None


def copy_out_of_folder(
    source: Path,
    destination: Path | None,
    *,
    identity: tuple[int, int, int, int] | None = None,
    limit: int | None = None,
    with_access: bool = False,
    into: tuple[Folder, str] | None = None,
) -> CopiedOut:
    """``source`` を、そのフォルダの手から開いて ``destination`` へ新しく写す 時刻も合わせる

    押さえたフォルダの中の物を、押さえた手から読む 名前で読むと、Linux と macOS では
    押さえている間にフォルダを差し替えられたとき、差し替えた先の同じ名前の物を読む
    （許した前の作品の代わりに別の中身で控えを作る PR #638 の CodeRabbit の指摘）
    ``destination`` は呼ぶ側だけの場所（使い捨てのフォルダ）に置く 既にあれば ``FileExistsError``
    ``identity`` を渡すと、開いた物の身元（:class:`Expected` の形）が違えば写さずに
    :class:`TargetChangedError` 人が許した物と同じ物だけを写す 写した中身の sha256 と元の
    権限を返す（:class:`CopiedOut`）

    ``limit`` を渡すと、許したときの大きさが上限を超えていれば写す前に、写す間に超えたら
    そこで止めて ``OSError``（EFBIG） 作品と名乗る巨大なファイルを丸ごと写して、使い捨ての
    所を埋めない（PR #638 の CodeRabbit の指摘）

    守れる範囲 写している間の書き換えは、写し終えた後の身元（大きさ・更新時刻を含む）と、
    写した中身と読み直した中身の hash で見る 同じ実体を書け、照らす属性まで同じ値に戻せ、
    1 度目の読みの間だけ中身を変えて 2 度目の前に戻す書き手は守る対象の外（その相手は控えを
    使わずとも本体を書き換えられる 全体の線引きは docs/development.md の「守る範囲」）

    ``into``（押さえたフォルダと名前）を渡すと ``destination`` の代わりにそこへ、フォルダの手を
    基準に作って写す（画面の手の保存が世代の控えの棚へ直に写す） 名前で開くと、押さえた後に
    棚の場所を差し替えられたとき、照らしも片付けもしない別のフォルダへ作品を書き残す（#653 の
    CodeRabbit） そこへ写した物は持ち主だけの 0600 のまま、時刻だけ合わせる 元の権限は返す
    :class:`CopiedOut` の ``mode`` で渡し、置く側が照らし終えてから 1 度だけ付ける 写した所で
    元の権限を付けると、照らしている間と途中で止まって残った物を、元を読めなかった人が読める
    （#653 の CodeRabbit） ``destination`` も ``into`` も無ければ、どこにも書かずに照らして
    要約だけを返す（新しく写す前に、同じ中身の控えを使い回せるかを見る）
    """
    source = Path(source)
    if limit is not None and identity is not None and identity[2] > limit:
        raise OSError(errno.EFBIG, f"上限（{limit >> 20} MB）を超えるので写しません", str(source))
    with folder_of(source.parent) as folder, folder.open_read(source.name) as reader:
        status = os.fstat(reader.fileno())
        found = (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)
        if identity is not None and found != identity:
            raise TargetChangedError(f"許した後に中身が変わったので写しません: {source}")
        # 写しかけを残さない 上限や書き換えで断ったときに、途中までの写しが使い捨ての所を埋める
        # 作ったのは自分（新しく作った ``xb``）なので消してよい
        made = False
        try:
            opened: contextlib.AbstractContextManager[BinaryIO]
            if into is not None:
                # 押さえたフォルダの手から、持ち主だけが読み書きできて、フォルダの許しを受け継が
                # ない形で作る 受け継ぐと、照らす前の中身を棚を読める人が読める（#653 の承認の
                # 講評 :meth:`~sashimono.core.io.folder_pin.Folder.create_unshared`）
                opened = into[0].create_unshared(into[1], into[1] + SHELTER_SUFFIX)
                made = True
            elif destination is not None:
                # 持ち主だけが読み書きできる権限で作る（書き終えてから権限を付ける）
                number = os.open(
                    destination,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                    0o600,
                )
                made = True
                if sys.platform != "win32":
                    # umask が持ち主の読みを落とす（0444 など）と 0200 で作られ、写した後に自分で
                    # 読めない 使い捨ての所の中なので持ち主の読み書きに整える（広げない）
                    os.fchmod(number, 0o600)
                opened = os.fdopen(number, "wb")
            else:
                opened = contextlib.nullcontext(cast(BinaryIO, _Discard()))
            with opened as writer:
                copied = _HashingWriter(writer, limit)
                shutil.copyfileobj(reader, copied, _COPY_CHUNK)
                writer.flush()
                # 写している間に、開いた物が書き換えられていないかを写し終えた後にも照らす 開いた
                # 直後だけ照らすと、その場で書き換えた別の版を写して許した物の控えにする 大きさと
                # 更新時刻を同じに保つ書き換えもあるので、読み直した中身の hash とも比べる
                # （PR #638 の CodeRabbit の指摘）
                if identity is not None:
                    after = os.fstat(reader.fileno())
                    if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != identity:
                        # 身元が違えば読み直すまでもない 読み直すと、伸ばされた物を全部読む
                        raise TargetChangedError(
                            f"写している間に中身が変わったので写しません: {source}"
                        )
                    # 読み直すのは許した大きさと、伸びたかを見る 1 バイトまで 一度に読むと、大きな
                    # 物で丸ごと手元に抱える 写すときと同じ大きさずつ読む
                    reader.seek(0)
                    again = hashlib.sha256()
                    left = identity[2] + 1
                    while left > 0 and (chunk := reader.read(min(_COPY_CHUNK, left))):
                        again.update(chunk)
                        left -= len(chunk)
                    if again.digest() != copied.digest.digest():
                        raise TargetChangedError(
                            f"写している間に中身が変わったので写しません: {source}"
                        )
                # 権限も元に合わせる 合わせないと既定の権限（umask 022 なら 0644）になり、
                # 控えへ写したときに、元の作品を読めなかった人も前の中身を読める
                # （PR #638 の CodeRabbit） 開いた記述子へ合わせる（:func:`copy_atomic` の
                # keep_stat と同じ Windows は時刻だけ）
                # ただし持ち主の読み書きは必ず足す 写しは呼ぶ側だけの使い捨ての所にあり、続けて
                # 形式を確かめ、そこから控えを置くために自分で開き直す ほかの人の作品をグループの
                # 権限で読めても、持ち主の読み取りの無い権限（0040 など）をそのまま付けると開き
                # 直せず、画面の保存は通るのに AI の保存だけ断る（#639） 足すのは持ち主の分だけ
                # なので、ほかの人に読める範囲は広げない 元の権限は返し、置くときに改めて付ける
                # 棚へ直に写す物（``into``）は 0600 のまま時刻だけ（置く側が照らしてから付ける）
                if into is not None:
                    native.safe_io_set_stat(
                        writer.fileno(), 0o600, status.st_atime_ns, status.st_mtime_ns
                    )
                elif destination is not None:
                    native.safe_io_set_stat(
                        writer.fileno(),
                        status.st_mode | stat.S_IRUSR | stat.S_IWUSR,
                        status.st_atime_ns,
                        status.st_mtime_ns,
                    )
        except BaseException:
            if made and into is not None:
                # 片付けも押さえたフォルダの手から（名前で消すと差し替えた先の物を消す）
                with contextlib.suppress(OSError):
                    into[0].unlink(into[1])
            elif made and destination is not None:
                Path(destination).unlink(missing_ok=True)
            raise
        # 読んだのと同じ手から元のアクセス制御も覚える（名前で読み直すと、別の物の許しを写す）
        # 覚えるのは前の版で開ける写しを作る時だけ（``with_access``） 世代の控えのたびに
        # 問い合わせると、アクセス制御を返さない所への版を上げない保存まで止まる
        access = native.safe_io_read_access(reader.fileno()) if with_access else None
        # 権限の数字の外の許し（POSIX の ACL）は、世代の控えでも同じ手から見る 見ないと ACL で
        # グループの人を外していた作品の控えに、数字のグループの欄（ACL の上限）がそのまま付き、
        # 元を読めなかった人が控えを読める（#650 の承認の講評） 問い合わせに失敗して判らない時は、
        # 持ち主だけにする側（持つと見る）へ倒す 控えのために保存を止めない
        extended = _extended_or_unknown(reader)
    return CopiedOut(
        copied.digest.digest(),
        status.st_mode,
        status.st_uid,
        status.st_gid,
        access,
        extended,
        copied.written,
        status.st_mtime_ns,
    )


def fill_atomic(
    path: Path,
    fill: Callable[[BinaryIO], object],
    *,
    durable: bool = False,
    expect: Expected | None = None,
    before_placing: Callable[[], object] | None = None,
) -> os.stat_result:
    """新しく作った仮のファイルを ``fill`` で埋めてから ``path`` の名前を付ける

    仮のファイルの名前・片付け・置き換えの決まりは :func:`write_atomic` と同じ 持ち出し用の
    パッケージ（#423）のように、手元に丸ごと抱えられない大きな物を少しずつ書くのに使う
    ``fill`` が投げたら仮のファイルを片付けて上げ直す（前のファイルは無傷で残る）
    ``before_placing`` は書き終えて同期した後、名前を付ける直前に呼ぶ 投げれば同じく片付けて
    上げ直す 同期には時間がかかるので、``fill`` の最後で確かめると、同期の間に変わった事を
    見落とす（#654 の CodeRabbit） それでも名前を付けるまでの短い間は残り、不可分には守れない
    書いた仮のファイルの身元を返す（:func:`copy_atomic` と同じ）
    """
    written, _unsynced = _fill(Path(path), fill, durable, expect, before_placing=before_placing)
    return written


#: 置き換えた前のファイルを残す世代の既定 画面の設定のバックアップの世代数の既定と同じ
KEPT_GENERATIONS = 20


@dataclass(frozen=True, slots=True)
class Expected:
    """書く先が、確かめたときのままかを照らすための覚え（#327）

    ``identity`` は確かめたときの身元（装置・番号・大きさ・更新時刻） 無かったなら ``None``
    人が許した後、書き終えて名前を付けるまでに、同じ名前が現れたり中身が変わったりすると、
    許していない物を置き換える :func:`expect_now` で作り、書く関数の ``expect`` に渡す
    """

    identity: tuple[int, int, int, int] | None
    #: 置き換えた前のファイルを残す世代の数（同じ書く先ごと） 照らす身元ではないので比べない
    #: 書く側（画面の設定を持つホスト）が、バックアップの世代数
    #: （``Preferences.backup_generations``）を入れる
    keep: int = field(default=KEPT_GENERATIONS, compare=False)
    #: 置き換えた前のファイルを残した場所（書いた後に足す） 呼んだ側が AI と人に知らせる
    kept: list[Path] = field(default_factory=list, compare=False)
    #: 世代の数を超えたのに片付けられずに残っている前のファイル（書いた後に入れる 古い順）
    #: 誰かが開いている物と、開いている人を確かめられない OS（macOS）の物、消す途中で残った
    #: 隠れた名前 黙って溜めないよう、呼んだ側が AI と人に知らせ、要らなければ消してもらう
    #: :func:`describe_waiting` が知らせる文を作る
    waiting: list[Path] = field(default_factory=list, compare=False)
    #: 片付けのために並べられなかったフォルダ（書けて辿れるが読めないフォルダなど） 残りが
    #: 無いのと区別する 区別しないと、溜まっているかもしれないのに何も知らせない
    #: 凍った dataclass なので、書いた後に中身を入れ替えられる入れ物にしてある
    unlisted: list[Path] = field(default_factory=list, compare=False)
    #: 確かめたときの書く先のフォルダの身元（装置・番号 :meth:`Folder.identity`） 分からなければ
    #: ``None`` 書くときに押さえたフォルダと比べる（:func:`verify_folder`） 許した後に作品の
    #: フォルダや書き出し先のリンクの先を変えられると、書く直前に場所を解決し直したときに別の
    #: フォルダを押さえる そこに同じ名前が無ければ、人が許していない場所へ新しく作る
    #: （PR #638 の CodeRabbit の指摘） 照らす身元は ``identity`` だけなので比べない
    folder: tuple[int, int] | None = field(default=None, compare=False)
    #: 残したが、アプリが残した物として覚えられなかった前のファイル（覚えの置き場が読めない・
    #: 書けない） 片付けで消さないので、呼んだ側が知らせる（:func:`describe_waiting` #639）
    unremembered: list[Path] = field(default_factory=list, compare=False)
    #: 書く先がリンクのとき、前の版で開ける写しが要るかを決めた時の指す先の身元（装置・番号・
    #: 大きさ・更新時刻 :mod:`sashimono.core.io.pre_upgrade` が入れる） 置き換える前に指す先も
    #: 照らす 照らさないと、写しが要らないと見た後に指す先が古い形式へ替わっても写し無しで
    #: 置き、写した後に替わっても写しと最後に開いた作品が食い違う 照らす身元ではないので比べない
    #: 指す先が無かった時は ``None`` を入れ、置く前に指す先が現れていれば断る
    pointed: list[tuple[int, int, int, int] | None] = field(default_factory=list, compare=False)
    #: 置き換えた前のファイルを隣に残すか 偽なら、照らして置き換えた後に退けた物を消す（画面の
    #: 承認の無い保存 前の作品の控えは控えの置き場に取るので、隣に ``.before-`` を増やさない）
    #: 照らす所（身元・指す先）は残すときと同じ 照らす身元ではないので比べない
    keep_aside: bool = field(default=True, compare=False)
    #: 名前を置いた後にフォルダを書き切れなかった理由（書いた後に入れる） 置き換えは済んでいる
    #: 呼んだ側は保存できた物として扱い、書き切りを確かめられなかった事を知らせる
    #: （:func:`write_atomic`） 入っている時は古い世代を片付けていない
    unsynced: list[OSError] = field(default_factory=list, compare=False)


class TargetChangedError(FileExistsError):
    """書く先が、確かめたときから変わった（名前が現れた・中身が変わった） 何も置いていない"""


class FolderChangedError(TargetChangedError):
    """書く先のフォルダが、確かめたときのフォルダから別のフォルダへ変わった 何も置いていない

    名前が埋まっていた（:class:`TargetChangedError`）のとは分ける 写しを置く所は、名前が
    埋まっていれば次の名前を試すが、フォルダが替わったなら、どの名前にも置かずに断る
    """


class PlacingError(OSError):
    """許した前のファイルを退けた後、新しいファイルを付けられなかった

    文には、前のファイルを元の名前へ戻せたか、戻せずに残した名前を入れる
    """


class AsideRestoreError(OSError):
    """元の名前が空で退けた物が残っているのに、戻せなかった（または探せなかった）

    戻せないまま進めると、元の名前が無い物として新しい作品を書き、退けた前の作品が名前の無いまま
    残る（PR #565 の CodeRabbit の指摘） 呼ぶ側は書くのも読むのも止める 文には退けた物の場所を入れる
    """


def expect_now(path: Path) -> Expected:
    """``path`` の今の身元と、そのフォルダの身元を覚える

    リンクは辿らない（リンクそのものを書く先と見る）
    """
    path = Path(path)
    folder: tuple[int, int] | None
    try:
        with folder_of(path.parent) as opened:
            folder = opened.identity()
    except OSError:
        # フォルダが無い・開けない 書くときも同じく書けないので、ここでは覚えないだけにする
        folder = None
    try:
        status = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return Expected(None, folder=folder)
    return Expected(
        (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns), folder=folder
    )


def verify_folder(path: Path, expect: Expected) -> None:
    """``path`` を書くフォルダ（押さえていれば押さえた物）が、許したときのフォルダかを照らす

    違えば :class:`TargetChangedError` 許したときのフォルダを覚えていなければ何もしない
    書く前（控えを取る前も）に呼ぶ
    """
    if expect.folder is None:
        return
    with folder_of(Path(path).parent) as folder:
        _verify_folder_of(folder, path, expect)


def _pointed_now(link: Path) -> tuple[int, int, int, int] | None:
    """リンク（``link``）の今の指す先の身元 辿れなければ ``None``

    退けたリンクは同じフォルダの中で名前を変えただけなので、相対の指す先も同じ物を指す
    """
    try:
        status = link.stat()
    except OSError:
        return None
    return (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)


def _verify_folder_of(folder: Folder, path: Path, expect: Expected) -> None:
    if expect.folder is not None and folder.identity() != expect.folder:
        raise FolderChangedError(
            f"書く先のフォルダが許した後に別のフォルダへ変わったので書きません: {path}"
        )


def _write(
    path: Path, data: bytes, *, durable: bool, expect: Expected | None = None
) -> OSError | None:
    _written, unsynced = _fill(Path(path), lambda handle: handle.write(data), durable, expect)
    return unsynced


def _fill(
    path: Path,
    fill: Callable[[BinaryIO], object],
    durable: bool,
    expect: Expected | None = None,
    finish: Callable[[BinaryIO], object] | None = None,
    *,
    private: bool = False,
    access: bytes | None = None,
    before_placing: Callable[[], object] | None = None,
) -> tuple[os.stat_result, OSError | None]:
    """仮のファイルを新しく作って ``fill`` で中身を入れ、``path`` の名前を付ける

    返すのは（書いた仮のファイルの身元, フォルダを書き切れなかった理由） ``durable`` なら
    名前を付けた直後にフォルダを書き切る 書き切れなくても名前は置いてあるので投げない
    （:func:`write_atomic`）
    身元は置いた後の、書いた物その物から取る（置いた後に同じ名前を替えられても、替えた物の
    身元を自分の物と取り違えない #662） Linux と macOS は名前を付け終えた後に書いた手の写し
    から取る（改名で属性を変えた時刻が進むので、置いた後の印
    :func:`~sashimono.core.io.folder_pin.mark_of` と合わせる） Windows は開いたまま改名
    できないので、置いた後に名前で見て、ファイルの番号が書いた手の物と同じ時だけその身元を
    使う 消したばかりの名前（15 秒以内）へ置くと、NTFS のトンネリングで作った時刻が前の物の
    値へ替わり、閉じる前の身元とは印が合わない（#667 の CodeRabbit の指摘） 番号は 128 ビットで
    使い回しの数を含むので、同じ番号なら書いた物 違えば閉じる前の身元のまま返す

    ``before_placing`` は閉じて同期した後、名前を付ける直前に呼ぶ（:func:`fill_atomic`）

    ``finish`` は書き終えた仮のファイル（開いたまま）を受け取る（時刻を合わせる など）
    ``private`` が真なら、仮のファイルを持ち主だけが読み書きできる権限で作る（:func:`copy_atomic`）
    ``access`` を渡すと（Windows）、仮のファイルをそのアクセス制御を持たせて作る 作った後に
    絞ると、絞る前に開かれたハンドルで後から書いた中身まで読める（許しは開く時に決まる）
    書いた後に呼ぶので、閉じるときに残りを書いて時刻が進むことは無い

    ``expect`` を渡すと、名前を付ける所で書く先が覚えたときのままかを照らす
    無かった名前は置き換えない付け方で付け（後から現れていれば付けずに断る）、あった名前は
    覚えた身元のままかを付ける直前に照らす どちらも違えば :class:`TargetChangedError`
    """
    temporary = path.with_name(f"{_scratch_head(path.name)}.{uuid.uuid4().hex[:8]}{WRITING_SUFFIX}")
    # 作る・名前を付ける・片付けるは、書く先のフォルダの手を通す（#610） 押さえたフォルダ
    # （:func:`~sashimono.core.io.folder_pin.pin_folder`）の中なら押さえた手が渡り、Linux と
    # macOS でも、押さえている間に差し替えられた先へは書かない
    with folder_of(path.parent) as folder:
        if expect is not None:
            _verify_folder_of(folder, path, expect)
        # 仮のファイルは必ず新しく作る 同じ名前の物が先に置かれていたら、その中身へは
        # 書かずに断る 開いて上書きすると、置かれていたのが元の素材へのハードリンクだったとき
        # 元の素材の中身を書き換える 断った名前は自分の物ではないので片付けない
        handle = folder.create(
            temporary.name, private=private, access=access, shelter=_shelter_for(temporary.name)
        )
        # Linux と macOS は、名前を付け終えた後の身元を書いた手から取るため、手の写しを持つ
        view: int | None = None
        try:
            with handle:
                if private:
                    _refuse_extra_acl(handle)
                fill(handle)
                handle.flush()
                if finish is not None:
                    finish(handle)
                if durable:
                    os.fsync(handle.fileno())
                written = os.fstat(handle.fileno())
                if sys.platform != "win32":
                    view = os.dup(handle.fileno())
            if before_placing is not None:
                before_placing()
            sync = partial(_sync_name, folder) if durable else None
            unsynced: OSError | None = None
            moved: Moved | None
            if expect is None:
                moved = _replace(temporary, path)
                unsynced = sync() if sync is not None else None
            elif expect.identity is None:
                moved = _place_new(temporary, path)
                unsynced = sync() if sync is not None else None
            else:
                unsynced, moved = _replace_expected(temporary, path, expect, sync=sync)
            if unsynced is not None and expect is not None:
                expect.unsynced.append(unsynced)
            if view is not None:
                written = os.fstat(view)
            elif sys.platform == "win32":
                written = _placed_status(path, written, moved)
        except BaseException:
            # 後片付けの失敗で元の理由を隠さない
            with contextlib.suppress(OSError):
                folder.unlink(temporary.name)
            raise
        finally:
            if view is not None:
                os.close(view)
        # 成功を返す前に、書いたフォルダがまだ ``path`` の場所にあるかを照らす Linux と macOS では
        # 書いている間にフォルダを移されると、開いた手を基準に書いた物は移した先に入る 照らさずに
        # 返すと、``path`` に新しい中身が無いのに保存済みになる（PR #638 の CodeRabbit の指摘）
        folder.verify()
        _sweep_stale(path)
    return written, unsynced


def _placed_status(
    path: Path, written: os.stat_result, moved: Moved | None = None
) -> os.stat_result:
    """置いた ``path`` の身元を名前で見て、書いた手の物（``written``）と同じなら返す

    Windows で、置いた後の作った時刻（トンネリングで替わりうる）を印に使うため（:func:`_fill`）
    見られない・違う物なら ``written`` のまま返す（印が合わず消さない安全な側）
    ``moved`` は名前を付けた時の改名の身元 分かれば、置いた物の印を丸ごと照らす FAT と exFAT は
    改名で番号が変わるうえ、消した物の番号をすぐ次の物が使うので、番号だけでは決められない（#663）
    """
    try:
        found = path.stat(follow_symlinks=False)
    except OSError:
        return written
    if moved is not None and moved.before == (written.st_dev, written.st_ino):
        return found if mark_of(found) == moved.after else written
    if (found.st_dev, found.st_ino) != (written.st_dev, written.st_ino):
        return written
    return found


def _sync_name(folder: Folder) -> OSError | None:
    """置いた名前をフォルダごと書き切る 書き切れなければその理由を返す

    中身だけ書き切っても、フォルダを書き切らないと電源断で名前ごと消えうる（#646 の子）
    """
    try:
        folder.sync()
    except OSError as exc:
        return exc
    return None


def _shelter_for(scratch: str) -> str:
    """仮のファイル ``scratch`` を作る自分だけの仮のフォルダの名前（``.writing`` を入れ替える）"""
    return scratch.removesuffix(WRITING_SUFFIX) + SHELTER_SUFFIX


def _refuse_extra_acl(handle: BinaryIO) -> None:
    """作った控えの写しが、権限の数字の外の許し（ACL）を持てば、中身を書く前に断る

    写しを読める人と書ける人は権限の数字（元の作品から決める :func:`placed_mode`）だけで決める
    置き場に受け継がせる ACL（macOS の継承の許し・Linux の既定の ACL）があると、置き場へじかに
    作った写しは作った時からそれを持ち、外す前に開かれた手は後から書く中身を読める（#652 の
    CodeRabbit の講評） そこで写しは、ACL を外した自分だけの仮のフォルダの中で作ってから置き場へ
    移す（:meth:`~sashimono.core.io.folder_pin.Folder.create` の ``shelter``） ここはその後の
    照らしで、それでも持っていれば写しを作らずに断る 元の作品が持つ ACL は写さない（写しの方が
    狭くなりうるが、広くはならない） Windows は作る時に元のアクセス制御を持たせる
    （:func:`sashimono.native.safe_io_create`）ので、ここでは何もしない
    """
    if sys.platform == "win32":
        return
    if native.safe_io_has_acl(handle.fileno()):
        raise OSError(errno.EPERM, "置き場から受け継いだ許しが写しに付いたので写しを作りません")


#: 置き換える前のファイルを退ける名前の後ろ 書きかけ（``.writing``）と分けるのは、古い
#: 書きかけの片付け（:func:`_sweep_stale`）で消させないため 戻せずに残した物は人が見て決める
ASIDE_SUFFIX = ".replaced"


def _replace_expected(
    temporary: Path,
    path: Path,
    expect: Expected,
    *,
    sync: Callable[[], OSError | None] | None = None,
) -> tuple[OSError | None, Moved | None]:
    """許した前のファイル（``expect``）だけを、新しいファイルで置き換える

    照らしてから置き換えるまでを別の操作にすると、その間に別のアプリが置いたファイルを
    上書きする（照らした物と置き換えた物が違う） そこで次の順に行い、どの間に割り込まれても
    相手のファイルを潰さない

    1. 書く先を、置き換えない改名で自分だけが知る名前へ退ける 退けた物は自分の物になる
    2. 退けた物の身元を照らす 違えば、退けた物を置き換えない改名で元の名前へ戻して断る
    3. 新しいファイルを、置き換えない付け方（:func:`_place_new`）で元の名前に付ける
       その間に名前が現れていれば付けずに、退けた物を戻そうとして断る
    4. 退けた物は消さずに、同じフォルダの決まった名前で残す（:func:`_keep_beside`）
       消すと、別のアプリが消す共有を許して開いたまま書いていた更新ごと失う

    戻せない（元の名前がもう別の物で埋まっている）ときは、退けた物を消さずに残し、その名前を
    断りの文に入れる 黙って消すと、人が許していない形で前のファイルが失われる
    ``ReplaceFileW`` は置き換える物の身元を照らせず、照らしと置き換えの間の割り込みは
    同じく防げないので使わない

    ``sync`` は名前を付けた直後にフォルダを書き切る所（:func:`_sync_name`） 書き切れなかった
    理由を返す 書き切れなかった時は古い世代を片付けない 名前が電源断で消えうる保存のために、
    戻り先の古い世代を先に消さない（#666 の CodeRabbit）
    新しいファイルに名前を付けた改名の身元も返す（:func:`_placed_status`）
    """
    try:
        aside, taken = _set_aside(path)
    except FileNotFoundError as exc:
        raise TargetChangedError(
            f"書く先が許した後に消えたので、何も置きませんでした: {path}"
        ) from exc
    # 退けてから付け終えるまでのどこで失敗しても（照らせない・ウイルス対策や権限で付けられない
    # など）、退けた物を元の名前へ戻そうとする 戻せなければ残した名前を断りの文に入れる
    # 捕まえ損ねると、元の名前が消えたまま退けた名前だけが残り、人はどこにあるか分からない
    known = None if expect.identity is None else expect.identity[:2]
    # 改名の前の番号が許した番号と違えば、別の物に替えられている 替えた物が改名の後に許した番号を
    # 引き継ぐ事がある（FAT の番号はフォルダの中の場所）ので、後の番号は見ずに断る
    swapped = known is not None and taken is not None and taken.before != known
    if known is not None and taken is not None:
        # FAT と exFAT は改名で番号が変わる 退けたのが許した物なら、変わった後の番号で照らす
        # 大きさと更新時刻は許した時の値のまま照らすので、中身が書き換わっていれば断る
        known = taken.follow(known)
    try:
        if swapped or _expect_in(aside).identity != _with_number(expect.identity, known):
            raise TargetChangedError(
                f"書く先が許した後に変わったので、前のファイルを残しました: {path}"
            )
        if expect.pointed and _pointed_now(aside) != expect.pointed[-1]:
            raise TargetChangedError(
                f"リンクの指す先が写しを決めた後に変わったので、前のファイルを残しました: {path}"
            )
        placed = _place_new(temporary, path)
    except TargetChangedError as exc:
        raise TargetChangedError(f"{exc}{_put_back(aside, path)}") from exc
    except OSError as exc:
        raise PlacingError(f"{exc}{_put_back(aside, path)}") from exc
    except BaseException:
        # 中断など 戻すだけ試して、元の理由のまま上げる
        _put_back(aside, path)
        raise
    unsynced = sync() if sync is not None else None
    # 名前を書き切れたかを確かめられなかった時は、隣に残さない設定でも退けた前の物を残す 消すと、
    # 控えを取らない設定や控えを作れなかった時に、知らせを見てもう 1 度保存する前に電源が切れると、
    # 直前の版がどこにも残らない（#666 の CodeRabbit の 2 回目の講評） 残し方は隣に残す時と同じ
    if not expect.keep_aside and unsynced is None:
        # 置き換えは済んだ 退けた物は、照らさずに置き換えていた前と同じく残さない 消せなければ
        # 退けた名前のまま残し、呼ぶ側が知らせられるよう覚える
        try:
            with folder_of(path.parent) as folder:
                folder.unlink(aside.name)
        except OSError:
            expect.kept.append(aside)
        return unsynced, placed
    try:
        kept, renamed = _keep_beside(aside, path)
    except Exception:
        # 新しいファイルは付け終えている 退けた物は退けた名前のまま残っているので、それを伝える
        kept, renamed = aside, None
    if known is not None and renamed is not None:
        known = renamed.follow(known)
    # 退けた物の身元は照らした身元と同じ（上の照らし） 残す名前へ改名して番号が変わる所（FAT）では
    # 変わった後の番号を覚える 前の番号のままだと、自分が残した物と分からず片付けられない
    # 覚えられなかった物は片付けで消さないので、溜まりうることを知らせる
    if kept != aside and known is not None and not _remember_kept(path, kept.name, *known):
        expect.unremembered.append(kept)
    expect.kept.append(kept)
    # 今回退けた物は、この後に世代の控え・.bak・CLI の kept が使う 時計が巻き戻って古い名前に
    # 見えても、この回の片付けにはかけない（PR #640 の CodeRabbit の指摘）
    if unsynced is not None:
        return unsynced, placed
    waiting = _tidy_kept(path, max(1, expect.keep), spare=kept.name)
    expect.unlisted[:] = [path.parent] if waiting is None else []
    expect.waiting[:] = waiting or []
    return None, placed


def _with_number(
    identity: tuple[int, int, int, int] | None, number: tuple[int, int] | None
) -> tuple[int, int, int, int] | None:
    """``identity`` の装置と番号だけを ``number`` に替えた物"""
    if identity is None or number is None:
        return identity
    return (*number, identity[2], identity[3])


#: 置き換えた前のファイルを残す名前の形 ``<元の名前の頭>.before-<時刻><元の後ろ>``
#: 元と同じ後ろ（.mp4 .sme など）にして、人が見つけてそのまま開けるようにする
_BEFORE = "{stem}.before-{stamp}{suffix}"
_BEFORE_STAMP = re.compile(r"\d{8}-\d{6}-\d{6}-\d{3}")
#: 前の版で開ける写しを ``.bak`` 以外に置く名前の形 ``<元の名前の頭>.pre-upgrade-<時刻><元の後ろ>``
#: 残した前のファイル（``.before-``）と分けるのは、世代の片付け（:func:`_tidy_kept`）にかけない
#: ため 同じ形にすると、今の形式での上書きを続けるうちに世代として片付き、次の保存は本体が
#: もう今の形式なので写しを作り直さず、前の版で開ける最後の写しを失う（PR #638 の CodeRabbit の
#: 指摘） 頭は残した前のファイルと同じ決まりで切る（:func:`_kept_parts` 名前は短いので収まる）
_PRE_UPGRADE = "{stem}.pre-upgrade-{stamp}{suffix}"


#: アプリが残した前のファイルの覚え（状態の置き場の下） 世代の片付けは、ここに書いた物だけ消す
#: 名前の形だけで選ぶと、利用者が自分で置いた同じ形の名前のファイルが一番古い候補になったとき
#: 消える（#639） ファイルに印（拡張属性）を付ける形にしないのは、使えないファイルシステムが
#: ある（FAT・exFAT・ネットワークの共有など）ため
_KEPT_RECORD = Path("kept") / "files.json"

#: 覚える数の上限 利用者が手で消した物の覚えは、同じフォルダを片付けるときにしか落とせないので、
#: 上限が無いと二度と書かないフォルダの分が溜まり続ける 古い物から忘れる 忘れた物は消さずに
#: 世代を超えた分として知らせる（:func:`describe_waiting`）ので、失う物は無い
_KEPT_RECORD_LIMIT = 4096


def _kept_record() -> Path:
    return userdirs.state_root() / _KEPT_RECORD


def _load_kept_text(record: Path) -> str | None:
    """覚えのファイルの中身 無ければ ``None`` 読めなければ ``OSError``"""
    try:
        return record.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _read_kept_record(record: Path) -> list[dict[str, object]] | None:
    """覚えを読む 無ければ空 読めない・壊れているときは ``None``

    無いのと読めないのを分ける 読めないのを空と読むと、覚えを足す所が、前の覚えを今回の
    1 件だけで上書きし、読めるようになっても前の覚えは戻らない（PR #640 の CodeRabbit の
    指摘） 片付けの側はどちらでも消さない側に倒れる
    UTF-8 として読めない物（UnicodeDecodeError は ValueError）も読めない側にする 覚えは任意の
    物で、漏らすと本体を置いた後の保存済みの印や書き出しの終わりの知らせまで止める（PR #640 の
    CodeRabbit の指摘）
    """
    try:
        text = _load_kept_text(record)
    except (OSError, ValueError):
        return None
    if text is None:
        return []
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, list):
        return None
    return [
        entry
        for entry in files
        if isinstance(entry, dict)
        and isinstance(entry.get("name"), str)
        and all(
            type(entry.get(key)) is int
            for key in ("folder_device", "folder_inode", "device", "inode")
        )
    ]


def _update_kept_record(change: Callable[[list[dict[str, object]]], bool]) -> bool:
    """覚えを読んで ``change`` で直し、直したら書き戻す 書けたか、直す要が無ければ真

    書けなくても保存は止めない（偽を返し、呼ぶ側が知らせる） 覚えのために、いまの作業の保存を
    失わない 窓が 2 つあっても互いの覚えを消さないよう、読んで書き戻すまでを錠で 1 人にする
    覚えが読めないときは書かない（:func:`_read_kept_record`）
    """
    record = _kept_record()
    try:
        record.parent.mkdir(parents=True, exist_ok=True)
        with held_for_update(record.with_name(record.name + ".lock")):
            files = _read_kept_record(record)
            if files is None:
                return False
            if change(files):
                text = json.dumps({"version": 1, "files": files[-_KEPT_RECORD_LIMIT:]})
                write_atomic(record, text)
    except (OSError, ValueError):
        return False
    return True


def _folder_identity(path: Path) -> tuple[int, int] | None:
    """``path`` のフォルダの身元（装置・番号） 分からなければ ``None``"""
    try:
        with folder_of(path.parent) as folder:
            return folder.identity()
    except OSError:
        return None


def _remember_kept(path: Path, name: str, device: int, inode: int) -> bool:
    """``path`` の残した前のファイル ``name`` を、アプリが作った物として覚える 覚えられたら真

    フォルダの身元と名前に加えて、ファイルの身元（装置と番号）も覚える 片付けの後に利用者が同じ
    名前で置いた別の物を、名前だけで覚えのある物と取り違えないため フォルダは場所の文字では
    なく身元で覚える 保存の間にフォルダを移し、同じ場所を別のフォルダが引き継いだとき、前の覚えを
    根拠にそのフォルダの利用者のファイルを消さないため（PR #640 の CodeRabbit の指摘） 場所の
    文字（``place``）は人が覚えを読むときのためだけに残す
    """
    place = _folder_identity(path)
    if place is None:
        return False
    entry: dict[str, object] = {
        "place": str(path.parent),
        "folder_device": place[0],
        "folder_inode": place[1],
        "name": name,
        "device": device,
        "inode": inode,
    }

    def add(files: list[dict[str, object]]) -> bool:
        files.append(entry)
        return True

    return _update_kept_record(add)


def _recorded_kept() -> set[tuple[object, object, str, object, object]]:
    """覚えている残した前のファイル（フォルダの装置・番号・名前・装置・番号） 読めなければ空

    フォルダも照らす 別のフォルダに同じ名前で同じ実体を指すハードリンクがあると、名前と身元
    だけでは、そちらの覚えを根拠に利用者のリンクを消す（PR #640 の CodeRabbit の指摘）
    """
    return {
        (
            entry["folder_device"],
            entry["folder_inode"],
            str(entry["name"]),
            entry["device"],
            entry["inode"],
        )
        for entry in _read_kept_record(_kept_record()) or []
    }


def _present_names(names: Iterable[str]) -> set[str]:
    """フォルダにある名前に、消す途中の隠れた名前の元の名前も足す

    別の窓が消している最中の物は、元の名前が一時的に無い その間に同じフォルダを片付けると、
    覚えを落としてしまい、消すのが止まって元の名前へ戻っても、二度と片付けられない（PR #640 の
    CodeRabbit の指摘）
    """
    present = set(names)
    for name in list(present):
        found = _STRANDED.fullmatch(name)
        if found is not None:
            present.add(found["original"])
    return present


def _forget_kept(
    path: Path, place: tuple[int, int], listed: set[str], seen: dict[str, NameStatus]
) -> None:
    """``path`` のフォルダ（身元 ``place``）の覚えのうち、もう当てはまらない物を忘れる

    落とすのは、名前が無い物と、名前はあるが今の身元（装置・番号）が覚えたときと違う物 名前だけ
    見ると、利用者が同じ名前に別のファイルを置き直したとき古い覚えが残り、後でその番号が使い
    回されると、覚えを根拠に利用者のファイルを消す（PR #640 の Copilot と CodeRabbit の指摘）
    違うと分かった時点で落とせば、後で番号が合っても覚えは無い

    ``listed`` と ``seen`` は錠の前に並べた名前と、そのうち残した名前の形の物の身元 落とすかは
    錠を取った後に並べ直して決める 錠の前の一覧で落とすと、並べた後に別の窓が残して覚えた新しい
    世代の覚えまで落とす（PR #640 の CodeRabbit の指摘） 錠の前の一覧は、錠を取るまでもないかを
    見るのにだけ使う 並べ直したフォルダが ``place`` でなければ（移された）落とさない
    """

    def ours(entry: dict[str, object]) -> bool:
        return (entry["folder_device"], entry["folder_inode"]) == place

    def differs(entry: dict[str, object], status: NameStatus) -> bool:
        return (status.device, status.inode) != (entry["device"], entry["inode"])

    # 落とす物が無ければ錠も取らない 保存のたびに錠を待たせない ``seen`` は普通のファイル
    # だけなので、この書く先の残した名前の形なのに ``seen`` に無い物（ディレクトリやリンクに
    # 置き換わった物・消す途中の物）も錠を取って確かめる 見落とすと、その覚えが残り続ける
    # （PR #640 の CodeRabbit の指摘）
    before = _present_names(listed)

    def suspect(entry: dict[str, object]) -> bool:
        name = str(entry["name"])
        if name not in before:
            return True
        if _kept_stamp(path, name) is None:
            return False
        return name not in seen or differs(entry, seen[name])

    if not any(ours(entry) and suspect(entry) for entry in _read_kept_record(_kept_record()) or []):
        return

    def drop(files: list[dict[str, object]]) -> bool:
        try:
            with folder_of(path.parent) as opened:
                if opened.identity() != place:
                    return False
                names = opened.names()
                # 別の窓が消している途中の物は、隠れた名前の身元で照らす（:func:`_present_names`）
                hidden = {
                    found["original"]: name
                    for name in names
                    if (found := _STRANDED.fullmatch(name)) is not None
                }
                present = set(names)
                left: list[dict[str, object]] = []
                for entry in files:
                    if not ours(entry):
                        left.append(entry)
                        continue
                    name = str(entry["name"])
                    current = name if name in present else hidden.get(name)
                    if current is None:
                        continue
                    try:
                        status = opened.stat(current)
                    except FileNotFoundError:
                        continue
                    # 普通のファイルでなくなった物（ディレクトリ・リンク）の覚えも落とす
                    if status.regular and not differs(entry, status):
                        left.append(entry)
        except OSError:
            return False
        if len(left) == len(files):
            return False
        files[:] = left
        return True

    _update_kept_record(drop)


def _keep_beside(aside: Path, path: Path) -> tuple[Path, Moved | None]:
    """退けた前のファイルを、消さずに同じフォルダの決まった名前で残す 残した場所と改名の身元を返す

    消さないのは、別のアプリが消す共有（FILE_SHARE_DELETE）を許して書く先を開いたまま
    書いていると、改名した後も同じ実体へ書き続けられ、照らした後の更新ごと消してしまうため
    改名は同じ実体を動かすだけなので、その更新もここに残る 同じフォルダにするのは、別の
    ドライブへ動かすと写して消すことになり、同じく消してしまうから

    溜まり続けないよう、呼ぶ側が同じ書く先の物を ``keep`` 本に保つ（:func:`_tidy_kept`）
    残す名前へ付けられなければ、退けた名前のまま残して返す
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    stem, suffix = _kept_parts(path)
    # 連番は桁をそろえて必ず付ける（recovery の控えと同じ） 付けない物と付けた物、1 桁と 2 桁が
    # 混ざると、名前の順（片付けが古い順と見なす順）と作った順が食い違い、新しい方を消す
    # 時計の刻み（Windows で約 15ms）で同じ時刻が続くのはふつうに起こる
    # 空いた番号を使い直さない 片付けで古い 000 が消えた後に新しい物へ 000 を付けると、
    # 新しい物が一番古く見えて次に消される 同じ時刻の物の一番大きい番号の次から付ける
    for number in range(_next_number(path, stamp), 1000):
        name = _BEFORE.format(stem=stem, stamp=f"{stamp}-{number:03d}", suffix=suffix)
        try:
            moved = _rename_new(aside, path.with_name(name))
        except FileExistsError:
            continue
        except OSError:
            return aside, None
        return path.with_name(name), moved
    return aside, None


def copy_beside(
    source: Path,
    path: Path,
    *,
    origin: CopiedOut | None = None,
    durable: bool = False,
    folder: tuple[int, int] | None = None,
) -> Path:
    """``source`` の写しを ``path`` の隣に新しく置く 置いた場所を返す

    書いた手の身元も要る時は :func:`copy_beside_written`
    """
    placed, _written = copy_beside_written(
        source, path, origin=origin, durable=durable, folder=folder
    )
    return placed


def copy_beside_written(
    source: Path,
    path: Path,
    *,
    origin: CopiedOut | None = None,
    durable: bool = False,
    folder: tuple[int, int] | None = None,
) -> tuple[Path, os.stat_result]:
    """``source`` の写しを、``path`` の隣に前の版で開ける写しの名前の形で新しく置く

    名前は ``<名前の頭>.pre-upgrade-<時刻>-<連番><元の後ろ>``（:data:`_PRE_UPGRADE`） 連番の
    決まりは :func:`_keep_beside` と同じ 置き換えない付け方で、空いている名前にだけ置く
    世代の片付けにはかけない（人が消すまで残る） 置いた場所を返す 時刻と権限は ``source`` に
    合わせる ``origin`` を渡すと権限は元の作品の物にする（:func:`copy_atomic`） ``durable`` も
    :func:`copy_atomic` と同じ ``folder`` を渡すと、置く所がその身元のフォルダかを照らし、違えば
    置かずに :class:`FolderChangedError`（:attr:`Expected.folder` と同じ）
    置いた場所と一緒に、書いた手の身元（:func:`copy_atomic`）を返す 取り消す時に同じ物かを
    照らす印を、置いた後に名前で引き直さずに作るため（#662）
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    stem, suffix = _kept_parts(path)
    for number in range(_next_number(path, stamp, kind="pre-upgrade"), 1000):
        name = _PRE_UPGRADE.format(stem=stem, stamp=f"{stamp}-{number:03d}", suffix=suffix)
        target = path.with_name(name)
        try:
            written = copy_atomic(
                source,
                target,
                durable=durable,
                keep_stat=True,
                expect=Expected(None, folder=folder),
                origin=origin,
            )
        except FolderChangedError:
            raise
        except TargetChangedError:
            continue
        return target, written
    raise FileExistsError(errno.EEXIST, "写しを置く名前が空いていません", str(path))


def find_same_copy(
    path: Path,
    names: list[str],
    digest: bytes,
    size: int,
    origin: CopiedOut | None = None,
    *,
    durable: bool = False,
    folder: tuple[int, int] | None = None,
) -> Path | None:
    """``path`` の隣で、中身が ``digest``（sha256）と同じ写しを探す 無ければ ``None``

    見るのは ``names`` と、前の版で開ける写しの名前の形（:func:`copy_beside`）の物 押さえた
    手から開いて比べる 同じ写しを何度も置くと、保存が断られるたびに作品の大きさの写しが増える
    ``origin`` を渡すと、新しく作る写し（元の作品 ``origin`` の権限やアクセス制御）と比べて、
    読める人や書ける人が違う物は使い回さない（:func:`_no_wider` #646 と同じ） 保存する人には
    読めても、前の版で戻す人には読めない写しを使い回すと、新しい写しを作らずに本体を上げ、戻す
    人は元の作品も写しも開けない 広すぎる物を使い回すと、元を書き換えられない人が写しを書き換える
    ``durable`` なら、使い回す前にその写しを書き切る（:func:`_flush_found`） 書き切れない物は
    使い回さない 前の版の書き手は写しを書き切らずに名前を付けていたので、同じ中身の写しでも
    ディスクに無い事がある 書き切らずに本体を上げると、直後に電源が落ちた時に前の版で開ける
    物が残らない（#652 の CodeRabbit の指摘）
    ``folder`` を渡すと、開いたフォルダがその身元の時だけ探す（違えば ``None`` 置く所が断る）
    """
    stem, suffix = _kept_parts(path)
    shape = re.compile(
        re.escape(f"{stem}.pre-upgrade-") + _BEFORE_STAMP.pattern + re.escape(suffix), re.DOTALL
    )
    try:
        with folder_of(path.parent) as opened:
            if folder is not None and opened.identity() != folder:
                return None
            listed = opened.names()
            copies = sorted(name for name in listed if shape.fullmatch(name))
            for name in [*names, *copies]:
                if name not in listed:
                    continue
                try:
                    found = opened.stat(name)
                    if not found.regular or found.size != size:
                        continue
                    with opened.open_read(name) as reader:
                        if origin is not None and not _no_wider(reader, origin):
                            continue
                        seen = hashlib.sha256()
                        left = size + 1
                        while left > 0 and (chunk := reader.read(min(_COPY_CHUNK, left))):
                            seen.update(chunk)
                            left -= len(chunk)
                        if seen.digest() != digest:
                            continue
                        # 確かめた手を閉じずに書き切り、名前がまだその実体を指すかを照らす 名前で
                        # 開き直すと、確かめた後に名前を別の普通のファイルへ替えられた時に、中身も
                        # 権限も確かめていない物を前の版の写しとして案内する（#652 の CodeRabbit の
                        # 講評）
                        if durable and not _flush_found(opened, name, reader):
                            continue
                        if not _still_named(opened, name, reader):
                            continue
                except OSError:
                    continue
                return path.with_name(name)
    except OSError:
        return None
    return None


def _no_wider(reader: BinaryIO, origin: CopiedOut) -> bool:
    """開いた写し（``reader``）を読める人と書ける人が、元の作品 ``origin`` から新しく作る写しと
    同じ範囲か（広くも狭くもないか）

    Linux と macOS は、持ち主が自分で、グループが元の作品と同じで、権限が新しく作る時に付ける物
    （:func:`placed_mode`）と同じ物だけ 持ち主が別の人なら、その人は権限を変えて書き換えられる
    グループは候補の物ではなく、新しく作る写しの物（元の作品のグループ）を基準にする 候補の
    グループで決めると、別のグループの候補へは持ち主だけの権限を求めるので、持ち主だけの写しを
    「正しい」と見て使い回し、元のグループの人が前の版で戻す時に読めない（PR #646 の CodeRabbit
    の指摘） 狭い権限も同じ理由で使い回さない
    Windows は、持ち主が今の利用者（新しく作る物の持ち主になりうる SID
    :func:`sashimono.native.safe_io_current_owners`）で、元の作品のアクセス制御と同じ許しの並び
    （親から受け継いだ印は見ない 写しには明示の許しとして写る :func:`_access_entries`）の物だけ
    持ち主は並びに関わらず許しを書き換えられるので、別の人の写しを使い回すと後から広げられる
    元が誰でも何でもできる（NULL DACL）か、アクセス制御を持たない所（FAT など）なら、新しく作る
    写しは置き場の DACL を受け継ぐ（:func:`sashimono.native.safe_io_create` に ``access`` を
    渡さない） 使い回すのは、同じく持たない物か、置き場から受け継いだ許しだけの物
    （:func:`_inherited_only` 持ち主も今の利用者） 狭い明示の DACL の写し（作った人だけが読める
    など）は使い回さない（PR #646 の CodeRabbit の講評） 受け継いだ物まで断ると、作った写しを
    次の試しで自分で断り、保存が断られるたびに別の名前の写しが増える（同じ PR の講評）
    """
    found = os.fstat(reader.fileno())
    # mypy が Windows に無い os.geteuid を断らないよう、sys.platform で分ける
    if sys.platform == "win32":
        access = native.safe_io_read_access(reader.fileno())
        if origin.access is None:
            # 狭い DACL の写し（作った人だけが読めるなど）を使い回すと、元を読めた別の人が前の版へ
            # 戻す時にその写しを開けない 新しく作る写しは置き場から受け継ぐので、受け継いだ許し
            # だけの物は新しく作るのと同じ（PR #646 の講評）
            if access is None:
                return True
            return _inherited_only(access) and _owner_of(access) in native.safe_io_current_owners()
        wanted = _access_entries(origin.access)
        if access is None or wanted is None or _access_entries(access) != wanted:
            return False
        return _owner_of(access) in native.safe_io_current_owners()
    if found.st_uid != os.geteuid() or found.st_gid != origin.gid:
        return False
    # 権限の数字の外の許し（macOS の拡張の ACL・Linux の POSIX ACL）は数字では見えず、持ち主だけの
    # 権限でも別の人に書かせうる 新しく作る写しには付けないので、付いている物は使い回さない
    # （#652 の CodeRabbit の講評）
    if native.safe_io_has_acl(reader.fileno()):
        return False
    return stat.S_IMODE(found.st_mode) == placed_mode(origin, found)


def _flush_found(folder: Folder, name: str, reader: BinaryIO) -> bool:
    """使い回す写し（確かめた手 ``reader``）の中身をディスクへ書き切る 書き切れたら真

    Linux と macOS は確かめた読む手のまま書き切る Windows は書き込みの手でしか書き切れない
    （FlushFileBuffers）ので書く手を開くが、開いた物が確かめた手と同じ実体（身元）の時だけ
    書き切る 読むだけの印や許しで書く手を開けなければ偽で、呼ぶ側は新しく書き切った写しを作る
    中身は書かない（開くだけでは時刻も中身も変わらない）
    """
    try:
        if sys.platform != "win32":
            os.fsync(reader.fileno())
            return True
        checked = os.fstat(reader.fileno())
        handle = os.open(folder.path / name, os.O_WRONLY | getattr(os, "O_BINARY", 0))
    except OSError:
        return False
    try:
        opened = os.fstat(handle)
        if (opened.st_dev, opened.st_ino) != (checked.st_dev, checked.st_ino):
            return False
        os.fsync(handle)
    except OSError:
        return False
    finally:
        os.close(handle)
    return True


def _still_named(folder: Folder, name: str, reader: BinaryIO) -> bool:
    """名前 ``name`` が、まだ確かめた手 ``reader`` の実体（リンクでない普通のファイル）を指すか"""
    try:
        checked = os.fstat(reader.fileno())
        now = (folder.path / name).stat(follow_symlinks=False)
    except OSError:
        return False
    return stat.S_ISREG(now.st_mode) and (now.st_dev, now.st_ino) == (
        checked.st_dev,
        checked.st_ino,
    )


def _owner_of(descriptor: bytes) -> bytes | None:
    """自己相対のセキュリティ記述子（Windows）から持ち主の SID を取り出す 無ければ ``None``"""
    if len(descriptor) < 20:
        return None
    offset = int.from_bytes(descriptor[4:8], "little")
    if offset == 0 or offset + 8 > len(descriptor):
        return None
    # SID の長さは、下位の権限の数（2 バイト目）から決まる
    length = 8 + 4 * descriptor[offset + 1]
    if offset + length > len(descriptor):
        return None
    return descriptor[offset : offset + length]


#: 許しの印のうち、親から受け継いだ事を表す物（INHERITED_ACE） 元の作品の許しは親から受け継いで
#: いても、写しには受け継がない明示の許しとして写る（:func:`sashimono.native.safe_io_create`）
_INHERITED_ACE = 0x10
#: 記述子の印 DACL を親から受け継がない（``SE_DACL_PROTECTED``）
_DACL_PROTECTED = 0x1000


def _inherited_only(descriptor: bytes) -> bool:
    """自己相対のセキュリティ記述子（Windows）の DACL が、置き場から受け継いだ許しだけか

    受け継がない印（``SE_DACL_PROTECTED``）が無く、許しが 1 つ以上あってどれも受け継いだ印
    （``INHERITED_ACE``）を持つ物 ``access`` を渡さずに新しく作った写しはこの形になる
    明示の許しを 1 つでも持つ物（``icacls /grant`` で足した・絞った物）は違うと見る
    """
    if len(descriptor) < 20:
        return False
    control = int.from_bytes(descriptor[2:4], "little")
    offset = int.from_bytes(descriptor[16:20], "little")
    if not control & 0x4 or control & _DACL_PROTECTED or offset == 0:
        return False
    if offset + 8 > len(descriptor):
        return False
    count = int.from_bytes(descriptor[offset + 4 : offset + 6], "little")
    position = offset + 8
    for _ in range(count):
        if position + 4 > len(descriptor):
            return False
        length = int.from_bytes(descriptor[position + 2 : position + 4], "little")
        if length < 4 or not descriptor[position + 1] & _INHERITED_ACE:
            return False
        position += length
    return count > 0


def _access_entries(descriptor: bytes) -> list[tuple[int, int, bytes]] | None:
    """自己相対のセキュリティ記述子（Windows）から、DACL の許しの並びを取り出す

    並びは許しの種類・印（受け継いだ印は除く）・中身（権利と SID） 読めない形や DACL の無い
    記述子は ``None`` 同じ並びなら、読める人と書ける人は同じ
    """
    if len(descriptor) < 20:
        return None
    control = int.from_bytes(descriptor[2:4], "little")
    offset = int.from_bytes(descriptor[16:20], "little")
    # DACL が無い（SE_DACL_PRESENT が無い）物は、誰でも何でもできる
    if not control & 0x4 or offset == 0 or offset + 8 > len(descriptor):
        return None
    count = int.from_bytes(descriptor[offset + 4 : offset + 6], "little")
    position = offset + 8
    entries: list[tuple[int, int, bytes]] = []
    for _ in range(count):
        if position + 4 > len(descriptor):
            return None
        kind, flags = descriptor[position], descriptor[position + 1]
        length = int.from_bytes(descriptor[position + 2 : position + 4], "little")
        if length < 4 or position + length > len(descriptor):
            return None
        entries.append(
            (kind, flags & ~_INHERITED_ACE, descriptor[position + 4 : position + length])
        )
        position += length
    return entries


def _next_number(path: Path, stamp: str, *, kind: str = "before") -> int:
    """同じ時刻で残した物（``kind`` は名前の形 ``before`` か ``pre-upgrade``）の、一番大きい
    連番の次 無ければ 0
    """
    stem, suffix = _kept_parts(path)
    head = f"{stem}.{kind}-{stamp}-"
    numbers = [-1]
    try:
        with folder_of(path.parent) as folder:
            names = folder.names()
        for name in names:
            if name.startswith(head) and name.endswith(suffix):
                digits = name[len(head) : len(name) - len(suffix)]
                if len(digits) == 3 and digits.isdigit():
                    numbers.append(int(digits))
    except OSError:
        pass
    return max(numbers) + 1


def _tidy_kept(path: Path, keep: int, *, spare: str | None = None) -> list[Path] | None:
    """同じ書く先の、残した前のファイルを古い物から 1 本だけ消して ``keep`` 本に近づける

    1 回で消すのは 1 本まで（バックアップの世代の入れ替えと同じ決まり 設定を減らしても、保存の
    たびにまとめて消さない） 消せずに残っている物（``keep`` 本を超えた分と、下の隠れた名前）を
    古い順に返す 呼ぶ側が知らせる フォルダを並べられなければ ``None``（残りが無いのと分ける）
    ``spare`` の名前（この保存で退けたばかりの物）は消さない

    消す途中で落ちて残った隠れた名前（Linux の ``.<残した名前>.<印>.deleting``）は消さずに、
    置き換えない改名で元の残した名前へ戻す 隠れた名前のままでは、消すと決めた物か、照らして
    違ったので戻すはずだった物（別のアプリが付け替えた物・誰かが開いた物）かを見分けられない
    戻した物は普通の残した物として、次の片付けで改めて開いている人を確かめてから消す
    戻せなければ（元の名前が埋まっている）消さずに知らせる 形は残した名前の形（時刻・3 桁の
    連番・元の後ろ）と印まで丸ごと照らす 似た名前の人のファイルは触らない
    名前を短くする前の形（元の名前の頭をそのまま使った物）も同じ書く先の物として数える
    （:func:`_kept_stamp`） 古い順は名前ではなく時刻で並べる
    消すのは、アプリが残したときに覚えた物（:func:`_remember_kept` 名前と身元）だけ 名前の形が
    同じでも覚えの無い物（利用者が自分で置いた物・前の版が残した物・覚えられなかった物）は
    消さずに、世代を超えた分として知らせる（#639） 数には入れる 入れないと、前の版が残した物が
    知らされないまま溜まる
    守る範囲 並べた物と開いた物の身元を照らすまで 前の版で開ける写しを片付けたときに残る物の
    限りは docs/development.md の「守る範囲」
    """
    left: list[str] = []
    restored: set[str] = set()
    try:
        with folder_of(path.parent) as folder:
            names = folder.names()
            # 覚えはフォルダの身元で照らす（:func:`_remember_kept`） 分からなければ何も消さない
            try:
                place: tuple[int, int] | None = folder.identity()
            except OSError:
                place = None
            for name in sorted(names):
                found = _STRANDED.fullmatch(name)
                if (
                    found is None
                    or _kept_stamp(path, found["original"]) is None
                    or not _is_file_in(folder, name)
                ):
                    continue
                try:
                    folder.rename(name, found["original"], replace=False)
                except OSError:
                    left.append(name)
                else:
                    restored.add(found["original"])
            seen = {
                name: status
                for name in {*names, *restored}
                if _kept_stamp(path, name) is not None
                and (status := _file_status_in(folder, name)) is not None
            }
    except OSError:
        return None
    kept = _by_stamp(path, seen)
    # ``spare``（この保存で退けたばかりの物）は消さず、残りとしても知らせない
    over = [name for name in kept[: max(0, len(kept) - keep)] if name != spare]
    present = {*names, *restored}
    recorded = _recorded_kept() if place is not None else set()
    # 戻したばかりの物はこの回では消さない 消すかは次の片付けで改めて決める
    # 覚えの無い物も消さない（上の docstring）
    candidate = next(
        (
            name
            for name in over
            if name not in restored
            and (*(place or (-1, -1)), name, seen[name].device, seen[name].inode) in recorded
        ),
        None,
    )
    # 消すのは、並べたときに見た物と同じ物だけ（開いた物の身元を Rust が照らす）
    if candidate is not None and _delete_if_unheld(path.parent / candidate, seen[candidate]):
        over.remove(candidate)
        present.discard(candidate)
    # 消した物と、利用者が手で消した物の覚えを落とす 残すと覚えが溜まり、後で同じ名前と身元を
    # 持つ別の物（番号が使い回された物）を、アプリの物と取り違えうる 同じフォルダのほかの作品の
    # 覚えは落とさないよう、フォルダに今ある名前すべてと比べる
    # （並べ直すのは錠の後 :func:`_forget_kept`）
    if place is not None:
        _forget_kept(path, place, present, seen)
    return [path.parent / name for name in (*left, *over)]


def describe_waiting(expect: Expected) -> str:
    """片付けられずに残っている前のファイルを知らせる文 無ければ空

    黙って溜めると、置き換えるたびに作品や動画の大きさのファイルが増え続ける 開いている人を
    確かめられないまま消すと、開いて書いている相手の更新を失うので、人に見て消してもらう
    フォルダを並べられずに確かめられなかったときも、無いとは言わずにそう伝える
    """
    # 並べられなかった知らせで早く戻らない 覚えられなかった知らせ（unremembered）が落ちる
    # （PR #640 の CodeRabbit の指摘）
    notes: list[str] = []
    if expect.unlisted:
        notes.append(
            "置き換える前のファイルを片付けるためにフォルダを並べられませんでした 古い物が"
            "溜まっているかもしれません フォルダを見て、要らない物を消してください: "
            f"{expect.unlisted[0]}"
        )
    if expect.waiting:
        notes.append(
            f"置き換える前のファイルが世代の数を超えて {len(expect.waiting)} 本残っています"
            " 開いているアプリがあるか、この OS では開いている人を確かめられないか、このアプリが"
            "残したと確かめられない物なので片付けていません 要らなければ"
            f"消してください 一番古い物: {expect.waiting[0]}"
        )
    if expect.unremembered:
        # 覚えの置き場が読めない・書けないと、残した物を片付けられないまま溜まる 黙らない
        notes.append(
            "置き換える前のファイルを、このアプリが残した物として覚えられませんでした（覚えの"
            f"置き場 {_kept_record()} を読み書きできません） 片付けないので、要らなければ"
            f"消してください: {expect.unremembered[0]}"
        )
    return " ".join(notes)


#: Linux で消す途中の隠れた名前の後ろ（``native/src/safe_io.rs`` の ``remove_under_lease``）
_DELETING_SUFFIX = ".deleting"

#: 消す途中で残った隠れた名前の形（``.<残した名前>.<印>.deleting``）
_STRANDED = re.compile(r"\.(?P<original>.+)\.[0-9a-f]+" + re.escape(_DELETING_SUFFIX), re.DOTALL)


def _expect_in(path: Path) -> Expected:
    """:func:`expect_now` を、書く先のフォルダの手を通して行う（押さえたフォルダの中を見る）"""
    with folder_of(path.parent) as folder:
        try:
            found = folder.stat(path.name)
        except FileNotFoundError:
            return Expected(None)
    return Expected((found.device, found.inode, found.size, found.mtime_ns))


def _delete_if_unheld(path: Path, expected: NameStatus) -> bool:
    """誰も開いていないときだけ消す 消せたら真

    残した前のファイルは、別のアプリが消す共有を許して開いたまま書いている物かもしれない
    （そのために消さずに残した） 普通に消すと、その更新ごと失う 開いている人がいれば消さず、
    次の片付けで改めて見る 開いている人を確かめられない OS（macOS）では消さない
    確かめ方は OS ごとに違い、Rust の拡張が選ぶ
    （:meth:`~sashimono.core.io.folder_pin.Folder.delete_if_unheld`）
    """
    with folder_of(path.parent) as folder:
        return folder.delete_if_unheld(path.name, expected)


def _put_back(aside: Path, path: Path) -> str:
    """退けた物を元の名前へ置き換えない改名で戻す 戻せなければ、残した名前を知らせる言葉を返す"""
    try:
        _rename_new(aside, path)
    except OSError as exc:
        # 場所はフォルダまで書く 名前だけだと、どのフォルダかを人が探すことになる
        return (
            f" 許した前のファイルは元の名前へ戻せなかったので、{aside} として残しました"
            f"（{exc}） 元の名前へ戻すかは人が決めてください"
        )
    return ""


def _rename_new(source: Path, destination: Path) -> Moved | None:
    """``source`` を ``destination`` へ改名する ``destination`` があれば置き換えずに断る

    Windows は ``MoveFileExW`` に置き換えの印を付けない Linux は ``renameat2`` の
    ``RENAME_NOREPLACE``、macOS は ``renameatx_np`` の ``RENAME_EXCL``（使えないファイル
    システムではリンクを張ってから元の名前を外す） 使用中で断られたら、:func:`_replace` と
    同じく少し待って試し直す
    """
    return _rename_in(source, destination, replace=False)


def _rename_in(source: Path, destination: Path, *, replace: bool) -> Moved | None:
    """同じフォルダの中で、書く先のフォルダの手を通して名前を付け替える

    ``replace`` が偽なら置き換えずに断る（OS ごとの手段は Rust の拡張が選ぶ） 使用中で
    断られたら、相手の付け替えが終わるのを少し待って試し直す
    """
    if source.parent != destination.parent:
        raise ValueError(f"同じフォルダの中でしか付け替えない: {source} → {destination}")
    deadline = time.monotonic() + _REPLACE_WAIT
    with folder_of(source.parent) as folder:
        while True:
            try:
                return folder.rename(source.name, destination.name, replace=replace)
            except PermissionError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)


def _place_new(temporary: Path, path: Path) -> Moved | None:
    """仮のファイルに ``path`` の名前を付ける ただし同じ名前がもうあれば置き換えずに断る

    確かめてから付けるまでの間に名前が現れても置き換えないよう、1 度の呼び出しで行う
    （:func:`_rename_new`）
    """
    try:
        return _rename_new(temporary, path)
    except FileExistsError as exc:
        raise TargetChangedError(
            f"書く先に、許した後で同じ名前のファイルができたので、前のファイルを残しました: {path}"
        ) from exc


def _replace(temporary: Path, path: Path) -> Moved | None:
    """仮のファイルに ``path`` の名前を付ける 相手が同じ名前を付け替えている間は少し待って試し直す

    Windows は、ほかの窓が同じファイルへ名前を付けている最中や読んでいる最中の置き換えを
    「使用中」（``PermissionError``）で断る 一瞬で空くので、すぐに上げるとその保存だけが落ちる
    待っても空かなければ上げる（呼ぶ側が保存できなかったと伝える）
    """
    return _rename_in(temporary, path, replace=True)


def _sweep_stale(path: Path) -> None:
    """前に落ちた書き手が ``path`` の隣に残した仮のファイルを片付ける 片付けられなくても止めない

    名前に印を混ぜたので、落ちて残った物は次の書き込みでも上書きされない ここで消さないと、
    同じファイルを保存するたびに落ちた分だけ積もる 前の版の決まった名前（``<名前>.writing``）
    も拾う 古さで分けるのは、別の窓が今まさに書いている物を消さないため
    """
    limit = (_wall_clock() - STALE_WRITING_SECONDS) * 1_000_000_000
    try:
        with folder_of(path.parent) as folder:
            for name in folder.names():
                if _is_leftover_shelter(name, path.name):
                    # 控えの写しを作る途中で落ちた仮のフォルダ（中は空か仮のファイル 1 つ）
                    with contextlib.suppress(OSError):
                        found = folder.stat(name)
                        if not found.regular and not found.link and found.mtime_ns < limit:
                            folder.remove_shelter(name, found)
                    continue
                if not _is_leftover(name, path.name):
                    continue
                with contextlib.suppress(OSError):
                    found = folder.stat(name)
                    # 更新時刻だけで見ない 時刻を元に合わせる写し（keep_stat）の書きかけは、作った
                    # ばかりでも古い更新時刻を持つ 触った時刻（時刻を合わせると今になる）も古い
                    # ときだけ消す 消すと、別の窓が書き終えて名前を付ける前の物を失う
                    if found.regular and max(found.mtime_ns, found.touched_ns) < limit:
                        folder.unlink(name)
    except OSError:
        return


def _wall_clock() -> float:
    """今の時刻（秒） 試験が、触った時刻まで古い書きかけを作れないので、時計の側を進めるための口"""
    return time.time()


def _file_status_in(folder: Folder, name: str) -> NameStatus | None:
    """押さえた手で見て普通のファイルなら、その身元 違えば・無ければ ``None``"""
    try:
        found = folder.stat(name)
    except FileNotFoundError:
        return None
    return found if found.regular else None


def _is_file_in(folder: Folder, name: str) -> bool:
    """押さえた手で見て普通のファイルか（リンクは辿らない） 無ければ偽"""
    try:
        return folder.stat(name).regular
    except FileNotFoundError:
        return False


#: 残した名前に足す分（``.before-`` と時刻・連番 26 字）と、Linux の片付けが消す途中に付ける
#: 隠れた名前の分（頭の ``.`` と ``.<印>.deleting`` 印は 30 字まで見込む）
_KEPT_TAIL = len(".before-") + 26 + 1 + 1 + 30 + len(".deleting")
#: 残す名前に付ける後ろ（拡張子）の上限 これより長い後ろは付けない（:func:`_kept_parts`）
_KEPT_SUFFIX_MAX = 32


def _kept_parts(path: Path) -> tuple[str, str]:
    """残した前のファイルの名前の頭と後ろ 長い名前は、時刻と連番を足しても上限に収まるところで切る

    元の名前の頭を丸ごと使うと、上限に近い名前（長い日本語の題の作品など）では残す名前を
    付けられず、片付けの隠れた名前も作れない（PR #638 の CodeRabbit の指摘） 切ったときは、
    切る前の名前全体から作る短い印を足す（:func:`_scratch_head` と同じ） 後ろ（拡張子）が
    長すぎて後ろだけで上限を食うときは、名前全体を頭にして後ろを付けない 後ろを残したまま頭を
    削ると、削り切っても収まらず止まらない

    印を足すのは、切ったとき・後ろを付けないとき・元の頭が印の付いた形（``~`` と 16 進 8 桁で
    終わる）のとき 最後の 2 つで足さないと、別の作品の名前がこの作品の切った頭や後ろの無い頭と
    同じになりうる（``a.`` + x を 180 個と、その切った頭を名前に持つ別の作品） 同じ頭になると、
    片方の保存がもう片方の残した物を自分の世代として片付ける（PR #638 の CodeRabbit の指摘）
    印の付かない頭は印の形で終わらないので、印を付けた頭と重ならない
    """
    stem, suffix = path.stem, path.suffix
    dropped = len(suffix.encode("utf-8")) > _KEPT_SUFFIX_MAX
    if dropped:
        stem, suffix = path.name, ""
    room = _NAME_MAX - _KEPT_TAIL - len(suffix.encode("utf-8"))
    if len(stem.encode("utf-8")) <= room and not dropped and not _MARKED.search(stem):
        return stem, suffix
    digest = "~" + hashlib.sha256(path.name.encode("utf-8")).hexdigest()[:8]
    head = stem
    # バイトで収めれば字数も収まる UTF-8 のバイト数は、どの文字でも UTF-16 の字数以上
    # 後ろを上で抑えたので、空になる前に必ず収まる
    while head and len(head.encode("utf-8")) > room - len(digest):
        head = head[:-1]
    return head + digest, suffix


#: 印の付いた頭の終わり（:func:`_kept_parts`）
_MARKED = re.compile(r"~[0-9a-f]{8}\Z")


def _kept_stamp(path: Path, name: str) -> str | None:
    """``name`` が ``path`` の残した前のファイルの名前なら、その時刻と連番 違えば ``None``

    今の形（:func:`_kept_parts`）に加え、名前を短くする前の形（元の名前の頭と後ろをそのまま
    使った物）も見分ける 見分けないと、前の版で残した長い名前の物が世代の数に入らず、片付けも
    知らせもされずに溜まる（PR #638 の CodeRabbit の指摘） ただし元の頭が印の形で終わるときは
    前の形を見ない その形は別の作品の今の形と同じになりうり、どの作品の物か決められない
    決められない物を世代に数えると、別の作品の残した物を片付ける
    """
    shapes = {_kept_parts(path)}
    if not _MARKED.search(path.stem):
        shapes.add((path.stem, path.suffix))
    for stem, suffix in shapes:
        head = f"{stem}.before-"
        if not (name.startswith(head) and name.endswith(suffix)):
            continue
        stamp = name[len(head) : len(name) - len(suffix)] if suffix else name[len(head) :]
        if _BEFORE_STAMP.fullmatch(stamp):
            return stamp
    return None


def _by_stamp(path: Path, names: Iterable[str]) -> list[str]:
    """``names`` のうち ``path`` の残した前のファイルの名前を、古い順（時刻と連番の順）に並べる

    名前の順で並べると、短くした名前と短くする前の名前が混ざったときに作った順と食い違う
    """
    found = [(stamp, name) for name in names if (stamp := _kept_stamp(path, name)) is not None]
    return [name for _stamp, name in sorted(found)]


def _scratch_head(name: str) -> str:
    """仮のファイルの名前の頭 元の名前が長ければ、印と後ろを足しても収まるところで切る

    ファイルの名前は Windows で 255 文字（UTF-16）、Linux などで 255 バイト（UTF-8 で日本語は
    1 字 3 バイト）まで 元の名前を丸ごと頭にすると、上限に近い名前（長い日本語の題の
    プロジェクトなど）では仮のファイルを作れず、保存そのものができない

    切ったときは、切る前の名前全体から作る短い印（``~<sha256 の頭 8 桁>``）を足す 足さないと、
    頭の同じ別の長い名前と頭が重なり、片方の片付け（:func:`_sweep_stale`）がもう片方の
    書きかけを自分の物と見なして消す
    """
    if len(name.encode("utf-8")) <= _NAME_MAX - _SCRATCH_TAIL:
        return name
    digest = "~" + hashlib.sha256(name.encode("utf-8")).hexdigest()[:8]
    room = _NAME_MAX - _SCRATCH_TAIL - len(digest)
    head = name
    # バイトで収めれば字数も収まる UTF-8 のバイト数は、どの文字でも UTF-16 の字数以上
    while len(head.encode("utf-8")) > room:
        head = head[:-1]
    return head + digest


def _aside_order(name: str, head: str) -> int | None:
    """退けた物の名前 ``name`` の保存の順の番号 順の印の形でなければ ``None``"""
    if not (name.startswith(head) and name.endswith(ASIDE_SUFFIX)):
        return None
    found = _ASIDE_ORDER.fullmatch(name[len(head) : -len(ASIDE_SUFFIX)])
    return int(found.group(1)) if found is not None else None


def _set_aside(path: Path) -> tuple[Path, Moved | None]:
    """``path`` を、保存の順の印を付けた名前へ退ける 退けた先と、改名した物の身元を返す

    名前は ``<名前の頭>.s<番号 7 桁>.replaced``

    番号は、同じ書く先の退けた物に残っている一番大きい番号の次 戻す時（:func:`find_aside`）は
    この番号で一番新しい物を選ぶ 更新時刻で選ぶと、置いた後に消し損ねて残った前の前の作品と、
    置く前に落ちて残った直前の作品が並んだとき、時刻の狂い（写して時刻を合わせた・時計を戻した
    など）で古い方を戻す（#652 の CodeRabbit の講評） 番号は空いた物を使い直さないので、残って
    いる物の中では後で退けた物ほど大きい 退けるのは作品の錠を持つ書き手だけなので、並べてから
    退けるまでに別の書き手が同じ番号を取ることはふつう無い 取られていても置き換えない改名が
    断るので、次の番号で試し直す

    フォルダを並べられない（書けて辿れるが読めない）・番号を使い切った時は、退けずに ``OSError``
    で置き換えを断る（書く先には触らない） 順を保てないまま退けると、欠番に入った新しい物が
    残っている古い物より小さい番号になり、落ちた後の戻しが古い方を選ぶ（#652 の CodeRabbit の指摘）
    書く先のフォルダが無ければ ``FileNotFoundError``（呼ぶ側が「書く先が消えた」と断る）
    """
    head = f"{_scratch_head(path.name)}."
    try:
        with folder_of(path.parent) as folder:
            names = folder.names()
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise OSError(
            exc.errno,
            f"置き換える前の作品を退ける順を決めるためにフォルダを並べられないので、置き換えませんでした:"
            f" {path.parent}（{exc}）",
        ) from exc
    orders = (order for name in names if (order := _aside_order(name, head)) is not None)
    for number in range(max(orders, default=0) + 1, _ASIDE_ORDER_LIMIT):
        aside = path.with_name(f"{head}s{number:07d}{ASIDE_SUFFIX}")
        try:
            moved = _rename_new(path, aside)
        except FileExistsError:
            continue
        return aside, moved
    # 番号を使い切った（退けた物が 1000 万本残っている） 乱数の印で退けると、戻す時に残っている
    # 物より古いと見られるので断る
    raise OSError(
        errno.ENOSPC,
        f"置き換える前の作品を退ける番号を使い切ったので、置き換えませんでした: {path}"
        f" 同じフォルダの {head}s*{ASIDE_SUFFIX} を片付けてください",
    )


def restore_aside(path: Path) -> Path | None:
    """元の名前が無く、置き換えの途中で退けた物（``<名前>.<印>.replaced``）だけが残っていれば戻す

    :func:`_replace_expected` は前のファイルを退けてから新しいファイルに名前を付ける その間に
    プロセスごと止まる（強制終了・電源・端末用の exe の Ctrl+C で子を止めた）と、例外の後始末が
    走らず、元の名前が空のまま残る 人からは作品が消えたように見える（PR #565 の CodeRabbit の指摘）
    読む前と書く前にこれを呼び、退けた物を置き換えない改名で元の名前へ戻す 戻した物を返す

    元の名前があれば何もしない（戻せずに残した物は人が決める :func:`_put_back`）
    いくつも残っていれば一番新しい物（保存の順の印が一番大きい物 :func:`find_aside`）を戻し、
    ほかは触らずに残す 別の書き手が今まさに退けている所と重ならないよう、
    呼ぶ側は作品の錠（別の窓が開いていないこと）を確かめてから呼ぶ
    退けた物がリンク（作品へのリンクを保存した）でも、リンクのまま戻す 戻さないと元の名前が
    空のまま残り、次の書き込みが無い物として上書きの断りを通り抜ける
    """
    path = Path(path)
    # 別の手が同じ時に戻したら、次の候補で試し直す 試し直さないと、先に戻された候補の
    # 改名の失敗を「戻せない」と読んで、残った候補を名前の無いまま残す
    while (found := find_aside(path)) is not None:
        try:
            _rename_new(found, path)
        except FileNotFoundError:
            continue
        except FileExistsError:
            # 戻す間に元の名前が現れた（別の手が戻した・書いた） 名前は空でないので進めてよい
            return None
        except OSError as exc:
            raise AsideRestoreError(
                f"前の保存の途中で退けた作品を元の名前へ戻せませんでした: {found} → {path}"
                f"（{exc}） 退けた作品は {found} に残っています"
            ) from exc
        return found
    return None


def find_aside(path: Path) -> Path | None:
    """元の名前が無く、退けた物だけが残っていれば、戻す候補（一番新しい物）を返す 触らない

    一番新しいかは名前の保存の順の印（:func:`_set_aside`）で決め、更新時刻には頼らない
    前の版が付けた乱数の印の物は、順の印の物より古いと見る（前の版で退けた物は、この版で
    退けた物より前） 乱数の印の物どうしだけは順が分からないので更新時刻で比べる

    試すだけで何も変えない ``--dry-run`` は戻したときと同じ判断（上書きか・何を読むか）を
    これで行う（PR #565 の CodeRabbit の指摘 試しでファイルの名前を変えない）
    フォルダを読めないときは :class:`AsideRestoreError` 候補なしと読むと、退けた作品があるのに
    無い物として書いてしまう フォルダが無いときだけは候補なし（新しいフォルダへ書く）
    """
    path = Path(path)
    head = f"{_scratch_head(path.name)}."
    newest: tuple[tuple[int, int], Path] | None = None
    try:
        # 照らすのは書く先のフォルダの手を通す（#610） 押さえたフォルダの中で呼ばれたとき、
        # 差し替えた先の名前を候補にすると、戻す改名が見つからずに回り続ける
        with folder_of(path.parent) as folder:
            if _name_taken(path):
                return None
            # 並べるのも同じ手から 名前で並べると、差し替えた先の空のフォルダを見て、押さえた
            # フォルダに残る退けた物を無いと読む 並べられなければ確かめの失敗（下の except）
            for name in folder.names():
                order = _aside_order(name, head)
                if order is None and not (
                    name.startswith(head)
                    and name.endswith(ASIDE_SUFFIX)
                    and _MARK.fullmatch(name[len(head) : -len(ASIDE_SUFFIX)]) is not None
                ):
                    continue
                try:
                    found = folder.stat(name)
                except FileNotFoundError:
                    # 並べた後に別の手が戻した・消した 残りの候補で決める
                    continue
                except OSError as exc:
                    # 消えた以外の失敗（権限・EIO）を飛ばすと、候補が 1 つのとき「退けた物は無い」
                    # と読み、空の名前へ新しい作品を書く（PR #565 の CodeRabbit の指摘）
                    raise AsideRestoreError(
                        "前の保存の途中で退けた作品を確かめられませんでした: "
                        f"{path.parent / name}（{exc}）"
                    ) from exc
                if not (found.link or found.regular):
                    continue
                # 順の印の物は番号で、乱数の印の物はそれより下に置いて更新時刻で並べる
                rank = (1, order) if order is not None else (0, found.mtime_ns)
                if newest is None or rank > newest[0]:
                    newest = (rank, path.parent / name)
    except AsideRestoreError:
        raise
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise AsideRestoreError(
            f"前の保存の途中で退けた作品があるかを確かめられませんでした: {path.parent}（{exc}）"
        ) from exc
    return None if newest is None else newest[1]


def _name_taken(path: Path) -> bool:
    """元の名前に何かあるか（リンクは辿らない） 調べられないときは :class:`AsideRestoreError`

    ``os.path.lexists`` は調べの失敗（権限・EIO）も「無い」と答える それで退けた物を戻しに行くと、
    見えないだけで元の名前にある作品の前へ古い物を戻そうとし、読み書きの判断を誤る
    """
    try:
        with folder_of(path.parent) as folder:
            folder.stat(path.name)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise AsideRestoreError(f"作品の名前を確かめられませんでした: {path}（{exc}）") from exc
    return True


def _is_leftover(name: str, target: str) -> bool:
    """``target`` のファイルの仮のファイルの名前か 本人の物を取り違えて消さないよう形を厳しく見る"""
    if name == f"{target}{WRITING_SUFFIX}":
        # 前の版の決まった名前（``<名前>.writing``）
        return True
    head = f"{_scratch_head(target)}."
    if not name.startswith(head) or not name.endswith(WRITING_SUFFIX):
        return False
    return _MARK.fullmatch(name[len(head) : -len(WRITING_SUFFIX)]) is not None


def _is_leftover_shelter(name: str, target: str) -> bool:
    """``target`` のファイルの控えを作る仮のフォルダの名前か（:func:`_is_leftover` と同じ形）"""
    head = f"{_scratch_head(target)}."
    if not name.startswith(head) or not name.endswith(SHELTER_SUFFIX):
        return False
    return _MARK.fullmatch(name[len(head) : -len(SHELTER_SUFFIX)]) is not None


@contextlib.contextmanager
def held_for_update(lock: Path, wait: float | None = None) -> Iterator[None]:
    """読んでから書き戻すまでを、プロセスの間で 1 人ずつにする

    守らないと、2 つの窓が同時に読んで書き戻したとき、後から書いた方が先の変更を消す
    錠は窓の錠と同じ仕組み（:func:`~sashimono.core.io.locks.try_hold`） 持ち主が落ちれば
    次に取りに来た方が片付けて取り直す 待っても取れなければ ``TimeoutError``（``OSError``）
    ``wait`` を省くと :data:`_LOCK_WAIT` 秒待つ
    """
    deadline = time.monotonic() + (_LOCK_WAIT if wait is None else wait)
    while (held := try_hold(lock)) is None:
        if time.monotonic() >= deadline:
            raise TimeoutError(f"錠を取れない: {lock}")
        time.sleep(0.01)
    try:
        yield
    finally:
        held.release()
