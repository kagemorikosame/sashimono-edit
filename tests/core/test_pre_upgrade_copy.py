"""形式を上げる前の写し（自動更新 F-12-22）

自動更新の後に前の版へ戻した人は、新しい形式で保存し直した作品を開けない
（前の版は「更新してください」で止まる） 上げる前の中身を横に残しておく
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from sashimono.core.io import atomic, pre_upgrade, serialize
from sashimono.core.io.atomic import copy_out_of_folder, expect_now
from sashimono.core.io.folder_pin import pin_folder
from sashimono.core.io.pre_upgrade import keep_pre_upgrade_of_approved
from sashimono.core.io.serialize import (
    FORMAT_VERSION,
    PRE_UPGRADE_SUFFIX,
    checked_older_format,
    is_older_format,
    keep_pre_upgrade_copy,
    save_project,
)
from sashimono.core.model import Project


def _written(path: Path, version: int) -> str:
    text = json.dumps({"format": "sashimono-project", "version": version, "marker": "前の中身"})
    path.write_text(text, encoding="utf-8")
    return text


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
        """前に上げたときの写しは古すぎる 上げる直前の中身で書き直す"""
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
        keep_pre_upgrade_copy(path)
        assert outside.read_bytes() == b"outside"
        assert not copy_name.is_symlink()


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
        # 壊れると、作品と名乗る巨大なファイルを丸ごと使い捨ての所へ写してから断る
        path, copy, _text = self._old(tmp_path)
        monkeypatch.setattr(pre_upgrade, "PROJECT_SIZE_LIMIT", 8)
        copied: list[Path] = []
        original = copy_out_of_folder

        def watched(source: Path, destination: Path, **options: Any) -> bytes:
            copied.append(destination)
            return original(source, destination, **options)

        monkeypatch.setattr(pre_upgrade, "copy_out_of_folder", watched)
        with pin_folder(tmp_path.resolve()), pytest.raises(OSError, match="形式"):
            keep_pre_upgrade_of_approved(path, expect_now(path))
        assert copied
        assert not any(item.exists() for item in copied)
        assert not copy.exists()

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

    def test_a_file_that_is_not_a_project_is_not_older(self, tmp_path: Path) -> None:
        # 壊れると、作品でないファイル（壊れた JSON）で形式を確かめる所が落ち、保存できない
        path = tmp_path / "作品.sme"
        path.write_text("JSON ではない", encoding="utf-8")
        assert checked_older_format(path) is False
