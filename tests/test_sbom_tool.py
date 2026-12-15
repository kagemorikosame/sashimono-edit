"""配る zip の部品の一覧（SBOM）を作る道具（tools/sbom.py #517）

zip は試験の中で作る 使用許諾の一覧はリポジトリの THIRD_PARTY_NOTICES.md をそのまま入れ、
DLL と写しのフォルダは一覧の表の版で置く 確かめるのは、足し忘れ・版違い・決まっていない DLL で
一覧を書かずに止まること・前の一覧を残さないこと・同じ zip から同じ一覧ができること・
作り直した物と違う一覧を見分けること・2 つの一覧の違いを出すこと
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import sys
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests.fake_python_dll import minimum_python, python_dll_bytes

ROOT = Path(__file__).resolve().parent.parent
NOTICES = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    spec = importlib.util.spec_from_file_location("sbom", ROOT / "tools" / "sbom.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _listed(tool: ModuleType) -> dict[str, str]:
    from package_notices import listed_versions

    found: dict[str, str] = listed_versions(NOTICES)
    return found


#: 試験の zip のファイルと、組み立ての記録に書く出どころ
OWNERS = {
    "Sashimono.exe": "build",
    "_internal/python314.dll": "python",
    "_internal/av.libs/avcodec-62-" + "0" * 32 + ".dll": "av",
    "_internal/av.libs/avutil-60-" + "1" * 32 + ".dll": "av",
    "_internal/av.libs/libx264-165-" + "2" * 32 + ".dll": "av",
    "_internal/OpenGL/__init__.pyc": "pyopengl",
    # Rust の部品の拡張（#607） 本体のソースから組むので出どころは本体
    "_internal/sashimono/native/_ext.pyd": "sashimono",
}


def _rust_copies() -> dict[str, bytes]:
    """一覧の Rust の表の、拡張に組み込む物の写し"""
    from package_notices import rust_crates

    return {
        f"Sashimono/licenses/{row.copy}/LICENSE-MIT": b"mit"
        for row in rust_crates(NOTICES).values()
        if row.bundled
    }


def _zip(
    tool: ModuleType,
    *,
    extra: dict[str, bytes] | None = None,
    owners: dict[str, str] | None = None,
    packages: dict[str, tuple[str, str]] | None = None,
    drop: tuple[str, ...] = (),
    numpy: str | None = None,
    record: bool = True,
) -> bytes:
    """配る zip の形 Python の包みは numpy と av と PyOpenGL、DLL は FFmpeg の 2 つと x264 を積む

    ``owners`` は足したファイルの出どころ 書かなければ記録に載らない（記録に無いファイルを試す）
    """
    listed = _listed(tool)
    numpy_version = numpy or listed["numpy"]
    files: dict[str, bytes] = {
        "Sashimono/Sashimono.exe": b"MZ",
        "Sashimono/build-info.json": json.dumps(
            {"version": "1.2.3", "python_abi": "cp314"}
        ).encode(),
        "Sashimono/THIRD_PARTY_NOTICES.txt": NOTICES.encode("utf-8"),
        "Sashimono/_internal/python314.dll": python_dll_bytes(minimum_python()),
        f"Sashimono/licenses/numpy-{numpy_version}/LICENSE.txt": b"numpy license",
        f"Sashimono/licenses/av-{listed['av']}/LICENSE.txt": b"av license",
        "Sashimono/licenses/ffmpeg-8.1.2/LICENSE.md": b"ffmpeg license",
        "Sashimono/licenses/x264-b35605ac/COPYING": b"x264 license",
        "Sashimono/licenses/GPL-2.0.txt": b"gpl",
        "Sashimono/_internal/av.libs/avcodec-62-" + "0" * 32 + ".dll": b"avcodec",
        "Sashimono/_internal/av.libs/avutil-60-" + "1" * 32 + ".dll": b"avutil",
        "Sashimono/_internal/av.libs/libx264-165-" + "2" * 32 + ".dll": b"x264",
        "Sashimono/_internal/OpenGL/__init__.pyc": b"pyc",
        "Sashimono/_internal/sashimono/native/_ext.pyd": b"ext",
        **_rust_copies(),
        **(extra or {}),
    }
    bundled = {
        "numpy": {"name": "numpy", "version": numpy_version},
        "av": {"name": "av", "version": listed["av"]},
        "pyopengl": {"name": "PyOpenGL", "version": listed["pyopengl"]},
        **{
            key: {"name": name, "version": version}
            for key, (name, version) in (packages or {}).items()
        },
    }
    if record:
        files["Sashimono/bundled-files.json"] = json.dumps(
            {"packages": bundled, "files": {**OWNERS, **(owners or {})}}
        ).encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            if name not in drop:
                archive.writestr(name, data)
    return buffer.getvalue()


def _versioned_dll(version: str) -> bytes:
    """版情報（VS_VERSION_INFO の ProductVersion）だけを持つ DLL の偽物"""
    body = (
        "VS_VERSION_INFO".encode("utf-16-le")
        + b"\0\0"
        + "ProductVersion\0".encode("utf-16-le")
        + b"\0\0"
        + f"{version}\0".encode("utf-16-le")
    )
    return (6 + len(body)).to_bytes(2, "little") + b"\0" * 4 + body


def _write(tmp_path: Path, data: bytes, name: str = "SashimonoEdit-1.2.3-windows-x64.zip") -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _components(bom: dict[str, object]) -> dict[str, dict[str, object]]:
    items = bom["components"]
    assert isinstance(items, list)
    return {str(item["name"]): item for item in items}


class TestGenerate:
    def test_the_bundled_parts_are_listed_with_hashes(
        self, tool: ModuleType, tmp_path: Path
    ) -> None:
        """版や SHA-256 が欠けると、一覧で脆弱性も差し替えも見分けられない"""
        archive = _write(tmp_path, _zip(tool))
        bom = tool.generate(archive)
        data = bom.data
        assert data["bomFormat"] == "CycloneDX"
        assert data["specVersion"] == "1.6"
        assert tool.zip_digest(data) == hashlib.sha256(archive.read_bytes()).hexdigest()
        found = _components(data)
        listed = _listed(tool)
        assert found["numpy"]["version"] == listed["numpy"]
        assert found["numpy"]["purl"] == f"pkg:pypi/numpy@{listed['numpy']}"
        # 写しを持たない包みは、zip の中の置き場で積んだと見る
        assert found["PyOpenGL"]["purl"] == f"pkg:pypi/pyopengl@{listed['pyopengl']}"
        ffmpeg = found["FFmpeg"]
        assert ffmpeg["version"] == "8.1.2"
        assert ffmpeg["cpe"] == "cpe:2.3:a:ffmpeg:ffmpeg:8.1.2:*:*:*:*:*:*:*"
        inner = ffmpeg["components"]
        assert isinstance(inner, list)
        assert {item["hashes"][0]["content"] for item in inner} == {
            hashlib.sha256(b"avcodec").hexdigest(),
            hashlib.sha256(b"avutil").hexdigest(),
        }
        assert found["x264"]["version"] == "b35605ace3ddf7c1a5d67a2eb553f034aef41d55"
        # 一覧の表は 3.14 までしか書かない 脆弱性は修正版で決まるので DLL から読む
        python = next(name for name in found if name.startswith("Python"))
        assert found[python]["version"] == ".".join(str(part) for part in minimum_python())

    def test_the_crates_inside_the_rust_extension_are_listed(
        self, tool: ModuleType, tmp_path: Path
    ) -> None:
        """Rust の部品に組み込んだ crate を purl 付きで載せ、組み立てだけの crate は載せない

        crate は拡張の中に静的に入っていてファイルとして現れない 一覧に載らないと、pyo3 などの
        脆弱性を照合の道具が見つけられない 組み立てだけの crate を載せると、配っていない物の
        脆弱性で騒ぐ
        """
        bom = tool.generate(_write(tmp_path, _zip(tool)))
        found = _components(bom.data)
        pyo3: Any = found["pyo3"]
        assert pyo3["purl"].startswith("pkg:cargo/pyo3@")
        assert pyo3["evidence"]["occurrences"][0]["location"].endswith("_ext.pyd")
        assert "Rust の標準ライブラリ" in found
        assert "syn" not in found
        own = bom.data["metadata"]["component"]["components"]
        assert "_internal/sashimono/native/_ext.pyd" in {item["name"] for item in own}

    def test_a_rust_crate_without_its_copy_stops(self, tool: ModuleType, tmp_path: Path) -> None:
        """拡張に組み込んだ crate の写しが zip に無ければ止める 使用許諾をそろえずに配らない"""
        drop = tuple(name for name in _rust_copies() if "/pyo3-0" in name)
        with pytest.raises(tool.BomError, match="pyo3 の写し"):
            tool.generate(_write(tmp_path, _zip(tool, drop=drop)))

    def test_a_zip_without_the_rust_extension_stops(self, tool: ModuleType, tmp_path: Path) -> None:
        """一覧に Rust の表があるのに拡張が無い zip は止める 積み忘れたまま一覧を書かない"""
        name = "Sashimono/_internal/sashimono/native/_ext.pyd"
        owners = {key: value for key, value in OWNERS.items() if not key.endswith("_ext.pyd")}
        archive = _zip(tool, drop=(name,))
        buffer = io.BytesIO(archive)
        with zipfile.ZipFile(buffer) as source:
            record = json.loads(source.read("Sashimono/bundled-files.json"))
        record["files"] = owners
        rebuilt = io.BytesIO()
        with zipfile.ZipFile(buffer) as source, zipfile.ZipFile(rebuilt, "w") as target:
            for item in source.namelist():
                data = source.read(item)
                if item == "Sashimono/bundled-files.json":
                    data = json.dumps(record).encode()
                target.writestr(item, data)
        with pytest.raises(tool.BomError, match=r"_ext\.pyd が zip に無い"):
            tool.generate(_write(tmp_path, rebuilt.getvalue()))

    def test_listed_but_not_bundled_parts_are_left_out(
        self, tool: ModuleType, tmp_path: Path
    ) -> None:
        """一覧の表は積む候補を広めに書いてある 積んでいない物を一覧に載せない"""
        bom = tool.generate(_write(tmp_path, _zip(tool)))
        found = _components(bom.data)
        assert "PySide6_Essentials" not in found
        assert "x265" not in found
        assert "PySide6_Essentials" in bom.left_out
        assert "x265" in bom.left_out

    def test_the_same_zip_gives_the_same_list(self, tool: ModuleType, tmp_path: Path) -> None:
        """下書きの一覧を作り直して照らすので、時刻や乱数を入れない"""
        archive = _write(tmp_path, _zip(tool))
        assert tool.generate(archive).text() == tool.generate(archive).text()

    def test_a_dll_without_a_part_stops(self, tool: ModuleType, tmp_path: Path) -> None:
        """どの部品の物か決まっていない DLL を黙って外すと、一覧への足し忘れになる"""
        name = "_internal/av.libs/libnew-3-" + "3" * 32 + ".dll"
        archive = _zip(tool, extra={f"Sashimono/{name}": b"new"}, owners={name: "av"})
        with pytest.raises(tool.BomError, match="libnew"):
            tool.generate(_write(tmp_path, archive))

    def test_a_package_of_another_version_stops(self, tool: ModuleType, tmp_path: Path) -> None:
        """版違いを通すと、配った物と違う版の一覧を配る"""
        with pytest.raises(tool.BomError, match=r"numpy は 0\.0\.1 を積んでいる"):
            tool.generate(_write(tmp_path, _zip(tool, numpy="0.0.1")))

    def test_an_unlisted_package_stops(self, tool: ModuleType, tmp_path: Path) -> None:
        """表に無い包みを黙って外すと、一覧への足し忘れになる"""
        archive = _zip(tool, packages={"leftpad": ("leftpad", "1.0")})
        with pytest.raises(tool.BomError, match=r"leftpad 1\.0 を積んでいるが"):
            tool.generate(_write(tmp_path, archive))

    def test_a_stale_license_folder_stops(self, tool: ModuleType, tmp_path: Path) -> None:
        """積んでいない包みの写しを配ると、一覧と写しが食い違う"""
        extra = {"Sashimono/licenses/leftpad-1.0/LICENSE": b"leftpad"}
        with pytest.raises(tool.BomError, match=r"leftpad-1\.0 が積んだ包みにも"):
            tool.generate(_write(tmp_path, _zip(tool, extra=extra)))

    def test_a_dll_without_its_copy_stops(self, tool: ModuleType, tmp_path: Path) -> None:
        """写しの無い DLL を通すと、使用許諾をそろえずに配る"""
        drop = ("Sashimono/licenses/x264-b35605ac/COPYING",)
        with pytest.raises(tool.BomError, match="x264-b35605ac"):
            tool.generate(_write(tmp_path, _zip(tool, drop=drop)))

    def test_a_zip_without_the_notices_stops(self, tool: ModuleType, tmp_path: Path) -> None:
        """表が読めないまま書くと、空の一覧を配る"""
        drop = ("Sashimono/THIRD_PARTY_NOTICES.txt",)
        with pytest.raises(tool.BomError, match="THIRD_PARTY_NOTICES"):
            tool.generate(_write(tmp_path, _zip(tool, drop=drop)))

    def test_a_broken_rust_table_stops_as_a_bom_error(
        self, tool: ModuleType, tmp_path: Path
    ) -> None:
        """Rust の表の形が崩れていれば BomError で止める

        素の ValueError で抜けると、組み立ての要約に止めた理由が並ばず、どこを直すか分からない
        """
        broken = NOTICES.replace(
            "| 拡張に組み込む | `pyo3-0.30.1\\` |", "| どこか | `pyo3-0.30.1\\` |"
        )
        assert broken != NOTICES
        extra = {"Sashimono/THIRD_PARTY_NOTICES.txt": broken.encode("utf-8")}
        with pytest.raises(tool.BomError, match="Rust の表を読めない"):
            tool.generate(_write(tmp_path, _zip(tool, extra=extra)))

    def test_a_zip_without_the_record_stops(self, tool: ModuleType, tmp_path: Path) -> None:
        """出どころの記録の無い zip から中身を推して作ると、推し方の漏れが一覧の欠けになる"""
        with pytest.raises(tool.BomError, match="出どころの記録"):
            tool.generate(_write(tmp_path, _zip(tool, record=False)))

    @pytest.mark.parametrize(
        "name",
        [
            "Sashimono/_internal/unlisted.dll",
            "Sashimono/_internal/stranger/helper.dll",
            # 純 Python の包みの中身も、記録に無ければ止める（.pyc でも同じ）
            "Sashimono/_internal/packaging/__init__.pyc",
            "Sashimono/tool.exe",
            "外.txt",
        ],
    )
    def test_a_file_outside_the_record_stops(
        self, tool: ModuleType, tmp_path: Path, name: str
    ) -> None:
        """組み立ての記録に無いファイルを通すと、出どころの分からない物を一覧に載せずに配る"""
        with pytest.raises(tool.BomError, match="組み立ての記録に無い"):
            tool.generate(_write(tmp_path, _zip(tool, extra={name: b"binary"})))

    def test_a_recorded_file_missing_from_the_zip_stops(
        self, tool: ModuleType, tmp_path: Path
    ) -> None:
        """記録と zip が食い違うのは、別の組み立ての記録を入れた印"""
        drop = ("Sashimono/_internal/OpenGL/__init__.pyc",)
        with pytest.raises(tool.BomError, match="記録にあるが zip に無い"):
            tool.generate(_write(tmp_path, _zip(tool, drop=drop)))

    def test_an_unknown_owner_stops(self, tool: ModuleType, tmp_path: Path) -> None:
        """出どころの分からないファイルは、どの使用許諾で配るのか決められない"""
        archive = _zip(
            tool,
            extra={"Sashimono/_internal/odd.dll": b"odd"},
            owners={"_internal/odd.dll": "unknown"},
        )
        with pytest.raises(tool.BomError, match="出どころが分からない"):
            tool.generate(_write(tmp_path, archive))

    @pytest.mark.parametrize(
        ("name", "owner"),
        [
            # 部品へ当てる走査は av.libs と lupa の直下だけを当てる
            # 下のフォルダの DLL や、lupa の直下の Lua でない DLL を包みの名前で許さない
            ("_internal/av.libs/nested/libnew.dll", "av"),
            ("_internal/lupa/nested/lua54.cp314-win_amd64.pyd", "lupa"),
            ("_internal/lupa/libnew.dll", "lupa"),
        ],
    )
    def test_an_unassigned_native_file_stops(
        self, tool: ModuleType, tmp_path: Path, name: str, owner: str
    ) -> None:
        """記録にあっても、部品へ当たらない DLL はハッシュも部品も無いまま配られる"""
        archive = _zip(tool, extra={f"Sashimono/{name}": b"binary"}, owners={name: owner})
        with pytest.raises(tool.BomError, match="どの部品の物か決まっていない"):
            tool.generate(_write(tmp_path, archive))

    def test_recorded_files_are_listed_with_their_package(
        self, tool: ModuleType, tmp_path: Path
    ) -> None:
        """記録のそろった包みが載らないと、脆弱性の照合でその包みを見落とす

        Python と一緒に入った DLL（OpenSSL など）にハッシュと版が付かないと、差し替えも
        古い版も見分けられない
        """
        listed = _listed(tool)
        lua = "_internal/lupa/lua54.cp314-win_amd64.pyd"
        extra = {
            "Sashimono/_internal/libssl-3.dll": b"ssl",
            "Sashimono/_internal/packaging/__init__.pyc": b"pyc",
            f"Sashimono/{lua}": b"lua",
            f"Sashimono/licenses/lupa-{listed['lupa']}/LICENSE.txt": b"lupa license",
        }
        owners = {
            "_internal/libssl-3.dll": "python",
            "_internal/packaging/__init__.pyc": "packaging",
            lua: "lupa",
        }
        packages = {
            "packaging": ("packaging", listed["packaging"]),
            "lupa": ("lupa", listed["lupa"]),
        }
        archive = _zip(tool, extra=extra, owners=owners, packages=packages)
        found = _components(tool.generate(_write(tmp_path, archive)).data)
        assert found["packaging"]["purl"] == f"pkg:pypi/packaging@{listed['packaging']}"
        assert "lupa" in found
        openssl = found["OpenSSL"]
        inner = openssl["components"]
        assert isinstance(inner, list)
        assert {item["name"] for item in inner} == {"_internal/libssl-3.dll"}

    def test_every_binary_gets_a_hash(self, tool: ModuleType, tmp_path: Path) -> None:
        """ハッシュの載らない DLL があると、同じ版のまま組み直されたり差し替えられたりしても
        一覧の比べで「違いは無い」と出る

        名前の型の無い表の行（OpenBLAS など）は置き場の DLL を、表の部品に当たらない拡張は
        出どころの包みを、本体と組み立てが作った物（exe）は一覧の頭を持ち主にする
        """
        listed = _listed(tool)
        extra = {
            "Sashimono/_internal/numpy.libs/libscipy_openblas64_-" + "4" * 32 + ".dll": b"blas",
            "Sashimono/_internal/numpy/_core/multiarray.cp314-win_amd64.pyd": b"numpy",
            "Sashimono/_internal/_ssl.pyd": b"ssl",
        }
        owners = {
            "_internal/numpy.libs/libscipy_openblas64_-" + "4" * 32 + ".dll": "numpy",
            "_internal/numpy/_core/multiarray.cp314-win_amd64.pyd": "numpy",
            "_internal/_ssl.pyd": "python",
        }
        archive = _write(tmp_path, _zip(tool, extra=extra, owners=owners))
        data = tool.generate(archive).data
        found = _components(data)

        def files(item: object) -> set[str]:
            assert isinstance(item, dict)
            inner = item.get("components", [])
            assert isinstance(inner, list)
            return {str(entry["name"]) for entry in inner}

        assert files(found["OpenBLAS"]) == {
            "_internal/numpy.libs/libscipy_openblas64_-" + "4" * 32 + ".dll"
        }
        assert "_internal/numpy/_core/multiarray.cp314-win_amd64.pyd" in files(found["numpy"])
        assert "_internal/_ssl.pyd" in files(found["Python"])
        # 本体のソースから組んだ Rust の部品（#607）も本体の物としてハッシュを載せる
        assert files(data["metadata"]["component"]) == {
            "Sashimono.exe",
            "_internal/sashimono/native/_ext.pyd",
        }
        hashed = set().union(*(files(item) for item in found.values()))
        hashed |= files(data["metadata"]["component"])
        with zipfile.ZipFile(archive) as opened:
            binaries = {
                name.removeprefix("Sashimono/")
                for name in opened.namelist()
                if name.lower().endswith((".dll", ".pyd", ".exe"))
            }
        assert binaries <= hashed
        assert listed["numpy"] == found["numpy"]["version"]
        # 組み立てのログだけで載り方を確かめられる 載らない物があれば名前が出る
        summary = tool.hash_summary(archive, data)
        assert summary[0].endswith(f"{len(binaries)} 個（zip の中 {len(binaries)} 個）")
        assert "OpenBLAS 1" in summary[-1]
        del data["metadata"]["component"]["components"]
        assert "Sashimono.exe" in tool.hash_summary(archive, data)[1]

    def test_the_cli_exe_is_hashed_at_the_head(self, tool: ModuleType, tmp_path: Path) -> None:
        """端末用の exe（#505）も組み立てが作った物として一覧の頭にハッシュが載る
        載らないと、中継役だけを差し替えられても一覧の比べで気付けない
        """
        extra = {"Sashimono/Sashimono-cli.exe": b"MZ cli"}
        owners = {"Sashimono-cli.exe": "build"}
        archive = _write(tmp_path, _zip(tool, extra=extra, owners=owners))
        head = tool.generate(archive).data["metadata"]["component"]
        assert isinstance(head, dict)
        inner = head["components"]
        assert isinstance(inner, list)
        # 名前だけを見ると、ハッシュの欄が欠けても通ってしまう アルゴリズムと値まで照らす
        hashes = {str(item["name"]): item.get("hashes") for item in inner}
        assert set(hashes) == {
            "Sashimono.exe",
            "Sashimono-cli.exe",
            "_internal/sashimono/native/_ext.pyd",
        }
        assert hashes["Sashimono-cli.exe"] == [
            {"alg": "SHA-256", "content": hashlib.sha256(b"MZ cli").hexdigest()}
        ]
        assert hashes["Sashimono.exe"] == [
            {"alg": "SHA-256", "content": hashlib.sha256(b"MZ").hexdigest()}
        ]

    def test_parts_bundled_with_python_get_their_own_versions(
        self, tool: ModuleType, tmp_path: Path
    ) -> None:
        """同梱の OpenSSL に Python の版を付けると、脆弱性の照合で OpenSSL の版が外れる

        表は 1 行にまとめているので、部品ごとに分け、版は各 DLL の版情報から読む 読めない部品
        （libffi）には版を付けない（推した版を付けると照合を誤らせる）
        """
        extra = {
            "Sashimono/_internal/libssl-3.dll": _versioned_dll("3.5.9"),
            "Sashimono/_internal/libcrypto-3.dll": _versioned_dll("3.5.9"),
            "Sashimono/_internal/sqlite3.dll": _versioned_dll("3.50.4.0"),
            "Sashimono/_internal/libffi-8.dll": b"ffi",
        }
        owners = {name.removeprefix("Sashimono/"): "python" for name in extra}
        found = _components(
            tool.generate(_write(tmp_path, _zip(tool, extra=extra, owners=owners))).data
        )
        python = found["Python"]
        assert python["version"] == ".".join(str(part) for part in minimum_python())
        assert python["licenses"] == [{"expression": "PSF-2.0"}]
        names = python["components"]
        assert isinstance(names, list)
        assert {item["name"] for item in names} == {"_internal/python314.dll"}
        assert found["OpenSSL"]["version"] == "3.5.9"
        assert found["OpenSSL"]["cpe"] == "cpe:2.3:a:openssl:openssl:3.5.9:*:*:*:*:*:*:*"
        assert found["SQLite"]["version"] == "3.50.4"
        assert "version" not in found["libffi"]

    def test_a_license_text_that_is_not_an_spdx_expression_is_a_name(
        self, tool: ModuleType
    ) -> None:
        """文章を SPDX の式として書くと、読み手が使用許諾ごと捨てる"""
        assert tool.license_entry("GPL-2.0-or-later") == [{"expression": "GPL-2.0-or-later"}]
        assert tool.license_entry("MIT（Lua の使用許諾を含む）") == [{"expression": "MIT"}]
        # 版の無い略し方は SPDX の識別子ではない
        assert tool.license_entry("LGPL（COPYING は GNU Library GPL 2）") == [
            {"license": {"name": "LGPL（COPYING は GNU Library GPL 2）"}}
        ]


class TestWrite:
    def test_a_failure_leaves_no_list_behind(self, tool: ModuleType, tmp_path: Path) -> None:
        """前の版の一覧が今の zip の隣に残ると、一緒に上げられて誤った一覧を配る"""
        extra = {"Sashimono/_internal/av.libs/libnew-3-" + "3" * 32 + ".dll": b"new"}
        archive = _write(tmp_path, _zip(tool, extra=extra))
        out = tmp_path / tool.BOM_NAME
        out.write_text("{}", encoding="utf-8")
        assert tool.main(["write", "--archive", str(archive), "--out", str(out)]) == 1
        assert not out.exists()

    def test_the_zip_is_never_the_output(self, tool: ModuleType, tmp_path: Path) -> None:
        """前の一覧を消す所で、同じ場所を渡された配る zip を消さない"""
        archive = _write(tmp_path, _zip(tool))
        with pytest.raises(SystemExit):
            tool.main(["write", "--archive", str(archive), "--out", str(archive)])
        assert archive.is_file()

    def test_it_writes_beside_the_zip(self, tool: ModuleType, tmp_path: Path) -> None:
        """書いた一覧が作り直した物と違うと、release.py の照らしで必ず止まる"""
        archive = _write(tmp_path, _zip(tool))
        assert tool.main(["write", "--archive", str(archive)]) == 0
        out = tmp_path / tool.BOM_NAME
        assert json.loads(out.read_text(encoding="utf-8")) == tool.generate(archive).data
        assert tool.main(["check", str(archive), str(out)]) == 0


class TestCompare:
    def test_a_list_for_another_zip_is_caught(self, tool: ModuleType, tmp_path: Path) -> None:
        """組み直した zip の隣に前の zip の一覧が残っていると、配った物と違う一覧を公開する"""
        old = _write(tmp_path, _zip(tool), "old.zip")
        bom = tool.generate(old).data
        extra = {"Sashimono/_internal/av.libs/avutil-60-" + "1" * 32 + ".dll": b"rebuilt"}
        new = _write(tmp_path, _zip(tool, extra=extra), "new.zip")
        found = tool.mismatches(new, bom)
        assert any("SHA-256" in line for line in found)
        assert any("版が同じで中身が違う: FFmpeg" in line for line in found)
        assert tool.mismatches(old, bom) == []

    def test_differences_name_what_changed(self, tool: ModuleType, tmp_path: Path) -> None:
        """違いを出せないと、前の版から部品が出入りしても公開の前に気付けない"""
        before = tool.generate(_write(tmp_path, _zip(tool), "before.zip")).data
        after = json.loads(json.dumps(before))
        after["components"] = [c for c in after["components"] if c["name"] != "av"]
        for component in after["components"]:
            if component["name"] == "numpy":
                component["version"] = "9.9.9"
        after["components"].append({"type": "library", "name": "新しい部品", "version": "1.0"})
        lines = tool.differences(before, after)
        assert "足した: 新しい部品 1.0" in lines
        assert any(line.startswith("外した: av ") for line in lines)
        assert any(line.startswith("版が変わった: numpy ") for line in lines)
        assert tool.differences(before, before) == []

    def test_swapped_dlls_are_a_change(self, tool: ModuleType, tmp_path: Path) -> None:
        """2 つの DLL の中身が入れ替わっても、値だけを並べて比べると同じに見える"""
        before = tool.generate(_write(tmp_path, _zip(tool), "before.zip")).data
        after = json.loads(json.dumps(before))
        ffmpeg = next(c for c in after["components"] if c["name"] == "FFmpeg")
        first, second = ffmpeg["components"]
        first["hashes"], second["hashes"] = second["hashes"], first["hashes"]
        assert any(
            "版が同じで中身が違う: FFmpeg" in line for line in tool.differences(before, after)
        )

    @pytest.mark.parametrize("hashes", [None, [], "sha", [None], [{"alg": "MD5"}]])
    def test_a_list_with_broken_hashes_is_compared(
        self, tool: ModuleType, tmp_path: Path, hashes: object
    ) -> None:
        """欄の欠けた一覧で落ちると、release.py の 4 で「違う」と言えず、8 では参考の比べのせいで
        公開まで進めない ハッシュ無しとして比べ、ハッシュの付いた一覧とは違うと出す
        """
        before = tool.generate(_write(tmp_path, _zip(tool), "before.zip")).data
        after = json.loads(json.dumps(before))
        ffmpeg = next(c for c in after["components"] if c["name"] == "FFmpeg")
        ffmpeg["components"][0]["hashes"] = hashes
        assert any(
            "版が同じで中身が違う: FFmpeg" in line for line in tool.differences(before, after)
        )
        shapes: list[object] = [
            {"metadata": None},
            {"components": [1, None]},
            [],
            {"components": "x"},
        ]
        for broken in shapes:
            tool.differences(before, broken)
            assert tool.zip_digest(broken) == ""
