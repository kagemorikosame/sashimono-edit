"""Linux の試験版（tar.gz #688）の組み立て・部品の一覧・確かめの道具

組み立てそのものは Linux でしか走らない（CI の package.yml が組んで、まっさらな Ubuntu で確かめる）
ここで見るのは、どの OS でも走る決まり 表と写しがそろっているか・出どころの分からない物で止まるか
"""

from __future__ import annotations

import importlib.util
import io
import itertools
import json
import re
import struct
import sys
import tarfile
from pathlib import Path
from types import ModuleType

import pytest

from sashimono import linux_bundle, selfcheck
from sashimono.update import package as update_package
from sashimono.update.package import Layout, PackageError, stage

ROOT = Path(__file__).resolve().parent.parent
TOOLS = ROOT / "tools"


def _tool(name: str) -> ModuleType:
    """道具を読む 道具どうしは ``tools`` を探す道に足して読み合うので、同じ名前で 1 度だけ読む"""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module", autouse=True)
def _tools_on_path() -> None:
    if str(TOOLS) not in sys.path:
        sys.path.insert(0, str(TOOLS))


@pytest.fixture(scope="module")
def parts(_tools_on_path: None) -> ModuleType:
    return _tool("linux_parts")


@pytest.fixture(scope="module")
def builder(_tools_on_path: None) -> ModuleType:
    return _tool("build_linux")


@pytest.fixture(scope="module")
def sources(_tools_on_path: None) -> ModuleType:
    return _tool("collect_sources")


@pytest.fixture(scope="module")
def bom(_tools_on_path: None) -> ModuleType:
    return _tool("sbom")


class TestNotices:
    def test_every_listed_part_has_its_license_copy(self, parts: ModuleType) -> None:
        """表に載せた写しが無いまま配ると、その部品の使用許諾の条件（写しを添える）を破る"""
        text = parts.notices_text()
        found = parts.copied_licenses(text)
        for part in [*parts.native_parts(text), *parts.embedded_parts(text)]:
            for copy in part.copies:
                assert copy in found, part.name
        with pytest.raises(ValueError, match="写しが無い"):
            parts.copied_licenses(text.replace("alsa-lib-1.2.14/", "alsa-lib-9.9/"))

    def test_the_shared_tables_come_from_the_windows_notices(self, parts: ModuleType) -> None:
        """2 か所に持つと、版を上げた時に Linux の一覧だけ古い版のまま配る"""
        text = parts.notices_text()
        assert "<!-- " not in text
        assert "`numpy`" in text and "| pyo3 |" in text

    def test_gpl_parts_have_their_sources(self, parts: ModuleType, sources: ModuleType) -> None:
        """GPL・LGPL の部品を表に足してソースを足し忘れると、渡す約束のソースが無いまま配る"""
        offered = " ".join(
            f"{item.name} {item.version}" for item in (*sources.SOURCES, *sources.LINUX_SOURCES)
        ).lower()
        copyleft = [
            part.name for part in parts.native_parts(parts.notices_text()) if "GPL" in part.license
        ]
        assert {"FFmpeg", "x264", "GnuTLS", "libquadmath"} <= set(copyleft)
        for name in copyleft:
            assert ("qt" if name == "Qt 6" else name.lower()) in offered, name

    def test_linux_sources_go_to_every_release(self, sources: ModuleType) -> None:
        """Windows の Qt のモジュールだけで決めると、tar.gz の部品のソースが落ちる"""
        names = {source.name for source in sources.sources_for({"qtbase"})}
        assert {source.name for source in sources.LINUX_SOURCES} <= names
        # どれも sha256 を照らすか、Qt のように公式の置き場の物
        for source in sources.LINUX_SOURCES:
            assert source.expected_sha256 or source.qt_module, source.name


class TestQtFiles:
    def test_known_files_are_mapped_and_others_stop(self, sources: ModuleType) -> None:
        """どのソースから作られたか分からない Qt の部品を積むと、添付するソースを決められない"""
        modules, unknown = sources.linux_qt_modules(
            [
                "lib/libQt6Core.so.6",
                "lib/libicuuc.so.73",
                "plugins/wayland-decoration-client/libadwaita.so",
                "plugins/platforms/libqnew.so",
                "lib/libQt6Quick.so.6",
            ]
        )
        assert modules == {"qtbase", "qtwayland"}
        assert unknown == ["lib/libQt6Quick.so.6"]


