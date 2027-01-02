r"""Linux の試験版（tar.gz）を組み立てる（#688）

    python tools/build_linux.py        （Ubuntu 22.04 の上で 手順は docs/development.md）

Windows の zip（build_package.py）と同じ部品を使い、違う所だけをここに書く

1. Rust の部品を組み、PyInstaller で ``Sashimono`` と部品一式（``_internal``）を組み立てる
2. OS から拾われた部品（``/lib`` ``/usr/lib`` の物）を外す 出どころの使用許諾をそろえられず、
   動かす機械の OpenGL のドライバとも食い違う 使わない Qt の部品も外す
3. 残った部品が読む物が、積んだ物か「OS から借りる物」の表（``linux_parts.SYSTEM_LIBRARIES``）に
   あるかを確かめる 無ければ止まる
4. 使用許諾の写しと一覧を置く 出どころの分からないファイル・表に無い部品があれば止まる
5. ``dist/SashimonoEdit-<版>-linux-x64.tar.gz`` にまとめる（リンクと実行の印を保つ）

組み立てた機械の glibc より古い OS では動かない 下限（Ubuntu 22.04 glibc 2.35）にそろえるため、
組むのも 22.04 の上にする 積む PySide6 の wheel の下限（glibc 2.34）が、それより下を許さない

tar.gz からの確かめは、まっさらな Ubuntu で ``tools/check_clean_linux.sh`` が行う
（組み立てた機械で確かめると、入っている Python と部品を拾って通る）
"""

from __future__ import annotations

import argparse
import ast
import importlib
import shutil
import sqlite3
import ssl
import sys
import tarfile
import zlib
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_native  # noqa: E402
import build_package  # noqa: E402
import collect_sources  # noqa: E402
import linux_parts  # noqa: E402
from package_notices import rust_crates  # noqa: E402

from sashimono import __version__  # noqa: E402
from sashimono.app import CLI_EXECUTABLE, SELF_CHECK_FLAG  # noqa: E402
from sashimono.compat.aviutl.catalog import PORTABLE_SCRIPTS_DIR  # noqa: E402
from sashimono.links import INSTALL_URL, REPORT_URL  # noqa: E402
from sashimono.runtime import python_abi  # noqa: E402
from sashimono.update.package import write_build_info  # noqa: E402

APP_NAME = build_package.APP_NAME
LICENSES_DIR = build_package.LICENSES_DIR
NOTICES_NAME = build_package.NOTICES_NAME

#: tar.gz で最低限要る OS と入れる包み（Ubuntu・Debian の名前） 説明書きと README に同じ物を載せ、
#: まっさらな Ubuntu の確かめ（package.yml）もこれだけを入れて走らせる
REQUIRED_PACKAGES = (
    "libgl1",
    "libegl1",
    "libgl1-mesa-dri",
    "libglib2.0-0",
    "libfontconfig1",
    "libdbus-1-3",
    "libgssapi-krb5-2",
    "libxkbcommon-x11-0",
    "libxcb-cursor0",
    "libxcb-icccm4",
    "libxcb-image0",
    "libxcb-keysyms1",
    "libxcb-randr0",
    "libxcb-render-util0",
    "libxcb-shape0",
    "libxcb-xkb1",
    "libwayland-cursor0",
    "libwayland-egl1",
    "libportaudio2",
    "ca-certificates",
    "fonts-noto-cjk",
)

INSTALL_COMMAND = "sudo apt install " + " ".join(REQUIRED_PACKAGES)


def _wrapped(words: Sequence[str], width: int = 78) -> str:
    """端末へ貼れる形（行末の ``\\`` で続ける）に折り返す"""
    lines: list[str] = []
    line = ""
    for word in words:
        if line and len(line) + 1 + len(word) > width:
            lines.append(line)
            line = "  " + word
        else:
            line = f"{line} {word}" if line else word
    return " \\\n    ".join([*lines, line])


