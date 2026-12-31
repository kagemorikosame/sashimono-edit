"""確かめた場所へだけ書くための守り（B1 #327）

- 仮のファイルは必ず新しく作る（``core.io.atomic``） 先に置かれた同じ名前の物の中身へは書かない
- 確かめたフォルダを、書き終えるまで差し替えさせない（``core.io.folder_pin``）

AI の保存と書き出しはこの 2 つに乗っている ここが落ちると、確かめた後にフォルダや仮の
ファイルの名前を差し替えられたとき、確かめていない所や元の素材の中身へ書く
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any

import pytest

from sashimono import native
from sashimono.core.io import atomic, serialize
from sashimono.core.io.atomic import (
    Expected,
    TargetChangedError,
    copy_atomic,
    expect_now,
    write_atomic,
)
from sashimono.core.io.folder_pin import (
    Folder,
    FolderSwappedError,
    Moved,
    NameStatus,
    folder_of,
    pin_folder,
    verify_pinned,
)
from sashimono.core.io.serialize import save_project
from sashimono.core.io.subtitles import save_subtitles
from sashimono.core.model import Project


def _hard_link(link: Path, target: Path) -> None:
    try:
        os.link(target, link)
    except OSError as exc:
        pytest.skip(f"ハードリンクを作れない: {exc}")


def _seen(path: Path) -> NameStatus:
    """片付けが並べたときに見る身元（押さえた手で見る）"""
    with folder_of(path.parent) as folder:
        return folder.stat(path.name)


class _FixedMark:
    """仮のファイルの名前の印を決め打ちにする 先回りして同じ名前を置く試験のため"""

    hex = "0a1b2c3d" + "0" * 24


class TestScratchIsAlwaysNew:
    def test_a_planted_scratch_name_is_not_written_into(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、仮のファイルの名前に元の素材へのハードリンクを先に置かれたとき、
        # 保存の中身でその素材を上書きする
        original = tmp_path / "素材.mp4"
        original.write_bytes(b"original")
        target = tmp_path / "作品.sme"
        monkeypatch.setattr(uuid, "uuid4", lambda: _FixedMark())
        planted = tmp_path / f"作品.sme.{_FixedMark.hex[:8]}{atomic.WRITING_SUFFIX}"
        _hard_link(planted, original)

        with pytest.raises(FileExistsError):
            write_atomic(target, "保存の中身")
        assert original.read_bytes() == b"original"
        # 先に置かれていた物は自分の物ではないので片付けない（消すと人の物を消す）
        assert planted.exists()
        assert not target.exists()

    def test_copying_writes_a_new_file_and_says_which(self, tmp_path: Path) -> None:
        # 壊れると、書き出した動画を書き出し先へ写した後に、名前の先が自分の書いた物か照らせない
        source = tmp_path / "仮.mp4"
        source.write_bytes(b"x" * (3 << 20))
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"previous export")
        written = copy_atomic(source, target)
        now = target.stat()
        assert (now.st_dev, now.st_ino) == (written.st_dev, written.st_ino)
        assert target.read_bytes() == source.read_bytes()
        assert sorted(path.name for path in tmp_path.iterdir()) == ["仮.mp4", "完成.mp4"]

    def test_copying_over_a_hard_link_leaves_the_linked_file_alone(self, tmp_path: Path) -> None:
        # 壊れると（開いて上書きすると）、書き出し先が元の素材へのハードリンクだったとき素材が壊れる
        original = tmp_path / "素材.mp4"
        original.write_bytes(b"original")
        link = tmp_path / "完成.mp4"
        _hard_link(link, original)
        source = tmp_path / "仮.mp4"
        source.write_bytes(b"new")
        copy_atomic(source, link)
        assert link.read_bytes() == b"new"
        assert original.read_bytes() == b"original"


def _holders_can_be_seen() -> bool:
    """この機械で、開いている人を確かめて片付けられるか（_delete_if_unheld #610）

    Windows は共有を許さない開き方で、Linux は書き込みのリースで確かめる macOS は手段が無い
    Linux でもリースを切った機械（fs.leases-enable=0）では取れないので、使い捨てのファイルで
    実際に取れるかを見る 取れない所で片付けを求める試験を走らせると、守りどおりに残したのを
    壊れたと読む
    """
    if sys.platform == "win32":
        return True
    if sys.platform != "linux":
        return False
    import importlib
    import tempfile

    control = importlib.import_module("fcntl")
    with tempfile.TemporaryDirectory() as folder:
        probe = Path(folder) / "probe"
        probe.write_bytes(b"")
        number = os.open(probe, os.O_RDONLY)
        try:
            control.fcntl(number, control.F_SETLEASE, control.F_WRLCK)
        except OSError:
            return False
        finally:
            os.close(number)
    return True


#: 残した前のファイルを片付けで消すのは、開いている人を確かめられる所だけ（上の関数）
#: 本数を数える試験は、確かめられない所では走らせない
_HOLDERS_SEEN = _holders_can_be_seen()
_HOLDERS_UNSEEN = pytest.mark.skipif(
    not _HOLDERS_SEEN, reason="開いている人を確かめられないので片付けない"
)


class TestTheTargetIsAsExpected:
    """許したときの書く先の身元（:class:`Expected`）と、名前を付ける所で照らす（#327）"""

    def test_a_name_that_appears_after_approval_is_not_replaced(self, tmp_path: Path) -> None:
        # 壊れると、許したときは無かった名前のファイル（別のアプリが作った物）を置き換えて消す
        target = tmp_path / "完成.mp4"
        expect = expect_now(target)
        target.write_bytes(b"other app")
        with pytest.raises(TargetChangedError, match="前のファイルを残しました"):
            write_atomic(target, "新しい中身", expect=expect)
        assert target.read_bytes() == b"other app"
        assert [path.name for path in tmp_path.iterdir()] == ["完成.mp4"]

    def test_a_file_changed_after_approval_is_not_replaced(self, tmp_path: Path) -> None:
        # 壊れると、人が置き換えを許したときの中身ではなく、その後に書き換わった中身を消す
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"previous")
        expect = expect_now(target)
        target.write_bytes(b"changed afterwards")
        source = tmp_path / "仮.bin"
        source.write_bytes(b"new")
        with pytest.raises(TargetChangedError):
            copy_atomic(source, target, expect=expect)
        assert target.read_bytes() == b"changed afterwards"

    def test_a_file_put_between_the_check_and_the_placing_is_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、身元を照らしてから名前を付けるまでの間に別のアプリが置いたファイルを、
        # 許していないまま上書きして消す（Codex の P1 照らしと置き方が別の操作だった）
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"approved")
        expect = expect_now(target)
        interjected: list[str] = []

        def interject(
            real: Callable[[Path, Path], Moved | None],
        ) -> Callable[[Path, Path], Moved | None]:
            def wrapped(temporary: Path, path: Path) -> Moved | None:
                if not interjected:
                    # 照らした後、名前を付ける直前に別のアプリが書く先へ新しいファイルを置いた
                    interjected.append("x")
                    other = tmp_path / "別のアプリ.tmp"
                    other.write_bytes(b"other app")
                    other.replace(target)
                return real(temporary, path)

            return wrapped

        monkeypatch.setattr(atomic, "_replace", interject(atomic._replace))
        monkeypatch.setattr(atomic, "_place_new", interject(atomic._place_new))
        with pytest.raises(TargetChangedError) as caught:
            write_atomic(target, "新しい中身", expect=expect)
        assert interjected
        assert target.read_bytes() == b"other app"
        # 許した前のファイルは黙って消さない 退けた名前を知らせて残す
        kept = [path for path in tmp_path.iterdir() if path.read_bytes() == b"approved"]
        assert len(kept) == 1
        assert kept[0].name in str(caught.value)

    def test_a_file_changed_before_it_was_moved_aside_is_put_back(self, tmp_path: Path) -> None:
        # 壊れると、照らしが違ったときに退けたファイルが仮の名前のまま残り、元の名前から消える
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"approved")
        expect = expect_now(target)
        target.write_bytes(b"changed!")
        # 同じ大きさで続けて書くと、時計の刻みしだいで時刻が同じになる 時刻を確かに進める
        later = expect.identity[3] + 1_000_000 if expect.identity else 0
        os.utime(target, ns=(later, later))
        with pytest.raises(TargetChangedError):
            write_atomic(target, "新しい中身", expect=expect)
        assert target.read_bytes() == b"changed!"
        assert [path.name for path in tmp_path.iterdir()] == ["完成.mp4"]

    def test_the_replaced_file_is_kept_beside_under_a_findable_name(self, tmp_path: Path) -> None:
        # 壊れると、退けた前のファイルを消し、別のアプリが消す共有を許したまま書き続けていた
        # 中身（照らした後の更新）まで一緒に失う（Codex の P1 安全を言い切れないので残す）
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"approved")
        expect = expect_now(target)
        write_atomic(target, "新しい中身", expect=expect)
        kept = [path for path in tmp_path.iterdir() if path != target]
        assert len(kept) == 1
        assert kept[0].name.startswith("完成.before-") and kept[0].suffix == ".mp4"
        assert kept[0].read_bytes() == b"approved"
        assert expect.kept == [kept[0]]
        assert target.read_text(encoding="utf-8") == "新しい中身"

    @_HOLDERS_UNSEEN
    def test_kept_files_are_tidied_to_the_generation_count(self, tmp_path: Path) -> None:
        # 壊れると、AI が置き換えるたびに前のファイルが溜まり続け、作品のフォルダが埋まる
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        for number in range(1, 5):
            expect = replace(expect_now(target), keep=2)
            write_atomic(target, str(number), expect=expect)
        kept = sorted(path for path in tmp_path.iterdir() if path != target)
        assert [path.read_bytes() for path in kept] == [b"2", b"3"]

    @_HOLDERS_UNSEEN
    def test_kept_files_with_the_same_stamp_are_tidied_oldest_first(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、時計の刻みで残す名前の時刻が重なったとき、名前の順と作った順が食い違い、
        # 片付けが新しい方を消す（1 本目と 2 本目、-2 と -10 の並び）
        class _SameMoment(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> _SameMoment:
                return cls(2026, 10, 16, 10, 15, 0, 123456)

        monkeypatch.setattr(atomic, "datetime", _SameMoment)
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        for number in range(1, 13):
            write_atomic(target, str(number), expect=replace(expect_now(target), keep=2))
        kept = sorted(path for path in tmp_path.iterdir() if path != target)
        assert [path.read_bytes() for path in kept] == [b"10", b"11"]

    def test_as_expected_it_is_written(self, tmp_path: Path) -> None:
        # 壊れると（照らし方が厳しすぎると）、何も変わっていないのに書けない
        new = tmp_path / "新しい.txt"
        write_atomic(new, "新", expect=expect_now(new))
        assert new.read_text(encoding="utf-8") == "新"
        old = tmp_path / "前からある.txt"
        old.write_text("前", encoding="utf-8")
        write_atomic(old, "後", expect=expect_now(old))
        assert old.read_text(encoding="utf-8") == "後"


def _approved(tmp_path: Path) -> tuple[Path, atomic.Expected]:
    target = tmp_path / "完成.mp4"
    target.write_bytes(b"approved")
    return target, expect_now(target)


def _asides(tmp_path: Path) -> list[Path]:
    return [path for path in tmp_path.iterdir() if path.name.endswith(atomic.ASIDE_SUFFIX)]


class TestEveryFailureAfterMovingAside:
    """前のファイルを退けてから付け終えるまでのどこで失敗しても、元の名前に前のファイルが
    戻るか、残した名前が人に伝わる（Codex の P1） 失敗を 1 か所ずつ差し込んで確かめる
    """

    def test_a_failure_while_checking_puts_it_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、退けた物の身元を読めなかったとき、元の名前が消えたまま退けた名前だけが残る
        target, expect = _approved(tmp_path)
        real = atomic._expect_in

        def refuse_aside(path: Path) -> atomic.Expected:
            if path.name.endswith(atomic.ASIDE_SUFFIX):
                raise PermissionError("試験: 読めない")
            return real(path)

        monkeypatch.setattr(atomic, "_expect_in", refuse_aside)
        with pytest.raises(OSError, match="読めない"):
            write_atomic(target, "新しい中身", expect=expect)
        assert target.read_bytes() == b"approved"
        assert _asides(tmp_path) == []

    def test_a_failure_while_placing_puts_it_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、ウイルス対策や権限で付けられなかったとき、元の名前が消えたまま残る
        target, expect = _approved(tmp_path)

        def refuse(_temporary: Path, _path: Path) -> None:
            raise PermissionError("試験: 付けられない")

        monkeypatch.setattr(atomic, "_place_new", refuse)
        with pytest.raises(atomic.PlacingError, match="付けられない"):
            write_atomic(target, "新しい中身", expect=expect)
        assert target.read_bytes() == b"approved"
        assert _asides(tmp_path) == []

    def test_when_it_cannot_be_put_back_the_kept_name_is_told(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、戻せなかった前のファイルがどこにあるか、断りの文から分からない
        target, expect = _approved(tmp_path)

        def refuse(_temporary: Path, _path: Path) -> None:
            raise PermissionError("試験: 付けられない")

        real_rename = atomic._rename_new

        def no_way_back(source: Path, destination: Path) -> Moved | None:
            if source.name.endswith(atomic.ASIDE_SUFFIX) and destination == target:
                raise PermissionError("試験: 戻せない")
            return real_rename(source, destination)

        monkeypatch.setattr(atomic, "_place_new", refuse)
        monkeypatch.setattr(atomic, "_rename_new", no_way_back)
        with pytest.raises(atomic.PlacingError) as caught:
            write_atomic(target, "新しい中身", expect=expect)
        asides = _asides(tmp_path)
        assert len(asides) == 1
        assert asides[0].read_bytes() == b"approved"
        assert str(asides[0]) in str(caught.value)

    def test_an_interruption_while_placing_puts_it_back(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、中断（Ctrl+C など）で止まったとき、元の名前が消えたまま残る
        target, expect = _approved(tmp_path)

        def interrupt(_temporary: Path, _path: Path) -> None:
            raise KeyboardInterrupt

        monkeypatch.setattr(atomic, "_place_new", interrupt)
        with pytest.raises(KeyboardInterrupt):
            write_atomic(target, "新しい中身", expect=expect)
        assert target.read_bytes() == b"approved"
        assert _asides(tmp_path) == []

    def test_a_failure_while_keeping_still_tells_where_it_is(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、新しいファイルは付けたのに、前のファイルの残し場所で失敗して保存ごと失敗に
        # 見えるか、退けた名前のまま残った前のファイルの場所が伝わらない
        target, expect = _approved(tmp_path)

        def fail(_aside: Path, _path: Path) -> Path:
            raise RuntimeError("試験: 残せない")

        monkeypatch.setattr(atomic, "_keep_beside", fail)
        write_atomic(target, "新しい中身", expect=expect)
        assert target.read_text(encoding="utf-8") == "新しい中身"
        asides = _asides(tmp_path)
        assert len(asides) == 1 and asides[0].read_bytes() == b"approved"
        assert expect.kept == asides


def _hold_sharing_delete(path: Path) -> Callable[[], None]:
    """別のアプリのつもりで、消す共有を許した書き込みの開き方で ``path`` を開いたままにする

    Windows 以外には共有の決まりが無く、開いた物はいつでも消せる 普通に開いたままにする
    """
    if sys.platform != "win32":
        handle = path.open("r+b")
        return handle.close
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
    create = kernel32.CreateFileW
    create.restype = wintypes.HANDLE
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    close = kernel32.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    generic_write = 0x40000000
    share_all = 0x1 | 0x2 | 0x4
    handle = create(str(path), generic_write, share_all, None, 3, 0, None)
    assert handle not in (None, wintypes.HANDLE(-1).value)
    return lambda: close(handle)


class _Stopped(BaseException):
    """プロセスごと止まったことに見立てる（例外の後始末を走らせない）"""


class TestTheLatestAsideIsRestored:
    """退けた名前が 2 つ残っても、戻すのは保存の順で一番新しい物（#652 の CodeRabbit の講評）"""

    def test_a_stopped_save_brings_back_the_latest_aside_whatever_its_time(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、置いた後に消し損ねた前の前の作品と、置く前に落ちて残った直前の作品が並んだとき、
        # 更新時刻で選び、時刻の狂った直前の作品より古い方を戻す
        target = tmp_path / "作品.sme"
        target.write_bytes(b"first")
        plain_unlink = Folder.unlink

        def keep_asides(self: Folder, name: str) -> None:
            if name.endswith(atomic.ASIDE_SUFFIX):
                raise PermissionError("試験: 消せない")
            plain_unlink(self, name)

        with monkeypatch.context() as patched:
            patched.setattr(Folder, "unlink", keep_asides)
            guard = replace(expect_now(target), keep_aside=False)
            write_atomic(target, "second", expect=guard)
        assert guard.kept
        older = guard.kept[-1]
        assert older.name == f"作品.sme.s0000001{atomic.ASIDE_SUFFIX}"

        def stop(_temporary: Path, _path: Path) -> None:
            raise _Stopped

        with monkeypatch.context() as patched:
            patched.setattr(atomic, "_place_new", stop)
            patched.setattr(atomic, "_put_back", lambda _aside, _path: "")
            with pytest.raises(_Stopped):
                write_atomic(target, "third", expect=expect_now(target))
        assert not target.exists()
        (latest,) = [path for path in _asides(tmp_path) if path != older]
        assert latest.name == f"作品.sme.s0000002{atomic.ASIDE_SUFFIX}"
        # 直前の作品の方が時刻は古く見える（写して時刻を合わせた・時計を戻した など）
        os.utime(latest, (1_000_000, 1_000_000))
        assert atomic.restore_aside(target) == latest
        assert target.read_bytes() == b"second"
        # 選ばなかった物は触らずに残す
        assert older.read_bytes() == b"first"

    def test_an_aside_left_by_an_older_version_is_taken_as_older(self, tmp_path: Path) -> None:
        # 壊れると、順の印の物を退けた物と見ないか、前の版の乱数の印の物を時刻で新しいと見て戻す
        target = tmp_path / "作品.sme"
        legacy = tmp_path / f"作品.sme.0a1b2c3d{atomic.ASIDE_SUFFIX}"
        legacy.write_bytes(b"old version")
        ordered = tmp_path / f"作品.sme.s0000003{atomic.ASIDE_SUFFIX}"
        ordered.write_bytes(b"this version")
        os.utime(ordered, (1_000_000, 1_000_000))
        assert atomic.find_aside(target) == ordered


class TestTidyingKeepsWhatOthersHold:
    """残した前のファイルの片付けは、誰かが開いている物を消さない（Codex の P2）"""

    @_HOLDERS_UNSEEN
    def test_an_oldest_kept_file_held_by_another_app_is_not_deleted(self, tmp_path: Path) -> None:
        # 壊れると、別のアプリが消す共有を許して書き込み中の前のファイルを片付けで消し、
        # その更新ごと失う
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        write_atomic(target, "1", expect=replace(expect_now(target), keep=1))
        oldest = next(path for path in tmp_path.iterdir() if path != target)
        release = _hold_sharing_delete(oldest)
        try:
            write_atomic(target, "2", expect=replace(expect_now(target), keep=1))
            assert oldest.exists(), "誰かが開いている前のファイルを消した"
        finally:
            release()
        # 放した後の片付けでは消える（溜まり続けない）
        write_atomic(target, "3", expect=replace(expect_now(target), keep=1))
        assert not oldest.exists()

    @pytest.mark.skipif(_HOLDERS_SEEN, reason="確かめられない所の話")
    def test_where_holders_cannot_be_seen_nothing_is_deleted(self, tmp_path: Path) -> None:
        # 壊れると、開いている人を確かめられない OS で、書き込み中かもしれない物を消す
        kept = tmp_path / "完成.before-20261015-101500-123456-000.mp4"
        kept.write_bytes(b"before")
        assert atomic._delete_if_unheld(kept, _seen(kept)) is False
        assert kept.exists()

    def test_a_free_kept_file_is_deleted_where_holders_can_be_seen(self, tmp_path: Path) -> None:
        # 壊れると（確かめられる OS で消せないと）、AI が置き換えるたびに前のファイルが溜まる
        kept = tmp_path / "完成.before-20261015-101500-123456-000.mp4"
        kept.write_bytes(b"before")
        assert atomic._delete_if_unheld(kept, _seen(kept)) is _HOLDERS_SEEN
        assert kept.exists() is not _HOLDERS_SEEN
        # 消す途中の隠れた名前も残さない（Linux は自分だけが知る名前へ移してから消す）
        assert [path.name for path in tmp_path.iterdir()] == ([] if _HOLDERS_SEEN else [kept.name])

    def test_a_file_swapped_in_after_listing_is_not_deleted(self, tmp_path: Path) -> None:
        # 壊れると、片付けが並べてから消すまでの間に、ほかのアプリが同じ名前へ付け替えた
        # 別の物（開いて書いている物かもしれない）を消す
        kept = tmp_path / "完成.before-20261015-101500-123456-000.mp4"
        kept.write_bytes(b"before")
        listed = _seen(kept)
        other = tmp_path / "other.mp4"
        other.write_bytes(b"someone else")
        other.replace(kept)
        assert atomic._delete_if_unheld(kept, listed) is False
        assert kept.read_bytes() == b"someone else"

    @pytest.mark.skipif(sys.platform != "linux", reason="リースの知らせの信号は Linux の話")
    def test_a_lease_is_not_taken_when_its_signal_has_a_handler(self, tmp_path: Path) -> None:
        # 壊れると、知らせの信号（SIGURG）を受ける口を持つプロセスで、片付けの最中に誰かが
        # 開いたとき、その口が思わぬ時に呼ばれる 確かめられないので消さない
        import signal

        # 名前で引く mypy は Windows として読み、Windows に無い signal.SIGURG を断る
        urgent = signal.Signals["SIGURG"]
        kept = tmp_path / "完成.before-20261015-101500-123456-000.mp4"
        kept.write_bytes(b"before")
        previous = signal.signal(urgent, lambda _number, _frame: None)
        try:
            assert atomic._delete_if_unheld(kept, _seen(kept)) is False
        finally:
            signal.signal(urgent, previous)
        assert kept.exists()

    def test_a_stranded_name_is_put_back_not_deleted(self, tmp_path: Path) -> None:
        # 壊れると、消す途中で残った隠れた名前を、前の片付けで消さないと決めた物（別のアプリが
        # 付け替えた物・誰かが開いた物）か見分けずに消す（PR #638 の CodeRabbit の指摘）
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        stranded = tmp_path / ".完成.before-20261015-101500-123456-000.mp4.0a1b.deleting"
        stranded.write_bytes(b"before")
        expect = replace(expect_now(target), keep=1)
        write_atomic(target, "1", expect=expect)
        original = tmp_path / "完成.before-20261015-101500-123456-000.mp4"
        assert not stranded.exists()
        assert original.read_bytes() == b"before"
        # 戻した回では消さず、世代を超えた分として知らせる
        assert expect.waiting == [original]

    def test_what_cannot_be_tidied_is_reported_not_piled_up_silently(self, tmp_path: Path) -> None:
        # 壊れると、開いている物や確かめられない OS の物が世代の数を超えても黙って溜まり、
        # 置き換えるたびに作品や動画の大きさのファイルが増え続ける
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        write_atomic(target, "1", expect=replace(expect_now(target), keep=1))
        oldest = next(path for path in tmp_path.iterdir() if path != target)
        release = _hold_sharing_delete(oldest)
        try:
            expect = replace(expect_now(target), keep=1)
            write_atomic(target, "2", expect=expect)
        finally:
            release()
        assert expect.waiting == [oldest]
        assert str(oldest) in atomic.describe_waiting(expect)
        assert atomic.describe_waiting(Expected(None)) == ""

    def test_a_stranded_name_that_cannot_be_put_back_is_reported(self, tmp_path: Path) -> None:
        # 壊れると、元の名前が埋まっていて戻せない隠れた名前が、見えないまま黙って溜まるか消される
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        original = tmp_path / "完成.before-20261015-101500-123456-000.mp4"
        original.write_bytes(b"taken")
        stranded = tmp_path / ".完成.before-20261015-101500-123456-000.mp4.0a1b.deleting"
        stranded.write_bytes(b"before")
        expect = replace(expect_now(target), keep=5)
        write_atomic(target, "1", expect=expect)
        assert stranded.read_bytes() == b"before"
        assert original.read_bytes() == b"taken"
        assert expect.waiting == [stranded]

    def test_a_user_file_shaped_like_a_stranded_name_is_left_alone(self, tmp_path: Path) -> None:
        # 壊れると、消す途中の名前に似ただけの人のファイル（時刻や連番や印の形が違う）を消す
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        others = [
            tmp_path / ".完成.before-not-a-backup.deleting",
            tmp_path / ".完成.before-20261015-101500-123456-000.mp4.deleting",
            tmp_path / ".完成.before-20261015-101500-123456-000.mov.0a1b.deleting",
            tmp_path / ".完成.before-20261015-101500-123456-000.mp4.XYZ.deleting",
        ]
        for other in others:
            other.write_bytes(b"mine")
        write_atomic(target, "1", expect=replace(expect_now(target), keep=1))
        assert all(other.exists() for other in others)

    def test_a_user_file_shaped_like_a_kept_file_is_not_deleted(self, tmp_path: Path) -> None:
        # 壊れると、利用者が自分で置いた、残した前のファイルと同じ形の名前のファイルが一番古い
        # 候補になったとき、片付けで消える アプリが残した物だけを消す（#639）
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        mine = tmp_path / "完成.before-20000101-000000-000000-000.mp4"
        mine.write_bytes(b"mine")
        for text in ("1", "2", "3"):
            expect = replace(expect_now(target), keep=1)
            write_atomic(target, text, expect=expect)
        assert mine.read_bytes() == b"mine"
        # 消さないまま黙らずに、世代を超えた分として知らせる
        assert mine in expect.waiting
        # アプリが残した物は、確かめられる OS では世代の数まで片付く
        made = [path for path in tmp_path.iterdir() if path not in (target, mine)]
        assert len(made) == (1 if _HOLDERS_SEEN else 3)

    @_HOLDERS_UNSEEN
    def test_a_user_file_put_at_a_tidied_name_is_not_deleted(self, tmp_path: Path) -> None:
        # 壊れると、アプリが残した物を利用者が自分のファイルで置き換えたとき、名前を覚えている
        # だけで利用者のファイルを消す 覚えるのは名前と身元（#639）
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        write_atomic(target, "1", expect=replace(expect_now(target), keep=1))
        kept = next(path for path in tmp_path.iterdir() if path != target)
        mine = tmp_path / "mine.mp4"
        mine.write_bytes(b"mine")
        mine.replace(kept)
        write_atomic(target, "2", expect=replace(expect_now(target), keep=1))
        assert kept.read_bytes() == b"mine"

    def test_the_record_of_kept_files_is_forgotten_once_they_are_gone(self, tmp_path: Path) -> None:
        # 壊れると、消した物や利用者が消した物の覚えが溜まり続け、番号を使い回した別の物を
        # アプリの物と取り違えうる 同じフォルダのほかの作品の覚えは残す
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        other = tmp_path / "別.mp4"
        other.write_bytes(b"0")
        write_atomic(other, "1", expect=replace(expect_now(other), keep=5))
        write_atomic(target, "1", expect=replace(expect_now(target), keep=5))
        kept = next(path for path in tmp_path.iterdir() if path.name.startswith("完成.before-"))
        names = {entry[2] for entry in atomic._recorded_kept()}
        assert kept.name in names and len(names) == 2
        kept.unlink()
        write_atomic(target, "2", expect=replace(expect_now(target), keep=5))
        names = {entry[2] for entry in atomic._recorded_kept()}
        assert kept.name not in names
        assert any(name.startswith("別.before-") for name in names)

    @_HOLDERS_UNSEEN
    def test_a_link_recorded_in_another_folder_is_not_deleted(self, tmp_path: Path) -> None:
        # 壊れると、別のフォルダにある同じ名前・同じ実体のハードリンクの覚えを根拠に、覚えの無い
        # 利用者のリンクを消す 覚えはフォルダごとに照らす（PR #640 の CodeRabbit の指摘）
        elsewhere = tmp_path / "別"
        here = tmp_path / "ここ"
        elsewhere.mkdir()
        here.mkdir()
        name = "完成.before-20000101-000000-000000-000.mp4"
        recorded = elsewhere / name
        recorded.write_bytes(b"mine")
        mine = here / name
        try:
            os.link(recorded, mine)
        except OSError as exc:
            pytest.skip(f"ハードリンクを作れない: {exc}")
        found = _seen(recorded)
        assert atomic._remember_kept(elsewhere / "完成.mp4", name, found.device, found.inode)
        target = here / "完成.mp4"
        target.write_bytes(b"0")
        for text in ("1", "2"):
            write_atomic(target, text, expect=replace(expect_now(target), keep=1))
        assert mine.read_bytes() == b"mine"

    def test_a_record_made_after_listing_is_not_forgotten(self, tmp_path: Path) -> None:
        # 壊れると、片付けが錠の前に並べた名前で覚えを削り、並べた後に別の窓が残して覚えた
        # 新しい世代の覚えまで落とす（PR #640 の CodeRabbit の指摘）
        path = tmp_path / "完成.mp4"
        kept = tmp_path / "完成.before-20261015-101500-123456-000.mp4"
        kept.write_bytes(b"before")
        found = _seen(kept)
        assert atomic._remember_kept(path, kept.name, found.device, found.inode)
        place = atomic._folder_identity(path)
        assert place is not None
        # 錠の前の一覧には無い（並べた後に別の窓が残した）
        atomic._forget_kept(path, place, set(), {})
        assert (*place, kept.name, found.device, found.inode) in atomic._recorded_kept()
        # 本当に無くなった物は落とす
        kept.unlink()
        atomic._forget_kept(path, place, set(), {})
        assert atomic._recorded_kept() == set()

    @_HOLDERS_UNSEEN
    def test_a_record_of_a_name_put_back_by_the_user_is_forgotten(self, tmp_path: Path) -> None:
        # 壊れると、利用者が同じ名前に別のファイルを置き直したとき古い覚えが残り、後でその名前の
        # 番号が覚えたときと合ってしまうと（番号の使い回し）、利用者のファイルを消す 置き直した
        # 物を見た時点で覚えを落とす（PR #640 の Copilot と CodeRabbit の指摘）
        # 番号の使い回しは、覚えた実体を別の所へ移しておき、後で利用者が戻すことで作る
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        kept = tmp_path / "完成.before-20000101-000000-000000-000.mp4"
        kept.write_bytes(b"mine")
        found = _seen(kept)
        assert atomic._remember_kept(target, kept.name, found.device, found.inode)
        aside = tmp_path / "退けた" / kept.name
        aside.parent.mkdir()
        kept.rename(aside)
        kept.write_bytes(b"put back")
        write_atomic(target, "1", expect=replace(expect_now(target), keep=1))
        assert kept.read_bytes() == b"put back"
        assert not any(entry[2] == kept.name for entry in atomic._recorded_kept())
        # 同じ実体が同じ名前へ戻り、番号が覚えたときと合っても、もう覚えが無いので消さない
        kept.unlink()
        aside.rename(kept)
        assert (_seen(kept).device, _seen(kept).inode) == (found.device, found.inode)
        write_atomic(target, "2", expect=replace(expect_now(target), keep=1))
        assert kept.read_bytes() == b"mine"

    def test_a_record_whose_name_became_a_folder_is_forgotten(self, tmp_path: Path) -> None:
        # 壊れると、覚えた名前がディレクトリやリンクに置き換わっても、片付けは普通のファイル
        # だけを見て錠を取らずに済ませ、古い覚えが残り続ける（PR #640 の CodeRabbit の指摘）
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        kept = tmp_path / "完成.before-20000101-000000-000000-000.mp4"
        kept.write_bytes(b"before")
        found = _seen(kept)
        assert atomic._remember_kept(target, kept.name, found.device, found.inode)
        kept.unlink()
        kept.mkdir()
        write_atomic(target, "1", expect=replace(expect_now(target), keep=5))
        assert not any(entry[2] == kept.name for entry in atomic._recorded_kept())
        assert kept.is_dir()

    @_HOLDERS_UNSEEN
    def test_the_file_kept_by_this_save_is_not_tidied_even_if_it_looks_old(
        self, tmp_path: Path
    ) -> None:
        # 壊れると、時計が巻き戻ったときなどに今回退けた物が一番古く見え、この保存の片付けで
        # 消える 後の処理（世代の控え・.bak・CLI の kept）が使う前に失う（PR #640 の
        # CodeRabbit の指摘） 新しい時刻の覚えのある世代を置いて、今回の物を古く見せる
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        newer = tmp_path / "完成.before-20991231-235959-999999-000.mp4"
        newer.write_bytes(b"newer")
        found = _seen(newer)
        assert atomic._remember_kept(target, newer.name, found.device, found.inode)
        expect = replace(expect_now(target), keep=1)
        write_atomic(target, "1", expect=expect)
        (kept,) = expect.kept
        assert kept.read_bytes() == b"0"
        assert kept not in expect.waiting

    def test_the_notice_keeps_both_an_unlisted_folder_and_an_unrecorded_file(
        self, tmp_path: Path
    ) -> None:
        # 壊れると、並べられなかった知らせで早く戻り、覚えられなかった知らせが落ちる
        # （PR #640 の CodeRabbit の指摘）
        expect = Expected(None)
        expect.unlisted.append(tmp_path)
        expect.unremembered.append(tmp_path / "完成.before-20000101-000000-000000-000.mp4")
        notice = atomic.describe_waiting(expect)
        assert "並べられませんでした" in notice
        assert "覚えられませんでした" in notice

    def test_a_record_being_deleted_by_another_window_is_not_forgotten(
        self, tmp_path: Path
    ) -> None:
        # 壊れると、別の窓が消す途中で隠れた名前へ移している間に、同じフォルダの別の作品の
        # 片付けが覚えを落とし、消すのが止まって元の名前へ戻った物を二度と片付けない
        # （PR #640 の CodeRabbit の指摘）
        path = tmp_path / "完成.mp4"
        kept = tmp_path / "完成.before-20261015-101500-123456-000.mp4"
        kept.write_bytes(b"before")
        found = _seen(kept)
        assert atomic._remember_kept(path, kept.name, found.device, found.inode)
        hidden = tmp_path / f".{kept.name}.0a1b2c3d.deleting"
        kept.rename(hidden)
        place = atomic._folder_identity(path)
        assert place is not None
        atomic._forget_kept(path, place, {hidden.name}, {})
        assert (*place, kept.name, found.device, found.inode) in atomic._recorded_kept()

    @_HOLDERS_UNSEEN
    def test_a_record_of_a_moved_folder_does_not_reach_its_successor(self, tmp_path: Path) -> None:
        # 壊れると、保存の間にフォルダを移し、同じ場所を別のフォルダが引き継いだとき、前の覚えを
        # 根拠に、引き継いだフォルダにある同じ名前・同じ実体のリンクを消す 覚えはフォルダの
        # 身元で照らす（PR #640 の CodeRabbit の指摘）
        place = tmp_path / "作品"
        place.mkdir()
        name = "完成.before-20000101-000000-000000-000.mp4"
        (place / name).write_bytes(b"mine")
        found = _seen(place / name)
        assert atomic._remember_kept(place / "完成.mp4", name, found.device, found.inode)
        moved = tmp_path / "移した"
        place.rename(moved)
        place.mkdir()
        mine = place / name
        try:
            os.link(moved / name, mine)
        except OSError as exc:
            pytest.skip(f"ハードリンクを作れない: {exc}")
        target = place / "完成.mp4"
        target.write_bytes(b"0")
        for text in ("1", "2"):
            write_atomic(target, text, expect=replace(expect_now(target), keep=1))
        assert mine.read_bytes() == b"mine"

    def test_a_record_that_is_not_utf8_does_not_stop_the_save(self, tmp_path: Path) -> None:
        # 壊れると、覚えの置き場が UTF-8 として読めないとき、本体を置いた後に例外が漏れ、保存済み
        # の印や書き出しの終わりの知らせまで止まる 覚えは上書きせずに知らせる（PR #640 の
        # CodeRabbit の指摘）
        record = atomic._kept_record()
        record.parent.mkdir(parents=True, exist_ok=True)
        record.write_bytes(b"\xff\xfe\x00broken")
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        expect = replace(expect_now(target), keep=5)
        write_atomic(target, "1", expect=expect)
        assert target.read_text(encoding="utf-8") == "1"
        assert record.read_bytes() == b"\xff\xfe\x00broken"
        assert expect.unremembered == expect.kept

    def test_an_unreadable_record_is_not_overwritten_and_is_told(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、覚えの置き場が一時読めないとき、空と読んで前の覚えを今回の 1 件だけで
        # 上書きし、読めるようになっても前の覚えが戻らない（PR #640 の CodeRabbit の指摘）
        record = atomic._kept_record()
        record.parent.mkdir(parents=True, exist_ok=True)
        before = json.dumps(
            {"version": 1, "files": [{"folder": "x", "name": "y", "device": 1, "inode": 2}]}
        )
        record.write_text(before, encoding="utf-8")

        def cannot_read(_record: Path) -> str | None:
            raise PermissionError(13, "読めない")

        monkeypatch.setattr(atomic, "_load_kept_text", cannot_read)
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        expect = replace(expect_now(target), keep=5)
        write_atomic(target, "1", expect=expect)
        assert record.read_text(encoding="utf-8") == before
        assert expect.unremembered == expect.kept
        assert "覚えられませんでした" in atomic.describe_waiting(expect)
        # 覚えの無い物は消さない
        monkeypatch.undo()
        assert expect.kept[0].exists()

    def test_a_folder_that_cannot_be_listed_is_reported_not_read_as_tidy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、書けて辿れるが読めないフォルダで片付けを確かめられないのに「残り無し」と
        # 読み、溜まっていても何も知らせない（PR #638 の CodeRabbit の指摘）
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")

        plain_names = Folder.names

        def refuse(self: Folder) -> list[str]:
            # 退ける順を決める所は並べられる（そこで並べられなければ置き換えを断る 下の試験）
            if sys._getframe(1).f_code.co_name == "_set_aside":
                return plain_names(self)
            raise PermissionError(13, "読めない", str(tmp_path))

        monkeypatch.setattr(Folder, "names", refuse)
        expect = replace(expect_now(target), keep=1)
        write_atomic(target, "1", expect=expect)
        assert expect.unlisted and expect.waiting == []
        assert "並べられませんでした" in atomic.describe_waiting(expect)

    def test_a_folder_that_cannot_be_listed_is_not_replaced_out_of_order(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、並べられないフォルダで退ける番号を決められないまま欠番へ退け、落ちた後の戻しが
        # 残っている古い物を選ぶ（#652 の CodeRabbit の指摘） 並べられなければ書く先に触らずに断る
        target = tmp_path / "作品.sme"
        target.write_bytes(b"before")
        left = tmp_path / f"作品.sme.s0000002{atomic.ASIDE_SUFFIX}"
        left.write_bytes(b"older")

        def refuse(_self: Folder) -> list[str]:
            raise PermissionError(13, "読めない", str(tmp_path))

        monkeypatch.setattr(Folder, "names", refuse)
        with pytest.raises(OSError, match="並べられない"):
            write_atomic(target, "after", expect=expect_now(target))
        monkeypatch.undo()
        assert target.read_bytes() == b"before"
        assert sorted(path.name for path in _asides(tmp_path)) == [left.name]


class TestSubtitleFiles:
    def test_writing_subtitles_over_a_hard_link_leaves_the_linked_file_alone(
        self, tmp_path: Path
    ) -> None:
        # 壊れると（字幕のファイルを開いて上書きすると）、書き出し先が元の素材への
        # ハードリンクだったとき、素材の中身が字幕の文字に変わる
        original = tmp_path / "素材.srt"
        original.write_bytes(b"original")
        link = tmp_path / "字幕.srt"
        _hard_link(link, original)
        save_subtitles(Project.create(), link)
        assert original.read_bytes() == b"original"


class TestPinnedFolder:
    @pytest.mark.skipif(sys.platform != "win32", reason="持っている間に止められるのは Windows")
    def test_a_pinned_folder_cannot_be_renamed_or_removed(self, tmp_path: Path) -> None:
        # 壊れると、確かめたフォルダを書いている間にリンクへ差し替えられ、外へ書く
        parent = tmp_path / "親"
        folder = parent / "作品"
        folder.mkdir(parents=True)
        with pin_folder(folder.resolve()) as pinned:
            with pytest.raises(OSError):
                folder.rename(parent / "別")
            with pytest.raises(OSError):
                folder.rmdir()
            # 上のフォルダの名前を変えても、持っているフォルダの場所が変わる
            with pytest.raises(OSError):
                parent.rename(tmp_path / "親2")
            # 中のファイルは今までどおり作れて置き換えられる（保存や書き出しが書ける）
            (folder / "a.txt").write_text("x", encoding="utf-8")
            (folder / "a.txt").replace(folder / "b.txt")
            pinned.verify()
        # 放した後は普通に動かせる 放し忘れると、人がフォルダを消せなくなる
        parent.rename(tmp_path / "親2")

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows では差し替えそのものを断る")
    def test_a_swapped_folder_is_noticed(self, tmp_path: Path) -> None:
        # 壊れると、差し替えを止められない OS で、差し替えられたまま書いたと伝える
        folder = tmp_path / "作品"
        folder.mkdir()
        with pin_folder(folder) as pinned:
            folder.rename(tmp_path / "別")
            folder.mkdir()
            with pytest.raises(FolderSwappedError):
                pinned.verify()

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows では差し替えそのものを断る")
    @pytest.mark.parametrize("approved", [False, True])
    def test_writing_after_a_swap_stays_in_the_pinned_folder(
        self, tmp_path: Path, approved: bool
    ) -> None:
        # 壊れると（名前で書くと）、押さえている間にフォルダをリンクへ差し替えられたとき、
        # 確かめていない差し替えた先へ書く（作品が別のフォルダへ書かれる・そこの物を上書きする）
        # #610 で Linux と macOS も押さえたフォルダの記述子を基準に書く
        folder = tmp_path / "作品"
        folder.mkdir()
        (folder / "作品.sme").write_text("前の中身", encoding="utf-8")
        outside = tmp_path / "外"
        outside.mkdir()
        (outside / "作品.sme").write_text("外の物", encoding="utf-8")
        moved = tmp_path / "移した"
        with pin_folder(folder.resolve()) as pinned:
            target = pinned.path / "作品.sme"
            expect = expect_now(target) if approved else None
            folder.rename(moved)
            folder.symlink_to(outside, target_is_directory=True)
            # 書いた後、成功を返す前に照らして断る（書いた物は押さえたフォルダの中に残る）
            with pytest.raises(FolderSwappedError):
                write_atomic(target, "新しい中身", expect=expect)
            with pytest.raises(FolderSwappedError):
                pinned.verify()
        assert (moved / "作品.sme").read_text(encoding="utf-8") == "新しい中身"
        assert [path.name for path in outside.iterdir()] == ["作品.sme"]
        assert (outside / "作品.sme").read_text(encoding="utf-8") == "外の物"

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows はリンクを作るのに権利が要る")
    @pytest.mark.parametrize("where", ["最後", "途中"])
    def test_a_link_in_the_pinned_place_is_refused(self, tmp_path: Path, where: str) -> None:
        # 壊れると、確かめた後に開く間だけ外へのリンクへ差し替えられたとき、外のフォルダを
        # 押さえ、照らす間だけ戻されると気付かずに外へ書く（PR #638 の Codex の指摘）
        outside = tmp_path / "外"
        (outside / "中").mkdir(parents=True)
        link = tmp_path / "リンク"
        link.symlink_to(outside, target_is_directory=True)
        place = link if where == "最後" else link / "中"
        with pytest.raises(OSError), pin_folder(place):
            pass

    def test_a_pinned_handle_is_lent_only_inside_its_thread_while_open(
        self, tmp_path: Path
    ) -> None:
        # 壊れると、押さえた手を中身ごと引き継いだ別のスレッドが、親が閉じた後に使い回された
        # 番号（別のファイルやフォルダ）を書く先と取り違える
        import contextvars
        import threading

        folder = tmp_path / "作品"
        folder.mkdir()
        lent: list[object] = []
        with pin_folder(folder.resolve()) as pinned:
            with folder_of(pinned.path) as same:
                assert same is pinned
            inherited = contextvars.copy_context()

            def other() -> None:
                with folder_of(pinned.path) as found:
                    lent.append(found)

            thread = threading.Thread(target=lambda: inherited.run(other))
            thread.start()
            thread.join()
        assert lent and lent[0] is not pinned

        # 引き継いだ中身の中で入る（親で入ると _OPEN が戻っていて、閉じた手の判定を通らない）
        def reuse() -> Folder:
            with folder_of(pinned.path) as found:
                return found

        assert inherited.run(reuse) is not pinned

    def test_a_held_folder_can_be_checked_before_the_write_is_called_done(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、書いた側が押さえた場所の差し替えを照らさずに「保存済み」と進む
        # 押さえていない場所や押さえ終えた後は照らさない（画面からの保存を止めない）
        folder = tmp_path / "作品"
        folder.mkdir()
        other = tmp_path / "別"
        other.mkdir()
        with pin_folder(folder.resolve()) as pinned:
            verify_pinned(pinned.path)
            monkeypatch.setattr(native, "safe_io_folder_is", lambda handle, path: False)
            with pytest.raises(FolderSwappedError):
                verify_pinned(pinned.path)
            verify_pinned(other.resolve())
        verify_pinned(folder.resolve())

    def test_kept_times_and_mode_are_set_through_the_open_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、時刻と権限を名前で合わせ、押さえたフォルダを差し替えた先の同じ名前の物を
        # 変える 返す身元も合わせる前の物になる
        source = tmp_path / "元.sme"
        source.write_bytes(b"old")
        os.utime(source, ns=(1_600_000_000_123_456_700, 1_600_000_000_987_654_300))
        target = tmp_path / "写し.sme"
        with folder_of(tmp_path) as folder:
            calls: list[str] = []
            real_rename = folder.rename

            def watch(source_name: str, target_name: str, *, replace: bool) -> None:
                # 名前を付ける時には、もう合わせ終えている
                calls.append(source_name)
                assert folder.stat(source_name).mtime_ns == source.stat().st_mtime_ns
                real_rename(source_name, target_name, replace=replace)

            monkeypatch.setattr(folder, "rename", watch)
            written = copy_atomic(source, target, keep_stat=True)
        assert calls
        assert written.st_mtime_ns == source.stat().st_mtime_ns
        assert target.stat().st_mtime_ns == source.stat().st_mtime_ns
        assert target.read_bytes() == b"old"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX の権限の話")
    def test_a_copy_keeping_the_mode_is_private_while_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、控えの写しを普通の権限で作ってから絞るので、置き場のグループや umask しだいで
        # 書いている間に開いた人が前の中身を読める（PR #640 の CodeRabbit の指摘）
        source = tmp_path / "作品.sme"
        source.write_bytes(b"old")
        source.chmod(0o644)
        target = tmp_path / "写し.sme"
        seen: list[int] = []
        real_copy = shutil.copyfileobj

        def watch(reader: Any, writer: Any, length: int = 0) -> None:
            seen.append(stat.S_IMODE(os.fstat(writer.fileno()).st_mode))
            real_copy(reader, writer, length)

        monkeypatch.setattr(shutil, "copyfileobj", watch)
        copy_atomic(source, target, keep_stat=True)
        assert seen == [0o600]
        assert stat.S_IMODE(target.stat().st_mode) == 0o644

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX の権限の話")
    def test_the_original_mode_is_not_widened_for_another_owner(self, tmp_path: Path) -> None:
        # 壊れると、持ち主やグループの違う物へ元の作品の権限をそのまま付け、元の作品を読めなかった
        # 人が控えなら読める（PR #640 の CodeRabbit の指摘）
        source = tmp_path / "写し.sme"
        source.write_bytes(b"old")
        mine = tmp_path.stat()
        same = atomic.CopiedOut(b"", stat.S_IFREG | 0o644, mine.st_uid, mine.st_gid)
        copy_atomic(source, tmp_path / "同じ.sme", keep_stat=True, origin=same)
        assert stat.S_IMODE((tmp_path / "同じ.sme").stat().st_mode) == 0o644
        other = atomic.CopiedOut(b"", stat.S_IFREG | 0o644, mine.st_uid + 1, mine.st_gid + 1)
        copy_atomic(source, tmp_path / "違う.sme", keep_stat=True, origin=other)
        assert stat.S_IMODE((tmp_path / "違う.sme").stat().st_mode) == 0o600

    def test_a_plain_write_into_a_moved_folder_is_not_called_done(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、画面の保存の途中でフォルダを移されたとき（Linux と macOS は書いた物が移した
        # 先に入る）、指した場所に新しい中身が無いのに保存できたと返す（PR #638 の CodeRabbit）
        target = tmp_path / "作品.sme"
        monkeypatch.setattr(native, "safe_io_folder_is", lambda handle, path: False)
        with pytest.raises(FolderSwappedError, match="移した先に残っています"):
            write_atomic(target, "新しい中身")

    def test_a_folder_replaced_after_approval_is_not_written_into(self, tmp_path: Path) -> None:
        # 壊れると、許した後に作品のフォルダ（やそこへのリンク）を別のフォルダへ替えられたとき、
        # 書く直前に解決し直した別のフォルダを押さえ、同じ名前が無ければ人が許していない場所へ
        # 新しく作る（PR #638 の CodeRabbit の指摘）
        place = tmp_path / "out"
        place.mkdir()
        target = place / "字幕.srt"
        expect = expect_now(target)
        place.rename(tmp_path / "moved")
        place.mkdir()
        with pytest.raises(TargetChangedError, match="別のフォルダ"):
            write_atomic(target, "新しい中身", expect=expect)
        assert list(place.iterdir()) == []

    @pytest.mark.skipif(sys.platform == "win32", reason="名前付きパイプをフォルダに置けるのは Unix")
    def test_a_named_pipe_is_refused_without_waiting(self, tmp_path: Path) -> None:
        # 壊れると、承認した作品を名前付きパイプへ差し替えられたとき、控えのために読もうとして
        # 書き手が現れるまで止まり、編集画面ごと動かなくなる（PR #638 の CodeRabbit の指摘）
        pipe = tmp_path / "作品.sme"
        # mypy は Windows として読み、Windows に無い os.mkfifo を断る
        # 区切った中は Unix だけと読ませる
        if sys.platform != "win32":
            os.mkfifo(pipe)
        with folder_of(tmp_path) as folder, pytest.raises(OSError):
            folder.open_read(pipe.name)

    def test_a_copy_changed_while_copying_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、写している間に許した物がその場で書き換えられたとき、別の版を許した物の控えにする
        # （PR #638 の CodeRabbit の指摘）
        source = tmp_path / "作品.sme"
        source.write_bytes(b"old")
        found = source.stat()
        identity = (found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns)
        real_copy = shutil.copyfileobj

        def change_while_copying(reader: Any, writer: Any, length: int = 0) -> None:
            real_copy(reader, writer, length)
            with source.open("ab") as more:
                more.write(b" and more")

        monkeypatch.setattr(shutil, "copyfileobj", change_while_copying)
        with pytest.raises(TargetChangedError, match="写している間"):
            atomic.copy_out_of_folder(source, tmp_path / "写し.sme", identity=identity)

    def test_a_copy_changed_in_place_with_the_same_size_and_time_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、大きさと更新時刻を同じに保って中身だけ書き換えられたとき、許した物と違う版を
        # 控えにする（PR #638 の CodeRabbit の指摘）
        source = tmp_path / "作品.sme"
        source.write_bytes(b"old")
        found = source.stat()
        identity = (found.st_dev, found.st_ino, found.st_size, found.st_mtime_ns)
        real_copy = shutil.copyfileobj

        def rewrite_while_copying(reader: Any, writer: Any, length: int = 0) -> None:
            real_copy(reader, writer, length)
            with source.open("r+b") as same:
                same.write(b"new")
            os.utime(source, ns=(found.st_atime_ns, found.st_mtime_ns))

        monkeypatch.setattr(shutil, "copyfileobj", rewrite_while_copying)
        with pytest.raises(TargetChangedError, match="写している間"):
            atomic.copy_out_of_folder(source, tmp_path / "写し.sme", identity=identity)

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX の権限の話")
    def test_a_copy_out_can_be_reopened_and_tells_the_original_mode(self, tmp_path: Path) -> None:
        # 壊れると、持ち主の書き込みの無い作品（0440）の使い捨ての写しへ同じ権限を付け、呼ぶ側が
        # 開き直せない場合がある 元の権限は返し、控えを置くときに改めて付ける（#639）
        source = tmp_path / "作品.sme"
        source.write_bytes(b"old")
        source.chmod(0o440)
        destination = tmp_path / "写し.sme"
        copied = atomic.copy_out_of_folder(source, destination)
        assert stat.S_IMODE(copied.mode) == 0o440
        assert stat.S_IMODE(destination.stat().st_mode) == 0o640
        assert destination.read_bytes() == b"old"

    def test_a_copy_stops_once_over_the_limit(self, tmp_path: Path) -> None:
        # 壊れると、許した後に伸ばされた巨大なファイルを上限を超えても写し続け、写しかけも残す
        source = tmp_path / "作品.sme"
        source.write_bytes(b"x" * 64)
        destination = tmp_path / "写し.sme"
        with pytest.raises(OSError, match="上限"):
            atomic.copy_out_of_folder(source, destination, limit=16)
        assert not destination.exists()

    @pytest.mark.parametrize(
        "name",
        ["長" * 80 + ".sme", "a." + "x" * 180, "a" * 200 + ".sme", "長" * 84],
    )
    def test_kept_names_fit_the_name_limit(self, tmp_path: Path, name: str) -> None:
        # 壊れると、上限に近い長い名前の作品で、残す名前も片付けの隠れた名前も作れない
        # 後ろ（拡張子）だけで上限を食う名前では、頭を削る所が止まらない
        path = tmp_path / name
        stem, suffix = atomic._kept_parts(path)
        longest = "." + f"{stem}.before-20261015-101500-123456-000{suffix}"
        longest += "." + "f" * 30 + ".deleting"
        assert len(longest.encode("utf-8")) <= 255
        assert atomic._kept_stamp(path, f"{stem}.before-20261015-101500-123456-000{suffix}")

    def test_long_names_get_distinct_heads(self, tmp_path: Path) -> None:
        # 壊れると、頭の同じ別の長い名前の残した物を、自分の物として数えて片付ける
        path = tmp_path / ("長" * 80 + ".sme")
        stem, suffix = atomic._kept_parts(path)
        assert stem != path.stem
        assert suffix == ".sme"
        assert atomic._kept_parts(tmp_path / ("長" * 79 + "短.sme"))[0] != stem
        assert atomic._kept_parts(tmp_path / "作品.sme") == ("作品", ".sme")

    @pytest.mark.parametrize(
        "name", ["a." + "x" * 180, "a." + "x" * 40, "長" * 80 + ".sme", "作品.sme"]
    )
    def test_a_name_equal_to_another_works_kept_head_is_kept_apart(
        self, tmp_path: Path, name: str
    ) -> None:
        # 壊れると、ある作品の切った頭（や後ろを付けない頭）を名前に持つ別の作品が同じ頭になり、
        # 片方の保存がもう片方の残した物を自分の世代として片付ける（PR #638 の CodeRabbit の指摘）
        path = tmp_path / name
        stem, suffix = atomic._kept_parts(path)
        other = tmp_path / f"{stem}{suffix}"
        if other != path:
            assert atomic._kept_parts(other) != (stem, suffix)
        kept = tmp_path / f"{stem}.before-20261015-101500-123456-000{suffix}"
        kept.write_bytes(b"before")
        newer = atomic._kept_parts(other)
        (tmp_path / f"{newer[0]}.before-20261016-101500-123456-000{newer[1]}").write_bytes(b"x")
        if other != path:
            assert atomic._kept_stamp(other, kept.name) is None
            assert atomic._tidy_kept(other, 1) == []
            assert kept.exists()

    def test_an_old_shape_that_could_be_another_works_is_not_counted(self, tmp_path: Path) -> None:
        # 壊れると、印の形で終わる名前の作品で、前の形と見た別の作品の残した物を片付ける
        path = tmp_path / "題~0123abcd.sme"
        stem, suffix = atomic._kept_parts(path)
        assert stem != path.stem
        old = f"{path.stem}.before-20261015-101500-123456-000{suffix}"
        assert atomic._kept_stamp(path, old) is None
        assert atomic._kept_stamp(path, f"{stem}.before-20261015-101500-123456-000{suffix}")

    def test_kept_files_named_before_shortening_are_counted_and_tidied(
        self, tmp_path: Path
    ) -> None:
        # 壊れると、名前を短くする前の形で残した前のファイルが世代の数に入らず、片付けも
        # 知らせもされずに溜まる 並べる順は名前でなく時刻
        path = tmp_path / ("長" * 70 + ".sme")
        stem, suffix = atomic._kept_parts(path)
        assert stem != path.stem
        older = tmp_path / f"{path.stem}.before-20261015-101500-123456-000{suffix}"
        newer = tmp_path / f"{stem}.before-20261016-101500-123456-000{suffix}"
        for item in (older, newer):
            item.write_bytes(b"before")
            # アプリが残した物として覚える 覚えの無い物は消さない（#639）
            found = _seen(item)
            atomic._remember_kept(path, item.name, found.device, found.inode)
        left = atomic._tidy_kept(path, 1)
        # 消せたか、消せずに知らせたかのどちらか（Linux は消す途中の隠れた名前が上限を超える
        # ので消さずに知らせる） 新しい方には触らない
        assert left == ([] if not older.exists() else [older])
        assert newer.exists()

    def test_a_project_in_a_pinned_folder_is_counted_from_the_pinned_place(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、素材の相対の場所を数える基準を名前から解き直し、解く間だけ親の行き先を
        # 差し替えられたとき、正しいフォルダに別の基準で数えた作品を置く
        # （PR #638 の CodeRabbit の指摘）
        place = tmp_path.resolve()
        target = place / "作品.sme"
        seen: list[Path | None] = []
        real = serialize.project_to_dict

        def watch(project: Project, *, base: Path | None = None) -> dict[str, Any]:
            seen.append(base)
            return real(project, base=base)

        monkeypatch.setattr(serialize, "project_to_dict", watch)
        elsewhere = tmp_path / "elsewhere"
        with pin_folder(place):
            monkeypatch.setattr(Path, "resolve", lambda self, strict=False: elsewhere)
            save_project(Project.create(), target, make_parents=False)
            monkeypatch.undo()
        assert seen == [place]

    def test_a_folder_opened_without_holding_notices_a_replacement(self, tmp_path: Path) -> None:
        # 壊れると、Windows の押さえない手が何も持たず、書いている間にフォルダを移して同じ場所へ
        # 別のフォルダを置かれても照らしが通り、保存できたと返す（PR #638 の Copilot の指摘）
        # 押さえない手は誰の改名も止めないことも、ここで同時に見る
        place = tmp_path / "out"
        place.mkdir()
        with folder_of(place) as opened:
            opened.verify()
            place.rename(tmp_path / "moved")
            place.mkdir()
            with pytest.raises(FolderSwappedError):
                opened.verify()

    def test_a_spelling_with_dotdot_does_not_borrow_another_folders_handle(
        self, tmp_path: Path
    ) -> None:
        # 壊れると、`..` を文字の上で畳んだ鍵で、リンクの下の `..`（リンクの先の親）を押さえた
        # 別のフォルダと取り違え、呼び出しの入れ子で書く先が変わる（PR #638 の CodeRabbit）
        out = tmp_path / "out"
        out.mkdir()
        (tmp_path / "sub").mkdir()
        with pin_folder(out.resolve()) as pinned:
            spelled = Path(str(tmp_path.resolve() / "sub" / ".." / "out"))
            with folder_of(spelled) as found:
                assert found is not pinned
            with folder_of(Path(str(pinned.path))) as same:
                assert same is pinned

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows では差し替えそのものを断る")
    def test_set_aside_files_are_listed_from_the_pinned_folder(self, tmp_path: Path) -> None:
        # 壊れると、押さえたフォルダに退けた作品が残るのに、差し替えた先の空のフォルダを並べて
        # 「候補なし」と読み、空の名前へ新しく書く（PR #638 の CodeRabbit の指摘）
        folder = tmp_path / "作品"
        folder.mkdir()
        aside = folder / f"作品.sme.0a1b2c3d{atomic.ASIDE_SUFFIX}"
        aside.write_text("前の作品", encoding="utf-8")
        with pin_folder(folder.resolve()) as pinned:
            folder.rename(tmp_path / "移した")
            folder.mkdir()
            found = atomic.find_aside(pinned.path / "作品.sme")
        assert found is not None and found.name == aside.name

    def test_a_project_save_without_making_parents_does_not_make_folders(
        self, tmp_path: Path
    ) -> None:
        # 壊れると、AI の保存が名前の道筋で親フォルダを作り直し、押さえた後に上のフォルダを
        # 差し替えられたとき、許した範囲の外にフォルダを作る（PR #638 の CodeRabbit の指摘）
        target = tmp_path / "無いフォルダ" / "作品.sme"
        with pytest.raises(FileNotFoundError):
            save_project(Project.create(), target, make_parents=False)
        assert not target.parent.exists()
        save_project(Project.create(), target)
        assert target.is_file()

    def test_names_outside_the_pinned_folder_are_refused(self, tmp_path: Path) -> None:
        # 壊れると、区切りを含む名前（../外）で、押さえたフォルダの外の物を作る・消す
        folder = tmp_path / "作品"
        folder.mkdir()
        with pin_folder(folder.resolve()) as pinned:
            for name in ("../外.txt", "..", "", "a/b"):
                with pytest.raises(ValueError):
                    pinned.create(name)
        assert sorted(path.name for path in tmp_path.iterdir()) == ["作品"]

    def test_a_missing_folder_cannot_be_pinned(self, tmp_path: Path) -> None:
        # 壊れると、無いフォルダを持ったつもりで書き、作られたフォルダへ書く
        with pytest.raises(OSError), pin_folder(tmp_path / "無い"):
            pass
