"""形式を上げる前の写し（自動更新 F-12-22）

自動更新の後に前の版へ戻した人は、新しい形式で保存し直した作品を開けない
（前の版は「更新してください」で止まる） 上げる前の中身を横に残しておく
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, BinaryIO

import pytest

from sashimono import native
from sashimono.core.io import atomic, folder_pin, pre_upgrade, serialize
from sashimono.core.io.atomic import (
    CopiedOut,
    TargetChangedError,
    copy_out_of_folder,
    expect_now,
)
from sashimono.core.io.folder_pin import pin_folder
from sashimono.core.io.pre_upgrade import (
    PlacedCopy,
    keep_pre_upgrade_of_approved,
    snapshot_of,
    withdraw_copies,
)
from sashimono.core.io.serialize import (
    AVIUTL2_FORMAT_VERSION,
    FORMAT_VERSION,
    NEWEST_FORMAT_VERSION,
    PRE_UPGRADE_SUFFIX,
    checked_older_format,
    is_older_format,
    keep_pre_upgrade_copy,
    project_version,
    save_project,
)
from sashimono.core.model import Clip, Project, Track, TrackKind
from tests.way_back import kept_or_left


def _written(path: Path, version: int) -> str:
    text = json.dumps({"format": "sashimono-project", "version": version, "marker": "前の中身"})
    path.write_text(text, encoding="utf-8")
    return text


def _inheriting_place(tmp_path: Path, shutil: Any, subprocess: Any) -> Path:
    """中に作る物へ ACL を受け継がせる置き場（macOS の継承の許し・Linux の既定の ACL）を作る"""
    place = tmp_path / "置き場"
    place.mkdir()
    inherit = "file_inherit,directory_inherit"
    if sys.platform == "darwin":
        command = ["chmod", "+a", f"everyone allow read,write,execute,{inherit}", str(place)]
    else:
        if shutil.which("setfacl") is None:
            pytest.skip("setfacl が無い")
        command = ["setfacl", "-d", "-m", "u:nobody:rwx", str(place)]
    done = subprocess.run(command, capture_output=True, text=True, check=False)
    if done.returncode != 0:
        pytest.skip(f"ACL を付けられない: {done.stderr}")
    probe = place / "試し.txt"
    probe.write_text("", encoding="utf-8")
    with probe.open("rb") as reader:
        if not native.safe_io_has_acl(reader.fileno()):
            pytest.skip("置き場の ACL が受け継がれない")
    probe.unlink()
    return place


class TestThePreUpgradeCopy:
    def test_an_older_file_is_copied_beside(self, tmp_path: Path) -> None:
        # 写しが残らないと、更新の後で前の版へ戻した人は、新しい形で上書き保存した作品を
        # 前の版で開けず、更新前の中身へも戻せない
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        copy = keep_pre_upgrade_copy(path)
        assert copy == tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        assert copy.read_text(encoding="utf-8") == text

    def test_the_copy_is_the_last_one_before_the_upgrade(self, tmp_path: Path) -> None:
        """前に上げたときの写しは古すぎる 上げる直前の中身の写しを返す（前の写しは上書きせずに
        残し、新しい名前へ置く） 壊れると、前の版で開ける最後の中身が残らない"""
        path = tmp_path / "作品.sme"
        (tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}").write_text("もっと前", encoding="utf-8")
        text = _written(path, FORMAT_VERSION - 1)
        copy = keep_pre_upgrade_copy(path)
        assert copy is not None and copy.read_text(encoding="utf-8") == text

    def test_a_current_file_is_left_alone(self, tmp_path: Path) -> None:
        """上げないなら写さない 保存のたびに写しを作ると、上げる前の中身が上書きされる"""
        path = tmp_path / "作品.sme"
        save_project(Project.create(), path)
        assert keep_pre_upgrade_copy(path) is None
        assert sorted(p.name for p in tmp_path.iterdir()) == ["作品.sme"]

    def test_missing_or_broken_files_are_left_alone(self, tmp_path: Path) -> None:
        # 読めない中身で例外が漏れると、壊れた作品の名前へ上書き保存するときに保存ごと止まり
        # いまの作業を失う
        assert keep_pre_upgrade_copy(tmp_path / "無い.sme") is None
        broken = tmp_path / "壊れた.sme"
        broken.write_text("{", encoding="utf-8")
        assert keep_pre_upgrade_copy(broken) is None

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX の権限の話")
    def test_a_copy_for_another_group_gets_only_the_owner_bits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、画面と CLI の .bak に、元の作品の数字の権限をそのまま付け、グループの違う
        # 写しで、元を読めなかった人が写しなら読める AI の道と同じ placed_mode の決まりを通す
        # （PR #640 の CodeRabbit の指摘） 同じ利用者ではグループの違う作品を作れないので、
        # 作品のグループだけを違うと見せて確かめる
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        path.chmod(0o644)
        inode = path.stat().st_ino
        real_fstat = os.fstat

        class _OtherGroup:
            def __init__(self, status: os.stat_result) -> None:
                self._status = status

            def __getattr__(self, name: str) -> Any:
                if name == "st_gid":
                    return self._status.st_gid + 1
                return getattr(self._status, name)

        def other_group(descriptor: int) -> Any:
            status = real_fstat(descriptor)
            return _OtherGroup(status) if status.st_ino == inode else status

        # 差し替えはこの中だけ戻す undo() は利用者の置き場を一時の所へ向けた設定まで戻す
        with monkeypatch.context() as patched:
            patched.setattr(os, "fstat", other_group)
            copy = keep_pre_upgrade_copy(path)
        assert copy is not None
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600
        assert copy.read_text(encoding="utf-8") == text
        # 同じグループなら元の権限のまま
        copy.unlink()
        same = keep_pre_upgrade_copy(path)
        assert same is not None and stat.S_IMODE(same.stat().st_mode) == 0o644


def _with_rain() -> Project:
    """雨を 1 本置いた作品 版 12 で書く（#595）"""
    from sashimono.core.commands import AddClip, AddTrack
    from sashimono.effects.scenery import RAIN

    track = Track(TrackKind.VIDEO, "V1")
    project = AddTrack(track).apply(Project.create())
    return AddClip(track.id, Clip(timeline_start=0, duration=30, source=RAIN.create())).apply(
        project
    )