def _elf(needed: list[str]) -> bytes:
    """NEEDED だけを持つ最小の ELF（64 ビット・リトルエンディアン）"""
    strings = b"\0"
    offsets = []
    for name in needed:
        offsets.append(len(strings))
        strings += name.encode() + b"\0"
    headers = 64 + 2 * 56
    dynamic_at = headers + len(strings)
    base = 0x1000
    dynamic = b"".join(struct.pack("<qQ", 1, offset) for offset in offsets)
    dynamic += struct.pack("<qQ", 5, base + headers) + struct.pack("<qQ", 0, 0)
    size = dynamic_at + len(dynamic)
    head = b"\x7fELF\x02\x01\x01" + bytes(9)
    head += struct.pack("<HHIQQQIHHHHHH", 3, 62, 1, 0, 64, 0, 0, 64, 56, 2, 0, 0, 0)
    load = struct.pack("<IIQQQQQQ", 1, 5, 0, base, base, size, size, 0x1000)
    dyn = struct.pack(
        "<IIQQQQQQ", 2, 6, dynamic_at, base + dynamic_at, base, len(dynamic), len(dynamic), 8
    )
    return head + load + dyn + strings + dynamic


class TestNeeds:
    def test_needed_names_are_read(self, parts: ModuleType) -> None:
        """読み違えると、足りない部品を見逃して、使う人の機械で起動しない物を配る"""
        assert parts.needed_libraries(_elf(["libc.so.6", "libnew.so.1"])) == [
            "libc.so.6",
            "libnew.so.1",
        ]
        assert parts.needed_libraries(b"MZ not an ELF") == []

    def test_a_library_from_nowhere_is_a_problem(self, parts: ModuleType) -> None:
        """見逃すと、組み立てた機械でだけ動き、使う人には「共有の部品が無い」で起動しない"""
        needs = {"_internal/a.so": ["libc.so.6", "libb.so", "libnew.so.1"]}
        problems = parts.unknown_needs(needs, ["libb.so"])
        assert len(problems) == 1 and "libnew.so.1" in problems[0]

    def test_gtk_is_optional_only_for_its_plugin(self, parts: ModuleType) -> None:
        """GTK を読むのが Qt の見た目の差し込みだけなら、無い機械でも起動できる"""
        assert parts.unknown_needs({"p/libqgtk3.so": ["libgtk-3.so.0"]}, []) == []
        assert parts.unknown_needs({"p/libother.so": ["libgtk-3.so.0"]}, [])


