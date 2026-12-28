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
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from pathlib import Path
from typing import BinaryIO, NamedTuple

from sashimono import native
from sashimono.core import userdirs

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
    "sweep_recorded_withdrawals",
    "verify_pinned",
    "withdrawal_index",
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
#: （:meth:`Folder.remove_verified`） 段の名前（``"checked"`` は照らした後 ``"sheltered"`` は
#: Linux と macOS で仮のフォルダへ移した後）を受け取る 外からは決まった順で割り込めないので、
#: 試験はここで替える アプリは入れない
BETWEEN_CHECK_AND_REMOVE: Callable[[str], object] | None = None

#: 照らして消す所（:meth:`Folder.remove_verified` Linux と macOS）が作る仮のフォルダの名前の形
#: 印はここ（:meth:`Folder.remove_verified`）が 16 進の数字で作る
#: 空のフォルダを消す所（:meth:`Folder.remove_empty` Linux と macOS）が照らす間に移す名前
#: （``.emptied``）も拾う 空でなかった時に元へ戻せないとその名前のまま残り、拾わないと中身の
#: ある物が知らされないまま隠れる（#667 の CodeRabbit の 2 回目の講評）
_WITHDRAWING = re.compile(r"\.sashimono-[0-9a-f]+\.(?:withdrawing|emptied)")

#: 仮のフォルダの横に置く控えの名前の形（仮のフォルダの名前に ``.json`` を足した物）
#: 中身は 1 行目が仮のフォルダの身元（装置と番号）、2 行目から元の名前のバイト列
#: Linux と macOS の照らして消す所（Rust の ``remove_verified``）が移す前に書き切る
_RECORD = re.compile(r"(\.sashimono-[0-9a-f]+\.(?:withdrawing|emptied))\.json")
#: 書きかけの控え（一時の名前） 書く側は作ってから付けるまで錠を持つ
_RECORD_PART = re.compile(r"\.sashimono-[0-9a-f]+\.(?:withdrawing|emptied)\.json\.part")


def _left_behind(place: Path, origin: Path | None = None) -> Path:
    """残した場所を記録に書いて返す 元の名前が分かれば一緒に書く"""
    if origin is None:
        _log.warning("照らして消す途中で残った物を %s に残しています", place)
    else:
        _log.warning("照らして消す途中で残った物（元は %s）を %s に残しています", origin, place)
    return place


def in_shelter(path: Path) -> bool:
    """``path`` が照らして消す途中で残った仮のフォルダか、その中の物か

    :meth:`Folder.sweep_withdrawing` が返す場所と、:class:`LeftInShelterError` の場所を、消せ
    なかった普通の控えと見分けて知らせるのに使う
    """
    return any(_WITHDRAWING.fullmatch(part) for part in (path.name, path.parent.name))


#: 控えの無い仮のフォルダ（形だけが合う物）を、落ちて残った物と見なすまでの時間（秒）
#: 控えのある物は錠で進行中かを見分けるので、この時間は使わない
WITHDRAWING_STALE_SECONDS = 10 * 60

#: 照らして消すフォルダの索引を置くフォルダの名前（退避の置き場の根 :func:`userdirs.state_root`
#: の下）
WITHDRAWAL_INDEX = "withdrawing"


def withdrawal_index() -> Path:
    """照らして消すフォルダの索引を置くフォルダ

    控えそのものは仮のフォルダの横（置き場の中）にある 索引は、起動の時にどのフォルダを見に
    行けばよいかを覚えるだけの物 ここへ書けなくても照らして消す所は止めない（記録に書いて
    続ける） 止めると、状態の置き場が読み取り専用や満杯なだけで、写しの取り消しや整理まで
    止まる（#667 の CodeRabbit の 4 回目の講評） 書けなかった時は、そのフォルダを次に片付ける
    時に拾う
    """
    return userdirs.state_root() / WITHDRAWAL_INDEX


#: Windows で控えを文字に直さずに開く印 ほかの OS には無い
_BINARY = getattr(os, "O_BINARY", 0)


class _Indexed(NamedTuple):
    """索引 1 件 どのフォルダ（身元つき）で、どの仮のフォルダを使うか"""

    entry: Path
    folder: Path
    identity: tuple[int, int]
    shelter: str


