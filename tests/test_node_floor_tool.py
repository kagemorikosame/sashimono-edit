"""tools/node_floor.py（SDK が求める Node.js の下限を修正版へ上げる #586）

週に 1 度の GitHub Actions が無人で走らせ、書き換えた物をそのまま PR にする
選ぶ版を誤ると、修正前の版を下限にしたり、人が決めるはずの次の系列へ勝手に移ったりする
"""

from __future__ import annotations

import http.client
import io
import json
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import node_floor  # noqa: E402


def _index() -> list[dict[str, Any]]:
    # nodejs.org/dist/index.json の形（新しい順） 使う欄だけを持たせる
    return [
        {"version": "v27.3.0", "date": "2026-12-09", "security": True},
        {"version": "v26.16.0", "date": "2026-12-20", "security": False},
        {"version": "v26.15.0", "date": "2026-12-07", "security": True},
        {"version": "v26.14.0", "date": "2026-11-30", "security": False},
        {"version": "v26.13.1", "date": "2026-11-10", "security": True},
        {"version": "v24.24.0", "date": "2026-12-07", "security": True},
    ]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    # 実物の 3 つのファイルを写して書き換える 形が実物から離れると、道具だけ通って CI で落ちる
    for relative in (node_floor.PACKAGE, node_floor.LOCK, node_floor.README):
        target = tmp_path / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / relative, target)
    return tmp_path


def _set_floor(root: Path, version: str) -> None:
    now = ".".join(map(str, node_floor.current_floor(root)))
    node_floor.write_floor(root, node_floor.parse_version(now), node_floor.parse_version(version))


class TestChoosing:
    def test_only_security_releases_of_the_same_major_are_newer(self) -> None:
        # 印の無い版や次の系列（27）を選ぶと、修正でない版上げや系列の乗り換えを勝手にする
        fixes = node_floor.newer_fixes(_index(), (26, 13, 1))
        assert [release.text for release in fixes] == ["26.15.0"]

    def test_nothing_to_do_at_the_newest_fix(self) -> None:
        # 毎週同じ版の PR を作り直さない
        assert node_floor.newer_fixes(_index(), (26, 15, 0)) == []

    def test_odd_versions_are_skipped(self) -> None:
        # 夜間版などの形の違う版で止まると、週に 1 度の確かめがずっと落ちたままになる
        index = [*_index(), {"version": "v26.99.0-nightly", "security": True}, {"date": "x"}]
        assert [r.text for r in node_floor.newer_fixes(index, (26, 13, 1))] == ["26.15.0"]