class TestTheVersionBeingWritten:
    """写しが要るかは、一番低い版でなく書く版と比べて決める（#595 #652 の CodeRabbit の指摘）"""

    def test_the_version_follows_what_the_project_uses(self) -> None:
        """壊れると、雨を足した作品を書く版が分からず、11 を 12 で上書きする時を見分けられない"""
        assert project_version(Project.create()) == FORMAT_VERSION
        assert project_version(_with_rain()) == AVIUTL2_FORMAT_VERSION

    def test_eleven_raised_to_twelve_keeps_the_copy(self, tmp_path: Path) -> None:
        """11 の作品に雨を足して 12 で上書きする時も、11 を読む版で開ける写しを残す

        壊れると、11 と比べて「古くない」と読み、写しを取らずに 12 で上書きする 11 を読む版へ
        戻した人は「更新してください」で止まり、上げる前の中身へ戻れない 11 のまま書く時は
        前に上げたときの写しを潰さない 12 へ上げる時も、別の中身の .bak は人の物として残し、
        写しは新しい名前へ置く（承認付きの保存と同じ置き方）
        """
        path = tmp_path / "作品.sme"
        copy_name = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        copy_name.write_text("もっと前", encoding="utf-8")
        text = _written(path, FORMAT_VERSION)
        plain = project_version(Project.create())
        assert keep_pre_upgrade_copy(path, writing=plain) is None
        assert copy_name.read_text(encoding="utf-8") == "もっと前"
        copy = keep_pre_upgrade_copy(path, writing=project_version(_with_rain()))
        assert copy is not None and copy.name.startswith("作品.pre-upgrade-")
        assert copy.read_text(encoding="utf-8") == text
        assert copy_name.read_text(encoding="utf-8") == "もっと前"

    def test_eleven_raised_by_a_model_keeps_the_copy(self, tmp_path: Path) -> None:
        """11 の作品にモデルファイルだけを足して上書きする時も、11 を読む版で開ける写しを残す

        壊れると、カメラ制御の無いモデルだけの作品を 11 で書き、上書きの前の写しも取らない
        11 を読む本体はモデルを知らず、何も無い所を正しい絵として黙って開く（#654 の CodeRabbit
        の講評）
        """
        from sashimono.core.commands import AddClip, AddTrack
        from sashimono.effects.sources import MODEL

        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION)
        track = Track(TrackKind.VIDEO, "V1")
        project = AddTrack(track).apply(Project.create())
        model = Clip(timeline_start=0, duration=30, source=MODEL.create())
        project = AddClip(track.id, model).apply(project)
        assert project_version(project) == AVIUTL2_FORMAT_VERSION
        copy = keep_pre_upgrade_copy(path, writing=project_version(project))
        assert copy is not None and copy.read_text(encoding="utf-8") == text

    def test_a_file_that_cannot_be_read_stops_the_overwrite(self, tmp_path: Path) -> None:
        """既にあるのに読めない物は、古くないとみなさず ``OSError`` で上書きを止める

        読めないのを「古くない」と読むと、11 の作品を開いた後に読む権限を失ったとき、写しを
        取らずに 12 で上書きする 無い（新しく保存する）なら写しは要らない
        """
        unreadable = tmp_path / "作品.sme"
        unreadable.mkdir()
        with pytest.raises(OSError):
            keep_pre_upgrade_copy(unreadable, writing=NEWEST_FORMAT_VERSION)
        assert keep_pre_upgrade_copy(tmp_path / "新しい.sme", writing=NEWEST_FORMAT_VERSION) is None

    def test_an_old_project_behind_a_link_is_copied(self, tmp_path: Path) -> None:
        """リンクへの上書きでも、指す先の中身の写しを取る

        本体の保存はリンクそのものを置き換えるので、その名前で開いていた中身は前の版から開けなく
        なる リンクを辿らずに開く所で読むと開けず、リンクへの上書きがどれも断られる
        """
        real = tmp_path / "本物.sme"
        text = _written(real, FORMAT_VERSION - 1)
        link = tmp_path / "作品.sme"
        try:
            link.symlink_to(real)
        except OSError:
            pytest.skip("この機械ではリンクを作れない")
        with pin_folder(tmp_path.resolve()):
            placed = keep_pre_upgrade_of_approved(link, expect_now(link))
        assert placed == tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        assert placed.read_text(encoding="utf-8") == text
        assert not placed.is_symlink()

    def test_a_link_into_another_folder_does_not_widen_who_reads_the_copy(
        self, tmp_path: Path
    ) -> None:
        """リンクの指す先が別のフォルダなら、隣に置く写しを読める人を元より広げない

        指す先のフォルダの権限（通れる人を絞る）はリンクの隣では効かない POSIX は持ち主だけが
        読める写しにする Windows は元のアクセス制御を写せないので、写さずに保存を断る
        """
        inner = tmp_path / "閉じた所"
        inner.mkdir()
        real = inner / "本物.sme"
        _written(real, FORMAT_VERSION - 1)
        real.chmod(0o644)
        link = tmp_path / "作品.sme"
        try:
            link.symlink_to(real)
        except OSError:
            pytest.skip("この機械ではリンクを作れない")
        copy_name = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        with pin_folder(tmp_path.resolve()):
            if sys.platform == "win32":
                with pytest.raises(OSError, match="読める人"):
                    keep_pre_upgrade_of_approved(link, expect_now(link))
                assert not copy_name.exists()
                return
            placed = keep_pre_upgrade_of_approved(link, expect_now(link))
        assert placed == copy_name
        assert stat.S_IMODE(placed.stat().st_mode) & 0o077 == 0

    def test_a_link_into_another_folder_is_not_widened_by_a_plain_save(
        self, tmp_path: Path
    ) -> None:
        """承認の無い画面の保存でも、別のフォルダを指すリンクの隣の写しを読める人を広げない

        承認付きの保存と同じく、POSIX は持ち主だけが読める写しにし、Windows は写さずに断る
        そろえないと、画面の〔保存〕だけ、元のフォルダを通れなかった人が写しを読める
        """
        inner = tmp_path / "閉じた所"
        inner.mkdir()
        real = inner / "本物.sme"
        _written(real, FORMAT_VERSION - 1)
        real.chmod(0o644)
        link = tmp_path / "作品.sme"
        try:
            link.symlink_to(real)
        except OSError:
            pytest.skip("この機械ではリンクを作れない")
        copy_name = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        if sys.platform == "win32":
            with pytest.raises(OSError, match="読める人"):
                keep_pre_upgrade_copy(link, writing=NEWEST_FORMAT_VERSION)
            assert not copy_name.exists()
            return
        placed = keep_pre_upgrade_copy(link, writing=NEWEST_FORMAT_VERSION)
        assert placed == copy_name
        assert stat.S_IMODE(placed.stat().st_mode) & 0o077 == 0

    def test_a_screen_save_naming_itself_as_the_source_still_narrows_the_copy(
        self, tmp_path: Path
    ) -> None:
        """画面の普通の保存は中身を取る所にも書く先の名前（``source=path``）を渡す それでも
        別のフォルダを指すリンクの隣の写しを読める人を広げない

        渡した名前をリンクと見ないと、元の 0644 のまま写しを置き、元のフォルダへ入れない人が
        リンクの隣の写しを読める（#652 の CodeRabbit の指摘） Windows は前と同じく写さずに断る
        """
        inner = tmp_path / "閉じた所"
        inner.mkdir()
        real = inner / "本物.sme"
        _written(real, FORMAT_VERSION - 1)
        real.chmod(0o644)
        link = tmp_path / "作品.sme"
        try:
            link.symlink_to(real)
        except OSError:
            pytest.skip("この機械ではリンクを作れない")
        copy_name = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        if sys.platform == "win32":
            with pytest.raises(OSError, match="読める人"):
                keep_pre_upgrade_copy(link, link, writing=NEWEST_FORMAT_VERSION)
            assert not copy_name.exists()
            return
        placed = keep_pre_upgrade_copy(link, link, writing=NEWEST_FORMAT_VERSION)
        assert placed == copy_name
        assert stat.S_IMODE(placed.stat().st_mode) & 0o077 == 0

    @pytest.mark.skipif(sys.platform == "win32", reason="FIFO は POSIX の物")
    def test_a_fifo_in_place_of_the_project_is_refused_without_waiting(
        self, tmp_path: Path
    ) -> None:
        """作品の名前が書き手のいない FIFO なら、版を確かめる所で待たずに断る

        名前で開いて版を読むと、開く所で書き手を待ち続け、CLI の上書きが戻らない
        """
        path = tmp_path / "作品.sme"
        # mypy は Windows として読み、Windows に無い os.mkfifo と O_NONBLOCK を断る
        # 区切った中は Unix だけと読ませる
        if sys.platform != "win32":
            os.mkfifo(path)
        outcome: list[BaseException | None] = []

        def check() -> None:
            try:
                with pin_folder(tmp_path.resolve()):
                    keep_pre_upgrade_of_approved(path, expect_now(path))
            except BaseException as exc:
                outcome.append(exc)
            else:
                outcome.append(None)

        worker = threading.Thread(target=check, daemon=True)
        worker.start()
        # 直した後は開いてすぐ断るので待たない 待つ上限は、壊れたときに試験を止めるためだけ
        worker.join(10)
        if worker.is_alive():
            # 書き手として開いて、待っている読み手を放す
            if sys.platform != "win32":
                os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
            worker.join(10)
            pytest.fail("FIFO の作品の版を確かめる所で待ち続けた")
        assert outcome and isinstance(outcome[0], OSError)

    def test_a_link_whose_target_is_missing_needs_no_copy_but_is_watched(
        self, tmp_path: Path
    ) -> None:
        """行き先の無いリンクは写しが要らない 確かめた後に行き先が現れたら、置かずに断る

        読めない時と同じに断ると、行き先の無いリンクへの明示した上書きが通らない 現れた行き先を
        照らさないと、古い形式の作品を写し無しで置き換えうる
        """
        link = tmp_path / "作品.sme"
        try:
            link.symlink_to(tmp_path / "本物.sme")
        except OSError:
            pytest.skip("この機械ではリンクを作れない")
        expect = expect_now(link)
        with pin_folder(tmp_path.resolve()):
            assert keep_pre_upgrade_of_approved(link, expect, writing=NEWEST_FORMAT_VERSION) is None
            _written(tmp_path / "本物.sme", FORMAT_VERSION - 1)
            with pytest.raises(TargetChangedError):
                save_project(Project.create(), link, expect=expect, make_parents=False)
        assert link.is_symlink()

    def test_the_backup_of_a_link_to_nothing_is_not_a_changed_target(self, tmp_path: Path) -> None:
        """許した時も今も行き先の無いリンクは、世代の控えを取る時も行き先が無いだけと扱う

        行き先が変わった扱い（TargetChangedError）にすると、控えを取る設定の時だけ、行き先の
        無いリンクへの手の保存が止まる 許した後に行き先が現れた時は今までどおり断る（#650 の
        CodeRabbit）
        """
        link = tmp_path / "作品.sme"
        try:
            link.symlink_to(tmp_path / "本物.sme")
        except OSError:
            pytest.skip("この機械ではリンクを作れない")
        expect = expect_now(link)
        with pin_folder(tmp_path.resolve()):
            assert keep_pre_upgrade_of_approved(link, expect, writing=NEWEST_FORMAT_VERSION) is None
        with pytest.raises(FileNotFoundError):
            snapshot_of(link, expect, tmp_path / "控え.sme")
        _written(tmp_path / "本物.sme", FORMAT_VERSION - 1)
        with pytest.raises(TargetChangedError):
            snapshot_of(link, expect, tmp_path / "控え.sme")

    def test_the_backup_of_a_file_with_extended_access_is_only_for_the_owner(
        self, tmp_path: Path
    ) -> None:
        """世代の控えの写しも、元を開いた手で ACL を見る ACL を持つ元の控えは持ち主だけにする

        見ないと、ACL でグループの人を外していた作品の控えに数字のグループの欄（ACL の上限）が
        付き、元を読めなかった人が控えを読める（#650 の承認の講評）
        """
        if sys.platform == "win32":
            pytest.skip("Windows の許しは DACL で写す")
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION)
        path.chmod(0o640)
        if sys.platform == "darwin":
            # 拒む許しにすると持ち主も読めず控えが取れない 足す許しで ACL を持たせる
            command = ["chmod", "+a", "everyone allow write", str(path)]
        else:
            if shutil.which("setfacl") is None:
                pytest.skip("setfacl が無い")
            # 名前付きの許しを足すと、数字のグループの欄は ACL の上限になる
            command = ["setfacl", "-m", "u:nobody:r", str(path)]
        done = subprocess.run(command, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            pytest.skip(f"ACL を付けられない: {done.stderr}")
        copied = snapshot_of(path, expect_now(path), tmp_path / "控え.sme")
        assert copied.extended
        placed = tmp_path / "置いた控え.sme"
        placed.write_bytes(b"")
        assert atomic.placed_mode(copied, placed.stat()) & 0o077 == 0

    def test_access_that_cannot_be_read_makes_the_backup_only_for_the_owner(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """ACL を問い合わせて判らない時は、控えを持ち主だけにする側へ倒す 保存は止めない

        判らないのを持たないと見ると、ACL で外されていた人が控えを読めるかもしれない
        """
        if sys.platform == "win32":
            pytest.skip("Windows の許しは DACL で写す")
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION)
        path.chmod(0o640)

        def unknown(_descriptor: int) -> bool:
            raise OSError(errno.EOPNOTSUPP, "ACL を読めない")

        monkeypatch.setattr(native, "safe_io_has_acl", unknown)
        copied = snapshot_of(path, expect_now(path), tmp_path / "控え.sme")
        assert copied.extended
        placed = tmp_path / "置いた控え.sme"
        placed.write_bytes(b"")
        assert atomic.placed_mode(copied, placed.stat()) & 0o077 == 0

    def test_the_narrowing_is_decided_on_the_target_that_is_copied(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """写しの権限を絞るかは、写すのと同じ 1 度だけ解いた行き先で決める

        決める所でリンクを読み直すと、その間だけ同じフォルダの囮へ差し替えて戻されたとき、閉じた
        フォルダの物の写しを元の権限（0644）のままリンクの隣へ置く 試験は決める所でリンクを
        解く時だけ囮を指させて、すぐ戻す（リンクの身元は名前の付け替えで保つ）
        """
        if sys.platform == "win32":
            pytest.skip("POSIX の権限の話")
        inner = tmp_path / "閉じた所"
        inner.mkdir()
        real = inner / "本物.sme"
        _written(real, FORMAT_VERSION - 1)
        real.chmod(0o644)
        decoy = tmp_path / "囮.sme"
        _written(decoy, FORMAT_VERSION - 1)
        link = tmp_path / "作品.sme"
        link.symlink_to(real)
        original = Path.resolve

        def swapped(self: Path, strict: bool = False) -> Path:
            if self == link and sys._getframe(1).f_code.co_name in (
                "linked_elsewhere",
                "target_elsewhere",
            ):
                aside = tmp_path / "退けたリンク"
                link.rename(aside)
                link.symlink_to(decoy)
                try:
                    return original(self, strict=strict)
                finally:
                    link.unlink()
                    aside.rename(link)
            return original(self, strict=strict)

        monkeypatch.setattr(Path, "resolve", swapped)
        with pin_folder(tmp_path.resolve()):
            placed = keep_pre_upgrade_of_approved(link, expect_now(link))
        monkeypatch.undo()
        assert placed is not None
        assert stat.S_IMODE(placed.stat().st_mode) & 0o077 == 0

    def test_a_plain_save_waits_for_no_fifo(self, tmp_path: Path) -> None:
        """承認の無い画面の保存も、作品の場所が書き手のいない FIFO なら待たずに断る

        名前で普通に開いて版を読むと、書き手が現れるまで開く所で止まり、画面の保存が戻らない
        """
        if sys.platform == "win32":
            pytest.skip("FIFO は POSIX の物")
        path = tmp_path / "作品.sme"
        # mypy は Windows として読み、Windows に無い os.mkfifo と O_NONBLOCK を断る
        # 区切った中は Unix だけと読ませる
        if sys.platform != "win32":
            os.mkfifo(path)
        outcome: list[BaseException | None] = []

        def check() -> None:
            try:
                keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION)
            except BaseException as exc:
                outcome.append(exc)
            else:
                outcome.append(None)

        worker = threading.Thread(target=check, daemon=True)
        worker.start()
        # 直した後は開いてすぐ断るので待たない 待つ上限は、壊れたときに試験を止めるためだけ
        worker.join(10)
        if worker.is_alive():
            if sys.platform != "win32":
                os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
            worker.join(10)
            pytest.fail("FIFO の作品の版を確かめる所で待ち続けた")
        assert outcome and isinstance(outcome[0], OSError)

    def test_a_plain_save_stops_when_the_file_turned_old_after_the_check(
        self, tmp_path: Path
    ) -> None:
        """承認の無い保存も、写しが要らないと見た後に書く先が古い形式へ替われば置かずに断る

        確かめた物の身元を本体を置く所へ渡さないと、写しを作らないまま古い作品を新しい形式で
        置き換える 置き換えた前のファイルは隣に残さない（前と同じ）
        """
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION)
        guard = replace(expect_now(path), keep_aside=False)
        assert keep_pre_upgrade_copy(path, writing=FORMAT_VERSION, expect=guard) is None
        path.write_text(
            json.dumps({"format": "sashimono-project", "version": 1, "marker": "替えた古い物"}),
            encoding="utf-8",
        )
        with pytest.raises(TargetChangedError):
            save_project(Project.create(), path, expect=guard)
        assert json.loads(path.read_text(encoding="utf-8"))["marker"] == "替えた古い物"
        again = replace(expect_now(path), keep_aside=False)
        assert keep_pre_upgrade_copy(path, writing=FORMAT_VERSION, expect=again) is not None
        save_project(Project.create(), path, expect=again)
        assert not list(tmp_path.glob("作品.before-*"))

    def test_a_plain_save_through_a_link_stops_when_the_target_turned_old(
        self, tmp_path: Path
    ) -> None:
        """承認の無い保存でリンクの行き先が確かめた後に古い形式へ替われば、置かずに断る

        リンクそのものだけを照らすと、写しを作らないまま古い作品を新しい形式で置き換える
        """
        real, link = self._linked_current(tmp_path)
        guard = replace(expect_now(link), keep_aside=False)
        assert keep_pre_upgrade_copy(link, writing=FORMAT_VERSION, expect=guard) is None
        real.write_text(
            json.dumps({"format": "sashimono-project", "version": 1, "marker": "替えた古い物"}),
            encoding="utf-8",
        )
        with pytest.raises(TargetChangedError):
            save_project(Project.create(), link, expect=guard)
        assert link.is_symlink()

    def test_a_wider_copy_with_the_same_content_is_not_reused(self, tmp_path: Path) -> None:
        """同じ中身でも、新しく作る写しより書ける人が広い写しは使い回さず、新しい名前で作る

        使い回すと、元の作品を書き換えられない人が、保存の後に戻る写しを書き換えられる
        """
        if sys.platform == "win32":
            pytest.skip("POSIX の権限の話")
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        path.chmod(0o644)
        bak = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        bak.write_text(text, encoding="utf-8")
        bak.chmod(0o666)
        with pin_folder(tmp_path.resolve()):
            placed = keep_pre_upgrade_of_approved(path, expect_now(path))
        assert placed is not None and placed != bak
        assert placed.read_text(encoding="utf-8") == text
        assert stat.S_IMODE(placed.stat().st_mode) == 0o644
        plain = keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION)
        assert plain is not None and plain != bak

    def test_a_narrower_copy_with_the_same_content_is_not_reused(self, tmp_path: Path) -> None:
        """同じ中身でも、新しく作る写しより読める人が狭い写しも使い回さず、新しい名前で作る

        使い回すと、保存する人には読めても前の版で戻す人（グループの人）には読めない写しを案内し、
        新しい写しを作らずに本体を上げるので、戻す人は元の作品も写しも開けない（#646 と同じ）
        """
        if sys.platform == "win32":
            pytest.skip("POSIX の権限の話")
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        path.chmod(0o644)
        bak = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        bak.write_text(text, encoding="utf-8")
        bak.chmod(0o600)
        with pin_folder(tmp_path.resolve()):
            placed = keep_pre_upgrade_of_approved(path, expect_now(path))
        assert placed is not None and placed != bak
        assert stat.S_IMODE(placed.stat().st_mode) == 0o644
        assert stat.S_IMODE(bak.stat().st_mode) == 0o600

    def test_a_reused_copy_is_written_out_first(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """同じ中身の写しを使い回す前に、その写しを書き切る（fsync）

        前の版の書き手は写しを書き切らずに名前を付けていた 書き切らずに使い回して本体を上げると、
        直後に電源が落ちた時に前の版で開ける物が残らない（#652 の CodeRabbit の指摘）
        """
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        first = keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION)
        assert first is not None
        bak = first.stat()
        flushed: list[tuple[int, int]] = []
        real_fsync = os.fsync

        def watching(handle: int) -> None:
            found = os.fstat(handle)
            flushed.append((found.st_dev, found.st_ino))
            real_fsync(handle)

        monkeypatch.setattr(os, "fsync", watching)
        assert keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION) == first
        assert (bak.st_dev, bak.st_ino) in flushed

    def test_a_copy_that_cannot_be_written_out_is_not_reused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """使い回す写しを書き切れなければ、人の .bak は置き換えずに新しく書き切った写しを作る

        書き切れない写しを使い回すと、電源が落ちた時に前の版で開ける物が残らない
        """
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        first = keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION)
        assert first is not None
        bak = first.stat()
        real_fsync = os.fsync

        def refusing(handle: int) -> None:
            found = os.fstat(handle)
            if (found.st_dev, found.st_ino) == (bak.st_dev, bak.st_ino):
                raise OSError(5, "書き切れない")
            real_fsync(handle)

        monkeypatch.setattr(os, "fsync", refusing)
        placed = keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION)
        assert placed is not None and placed != first
        assert placed.read_text(encoding="utf-8") == text
        assert first.read_text(encoding="utf-8") == text
        assert first.stat().st_ino == bak.st_ino

    def test_a_copy_swapped_after_the_check_is_not_reused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """中身と権限を確かめた写しの名前が、書き切る間に別のファイルへ替わったら使い回さない

        名前で開き直すと、確かめていない物を前の版で開ける写しとして案内する（#652 の CodeRabbit
        の講評）
        """
        if sys.platform == "win32":
            pytest.skip(
                "Windows は確かめた手を開いている間、その名前を別のファイルで置き換えられない"
            )
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        first = keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION)
        assert first is not None
        decoy = tmp_path / "囮.txt"
        decoy.write_text("確かめていない中身", encoding="utf-8")
        real_no_wider = atomic._no_wider
        swapped: list[bool] = []

        def swapping(reader: BinaryIO, origin: Any) -> bool:
            # 確かめた手を開いたまま名前だけを囮へ替える
            fine = real_no_wider(reader, origin)
            if not swapped:
                swapped.append(True)
                decoy.replace(first)
            return fine

        monkeypatch.setattr(atomic, "_no_wider", swapping)
        placed = keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION)
        assert swapped
        assert placed is not None and placed != first
        assert placed.read_text(encoding="utf-8") == text

    def test_a_link_target_swapped_for_a_link_after_resolving_is_not_followed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """画面の普通の保存で、解いた行き先の名前が別のリンクに替わっても辿り直さない

        辿ると、権限を決めたのとは別のフォルダの作品を写し、同じフォルダの写しとして元の権限の
        まま置く（#652 の CodeRabbit の講評）
        """
        if sys.platform == "win32":
            pytest.skip("POSIX の権限の話")
        hidden = tmp_path / "閉じた所"
        hidden.mkdir()
        secret = hidden / "秘密.sme"
        secret.write_text(
            json.dumps({"format": "sashimono-project", "version": 1, "marker": "秘密"}),
            encoding="utf-8",
        )
        secret.chmod(0o644)
        real = tmp_path / "本物.sme"
        _written(real, FORMAT_VERSION - 1)
        real.chmod(0o644)
        link = tmp_path / "作品.sme"
        link.symlink_to(real)
        real_resolve = serialize.resolve_link

        def then_swapped(found: Path, **options: Any) -> Path:
            target = real_resolve(found, **options)
            if found == link:
                target.unlink()
                target.symlink_to(secret)
            return target

        monkeypatch.setattr(serialize, "resolve_link", then_swapped)
        with pytest.raises(OSError):
            keep_pre_upgrade_copy(link, link, writing=NEWEST_FORMAT_VERSION)
        for placed in tmp_path.glob("作品.*"):
            if placed != link:
                assert "秘密" not in placed.read_text(encoding="utf-8")

    def test_a_new_copy_does_not_keep_an_acl_from_its_folder(self, tmp_path: Path) -> None:
        """置き場が受け継がせる ACL（macOS の継承の許し・Linux の既定の ACL）を新しい写しから外す

        外さないと、写しは作った時から置き場の許しを持ち、元の作品を読めない人にも読める写しに
        なる（#652 の CodeRabbit の講評）
        """
        import shutil
        import subprocess

        if sys.platform == "win32":
            pytest.skip("Windows の許しは DACL で写す")
        place = _inheriting_place(tmp_path, shutil, subprocess)
        path = place / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        path.chmod(0o600)
        copy = keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION)
        assert copy is not None and copy.read_text(encoding="utf-8") == text
        with copy.open("rb") as reader:
            assert not native.safe_io_has_acl(reader.fileno())
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600

    def test_a_scratch_never_has_the_acl_of_its_folder_even_for_a_moment(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """置き場の既定の ACL の中でも、写しの仮のファイルは置き場に現れた時から ACL を持たない

        置き場へじかに作ってから ACL を外すと、外す前に開かれた手は、後から書く中身（元の作品を
        読めない人には見せない前の版の作品）を読める（#652 の CodeRabbit の講評） 作った手を
        受け取った時点で ACL を持っていれば、その間に開ける
        """
        import shutil
        import subprocess

        from sashimono.core.io import folder_pin

        if sys.platform == "win32":
            pytest.skip("Windows の許しは DACL で写す")
        place = _inheriting_place(tmp_path, shutil, subprocess)
        path = place / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        path.chmod(0o600)
        seen: list[tuple[str, bool]] = []
        real_create = folder_pin.Folder.create

        def watching(self: Any, name: str, **options: Any) -> Any:
            handle = real_create(self, name, **options)
            if options.get("private"):
                # 置き場の中の名前で開き直して見る（ほかの人が開ける物か）
                with (self.path / name).open("rb") as made:
                    seen.append((name, native.safe_io_has_acl(made.fileno())))
            return handle

        monkeypatch.setattr(folder_pin.Folder, "create", watching)
        copy = keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION)
        assert copy is not None and copy.read_text(encoding="utf-8") == text
        assert seen and not any(found for _name, found in seen)
        # 仮のフォルダは残さない
        shelters = [
            found for found in place.iterdir() if found.name.endswith(atomic.SHELTER_SUFFIX)
        ]
        assert not shelters

    def test_a_copy_in_a_setgid_folder_keeps_the_group(self, tmp_path: Path) -> None:
        """setgid のフォルダでは、写しも親のグループを受け継ぎ、グループの人が読める権限を保つ

        仮のフォルダの chmod で setgid を落とすと、写しのグループが保存した人の実効グループになり、
        持ち主の分だけに絞られて、元の作品を読めたグループの人が写しを読めない（#652 の
        CodeRabbit の指摘）
        """
        if sys.platform == "win32":
            pytest.skip("POSIX の権限の話")
        others = [group for group in os.getgroups() if group != os.getegid()]
        if not others:
            pytest.skip("実効グループのほかに入っているグループが無い")
        place = tmp_path / "共有"
        place.mkdir()
        os.chown(place, -1, others[0])
        place.chmod(0o2770)
        path = place / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        path.chmod(0o640)
        assert path.stat().st_gid == others[0]
        copy = keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION)
        assert copy is not None and copy.read_text(encoding="utf-8") == text
        assert copy.stat().st_gid == others[0]
        assert stat.S_IMODE(copy.stat().st_mode) == 0o640

    def test_a_copy_of_a_file_narrowed_by_an_acl_keeps_only_the_owner(self, tmp_path: Path) -> None:
        """元の作品が ACL で読める人を絞っていれば、ACL を持たない写しは持ち主の分だけにする

        ACL を持つファイルのグループの欄は ACL の上限で、同じ数字を ACL の無い写しに付けると、
        元では外されていたグループの人が写しを読める（#652 の CodeRabbit の講評）
        """
        import shutil
        import subprocess

        if sys.platform == "win32":
            pytest.skip("POSIX の権限の話")
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        path.chmod(0o640)
        if sys.platform == "darwin":
            command = ["chmod", "+a", "nobody deny read", str(path)]
        else:
            if shutil.which("setfacl") is None:
                pytest.skip("setfacl が無い")
            command = ["setfacl", "-m", "u:nobody:r", str(path)]
        done = subprocess.run(command, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            pytest.skip(f"ACL を付けられない: {done.stderr}")
        copy = keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION)
        assert copy is not None and copy.read_text(encoding="utf-8") == text
        assert stat.S_IMODE(copy.stat().st_mode) & 0o077 == 0

    def test_a_copy_is_made_under_a_umask_without_the_owner_read(self, tmp_path: Path) -> None:
        """持ち主の読みを落とす umask（0444）でも、画面の保存の写しを作る 権限は元の作品にそろえる

        壊れると、使い捨ての写しや仮のフォルダが持ち主にも読めない権限で作られ、読むために開けずに
        上書きを止める（PR #646 の CodeRabbit の指摘）
        """
        if sys.platform == "win32":
            pytest.skip("POSIX の umask の話")
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        path.chmod(0o640)
        before = os.umask(0o444)
        try:
            copy = keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION)
        finally:
            os.umask(before)
        assert copy is not None and copy.read_text(encoding="utf-8") == text
        assert stat.S_IMODE(copy.stat().st_mode) == 0o640
        shelters = [
            found for found in tmp_path.iterdir() if found.name.endswith(atomic.SHELTER_SUFFIX)
        ]
        assert not shelters

    def test_an_approved_copy_is_made_under_a_umask_without_the_owner_read(
        self, tmp_path: Path
    ) -> None:
        """持ち主の読みを落とす umask（0444）でも、承認付きの保存の写しを作る

        使い捨ての所へ写した物（``copy_out_of_folder``）が 0200 で作られると、写した後に自分で
        読めず、版を確かめられずに保存を止める（PR #646 の CodeRabbit の指摘）
        """
        if sys.platform == "win32":
            pytest.skip("POSIX の umask の話")
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        path.chmod(0o640)
        before = os.umask(0o444)
        try:
            with pin_folder(tmp_path.resolve()):
                placed = keep_pre_upgrade_of_approved(path, expect_now(path))
        finally:
            os.umask(before)
        assert placed is not None and placed.read_text(encoding="utf-8") == text
        assert stat.S_IMODE(placed.stat().st_mode) == 0o640

    def test_a_shelter_swapped_for_a_link_after_being_seen_keeps_the_link_target(
        self, tmp_path: Path
    ) -> None:
        # 仮のフォルダの権限を整える時は、見た物と同じ実体へ当て、名前で辿り直さない 壊れると、
        # 見た後に名前を自分の別のフォルダへのリンクへ替えられた時、リンクの先の権限を変えてしまう
        # （PR #646 の 787abf7f への CodeRabbit の指摘） 見た物のままなら持ち主の rwx に整える
        if sys.platform == "win32":
            pytest.skip("仮のフォルダは Linux と macOS だけで作る")
        shelter = tmp_path / "作品.sme.0123.private"
        shelter.mkdir()
        shelter.chmod(0o300)
        seen = shelter.stat()
        other = tmp_path / "他の物"
        other.mkdir()
        other.chmod(0o300)
        handle = os.open(tmp_path, os.O_RDONLY)
        try:
            native.safe_io_narrow_shelter(
                handle, str(tmp_path), shelter.name, seen.st_dev, seen.st_ino, 0o700
            )
            assert stat.S_IMODE(shelter.stat().st_mode) == 0o700
            shelter.rename(tmp_path / "退けた物")
            shelter.symlink_to(other, target_is_directory=True)
            with pytest.raises(OSError):
                native.safe_io_narrow_shelter(
                    handle, str(tmp_path), shelter.name, seen.st_dev, seen.st_ino, 0o700
                )
            assert stat.S_IMODE(other.stat().st_mode) == 0o300
        finally:
            os.close(handle)
            other.chmod(0o700)

    def test_a_shelter_swapped_for_another_own_folder_keeps_its_permissions(
        self, tmp_path: Path
    ) -> None:
        # 権限は開いて身元を照らした手へ当て、名前では当てない 名前で当てると、見た後に同じ名前へ
        # 自分の別のフォルダを移された時、そのフォルダの権限を変えてから断る（#654 の CodeRabbit
        # の講評 macOS とそのほかの Unix）
        if sys.platform == "win32":
            pytest.skip("仮のフォルダは Linux と macOS だけで作る")
        shelter = tmp_path / "作品.sme.0123.private"
        shelter.mkdir()
        shelter.chmod(0o300)
        seen = shelter.stat()
        shelter.rename(tmp_path / "退けた物")
        shelter.mkdir()
        shelter.chmod(0o300)
        handle = os.open(tmp_path, os.O_RDONLY)
        try:
            with pytest.raises(OSError):
                native.safe_io_narrow_shelter(
                    handle, str(tmp_path), shelter.name, seen.st_dev, seen.st_ino, 0o700
                )
            assert stat.S_IMODE(shelter.stat().st_mode) == 0o300
        finally:
            os.close(handle)
            shelter.chmod(0o700)
            (tmp_path / "退けた物").chmod(0o700)

    def test_a_shelter_replaced_after_being_seen_is_not_removed(self, tmp_path: Path) -> None:
        # 落ちて残った仮のフォルダを片付ける時は、並べた時に見た実体と消す実体を照らす 壊れると、
        # 見た後に棚の項目を改名できる別の書き手が同じ名前へ別のフォルダを置いた時、そのフォルダと
        # 中の物（仮のファイルと同じ名前の物）まで消す（#654 の CodeRabbit の指摘）
        if sys.platform == "win32":
            pytest.skip("仮のフォルダは Linux と macOS だけで作る")
        shelter = tmp_path / ".20200101-000000-000000-0123abcd.copying.private"
        shelter.mkdir(mode=0o700)
        (shelter / "w").write_bytes(b"")
        seen = shelter.stat()
        shelter.rename(tmp_path / "退けた物")
        shelter.mkdir(mode=0o700)
        (shelter / "w").write_bytes(b"other")
        handle = os.open(tmp_path, os.O_RDONLY)
        try:
            with pytest.raises(OSError):
                native.safe_io_remove_shelter(
                    handle, str(tmp_path), shelter.name, (seen.st_dev, seen.st_ino)
                )
            assert (shelter / "w").read_bytes() == b"other"
            # 見た物のままなら中ごと消す
            now = shelter.stat()
            native.safe_io_remove_shelter(
                handle, str(tmp_path), shelter.name, (now.st_dev, now.st_ino)
            )
            assert not shelter.exists()
        finally:
            os.close(handle)

    def test_the_copy_is_placed_only_in_the_folder_seen_at_the_start(self, tmp_path: Path) -> None:
        """画面の普通の保存が保存の始めに覚えたフォルダの身元と、写しを置く所が違えば置かずに断る

        照らさないと、確かめた後に親の行き先を替えられた時、本体の置き換えは断れても写しだけを
        別のフォルダに残す（#646 の CodeRabbit の講評 CLI と同じ照らし）
        """
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        elsewhere = replace(expect_now(path), folder=(0, 0))
        with pytest.raises(atomic.TargetChangedError):
            keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION, expect=elsewhere)
        assert sorted(item.name for item in tmp_path.iterdir()) == ["作品.sme"]
        assert (
            keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION, expect=expect_now(path))
            is not None
        )

    def test_an_approved_copy_is_placed_only_in_the_approved_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """許した保存の写しも、置く所が許した時のフォルダかを照らし、違えば置かずに断る

        始めだけ照らすと、読んだ後に親の行き先を替えられた時、写しだけを許していないフォルダへ
        置く（#652 の CodeRabbit の講評）
        """
        folder = tmp_path / "作業"
        folder.mkdir()
        path = folder / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        approved = expect_now(path)
        real = checked_older_format

        def swap_after_reading(snapshot: Path, writing: int) -> bool:
            older = real(snapshot, writing)
            folder.rename(tmp_path / "移した")
            folder.mkdir()
            return older

        monkeypatch.setattr(pre_upgrade, "checked_older_format", swap_after_reading)
        with pytest.raises(atomic.TargetChangedError):
            keep_pre_upgrade_of_approved(path, approved, writing=NEWEST_FORMAT_VERSION)
        assert list(folder.iterdir()) == []
        assert sorted(item.name for item in (tmp_path / "移した").iterdir()) == ["作品.sme"]

    def test_a_shelter_left_by_a_crashed_writer_is_swept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """控えの写しを作る途中で落ちた書き手の仮のフォルダは、古ければ次の書き込みで片付ける

        片付けないと、落ちるたびに作品の隣へ隠れたフォルダが積もる
        """
        if sys.platform == "win32":
            pytest.skip("仮のフォルダは Linux と macOS だけで作る")
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        # 写しの仮のファイルは写しの名前（作品.sme.bak）から作る
        copy_name = path.name + PRE_UPGRADE_SUFFIX
        left = tmp_path / f"{atomic._scratch_head(copy_name)}.0123abcd{atomic.SHELTER_SUFFIX}"
        left.mkdir(mode=0o700)
        (left / "w").write_text("書きかけ", encoding="utf-8")
        fresh = tmp_path / f"{atomic._scratch_head(copy_name)}.4567cdef{atomic.SHELTER_SUFFIX}"
        fresh.mkdir(mode=0o700)
        old = (atomic._wall_clock() - atomic.STALE_WRITING_SECONDS - 60) * 1_000_000_000
        os.utime(left, ns=(int(old), int(old)))
        assert keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION) is not None
        assert not left.exists()
        # 今まさに作っている（新しい）物は消さない
        assert fresh.is_dir()

    def test_a_copy_with_an_extra_acl_is_not_reused(self, tmp_path: Path) -> None:
        """同じ中身と権限でも、権限の数字の外の許し（macOS の拡張の ACL・Linux の POSIX ACL）が
        付いた写しは使い回さない

        数字では持ち主だけでも、ACL で別の人に書かせうる 使い回すと、元を書き換えられない人が
        前の版の写しを書き換えられる（#652 の CodeRabbit の講評）
        """
        import shutil
        import subprocess

        if sys.platform == "win32":
            pytest.skip("Windows の許しは DACL で比べる")
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        path.chmod(0o644)
        bak = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        bak.write_text(text, encoding="utf-8")
        bak.chmod(0o644)
        if sys.platform == "darwin":
            command = ["chmod", "+a", "everyone allow write", str(bak)]
        else:
            if shutil.which("setfacl") is None:
                pytest.skip("setfacl が無い")
            # 名前付きの許しは読むだけにし、権限の数字（0644）は変えない
            command = ["setfacl", "-m", "u:nobody:r", str(bak)]
        done = subprocess.run(command, capture_output=True, text=True, check=False)
        if done.returncode != 0:
            pytest.skip(f"ACL を付けられない: {done.stderr}")
        with bak.open("rb") as reader:
            assert native.safe_io_has_acl(reader.fileno())
        with pin_folder(tmp_path.resolve()):
            placed = keep_pre_upgrade_of_approved(path, expect_now(path))
        assert placed is not None and placed != bak
        assert placed.read_text(encoding="utf-8") == text

    def test_a_copy_of_another_group_is_not_reused(self, tmp_path: Path) -> None:
        """同じ中身でも、新しく作る写しとグループの違う写しは使い回さず、同じグループの正しい写しは
        使い回す

        候補のグループを基準にすると、別のグループの持ち主だけの写しを正しいと見て使い回し、
        元のグループの人が前の版で戻す時に読めない（#646 と同じ）
        """
        if sys.platform == "win32":
            pytest.skip("POSIX の権限の話")
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        path.chmod(0o644)
        group = path.stat().st_gid
        others = [found for found in os.getgroups() if found != group]
        if not others:
            pytest.skip("ほかのグループに入っていない")
        bak = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        bak.write_text(text, encoding="utf-8")
        os.chown(bak, -1, others[0])
        bak.chmod(0o600)
        with pin_folder(tmp_path.resolve()):
            placed = keep_pre_upgrade_of_approved(path, expect_now(path))
        assert placed is not None and placed != bak
        assert placed.stat().st_gid == group
        assert stat.S_IMODE(placed.stat().st_mode) == 0o644
        # 今置いた物は新しく作る写しと同じ属性なので、次は使い回す
        with pin_folder(tmp_path.resolve()):
            assert keep_pre_upgrade_of_approved(path, expect_now(path)) == placed

    def test_a_copy_owned_by_someone_else_is_not_reused_on_windows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Windows で同じ中身と許しの写しでも、持ち主が今の利用者でなければ使い回さない

        持ち主は許しの並びに関わらず許しを書き換えられるので、別の人の写しを使い回すと、その人が
        後から前の版の写しを広げたり書き換えたりできる（#646 と同じ）
        """
        if sys.platform != "win32":
            pytest.skip("Windows のアクセス制御の話")
        path = self._restricted(tmp_path / "作品.sme")
        first = keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION)
        assert first is not None
        with first.open("rb") as reader:
            access = native.safe_io_read_access(reader.fileno())
        assert access is not None
        # 自分で置いた写しの持ち主は、今の利用者の物と見る（見なければ写しが毎回増える）
        assert atomic._owner_of(access) in native.safe_io_current_owners()
        assert keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION) == first
        monkeypatch.setattr(native, "safe_io_current_owners", lambda: [])
        other = keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION)
        assert other is not None and other != first

    def test_a_looping_link_is_refused_as_an_os_error(self, tmp_path: Path) -> None:
        """循環したリンクへの保存は OSError で断る

        Python 3.12 の Path.resolve は循環で RuntimeError を上げる そのまま通すと保存の所の
        OSError の受け止めを抜け、断る理由を出さずに画面や CLI ごと落ちる（#646 と同じ）
        """
        first = tmp_path / "作品.sme"
        second = tmp_path / "向こう.sme"
        try:
            first.symlink_to(second)
            second.symlink_to(first)
        except OSError as exc:
            pytest.skip(f"リンクを作れない: {exc}")
        with pytest.raises(OSError):
            keep_pre_upgrade_copy(first, writing=NEWEST_FORMAT_VERSION)
        with pin_folder(tmp_path.resolve()), pytest.raises(OSError):
            keep_pre_upgrade_of_approved(first, expect_now(first), writing=NEWEST_FORMAT_VERSION)
        with pytest.raises(OSError):
            serialize.resolve_link(first, strict=True)

    def test_a_save_that_keeps_the_version_does_not_ask_for_access(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """版を上げない保存と世代の控えは、読める人（Windows のアクセス制御）を問い合わせない

        問い合わせると、問い合わせを受けない所（SMB の一部など）で、写しの要らないいつもの保存や
        控えまで止まる（#646 と同じ）
        """

        def refused(*_args: object) -> bytes:
            raise OSError(50, "問い合わせを受けない")

        path = tmp_path / "作品.sme"
        _written(path, NEWEST_FORMAT_VERSION)
        monkeypatch.setattr(native, "safe_io_read_access", refused)
        assert keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION) is None
        with pin_folder(tmp_path.resolve()):
            assert (
                keep_pre_upgrade_of_approved(path, expect_now(path), writing=NEWEST_FORMAT_VERSION)
                is None
            )
        copy_out_of_folder(path, tmp_path / "使い捨て.sme")

    def test_access_that_cannot_be_read_stops_the_copy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """写しが要る時にアクセス制御を読めなければ、写しを作らずに保存を断る

        読めないのを「制限が無い」と読むと、Windows では置く所から広い読み取りを受け継いだ写しを
        作り、絞っていた作品の前の中身を誰でも読める
        """

        def refused(*_args: object) -> bytes:
            raise PermissionError(5, "読めない")

        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        monkeypatch.setattr(native, "safe_io_read_access", refused)
        with pytest.raises(OSError):
            keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION)
        with pin_folder(tmp_path.resolve()), pytest.raises(OSError):
            keep_pre_upgrade_of_approved(path, expect_now(path), writing=NEWEST_FORMAT_VERSION)
        assert sorted(found.name for found in tmp_path.iterdir()) == ["作品.sme"]

    def test_the_scratch_file_has_the_readers_of_the_original_from_the_start(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Windows の写しの仮のファイルは、作った時から元の作品のアクセス制御を持つ

        作った後に絞ると、絞る前に開かれたハンドルで、後から書いた前の作品の中身を読まれる
        （Windows は許しをハンドルを開く時に決める #646 と同じ）
        """
        if sys.platform != "win32":
            pytest.skip("Windows のアクセス制御の話")
        from sashimono.core.io import folder_pin

        path = self._restricted(tmp_path / "作品.sme")
        with path.open("rb") as reader:
            wanted = native.safe_io_read_access(reader.fileno())
        assert wanted is not None, "アクセス制御を読めなかった"
        seen: list[bytes | None] = []
        real_create = folder_pin.Folder.create

        def watching(self: Any, name: str, **options: Any) -> Any:
            handle = real_create(self, name, **options)
            if options.get("private"):
                with (self.path / name).open("rb") as made:
                    seen.append(native.safe_io_read_access(made.fileno()))
            return handle

        monkeypatch.setattr(folder_pin.Folder, "create", watching)
        assert keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION) is not None
        assert seen
        for found in seen:
            assert found is not None
            assert atomic._access_entries(found) == atomic._access_entries(wanted)

    @staticmethod
    def _restricted(project: Path) -> Path:
        """11 の作品を書き、親から受け継がず今のユーザーだけに許す（自分だけ読める作品）"""
        import subprocess

        user = os.environ.get("USERNAME")
        if not user:
            pytest.skip("今のユーザーの名前が分からない")
        _written(project, FORMAT_VERSION - 1)
        # 変えられなければ試験を落とす 飛ばすと、絞れない機械で写しの許しを見ないまま通る
        subprocess.run(
            ["icacls", str(project), "/inheritance:r", "/grant:r", f"{user}:F"],
            capture_output=True,
            check=True,
        )
        shown = subprocess.run(
            ["icacls", str(project)], capture_output=True, text=True, encoding="mbcs", check=True
        )
        assert shown.stdout.strip(), "アクセス制御を読めなかった"
        return project

    def test_the_copy_keeps_the_readers_of_the_original_on_windows(self, tmp_path: Path) -> None:
        """Windows の前の版で開ける写しは、元の作品のアクセス制御（読める人）をそのまま持つ

        写さないと、写しは置く所のフォルダから広い読み取りを受け継ぎ、自分だけ読めるよう絞った
        作品の前の中身を、隣の写しなら誰でも読める 画面の保存と AI の保存の両方を見る
        """
        if sys.platform != "win32":
            pytest.skip("Windows のアクセス制御の話")
        path = self._restricted(tmp_path / "作品.sme")
        screen = self._restricted(tmp_path / "画面.sme")
        with path.open("rb") as reader:
            wanted = native.safe_io_read_access(reader.fileno())
        # 読めなければ落とす 飛ばすと、許しを比べないまま通る
        assert wanted is not None, "アクセス制御を読めなかった"
        with pin_folder(tmp_path.resolve()):
            approved = keep_pre_upgrade_of_approved(path, expect_now(path))
        plain = keep_pre_upgrade_copy(screen, writing=NEWEST_FORMAT_VERSION)
        assert approved is not None and plain is not None
        for copy in (approved, plain):
            with copy.open("rb") as reader:
                found = native.safe_io_read_access(reader.fileno())
            assert found is not None
            assert atomic._access_entries(found) == atomic._access_entries(wanted)

    def _linked_current(self, tmp_path: Path) -> tuple[Path, Path]:
        real = tmp_path / "本物.sme"
        _written(real, FORMAT_VERSION)
        link = tmp_path / "作品.sme"
        try:
            link.symlink_to(real)
        except OSError:
            pytest.skip("この機械ではリンクを作れない")
        return real, link

    def test_a_link_target_turned_old_after_the_check_stops_the_save(self, tmp_path: Path) -> None:
        """写しが要らないと見た後にリンクの指す先が古い形式へ替われば、置かずに断る

        確定する所がリンクそのものだけを照らすと、前の版で開ける写しを作らないまま古い作品を
        新しい形式で置き換える
        """
        real, link = self._linked_current(tmp_path)
        expect = expect_now(link)
        with pin_folder(tmp_path.resolve()):
            assert keep_pre_upgrade_of_approved(link, expect) is None
            real.write_text(
                json.dumps({"format": "sashimono-project", "version": 1, "marker": "替えた古い物"}),
                encoding="utf-8",
            )
            with pytest.raises(TargetChangedError):
                save_project(Project.create(), link, expect=expect, make_parents=False)
        assert link.is_symlink()

    def test_a_link_target_changed_after_the_copy_stops_the_save(self, tmp_path: Path) -> None:
        """写しを取った後にリンクの指す先が替われば、置かずに断る

        確定する所がリンクそのものだけを照らすと、写しと最後にその名前で開けた作品が食い違う
        """
        real, link = self._linked_current(tmp_path)
        _written(real, FORMAT_VERSION - 1)
        expect = expect_now(link)
        with pin_folder(tmp_path.resolve()):
            placed = keep_pre_upgrade_of_approved(link, expect, writing=NEWEST_FORMAT_VERSION)
            assert placed is not None
            real.write_text(
                json.dumps({"format": "sashimono-project", "version": 1, "marker": "後から替えた"}),
                encoding="utf-8",
            )
            with pytest.raises(TargetChangedError):
                save_project(Project.create(), link, expect=expect, make_parents=False)
        assert link.is_symlink()

    def test_a_save_that_keeps_the_version_needs_no_scratch_space(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """版を上げない上書きは、使い捨ての所へ作品を写さない

        先に写すと、使い捨ての所に空きが無いだけで、写しの要らない保存まで止まる
        """
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION)

        def full(*_args: object, **_options: object) -> object:
            raise OSError(28, "空きが無い")

        with monkeypatch.context() as failing:
            failing.setattr("sashimono.core.io.pre_upgrade.tempfile.TemporaryDirectory", full)
            with pin_folder(tmp_path.resolve()):
                assert keep_pre_upgrade_of_approved(path, expect_now(path)) is None
                with pytest.raises(OSError):
                    keep_pre_upgrade_of_approved(
                        path, expect_now(path), writing=NEWEST_FORMAT_VERSION
                    )

    def test_eleven_raised_to_twelve_is_copied_before_an_ai_save(self, tmp_path: Path) -> None:
        """AI の保存（本体より先に置く写し）も書く版で比べる

        壊れると、11 の作品を AI が 12 で上書きする時に 11 を読む版で開ける写しを取らない
        """
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION)
        with pin_folder(tmp_path.resolve()):
            assert keep_pre_upgrade_of_approved(path, expect_now(path)) is None
            placed = keep_pre_upgrade_of_approved(
                path, expect_now(path), writing=NEWEST_FORMAT_VERSION
            )
        assert placed == tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        assert placed.read_text(encoding="utf-8") == text


