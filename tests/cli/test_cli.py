"""画面を出さない CLI（#505）

端末やバッチから作品を作り、素材を読み、操作を 1 つ動かして書く そのどこで失敗しても、
元の作品を失わないことと、結果の JSON と終了コードで何が起きたかを見分けられることを見る
画面（MainWindow）で開いた結果と同じになるかは ``test_cli_gui.py`` が見る
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import sashimono
from sashimono import app
from sashimono.ai.contract import Gate
from sashimono.ai.operations import REGISTRY
from sashimono.cli import commands
from sashimono.cli import host as host_module
from sashimono.cli.commands import Context, Exit, Outcome, execute, main, refusal_for
from sashimono.cli.host import HEADLESS_REFUSAL
from sashimono.core.io import atomic, folder_pin, locks, pre_upgrade, serialize
from sashimono.core.io.locks import hold_new
from sashimono.core.io.recovery import project_presence_dir
from sashimono.core.io.serialize import load_project, save_project
from sashimono.core.model import Author, Note
from sashimono.core.timebase import FrameRate
from sashimono.engine.cache.store import CacheStore
from sashimono.engine.decode import probe_media
from tests.media_fixtures import make_silent_gap
from tests.way_back import kept_or_left

SOURCE = Path(sashimono.__file__).resolve().parents[1]

Run = Callable[..., Outcome]


@pytest.fixture
def cli(tmp_path: Path) -> Run:
    """CLI を同じプロセスで 1 回走らせる 波形の控えは試験ごとの置き場へ書く"""
    context = Context(cache=CacheStore(tmp_path / "cache"))

    def run(*argv: str | Path) -> Outcome:
        outcome, _ = execute([str(entry) for entry in argv], context)
        return outcome

    return run


@pytest.fixture
def work(tmp_path: Path) -> Path:
    folder = tmp_path / "作業"
    folder.mkdir()
    return folder


@pytest.fixture
def gap(media_dir: Path) -> Path:
    """前後に音があり真ん中が 2 秒無音の 6 秒の WAV 無音カットの相手"""
    return make_silent_gap(media_dir, "cli_gap.wav")


def _link_or_skip(link: Path, target: str) -> None:
    """``link`` を ``target`` へのシンボリックリンクにする 作れない所（Windows の権限）では飛ばす"""
    try:
        link.symlink_to(target)
    except OSError as exc:
        pytest.skip(f"シンボリックリンクを作れない: {exc}")


@pytest.fixture
def made(cli: Run, work: Path) -> Path:
    """CLI で作った空の作品"""
    path = work / "作品.sme"
    assert cli("new", path).status == "ok"
    return path


@pytest.fixture
def with_gap(cli: Run, made: Path, gap: Path) -> Path:
    """無音のある音を 1 本置いた作品"""
    outcome = cli("import", made, gap, "--overwrite")
    assert outcome.status == "ok", outcome.message
    return made


def _media_id(cli: Run, path: Path) -> str:
    outcome = cli("info", path)
    assert outcome.status == "ok", outcome.message
    assert isinstance(outcome.value, dict)
    rows = outcome.value["media"]["media"]
    return str(rows[0]["media_id"])


def _scraps(folder: Path) -> list[str]:
    """書きかけと退けた物 失敗した後に残っていれば片付け損ね"""
    return sorted(
        entry.name
        for entry in folder.iterdir()
        if entry.name.endswith((atomic.WRITING_SUFFIX, atomic.ASIDE_SUFFIX))
    )


def _kept(folder: Path) -> list[Path]:
    """上書きの前に残した作品（名前.before-時刻.sme）"""
    return sorted(folder.glob("*.before-*.sme"))


class TestTheCoreAlone:
    def test_the_core_makes_saves_and_reads_a_project_without_qt(self, tmp_path: Path) -> None:
        """コアの作成・コマンド・保存・読み込みが Qt を読まずに動くか（#505 の最初の一歩）

        コアが Qt を読むようになると、CLI は画面の部品を読まないと作品を 1 つも作れなくなる
        別のプロセスで見る（この試験のプロセスは conftest がもう Qt を読んでいる）
        """
        script = (
            "import sys\n"
            "from pathlib import Path\n"
            "from sashimono.core.commands import AddTrack, Document\n"
            "from sashimono.core.io.serialize import load_project, save_project\n"
            "from sashimono.core.model import Project, Track, TrackKind\n"
            "document = Document(Project.create())\n"
            "document.execute(AddTrack(Track(TrackKind.VIDEO, 'V1')))\n"
            "path = Path(sys.argv[1])\n"
            "save_project(document.project, path)\n"
            "assert len(load_project(path).timeline.tracks) == 1\n"
            "print(sorted(m for m in sys.modules if m.startswith(('PySide6', 'shiboken6'))))\n"
        )
        result = _python(["-c", script, str(tmp_path / "コア.sme")], tmp_path)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "[]"

    def test_the_cli_entry_does_not_read_qt_until_a_command_runs(self, tmp_path: Path) -> None:
        """アプリの入口が ``--cli`` で読む所（sashimono.cli）が軽いままか

        重い部品（操作の一覧と Qt）まで読むと、アプリの入口の試験が守っている「一番上で Qt を
        読まない」が CLI の道から崩れる
        """
        script = (
            "import sys\nimport sashimono.cli\n"
            "print(sorted(m for m in sys.modules if m.startswith(('PySide6', 'sashimono.ai'))))\n"
        )
        result = _python(["-c", script], tmp_path)
        assert result.returncode == 0, result.stderr
        assert result.stdout.strip() == "[]"


class TestNew:
    def test_a_new_project_is_written(self, cli: Run, work: Path) -> None:
        # 作ったと答えて何も書いていないと、続く import が「開けない」で止まる
        path = work / "新しい.sme"
        outcome = cli("new", path, "--width", "1280", "--height", "720", "--fps", "29.97")
        assert outcome.status == "ok", outcome.message
        assert outcome.exit is Exit.OK
        project = load_project(path)
        assert (project.settings.width, project.settings.height) == (1280, 720)
        assert project.settings.frame_rate == FrameRate(30000, 1001)
        assert outcome.project is not None and outcome.project["written"] is True

    def test_an_existing_file_is_not_overwritten(self, cli: Run, made: Path) -> None:
        # 既定で上書きすると、同じ名前で new を打っただけで作業した作品が空になる
        before = made.read_bytes()
        outcome = cli("new", made)
        assert outcome.status == "refused"
        assert outcome.exit is Exit.REFUSED
        assert "--overwrite" in outcome.message
        assert made.read_bytes() == before
        assert _kept(made.parent) == []

    def test_overwriting_keeps_the_previous_project_beside(self, cli: Run, made: Path) -> None:
        # 上書きを許しても前の作品は消さない 消すと打ち間違いの 1 回で作業を失う
        before = made.read_bytes()
        outcome = cli("new", made, "--overwrite", "--width", "640", "--height", "480")
        assert outcome.status == "ok", outcome.message
        kept = _kept(made.parent)
        assert len(kept) == 1
        assert kept[0].read_bytes() == before
        assert outcome.project is not None and outcome.project["kept"] == str(kept[0])

    def test_an_overwrite_that_could_not_sync_the_folder_is_still_a_success(
        self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、置けたのにフォルダを書き切れないだけで失敗を返し、同じ指示をやり直した時に
        # もう編集した作品を読んで同じ編集を重ねる（#666 の CodeRabbit）
        from sashimono.core.io.folder_pin import Folder

        def refuse(_self: Folder) -> None:
            raise OSError(5, "書き切れない")

        monkeypatch.setattr(Folder, "sync", refuse)
        outcome = cli("new", made, "--overwrite", "--width", "640", "--height", "480")
        assert outcome.status == "ok", outcome.message
        assert outcome.project is not None and outcome.project["written"] is True
        assert "書き切れない" in str(outcome.project["unsynced"])
        assert load_project(made).settings.width == 640

    def test_overwriting_an_older_project_stops_without_the_copy(
        self, cli: Run, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 古い形式の作品を上書きするときは、前の版で開ける写しを本体を置く前に取る（画面と AI の
        # 保存と同じ） 取れないのに上書きを済ませると、前の版へ戻した人が開ける写しが残らない
        # （#652 の CodeRabbit の指摘 #650 と同じ）
        path = work / "古い.sme"
        old_format = json.dumps({"format": "sashimono-project"})
        path.write_text(old_format, encoding="utf-8")

        def cannot_place(*_args: object, **_options: object) -> None:
            # 名前が長い失敗（ENAMETOOLONG）は短い別名へ切り替えるので、空きが無い失敗で断らせる
            raise OSError(errno.ENOSPC, "空きが無い")

        # 差し替えは失敗させる所だけ戻す ``undo()`` で戻すと、試験の置き場へ向けた APPDATA などの
        # 差し替えまで戻り、続く保存が開発機の本物の退避の覚えを書き換える
        isolated = {name: os.environ.get(name) for name in ("APPDATA", "LOCALAPPDATA")}
        with monkeypatch.context() as failing:
            failing.setattr(pre_upgrade, "copy_atomic", cannot_place)
            outcome = cli("new", path, "--overwrite")
        assert outcome.status != "ok"
        assert "前の版で開ける写し" in outcome.message
        assert path.read_text(encoding="utf-8") == old_format
        assert {name: os.environ.get(name) for name in isolated} == isolated
        outcome = cli("new", path, "--overwrite")
        assert outcome.status == "ok", outcome.message
        copy = path.with_name(path.name + serialize.PRE_UPGRADE_SUFFIX)
        assert copy.read_text(encoding="utf-8") == old_format

    def test_overwriting_a_link_replaces_the_link_and_keeps_the_copy(
        self, cli: Run, work: Path
    ) -> None:
        # リンクへの new --overwrite はリンクそのものを置き換える（指す先は触らない） 前の版で
        # 開ける写しを取る所がリンクを辿らずに開くと、そこで断られて上書きできない
        real = work / "本物.sme"
        old_format = json.dumps({"format": "sashimono-project"})
        real.write_text(old_format, encoding="utf-8")
        link = work / "作品.sme"
        try:
            link.symlink_to(real)
        except OSError:
            pytest.skip("この機械ではリンクを作れない")
        outcome = cli("new", link, "--overwrite")
        assert outcome.status == "ok", outcome.message
        assert not link.is_symlink()
        assert real.read_text(encoding="utf-8") == old_format
        copy = link.with_name(link.name + serialize.PRE_UPGRADE_SUFFIX)
        assert copy.read_text(encoding="utf-8") == old_format

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX の権限の話")
    def test_a_copy_of_a_project_linked_from_elsewhere_is_only_for_the_owner(
        self, cli: Run, work: Path, tmp_path: Path
    ) -> None:
        # 指す先が別のフォルダなら、そのフォルダの権限はリンクの隣の写しに効かない 元の権限の
        # まま置くと、元のフォルダを通れなかった人が写しを読める 持ち主だけに絞る
        elsewhere = tmp_path / "別の所"
        elsewhere.mkdir()
        real = elsewhere / "本物.sme"
        real.write_bytes(json.dumps({"format": "sashimono-project", "version": 9}).encode())
        real.chmod(0o644)
        link = work / "リンク.sme"
        # POSIX でも試験のファイルシステムがリンクを断ることがある そこでは理由を出して飛ばす
        _link_or_skip(link, str(real))
        outcome = cli("new", link, "--overwrite")
        assert outcome.status == "ok", outcome.message
        copy = link.with_name(link.name + serialize.PRE_UPGRADE_SUFFIX)
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600

    def test_overwriting_a_link_to_nothing_replaces_the_link(self, cli: Run, work: Path) -> None:
        """行き先の無いリンクへ --overwrite で明示して上書きする時は、前のように通す

        守る中身が無いので写しは要らない 読めない（権限が無い など）のと同じに扱うと、行き先の
        無いリンクへの上書きがどれも断られる
        """
        link = work / "作品.sme"
        try:
            link.symlink_to(work / "無い.sme")
        except OSError:
            pytest.skip("この機械ではリンクを作れない")
        outcome = cli("new", link, "--overwrite")
        assert outcome.status == "ok", outcome.message
        assert not link.is_symlink()
        assert json.loads(link.read_text(encoding="utf-8"))["version"] == serialize.FORMAT_VERSION
        assert not (work / "無い.sme").exists()

    def test_overwriting_without_raising_the_version_needs_no_scratch_space(
        self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """版を上げない上書きは、使い捨ての所へ作品を写さない

        先に写すと、使い捨ての所に空きが無いだけで、写しの要らない保存まで止まる
        """

        def full(*_args: object, **_options: object) -> object:
            raise OSError(28, "空きが無い")

        with monkeypatch.context() as failing:
            failing.setattr("sashimono.core.io.pre_upgrade.tempfile.TemporaryDirectory", full)
            outcome = cli("new", made, "--overwrite", "--width", "640", "--height", "480")
        assert outcome.status == "ok", outcome.message
        assert load_project(made).settings.width == 640

    def test_raising_eleven_to_twelve_keeps_the_copy(self, cli: Run, made: Path) -> None:
        # 11 の作品に雨を足して 12 で上書きする時も、11 を読む版で開ける写しを残す 壊れると、
        # 一番低い版（11）とだけ比べて写しを取らず、11 を読む版へ戻した人が開けない
        # （#652 の CodeRabbit の指摘）
        eleven = made.read_text(encoding="utf-8")
        assert json.loads(eleven)["version"] == serialize.FORMAT_VERSION
        arguments = json.dumps({"kind": "rain"})
        outcome = cli("run", made, "add_scenery", "--args", arguments, "--overwrite")
        assert outcome.status == "ok", outcome.message
        assert json.loads(made.read_text(encoding="utf-8"))["version"] == 12
        copy = made.with_name(made.name + serialize.PRE_UPGRADE_SUFFIX)
        assert copy.read_text(encoding="utf-8") == eleven

    def test_the_result_tells_where_a_copy_under_a_new_name_is(self, cli: Run, made: Path) -> None:
        """別の中身の .bak があり新しい名前へ写しを置いたら、成功の結果にその場所を入れる

        黙ると、人は古い .bak を今回の写しと取り違える（#652 の CodeRabbit の指摘）
        """
        eleven = made.read_text(encoding="utf-8")
        bak = made.with_name(made.name + serialize.PRE_UPGRADE_SUFFIX)
        bak.write_text("前の写し", encoding="utf-8")
        arguments = json.dumps({"kind": "rain"})
        outcome = cli("run", made, "add_scenery", "--args", arguments, "--overwrite")
        assert outcome.status == "ok", outcome.message
        assert outcome.project is not None
        placed = outcome.project.get("pre_upgrade_copy")
        assert isinstance(placed, str) and Path(placed) != bak
        assert Path(placed).read_text(encoding="utf-8") == eleven
        assert bak.read_text(encoding="utf-8") == "前の写し"

    def test_a_copy_is_withdrawn_when_the_save_is_refused_by_the_check(
        self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """本体の確かめ（許した後に書く先が替わった）で断ったら、この保存で作った写しを取り消す

        残すと、許した後に替わった書く先の隣に前の版の中身が残る 前は写しを作らずに断っていた
        （#652 の CodeRabbit の講評）
        """

        def refused(*_args: object, **_options: object) -> None:
            raise atomic.TargetChangedError("試験: 書く先が替わった")

        eleven = made.read_text(encoding="utf-8")
        copy = made.with_name(made.name + serialize.PRE_UPGRADE_SUFFIX)
        arguments = json.dumps({"kind": "rain"})
        with monkeypatch.context() as failing:
            failing.setattr(commands, "save_project", refused)
            outcome = cli("run", made, "add_scenery", "--args", arguments, "--overwrite")
        assert outcome.status != "ok"
        assert not copy.exists()
        assert str(copy) not in outcome.message
        assert made.read_text(encoding="utf-8") == eleven

    def test_a_copy_that_stayed_is_named_beside_an_old_leftover(
        self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """前に照らして消す途中で落ちて残った物があっても、取り消せずに元の名前へ残った今回の写しの
        場所を断りの文に出す 壊れると、残りの場所だけを出して写しの案内を抑え、前の版で開ける写し
        がどこにあるかが分からない（#667 の CodeRabbit の 2 回目の講評）
        """
        copy = made.with_name(made.name + serialize.PRE_UPGRADE_SUFFIX)

        def refused(*_args: object, **_options: object) -> None:
            raise atomic.TargetChangedError("試験: 書く先が替わった")

        def unremovable(*_args: object) -> bool:
            # 消せない（置き場の権限など） 写しは元の名前に残る
            raise PermissionError(13, "消せない")

        monkeypatch.setattr(folder_pin.Folder, "remove_verified", unremovable)
        shelter = made.parent / ".sashimono-5e.withdrawing"
        shelter.mkdir()
        (shelter / "x").write_bytes(b"kept")
        old = time.time() - folder_pin.WITHDRAWING_STALE_SECONDS - 60
        os.utime(shelter, (old, old))
        arguments = json.dumps({"kind": "rain"})
        with monkeypatch.context() as failing:
            failing.setattr(commands, "save_project", refused)
            outcome = cli("run", made, "add_scenery", "--args", arguments, "--overwrite")
        assert outcome.status != "ok"
        assert copy.exists()
        assert str(copy) in outcome.message
        assert str(shelter) in outcome.message

    def test_places_that_are_not_known_are_told_as_unknown(
        self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """残した場所と前の残りの場所が分からない時（親を改名され、今の場所も取れない）は、古い
        道を書かずに名前と「場所が分からない」を書く 壊れると、相対の道をそのまま出して何も無い
        場所に見せるか、分からない事が伝わらない（#667 の 10 回目の講評）
        """

        def refused(*_args: object, **_options: object) -> None:
            raise atomic.TargetChangedError("試験: 書く先が替わった")

        def unknown(*_args: object) -> tuple[bool, str | None]:
            return False, ".sashimono-7a.withdrawing/x"

        def unknown_leftovers(_self: folder_pin.Folder) -> list[Path]:
            return [Path(".sashimono-7c.withdrawing")]

        monkeypatch.setattr(sashimono.native, "safe_io_remove_verified", unknown)
        monkeypatch.setattr(folder_pin.Folder, "find_leftovers", unknown_leftovers)
        arguments = json.dumps({"kind": "rain"})
        with monkeypatch.context() as failing:
            failing.setattr(commands, "save_project", refused)
            outcome = cli("run", made, "add_scenery", "--args", arguments, "--overwrite")
        assert outcome.status != "ok"
        assert outcome.message.count("場所が分からない") == 2
        assert ".sashimono-7a.withdrawing" in outcome.message
        assert ".sashimono-7c.withdrawing" in outcome.message
        assert str(made.parent / ".sashimono-7a.withdrawing") not in outcome.message

    def test_something_put_on_the_copy_name_is_not_called_the_copy(
        self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch, blocked: bool
    ) -> None:
        """取り消す間に写しの名前へ別の物が置かれたら、その物を前の版で開ける写しと案内しない

        Windows は照らした手で改名された写しを消し、Linux と macOS は別の物を元の名前へ戻す
        どちらでも名前に今あるのは写しではない 壊れると、名前があるかだけで別の物を写しと言う
        （#667 の CodeRabbit の 3 回目の講評）
        """
        copy = made.with_name(made.name + serialize.PRE_UPGRADE_SUFFIX)

        def refused(*_args: object, **_options: object) -> None:
            raise atomic.TargetChangedError("試験: 書く先が替わった")

        def swap(stage: str) -> None:
            if stage == "checked":
                copy.rename(copy.with_name(copy.name + ".退けた"))
                copy.write_text("人の物", encoding="utf-8")

        monkeypatch.setattr(folder_pin, "BETWEEN_CHECK_AND_REMOVE", swap)
        arguments = json.dumps({"kind": "rain"})
        with monkeypatch.context() as failing:
            failing.setattr(commands, "save_project", refused)
            outcome = cli("run", made, "add_scenery", "--args", arguments, "--overwrite")
        assert outcome.status != "ok"
        # 戻せない置き場では、元の名前から外れて仮のフォルダに残り、その場所を知らせる
        left = list(made.parent.glob(".sashimono-*.withdrawing/x"))
        place = kept_or_left(
            copy, left, lambda found: found.read_text(encoding="utf-8") == "人の物", blocked=blocked
        )
        if place is not None:
            assert str(place) in outcome.message
        assert "前の版で開ける写しは" not in outcome.message

    def test_the_copy_is_placed_only_in_the_approved_folder(
        self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """読んだ後に書く先の親を替えられたら、前の版で開ける写しを替えた先のフォルダへ置かない

        CLI が許した時のフォルダの身元を落として作り直すと、写しだけを許していないフォルダへ置く
        （#652 の CodeRabbit の講評）
        """

        folder = made.parent
        moved = folder.with_name(folder.name + "-移した")
        real = serialize.checked_older_format

        def swap_after_reading(snapshot: Path, writing: int) -> bool:
            older = real(snapshot, writing)
            try:
                folder.rename(moved)
            except OSError as exc:
                pytest.skip(f"開いている間はフォルダを移せない: {exc}")
            folder.mkdir()
            return older

        arguments = json.dumps({"kind": "rain"})
        with monkeypatch.context() as patched:
            patched.setattr(pre_upgrade, "checked_older_format", swap_after_reading)
            outcome = cli("run", made, "add_scenery", "--args", arguments, "--overwrite")
        assert outcome.status != "ok"
        assert not any(path.name.startswith(made.name + ".") for path in folder.iterdir())

    def test_a_refused_save_tells_where_the_copy_is(
        self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """本体の保存が断られても、置いた前の版で開ける写しは残し、断りの文に場所を出す

        黙ると、断られるたびに人の知らない写しが隣に増えたように見え、どれが前の版で開ける物かも
        分からない（画面と AI の保存は PR #638 から知らせている）
        """
        from sashimono.cli import commands

        def refused(*_args: object, **_options: object) -> None:
            raise OSError(28, "空きが無い")

        eleven = made.read_text(encoding="utf-8")
        copy = made.with_name(made.name + serialize.PRE_UPGRADE_SUFFIX)
        arguments = json.dumps({"kind": "rain"})
        with monkeypatch.context() as failing:
            failing.setattr(commands, "save_project", refused)
            outcome = cli("run", made, "add_scenery", "--args", arguments, "--overwrite")
        assert outcome.status != "ok"
        assert copy.read_text(encoding="utf-8") == eleven
        assert str(copy) in outcome.message
        assert made.read_text(encoding="utf-8") == eleven

    def test_a_dry_run_writes_nothing(self, cli: Run, work: Path) -> None:
        # 試しに打っただけでファイルができると、次の本番の new が上書きで断られる
        path = work / "試し.sme"
        outcome = cli("new", path, "--dry-run")
        assert outcome.status == "ok"
        assert outcome.dry_run is True
        assert not path.exists()

    def test_half_a_size_is_refused_by_the_operation(self, cli: Run, work: Path) -> None:
        # 片方だけの大きさを黙って既定で埋めると、頼んだのと違う大きさの作品ができる
        # 文は操作（new_project）の物をそのまま返す（受け口ごとに文を作らない）
        path = work / "半端.sme"
        outcome = cli("new", path, "--width", "640")
        assert outcome.status == "refused"
        assert "width と height" in outcome.message
        assert not path.exists()

    def test_a_name_that_is_not_a_project_is_an_argument_error(self, cli: Run, work: Path) -> None:
        # .sme でない名前で書くと、画面の〔開く…〕の窓に出ず、作ったのに見つけられない
        outcome = cli("new", work / "作品.txt")
        assert outcome.status == "invalid"
        assert outcome.exit is Exit.INVALID
        assert not (work / "作品.txt").exists()

    def _old_link(self, work: Path) -> tuple[Path, Path, str]:
        real = work / "本物.sme"
        old_format = json.dumps({"format": "sashimono-project", "version": 9})
        real.write_text(old_format, encoding="utf-8")
        link = work / "リンク.sme"
        try:
            link.symlink_to(real)
        except OSError:
            pytest.skip("リンクを作れない（Windows の権限）")
        return link, link.with_name(link.name + serialize.PRE_UPGRADE_SUFFIX), old_format

    def test_a_copy_through_a_link_is_withdrawn_when_the_save_is_refused_by_the_check(
        self, cli: Run, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """リンクの道（--overwrite でリンクごと替える）でも、本体の確かめで断ったら作った写しを
        取り消す 壊れると、許した上書きの道だけが取り消し、リンクの隣には許した後に替わった書く
        先の前の版の中身が残る（PR #646 の 7b90e0cc を #646 だけにあるリンクの道へ合わせた所）"""

        def refused(*_args: object, **_options: object) -> None:
            raise atomic.TargetChangedError("試験: 書く先が替わった")

        link, copy, old_format = self._old_link(work)
        with monkeypatch.context() as failing:
            failing.setattr(commands, "save_project", refused)
            outcome = cli("new", link, "--overwrite")
        assert outcome.status != "ok"
        assert not copy.exists()
        assert link.is_symlink() and link.read_text(encoding="utf-8") == old_format

    @pytest.mark.skipif(sys.platform != "win32", reason="Windows のアクセス制御の話")
    def test_a_link_into_another_folder_is_refused_on_windows(self, cli: Run, work: Path) -> None:
        # Windows の写しは置く所のフォルダのアクセス制御を受け継ぎ、権限を絞れない 壊れると、
        # 別のフォルダで読む人を絞っていた作品の写しをリンクの隣へ置き、読める人が広がる
        # 写しを作らずに断り、リンクも行き先も触らない（#652 と同じ振る舞い）
        elsewhere = work / "別の所"
        elsewhere.mkdir()
        real = elsewhere / "本物.sme"
        old_format = json.dumps({"format": "sashimono-project", "version": 9})
        real.write_text(old_format, encoding="utf-8")
        link = work / "リンク.sme"
        try:
            link.symlink_to(real)
        except OSError:
            pytest.skip("リンクを作れない（管理者か開発者モードが要る）")
        outcome = cli("new", link, "--overwrite")
        assert outcome.status != "ok"
        assert "別のフォルダ" in outcome.message
        assert link.is_symlink()
        assert real.read_text(encoding="utf-8") == old_format
        assert not link.with_name(link.name + serialize.PRE_UPGRADE_SUFFIX).exists()

    def test_a_link_leaves_the_users_bak_and_copies_beside(self, cli: Run, work: Path) -> None:
        # リンクの書く先でも、人が残していた別の中身の .bak は上書きせず、新しい名前へ写す（通常の
        # 道と同じ） 壊れると、本体を書く前に人の .bak を今の作品の写しで置き換えて失う
        link, copy, old_format = self._old_link(work)
        copy.write_text("人の控え", encoding="utf-8")
        outcome = cli("new", link, "--overwrite")
        assert outcome.status == "ok", outcome.message
        assert copy.read_text(encoding="utf-8") == "人の控え"
        beside = list(work.glob("リンク.pre-upgrade-*.sme"))
        assert [item.read_text(encoding="utf-8") for item in beside] == [old_format]

    def test_a_lock_taken_meanwhile_is_seen_after_taking_ours(
        self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 錠を取った後にもう一度相手の錠を見る 壊れると、見てから取るまでの間に同じ作品へ書く
        # 別の CLI が錠を取った時、両方が通り抜けて同じ作品を書き、片方が置いた写しを相手が
        # 使い回す
        real_hold = locks.hold_new
        others: list[Any] = []

        def racing(folder: Path) -> Any:
            others.append(real_hold(folder))
            return real_hold(folder)

        before = made.read_bytes()
        with monkeypatch.context() as patched:
            patched.setattr(commands, "hold_new", racing)
            outcome = cli("new", made, "--overwrite")
        try:
            assert outcome.status == "refused", outcome.message
            assert made.read_bytes() == before
            # 断った側は自分の錠を残さない（相手の錠だけが残る）
            folder = project_presence_dir(made)
            assert sorted(folder.glob("*.lock")) == [others[0].path]
        finally:
            for lock in others:
                lock.release()

    def test_a_refused_save_through_a_link_leaves_the_copy_and_tells_where(
        self, cli: Run, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 本体の保存が断られても、リンクの道で置いた写しは残し、断りの文に場所を出す（画面と AI と
        # #652 と同じ） 人の .bak は置き換えない 壊れると、上書きが成り立たないのに人の .bak が
        # 先に置き換わるか、どれが前の版で開ける写しかが分からない
        link, copy, old_format = self._old_link(work)

        def refused(*_args: object, **_options: object) -> None:
            raise OSError(28, "空きが無い")

        copy.write_text("人の控え", encoding="utf-8")
        with monkeypatch.context() as patched:
            patched.setattr(commands, "save_project", refused)
            outcome = cli("new", link, "--overwrite")
        assert outcome.status != "ok"
        assert link.is_symlink()
        assert copy.read_text(encoding="utf-8") == "人の控え"
        beside = list(work.glob("リンク.pre-upgrade-*.sme"))
        assert [item.read_text(encoding="utf-8") for item in beside] == [old_format]
        assert str(beside[0]) in outcome.message

    def test_our_lock_is_let_go_when_the_second_look_fails(
        self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 錠を取った後の見直しが入出力の失敗で落ちても、自分の錠を放す 壊れると、呼ぶ側は錠を
        # 受け取らないまま上がり、残った自分の錠で同じプロセスの次の保存が断られる
        real_holding = locks.others_holding
        looks: list[int] = []

        def failing(folder: Path, *, mine: Path | None = None) -> bool:
            looks.append(1)
            if len(looks) == 2:
                raise PermissionError("錠のフォルダを見られない")
            return real_holding(folder, mine=mine)

        before = made.read_bytes()
        with monkeypatch.context() as patched:
            patched.setattr(commands, "others_holding", failing)
            outcome = cli("new", made, "--overwrite")
        assert len(looks) == 2
        assert outcome.status != "ok", outcome.message
        assert made.read_bytes() == before
        assert list(project_presence_dir(made).glob("*.lock")) == []
        # 次の保存は残った錠に止められない
        assert cli("new", made, "--overwrite").status == "ok"

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX の権限の話")
    def test_the_copy_from_a_link_is_only_for_the_owner(self, cli: Run, work: Path) -> None:
        # 壊れると、親のフォルダの権限で読める人を絞っていた行き先の作品を、元のファイルの権限の
        # まま（ほかの人も読める）リンクの隣へ写し、絞りが外れて読めてしまう
        hidden = work / "隠した所"
        hidden.mkdir()
        real = hidden / "本物.sme"
        old_format = json.dumps({"format": "sashimono-project", "version": 9})
        real.write_text(old_format, encoding="utf-8")
        real.chmod(0o644)
        hidden.chmod(0o700)
        link = work / "リンク.sme"
        _link_or_skip(link, str(real))
        outcome = cli("new", link, "--overwrite")
        assert outcome.status == "ok", outcome.message
        copy = link.with_name(link.name + serialize.PRE_UPGRADE_SUFFIX)
        assert copy.read_text(encoding="utf-8") == old_format
        assert stat.S_IMODE(copy.stat().st_mode) == 0o600

    def test_the_copy_from_a_link_is_synced_before_it_is_named(
        self, cli: Run, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 壊れると、本体を置いた直後に電源が落ちたとき、名前だけあって中身の無い写しと新しい
        # 形式の本体が残り、前の版で開ける物が無くなる
        link, copy, old_format = self._old_link(work)
        asked: list[bool] = []
        real = atomic.copy_atomic

        def recording(*args: object, **options: object) -> os.stat_result:
            asked.append(bool(options.get("durable")))
            return real(*args, **options)  # type: ignore[arg-type]

        with monkeypatch.context() as patched:
            patched.setattr(pre_upgrade, "copy_atomic", recording)
            outcome = cli("new", link, "--overwrite")
        assert outcome.status == "ok", outcome.message
        assert copy.read_text(encoding="utf-8") == old_format
        assert asked == [True]

    def test_the_save_is_bound_to_the_checked_folder(
        self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 本体を置く所も、上書きを確かめた時のフォルダの身元で照らす 壊れると、確かめた後に親の
        # 行き先を替えられた時、別のフォルダへ書き、そこへ置いた前の版の写しだけが残る
        folders: list[object] = []
        real_save = serialize.save_project

        def recording(project: Any, path: Path, **options: Any) -> None:
            folders.append(options["expect"].folder)
            real_save(project, path, **options)

        with monkeypatch.context() as patched:
            patched.setattr(commands, "save_project", recording)
            outcome = cli("new", made, "--overwrite")
        assert outcome.status == "ok", outcome.message
        assert folders and folders[0] is not None


class TestImportAndInfo:
    def test_imported_media_is_listed(self, cli: Run, with_gap: Path, gap: Path) -> None:
        # 読み込んだと答えて作品に入っていないと、続く run の media_id が見つからない
        outcome = cli("info", with_gap)
        assert outcome.status == "ok", outcome.message
        assert isinstance(outcome.value, dict)
        rows = outcome.value["media"]["media"]
        assert [row["path"] for row in rows] == [str(gap)]
        assert outcome.value["project"]["duration_frames"] == 180
        assert outcome.value["missing_media"] == []

    def test_import_in_place_needs_overwrite(self, cli: Run, made: Path, gap: Path) -> None:
        # 読んだ作品へ黙って書き戻すと、試しに打っただけで作品が変わる
        before = made.read_bytes()
        outcome = cli("import", made, gap)
        assert outcome.status == "refused"
        assert made.read_bytes() == before

    def test_import_to_another_name_leaves_the_source_alone(
        self, cli: Run, made: Path, gap: Path
    ) -> None:
        # -o で別の名前へ書いたのに元の作品まで書き換えると、元に戻す先が無くなる
        before = made.read_bytes()
        output = made.with_name("読み込んだ.sme")
        outcome = cli("import", made, gap, "-o", output)
        assert outcome.status == "ok", outcome.message
        assert made.read_bytes() == before
        assert len(load_project(output).media) == 1

    def test_a_missing_file_is_refused_and_nothing_is_written(
        self, cli: Run, made: Path, work: Path
    ) -> None:
        # 無いファイルを読み込んだことにすると、見つからない素材が 1 本入った作品が残る
        before = made.read_bytes()
        outcome = cli("import", made, work / "無い.wav", "--overwrite")
        assert outcome.status == "refused"
        assert "ファイルがありません" in outcome.message
        assert made.read_bytes() == before
        assert _kept(made.parent) == []

    def test_media_that_went_missing_is_reported(
        self, cli: Run, made: Path, gap: Path, work: Path
    ) -> None:
        # 素材が消えた作品を「問題無し」と読むと、書き出してから音が無いことに気付く
        copied = work / "消える.wav"
        shutil.copyfile(gap, copied)
        assert cli("import", made, copied, "--overwrite").status == "ok"
        copied.unlink()
        outcome = cli("info", made)
        assert outcome.status == "ok"
        assert isinstance(outcome.value, dict)
        assert len(outcome.value["missing_media"]) == 1
        assert outcome.value["media"]["media"][0]["missing"] is True


class TestRun:
    def test_jet_cut_cuts_the_silence(self, cli: Run, with_gap: Path) -> None:
        # 無音カットが CLI で動かないと、定型の編集を端末から再現する目標（#505）に届かない
        media_id = _media_id(cli, with_gap)
        outcome = cli(
            "run", with_gap, "jet_cut", "--args", json.dumps({"media_id": media_id}), "--overwrite"
        )
        assert outcome.status == "ok", outcome.message
        assert isinstance(outcome.value, dict)
        assert outcome.value["cuts"] == 1
        assert load_project(with_gap).duration < 180
        assert len(_kept(with_gap.parent)) == 2

    def test_a_dry_run_answers_but_does_not_write(self, cli: Run, with_gap: Path) -> None:
        # 試しに動かしただけで作品が詰まると、どこを切るかを確かめる手立てが無い
        media_id = _media_id(cli, with_gap)
        before = with_gap.read_bytes()
        kept = _kept(with_gap.parent)
        outcome = cli(
            "run",
            with_gap,
            "jet_cut",
            "--args",
            json.dumps({"media_id": media_id}),
            "--overwrite",
            "--dry-run",
        )
        assert outcome.status == "ok", outcome.message
        assert isinstance(outcome.value, dict) and outcome.value["cuts"] == 1
        assert outcome.project is not None
        assert outcome.project["changed"] is True
        assert outcome.project["written"] is False
        assert with_gap.read_bytes() == before
        assert _kept(with_gap.parent) == kept

    def test_editing_a_missing_media_is_refused_and_the_project_stays(
        self, cli: Run, made: Path, gap: Path, work: Path
    ) -> None:
        # 素材が無いのに無音カットを「切る所が無い」と読むと、作品は無傷でも理由が分からない
        copied = work / "消える.wav"
        shutil.copyfile(gap, copied)
        assert cli("import", made, copied, "--overwrite").status == "ok"
        media_id = _media_id(cli, made)
        copied.unlink()
        before = made.read_bytes()
        outcome = cli(
            "run", made, "jet_cut", "--args", json.dumps({"media_id": media_id}), "--overwrite"
        )
        assert outcome.status == "refused"
        assert "見つかりません" in outcome.message
        assert made.read_bytes() == before

    def test_a_read_only_operation_needs_no_overwrite(self, cli: Run, with_gap: Path) -> None:
        # 読むだけの操作にまで --overwrite を求めると、info 以外で中身を読めない
        before = with_gap.read_bytes()
        outcome = cli("run", with_gap, "list_clips")
        assert outcome.status == "ok", outcome.message
        assert with_gap.read_bytes() == before
        assert outcome.project is not None and outcome.project["output"] is None

    @pytest.mark.parametrize(
        ("arguments", "expected"),
        [
            ("{壊れた", "JSON"),
            ("[1, 2]", "名前と値の組"),
            ('{"threshold_db": -30}', "足りない引数"),
            ('{"media_id": "x", "nope": 1}', "知らない引数"),
        ],
    )
    def test_wrong_arguments_are_argument_errors(
        self, cli: Run, with_gap: Path, arguments: str, expected: str
    ) -> None:
        # 引数の誤りを「断られた」と同じ番号で返すと、直せば通るのか直しても通らないのか
        # 呼んだ側が見分けられない 作品も変えない
        before = with_gap.read_bytes()
        outcome = cli("run", with_gap, "jet_cut", "--args", arguments, "--overwrite")
        assert outcome.status == "invalid", outcome.message
        assert outcome.exit is Exit.INVALID
        assert expected in outcome.message
        assert with_gap.read_bytes() == before

    def test_an_unknown_operation_is_its_own_code(self, cli: Run, work: Path) -> None:
        # 打ち間違いの名前を「断られた」と返すと、名前を直せば通ることに気付けない
        # 作品は読まない（無い作品でも名前の誤りを先に返す）
        outcome = cli("run", work / "無い.sme", "jet_kut")
        assert outcome.status == "unknown"
        assert outcome.exit is Exit.UNKNOWN
        assert "jet_kut" in outcome.message

    def test_arguments_can_come_from_a_file(self, cli: Run, with_gap: Path, work: Path) -> None:
        # Windows の端末は JSON の引用符を崩しやすい ファイルで渡せないと引数を書けない
        media_id = _media_id(cli, with_gap)
        arguments = work / "引数.json"
        # 書き手のエディタが付ける BOM でも読めるように
        arguments.write_text(json.dumps({"media_id": media_id}), encoding="utf-8-sig")
        outcome = cli("run", with_gap, "jet_cut", "--args-file", arguments, "--overwrite")
        assert outcome.status == "ok", outcome.message

    def test_a_feature_that_needs_the_screen_is_refused_plainly(
        self, cli: Run, with_gap: Path
    ) -> None:
        # 描けない窓口が空の絵や「解析中」を返すと、待っても終わらない答えを返し続ける
        outcome = cli("run", with_gap, "preview_frame")
        assert outcome.status == "refused"
        assert outcome.message.startswith(HEADLESS_REFUSAL)


#: 画面が無いと確かめられないので、CLI が既定で断る確かめの種類（#502 の決め）
REFUSED_GATES = {Gate.EVERY_TIME, Gate.QUESTION, Gate.ASK_FIRST}


class TestApproval:
    @pytest.mark.parametrize("name", [spec.name for spec in REGISTRY.specs()])
    def test_operations_that_need_a_person_are_refused(self, name: str) -> None:
        # 取り消せない・尋ねる・外へ出す操作を CLI で通すと、人が確かめないまま上書き保存や
        # 書き出しが走る 取り消せる編集は打ったコマンドが許可になる（画面の「許可」と同じ）
        operation = REGISTRY.find(name)
        assert operation is not None
        spec = next(spec for spec in REGISTRY.specs() if spec.name == name)
        needs_person = spec.gate in REFUSED_GATES or operation.frames_elsewhere
        assert (refusal_for(operation) is not None) == needs_person

    @pytest.mark.parametrize(
        ("name", "arguments"),
        [
            ("save_project", {}),
            ("save_project_as", {"path": "別名.sme"}),
            ("new_project", {}),
            ("ask_user", {"question": "どれ", "options": [{"label": "A"}]}),
            ("ungroup_clips", {}),
            ("copy_snapshot", {}),
            ("export_video", {"path": "出力.mp4"}),
        ],
    )
    def test_refused_operations_leave_the_project_alone(
        self, cli: Run, made: Path, name: str, arguments: dict[str, object]
    ) -> None:
        # --overwrite を付けても断る 付けたのは上書きの許しで、取り消せない操作の許しではない
        before = made.read_bytes()
        outcome = cli("run", made, name, "--args", json.dumps(arguments), "--overwrite")
        assert outcome.status == "refused"
        assert outcome.exit is Exit.REFUSED
        assert name in outcome.message
        assert made.read_bytes() == before
        assert _kept(made.parent) == []
        assert sorted(entry.name for entry in made.parent.iterdir()) == [made.name]

    def test_ops_marks_what_the_cli_refuses(self, cli: Run) -> None:
        # 一覧で断る操作が分からないと、呼んでから断られるまで気付けない
        outcome = cli("ops")
        assert outcome.status == "ok"
        assert isinstance(outcome.value, list)
        marks = {row["name"]: row["cli"] for row in outcome.value}
        assert marks["save_project"] == "refused"
        assert marks["jet_cut"] == "allowed"
        assert len(marks) == len(REGISTRY)

    def test_one_operation_shows_its_schema(self, cli: Run) -> None:
        # 引数の形が読めないと、--args に何を書けばよいか分からない スキーマは契約の物そのまま
        outcome = cli("ops", "--name", "jet_cut")
        assert outcome.status == "ok"
        assert isinstance(outcome.value, list)
        operation = REGISTRY.find("jet_cut")
        assert operation is not None
        assert outcome.value[0]["input_schema"] == operation.schema


class TestKeepingTheProject:
    def test_a_broken_project_is_an_input_error(self, cli: Run, work: Path) -> None:
        # 壊れた作品を空の作品として読むと、そのまま書き戻して中身を失う
        broken = work / "壊れた.sme"
        broken.write_text("{壊れた", encoding="utf-8")
        before = broken.read_bytes()
        for argv in (("info", broken), ("run", broken, "add_track", "--overwrite")):
            outcome = cli(*argv)
            assert outcome.status == "io_error", argv
            assert outcome.exit is Exit.IO
        assert broken.read_bytes() == before
        assert _kept(work) == []

    def test_a_file_that_is_not_a_project_is_an_input_error(self, cli: Run, work: Path) -> None:
        # 別のアプリの JSON を作品として読むと、上書きで相手のファイルを潰す
        other = work / "別物.sme"
        other.write_text(json.dumps({"format": "other"}), encoding="utf-8")
        outcome = cli("save", other, "-o", work / "写し.sme")
        assert outcome.status == "io_error"
        assert not (work / "写し.sme").exists()

    def test_a_missing_project_is_an_input_error(self, cli: Run, work: Path) -> None:
        # 無い作品を「断られた」と返すと、場所の打ち間違いだと気付けない
        outcome = cli("info", work / "無い.sme")
        assert outcome.status == "io_error"
        assert outcome.exit is Exit.IO

    def test_a_failed_write_keeps_the_previous_project(
        self, cli: Run, with_gap: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 前の作品を退けた後に新しい名前を付けられなかったら、前の作品を元の名前へ戻す
        # 戻さないと、書けなかった 1 回で作品が消える
        before = with_gap.read_bytes()
        kept = _kept(with_gap.parent)

        def refuse(temporary: Path, path: Path) -> None:
            del temporary, path
            raise PermissionError("ウイルス対策が掴んでいる")

        monkeypatch.setattr(atomic, "_place_new", refuse)
        outcome = cli("run", with_gap, "add_track", "--overwrite")
        assert outcome.status == "io_error", outcome.message
        assert outcome.exit is Exit.IO
        assert with_gap.read_bytes() == before
        assert _kept(with_gap.parent) == kept
        assert _scraps(with_gap.parent) == []

    def test_a_project_changed_while_editing_is_not_overwritten(
        self, cli: Run, made: Path, gap: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 読んでから書くまでの間に別のアプリ（画面の保存など）が書いた中身を潰さない
        # 潰すと、その人の保存が黙って消える
        theirs = b'{"written": "by someone else"}'
        real = probe_media

        def probe_while_someone_saves(path: Path) -> object:
            made.write_bytes(theirs)
            return real(path)

        monkeypatch.setattr(host_module, "probe_media", probe_while_someone_saves)
        outcome = cli("import", made, gap, "--overwrite")
        assert outcome.status == "refused", outcome.message
        assert made.read_bytes() == theirs
        assert _scraps(made.parent) == []

    def test_a_project_open_in_a_window_is_not_written(
        self, cli: Run, made: Path, gap: Path
    ) -> None:
        # 画面で開いている作品へ書くと、後で画面が保存したときに CLI の編集が黙って消える
        before = made.read_bytes()
        lock = hold_new(project_presence_dir(made))
        try:
            outcome = cli("import", made, gap, "--overwrite")
        finally:
            lock.release()
        assert outcome.status == "refused"
        assert "開いています" in outcome.message
        assert made.read_bytes() == before

    def test_the_lock_is_released_after_writing(self, cli: Run, made: Path, gap: Path) -> None:
        # 錠を残すと、画面で開くたびに「別の窓で開いています」と出続ける
        assert cli("import", made, gap, "--overwrite").status == "ok"
        assert cli("import", made, gap, "--overwrite").status == "ok"

    def test_save_writes_a_copy_under_a_new_name(self, cli: Run, with_gap: Path) -> None:
        # 名前を付けて保存した作品を開き直して中身が違うと、写しを配った相手の所で崩れる
        copy = with_gap.with_name("写し.sme")
        outcome = cli("save", with_gap, "-o", copy)
        assert outcome.status == "ok", outcome.message
        assert load_project(copy).media == load_project(with_gap).media


class TestOutput:
    def test_argument_errors_come_back_as_json(self, cli: Run) -> None:
        # argparse のまま文を出して終わると、呼んだプログラムが JSON を読めずに落ちる
        outcome = cli()
        assert outcome.status == "invalid"
        assert outcome.exit is Exit.INVALID

    def test_the_result_goes_to_stdout_and_the_json_file(
        self, made: Path, work: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 窓の exe は端末へ出せないことがある ファイルにも同じ物が無いと結果を受け取れない
        written = work / "結果.json"
        code = main(["--json-out", str(written), "info", str(made)])
        assert code == 0
        printed = capsys.readouterr().out
        assert json.loads(printed) == json.loads(written.read_text(encoding="utf-8"))
        assert json.loads(printed)["status"] == "ok"

    def test_the_app_hands_cli_to_the_cli(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 配る exe は 1 つ（Sashimono.exe） --cli で画面を立てると、端末から打つたびに窓が出る
        def start_editor(arguments: list[str]) -> int:
            del arguments
            pytest.fail("--cli なのに編集画面を立てた")

        monkeypatch.setattr(app, "_start_editor", start_editor)
        code = app.main(["Sashimono.exe", app.CLI_FLAG, "ops", "--name", "get_project"])
        assert code == 0
        assert json.loads(capsys.readouterr().out)["value"][0]["name"] == "get_project"


def _python(arguments: list[str], home: Path) -> subprocess.CompletedProcess[str]:
    """本物の Python を子として起こす 本人の置き場を試験の置き場へ向ける

    PYTHONUTF8 は立てない 立てると、端末の文字コード（cp932）で書いてしまう誤りを見逃す
    """
    environment = {
        key: value
        for key, value in os.environ.items()
        if key not in ("PYTHONUTF8", "PYTHONIOENCODING")
    }
    environment["PYTHONPATH"] = str(SOURCE)
    environment["APPDATA"] = str(home / "roaming")
    environment["LOCALAPPDATA"] = str(home / "local")
    return subprocess.run(
        [sys.executable, *arguments],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=environment,
        check=False,
        timeout=120,
    )


class TestTheProcess:
    def test_the_exit_code_and_the_json_from_a_real_process(
        self, made: Path, tmp_path: Path
    ) -> None:
        """本物のプロセスの終了コードと標準出力（UTF-8 の JSON）

        日本語の Windows の既定（cp932）で出すと、読む側が UTF-8 で読んだときに文字が崩れて
        JSON として読めない 終了コードが 0 と 3 で分かれないと、バッチが断りに気付けない
        """
        ok = _python(["-m", "sashimono.cli", "info", str(made)], tmp_path)
        assert ok.returncode == 0, ok.stderr
        assert json.loads(ok.stdout)["value"]["project"]["name"] == "作品"
        refused = _python(["-m", "sashimono", "--cli", "run", str(made), "save_project"], tmp_path)
        assert refused.returncode == int(Exit.REFUSED), refused.stderr
        assert json.loads(refused.stdout)["status"] == "refused"


@pytest.fixture(autouse=True)
def forget_the_gui_application() -> Iterator[None]:
    """試験のプロセスでは conftest の QApplication を使う 覚えた物を次の試験へ持ち越さない"""
    yield
    commands.gui_application.cache_clear()


def test_the_cli_uses_the_existing_qt_application() -> None:
    """Qt の土台が既にある（画面の中・試験）ならそれを使い、もう 1 つ作らない

    1 つのプロセスに 2 つ作ろうとすると Qt が止まる 種類の違う物（QApplication と
    QGuiApplication）が混ざると、後から窓を作る所が落ちうる
    """
    from PySide6.QtCore import QCoreApplication

    commands.gui_application.cache_clear()
    assert commands.gui_application() is QCoreApplication.instance()


class TestTheHeadlessLinuxScreen:
    """画面の無い Linux では Qt の土台を offscreen にする（#609）

    壊れると、サーバーや CI の Linux で CLI と HTTP の API の受け口がプロセスごと止まる
    """

    @pytest.fixture
    def linux(self, monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
        monkeypatch.setattr(sys, "platform", "linux")
        for name in ("QT_QPA_PLATFORM", "DISPLAY", "WAYLAND_DISPLAY"):
            monkeypatch.delenv(name, raising=False)
        return monkeypatch

    def test_no_display_means_offscreen(self, linux: pytest.MonkeyPatch) -> None:
        """X も Wayland も無ければ offscreen にする"""
        assert commands._needs_offscreen()

    @pytest.mark.parametrize("name", ["DISPLAY", "WAYLAND_DISPLAY"])
    def test_a_display_keeps_the_default(self, linux: pytest.MonkeyPatch, name: str) -> None:
        """画面があれば字の数え方を画面と揃えるため既定の土台のまま"""
        linux.setenv(name, ":0")
        assert not commands._needs_offscreen()

    def test_a_chosen_platform_is_kept(self, linux: pytest.MonkeyPatch) -> None:
        """使う人が決めた土台を上書きしない"""
        linux.setenv("QT_QPA_PLATFORM", "wayland")
        assert not commands._needs_offscreen()

    @pytest.mark.parametrize("platform", ["win32", "darwin"])
    def test_other_systems_keep_the_default(self, linux: pytest.MonkeyPatch, platform: str) -> None:
        """Windows と macOS は画面が無くても既定の土台で動く"""
        linux.setattr(sys, "platform", platform)
        assert not commands._needs_offscreen()


class TestHostileInput:
    """#515 の上限（作品の読み書き 512 MB・数の桁・入れ子の深さ）と CLI の終了コードがかみ合うか"""

    def test_a_project_too_large_to_open_is_an_input_error(
        self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 大きすぎる作品を不具合（1）や断り（3）で返すと、壊れた作品と同じ扱いだと分からない
        monkeypatch.setattr(serialize, "PROJECT_SIZE_LIMIT", 16)
        outcome = cli("info", made)
        assert outcome.status == "io_error"
        assert outcome.exit is Exit.IO
        assert "大きすぎる" in outcome.message

    def test_a_project_too_large_to_save_keeps_the_previous_one(
        self, cli: Run, made: Path, gap: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """書く前に大きさで断り、前の作品はそのまま 書いてしまうと次に開けない作品が残る"""
        before = made.read_bytes()
        monkeypatch.setattr(serialize, "PROJECT_SIZE_LIMIT", len(before) + 16)
        outcome = cli("import", made, gap, "--overwrite")
        assert outcome.status == "io_error", outcome.message
        assert outcome.exit is Exit.IO
        assert made.read_bytes() == before
        assert _kept(made.parent) == []
        assert _scraps(made.parent) == []

    @pytest.mark.parametrize(
        "arguments",
        ['{"threshold_db": ' + "9" * 5000 + "}", "[" * 100_000 + "]" * 100_000],
        ids=["huge_number", "deep_nesting"],
    )
    def test_hostile_json_is_an_argument_error(self, cli: Run, made: Path, arguments: str) -> None:
        # 4300 桁を超える数と深すぎる入れ子は JSONDecodeError ではない例外で来る 拾わないと
        # 終了コード 1（不具合）で落ち、呼んだ側が引数の誤りと分からない
        before = made.read_bytes()
        outcome = cli("run", made, "jet_cut", "--args", arguments, "--overwrite")
        assert outcome.status == "invalid"
        assert outcome.exit is Exit.INVALID
        assert made.read_bytes() == before

    def test_a_huge_arguments_file_is_refused_before_reading_it_all(
        self, cli: Run, made: Path, work: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 取り違えた大きなファイルをまるごと読んでから断ると、動画 1 本分を手元に抱える
        monkeypatch.setattr(commands, "ARGUMENTS_SIZE_LIMIT", 8)
        arguments = work / "大きい.json"
        arguments.write_text('{"media_id": "0123456789"}', encoding="utf-8")
        outcome = cli("run", made, "jet_cut", "--args-file", arguments, "--overwrite")
        assert outcome.status == "invalid"
        assert "大きすぎ" in outcome.message

    def test_an_arguments_file_that_is_not_utf8_is_an_argument_error(
        self, cli: Run, made: Path, work: Path
    ) -> None:
        # cp932 で保存した引数を読み違えて不具合（1）で落ちると、文字コードの誤りだと分からない
        arguments = work / "引数.json"
        arguments.write_bytes('{"media_id": "素材"}'.encode("cp932"))
        outcome = cli("run", made, "jet_cut", "--args-file", arguments, "--overwrite")
        assert outcome.status == "invalid"
        assert "UTF-8" in outcome.message


class TestTheTwoEntrances:
    """--cli（#505）と --mcp（#559）の入口が混ざらない"""

    def test_the_terminal_exe_never_reaches_the_mcp_relay(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """端末用の exe は頭に --cli を付けて渡すので、--mcp を打っても CLI の引数の誤りで返す

        MCP の中継へ入ると、端末から打った人の前で、外の AI 用の初期化を待って止まる
        """
        import sashimono.external.relay as mcp_relay
        from sashimono.cli import relay

        def wrong(*_args: object, **_kwargs: object) -> int:
            pytest.fail("--cli から MCP の中継へ入った")

        monkeypatch.setattr(mcp_relay, "main", wrong)
        command = relay.command_for(Path("C:/Sashimono/Sashimono-cli.exe"), ["--mcp"])
        assert command[1:] == [app.CLI_FLAG, app.MCP_FLAG]
        code = app.main(["Sashimono.exe", *command[1:]])
        assert code == int(Exit.INVALID)
        assert json.loads(capsys.readouterr().out)["status"] == "invalid"

    def test_mcp_does_not_go_into_the_cli(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 外の AI が起こす --mcp を CLI が受けると、JSON-RPC でなく CLI の JSON を返して繋がらない
        import sashimono.cli as cli_package
        import sashimono.external.relay as mcp_relay

        def wrong(*_args: object, **_kwargs: object) -> int:
            pytest.fail("--mcp が CLI へ入った")

        monkeypatch.setattr(cli_package, "main", wrong)
        monkeypatch.setattr(mcp_relay, "main", lambda: 7)
        assert app.main(["Sashimono.exe", app.MCP_FLAG]) == 7


class TestFieldLuaFlag:
    """CLI は --allow-field-lua を付けたときだけ欄の Lua の本文を置く（#594 PR #649）"""

    #: 画面の画素を読む欄の Lua
    READER = 'local c = obj.getpixel(0, 0, "frm")\nobj.ox = c'

    def _add(self, cli: Run, path: Path, *extra: str) -> Outcome:
        listed = cli("run", path, "list_clips")
        assert listed.status == "ok", listed.message
        assert isinstance(listed.value, dict)
        clip = str(listed.value["clips"][0]["clip_id"])
        arguments = {"clip_id": clip, "kind": "lua_script", "params": {"source": self.READER}}
        return cli("run", path, "add_effect", "--args", json.dumps(arguments), *extra)

    def test_without_the_flag_it_refuses_and_names_the_flag(self, cli: Run, with_gap: Path) -> None:
        """付けずに打つと断り、作品は書かない 断りの文に付ける引数を書く

        書かないと、打った人は設定画面を探し回るか、AI 向けの断りだと思って諦める
        """
        before = with_gap.read_bytes()
        outcome = self._add(cli, with_gap, "--overwrite")
        assert outcome.status != "ok"
        assert "--allow-field-lua" in outcome.message
        assert with_gap.read_bytes() == before

    def test_with_the_flag_it_places_the_body_and_records_it(
        self, cli: Run, with_gap: Path
    ) -> None:
        """付けて打つと置いて書き、置いた本文を記録に残す

        通らないと CLI から欄の Lua を置く手が無く、記録が無いと誰が本文を書いたかを後で追えない
        """
        from sashimono.ai.field_lua import field_lua_records, field_lua_sources

        outcome = self._add(cli, with_gap, "--overwrite", "--allow-field-lua")
        assert outcome.status == "ok", outcome.message
        assert field_lua_sources(load_project(with_gap)) == {self.READER}
        (entry,) = field_lua_records()
        assert [body["text"] for body in entry["bodies"]] == [self.READER]


class TestNotes:
    """タイムラインのメモ（#691） 端末から呼んでも、画面の AI と同じ決まり"""

    def test_a_note_is_written_as_the_person(self, cli: Run, made: Path) -> None:
        # CLI は打った人の操作 AI の印で残ると、本人のメモを AI が頼まれずに直してよい物と読む
        arguments = json.dumps({"notes": [{"frame": 0, "text": "直す"}]})
        outcome = cli("run", made, "add_notes", "--args", arguments, "--overwrite")
        assert outcome.status == "ok", outcome.message
        (note,) = load_project(made).timeline.notes
        assert (note.text, note.author) == ("直す", Author.PERSON)

    def test_unreadable_notes_are_not_there(self, cli: Run, made: Path) -> None:
        # CLI は AI の道具が端末から呼ぶ口でもある ここだけ読めると、読ませない印の意味が無い
        project = load_project(made)
        hidden = Note(0, 0, "ZZ自分だけ", ai_readable=False)
        notes = (hidden, Note(5, 0, "読める"))
        save_project(project.with_timeline(replace(project.timeline, notes=notes)), made)
        listed = cli("run", made, "list_notes")
        assert listed.status == "ok", listed.message
        assert isinstance(listed.value, dict)
        assert [row["text"] for row in listed.value["notes"]] == ["読める"]
        arguments = json.dumps({"note_ids": [str(hidden.id)]})
        refused = cli("run", made, "delete_notes", "--args", arguments, "--overwrite")
        assert refused.status != "ok"
        assert "見つかりません" in refused.message and "ZZ" not in refused.message
        assert load_project(made).timeline.notes == notes
