"""AI の保存で、前の版で開ける写し（.bak）を本体より先に取り、本体の結果に合わせて始末する（#610）

古い形式の作品を新しい形式で上書きする前に、前の版で開ける写し（``名前.sme.bak``）を残す
（:func:`~sashimono.core.io.serialize.keep_pre_upgrade_copy`） AI の保存では次の決まりで扱う
（PR #638 の CodeRabbit の指摘）

- 写しは本体を置く前に、人が許した作品から押さえた手で写して取る 置いてから取ると、その間に
  止まったとき、前の版へ戻しても開ける物が残らない
- 写しを作れなければ保存しない 写しが無いまま新しい形式で上書きすると、前の版へ戻した人が
  作品を開けず、同じ保存を繰り返しても新しい形式からは写しが作られない
- 前の写しは消さずに隠れた名前（``.<名前>.sme.bak.<印>.previous``）へ退けておく 本体を置けたら
  消し、置けなかったら元の名前へ戻す 先に写しを書き換えたまま本体の保存が断られると、保存は
  何も変えていないのに前の復旧点だけ失う 戻すときは、今の写しがこの保存で作った物のときだけ
  退ける ほかの書き手が置いた新しい写しは潰さない 戻せなければ、退けた名前と戻し方を知らせる
- 途中で止まって隠れた名前が残ったら、次の保存で回収する 写しが無ければ残った物を前の写しと
  して扱い（本体を置けなければ元の名前へ戻る）、写しがあれば残った物を知らせる
"""

from __future__ import annotations

import errno
import re
import tempfile
import uuid
from pathlib import Path

from sashimono.core.i18n import tr
from sashimono.core.io.atomic import Expected, copy_out_of_folder, verify_folder
from sashimono.core.io.folder_pin import Folder, folder_of, verify_pinned
from sashimono.core.io.serialize import (
    PRE_UPGRADE_SUFFIX,
    is_older_format,
    keep_pre_upgrade_copy,
)

__all__ = ["PreUpgradeCopy"]

#: 退けた前の写しの名前の後ろ
_PREVIOUS_SUFFIX = ".previous"
#: この保存で作った写しを、戻すときに退ける名前の後ろ
_DISCARD_SUFFIX = ".discard"