README_TEXT = f"""Sashimono Edit {__version__} Linux の試験版

これは試験版です 確かめたのは WSL（Windows の中の Ubuntu）と CI の Ubuntu だけで、
Linux を入れた実機では確かめていません

動く環境: 64 ビット（x86_64）の Ubuntu 22.04 以降か、glibc 2.35 以降の Linux
OpenGL 4.1 以上で描ける GPU とドライバ

起動: このフォルダの Sashimono
端末から: ./{CLI_EXECUTABLE}（画面を出さずに作品を作り編集する 結果は JSON
  例 ./{CLI_EXECUTABLE} info 作品.sme  コマンドの一覧は ./{CLI_EXECUTABLE} --help）

Sashimono だけを取り出さないでください 隣の _internal フォルダに Python などの部品が入っています

要る OS の部品（Ubuntu・Debian の名前 デスクトップ版ならほとんど入っています）

    {_wrapped(INSTALL_COMMAND.split())}

Windows 版との違い

- 自動では更新されません 新しい版が出ると知らせるので、配布のページから落として入れ替えてください
- AviUtl2 のプラグイン（.aux2 など Windows の部品）は使えません
- Windows の書体が無いので、同じ作品でも字の形と幅が変わることがあります

AviUtl のスクリプト（.anm2 .obj2 など）は、ソフトの〔互換〕→〔スクリプトフォルダを開く〕で
開くフォルダへ置けば読み込まれます この隣の {PORTABLE_SCRIPTS_DIR} フォルダに置いた物は、
起動したときにそのフォルダへ移します

動かないときは、このフォルダの端末で次を打つと、どの部品が動いていないかが 1 行ずつ出ます

    ./{APP_NAME} {SELF_CHECK_FLAG}

不具合・要望・使い方の質問は、ソフトの〔ヘルプ〕→〔不具合・要望を送る〕か次から送れます
「Linux の試験版」と書き、上の自己診断の結果も一緒に貼ってもらえると助かります

    {REPORT_URL}

使用許諾: Sashimono 本体は MIT（LICENSE.txt） 一緒に入れている部品に GPL の物が
あるため、この tar.gz は全体として GPL の条件で配っています 部品ごとの使用許諾と
ソースの入手先は THIRD_PARTY_NOTICES.txt と licenses フォルダにあります
"""

INSTALL_NOTE_TEXT = f"""Sashimono Edit {__version__} Linux の試験版の入れ方

1. {APP_NAME} フォルダを、フォルダごと置きます（例 ~/.local/opt）
   書き込める場所に置いてください
2. 要る OS の部品を入れます（Ubuntu・Debian の場合）

    {_wrapped(INSTALL_COMMAND.split())}

3. {APP_NAME} フォルダの中の {APP_NAME} を起動します

WSL と CI の Ubuntu で確かめた試験版です Linux を入れた実機では確かめていません

詳しい入れ方: {INSTALL_URL}
不具合・質問: {REPORT_URL}
"""

SCRIPTS_README = f"""AviUtl のスクリプトの置き場です

ここへ .anm2 .obj2 .cam2 .scn2 .tra2（と AviUtl1 世代の .anm .obj）を置くと、
{APP_NAME} を起動し直したときに読み込まれます 置いた物は起動したときに、ソフトの
〔互換〕→〔スクリプトフォルダを開く〕で開くフォルダへ移します（設定で変えられます）
"""

#: Linux でも積まない標準ライブラリ 端末の入力の部品と、Python 自身の試験の部品
#: どれも Windows の配布版には無く、本体も後から入れる部品も無い所で動く ``_dbm`` が組み込む
#: Berkeley DB は、配るならソースを渡す約束（Sleepycat）が増える
LEFT_OUT_MODULES = (
    "_curses",
    "_curses_panel",
    "_dbm",
    "_gdbm",
    "_xxtestfuzz",
    "curses",
    "readline",
    "xxsubtype",
)

