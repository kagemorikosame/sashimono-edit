"""USB メモリの形式（FAT32・exFAT）の上での保存（#663）

FAT は改名でファイルの番号が変わり、ファイルごとの許しを持てない どちらも NTFS だけで試していると
気付けず、USB メモリの上の作品を 1 度も上書きできない版を出す所だった

番号の変わる改名は、どこでも走るよう写して消す形でまねる 許しを持てない事はまねられないので、
本物の FAT のフォルダ（環境変数 ``SASHIMONO_FAT_DIR``）を渡された時だけ走る CI の Windows は
仮のディスクを作って渡す（ci.yml） 共有のフォルダを渡せば、共有の上での保存も同じ試験で見られる

Windows の権限を保存する共有（#689）は、作った本人が名前で開き直せない所だけを NTFS の上でまねる
（:class:`TestAShelfWhereOnlyTheMakingHandleWorks`）
"""

from __future__ import annotations

import os
import shutil
import stat
import sys
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import BinaryIO

import pytest

from sashimono import native
from sashimono.core.io import atomic, folder_pin, serialize
from sashimono.core.io.atomic import (
    CopiedOut,
    TargetChangedError,
    copy_atomic,
    expect_now,
    write_atomic,
)
from sashimono.core.io.folder_pin import Folder, Moved, folder_of, mark_of
from sashimono.core.io.pre_upgrade import (
    PlacedCopy,
    keep_pre_upgrade_of_approved,
    snapshot_of,
    withdraw_copies,
)
from sashimono.core.io.recovery import (
    MadeBackup,
    backup_before_save,
    backup_folder,
    backup_with_shelf,
)
from sashimono.core.io.serialize import save_project
from sashimono.core.model import Project

FAT_DIR = "SASHIMONO_FAT_DIR"

_WINDOWS_ONLY = pytest.mark.skipif(os.name != "nt", reason="改名の身元を返すのは Windows だけ")


def _renumbering(self: Folder, source: str, target: str, *, replace: bool) -> Moved:
    """番号の変わる改名のまね 別の物へ写して元を消す 大きさと更新時刻は保つ"""
    old, new = self.path / source, self.path / target
    seen = old.stat()
    if not replace and new.exists():
        raise FileExistsError(str(new))
    # 先に写してから消す 先に消すと、空いた番号を写した物が使い回し、番号が変わらない事がある
    fresh = self.path / f"{uuid.uuid4().hex}.fresh"
    shutil.copyfile(old, fresh)
    os.utime(fresh, ns=(seen.st_atime_ns, seen.st_mtime_ns))
    fresh.replace(new)
    old.unlink()
    placed = new.stat()
    assert placed.st_ino != seen.st_ino
    return Moved((seen.st_dev, seen.st_ino), mark_of(placed))