class PreUpgradeCopy:
    """本体より先に取った前の版で開ける写しと、退けた前の写し"""

    def __init__(self, copy: Path) -> None:
        #: 写しの場所（``名前.sme.bak``）
        self.copy = copy
        #: 退けた前の写しの隠れた名前 前の写しが無かったなら ``None``
        self.previous: str | None = None
        #: この保存で作った写しの身元（装置・番号・大きさ・更新時刻） 番号だけだと、消された後に
        #: 同じ番号で作られたほかの書き手の写しを自分の物と取り違える（Linux は番号をすぐ使い回す）
        self.ours: tuple[int, int, int, int] | None = None
        #: 保存の知らせに添える言葉（回収できずに残っている隠れた名前）
        self.note = ""

    @classmethod
    def take(cls, path: Path, approved: Expected) -> PreUpgradeCopy | None:
        """許した作品（``path``）が古い形式なら、本体を置く前に写しを取る 要らなければ ``None``

        許した後に作品やフォルダが変われば :class:`~sashimono.core.io.atomic.TargetChangedError`
        写しを作れなければ ``OSError`` どちらも保存を断る
        """
        if approved.identity is None:
            return None
        # 許したときのフォルダと、押さえたフォルダが同じか 違えば控えにも触らない
        verify_folder(path, approved)
        verify_pinned(path.parent)
        copy = path.with_name(path.name + PRE_UPGRADE_SUFFIX)
        with tempfile.TemporaryDirectory(
            prefix="sashimono-before-", ignore_cleanup_errors=True
        ) as scratch:
            snapshot = Path(scratch) / path.name
            copy_out_of_folder(path, snapshot, identity=approved.identity)
            if not is_older_format(snapshot):
                return None
            kept = cls(copy)
            kept._set_aside()
            try:
                made = keep_pre_upgrade_copy(path, snapshot)
                if made is None:
                    # 写した中身を読み直せなかった 写しが無いまま上書きしない
                    raise OSError(errno.EIO, f"写した作品を読み直せませんでした: {snapshot}")
                with folder_of(copy.parent) as folder:
                    found = folder.stat(copy.name)
                kept.ours = (found.device, found.inode, found.size, found.mtime_ns)
            except OSError as exc:
                problem = kept._restore()
                raise OSError(
                    exc.errno,
                    tr(
                        "前の版で開ける写し（{name}）を作れないので、新しい形式では保存しません:"
                        " {error}",
                        name=copy.name,
                        error=exc,
                    )
                    + problem,
                ) from exc
        return kept

    def settle(self, *, placed: bool) -> None:
        """本体を置けたら（真）退けた前の写しを消し、置けなかったら（偽）元の名前へ戻す

        置けたときに消せなくても上げない（隠れた名前は次の保存で知らせる） 戻せなければ
        ``OSError``（退けた名前と戻し方を文に入れる）
        """
        if placed:
            if self.previous is not None:
                try:
                    with folder_of(self.copy.parent) as folder:
                        folder.unlink(self.previous)
                except OSError:
                    pass
            return
        problem = self._restore()
        if problem:
            raise OSError(errno.EIO, problem.strip())

    def _set_aside(self) -> None:
        """前の写しを隠れた名前へ退ける 前に止まって残った隠れた名前を回収する"""
        shape = re.compile(
            r"\." + re.escape(self.copy.name) + r"\.[0-9a-f]{8}" + re.escape(_PREVIOUS_SUFFIX)
        )
        with folder_of(self.copy.parent) as folder:
            try:
                left = sorted(name for name in folder.names() if shape.fullmatch(name))
            except OSError:
                left = []
            if left and not _exists(folder, self.copy.name):
                # 写しが無いまま退けた物が残っている（退けた後、新しい写しを置く前に止まった）
                # 一番新しい物を前の写しとして引き継ぐ 本体を置けなければ元の名前へ戻る
                newest = max(left, key=lambda name: folder.stat(name).mtime_ns)
                left.remove(newest)
                self.previous = newest
            else:
                hidden = f".{self.copy.name}.{uuid.uuid4().hex[:8]}{_PREVIOUS_SUFFIX}"
                try:
                    folder.rename(self.copy.name, hidden, replace=False)
                except FileNotFoundError:
                    pass
                else:
                    self.previous = hidden
        if left:
            self.note = tr(
                "（前の版で開ける写しを退けた物が {count} 本残っている 要らなければ消してください:"
                " {name}）",
                count=len(left),
                name=self.copy.parent / left[0],
            )

    def _restore(self) -> str:
        """退けた前の写しを元の名前へ戻す 戻せなければ知らせる言葉を返す（戻せたら空）"""
        if self.previous is None:
            # 前の写しは無かった この保存で作った写しは、変わっていない本体の正しい写しなので残す
            return ""
        try:
            with folder_of(self.copy.parent) as folder:
                if self.ours is not None and not self._discard_ours(folder):
                    raise FileExistsError(
                        errno.EEXIST, f"{self.copy.name} はほかの書き手が置き直していました"
                    )
                folder.rename(self.previous, self.copy.name, replace=False)
        except OSError as exc:
            return " " + tr(
                "前の写しを {name} へ戻せなかった 退けた写しは {hidden} に残っている 前の版で"
                "開くには、その名前を {name} へ変えてください（{error}）",
                name=self.copy.name,
                hidden=self.copy.parent / self.previous,
                error=exc,
            )
        return ""

    def _discard_ours(self, folder: Folder) -> bool:
        """この保存で作った写しだけを退けて消す 今の写しがほかの書き手の物なら触らずに偽

        名前で確かめてから消すと、その間に置き直された物を消す 置き換えない改名で自分だけが
        知る名前へ移し、移した物がこの保存の物かを照らす
        """
        hidden = f".{self.copy.name}.{uuid.uuid4().hex[:8]}{_DISCARD_SUFFIX}"
        try:
            folder.rename(self.copy.name, hidden, replace=False)
        except FileNotFoundError:
            return True
        moved = folder.stat(hidden)
        if (moved.device, moved.inode, moved.size, moved.mtime_ns) != self.ours:
            folder.rename(hidden, self.copy.name, replace=False)
            return False
        folder.unlink(hidden)
        return True


def _exists(folder: Folder, name: str) -> bool:
    try:
        folder.stat(name)
    except FileNotFoundError:
        return False
    return True