class TestBuilding:
    def test_windows_only_arguments_are_left_out(self, builder: ModuleType, tmp_path: Path) -> None:
        """ELF に入れられない引数が残ると組めず、GL の道が欠けると X11 か Wayland で描けない"""
        arguments = builder.pyinstaller_arguments(tmp_path / "work", tmp_path / "dist")
        assert "--icon" not in arguments and "--version-file" not in arguments
        pairs = set(itertools.pairwise(arguments))
        for name in ("OpenGL.platform.egl", "OpenGL.platform.glx"):
            assert ("--hidden-import", name) in pairs
        for name in builder.LEFT_OUT_MODULES:
            assert ("--exclude-module", name) in pairs
            assert ("--hidden-import", name) not in pairs
        assert arguments[-1].endswith(".py")

    def test_system_libraries_are_dropped_and_links_kept(
        self, builder: ModuleType, tmp_path: Path
    ) -> None:
        """組み立てた機械の libstdc++ を配ると、新しい Mesa が読めずに GL が 1 つも作れない"""
        for name in ("libstdc++.so.6", "libours.so"):
            (tmp_path / name).write_bytes(b"x")
        dropped = builder.drop_system_libraries(
            tmp_path,
            [
                ("libstdc++.so.6", "/lib/x86_64-linux-gnu/libstdc++.so.6", "BINARY"),
                ("libours.so", "/opt/build/lib/libours.so", "BINARY"),
                ("linked.so", "/usr/lib/linked.so", "SYMLINK"),
            ],
        )
        assert dropped == ["libstdc++.so.6"]
        assert [path.name for path in tmp_path.iterdir()] == ["libours.so"]

    def test_an_unused_qt_part_that_went_away_stops(
        self, builder: ModuleType, tmp_path: Path
    ) -> None:
        """綴りが変わったのに黙って進むと、外したはずの部品をソース無しで配る"""
        (tmp_path / "here").mkdir()
        with pytest.raises(ValueError, match="gone"):
            builder.drop_unused_qt(tmp_path, ("here", "gone"))
        assert (tmp_path / "here").exists()
        builder.drop_unused_qt(tmp_path, ("here",))
        assert not (tmp_path / "here").exists()

    def test_an_unlisted_library_stops(self, builder: ModuleType, parts: ModuleType) -> None:
        """PyAV が部品を増やした時に気付けないと、使用許諾の分からない物を配る"""
        listed = [
            parts.Part("FFmpeg", "8", "LGPL", (), "_internal/av.libs/", ("libav*",)),
            parts.Part("x264", "1", "GPL", (), "_internal/av.libs/", ("libx264*",)),
        ]
        files = {"_internal/av.libs/libavutil.so.60": "av", "_internal/av.libs/libnew.so.1": "av"}
        problems = builder.part_problems(files, listed)
        assert any("libnew.so.1" in problem for problem in problems)
        assert any("x264" in problem and "積んでいない" in problem for problem in problems)

    def test_another_python_stops(
        self, builder: ModuleType, parts: ModuleType, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """別の日付の Python で組むと、組み込まれた OpenSSL の版が写しと一覧に書いた物と違う"""
        monkeypatch.setattr(parts, "PYTHON_BUILD", "20000101")
        problems = builder.python_problems(parts.notices_text())
        assert len(problems) == 1 and "20000101" in problems[0]

    def test_the_archive_keeps_modes_and_no_names(
        self, builder: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """実行の印が落ちると起動できない 組んだ人の名前が残ると公開される"""
        bundle = tmp_path / "Sashimono"
        bundle.mkdir()
        (bundle / "Sashimono").write_bytes(b"\x7fELF")
        (bundle / "README.txt").write_text("x", encoding="utf-8")
        original = tarfile.TarFile.gettarinfo

        def owned(self: tarfile.TarFile, *args: object, **names: object) -> tarfile.TarInfo:
            # Windows のファイルは実行の印も持ち主も持たないので、Linux の形を写す
            info = original(self, *args, **names)  # type: ignore[arg-type]
            info.uname, info.uid = "person", 1000
            info.mode = 0o775 if info.name == "Sashimono/Sashimono" else 0o664
            return info

        monkeypatch.setattr(tarfile.TarFile, "gettarinfo", owned)
        target = builder.make_archive(bundle, tmp_path / "out" / "a.tar.gz")
        with tarfile.open(target) as archive:
            members = {member.name: member for member in archive}
        assert members["Sashimono/Sashimono"].mode == 0o755
        assert members["Sashimono/README.txt"].mode == 0o644
        assert {(item.uname, item.uid) for item in members.values()} == {("", 0)}
        assert len([name for name in members if "/" not in name]) == 2


def _archive(path: Path, files: dict[str, bytes], links: dict[str, str] | None = None) -> Path:
    with tarfile.open(path, "w:gz") as archive:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        for name, target in (links or {}).items():
            info = tarfile.TarInfo(name)
            info.type, info.linkname = tarfile.SYMTYPE, target
            archive.addfile(info)
    return path


@pytest.fixture
def contents(parts: ModuleType) -> dict[str, bytes]:
    """本物の一覧と、表の部品を 1 つずつ持つ tar.gz の中身"""
    text = parts.notices_text()
    owners = {"_internal/libpython3.14.so.1.0": "python"}
    listed = parts.native_parts(text)
    for part in listed:
        # 表の型に当たる名前を作る 上の行の型に先に当たる物は選ばない
        owners[
            next(
                name
                for pattern in part.patterns
                for filled in ("0", "0.so", "-0.so.1", ".so.1")
                for name in [part.place + pattern.replace("*", filled)]
                if parts.is_library(name) and parts.part_of(name, listed) is part
            )
        ] = "build"
    build_package = _tool("build_package")
    owners = {
        name: build_package.OWNER_PYTHON if owner == "python" else build_package.OWNER_BUILD
        for name, owner in owners.items()
    }
    files = {f"Sashimono/{name}": name.encode() for name in owners}
    from package_notices import rust_crates

    crates = [crate.copy for crate in rust_crates(text).values() if crate.bundled]
    for relative in parts.copied_licenses(text, crates):
        files[f"Sashimono/licenses/{relative}"] = b"license"
    files["Sashimono/THIRD_PARTY_NOTICES.txt"] = text.encode("utf-8")
    files["Sashimono/build-info.json"] = json.dumps(
        {"version": "1.2.3", "python_abi": "cp314"}
    ).encode()
    files["Sashimono/bundled-files.json"] = json.dumps({"files": owners, "packages": {}}).encode()
    return files


class TestBill:
    NAME = "SashimonoEdit-1.2.3-linux-x64.tar.gz"

    def test_every_part_is_listed(
        self, bom: ModuleType, contents: dict[str, bytes], tmp_path: Path
    ) -> None:
        """部品が一覧から漏れると、脆弱性の知らせが出ても積んでいると気付けない"""
        bill = bom.generate(_archive(tmp_path / self.NAME, contents)).data
        found = {item["name"]: item for item in bill["components"]}
        assert {"FFmpeg", "Qt 6", "GnuTLS", "OpenSSL", "Python", "pyo3"} <= set(found)
        assert bill["metadata"]["component"]["version"] == "1.2.3"

    @pytest.mark.parametrize(
        ("name", "said"),
        [
            ("_internal/stray.so", "組み立ての記録に無い"),
            ("../outside", "組み立ての記録に無い"),
        ],
    )
    def test_a_stray_file_stops_it(
        self,
        bom: ModuleType,
        contents: dict[str, bytes],
        tmp_path: Path,
        name: str,
        said: str,
    ) -> None:
        """出どころの分からない物を載せずに一覧だけ出すと、無いことになったまま配る"""
        path = f"Sashimono/{name}" if not name.startswith("..") else "outside"
        with pytest.raises(bom.BomError) as caught:
            bom.generate(_archive(tmp_path / self.NAME, {**contents, path: b"x"}))
        assert any(said in problem for problem in caught.value.problems)

    @pytest.mark.parametrize("target", ["/etc/passwd", "../../outside", "missing.so"])
    def test_a_link_to_nothing_stops_it(
        self, bom: ModuleType, contents: dict[str, bytes], tmp_path: Path, target: str
    ) -> None:
        """外した部品を指すリンクを配ると、読む側が見つけられずに落ちる"""
        archive = _archive(tmp_path / self.NAME, contents, {"Sashimono/link.so": target})
        with pytest.raises(bom.BomError) as caught:
            bom.generate(archive)
        assert any("link.so" in problem for problem in caught.value.problems)

    def test_a_missing_license_copy_stops_it(
        self, bom: ModuleType, contents: dict[str, bytes], tmp_path: Path
    ) -> None:
        """写しを添えずに配ると、その部品の使用許諾の条件を破る"""
        del contents["Sashimono/licenses/alsa-lib-1.2.14/COPYING"]
        with pytest.raises(bom.BomError) as caught:
            bom.generate(_archive(tmp_path / self.NAME, contents))
        assert any("alsa-lib" in problem for problem in caught.value.problems)


class TestStarting:
    """起動の頭で直す環境変数"""

    def test_children_get_the_original_library_path(self) -> None:
        """こちらの部品の道を渡すと、ブラウザを開く xdg-open が別の Qt を読んで落ちる"""
        environ = {"LD_LIBRARY_PATH": "/app/_internal", "LD_LIBRARY_PATH_ORIG": "/mine"}
        linux_bundle.prepare_environment(environ, active=True, certificates=())
        assert environ == {"LD_LIBRARY_PATH": "/mine"}
        environ = {"LD_LIBRARY_PATH": "/app/_internal"}
        linux_bundle.prepare_environment(environ, active=True, certificates=())
        assert environ == {}

    def test_certificates_are_found_unless_chosen(self, tmp_path: Path) -> None:
        """証明書が見つからないと、更新の確認が毎回「確かめられない」になる"""
        bundle = tmp_path / "ca.crt"
        bundle.write_text("x", encoding="ascii")
        names = (str(tmp_path / "none"), str(bundle))
        environ: dict[str, str] = {}
        linux_bundle.prepare_environment(environ, active=True, certificates=names)
        assert environ["SSL_CERT_FILE"] == str(bundle)
        environ = {"SSL_CERT_DIR": "/mine"}
        linux_bundle.prepare_environment(environ, active=True, certificates=names)
        assert environ == {"SSL_CERT_DIR": "/mine"}

    def test_development_is_left_alone(self) -> None:
        """開発の環境で消すと、開発者が自分で足した部品の道が黙って効かなくなる"""
        environ = {"LD_LIBRARY_PATH": "/mine"}
        linux_bundle.prepare_environment(environ)
        assert environ == {"LD_LIBRARY_PATH": "/mine"}


class TestUpdating:
    """目録が指すのは Windows の zip だけ Linux の版はそれを落とさない"""

    def test_only_windows_replaces_itself(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """逆になると、Windows の自動更新が止まるか、Linux が動かない版へ入れ替わる"""
        monkeypatch.setattr(update_package, "app_dir", lambda: tmp_path)
        for platform, replaceable in (("win32", True), ("linux", False)):
            monkeypatch.setattr(sys, "platform", platform)
            layout = update_package.current_layout()
            assert layout is not None and layout.replaceable is replaceable

    def test_nothing_is_staged(self, tmp_path: Path) -> None:
        """呼ぶ所が増えて素通しすると、Linux の置き場が Windows の版へ入れ替わって起動しなくなる"""
        layout = Layout(tmp_path / "Sashimono", replaceable=False)
        with pytest.raises(PackageError, match="自動では入れ替えられない"):
            stage(None, None, layout)  # type: ignore[arg-type]


def test_the_windows_runtime_is_not_looked_for_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    """Linux の配布版で VC++ の部品を探すと必ず落ち、動いている版を壊れていると伝える"""
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "platform", "linux")
    assert "Windows だけ" in selfcheck._vc_runtime()


def test_opengl_asks_qt_for_the_current_context(monkeypatch: pytest.MonkeyPatch) -> None:
    """PyOpenGL が GLX、Qt が EGL を選ぶと、コンテキストがあるのに「無い」と言われて描けない"""
    from sashimono.engine.gpu import current

    class _Platform:
        PLATFORM = type("P", (), {"GetCurrentContext": None, "CurrentContextIsValid": None})()
        GetCurrentContext = CurrentContextIsValid = None

    monkeypatch.setattr(current, "gl_platform", _Platform)
    current.follow_qt_context(active=False)
    assert _Platform.GetCurrentContext is None
    current.follow_qt_context(active=True)
    assert _Platform.GetCurrentContext is current.qt_current_context
    assert _Platform.PLATFORM.CurrentContextIsValid is current.qt_current_context


class TestTheCleanCheck:
    SCRIPT = (TOOLS / "check_clean_linux.sh").read_text(encoding="utf-8")

    def test_it_looks_for_real_self_check_items(self) -> None:
        """名前が変わったのに道具が古いと、正しい版が CI で落ち続ける"""
        line = next(line for line in self.SCRIPT.splitlines() if "for item in" in line)
        names = re.findall(r"'([^']+)'", line)
        known = {value for key, value in vars(selfcheck).items() if key.endswith("CHECK_NAME")}
        assert len(names) >= 5 and set(names) <= known

    def test_scripts_have_unix_line_ends(self) -> None:
        """Windows で取り出したときに CRLF になると、sh が「\\r が無い」で起動しない"""
        attributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")
        assert re.search(r"^\*\.sh text eol=lf$", attributes, flags=re.M)

    def test_the_packages_come_from_the_readme(self, builder: ModuleType) -> None:
        """道具が説明書きの行から名前を取れないと、書き忘れた部品を見つけられない"""
        command = re.search(r"sudo apt install(?:.*\\\n)*.*", builder.README_TEXT)
        assert command is not None
        words = command.group().replace("\\\n", " ").split()
        assert tuple(words[3:]) == builder.REQUIRED_PACKAGES

    def test_every_borrowed_library_is_installed_or_pulled_in(
        self, builder: ModuleType, parts: ModuleType
    ) -> None:
        """借りる物の表に足して入れ方に足し忘れると、説明書きのとおりに入れても起動しない

        ほかの包みが連れてくる物は、まっさらな Ubuntu の確かめ（CI）が見る
        """
        assert set(parts.OPENED_BY_NAME.values()) <= set(builder.REQUIRED_PACKAGES)
