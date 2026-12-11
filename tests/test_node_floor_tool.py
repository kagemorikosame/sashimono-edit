"""tools/node_floor.py（SDK が求める Node.js の下限を修正版へ上げる #586）

週に 1 度の GitHub Actions が無人で走らせ、書き換えた物をそのまま PR にする
選ぶ版を誤ると、修正前の版を下限にしたり、人が決めるはずの次の系列へ勝手に移ったりする
"""

from __future__ import annotations

import json
import shutil
import sys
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
