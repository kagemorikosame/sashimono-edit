"""PR #565 の CodeRabbit と Codex の指摘から足した試験

結果の書き先が作品を潰さない・保存の途中で止まっても作品の名前が空のまま残らない・
読めない音を無音として切らない、を見る
"""

from __future__ import annotations

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path
from types import TracebackType

import numpy as np
import pytest

from sashimono.cli.commands import Context, Exit, Outcome, execute, main
from sashimono.core.io import atomic
from sashimono.core.io.locks import hold_new
from sashimono.core.io.recovery import project_presence_dir, restore_unplaced
from sashimono.engine.audio import waveform as waveform_module
from sashimono.engine.audio.waveform import WaveformDecodeError, analyze_waveform
from sashimono.engine.cache.store import CacheStore
from tests.media_fixtures import make_silent_gap

Run = Callable[..., Outcome]


@pytest.fixture
def cli(tmp_path: Path) -> Run:
    context = Context(cache=CacheStore(tmp_path / "cache"))

    def run(*argv: str | Path) -> Outcome:
        outcome, _ = execute([str(entry) for entry in argv], context)
        return outcome

    return run


@pytest.fixture
def made(cli: Run, tmp_path: Path) -> Path:
    path = tmp_path / "作業" / "作品.sme"
    path.parent.mkdir()
    assert cli("new", path).status == "ok"
    return path


def _aside(path: Path) -> Path:
    """保存の途中で止まったときと同じ形に、作品を退けた名前へ動かす"""
    aside = path.with_name(f"{path.name}.0123abcd{atomic.ASIDE_SUFFIX}")
    path.rename(aside)
    return aside


