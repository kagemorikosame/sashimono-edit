r"""Rust で書いた部品（拡張モジュール ``sashimono.native._ext``）を組む（#607）

    .venv\Scripts\python.exe tools\build_native.py            （変わっていれば組む）
    .venv\Scripts\python.exe tools\build_native.py --force    （変わっていなくても組み直す）
    .venv\Scripts\python.exe tools\build_native.py lint       （書式・clippy・使用許諾の一覧）
    .venv\Scripts\python.exe tools\build_native.py licenses   （crate の写しを licenses へ）

crate は ``native/`` にある maturin で wheel を組み、中の拡張 1 つだけを取り出して
``src/sashimono/native/`` に置く 本体の包み（hatchling）の組み方は変えない 本体を maturin で
組むと、版の出どころが ``Cargo.toml`` と ``__init__.py`` の 2 か所に分かれる

``.venv`` へ ``maturin develop`` で入れないのは、worktree が本体の ``.venv`` を分け合うため
1 つの worktree で組んだ拡張が、ほかの worktree の試験にも読まれてしまう ``src`` の中へ置けば、
``tools/verify.py`` が先に読ませる ``src``（``own_environment``）の拡張が読まれる

組むかどうかは crate のファイルの sha256 で決め、組んだときの値を拡張の隣（``_ext.stamp``）に
残す 変わっていなければ組まない（verify のたびに数秒かけない） 拡張が古いまま試験すると、
直した Rust が 1 行も通らないのに通ったと出る（:func:`stale_reason` と
``tests/test_native_build.py`` が見る）

Rust の道具（rustup と cargo）と maturin は開発の必須 無ければ何を入れるかを言って落ちる
組む Rust の版は ``native/rust-toolchain.toml`` で留める（rustup が読んで入れる）
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

from package_notices import NOTICES_SOURCE, RustCrate, rust_crates  # noqa: E402

#: crate の置き場
CRATE = ROOT / "native"
#: 組んだ拡張を置く所（本体の包みの中）
PACKAGE = ROOT / "src" / "sashimono" / "native"
#: 拡張のモジュール名の最後 ``native/Cargo.toml`` の ``[lib] name`` と揃える
MODULE = "_ext"
#: 組んだときの crate の sha256 を残すファイル
STAMP_NAME = f"{MODULE}.stamp"
#: 拡張の拡張子 Windows は .pyd、ほかは .so（abi3 なので ``_ext.abi3.so``）
EXTENSION_SUFFIXES = (".pyd", ".so")
#: 使用許諾の写しの置き場
LICENSES = ROOT / "licenses"
#: crate の写しとして拾うファイルの名前の頭
LICENSE_PREFIXES = ("LICEN", "COPYING", "NOTICE", "COPYRIGHT")
#: 組む Rust の版（標準ライブラリの版）を留める所
TOOLCHAIN_FILE = CRATE / "rust-toolchain.toml"


class NativeBuildError(Exception):
    """組めない 中身は人が読む理由"""


# --- 組むかどうか ------------------------------------------------------------------


def crate_files(crate: Path = CRATE) -> list[Path]:
    """組んだ結果を変えうる crate のファイル 組み立ての作業場所（target）は外す"""
    found = [
        path
        for path in crate.rglob("*")
        if path.is_file() and "target" not in path.relative_to(crate).parts
    ]
    return sorted(found, key=lambda path: path.relative_to(crate).as_posix())


def source_digest(crate: Path = CRATE) -> str:
    """crate のファイルの名前と中身の sha256 改行の違い（git の autocrlf）は数えない

    名前も混ぜる ファイルを足したり名前を変えたりしただけでも組み直す
    改行をそろえるのは、同じコミットを Windows と CI で取り出したときに値が変わらないようにするため
    """
    digest = hashlib.sha256()
    for path in crate_files(crate):
        digest.update(path.relative_to(crate).as_posix().encode("utf-8") + b"\0")
        digest.update(path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


def built_extensions(package: Path = PACKAGE) -> list[Path]:
    """置いてある拡張（``_ext.pyd`` ``_ext.abi3.so`` など）"""
    return sorted(
        path
        for path in package.glob(f"{MODULE}.*")
        if path.suffix in EXTENSION_SUFFIXES and path.is_file()
    )


def stale_reason(crate: Path = CRATE, package: Path = PACKAGE) -> str | None:
    """拡張を組み直すべき理由 今のままでよければ ``None``"""
    if not built_extensions(package):
        return "拡張がまだ組まれていない"
    stamp = package / STAMP_NAME
    if not stamp.is_file():
        return f"組んだときの印（{STAMP_NAME}）が無い"
    if stamp.read_text(encoding="utf-8").strip() != source_digest(crate):
        return "crate のファイルが組んだときから変わった"
    return None


# --- 道具 --------------------------------------------------------------------------


def missing_tools(which: Callable[[str], str | None] = shutil.which) -> list[str]:
    """足りない道具と、その入れ方 空なら組める"""
    problems: list[str] = []
    if which("cargo") is None:
        problems.append(
            "Rust の道具（cargo）が無い https://rustup.rs の rustup-init で入れる"
            "（Windows は Visual Studio Build Tools の「C++ によるデスクトップ開発」も要る）"
            " 入れた後は端末を開き直す"
        )
    if importlib.util.find_spec("maturin") is None:
        problems.append(
            'maturin が無い .venv\\Scripts\\python.exe -m pip install -e ".[dev]" で入れる'
        )
    return problems


def _run(command: Sequence[str], *, cwd: Path) -> None:
    completed = subprocess.run(list(command), cwd=cwd, check=False)
    if completed.returncode != 0:
        raise NativeBuildError(f"{' '.join(command)} が {completed.returncode} で終わった")


# --- 組む --------------------------------------------------------------------------


def extension_member(names: Iterable[str]) -> str:
    """wheel の中の拡張の名前 1 つに決まらなければ止める

    maturin は拡張の隣に包みの頭（``_ext/__init__.py``）を足し、置くフォルダも版で変わる
    フォルダは見ず、ファイルの名前（``_ext.`` で始まる拡張）だけで選ぶ
    """
    found = [
        name
        for name in names
        if Path(name).name.startswith(f"{MODULE}.") and Path(name).suffix in EXTENSION_SUFFIXES
    ]
    if len(found) != 1:
        raise NativeBuildError(f"wheel の中に拡張が 1 つだけ見つからない: {found}")
    return found[0]


def place_extension(wheel: Path, package: Path, digest: str) -> Path:
    """wheel から拡張を取り出して置き、印を書く 前の拡張（別の拡張子の物）は消す

    印は拡張を置き終えてから書く 途中で落ちたとき、古い拡張に新しい印が付いて「組んだ」と
    見えるのを避ける
    """
    with zipfile.ZipFile(wheel) as archive:
        member = extension_member(archive.namelist())
        data = archive.read(member)
    (package / STAMP_NAME).unlink(missing_ok=True)
    for old in built_extensions(package):
        try:
            old.unlink()
        except PermissionError as exc:
            # Windows は読み込んだ拡張を消せない アプリや Python が開いたままだと止まる
            raise NativeBuildError(
                f"{old.name} を置き換えられない この木の Sashimono や Python を閉じてから組み直す"
            ) from exc
    target = package / Path(member).name
    target.write_bytes(data)
    (package / STAMP_NAME).write_text(digest + "\n", encoding="utf-8")
    return target


def build(*, force: bool = False, crate: Path = CRATE, package: Path = PACKAGE) -> Path:
    """拡張を組んで置く 変わっていなければ組まない 置いた拡張の場所を返す"""
    reason = "頼まれた" if force else stale_reason(crate, package)
    if reason is None:
        (current,) = built_extensions(package)
        print(f"拡張は新しいまま: {current.relative_to(ROOT)}")
        return current
    problems = missing_tools()
    if problems:
        raise NativeBuildError("\n".join(problems))
    print(f"拡張を組む（{reason}）", flush=True)
    digest = source_digest(crate)
    with tempfile.TemporaryDirectory(prefix="sashimono-native-") as temporary:
        out = Path(temporary)
        # --interpreter は今の Python を渡す 渡さないと maturin が PATH の別の Python（ランチャー
        # スタブ）を探しに行き、応えないまま止まることがある
        _run(
            [
                sys.executable,
                "-m",
                "maturin",
                "build",
                "--release",
                "--quiet",
                "--interpreter",
                sys.executable,
                "--out",
                str(out),
            ],
            cwd=crate,
        )
        wheels = sorted(out.glob("*.whl"))
        if len(wheels) != 1:
            raise NativeBuildError(f"maturin の wheel が 1 つでない: {[w.name for w in wheels]}")
        placed = place_extension(wheels[0], package, digest)
    print(f"置いた: {placed.relative_to(ROOT)}")
    return placed


# --- 使用許諾 ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class LockedCrate:
    """Cargo.lock の 1 つの crate"""

    name: str
    version: str
    #: crates.io が配る .crate の sha256（Cargo.lock の checksum）
    checksum: str


def locked_crates(lock: Path | None = None) -> list[LockedCrate]:
    """Cargo.lock の crates.io の crate（自分の crate は外す）"""
    data = tomllib.loads((lock or CRATE / "Cargo.lock").read_text(encoding="utf-8"))
    found = [
        LockedCrate(str(entry["name"]), str(entry["version"]), str(entry["checksum"]))
        for entry in data.get("package", [])
        if str(entry.get("source", "")).startswith("registry+")
    ]
    return sorted(found, key=lambda item: item.name)


def toolchain_version(path: Path = TOOLCHAIN_FILE) -> str:
    """留めた Rust の版（``1.98.1``）"""
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    return str(data["toolchain"]["channel"])


def _metadata(crate: Path = CRATE) -> dict[str, object]:
    completed = subprocess.run(
        ["cargo", "metadata", "--format-version", "1", "--locked"],
        cwd=crate,
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if completed.returncode != 0:
        raise NativeBuildError(f"cargo metadata が落ちた: {completed.stderr.strip()}")
    data: dict[str, object] = json.loads(completed.stdout)
    return data


def linked_crates(metadata: Mapping[str, object]) -> set[str]:
    """拡張に組み込まれる crate（名前-版）

    自分の crate から通常の依存だけを辿る 組み立ての間だけ使う物（proc-macro の crate と、
    build.rs の依存）は拡張の中に残らないので、写しを配る対象から外す ソースは全部添付する
    （``tools/collect_sources.py``）
    """
    packages = {str(item["id"]): item for item in _items(metadata.get("packages"))}
    resolve = metadata.get("resolve")
    if not isinstance(resolve, dict):
        raise NativeBuildError("cargo metadata に resolve が無い")
    nodes = {str(node["id"]): node for node in _items(resolve.get("nodes"))}
    root = str(resolve.get("root"))
    seen: set[str] = set()
    stack = [root]
    while stack:
        node = nodes[stack.pop()]
        for dependency in _items(node.get("deps")):
            kinds = {kind.get("kind") for kind in _items(dependency.get("dep_kinds"))}
            target = str(dependency["pkg"])
            if None not in kinds or target in seen:
                continue
            package = packages[target]
            targets = _items(package.get("targets"))
            if any(_is_proc_macro(target_info) for target_info in targets):
                continue
            seen.add(target)
            stack.append(target)
    return {f"{packages[item]['name']}-{packages[item]['version']}" for item in seen}


def _is_proc_macro(target: Mapping[str, object]) -> bool:
    kinds = target.get("kind")
    return isinstance(kinds, list) and "proc-macro" in kinds


def _items(value: object) -> list[dict[str, object]]:
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def notice_problems(
    listed: Mapping[str, RustCrate],
    locked: Sequence[LockedCrate],
    linked: set[str],
    rust: str,
    licenses: Path = LICENSES,
) -> list[str]:
    """使用許諾の一覧（THIRD_PARTY_NOTICES.md の Rust の表）が Cargo.lock と合っているか

    一覧に無い crate を足したまま配ると、写しもソースも渡していない部品を配ることになる
    """
    problems: list[str] = []
    expected = {item.name: item.version for item in locked} | {"Rust の標準ライブラリ": rust}
    for name, version in sorted(expected.items()):
        row = listed.get(name)
        if row is None:
            problems.append(f"{name} {version} が {NOTICES_SOURCE.name} の Rust の表に無い")
            continue
        if row.version != version:
            problems.append(f"{name} は {version} だが、{NOTICES_SOURCE.name} の表は {row.version}")
        key = f"{name}-{version}"
        should_bundle = key in linked or name == "Rust の標準ライブラリ"
        if row.bundled != should_bundle:
            want = "拡張に組み込む" if should_bundle else "組み立てだけ"
            problems.append(f"{name} の積み方は「{want}」にする")
        if should_bundle:
            if not row.copy:
                problems.append(f"{name} の写しの置き場が表に無い")
            elif not any((licenses / row.copy).glob("*")):
                problems.append(f"{name} の写し licenses/{row.copy} が無い")
    problems += [
        f"{name} は Cargo.lock に無いのに {NOTICES_SOURCE.name} の Rust の表にある"
        for name in sorted(set(listed) - set(expected))
    ]
    return problems


def copy_crate_licenses(metadata: Mapping[str, object], linked: set[str], licenses: Path) -> None:
    """拡張に組み込む crate の使用許諾の写しを ``licenses/<crate>-<版>/`` へ写す

    crate を上げたときに使う 前の版の写しは手で消す（ほかの部品の写しと同じ扱い）
    """
    for package in _items(metadata.get("packages")):
        key = f"{package['name']}-{package['version']}"
        if key not in linked:
            continue
        folder = Path(str(package["manifest_path"])).parent
        files = [
            path
            for path in sorted(folder.iterdir())
            if path.is_file() and path.name.upper().startswith(LICENSE_PREFIXES)
        ]
        if not files:
            raise NativeBuildError(f"{key} に使用許諾のファイルが無い")
        target = licenses / key
        target.mkdir(parents=True, exist_ok=True)
        for path in files:
            shutil.copyfile(path, target / path.name)
        print(f"写した: licenses/{key}（{', '.join(path.name for path in files)}）")


# --- 入口 --------------------------------------------------------------------------


def lint() -> int:
    """書式（rustfmt）・規約（clippy）・単体の試験（cargo test）・使用許諾の一覧を見る"""
    problems = missing_tools()
    if problems:
        for problem in problems:
            print(f"[NG] {problem}")
        return 1
    failures: list[str] = []
    for name, command in (
        ("rustfmt", ["cargo", "fmt", "--check"]),
        # 警告も止める 警告のまま残すと、次に読んだ人が直すのか残すのかを決められない
        # --release は組む時と同じ設定で見るため（作業場所の物を使い回せる）
        ("clippy", ["cargo", "clippy", "--release", "--locked", "--", "-D", "warnings"]),
        # Rust の中だけで確かめる分かれ道（OS の失敗の種類など）の単体の試験 Python の試験からは
        # 起こせない分かれ道があり、走らせないと clippy だけで確かめた事になる（#652 の 25 回目）
        ("cargo test", ["cargo", "test", "--release", "--locked"]),
    ):
        print(f"--- {name}", flush=True)
        if subprocess.run(command, cwd=CRATE, check=False).returncode != 0:
            failures.append(name)
    print("--- 使用許諾の一覧", flush=True)
    metadata = _metadata()
    notices = NOTICES_SOURCE.read_text(encoding="utf-8")
    problems = notice_problems(
        rust_crates(notices), locked_crates(), linked_crates(metadata), toolchain_version()
    )
    for problem in problems:
        print(f"[NG] {problem}")
    if problems:
        failures.append("使用許諾の一覧")
    if failures:
        print("落ちた: " + "、".join(failures))
        return 1
    print("通った")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        nargs="?",
        choices=("build", "lint", "licenses"),
        default="build",
        help="build（既定）は組む lint は書式と規約と一覧 licenses は写しを書く",
    )
    parser.add_argument("--force", action="store_true", help="変わっていなくても組み直す")
    args = parser.parse_args(argv)
    try:
        if args.action == "lint":
            return lint()
        if args.action == "licenses":
            metadata = _metadata()
            copy_crate_licenses(metadata, linked_crates(metadata), LICENSES)
            return 0
        build(force=args.force)
    except NativeBuildError as exc:
        print(f"[NG] {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    # 色の制御の文字は CI のログと verify の出力で読めない記号として残る
    os.environ.setdefault("CARGO_TERM_COLOR", "never")
    raise SystemExit(main())
