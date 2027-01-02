r"""Linux の試験版（tar.gz #688）の名前・部品の表・OS から借りる部品の決まり

組み立て（build_linux.py）・部品の一覧（sbom.py）・リリース（release.py）が同じ決まりを使う
どの部品がどのファイルで、どの使用許諾の写しを配るかは ``linux/notices.md`` の表だけに書く
道具の側にも持つと、片方だけ直して食い違う

Windows の zip には何も足さない Linux だけの部品の写しは ``linux/licenses`` に置く
（``licenses`` に置くと、Windows の zip にも入る）
"""

from __future__ import annotations

import fnmatch
import re
import struct
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

ROOT = Path(__file__).resolve().parent.parent
LINUX = ROOT / "linux"
#: 使用許諾の一覧の元 印の所へ、Windows と同じ一覧（THIRD_PARTY_NOTICES.md）の表を差し込む
NOTICES_TEMPLATE = LINUX / "notices.md"
#: Linux にだけ積む部品の写し ほかは Windows と同じ写し（``licenses``）を使う
LINUX_LICENSES = LINUX / "licenses"
SHARED_LICENSES = ROOT / "licenses"
#: 端末用の短い入口（``Sashimono --cli`` を起こす sh） Linux では本体の標準出力が端末へ
#: そのまま届くので、Windows のような中継役の実行ファイルは要らない
CLI_SCRIPT = LINUX / "Sashimono-cli.sh"

#: 配る物の名前の頭と後ろ（``SashimonoEdit-0.2.11-linux-x64.tar.gz``）
ARCHIVE_PREFIX = "SashimonoEdit"
ARCHIVE_SUFFIX = "-linux-x64.tar.gz"
#: 部品の一覧（SBOM）の名前 Windows の物と同じく版を入れない（決まった URL で読めるように）
BOM_NAME = "SashimonoEdit-linux-x64.cdx.json"

#: どの Linux でも配る GNU の全文（``licenses`` の直下）
GNU_TEXTS = ("GPL-2.0.txt", "GPL-3.0.txt", "LGPL-2.1.txt", "LGPL-3.0.txt")

#: 組み立てに使う Python（python-build-standalone）の版と日付 Python に組み込まれた部品の版は
#: 日付ごとに決まり、``linux/notices.md`` の表と写しはこの組み合わせの物 上げる時は一緒に直す
PYTHON_VERSION = "3.14.11"
PYTHON_BUILD = "20261215"

#: OS から借りる部品（ELF の NEEDED の名前）と、Ubuntu の包みの名前
#: 積まないのは、OpenGL のドライバ・画面の土台・書体の設定が動かす機械の物と組でないと動かないため
#: （組み立てた機械の libstdc++ を積むと、新しい Mesa が読めずに GL が 1 つも作れない）
#: ここに無い物を読む部品が増えたら組み立てが止まる 足す時は入れ方の文書にも足す
SYSTEM_LIBRARIES: dict[str, str] = {
    **dict.fromkeys(
        (
            "libc.so.6",
            "libm.so.6",
            "libmvec.so.1",
            "libdl.so.2",
            "libpthread.so.0",
            "librt.so.1",
            "libutil.so.1",
            "libresolv.so.2",
            "ld-linux-x86-64.so.2",
        ),
        "libc6",
    ),
    "libgcc_s.so.1": "libgcc-s1",
    "libstdc++.so.6": "libstdc++6",
    "libz.so.1": "zlib1g",
    "libzstd.so.1": "libzstd1",
    "libbrotlidec.so.1": "libbrotli1",
    "libGL.so.1": "libgl1",
    "libGLX.so.0": "libglx0",
    "libEGL.so.1": "libegl1",
    "libglib-2.0.so.0": "libglib2.0-0",
    "libgthread-2.0.so.0": "libglib2.0-0",
    "libgio-2.0.so.0": "libglib2.0-0",
    "libgobject-2.0.so.0": "libglib2.0-0",
    "libfontconfig.so.1": "libfontconfig1",
    "libfreetype.so.6": "libfreetype6",
    "libdbus-1.so.3": "libdbus-1-3",
    "libgssapi_krb5.so.2": "libgssapi-krb5-2",
    "libxkbcommon.so.0": "libxkbcommon0",
    "libxkbcommon-x11.so.0": "libxkbcommon-x11-0",
    "libX11.so.6": "libx11-6",
    "libX11-xcb.so.1": "libx11-xcb1",
    "libxcb.so.1": "libxcb1",
    "libxcb-cursor.so.0": "libxcb-cursor0",
    "libxcb-glx.so.0": "libxcb-glx0",
    "libxcb-icccm.so.4": "libxcb-icccm4",
    "libxcb-image.so.0": "libxcb-image0",
    "libxcb-keysyms.so.1": "libxcb-keysyms1",
    "libxcb-randr.so.0": "libxcb-randr0",
    "libxcb-render.so.0": "libxcb-render0",
    "libxcb-render-util.so.0": "libxcb-render-util0",
    "libxcb-shape.so.0": "libxcb-shape0",
    "libxcb-shm.so.0": "libxcb-shm0",
    "libxcb-sync.so.1": "libxcb-sync1",
    "libxcb-util.so.1": "libxcb-util1",
    "libxcb-xfixes.so.0": "libxcb-xfixes0",
    "libxcb-xkb.so.1": "libxcb-xkb1",
    "libwayland-client.so.0": "libwayland-client0",
    "libwayland-cursor.so.0": "libwayland-cursor0",
    "libwayland-egl.so.1": "libwayland-egl1",
}

