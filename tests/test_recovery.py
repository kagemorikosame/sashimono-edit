"""保存していない作業の退避と、上書き前のバックアップ

退避は「落ちたときにだけ」拾えなければならない 生きている別の起動の退避を
拾うと、同じ作業が 2 つの窓で別々に進み、どちらかの変更が消える
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import stat
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime, timedelta, tzinfo
from pathlib import Path
from typing import Any

import pytest

from sashimono import native
from sashimono.core.io import (
    RecoveryEntry,
    RecoverySession,
    backup_before_save,
    backup_folder,
    backups_over,
    discard,
    discard_items,
    find_orphans,
    find_orphans_in,
    folder_pin,
    folder_problem,
    forget_empty_roots,
    latest_backup_folder,
    load_project,
    mark_offered,
    plan_prune,
    plan_trim,
    recovery,
    remember_root,
    remembered_roots,
    state_usage,
    tidy_orphans,
    trim_state,
)
from sashimono.core.io.atomic import copy_out_of_folder
from sashimono.core.io.folder_pin import Folder, NameStatus
from sashimono.core.io.locks import try_hold
from sashimono.core.io.recovery import TrimItem
from sashimono.core.io.serialize import SUFFIX
from sashimono.core.model import Project


def crash(session: RecoverySession) -> None:
    """落ちたことにする 退避は消さずに錠だけ手放す（プロセスが消えたときと同じ）

    錠のファイルは残したまま、開いていた手元（Windows では開いたファイル、それ以外では
    ``flock``）だけを閉じる 生死は中身ではなくこの手元で見るので、錠のファイルが
    残っていても「持ち主はもういない」と判定される 落ちたあとの状態そのものになる
    """
    lock = session._lock
    assert lock is not None
    lock.abandon()
    session._lock = None


class TestRecovery:
    def test_a_live_session_is_not_an_orphan(self, tmp_path: Path) -> None:
        # 生きている別の窓の退避を落ちた作業として勧めると、同じ作業が 2 つの窓で
        # 別々に進み、どちらかの変更が消える
        session = RecoverySession(tmp_path)
        session.save(Project.create(name="作業中"), None)
        try:
            assert find_orphans(tmp_path) == []
        finally:
            session.close()

    def test_a_crashed_session_is_found(self, tmp_path: Path) -> None:
        # 落ちた起動の退避を見つけられないと、次の起動で復元の窓が出ず、保存していない作業が戻らない
        session = RecoverySession(tmp_path)
        source = tmp_path / "本編.sme"
        session.save(Project.create(name="本編"), source)
        crash(session)

        entries = find_orphans(tmp_path)
        assert [(entry.name, entry.source) for entry in entries] == [("本編", source)]
        assert load_project(entries[0].path).name == "本編"

    def test_a_body_newer_than_its_note_stays_held(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 本文を確定してからメモを書く間に落ちると、欄の Lua を止めた本文に前の「止めない」メモが
        # 付く 組を確かめないと、許す設定が切でも復元した作品で欄の Lua が走る（PR #649）
        session = RecoverySession(tmp_path)
        session.save(Project.create(name="前"), None)

        def crash_before_the_note(path: Path, text: str) -> None:
            raise OSError("メモを書く前に落ちた")

        monkeypatch.setattr(recovery, "write_atomic", crash_before_the_note)
        with contextlib.suppress(OSError):
            session.save(replace(Project.create(name="後"), field_lua_held=True), None)
        crash(session)

        [entry] = find_orphans(tmp_path)
        assert load_project(entry.path).name == "後"
        assert entry.field_lua_held

    def test_a_note_written_with_its_body_keeps_the_choice(self, tmp_path: Path) -> None:
        # 組になっていれば止めない選びをそのまま戻す 何でも止めると、許して開いた作品まで
        # 復元のたびに欄の Lua が止まる
        session = RecoverySession(tmp_path)
        session.save(Project.create(name="許した"), None)
        crash(session)

        [entry] = find_orphans(tmp_path)
        assert not entry.field_lua_held

    def test_an_older_note_without_the_digest_stays_held(self, tmp_path: Path) -> None:
        # 要約の無いメモ（組を確かめる前の開発版が書いた物）は本文と組か分からないので止める
        session = RecoverySession(tmp_path)
        session.save(Project.create(name="前の版"), None)
        crash(session)
        note = tmp_path / "recovery" / f"{session.session}.json"
        meta = json.loads(note.read_text(encoding="utf-8"))
        del meta["body"]
        note.write_text(json.dumps(meta), encoding="utf-8")

        [entry] = find_orphans(tmp_path)
        assert entry.field_lua_held

    def test_a_body_put_back_without_its_note_does_not_take_the_other_name_and_place(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A から B へ差し替え、B を退避した後に A へ戻した直後（本文だけ書いてメモの前）に落ちた
        # 壊れると、A の本文に B の名前と保存先が付き、復元で B の錠を取って、次の保存で A の
        # 中身を B へ上書きする（#666 の CodeRabbit）
        session = RecoverySession(tmp_path)
        session.save(Project.create(name="A"), tmp_path / "A.sme")
        session.save(Project.create(name="B"), tmp_path / "B.sme")

        def crash_before_the_note(path: Path, text: str) -> None:
            raise OSError("メモを書く前に落ちた")

        monkeypatch.setattr(recovery, "write_atomic", crash_before_the_note)
        with contextlib.suppress(OSError):
            session.save(Project.create(name="A"), tmp_path / "A.sme")
        crash(session)

        [entry] = find_orphans(tmp_path)
        assert load_project(entry.path).name == "A"
        assert entry.source is None
        assert entry.name != "B"
        assert entry.field_lua_held

    def test_an_older_note_without_the_digest_keeps_its_name_and_place(
        self, tmp_path: Path
    ) -> None:
        # 壊れると、0.2.9 以前が書いた要約の無いメモから戻す時に名前と保存先を捨て、版を上げた
        # 人の復元だけが名無しの保存先の無い作品に落ちる 欄の Lua は止める側のまま
        session = RecoverySession(tmp_path)
        source = tmp_path / "前の版.sme"
        session.save(Project.create(name="前の版"), source)
        crash(session)
        note = tmp_path / "recovery" / f"{session.session}.json"
        meta = json.loads(note.read_text(encoding="utf-8"))
        del meta["body"]
        del meta["field_lua_held"]
        note.write_text(json.dumps(meta), encoding="utf-8")

        [entry] = find_orphans(tmp_path)
        assert (entry.name, entry.source) == ("前の版", source)
        assert entry.field_lua_held

    def test_a_clean_exit_leaves_nothing(self, tmp_path: Path) -> None:
        # 普通に閉じた後に退避が残ると、次の起動で落ちていない作業まで復元を勧められる
        session = RecoverySession(tmp_path)
        session.save(Project.create(), None)
        session.close()
        assert list((tmp_path / "recovery").iterdir()) == []

    def test_clearing_forgets_the_saved_state(self, tmp_path: Path) -> None:
        # 保存した直後に退避が残っていると、次に落ちたとき保存前の古い状態を勧めてしまう
        session = RecoverySession(tmp_path)
        session.save(Project.create(), None)
        session.clear()
        crash(session)
        assert find_orphans(tmp_path) == []

    def test_discard_removes_it(self, tmp_path: Path) -> None:
        # 捨てたはずの退避が残ると、復元の窓で〔捨てる〕を選んだ後も同じ 1 件が出続ける
        session = RecoverySession(tmp_path)
        session.save(Project.create(), None)
        crash(session)
        discard(find_orphans(tmp_path)[0])
        assert find_orphans(tmp_path) == []
        assert list((tmp_path / "recovery").iterdir()) == []

    def test_newest_comes_first(self, tmp_path: Path) -> None:
        # 1 つの置き場の中で新しい順に並ばないと、先頭を最新の作業として扱う呼び手が
        # 前の作業を選ぶ（画面は find_orphans_in が並べ直す）
        older = RecoverySession(tmp_path)
        older.save(Project.create(name="古い"), None)
        crash(older)
        meta = tmp_path / "recovery" / f"{older.session}.json"
        meta.write_text(meta.read_text("utf-8").replace("20", "19", 1), "utf-8")

        newer = RecoverySession(tmp_path)
        newer.save(Project.create(name="新しい"), None)
        crash(newer)
        assert [entry.name for entry in find_orphans(tmp_path)] == ["新しい", "古い"]

    def test_a_broken_note_is_skipped_not_deleted(self, tmp_path: Path) -> None:
        # 読めないからといって消すと、中身の退避まで失う
        session = RecoverySession(tmp_path)
        session.save(Project.create(), None)
        crash(session)
        (tmp_path / "recovery" / f"{session.session}.json").write_text("{", "utf-8")
        assert find_orphans(tmp_path) == []
        assert session.path.exists()

    def test_a_crash_during_the_first_save_is_still_found(self, tmp_path: Path) -> None:
        # 中身を書いた直後、メモを書く前に落ちた形 メモだけを数えていると、
        # 最初の 30 秒ぶんの作業が復元の候補に出ずに消える
        session = RecoverySession(tmp_path)
        session.save(Project.create(name="最初の退避"), None)
        (tmp_path / "recovery" / f"{session.session}.json").unlink()
        crash(session)

        (entry,) = find_orphans(tmp_path)
        assert entry.path == session.path
        assert load_project(entry.path).name == "最初の退避"

    def test_two_sessions_do_not_share_a_file(self, tmp_path: Path) -> None:
        # 2 つの窓が同じ退避ファイルへ書くと、片方の作業がもう片方の退避で上書きされ、
        # 落ちたときに戻らない
        first, second = RecoverySession(tmp_path), RecoverySession(tmp_path)
        try:
            assert first.path != second.path
        finally:
            first.close()
            second.close()


class TestBackup:
    def test_nothing_to_back_up_before_the_first_save(self, tmp_path: Path) -> None:
        # 壊れると、初めての保存が「控えるものが無い」例外で失敗する
        assert backup_before_save(tmp_path / "無い.sme", tmp_path / "state") is None

    def test_the_previous_contents_are_kept(self, tmp_path: Path) -> None:
        # 壊れると、上書きで壊した保存を戻せない（バックアップの意味が無くなる）
        target = tmp_path / "本編.sme"
        target.write_text("前の中身", "utf-8")
        copied = backup_before_save(target, tmp_path / "state")
        assert copied is not None
        assert copied.read_text("utf-8") == "前の中身"

    def test_old_generations_are_pruned(self, tmp_path: Path) -> None:
        # 壊れると、保存するたびに控えが増え続けてディスクを埋める
        target = tmp_path / "本編.sme"
        for index in range(4):
            target.write_text(str(index), "utf-8")
            backup_before_save(target, tmp_path / "state", keep=2)
        kept = sorted(backup_folder(target, tmp_path / "state").iterdir())
        assert [path.read_text("utf-8") for path in kept] == ["2", "3"]

    def test_a_newest_backup_swapped_for_a_link_is_not_reused(self, tmp_path: Path) -> None:
        # 壊れると、一番新しい控えの名前を同じ中身の別の物へのリンクに替えられた時、控えの無い
        # まま控えたと見て使い回し、その後の入れ替えで本物の古い控えを刈る（PR #646 の 787abf7f
        # への CodeRabbit の指摘） 使い回すのは、リンクを辿らずに開いた普通のファイルだけ
        target = tmp_path / "本編.sme"
        target.write_text("同じ中身", "utf-8")
        first = backup_before_save(target, tmp_path / "state", reuse=True)
        assert first is not None
        assert backup_before_save(target, tmp_path / "state", reuse=True) == first
        elsewhere = tmp_path / "よその物.sme"
        elsewhere.write_text("同じ中身", "utf-8")
        first.unlink()
        try:
            first.symlink_to(elsewhere)
        except OSError as exc:
            pytest.skip(f"リンクを作れない: {exc}")
        again = backup_before_save(target, tmp_path / "state", reuse=True)
        assert again is not None and again != first
        assert not again.is_symlink() and again.read_text("utf-8") == "同じ中身"

    def test_a_shelf_moved_after_placing_is_not_reported_as_the_backup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、Linux と macOS では開いた棚を改名されても手で書けるので、控えの無い場所を
        # 控えとして返し、画面は既定の置き場へ控え直さない（#652 の CodeRabbit の指摘） 返す前に
        # 棚がまだその場所にあるかを照らし、違えば OSError
        target = tmp_path / "本編.sme"
        target.write_text("中身", "utf-8")
        state = tmp_path / "state"
        shelf = backup_folder(target, state)
        plain_place = recovery._place_exclusive

        def placed_then_moved(*args: Any) -> Any:
            placed = plain_place(*args)
            try:
                shelf.rename(shelf.with_name(shelf.name + "-移した"))
            except PermissionError as exc:
                pytest.skip(f"押さえた棚は移せない（Windows）: {exc}")
            return placed

        monkeypatch.setattr(recovery, "_place_exclusive", placed_then_moved)
        with pytest.raises(OSError):
            backup_before_save(target, state)

    def test_a_shelf_moved_before_reusing_is_not_reported_as_the_backup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 使い回す時も同じ 照らさないと、移した棚の控えの名前を、今の場所の控えとして返す
        target = tmp_path / "本編.sme"
        target.write_text("中身", "utf-8")
        state = tmp_path / "state"
        assert backup_before_save(target, state, reuse=True) is not None
        shelf = backup_folder(target, state)
        plain_same = recovery._same_as_newest

        def same_then_moved(*args: Any) -> str | None:
            found: str | None = plain_same(*args)
            try:
                shelf.rename(shelf.with_name(shelf.name + "-移した"))
            except PermissionError as exc:
                pytest.skip(f"押さえた棚は移せない（Windows）: {exc}")
            return found

        monkeypatch.setattr(recovery, "_same_as_newest", same_then_moved)
        with pytest.raises(OSError):
            backup_before_save(target, state, reuse=True)

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX の権限の話")
    def test_a_backup_with_other_permissions_is_not_reused(self, tmp_path: Path) -> None:
        # 壊れると、中身だけで使い回すので、作品の共有を狭めた後の保存でも、前のグループに
        # 読める控えが残る（#652 の CodeRabbit の講評） 新しく作るなら付く権限と同じ物だけ
        target = tmp_path / "本編.sme"
        target.write_text("中身", "utf-8")
        target.chmod(0o640)
        state = tmp_path / "state"
        first = backup_before_save(target, state, reuse=True)
        assert first is not None
        assert stat.S_IMODE(first.stat().st_mode) == 0o640
        target.chmod(0o600)
        again = backup_before_save(target, state, reuse=True)
        assert again is not None and again != first
        assert stat.S_IMODE(again.stat().st_mode) == 0o600

    def test_the_folder_menu_skips_a_shelf_with_only_a_link(self, tmp_path: Path) -> None:
        # 壊れると、〔バックアップのフォルダを開く〕だけがリンクを控えと数え、使い回した控えの
        # ある棚ではなく、より新しい名前のリンクが残る棚を開く（#652 の CodeRabbit の講評）
        target = tmp_path / "本編.sme"
        target.write_text("中身", "utf-8")
        chosen = tmp_path / "選んだ置き場"
        default = tmp_path / "既定の置き場"
        roots = [chosen, default]
        first = recovery.backup_with_shelf(target, chosen, reuse=True, others=roots)
        assert first is not None
        other = backup_folder(target, default)
        other.mkdir(parents=True)
        elsewhere = tmp_path / "よその物.sme"
        elsewhere.write_text("よその中身", "utf-8")
        try:
            (other / f"29991231-000000-000000-000{SUFFIX}").symlink_to(elsewhere)
        except OSError as exc:
            pytest.skip(f"リンクを作れない: {exc}")
        again = recovery.backup_with_shelf(target, chosen, reuse=True, others=roots)
        assert again is not None and not again.added
        assert latest_backup_folder(target, roots) == backup_folder(target, chosen)

    def test_a_shelf_reached_through_a_link_is_the_same_shelf(self, tmp_path: Path) -> None:
        # 壊れると、既定の置き場の backups が選んだ置き場の backups へのリンクの時に、同じ棚を
        # 別の棚と見て使い回さず、断られた保存のたびに同じ中身の控えが積もる（#652 の
        # CodeRabbit の指摘） 同じ棚かは場所の文字でなく身元で見る
        target = tmp_path / "本編.sme"
        target.write_text("同じ中身", "utf-8")
        chosen = tmp_path / "選んだ置き場"
        default = tmp_path / "既定の置き場"
        (chosen / "backups").mkdir(parents=True)
        default.mkdir()
        try:
            (default / "backups").symlink_to(chosen / "backups", target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"リンクを作れない: {exc}")
        roots = [chosen, default]
        first = recovery.backup_with_shelf(target, chosen, reuse=True, others=roots)
        again = recovery.backup_with_shelf(target, chosen, reuse=True, others=roots)
        assert first is not None and again is not None
        assert again.path == first.path
        assert len(list(backup_folder(target, chosen).glob(f"*{SUFFIX}"))) == 1

    def test_a_shelf_swapped_before_copying_is_neither_written_nor_removed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、一時の控えを名前で作るので、作る前に棚を差し替えられたとき、差し替えた先へ
        # 書き、置けずに片付ける時に、今作った棚と見て差し替えた先の空のフォルダまで消す
        # （#652 の CodeRabbit の指摘） 作るのも片付けるのも押さえた棚の手から行う
        target = tmp_path / "本編.sme"
        target.write_text("中身", "utf-8")
        state = tmp_path / "state"
        shelf = backup_folder(target, state)
        plain_stamp = recovery._next_stamp
        swapped: list[Path] = []

        def stamp_after_swap() -> datetime:
            if not swapped:
                try:
                    shelf.rename(shelf.with_name(shelf.name + "-退けた"))
                except PermissionError as exc:
                    pytest.skip(f"押さえた棚は移せない（Windows）: {exc}")
                shelf.mkdir()
                swapped.append(shelf)
            return plain_stamp()

        monkeypatch.setattr(recovery, "_next_stamp", stamp_after_swap)
        with contextlib.suppress(OSError):
            backup_before_save(target, state)
        assert swapped and shelf.is_dir() and list(shelf.iterdir()) == []

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows の手は名前で消す")
    def test_a_shelf_being_trimmed_cannot_be_swapped_on_windows(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、Windows の手は棚の改名を止めずに名前で並べて消すので、整理の途中で同じ場所の
        # 別の棚へ替えられたとき、替えた先の世代を消す（#652 の CodeRabbit の指摘） 整理の間は
        # 改名を断る手で棚を押さえる
        target = tmp_path / "本編.sme"
        state = tmp_path / "state"
        for number in range(3):
            target.write_bytes(bytes([number]) * 10)
            backup_before_save(target, state, keep=200)
        shelf = backup_folder(target, state)
        plain_held = recovery._held_entries
        others: list[Path] = []
        blocked: list[OSError] = []

        def swap_then_list(held: Folder) -> list[tuple[str, NameStatus]]:
            if not others and not blocked:
                try:
                    shelf.rename(shelf.with_name(shelf.name + "-退けた"))
                except PermissionError as exc:
                    blocked.append(exc)
                else:
                    shelf.mkdir()
                    for number in range(3):
                        other = shelf / f"20200101-000000-00000{number}-000{SUFFIX}"
                        other.write_bytes(b"x")
                        others.append(other)
            return plain_held(held)

        monkeypatch.setattr(recovery, "_held_entries", swap_then_list)
        recovery.trim_backups(target, state, keep=1)
        assert all(other.exists() for other in others)
        assert blocked and len(list(shelf.glob(f"*{SUFFIX}"))) == 1

    @pytest.mark.skipif(sys.platform == "win32", reason="開いた棚の手と名前の身元を比べる（POSIX）")
    def test_a_shelf_swapped_after_the_check_is_not_trimmed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、棚の身元を照らした後に名前で並べて消すので、その間に同じ場所の別の棚へ
        # 替えられたとき、照らしていない（今回の控えの無い）棚の古い世代を消す（#652 の
        # CodeRabbit の講評） 照らした手から並べて消せば、替えた後の棚には触らない
        target = tmp_path / "本編.sme"
        state = tmp_path / "state"
        for number in range(3):
            target.write_bytes(bytes([number]) * 10)
            backup_before_save(target, state, keep=200)
        shelf = backup_folder(target, state)
        found = shelf.stat()
        others: list[Path] = []

        def swap_once() -> None:
            if others:
                return
            shelf.rename(shelf.with_name(shelf.name + "-退けた"))
            shelf.mkdir()
            for number in range(3):
                other = shelf / f"20200101-000000-00000{number}-000{SUFFIX}"
                other.write_bytes(b"x")
                others.append(other)

        # 直す前は名前で並べる所、直した後は手で並べる所の手前で替える
        plain_usable = getattr(recovery, "_usable_generations", None)

        def usable_after_swap(folder: Path) -> list[Path]:
            swap_once()
            assert plain_usable is not None
            result: list[Path] = plain_usable(folder)
            return result

        plain_held = getattr(recovery, "_held_entries", None)

        def held_after_swap(held: Folder) -> list[tuple[str, NameStatus]]:
            swap_once()
            assert plain_held is not None
            result: list[tuple[str, NameStatus]] = plain_held(held)
            return result

        monkeypatch.setattr(recovery, "_usable_generations", usable_after_swap, raising=False)
        monkeypatch.setattr(recovery, "_held_entries", held_after_swap, raising=False)
        shelved = recovery.BackupShelf(shelf, found.st_dev, found.st_ino)
        recovery.trim_backups(target, state, keep=1, shelf=shelved)
        assert others and all(other.exists() for other in others)

    def test_saves_within_the_same_instant_keep_every_copy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Windows の Python 3.12 は時刻の刻みが約 15ms 続けて保存すると同じ時刻になり、
        # 名前が重なって前の控えを上書きしていた（CI で 3.12 だけ、たまに落ちた）
        frozen = datetime(2026, 9, 12, 12, 0, 0)

        class Stopped(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> Stopped:
                del tz
                return cls.fromtimestamp(frozen.timestamp())

        monkeypatch.setattr(recovery, "datetime", Stopped)
        # 前の試験の控えの時刻より前に戻すので、この起動の控えの時刻の覚えを空にする
        monkeypatch.setattr(recovery, "_last_stamp", None)
        target = tmp_path / "本編.sme"
        for index in range(3):
            target.write_text(str(index), "utf-8")
            backup_before_save(target, tmp_path / "state")
        kept = sorted(backup_folder(target, tmp_path / "state").iterdir())
        assert [path.read_text("utf-8") for path in kept] == ["0", "1", "2"]

    def test_a_name_already_taken_is_never_overwritten(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 別の窓が同じ瞬間に同じ名前を押さえた形 上書きすると、その窓の控えが消える
        class Stopped(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> Stopped:
                del tz
                return cls(2026, 9, 12, 12, 0, 0)

        monkeypatch.setattr(recovery, "datetime", Stopped)
        # 前の試験の控えの時刻より前に戻すので、この起動の控えの時刻の覚えを空にする
        monkeypatch.setattr(recovery, "_last_stamp", None)
        target = tmp_path / "本編.sme"
        target.write_text("こちら", "utf-8")
        folder = backup_folder(target, tmp_path / "state")
        folder.mkdir(parents=True)
        taken = folder / "20260912-120000-000000-000.sme"
        taken.write_text("別の窓", "utf-8")

        copied = backup_before_save(target, tmp_path / "state")
        assert copied is not None and copied != taken
        assert taken.read_text("utf-8") == "別の窓"
        assert copied.read_text("utf-8") == "こちら"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX の権限の話")
    def test_a_copy_from_a_scratch_copy_keeps_the_original_mode(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、AI の保存の世代の控えが、元の作品の権限（0440）ではなく、使い捨ての写しに
        # 足した権限（0640）で残る 書いている間も、置き場のグループや umask しだいで読める
        # （PR #640 の CodeRabbit の指摘）
        target = tmp_path / "本編.sme"
        target.write_text("前の中身", "utf-8")
        target.chmod(0o440)
        scratch = tmp_path / "写し.sme"
        copied = copy_out_of_folder(target, scratch)
        assert stat.S_IMODE(scratch.stat().st_mode) == 0o640
        seen: list[int] = []
        real_copy = shutil.copyfileobj

        def watch(reader: Any, writer: Any, *args: Any) -> None:
            seen.append(stat.S_IMODE(os.fstat(writer.fileno()).st_mode))
            real_copy(reader, writer, *args)

        monkeypatch.setattr(shutil, "copyfileobj", watch)
        kept = backup_before_save(target, tmp_path / "state", source=scratch, copied=copied)
        assert kept is not None
        assert seen == [0o600]
        assert stat.S_IMODE(kept.stat().st_mode) == 0o440
        assert kept.stat().st_mtime_ns == target.stat().st_mtime_ns

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX の umask の話")
    def test_a_copy_is_made_where_the_umask_drops_the_owner_write(self, tmp_path: Path) -> None:
        # 壊れると、控えを作ってから閉じて開き直すので、umask が持ち主の書き込みを落とす環境
        # （0222）で開き直せず、世代の控えが取れない（PR #640 の CodeRabbit の指摘）
        target = tmp_path / "本編.sme"
        target.write_text("前の中身", "utf-8")
        # 控えのフォルダは先に作っておく（その umask で作るとフォルダ自体に書けない 見たいのは
        # 控えのファイルの作り方）
        backup_folder(target, tmp_path / "state").mkdir(parents=True)
        previous = os.umask(0o222)
        try:
            kept = backup_before_save(target, tmp_path / "state")
        finally:
            os.umask(previous)
        assert kept is not None
        kept.chmod(0o600)
        assert kept.read_text("utf-8") == "前の中身"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX の権限の話")
    def test_a_copy_for_another_group_gets_only_the_owner_bits(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、画面の保存の世代の控えに作品の数字の権限をそのまま写し、作品と違うグループの
        # 置き場で、作品を読めなかった人が控えなら読める（PR #640 の CodeRabbit の指摘） 同じ
        # 利用者ではグループの違う作品を作れないので、作品のグループだけを違うと見せて確かめる
        target = tmp_path / "本編.sme"
        target.write_text("前の中身", "utf-8")
        target.chmod(0o644)
        inode = target.stat().st_ino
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
        kept = backup_before_save(target, tmp_path / "state")
        monkeypatch.undo()
        assert kept is not None
        assert stat.S_IMODE(kept.stat().st_mode) == 0o600
        assert kept.read_text("utf-8") == "前の中身"
        # 同じグループなら作品の権限のまま
        again = backup_before_save(target, tmp_path / "state")
        assert again is not None and stat.S_IMODE(again.stat().st_mode) == 0o644

    def test_same_name_in_another_folder_is_kept_apart(self, tmp_path: Path) -> None:
        # 「本編.sme」はどこにでもある 名前だけで分けると別の作品の控えが混ざる
        state = tmp_path / "state"
        assert backup_folder(tmp_path / "a" / "本編.sme", state) != backup_folder(
            tmp_path / "b" / "本編.sme", state
        )

    @pytest.mark.parametrize("name", ["a:b*c?.sme", "con.sme"])
    def test_awkward_names_still_get_a_folder(self, tmp_path: Path, name: str) -> None:
        # Windows で使えない文字や予約名がそのまま残ると、控えのフォルダを作れず控えが取れない
        folder = backup_folder(tmp_path / name, tmp_path / "state")
        folder.mkdir(parents=True)
        assert folder.is_dir()


class TestChosenFolders:
    """退避とバックアップの置き場を設定で変えた人のための道具（#271）"""

    def test_orphans_are_found_in_every_folder(self, tmp_path: Path) -> None:
        # 選んだ置き場へ書けずに既定へ戻した起動が落ちると、退避は既定の側に残る
        chosen, default = tmp_path / "選んだ", tmp_path / "既定"
        for root, name in ((chosen, "こちら"), (default, "あちら")):
            session = RecoverySession(root)
            session.save(Project.create(name=name), None)
            crash(session)
        found = find_orphans_in([chosen, default])
        assert sorted(entry.name for entry in found) == ["あちら", "こちら"]

    def test_the_same_folder_is_not_counted_twice(self, tmp_path: Path) -> None:
        # 既定を選んだ人のところでは 2 つの置き場が同じ 2 度数えると同じ退避を 2 回勧める
        session = RecoverySession(tmp_path)
        session.save(Project.create(), None)
        crash(session)
        assert len(find_orphans_in([tmp_path, tmp_path / "."])) == 1

    def test_a_writable_folder_has_no_problem(self, tmp_path: Path) -> None:
        # 書ける置き場を書けないと言うと、選びたい置き場を選べない
        # 確かめに書いた物を残すと置き場が散らかる
        assert folder_problem(tmp_path / "新しい") is None
        # 確かめに書いた物を残さない
        assert list((tmp_path / "新しい").iterdir()) == []

    def test_an_unwritable_folder_says_why(self, tmp_path: Path) -> None:
        # 書けない置き場を通すと、OK の後で退避が黙って既定の置き場へ戻り続ける
        blocker = tmp_path / "ファイル"
        blocker.write_text("x", "utf-8")
        assert folder_problem(blocker / "置き場") is not None

    def test_the_backups_over_a_smaller_count_are_counted(self, tmp_path: Path) -> None:
        # 数え違えると、確かめの窓で見せた数より多くの控えが消える
        state = tmp_path / "state"
        for name, count in (("一.sme", 5), ("二.sme", 2)):
            target = tmp_path / name
            for number in range(count):
                target.write_text(str(number), "utf-8")
                backup_before_save(target, state)
        assert backups_over(3, state) == 2
        assert backups_over(20, state) == 0
        # 数えるだけで消さない
        assert len(list(backup_folder(tmp_path / "一.sme", state).iterdir())) == 5

    def test_no_backups_yet_counts_nothing(self, tmp_path: Path) -> None:
        # 控えの無い置き場で数え損ねて止まると、設定画面の OK が押せない
        assert backups_over(1, tmp_path / "無い") == 0

    def test_close_lets_go_of_the_lock_even_when_clearing_fails(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 置き場のドライブを抜いたあとに閉じても、錠のファイルを開いたままにしない
        session = RecoverySession(tmp_path)

        def unplugged() -> None:
            raise OSError("抜いた")

        monkeypatch.setattr(session, "clear", unplugged)
        with pytest.raises(OSError):
            session.close()
        assert session._lock is None


def _offered_orphan(root: Path, name: str) -> RecoveryEntry:
    """落ちた作業を 1 つ作り、復元を勧めた印を付ける"""
    session = RecoverySession(root)
    session.save(Project.create(name=name), None)
    crash(session)
    (entry,) = [found for found in find_orphans(root) if found.name == name]
    mark_offered(entry)
    return entry


class TestTidyingOldOrphans:
    """残った退避を日数で片付ける（#271） 消してはいけない物が残ることを中心に見る"""

    later = datetime.now() + timedelta(days=10)

    def test_marking_is_remembered(self, tmp_path: Path) -> None:
        # 印を覚えていないと、勧めた退避も日数で片付かず置き場に溜まり続ける
        _offered_orphan(tmp_path, "見せた")
        assert [entry.offered for entry in find_orphans(tmp_path)] == [True]

    def test_marking_again_keeps_the_first_time(self, tmp_path: Path) -> None:
        # 勧めるたびに印の時刻を付け直すと、日数をいつまでも数え直して片付かない
        entry = _offered_orphan(tmp_path, "見せた")
        mark = tmp_path / "recovery" / f"{entry.session}.offered"
        old = (datetime.now() - timedelta(days=9)).timestamp()
        os.utime(mark, (old, old))
        mark_offered(entry)
        assert mark.stat().st_mtime == pytest.approx(old)
        (found,) = find_orphans(tmp_path)
        assert found.offered_at is not None
        assert found.offered_at.timestamp() == pytest.approx(old)

    def test_an_old_orphan_offered_just_now_waits(self, tmp_path: Path) -> None:
        # 30 日前に落ちて今日初めて見せた退避を、退避した時刻だけで数えてすぐに片付けると、
        # 〔あとで決める〕を選んでも次の起動で出ない
        entry = _offered_orphan(tmp_path, "久しぶり")
        meta = tmp_path / "recovery" / f"{entry.session}.json"
        data = json.loads(meta.read_text("utf-8"))
        data["saved_at"] = (datetime.now() - timedelta(days=30)).isoformat()
        meta.write_text(json.dumps(data), "utf-8")
        assert tidy_orphans([tmp_path], 7) == []
        assert entry.path.is_file()

    def test_an_old_offered_orphan_is_tidied(self, tmp_path: Path) -> None:
        # 片付かないと、日数を入れても古い退避が置き場に溜まり続ける
        _offered_orphan(tmp_path, "見せた")
        tidied = tidy_orphans([tmp_path], 7, now=self.later)
        assert [entry.name for entry in tidied] == ["見せた"]
        assert find_orphans(tmp_path) == []
        # 印も一緒に消す 残ると、同じ名前の起動は無いので印だけが溜まる
        assert list((tmp_path / "recovery").iterdir()) == []

    def test_zero_days_tidies_nothing(self, tmp_path: Path) -> None:
        # 既定は片付けない（前からの動き）
        _offered_orphan(tmp_path, "見せた")
        assert tidy_orphans([tmp_path], 0, now=self.later) == []
        assert len(find_orphans(tmp_path)) == 1

    def test_a_never_offered_orphan_is_kept_however_old(self, tmp_path: Path) -> None:
        # 長く起動しなかった人のところで、一度も見ていない落ちた作業を消さない
        session = RecoverySession(tmp_path)
        session.save(Project.create(name="見せていない"), None)
        crash(session)
        assert tidy_orphans([tmp_path], 1, now=self.later) == []
        assert [entry.name for entry in find_orphans(tmp_path)] == ["見せていない"]

    def test_a_recent_offered_orphan_is_kept(self, tmp_path: Path) -> None:
        # 日数に届かない退避を消すと、本人が後で戻すつもりだった作業を失う
        _offered_orphan(tmp_path, "見せた")
        assert tidy_orphans([tmp_path], 30, now=self.later) == []
        assert len(find_orphans(tmp_path)) == 1

    def test_a_live_session_is_kept(self, tmp_path: Path) -> None:
        # 動いている窓の退避を消すと、その窓が落ちたときに何も残らない
        session = RecoverySession(tmp_path)
        session.save(Project.create(name="作業中"), None)
        try:
            assert tidy_orphans([tmp_path], 1, now=self.later) == []
            assert session.path.is_file()
        finally:
            session.close()


class TestTheSizeLimit:
    """置き場の容量の上限（#271） 消してはいけない物が残ることを中心に見る"""

    def _backups(self, state: Path, name: str, count: int, size: int = 1000) -> list[Path]:
        target = state.parent / name
        made = []
        for number in range(count):
            target.write_bytes(bytes([number]) * size)
            copied = backup_before_save(target, state)
            assert copied is not None
            made.append(copied)
        return made

    def test_under_the_limit_nothing_goes(self, tmp_path: Path) -> None:
        # 上限に収まっているのに消すと、要らないのに控えを失う
        state = tmp_path / "state"
        self._backups(state, "本編.sme", 3)
        assert plan_trim(10_000, state) == []

    def test_the_oldest_goes_first(self, tmp_path: Path) -> None:
        # 新しい方から消すと、いちばん戻したい直前の控えから無くなる
        state = tmp_path / "state"
        made = self._backups(state, "本編.sme", 4)
        # 時刻はファイルの更新時刻ではなく名前で見る 控えは元の更新時刻を写すので、
        # 更新時刻で並べると作った順と食い違う
        os.utime(made[0], (made[-1].stat().st_mtime + 100,) * 2)
        items = plan_trim(state_usage(state) - 500, state)
        assert [item.paths for item in items] == [(made[0],)]
        # 数えるだけでは消さない
        assert made[0].is_file()

    def test_the_newest_backup_of_each_project_is_kept(self, tmp_path: Path) -> None:
        # 最後の保存の前の中身 これが消えると「さっきの保存で壊した」を戻せない
        state = tmp_path / "state"
        first = self._backups(state, "一.sme", 3)
        second = self._backups(state, "二.sme", 1)
        trimmed = trim_state(1, state)
        assert sorted(path for item in trimmed for path in item.paths) == sorted(first[:-1])
        assert first[-1].is_file()
        assert second[-1].is_file()

    def test_live_and_unoffered_recovery_are_kept(self, tmp_path: Path) -> None:
        # 開いている作業の今の退避と、まだ勧めていない落ちた作業は、超えていても消さない
        state = tmp_path / "state"
        live = RecoverySession(state)
        live.save(Project.create(name="作業中"), None)
        unseen = RecoverySession(state)
        unseen.save(Project.create(name="見せていない"), None)
        crash(unseen)
        offered = _offered_orphan(state, "見せた")
        try:
            trimmed = trim_state(1, state)
            assert [item.label for item in trimmed] == ["落ちた作業 見せた"]
            assert live.path.is_file()
            assert unseen.path.is_file()
            assert not offered.path.exists()
        finally:
            live.close()

    def test_a_first_offer_this_run_is_spared(self, tmp_path: Path) -> None:
        # この起動で初めて見せた落ちた作業を容量で消すと、〔あとで決める〕が守られない
        state = tmp_path / "state"
        offered = _offered_orphan(state, "見せたばかり")
        assert trim_state(1, state, spare=[offered.path]) == []
        assert offered.path.is_file()

    def test_the_items_say_what_they_are(self, tmp_path: Path) -> None:
        # 名前と大きさが違うと、確かめの窓で本人が何が消えるのか分からない
        state = tmp_path / "state"
        self._backups(state, "本編.sme", 2)
        (item,) = plan_trim(1, state)
        assert item.label == "バックアップ 本編"
        assert item.size == 1000

    def test_only_the_confirmed_items_go(self, tmp_path: Path) -> None:
        # 確かめた後に置き場の中身が変わっても、確かめに出していない物は消さない
        state = tmp_path / "state"
        made = self._backups(state, "本編.sme", 4)
        confirmed = plan_trim(state_usage(state) - 500, state)
        assert [item.paths for item in confirmed] == [(made[0],)]
        trimmed = trim_state(1, state, allowed=[p for item in confirmed for p in item.paths])
        assert [item.paths for item in trimmed] == [(made[0],)]
        assert made[1].is_file() and made[2].is_file()

    def test_a_link_among_the_backups_is_neither_counted_nor_listed(self, tmp_path: Path) -> None:
        # 壊れると、容量の整理だけがリンクを辿って先の大きさを控えと数え、上限を超えたと見て
        # 本物の古い控えを消す 世代数の整理もリンクを 1 本と数え、本物の控えを詰める
        # （#652 の CodeRabbit の指摘 使い回しと入れ替えと同じ決まりで拾う）
        state = tmp_path / "state"
        made = self._backups(state, "本編.sme", 2)
        shelf = made[0].parent
        elsewhere = tmp_path / "よその大きな物.sme"
        elsewhere.write_bytes(b"x" * 100_000)
        try:
            (shelf / f"29991231-000000-000000-000{SUFFIX}").symlink_to(elsewhere)
            (state / "recovery").mkdir(parents=True, exist_ok=True)
            (state / "recovery" / f"{'0' * 32}.sme").symlink_to(elsewhere)
        except OSError as exc:
            pytest.skip(f"リンクを作れない: {exc}")
        assert state_usage(state) == 2000
        assert plan_trim(10_000, state) == []
        # 一番新しい本物の控えは残し、古い方だけを挙げる（リンクを一番新しい控えと見ない）
        assert [item.paths for item in plan_trim(1, state)] == [(made[0],)]
        assert plan_prune(2, state) == []

    def test_a_shelf_switched_after_planning_is_not_trimmed(self, tmp_path: Path) -> None:
        # 壊れると、計画の後に棚を同じ名前の別の棚へ切り替えられた時、切り替えた先の同じ名前の
        # 控え（そちらの一覧なら残す物）を消す（#652 の CodeRabbit の講評 世代の入れ替えと同じ）
        state = tmp_path / "state"
        made = self._backups(state, "本編.sme", 3)
        plan = plan_trim(1, state)
        assert [item.paths for item in plan] == [(made[0],), (made[1],)]
        shelf = made[0].parent
        shelf.rename(shelf.with_name(shelf.name + "-移した"))
        shelf.mkdir()
        for path in made[:2]:
            path.write_bytes(b"switched")
        failed: list[TrimItem] = []
        assert discard_items(plan, failed=failed) == []
        assert failed == plan
        assert all(path.read_bytes() == b"switched" for path in made[:2])

    def test_a_backup_switched_after_planning_is_not_trimmed(self, tmp_path: Path) -> None:
        # 壊れると、計画の後に同じ名前の別の物へ替えられた控えを消す
        state = tmp_path / "state"
        made = self._backups(state, "本編.sme", 2)
        (item,) = plan_trim(1, state)
        made[0].unlink()
        made[0].write_bytes(b"switched")
        failed: list[TrimItem] = []
        assert discard_items([item], failed=failed) == []
        assert failed == [item]
        assert made[0].read_bytes() == b"switched"

    def test_nothing_confirmed_means_nothing_goes(self, tmp_path: Path) -> None:
        # 確かめていない物を消すと、窓で見せていない控えを失う
        state = tmp_path / "state"
        made = self._backups(state, "本編.sme", 4)
        assert trim_state(1, state, allowed=[]) == []
        assert all(path.is_file() for path in made)


class TestRememberedFolders:
    """退避を書いた置き場を覚える（置き場を変えた後に落ちた作業を見失わない）"""

    def test_they_come_back_newest_first(self, tmp_path: Path) -> None:
        # 覚えた置き場を読み違えると、置き場を変えた後に落ちた作業を復元に出せない
        registry = tmp_path / "既定"
        remember_root(tmp_path / "A", registry)
        remember_root(tmp_path / "B", registry)
        remember_root(tmp_path / "A", registry)
        assert remembered_roots(registry) == [tmp_path / "A", tmp_path / "B"]

    def test_nothing_remembered_is_empty(self, tmp_path: Path) -> None:
        # 覚えが無いときに止まると、起動して復元を尋ねる所で落ちる
        assert remembered_roots(tmp_path) == []

    def test_a_broken_file_is_empty(self, tmp_path: Path) -> None:
        # 読めないからと復元の検索を止めない
        (tmp_path / "places.json").write_text("{壊れている", "utf-8")
        assert remembered_roots(tmp_path) == []

    def test_a_folder_with_work_left_is_not_forgotten(self, tmp_path: Path) -> None:
        # 退避の残る置き場を忘れると、その落ちた作業を二度と復元に出せない
        registry = tmp_path / "既定"
        crashed = RecoverySession(tmp_path / "A")
        crashed.save(Project.create(name="落ちた"), None)
        crash(crashed)
        RecoverySession(tmp_path / "B").close()
        remember_root(tmp_path / "A", registry)
        remember_root(tmp_path / "B", registry)
        remember_root(tmp_path / "C", registry)
        forget_empty_roots([tmp_path / "C"], registry)
        # B は空なので忘れる A は落ちた作業が残っている C は今使っている
        assert remembered_roots(registry) == [tmp_path / "C", tmp_path / "A"]

    def test_a_folder_with_only_backups_left_is_not_forgotten(self, tmp_path: Path) -> None:
        # 置き場を変えても前の控えは移さない 忘れると、その控えへ画面からたどれない
        registry = tmp_path / "既定"
        target = tmp_path / "本編.sme"
        target.write_text("中身", "utf-8")
        backup_before_save(target, tmp_path / "A")
        RecoverySession(tmp_path / "A").close()
        RecoverySession(tmp_path / "B").close()
        remember_root(tmp_path / "A", registry)
        remember_root(tmp_path / "B", registry)
        forget_empty_roots([], registry)
        assert remembered_roots(registry) == [tmp_path / "A"]

    @pytest.mark.parametrize("unreadable", ["backups", "recovery", "folder"])
    def test_a_folder_that_cannot_be_listed_is_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unreadable: str
    ) -> None:
        # 一覧を読めないのを空と見なして忘れると、読めるようになった後も控えと退避を探さない
        registry = tmp_path / "既定"
        target = tmp_path / "本編.sme"
        target.write_text("中身", "utf-8")
        copied = backup_before_save(target, tmp_path / "A")
        assert copied is not None
        RecoverySession(tmp_path / "A").close()
        remember_root(tmp_path / "A", registry)
        blocked = {
            "backups": tmp_path / "A" / "backups",
            "recovery": tmp_path / "A" / "recovery",
            "folder": copied.parent,
        }[unreadable]
        plain = Path.iterdir

        def iterdir(self: Path) -> Iterator[Path]:
            if self == blocked:
                raise PermissionError(f"読めない: {self}")
            return plain(self)

        if unreadable == "recovery":
            # 控えが無ければ recovery だけが手掛かり 読めないのを空と見なすと忘れる
            copied.unlink()
            copied.parent.rmdir()
        monkeypatch.setattr(Path, "iterdir", iterdir)
        forget_empty_roots([], registry)
        monkeypatch.undo()
        assert remembered_roots(registry) == [tmp_path / "A"]