class TestWriting:
    def test_update_raises_all_three_places(self, repo: Path, tmp_path: Path) -> None:
        # 1 か所でも古いまま残ると、npm ci か README のどちらかが修正前の版を認める
        _set_floor(repo, "26.13.1")
        index = tmp_path / "index.json"
        index.write_text(json.dumps(_index()), encoding="utf-8")
        output = tmp_path / "out.txt"
        body = tmp_path / "body.md"
        args = ["update", "--index", str(index), "--root", str(repo)]
        args += ["--github-output", str(output), "--body", str(body)]
        assert node_floor.main(args) == 0
        assert node_floor.current_floor(repo) == (26, 15, 0)
        lock = json.loads((repo / node_floor.LOCK).read_text(encoding="utf-8"))
        assert lock["packages"][""]["engines"]["node"] == ">=26.15.0"
        assert "| 対応する Node.js | 26.15.0 以上" in (repo / node_floor.README).read_text(
            encoding="utf-8"
        )
        assert output.read_text(encoding="utf-8") == "version=26.15.0\n"
        text = body.read_text(encoding="utf-8")
        assert "https://nodejs.org/en/blog/release/v26.15.0" in text
        # PR の本文も句点を使わない決まりの中にある
        assert "。" not in text

    def test_check_does_not_write(self, repo: Path, tmp_path: Path) -> None:
        # 確かめるだけのつもりで手元のファイルを変えない
        _set_floor(repo, "26.13.1")
        before = (repo / node_floor.PACKAGE).read_bytes()
        index = tmp_path / "index.json"
        index.write_text(json.dumps(_index()), encoding="utf-8")
        assert node_floor.main(["check", "--index", str(index), "--root", str(repo)]) == 0
        assert (repo / node_floor.PACKAGE).read_bytes() == before

    def test_nothing_is_written_when_up_to_date(self, repo: Path, tmp_path: Path) -> None:
        # 上げる先が無い週に、出力が空のままなら PR を作る段が飛ぶ
        _set_floor(repo, "26.15.0")
        index = tmp_path / "index.json"
        index.write_text(json.dumps(_index()), encoding="utf-8")
        output = tmp_path / "out.txt"
        args = ["update", "--index", str(index), "--root", str(repo)]
        assert node_floor.main([*args, "--github-output", str(output)]) == 0
        assert not output.exists()

    def test_a_rough_floor_is_refused(self, repo: Path) -> None:
        # 「>=26」のままだと、どの版から上げたのかが分からず、別の欄を書き換えかねない
        package = repo / node_floor.PACKAGE
        text = package.read_text(encoding="utf-8")
        now = ".".join(map(str, node_floor.current_floor(repo)))
        package.write_text(text.replace(f'">={now}"', '">=26"'), encoding="utf-8")
        with pytest.raises(ValueError):
            node_floor.current_floor(repo)

    def test_a_missing_readme_row_writes_nothing(self, repo: Path) -> None:
        # README の行が見つからないのに package.json だけ上げると、次の回は上げた後の
        # 下限を読んで「上げる先は無い」で終わり、README と lock が古いまま直らない
        _set_floor(repo, "26.13.1")
        readme = repo / node_floor.README
        readme.write_text("表を消した README\n", encoding="utf-8")
        before = {
            path: (repo / path).read_bytes() for path in (node_floor.PACKAGE, node_floor.LOCK)
        }
        with pytest.raises(ValueError):
            node_floor.write_floor(repo, (26, 13, 1), (26, 15, 0))
        assert {path: (repo / path).read_bytes() for path in before} == before

    def test_a_failed_write_puts_back_what_was_written(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 3 つ目を途中まで書いた所で落ちたら、壊れた中身を残さず、先に書いた 2 つも元へ戻す
        # そのうえで次の回は 3 つとも上げられる
        _set_floor(repo, "26.13.1")
        paths = [repo / node_floor.PACKAGE, repo / node_floor.LOCK, repo / node_floor.README]
        before = {path: path.read_bytes() for path in paths}
        real = Path.write_bytes

        def write_bytes(self: Path, data: bytes) -> int:
            if self.name.startswith(paths[2].name):
                real(self, data[: len(data) // 2])
                raise OSError("書く途中でディスクがいっぱいになった")
            return real(self, data)

        monkeypatch.setattr(Path, "write_bytes", write_bytes)
        with pytest.raises(OSError, match="ディスク"):
            node_floor.write_floor(repo, (26, 13, 1), (26, 15, 0))
        monkeypatch.undo()
        assert {path: path.read_bytes() for path in paths} == before
        leftovers = list(repo.rglob("*.node-floor.tmp"))
        assert leftovers == []
        node_floor.write_floor(repo, (26, 13, 1), (26, 15, 0))
        assert node_floor.current_floor(repo) == (26, 15, 0)
        readme = paths[2].read_text(encoding="utf-8")
        assert "| 対応する Node.js | 26.15.0 以上" in readme

    def test_a_failed_restore_names_the_broken_files(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 戻すのにも失敗したのを黙ると、半端な下限のまま次の回が「上げる先は無い」で終わる
        _set_floor(repo, "26.13.1")
        package = repo / node_floor.PACKAGE
        readme = repo / node_floor.README
        real = Path.replace
        calls: list[str] = []

        def replace(self: Path, target: Any) -> Path:
            calls.append(str(target))
            # README で落とし、そのあと package.json を戻す所でも落とす
            if Path(target) == readme or (Path(target) == package and len(calls) > 3):
                raise OSError("入れ替えられない")
            return real(self, target)

        monkeypatch.setattr(Path, "replace", replace)
        with pytest.raises(OSError, match="元へ戻せなかった") as caught:
            node_floor.write_floor(repo, (26, 13, 1), (26, 15, 0))
        assert str(package) in str(caught.value)


class TestLocal:
    def test_a_tree_without_the_sdk_parts_is_skipped(self, repo: Path) -> None:
        # CI は verify.py を Node.js を入れる前に走らせる ランナーに前からある別の系列の
        # 版で落とすと、SDK を使っていないのに検証が通らない
        assert node_floor.check_local(repo) == 0

    @pytest.mark.parametrize(("version", "code"), [("v26.13.1", 1), ("v26.15.0", 0)])
    def test_an_old_node_fails_where_the_sdk_is_installed(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch, version: str, code: int
    ) -> None:
        # 修正前の Node.js で SDK を試したまま、手元の検証が「すべて通過」と出ないように
        _set_floor(repo, "26.15.0")
        (repo / node_floor.PACKAGE).parent.joinpath("node_modules").mkdir()
        monkeypatch.setattr(shutil, "which", lambda name: "node")

        def run(*args: Any, **kwargs: Any) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(args, 0, stdout=f"{version}\n", stderr="")

        monkeypatch.setattr(subprocess, "run", run)
        assert node_floor.check_local(repo) == code

    def test_a_missing_node_fails_where_the_sdk_is_installed(
        self, repo: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 部品は入っているのに node が無いのは、PATH が壊れているか別の木を見ている
        (repo / node_floor.PACKAGE).parent.joinpath("node_modules").mkdir()
        monkeypatch.setattr(shutil, "which", lambda name: None)
        assert node_floor.check_local(repo) == 1


def test_the_workflow_retries_only_the_missing_steps() -> None:
    # ブランチがあるだけで終えると、前の回が push の後に落ちたとき PR も CI も無いまま残る
    # 閉じた PR を作り直すと、人が要らないと決めた物が毎週戻ってくる
    workflow = (ROOT / ".github" / "workflows" / "node-floor.yml").read_text(encoding="utf-8")
    assert "gh pr list --head" in workflow
    assert "--state all" in workflow
    assert "gh run list --workflow ci.yml --commit" in workflow
    assert "exit 0" not in workflow


def test_the_workflow_runs_only_main_and_supersedes_old_prs() -> None:
    # 別のブランチのコードを書く権限のトークンで動かさない 古い版の PR を残すと、
    # 後からそちらをマージしたときに下限が戻る
    workflow = (ROOT / ".github" / "workflows" / "node-floor.yml").read_text(encoding="utf-8")
    assert "if: github.ref == 'refs/heads/main'" in workflow
    assert "ref: main" in workflow
    assert 'startswith(\\"deps/node-\\")' in workflow
    # 閉じるのは置き換える PR が開いているときだけ 人が新しい方を閉じたのに古い方まで
    # 閉じると、開いた更新が 1 つも無くなり、閉じた PR は作り直さないので戻らない
    assert workflow.index('if [ "$state" = OPEN ]') < workflow.index("gh pr close")


class TestIndex:
    def test_an_index_without_security_marks_fails(self) -> None:
        # 一覧の形が変わって印が消えると、どの版も修正版に見えず黙って何もしなくなる
        index = [{"version": "v26.20.0", "date": "2027-01-01"}]
        with pytest.raises(ValueError, match="security"):
            node_floor.newer_fixes(index, (26, 15, 0))

    @pytest.mark.parametrize("failure", ["timeout", "incomplete", "cut"])
    def test_a_transient_failure_is_retried(
        self, monkeypatch: pytest.MonkeyPatch, failure: str
    ) -> None:
        # 一時的な不調で週に 1 度の確かめを落とすと、修正版が出ても 1 週間気付かない
        # 時間切れのほか、本文が途中で切れた応答（長さがあれば IncompleteRead、
        # 無ければ途中までの JSON）も取り直す
        calls: list[object] = []
        whole = json.dumps(_index()).encode("utf-8")

        class Response:
            def __init__(self, body: bytes) -> None:
                self.body = body

            def __enter__(self) -> io.BytesIO:
                if failure == "incomplete" and self.body != whole:
                    raise http.client.IncompleteRead(self.body)
                return io.BytesIO(self.body)

            def __exit__(self, *args: object) -> None:
                return None

        def urlopen(request: object, timeout: float) -> Response:
            calls.append(request)
            if len(calls) < 3:
                if failure == "timeout":
                    raise TimeoutError("時間切れ")
                return Response(whole[: len(whole) // 2])
            return Response(whole)

        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        monkeypatch.setattr(time, "sleep", lambda seconds: None)
        assert node_floor.load_index("https://example.invalid/index.json") == _index()
        assert len(calls) == 3

    def test_a_lasting_failure_is_raised(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # 取り直しても駄目なら実行を落とし、GitHub の失敗の知らせで気付けるようにする
        def urlopen(request: object, timeout: float) -> object:
            raise TimeoutError("時間切れ")

        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        monkeypatch.setattr(time, "sleep", lambda seconds: None)
        with pytest.raises(TimeoutError):
            node_floor.load_index("https://example.invalid/index.json")
