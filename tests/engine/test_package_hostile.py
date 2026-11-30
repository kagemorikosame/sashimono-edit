"""壊れた・細工した持ち出し用パッケージを開いても、データを守れること（#515）

パッケージ（``.smex``）は人から人へ渡る物で、0.2.8 からは外の AI（MCP）と CLI からも開ける
中身はどれも細工できると見なし、次の 4 つを確かめる

1. 異常終了しない 断るときは :class:`PackageError` だけ（受ける側はそれしか知らない）
2. 展開先から外へ出ない 展開の置き場の外には 1 つも書かない
3. 資源を食い尽くさない 深い入れ子や大きな数を読ませても、すぐに断る
4. 前からある物を変えない 前に展開した作品や同じ名前のフォルダは、成功しても失敗しても無傷

素材は合成する（配布物は使わない） 中身の絵や音は見ないので、素材は名前と中身の照らしに
要るだけのバイト列で足りる 例の数は CI の 1 ジョブを延ばしすぎない程度に抑える
"""

from __future__ import annotations

import hashlib
import io
import json
import struct
import uuid
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from sashimono.core.io.serialize import (
    PROJECT_SIZE_LIMIT,
    load_project,
    project_to_dict,
    save_project,
)
from sashimono.core.model import Project
from sashimono.engine.package import archive
from sashimono.engine.package.archive import (
    PACKAGE_FORMAT,
    PACKAGE_SUFFIX,
    PROJECT_ENTRY,
    PackageError,
    open_package,
)

#: 例ごとに新しいフォルダを作るので、関数の範囲の tmp_path を使い回してよい
_SETTINGS = settings(
    max_examples=60,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)

#: パッケージに入れる素材の代わり 中身は照らしに使うだけなので、決まった並びでよい
_MEDIA = bytes(range(256)) * 16


def _project_bytes(name: str = "細工の試験") -> bytes:
    # 名前に対になっていないサロゲートを入れる試験があるので、ASCII へ逃がして書く
    return json.dumps(project_to_dict(Project.create(name=name))).encode()


def _listed(path: str, data: bytes) -> dict[str, Any]:
    return {"path": path, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def _package(
    *,
    project: bytes | None = None,
    change: Callable[[dict[str, Any]], None] | None = None,
    manifest: bytes | None = None,
    compression: int = zipfile.ZIP_STORED,
    name: str = "細工の試験",
    members: dict[str, bytes] | None = None,
) -> bytes:
    """素材 1 つと空の作品を入れた、正しく開けるパッケージのバイト列

    ``change`` で目録を書き換え、``manifest`` で目録のバイト列そのものを差し替える
    ``members`` は ZIP に足す中身（目録に細工した名前を、実際の中身としても入れる）
    """
    body = _project_bytes(name) if project is None else project
    listed = {
        "format": PACKAGE_FORMAT,
        "version": 2,
        "minimum": 1,
        "name": name,
        "project": _listed(PROJECT_ENTRY, body),
        "entries": [_listed("media/0001.mp4", _MEDIA)],
    }
    if change is not None:
        change(listed)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=compression) as zipped:
        zipped.writestr("manifest.json", json.dumps(listed) if manifest is None else manifest)
        zipped.writestr(PROJECT_ENTRY, body)
        zipped.writestr("media/0001.mp4", _MEDIA)
        for member, data in (members or {}).items():
            zipped.writestr(member, data)
    return buffer.getvalue()


def _snapshot(folder: Path) -> dict[str, bytes]:
    """フォルダの下の全部のファイルの中身 前と後で比べて、触っていないことを確かめる"""
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


class _Place:
    """1 回の展開の場 パッケージの横に人の物を置き、展開の置き場には前に開いた作品を置く"""

    def __init__(self, base: Path, data: bytes) -> None:
        self.base = base / uuid.uuid4().hex[:8]
        self.base.mkdir()
        # 展開の置き場の外にある人の物 細工した名前で外へ書けば、ここが変わる
        (self.base / "人の作品.sme").write_text("前からある作品", encoding="utf-8")
        self.package = self.base / f"p{PACKAGE_SUFFIX}"
        self.package.write_bytes(data)
        self.root = self.base / "展開"
        # 前に展開した作品 同じ名前のパッケージを開いても、上書きせずに別の名前で置く
        earlier = self.root / "細工の試験"
        earlier.mkdir(parents=True)
        (earlier / "細工の試験.sme").write_text("前に展開した作品", encoding="utf-8")
        self.before = _snapshot(self.base)

    def open(self) -> Path | None:
        """展開する 断られたら ``None`` PackageError 以外は漏らして試験を落とす"""
        try:
            return open_package(self.package, self.root).folder
        except PackageError:
            return None

    def check_untouched(self, opened: Path | None) -> None:
        """前からある物が無傷で、増えたのは展開した 1 つのフォルダの中だけか"""
        after = _snapshot(self.base)
        for name, data in self.before.items():
            assert after.get(name) == data, f"前からある物が変わった: {name}"
        added = set(after) - set(self.before)
        if opened is None:
            assert added == set(), f"断ったのに残った: {sorted(added)}"
        else:
            outside = [name for name in added if not _inside(self.base / name, opened)]
            assert outside == [], f"展開した先の外へ書いた: {outside}"
        # 書きかけの仮のフォルダを残さない 開き直すたびに置き場が増えていく
        assert not [path for path in self.root.iterdir() if path.name.endswith(".writing")]