class TestTheResultFile:
    def test_the_result_is_not_written_over_the_project(
        self, made: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """結果の書き先が作品なら、動かす前に引数の誤りで断る 書くと作品が JSON に替わる"""
        before = made.read_bytes()
        code = main(["--json-out", str(made), "info", str(made)])
        assert code == int(Exit.INVALID)
        assert json.loads(capsys.readouterr().out)["status"] == "invalid"
        assert made.read_bytes() == before

    def test_a_project_without_the_usual_name_is_still_protected(
        self, made: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # .sme でない名前の作品でも、同じ場所なら断る 名前の形だけで見ると、ここで作品を潰す
        other = made.with_name("作品.json")
        made.rename(other)
        before = other.read_bytes()
        code = main(["--json-out", str(other), "info", str(other)])
        assert code == int(Exit.INVALID)
        capsys.readouterr()
        assert other.read_bytes() == before

    def test_an_existing_result_file_is_kept_by_default(
        self, made: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 既定で置き換えると、前の結果や別のファイルを打ち間違い 1 つで潰す
        result = made.with_name("結果.json")
        result.write_text("前の結果", encoding="utf-8")
        code = main(["--json-out", str(result), "info", str(made)])
        assert code == int(Exit.REFUSED)
        capsys.readouterr()
        assert result.read_text(encoding="utf-8") == "前の結果"

    def test_the_result_file_can_be_replaced_when_asked(
        self, made: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 置き換えを頼んでも書けないと、バッチで毎回名前を変えることになる
        result = made.with_name("結果.json")
        result.write_text("前の結果", encoding="utf-8")
        code = main(["--json-out", str(result), "--json-overwrite", "info", str(made)])
        assert code == int(Exit.OK)
        printed = capsys.readouterr().out
        assert json.loads(result.read_text(encoding="utf-8")) == json.loads(printed)


class TestAnInterruptedSave:
    def test_reading_puts_the_project_back(self, cli: Run, made: Path) -> None:
        """前の保存が退けた後に止まって元の名前が空なら、読む前に戻す 戻さないと消えて見える"""
        before = made.read_bytes()
        aside = _aside(made)
        outcome = cli("info", made)
        assert outcome.status == "ok", outcome.message
        assert made.read_bytes() == before
        assert not aside.exists()

    def test_writing_puts_the_project_back_before_deciding(self, cli: Run, made: Path) -> None:
        # 戻さずに書くと、新しい作品として書き、退けた前の作品が名前の無いまま残る 上書きの断りも
        # 効かない（無い物として扱う）
        before = made.read_bytes()
        _aside(made)
        outcome = cli("new", made)
        assert outcome.status == "refused"
        assert made.read_bytes() == before

    def test_an_existing_project_is_not_replaced_by_a_leftover(self, made: Path) -> None:
        # 元の名前があるのに戻すと、今の作品を古い控えで潰す
        leftover = made.with_name(f"{made.name}.89abcdef{atomic.ASIDE_SUFFIX}")
        leftover.write_text("古い", encoding="utf-8")
        before = made.read_bytes()
        assert restore_unplaced(made) is None
        assert made.read_bytes() == before
        assert leftover.exists()

    def test_a_project_open_in_a_window_is_left_to_that_window(self, made: Path) -> None:
        # 開いている窓が今まさに退けた所へ戻すと、その窓の保存が名前を付けられずに失敗する
        aside = _aside(made)
        lock = hold_new(project_presence_dir(made))
        try:
            assert restore_unplaced(made) is None
        finally:
            lock.release()
        assert aside.exists()
        assert not made.exists()


class _BrokenDecoder:
    """途中から読めなかったデコーダ 読めなかった所から先は無音で埋める（本物と同じ）"""

    duration = 1.0
    decode_error = "Invalid data found when processing input"
    decode_error_at = 24_000

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        pass

    def __enter__(self) -> _BrokenDecoder:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        value: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        del kind, value, trace

    def read(self, start: int, count: int) -> np.ndarray:
        del start
        return np.zeros((count, 2), dtype=np.float32)


class TestUnreadableSound:
    def test_the_waveform_refuses_sound_it_could_not_read(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """読めなかった所は無音で埋まる 波形にすると、読めていない話し声が無音カットで切られる"""
        monkeypatch.setattr(waveform_module, "AudioDecoder", _BrokenDecoder)
        with pytest.raises(WaveformDecodeError, match=r"0\.5 秒"):
            analyze_waveform(tmp_path / "壊れた.wav")

    def test_the_cli_refuses_and_keeps_no_waveform(
        self, cli: Run, made: Path, media_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 断らずに切ると話し声が消え、控えに残すと読めるようになった後もその波形で切り続ける
        gap = make_silent_gap(media_dir, "review_gap.wav")
        assert cli("import", made, gap, "--overwrite").status == "ok"
        info = cli("info", made)
        assert isinstance(info.value, dict)
        media_id = info.value["media"]["media"][0]["media_id"]
        monkeypatch.setattr(waveform_module, "AudioDecoder", _BrokenDecoder)
        before = made.read_bytes()
        outcome = cli(
            "run", made, "jet_cut", "--args", json.dumps({"media_id": media_id}), "--overwrite"
        )
        assert outcome.status == "refused"
        assert "読めません" in outcome.message
        assert made.read_bytes() == before
        assert not any((tmp_path / "cache").rglob("*.*")), "読めなかった波形を控えに残した"

    def test_a_sound_that_can_no_longer_be_opened_is_refused(
        self, cli: Run, made: Path, media_dir: Path
    ) -> None:
        """取り込んだ後に壊れた素材は断りで返す 拾わないと終了コード 1（不具合）で落ちる"""
        source = make_silent_gap(media_dir, "review_gap.wav")
        copied = made.with_name("壊れる.wav")
        copied.write_bytes(source.read_bytes())
        assert cli("import", made, copied, "--overwrite").status == "ok"
        info = cli("info", made)
        assert isinstance(info.value, dict)
        media_id = info.value["media"]["media"][0]["media_id"]
        copied.write_bytes(b"not a sound file at all")
        outcome = cli(
            "run", made, "jet_cut", "--args", json.dumps({"media_id": media_id}), "--overwrite"
        )
        assert outcome.status == "refused", outcome.message
        assert outcome.exit is Exit.REFUSED


class TestTheReviewFollowUps:
    """PR #565 の 2 回目のレビューの指摘"""

    def test_a_dry_run_does_not_rename_a_leftover(self, cli: Run, made: Path) -> None:
        """試しは退けた作品を戻さずに読み、名前も変えない 変えると試しのつもりでファイルが動く"""
        before = made.read_bytes()
        aside = _aside(made)
        outcome = cli("run", made, "add_track", "--overwrite", "--dry-run")
        assert outcome.status == "ok", outcome.message
        assert outcome.project is not None and outcome.project["changed"] is True
        assert not made.exists()
        assert aside.read_bytes() == before

    def test_a_dry_run_counts_a_leftover_as_the_project(self, cli: Run, made: Path) -> None:
        # 退けた作品を無い物として試すと、試しは通って本番だけ上書きで断られる
        aside = _aside(made)
        outcome = cli("new", made, "--dry-run")
        assert outcome.status == "refused"
        assert aside.exists() and not made.exists()

    @pytest.mark.skipif(
        sys.platform != "win32",
        reason="ほかの OS の置き換えない改名（atomic._rename_new の os.link）はリンクを辿り、"
        "リンクでなく中身として戻す #610 で作り替える",
    )
    def test_a_linked_project_is_put_back_as_a_link(self, made: Path, tmp_path: Path) -> None:
        """作品へのリンクを退けた後に止まっても、リンクのまま戻す 戻さないと名前が空のまま残る"""
        link = tmp_path / "作業" / "リンク.sme"
        try:
            link.symlink_to(made)
        except OSError:
            if os.environ.get("GITHUB_ACTIONS") == "true":
                # CI の機械（管理者で動く）ではリンクを作れるはず 作れずに飛ばすと、リンクを
                # 戻す所を誰も確かめないまま通る 飛ばさずに落として目に見えるようにする
                raise
            pytest.skip("この機械ではリンクを作れない（開発者モードか管理者が要る）")
        aside = _aside(link)
        assert restore_unplaced(link) == aside
        assert link.is_symlink()
        assert link.resolve() == made.resolve()

    def test_a_leftover_taken_by_someone_else_moves_on_to_the_next(
        self, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 並べた後に別の手が先に戻すと、その候補の改名は「無い」で落ちる 落ちたまま諦めると、
        # 残った候補が名前の無いまま残り、読み込みも起動も止まる
        older = _aside(made)
        newer = made.with_name(f"{made.name}.fedcba98{atomic.ASIDE_SUFFIX}")
        newer.write_bytes(older.read_bytes())
        real = atomic._rename_new
        taken: list[Path] = []

        def someone_else_first(source: Path, destination: Path) -> None:
            if not taken:
                taken.append(source)
                source.unlink()
                raise FileNotFoundError(source)
            real(source, destination)

        monkeypatch.setattr(atomic, "_rename_new", someone_else_first)
        restored = restore_unplaced(made)
        assert restored is not None and restored != taken[0]
        assert made.exists()

    def test_a_result_place_that_cannot_be_checked_is_an_input_error(
        self, made: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 権限の無いフォルダで止まると、JSON を返さずに終了コード 1（不具合）で落ちる
        from sashimono.cli import commands

        def denied(_path: Path) -> object:
            raise PermissionError("見る権限が無い")

        monkeypatch.setattr(commands, "expect_now", denied)
        code = main(["--json-out", str(made.with_name("結果.json")), "ops"])
        assert code == int(Exit.IO)
        assert json.loads(capsys.readouterr().out)["status"] == "io_error"

    def test_a_project_place_that_cannot_be_checked_is_an_input_error(
        self, cli: Run, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 書く先を見る所の失敗も同じ 作品に何も書いていないのに不具合と読まれる
        from sashimono.cli import commands

        def denied(_path: Path) -> object:
            raise PermissionError("見る権限が無い")

        monkeypatch.setattr(commands, "expect_now", denied)
        outcome = cli("new", tmp_path / "新しい.sme")
        assert outcome.status == "io_error"
        assert outcome.exit is Exit.IO


class TestALeftoverThatCannotBePutBack:
    """退けた作品を戻せないときは書かずに止め、退けた場所を知らせる（PR #565 の 3 回目の指摘）"""

    def test_new_does_not_write_over_an_empty_name(
        self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """戻せないまま進めると、元の名前が空なので新しい作品を書き、前の作品が名前無しで残る

        終了コードは入出力の失敗（5） 断り（3）は直し方が引数にある時に使う この失敗は
        ファイルの状態（権限・使用中）で起きるので、壊れた作品を読めないときと同じ番号にする
        """
        before = made.read_bytes()
        aside = _aside(made)

        def refused(_source: Path, _destination: Path) -> None:
            raise PermissionError("ウイルス対策が掴んでいる")

        monkeypatch.setattr(atomic, "_rename_new", refused)
        outcome = cli("new", made, "--overwrite")
        assert outcome.status == "io_error", outcome.message
        assert outcome.exit is Exit.IO
        assert str(aside) in outcome.message
        assert not made.exists()
        assert aside.read_bytes() == before

    def test_reading_stops_too(self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        # 読む側も、戻せない訳と退けた場所を出す 「開けない」だけだと作品を探せない
        aside = _aside(made)

        def refused(_source: Path, _destination: Path) -> None:
            raise PermissionError("使用中")

        monkeypatch.setattr(atomic, "_rename_new", refused)
        outcome = cli("info", made)
        assert outcome.status == "io_error"
        assert str(aside) in outcome.message

    def test_a_folder_that_cannot_be_listed_is_not_read_as_no_leftover(
        self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 探せないのを「候補なし」と読むと、退けた作品があるのに空の名前へ新しく書く
        _aside(made)

        def denied(_path: object) -> object:
            raise PermissionError("フォルダを読む権限が無い")

        monkeypatch.setattr(os, "scandir", denied)
        outcome = cli("new", made, "--overwrite")
        assert outcome.status == "io_error"
        assert not made.exists()


class _UnreadableEntry:
    """並べられたが、中を調べると失敗する候補（権限・EIO） 消えたのではない"""

    def __init__(self, path: Path) -> None:
        self.path = str(path)
        self.name = path.name

    def is_symlink(self) -> bool:
        return False

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        del follow_symlinks
        raise OSError(5, "入出力の失敗（EIO）")

    def stat(self, *, follow_symlinks: bool = True) -> object:
        del follow_symlinks
        raise OSError(5, "入出力の失敗（EIO）")


class _Listing:
    def __init__(self, entries: list[_UnreadableEntry]) -> None:
        self.entries = entries

    def __enter__(self) -> list[_UnreadableEntry]:
        return self.entries

    def __exit__(self, *_exc: object) -> None:
        return None


class TestACandidateThatCannotBeExamined:
    """PR #565 の 4 回目の指摘 消えた以外の調べの失敗を「退けた物は無い」と読まない"""

    def test_new_does_not_write_when_a_candidate_cannot_be_examined(
        self, cli: Run, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """候補を調べられないのを飛ばすと、候補が 1 つのとき空の名前へ新しい作品を書く"""
        aside = _aside(made)
        monkeypatch.setattr(os, "scandir", lambda _folder: _Listing([_UnreadableEntry(aside)]))
        outcome = cli("new", made, "--overwrite")
        assert outcome.status == "io_error", outcome.message
        assert str(aside) in outcome.message
        assert not made.exists()

    def test_a_name_that_cannot_be_examined_is_not_read_as_empty(
        self, made: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # lexists は調べの失敗も「無い」と答える それで戻しに行くと、見えないだけの作品の前へ
        # 古い物を戻そうとする
        real = Path.lstat

        def denied(self: Path) -> os.stat_result:
            if self == made:
                raise PermissionError("見る権限が無い")
            return real(self)

        monkeypatch.setattr(Path, "lstat", denied)
        with pytest.raises(atomic.AsideRestoreError):
            atomic.find_aside(made)