#: 使用許諾の写しを持たない包み PySide6 の Linux の wheel は、Windows の物と違って写しが無い
#: LGPL-3.0 と GPL-3.0 の全文は ``licenses`` に置いてあり、写しの無いことは一覧に書いてある
WITHOUT_LICENSE_FILES = build_package.WITHOUT_LICENSE_FILES | {
    "pyside6",
    "pyside6_addons",
    "pyside6_essentials",
    "shiboken6",
}

#: PyInstaller が辿れない、名前で読まれる部品 PyOpenGL は画面の土台に合わせてどちらかを選ぶ
#: 片方だけ積むと、Wayland の机か X11 の机のどちらかで 1 枚も描けない
HIDDEN_IMPORTS = ("OpenGL.platform.egl", "OpenGL.platform.glx")

#: 使わない Qt の部品（``_internal`` からの相対） 理由は Windows（UNUSED_QT_PARTS）と同じ物の
#: ほかに、画面の土台のうち机の上で使わない物（組み込みの機械・遠隔の画面向け）
_QT = "PySide6/Qt"
UNUSED_QT_PARTS = (
    f"{_QT}/plugins/imageformats/libqpdf.so",
    f"{_QT}/lib/libQt6Pdf.so.6",
    f"{_QT}/plugins/platforminputcontexts/libqtvirtualkeyboardplugin.so",
    f"{_QT}/lib/libQt6VirtualKeyboard.so.6",
    f"{_QT}/lib/libQt6VirtualKeyboardQml.so.6",
    f"{_QT}/lib/libQt6Quick.so.6",
    f"{_QT}/lib/libQt6Qml.so.6",
    f"{_QT}/lib/libQt6QmlMeta.so.6",
    f"{_QT}/lib/libQt6QmlModels.so.6",
    f"{_QT}/lib/libQt6QmlWorkerScript.so.6",
    f"{_QT}/plugins/egldeviceintegrations",
    f"{_QT}/plugins/generic",
    f"{_QT}/plugins/platforms/libqeglfs.so",
    f"{_QT}/plugins/platforms/libqlinuxfb.so",
    f"{_QT}/plugins/platforms/libqminimalegl.so",
    f"{_QT}/plugins/platforms/libqvkkhrdisplay.so",
    f"{_QT}/plugins/platforms/libqvnc.so",
    f"{_QT}/lib/libQt6EglFSDeviceIntegration.so.6",
    f"{_QT}/lib/libQt6EglFsKmsSupport.so.6",
    f"{_QT}/plugins/wayland-graphics-integration-client/libdmabuf-server.so",
    f"{_QT}/plugins/wayland-graphics-integration-client/libdrm-egl-server.so",
    f"{_QT}/plugins/wayland-graphics-integration-client/libshm-emulation-server.so",
    f"{_QT}/plugins/wayland-graphics-integration-client/libvulkan-server.so",
    f"{_QT}/plugins/wayland-shell-integration/libivi-shell.so",
    f"{_QT}/plugins/wayland-shell-integration/libqt-shell.so",
)


def pyinstaller_arguments(work: Path, dist: Path) -> list[str]:
    """Windows の引数（build_package.py）から、Windows だけの物を落として足りない物を足す"""
    shared = build_package.pyinstaller_arguments(work, dist)
    entry = shared.pop()
    arguments: list[str] = []
    position = 0
    while position < len(shared):
        name = shared[position]
        value = shared[position + 1] if position + 1 < len(shared) else ""
        # アイコンと版情報は exe の中の資源で、ELF には入れる所が無い
        if name in ("--icon", "--version-file") or (
            name in ("--hidden-import", "--collect-submodules") and value in LEFT_OUT_MODULES
        ):
            position += 2
            continue
        arguments.append(name)
        position += 1
    for module in HIDDEN_IMPORTS:
        arguments += ["--hidden-import", module]
    for module in LEFT_OUT_MODULES:
        arguments += ["--exclude-module", module]
    return [*arguments, entry]