def _inside(path: Path, folder: Path) -> bool:
    """``folder`` の中か 場所の要素で比べる（文字の頭で比べると「作品 (2)外」も中に見える）"""
    return path.is_relative_to(folder) and path != folder


def test_a_sibling_folder_is_not_inside(tmp_path: Path) -> None:
    """文字の頭だけで比べると、展開した先の横の「細工の試験 (2)外」へ書く実装を見逃す"""
    opened = tmp_path / "展開" / "細工の試験 (2)"
    assert _inside(opened / "media" / "0001.mp4", opened)
    assert not _inside(tmp_path / "展開" / "細工の試験 (2)外" / "漏れ.sme", opened)


class _Sample(bytes):
    """見本のパッケージ 落ちたときの例の表示に中身を全部並べない（数 KB の 16 進で埋まる）"""

    def __repr__(self) -> str:
        return f"<パッケージ {len(self)} バイト>"


@pytest.fixture(scope="module")
def stored() -> bytes:
    return _Sample(_package())


@pytest.fixture(scope="module")
def deflated() -> bytes:
    return _Sample(_package(compression=zipfile.ZIP_DEFLATED))


class TestBrokenBytes:
    @_SETTINGS
    @given(data=st.data(), deflate=st.booleans())
    def test_flipped_bytes_only_fail_as_package_errors(
        self, tmp_path: Path, stored: bytes, deflated: bytes, data: st.DataObject, deflate: bool
    ) -> None:
        """写しの途中で壊れたパッケージを開くと、素の例外で展開の窓ごと止まるか、壊れた素材の
        まま開く 前に展開した作品や人の物を、書きかけのまま潰してもいけない

        圧縮した中身の壊れは zlib.error で来るので、圧縮した形も混ぜる（書き出しは圧縮しないが、
        人が ZIP の道具で詰め直した物や細工した物は圧縮されうる）
        """
        source = bytearray(deflated if deflate else stored)
        # 見出し（PK で始まる 46 バイトまで）を多めに狙う 場所や大きさの欄が壊れたときにだけ
        # 出る失敗（負の場所への移動の ValueError）は、全体から一様に選ぶと 60 例では当たらない
        heads = [index for index in range(len(source) - 1) if source[index : index + 2] == b"PK"]
        place_in_head = st.builds(
            lambda head, step: min(head + step, len(source) - 1),
            st.sampled_from(heads),
            st.integers(0, 45),
        )
        flips = data.draw(
            st.lists(
                st.tuples(
                    st.one_of(place_in_head, st.integers(0, len(source) - 1)),
                    st.integers(1, 255),
                ),
                min_size=1,
                max_size=4,
            )
        )
        for position, mask in flips:
            source[position] ^= mask
        cut = data.draw(st.one_of(st.none(), st.integers(0, len(source))))
        place = _Place(tmp_path, bytes(source[:cut]))
        place.check_untouched(place.open())

    @_SETTINGS
    @given(junk=st.binary(max_size=512))
    def test_arbitrary_bytes_are_refused(self, tmp_path: Path, junk: bytes) -> None:
        """パッケージでない物（拡張子を付け替えた動画など）を選ぶと、素の例外で落ちる"""
        place = _Place(tmp_path, junk)
        assert place.open() is None
        place.check_untouched(None)


#: 目録の欄へ入れる値 JSON で書ける物を何でも 型の取り違え・負の数・入れ子
_JSON = st.recursive(
    st.none()
    | st.booleans()
    | st.integers(-(2**70), 2**70)
    | st.floats(allow_nan=False)
    | st.text(max_size=20),
    lambda inner: (
        st.lists(inner, max_size=4) | st.dictionaries(st.text(max_size=8), inner, max_size=4)
    ),
    max_leaves=12,
)

