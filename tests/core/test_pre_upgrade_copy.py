"""形式を上げる前の写し（自動更新 F-12-22）

自動更新の後に前の版へ戻した人は、新しい形式で保存し直した作品を開けない
（前の版は「更新してください」で止まる） 上げる前の中身を横に残しておく
"""

from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, BinaryIO

import pytest

from sashimono import native
from sashimono.core.io import atomic, pre_upgrade, serialize
from sashimono.core.io.atomic import CopiedOut, copy_out_of_folder, expect_now
from sashimono.core.io.folder_pin import pin_folder
from sashimono.core.io.pre_upgrade import keep_pre_upgrade_of_approved
from sashimono.core.io.serialize import (
    FORMAT_VERSION,
    NEWEST_FORMAT_VERSION,
    PRE_UPGRADE_SUFFIX,
    checked_older_format,
    is_older_format,
    keep_pre_upgrade_copy,
    project_version,
    save_project,
)
from sashimono.core.model import Project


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


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX の権限の話")
class TestReusingACopyByItsGroup:
    """使い回す写しは、新しく作る写しのグループ（元の作品のグループ）で照らす（PR #646 の
    CodeRabbit の指摘）"""

    def _other_group_bak(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: int
    ) -> tuple[Path, Path]:
        # 同じ利用者ではグループの違う写しを作れないので、写しのグループだけを違うと見せる
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        path.chmod(0o644)
        bak = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        bak.write_bytes(path.read_bytes())
        bak.chmod(mode)
        inode = bak.stat().st_ino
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

        monkeypatch.setattr(os, "fstat", other_group)
        return path, bak

    def test_a_copy_of_another_group_is_not_reused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、グループの違う 0600 の写しを、候補のグループで決めた権限（持ち主だけ）と
        # 同じと見て使い回し、元の作品を読めた元のグループの人が前の版の写しを読めない
        with monkeypatch.context() as patched:
            path, bak = self._other_group_bak(tmp_path, patched, 0o600)
            copy = keep_pre_upgrade_copy(path)
        assert copy is not None and copy != bak
        assert stat.S_IMODE(copy.stat().st_mode) == 0o644

    def test_a_copy_of_the_same_group_is_reused(self, tmp_path: Path) -> None:
        # 壊れると、グループを照らす所が正しい写しまで断り、写しが増え続ける
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        path.chmod(0o644)
        bak = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        bak.write_bytes(path.read_bytes())
        bak.chmod(0o644)
        assert keep_pre_upgrade_copy(path) == bak


def _with_fill() -> Project:
    """単色化を AviUtl2 の効き方で 1 つ掛けた作品 版 12 で書く（#593）"""
    from dataclasses import replace

    from sashimono.core.model import Clip, Effect, Track, TrackKind

    effect = Effect("fill", params={"manner": "aviutl"})
    clip = Clip(timeline_start=0, duration=30, effects=(effect,))
    project = Project.create()
    tracks = (Track(kind=TrackKind.VIDEO, clips=(clip,)),)
    return project.with_timeline(replace(project.timeline, tracks=tracks))


