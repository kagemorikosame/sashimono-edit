"""Rust の部品を組む道具（tools/build_native.py #607）と、組んだ拡張の見張り

拡張が古いまま・型の写しが拡張と食い違ったまま・使用許諾の一覧が Cargo.lock とずれたまま
進むと、試験は通るのに配る物が壊れる ここでそれぞれを止める
"""

from __future__ import annotations

import ast
import importlib.util
import inspect
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str) -> ModuleType:
    sys.path.insert(0, str(ROOT / "tools"))
    spec = importlib.util.spec_from_file_location(name, ROOT / "tools" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def tool() -> ModuleType:
    return _load("build_native")


@pytest.fixture(scope="module")
def notices() -> ModuleType:
    return _load("package_notices")


def _crate(root: Path) -> Path:
    crate = root / "native"
    (crate / "src").mkdir(parents=True)
    (crate / "Cargo.toml").write_text("[package]\n", encoding="utf-8")
    (crate / "src" / "lib.rs").write_text("fn a() {}\n", encoding="utf-8")
    return crate


def test_the_digest_follows_the_sources_but_not_the_build_folder(
    tool: ModuleType, tmp_path: Path
) -> None:
    """crate のファイルを変えれば値が変わり、組み立ての作業場所や改行の違いでは変わらない

    作業場所（target）まで数えると、組むたびに値が変わって毎回組み直す 改行を数えると、
    Windows と CI で同じコミットなのに組み直す 中身の変化を拾わないと、古い拡張のまま試験する
    """
    crate = _crate(tmp_path)
    first = tool.source_digest(crate)
    (crate / "target").mkdir()
    (crate / "target" / "out.rlib").write_bytes(b"\0\1")
    (crate / "src" / "lib.rs").write_bytes(b"fn a() {}\r\n")
    assert tool.source_digest(crate) == first
    (crate / "src" / "lib.rs").write_text("fn b() {}\n", encoding="utf-8")
    assert tool.source_digest(crate) != first
    (crate / "src" / "lib.rs").write_text("fn a() {}\n", encoding="utf-8")
    (crate / "src" / "extra.rs").write_text("", encoding="utf-8")
    assert tool.source_digest(crate) != first


def test_a_changed_crate_or_missing_stamp_asks_for_a_rebuild(
    tool: ModuleType, tmp_path: Path
) -> None:
    """拡張が無い・印が無い・crate が変わった、のどれでも組み直しを求める

    どれかを見落とすと、verify が古い拡張のまま pytest へ進み、直した Rust を試さずに通る
    """
    crate = _crate(tmp_path)
    package = tmp_path / "package"
    package.mkdir()
    assert tool.stale_reason(crate, package) == "拡張がまだ組まれていない"
    (package / "_ext.pyd").write_bytes(b"MZ")
    assert "印" in tool.stale_reason(crate, package)
    (package / tool.STAMP_NAME).write_text(tool.source_digest(crate) + "\n", encoding="utf-8")
    assert tool.stale_reason(crate, package) is None
    (crate / "src" / "lib.rs").write_text("fn c() {}\n", encoding="utf-8")
    assert "変わった" in tool.stale_reason(crate, package)


def test_the_extension_is_taken_from_any_folder_of_the_wheel(tool: ModuleType) -> None:
    """wheel の中の拡張を、置かれたフォルダに依らず 1 つだけ選ぶ 0 個や 2 個なら止める

    maturin は版によって置くフォルダと隣の __init__.py を変える フォルダで選ぶと、上げた日に
    拡張が見つからず組めなくなる
    """
    assert tool.extension_member(["_ext/__init__.py", "_ext/_ext.pyd", "x.dist-info/RECORD"]) == (
        "_ext/_ext.pyd"
    )
    assert tool.extension_member(["sashimono/native/_ext.abi3.so"]) == (
        "sashimono/native/_ext.abi3.so"
    )
    with pytest.raises(tool.NativeBuildError):
        tool.extension_member(["_ext/__init__.py"])
    with pytest.raises(tool.NativeBuildError):
        tool.extension_member(["a/_ext.pyd", "b/_ext.abi3.so"])


def test_placing_replaces_the_old_extension_and_writes_the_stamp_last(
    tool: ModuleType, tmp_path: Path
) -> None:
    """取り出した拡張を置き、前の拡張（別の拡張子の物）を消し、印を書く

    前の物を残すと Python が古い方を読むことがある（.pyd と .so が並ぶ機械を渡り歩いたとき）
    """
    wheel = tmp_path / "x.whl"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("_ext/__init__.py", "")
        archive.writestr("_ext/_ext.pyd", b"new")
    package = tmp_path / "package"
    package.mkdir()
    (package / "_ext.abi3.so").write_bytes(b"old")
    placed = tool.place_extension(wheel, package, "abc")
    assert placed == package / "_ext.pyd"
    assert placed.read_bytes() == b"new"
    assert not (package / "_ext.abi3.so").exists()
    assert (package / tool.STAMP_NAME).read_text(encoding="utf-8").strip() == "abc"


def test_missing_tools_say_what_to_install(
    tool: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """cargo や maturin が無いときは、何をどう入れるかを言う（本人の決定 2026-12-16 開発の必須）

    黙って試験を飛ばすと、Rust の部品を試さないまま通ったと出る
    """
    monkeypatch.setattr(tool.importlib.util, "find_spec", lambda name: None)
    problems = tool.missing_tools(lambda name: None)
    assert any("rustup" in problem for problem in problems)
    assert any("maturin" in problem and "pip install" in problem for problem in problems)


def _row(notices: ModuleType, name: str, version: str, bundled: bool, copy: str) -> object:
    return notices.RustCrate(name, version, "MIT", bundled, copy, "")


def test_the_notice_table_must_follow_the_lock_file(
    tool: ModuleType, notices: ModuleType, tmp_path: Path
) -> None:
    """一覧の Rust の表が Cargo.lock の crate・版・積み方・写しと合わなければ止める

    合わないまま配ると、写しもソースも渡していない部品を配る
    """
    (tmp_path / "rust-1.0.0").mkdir()
    (tmp_path / "rust-1.0.0" / "LICENSE-MIT").write_text("x", encoding="utf-8")
    locked = [
        tool.LockedCrate("pyo3", "0.30.1", "a"),
        tool.LockedCrate("syn", "3.0.0", "b"),
        tool.LockedCrate("libc", "0.2.0", "c"),
    ]
    listed = {
        "Rust の標準ライブラリ": _row(
            notices, "Rust の標準ライブラリ", "1.0.0", True, "rust-1.0.0"
        ),
        "pyo3": _row(notices, "pyo3", "0.30.0", True, "pyo3-0.30.0"),
        "syn": _row(notices, "syn", "3.0.0", True, "syn-3.0.0"),
        "old": _row(notices, "old", "1.0.0", False, ""),
    }
    problems = tool.notice_problems(listed, locked, {"pyo3-0.30.1"}, "1.0.0", tmp_path)
    assert any("libc" in item and "無い" in item for item in problems)
    assert any("pyo3" in item and "0.30.0" in item for item in problems)
    assert any("syn" in item and "組み立てだけ" in item for item in problems)
    assert any("pyo3" in item and "写し" in item for item in problems)
    assert any(item.startswith("old") for item in problems)


def test_the_repository_notices_match_the_lock_file(tool: ModuleType, notices: ModuleType) -> None:
    """リポジトリの一覧の Rust の表が、今の Cargo.lock と留めた Rust の版の全部を載せている

    crate を上げて一覧を直し忘れると、使用許諾の一覧とソースの添付が配る拡張と食い違う
    積み方（拡張に組み込むか）は cargo の依存の辿り方で決まるので、verify の
    ``build_native.py lint`` が見る ここでは cargo の無い所でも見られる所を見る
    """
    table = notices.rust_crates((ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8"))
    every = {row.name for row in table.values() if row.bundled}
    linked = {f"{name}-{table[name].version}" for name in every}
    problems = tool.notice_problems(
        table, tool.locked_crates(), linked, tool.toolchain_version(), ROOT / "licenses"
    )
    assert problems == []


def test_crate_rows_do_not_leak_into_python_constraints(notices: ModuleType) -> None:
    """一覧の Rust の行が、Python の包みの制約（uv pip install -c）に混ざらない

    混ざると、PyPI の同じ名前の別の包み（once_cell など）が配る版の制約で縛られる
    """
    text = (ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    names = {line.split("==")[0] for line in notices.constraints(text)}
    assert not names & {"pyo3", "pyo3-ffi", "libc", "once-cell", "portable-atomic", "syn"}


@pytest.fixture(scope="module")
def extension() -> ModuleType:
    import sashimono.native._ext as module

    return module


def test_the_built_extension_is_current(tool: ModuleType) -> None:
    """置いてある拡張が今の crate から組んだ物 Rust を直して組まずに試験すると落ちる

    古い拡張のまま通ると、直した Rust を 1 行も試さずに通ったと出る verify は組んでから
    pytest へ進むので、ここで落ちるのは pytest だけを走らせたとき
    """
    reason = tool.stale_reason()
    assert reason is None, f"{reason} .venv\\Scripts\\python.exe tools\\build_native.py で組み直す"


def _stub_arguments(node: ast.FunctionDef) -> list[str]:
    return [argument.arg for argument in node.args.args if argument.arg != "self"]


def _stub_entry(node: ast.stmt) -> object:
    """写しの関数は引数の名前 クラスは作るときの引数（``__init__``）と公開の関数ごとの引数"""
    if isinstance(node, ast.FunctionDef):
        return _stub_arguments(node)
    assert isinstance(node, ast.ClassDef)
    methods = {
        item.name: _stub_arguments(item) for item in node.body if isinstance(item, ast.FunctionDef)
    }
    methods.setdefault("__init__", [])
    return methods


def _actual_entry(value: object) -> object:
    if not isinstance(value, type):
        return list(inspect.signature(value).parameters)  # type: ignore[arg-type]
    methods: dict[str, list[str]] = {
        name: [item for item in inspect.signature(member).parameters if item != "self"]
        for name, member in vars(value).items()
        if not name.startswith("_") and callable(member)
    }
    # 作れないクラス（拡張が返すだけの物）は引数が無いと見る 写しにも __init__ を書かない
    methods["__init__"] = list(inspect.signature(value).parameters)
    return methods


def test_the_type_stub_matches_the_extension(extension: ModuleType) -> None:
    """型の写し（_ext.pyi）の関数とクラスの名前と引数の名前が、拡張の物と同じ

    mypy は拡張の中を読めず写しだけを信じる 食い違うと、型検査は通るのに呼んだ所で落ちる
    クラス（外の AI の通り道 #611）は、作るときの引数と、公開の関数ごとの引数を照らす
    """
    stub = ast.parse((ROOT / "src" / "sashimono" / "native" / "_ext.pyi").read_text("utf-8"))
    written = {
        node.name: _stub_entry(node)
        for node in stub.body
        if isinstance(node, (ast.FunctionDef, ast.ClassDef))
    }
    actual = {
        name: _actual_entry(value)
        for name, value in vars(extension).items()
        if not name.startswith("_") and callable(value)
    }
    assert written == actual


def test_importing_the_app_does_not_load_the_extension() -> None:
    """アプリの起動で読むモジュールを読んでも、拡張は読まない（呼んだ時に初めて読む）

    起動の頭で読むと、Rust の部品を使わない作業まで読み込みを待つ（本人の希望 2026-12-16
    今より重くしない）
    """
    script = (
        "import sys; import sashimono.effects.builtin, sashimono.effects.audio, "
        "sashimono.engine.audio.mixer, sashimono.engine.checks.loudness; "
        "print('sashimono.native._ext' in sys.modules)"
    )
    environment = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    completed = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=True,
        env=environment,
    )
    assert completed.stdout.strip() == "False"


def test_verify_builds_the_extension_before_the_tests() -> None:
    """verify は Rust の部品を組んで見てから pytest へ進む

    pytest より後に組むと、その回の試験は前に組んだ拡張を読み、直した Rust を試さずに通る
    """
    verify = _load("verify")
    names = [name for name, _ in verify.STEPS]
    assert names.index("Rust の部品") < names.index("pytest")
    assert names.index("Rust の書式と規約") < names.index("pytest")


def test_every_locked_crate_source_is_attached_with_its_checksum() -> None:
    """Cargo.lock の crate はすべて、Cargo.lock の sha256 と照らしてソースを添付する

    1 つでも抜けると、配る拡張を組み直すのに要るソースを渡せない sha256 を照らさないと、
    crates.io から落とした物が Cargo.lock の物と同じだと言えない
    """
    sources = _load("collect_sources")
    tool = _load("build_native")
    attached = {
        source.filename: source.sha256
        for source in sources.SOURCES
        if source.filename.endswith(".crate")
    }
    assert attached == {
        f"{item.name}-{item.version}.crate": item.checksum for item in tool.locked_crates()
    }


def test_a_crate_missing_from_the_notices_stops_collecting(tmp_path: Path) -> None:
    """一覧の Rust の表に無い crate のソースは集めずに止める

    表に無いまま集めると、使用許諾を確かめていない crate を配ることになる
    """
    sources = _load("collect_sources")
    lock = (
        '[[package]]\nname = "newcrate"\nversion = "1.0.0"\n'
        'source = "registry+https://github.com/rust-lang/crates.io-index"\nchecksum = "ab"\n'
    )
    with pytest.raises(ValueError, match="newcrate"):
        sources.crate_sources(lock, (ROOT / "THIRD_PARTY_NOTICES.md").read_text("utf-8"))