#: 目録のうち、展開が読む欄
_FIELDS = ("format", "minimum", "name", "project", "entries", "fonts", "scripts", "file_fields")


class TestCraftedManifest:
    @_SETTINGS
    @given(field=st.sampled_from(_FIELDS), value=_JSON)
    def test_any_value_in_a_field_only_fails_as_a_package_error(
        self, tmp_path: Path, field: str, value: object
    ) -> None:
        """目録は細工できる 欄の型を取り違えた目録で素の例外が漏れると、AI と CLI の呼び出しが
        理由の分からない失敗で止まる 断らずに開くなら、置き場の外へは書かない
        """

        def change(listed: dict[str, Any]) -> None:
            listed[field] = value

        place = _Place(tmp_path, _package(change=change))
        place.check_untouched(place.open())

    @_SETTINGS
    @given(path=st.text(max_size=40), extra=st.booleans())
    def test_entry_names_never_leave_the_folder(
        self, tmp_path: Path, path: str, extra: bool
    ) -> None:
        """目録の中の名前に ``..`` や絶対の場所・ドライブ・共有のフォルダを書かれると、展開先の
        外のファイル（人の作品）を書き換えられる 名前が何であっても、外へは 1 つも書かない
        """

        def change(listed: dict[str, Any]) -> None:
            entry = _listed(path, _MEDIA)
            listed["entries"] = [*listed["entries"], entry] if extra else [entry]

        # 細工した名前を実際の中身としても入れる 入れないと、展開の前の「中身が足りない」で
        # 断られ、名前の照らしが外れても試験が通る（#563 の Sourcery の指摘） 既にある名前と
        # 重なる物は入れない（ZIP に同じ名前が 2 つできる）
        taken = {"manifest.json", PROJECT_ENTRY, "media/0001.mp4"}
        members = {} if path in taken else {path: _MEDIA}
        place = _Place(tmp_path, _package(change=change, members=members))
        place.check_untouched(place.open())

    @pytest.mark.parametrize(
        "name",
        [
            "..",
            "../../外",
            "C:\\Windows",
            "\\\\server\\share",
            "CON",
            "nul.txt",
            "com1",
            "LPT\u00b3",
            " . ",
            "",
            "\ud800",
        ],
    )
    def test_the_work_name_never_makes_an_odd_folder(self, tmp_path: Path, name: str) -> None:
        """作品の名前は展開したフォルダと作品のファイルの名前になる 細工した名前で展開先の外や
        Windows の機器（CON など）を指すと、作品を書けずに断るか、外へ書く
        """
        place = _Place(tmp_path, _package(name=name))
        opened = place.open()
        assert opened is not None, "名前だけで断ると、人が付けた名前の作品を持ち出せない"
        place.check_untouched(opened)
        assert opened.parent == place.root
        stem = opened.name.split(".", 1)[0].rstrip(" ").casefold()
        assert stem not in {"con", "prn", "aux", "nul", "com1", "lpt1", "lpt\u00b3"}
        # 対になっていないサロゲートを名前に残すと、符号にできないファイルシステムで落ちる
        assert not any("\ud800" <= character <= "\udfff" for character in opened.name)