#: 入っていれば使う部品（読む側のファイルの名前 → 読む物） Qt は読めない差し込みを飛ばして続ける
#: GTK は GNOME の見た目とファイルの窓に合わせる差し込みだけが読む 無ければ Qt の物が出る
OPTIONAL_LIBRARIES: dict[str, frozenset[str]] = {
    "libqgtk3.so": frozenset(
        {
            "libgtk-3.so.0",
            "libgdk-3.so.0",
            "libgdk_pixbuf-2.0.so.0",
            "libpango-1.0.so.0",
            "libpangocairo-1.0.so.0",
            "libcairo.so.2",
            "libcairo-gobject.so.2",
            "libatk-1.0.so.0",
            "libharfbuzz.so.0",
        }
    ),
}

#: 名前で開くので NEEDED に出ない OS の部品 無くても起動はするが、使う所で要る
OPENED_BY_NAME: dict[str, str] = {
    "libportaudio.so.2": "libportaudio2",
}


def archive_name(version: str) -> str:
    return f"{ARCHIVE_PREFIX}-{version}{ARCHIVE_SUFFIX}"


# --- 使用許諾の一覧 -----------------------------------------------------------------


def _section_table(text: str, heading: str) -> str:
    """``heading`` の節の、最初の表（見出しの行から最後の行まで）"""
    _, found, rest = text.partition(f"\n{heading}\n")
    if not found:
        raise ValueError(f"使用許諾の一覧に「{heading}」の節が無い")
    lines: list[str] = []
    for line in rest.splitlines():
        if line.startswith("|"):
            lines.append(line)
        elif lines or line.startswith("#"):
            break
    if not lines:
        raise ValueError(f"使用許諾の一覧の「{heading}」に表が無い")
    return "\n".join(lines)


def notices_text(shared: str | None = None, template: str | None = None) -> str:
    """Linux で配る使用許諾の一覧 Python の包みと Rust の crate の表は Windows の一覧から写す

    表を 2 か所に持つと、版を上げた時に片方だけ古いまま配る
    """
    if shared is None:
        shared = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    if template is None:
        template = NOTICES_TEMPLATE.read_text(encoding="utf-8")
    for mark, heading in (
        ("<!-- python-packages -->", "### Python の包み"),
        ("<!-- rust-crates -->", "### Rust の部品"),
    ):
        if template.count(mark) != 1:
            raise ValueError(f"{NOTICES_TEMPLATE.name} に {mark} が 1 つだけ無い")
        template = template.replace(mark, _section_table(shared, heading))
    return template


@dataclass(frozen=True, slots=True)
class Part:
    """一覧の表の部品 1 つ"""

    name: str
    version_cell: str
    license: str
    #: 配る写し（``licenses`` からの相対） 包みの写しに任せる物は空
    copies: tuple[str, ...]
    #: 置き場（配布版のフォルダからの相対 末尾は ``/``） Python に組み込んだ物は空
    place: str = ""
    patterns: tuple[str, ...] = ()

    def holds(self, relative: str) -> bool:
        return relative.startswith(self.place) and any(
            fnmatch.fnmatchcase(PurePosixPath(relative).name, pattern) for pattern in self.patterns
        )


def _ticks(cell: str) -> list[str]:
    return re.findall(r"`([^`]+)`", cell)


def _rows(text: str, header: Sequence[str]) -> list[list[str]]:
    found: list[list[str]] = []
    inside = False
    for line in text.splitlines():
        if not line.startswith("|"):
            inside = False
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if cells[: len(header)] == list(header):
            inside = True
        elif inside and not all(re.fullmatch(r":?-+:?", cell) for cell in cells):
            found.append(cells)
    if not found:
        raise ValueError(f"使用許諾の一覧に「{'・'.join(header)}」の表が無い")
    return found


def _copies(cell: str) -> tuple[str, ...]:
    return tuple(tick for tick in _ticks(cell) if "/" in tick or tick in GNU_TEXTS)