class TestALongName:
    """名前が上限に近い作品の写し（PR #646 の CodeRabbit の講評 #646 と同じ形）"""

    def _long(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
        """名前は上限に収まるが、``.bak`` を足すと越える長さの 11 の作品を書く

        置き場は短い所にする（Windows は長いパスを読めない設定の機械がある）
        """
        monkeypatch.chdir(tmp_path)
        name = "長" * 60 + "a" * 70 + ".sme"
        if sys.platform == "win32":
            name = "a" * 249 + ".sme"
        path = Path(name).absolute()
        try:
            text = _written(path, FORMAT_VERSION - 1)
        except OSError as exc:
            pytest.skip(f"長い名前を作れない: {exc}")
        assert atomic.name_fits(path.name)
        assert not atomic.name_fits(path.name + PRE_UPGRADE_SUFFIX)
        return path, text

    def test_the_copy_takes_a_shorter_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``名前.sme.bak`` だけが上限を越える時は、短くできる別名へ置く

        壊れると、普通の保存はできる長さの作品が、初めて上げる時だけ ``名前.sme.bak`` を作れずに
        同じ名前で保存できない
        """
        path, text = self._long(tmp_path, monkeypatch)
        copy = keep_pre_upgrade_copy(path)
        assert copy is not None and copy.parent == path.parent
        assert copy.read_text(encoding="utf-8") == text
        # 何の写しか分かる形（切った頭と、名前全体から作る印）
        assert ".pre-upgrade-" in copy.name and copy.name.endswith(".sme")
        assert copy.name.startswith(path.name[:40])
        assert atomic.name_fits(copy.name)
        # 同じ中身の写しは使い回す（断られるたびに増えない）
        assert keep_pre_upgrade_copy(path) == copy
        # 承認付きの保存も同じ
        with pin_folder(path.parent.resolve()):
            assert keep_pre_upgrade_of_approved(path, expect_now(path)) == copy

    def test_a_short_limit_of_the_file_system_also_switches(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """上限が 255 より短い所は、置く時の「名前が長い」の失敗で別名へ切り替える

        壊れると、その失敗で保存ごと断る
        """
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        real_copy = atomic.copy_atomic

        def short_limit(source: Path, target: Path, **options: Any) -> Any:
            if target.name.endswith(PRE_UPGRADE_SUFFIX):
                raise OSError(errno.ENAMETOOLONG, "File name too long", str(target))
            return real_copy(source, target, **options)

        monkeypatch.setattr(pre_upgrade, "copy_atomic", short_limit)
        copy = keep_pre_upgrade_copy(path)
        assert copy is not None and ".pre-upgrade-" in copy.name


class TestTheCopyDoesNotWriteThroughLinks:
    """写しの名前に置かれたリンクの先へは書かない（#327 CodeRabbit の指摘）

    AI の上書き保存も画面の保存もここを通る 写しを開いて上書きすると、写しの名前が
    元の素材へのハードリンクや外へのリンクだったとき、素材や外のファイルが作品の中身に変わる
    """

    def test_a_hard_link_at_the_copy_name_keeps_the_linked_file(self, tmp_path: Path) -> None:
        # 壊れると、作品のフォルダに置かれた「作品.sme.bak」という名前の素材へのハードリンクを
        # 通って、保存のたびに素材が作品の中身で上書きされる
        original = tmp_path / "素材.mp4"
        original.write_bytes(b"original")
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        copy_name = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        try:
            os.link(original, copy_name)
        except OSError as exc:
            pytest.skip(f"ハードリンクを作れない: {exc}")
        copy = keep_pre_upgrade_copy(path)
        assert copy is not None and copy.read_text(encoding="utf-8") == text
        assert original.read_bytes() == b"original"

    def test_a_symbolic_link_at_the_copy_name_keeps_the_outside_file(self, tmp_path: Path) -> None:
        # 壊れると、写しの名前に置かれたリンクを辿って、作品のフォルダの外のファイルを上書きする
        # 埋まった .bak は人の物として触らず、写しは新しい名前へ置く（承認付きと同じ置き方）
        outside = tmp_path / "外" / "大事.txt"
        outside.parent.mkdir()
        outside.write_bytes(b"outside")
        folder = tmp_path / "作品"
        folder.mkdir()
        path = folder / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        copy_name = folder / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        try:
            copy_name.symlink_to(outside)
        except OSError as exc:
            pytest.skip(f"リンクを作れない: {exc}")
        text = path.read_text(encoding="utf-8")
        copy = keep_pre_upgrade_copy(path)
        assert outside.read_bytes() == b"outside"
        assert copy is not None and copy != copy_name and not copy.is_symlink()
        assert copy.read_text(encoding="utf-8") == text


class TestTheCopyTakenBeforeAnAiSave:
    """AI の保存で、本体より先に置く写し（PR #638 の CodeRabbit の指摘）"""

    def _old(self, tmp_path: Path) -> tuple[Path, Path, str]:
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        return path, tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}", text

    def test_every_copy_is_written_out_before_it_is_named(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """前の版で開ける写しは、中身を書き切って（fsync）から名前を付ける

        書き切らずに付けると、本体を新しい形式で置いた直後に電源が落ちたとき、名前だけで中身の
        無い写しが残り、前の版で開ける物が無くなる 空いた .bak・新しい名前・承認の無い保存の
        3 つの置き方を見る
        """
        flushed: set[int] = set()
        original = os.fsync

        def watched(descriptor: int) -> None:
            flushed.add(os.fstat(descriptor).st_ino)
            original(descriptor)

        monkeypatch.setattr(os, "fsync", watched)
        path, copy, _text = self._old(tmp_path)
        with pin_folder(tmp_path.resolve()):
            first = keep_pre_upgrade_of_approved(path, expect_now(path))
            assert first == copy
            assert copy.stat().st_ino in flushed
            copy.write_text("人が残した別の中身", encoding="utf-8")
            beside = keep_pre_upgrade_of_approved(path, expect_now(path))
        assert beside is not None and beside != copy
        plain = tmp_path / "画面.sme"
        _written(plain, FORMAT_VERSION - 1)
        screen = keep_pre_upgrade_copy(plain, writing=NEWEST_FORMAT_VERSION)
        assert screen is not None
        assert beside.stat().st_ino in flushed
        assert screen.stat().st_ino in flushed

    def test_the_copy_goes_to_the_free_bak_name(self, tmp_path: Path) -> None:
        # 壊れると、前の版で開ける写しが案内どおりの名前に無い
        path, copy, text = self._old(tmp_path)
        with pin_folder(tmp_path.resolve()):
            placed = keep_pre_upgrade_of_approved(path, expect_now(path))
        assert placed == copy
        assert copy.read_text(encoding="utf-8") == text

    def test_a_taken_bak_name_is_left_and_the_copy_goes_beside(self, tmp_path: Path) -> None:
        # 壊れると、前の写しかほかの書き手が置いた写しを上書きする
        path, copy, text = self._old(tmp_path)
        copy.write_text("前の控え", encoding="utf-8")
        with pin_folder(tmp_path.resolve()):
            placed = keep_pre_upgrade_of_approved(path, expect_now(path))
        assert copy.read_text(encoding="utf-8") == "前の控え"
        beside = list(tmp_path.glob("作品.pre-upgrade-*.sme"))
        assert [item.read_text(encoding="utf-8") for item in beside] == [text]
        assert placed == beside[0]

    def test_the_copy_beside_is_not_a_generation(self, tmp_path: Path) -> None:
        # 壊れると、別の名前に置いた前の版で開ける写しを、残した前のファイルの世代として片付ける
        path, copy, _text = self._old(tmp_path)
        copy.write_text("前の控え", encoding="utf-8")
        with pin_folder(tmp_path.resolve()):
            placed = keep_pre_upgrade_of_approved(path, expect_now(path))
        assert placed is not None
        assert ".pre-upgrade-" in placed.name
        assert atomic._kept_stamp(path, placed.name) is None
        assert atomic._tidy_kept(path, 0) == []
        assert placed.exists()

    def test_a_copy_with_the_same_content_is_not_made_again(self, tmp_path: Path) -> None:
        # 壊れると、本体の保存が断られるたびに作品の大きさの写しが増え続ける
        path, copy, text = self._old(tmp_path)
        copy.write_text("前の控え", encoding="utf-8")
        with pin_folder(tmp_path.resolve()):
            first = keep_pre_upgrade_of_approved(path, expect_now(path))
            second = keep_pre_upgrade_of_approved(path, expect_now(path))
        assert first is not None
        assert second == first
        assert len(list(tmp_path.glob("作品.pre-upgrade-*.sme"))) == 1
        # .bak に同じ中身があれば、それを写しとして使う
        copy.write_text(text, encoding="utf-8")
        with pin_folder(tmp_path.resolve()):
            assert keep_pre_upgrade_of_approved(path, expect_now(path)) == copy

    def test_a_project_over_the_limit_is_refused_before_copying(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、作品と名乗る巨大なファイルを丸ごと使い捨ての所へ写してから断る 版は写す前に
        # 押さえたフォルダから上限まで読んで確かめるので、使い捨ての所へは何も写さない
        path, copy, _text = self._old(tmp_path)
        monkeypatch.setattr(pre_upgrade, "PROJECT_SIZE_LIMIT", 8)
        copied: list[Path] = []
        original = copy_out_of_folder

        def watched(source: Path, destination: Path, **options: Any) -> CopiedOut:
            copied.append(destination)
            return original(source, destination, **options)

        monkeypatch.setattr(pre_upgrade, "copy_out_of_folder", watched)
        with pin_folder(tmp_path.resolve()), pytest.raises(OSError, match="形式"):
            keep_pre_upgrade_of_approved(path, expect_now(path))
        assert not copied
        assert not copy.exists()

    def test_a_project_without_a_version_gets_the_copy(self, tmp_path: Path) -> None:
        # 壊れると、版の番号の無い作品（開く所は版 0 として読む）を AI が上書きしたとき、前の版で
        # 開ける写しを取らずに今の形式で置く（#639）
        path = tmp_path / "作品.sme"
        text = json.dumps({"format": "sashimono-project", "marker": "前の中身"})
        path.write_text(text, encoding="utf-8")
        with pin_folder(tmp_path.resolve()):
            placed = keep_pre_upgrade_of_approved(path, expect_now(path))
        assert placed == tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        assert placed.read_text(encoding="utf-8") == text

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX の権限の話")
    def test_a_project_without_the_owner_read_bit_is_still_copied(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、ほかの人の作品をグループの権限で読めても、持ち主の読み取りの無い権限
        # （0040）を使い捨ての写しへそのまま付けて開き直せず、画面の保存は通るのに AI の保存
        # だけ断る（#639） 自分が持ち主のファイルではグループの権限で読めないので、作品の
        # 権限だけを 0040 と見せて確かめる
        if sys.platform != "win32" and os.geteuid() == 0:
            pytest.skip("root は権限に関わらず読める")
        path, copy, text = self._old(tmp_path)
        inode = path.stat().st_ino
        real_fstat = os.fstat

        class _GroupOnly:
            def __init__(self, status: os.stat_result) -> None:
                self._status = status

            def __getattr__(self, name: str) -> Any:
                if name == "st_mode":
                    return stat.S_IFREG | 0o040
                return getattr(self._status, name)

        def group_only(descriptor: int) -> Any:
            status = real_fstat(descriptor)
            return _GroupOnly(status) if status.st_ino == inode else status

        # 差し替えはこの中だけ戻す undo() は利用者の置き場を一時の所へ向けた設定まで戻す
        with monkeypatch.context() as patched, pin_folder(tmp_path.resolve()):
            patched.setattr(os, "fstat", group_only)
            placed = keep_pre_upgrade_of_approved(path, expect_now(path))
        assert placed == copy
        # 置いた写しの権限は、使い捨ての写しの物ではなく元の作品の物
        assert stat.S_IMODE(copy.stat().st_mode) == 0o040
        copy.chmod(0o600)
        assert copy.read_text(encoding="utf-8") == text

    def test_a_current_project_needs_no_copy(self, tmp_path: Path) -> None:
        # 壊れると、今の形式の作品を保存するたびに要らない写しが増える
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION)
        with pin_folder(tmp_path.resolve()):
            assert keep_pre_upgrade_of_approved(path, expect_now(path)) is None
        assert sorted(item.name for item in tmp_path.iterdir()) == ["作品.sme"]

    def test_a_format_that_cannot_be_read_refuses_the_save(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、読めない作品を「古くない」と読み、写しを取らずに古い形式を上書きしうる
        path, copy, _text = self._old(tmp_path)

        def cannot_read(*_args: Any, **_options: Any) -> bool:
            raise PermissionError(13, "読めない")

        monkeypatch.setattr(pre_upgrade, "checked_older_format", cannot_read)
        with pin_folder(tmp_path.resolve()), pytest.raises(OSError, match="形式"):
            keep_pre_upgrade_of_approved(path, expect_now(path))
        assert not copy.exists()


class TestTheCopyIsWrittenThrough:
    """写しは中身を書き切ってから名前を付け、断られた保存の後は自分の置いた物だけを片付ける"""

    def _old(self, tmp_path: Path) -> tuple[Path, Path]:
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        return path, tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"

    @pytest.mark.parametrize("taken", [False, True])
    def test_the_copy_is_synced_before_it_is_named(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, taken: bool
    ) -> None:
        # 壊れると、本体を置いた直後に電源が落ちたとき、名前だけあって中身の無い写しと新しい
        # 形式の本体が残り、前の版で開ける物が無くなる .bak と新しい名前の両方を見る
        path, copy = self._old(tmp_path)
        if taken:
            copy.write_text("前の控え", encoding="utf-8")
        asked: list[bool] = []
        real = atomic.copy_atomic

        def recording(*args: Any, **options: Any) -> os.stat_result:
            asked.append(bool(options.get("durable")))
            return real(*args, **options)

        monkeypatch.setattr(pre_upgrade, "copy_atomic", recording)
        monkeypatch.setattr(atomic, "copy_atomic", recording)
        with pin_folder(tmp_path.resolve()):
            placed = keep_pre_upgrade_of_approved(path, expect_now(path))
        assert placed is not None and placed.exists()
        assert asked and all(asked)

    def test_the_screen_copy_is_synced_before_it_is_named(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 画面の保存の写しも書き切ってから名前を付ける 壊れると、本体を置いた直後に電源が落ちた
        # とき、名前だけあって中身の無い写しと新しい形式の本体が残る
        path, _copy = self._old(tmp_path)
        asked: list[bool] = []
        real = atomic.copy_atomic

        def recording(*args: Any, **options: Any) -> os.stat_result:
            asked.append(bool(options.get("durable")))
            return real(*args, **options)

        monkeypatch.setattr(pre_upgrade, "copy_atomic", recording)
        monkeypatch.setattr(serialize, "copy_atomic", recording, raising=False)
        assert keep_pre_upgrade_copy(path) is not None
        assert asked == [True]


class TestTheScreenCopyKeepsTheUsersBak:
    """画面の保存の写しも AI と CLI と同じ置き方にする（PR #646 の CodeRabbit の講評）"""

    def test_a_bak_with_other_content_is_left(self, tmp_path: Path) -> None:
        # 壊れると、画面の保存が人の .bak を今の作品の写しで置き換え、本体の保存が後で断られた
        # 時に、その人の写しだけを失う
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        bak = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        bak.write_text("人の控え", encoding="utf-8")
        copy = keep_pre_upgrade_copy(path)
        assert bak.read_text(encoding="utf-8") == "人の控え"
        assert copy is not None and ".pre-upgrade-" in copy.name
        assert copy.read_text(encoding="utf-8") == text

    def test_the_same_content_is_not_copied_again(self, tmp_path: Path) -> None:
        # 壊れると、本体の保存が断られるたびに作品の大きさの写しが隣に増える
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        bak = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        bak.write_text("人の控え", encoding="utf-8")
        first = keep_pre_upgrade_copy(path)
        assert keep_pre_upgrade_copy(path) == first
        assert len(list(tmp_path.glob("作品.pre-upgrade-*.sme"))) == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Windows のアクセス制御の話")
class TestTheCopyKeepsTheAccessOnWindows:
    """Windows の写しへ元の作品のアクセス制御を写す（PR #646 の CodeRabbit の講評）"""

    def _restricted(self, tmp_path: Path) -> Path:
        # 置き場は誰でも読める許しを中の物へ受け継がせ、作品だけは自分だけが読めるよう絞る
        subprocess.run(
            ["icacls", str(tmp_path), "/grant", "*S-1-1-0:(OI)(R)"],
            check=True,
            capture_output=True,
        )
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        subprocess.run(
            [
                "icacls",
                str(path),
                "/inheritance:r",
                "/grant:r",
                f"{os.environ['USERNAME']}:F",
            ],
            check=True,
            capture_output=True,
        )
        assert "Everyone" not in _access(path)
        return path

    def test_the_screen_copy_is_not_readable_by_everyone(self, tmp_path: Path) -> None:
        # 壊れると、自分だけが読めるよう絞った作品の写しが、置き場から誰でも読める許しを
        # 受け継ぎ、元の作品を読めなかった人が前の版の写しなら読める
        path = self._restricted(tmp_path)
        copy = keep_pre_upgrade_copy(path)
        assert copy is not None
        assert "Everyone" not in _access(copy)

    def test_the_ai_copy_is_not_readable_by_everyone(self, tmp_path: Path) -> None:
        # 壊れると、AI の保存の写しも置き場の広い読み取りを受け継ぐ（使い捨ての写しを通すので、
        # 元の作品から読んだアクセス制御を持ち回る）
        path = self._restricted(tmp_path)
        with pin_folder(tmp_path.resolve()):
            copy = keep_pre_upgrade_of_approved(path, expect_now(path))
        assert copy is not None
        assert "Everyone" not in _access(copy)


class TestTheCopyAfterTheTwelfthLook:
    """1b001faa へのレビュー（PR #646 の CodeRabbit）で直した所"""

    def test_the_copy_is_placed_only_in_the_checked_folder(self, tmp_path: Path) -> None:
        # 上書きを確かめた時のフォルダと違えば写しを置かない 壊れると、確かめた後に親の行き先を
        # 替えられた時、別のフォルダに写しを置き、本体の保存が断られても写しだけが残る
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        snapshot = tmp_path / "使い捨て.sme"
        snapshot.write_text(text, encoding="utf-8")
        origin = CopiedOut(b"", snapshot.stat().st_mode)
        with pytest.raises(atomic.TargetChangedError):
            pre_upgrade.place_pre_upgrade_copy(
                snapshot, path, b"", len(text.encode("utf-8")), origin, folder=(0, 0)
            )
        assert not (tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}").exists()
        assert list(tmp_path.glob("作品.pre-upgrade-*.sme")) == []

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX の権限の話")
    def test_a_copy_with_other_permissions_is_not_reused(self, tmp_path: Path) -> None:
        # 同じ中身でも、新しく作る写しと権限が違う物は使い回さない 壊れると、保存する人には
        # 読めても前の版で戻す人には読めない写しを使い回し、新しい写しを作らずに本体を上げる
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        path.chmod(0o644)
        bak = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        bak.write_bytes(path.read_bytes())
        bak.chmod(0o600)
        copy = keep_pre_upgrade_copy(path)
        assert copy is not None and copy != bak
        assert stat.S_IMODE(copy.stat().st_mode) == 0o644
        assert stat.S_IMODE(bak.stat().st_mode) == 0o600

    def test_a_screen_save_through_a_link_into_another_folder_guards_the_copy(
        self, tmp_path: Path
    ) -> None:
        # 画面からリンクの名前のまま 12 で保存する時も、行き先が別のフォルダなら CLI と同じく
        # Linux と macOS は持ち主だけが読める写しにし、Windows は写しを作らずに止める 壊れると、
        # 行き先の親のフォルダで絞っていた前の作品が、リンク側のフォルダに広く読める写しで残る
        hidden = tmp_path / "隠した所"
        hidden.mkdir()
        real = hidden / "本物.sme"
        text = _written(real, FORMAT_VERSION - 1)
        link = tmp_path / "リンク.sme"
        try:
            link.symlink_to(real)
        except OSError as exc:
            pytest.skip(f"リンクを作れない: {exc}")
        if sys.platform == "win32":
            with pytest.raises(OSError, match="別のフォルダ"):
                keep_pre_upgrade_copy(link)
            assert not (tmp_path / f"リンク.sme{PRE_UPGRADE_SUFFIX}").exists()
            return
        real.chmod(0o644)
        hidden.chmod(0o700)
        copy = keep_pre_upgrade_copy(link)
        assert copy is not None and copy.read_text(encoding="utf-8") == text
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600


class TestALinkThatLoops:
    """回るリンクは、どの版の Python でも OSError として扱う（PR #646 の CodeRabbit の指摘）
    回るリンクを断る所は main の ``test_a_looping_link_is_refused_as_an_os_error`` が見る"""

    def test_only_the_resolving_turns_into_an_os_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 3.12 の振る舞いをどの版でも見る 壊れると、解決の RuntimeError をそのまま上げる・
        # 解決の外の RuntimeError まで OSError に変えて不具合を隠す
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)

        def loops(self: Path, strict: bool = False) -> Path:
            raise RuntimeError(f"Symlink loop from {self!r}")

        with monkeypatch.context() as patched:
            patched.setattr(Path, "resolve", loops)
            with pytest.raises(OSError) as caught:
                serialize.resolve_link(path)
        assert caught.value.errno == errno.ELOOP

        def broken(*_args: object, **_kwargs: object) -> bool:
            raise RuntimeError("解決の外")

        monkeypatch.setattr(pre_upgrade, "older_format_in", broken)
        with pytest.raises(RuntimeError, match="解決の外"):
            keep_pre_upgrade_of_approved(path, expect_now(path), writing=FORMAT_VERSION + 1)


class TestReusingACopySafely:
    """使い回す写しは書き切ってから使い、拡張のアクセス制御が付いた物は使わない（#652 の
    CodeRabbit の指摘）"""

    def _same_bak(self, tmp_path: Path) -> tuple[Path, Path]:
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        bak = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        bak.write_bytes(path.read_bytes())
        if sys.platform != "win32":
            path.chmod(0o644)
            bak.chmod(0o644)
        return path, bak

    def test_a_reused_copy_is_synced(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # 壊れると、前の版の書き手が書き切らずに置いた写しを、そのまま前の版の写しとして使い、
        # 本体を置いた直後に電源が落ちると写しの中身が失われる
        path, bak = self._same_bak(tmp_path)
        synced: list[int] = []
        real_fsync = os.fsync

        def fsync(descriptor: int) -> None:
            synced.append(os.fstat(descriptor).st_ino)
            real_fsync(descriptor)

        monkeypatch.setattr(os, "fsync", fsync)
        assert keep_pre_upgrade_copy(path) == bak
        assert bak.stat().st_ino in synced

    def test_a_copy_that_cannot_be_synced_is_not_reused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 書き切れない写し（Windows で書ける手を開けない など）は使い回さず、書き切った写しを
        # 新しい名前で作る 前の写しは上書きしない 壊れると、書き切れない写しを頼りに本体を上げる
        path, bak = self._same_bak(tmp_path)
        before = bak.read_bytes()
        monkeypatch.setattr(atomic, "_flush_found", lambda *_args: False)
        copy = keep_pre_upgrade_copy(path)
        assert copy is not None and copy != bak
        assert copy.read_bytes() == path.read_bytes()
        assert bak.read_bytes() == before

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX の拡張のアクセス制御の話")
    def test_a_copy_with_extended_access_is_not_reused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 権限の数字が同じでも、拡張のアクセス制御で別の人に書き込みを許す写しは使い回さない
        # 壊れると、元を書き換えられない人が書き換えられる写しを前の版の写しとして案内する
        path, bak = self._same_bak(tmp_path)
        from sashimono import native

        inode = bak.stat().st_ino
        real = native.safe_io_has_acl
        monkeypatch.setattr(
            native,
            "safe_io_has_acl",
            lambda descriptor: os.fstat(descriptor).st_ino == inode or real(descriptor),
            raising=False,
        )
        copy = keep_pre_upgrade_copy(path)
        assert copy is not None and copy != bak

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX の拡張のアクセス制御の話")
    def test_a_real_acl_on_the_copy_is_seen(self, tmp_path: Path) -> None:
        # 実物の ACL を付けた写し（macOS は chmod +a Linux は setfacl） 壊れると、ACL を
        # 見落として使い回す 付ける道具が無い・付けられない所では飛ばす
        path, bak = self._same_bak(tmp_path)
        if sys.platform == "darwin":
            command = ["chmod", "+a", "everyone allow write", str(bak)]
        else:
            command = ["setfacl", "-m", "u:nobody:rw", str(bak)]
        try:
            given = subprocess.run(command, capture_output=True)
        except OSError as exc:
            pytest.skip(f"ACL を付ける道具が無い: {exc}")
        if given.returncode != 0:
            pytest.skip(f"ACL を付けられない: {given.stderr!r}")
        from sashimono import native

        with bak.open("rb") as reader:
            assert native.safe_io_has_acl(reader.fileno())
        copy = keep_pre_upgrade_copy(path)
        assert copy is not None and copy != bak
        # 付いていない写しは見ない
        with copy.open("rb") as reader:
            assert not native.safe_io_has_acl(reader.fileno())

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows のアクセス制御（DACL）の話")
    def test_a_narrower_copy_of_an_open_project_is_not_reused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 元の作品が NULL DACL（誰でも何でもできる）なら、DACL を持つ写し（作った人だけが読める
        # など）は使い回さず、置き場から受け継ぐ写しを新しく作る 写しも NULL DACL なら使い回す
        # 壊れると、元を読めた別の人が前の版へ戻す時に、案内された写しを開けない
        path, bak = self._same_bak(tmp_path)
        # 明示の許しだけの狭い DACL にする 置き場から受け継いだだけの .bak は新しく作る写しと
        # 同じなので使い回す（下の試験）
        subprocess.run(
            ["icacls", str(bak), "/inheritance:r", "/grant:r", f"{os.environ['USERNAME']}:F"],
            check=True,
            capture_output=True,
        )
        from sashimono import native

        origin = path.stat().st_ino
        open_copies: set[int] = set()
        real = native.safe_io_read_access

        def read_access(descriptor: int) -> bytes | None:
            inode = os.fstat(descriptor).st_ino
            if inode == origin or inode in open_copies:
                return None
            return real(descriptor)

        monkeypatch.setattr(native, "safe_io_read_access", read_access)
        copy = keep_pre_upgrade_copy(path)
        assert copy is not None and copy != bak
        # 写しも NULL DACL なら同じ範囲なので使い回す（断られるたびに増やさない）
        open_copies.add(copy.stat().st_ino)
        assert keep_pre_upgrade_copy(path) == copy

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows のアクセス制御（DACL）の話")
    def test_a_copy_made_for_an_open_project_is_reused_with_the_inherited_access(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 元の作品が NULL DACL の時に作った写しは置き場の DACL を受け継ぐ 次の試しでそれを
        # 使い回す 壊れると、作った写しを自分で断り、保存が断られるたびに別の名前の写しが増える
        # （PR #646 の CodeRabbit の講評） 狭い DACL の .bak（明示の許しだけ）は使い回さない
        path, bak = self._same_bak(tmp_path)
        subprocess.run(
            ["icacls", str(bak), "/inheritance:r", "/grant:r", f"{os.environ['USERNAME']}:F"],
            check=True,
            capture_output=True,
        )
        from sashimono import native

        origin = path.stat().st_ino
        real = native.safe_io_read_access

        def read_access(descriptor: int) -> bytes | None:
            return None if os.fstat(descriptor).st_ino == origin else real(descriptor)

        monkeypatch.setattr(native, "safe_io_read_access", read_access)
        copy = keep_pre_upgrade_copy(path)
        assert copy is not None and copy != bak
        assert keep_pre_upgrade_copy(path) == copy
        assert sorted(tmp_path.glob("作品.pre-upgrade-*.sme")) == [copy]


def test_a_link_left_unresolved_is_refused_as_a_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """壊れると、Python 3.13 からの解き方が循環で上げずにリンクのまま返した物を行き先と見て、
    Windows はリンクそのもの（中身の無い物）で形式を決め、写しを作らずにリンクを置き換える"""
    link = tmp_path / "回る.sme"
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: self)
    monkeypatch.setattr(Path, "is_symlink", lambda self: True)
    with pytest.raises(OSError) as caught:
        serialize.resolve_link(link, strict=True)
    assert caught.value.errno == errno.ELOOP


@pytest.mark.skipif(sys.platform != "win32", reason="Windows のアクセス制御の話")
class TestTheWindowsCopyFromTheStart:
    """Windows の写しは作る時から元のアクセス制御を持つ（PR #646 の CodeRabbit の指摘）"""

    def test_the_scratch_file_is_narrow_from_the_start(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、作った直後の仮のファイルが置き場の誰でも読める許しを持ち、絞る前に開かれた
        # ハンドルで、後から書いた前の作品の中身を読まれる
        from sashimono.core.io import folder_pin

        path = TestTheCopyKeepsTheAccessOnWindows()._restricted(tmp_path)
        seen: list[str] = []
        real_create = folder_pin.Folder.create

        def watching(self: Any, name: str, **options: Any) -> Any:
            handle = real_create(self, name, **options)
            if options.get("private"):
                seen.append(_access(self.path / name))
            return handle

        monkeypatch.setattr(folder_pin.Folder, "create", watching)
        assert keep_pre_upgrade_copy(path) is not None
        assert seen
        assert all("Everyone" not in found for found in seen)

    def _same_access_bak(self, tmp_path: Path) -> tuple[Path, Path]:
        path = TestTheCopyKeepsTheAccessOnWindows()._restricted(tmp_path)
        bak = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        bak.write_bytes(path.read_bytes())
        subprocess.run(
            ["icacls", str(bak), "/inheritance:r", "/grant:r", f"{os.environ['USERNAME']}:F"],
            check=True,
            capture_output=True,
        )
        return path, bak

    def test_a_copy_of_ours_with_the_same_access_is_reused(self, tmp_path: Path) -> None:
        # 壊れると、持ち主を照らす所が自分で作った写しまで断り、保存が断られるたびに作品の
        # 大きさの写しが増える
        path, bak = self._same_access_bak(tmp_path)
        assert keep_pre_upgrade_copy(path) == bak

    def test_a_copy_owned_by_someone_else_is_not_reused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 許しの並びが同じでも、持ち主が新しく作る写しの持ち主と違う物は使い回さない 壊れると、
        # 持ち主が後から許しを足して書き換えられる写しを、前の版の写しとして案内する
        # （PR #646 の CodeRabbit の指摘） 持ち主を変えるには特権が要るので、今の利用者の方を
        # 見せ替えて確かめる
        from sashimono import native

        path, bak = self._same_access_bak(tmp_path)
        # 管理者で動く Windows では新しく作る物の持ち主が Administrators になりうるので、決まった
        # 別の SID を見せると候補の持ち主と同じになりうる 誰も今の利用者でないと見せる
        # （PR #646 の CodeRabbit の講評）
        monkeypatch.setattr(native, "safe_io_current_owners", lambda: [], raising=False)
        copy = keep_pre_upgrade_copy(path)
        assert copy is not None and copy != bak
        assert copy.read_bytes() == path.read_bytes()

    def test_a_copy_given_to_another_owner_is_not_reused(self, tmp_path: Path) -> None:
        # 実際に持ち主を変えた写し（管理者で動く CI の機械だけで変えられる） 壊れると、別の
        # 持ち主の写しを使い回す
        path, bak = self._same_access_bak(tmp_path)
        given = subprocess.run(["icacls", str(bak), "/setowner", "*S-1-5-18"], capture_output=True)
        if given.returncode != 0:
            pytest.skip("持ち主を変える特権が無い")
        copy = keep_pre_upgrade_copy(path)
        assert copy is not None and copy != bak


def _access(path: Path) -> str:
    """icacls が出すアクセス制御の一覧（Everyone は日本語の Windows でも同じ名前で出る）"""
    # 取れなければ試験を落とす 空の出力を「Everyone が無い」と読むと、読めないのに通る
    found = subprocess.run(
        ["icacls", str(path)], capture_output=True, text=True, encoding="mbcs", check=True
    )
    assert found.stdout.strip(), "アクセス制御を読めなかった"
    return found.stdout


class TestCheckingTheFormat:
    """前の版で開ける写しが要るかを決める形式の確かめ（PR #638 の CodeRabbit の指摘）"""

    def test_an_unreadable_file_is_an_error_not_a_current_project(self, tmp_path: Path) -> None:
        # 壊れると、読めない作品を「古くない」と読み、AI の保存が写しを取らずに上書きする
        with pytest.raises(OSError):
            checked_older_format(tmp_path / "無い.sme")
        assert is_older_format(tmp_path / "無い.sme") is False

    def test_a_file_over_the_limit_is_not_read_whole(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、作品と名乗る巨大なファイルの形式を確かめるだけでメモリを使い切る
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        monkeypatch.setattr(serialize, "PROJECT_SIZE_LIMIT", 8)
        with pytest.raises(OSError, match="大きすぎる"):
            checked_older_format(path)
        assert is_older_format(path) is False

    @pytest.mark.parametrize("name", ["sashimono-project", "kumiki-project", "novaedit-project"])
    def test_a_project_without_a_version_is_older(self, tmp_path: Path, name: str) -> None:
        # 壊れると、開く所は版 0 として読む版の番号の無い作品を「古くない」と読み、AI の上書きで
        # 前の版で開ける写しを取らない（#639）
        path = tmp_path / "作品.sme"
        path.write_text(json.dumps({"format": name}), encoding="utf-8")
        assert checked_older_format(path) is True

    def test_a_json_that_is_not_a_project_is_not_older(self, tmp_path: Path) -> None:
        # 壊れると、版の番号の無い作品を古いと読むついでに、作品でない JSON まで写しを取る
        path = tmp_path / "作品.sme"
        path.write_text(json.dumps({"files": []}), encoding="utf-8")
        assert checked_older_format(path) is False
        path.write_text(json.dumps([1, 2]), encoding="utf-8")
        assert checked_older_format(path) is False

    def test_a_file_that_is_not_a_project_is_not_older(self, tmp_path: Path) -> None:
        # 壊れると、作品でないファイル（壊れた JSON）で形式を確かめる所が落ち、保存できない
        path = tmp_path / "作品.sme"
        path.write_text("JSON ではない", encoding="utf-8")
        assert checked_older_format(path) is False


class TestTheCopyOfAnApprovedSave:
    """写しの置き方と、置く前に照らす物（#646 #652 と同じ名前と振る舞い #650 の 7 回目）"""

    def _linked_current(self, tmp_path: Path) -> tuple[Path, Path]:
        real = tmp_path / "本物.sme"
        _written(real, FORMAT_VERSION)
        link = tmp_path / "作品.sme"
        try:
            link.symlink_to(real)
        except OSError:
            pytest.skip("この機械ではリンクを作れない")
        return real, link

    def test_a_link_target_written_while_copying_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """版を確かめた後、写す間にリンクの指す先が書き換えられたら、写しを受け取らずに断る

        写す所へ確かめた時の身元を渡さないと、前後の混じった中身を前の版で開ける写しとして
        受け取る（#650 の CodeRabbit の 7 回目の指摘）
        """
        real, link = self._linked_current(tmp_path)
        _written(real, FORMAT_VERSION - 1)
        original = copy_out_of_folder

        def written_meanwhile(source: Path, destination: Path, **options: Any) -> CopiedOut:
            real.write_text(
                json.dumps({"format": "sashimono-project", "version": 1, "marker": "写す間に"}),
                encoding="utf-8",
            )
            return original(source, destination, **options)

        monkeypatch.setattr(pre_upgrade, "copy_out_of_folder", written_meanwhile)
        with pin_folder(tmp_path.resolve()), pytest.raises(TargetChangedError):
            keep_pre_upgrade_of_approved(link, expect_now(link), writing=NEWEST_FORMAT_VERSION)
        assert not (tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}").exists()

    @pytest.mark.parametrize("linked", [False, True], ids=["作品そのもの", "リンク"])
    def test_a_same_sized_rewrite_within_one_clock_tick_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, linked: bool
    ) -> None:
        """版を確かめた後、同じ大きさの別の中身へ更新時刻の刻みより速く書き換えられても断る

        大きさと更新時刻だけで照らすと、確かめていない中身を前の版で開ける写しとして受け取る
        （#665 Windows の CI で上の試験が 1 度見落とした） 刻みの競りは時刻を戻して起こす
        """
        if linked:
            real, path = self._linked_current(tmp_path)
        else:
            real = path = tmp_path / "作品.sme"
        before = _written(real, FORMAT_VERSION - 1)
        original = copy_out_of_folder

        def written_within_a_tick(source: Path, destination: Path, **options: Any) -> CopiedOut:
            status = real.stat()
            after = before.replace(f'"version": {FORMAT_VERSION - 1}', '"version": 1')
            assert after != before
            real.write_text(after, encoding="utf-8")
            os.utime(real, ns=(status.st_atime_ns, status.st_mtime_ns))
            assert (real.stat().st_size, real.stat().st_mtime_ns) == (
                status.st_size,
                status.st_mtime_ns,
            )
            return original(source, destination, **options)

        monkeypatch.setattr(pre_upgrade, "copy_out_of_folder", written_within_a_tick)
        with pin_folder(tmp_path.resolve()), pytest.raises(TargetChangedError):
            keep_pre_upgrade_of_approved(path, expect_now(path), writing=NEWEST_FORMAT_VERSION)
        assert not (tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}").exists()

    def test_a_link_into_another_folder_is_saved_when_no_copy_is_needed(
        self, tmp_path: Path
    ) -> None:
        """別のフォルダを指すリンクでも、版を上げない（写しが要らない）保存は断らない

        読める人を絞れないのは写しを作る時の話 写しの要否を決める前に断ると、Windows で版 11 の
        リンクを 11 のまま保存できない（#650 の CodeRabbit の 7 回目の講評）
        """
        elsewhere = tmp_path / "別の所"
        elsewhere.mkdir()
        real = elsewhere / "本物.sme"
        _written(real, FORMAT_VERSION)
        here = tmp_path / "ここ"
        here.mkdir()
        link = here / "作品.sme"
        try:
            link.symlink_to(real)
        except OSError:
            pytest.skip("この機械ではリンクを作れない")
        expect = expect_now(link)
        with pin_folder(here.resolve()):
            assert keep_pre_upgrade_of_approved(link, expect) is None
            save_project(Project.create(), link, expect=expect, make_parents=False)
        assert not link.is_symlink()
        assert real.read_text(encoding="utf-8")


def _set_created(path: Path, nanoseconds: int) -> None:
    """Windows のファイルの作った時刻を ``nanoseconds``（1970 年から）へ替える

    Python からは作った時刻を替えられない トンネリングの試験で、前の物と後の物の時刻の差を
    確実に作るのに使う
    """
    if sys.platform != "win32":
        raise NotImplementedError("作った時刻を替えるのは Windows だけ")
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateFileW.restype = wintypes.HANDLE
    kernel32.CreateFileW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.SetFileTime.argtypes = [
        wintypes.HANDLE,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    # FILE_WRITE_ATTRIBUTES で開く 共有は読む・書く・消すのすべて OPEN_EXISTING
    handle = kernel32.CreateFileW(str(path), 0x100, 0x7, None, 3, 0, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        ticks = nanoseconds // 100 + 116_444_736_000_000_000
        created = wintypes.FILETIME(ticks & 0xFFFFFFFF, ticks >> 32)
        if not kernel32.SetFileTime(handle, ctypes.byref(created), None, None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel32.CloseHandle(handle)


class TestWithdrawingCopies:
    """本体の確かめで断った時の写しの取り消しは、照らした物だけを消す（#662）

    照らしてから名前で消すと、その間に同じ名前へ替えられた人の写しを消す 置いた写しの印を
    置いた後に名前で引き直すと、その間に替えられた人の写しの印を覚えて、取り消しで消す
    """

    def _placed(self, tmp_path: Path) -> tuple[Path, list[PlacedCopy]]:
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        made: list[PlacedCopy] = []
        with pin_folder(tmp_path.resolve()):
            placed = keep_pre_upgrade_of_approved(path, expect_now(path), made=made)
        assert placed is not None and [entry.path for entry in made] == [placed]
        return placed, made

    def test_a_withdrawn_copy_goes(self, tmp_path: Path) -> None:
        # 壊れると、照らして消す所へ移した後に、作ったままの写しまで取り消せなくなる
        placed, made = self._placed(tmp_path)
        assert withdraw_copies(made) == [placed]
        assert not placed.exists()
        assert sorted(path.name for path in tmp_path.iterdir()) == ["作品.sme"]

    @pytest.mark.skipif(sys.platform != "win32", reason="トンネリングは Windows の NTFS だけ")
    def test_a_copy_placed_on_a_name_just_freed_is_withdrawn(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、Windows で消したばかりの名前（15 秒以内）へ写しを置いた時、NTFS のトンネリングで
        # 作った時刻が前の物の値へ替わり、置く前の手から取った印と合わず、自分の写しを残す
        # （#667 の CodeRabbit の指摘） 置いた後の物の印を覚える
        # 前の物の作った時刻を遠い昔へ替えておき、置く前と後で時刻が必ず違う形を作る 時刻が
        # たまたま近いと、置く前の印を覚える作りでも通り、試験が何も確かめない（2 回目の講評）
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        freed = path.with_name(path.name + PRE_UPGRADE_SUFFIX)
        freed.write_text("前の写し", encoding="utf-8")
        long_ago = 946_684_800 * 1_000_000_000  # 2000-01-01
        _set_created(freed, long_ago)
        # 印の時刻（:func:`folder_pin.mark_of` の 4 つ目）は Windows では作った時刻
        assert folder_pin.mark_of(freed.stat())[3] == long_ago
        freed.unlink()
        before: list[int] = []
        placed_status = atomic._placed_status

        def watch(
            target: Path, written: os.stat_result, moved: folder_pin.Moved | None = None
        ) -> os.stat_result:
            # 置く前の手から取った作った時刻を控える
            before.append(folder_pin.mark_of(written)[3])
            return placed_status(target, written, moved)

        monkeypatch.setattr(atomic, "_placed_status", watch)
        made: list[PlacedCopy] = []
        with pin_folder(tmp_path.resolve()):
            placed = keep_pre_upgrade_of_approved(path, expect_now(path), made=made)
        assert placed == freed
        if folder_pin.mark_of(placed.stat())[3] != long_ago:
            # トンネリングが無い所（ReFS やトンネリングを切った NTFS）では、確かめたい形が作れない
            pytest.skip("この置き場では消した名前の作った時刻を受け継がない（トンネリングが無い）")
        # トンネリングが起きた（置いた物は前の物の作った時刻を受け継ぎ、置く前の値と違う）
        assert before and before[0] != long_ago
        assert withdraw_copies(made) == [placed]
        assert not placed.exists()

    def test_a_copy_swapped_after_the_check_is_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, blocked: bool
    ) -> None:
        # 壊れると、照らした後に同じ名前へ替えられた人の写しを取り消しで消す 戻せない置き場
        # では、残した場所を断りの文へ渡さない
        placed, made = self._placed(tmp_path)
        moved = placed.with_name(placed.name + ".退けた")
        stages: list[str] = []

        def swap(stage: str) -> None:
            # Linux と macOS が移す前にもう 1 度見る段（rechecking）は数えない
            if stage != "rechecking":
                stages.append(stage)
            if stage == "checked":
                placed.rename(moved)
                placed.write_text("人の写し", encoding="utf-8")

        monkeypatch.setattr(folder_pin, "BETWEEN_CHECK_AND_REMOVE", swap)
        left: list[Path] = []
        gone = withdraw_copies(made, left)
        assert stages[0] == "checked"
        if sys.platform == "win32":
            # 照らした手で消すので、消えたのは退けた元の写し
            assert placed.read_text(encoding="utf-8") == "人の写し"
            assert gone == [placed] and not moved.exists() and left == []
        else:
            # 移して照らし、違ったので戻した（戻せなければ残して場所を渡した） 何も消していない
            kept_or_left(
                placed,
                left,
                lambda found: found.read_text(encoding="utf-8") == "人の写し",
                blocked=blocked,
            )
            assert gone == [] and moved.exists()

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows は移さずに開いた手で消す")
    def test_a_swapped_copy_left_in_the_shelter_is_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、取り消す間に替わった物を元の名前へ戻せずに仮のフォルダへ残した時、その場所を
        # 断りの文へ渡せず、元の名前の別の物を写しとして案内する（#667 の CodeRabbit の指摘）
        placed, made = self._placed(tmp_path)

        def swap(stage: str) -> None:
            if stage == "checked":
                placed.rename(placed.with_name(placed.name + ".退けた"))
                placed.write_text("人の写し", encoding="utf-8")
            elif stage == "sheltered":
                placed.write_text("後から置いた物", encoding="utf-8")

        monkeypatch.setattr(folder_pin, "BETWEEN_CHECK_AND_REMOVE", swap)
        left: list[Path] = []
        assert withdraw_copies(made, left) == []
        [place] = left
        assert place.read_text(encoding="utf-8") == "人の写し"
        assert placed.read_text(encoding="utf-8") == "後から置いた物"

    def test_a_leftover_shelter_beside_the_copy_is_reported(self, tmp_path: Path) -> None:
        # 壊れると、前に照らして消す途中で落ちて残った物（元の名前から消えた物）の場所を、
        # 取り消しの断りの文へ渡さない（#667）
        placed, made = self._placed(tmp_path)
        shelter = tmp_path / ".sashimono-5e.withdrawing"
        shelter.mkdir()
        (shelter / "x").write_text("前の写し", encoding="utf-8")
        old = time.time() - folder_pin.WITHDRAWING_STALE_SECONDS - 60
        os.utime(shelter, (old, old))
        left: list[Path] = []
        leftovers: list[Path] = []
        assert withdraw_copies(made, left, leftovers) == [placed]
        assert left == [] and leftovers == [shelter]
        assert (shelter / "x").read_text(encoding="utf-8") == "前の写し"

    def test_a_leftover_shelter_does_not_hide_a_copy_that_stayed(self, tmp_path: Path) -> None:
        # 壊れると、前に落ちて残った物があるだけで、今回の写しを消せずに元の名前へ残した時も
        # 呼ぶ側が写しの案内を抑え、今ある写しの場所を知らせない（#667 の 2 回目の講評）
        placed, made = self._placed(tmp_path)
        # 中身を替えて印と合わなくする 今回の写しは消されずに元の名前に残る
        placed.write_bytes(placed.read_bytes() + b"+")
        shelter = tmp_path / ".sashimono-6f.withdrawing"
        shelter.mkdir()
        (shelter / "x").write_text("前の写し", encoding="utf-8")
        old = time.time() - folder_pin.WITHDRAWING_STALE_SECONDS - 60
        os.utime(shelter, (old, old))
        left: list[Path] = []
        leftovers: list[Path] = []
        occupied: list[Path] = []
        assert withdraw_copies(made, left, leftovers, occupied) == []
        assert placed.exists()
        assert left == [] and leftovers == [shelter]
        # 照らすと違ったので、呼ぶ側は名前の物を写しとして案内しない（3 回目の講評）
        assert occupied == [placed]

    def test_a_copy_swapped_right_after_placing_is_not_remembered(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、置いた後に名前で印を取り直すので、その間に替えられた人の写しの印を覚え、
        # 取り消しで人の写しを消す 印は書いた手から取る
        plain = pre_upgrade._place_new_copy

        def then_swapped(*args: Any) -> tuple[Path, os.stat_result]:
            placed, written = plain(*args)
            placed.rename(placed.with_name(placed.name + ".退けた"))
            placed.write_text("人の写し", encoding="utf-8")
            return placed, written

        monkeypatch.setattr(pre_upgrade, "_place_new_copy", then_swapped)
        placed, made = self._placed(tmp_path)
        assert withdraw_copies(made) == []
        assert placed.read_text(encoding="utf-8") == "人の写し"