def collected(record: Path) -> list[tuple[str, str, str]]:
    """組み立ての記録（置き先, 元の場所, 種類）"""
    entries = ast.literal_eval((record / "COLLECT-00.toc").read_text(encoding="utf-8"))[0]
    return [(str(entry[0]), str(entry[1]), str(entry[2])) for entry in entries]


def drop_system_libraries(internal: Path, entries: Iterable[tuple[str, str, str]]) -> list[str]:
    """OS の置き場から拾われた部品を外す 戻り値は外した物の名前"""
    dropped = []
    for placed, source, kind in entries:
        if kind == "SYMLINK" or not source.startswith(("/lib/", "/lib64/", "/usr/lib")):
            continue
        path = internal / placed
        if path.is_file() or path.is_symlink():
            path.unlink()
            dropped.append(path.name)
    return sorted(dropped)


def drop_unused_qt(internal: Path, parts: Sequence[str] = UNUSED_QT_PARTS) -> list[str]:
    """使わない Qt の部品を外す 無い物があれば綴りの間違いか Qt の並びが変わった印なので止める"""
    missing = [part for part in parts if not (internal / part).exists()]
    if missing:
        raise ValueError(f"外すはずの Qt の部品が無い: {'、'.join(missing)}")
    for part in parts:
        path = internal / part
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink()
    return list(parts)


def drop_dangling_links(bundle: Path) -> list[str]:
    """外した物を指していたリンク（PyInstaller が ``_internal`` の直下に置く）を消す"""
    dropped = []
    for path in sorted(bundle.rglob("*")):
        if path.is_symlink() and not path.exists():
            path.unlink()
            dropped.append(path.relative_to(bundle).as_posix())
    return dropped


