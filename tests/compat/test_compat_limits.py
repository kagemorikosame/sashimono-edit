"""互換の読み込みの大きさの上限（#515）

棚の走査は置き場のファイルを全部読む 巨大なファイルや小さく詰めた ZIP 爆弾が 1 つあるだけで
メモリを使い切って落ちると、ほかのテンプレートも並ばない 上限を超えた物は読めない物として断り、
走査は残りを続ける 試験は上限を小さくして見る（本物の上限まで書くと試験が遅くなる）
"""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from sashimono.compat import limits
from sashimono.compat.aviutl.exo import ExoParseError, load_exo
from sashimono.compat.catalog import TemplateCatalog
from sashimono.compat.ymm4.template import Ymm4ParseError, load_template
from tests.compat.test_ymm4 import template, text_item, write_ymmt

#: 試験の上限 見本のテンプレートと .exo が収まり、詰めた中身は収まらない大きさ
_LIMIT = 4096

_EXO = "[exedit]\nwidth=1920\nheight=1080\nrate=30\nscale=1\nlength=10\n[0]\nstart=1\nend=10\n"


@pytest.fixture
def small_limit(monkeypatch: pytest.MonkeyPatch) -> int:
    monkeypatch.setattr(limits, "FILE_LIMIT", _LIMIT)
    return _LIMIT


def _bomb(path: Path) -> Path:
    """展開すると上限の何十倍にもなる catalog.json を、詰めて小さく入れた .ymmt"""
    body = json.dumps({"ItemTemplates": [], "詰め物": " " * (_LIMIT * 64)})
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("catalog.json", body)
    assert path.stat().st_size < _LIMIT, "詰めた物がファイルとしては上限より小さい形になっていない"
    return path


class TestTemplates:
    def test_a_zip_bomb_is_refused(self, tmp_path: Path, small_limit: int) -> None:
        # ファイルの大きさだけを見ると小さいので通り、展開した中身を全部手元に置いて落ちる
        with pytest.raises(Ymm4ParseError, match="大きすぎる"):
            load_template(_bomb(tmp_path / "爆弾.ymmt"))

    def test_a_lying_header_does_not_unpack_past_the_limit(
        self, tmp_path: Path, small_limit: int, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # 見出しの大きさは細工できる 見出しだけを信じると、小さく偽った中身を全部展開する
        path = _bomb(tmp_path / "偽り.ymmt")
        read: list[int] = []
        original = zipfile.ZipExtFile.read

        def counted(self: zipfile.ZipExtFile, n: int | None = -1) -> bytes:
            # 読めた量でなく求めた量を見る 見出しを偽ると CRC の断りで読みが途中で止まり、
            # 読めた量だけを数えると、上限なしの read() でも空のまま通る（#563 の
            # CodeRabbit の指摘）
            read.append(-1 if n is None else n)
            return original(self, n)

        monkeypatch.setattr(zipfile.ZipExtFile, "read", counted)
        with zipfile.ZipFile(path) as archive:
            archive.getinfo("catalog.json").file_size = 10
            with pytest.raises((OSError, zipfile.BadZipFile)):
                limits.read_member(archive, "catalog.json")
        assert read and all(0 < n <= small_limit + 1 for n in read)

    def test_a_plain_json_over_the_limit_is_refused(self, tmp_path: Path, small_limit: int) -> None:
        # 古い書き方（ZIP でない JSON）にも同じ上限が掛からないと、そちらから同じ穴が開く
        path = tmp_path / "素.ymmt"
        path.write_text(json.dumps(text_item(Text="x" * small_limit)), "utf-8")
        with pytest.raises(Ymm4ParseError, match="大きすぎる"):
            load_template(path)

    def test_a_template_within_the_limit_still_reads(
        self, tmp_path: Path, small_limit: int
    ) -> None:
        # 上限を低く取りすぎると、配布されている普通のテンプレートまで読めなくなる
        path = write_ymmt(tmp_path / "普通.ymmt", template("振り子", text_item()))
        assert path.stat().st_size <= small_limit
        assert len(load_template(path)) == 1

    def test_the_shelf_keeps_the_others(self, tmp_path: Path, small_limit: int) -> None:
        # 大きすぎる 1 つで走査が止まると、置き場のほかのテンプレートも棚に並ばない 断った物も
        # 理由付きで並べる（黙って捨てると、置いたはずの物が無い理由が分からない）
        write_ymmt(tmp_path / "普通.ymmt", template("振り子", text_item()))
        _bomb(tmp_path / "爆弾.ymmt")
        entries = TemplateCatalog().scan((tmp_path,))
        by_name = {entry.name: entry for entry in entries}
        assert not by_name["振り子"].error
        assert "大きすぎる" in by_name["爆弾"].error


class TestAviUtl:
    def test_an_exo_over_the_limit_is_refused(self, tmp_path: Path, small_limit: int) -> None:
        # .exo はまるごと読んで文字にする 上限が無いと、巨大なファイルを選ぶだけで落ちる
        path = tmp_path / "大きい.exo"
        path.write_text(_EXO + ";" + "x" * small_limit + "\n", "utf-8")
        with pytest.raises(ExoParseError, match="大きすぎる"):
            load_exo(path)

    def test_an_exo_within_the_limit_still_reads(self, tmp_path: Path, small_limit: int) -> None:
        # 上限ちょうどまでは読む 比べ方を 1 つ取り違えると、上限ちょうどのファイルを断る
        # 改行を CRLF へ変えずに書く 変わると大きさがちょうどにならない
        head = (_EXO + ";").encode()
        path = tmp_path / "ちょうど.exo"
        path.write_bytes(head + b"x" * (small_limit - len(head) - 1) + b"\n")
        assert path.stat().st_size == small_limit
        assert load_exo(path).objects


def test_the_limit_is_far_above_the_real_files() -> None:
    """上限を本物の配布物の大きさの近くに置くと、少し大きい配布物が読めなくなる
    手元の実物で一番大きかったのは .ymmt の中身の 1.1 MB（2026-11-30 に数えた）
    """
    assert limits.FILE_LIMIT >= 50 * (1100 << 10)