def native_parts(text: str) -> list[Part]:
    """包みの中の部品の表 上の行から順に当てる（ICU を Qt より先に見る など）"""
    return [
        Part(
            name=cells[0].split("（", 1)[0].strip(),
            version_cell=cells[1],
            license=cells[3],
            copies=_copies(cells[4]),
            place=_ticks(cells[2])[0],
            patterns=tuple(_ticks(cells[0])),
        )
        for cells in _rows(text, ("部品", "版", "置き場"))
    ]


def embedded_parts(text: str) -> list[Part]:
    """Python 本体に組み込まれ、ファイルとしては現れない部品の表"""
    return [
        Part(cells[0].split("（", 1)[0].strip(), cells[1], cells[2], _copies(cells[3]))
        for cells in _rows(text, ("組み込んだ部品", "版", "使用許諾"))
    ]


def part_of(relative: str, parts: Iterable[Part]) -> Part | None:
    """ファイル（配布版のフォルダからの相対）が、表のどの部品の物か 当たらなければ ``None``"""
    return next((part for part in parts if part.holds(relative)), None)


def copied_licenses(text: str, rust_copies: Iterable[str] = ()) -> dict[str, Path]:
    """リポジトリから配る写し（``licenses`` からの相対 → 元のファイル） 元が無ければ止める

    Linux だけの写し（``linux/licenses``）を先に探し、無ければ Windows と同じ写しを使う
    """
    wanted = set(GNU_TEXTS)
    for part in [*native_parts(text), *embedded_parts(text)]:
        wanted.update(part.copies)
    for folder in rust_copies:
        source = SHARED_LICENSES / folder
        wanted.update(
            path.relative_to(SHARED_LICENSES).as_posix()
            for path in source.rglob("*")
            if path.is_file()
        )
    found: dict[str, Path] = {}
    missing: list[str] = []
    for relative in sorted(wanted):
        for root in (LINUX_LICENSES, SHARED_LICENSES):
            if (root / relative).is_file():
                found[relative] = root / relative
                break
        else:
            missing.append(relative)
    if missing:
        raise ValueError(f"使用許諾の写しが無い: {'、'.join(missing)}")
    return found


# --- ELF を読む --------------------------------------------------------------------


def is_library(name: str) -> bool:
    """共有の部品（``.so`` ``.so.6``）の名前か"""
    return re.search(r"\.so(\.\d+)*$", PurePosixPath(name).name) is not None


def needed_libraries(data: bytes) -> list[str]:
    """ELF が読む部品の名前（DT_NEEDED） ELF でなければ空

    ``readelf`` を呼ばずに読む 道具の入っていない機械と、Windows で走る試験でも確かめられる
    読むのは x86_64（64 ビット・リトルエンディアン）だけ 配るのがそれだけなので
    """
    if data[:6] != b"\x7fELF\x02\x01":
        return []
    offset = struct.unpack_from("<Q", data, 0x20)[0]
    size, count = struct.unpack_from("<HH", data, 0x36)
    loads: list[tuple[int, int, int]] = []
    dynamic: tuple[int, int] | None = None
    for index in range(count):
        kind, _flags, start, address, _physical, length = struct.unpack_from(
            "<IIQQQQ", data, offset + index * size
        )
        if kind == 1:
            loads.append((address, start, length))
        elif kind == 2:
            dynamic = (start, length)
    if dynamic is None:
        return []
    names: list[int] = []
    strings = 0
    for position in range(dynamic[0], dynamic[0] + dynamic[1], 16):
        tag, value = struct.unpack_from("<qQ", data, position)
        if tag == 0:
            break
        if tag == 1:
            names.append(value)
        elif tag == 5:
            strings = value
    base = next(
        (
            strings - address + start
            for address, start, length in loads
            if address <= strings < address + length
        ),
        None,
    )
    if base is None:
        return []
    found = []
    for name in names:
        end = data.index(b"\0", base + name)
        found.append(data[base + name : end].decode("utf-8", "replace"))
    return found


def unknown_needs(needs: Mapping[str, Sequence[str]], bundled: Iterable[str]) -> list[str]:
    """積んでもいず、OS から借りる物の表にも無い部品を読んでいる所

    ``needs`` は配る部品（相対の場所）→ 読む物の名前 表に無い物を読んだまま配ると、組み立てた
    機械でだけ動いて、使う人の機械では「共有の部品が無い」で起動しない
    """
    have = set(bundled)
    problems: list[str] = []
    for relative, names in sorted(needs.items()):
        optional = OPTIONAL_LIBRARIES.get(PurePosixPath(relative).name, frozenset())
        problems += [
            f"{relative} が読む {name} を積んでいず、OS から借りる物の表にも無い"
            for name in names
            if name not in have and name not in SYSTEM_LIBRARIES and name not in optional
        ]
    return problems
