"""照らして消す所（``Folder.remove_verified``）が、替わった物を元の名前へ戻せない置き場の差し込み

Linux と macOS は、照らした後に替わった物を置き換えない改名かハードリンクで元の名前へ戻す
どちらも使えない置き場（NFS など）では、戻さずに仮のフォルダへ残して場所を知らせるのが正しい
動き CI のディスクはどちらも使えるので、差し込まないと「残した時」の試験は通らない道になり、
戻る事を前提にした試験は使えない置き場で落ちる（#667 の CodeRabbit が 3 回続けて指摘した）

差し込み方は、仮のフォルダへ移した直後（試験の口の ``"sheltered"``）に親のフォルダを
読むだけにする 元の名前へ戻す改名もハードリンクも書く権利で断られ、使えない置き場と同じく
残す 本番の口は増やさない（今ある試験の口 :data:`folder_pin.BETWEEN_CHECK_AND_REMOVE` の後に
足すだけ） 消せた時と戻さなかった時に Rust が消す空の仮のフォルダは、親を読むだけにした
せいで消せないので、使えない置き場と同じになるよう呼んだ後に片付ける

``SASHIMONO_TEST_NO_WAY_BACK=1`` で全部の試験に差し込む（``tests/conftest.py``） 戻る事を
前提にした試験を洗い出すのに使う
"""

from __future__ import annotations

import contextlib
import os
import stat
import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from sashimono import native
from sashimono.core.io import folder_pin

#: 差し込みを全部の試験に入れる印の環境変数
EVERYWHERE = "SASHIMONO_TEST_NO_WAY_BACK"


def block_putting_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """照らして消す所が、替わった物を元の名前へ戻せない置き場として振る舞うようにする"""
    if sys.platform == "win32":
        pytest.skip("Windows は移さずに開いた手で消すので、戻す所が無い")
    real = native.safe_io_remove_verified

    def blocked(
        handle: int,
        folder: str,
        name: str,
        expected: tuple[int, int, int, int],
        between: Callable[[str], object] | None = None,
    ) -> tuple[bool, str | None]:
        parent = Path(folder)
        mode = stat.S_IMODE(parent.stat().st_mode)
        # 片付けるのはこの呼び出しで作った物だけ 前からある残り（試験が置いた物）は消さない
        before = set(parent.glob(".sashimono-*.withdrawing"))

        def hook(stage: str) -> None:
            if between is not None:
                between(stage)
            if stage == "sheltered":
                parent.chmod(mode & ~0o222)

        try:
            return real(handle, folder, name, expected, hook)
        finally:
            parent.chmod(mode)
            for shelter in set(parent.glob(".sashimono-*.withdrawing")) - before:
                with contextlib.suppress(OSError):
                    shelter.rmdir()

    monkeypatch.setattr(native, "safe_io_remove_verified", blocked)


def kept_or_left(
    original: Path,
    left: Sequence[Path],
    holds: Callable[[Path], bool],
    *,
    blocked: bool,
) -> Path | None:
    """替わった物が元の名前へ戻ったか、仮のフォルダに残って場所が知らされたかを見る

    戻せた時は ``original`` に替わった物があり（``holds`` が真）、残した場所は無い 戻せない
    置き場（``blocked`` か、本当に使えない置き場）では、元の名前に物が無く、``left`` の 1 つに
    替わった物がある 残した場所を返す（戻せた時は無し）
    """
    if left:
        [place] = left
        assert folder_pin.in_shelter(place)
        assert holds(place), f"残した場所 {place} に替わった物が無い"
        assert not os.path.lexists(original)
        return place
    if blocked:
        if sys.platform != "win32" and os.geteuid() == 0:
            pytest.skip("管理者は読むだけのフォルダにも書けるので、戻せない置き場を作れない")
        pytest.fail("戻せない置き場なのに元の名前へ戻した")
    assert holds(original), f"元の名前 {original} に替わった物が無い"
    return None