class TestTheVersionBeingWritten:
    """写しが要るかは、一番低い版でなく書く版と比べて決める（#593 #650 #652 と同じ所）"""

    def test_an_overwrite_that_keeps_the_version_needs_no_scratch_space(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、版を上げない上書き（いつもの保存）でも先に一時の所へ作品を丸ごと写し、一時の
        所に空きが無いだけで AI と CLI の保存が止まる 版を上げる時は写せなければ止める"""
        import errno

        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION)

        def no_space(*_args: object, **_options: object) -> None:
            raise OSError(errno.ENOSPC, "空きが無い")

        with monkeypatch.context() as patched, pin_folder(tmp_path.resolve()):
            patched.setattr(pre_upgrade, "copy_out_of_folder", no_space)
            assert keep_pre_upgrade_of_approved(path, expect_now(path)) is None
            with pytest.raises(OSError, match="空きが無い"):
                keep_pre_upgrade_of_approved(
                    path, expect_now(path), writing=project_version(_with_fill())
                )
        assert not (tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}").exists()

    def test_an_unreadable_project_is_not_taken_as_new(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """壊れると、在る作品の形式を読めない時に「古くない」と読み、写しを取らずに 12 で上書き
        する 無い所（新しい保存）だけが写しの要らない所"""
        path = tmp_path / "作品.sme"
        assert keep_pre_upgrade_copy(path, writing=project_version(_with_fill())) is None
        _written(path, FORMAT_VERSION)

        def unreadable(*_args: object, **_options: object) -> bytes:
            raise PermissionError(13, "読めない")

        with monkeypatch.context() as patched:
            # 画面の保存は pre_upgrade で読む（serialize は前の物 どちらで読んでも断る形を見る）
            patched.setattr(serialize, "read_bounded", unreadable)
            patched.setattr(pre_upgrade, "read_bounded", unreadable)
            with pytest.raises(PermissionError):
                keep_pre_upgrade_copy(path, writing=project_version(_with_fill()))
            # 一番低い版で書く時は前のように読めなくても置き換える（写しは要らない）
            assert keep_pre_upgrade_copy(path, writing=FORMAT_VERSION) is None
        assert not (tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}").exists()

    def test_the_cli_overwrites_an_unreadable_project_written_as_eleven(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """CLI（``strict`` を偽）は、一番低い版で書く時は形式を読めなくても写さずに置き換える
        版を上げる時と AI の保存は止める

        壊れると、版を上げない CLI の上書きまで、読む権限を足せない人は同じ名前へ書けなくなる
        """
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)

        def unreadable(*_args: object, **_options: object) -> bytes:
            raise PermissionError(13, "読めない")

        with monkeypatch.context() as patched, pin_folder(tmp_path.resolve()):
            patched.setattr(pre_upgrade, "read_bounded", unreadable)
            assert (
                keep_pre_upgrade_of_approved(
                    path, expect_now(path), writing=FORMAT_VERSION, strict=False
                )
                is None
            )
            with pytest.raises(OSError, match="形式"):
                keep_pre_upgrade_of_approved(
                    path,
                    expect_now(path),
                    writing=project_version(_with_fill()),
                    strict=False,
                )
            with pytest.raises(OSError, match="形式"):
                keep_pre_upgrade_of_approved(path, expect_now(path), writing=FORMAT_VERSION)

    def test_the_version_follows_what_the_project_uses(self) -> None:
        """壊れると、単色化の効き方を足した作品を書く版が分からず、11 を 12 で上書きする時を
        見分けられない 書く版は保存する中身の版と同じ"""
        from sashimono.core.io.serialize import NEWEST_FORMAT_VERSION, project_to_dict

        assert project_version(Project.create()) == FORMAT_VERSION
        assert project_version(_with_fill()) == NEWEST_FORMAT_VERSION
        assert project_to_dict(_with_fill())["version"] == project_version(_with_fill())

    def test_eleven_raised_to_twelve_keeps_the_copy(self, tmp_path: Path) -> None:
        """11 の作品に単色化の効き方を足して 12 で上書きする時も、11 を読む版で開ける写しを残す

        壊れると、11 と比べて「古くない」と読み、写しを取らずに 12 で上書きする 11 を読む版へ
        戻した人は「更新してください」で止まり、上げる前の中身へ戻れない 11 のまま書く時は
        前に上げたときの写しを潰さない 12 で上書きする時も前の写しは潰さず、新しい名前へ置く
        """
        path = tmp_path / "作品.sme"
        copy_name = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        copy_name.write_text("もっと前", encoding="utf-8")
        text = _written(path, FORMAT_VERSION)
        assert keep_pre_upgrade_copy(path, writing=project_version(Project.create())) is None
        assert copy_name.read_text(encoding="utf-8") == "もっと前"
        copy = keep_pre_upgrade_copy(path, writing=project_version(_with_fill()))
        assert copy is not None and ".pre-upgrade-" in copy.name
        assert copy.read_text(encoding="utf-8") == text
        assert copy_name.read_text(encoding="utf-8") == "もっと前"

    def test_eleven_raised_to_twelve_is_copied_before_an_ai_save(self, tmp_path: Path) -> None:
        """AI の保存（本体より先に置く写し）も書く版で比べる

        壊れると、11 の作品を AI が 12 で上書きする時に 11 を読む版で開ける写しを取らない
        """
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION)
        with pin_folder(tmp_path.resolve()):
            assert keep_pre_upgrade_of_approved(path, expect_now(path)) is None
            placed = keep_pre_upgrade_of_approved(
                path, expect_now(path), writing=project_version(_with_fill())
            )
        assert placed == tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        assert placed.read_text(encoding="utf-8") == text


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
        copy = keep_pre_upgrade_copy(path)
        assert outside.read_bytes() == b"outside"
        # 写しの名前の物は置き換えず（リンクのまま）、写しは新しい名前へ置く
        assert copy is not None and copy != copy_name and not copy.is_symlink()


class TestTheCopyTakenBeforeAnAiSave:
    """AI の保存で、本体より先に置く写し（PR #638 の CodeRabbit の指摘）"""

    def _old(self, tmp_path: Path) -> tuple[Path, Path, str]:
        path = tmp_path / "作品.sme"
        text = _written(path, FORMAT_VERSION - 1)
        return path, tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}", text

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
        # 壊れると、作品と名乗る巨大なファイルを丸ごと使い捨ての所へ写してから断る 版の照合を
        # 写す前にするので、上限を超えた物は使い捨ての所へ何も写さずに断る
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
        assert copied == []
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

    def test_a_save_that_keeps_the_version_does_not_ask_for_access(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 版を上げない保存は、読める人（Windows のアクセス制御）を問い合わせない 壊れると、
        # 問い合わせを受けない所（SMB の一部など）で、写しの要らないいつもの保存まで止まる
        from sashimono import native

        def refused(*_args: object) -> bytes:
            raise OSError(50, "問い合わせを受けない")

        path = tmp_path / "作品.sme"
        _written(path, NEWEST_FORMAT_VERSION)
        monkeypatch.setattr(native, "safe_io_read_access", refused)
        assert keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION) is None
        # 世代の控えに使う写しも問い合わせない
        copy_out_of_folder(path, tmp_path / "使い捨て.sme")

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
    """回るリンクは、どの版の Python でも OSError として扱う（PR #646 の CodeRabbit の指摘）"""

    def _loop(self, tmp_path: Path) -> Path:
        first = tmp_path / "回る.sme"
        second = tmp_path / "戻る.sme"
        try:
            first.symlink_to(second)
            second.symlink_to(first)
        except OSError as exc:
            pytest.skip(f"リンクを作れない: {exc}")
        return first

    def test_a_save_that_keeps_the_version_goes_on(self, tmp_path: Path) -> None:
        # 壊れると、Python 3.12 では解決が RuntimeError を上げ、版を上げない保存で写さずに続ける
        # 道を通らず、保存ごと落ちる
        loop = self._loop(tmp_path)
        assert pre_upgrade.keep_pre_upgrade_by_name(loop, FORMAT_VERSION) is None

    def test_a_save_that_raises_the_version_is_refused_as_an_os_error(self, tmp_path: Path) -> None:
        # 壊れると、版を上げる保存で RuntimeError が上がり、断った理由を伝える所（OSError を
        # 拾う所）を通らずに不具合として落ちる
        loop = self._loop(tmp_path)
        with pytest.raises(OSError):
            pre_upgrade.keep_pre_upgrade_by_name(loop, NEWEST_FORMAT_VERSION + 1)

    def test_only_the_resolving_turns_into_an_os_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 3.12 の振る舞いをどの版でも見る 壊れると、解決の RuntimeError をそのまま上げる・
        # 解決の外の RuntimeError まで OSError に変えて不具合を隠す
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)

        def loops(self: Path, strict: bool = False) -> Path:
            raise RuntimeError(f"Symlink loop from {self!r}")

        monkeypatch.setattr(Path, "resolve", loops)
        assert pre_upgrade.keep_pre_upgrade_by_name(path, FORMAT_VERSION) is None
        with pytest.raises(OSError) as caught:
            pre_upgrade.keep_pre_upgrade_by_name(path, FORMAT_VERSION + 1)
        assert caught.value.errno == errno.ELOOP
        monkeypatch.undo()

        def broken(*_args: object, **_kwargs: object) -> bool:
            raise RuntimeError("解決の外")

        monkeypatch.setattr(pre_upgrade, "older_format_in", broken)
        with pytest.raises(RuntimeError, match="解決の外"):
            pre_upgrade.keep_pre_upgrade_by_name(path, FORMAT_VERSION + 1)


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

    def test_a_copy_swapped_after_the_check_is_not_reused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 中身と権限を確かめた写しの名前が、書き切る間に別のファイルへ替わったら使い回さない
        # 壊れると、名前で開き直して確かめていない物を前の版で開ける写しとして案内する
        # （#652 と同じ試験）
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
        # 画面の普通の保存で、解いた行き先の名前が別のリンクに替わっても辿り直さない 壊れると、
        # 権限を決めたのとは別のフォルダの作品を写し、同じフォルダの写しとして元の権限のまま置く
        # （#652 と同じ試験 この枝の画面の保存は pre_upgrade の道で行き先を解く）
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

        monkeypatch.setattr(pre_upgrade, "resolve_link", then_swapped)
        with pytest.raises(OSError):
            keep_pre_upgrade_copy(link, writing=NEWEST_FORMAT_VERSION)
        for placed in tmp_path.glob("作品.*"):
            if placed != link:
                assert "秘密" not in placed.read_text(encoding="utf-8")

    def test_a_new_copy_does_not_keep_an_acl_from_its_folder(self, tmp_path: Path) -> None:
        # 置き場が受け継がせる ACL（macOS の継承の許し・Linux の既定の ACL）を新しい写しから外す
        # 壊れると、写しは作った時から置き場の許しを持ち、元の作品を読めない人にも読める写しに
        # なる（#652 と同じ試験）
        import shutil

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
        元では外されていたグループの人が写しを読める（#652 の CodeRabbit の講評 #652 と同じ試験）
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
        # 持ち主の読みを落とす umask（0444）でも写しの仮のフォルダを開けて写しを作る 壊れると、
        # mkdirat(0700) が 0300 のフォルダを作り、読むために開けずに上書きを止める（PR #646 の
        # CodeRabbit の指摘） 写しの権限は元の作品にそろえ、広げない
        if sys.platform == "win32":
            pytest.skip("仮のフォルダは Linux と macOS だけで作る")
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

    def test_the_copy_is_placed_only_in_the_folder_seen_at_the_start(self, tmp_path: Path) -> None:
        # 画面の普通の保存が保存の始めに覚えたフォルダの身元を渡すと、置く所がそのフォルダでなければ
        # 写しを置かずに断る 壊れると、確かめた後に親の行き先を替えられた時、本体の置き換えは
        # 断れても写しだけを別のフォルダに残す（PR #646 の CodeRabbit の講評）
        path = tmp_path / "作品.sme"
        _written(path, FORMAT_VERSION - 1)
        with pytest.raises(atomic.TargetChangedError):
            keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION, folder=(0, 0))
        assert sorted(item.name for item in tmp_path.iterdir()) == ["作品.sme"]
        seen = expect_now(path).folder
        assert keep_pre_upgrade_copy(path, writing=NEWEST_FORMAT_VERSION, folder=seen) is not None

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


