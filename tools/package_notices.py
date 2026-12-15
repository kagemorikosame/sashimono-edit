r"""配る zip に積む包みの一覧（THIRD_PARTY_NOTICES.md）を読む

    python tools\package_notices.py --write-constraints build\constraints.txt

**標準ライブラリだけで動かす** CI はこれで書いた制約を、依存を入れる最初の
``uv pip install`` から使う 依存を読む道具（build_package.py）で書くと、制約の無い
導入を 1 度先に通さなければならず、その日の新しい依存が壊れていると制約付きの導入まで
届かずに止まる（PR #241 のレビュー）
"""

from __future__ import annotations

import argparse
import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

#: 同梱した部品の一覧
NOTICES_SOURCE = ROOT / "THIRD_PARTY_NOTICES.md"


def canonical_name(name: str) -> str:
    """配布名の表記揺れをそろえる（PEP 503）

    ``PySide6_Essentials`` と ``PySide6-Essentials`` は同じ包み
    """
    return re.sub(r"[-_.]+", "-", name).lower()


def listed_versions(notices: str) -> dict[str, str]:
    """一覧（THIRD_PARTY_NOTICES.md）の Python の包みの表から、配布名と版を読む

    表の行は ``| `配布名` | 版 | ...`` の形 1 列目の最初の ``` `...` ``` を配布名とする
    """
    versions: dict[str, str] = {}
    for line in notices.splitlines():
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) < 2 or not cells[0].startswith("`"):
            continue
        name = cells[0].split("`")[1]
        versions[canonical_name(name)] = cells[1]
    return versions


def constraints(notices: str) -> list[str]:
    """一覧（THIRD_PARTY_NOTICES.md）の包みを、一覧の版に留める制約（``uv pip install -c`` の形）

    依存は下限だけで書いてあるので、CI のまっさらな機械で入れるとその日の最新が入り、
    一覧と版が食い違って組み立てが止まる（av 19 で DLL が増え、写しの無い部品になった）
    一覧の版は、使用許諾の写しとソースの添付を揃えた版 組み立てる機械が変わっても、
    この版で組む 上げるときは一覧と写しを先に直す
    版の列が版の形でない行（同梱のファイルの表）は外す
    """
    return [
        f"{name}=={version}"
        for name, version in sorted(listed_versions(notices).items())
        if re.fullmatch(r"\d[0-9A-Za-z.!+]*", version)
    ]


#: Rust の表の見出し（:func:`rust_crates`） 表の書き方を変えたらここも直す
RUST_HEADER = ["crate", "版", "使用許諾", "積み方", "写し", "ソース"]
#: 積み方の欄の値 拡張に組み込む物だけが写しを配る（組み立てだけの物は拡張に残らない）
RUST_BUNDLED = "拡張に組み込む"
RUST_BUILD_ONLY = "組み立てだけ"


@dataclass(frozen=True, slots=True)
class RustCrate:
    """一覧の Rust の表の 1 行（#607）"""

    name: str
    version: str
    license: str
    #: 拡張（``sashimono/native/_ext``）に組み込むか 偽なら組み立ての間だけ使う
    bundled: bool
    #: ``licenses`` の下の写しのフォルダ 組み立てだけの物は空
    copy: str
    source: str


def rust_crates(notices: str) -> dict[str, RustCrate]:
    """一覧（THIRD_PARTY_NOTICES.md）の Rust の表を読む 名前から行を引く

    1 列目は ``` ` ``` で囲まない :func:`listed_versions` は ``` ` ``` で始まる行を Python の包みと
    して読み、制約（``uv pip install -c``）に crate の名前が混ざる
    """
    found: dict[str, RustCrate] = {}
    header: list[str] | None = None
    for line in [*notices.splitlines(), ""]:
        if not line.strip().startswith("|"):
            header = None
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if header is None:
            header = cells
            continue
        if header != RUST_HEADER or all(re.fullmatch(r":?-+:?", cell) for cell in cells if cell):
            continue
        if len(cells) != len(RUST_HEADER):
            raise ValueError(f"Rust の表の行の欄の数が違う: {line}")
        name, version, license_text, placing, copy, source = cells
        if placing not in (RUST_BUNDLED, RUST_BUILD_ONLY):
            raise ValueError(f"{name} の積み方は「{RUST_BUNDLED}」か「{RUST_BUILD_ONLY}」にする")
        folder = copy.strip("`").rstrip("\\/") if copy not in ("", "─") else ""
        found[name] = RustCrate(
            name, version, license_text, placing == RUST_BUNDLED, folder, source
        )
    return found


#: プロジェクトの依存では入らないが、配布物へ積む包み（配布名を小文字で）
#: pip は導入ボタンが使うので積む（build_package.py の COLLECTED_PACKAGES）が、Python に最初から
#: 入っている物で依存には書いていない 制約（-c）は入れる物の版を縛るだけで、入っている物を
#: 入れ直さない setup-python の同梱する pip が上がると、一覧の版と食い違って組み立てが止まる
#: CI ではこれらを一覧の版で明示して入れる（PR #241 のレビュー）
INSTALLED_BESIDE = ("pip",)


def requirements(notices: str) -> list[str]:
    """依存では入らないが配布物へ積む包みを、一覧の版で入れる要件（``uv pip install -r`` の形）

    一覧に無ければ止める 版を決められない物を入れると、何を積んだかを一覧と照らせない
    """
    listed = listed_versions(notices)
    missing = [name for name in INSTALLED_BESIDE if name not in listed]
    if missing:
        raise ValueError(f"一覧（THIRD_PARTY_NOTICES.md）に無い: {', '.join(missing)}")
    return [f"{name}=={listed[name]}" for name in INSTALLED_BESIDE]


def _write(target: Path, lines: list[str]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"--- {target}")
    print("\n".join(lines))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--write-constraints",
        type=Path,
        metavar="PATH",
        required=True,
        help="積む包みを一覧の版に留める制約を書く",
    )
    parser.add_argument(
        "--write-requirements",
        type=Path,
        metavar="PATH",
        help="依存では入らないが積む包み（pip）を一覧の版で入れる要件を書く",
    )
    args = parser.parse_args(argv)
    notices = NOTICES_SOURCE.read_text(encoding="utf-8")
    _write(args.write_constraints, constraints(notices))
    if args.write_requirements is not None:
        _write(args.write_requirements, requirements(notices))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