class TestRenamesThatRenumber:
    def test_an_approved_file_is_overwritten(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、USB メモリの上の作品を上書きするたびに「書く先が許した後に変わった」と断る
        target = tmp_path / "作品.sme"
        target.write_bytes(b"first")
        monkeypatch.setattr(Folder, "rename", _renumbering)
        write_atomic(target, "second", expect=replace(expect_now(target), keep_aside=False))
        assert target.read_bytes() == b"second"
        assert [path.name for path in tmp_path.iterdir()] == ["作品.sme"]

    def test_the_kept_files_are_still_tidied(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、残した前のファイルを改名する前の番号で覚え、自分の物と分からずに溜め続ける
        target = tmp_path / "完成.mp4"
        target.write_bytes(b"0")
        monkeypatch.setattr(Folder, "rename", _renumbering)
        guard = replace(expect_now(target), keep=5)
        write_atomic(target, "1", expect=guard)
        (kept,) = guard.kept
        with folder_of(tmp_path) as folder:
            found = folder.stat(kept.name)
            place = folder.identity()
        assert (*place, kept.name, found.device, found.inode) in atomic._recorded_kept()

    def test_another_file_swapped_in_is_still_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、番号の変わる改名を通すために、許した後に置き換えられた別のファイルまで
        # （大きさと更新時刻が同じなら）許した物と見て上書きする
        target = tmp_path / "作品.sme"
        target.write_bytes(b"AAAA")
        expect = expect_now(target)
        seen = target.stat()
        other = tmp_path / "別のアプリ.tmp"
        other.write_bytes(b"BBBB")
        os.utime(other, ns=(seen.st_atime_ns, seen.st_mtime_ns))
        other.replace(target)
        monkeypatch.setattr(Folder, "rename", _renumbering)
        with pytest.raises(TargetChangedError, match="許した後に変わった"):
            write_atomic(target, "second", expect=expect)
        assert target.read_bytes() == b"BBBB"

    def test_a_swapped_file_that_takes_over_the_approved_number_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、許した物を消して空いた番号を、替えた別の物が退ける改名で引き継いだ時（FAT の
        # 番号はフォルダの中の場所なので起きうる）、許した物と見て上書きする（#683 の CodeRabbit）
        target = tmp_path / "作品.sme"
        target.write_bytes(b"BBBB")
        seen = expect_now(target)
        assert seen.identity is not None
        device, number, size, stamp = seen.identity
        real = Folder.rename

        def swapped(self: Folder, source: str, target: str, *, replace: bool) -> Moved:
            # 退けた物は改名の後に許した番号になるが、改名の前は違う番号だった
            real(self, source, target, replace=replace)
            return Moved((device, number + 1), mark_of((self.path / target).stat()))

        monkeypatch.setattr(Folder, "rename", swapped)
        with pytest.raises(TargetChangedError, match="許した後に変わった"):
            write_atomic(
                target,
                "second",
                expect=atomic.Expected((device, number, size, stamp), keep_aside=False),
            )
        assert target.read_bytes() == b"BBBB"

    @_WINDOWS_ONLY
    def test_the_written_file_is_known_by_its_new_number(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、AI の書き出しが置いた物を「別の物に変わっていた」と断り、前の版で開ける写しの
        # 取り消しも自分の写しと分からずに残す
        source = tmp_path / "仮.mp4"
        source.write_bytes(b"movie")
        target = tmp_path / "完成.mp4"
        monkeypatch.setattr(Folder, "rename", _renumbering)
        written = copy_atomic(source, target)
        assert mark_of(written) == mark_of(target.stat())

    @_WINDOWS_ONLY
    def test_a_file_reusing_the_number_is_not_taken_as_ours(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、置いた直後に別の物へ替わり、それが空いた番号を使い回した時（FAT では普通に
        # 起きる）、番号だけで自分の写しと見て、取り消す時に人のファイルを消す
        source = tmp_path / "仮.mp4"
        source.write_bytes(b"movie")
        target = tmp_path / "完成.mp4"
        real = atomic._replace

        def then_swapped(temporary: Path, path: Path) -> Moved | None:
            moved = real(temporary, path)
            assert moved is not None
            # 番号は置いた物のまま、大きさだけ違う物にする
            path.write_bytes(b"someone else's")
            return moved

        monkeypatch.setattr(atomic, "_replace", then_swapped)
        written = copy_atomic(source, target)
        assert mark_of(written) != mark_of(target.stat())


@_WINDOWS_ONLY
def test_a_real_rename_tells_the_same_mark_as_a_look_by_name(tmp_path: Path) -> None:
    # 壊れると、改名の身元と名前で見た身元の物差しがずれ、どのドライブでも照らしが合わなくなる
    source = tmp_path / "前.sme"
    source.write_bytes(b"project")
    before = source.stat()
    with folder_of(tmp_path) as folder:
        moved = folder.rename("前.sme", "後.sme", replace=False)
    assert moved is not None
    assert moved.before == (before.st_dev, before.st_ino)
    assert moved.after == mark_of((tmp_path / "後.sme").stat())


@pytest.fixture
def fat() -> Iterator[Path]:
    given = os.environ.get(FAT_DIR)
    if not given:
        pytest.skip(f"FAT のフォルダが渡されていない（{FAT_DIR}）")
    place = Path(given) / f"sashimono-{uuid.uuid4().hex[:8]}"
    place.mkdir()
    try:
        yield place
    finally:
        shutil.rmtree(place, ignore_errors=True)


def _back_up_by_hand(path: Path, root: Path) -> MadeBackup | None:
    """画面の手の保存と同じ道（許した身元と照らしながら棚へ直に写す ``take``）で控える"""
    approved = expect_now(path)
    return backup_with_shelf(
        path, root, take=lambda into: snapshot_of(path, approved, None, into=into)
    )


def _back_up_for_refused_saves(
    path: Path, root: Path, times: int, *, by_hand: bool
) -> list[MadeBackup]:
    """本体を置く所で断られる保存を ``times`` 回繰り返した時の控え（入れ替えず、使い回しを許す）"""

    def take(into: tuple[Folder, str] | None) -> CopiedOut:
        return snapshot_of(path, expect_now(path), None, into=into)

    made: list[MadeBackup] = []
    for _ in range(times):
        kept = backup_with_shelf(path, root, most=0, reuse=True, take=take if by_hand else None)
        assert kept is not None
        made.append(kept)
    return made


def _put_dacl(path: Path, sddl: str) -> None:
    """``path`` の DACL を ``sddl`` で丸ごと置き換える（Windows）"""
    if sys.platform != "win32":
        pytest.skip("Windows の DACL の話")
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    descriptor = ctypes.c_void_p()
    convert = advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW
    convert.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
    ]
    assert convert(sddl, 1, ctypes.byref(descriptor), None), ctypes.get_last_error()
    try:
        put = advapi32.SetFileSecurityW
        put.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p]
        # DACL_SECURITY_INFORMATION と PROTECTED_DACL_SECURITY_INFORMATION
        assert put(str(path), 0x4 | 0x80000000, descriptor), ctypes.get_last_error()
    finally:
        ctypes.WinDLL("kernel32").LocalFree(descriptor)


@_WINDOWS_ONLY
class TestAShelfWhereOnlyTheMakingHandleWorks:
    """Windows の権限を保存する共有のまね（#689）

    共有の側の利用者の SID はこの PC の物と違うので、今の利用者だけに絞った一時の控えを、作った
    本人も名前では開けない ここでは絞る相手を居ない利用者の SID に替え、棚から「中の物を消す」
    権利だけを外して同じ形にする まねられないのは、持ち主の SID が違う事・共有の側が許しを
    決め直す事・受け継がせる許しの無い棚で既定の許しが効かない事（どれも実物の共有で確かめる）
    """

    @pytest.fixture
    def shelf(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        # S-1-5-21-1-2-3-1001
        stranger = bytes((1, 5, 0, 0, 0, 0, 0, 5)) + b"".join(
            part.to_bytes(4, "little") for part in (21, 1, 2, 3, 1001)
        )
        with monkeypatch.context() as patch:
            patch.setattr(native, "safe_io_current_owners", lambda: [stranger])
            access = folder_pin.owner_only_access()
        monkeypatch.setattr(folder_pin, "owner_only_access", lambda: access)
        target = tmp_path / "作品.sme"
        save_project(Project.create(), target)
        shelf = backup_folder(target, tmp_path / "置き場")
        shelf.mkdir(parents=True)
        # 0x1f01bf は、中の物を消す権利（FILE_DELETE_CHILD 0x40）の無いフルコントロール
        _put_dacl(shelf, "D:P(A;;0x1f01bf;;;OW)(A;OIIO;FA;;;OW)")
        return shelf

    def test_a_narrowed_file_cannot_be_opened_by_name(self, shelf: Path) -> None:
        # まねが効いている事の確かめ 壊れると、下の試験が名前で開き直す退行でも通る
        with (
            folder_of(shelf, steady=True) as held,
            held.create_unshared("仮.copying", "仮.private") as writer,
        ):
            writer.write(b"data")
            found = held.stat("仮.copying")
        with pytest.raises(PermissionError):
            (shelf / "仮.copying").read_bytes()
        # 作った時の手を持たないフォルダから、名前で開いて置く ``os.utime`` や名前の削除では見ない
        # バックアップ用の開き方をするので、CI の管理者の特権があると許しを通り越して成功する
        with folder_of(shelf, steady=True) as again, pytest.raises(PermissionError):
            again.place_inherited("仮.copying", "次.sme", (found.device, found.inode))

    @pytest.mark.parametrize("by_hand", [True, False])
    def test_a_backup_is_placed(self, shelf: Path, tmp_path: Path, by_hand: bool) -> None:
        # 壊れると、権限を保存する共有をバックアップの置き場にした人の控えが「アクセスが拒否され
        # ました」で取れず、共有には 1 本も溜まらない（#689）
        target = tmp_path / "作品.sme"
        root = tmp_path / "置き場"
        os.utime(target, ns=(1_600_000_000_000_000_000, 1_600_000_001_000_000_000))
        if by_hand:
            made = _back_up_by_hand(target, root)
            placed = None if made is None else made.path
        else:
            placed = backup_before_save(target, root)
        assert placed is not None
        assert placed.read_bytes() == target.read_bytes()
        assert placed.stat().st_mtime_ns == target.stat().st_mtime_ns
        # 一時の物を残さない
        assert [item.name for item in shelf.iterdir()] == [placed.name]

    @pytest.mark.parametrize("by_hand", [True, False])
    def test_a_failed_copy_leaves_nothing_behind(
        self, shelf: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, by_hand: bool
    ) -> None:
        # 作った時の手で消さずに名前で消すと断られ、失敗するたびに前の中身の写しが共有に残る
        def refuse(*_args: object) -> None:
            raise OSError("時刻を付けられない")

        monkeypatch.setattr(native, "safe_io_set_stat", refuse)
        target, root = tmp_path / "作品.sme", tmp_path / "置き場"
        with pytest.raises(OSError, match="時刻を付けられない"):
            if by_hand:
                _back_up_by_hand(target, root)
            else:
                backup_before_save(target, root)
        assert list(shelf.iterdir()) == []

    @pytest.mark.parametrize("by_hand", [True, False])
    def test_a_backup_its_maker_cannot_read_is_refused(
        self, shelf: Path, tmp_path: Path, by_hand: bool
    ) -> None:
        # 読む分の無い許しだけを受け継がせる共有に置くと、本人が開いて戻せない控えが世代に溜まり、
        # 呼ぶ側は置けたと見て既定の置き場へも控えない（#695 の CodeRabbit）
        _put_dacl(shelf, "D:P(A;;0x1f01bf;;;OW)(A;OIIO;0x110116;;;WD)")
        target, root = tmp_path / "作品.sme", tmp_path / "置き場"
        with pytest.raises(PermissionError):
            if by_hand:
                _back_up_by_hand(target, root)
            else:
                backup_before_save(target, root)
        assert list(shelf.iterdir()) == []

    @staticmethod
    def _access(number: int) -> bytes:
        """開いた物の許し 受け継ぎを計算済みの印（SE_DACL_AUTO_INHERITED）は、許しを当てるたびに
        付き、誰が読めるかを変えないので除く 受け継がない印（保護）は残す"""
        access = native.safe_io_read_access(number)
        assert access is not None
        control = int.from_bytes(access[2:4], "little") & ~0x0400
        return access[:2] + control.to_bytes(2, "little") + access[4:]

    def test_a_taken_name_is_tried_again_with_the_same_handle(self, shelf: Path) -> None:
        # 先の名前がある時に手を放すと、次の名前で置き直す時に名前で開き直し、共有では置けない
        # 棚の許しを当てたまま置き直しを待つと、置けていない一時の物を棚を読める人が開ける
        with folder_of(shelf, steady=True) as held:
            with held.create_unshared("仮.copying", "仮.private") as writer:
                writer.write(b"new")
            (shelf / "先.sme").write_bytes(b"old")
            found = held.stat("仮.copying")
            seen = (found.device, found.inode)
            narrow = self._access(held._made["仮.copying"])
            with pytest.raises(FileExistsError):
                held.place_inherited("仮.copying", "先.sme", seen)
            assert self._access(held._made["仮.copying"]) == narrow
            # 手を持っている間は、ほかの人が名前を替えられない
            with pytest.raises(PermissionError):
                (shelf / "仮.copying").rename(shelf / "別.sme")
            held.place_inherited("仮.copying", "次.sme", seen)
            # 置いた後は手を放している 放さないと、置いた控えをほかのアプリが開けない
            assert (shelf / "次.sme").read_bytes() == b"new"
        assert (shelf / "先.sme").read_bytes() == b"old"


@_WINDOWS_ONLY
class TestReuseWhereTheOwnerIsNotThisPc:
    """持ち主の SID がこの PC の利用者と違う共有のまね（#695 の CodeRabbit）

    逆に、この PC の利用者の SID の方を居ない利用者に替える 置いた物の持ち主は本当の利用者なので、
    共有と同じく合わない
    """

    @pytest.fixture
    def target(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        stranger = bytes((1, 5, 0, 0, 0, 0, 0, 5)) + b"".join(
            part.to_bytes(4, "little") for part in (21, 1, 2, 3, 1001)
        )
        monkeypatch.setattr(native, "safe_io_current_owners", lambda: [stranger])
        target = tmp_path / "作品.sme"
        save_project(Project.create(), target)
        return target

    @pytest.mark.parametrize("by_hand", [True, False])
    def test_refused_saves_keep_one_backup(
        self, target: Path, tmp_path: Path, by_hand: bool
    ) -> None:
        # 持ち主をこの PC の SID とだけ比べると、本体の保存が断られるたびに同じ中身の控えが増え、
        # 容量の上限がある人は古い本物の世代を先に失う
        made = _back_up_for_refused_saves(target, tmp_path / "置き場", 4, by_hand=by_hand)
        assert [item.added for item in made] == [True, False, False, False]
        # 試しに置いた物も残さない
        assert [item.name for item in made[0].shelf.path.iterdir()] == [made[0].path.name]

    def test_a_backup_of_someone_else_is_not_reused(
        self, target: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 今置く物と持ち主の違う控え（別の人の物）を使い回すと、その人だけが許しを変えられる控えが
        # 自分の控えの代わりになる（#653）
        root = tmp_path / "置き場"
        (first,) = _back_up_for_refused_saves(target, root, 1, by_hand=True)
        number = first.path.stat().st_ino
        plain = native.safe_io_read_access

        def other(descriptor: int) -> bytes | None:
            access = plain(descriptor)
            if access is None or os.fstat(descriptor).st_ino != number:
                return access
            # 持ち主の SID の最後の番号だけを替える
            place = int.from_bytes(access[4:8], "little")
            last = place + 8 + 4 * access[place + 1] - 4
            return access[:last] + bytes(4) + access[last + 4 :]

        monkeypatch.setattr(native, "safe_io_read_access", other)
        (again,) = _back_up_for_refused_saves(target, root, 1, by_hand=True)
        assert again.added and again.path != first.path

    def test_a_backup_with_other_access_is_not_reused(self, target: Path, tmp_path: Path) -> None:
        # 許しを足した控えを使い回すと、元を読めない人が読める控えが残り続ける（#654）
        root = tmp_path / "置き場"
        (first,) = _back_up_for_refused_saves(target, root, 1, by_hand=True)
        _put_dacl(first.path, "D:P(A;;FA;;;OW)(A;;FR;;;WD)")
        (again,) = _back_up_for_refused_saves(target, root, 1, by_hand=True)
        assert again.added and again.path != first.path

    def test_a_shelf_that_takes_nothing_new_is_not_reused(
        self, target: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 試しに置けない時に同じ物と見ると、持ち主の分からない控えを自分の控えの代わりにする
        root = tmp_path / "置き場"
        (first,) = _back_up_for_refused_saves(target, root, 1, by_hand=True)

        def refuse(*_args: object) -> None:
            raise PermissionError("棚に新しく作れない")

        monkeypatch.setattr(Folder, "create_unshared", refuse)
        with pytest.raises(PermissionError, match="棚に新しく作れない"):
            _back_up_for_refused_saves(target, root, 1, by_hand=True)
        assert [item.name for item in first.shelf.path.iterdir()] == [first.path.name]


@_WINDOWS_ONLY
class TestTheMakingHandleOnWindows:
    def test_reusing_on_this_pc_places_no_trial(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # この PC の棚でも試しに置くと、新しく作れない棚の控えを使い回せなくなり（#653）、保存の
        # たびに余分な物を作る
        target = tmp_path / "作品.sme"
        save_project(Project.create(), target)
        made: list[str] = []
        plain = Folder.create_unshared

        def counted(held: Folder, name: str, shelter: str) -> BinaryIO:
            made.append(name)
            return plain(held, name, shelter)

        monkeypatch.setattr(Folder, "create_unshared", counted)
        kept = _back_up_for_refused_saves(target, tmp_path / "置き場", 3, by_hand=True)
        assert [item.added for item in kept] == [True, False, False]
        assert len(made) == 1

    def test_a_shelf_its_saver_cannot_read_still_gets_a_backup(self, tmp_path: Path) -> None:
        # NTFS の棚が保存する人に読む許しを渡さなくても置く 共有のための断り方（上の試験）を
        # ここまで広げると、戻す人が別の人の棚に直前の版が残らない（#653 の CodeRabbit）
        target, root = tmp_path / "作品.sme", tmp_path / "置き場"
        save_project(Project.create(), target)
        shelf = backup_folder(target, root)
        shelf.mkdir(parents=True)
        # 中の物へは、書く・消す許しだけを受け継がせる
        _put_dacl(shelf, "D:P(A;;FA;;;OW)(A;OIIO;0x110116;;;WD)")
        made = _back_up_by_hand(target, root)
        assert made is not None
        assert [item.name for item in shelf.iterdir()] == [made.path.name]
        assert made.path.stat().st_size == target.stat().st_size
        with pytest.raises(PermissionError):
            made.path.read_bytes()

    def test_a_failed_reading_closes_its_copy_of_the_handle(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 写した手が開いたまま残ると、消した一時の控えが消えずに棚に残り、同じ失敗のたびに手が溜まる
        def refuse(*_args: object) -> int:
            raise OSError("先頭へ戻せない")

        with folder_of(tmp_path, steady=True) as held:
            with held.create_unshared("仮.copying", "仮.private") as writer:
                writer.write(b"data")
            with monkeypatch.context() as patch:
                patch.setattr(os, "lseek", refuse)
                with pytest.raises(OSError, match="先頭へ戻せない"):
                    held.open_read("仮.copying")
            held.unlink("仮.copying")
            assert list(tmp_path.iterdir()) == []

    def test_a_failed_placing_leaves_nothing_behind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 作った時の手を放さずに片付けると、消すのを断られて前の中身の写しが棚に残り続ける
        target = tmp_path / "作品.sme"
        save_project(Project.create(), target)
        root = tmp_path / "置き場"
        shelf = backup_folder(target, root)
        shelf.mkdir(parents=True)
        monkeypatch.setattr(folder_pin, "STOP_BEFORE_PLACING", True)
        with pytest.raises(OSError, match="interrupted"):
            _back_up_by_hand(target, root)
        assert list(shelf.iterdir()) == []

    def test_a_failed_backup_of_a_read_only_project_leaves_nothing_behind(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 置く前の一時の物に読むだけの印を付けると、置けなかった時に消すのを断られて残り続ける
        target = tmp_path / "作品.sme"
        save_project(Project.create(), target)
        root = tmp_path / "置き場"
        shelf = backup_folder(target, root)
        shelf.mkdir(parents=True)
        target.chmod(stat.S_IREAD)
        monkeypatch.setattr(folder_pin, "STOP_BEFORE_PLACING", True)
        try:
            with pytest.raises(OSError, match="interrupted"):
                backup_before_save(target, root)
        finally:
            target.chmod(stat.S_IREAD | stat.S_IWRITE)
        assert list(shelf.iterdir()) == []

    def test_a_read_only_project_keeps_its_mark(self, tmp_path: Path) -> None:
        # 作品から直に取る控えは、読むだけの印も写す 手で付ける形に替えて印を落とすと、戻した作品が
        # 黙って書き換えられる物になる
        target = tmp_path / "作品.sme"
        save_project(Project.create(), target)
        target.chmod(stat.S_IREAD)
        try:
            placed = backup_before_save(target, tmp_path / "置き場")
            assert placed is not None
            assert placed.read_bytes() == target.read_bytes()
            assert placed.stat().st_mtime_ns == target.stat().st_mtime_ns
            assert not placed.stat().st_mode & stat.S_IWRITE
            placed.chmod(stat.S_IREAD | stat.S_IWRITE)
        finally:
            target.chmod(stat.S_IREAD | stat.S_IWRITE)


class TestOnARealFatDrive:
    def _project(self, place: Path) -> Path:
        path = place / "作品.sme"
        save_project(Project.create(), path)
        return path

    def test_a_project_is_overwritten_again_and_again(self, fat: Path) -> None:
        # 壊れると、USB メモリの上の作品を上書きできない
        path = self._project(fat)
        for _ in range(3):
            save_project(Project.create(), path, expect=replace(expect_now(path), keep_aside=False))
        assert [item.name for item in fat.iterdir()] == ["作品.sme"]

    def test_a_kept_file_is_removed_when_it_gets_old(self, fat: Path) -> None:
        # 壊れると、置き換えるたびに前のファイルが USB メモリに溜まる
        target = fat / "完成.mp4"
        target.write_bytes(b"0")
        for turn in ("1", "2", "3"):
            write_atomic(target, turn, expect=replace(expect_now(target), keep=1))
        kept = [item for item in fat.iterdir() if item != target]
        assert [item.read_bytes() for item in kept] == [b"2"]

    def test_the_copy_for_the_older_version_is_made_and_withdrawn(self, fat: Path) -> None:
        # 壊れると、前の版で開ける写しを取り消せず、保存を断ったのに写しだけが残る
        path = self._project(fat)
        text = path.read_bytes()
        made: list[PlacedCopy] = []
        copy = keep_pre_upgrade_of_approved(
            path,
            expect_now(path),
            writing=serialize.project_version(Project.create()) + 1,
            made=made,
        )
        assert copy is not None and copy.read_bytes() == text
        assert withdraw_copies(made) == [copy]
        assert not copy.exists()

    def test_a_backup_is_placed_on_the_drive(self, fat: Path) -> None:
        # 壊れると、控えの置き場を USB メモリにした人の控えが「アクセスが拒否されました」で取れない
        path = self._project(fat)
        copied = backup_before_save(path, fat / "控え")
        assert copied is not None and copied.read_bytes() == path.read_bytes()

    def test_a_backup_by_hand_is_placed(self, fat: Path) -> None:
        # 壊れると、画面の上書き保存の控えだけが置き場に溜まらない
        path = self._project(fat)
        made = _back_up_by_hand(path, fat / "控え")
        assert made is not None
        assert made.path.read_bytes() == path.read_bytes()
        assert [item.name for item in made.shelf.path.iterdir()] == [made.path.name]

    @pytest.mark.parametrize("by_hand", [True, False])
    def test_refused_saves_keep_one_backup(self, fat: Path, by_hand: bool) -> None:
        # 壊れると、本体の保存が断られてやり直すたびに、同じ中身の控えが置き場に増える
        made = _back_up_for_refused_saves(self._project(fat), fat / "控え", 4, by_hand=by_hand)
        assert [item.added for item in made] == [True, False, False, False]
        assert [item.name for item in made[0].shelf.path.iterdir()] == [made[0].path.name]