class TestALongName:
    """名前が上限に近い作品の写し（PR #646 の CodeRabbit の講評）"""

    def _long(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
        # 名前は上限に収まるが、``.bak`` を足すと越える長さ 置き場は短い所にする（Windows は
        # 長いパスを読めない設定の機械がある）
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
        # 壊れると、普通の保存はできる長さの作品が、初めて上げる時だけ ``名前.sme.bak`` を作れずに
        # 同じ名前で保存できない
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
        # 上限が 255 より短い所は、置く時の「名前が長い」の失敗で別名へ切り替える 壊れると、その
        # 失敗で保存ごと断る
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

    def test_a_wider_copy_with_the_same_content_is_not_reused(self, tmp_path: Path) -> None:
        # 同じ中身でも、元と許しの並びが違う写し（置き場から誰でも読める許しを受け継いだ物）は
        # 使い回さない 壊れると、新しく作る写しより広く読める物を前の版の写しとして案内する
        path = TestTheCopyKeepsTheAccessOnWindows()._restricted(tmp_path)
        bak = tmp_path / f"作品.sme{PRE_UPGRADE_SUFFIX}"
        bak.write_bytes(path.read_bytes())
        assert "Everyone" in _access(bak)
        copy = keep_pre_upgrade_copy(path)
        assert copy is not None and copy != bak
        assert "Everyone" not in _access(copy)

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
        # （PR #646 の CodeRabbit の指摘） 持ち主を変えるには特権が要るので、今の利用者の方を、
        # よく知られた別の SID（Administrators）だけと見せて確かめる
        from sashimono import native

        path, bak = self._same_access_bak(tmp_path)
        administrators = bytes([1, 2, 0, 0, 0, 0, 0, 5, 32, 0, 0, 0, 32, 2, 0, 0])
        monkeypatch.setattr(
            native, "safe_io_current_owners", lambda: [administrators], raising=False
        )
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