def _try_lock(number: int) -> bool:
    """開いた ``number`` に、待たずに錠（flock）を掛ける 掛けられなければ偽（使っている人がいる）

    Windows は控えを書かない（移さずに開いた手で消す）ので、いつも真
    """
    if sys.platform == "win32":
        return True
    import fcntl

    try:
        fcntl.flock(number, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _note_in_index(folder: Path, identity: tuple[int, int], shelter: str) -> int | None:
    """索引へ 1 件書き切り、錠を掛けたまま開いた番号を返す 書けなければ記録に書いて ``None``

    名前はサロゲートのまま ``\\u`` で書く（``ensure_ascii``） UTF-8 で読めないバイトを含む
    フォルダの名前でも、書く途中で止まらずに同じ名前へ戻せる（#667 の 4 回目の講評）
    """
    root = withdrawal_index()
    entry = root / f"{shelter}.json"
    body = json.dumps(
        {"folder": str(folder), "identity": list(identity), "shelter": shelter}, ensure_ascii=True
    ).encode("ascii")
    try:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        number = os.open(entry, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY, 0o600)
    except OSError as exc:
        _log.warning(
            "照らして消すフォルダの索引 %s を書けないので、索引なしで続けます: %s", root, exc
        )
        return None
    try:
        _try_lock(number)
        os.write(number, body)
        os.fsync(number)
    except OSError as exc:
        os.close(number)
        with contextlib.suppress(OSError):
            entry.unlink()
        _log.warning(
            "照らして消すフォルダの索引 %s を書けないので、索引なしで続けます: %s", entry, exc
        )
        return None
    return number


def _drop_from_index(entry: Path) -> None:
    """索引の 1 件を消す 消せなくても止めない（次の起動でもう 1 度見る）"""
    with contextlib.suppress(OSError):
        entry.unlink(missing_ok=True)


def _indexed() -> list[_Indexed]:
    """索引をすべて読む 読めない物は飛ばす（消さずに残す）"""
    try:
        entries = sorted(withdrawal_index().glob("*.json"))
    except OSError:
        return []
    found: list[_Indexed] = []
    for entry in entries:
        try:
            body = json.loads(entry.read_text(encoding="ascii"))
            device, inode = body["identity"]
            shelter = str(body["shelter"])
            if _WITHDRAWING.fullmatch(shelter) is None:
                continue
            found.append(_Indexed(entry, Path(body["folder"]), (int(device), int(inode)), shelter))
        except (OSError, ValueError, KeyError, TypeError):
            _log.warning("照らして消すフォルダの索引 %s を読めないので飛ばします", entry)
    return found


def sweep_recorded_withdrawals() -> list[Path]:
    """索引（:func:`withdrawal_index`）にあるフォルダを、候補の有無によらずすべて片付ける

    起動の時に呼ぶ 移した直後に落ちた物は、そのフォルダを次に片付けるまで見つからない
    そのフォルダに消す候補が無いと片付けが起きず、ずっと知らされない 索引から拾えば知らせられる
    残した場所を返す

    索引を消すのは、そのフォルダの控えが無くなった事を確かめた時か、フォルダが無くなったか
    別の物へ替わった事を確かめた時だけ 一時的に開けない（権限が外れているなど）時は残し、
    次の起動でもう 1 度見る 1 度開けなかっただけで消すと、権限が戻っても見に行かない
    （#667 の 4 回目の講評） 錠を取れない索引は処理の途中なので触らない
    """
    left: list[Path] = []
    for indexed in _indexed():
        try:
            number = os.open(indexed.entry, os.O_RDONLY | _BINARY)
        except OSError:
            continue
        try:
            if not _try_lock(number):
                continue
            found, done = _sweep_indexed(indexed)
            left.extend(place for place in found if place not in left)
            # Linux と macOS は錠を持ったまま消す（閉じてから消すと、その間に始めた処理の索引を
            # 消しうる） Windows は開いた物を消せないので閉じてから消す
            if done and sys.platform != "win32":
                _drop_from_index(indexed.entry)
        finally:
            os.close(number)
        if done and sys.platform == "win32":
            _drop_from_index(indexed.entry)
    return left


def _sweep_indexed(indexed: _Indexed) -> tuple[list[Path], bool]:
    """索引 1 件のフォルダを片付ける 返すのは（残した場所, 索引を消してよいか）

    消してよいのは、控えが無くなった事か、フォルダが無くなったか別の物へ替わった事を確かめた時
    """
    try:
        with folder_of(indexed.folder) as held:
            if held.identity() != indexed.identity:
                _log.warning(
                    "照らして消したフォルダ %s が別の物へ替わったので、索引を消します",
                    indexed.folder,
                )
                return [], True
            left = held.sweep_withdrawing()
            return left, f"{indexed.shelter}.json" not in held.names()
    except FileNotFoundError:
        _log.warning("照らして消したフォルダ %s が無いので、索引を消します", indexed.folder)
        return [], True
    except OSError as exc:
        _log.warning(
            "照らして消したフォルダ %s を今は見られないので、次に見ます: %s", indexed.folder, exc
        )
    return [], False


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
        """
        if sys.platform == "win32":
            return self.create(name, private=True, access=owner_only_access())
        return self.create(name, private=True, shelter=shelter)

    def rename(self, source: str, target: str, *, replace: bool) -> None:
        """``source`` を ``target`` へ付け替える

        ``replace`` が偽なら、``target`` が既にあるときに置き換えずに ``FileExistsError``
        """
        native.safe_io_rename(self._handle, str(self.path), source, target, replace)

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
        身元が ``expected`` の物だけを置く 先があれば ``FileExistsError``
        """
        inherited, applied, private = native.safe_io_place_inherited(
            self._handle, str(self.path), source, target, expected, mode, STOP_BEFORE_PLACING
        )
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
        native.safe_io_unlink(self._handle, str(self.path), name)

    def sweep_withdrawing(self) -> list[Path]:
        """照らして消す途中で落ちて残った仮のフォルダ（:meth:`remove_verified`）を片付ける

        移してから消すか戻すまでの間に落ちると、仮のフォルダが残る 中に物があれば、それは
        元の名前から消えた物（消すと決めた写しや控え、照らした後に替わった人の物）なので、
        消さずに場所を記録に書いて返す 呼ぶ側が知らせる（#667 の CodeRabbit の指摘）

        扱うのは横に控え（:data:`_RECORD`）のある仮のフォルダ 控えは仮のフォルダ自身の身元を
        持ち、照らす所が錠を持つ（:meth:`_settle_record`） 錠を取れない控えは処理の途中なので
        触らない 空の物を消すのは、控えの身元と開いた物の身元が合う時だけ 形と古さだけで選ぶと、
        利用者が許した一覧の項目を消す道で、許していない同じ形の空のフォルダまで消す（3 回目と
        4 回目の講評）

        控えの無い同じ形の物は消さない 中身があって十分に古ければ（:data:`WITHDRAWING_STALE_SECONDS`
        古さは開いた手から取る）場所を知らせる 並べられなければ何もせずに空を返す（消す所
        そのものは続ける）
        """
        try:
            names = self.names()
        except OSError:
            return []
        left: list[Path] = []
        recorded: set[str] = set()
        for name in names:
            if _RECORD_PART.fullmatch(name) is not None:
                self._drop_part(name)
                continue
            matched = _RECORD.fullmatch(name)
            if matched is None:
                continue
            recorded.add(matched.group(1))
            left.extend(self._settle_record(name, matched.group(1)))
        limit = time.time_ns() - WITHDRAWING_STALE_SECONDS * 1_000_000_000
        for name in names:
            if _WITHDRAWING.fullmatch(name) is None or name in recorded:
                continue
            try:
                found = self.stat(name)
            except OSError:
                continue
            if found.regular or found.link:
                continue
            place = self.path / name
            try:
                with folder_of(place) as shelter:
                    if shelter.written_ns() >= limit:
                        continue
                    inside = shelter.names()
            except FileNotFoundError:
                continue
            except OSError:
                # 開けない物は中を確かめられない 消さずに場所を知らせる
                left.append(_left_behind(place))
                continue
            if inside:
                left.append(_left_behind(place))
        return left

    def _settle_record(self, record: str, shelter: str) -> list[Path]:
        """控え ``record`` の仮のフォルダ ``shelter`` を片付ける 残した場所を返す

        控えを消すのは、仮のフォルダが無い事を確かめた時か、同じ名前の物が控えの身元と違う
        （アプリが作った物ではない）と確かめた時か、空の仮のフォルダを消せた時だけ 一時的に
        開けない時は控えを残し、次にやり直す（#667 の 4 回目の講評）
        """
        try:
            reader = self.open_read(record)
        except OSError:
            return []
        with reader:
            if not _try_lock(reader.fileno()):
                return []
            try:
                head, _, origin_bytes = reader.read().partition(b"\n")
                device, inode = (int(part) for part in head.split())
            except (OSError, ValueError):
                _log.warning("照らして消す途中の控え %s を読めないので残します", self.path / record)
                return []
            expected = (device, inode)
            origin = self.path / os.fsdecode(origin_bytes)
            place = self.path / shelter
            try:
                with folder_of(place) as opened:
                    identity = opened.identity()
                    inside = opened.names()
            except FileNotFoundError:
                # 仮のフォルダは消し終えた（控えを消す前に止まった）
                self._drop_record(record)
                return []
            except OSError as exc:
                _log.warning("照らして消す途中の %s を今は開けないので、次に見ます: %s", place, exc)
                return []
            if identity != expected:
                # 同じ名前の別の物 アプリが作った物ではないので触らない 作った物の行方は分からない
                _log.warning(
                    "照らして消す途中の %s が別の物へ替わっていたので触りません（元は %s）",
                    place,
                    origin,
                )
                self._drop_record(record)
                return []
            if inside:
                # 中の物は元の名前から消えた物なので残して知らせる 控えは知らせ終えるまで残す
                return [_left_behind(place, origin)]
            try:
                removed = self.remove_empty(shelter, identity)
            except LeftInShelterError as exc:
                # 照らす間の名前から戻せずに残った 控えをその名前へ移し、次もそこを見る
                moved = Path(exc.filename)
                self._move_record(record, moved.name, identity, origin_bytes)
                return [_left_behind(moved, origin)]
            except OSError as exc:
                _log.warning("照らして消す途中の空の %s を消せないので、次に見ます: %s", place, exc)
                return [_left_behind(place, origin)]
            if not removed:
                # 照らす名前へ移せない所（排他の改名が無い Linux と macOS）など 控えは残して次に見る
                return [_left_behind(place, origin)]
            self._drop_record(record)
            return []

    def _close_note(self, note: int, shelter: str) -> None:
        """索引の錠を外す 控えが残っていなければ（片付け終えた）索引も消す"""
        try:
            self.stat(f"{shelter}.json")
        except FileNotFoundError:
            _drop_from_index(withdrawal_index() / f"{shelter}.json")
        except OSError:
            pass
        finally:
            os.close(note)

    def _drop_part(self, name: str) -> None:
        """書く途中で落ちて残った控えの一時の名前 ``name`` を消す

        書く側は作ってから付けるまで錠を持つので、錠を取れた物は書き途中ではない 消すのは
        錠を取った物と同じ実体の時だけ（開いた後に同じ名前へ替えられた物は消さない） Windows は
        控えを書かないので触らない
        """
        if sys.platform == "win32":
            return
        try:
            reader = self.open_read(name)
        except OSError:
            return
        with reader:
            if not _try_lock(reader.fileno()):
                return
            held = os.fstat(reader.fileno())
            try:
                now = self.stat(name)
            except OSError:
                return
            if (now.device, now.inode) != (held.st_dev, held.st_ino):
                return
            with contextlib.suppress(OSError):
                # 錠を持ったまま消す 閉じてから消すと、その間に作られた書きかけを消しうる
                self.unlink(name)

    def _drop_record(self, record: str) -> None:
        """控えを消す 消せなくても止めない（次の片付けでもう 1 度見る）"""
        with contextlib.suppress(OSError):
            self.unlink(record)

    def _move_record(
        self, record: str, shelter: str, identity: tuple[int, int], origin: bytes
    ) -> None:
        """控えを、仮のフォルダが今ある名前 ``shelter`` の物へ書き換える

        新しい控えを一時の名前で書き切って付けてから、古い控えを消す 先に古い方を消すと、
        書き換える途中で止まった時に控えが無くなる（#667 の 4 回目の講評） 書けなければ
        古い控えを残す（次の片付けで、元の名前の仮のフォルダが無いので消える）
        """
        target = f"{shelter}.json"
        temporary = f"{target}.part"
        try:
            with self.create(temporary, private=True) as stream:
                # 付けるまで錠を持つ 片付けは錠を取れない書きかけを消さない（:meth:`_drop_part`）
                _try_lock(stream.fileno())
                stream.write(f"{identity[0]} {identity[1]}\n".encode("ascii") + origin)
                stream.flush()
                os.fsync(stream.fileno())
            self.rename(temporary, target, replace=False)
            self.sync()
        except OSError as exc:
            _log.warning("照らして消す途中の控えを %s へ書き換えられません: %s", target, exc)
            with contextlib.suppress(OSError):
                self.unlink(temporary)
            return
        self._drop_record(record)

    def remove_verified(self, name: str, mark: tuple[int, int, int, int]) -> bool:
        """普通のファイル ``name`` を、印（:meth:`NameStatus.mark`）が ``mark`` の時だけ消す

        消せたら真 違う物なら消さずに偽 無ければ ``FileNotFoundError`` 名前で照らしてから名前で
        消すと、その間に同じ名前へ替えられた別の物（人の写しや新しい控え）を消す（#662）
        照らすのも消すのも 1 つの手で行う（:func:`sashimono.native.safe_io_remove_verified`
        Windows は開いた手に消す印を付け、Linux と macOS は自分だけの仮のフォルダへ移してから
        照らす） 照らした後に替わった物を元の名前へ戻せなければ、消さずに仮のフォルダに残し、
        その場所を記録に書いて :class:`LeftInShelterError` を上げる
        """
        shelter = f".sashimono-{secrets.token_hex(8)}.withdrawing"
        # Linux と macOS は、起動の時に見に行くフォルダを索引へ書く 書けなくても続ける
        # 控えそのもの（仮のフォルダの横）は Rust の側が移す前に書き切る
        note = None
        if sys.platform != "win32":
            note = _note_in_index(self.path, self.identity(), shelter)
        try:
            removed, left = native.safe_io_remove_verified(
                self._handle, str(self.path), name, mark, shelter, BETWEEN_CHECK_AND_REMOVE
            )
        finally:
            if note is not None:
                self._close_note(note, shelter)
        if left is not None:
            # 控えと索引は残す 知らせを見逃しても、次の起動で同じ場所をもう 1 度知らせる
            place = self.path / left
            _log.warning("照らした後に替わった物を元の名前へ戻せず、%s に残しました", place)
            raise LeftInShelterError(
                errno.EEXIST,
                f"照らした後に {self.path / name} が替わり、元の名前へ戻せなかったので残しました",
                str(place),
            )
        return removed

    def remove_empty(self, name: str, identity: tuple[int, int]) -> bool:
        """中の空のフォルダ ``name`` を、身元（:meth:`identity` と同じ形）が ``identity`` なら消す

        消せたら真 違う物なら消さずに偽 名前で照らしてから名前で消すと、その間に替えられた別の
        空のフォルダを消す（:func:`sashimono.native.safe_io_remove_empty_folder`）
        Linux と macOS で照らすために移した先から元の名前へ戻せなかった時は、消す所が返した
        実際の場所を ``filename`` に持つ :class:`LeftInShelterError` を上げる 元の名前に今ある
        物で場所を決めると、別の物が置かれた時に残した物と違う場所を知らせる（3 回目の講評）
        """
        removed, left = native.safe_io_remove_empty_folder(
            self._handle, str(self.path), name, identity
        )
        if left is not None:
            place = self.path / left
            _log.warning(
                "空のフォルダ %s を元の名前へ戻せず、%s に残しました", self.path / name, place
            )
            raise LeftInShelterError(
                errno.ENOTEMPTY,
                f"{self.path / name} を照らす間に元の名前へ戻せなかったので残しました",
                str(place),
            )
        return removed

    def names(self) -> list[str]:
        """中の名前を、開いたフォルダから並べる 並べられなければ ``OSError``

        名前で並べると、差し替えられたときに差し替えた先の名前を拾う 身元を開いたフォルダで
        見ても、並べた候補と食い違い、ある物を無いと読む
        """
        return native.safe_io_list(self._handle, str(self.path))

    def open_read(self, name: str) -> BinaryIO:
        """``name`` を読むために開く リンクは辿らない 無ければ ``FileNotFoundError``"""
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

    def written_ns(self) -> int:
        """開いたフォルダその物の更新時刻（1970 年からのナノ秒）

        名前で見ると、見た物と後で開いた物が替えられて別になりうる 古さと身元を同じ手から取る
        （:meth:`sweep_withdrawing`）
        """
        return native.safe_io_folder_written(self._handle)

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