#: 圧縮した中身のうち、作品のファイルの中ほどの 1 バイトを壊す
def _corrupt(compression: int, target: str) -> bytes:
    data = bytearray(_package(compression=compression))
    with zipfile.ZipFile(io.BytesIO(bytes(data))) as zipped:
        info = zipped.getinfo(target)
    start = info.header_offset + 30 + len(info.filename.encode()) + len(info.extra)
    data[start + info.compress_size // 2] ^= 0xFF
    return bytes(data)


def _central_flag(offset: int, value: int) -> bytes:
    """目録の項目（中央の見出し）の 1 バイトを書き換えた物"""
    data = bytearray(_package())
    central = data.find(b"PK\x01\x02")
    data[central + offset] = value
    return bytes(data)


def _central_start(value: int) -> bytes:
    """終わりの記録（PK 05 06）が指す、目録の始まりの場所を書き換えた物"""
    data = bytearray(_package())
    end = data.rfind(b"PK\x05\x06")
    data[end + 16 : end + 20] = struct.pack("<I", value)
    return bytes(data)


def _name_not_utf8() -> bytes:
    """目録の項目の名前に UTF-8 の印（0x800）を付け、名前を UTF-8 でない並びにした物"""
    data = bytearray(_package())
    central = data.find(b"PK\x01\x02")
    data[central + 9] |= 0x08
    data[central + 46] = 0xFF
    return bytes(data)


class TestFoundHoles:
    """#515 の試験で見つけた漏れ 断り書きの無い物は PackageError でない素の例外が漏れていた"""

    @pytest.mark.parametrize(
        ("label", "build"),
        [
            # zlib.error が漏れていた（書き出しは圧縮しないので、細工した物か詰め直した物）
            # 作品の 1 つは壊した所によって CRC の断り（BadZipFile）で止まるが、同じ道なので並べる
            ("壊れた deflate の作品", lambda: _corrupt(zipfile.ZIP_DEFLATED, PROJECT_ENTRY)),
            ("壊れた deflate の目録", lambda: _corrupt(zipfile.ZIP_DEFLATED, "manifest.json")),
            ("壊れた deflate の素材", lambda: _corrupt(zipfile.ZIP_DEFLATED, "media/0001.mp4")),
            # lzma.LZMAError が漏れていた
            ("壊れた LZMA の作品", lambda: _corrupt(zipfile.ZIP_LZMA, PROJECT_ENTRY)),
            # RuntimeError（パスワードが要る）が漏れていた 目録の 1 つ目は manifest.json
            ("暗号化の印", lambda: _central_flag(8, 0x01)),
            # NotImplementedError（知らない圧縮方式）が漏れていた
            ("知らない圧縮方式", lambda: _central_flag(10, 99)),
            # UnicodeDecodeError が ZIP を開く所で漏れていた
            ("UTF-8 でない名前", _name_not_utf8),
            # 漏れてはいなかった ファイルから読むと負の場所への移動は OSError で来る（手元の
            # 写しから読むときだけ ValueError） OSError を受ける所を外したときに気付くよう並べる
            ("目録の始まりの場所の壊れ", lambda: _central_start(5000)),
            # RecursionError が漏れていた
            ("深い入れ子の目録", lambda: _package(manifest=b"[" * 100_000)),
            ("深い入れ子の作品", lambda: _package(project=b"[" * 100_000 + b"]" * 100_000)),
        ],
    )
    def test_crafted_packages_are_refused(
        self, tmp_path: Path, label: str, build: Callable[[], bytes]
    ) -> None:
        """素の例外が漏れると、CLI と外の AI は理由の分からない失敗しか受け取れない
        展開の窓は何でも受けるので落ちないが、断りの文が「壊れている」にならない
        """
        place = _Place(tmp_path, build())
        assert place.open() is None, label
        place.check_untouched(None)

    def test_a_huge_number_is_refused_quickly(self, tmp_path: Path) -> None:
        """4300 桁を超える数は JSON の読みで断られる 断らずに数へ直すと、桁の 2 乗の時間が掛かる"""
        project = b'{"format": "sashimono", "version": ' + b"9" * 50_000 + b"}"
        place = _Place(tmp_path, _package(project=project))
        assert place.open() is None
        place.check_untouched(None)


def test_the_package_uses_the_same_project_limit() -> None:
    """パッケージの中の作品の上限が普段より小さいと、手元で開ける作品を持ち出しても開けない"""
    assert archive._PROJECT_LIMIT == PROJECT_SIZE_LIMIT


def test_a_project_over_the_limit_is_refused(
    tmp_path: Path, stored: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """上限を照らす所が外れると、巨大な作品をまるごと読んでメモリを使い切る 上限を見本の作品より
    小さくして、展開せずに断り、書きかけも残さないことを見る（#563 の Sourcery の指摘）
    """
    monkeypatch.setattr(archive, "_PROJECT_LIMIT", 16)
    place = _Place(tmp_path, stored)
    with pytest.raises(PackageError, match="大きすぎます"):
        open_package(place.package, place.root)
    place.check_untouched(None)


class TestEarlierWork:
    def test_opening_twice_keeps_the_first(self, tmp_path: Path, stored: bytes) -> None:
        """同じパッケージを 2 度開くと、前に展開して編集した作品を潰して、編集が消える"""
        place = _Place(tmp_path, stored)
        first = place.open()
        assert first is not None
        edited = first / "細工の試験.sme"
        # 本当に編集する 読んだ物を書き戻すだけだと、2 度目の展開がパッケージの中身で
        # 上書きしても同じバイト列になり、見逃す（#563 の CodeRabbit と Sourcery の指摘）
        save_project(load_project(edited).renamed("編集した作品"), edited)
        kept = edited.read_bytes()
        second = place.open()
        assert second is not None and second != first
        assert edited.read_bytes() == kept
        assert load_project(edited).name == "編集した作品"
        assert load_project(second / "細工の試験.sme").name == "細工の試験"
