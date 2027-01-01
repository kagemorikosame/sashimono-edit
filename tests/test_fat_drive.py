"""USB メモリの形式（FAT32・exFAT）の上での保存（#663）

FAT は改名でファイルの番号が変わり、ファイルごとの許しを持てない どちらも NTFS だけで試していると
気付けず、USB メモリの上の作品を 1 度も上書きできない版を出す所だった

番号の変わる改名は、どこでも走るよう写して消す形でまねる 許しを持てない事はまねられないので、
本物の FAT のフォルダ（環境変数 ``SASHIMONO_FAT_DIR``）を渡された時だけ走る CI の Windows は
仮のディスクを作って渡す（ci.yml）
"""

from __future__ import annotations

import os
import shutil
import uuid
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

from sashimono.core.io import atomic, serialize
from sashimono.core.io.atomic import TargetChangedError, copy_atomic, expect_now, write_atomic
from sashimono.core.io.folder_pin import Folder, Moved, folder_of, mark_of
from sashimono.core.io.pre_upgrade import (
    PlacedCopy,
    keep_pre_upgrade_of_approved,
    withdraw_copies,
)
from sashimono.core.io.recovery import backup_before_save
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
