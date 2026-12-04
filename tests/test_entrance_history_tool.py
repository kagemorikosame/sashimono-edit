"""入口の記録を手元に積む道具（tools/entrance_history.py #576）

gh api は偽物に差し替える 本物の GitHub へは行かない 確かめるのは、同じ日を重ねないこと・
14 日より前の値を残すこと・権限の無い鍵で分かる言葉で止まって記録を書かないこと・
下書きや配る zip でない物を数えないこと・週ごとの増えを取り違えないこと
"""

from __future__ import annotations

import datetime
import importlib.util
import json
import os
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
REPO = "owner/repo"


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location(
        "entrance_history", ROOT / "tools" / "entrance_history.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _days(key: str, start: str, counts: Sequence[int]) -> dict[str, Any]:
    """traffic/views か traffic/clones の返り ``start`` から 1 日ずつ"""
    first = datetime.date.fromisoformat(start)
    items = [
        {
            "timestamp": f"{(first + datetime.timedelta(days=i)).isoformat()}T00:00:00Z",
            "count": count,
            "uniques": max(count - 1, 0),
        }
        for i, count in enumerate(counts)
    ]
    return {
        "count": sum(counts),
        "uniques": sum(item["uniques"] for item in items),
        key: items,
    }


def _release(tag: str, zips: int, *, draft: bool = False) -> dict[str, Any]:
    version = tag.removeprefix("v")
    return {
        "tag_name": tag,
        "draft": draft,
        "assets": [
            {"name": f"SashimonoEdit-{version}-windows-x64.zip", "download_count": zips},
            # 配る zip でない物 自動更新の目録とソースは数えない
            {"name": "update.json", "download_count": 500},
            {"name": "ffmpeg-8.1.2.tar.xz", "download_count": 7},
        ],
    }


@dataclass
class FakeApi:
    """gh api の偽物 道ごとの返りを持ち、呼ばれた引数を残す"""

    views: dict[str, Any] = field(default_factory=lambda: _days("views", "2026-11-20", [1, 2, 3]))
    clones: dict[str, Any] = field(default_factory=lambda: _days("clones", "2026-11-20", [10]))
    referrers: list[dict[str, Any]] = field(
        default_factory=lambda: [
            {"referrer": "github.com", "count": 3, "uniques": 3},
            {"referrer": "Google", "count": 5, "uniques": 2},
        ]
    )
    paths: list[dict[str, Any]] = field(
        default_factory=lambda: [{"path": "/owner/repo", "title": "Overview", "count": 4}]
    )
    #: ``--paginate`` の返り ページごとの配列
    pages: list[list[dict[str, Any]]] = field(
        default_factory=lambda: [[_release("v0.2.8", 4)], [_release("v0.2.7", 10)]]
    )
    #: 断るときの標準エラー（None なら返す）
    refuse: str | None = None
    calls: list[list[str]] = field(default_factory=list)

    def __call__(self, arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
        args = list(arguments)
        self.calls.append(args)
        if self.refuse is not None and "traffic" in args[-1]:
            return subprocess.CompletedProcess(args, 1, "", self.refuse)
        path = args[-1].removeprefix(f"repos/{REPO}/")
        answers: dict[str, Any] = {
            "traffic/views": self.views,
            "traffic/clones": self.clones,
            "traffic/popular/referrers": self.referrers,
            "traffic/popular/paths": self.paths,
        }
        if path.startswith("releases"):
            assert "--paginate" in args
            text = "".join(json.dumps(page) for page in self.pages)
            return subprocess.CompletedProcess(args, 0, text, "")
        return subprocess.CompletedProcess(args, 0, json.dumps(answers[path]), "")


def _at(day: str, hour: int = 12) -> datetime.datetime:
    return datetime.datetime.fromisoformat(f"{day}T{hour:02d}:00:00+00:00")


def _record(tool: ModuleType, folder: Path, api: FakeApi, day: str, hour: int = 12) -> int:
    code: int = tool.record(folder, run=api, now=lambda: _at(day, hour), repository=REPO)
    return code


def _history(tool: ModuleType, folder: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads((folder / tool.HISTORY_NAME).read_text(encoding="utf-8"))
    return data


class TestRecord:
    def test_it_keeps_the_four_traffic_kinds_and_zip_downloads(
        self, tool: ModuleType, tmp_path: Path
    ) -> None:
        """traffic の 4 種と版ごとの配る zip を日付つきで残す 欠けると後で効き目を比べられない"""
        api = FakeApi()
        assert _record(tool, tmp_path, api, "2026-11-22") == 0
        data = _history(tool, tmp_path)
        assert data["schema"] == tool.SCHEMA and data["repository"] == REPO
        assert data["daily"]["2026-11-21"] == {
            "views": 2,
            "views_uniques": 1,
        }
        assert data["daily"]["2026-11-20"]["clones"] == 10
        shot = data["snapshots"]["2026-11-22"]
        assert shot["taken_at"] == "2026-11-22T12:00:00.000000+00:00"
        assert [item["referrer"] for item in shot["referrers"]] == ["github.com", "Google"]
        assert shot["paths"][0]["path"] == "/owner/repo"
        assert shot["views_14d"] == {"count": 6, "uniques": 3}
        # 2 ページ目の版も数える 1 ページ目だけだと 100 を超えた版の数が消える
        assert shot["downloads"] == {
            "v0.2.8": {"SashimonoEdit-0.2.8-windows-x64.zip": 4},
            "v0.2.7": {"SashimonoEdit-0.2.7-windows-x64.zip": 10},
        }

    def test_the_same_day_twice_does_not_stack(self, tool: ModuleType, tmp_path: Path) -> None:
        """同じ日に 2 回打つと、日ごとの行もその日のまとめも 1 つのまま

        重ねると週の和が 2 倍になり、直した後の伸びを取り違える
        """
        api = FakeApi()
        assert _record(tool, tmp_path, api, "2026-11-22", hour=1) == 0
        # 今日の値は取るたびに増える 後の値を残す
        api.views = _days("views", "2026-11-20", [1, 2, 9])
        assert _record(tool, tmp_path, api, "2026-11-22", hour=23) == 0
        data = _history(tool, tmp_path)
        assert list(data["daily"]) == ["2026-11-20", "2026-11-21", "2026-11-22"]
        assert data["daily"]["2026-11-22"]["views"] == 9
        assert list(data["snapshots"]) == ["2026-11-22"]
        assert data["snapshots"]["2026-11-22"]["taken_at"].startswith("2026-11-22T23")

    def test_a_day_written_by_another_run_while_fetching_is_kept(
        self, tool: ModuleType, tmp_path: Path
    ) -> None:
        """取っている間に別の record が別の日を書いた

        読んだ時の記録で書き戻すと、その日のまとめが消える
        """
        api = FakeApi()
        other = FakeApi()
        original = api.__call__

        def fetch_while_another_run_writes(arguments: Sequence[str]) -> Any:
            if list(arguments)[-1].endswith("traffic/views"):
                # 先に読んだ後、取る途中で別の実行が前の日を書き終える
                assert _record(tool, tmp_path, other, "2026-11-21") == 0
            return original(arguments)

        code = tool.record(
            tmp_path,
            run=fetch_while_another_run_writes,
            now=lambda: _at("2026-11-22"),
            repository=REPO,
        )
        assert code == 0
        assert list(_history(tool, tmp_path)["snapshots"]) == ["2026-11-21", "2026-11-22"]

    def test_an_older_fetch_written_later_keeps_the_newer_snapshot(self, tool: ModuleType) -> None:
        """同じ日に 12 時に取った値が、13 時に取った値の後に書かれた

        取るのは鍵の外なので起こる 古い方で置き換えると zip の合計が減り、次の週の増えが大きく出る
        日ごとの値は大きい方を残すまま、新しい日はいつもどおり足す
        """
        history: dict[str, Any] = tool.empty_history(REPO)
        newer = {"taken_at": "2026-11-22T13:00:00+00:00", "downloads": {"v0.2.8": {"z": 120}}}
        history["snapshots"] = {"2026-11-22": newer}
        history["daily"] = {"2026-11-22": {"views": 5}}
        older = {
            "daily": {"2026-11-22": {"views": 9}, "2026-11-23": {"views": 1}},
            "snapshot": {
                "taken_at": "2026-11-22T12:00:00+00:00",
                "downloads": {"v0.2.8": {"z": 100}},
            },
        }
        added, replaced = tool.merge(history, older, "2026-11-22")
        assert history["snapshots"]["2026-11-22"] is newer and replaced is False
        assert history["daily"]["2026-11-22"]["views"] == 9
        assert added == 1 and "2026-11-23" in history["daily"]

    def test_two_fetches_in_the_same_second_keep_their_order(
        self, tool: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """12:00:00.900 の 120 回を先に書き、12:00:00.100 の 100 回が後から書かれた

        秒で切ると 2 つの時刻が等しくなり、後から書いた古い 100 回で置き換える
        出す数も書いた方にする
        """
        newer = FakeApi(pages=[[_release("v0.2.8", 120)]])
        older = FakeApi(pages=[[_release("v0.2.8", 100)]])
        late = datetime.datetime.fromisoformat("2026-11-22T12:00:00.900000+00:00")
        early = datetime.datetime.fromisoformat("2026-11-22T12:00:00.100000+00:00")
        assert tool.record(tmp_path, run=newer, now=lambda: late, repository=REPO) == 0
        capsys.readouterr()
        assert tool.record(tmp_path, run=older, now=lambda: early, repository=REPO) == 0
        shot = _history(tool, tmp_path)["snapshots"]["2026-11-22"]
        assert tool.zip_total(shot) == 120
        out = capsys.readouterr().out
        assert "配る zip のダウンロードの合計 120" in out and "置き換えた" not in out

    def test_a_history_kept_in_whole_seconds_still_reads(self, tool: ModuleType) -> None:
        # 前の版は秒までしか書いていない 読めなくなると、前に取ったまとめと比べられない
        history: dict[str, Any] = tool.empty_history(REPO)
        history["snapshots"] = {"2026-11-22": {"taken_at": "2026-11-22T12:00:00+00:00"}}
        later = {"taken_at": "2026-11-22T12:00:00.500000+00:00"}
        _added, replaced = tool.merge(history, {"daily": {}, "snapshot": later}, "2026-11-22")
        assert history["snapshots"]["2026-11-22"] is later and replaced is True

    def test_a_newer_fetch_replaces_the_snapshot(self, tool: ModuleType) -> None:
        # 置き換えなくすると、同じ日に打ち直しても朝の値のまま残る
        history: dict[str, Any] = tool.empty_history(REPO)
        history["snapshots"] = {"2026-11-22": {"taken_at": "2026-11-22T01:00:00+00:00"}}
        newer = {"taken_at": "2026-11-22T23:00:00+00:00"}
        _added, replaced = tool.merge(history, {"daily": {}, "snapshot": newer}, "2026-11-22")
        assert history["snapshots"]["2026-11-22"] is newer and replaced is True

    def test_the_history_is_written_durably(
        self, tool: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 14 日より前の値は取り直せない 電源が落ちて中身の無いファイルに置き換わると戻せない
        seen: list[bool] = []
        original = tool.write_atomic

        def spy(path: Path, text: str, **options: Any) -> None:
            seen.append(bool(options.get("durable")))
            original(path, text, **options)

        monkeypatch.setattr(tool, "write_atomic", spy)
        assert _record(tool, tmp_path, FakeApi(), "2026-11-22") == 0
        assert seen == [True]

    def test_days_older_than_the_window_are_kept(self, tool: ModuleType, tmp_path: Path) -> None:
        """GitHub は 14 日より前を返さない 返らない日を消すと、直す前の値が手元からも消える"""
        api = FakeApi()
        assert _record(tool, tmp_path, api, "2026-11-22") == 0
        api.views = _days("views", "2026-12-10", [4])
        api.clones = _days("clones", "2026-12-10", [1])
        assert _record(tool, tmp_path, api, "2026-12-10") == 0
        data = _history(tool, tmp_path)
        assert data["daily"]["2026-11-20"]["views"] == 1
        assert data["daily"]["2026-12-10"]["views"] == 4
        assert list(data["snapshots"]) == ["2026-11-22", "2026-12-10"]

    def test_a_day_cut_at_the_window_edge_does_not_shrink(
        self, tool: ModuleType, tmp_path: Path
    ) -> None:
        # 窓の端の日は途中までしか数えられていないことがある 後の値で上書きすると減る
        api = FakeApi()
        assert _record(tool, tmp_path, api, "2026-11-22") == 0
        api.views = _days("views", "2026-11-20", [0, 2, 3])
        assert _record(tool, tmp_path, api, "2026-11-23") == 0
        assert _history(tool, tmp_path)["daily"]["2026-11-20"]["views"] == 1

    def test_the_day_follows_utc_like_traffic(self, tool: ModuleType, tmp_path: Path) -> None:
        # traffic は UTC の日で区切る 手元の時計の日で取ると、日本の朝に打った分が前の日の
        # まとめと別の日になり、同じ UTC の日に 2 つのまとめができる
        api = FakeApi()
        jst = datetime.timezone(datetime.timedelta(hours=9))
        morning = datetime.datetime(2026, 11, 23, 8, 0, tzinfo=jst)
        assert tool.record(tmp_path, run=api, now=lambda: morning, repository=REPO) == 0
        assert list(_history(tool, tmp_path)["snapshots"]) == ["2026-11-22"]

    def test_drafts_are_not_counted(self, tool: ModuleType, tmp_path: Path) -> None:
        # 下書きは持ち主にしか見えない 数えると、公開前の版の列ができて週の増えの並びが崩れる
        api = FakeApi(pages=[[_release("v0.2.9", 0, draft=True), _release("v0.2.8", 4)]])
        assert _record(tool, tmp_path, api, "2026-11-22") == 0
        downloads = _history(tool, tmp_path)["snapshots"]["2026-11-22"]["downloads"]
        assert list(downloads) == ["v0.2.8"]


class TestNoAccess:
    @pytest.mark.parametrize(
        "detail",
        [
            "gh: Must have push access to repository (HTTP 403)",
            "gh: Resource not accessible by personal access token (HTTP 403)",
        ],
    )
    def test_a_key_without_access_stops_in_plain_words(
        self, tool: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], detail: str
    ) -> None:
        """GitHub の返りの英語だけでは、どの鍵に何の権限を足せばよいかが分からない

        半端に書くと、traffic の欠けた日がダウンロード数だけで記録に残る
        """
        api = FakeApi(refuse=detail)
        assert _record(tool, tmp_path, api, "2026-11-22") == 1
        out = capsys.readouterr().out
        assert "push できる人の鍵でしか読めない" in out
        assert "Administration" in out and "記録は書いていない" in out
        assert detail in out
        assert not (tmp_path / tool.HISTORY_NAME).exists()

    def test_a_wrong_repository_name_is_not_called_a_key_problem(
        self, tool: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """名前の打ち間違いで 404 が返ったのに鍵の権限の話をすると、権限を足しても直らない"""
        api = FakeApi(refuse="gh: Not Found (HTTP 404)")
        assert _record(tool, tmp_path, api, "2026-11-22") == 1
        out = capsys.readouterr().out
        assert f"リポジトリ {REPO} が見つからない" in out
        assert "REPOSITORY_URL" in out
        assert "push できる人の鍵" not in out
        assert not (tmp_path / tool.HISTORY_NAME).exists()

    def test_the_old_history_is_left_as_it_was(self, tool: ModuleType, tmp_path: Path) -> None:
        # 取れなかった回に書き直すと、前に積んだ値が消えるか崩れる
        assert _record(tool, tmp_path, FakeApi(), "2026-11-22") == 0
        before = (tmp_path / tool.HISTORY_NAME).read_bytes()
        assert _record(tool, tmp_path, FakeApi(refuse="(HTTP 403)"), "2026-11-29") == 1
        assert (tmp_path / tool.HISTORY_NAME).read_bytes() == before

    def test_a_logged_out_gh_says_so(
        self, tool: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 権限の話をすると、ログインし直せば済むのに鍵の権限を探し回る
        api = FakeApi(refuse="To get started with GitHub CLI, please run:  gh auth login")
        assert _record(tool, tmp_path, api, "2026-11-22") == 1
        assert "gh にログインしていない" in capsys.readouterr().out

    def test_a_broken_history_is_not_overwritten(
        self, tool: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """読めない記録を空として書き直すと、取り直せない 14 日より前の値が消える"""
        path = tmp_path / tool.HISTORY_NAME
        path.write_text("{壊れた", encoding="utf-8")
        api = FakeApi()
        assert _record(tool, tmp_path, api, "2026-11-22") == 1
        assert "書き直さずに止めた" in capsys.readouterr().out
        assert path.read_text(encoding="utf-8") == "{壊れた"
        # 取りに行く前に止める
        assert api.calls == []


class TestWeekly:
    @staticmethod
    def _history(tool: ModuleType) -> dict[str, Any]:
        history: dict[str, Any] = tool.empty_history(REPO)
        # 2026-11-16 は月曜
        history["daily"] = {
            "2026-11-16": {"views": 1, "views_uniques": 1, "clones": 5, "clones_uniques": 2},
            "2026-11-20": {"views": 2, "views_uniques": 2},
            "2026-11-24": {"views": 7, "views_uniques": 3},
        }

        def shot(total: int, referrers: list[tuple[str, int]]) -> dict[str, Any]:
            return {
                "downloads": {"v0.2.8": {"SashimonoEdit-0.2.8-windows-x64.zip": total}},
                "referrers": [{"referrer": n, "count": c, "uniques": c} for n, c in referrers],
            }

        history["snapshots"] = {
            "2026-11-18": shot(100, [("github.com", 3)]),
            "2026-11-25": shot(130, [("a", 1), ("Google", 9), ("github.com", 4), ("b", 2)]),
        }
        return history

    def test_downloads_grow_from_the_last_value_before_the_week(self, tool: ModuleType) -> None:
        """ダウンロード数は積み上がる値 合計をそのまま出すと、週の伸びに見えて効きを取り違える"""
        rows = tool.weekly_rows(self._history(tool), 12)
        assert [row["週"] for row in rows] == ["2026-11-16〜11-22", "2026-11-23〜11-29"]
        assert rows[0]["zip の増え"] == "—" and rows[0]["zip の合計"] == "100"
        assert rows[1]["zip の増え"] == "30" and rows[1]["zip の合計"] == "130"

    def test_a_removed_zip_is_not_shown_as_a_drop(self, tool: ModuleType) -> None:
        """前の週にあった zip が消えた週は増えを出さない

        合計の差を出すと、A（100）が消えて B が 50 から 80 になった週を -70 と出し、B の 30 の
        増えも隠れる
        """
        history: dict[str, Any] = tool.empty_history(REPO)
        a, b = "SashimonoEdit-0.2.7-windows-x64.zip", "SashimonoEdit-0.2.8-windows-x64.zip"
        history["snapshots"] = {
            "2026-11-18": {"downloads": {"v0.2.7": {a: 100}, "v0.2.8": {b: 50}}},
            "2026-11-25": {"downloads": {"v0.2.8": {b: 80}}},
        }
        rows = tool.weekly_rows(history, 12)
        assert rows[1]["zip の増え"] == "—" and rows[1]["zip の合計"] == "80"

    def test_a_reuploaded_zip_whose_count_fell_is_not_compared(self, tool: ModuleType) -> None:
        # 消して上げ直すと数は 0 から数え直す 差を出すと減りに見える
        before = {"downloads": {"v0.2.8": {"SashimonoEdit-0.2.8-windows-x64.zip": 50}}}
        after = {"downloads": {"v0.2.8": {"SashimonoEdit-0.2.8-windows-x64.zip": 3}}}
        assert tool.zip_growth(before, after) is None

    def test_a_new_version_counts_from_zero(self, tool: ModuleType) -> None:
        # 新しく出た版の zip は前の週に無い 0 から増えたと数えないと、出した週の増えが消える
        before = {"downloads": {"v0.2.8": {"SashimonoEdit-0.2.8-windows-x64.zip": 50}}}
        after = {
            "downloads": {
                "v0.2.8": {"SashimonoEdit-0.2.8-windows-x64.zip": 55},
                "v0.2.9": {"SashimonoEdit-0.2.9-windows-x64.zip": 20},
            }
        }
        assert tool.zip_growth(before, after) == 25

    def test_days_are_summed_within_the_week(self, tool: ModuleType) -> None:
        # 週をまたいで足すと、直した週と直す前の週の差が出ない
        rows = tool.weekly_rows(self._history(tool), 12)
        assert rows[0]["見た回数"] == "3" and rows[0]["日数"] == "2"
        assert rows[0]["clone"] == "5"
        assert rows[1]["見た回数"] == "7" and rows[1]["clone"] == "0"

    def test_the_top_referrers_come_first(self, tool: ModuleType) -> None:
        # 少ない順や並びのままだと、どこから来たかの主な所が表から落ちる
        rows = tool.weekly_rows(self._history(tool), 12)
        assert rows[1]["参照元（14 日分）"] == "Google 9・github.com 4・b 2"

    def test_only_the_last_weeks_are_shown(self, tool: ModuleType) -> None:
        # 古い週から並べて切ると、見たい今の週が落ちる
        rows = tool.weekly_rows(self._history(tool), 1)
        assert [row["週"] for row in rows] == ["2026-11-23〜11-29"]

    def test_the_table_prints_from_the_saved_history(
        self, tool: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 記録を読み違えると、打つたびに取った値が表に出ない
        assert _record(tool, tmp_path, FakeApi(), "2026-11-22") == 0
        capsys.readouterr()
        assert tool.weekly(tmp_path, 4, repository=REPO) == 0
        out = capsys.readouterr().out
        assert "| 週 | 日数 | 見た回数 |" in out
        assert "| 2026-11-16〜11-22 | 3 | 6 |" in out

    def test_no_history_says_to_record_first(
        self, tool: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # 空の表を出すと、置き場を取り違えたのか取っていないのかが分からない
        assert tool.weekly(tmp_path, 4, repository=REPO) == 1
        assert "先に record を打つ" in capsys.readouterr().out


class TestWhereItLives:
    def test_the_history_sits_in_the_users_state_folder(
        self, tool: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """参照元には他のサイトの名前が入る リポジトリの中に置くと、コミットして公開しかねない

        置き場の名前は userdirs から取る 各所で組み立てると改名のときに食い違う
        """
        monkeypatch.delenv(tool.ENV_HISTORY, raising=False)
        monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
        folder = tool.default_history()
        assert folder == tool.userdirs.state_root() / "entrance-history"
        assert folder.is_relative_to(tmp_path / "local")
        assert not folder.is_relative_to(ROOT)

    def test_the_folder_can_be_changed(
        self, tool: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 変えられないと、別のドライブへ控えを置きたい人が置き場ごと動かせない
        monkeypatch.setenv(tool.ENV_HISTORY, str(tmp_path / "別"))
        assert tool.default_history() == tmp_path / "別"

    def test_the_repository_comes_from_the_links(self, tool: ModuleType) -> None:
        # 名前を道具に書くと、リポジトリを移したときに古い所の traffic を読み続ける
        from sashimono.links import REPOSITORY_URL

        assert REPOSITORY_URL.endswith("/" + tool.repository_name())
        assert tool.repository_name().count("/") == 1


def _try_lock(path: Path) -> bool:
    """別の開き口から、待たずに鍵を取りに行く 取れたらすぐ外して真を返す"""
    with path.open("a+b") as handle:
        fileno = handle.fileno()
        if sys.platform == "win32":
            import msvcrt

            os.lseek(fileno, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fileno, msvcrt.LK_NBLCK, 1)
            except OSError:
                return False
            os.lseek(fileno, 0, os.SEEK_SET)
            msvcrt.locking(fileno, msvcrt.LK_UNLCK, 1)
            return True
        import fcntl

        try:
            fcntl.flock(fileno, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(fileno, fcntl.LOCK_UN)
        return True


class TestHeld:
    def test_a_second_writer_waits_until_the_first_lets_go(
        self, tool: ModuleType, tmp_path: Path
    ) -> None:
        """読み直しから書き終わりまで、別の record は待たされる

        待たせないと、2 つの record が同じ古い記録を読み直し、後に書いた方が先の日を消す
        待つ時間で順番を見ると、試験の機械が遅いときに鍵が無くても通るので、持っている間に
        別の開き口から待たずに取りに行き、取れないことを確かめる
        """
        with tool.held(tmp_path):
            assert not _try_lock(tmp_path / tool.LOCK_NAME)
        assert _try_lock(tmp_path / tool.LOCK_NAME)

    def test_the_lock_is_free_again_after_use(self, tool: ModuleType, tmp_path: Path) -> None:
        """使い終えた鍵は外れていて、次の record がすぐ取れる

        外し忘れると、次の週に打った record が 10 秒待って止まる
        """
        with tool.held(tmp_path):
            pass
        with tool.held(tmp_path):
            pass
        assert (tmp_path / tool.LOCK_NAME).exists()
