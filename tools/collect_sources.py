r"""配る物に積んだ GPL / LGPL の部品と Rust の部品の、対応するソースを集める（リリースで使う）

    .venv\Scripts\python.exe tools\collect_sources.py --check   （入手先に届くかだけ見る）
    .venv\Scripts\python.exe tools\collect_sources.py           （dist\sources へ落とす）

zip は GPL の条件で配る（THIRD_PARTY_NOTICES.md） GPL と LGPL は、バイナリを配る側が
対応するソースを渡せる状態を保つことを求める 上流の置き場は消えたり移ったりするので、
リリースのたびに**積んだのと同じ版**のソースを落とし、版ごとのソースのリリース
（``sources-<版>`` :func:`release_tag`）へ添付する 0.2.8 までは版のリリース（``v<版>``）に
並べていたが、配る zip 1 つに tarball が 11 個並び、初めて来た人がどれを落とすか迷った（#571）

落とした物は ``dist\sources`` に置き、sha256 の一覧と manifest（取得元・版・sha256）を書く
上流が sha256 を公開している物（pyav-ffmpeg の組み立て設定に書かれている物）は照合し、
合わなければ消して止まる

版は手で書いてある 積んでいる部品の版と食い違ったまま落とすと、別の版のソースを
添付することになるので、落とす前に組み立てたフォルダ（``dist\\Sashimono\\_internal``）の
DLL から実際に積んだ版を読んで突き合わせる 道具を動かす Python 環境の版は見ない
開発用の .venv と配る zip の部品は版が違うことがある（0.2.3 で正しい zip を NG にした）
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import hashlib
import io
import json
import re
import sys
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))

from package_notices import NOTICES_SOURCE, rust_crates  # noqa: E402

#: 積んでいる FFmpeg（PyAV 18.1.0 の wheel は pyav-ffmpeg 8.1.2-1 の組み立てを使う）
FFMPEG_VERSION = "8.1.2"
#: 積んでいる Qt と PySide6
QT_VERSION = "6.11.2"
#: tools/build_package.py が組み立てるフォルダの名前 積んだ Qt をここから数える
BUNDLE_NAME = "Sashimono"
#: FFmpeg 本体の DLL の名前の頭 av.libs には x264 など別の部品の DLL も並ぶ
FFMPEG_DLLS = (
    "avcodec-",
    "avdevice-",
    "avfilter-",
    "avformat-",
    "avutil-",
    "swresample-",
    "swscale-",
)
_SHIBOKEN_VERSION = re.compile(rb"__version_info__\0+(\d+\.\d+\.\d+)\0")
#: Qt の置き場は major.minor のフォルダの下にある 版から作り、上げたときの直し忘れを防ぐ
_QT_SERIES = ".".join(QT_VERSION.split(".")[:2])
#: 前のリリースに添付した写しの置き場 上流から消えた物はここから落とす
#: 版のどのリリースに置いたかは :func:`attached_url` が決める
_OWN_RELEASES = "https://github.com/kagemorikosame/sashimono-edit/releases/download"
#: ソースを版のリリースから分け、``sources-<版>`` のリリースへ置き始めた版（#571）
#: これより前の版の写しは版のリリース（``v<版>``）にある 公開済みのリリースの Assets は
#: 書き換えないので、前の版のソースは前の置き場のまま残る
SEPARATE_SOURCES_SINCE = (0, 2, 9)
_VERSION_HEAD = re.compile(r"(\d+)\.(\d+)\.(\d+)")

_QT = f"https://download.qt.io/official_releases/qt/{_QT_SERIES}/{QT_VERSION}/submodules"


def release_tag(version: str) -> str:
    """版 ``version`` のソースを置くリリースのタグ（``sources-0.2.9``）

    版のリリースとは別に作り、プレリリースにして一覧で目立たなくする 名前に版を入れるのは、
    配った zip とソースの組み合わせを名前だけで辿れるようにするため 版のリリースノートの
    雛形（``release.yml``）も同じ名前でリンクを張る（揃っているかは試験が見る）
    """
    return f"sources-{version}"


def attached_url(version: str, filename: str) -> str:
    """版 ``version`` のリリースのときに添付したソースの写しの URL

    0.2.8 までは版のリリース（``v<版>``）、0.2.9 からはソースのリリース（:func:`release_tag`）
    上流から消えた物をどの版の写しから落とすかを書くときに使う 置き場を決め打ちで書くと、
    分けた後の版の写しを、ソースの無い版のリリースから探して 404 で止まる
    """
    found = _VERSION_HEAD.match(version)
    if found is None:
        raise ValueError(f"版の形でない: {version}")
    numbers = tuple(int(part) for part in found.groups())
    tag = f"v{version}" if numbers < SEPARATE_SOURCES_SINCE else release_tag(version)
    return f"{_OWN_RELEASES}/{tag}/{filename}"


@dataclass(frozen=True, slots=True)
class Source:
    """落とすソース 1 つ"""

    name: str
    version: str
    url: str
    #: 上流が公開している sha256 無い物は落としたときの値を manifest に残す
    sha256: str | None
    license: str
    #: 保存するファイルの名前 URL の末尾がファイル名にならない物（コミットの tarball）に使う
    filename: str
    #: Qt のモジュール名 zip に積んだ Qt のファイルがこのモジュールの物のときだけ添付する
    qt_module: str | None = None
    #: 前のリリースの ``sources-SHA256SUMS.txt`` に記録した sha256 上流から消えて写しから落とす物に
    #: 付ける 照合はするが上流の公開値ではないので、manifest の
    #: ``verified_against_upstream`` は偽のまま
    recorded_sha256: str | None = None

    @property
    def expected_sha256(self) -> str | None:
        """照らす sha256 上流の公開値が無ければ、前に記録した値"""
        return self.sha256 or self.recorded_sha256


#: Qt のモジュール ソースは 1 モジュール 1 アーカイブで配られる
QT_MODULES = (
    "qtbase",
    "qtdeclarative",
    "qtsvg",
    "qtimageformats",
    "qtvirtualkeyboard",
    "qtwebengine",
    "qttranslations",
)

#: Qt の DLL とプラグインが、どのモジュールのソースから作られるか
#: 積んでいる物がどのモジュールの物かで、添付するソースを決める 決め打ちで全部添付すると
#: 積んでいない qtwebengine（580 MB）まで添付することになる
QT_FILE_MODULES: dict[str, str] = {
    **dict.fromkeys(
        (
            "qt6core",
            "qt6gui",
            "qt6network",
            "qt6opengl",
            "qt6openglwidgets",
            "qt6widgets",
            "qwindows",
            "qdirect2d",
            "qminimal",
            "qoffscreen",
            "qmodernwindowsstyle",
            "qgif",
            "qico",
            "qjpeg",
            "qcertonlybackend",
            "qopensslbackend",
            "qschannelbackend",
            "qnetworklistmanager",
            "qtuiotouchplugin",
        ),
        "qtbase",
    ),
    **dict.fromkeys(("qt6svg", "qsvg", "qsvgicon"), "qtsvg"),
    **dict.fromkeys(("qicns", "qtga", "qtiff", "qwbmp", "qwebp"), "qtimageformats"),
    **dict.fromkeys(("qt6pdf", "qpdf"), "qtwebengine"),
    **dict.fromkeys(
        ("qt6qml", "qt6qmlmeta", "qt6qmlmodels", "qt6qmlworkerscript", "qt6quick"),
        "qtdeclarative",
    ),
    **dict.fromkeys(("qt6virtualkeyboard", "qtvirtualkeyboardplugin"), "qtvirtualkeyboard"),
}

#: PySide6 のフォルダにあるが Qt のモジュールの物ではない物
#: PySide6 自身の部品（pyside-setup のソースで渡す 拡張子 .pyd の物も同じ）、Mesa の描画（MIT）、
#: VC++ の実行時部品
NOT_QT_MODULE_PREFIXES = ("pyside6", "opengl32sw", "msvcp", "vcruntime")


#: 添付するソースの一覧 版と sha256 は pyav-ffmpeg 8.1.2-1 の ``scripts/pkg.py`` から写した
#: （PyAV 18.1.0 の ``scripts/ffmpeg-8.1.json`` がこの組み立てを指している）
SOURCES: tuple[Source, ...] = (
    Source(
        "FFmpeg",
        FFMPEG_VERSION,
        f"https://ffmpeg.org/releases/ffmpeg-{FFMPEG_VERSION}.tar.xz",
        "464beb5e7bf0c311e68b45ae2f04e9cc2af88851abb4082231742a74d97b524c",
        "LGPL-3.0-or-later（--enable-version3）",
        f"ffmpeg-{FFMPEG_VERSION}.tar.xz",
    ),
    Source(
        "pyav-ffmpeg",
        "8.1.2-1",
        # 上流（github.com/PyAV-Org/pyav-ffmpeg）は 2026-11 に 8.1.2-1 のタグとリリースを消した
        # 0.2.3 のリリースに添付した写しから落とす 中身は 0.2.3 のときに上流から落とした物と
        # 同じ（sha256 は 0.2.3 の sources-SHA256SUMS.txt の値と照らした）
        attached_url("0.2.3", "pyav-ffmpeg-8.1.2-1.tar.gz"),
        # 組み立ての手順と FFmpeg・LAME・libvpx へ当てた差分 ソースと一緒に渡さないと、
        # 積んだ DLL と同じ物を組み立て直せない
        None,
        "BSD-3-Clause（組み立ての手順と差分）",
        "pyav-ffmpeg-8.1.2-1.tar.gz",
        # 写しが差し替えられていないかを、0.2.3 の sources-SHA256SUMS.txt の値で照らす
        recorded_sha256="a3bd63dba5336ec47766f8e59ba065d16342002d922c2f96cfed9d1a9b6da6d8",
    ),
    Source(
        "x264",
        "b35605ace3ddf7c1a5d67a2eb553f034aef41d55",
        # 本家（code.videolan.org）は道具からの取得をボット避けの画面で断る
        # 同じコミットを持つ GitHub の写しから落とす（中身はコミットで一意に決まる
        # tarball の作り方が違うので、本家の sha256 とは合わない）
        "https://github.com/mirror/x264/archive/b35605ace3ddf7c1a5d67a2eb553f034aef41d55.tar.gz",
        None,
        "GPL-2.0-or-later",
        "x264-b35605ace3ddf7c1a5d67a2eb553f034aef41d55.tar.gz",
    ),
    Source(
        "x265",
        "4.2",
        "https://bitbucket.org/multicoreware/x265_git/downloads/x265_4.2.tar.gz",
        "40b1ea0453e0309f0eba934e0ddf533f8f6295966679e8894e8f1c1c8d5e1210",
        "GPL-2.0-or-later",
        "x265_4.2.tar.gz",
    ),
    Source(
        "LAME",
        "3.100",
        "https://deb.debian.org/debian/pool/main/l/lame/lame_3.100.orig.tar.gz",
        "ddfe36cab873794038ae2c1210557ad34857a4b6bdc515785d1da9e175b1da1e",
        "LGPL-2.0-or-later",
        "lame_3.100.orig.tar.gz",
    ),
    Source(
        "libiconv",
        "1.19",
        "https://ftp.gnu.org/pub/gnu/libiconv/libiconv-1.19.tar.gz",
        None,
        "LGPL-2.1-or-later",
        "libiconv-1.19.tar.gz",
    ),
    *(
        Source(
            f"Qt {module}",
            QT_VERSION,
            f"{_QT}/{module}-everywhere-src-{QT_VERSION}.tar.xz",
            None,
            "LGPL-3.0-only",
            f"{module}-everywhere-src-{QT_VERSION}.tar.xz",
            qt_module=module,
        )
        for module in QT_MODULES
    ),
    Source(
        "PySide6 / shiboken6",
        QT_VERSION,
        "https://download.qt.io/official_releases/QtForPython/pyside6/"
        f"PySide6-{QT_VERSION}-src/pyside-setup-everywhere-src-{QT_VERSION}.tar.xz",
        None,
        "LGPL-3.0-only",
        f"pyside-setup-everywhere-src-{QT_VERSION}.tar.xz",
    ),
)

#: Rust の部品（#607）の crate の版を留めた所 crates.io が配る .crate の sha256 も書いてある
CARGO_LOCK = ROOT / "native" / "Cargo.lock"


def crate_sources(lock: str, notices: str) -> tuple[Source, ...]:
    """Rust の部品の crate のソース（Cargo.lock の crates.io の crate すべて）

    MIT や Apache-2.0 の crate でも添付する 配る拡張（``_ext.pyd``）は本体と crate を 1 つに
    組み込んだ物で、組み直すには crate のソースが要る GPL で配る zip の対応するソースに入る
    組み立てだけの crate（proc-macro など）も、組み直すのに要るので添付する
    sha256 は Cargo.lock の checksum（crates.io の目録が公開している値）と照らす 使用許諾は一覧の
    Rust の表から引き、表に無い crate があれば止める（一覧を直さずに crate を足させない）
    """
    rows = rust_crates(notices)
    found: list[Source] = []
    for entry in tomllib.loads(lock).get("package", []):
        if not str(entry.get("source", "")).startswith("registry+"):
            continue
        name, version = str(entry["name"]), str(entry["version"])
        row = rows.get(name)
        if row is None or row.version != version:
            raise ValueError(f"{name} {version} が {NOTICES_SOURCE.name} の Rust の表に無い")
        filename = f"{name}-{version}.crate"
        found.append(
            Source(
                f"Rust の crate {name}",
                version,
                f"https://static.crates.io/crates/{name}/{filename}",
                str(entry["checksum"]),
                row.license,
                filename,
            )
        )
    return tuple(sorted(found, key=lambda source: source.name))


SOURCES += crate_sources(
    CARGO_LOCK.read_text(encoding="utf-8"), NOTICES_SOURCE.read_text(encoding="utf-8")
)

#: Windows の zip にも積み、そのソースを Linux の分（#688）と分け合う Qt のモジュール
SHARED_QT_MODULES = ("qtbase", "qtsvg", "qtimageformats", "qttranslations")

#: Linux の試験版（tar.gz #688）にだけ積む GPL・LGPL の部品のソース 同じ ``sources-<版>`` の
#: リリースへ並べる Windows と同じ版の部品（FFmpeg・x264・x265・LAME・Qt の多く・PySide6・Rust の
#: crate）は上の :data:`SOURCES` の物で足りる 版と sha256 は pyav-ffmpeg 8.1.2-1 の
#: ``scripts/pkg.py`` から写した
#: 組み立て（build_linux.py）が、積んだ Qt のモジュールがここか :data:`SHARED_QT_MODULES` に
#: あるかを照らす 使用許諾の表（linux/notices.md）との食い違いは試験が見る
LINUX_SOURCES: tuple[Source, ...] = (
    Source(
        "alsa-lib",
        "1.2.14",
        "https://www.alsa-project.org/files/pub/lib/alsa-lib-1.2.14.tar.bz2",
        "be9c88a0b3604367dd74167a2b754a35e142f670292ae47a2fdef27a2ee97a32",
        "LGPL-2.1-or-later",
        "alsa-lib-1.2.14.tar.bz2",
    ),
    Source(
        "GnuTLS",
        "3.8.13",
        "https://www.gnupg.org/ftp/gcrypt/gnutls/v3.8/gnutls-3.8.13.tar.xz",
        "ffed8ec1bf09c2426d4f14aae377de4753b53e537d685e604e99a8b16ca9c97e",
        "LGPL-2.1-or-later",
        "gnutls-3.8.13.tar.xz",
    ),
    Source(
        "Nettle",
        "3.10.2",
        "https://ftp.gnu.org/gnu/nettle/nettle-3.10.2.tar.gz",
        "fe9ff51cb1f2abb5e65a6b8c10a92da0ab5ab6eaf26e7fc2b675c45f1fb519b5",
        "LGPL-3.0-or-later OR GPL-2.0-or-later",
        "nettle-3.10.2.tar.gz",
    ),
    Source(
        "GMP",
        "6.3.0",
        "https://ftp.gnu.org/gnu/gmp/gmp-6.3.0.tar.xz",
        "a3c2b80201b89e68616f4ad30bc66aee4927c3ce50e33929ca819d5c43538898",
        "LGPL-3.0-or-later OR GPL-2.0-or-later",
        "gmp-6.3.0.tar.xz",
    ),
    Source(
        "libunistring",
        "1.4.2",
        "https://ftp.gnu.org/gnu/libunistring/libunistring-1.4.2.tar.gz",
        "e82664b170064e62331962126b259d452d53b227bb4a93ab20040d846fec01d8",
        "LGPL-3.0-or-later OR GPL-2.0-or-later",
        "libunistring-1.4.2.tar.gz",
    ),
    Source(
        # numpy の wheel の libgfortran と libquadmath AlmaLinux 8 の包みの物で、Build ID を
        # 照らしてこの版と確かめた 本家の tarball に AlmaLinux の差分は無いので、ソースの包みを渡す
        "GCC（libgfortran・libquadmath）",
        "8.5.0-28.el8_10.alma.1",
        "https://repo.almalinux.org/vault/8/BaseOS/Source/Packages/"
        "gcc-8.5.0-28.el8_10.alma.1.src.rpm",
        None,
        "GPL-3.0-or-later WITH GCC-exception-3.1（libquadmath は LGPL-2.1-or-later）",
        "gcc-8.5.0-28.el8_10.alma.1.src.rpm",
        recorded_sha256="c94dbbd2cd6d5d01a5a6822ea18f8ce34942c25a80e17b4682d547d5e652dbd0",
    ),
    Source(
        "Qt qtwayland",
        QT_VERSION,
        f"{_QT}/qtwayland-everywhere-src-{QT_VERSION}.tar.xz",
        None,
        "LGPL-3.0-only",
        f"qtwayland-everywhere-src-{QT_VERSION}.tar.xz",
        qt_module="qtwayland",
    ),
)

#: Linux の Qt のファイル（``PySide6/Qt`` からの相対の型）が、どのモジュールのソースから作られるか
#: 上から順に当てる 6.11 の Wayland の土台は qtbase にあり、qtwayland に残るのは飾りの 1 つだけ
#: （qtbase と qtwayland のソースの並びで確かめた）
LINUX_QT_FILES: tuple[tuple[str, str | None], ...] = (
    ("translations/*.qm", "qttranslations"),
    # ICU は Qt のモジュールではない（使用許諾の写しだけで足りる）
    ("lib/libicu*.so.*", None),
    ("lib/libQt6Svg.so.6", "qtsvg"),
    ("plugins/imageformats/libqsvg.so", "qtsvg"),
    ("plugins/iconengines/libqsvgicon.so", "qtsvg"),
    *(
        (f"plugins/imageformats/libq{name}.so", "qtimageformats")
        for name in ("icns", "tga", "tiff", "wbmp", "webp")
    ),
    *((f"plugins/imageformats/libq{name}.so", "qtbase") for name in ("gif", "ico", "jpeg")),
    ("plugins/wayland-decoration-client/libadwaita.so", "qtwayland"),
    ("plugins/wayland-decoration-client/libbradient.so", "qtbase"),
    ("plugins/wayland-graphics-integration-client/libqt-plugin-wayland-egl.so", "qtbase"),
    *(
        (f"plugins/wayland-shell-integration/lib{name}.so", "qtbase")
        for name in ("xdg-shell", "fullscreen-shell-v1", "wl-shell-plugin")
    ),
    *(
        (f"plugins/{folder}/lib*.so", "qtbase")
        for folder in (
            "networkinformation",
            "platforminputcontexts",
            "platforms",
            "platformthemes",
            "tls",
            "xcbglintegrations",
        )
    ),
    *(
        (f"lib/libQt6{name}.so.6", "qtbase")
        for name in (
            "Core",
            "DBus",
            "Gui",
            "Network",
            "OpenGL",
            "OpenGLWidgets",
            "WaylandClient",
            "Widgets",
            "WlShellIntegration",
            "XcbQpa",
        )
    ),
)


def linux_qt_modules(files: Iterable[str]) -> tuple[set[str], list[str]]:
    """Linux の配布版の Qt のファイルから、積んだモジュールを数える 2 つ目は分からないファイル"""
    modules: set[str] = set()
    unknown: list[str] = []
    for name in sorted(files):
        found = next((row for row in LINUX_QT_FILES if fnmatch.fnmatchcase(name, row[0])), None)
        if found is None:
            unknown.append(name)
        elif found[1] is not None:
            modules.add(found[1])
    return modules, unknown


#: sha256 の一覧と manifest の名前 ソースの物と分かる名前にする 0.2.8 までは zip と同じ
#: リリースに並べており、`SHA256SUMS` だけだと zip の物と取り違えた 名前を変えると、
#: 前の版の写しを照らす所（``recorded_sha256`` の出どころ）と言い方がずれるので変えない
SUMS_NAME = "sources-SHA256SUMS.txt"
MANIFEST_NAME = "sources-manifest.json"

#: 落とすときに名乗る名前 名乗らないと断る置き場がある
USER_AGENT = "sashimono-collect-sources"

Opener = Callable[[urllib.request.Request], IO[bytes]]


def _open(request: urllib.request.Request) -> IO[bytes]:
    # 開く先は上の一覧に書いた URL だけ 外から来た文字列は混ざらない
    response: IO[bytes] = urllib.request.urlopen(request, timeout=120)
    return response


def dll_version_field(path: Path, name: str) -> str | None:
    """DLL の版情報の資源から文字の欄（``ProductVersion`` など）を読む 無ければ None

    資源の塊の中だけを探す ファイル全体から探すと、版情報を読む側のコードが持つ同じ文字列に
    当たる 読むだけで DLL は開かない 載せると中のコードが走り、Windows 以外でも試せなくなる
    """
    return dll_version_text(path.read_bytes(), name)


def dll_version_text(data: bytes, name: str) -> str | None:
    """:func:`dll_version_field` の中身 zip の中の DLL のように、ファイルに無い中身からも読む"""
    marker = data.find("VS_VERSION_INFO".encode("utf-16-le"))
    # 塊の頭は名前の 6 バイト前 全体の長さ・値の長さ・種類の 3 つが 2 バイトずつ並ぶ
    if marker < 6:
        return None
    length = int.from_bytes(data[marker - 6 : marker - 4], "little")
    block = data[marker : marker - 6 + length]
    key = f"{name}\0".encode("utf-16-le")
    found = block.find(key)
    if found < 0:
        return None
    value = block[found + len(key) :]
    # 名前の後には 4 バイト境界までの詰め物が入るので、頭の NUL を飛ばす
    text = value[: len(value) // 2 * 2].decode("utf-16-le", "replace").lstrip("\0")
    return text.partition("\0")[0] or None


def _ffmpeg_mismatches(internal: Path) -> list[str]:
    # FFmpeg の版は DLL ごとの ProductVersion にある FileVersion は avcodec などの版（62.28.102）
    # で FFmpeg の版ではない 1 つだけ見ると、版の混ざった組み立てを見逃すので全部見る
    libs = internal / "av.libs"
    dlls = sorted(path for path in libs.glob("*.dll") if path.name.startswith(FFMPEG_DLLS))
    if not dlls:
        return [f"{libs} に FFmpeg の DLL が無く、積んだ版を確かめられない"]
    problems = []
    for dll in dlls:
        version = dll_version_field(dll, "ProductVersion")
        if version is None:
            problems.append(f"{dll.name} から版を読めず、積んだ FFmpeg を確かめられない")
        elif version != FFMPEG_VERSION:
            problems.append(f"積んでいる FFmpeg は {version}（{dll.name}） 一覧は {FFMPEG_VERSION}")
    return problems


def _qt_mismatches(internal: Path) -> list[str]:
    core = internal / "PySide6" / "Qt6Core.dll"
    version = dll_version_field(core, "FileVersion") if core.is_file() else None
    if version is None:
        return [f"{core} から版を読めず、積んだ Qt を確かめられない"]
    # 版情報は 4 桁（6.11.2.0） 一覧の版は 3 桁なので長さをそろえて比べる
    if version.split(".")[:3] != QT_VERSION.split("."):
        return [f"積んでいる Qt は {version} 一覧は {QT_VERSION}"]
    return []


def _pyside_mismatches(internal: Path) -> list[str]:
    # PySide6 の DLL には版情報の資源が無く、__init__.py も実行ファイルの中に固めてある
    # 同じ版で作られる shiboken6 の拡張に、``__version_info__`` の隣で版の文字列が入っている
    extension = internal / "shiboken6" / "Shiboken.pyd"
    found = _SHIBOKEN_VERSION.search(extension.read_bytes()) if extension.is_file() else None
    if found is None:
        return [f"{extension} から版を読めず、積んだ PySide6 を確かめられない"]
    version = found.group(1).decode("ascii")
    if version != QT_VERSION:
        return [f"積んでいる PySide6 は {version} 一覧は {QT_VERSION}"]
    return []


def bundled_mismatches(internal: Path) -> list[str]:
    """一覧の版と、組み立てたフォルダに実際に積んだ部品の版の食い違い

    PyAV や PySide6 を上げたのに一覧を直し忘れると、別の版のソースを添付してしまう
    版を読めないときも食い違いとして返す 確かめられないまま通すと同じことが起きる
    """
    return [
        *_ffmpeg_mismatches(internal),
        *_qt_mismatches(internal),
        *_pyside_mismatches(internal),
    ]


def bundled_qt_modules(pyside: Path) -> tuple[set[str], list[str]]:
    """組み立てたフォルダの PySide6 から、積んだ Qt のモジュールを数える

    戻り値は（モジュール、どのモジュールの物か分からないファイル） 分からない物が
    あるときは止める 添付し損ねたソースのまま配ることになる
    """
    modules: set[str] = set()
    unknown: list[str] = []
    for path in sorted(pyside.rglob("*")):
        if not path.is_file():
            continue
        stem = path.stem.lower()
        if path.suffix.lower() == ".qm":
            # 画面の文言の訳 qt_*.qm qtbase_*.qm qt_help_*.qm はどれも qttranslations の物
            modules.add("qttranslations")
        elif path.suffix.lower() == ".dll" and stem in QT_FILE_MODULES:
            modules.add(QT_FILE_MODULES[stem])
        elif path.suffix.lower() == ".pyd" or (
            path.suffix.lower() == ".dll" and stem.startswith(NOT_QT_MODULE_PREFIXES)
        ):
            continue
        else:
            unknown.append(path.relative_to(pyside).as_posix())
    return modules, unknown


def sources_for(modules: set[str]) -> list[Source]:
    """積んだ Qt のモジュールの分だけに絞った、添付するソースの一覧

    Linux の試験版の分（:data:`LINUX_SOURCES`）も足す 同じ版のリリースに並ぶ tar.gz の物で、
    欠けたまま公開すると GPL・LGPL の約束を守れない
    """
    found = [
        source for source in SOURCES if source.qt_module is None or source.qt_module in modules
    ]
    return [*found, *LINUX_SOURCES]


def _request(url: str, *, method: str = "GET", ranged: bool = False) -> urllib.request.Request:
    headers = {"User-Agent": USER_AGENT}
    if ranged:
        headers["Range"] = "bytes=0-0"
    return urllib.request.Request(url, headers=headers, method=method)


def _is_archive(response: IO[bytes]) -> bool:
    # ボット避けの画面は 200 で HTML を返す 届いたと数えると、HTML を添付して配る
    headers = getattr(response, "headers", None)
    kind = headers.get("Content-Type", "") if headers is not None else ""
    # 型の名前は大文字小文字を区別しない（RFC 9110） ``Text/HTML`` や XHTML も同じ画面
    media_type = kind.partition(";")[0].strip().lower()
    return media_type not in {"text/html", "application/xhtml+xml"}


def check_urls(sources: Iterable[Source], *, opener: Opener = _open) -> list[str]:
    """入手先に届くかを見る 中身は落とさない

    HEAD を断る置き場（Bitbucket の署名付きの置き場は HEAD に 403 を返す）には、
    先頭 1 バイトだけを頼む
    """
    problems = []
    for source in sources:
        reached = False
        for request in (
            _request(source.url, method="HEAD"),
            _request(source.url, ranged=True),
        ):
            try:
                with opener(request) as response:
                    reached = _is_archive(response)
            except (urllib.error.URLError, OSError):
                continue
            if reached:
                break
        if not reached:
            problems.append(f"届かない: {source.name} {source.url}")
    return problems


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def download(
    source: Source,
    folder: Path,
    *,
    opener: Opener = _open,
    previous: dict[str, object] | None = None,
) -> str:
    """1 つ落として sha256 を返す 照合できる物は照合し、合わなければ消して止まる

    前に落とし終えた物が残っていれば落とし直さない 1 つ落ちたあとに全部やり直すと
    時間が掛かる 使い回すのは、公開値と合う物か、前の manifest（``previous``）に
    同じ取得元・版・sha256 で記録された物だけ 名前が同じというだけで使い回すと、
    取得元を変えたときに前の中身を新しい取得元の物として記録する
    """
    target = folder / source.filename
    if target.exists():
        existing = _sha256(target)
        expected = source.expected_sha256
        if expected is not None and existing == expected:
            return existing
        if (
            expected is None
            and previous is not None
            and previous.get("url") == source.url
            and previous.get("version") == source.version
            and previous.get("sha256") == existing
        ):
            return existing
        # 使い回せない物は先に消す 落とし直しが途中で失敗したとき、合わないと分かった
        # 物が完成品の名前のまま残り、次にフォルダを丸ごと添付すると一緒に配る
        target.unlink()
    partial = target.with_name(target.name + ".part")
    try:
        with opener(_request(source.url)) as response, partial.open("wb") as stream:
            if not _is_archive(response):
                raise RuntimeError(f"{source.name}: アーカイブではなく HTML が返った")
            for block in iter(lambda: response.read(1 << 20), b""):
                stream.write(block)
        actual = _sha256(partial)
        if source.sha256 is not None and actual != source.sha256:
            raise RuntimeError(
                f"{source.name}: sha256 が上流の公開値と合わない（{actual} / {source.sha256}）"
            )
        if source.recorded_sha256 is not None and actual != source.recorded_sha256:
            raise RuntimeError(
                f"{source.name}: sha256 が前のリリースに記録した値と合わない"
                f"（{actual} / {source.recorded_sha256}）"
            )
        # 書き終えて照合してから名前を付ける 途中で止まった物を完成品と取り違えない
        partial.replace(target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    return actual


def collect(sources: Sequence[Source], folder: Path, *, opener: Opener = _open) -> Path:
    """全部落とし、sha256 の一覧と manifest を書く 戻り値は manifest の場所"""
    folder.mkdir(parents=True, exist_ok=True)
    manifest = folder / MANIFEST_NAME
    previous: dict[str, dict[str, object]] = {}
    if manifest.exists():
        with contextlib.suppress(ValueError, TypeError, AttributeError):
            previous = {
                str(entry["file"]): entry
                for entry in json.loads(manifest.read_text(encoding="utf-8"))
            }
    entries = []
    for source in sources:
        print(f"落とす: {source.name} {source.version}")
        digest = download(source, folder, opener=opener, previous=previous.get(source.filename))
        entries.append(
            {
                "name": source.name,
                "version": source.version,
                "license": source.license,
                "url": source.url,
                "file": source.filename,
                "size": (folder / source.filename).stat().st_size,
                "sha256": digest,
                # 上流の公開値と照合できたか 照合していない物は落とした時点の値
                "verified_against_upstream": source.sha256 is not None,
            }
        )
    (folder / SUMS_NAME).write_text(
        "".join(f"{entry['sha256']}  {entry['file']}\n" for entry in entries), encoding="utf-8"
    )
    manifest.write_text(json.dumps(entries, ensure_ascii=False, indent=2), encoding="utf-8")
    # 今回の一覧に無い物（前の版のソースなど）は消す 残すと、フォルダを丸ごと Release へ
    # 添付したときに、manifest に載っていない古いソースまで一緒に配る
    keep = {source.filename for source in sources} | {SUMS_NAME, MANIFEST_NAME}
    for path in folder.iterdir():
        if path.is_file() and path.name not in keep:
            path.unlink()
    return manifest


def main(argv: list[str] | None = None, *, dist: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="入手先に届くかだけ見る")
    args = parser.parse_args(argv)

    dist = dist if dist is not None else ROOT / "dist"
    internal = dist / BUNDLE_NAME / "_internal"
    pyside = internal / "PySide6"
    if not pyside.is_dir():
        # 積んだ物を数えずに添付する物を決めると、積んでいない Qt のモジュールまで落とすか、
        # 積んだ物を落とし損ねる
        print(f"[NG] {pyside} が無い 先に tools/build_package.py で組み立てる")
        return 1
    mismatches = bundled_mismatches(internal)
    for mismatch in mismatches:
        print(f"[NG] {mismatch}（積んだ物か tools/collect_sources.py の版を直す）")
    if mismatches:
        return 1

    modules, unknown = bundled_qt_modules(pyside)
    for name in unknown:
        print(f"[NG] どの Qt のモジュールの物か分からない: {name}（QT_FILE_MODULES に足す）")
    if unknown:
        return 1
    sources = sources_for(modules)
    print(f"積んでいる Qt のモジュール: {', '.join(sorted(modules))}")

    if args.check:
        problems = check_urls(sources)
        for problem in problems:
            print(f"[NG] {problem}")
        if not problems:
            print(f"[ok] {len(sources)} 件すべてに届いた")
        return 1 if problems else 0

    manifest = collect(sources, dist / "sources")
    print(f"できた: {manifest.parent}（GitHub の sources-<版> のリリースへ添付する）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
