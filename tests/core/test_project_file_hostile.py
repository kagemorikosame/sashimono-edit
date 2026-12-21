"""壊れた・細工した作品のファイル（``.sme``）を開いても、データを守れること（#515）

作品のファイルは人から渡され、0.2.8 からは外の AI（MCP）と CLI からも開ける 値の壊れ方は
``test_io_fuzz.py`` が辞書の段で押さえている ここはその手前の、バイト列から JSON にする段と、
開いたことで前からある物が変わらないことを見る

1. 異常終了しない 断るときは :class:`ProjectFileError` だけ 起動のときに渡された作品を開く所
   （``app.py``）はそれしか受けないので、ほかの例外が漏れると壊れた作品をダブルクリックした
   だけでソフトが起動しない
2. 資源を食い尽くさない 大きすぎるファイルは読み切る前に断る
3. 開くだけでは何も書かない 作品のファイルも横のファイルも、中身と時刻がそのまま
"""

from __future__ import annotations

import contextlib
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from sashimono.core.io import (
    ProjectFileError,
    bounded,
    load_project,
    project_to_dict,
    save_project,
    serialize,
)
from sashimono.core.model import Project

_SETTINGS = settings(
    max_examples=80,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)


def _state(folder: Path) -> dict[str, tuple[bytes, int]]:
    """フォルダの下のファイルの中身と更新時刻 開く前と後で比べる"""
    return {
        str(path.relative_to(folder)): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def _open_only_as_file_error(base: Path, data: bytes) -> None:
    """``data`` を作品として開き、ProjectFileError 以外を漏らさず、何も書かないことを確かめる"""
    folder = base / uuid.uuid4().hex[:8]
    folder.mkdir()
    path = folder / "作品.sme"
    path.write_bytes(data)
    (folder / "横の作品.sme").write_text("前からある作品", encoding="utf-8")
    before = _state(folder)
    with contextlib.suppress(ProjectFileError):
        load_project(path)
    assert _state(folder) == before, "開いただけで作品か横のファイルが変わった"


@pytest.fixture
def source(rich_project: Project) -> bytes:
    return json.dumps(project_to_dict(rich_project), ensure_ascii=False).encode("utf-8")


class TestBrokenBytes:
    @_SETTINGS
    @given(junk=st.binary(max_size=2048))
    def test_arbitrary_bytes_only_fail_as_file_errors(self, tmp_path: Path, junk: bytes) -> None:
        """作品でないファイル（拡張子を付け替えた物・別のソフトの物）を開くと、「開けない」と
        出ずにソフトごと落ちる
        """
        _open_only_as_file_error(tmp_path, junk)

    @_SETTINGS
    @given(data=st.data())
    def test_damaged_text_only_fails_as_a_file_error(
        self, tmp_path: Path, source: bytes, data: st.DataObject
    ) -> None:
        """書きかけで止まった作品や、ほかの道具で壊した作品は、JSON の字の段で壊れている
        数の欄に桁の多い数が入る・UTF-8 でない並びが混ざる・途中で切れる、のどれでも
        「開けない」で止まる
        """
        text = bytearray(source)
        pieces = st.sampled_from(
            [b"\xff", b"\xc3", b"9" * 5000, b"[" * 2000, b"NaN", b"1e400", b"\x00", b'"', b"}"]
        )
        for _ in range(data.draw(st.integers(1, 3))):
            position = data.draw(st.integers(0, len(text)))
            text[position:position] = data.draw(st.one_of(pieces, st.binary(max_size=8)))
        cut = data.draw(st.one_of(st.none(), st.integers(0, len(text))))
        _open_only_as_file_error(tmp_path, bytes(text[:cut]))


class TestFoundHoles:
    """#515 の試験で見つけた漏れ どれも ProjectFileError でない素の例外が漏れていた"""

    @pytest.mark.parametrize(
        "data",
        [
            # UnicodeDecodeError が漏れていた（文字の読みが OSError だけを受けていた）
            pytest.param(b"\xff\xfe{}", id="UTF-8 でない"),
            # 4300 桁を超える数は JSONDecodeError でない ValueError で来る
            pytest.param(b"1" * 5000, id="桁の多い数"),
            pytest.param(
                b'{"format": "sashimono-project", "version": ' + b"1" * 5000 + b"}",
                id="版の欄に桁の多い数",
            ),
        ],
    )
    def test_undecodable_files_are_file_errors(self, tmp_path: Path, data: bytes) -> None:
        """起動のときに渡された作品を開く所は ProjectFileError しか受けないので、ほかの例外が
        漏れると、壊れた作品をダブルクリックしただけでソフトが起動しない
        """
        path = tmp_path / "壊れた.sme"
        path.write_bytes(data)
        with pytest.raises(ProjectFileError, match="JSON として読めない"):
            load_project(path)

    def test_a_huge_file_is_refused_before_reading_it_all(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: bytes
    ) -> None:
        """作品と名乗る巨大なファイル（拡張子を付け替えた動画など）をまるごと読むと、開くだけで
        メモリを使い切って落ちる 上限を下げて、上限を超えた所で断ることを見る
        """
        path = tmp_path / "大きい.sme"
        path.write_bytes(source)
        monkeypatch.setattr(serialize, "PROJECT_SIZE_LIMIT", len(source) - 1)
        with pytest.raises(ProjectFileError, match="大きすぎる"):
            load_project(path)
        # ちょうど上限なら開ける 上限の比べ方を 1 つ取り違えると、上限ちょうどの作品を断る
        monkeypatch.setattr(serialize, "PROJECT_SIZE_LIMIT", len(source))
        assert load_project(path).name

    def test_a_huge_file_is_read_only_up_to_the_limit(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """上限を見る前にまるごと読むと、巨大なファイルを開くだけでメモリを使い切る 上限を 1 度の
        read で求めても、小さな作品で上限の領域を取りに行き、メモリの少ない機械で落ちる
        求めた量と読めた量を数え、どちらも上限の 1 つ先で止まることを見る（#563 の指摘）
        """
        path = tmp_path / "巨大.sme"
        path.write_bytes(b" " * 100_000)
        limit = 1000
        monkeypatch.setattr(serialize, "PROJECT_SIZE_LIMIT", limit)
        monkeypatch.setattr(bounded, "CHUNK", 64)
        asked: list[int] = []
        got: list[int] = []
        original = Path.open

        class Counted:
            """開いたファイルの読みを数える包み"""

            def __init__(self, handle: Any) -> None:
                self._handle = handle

            def __enter__(self) -> Counted:
                return self

            def __exit__(self, *_exc: object) -> None:
                self._handle.close()

            def read(self, size: int = -1) -> bytes:
                asked.append(size)
                data: bytes = self._handle.read(size)
                got.append(len(data))
                return data

        def counted_open(self: Path, *args: Any, **kwargs: Any) -> Any:
            handle = original(self, *args, **kwargs)
            return Counted(handle) if self == path else handle

        monkeypatch.setattr(Path, "open", counted_open)
        with pytest.raises(ProjectFileError, match="大きすぎる"):
            load_project(path)
        assert asked and all(0 < size <= 64 for size in asked)
        assert sum(got) == limit + 1

    def test_a_project_over_the_limit_is_not_saved(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rich_project: Project
    ) -> None:
        """開くときの上限を超える作品を書くと、保存は通っても次に開けず、置き換えた前の版も残らない
        書く前に断り、前のファイルには触らない（#563 の CodeRabbit の指摘）
        """
        path = tmp_path / "作品.sme"
        save_project(rich_project, path)
        before = path.read_bytes()
        monkeypatch.setattr(serialize, "PROJECT_SIZE_LIMIT", len(before) // 2)
        with pytest.raises(OSError, match="大きすぎる"):
            save_project(rich_project.renamed("大きくした"), path)
        assert path.read_bytes() == before
        assert [item.name for item in tmp_path.iterdir()] == ["作品.sme"]

    def test_the_size_check_counts_what_saving_writes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rich_project: Project
    ) -> None:
        """保存は素材ごとの相対の場所も書く それを数えずに測ると、上限の近くで「収まる」と答えた
        作品が保存で断られる（PR #647 の CodeRabbit の指摘） 保存と同じ大きさで比べる
        """
        path = tmp_path / "作品.sme"
        save_project(rich_project, path)
        written = len(path.read_bytes())
        monkeypatch.setattr(serialize, "PROJECT_SIZE_LIMIT", written - 1)
        assert serialize.too_large_to_save(rich_project, saved_at=path)
        monkeypatch.setattr(serialize, "PROJECT_SIZE_LIMIT", written)
        assert not serialize.too_large_to_save(rich_project, saved_at=path)