def library_needs(bundle: Path) -> dict[str, list[str]]:
    """積んだ部品（リンクは除く）→ 読む物の名前"""
    needs = {}
    for path in sorted(bundle.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        if linux_parts.is_library(path.name) or path == bundle / APP_NAME:
            needs[path.relative_to(bundle).as_posix()] = linux_parts.needed_libraries(
                path.read_bytes()
            )
    return needs


def part_problems(files: Mapping[str, str], parts: Sequence[linux_parts.Part]) -> list[str]:
    """表に載せた置き場のファイルが、どれかの部品に当たるか 当たるファイルの無い行も止める"""
    problems = []
    seen: set[str] = set()
    for relative in sorted(files):
        if not linux_parts.is_library(relative):
            continue
        if not any(relative.startswith(part.place) for part in parts):
            continue
        part = linux_parts.part_of(relative, parts)
        if part is None:
            problems.append(f"{relative} がどの部品の物か、linux/notices.md の表に無い")
        else:
            seen.add(part.name)
    problems += [
        f"{part.name} が linux/notices.md の表にあるが、積んでいない"
        for part in parts
        if part.name not in seen
    ]
    return problems


def python_problems(text: str) -> list[str]:
    """走らせている Python が、写しと表をそろえた版か（組み込みの部品の版も照らす）"""
    problems = []
    running = ".".join(str(part) for part in sys.version_info[:3])
    build = Path(sys.base_prefix) / "BUILD"
    stamp = build.read_text(encoding="utf-8").strip() if build.is_file() else "無し"
    if (running, stamp) != (linux_parts.PYTHON_VERSION, linux_parts.PYTHON_BUILD):
        problems.append(
            f"組み立てに使う Python が {running}（python-build-standalone の日付 {stamp}） "
            f"{linux_parts.PYTHON_VERSION}（{linux_parts.PYTHON_BUILD}）で組む 上げる時は "
            "linux/notices.md の表と写しと linux_parts.py の版を一緒に直す"
        )
        return problems
    import pyexpat

    # 3.14 からの部品 組み立てる Python は上で照らした版なので必ずある（検証は 3.12 でも走る）
    zstd = importlib.import_module("compression.zstd")

    found = {
        "OpenSSL": ssl.OPENSSL_VERSION.split()[1],
        "SQLite": sqlite3.sqlite_version,
        "zlib": zlib.ZLIB_RUNTIME_VERSION,
        "Expat": pyexpat.EXPAT_VERSION.removeprefix("expat_"),
        "Zstandard": zstd.zstd_version,
    }
    listed = {part.name: part.version_cell for part in linux_parts.embedded_parts(text)}
    problems += [
        f"Python に組み込まれた {name} は {version} 表は {listed.get(name, '無し')}"
        for name, version in found.items()
        if listed.get(name) != version
    ]
    return problems


def source_problems(internal: Path, qt_modules: Iterable[str]) -> list[str]:
    """添付するソース（collect_sources.py）の版と、積んだ部品の版の食い違い"""
    problems = []
    avutil = sorted((internal / "av.libs").glob("libavutil-*.so*"))
    if not avutil or collect_sources.FFMPEG_VERSION.encode() not in avutil[0].read_bytes():
        problems.append(f"積んだ FFmpeg が {collect_sources.FFMPEG_VERSION} でない")
    core = internal / _QT / "lib" / "libQt6Core.so.6"
    if not core.is_file() or collect_sources.QT_VERSION.encode() not in core.read_bytes():
        problems.append(f"積んだ Qt が {collect_sources.QT_VERSION} でない")
    have = {source.qt_module for source in collect_sources.LINUX_SOURCES if source.qt_module}
    problems += [
        f"Qt の {module} のソースを添付する決まりが無い（collect_sources.LINUX_SOURCES）"
        for module in sorted(set(qt_modules) - have - set(collect_sources.SHARED_QT_MODULES))
    ]
    return problems


def assemble(bundle: Path, text: str) -> None:
    """組み立てたフォルダへ、使う人が触る物と使用許諾を足す"""
    scripts = bundle / PORTABLE_SCRIPTS_DIR
    scripts.mkdir(exist_ok=True)
    (scripts / "README.txt").write_text(SCRIPTS_README, encoding="utf-8")
    (bundle / "README.txt").write_text(README_TEXT, encoding="utf-8")
    shutil.copyfile(ROOT / "LICENSE", bundle / "LICENSE.txt")
    (bundle / NOTICES_NAME).write_text(text, encoding="utf-8")
    cli = bundle / CLI_EXECUTABLE
    shutil.copyfile(linux_parts.CLI_SCRIPT, cli)
    cli.chmod(0o755)
    # 入れ替え係の台本は積まない（Linux は自動で入れ替えない） 版と Python だけを書く
    write_build_info(bundle, __version__, python_abi())
    copies = (crate.copy for crate in rust_crates(text).values() if crate.bundled)
    for relative, source in linux_parts.copied_licenses(text, copies).items():
        destination = bundle / LICENSES_DIR / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)


