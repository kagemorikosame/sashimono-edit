"""確かめたフォルダを、書き終えるまで差し替えさせない（#327 #610）

書ける場所かを確かめてから実際に書くまでの間に、フォルダをリンク（ジャンクション）へ
差し替えられると、確かめた場所とは別の所へ書く 確かめをもう 1 度挟んでも、その確かめと
書く間にまた隙間が残る そこで、確かめたフォルダを開いたまま書く

守りの中身は OS ごとに違い、Rust の拡張（``native/src/safe_io.rs``）が選ぶ ここから先は
OS で分かれない

- Windows では、フォルダを「消す・名前を変えるのは断る」共有の形で開いたまま持つ
  持っている間は、そのフォルダも、その上のフォルダも、名前を変えたり消したりできない
  （2026-10-15 に手元の NTFS で確かめた 中のファイルは今までどおり作れて置き換えられる）
  開いた物の本当の場所も照らす
- Linux と macOS では差し替えそのものは止められない 代わりに、開いたフォルダの記述子を
  基準に作る・名前を付ける・消す（:class:`Folder`） 差し替えられても、書くのは開いた
  フォルダの中だけになる 書いた後に、その場所の今のフォルダと照らして、違えば断る
  押さえるときは根から 1 段ずつリンクを辿らずに開く 名前で開くと、開く間だけ外へのリンクへ
  差し替えられたときに外のフォルダを持ち、照らす間だけ戻されると気付けない

書く側（:mod:`sashimono.core.io.atomic`）は :func:`folder_of` で書く先のフォルダの手を受け取る
押さえている間（:func:`pin_folder` の中）は押さえた手を、それ以外はその場で開いた手を使う
押さえた手を使わずに名前で書くと、Linux と macOS では差し替えた先へ書く

Qt を使わない AI の道具（``ai/safety.py``）と書き出しの片付け（``ui/ai_export.py``）が使う
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import re
import stat
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import BinaryIO, NamedTuple

from sashimono import native
from sashimono.core.i18n import tr

__all__ = [
    "Folder",
    "FolderSwappedError",
    "LeftInShelterError",
    "NameStatus",
    "PinnedFolder",
    "Placed",
    "folder_of",
    "in_shelter",
    "is_pinned",
    "mark_of",
    "owner_only_access",
    "pin_folder",
    "place_text",
    "verify_pinned",
]


#: Windows の許しの印 ``SE_DACL_PRESENT``・``SE_DACL_PROTECTED``（親から受け継がない）・
#: ``SE_SELF_RELATIVE``
_OWNER_ONLY_CONTROL = 0x0004 | 0x1000 | 0x8000
#: ファイルのすべての権利（``FILE_ALL_ACCESS``）
_FILE_ALL_ACCESS = 0x001F01FF


def owner_only_access() -> bytes:
    """今の利用者だけがすべてできる、親から受け継がない DACL の自己相対の記述子（Windows）

    許すのは新しく作る物の持ち主になりうる SID（:func:`sashimono.native.safe_io_current_owners`
    トークンの利用者と既定の持ち主） 片方だけに許すと、管理者として動く時に作った物を自分で
    読み戻せず、照らせない 取れなければ ``OSError``（控えは作らずに断る 受け継ぐ形で作らない）
    """
    owners = list(dict.fromkeys(native.safe_io_current_owners()))
    if not owners:
        raise OSError("今の利用者の SID が取れないので、持ち主だけの物を作れません")
    entries = b"".join(
        bytes((0, 0))
        + (8 + len(sid)).to_bytes(2, "little")
        + _FILE_ALL_ACCESS.to_bytes(4, "little")
        + sid
        for sid in owners
    )
    acl = (
        bytes((2, 0))
        + (8 + len(entries)).to_bytes(2, "little")
        + len(owners).to_bytes(2, "little")
        + bytes(2)
        + entries
    )
    header = bytes((1, 0)) + _OWNER_ONLY_CONTROL.to_bytes(2, "little") + bytes(12)
    return header + (20).to_bytes(4, "little") + acl


#: 試験が、許しを受け継ぎ直した後で最後の名前へ移す前に止まった時を作るための印
#: （:meth:`Folder.place_inherited`） アプリは立てない
STOP_BEFORE_PLACING = False

#: 試験が、照らしてから消すまでの間に名前を替える競りを作るための口
#: （:meth:`Folder.remove_verified`） 段の名前（``"checked"`` は照らし終えて手を下す直前
#: ``"rechecking"`` は Linux と macOS で 1 度目に照らした後・移す前にもう 1 度見る前
#: ``"sheltered"`` は仮のフォルダへ移した後）を受け取る 外からは決まった順で割り込めない
#: ので、試験はここで替える アプリは入れない
BETWEEN_CHECK_AND_REMOVE: Callable[[str], object] | None = None

#: 照らして消す所（:meth:`Folder.remove_verified` Linux と macOS）が作る仮のフォルダの名前の形
#: 印は Rust の側（``native/src/safe_io.rs`` の ``remove_verified``）が 16 進の数字で作る
#: 空のフォルダを消す所（:meth:`Folder.remove_empty` Linux と macOS）が照らす間に移す名前
#: （``.emptied``）も拾う 空でなかった時に元へ戻せないとその名前のまま残り、拾わないと中身の
#: ある物が知らされないまま隠れる（#667 の CodeRabbit の 2 回目の講評）
_WITHDRAWING = re.compile(r"\.sashimono-[0-9a-f]+\.(?:withdrawing|emptied)")

#: 仮のフォルダを、落ちて残った物と見なすまでの時間（秒） 移してから消すか戻すまでは一瞬だが、
#: ほかの窓やプロセスが今まさに使っている物を知らせないよう十分に取る 知らせるだけで消さない
#: ので、見誤っても害は無い
WITHDRAWING_STALE_SECONDS = 10 * 60


def in_shelter(path: Path) -> bool:
    """``path`` が照らして消す途中で残った仮のフォルダか、その中の物か

    :meth:`Folder.find_leftovers` が返す場所と、:class:`LeftInShelterError` の場所を、消せ
    なかった普通の控えと見分けて知らせるのに使う
    """
    return any(_WITHDRAWING.fullmatch(part) for part in (path.name, path.parent.name))


def place_text(path: Path) -> str:
    """残した場所 ``path`` を知らせる文字 場所が分からない（相対の道）時はそう書く

    照らして消す所は、処理の間に親のフォルダを改名され今の場所も取れない時、仮のフォルダの
    中の道筋（相対の道）だけを返す（:meth:`Folder.remove_verified`） 前の道へつなげると、
    何も無い場所を知らせる 残したフォルダとファイルの名前を出して、探す手掛かりにする
    """
    if path.is_absolute():
        return str(path)
    if path.parent == Path():
        # 仮のフォルダその物（:meth:`Folder.find_leftovers`）
        return tr("{name}（親のフォルダが動いたので場所が分からない）", name=path.name)
    return tr(
        "{folder} の中の {name}（親のフォルダが動いたので場所が分からない）",
        folder=path.parent.name,
        name=path.name,
    )


_log = logging.getLogger(__name__)


class FolderSwappedError(OSError):
    """持っているフォルダと、その場所の今のフォルダが違う（差し替えられた）"""


class LeftInShelterError(OSError):
    """照らした後に替わった物を元の名前へ戻せず、仮のフォルダに残した（``filename`` が場所）

    消してはいない 人が見て元の名前へ戻すかを決められるよう、呼ぶ側は場所を知らせる
    """


def mark_of(status: os.stat_result) -> tuple[int, int, int, int]:
    """開いた手の ``os.fstat`` から、:meth:`NameStatus.mark` と同じ印を作る

    触った時刻は :func:`sashimono.native.safe_io_stat` と同じ物差し（Linux と macOS は属性を
    変えた時刻 Windows は作った時刻） 物差しが違うと、同じ物でも違うと見て消せない
    """
    # 条件式で分けると mypy が OS の分かれ道と見ず、ほかの OS で無い欄と読んで落ちる
    if sys.platform == "win32":
        return (status.st_dev, status.st_ino, status.st_size, status.st_birthtime_ns)
    return (status.st_dev, status.st_ino, status.st_size, status.st_ctime_ns)


class NameStatus(NamedTuple):
    """フォルダの中の名前の身元 値は ``os.stat``（リンクを辿らない）と同じ"""

    device: int
    inode: int
    size: int
    mtime_ns: int
    #: 普通のファイルか
    regular: bool
    #: シンボリックリンクか
    link: bool
    #: 写した更新時刻に左右されない新しさ（Linux と macOS は属性を変えた時刻 Windows は作った時刻）
    #: 片付けが、時刻を写した書きかけを古い物と取り違えないために見る
    touched_ns: int

    def mark(self) -> tuple[int, int, int, int]:
        """後で同じ実体かを照らす印（装置・番号・大きさ・:attr:`touched_ns`）

        装置と番号だけだと、消した後に作った別の物が同じ番号を使い回したとき（Linux の ext4 は
        すぐに使い回す）に同じ物と見る 作り直せば ``touched_ns`` が進むので見分けられる
        写した更新時刻（``mtime_ns``）は入れない（写しで合わせられる）
        """
        return (self.device, self.inode, self.size, self.touched_ns)


class Moved(NamedTuple):
    """改名した物の、前の身元と後の印 どちらも改名の前から開いている 1 つの手で読んだ物

    FAT と exFAT は改名でファイルの番号が変わる 番号だけで照らすと、自分が退けた前の作品を
    別の物と見て、USB メモリの上の作品を 1 度も上書きできない（#663）
    """

    #: 改名する前の装置と番号
    before: tuple[int, int]
    #: 改名した後の印（:meth:`NameStatus.mark` と同じ形）
    after: tuple[int, int, int, int]

    def follow(self, known: tuple[int, int]) -> tuple[int, int]:
        """改名の前に見た身元 ``known`` の物の、今の装置と番号 動かしたのが別の物なら ``known``"""
        return (self.after[0], self.after[1]) if self.before == known else known


class Placed(NamedTuple):
    """控えを置いた結果（:meth:`Folder.place_inherited`）"""

    #: 棚が受け継がせる許しを当て直した
    inherited: bool
    #: 当てた権限の数字（Linux と macOS Windows は数字を付けないので ``None``）
    mode: int | None
    #: 棚の受け継がせる許しを読めず、持ち主だけで置いた 戻す人が別の人なら読めない
    private: bool


class Folder:
    """開いたフォルダ 中の名前を、開いたフォルダを基準に作る・付け替える・消す

    :func:`folder_of` と :func:`pin_folder` が渡す 自分で閉じない（渡した側が閉じる）
    名前はフォルダの中の 1 つの名前だけ 区切りを含む名前は ``ValueError``
    """

    def __init__(self, path: Path, handle: int, *, steady: bool = False) -> None:
        #: 開いたときの場所
        self.path = path
        self._handle = handle
        #: 開いている間、このフォルダと上のフォルダの改名と削除を断る手か（Windows で押さえた手）
        #: Linux と macOS は手を基準に書くので、改名されても書く先は変わらない（常に偽）
        self.steady = steady
        #: 開いたスレッド :func:`folder_of` はほかのスレッドの手を貸さない（下の説明）
        self._thread = threading.get_ident()
        #: 閉じたら偽 閉じた手の番号は、次に開いた別の物に使い回される
        self._open = True
        #: :meth:`create_unshared` で作った物の、作った時の手（記述子 Windows だけ） 置くか消すか
        #: フォルダを閉じるまで持つ（:meth:`_let_go`）
        self._made: dict[str, int] = {}

    def create(
        self,
        name: str,
        *,
        private: bool = False,
        access: bytes | None = None,
        shelter: str | None = None,
    ) -> BinaryIO:
        """``name`` を新しく作って書くために開く 同じ名前が既にあれば ``FileExistsError``

        リンクでも辿らない 先に置かれていたのが元の素材へのリンクだったときに、素材の
        中身を書き換えない ``private`` が真なら、持ち主だけが読み書きできる権限で作る
        （Linux と macOS 書き終えてから元の権限を付ける控えの写し #639） ``access`` は Windows で
        作る時から持たせるアクセス制御（前の版で開ける写し PR #646）
        ``shelter`` を渡すと（Linux と macOS の ``private`` だけ）、その名前の自分だけのフォルダの
        中で作ってから ``name`` へ移す 置き場に受け継がせる ACL があっても、作った時から持たない
        （:func:`sashimono.native.safe_io_create_private`）
        """
        if private and shelter is not None and sys.platform != "win32":
            number = native.safe_io_create_private(self._handle, str(self.path), name, shelter)
            return os.fdopen(number, "wb")
        mode = 0o600 if private else 0o666
        number = native.safe_io_create(self._handle, str(self.path), name, mode, access)
        return os.fdopen(number, "wb")

    def create_unshared(self, name: str, shelter: str) -> BinaryIO:
        """``name`` を、フォルダの許しを受け継がない持ち主だけの物として新しく作って書くために開く

        中身を照らし終えるまで、元を読めない人に渡さない物（手の保存の世代の控え）に使う
        :meth:`create` の ``private`` だけでは、Windows はフォルダの DACL を、macOS はフォルダの
        継承の ACL を、作った時から受け継ぎ、照らす前の中身を棚を読める人が読める（#653 の承認の
        講評） Linux と macOS は自分だけのフォルダ ``shelter`` の中で ACL を外して作ってから移し
        （:func:`sashimono.native.safe_io_create_private`）、Windows は今の利用者だけに許す受け継が
        ない DACL を持たせて作る どちらもこのフォルダの手を基準に作る（名前で開き直さない）
        Windows で照らし終えた物は :meth:`place_inherited` で置き、棚の許しを受け継ぎ直す

        Windows は作った時の手を、置くか消すかこのフォルダを閉じるまで持ち、:meth:`stat`・
        :meth:`open_read`・:meth:`place_inherited` は名前で開き直さずにその手を使う Windows の権限を
        保存する共有（Samba の ``acl_xattr`` など）では、共有の側の利用者の SID がこの PC の物と
        違い、今の利用者だけに絞った物を作った本人も名前では開けない（#689） 許しは手を開いた時に
        決まるので、作った時の手なら絞ったまま最後まで置ける 持っている間は消す・名前を変えるのを
        許さない共有なので、照らした後に別の物へ替えられもしない
        """
        if sys.platform != "win32":
            return self.create(name, private=True, shelter=shelter)
        number = native.safe_io_create(
            self._handle, str(self.path), name, 0o600, owner_only_access(), True
        )
        writer = os.fdopen(number, "wb")
        try:
            # 渡した書く手は呼ぶ側が閉じるので、同じ物を指すもう 1 つの手を持つ
            self._made[name] = os.dup(number)
        except BaseException:
            with contextlib.suppress(OSError):
                native.safe_io_discard(number)
            writer.close()
            raise
        return writer

    def _let_go(self, name: str | None = None) -> None:
        """作った時の手を閉じる 名前を省けばすべて 閉じるまでほかのアプリは普通に開けない"""
        for made in [name] if name is not None else list(self._made):
            number = self._made.pop(made, None)
            if number is not None:
                with contextlib.suppress(OSError):
                    os.close(number)

    def rename(self, source: str, target: str, *, replace: bool) -> Moved | None:
        """``source`` を ``target`` へ付け替える 動かした物の身元を返す（分からなければ ``None``）

        ``replace`` が偽なら、``target`` が既にあるときに置き換えずに ``FileExistsError``
        """
        moved = native.safe_io_rename(self._handle, str(self.path), source, target, replace)
        return None if moved is None else Moved(*moved)

    def place_inherited(
        self, source: str, target: str, expected: tuple[int, int], mode: int | None = None
    ) -> Placed:
        """照らした一時の物 ``source`` にこのフォルダが受け継がせる許しを当て直してから、
        置き換えずに ``target`` へ置く（:func:`sashimono.native.safe_io_place_inherited`）

        最後の権限（数字と許し）はここで 1 度だけ決めて当て、当てた数字を返す 呼ぶ側は付け直さない
        別の時点の数字で付け直すと、その間に棚の既定の ACL が狭まった時に古い広い数字で上書きし、
        棚を読めずに持ち主だけにした判断も崩す（#654 の CodeRabbit の講評）

        :meth:`create_unshared` で作った物は、照らし終えるまで受け継がない（Windows は今の利用者
        だけの DACL Linux と macOS は ACL を外した場所で作る） そのまま置くと、棚の受け継がせる
        許しで控えを読んでいた人（戻す人）が新しい控えを読めない（#654 の CodeRabbit の講評）
        当ててから移すので、途中で止まっても最後の名前に受け継がない物は残らない Linux と macOS は
        棚に受け継がせる許しが無ければ許しは当てずに置き、置いた後に数字だけを付ける
        ``mode`` は付ける権限の数字（Linux と macOS 棚の決まり :meth:`inherited_mode` を通す）
        Windows は持ち主の書く分だけを見て、無ければ置いた後に読むだけの印を付ける 置く前に付ける
        と、置けなかった一時の物を消せずに残す 置けなければ、作った時の手は持ったまま返す（呼ぶ側は
        次の名前で置き直すか :meth:`unlink` で消す どちらも共有では名前ではできない）
        身元が ``expected`` の物だけを置く 先があれば ``FileExistsError``
        """
        try:
            inherited, applied, private = native.safe_io_place_inherited(
                self._handle,
                str(self.path),
                source,
                target,
                expected,
                mode,
                STOP_BEFORE_PLACING,
                self._made.get(source),
            )
        except BaseException:
            if STOP_BEFORE_PLACING:
                # 止まったアプリの手は残らない
                self._let_go(source)
            raise
        made = self._made.get(source)
        if made is not None and mode is not None and not mode & stat.S_IWRITE:
            try:
                native.safe_io_set_read_only(made)
            except OSError:
                # 控えは置けている 印だけのために、作れなかった事にしない
                _log.warning("控えに読むだけの印を付けられない: %s", self.path / target)
        self._let_go(source)
        return Placed(inherited, applied, private)

    def inherited_mode(self, mode: int) -> int:
        """権限の数字 ``mode`` の物をこのフォルダに今新しく置くと付く数字
        （:func:`sashimono.native.safe_io_inherited_mode`）

        置く所と使い回す控えの照らしは、どちらもこの数字を使う 片方だけが棚の決まりを通すと、
        置いた後に広い数字で付け直すか、使い回せる控えを違う物と見て毎回作り直す
        """
        return native.safe_io_inherited_mode(self._handle, str(self.path), mode)

    def access_like_new(self, reader: BinaryIO, asked: int) -> bool:
        """開いたファイル ``reader`` の許しが、このフォルダに今新しく置くなら付く物と同じか

        ``asked`` は新しく置くなら求める数字（棚で絞る前） Linux の名前付きの項目はこの数字と
        重ねて置くので、比べる側も同じ数字で組む

        Linux と macOS の名前付きの許し（棚が受け継がせる物）を比べる 前の作り方の控えや、許しを
        足した控えを使い回すと、戻す人が読めない控えや、読めるはずの無い人が読める控えが残り続ける
        Windows は真（DACL は呼ぶ側が比べる）
        """
        return native.safe_io_access_like_new(self._handle, reader.fileno(), asked)

    def stat(self, name: str) -> NameStatus:
        """``name`` の身元（リンクは辿らない） 無ければ ``FileNotFoundError``"""
        made = self._made.get(name)
        if made is not None:
            found = os.fstat(made)
            device, inode, size, touched = mark_of(found)
            return NameStatus(device, inode, size, found.st_mtime_ns, True, False, touched)
        return NameStatus(*native.safe_io_stat(self._handle, str(self.path), name))

    def remove_shelter(self, shelter: str, expected: NameStatus) -> None:
        """落ちた書き手が残した仮のフォルダ ``shelter`` を中ごと消す（Linux と macOS）

        ``expected`` は並べた後に :meth:`stat` で見た身元 消す時に同じ実体かを照らし、違えば
        消さずに ``OSError`` 見た後に同じ名前へ置かれた別の実体を消さない（#654 の CodeRabbit）
        """
        identity = (expected.device, expected.inode)
        native.safe_io_remove_shelter(self._handle, str(self.path), shelter, identity)

    def unlink(self, name: str) -> None:
        """``name`` を消す 無ければ ``FileNotFoundError``"""
        made = self._made.get(name)
        if made is not None:
            # 自分で作った物は作った時の手で消す 共有では名前で消すのを断られうる 手で消せなければ
            # 下の名前の道で消す どちらも、消すのを許さない共有で開いている手を放してから
            try:
                native.safe_io_discard(made)
            except OSError:
                self._let_go(name)
            else:
                self._let_go(name)
                return
        native.safe_io_unlink(self._handle, str(self.path), name)

    def find_leftovers(self) -> list[Path]:
        """照らして消す途中で落ちて残った仮のフォルダ（:meth:`remove_verified`）のうち、中に物が
        ある物の場所を返す 何も消さない

        移してから消すか戻すまでの間に落ちると、仮のフォルダに物が残る 残るのはほぼ必ず消す
        つもりだった自分の控えや写しで、人の物が入るのは落ちるのと同時に名前が替わった時だけ
        どちらも消さずに、次に同じフォルダで消す時に場所を知らせる（呼ぶ側が知らせる）
        消さないのは、アプリが作った物かを確かめる永続の記録を持つと、記録を消す所・信じる所に
        新しい競りが増え、許していない物を消す道まで出来るため（#667 の 3〜5 回目の講評）
        名前の形（:data:`_WITHDRAWING`）が合い、リンクでないフォルダで、十分に古い物
        （:data:`WITHDRAWING_STALE_SECONDS`）だけを見る 開けない物は中を確かめられないので知らせる
        並べられなければ空を返す（消す所そのものは続ける）
        中は持っている手から開いて見て、場所はその手の今の場所を返す（:meth:`remove_verified` と
        同じ形 分からなければ相対の道で、知らせる所が :func:`place_text` で書く） 名前の道
        ``self.path`` で開き直すと、親を改名された後は何も無い所を見て、残りを知らせから落とす
        （#667 の 9 回目の講評）
        """
        try:
            names = self.names()
        except OSError:
            return []
        limit = time.time_ns() - WITHDRAWING_STALE_SECONDS * 1_000_000_000
        left: list[Path] = []
        for name in names:
            if _WITHDRAWING.fullmatch(name) is None:
                continue
            try:
                found = self.stat(name)
            except OSError:
                continue
            if found.regular or found.link or found.mtime_ns >= limit:
                continue
            try:
                filled, now = native.safe_io_look_inside(self._handle, str(self.path), name)
            except FileNotFoundError:
                continue
            except OSError:
                # 開けない物は中を確かめられないので知らせる 場所は手が今も名前の道にある時だけ
                # その道で書く
                filled, now = True, str(self.path / name) if self._still_here() else None
            if filled:
                place = Path(now) if now is not None else Path(name)
                _log.warning("照らして消す途中で残った物を %s に残しています", place)
                left.append(place)
        return left

    def _still_here(self) -> bool:
        """持っている手が、今も名前の道 ``self.path`` にあるか"""
        try:
            self.verify()
        except OSError:
            return False
        return True

    def remove_verified(self, name: str, mark: tuple[int, int, int, int]) -> bool:
        """普通のファイル ``name`` を、印（:meth:`NameStatus.mark`）が ``mark`` の時だけ消す

        消せたら真 違う物なら消さずに偽 無ければ ``FileNotFoundError`` 名前で照らしてから名前で
        消すと、その間に同じ名前へ替えられた別の物（人の写しや新しい控え）を消す（#662）
        照らすのも消すのも 1 つの手で行う（:func:`sashimono.native.safe_io_remove_verified`
        Windows は開いた手に消す印を付け、Linux と macOS は自分だけの仮のフォルダへ移してから
        照らす） 照らした後に替わった物を元の名前へ戻せなければ、消さずに仮のフォルダに残し、
        その場所を載せて :class:`LeftInShelterError` を上げる
        """
        removed, left = native.safe_io_remove_verified(
            self._handle, str(self.path), name, mark, BETWEEN_CHECK_AND_REMOVE
        )
        if left is not None:
            # 分かれば今の絶対の道が返る（処理の間に親を改名されても実物を指す） 分からなければ
            # 仮のフォルダの中の道筋（相対の道）が返る 前の道 ``self.path`` へはつながない
            # つなげると、親を改名された後は何も無い場所を知らせる（#667 の 8 回目の講評）
            # 相対の道のまま渡し、知らせる所が :func:`place_text` で「場所が分からない」と書く
            place = Path(left)
            _log.warning("照らした後に替わった物を元の名前へ戻せず、%s に残しました", place)
            raise LeftInShelterError(
                errno.EEXIST,
                # 元の場所は名前だけで書く 親を改名された後は ``self.path`` が古い道になる
                f"照らした後に {name} が替わり、元の名前へ戻せなかったので残しました",
                str(place),
            )
        return removed

    def remove_empty(self, name: str, identity: tuple[int, int]) -> bool:
        """中の空のフォルダ ``name`` を、身元（:meth:`identity` と同じ形）が ``identity`` なら消す

        消せたら真 違う物なら消さずに偽 名前で照らしてから名前で消すと、その間に替えられた別の
        空のフォルダを消す（:func:`sashimono.native.safe_io_remove_empty_folder`）
        """
        return native.safe_io_remove_empty_folder(self._handle, str(self.path), name, identity)

    def names(self) -> list[str]:
        """中の名前を、開いたフォルダから並べる 並べられなければ ``OSError``

        名前で並べると、差し替えられたときに差し替えた先の名前を拾う 身元を開いたフォルダで
        見ても、並べた候補と食い違い、ある物を無いと読む
        """
        return native.safe_io_list(self._handle, str(self.path))

    def open_read(self, name: str) -> BinaryIO:
        """``name`` を読むために開く リンクは辿らない 無ければ ``FileNotFoundError``"""
        made = self._made.get(name)
        if made is not None:
            copied = os.dup(made)
            try:
                # 読み書きの位置は書いた手と共有で、書き終えた所にある
                os.lseek(copied, 0, os.SEEK_SET)
                return os.fdopen(copied, "rb")
            except BaseException:
                # 渡し終えるまでは誰も閉じない 開いたまま残すと、消した一時の控えが棚に残る
                with contextlib.suppress(OSError):
                    os.close(copied)
                raise
        number = native.safe_io_open_read(self._handle, str(self.path), name)
        return os.fdopen(number, "rb")

    def verify(self) -> None:
        """開いた場所に今あるのが、開いたフォルダのままかを照らす 違えば :class:`FolderSwappedError`

        書き終えて成功を返す前に呼ぶ Linux と macOS では、書いている間にフォルダを移されても
        開いた手を基準に書くので、書いた物は移した先に入る 照らさずに成功を返すと、指した場所に
        新しい中身が無いのに保存済みになる
        """
        try:
            same = native.safe_io_folder_is(self._handle, str(self.path))
        except OSError as exc:
            raise FolderSwappedError(f"フォルダが見つかりません: {self.path}") from exc
        if not same:
            raise FolderSwappedError(
                "書いている間にフォルダが移されました 書いた物は移した先に残っています: "
                f"{self.path}"
            )

    def sync(self) -> None:
        """フォルダの中で付けた名前をディスクへ書き切る

        書き切りの保存（:func:`~sashimono.core.io.atomic.write_atomic` の ``durable``）で使う
        """
        native.safe_io_sync_folder(self._handle)

    def identity(self) -> tuple[int, int]:
        """開いたフォルダの身元（装置・番号） 人が許したときのフォルダと比べるのに使う"""
        return native.safe_io_folder_identity(self._handle)

    def delete_if_unheld(self, name: str, expected: NameStatus) -> bool:
        """誰も開いていないときだけ消す 消せたら真

        別のアプリが開いたまま書いている物を消すと、その更新ごと失う 開いている人を
        確かめられない OS（macOS）や、確かめに失敗したときは消さない 開いた物の身元が
        ``expected``（並べたときに見た物）と違うときも消さない 見てから開くまでに同じ名前へ
        付け替えられた別の物を消さない
        """
        identity = (expected.device, expected.inode, expected.size, expected.mtime_ns)
        return native.safe_io_delete_if_unheld(self._handle, str(self.path), name, identity)


class PinnedFolder(Folder):
    """開いたまま持っているフォルダ :func:`pin_folder` が渡す"""

    def __init__(self, path: Path, handle: int, real: Path | None) -> None:
        super().__init__(path, handle, steady=sys.platform == "win32")
        self._real = real

    def verify(self) -> None:
        """その場所に今あるのが、開いたフォルダのままかを照らす

        違えば :class:`FolderSwappedError` Windows は開いた物の本当の場所も照らす
        """
        super().verify()
        if self._real is not None and _key(self._real) != _key(self.path):
            # 開いた時点でもうリンクの先だった（解決した後に差し替えられた）
            raise FolderSwappedError(f"フォルダの本当の場所が違います: {self._real}")


#: 今のスレッドで開いているフォルダ 内側（後に開いた物）が後ろ 書く側が同じフォルダを
#: 開き直さずに済むよう、押さえた物も、書く間だけ開いた物も載せる
_OPEN: ContextVar[tuple[Folder, ...]] = ContextVar("sashimono_open_folders", default=())


@contextlib.contextmanager
def pin_folder(path: Path) -> Iterator[PinnedFolder]:
    """``path`` のフォルダを開いたまま持つ 抜けるときに放す

    ``path`` はリンクを辿った後の場所を渡す（:meth:`Path.resolve`） 開けなければ ``OSError``
    途中にリンクがあっても ``OSError``（Linux と macOS は辿らずに開く Windows は本当の場所を照らす）
    持っている間に :func:`folder_of` で同じフォルダを求めると、この手が渡る
    """
    path = Path(path)
    handle = native.safe_io_open_folder(str(path), True)
    try:
        real = native.safe_io_folder_real_path(handle)
        pinned = PinnedFolder(path, handle, None if real is None else Path(real))
        pinned.verify()
        token = _OPEN.set((*_OPEN.get(), pinned))
        try:
            yield pinned
        finally:
            _OPEN.reset(token)
            pinned._open = False
            pinned._let_go()
    finally:
        native.safe_io_close_folder(handle)


@contextlib.contextmanager
def folder_of(path: Path, *, steady: bool = False) -> Iterator[Folder]:
    """``path`` のフォルダの手を渡す 押さえていればその手を、無ければ開いて抜けるときに閉じる

    書く側は、名前で書かずにここで受け取った手を通して書く 押さえた手を通さないと、
    Linux と macOS では、押さえている間に差し替えられた先へ書く

    ``steady`` を真にすると、Windows では開いている間このフォルダと上のフォルダの改名と削除を
    断る手で開く（:func:`pin_folder` と同じ開き方 リンクの照らしはしない） Windows の手は名前で
    作る・消す・並べるので、改名を止めないと、途中で差し替えた先を消す（控えの棚の整理
    #652 の CodeRabbit の指摘） Linux と macOS は手を基準にするので今までどおり開く
    """
    path = Path(path)
    key = _key(path)
    thread = threading.get_ident()
    hold = steady and sys.platform == "win32"
    for folder in reversed(_OPEN.get()):
        # 閉じた手とほかのスレッドの手は使わない スレッドが中身を引き継ぐ Python（3.14 の
        # 引き継ぐ設定など）では、押さえた手が子のスレッドに見え、親が閉じた後も使われうる
        # 閉じた番号は別のファイルやフォルダに使い回されるので、そこを書く先と取り違える
        # 改名を断る手を求められたら、改名を止めない手は使い回さない
        if (
            folder._open
            and folder._thread == thread
            and _key(folder.path) == key
            and (folder.steady or not hold)
        ):
            yield folder
            return
    handle = native.safe_io_open_folder(str(path), hold)
    try:
        opened = Folder(path, handle, steady=hold)
        token = _OPEN.set((*_OPEN.get(), opened))
        try:
            yield opened
        finally:
            _OPEN.reset(token)
            opened._open = False
            opened._let_go()
    finally:
        native.safe_io_close_folder(handle)


def is_pinned(path: Path) -> bool:
    """今のスレッドで ``path`` のフォルダを押さえているか（:func:`pin_folder` の中か）"""
    return _pinned_here(path) is not None


def _pinned_here(path: Path) -> PinnedFolder | None:
    key = _key(Path(path))
    thread = threading.get_ident()
    for folder in reversed(_OPEN.get()):
        if (
            isinstance(folder, PinnedFolder)
            and folder._open
            and folder._thread == thread
            and _key(folder.path) == key
        ):
            return folder
    return None


def verify_pinned(path: Path) -> None:
    """今のスレッドで ``path`` のフォルダを押さえていれば、差し替えられていないかを今照らす

    押さえていなければ何もしない 違えば :class:`FolderSwappedError`

    押さえた側（:func:`~sashimono.ai.safety.pinned`）は抜けるときにも照らすが、書いた側が
    それより先に「書き終えた」として次へ進む所（作品を保存済みとして退避を消す など）は、
    進む前にここで照らす 抜けるときの照らしで断られても、保存済みの印は付いたままになり、
    未保存の確かめが出ずに閉じられる（PR #638 の CodeRabbit の指摘）
    """
    key = _key(Path(path))
    thread = threading.get_ident()
    for folder in _OPEN.get():
        if (
            isinstance(folder, PinnedFolder)
            and folder._open
            and folder._thread == thread
            and _key(folder.path) == key
        ):
            folder.verify()


def _key(path: Path) -> str:
    """同じフォルダの手を使い回してよいかを見る鍵

    ``..`` は文字の上で畳まない リンクの下の ``..`` はリンクの先の親を指すので、畳むと別の
    フォルダの手を貸す（PR #638 の CodeRabbit の指摘） ``..`` を含む場所は書いたとおりの文字が
    同じときだけ使い回す
    """
    text = str(path)
    if ".." in Path(text).parts:
        return os.path.normcase(text)
    if text.startswith("\\\\?\\UNC\\"):
        text = "\\\\" + text[len("\\\\?\\UNC\\") :]
    elif text.startswith("\\\\?\\"):
        text = text[len("\\\\?\\") :]
    return os.path.normcase(os.path.normpath(text))