class TestRememberingFromTwoWritersAtOnce:
    """違う設定の窓が同時に覚えても、両方の置き場が残る

    守らないと、後から書いた方が先に覚えた置き場を消し、その置き場で落ちた作業が
    次の起動の復元に出ない
    """

    def test_a_writer_in_between_is_not_lost(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 覚える途中に別の窓が割り込むと片方の置き場が一覧から消え、そこで落ちた作業の
        # 退避が次の起動で探されない
        registry = tmp_path / "既定"
        plain_read = recovery.remembered_roots
        first_read = threading.Event()
        go_on = threading.Event()
        calls = 0

        def slow_read(where: Path | None = None) -> list[Path]:
            # 1 人目だけ、一覧を読んだ所で止まる その間に 2 人目が覚えに来る
            nonlocal calls
            calls += 1
            found = plain_read(where)
            if calls == 1:
                first_read.set()
                go_on.wait(timeout=5)
            return found

        monkeypatch.setattr(recovery, "remembered_roots", slow_read)
        errors: list[BaseException] = []

        def remember(root: Path) -> None:
            try:
                remember_root(root, registry)
            except BaseException as exc:  # 試験の糸の中の失敗を外へ伝える
                errors.append(exc)

        first = threading.Thread(target=remember, args=(tmp_path / "A",))
        first.start()
        assert first_read.wait(timeout=5)
        second = threading.Thread(target=remember, args=(tmp_path / "B",))
        second.start()
        # 錠が無ければ、2 人目はこの間に書き終える 錠があれば 1 人目を待つ
        second.join(timeout=0.3)
        go_on.set()
        first.join(timeout=5)
        second.join(timeout=5)
        assert errors == []
        assert sorted(plain_read(registry)) == [tmp_path / "A", tmp_path / "B"]

    def test_a_held_list_is_reported_not_ignored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 錠を取れないまま黙ると、呼ぶ側が覚え直しを試みず、その置き場を見失う
        registry = tmp_path / "既定"
        registry.mkdir()
        monkeypatch.setattr(recovery, "_PLACES_WAIT", 0.05)
        held = try_hold(registry / "places.lock")
        assert held is not None
        try:
            with pytest.raises(OSError):
                remember_root(tmp_path / "A", registry)
        finally:
            held.release()

    def test_each_writer_uses_its_own_scratch_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 仮のファイルの名前が同じだと、同時に書いた 2 人が互いの書きかけを上書きする
        scratch: list[str] = []
        plain_rename = Folder.rename

        def rename(self: Folder, source: str, target: str, *, replace: bool) -> None:
            if replace:
                scratch.append(source)
            plain_rename(self, source, target, replace=replace)

        monkeypatch.setattr(Folder, "rename", rename)
        remember_root(tmp_path / "A", tmp_path / "既定")
        remember_root(tmp_path / "B", tmp_path / "既定")
        assert len(scratch) == 2 and scratch[0] != scratch[1]


class TestPruningGenerations:
    """世代数で消す控え 見せた数と消える数を一致させる"""

    def _made(self, state: Path, count: int) -> list[Path]:
        target = state.parent / "本編.sme"
        made = []
        for number in range(count):
            target.write_bytes(bytes([number]) * 100)
            copied = backup_before_save(target, state, keep=200)
            assert copied is not None
            made.append(copied)
        return made

    def test_a_save_drops_at_most_what_it_is_told(self, tmp_path: Path) -> None:
        # 保存のたびに超えた分をまとめて消すと、確かめていない控えを黙って失う
        state = tmp_path / "state"
        made = self._made(state, 6)
        target = tmp_path / "本編.sme"
        backup_before_save(target, state, keep=2, most=1)
        assert not made[0].exists()
        assert all(path.is_file() for path in made[1:])

    def test_the_plan_matches_the_count(self, tmp_path: Path) -> None:
        # 見せた一覧と数が違うと、窓で見せたより多くの控えが消える
        state = tmp_path / "state"
        made = self._made(state, 6)
        plan = plan_prune(2, state)
        assert [item.paths for item in plan] == [(path,) for path in made[:4]]
        assert backups_over(2, state) == len(plan)
        assert all(path.is_file() for path in made)

    def test_discarding_the_plan_removes_exactly_it(self, tmp_path: Path) -> None:
        # 一覧の外まで消したり同じ物を 2 度数えたりすると、知らせた数と消えた数が合わない
        state = tmp_path / "state"
        made = self._made(state, 6)
        plan = plan_prune(2, state)
        # 同じ物が 2 つの一覧（世代数と容量）に入っていても 1 度だけ数える
        done = discard_items([*plan, plan[0]])
        assert len(done) == 4
        assert [path.exists() for path in made] == [False] * 4 + [True] * 2

    def test_the_size_plan_leaves_out_what_pruning_frees(self, tmp_path: Path) -> None:
        # 世代数で空く分を知らずに容量の計画を立てると、余計な物まで挙げる
        state = tmp_path / "state"
        made = self._made(state, 6)
        pruned = [path for item in plan_prune(2, state) for path in item.paths]
        assert plan_trim(state_usage(state) - 300, state, already=pruned) == []
        extra = plan_trim(state_usage(state) - 450, state, already=pruned)
        assert [item.paths for item in extra] == [(made[4],)]


def _refuse(monkeypatch: pytest.MonkeyPatch, *blocked: Path) -> None:
    """その場所だけ消せなくする（使っている最中・権限が無い など）"""
    plain = Path.unlink
    keys = {os.path.normcase(str(path)) for path in blocked}

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if os.path.normcase(str(self)) in keys:
            raise PermissionError(f"使用中: {self}")
        plain(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)
    # 控えの世代は棚を開いた手から消す（:func:`recovery.trim_backups`）
    held_unlink = folder_pin.Folder.unlink

    def unlink_held(self: folder_pin.Folder, name: str) -> None:
        if os.path.normcase(str(self.path / name)) in keys:
            raise PermissionError(f"使用中: {self.path / name}")
        held_unlink(self, name)

    monkeypatch.setattr(folder_pin.Folder, "unlink", unlink_held)
    # 数えた時の印と照らして消す所も同じ手から消す（:meth:`folder_pin.Folder.remove_verified`）
    held_remove = folder_pin.Folder.remove_verified

    def remove_held(self: folder_pin.Folder, name: str, mark: tuple[int, int, int, int]) -> bool:
        if os.path.normcase(str(self.path / name)) in keys:
            raise PermissionError(f"使用中: {self.path / name}")
        return held_remove(self, name, mark)

    monkeypatch.setattr(folder_pin.Folder, "remove_verified", remove_held)


class TestAFailureMidwayDoesNotHideWhatWent:
    """途中の 1 件で失敗しても、消せた物を返し、残りも続けて片付ける

    途中で上げると、それまでに消した物が呼ぶ側に伝わらず、本人は消えたことを知らない
    """

    def _made(self, state: Path, count: int) -> list[Path]:
        target = state.parent / "本編.sme"
        made = []
        for number in range(count):
            target.write_bytes(bytes([number]) * 100)
            copied = backup_before_save(target, state, keep=200)
            assert copied is not None
            made.append(copied)
        return made

    def test_trimming_goes_on_past_a_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 途中で止まると、それまでに消した物が知らされず、本人は消えたことを知らない
        state = tmp_path / "state"
        made = self._made(state, 5)
        _refuse(monkeypatch, made[1])
        failed: list[TrimItem] = []
        done = trim_state(1, state, failed=failed)
        assert [item.paths for item in done] == [(made[0],), (made[2],), (made[3],)]
        assert [item.paths for item in failed] == [(made[1],)]
        assert [path.exists() for path in made] == [False, True, False, False, True]

    def test_discarding_goes_on_past_a_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 途中で止まると、確かめた残りが消えずに上限を超えたままになり、消えた物も知らされない
        state = tmp_path / "state"
        made = self._made(state, 4)
        _refuse(monkeypatch, made[0])
        failed: list[TrimItem] = []
        done = discard_items(plan_prune(1, state), failed=failed)
        assert len(done) == 2 and len(failed) == 1
        assert [path.exists() for path in made] == [True, False, False, True]

    def test_tidying_goes_on_past_a_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 途中で止まると、片付けた退避の数が知らされない
        entries = [_offered_orphan(tmp_path, name) for name in ("一", "二", "三")]
        _refuse(monkeypatch, entries[1].path)
        left: list[RecoveryEntry] = []
        later = datetime.now() + timedelta(days=10)
        tidied = tidy_orphans([tmp_path], 1, now=later, failed=left)
        assert sorted(entry.name for entry in tidied) == ["一", "三"]
        assert [entry.name for entry in left] == ["二"]

    def test_discard_keeps_everything_when_the_content_cannot_go(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 中身を消せないのにメモを先に消すと、名前と元の場所が分からない退避が残る
        entry = _offered_orphan(tmp_path, "残る")
        _refuse(monkeypatch, entry.path)
        with pytest.raises(OSError):
            discard(entry)
        assert entry.path.is_file()
        assert (tmp_path / "recovery" / f"{entry.session}.json").is_file()

    def test_discard_does_not_complain_after_the_content_went(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 中身を消せた後にメモを消せなくても、消えたことに変わりはない 上げると
        # 「消せなかった」と伝わり、本人は残っていると思う
        entry = _offered_orphan(tmp_path, "消える")
        _refuse(monkeypatch, tmp_path / "recovery" / f"{entry.session}.json")
        discard(entry)
        assert not entry.path.exists()

    def test_a_rotation_that_cannot_remove_still_reports_the_copy(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 作れた控えを作れなかったことにすると、本人はバックアップが無いと思い込む
        state = tmp_path / "state"
        made = self._made(state, 2)
        _refuse(monkeypatch, made[0])
        stuck: list[Path] = []
        copied = backup_before_save(tmp_path / "本編.sme", state, keep=2, most=1, failed=stuck)
        assert copied is not None and copied.is_file()
        assert made[0].is_file()
        # 消せなかった物を呼ぶ側へ返す 黙ると保存の知らせに出せない
        assert stuck == [made[0]]

    def test_a_note_that_cannot_go_does_not_keep_the_mark(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 中身の無いメモを消せなくても、勧めた印は消しに進む 進まないと印だけが残る
        entry = _offered_orphan(tmp_path, "中身が無い")
        entry.path.unlink()
        folder = tmp_path / "recovery"
        meta = folder / f"{entry.session}.json"
        mark = folder / f"{entry.session}.offered"
        assert mark.is_file()
        _refuse(monkeypatch, meta)
        assert find_orphans(tmp_path) == []
        assert meta.is_file()
        assert not mark.exists()


def _break_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    """控えを写す途中で書けなくなったことにする 途中まで書いてから上げる"""

    def partial(source: Path, held: Folder, name: str, copied: object) -> None:
        with held.create(name, private=True) as writer:
            writer.write(b"half")
        raise OSError("書いている途中でドライブを抜いた")

    monkeypatch.setattr(recovery, "_copy_into", partial)


class TestABrokenCopyLeavesNothingHalfWritten:
    """控えを写す途中で失敗したら、今作った途中の物だけを片付けて上げる"""

    def test_a_new_folder_is_removed(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # 空のフォルダや途中の控えが残ると、〔バックアップのフォルダを開く〕がそちらを開く
        target = tmp_path / "本編.sme"
        target.write_text("中身", "utf-8")
        state = tmp_path / "state"
        _break_copy(monkeypatch)
        with pytest.raises(OSError):
            backup_before_save(target, state)
        assert not backup_folder(target, state).exists()

    def test_older_copies_are_left_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 失敗の片付けで前からある控えまで消すと、戻せる物が無くなる
        target = tmp_path / "本編.sme"
        target.write_text("前の中身", "utf-8")
        state = tmp_path / "state"
        older = backup_before_save(target, state)
        assert older is not None
        _break_copy(monkeypatch)
        with pytest.raises(OSError):
            backup_before_save(target, state)
        assert list(backup_folder(target, state).iterdir()) == [older]
        assert older.read_text("utf-8") == "前の中身"


class TestTheLatestBackupFolder:
    def test_the_newer_one_wins(self, tmp_path: Path) -> None:
        # 古い方の置き場を開くと、本人は最新の控えへたどり着けない
        target = tmp_path / "本編.sme"
        target.write_text("中身", "utf-8")
        first, second = tmp_path / "一", tmp_path / "二"
        backup_before_save(target, first)
        backup_before_save(target, second)
        assert latest_backup_folder(target, [first, second]) == backup_folder(target, second)
        backup_before_save(target, first)
        assert latest_backup_folder(target, [first, second]) == backup_folder(target, first)

    def test_an_empty_folder_or_an_empty_copy_does_not_count(self, tmp_path: Path) -> None:
        # フォルダがあるだけで選ぶと、正しい控えのある方へたどり着けない
        target = tmp_path / "本編.sme"
        target.write_text("中身", "utf-8")
        chosen, default = tmp_path / "選んだ", tmp_path / "既定"
        backup_before_save(target, default)
        hollow = backup_folder(target, chosen)
        hollow.mkdir(parents=True)
        (hollow / "29991231-235959-999999-000.sme").write_bytes(b"")
        assert latest_backup_folder(target, [chosen, default]) == backup_folder(target, default)

    def test_nothing_usable_is_none(self, tmp_path: Path) -> None:
        # 控えが無いのに空のフォルダを開くと、本人は控えがあると勘違いする
        assert latest_backup_folder(tmp_path / "本編.sme", [tmp_path]) is None

    def _freeze(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """時計を止める Windows の粗い時計で、続けて控えると同じ時刻になるのと同じ"""
        frozen = datetime(2026, 10, 11, 12, 0, 0)

        class Stopped(datetime):
            @classmethod
            def now(cls, tz: tzinfo | None = None) -> Stopped:
                del tz
                return cls.fromtimestamp(frozen.timestamp())

        monkeypatch.setattr(recovery, "datetime", Stopped)
        monkeypatch.setattr(recovery, "_last_stamp", None)

    def test_the_later_copy_wins_within_the_same_tick(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 選んだ置き場へ控えた直後に、同じ時刻のうちに既定の置き場へ控え直した 名前の時刻が
        # 同じだと、先に並べた置き場の古い方を開いてしまう
        self._freeze(monkeypatch)
        target = tmp_path / "本編.sme"
        target.write_text("中身", "utf-8")
        chosen, default = tmp_path / "選んだ", tmp_path / "既定"
        backup_before_save(target, chosen)
        backup_before_save(target, default)
        assert latest_backup_folder(target, [chosen, default]) == backup_folder(target, default)

    def test_a_true_tie_opens_the_first_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 別々の起動が同じ時刻に控えた（名前まで同じ）ときは、先に並べた設定の置き場を開く
        self._freeze(monkeypatch)
        target = tmp_path / "本編.sme"
        target.write_text("中身", "utf-8")
        chosen, default = tmp_path / "選んだ", tmp_path / "既定"
        backup_before_save(target, chosen)
        monkeypatch.setattr(recovery, "_last_stamp", None)
        backup_before_save(target, default)
        assert latest_backup_folder(target, [chosen, default]) == backup_folder(target, chosen)


class TestOnlySashimonoShapedFilesAreTouched:
    """置き場に本人の物が紛れていても、Sashimono が付けた名前の形に合わない物は読まず消さない"""

    def test_a_users_note_is_not_taken_for_a_recovery_note(self, tmp_path: Path) -> None:
        # 本人の「重要.json」を退避のメモと取り違えると、対の中身が無いとして消してしまう
        folder = tmp_path / "recovery"
        folder.mkdir()
        (folder / "重要.json").write_text("{}", "utf-8")
        (folder / "メモ.sme").write_text("本人の物", "utf-8")
        assert find_orphans(tmp_path) == []
        assert (folder / "重要.json").is_file()
        assert (folder / "メモ.sme").is_file()

    def test_a_users_files_among_the_backups_are_left_alone(self, tmp_path: Path) -> None:
        # 本人の物を控えとして数えると、世代数や容量の片付けで消してしまう
        state = tmp_path / "state"
        target = tmp_path / "本編.sme"
        for number in range(3):
            target.write_text(str(number), "utf-8")
            backup_before_save(target, state, keep=200)
        folder = backup_folder(target, state)
        users = folder / "大事な版.sme"
        users.write_bytes(b"x" * 5000)
        stranger = state / "backups" / "写真"
        stranger.mkdir()
        (stranger / "20260101-000000-000000-000.sme").write_bytes(b"x" * 5000)
        assert backups_over(1, state) == 2
        assert state_usage(state) < 5000
        discard_items(plan_prune(1, state))
        trim_state(1, state)
        assert users.is_file()
        assert (stranger / "20260101-000000-000000-000.sme").is_file()


class TestCopiesAreWrittenAside:
    """控えは一時の名前へ写し終えてから最後の名前へ置く"""

    def test_a_half_copy_never_gets_a_final_name(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 最後の名前で写している途中に落ちると、名前の新しい壊れた控えが残る
        target = tmp_path / "本編.sme"
        target.write_bytes(b"x" * 1000)

        def short(source: Path, held: Folder, name: str, copied: object) -> None:
            with held.create(name, private=True) as writer:
                writer.write(b"x" * 10)

        monkeypatch.setattr(recovery, "_copy_into", short)
        state = tmp_path / "state"
        with pytest.raises(OSError):
            backup_before_save(target, state)
        assert not backup_folder(target, state).exists()

    def test_broken_copies_do_not_count_as_generations(self, tmp_path: Path) -> None:
        # 名前の新しい空の控えを数えると、世代を詰めるときに古い正常な控えの方が消える
        state = tmp_path / "state"
        target = tmp_path / "本編.sme"
        good = []
        for number in range(3):
            target.write_text(f"中身 {number}", "utf-8")
            copied = backup_before_save(target, state, keep=200)
            assert copied is not None
            good.append(copied)
        broken = backup_folder(target, state) / "29991231-235959-999999-000.sme"
        broken.write_bytes(b"")
        target.write_text("中身 3", "utf-8")
        newest = backup_before_save(target, state, keep=3)
        assert newest is not None
        assert [path.exists() for path in good] == [False, True, True]
        assert newest.is_file()
        # 壊れた控えは数えないが、消しもしない（本人が中を見て判断できる）
        assert broken.is_file()

    def test_a_copy_left_from_a_crash_is_cleared_later(self, tmp_path: Path) -> None:
        # 落ちて残った一時の控えが置き場を食い続けない ほかの窓が今写している物は消さない
        state = tmp_path / "state"
        target = tmp_path / "本編.sme"
        target.write_text("中身", "utf-8")
        folder = backup_folder(target, state)
        folder.mkdir(parents=True)
        old = folder / ".20200101-000000-000000-deadbeef.copying"
        old.write_bytes(b"half")
        fresh_stamp = f"{datetime.now():%Y%m%d-%H%M%S-%f}"
        fresh = folder / f".{fresh_stamp}-cafebabe.copying"
        fresh.write_bytes(b"half")
        backup_before_save(target, state)
        assert not old.exists()
        assert fresh.is_file()
        assert len(list(folder.glob("*.sme"))) == 1


def _place_privately(monkeypatch: pytest.MonkeyPatch) -> None:
    """控えを置く所を、棚の許しを読めず持ち主だけで置いた時の形にする（数字も 0600 にする）"""
    from sashimono.core.io.folder_pin import Placed

    plain = Folder.place_inherited

    def privately(self: Folder, temporary: str, final: str, *args: Any, **kwargs: Any) -> Placed:
        placed = plain(self, temporary, final, *args, **kwargs)
        (self.path / final).chmod(0o600)
        return placed._replace(private=True)

    monkeypatch.setattr(Folder, "place_inherited", privately)


def _shared_target(target: Path) -> None:
    """作品をほかの人も読める数字で作る 控えは作品の数字を写すので、umask が 077 の機械でも、
    前からある控えを共有の読む許しのある物にする（持ち主だけの物と数え分けるため）
    """
    target.write_text("", "utf-8")
    if sys.platform != "win32":
        target.chmod(0o644)


def _generations(target: Path, root: Path) -> list[Path]:
    from sashimono.core.io import recovery

    return sorted(recovery.backup_folder(target, root).glob(f"*{SUFFIX}*"))


def test_a_backup_placed_only_for_the_saver_keeps_the_readable_generations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """持ち主だけで置いた控えは世代に数えず、その保存では読める古い世代を消さない 消すと、戻す人が
    読める最後の世代を、知らせを見て棚を直す前に失う（#654 の CodeRabbit の講評）
    """
    from sashimono.core.io import recovery

    target = tmp_path / "本編.sme"
    root = tmp_path / "state"
    _shared_target(target)
    for number in range(2):
        target.write_text(f"中身 {number}", "utf-8")
        assert recovery.backup_with_shelf(target, root, keep=2) is not None
    readable = _generations(target, root)
    assert len(readable) == 2
    _place_privately(monkeypatch)
    target.write_text("中身 2", "utf-8")
    made = recovery.backup_with_shelf(target, root, keep=2)
    assert made is not None and made.private
    assert set(readable) <= set(_generations(target, root))
    assert len(_generations(target, root)) == 3


@pytest.mark.skipif(sys.platform == "win32", reason="持ち主だけの数字は Linux と macOS の物")
def test_backups_placed_only_for_the_saver_are_kept_to_the_same_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """持ち主だけの控えは、世代の数と同じ数を別に数えて保つ 数えないと、棚の許しを読めない間の
    保存のたびに控えが増え続ける（#654 の CodeRabbit の講評）
    """
    from sashimono.core.io import recovery

    target = tmp_path / "本編.sme"
    root = tmp_path / "state"
    _shared_target(target)
    target.write_text("中身 読める", "utf-8")
    assert recovery.backup_with_shelf(target, root, keep=2) is not None
    readable = _generations(target, root)
    _place_privately(monkeypatch)
    for number in range(4):
        target.write_text(f"中身 {number}", "utf-8")
        assert recovery.backup_with_shelf(target, root, keep=2) is not None
    found = _generations(target, root)
    assert set(readable) <= set(found)
    private = [path for path in found if stat.S_IMODE(path.stat().st_mode) & 0o077 == 0]
    assert len(private) == 2


def test_a_reused_backup_placed_only_for_the_saver_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """同じ中身の控えを使い回す時も、元の作品を読めた人がいたのに持ち主のほかに誰も読めない物なら
    印を返す 返さないと、同じ中身で保存し直した時だけ、戻す人が読めない事を知らせない（#654 の
    CodeRabbit）
    """
    from sashimono.core.io import recovery

    target = tmp_path / "本編.sme"
    _shared_target(target)
    target.write_text("中身", "utf-8")
    first = recovery.backup_with_shelf(target, tmp_path / "state")
    assert first is not None and not first.private
    from sashimono import native

    monkeypatch.setattr(native, "safe_io_readable_by_others", lambda _number: False)
    again = recovery.backup_with_shelf(target, tmp_path / "state", reuse=True)
    assert again is not None and not again.added
    assert again.private


@pytest.mark.skipif(sys.platform == "win32", reason="持ち主だけの数字は Linux と macOS の物")
def test_a_reused_backup_of_a_project_only_the_saver_could_read_is_not_told(
    tmp_path: Path,
) -> None:
    """画面の手の保存（``take``）で控えを使い回す時も、新しく置く時と同じ元の数字で見る 元も控えも
    持ち主だけ（0600）なら、戻す人が読めなくなった訳では無いので印を返さない 元の数字を見ないと、
    知らせが出て、読める古い世代も残る（#654 の CodeRabbit）
    """
    from sashimono.core.io import recovery
    from sashimono.core.io.atomic import CopiedOut, expect_now
    from sashimono.core.io.pre_upgrade import snapshot_of

    target = tmp_path / "本編.sme"
    target.write_text("中身", "utf-8")
    target.chmod(0o600)
    root = tmp_path / "state"
    approved = expect_now(target)

    def take(into: tuple[Folder, str] | None) -> CopiedOut:
        return snapshot_of(target, approved, None, into=into)

    first = recovery.backup_with_shelf(target, root, take=take)
    assert first is not None and first.added and not first.private
    assert stat.S_IMODE(first.path.stat().st_mode) == 0o600
    again = recovery.backup_with_shelf(target, root, take=take, reuse=True)
    assert again is not None and not again.added
    assert not again.private


@pytest.mark.skipif(sys.platform == "win32", reason="umask は Linux と macOS の物")
def test_a_backup_is_placed_under_a_umask_that_drops_the_owner_read(tmp_path: Path) -> None:
    """持ち主の読みを落とす umask（0444）でも控えを置ける 写した一時の物が 0200 のままだと、置く所が
    読むために開き直せず、控えが作れない（#654 の CodeRabbit）
    """
    from sashimono.core.io import recovery

    target = tmp_path / "本編.sme"
    root = tmp_path / "state"
    target.write_text("中身 前", "utf-8")
    # 棚は先に作っておく（umask はフォルダの読みも落とす）
    assert recovery.backup_with_shelf(target, root) is not None
    target.write_text("中身 後", "utf-8")
    old = os.umask(0o444)
    try:
        made = recovery.backup_with_shelf(target, root)
    finally:
        os.umask(old)
    assert made is not None and made.added
    assert made.path.read_text("utf-8") == "中身 後"


def test_a_backup_placed_only_for_the_saver_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """棚の許しを確かめられず持ち主だけで置いた控えは、置けても記録に警告を残し、呼ぶ側へ印を返す
    黙ると、戻す人が保存した人と別の人の時に、読めない控えしか無いと後で分かる（#654 の
    CodeRabbit の講評）
    """
    import logging

    from sashimono.core.io import recovery
    from sashimono.core.io.folder_pin import Placed

    target = tmp_path / "本編.sme"
    target.write_text("中身", "utf-8")
    plain = Folder.place_inherited

    def privately(self: Folder, *args: Any, **kwargs: Any) -> Placed:
        placed = plain(self, *args, **kwargs)
        return placed._replace(private=True)

    monkeypatch.setattr(Folder, "place_inherited", privately)
    with caplog.at_level(logging.WARNING, logger=recovery.__name__):
        made = recovery.backup_with_shelf(target, tmp_path / "state")
    assert made is not None and made.private
    assert any("保存した人だけが読める" in record.getMessage() for record in caplog.records)


def _swap_after_check(monkeypatch: pytest.MonkeyPatch, path: Path, content: bytes) -> list[str]:
    """照らした後・消す前に ``path`` を別の物へ替える（1 度だけ） 通った段の名前を返す

    元の物は隣の ``.退けた`` へ移す 外からは照らしと消しの間へ決まった順で割り込めないので、
    消す所の試験の口（:data:`folder_pin.BETWEEN_CHECK_AND_REMOVE`）で替える
    """
    stages: list[str] = []

    def swap(stage: str) -> None:
        stages.append(stage)
        if stage == "checked" and stages.count("checked") == 1:
            path.rename(path.with_name(path.name + ".退けた"))
            path.write_bytes(content)

    monkeypatch.setattr(folder_pin, "BETWEEN_CHECK_AND_REMOVE", swap)
    return stages


class TestACheckedRemovalKeepsWhatWasSwappedIn:
    """数えた物を消す所は、照らした後に同じ名前へ替えられた物を消さない（#662）

    照らしてから名前で消すと、その間に替えられた別の物（人の物や新しい控え）を消す
    Windows は照らした手で消すので、退けた元の物は消え、替えた物は残る Linux と macOS は
    仮のフォルダへ移してから照らすので、替えた物を元の名前へ戻して何も消さない
    """

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows の DACL の話")
    def test_a_file_that_refuses_reading_attributes_is_still_removed(self, tmp_path: Path) -> None:
        # 壊れると、属性を読む権利だけを断る DACL の控えを、照らして消す手（DELETE と
        # FILE_READ_ATTRIBUTES で開く）が消せず、名前で消していた前より消せない物が増える
        # 親のフォルダを並べられれば NTFS は属性を読むのを許す（#667 の 3 回目の講評 未確認の指摘）
        import subprocess

        target = tmp_path / "控え.sme"
        target.write_bytes(b"old")
        with folder_pin.folder_of(tmp_path) as held:
            mark = held.stat(target.name).mark()
        user = os.environ["USERNAME"]
        denied = subprocess.run(
            ["icacls", str(target), "/deny", f"{user}:(RA)"], capture_output=True, check=False
        )
        if denied.returncode != 0:
            pytest.skip("属性を読む権利を断れない")
        with folder_pin.folder_of(tmp_path) as held:
            assert held.remove_verified(target.name, mark)
        assert not target.exists()

    def _backups(self, state: Path, count: int) -> list[Path]:
        target = state.parent / "本編.sme"
        made = []
        for number in range(count):
            target.write_bytes(bytes([number]) * 100)
            copied = backup_before_save(target, state, keep=200)
            assert copied is not None
            made.append(copied)
        return made

    def test_trimming_generations_keeps_a_swapped_backup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、世代の入れ替え（:func:`recovery.trim_backups`）が照らした後に替えられた物を消す
        state = tmp_path / "state"
        made = self._backups(state, 2)
        stages = _swap_after_check(monkeypatch, made[0], b"swapped")
        failed: list[Path] = []
        recovery.trim_backups(state.parent / "本編.sme", state, keep=1, failed=failed)
        assert "checked" in stages
        assert made[0].read_bytes() == b"swapped"
        assert made[1].read_bytes() == bytes([1]) * 100
        moved = made[0].with_name(made[0].name + ".退けた")
        if sys.platform == "win32":
            assert not moved.exists() and failed == []
        else:
            # 替わった物は消さずに、詰められなかった物として知らせる
            assert moved.exists() and failed == [made[0]]

    def test_discarding_counted_files_keeps_a_swapped_backup(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、容量と世代数の整理（:func:`discard_items` の数えた物）が照らした後に替えられた
        # 物を消す
        state = tmp_path / "state"
        made = self._backups(state, 2)
        (item,) = plan_prune(1, state)
        assert item.paths == (made[0],)
        stages = _swap_after_check(monkeypatch, made[0], b"swapped")
        failed: list[TrimItem] = []
        done = discard_items([item], failed=failed)
        assert "checked" in stages
        assert made[0].read_bytes() == b"swapped"
        if sys.platform == "win32":
            assert done == [item] and failed == []
        else:
            assert done == [] and failed == [item]

    def test_a_checked_backup_goes_as_before(self, tmp_path: Path) -> None:
        # 壊れると、照らして消す所へ移した後に、替わっていない物まで消せなくなる 仮のフォルダも
        # 残さない
        state = tmp_path / "state"
        made = self._backups(state, 3)
        failed: list[Path] = []
        recovery.trim_backups(state.parent / "本編.sme", state, keep=1, failed=failed)
        assert failed == []
        assert [path.exists() for path in made] == [False, False, True]
        assert sorted(path.name for path in made[0].parent.iterdir()) == [made[2].name]

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows は移さずに開いた手で消す")
    def test_a_swapped_backup_that_cannot_go_back_is_left_in_the_shelter(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        # 壊れると、替わった物を元の名前へ戻せない時に消すか、どこにあるかを知らせない
        import logging

        state = tmp_path / "state"
        made = self._backups(state, 2)
        swapped = _swap_after_check(monkeypatch, made[0], b"swapped")
        swap = folder_pin.BETWEEN_CHECK_AND_REMOVE
        assert swap is not None

        def swap_then_fill(stage: str) -> None:
            # 仮のフォルダへ移した後に、元の名前へまた別の物を置く（戻せなくする）
            swap(stage)
            if stage == "sheltered":
                made[0].write_bytes(b"third")

        monkeypatch.setattr(folder_pin, "BETWEEN_CHECK_AND_REMOVE", swap_then_fill)
        failed: list[Path] = []
        with caplog.at_level(logging.WARNING, logger=folder_pin.__name__):
            recovery.trim_backups(state.parent / "本編.sme", state, keep=1, failed=failed)
        assert swapped == ["checked", "sheltered"]
        [left] = failed
        assert left.parent.parent == made[0].parent and left.read_bytes() == b"swapped"
        assert made[0].read_bytes() == b"third"
        assert any(str(left) in record.getMessage() for record in caplog.records)


def _swap_then_fill(monkeypatch: pytest.MonkeyPatch, path: Path, nth: int = 1) -> None:
    """``nth`` 回目の照らしの後に ``path`` を別の物へ替え、仮のフォルダへ移した後に元の名前へ
    また別の物を置く（替わった物を元の名前へ戻せなくする）
    """
    checks: list[str] = []

    def swap(stage: str) -> None:
        if stage == "checked":
            checks.append(stage)
            if len(checks) == nth:
                path.rename(path.with_name(path.name + ".退けた"))
                path.write_bytes(b"swapped")
        elif stage == "sheltered" and len(checks) == nth:
            path.write_bytes(b"third")

    monkeypatch.setattr(folder_pin, "BETWEEN_CHECK_AND_REMOVE", swap)


@pytest.mark.skipif(sys.platform == "win32", reason="Windows は移さずに開いた手で消す")
class TestWhatIsLeftInTheShelterIsReported:
    """整理で元の名前へ戻せずに仮のフォルダへ残した物は、先頭でも付いているファイルでも場所を
    結果へ渡す（#667 の CodeRabbit の指摘） 渡さないと、元の名前から消えた物の場所が記録にしか
    残らず、付いているファイルなら「消した」とだけ知らせる
    """

    def test_a_head_left_in_the_shelter_is_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、中身の控えを仮のフォルダへ残した時に、消せなかった物としか知らせず場所を失う
        state = tmp_path / "state"
        target = tmp_path / "本編.sme"
        made = []
        for number in range(2):
            target.write_bytes(bytes([number]) * 100)
            copied = backup_before_save(target, state, keep=200)
            assert copied is not None
            made.append(copied)
        (item,) = plan_prune(1, state)
        _swap_then_fill(monkeypatch, made[0])
        failed: list[TrimItem] = []
        left: list[Path] = []
        assert discard_items([item], failed=failed, left=left) == []
        assert failed == [item]
        [place] = left
        assert place.parent.parent == made[0].parent and place.read_bytes() == b"swapped"

    def test_a_companion_left_in_the_shelter_is_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、付いているファイルを仮のフォルダへ残した時に黙って「消した」とだけ知らせる
        folder = tmp_path / "recovery"
        folder.mkdir()
        head, companion = folder / "本体.sme", folder / "本体.json"
        head.write_bytes(b"head")
        companion.write_bytes(b"note")
        with folder_pin.folder_of(folder) as held:
            place = held.identity()
            marks = (held.stat(head.name).mark(), held.stat(companion.name).mark())
        item = TrimItem("退避", (head, companion), 8, 0.0, folder=place, marks=marks)
        _swap_then_fill(monkeypatch, companion, nth=2)
        failed: list[TrimItem] = []
        left: list[Path] = []
        assert discard_items([item], failed=failed, left=left) == [item]
        assert failed == [] and not head.exists()
        [kept] = left
        assert kept.read_bytes() == b"swapped" and companion.read_bytes() == b"third"


def _old_shelter(folder: Path, name: str, inside: bytes | None, *, recorded: bool = True) -> Path:
    """照らして消す途中で落ちて残った形の仮のフォルダを作る ``inside`` があれば中に物を置く

    ``recorded`` なら、アプリが移す前に仮のフォルダの横へ書く控え（身元と元の名前）も書く
    控えの無い物はアプリが作った物と分からないので、空でも消さない 古さは控えの無い物だけが
    見るので、どちらも古くしておく
    """
    shelter = folder / name
    shelter.mkdir()
    if inside is not None:
        (shelter / "x").write_bytes(inside)
    old = time.time() - folder_pin.WITHDRAWING_STALE_SECONDS - 60
    os.utime(shelter, (old, old))
    if recorded:
        _record(shelter)
    return shelter


def _record(shelter: Path, identity: tuple[int, int] | None = None) -> Path:
    """仮のフォルダ ``shelter`` の横に、Rust の照らして消す所と同じ形の控えを書く"""
    if identity is None:
        with folder_pin.folder_of(shelter) as opened:
            identity = opened.identity()
    record = shelter.with_name(shelter.name + ".json")
    record.write_bytes(f"{identity[0]} {identity[1]}\n".encode("ascii") + "元の名前.sme".encode())
    return record


def _index(shelter: Path) -> None:
    """起動の時に見に行く索引へ、仮のフォルダのあるフォルダを書く"""
    with folder_pin.folder_of(shelter.parent) as held:
        identity = held.identity()
    note = folder_pin._note_in_index(shelter.parent, identity, shelter.name)
    assert note is not None
    os.close(note)


class TestLeftoverShelters:
    """照らして消す途中で落ちて残った仮のフォルダは、次に同じフォルダで消す時に片付ける（#667）

    空なら消し、中に物があれば（元の名前から消えた物）消さずに場所を知らせる 拾わないと、
    消すと決めた控えや人の物が、探せない名前のまま残り続ける
    """

    def _backups(self, state: Path, count: int) -> list[Path]:
        target = state.parent / "本編.sme"
        made = []
        for number in range(count):
            target.write_bytes(bytes([number]) * 100)
            copied = backup_before_save(target, state, keep=200)
            assert copied is not None
            made.append(copied)
        return made

    def test_trimming_clears_an_empty_one_and_reports_a_full_one(self, tmp_path: Path) -> None:
        # 壊れると、空の残りが溜まり続けるか、中の物を消すか、どこにあるかを知らせない
        state = tmp_path / "state"
        made = self._backups(state, 2)
        shelf = made[0].parent
        empty = _old_shelter(shelf, ".sashimono-1a.withdrawing", None)
        full = _old_shelter(shelf, ".sashimono-2b.withdrawing", b"kept")
        failed: list[Path] = []
        recovery.trim_backups(state.parent / "本編.sme", state, keep=1, failed=failed)
        assert not empty.exists()
        assert (full / "x").read_bytes() == b"kept"
        assert failed == [full]
        assert [path.exists() for path in made] == [False, True]

    def test_a_fresh_one_or_another_name_is_left_alone(self, tmp_path: Path) -> None:
        # 壊れると、ほかの窓が今まさに使っている仮のフォルダや、人のフォルダを消す
        state = tmp_path / "state"
        made = self._backups(state, 2)
        shelf = made[0].parent
        fresh = shelf / ".sashimono-3c.withdrawing"
        fresh.mkdir()
        other = _old_shelter(shelf, ".sashimono-人.withdrawing", None)
        failed: list[Path] = []
        recovery.trim_backups(state.parent / "本編.sme", state, keep=1, failed=failed)
        assert fresh.is_dir() and other.is_dir() and failed == []

    def test_discarding_reports_a_full_one_once(self, tmp_path: Path) -> None:
        # 壊れると、容量と世代数の整理で中の物の場所を知らせないか、1 本ずつ同じ物を知らせる
        state = tmp_path / "state"
        made = self._backups(state, 3)
        full = _old_shelter(made[0].parent, ".sashimono-4d.withdrawing", b"kept")
        left: list[Path] = []
        done = discard_items(plan_prune(1, state), left=left)
        assert len(done) == 2
        assert left == [full] and (full / "x").read_bytes() == b"kept"

    def test_discarding_looks_for_them_once_per_shelf(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、同じ棚の項目の数だけ棚を並べ直し、片付けが項目の数の 2 乗で重くなる
        # （#667 の 2 回目の講評） 消すのは項目ごとに照らす
        state = tmp_path / "state"
        self._backups(state, 4)
        plan = plan_prune(1, state)
        assert len(plan) == 3
        swept: list[Path] = []
        plain = Folder.sweep_withdrawing

        def counted(self: Folder) -> list[Path]:
            swept.append(self.path)
            return plain(self)

        monkeypatch.setattr(Folder, "sweep_withdrawing", counted)
        assert len(discard_items(plan)) == 3
        assert len(swept) == 1

    def test_one_that_was_not_removed_is_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、空の残りを消す所が断った時（排他の改名が使えない Linux と macOS）に、
        # 残りを知らせずに黙る（#667 の 2 回目の講評）
        state = tmp_path / "state"
        made = self._backups(state, 2)
        empty = _old_shelter(made[0].parent, ".sashimono-7a.withdrawing", None)
        monkeypatch.setattr(Folder, "remove_empty", lambda *_: False)
        failed: list[Path] = []
        recovery.trim_backups(state.parent / "本編.sme", state, keep=1, failed=failed)
        assert empty.is_dir() and failed == [empty]

    def test_age_is_taken_from_the_opened_folder(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、名前で見た古さと開いた物が別になりうる 名前で古く見えても、開いた物が
        # 新しければ知らせない（#667 の 2 回目の講評） 古さを見るのは控えの無い物だけなので、
        # 控えの無い中身のある物で確かめる 控えのある物は錠で見分ける（4 回目の講評）
        state = tmp_path / "state"
        made = self._backups(state, 2)
        fresh = made[0].parent / ".sashimono-8b.withdrawing"
        fresh.mkdir()
        (fresh / "x").write_bytes(b"in use")
        plain = Folder.stat

        def aged(self: Folder, name: str) -> NameStatus:
            found = plain(self, name)
            if name == fresh.name:
                return found._replace(mtime_ns=0)
            return found

        monkeypatch.setattr(Folder, "stat", aged)
        failed: list[Path] = []
        recovery.trim_backups(state.parent / "本編.sme", state, keep=1, failed=failed)
        assert fresh.is_dir() and failed == []

    def test_a_name_left_by_removing_an_empty_folder_is_picked_up(self, tmp_path: Path) -> None:
        # 壊れると、空のフォルダを消す所が照らす間の名前（``.emptied``）から戻せずに残した物を
        # 次の整理でも拾わず、中身のある物が知らされないまま隠れる（#667 の 2 回目の講評）
        state = tmp_path / "state"
        made = self._backups(state, 2)
        shelf = made[0].parent
        # 控えは書かれない（照らす間の名前は Rust の側が決める） 空の物は失われた物も無いので
        # 触らない
        empty = _old_shelter(shelf, ".sashimono-9c.emptied", None, recorded=False)
        full = _old_shelter(shelf, ".sashimono-9d.emptied", b"kept", recorded=False)
        failed: list[Path] = []
        recovery.trim_backups(state.parent / "本編.sme", state, keep=1, failed=failed)
        assert empty.is_dir()
        assert failed == [full] and (full / "x").read_bytes() == b"kept"

    def test_an_unrecorded_empty_one_is_not_removed_by_a_chosen_tidy(self, tmp_path: Path) -> None:
        # 壊れると、利用者が一覧で許した項目を消す時に、同じ棚の許していない同じ形の空のフォルダ
        # まで消す 消すのはアプリが控えに書いた物だけ（#667 の 3 回目の講評）
        state = tmp_path / "state"
        made = self._backups(state, 3)
        stranger = _old_shelter(made[0].parent, ".sashimono-4e.withdrawing", None, recorded=False)
        ours = _old_shelter(made[0].parent, ".sashimono-4f.withdrawing", None)
        left: list[Path] = []
        assert len(discard_items(plan_prune(1, state), left=left)) == 2
        assert stranger.is_dir() and not ours.exists() and left == []

    def test_the_place_given_back_by_the_remover_is_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、空のフォルダを照らす名前から元へ戻せなかった時、元の名前に今ある物で残した
        # 場所を決め、別の物が置かれていると残した物と違う場所を知らせる 消す所が返した名前を
        # 知らせる（#667 の 3 回目の講評）
        state = tmp_path / "state"
        made = self._backups(state, 2)
        shelf = made[0].parent
        empty = _old_shelter(shelf, ".sashimono-5a.withdrawing", None)

        def stranded(*_: object) -> tuple[bool, str | None]:
            return False, ".sashimono-5b.emptied"

        monkeypatch.setattr(native, "safe_io_remove_empty_folder", stranded)
        failed: list[Path] = []
        recovery.trim_backups(state.parent / "本編.sme", state, keep=1, failed=failed)
        assert empty.is_dir() and failed == [shelf / ".sashimono-5b.emptied"]
        # 控えは残した名前へ書き換える 元の名前のままだと、次の片付けで仮のフォルダが無いと
        # 見て控えを消し、残した物を探す手掛かりが無くなる（#667 の 4 回目の講評）
        assert not (shelf / ".sashimono-5a.withdrawing.json").exists()
        moved = (shelf / ".sashimono-5b.emptied.json").read_bytes()
        assert moved.endswith("\n元の名前.sme".encode())


class TestRecordedWithdrawals:
    """照らして消す途中の控えと索引（#667 の 3 回目と 4 回目の講評）

    控えは仮のフォルダの横（同じ置き場の中）に置き、仮のフォルダ自身の身元と元の名前を持つ
    索引は起動の時にどのフォルダを見に行くかだけを覚える 移した直後に落ちると、そのフォルダに
    消す候補が無い限り片付けが起きず、元の名前から外れた物がずっと知らされない
    """

    def test_a_folder_with_nothing_to_tidy_is_still_looked_at(self, tmp_path: Path) -> None:
        # 壊れると、消す候補の無いフォルダに残った物を、起動しても知らせない
        folder = tmp_path / "作品のフォルダ"
        folder.mkdir()
        full = _old_shelter(folder, ".sashimono-6a.withdrawing", b"kept")
        empty = _old_shelter(folder, ".sashimono-6b.withdrawing", None)
        _index(full)
        _index(empty)
        assert folder_pin.sweep_recorded_withdrawals() == [full]
        assert not empty.exists() and (full / "x").read_bytes() == b"kept"
        assert not (folder / ".sashimono-6b.withdrawing.json").exists()
        # 中身のある物の控えと索引は、片付くまで残す（次の起動でもう 1 度知らせる）
        assert folder_pin.sweep_recorded_withdrawals() == [full]

    def test_an_index_whose_folder_is_gone_is_forgotten(self, tmp_path: Path) -> None:
        # 壊れると、無くなったフォルダの索引を起動のたびに探し続ける
        folder = tmp_path / "消えるフォルダ"
        folder.mkdir()
        _index(_old_shelter(folder, ".sashimono-7c.withdrawing", None))
        shutil.rmtree(folder)
        assert folder_pin.sweep_recorded_withdrawals() == []
        assert list(folder_pin.withdrawal_index().iterdir()) == []

    def test_an_index_whose_folder_cannot_be_opened_now_is_kept(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、1 度開けなかっただけで索引を消し、権限が戻っても残った物を知らせない
        # （#667 の 4 回目の講評）
        folder = tmp_path / "作品のフォルダ"
        folder.mkdir()
        full = _old_shelter(folder, ".sashimono-7e.withdrawing", b"kept")
        _index(full)
        plain = folder_pin.folder_of

        @contextlib.contextmanager
        def refused(path: Path, *, steady: bool = False) -> Iterator[Folder]:
            raise PermissionError(13, "今は開けない", str(path))
            yield  # pragma: no cover

        monkeypatch.setattr(folder_pin, "folder_of", refused)
        assert folder_pin.sweep_recorded_withdrawals() == []
        monkeypatch.setattr(folder_pin, "folder_of", plain)
        assert folder_pin.sweep_recorded_withdrawals() == [full]

    def test_a_record_whose_shelter_was_swapped_leaves_the_folder(self, tmp_path: Path) -> None:
        # 壊れると、控えを残したまま同じ名前の古い空のフォルダへ差し替えられた時に、アプリが
        # 作っていないそのフォルダを消す 控えは仮のフォルダ自身の身元と照らす（4 回目の講評）
        folder = tmp_path / "共有のフォルダ"
        folder.mkdir()
        other = _old_shelter(folder, ".sashimono-8a.withdrawing", None, recorded=False)
        record = _record(other, identity=(1, 2))
        with folder_pin.folder_of(folder) as held:
            assert held.sweep_withdrawing() == []
        assert other.is_dir() and not record.exists()

    def test_the_index_keeps_a_name_that_is_not_utf8(self) -> None:
        # 壊れると、UTF-8 で読めないバイトを含むフォルダの名前で索引を書く途中に
        # UnicodeEncodeError で止まる（OSError ではないので取り消しの失敗の扱いにも入らない）
        # サロゲートのまま書いて同じ名前へ戻す（#667 の 4 回目の講評）
        odd = Path("bad-\udcff")
        note = folder_pin._note_in_index(odd, (1, 2), ".sashimono-9a.withdrawing")
        assert note is not None
        os.close(note)
        [indexed] = folder_pin._indexed()
        assert indexed.folder == odd

    @pytest.mark.skipif(sys.platform == "win32", reason="控えは Linux と macOS だけが書く")
    def test_a_record_held_by_a_running_withdrawal_is_left_alone(self, tmp_path: Path) -> None:
        # 壊れると、止まっているだけで進行中の処理の控えを、経過時間だけで消す 錠で見分ける
        # （#667 の 4 回目の講評）
        if sys.platform == "win32":  # 型の検査に flock の無い OS を外したと分からせる
            pytest.skip("控えは Linux と macOS だけが書く")
        import fcntl

        folder = tmp_path / "作品のフォルダ"
        folder.mkdir()
        shelter = _old_shelter(folder, ".sashimono-9b.withdrawing", None)
        record = shelter.with_name(shelter.name + ".json")
        with record.open("rb") as held_by_other:
            fcntl.flock(held_by_other.fileno(), fcntl.LOCK_EX)
            with folder_pin.folder_of(folder) as held:
                assert held.sweep_withdrawing() == []
            assert shelter.is_dir() and record.exists()
        with folder_pin.folder_of(folder) as held:
            assert held.sweep_withdrawing() == []
        assert not shelter.exists() and not record.exists()

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows は移さずに開いた手で消す")
    def test_the_record_is_written_beside_before_moving_and_dropped_after(
        self, tmp_path: Path
    ) -> None:
        # 壊れると、移した直後に落ちた時に、どの名前をどこへ移したかの控えが無い 控えは置き場の
        # 中に置き、利用者の状態の置き場に頼らない（4 回目の講評）
        folder = tmp_path / "作品のフォルダ"
        folder.mkdir()
        (folder / "写し.sme").write_bytes(b"copy")
        seen: list[tuple[list[str], bytes]] = []

        def look(stage: str) -> None:
            if stage == "sheltered":
                [record] = [path for path in folder.iterdir() if path.name.endswith(".json")]
                seen.append(([path.name for path in folder.iterdir()], record.read_bytes()))

        with folder_pin.folder_of(folder) as held:
            mark = held.stat("写し.sme").mark()
            old = folder_pin.BETWEEN_CHECK_AND_REMOVE
            folder_pin.BETWEEN_CHECK_AND_REMOVE = look
            try:
                assert held.remove_verified("写し.sme", mark)
            finally:
                folder_pin.BETWEEN_CHECK_AND_REMOVE = old
        [(names, body)] = seen
        assert body.endswith("\n写し.sme".encode())
        assert sorted(names)[0].endswith(".withdrawing")
        assert list(folder.iterdir()) == []
        assert list(folder_pin.withdrawal_index().iterdir()) == []

    @pytest.mark.skipif(sys.platform == "win32", reason="Windows は移さずに開いた手で消す")
    def test_a_withdrawal_goes_on_when_the_index_cannot_be_written(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、状態の置き場が読み取り専用や満杯なだけで、写しの取り消しや整理が止まる
        # （#667 の 4 回目の講評）
        folder = tmp_path / "作品のフォルダ"
        folder.mkdir()
        (folder / "写し.sme").write_bytes(b"copy")
        blocked = tmp_path / "書けない置き場"
        blocked.write_bytes(b"")
        monkeypatch.setattr(folder_pin, "withdrawal_index", lambda: blocked / "withdrawing")
        with folder_pin.folder_of(folder) as held:
            assert held.remove_verified("写し.sme", held.stat("写し.sme").mark())
        assert list(folder.iterdir()) == []

    def test_a_half_written_record_is_cleared_unless_being_written(self, tmp_path: Path) -> None:
        # 壊れると、書く途中で落ちた控えの一時の名前（.json.part）が残り続けるか、書いている
        # 途中の物を消す 錠を取れた物だけを消す（#667 の 4 回目の講評の後）
        if sys.platform == "win32":  # 型の検査に flock の無い OS を外したと分からせる
            pytest.skip("控えは Linux と macOS だけが書く")
        import fcntl

        folder = tmp_path / "作品のフォルダ"
        folder.mkdir()
        writing = folder / ".sashimono-aa.withdrawing.json.part"
        writing.write_bytes(b"1 2\n")
        left_over = folder / ".sashimono-ab.withdrawing.json.part"
        left_over.write_bytes(b"1 2\n")
        stranger = folder / "人の物.json.part"
        stranger.write_bytes(b"")
        with writing.open("rb") as held_by_writer:
            fcntl.flock(held_by_writer.fileno(), fcntl.LOCK_EX)
            with folder_pin.folder_of(folder) as held:
                assert held.sweep_withdrawing() == []
            assert writing.exists() and not left_over.exists() and stranger.exists()
        with folder_pin.folder_of(folder) as held:
            assert held.sweep_withdrawing() == []
        assert not writing.exists()