def make_archive(bundle: Path, target: Path) -> Path:
    """フォルダごと tar.gz にする 展開すると ``Sashimono/`` と入れ方の説明ができる

    リンクはリンクのまま入れる（実体を入れると 130 MB 膨らみ、Qt の部品が 2 つ読まれる）
    組み立てた人の名前と番号は入れない 権限も、実行する物かどうかだけにそろえる
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    target.unlink(missing_ok=True)
    temporary = target.with_name(target.name + ".writing")

    def plain(info: tarfile.TarInfo) -> tarfile.TarInfo:
        info.uid = info.gid = 0
        info.uname = info.gname = ""
        if not info.issym():
            info.mode = 0o755 if info.isdir() or info.mode & 0o100 else 0o644
        return info

    note = bundle.with_name(build_package.INSTALL_NOTE_NAME)
    try:
        note.write_text(INSTALL_NOTE_TEXT, encoding="utf-8")
        with tarfile.open(temporary, "w:gz", compresslevel=6) as archive:
            archive.add(note, build_package.INSTALL_NOTE_NAME, filter=plain)
            archive.add(bundle, APP_NAME, recursive=False, filter=plain)
            for path in sorted(bundle.rglob("*")):
                name = PurePosixPath(APP_NAME, path.relative_to(bundle).as_posix())
                archive.add(path, str(name), recursive=False, filter=plain)
        temporary.replace(target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    finally:
        note.unlink(missing_ok=True)
    return target


def _print_problems(problems: Iterable[str]) -> int:
    for problem in problems:
        print(f"[NG] {problem}")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--skip-build", action="store_true", help="組み立て済みを使う")
    parser.add_argument(
        "--print-packages",
        action="store_true",
        help="要る OS の包みの名前だけを出す（CI の確かめが入れる）",
    )
    args = parser.parse_args(argv)
    if args.print_packages:
        print(" ".join(REQUIRED_PACKAGES))
        return 0
    if not sys.platform.startswith("linux"):
        return _print_problems(["Linux の上で組み立てる（Windows は tools/build_package.py）"])

    text = linux_parts.notices_text()
    problems = python_problems(text)
    if problems:
        return _print_problems(problems)
    work = ROOT / "build" / "pyinstaller-linux"
    dist = ROOT / "dist"
    bundle = dist / APP_NAME
    internal = bundle / "_internal"
    record = work / APP_NAME
    target = dist / linux_parts.archive_name(__version__)
    target.unlink(missing_ok=True)

    if not args.skip_build:
        import PyInstaller.__main__

        try:
            build_native.build()
        except build_native.NativeBuildError as exc:
            return _print_problems([str(exc)])
        PyInstaller.__main__.run(pyinstaller_arguments(work, dist))
        dropped = drop_system_libraries(internal, collected(record))
        print(f"OS の部品を外した: {len(dropped)} 個（{'、'.join(dropped)}）")
        drop_unused_qt(internal)
        drop_dangling_links(bundle)
    if not (bundle / APP_NAME).is_file():
        return _print_problems([f"{bundle} に {APP_NAME} が無い 組み立てに失敗している"])

    needs = library_needs(bundle)
    problems = linux_parts.unknown_needs(needs, (PurePosixPath(name).name for name in needs))
    untracked = [
        name for name in build_package.untracked_files(bundle, record) if name != CLI_EXECUTABLE
    ]
    problems += [f"組み立ての記録に無いファイルがある: {name}" for name in untracked]
    problems += [
        f"後から入れる部品が使う標準ライブラリが無い: {name}"
        for name in build_package.missing_stdlib(record)
        if name not in LEFT_OUT_MODULES
    ]
    extensions = list((internal / "sashimono" / "native").glob("_ext*.so"))
    if len(extensions) != 1:
        problems.append(f"Rust の部品（sashimono/native/_ext*.so）が 1 つでない: {extensions}")
    sources = [
        source
        for source in build_package.bundled_sources(record)
        if not str(source).startswith(("/lib/", "/lib64/", "/usr/lib"))
    ]
    base = Path(sys.base_prefix)
    problems += build_package.collect_licenses(
        bundle,
        sources,
        (ROOT / "src", record),
        python_license=base
        / "lib"
        / f"python{sys.version_info[0]}.{sys.version_info[1]}"
        / "LICENSE.txt",
        notices=text,
        without_files=WITHOUT_LICENSE_FILES,
    )
    data = build_package.bundle_record(bundle, record, executables=(APP_NAME,))
    files = data["files"]
    assert isinstance(files, dict)
    problems += part_problems(files, linux_parts.native_parts(text))
    modules, unknown = collect_sources.linux_qt_modules(
        name.removeprefix(f"_internal/{_QT}/")
        for name in files
        if name.startswith(f"_internal/{_QT}/")
    )
    problems += [f"どの Qt のモジュールの物か分からない: {name}" for name in unknown]
    problems += source_problems(internal, modules)
    if problems:
        return _print_problems(problems)

    assemble(bundle, text)
    build_package.write_bundle_record(bundle, data)
    archive = make_archive(bundle, target)
    size = archive.stat().st_size / (1 << 20)
    print(f"できた: {archive}（{size:.0f} MB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
