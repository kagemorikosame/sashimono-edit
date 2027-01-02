r"""配る zip を作る

    .venv\Scripts\python.exe tools\build_package.py
    .venv\Scripts\python.exe tools\build_package.py --skip-build   （組み立て済みを zip にし直す）

やること

1. PyInstaller で ``Sashimono.exe`` と部品一式（``_internal``）を組み立てる
   端末用の ``Sashimono-cli.exe``（コンソールのアプリ）も同じ部品を分け合って隣に置く
   exe のプロパティには製品名と版（``__version__``）を入れる（``version_info_text``）
2. PyInstaller がプラグインごと積んだ Qt の部品のうち、使わない物を外す
   （``UNUSED_QT_PARTS`` 外した物を読む物が残っていれば止まる）
3. 組み立ての記録から、積んだファイルがどの包みから来たかを辿り、包みごとの
   使用許諾の写しを ``licenses`` へ集める 出どころの分からないファイルがあれば止まる
4. 隣にスクリプト置き場（``scripts``）と説明書き・使用許諾の一覧を置く
5. ``dist\SashimonoEdit-<版>-windows-x64.zip`` にまとめる
6. **できた zip を別の場所へ展開し、中の exe で ``--self-check`` を走らせる**
   組み立てた直後のフォルダで確かめると、開発環境の DLL や Python を
   拾って通ってしまう 配るのは zip なので、zip から確かめる

確かめるときの環境変数は最小にする（``PATH`` は Windows の分だけ）
開発機の ``PATH`` に FFmpeg や Python が載っていると、積み忘れがあっても通る

**依存が何も入っていない機械での確認**は、ここではできない（VC++ ランタイムなど
Windows 側の部品は開発機に入っている） CI のまっさらな Windows で、zip だけを持って
確かめる（.github/workflows/package.yml と tools/check_clean_machine.ps1 Issue #33）
CI には GPU が無いので、GL で描く確かめはここ（開発機）で行う

PyInstaller の起動部は、既成の物のままだと Windows Defender に exe ごと消される（0.1.1）
手元で組むときも sdist から組み直して入れ、``tools\check_bootloader.py`` で確かめてから走らせる
（手順は docs/development.md の「配る zip を作る」）
"""

from __future__ import annotations

import argparse
import ast
import contextlib
import hashlib
import importlib.metadata
import importlib.util
import io
import json
import locale
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from pathlib import Path, PurePosixPath, PureWindowsPath

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
# 一覧を読む部品は隣の道具（標準ライブラリだけで動く CI が依存を入れる前に使う）
sys.path.insert(0, str(Path(__file__).resolve().parent))

import build_native  # noqa: E402
from package_notices import canonical_name, listed_versions  # noqa: E402

from sashimono import __version__  # noqa: E402
from sashimono.addon_check import ADD_ON_PACKS, INSTALL_TIMEOUT  # noqa: E402
from sashimono.app import (  # noqa: E402
    ADD_ON_CHECK_FLAG,
    CLI_EXECUTABLE,
    MCP_FLAG,
    SELF_CHECK_FLAG,
)
from sashimono.compat.aviutl.catalog import PORTABLE_SCRIPTS_DIR  # noqa: E402
from sashimono.links import INSTALL_URL, REPORT_URL  # noqa: E402
from sashimono.runtime import python_abi  # noqa: E402
from sashimono.selfcheck import UPDATE_CHECK_NAME  # noqa: E402
from sashimono.update.package import BUILD_INFO_NAME, write_build_info  # noqa: E402
from sashimono.update.swap import BUNDLED_SCRIPT, HELPER_SCRIPT, SWAP_CONTRACT  # noqa: E402

#: exe と、zip を展開したときのフォルダの名前
#: 短い名前にする 空白を含むとコマンドから ``--self-check`` を打つときに括りが要る
APP_NAME = "Sashimono"

#: 配る zip の名前の頭 ダウンロードのフォルダで見つけやすいよう製品名（Sashimono Edit）
#: から付ける 展開したフォルダ（APP_NAME）とは別に持つ
ARCHIVE_PREFIX = "SashimonoEdit"

#: exe のプロパティ（版情報）に出す製品名 コード署名（SignPath Issue #255）の条件で、
#: 署名する exe の製品名と版をそろえる clean-machine（check_clean_machine.ps1）も同じ名前を
#: 照らすので、変えるときは両方を直す（揃っているかは試験が見る）
PRODUCT_NAME = "Sashimono Edit"

#: タスク マネージャーやエクスプローラーで、製品名の代わりに出ることがある説明
FILE_DESCRIPTION = "Sashimono Edit video editor"

#: 版情報の置き場 ``--clean`` が消すのは作業フォルダの下の ``Sashimono`` だけなので、
#: その外（作業フォルダの直下）へ書く
VERSION_FILE_NAME = "version_info.txt"
#: 端末用の exe の版情報の置き場 名前と説明だけが違う（エクスプローラーで見分けられるように）
CLI_VERSION_FILE_NAME = "version_info_cli.txt"
#: 端末用の exe の説明
CLI_FILE_DESCRIPTION = "Sashimono Edit command line"
#: 組み立てたフォルダの直下に並ぶ exe 窓のアプリと端末用 ほかは ``_internal`` の下
EXECUTABLES = (f"{APP_NAME}.exe", f"{CLI_EXECUTABLE}.exe")

#: 版情報の言語と文字コード 英語（米国 0x0409）と Unicode（1200） 文言を英語で書くので、
#: 日本語の Windows でも同じ文言が出る
_VERSION_LANGUAGE = 0x0409
_VERSION_CODEPAGE = 1200

#: 版情報の印 試験版（``0.2.0b1`` など）は「プレリリース」を立てる（VS_FF_PRERELEASE）
_VS_FF_PRERELEASE = 0x2


def copyright_line(license_text: str) -> str:
    """LICENSE の著作権の行 版情報の LegalCopyright と CompanyName の出どころ

    個人名を書かず、LICENSE の持ち主（プロジェクトの貢献者）に揃える 二か所に書くと、
    LICENSE を直したときに exe のプロパティだけ古いまま残る
    """
    found = re.search(r"^Copyright \(c\) \d{4}(?:-\d{4})? (.+)$", license_text, re.MULTILINE)
    if found is None:
        raise ValueError("LICENSE に Copyright (c) <年> <持ち主> の行が無い")
    return found[0].strip()


def version_numbers(version: str) -> tuple[int, int, int, int]:
    """版の数字を、版情報の固定の欄（4 つの 16 ビット）へ写す

    固定の欄は数字しか持てないので、試験版の印（b1 など）は落とし、文字の欄
    （ProductVersion・FileVersion）にタグと同じ形で残す
    """
    from packaging.version import Version

    release = Version(version).release
    if len(release) > 4 or any(part > 0xFFFF for part in release):
        raise ValueError(f"{version} は版情報の 4 つの 16 ビットの欄に入らない")
    padded = (*release, 0, 0, 0, 0)[:4]
    return (padded[0], padded[1], padded[2], padded[3])


def version_info_text(
    version: str,
    license_text: str,
    *,
    name: str = APP_NAME,
    description: str = FILE_DESCRIPTION,
) -> str:
    """PyInstaller の ``--version-file`` に渡す版情報（VSVersionInfo の書き方）

    入れないと exe のプロパティが空のまま配られ、署名した後の発行元の表示と製品名・版が
    食い違う 版の出どころは ``__version__`` の 1 か所なので、ここで書き写さずに引数で受ける
    """
    from packaging.version import Version

    numbers = version_numbers(version)
    flags = _VS_FF_PRERELEASE if Version(version).is_prerelease else 0
    notice = copyright_line(license_text)
    owner = notice.split(maxsplit=3)[3]
    strings = [
        ("CompanyName", owner),
        ("FileDescription", description),
        ("FileVersion", version),
        ("InternalName", name),
        ("LegalCopyright", notice),
        ("OriginalFilename", f"{name}.exe"),
        ("ProductName", PRODUCT_NAME),
        ("ProductVersion", version),
    ]
    table = f"{_VERSION_LANGUAGE:04X}{_VERSION_CODEPAGE:04X}"
    translation = f"[{_VERSION_LANGUAGE}, {_VERSION_CODEPAGE}]"
    # 文字の欄は repr で書く PyInstaller はこの書き方を Python の式として読むので、
    # 引用符や逆斜線を含む値でも壊れない
    entries = ",\n".join(f"          StringStruct({key!r}, {value!r})" for key, value in strings)
    return (
        "VSVersionInfo(\n"
        "  ffi=FixedFileInfo(\n"
        f"    filevers={numbers!r},\n"
        f"    prodvers={numbers!r},\n"
        "    mask=0x3f,\n"
        f"    flags={flags:#x},\n"
        # Windows 用の 32 ビットの窓のアプリ（VOS_NT_WINDOWS32）で、アプリ（VFT_APP）
        "    OS=0x40004,\n"
        "    fileType=0x1,\n"
        "    subtype=0x0,\n"
        "    date=(0, 0),\n"
        "  ),\n"
        "  kids=[\n"
        "    StringFileInfo([\n"
        f"      StringTable({table!r}, [\n"
        f"{entries},\n"
        "      ])\n"
        "    ]),\n"
        f"    VarFileInfo([VarStruct('Translation', {translation})]),\n"
        "  ],\n"
        ")\n"
    )


def write_version_file(work: Path) -> Path:
    """版情報を作業フォルダへ書く 組み立てのたびに ``__version__`` と LICENSE から作り直す"""
    path = work / VERSION_FILE_NAME
    path.parent.mkdir(parents=True, exist_ok=True)
    license_text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    path.write_text(version_info_text(__version__, license_text), encoding="utf-8")
    (work / CLI_VERSION_FILE_NAME).write_text(
        version_info_text(
            __version__, license_text, name=CLI_EXECUTABLE, description=CLI_FILE_DESCRIPTION
        ),
        encoding="utf-8",
    )
    return path


#: 同梱しないもの 追加機能（字幕起こし・AI 連携）は画面のボタンから後で入れる
#: 開発機に入っていると PyInstaller が拾ってしまい、zip が 2 GB を超える
EXCLUDED_MODULES = (
    "faster_whisper",
    "ctranslate2",
    # 話者の分離（#323）も後から入れる 本体は使う所で初めて import する
    "sherpa_onnx",
    "onnxruntime",
    "torch",
    "nvidia",
    "claude_agent_sdk",
    # 画面の解析（#324）の部品 本体は関数の中でだけ import するが、PyInstaller は関数の中の
    # import も辿るので、開発の .venv に入っていると積んでしまう onnxruntime は字幕起こしと共有
    "onnxruntime",
    "winrt",
    "rapidocr",
    "cv2",
    # pywin32 本体は使わない AI 連携（mcp）の依存として開発の .venv に入っていると、標準の
    # logging.handlers と numpy.testing の import から拾われ、pywintypes の DLL と、それを
    # 探す道へ足す差し込みまで積まれる CI（pywin32 が無い）で組んだ 0.1.0 の zip には無く、
    # 手元で組んだ zip でだけ AI 連携が動いて、配った物の不具合を確かめで見落とした
    # 組む機械に何が入っているかで中身が変わらないよう、どこで組んでも積まない
    "pywintypes",
    "pythoncom",
    "win32api",
    "win32con",
    "win32evtlog",
    "win32evtlogutil",
    "win32pdh",
    "win32com",
    "winerror",
    # 開発の道具 動かすのに要らない
    "pytest",
    # 下の部品を丸ごと積む anyio（SHARED_WITH_ADD_ONS #507）は pytest の差し込み
    # （anyio.pytest_plugin）を持ち、そこから pytest の中身と pygments まで辿られて積まれた
    # uvicorn は env_file のために python-dotenv を読む所があり、入っていれば積まれる
    # どれも受け口は使わない 組む機械に何が入っているかで中身が変わらないよう外す
    # （dotenv は後から入れる AI 連携が自分の置き場に入れる）
    "_pytest",
    # starlette の testclient が読む httpx2 は開発用の依存（試験で受け口を立てずに要求を送る）
    # CI の組み立ての環境にも入るので、starlette を丸ごと積むと httpx2 とその依存まで積まれ、
    # 部品の一覧に無い物として組み立てが止まった 配る zip は testclient を使わない
    "httpx2",
    "httpcore2",
    "truststore",
    "anyio.pytest_plugin",
    "pluggy",
    "iniconfig",
    "pygments",
    "dotenv",
    "hypothesis",
    "mypy",
    "PyInstaller",
    # 操作の契約の試験（#503）が使う OpenAPI の検査の道具と、その依存 本体は読まない
    # PyYAML は numpy の ``show_config`` が入っていれば使う（無ければ JSON で出す）ので、
    # 開発の .venv に入っていると PyInstaller が辿って積む 組む機械で中身が変わらないよう外す
    "openapi_spec_validator",
    "openapi_schema_validator",
    "jsonschema_path",
    "yaml",
)

#: 後から画面のボタンで入れる部品（:data:`EXCLUDED_MODULES` のうち、使う人の手元で pip が入れる物）
#: 配布版に Python の本体は無いので、これらとその依存が使う標準ライブラリは配布版が持って
#: いなければならない PyInstaller は本体が import する物しか積まないため、AI 連携を入れて
#: 送った途端に ``No module named 'zoneinfo'`` で止まった（pydantic が読む 利用者の画面）
RUNTIME_PACKAGES = (
    "claude-agent-sdk",
    "faster-whisper",
    "ctranslate2",
    # 話者の分離（#323）
    "sherpa-onnx",
    # 画面の解析（#324） 依存（winrt の名前空間ごとの包み）は辿って数える
    "onnxruntime",
    "winrt-Windows.Media.Ocr",
    "rapidocr",
)

#: 本体も一部を使うので配布版に入り、後から入れる部品も使う包み **下の部品まで全部積む**
#: 配布版に入った包みは、後から入れた置き場の同じ包みより先に読まれる（PyInstaller の
#: 読み込み方が探す道より前に立つ） 本体が使う部品だけを積むと、mcp が読む
#: ``cryptography.hazmat.primitives.ciphers.aead`` が無く、zoneinfo を足した次にそこで
#: 落ちた（組み立ての確かめの exe の中での import で分かった）
#: HTTP の API（#507）の FastAPI の下の部品（pydantic・starlette・uvicorn・anyio ほか）も、AI 連携の
#: mcp が使う 本体の受け口が読む分だけを積むと、mcp が読む部品が欠けて同じ形で落ちる uvicorn は
#: 受け口の作り（``uvicorn.protocols.http.h11_impl`` など）を文字の名前で読むので、辿れない分も積む
SHARED_WITH_ADD_ONS = (
    "cryptography",
    "attr",
    "attrs",
    "pydantic",
    "pydantic_core",
    "starlette",
    "uvicorn",
    "anyio",
    "h11",
    "click",
    "sniffio",
    "idna",
    "annotated_types",
    "typing_inspection",
)

#: 本体の numpy の中で、本体は読まないが後から入れる部品が読む物 OpenCV（RapidOCR が読む
#: ``cv2`` #324）は numpy 1 の時代の入口 ``numpy.core.multiarray`` を読む numpy 2 では互換の
#: ための薄い部品で、本体が読まないので積まれず、配布版の --add-on-check で
#: ``No module named 'numpy.core.multiarray'`` になった 後から入れた置き場の numpy は、
#: 配布版の numpy に隠れて読まれない numpy を丸ごと積むと試験や f2py まで入るので、互換の
#: 部品だけを名指しする
SHARED_HIDDEN_IMPORTS = (
    "numpy.core",
    "numpy.core.multiarray",
    "numpy.core._multiarray_umath",
    "numpy.core.umath",
    "numpy.core.numeric",
)

#: 標準ライブラリで積まない物 画面の部品（Tk）・Python 自身の試験・開発の道具
#: どれも Sashimono も後から入れる部品も使わない Tk は DLL と Tcl の書庫で 10 MB を超える
STDLIB_LEFT_OUT = frozenset(
    {
        "tkinter",
        "_tkinter",
        "turtle",
        "turtledemo",
        "idlelib",
        "test",
        "lib2to3",
        "pydoc_data",
        "ensurepip",
        "antigravity",
        "this",
    }
)


def stdlib_names() -> list[str]:
    """配布版に積む標準ライブラリの名前（最上位） この機械で import できる物だけ

    Windows に無い物（``fcntl`` ``curses`` など）は積めないので外す 後から入れる部品も
    Windows では読まない（読む所は ``if sys.platform`` の向こう側）
    """
    names = []
    for name in sorted(sys.stdlib_module_names):
        if name in STDLIB_LEFT_OUT or name.startswith(("_test", "__")):
            continue
        try:
            found = importlib.util.find_spec(name)
        except (ImportError, ValueError):
            continue
        if found is not None:
            names.append(name)
    return names


def stdlib_arguments() -> list[str]:
    """標準ライブラリを丸ごと積む PyInstaller の引数

    1 つずつ足すと、足していない次の物で落ちる（zoneinfo の次は何か、を実物で探すことに
    なる） 包み（``email`` ``xml`` など）は下の部品まで積む 包みの頭だけを積むと、
    ``email.mime.text`` のような下の部品が無い
    """
    arguments: list[str] = []
    for name in stdlib_names():
        found = importlib.util.find_spec(name)
        if found is not None and found.submodule_search_locations is not None:
            arguments += ["--collect-submodules", name]
        else:
            arguments += ["--hidden-import", name]
    return arguments


def runtime_distributions() -> list[importlib.metadata.Distribution]:
    """後から入れる部品と、その依存（この機械に入っている物だけ） 依存は辿れる所まで辿る"""
    found: dict[str, importlib.metadata.Distribution] = {}
    #: 包みと、頼まれた追加の組（``pyjwt[crypto]`` の crypto）
    pending: list[tuple[str, frozenset[str]]] = [(name, frozenset()) for name in RUNTIME_PACKAGES]
    seen: set[tuple[str, frozenset[str]]] = set()
    while pending:
        raw, extras = pending.pop()
        name = canonical_name(raw)
        if (name, extras) in seen:
            continue
        seen.add((name, extras))
        try:
            distribution = importlib.metadata.distribution(name)
        except importlib.metadata.PackageNotFoundError:
            continue
        found[name] = distribution
        for requirement in distribution.requires or ():
            # 追加の組の依存（``; extra == "crypto"``）は、その組を頼まれたときだけ辿る
            # 頼まれた組を見ないと、mcp が頼む pyjwt[crypto] の cryptography を落とす
            marker = re.search(r"extra\s*==\s*['\"]([^'\"]+)['\"]", requirement)
            if marker is not None and marker.group(1) not in extras:
                continue
            head = re.match(r"\s*([A-Za-z0-9_.\-]+)\s*(\[([^\]]*)\])?", requirement)
            if head is None:
                continue
            wanted = frozenset(e.strip() for e in (head.group(3) or "").split(",") if e.strip())
            pending.append((head.group(1), wanted))
    return list(found.values())


def imported_stdlib(distributions: Iterable[importlib.metadata.Distribution]) -> set[str]:
    """包みの .py が import する標準ライブラリの名前（最上位） 字面で集める（読み込まない）"""
    needed: set[str] = set()
    for distribution in distributions:
        for file in distribution.files or ():
            if file.suffix != ".py":
                continue
            try:
                tree = ast.parse(Path(str(distribution.locate_file(file))).read_bytes())
            except (OSError, SyntaxError, ValueError):
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    heads = [alias.name.split(".")[0] for alias in node.names]
                elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                    heads = [node.module.split(".")[0]]
                else:
                    continue
                needed.update(head for head in heads if head in sys.stdlib_module_names)
    return needed


def bundled_modules(record: Path) -> set[str]:
    """組み立てた配布版にある最上位のモジュールの名前（書庫の .pyc と、隣の .pyd）"""
    collected = ast.literal_eval((record / "COLLECT-00.toc").read_text(encoding="utf-8"))[0]
    _, modules = ast.literal_eval((record / "PYZ-00.toc").read_text(encoding="utf-8"))
    names = {str(entry[0]).split(".")[0] for entry in modules}
    # 書庫を開く前に要る物（struct）は exe の中の荷物（PKG）へ直に入る
    package = record / "PKG-00.toc"
    if package.exists():
        entries = ast.literal_eval(package.read_text(encoding="utf-8"))[2]
        names.update(str(e[0]).split(".")[0] for e in entries if e[2] == "PYMODULE")
    # 起動に要る物（os re codecs など）は書庫ではなく base_library.zip に入る
    base = record / "base_library.zip"
    if base.exists():
        with zipfile.ZipFile(base) as library:
            names.update(PurePosixPath(item).parts[0].split(".")[0] for item in library.namelist())
    for entry in collected:
        name = PurePosixPath(str(entry[0]).replace("\\", "/"))
        if name.suffix == ".pyd" and len(name.parts) == 1:
            names.add(name.name.split(".")[0])
        elif name.suffix == ".so" and name.parent.name == "lib-dynload":
            # Linux（tools/build_linux.py）の標準ライブラリの拡張は 1 つ下のフォルダに入る
            names.add(name.name.split(".")[0])
    return names | set(sys.builtin_module_names)


def missing_stdlib(record: Path) -> list[str]:
    """後から入れる部品が import するのに、配布版に無い標準ライブラリ

    この機械に部品が入っていなければ何も見ない（確かめる元が無い 試験のために落とさない）
    Windows で import できない物は数えない（積めず、Windows では読まれない）
    """
    have = bundled_modules(record)
    wanted = sorted(set(stdlib_names()) & imported_stdlib(runtime_distributions()))
    return [name for name in wanted if name not in have]


#: 読み込み方が動的で、PyInstaller が辿れないもの **まとめて積む**
#: lupa は AviUtl に近い Lua を名前で選んで読む（``import_module("lupa.lua51")``）
#: pip は導入ボタンが使う 中身を名前で引くうえ、HTTPS の証明書（データ）も要る
COLLECTED_PACKAGES = ("lupa", "pip")

#: exe の隣に置く説明書き
README_TEXT = f"""Sashimono Edit {__version__}

起動: Sashimono.exe
端末から: {CLI_EXECUTABLE}.exe（画面を出さずに作品を作り編集する 結果は JSON
  例 {CLI_EXECUTABLE}.exe info 作品.sme  コマンドの一覧は {CLI_EXECUTABLE}.exe --help）

Sashimono.exe だけを取り出さないでください 隣の _internal フォルダに Python などの部品が
入っていて、exe はそれを読んで起動します このフォルダごと置き、デスクトップには
Sashimono.exe を右クリック →〔送る〕→〔デスクトップ（ショートカットを作成）〕で
ショートカットを置いてください（Windows 11 では〔送る〕が〔その他のオプションを確認〕の中）

置き場: %LOCALAPPDATA%\\Programs\\Sashimono へ展開するのがおすすめです 新しい版が出ると、
ソフトが自分で落として確かめ、尋ねてから入れ替えます（〔表示〕→〔設定…〕で切れます）
Program Files のように管理者でないと書けない場所では、自動では入れ替えられません
入れ替えはこのフォルダを丸ごと替えるので、このフォルダの中に自分の物を置かないでください
（設定・スクリプト・テンプレート・入れた実行環境は、別の場所に置かれていて消えません）

AviUtl のスクリプト（.anm2 .obj2 など）は、ソフトの〔互換〕→〔スクリプトフォルダを開く〕で
開くフォルダ（%APPDATA%\\Sashimono\\scripts）へ置けば読み込まれます AviUtl2 が入って
いれば、そちらの Script フォルダも読みます

この隣の {PORTABLE_SCRIPTS_DIR} フォルダも読みます 自動更新では新しい版へ写しますが、zip を
手で展開し直してこのフォルダごと差し替えると中身が消えます そのため、ここへ置いた物は
起動したときに上のフォルダへ移します（〔表示〕→〔設定…〕で尋ねる・何もしないに変えられます）
自分で足すスクリプトは上のフォルダへ置いてください

動かないときは、このフォルダでコマンドを開いて次を打つと、どの部品が
動いていないかが 1 行ずつ出ます（そのまま打つと、結果は窓で出ます）

    Sashimono.exe {SELF_CHECK_FLAG} | more

字幕起こしと AI 連携は、ソフトの中のボタンから必要になったときに入れます
（最初から入れると 2 GB を超えるため）

不具合・要望・使い方の質問は、ソフトの〔ヘルプ〕→〔不具合・要望を送る〕か次から送れます
上の自己診断の結果も一緒に貼ってもらえると助かります

    {REPORT_URL}

使用許諾: Sashimono 本体は MIT（LICENSE.txt） 一緒に入れている部品に GPL の物が
あるため、この zip は全体として GPL の条件で配っています 部品ごとの使用許諾と
ソースの入手先は THIRD_PARTY_NOTICES.txt と licenses フォルダにあります
"""

SCRIPTS_README = f"""AviUtl のスクリプトの置き場です

ここへ .anm2 .obj2 .cam2 .scn2 .tra2（と AviUtl1 世代の .anm .obj）を置くと、
Sashimono を起動し直したときに読み込まれます フォルダに分けて置いても読みます

ここは zip を手で展開し直してフォルダごと入れ替えると消えるので、置いた物は起動したときに
%APPDATA%\\Sashimono\\scripts へ移します（設定で尋ねる・何もしないに変えられます）
初めから %APPDATA%\\Sashimono\\scripts（〔互換〕→〔スクリプトフォルダを開く〕）へ
置くのがおすすめです

AviUtl2 が入っている機械では、AviUtl2 の Script フォルダも同じように読みます
（こちらへ写す必要はありません）

動いているか確かめるには Sashimono.exe {SELF_CHECK_FLAG}
"""

#: zip の一番上（``Sashimono\`` の隣）に置く入れ方の説明 展開した人が最初に目にする所
#: exe だけを取り出してデスクトップへ置くと、隣の ``_internal`` の Python が読めずに
#: PyInstaller の起動処理が止まる（#485） アプリのコードより前で止まるので、アプリの中では
#: 知らせられない README も Wiki も開かない人に届くよう、zip を開いたときに見える所に置く
INSTALL_NOTE_NAME = "はじめにお読みください.txt"

#: exe が読む Python の DLL の名前 組み立てに使った Python がそのまま入るので、その版から作る
#: 版を上げたときに説明書きだけ古い名前で残ると、エラーの文言と見比べられない
#: エラーの最後の行の句点は、文言で検索できるよう前の部分だけを載せて落とす
PYTHON_DLL_NAME = f"python{sys.version_info.major}{sys.version_info.minor}.dll"

INSTALL_NOTE_TEXT = f"""Sashimono Edit {__version__} の入れ方

1. この zip の中の {APP_NAME} フォルダを、フォルダごと置きます
   おすすめの置き場は %LOCALAPPDATA%\\Programs です（エクスプローラーのアドレス欄に
   打つと開きます 無ければ Programs というフォルダを作ります）
2. {APP_NAME} フォルダの中の {APP_NAME}.exe を起動します
3. デスクトップから起動したいときは、{APP_NAME}.exe を右クリック →〔送る〕→
   〔デスクトップ（ショートカットを作成）〕でショートカットを置きます
   （Windows 11 では〔送る〕が〔その他のオプションを確認〕の中にあります）

{APP_NAME}.exe だけを取り出さないでください
exe は起動するだけの小さな物で、Python などの部品は隣の _internal フォルダにあります
exe だけをデスクトップなどへ写すと、次のエラーが出て起動しません

    Failed to load Python DLL
    '...\\_internal\\{PYTHON_DLL_NAME}'.
    LoadLibrary: 指定されたモジュールが見つかりません

このエラーが出たら、次を確かめてください

- {APP_NAME}.exe の隣に _internal フォルダがあるか 無ければ、exe だけを取り出しています
  写した exe を消し、{APP_NAME} フォルダごと置き直してください
- _internal フォルダの中に {PYTHON_DLL_NAME} があるか 無ければ展開が途中で終わったか、
  ウイルス対策ソフトが隔離しています Windows セキュリティの〔保護の履歴〕を見て、
  zip を展開し直してください
- OneDrive の中に置いていないか 同期の途中や「オンラインのみ」のファイルがあると読めません
  OneDrive の外（上のおすすめの置き場）へ置き直してください

詳しい入れ方: {INSTALL_URL}
不具合・質問: {REPORT_URL}
"""

#: 使用許諾の写しを置くフォルダ exe の隣とリポジトリの直下で同じ名前にする
#: リポジトリの方には、どの包みも写しを持っていない物（GNU の全文、PyAV の wheel に
#: 入っている DLL と LuaJIT の写し）を置いてある 出どころは THIRD_PARTY_NOTICES.md
LICENSES_DIR = "licenses"

#: 同梱した部品の一覧 リポジトリの THIRD_PARTY_NOTICES.md を、Windows で開きやすい名前で置く
NOTICES_SOURCE = ROOT / "THIRD_PARTY_NOTICES.md"
NOTICES_NAME = "THIRD_PARTY_NOTICES.txt"

#: 使用許諾の写しを dist-info に持っていない包み（配布名を小文字で）
#: 写しが無いことは一覧（THIRD_PARTY_NOTICES.md）に書いてある 足すときも、先に一覧へ
#: 書いてからここへ足す 黙って足すと、写しの無い物を無いまま配ることになる
#: PyOpenGL は 4.0 から写しを持つ 配る版（THIRD_PARTY_NOTICES.md）を 4.0 以上へ上げたら
#: ここから外し、一覧の「写しが無い」の記述も直す
WITHOUT_LICENSE_FILES = frozenset({"pyopengl"})

#: いつも積む包み ``Sashimono.exe`` の起動部そのものが PyInstaller の物で、組み立ての記録では
#: 作業フォルダの exe として出てくるため、ファイルを辿っても包みに行き着かない
ALWAYS_BUNDLED = ("pyinstaller",)


def pyinstaller_arguments(work: Path, dist: Path) -> list[str]:
    """PyInstaller へ渡す引数

    画面のアプリなので窓を出さない（``--windowed``） 1 ファイルにまとめる形
    （``--onefile``）は使わない 起動のたびに一時フォルダへ全部を展開するので、
    300 MB 近い部品だと起動に数秒余計に掛かり、ウイルス対策にも引っかかりやすい
    もう 1 つ、Qt を LGPL-3.0 で使う以上、使う人が Qt の DLL を差し替えられなければ
    ならない onedir なら DLL は別のファイルのまま置かれる
    """
    arguments = [
        "--noconfirm",
        "--clean",
        "--windowed",
        "--onedir",
        "--name",
        APP_NAME,
        "--icon",
        str(ROOT / "src" / "sashimono" / "resources" / "sashimono.ico"),
        # 製品名と版を exe のプロパティへ入れる 中身は main が組み立ての前に書く
        "--version-file",
        str(work / VERSION_FILE_NAME),
        "--paths",
        str(ROOT / "src"),
        "--workpath",
        str(work),
        "--distpath",
        str(dist),
        "--specpath",
        str(work),
        # アイコンやロゴ（.ico .svg） importlib.resources で引くので、
        # データとして積まないと窓のアイコンが出ない
        "--collect-data",
        "sashimono.resources",
        # 本体に入れた言語の表（#577） 読むのは exe の中の置き場なので、積まないと英語を選んでも
        # 日本語のまま出る 積んだかは自己診断の「言語の表」が見る
        "--collect-data",
        "sashimono.locales",
    ]
    for package in COLLECTED_PACKAGES:
        arguments += ["--collect-all", package]
    arguments += stdlib_arguments()
    for package in SHARED_WITH_ADD_ONS:
        if importlib.util.find_spec(package) is not None:
            arguments += ["--collect-submodules", package]
    for module in SHARED_HIDDEN_IMPORTS:
        arguments += ["--hidden-import", module]
    # Rust で書いた部品（#607） 包み（sashimono.native）が関数の中で読むので PyInstaller も
    # 辿れるが、名指しして積み忘れを無くす 積んだかは組み立て（native_extension_problems）と
    # 自己診断が見る
    arguments += ["--hidden-import", NATIVE_EXTENSION]
    for module in EXCLUDED_MODULES:
        arguments += ["--exclude-module", module]
    arguments.append(str(ROOT / "src" / "sashimono" / "__main__.py"))
    return arguments


#: Rust で書いた部品の拡張モジュール（tools/build_native.py が組む）
NATIVE_EXTENSION = "sashimono.native._ext"


def native_extension_problems(internal: Path) -> list[str]:
    """組み立てたフォルダに Rust の部品（``_ext.pyd``）が 1 つだけ入っているか

    無いまま配ると、リミッターを使った所で初めて落ちる（読むのは呼んだ時） 2 つあると、
    どちらが読まれるかが Python の探し方次第になる
    """
    found = sorted(path.name for path in (internal / "sashimono" / "native").glob("_ext*.pyd"))
    if len(found) != 1:
        return [f"Rust の部品（sashimono/native/_ext.pyd）が 1 つでない: {found}"]
    return []


#: 組み立てだけに効く引数（値を取る物は True） spec を作る所へは渡せない
#: （PyInstaller は spec を渡すと spec を作る引数を断り、spec を作る所は組み立ての引数を知らない）
BUILD_OPTIONS = {"--noconfirm": False, "--clean": False, "--workpath": True, "--distpath": True}


def makespec_arguments(arguments: Sequence[str]) -> list[str]:
    """:func:`pyinstaller_arguments` から、spec を作る所へ渡す分だけを残す"""
    kept: list[str] = []
    skip = False
    for argument in arguments:
        if skip:
            skip = False
            continue
        if argument in BUILD_OPTIONS:
            skip = BUILD_OPTIONS[argument]
            continue
        kept.append(argument)
    return kept


def build_arguments(spec: Path, work: Path, dist: Path) -> list[str]:
    """書き足した spec で組み立てる引数 組み立てだけの引数は :func:`pyinstaller_arguments` と同じ"""
    return [
        "--noconfirm",
        "--clean",
        "--workpath",
        str(work),
        "--distpath",
        str(dist),
        str(spec),
    ]


#: spec の窓のアプリの exe の組み立て ``exe = EXE(`` から閉じ括弧の行まで
_EXE_BLOCK = re.compile(r"^exe = EXE\(\n.*?^\)\n", re.M | re.S)


#: 端末用の exe の中身（標準の部品だけで隣の Sashimono.exe --cli へ中継する）
RELAY_SCRIPT = ROOT / "src" / "sashimono" / "cli" / "relay.py"

#: 中継役の組み立て 標準の部品だけを読むので、積む物の指定は要らない
#: 外す物（:data:`EXCLUDED_MODULES`）は本体と同じにする 標準の部品の差し込みが組む機械の
#: pywin32 などを辿っても、中継役にも積まない
_RELAY_ANALYSIS = """relay = Analysis(
    [{script!r}],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={{}},
    runtime_hooks=[],
    excludes={excludes!r},
    noarchive=False,
    optimize=0,
)
relay_pyz = PYZ(relay.pure)
"""


#: spec の exe の版情報の 1 行
_VERSION_LINE = re.compile(r"^    version=(.+),$", re.M)


def _literal(text: str) -> object:
    """Python の値の書き方を読む 読めなければ None"""
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError):
        return None


def with_cli_executable(spec: str, cli_version: Path, relay: Path = RELAY_SCRIPT) -> str:
    """PyInstaller が作った spec に、端末用の exe（中継役）を足す

    中継役は標準の部品だけの別の組み立て（Analysis）で、隣の ``Sashimono.exe --cli`` を起こす
    （:mod:`sashimono.cli.relay`） exe は自分の中に書庫（PYZ）を抱えるので、本体と同じ組み立てで
    もう 1 つ作ると本体の書庫をまるごと抱え、zip が 15 MB 増えた COLLECT は 1 つのまま両方を
    入れ、``_internal``（Python の DLL と標準の部品）は本体と分け合う 名前の重なる物は本体の物が残る
    端末用は窓を作らないコンソールのアプリ（``console=True``） 名前と版情報と中身のほかは同じにする
    書き足す所が見つからなければ止める（PyInstaller の spec の書き方が変わったとき 黙って
    窓のアプリだけを配らない）
    """
    found = _EXE_BLOCK.search(spec)
    if found is None:
        raise ValueError("spec に exe = EXE( の組み立てが無い")
    block = found.group(0)
    cli = block.replace("exe = EXE(", "cli_exe = EXE(", 1)
    for old, new in (
        ("    pyz,\n    a.scripts,\n", "    relay_pyz,\n    relay.scripts,\n"),
        (f"name='{APP_NAME}',", f"name='{CLI_EXECUTABLE}',"),
        ("console=False,", "console=True,"),
    ):
        if cli.count(old) != 1:
            raise ValueError(f"spec の exe の組み立てに {old!r} が 1 つだけ無い")
        cli = cli.replace(old, new)
    # 値は Python の文字の書き方（PyInstaller は %r で書く）で読む 引用符を決め打ちにすると、
    # アポストロフィを含む場所（O'Connor）では二重引用符で書かれて見つけられない
    version = _VERSION_LINE.search(cli)
    if version is None or not isinstance(_literal(version.group(1)), str):
        raise ValueError("spec の exe の組み立てに版情報（version=）が無い")
    cli = cli.replace(version.group(0), f"    version={cli_version.as_posix()!r},")
    collect = "coll = COLLECT(\n    exe,\n    a.binaries,\n    a.datas,\n"
    if spec.count(collect) != 1:
        raise ValueError("spec に exe を入れる COLLECT が無い")
    analysis = _RELAY_ANALYSIS.format(script=relay.as_posix(), excludes=list(EXCLUDED_MODULES))
    spec = spec.replace(block, block + analysis + cli)
    return spec.replace(
        collect,
        "coll = COLLECT(\n    exe,\n    cli_exe,\n    a.binaries,\n    a.datas,\n"
        "    relay.binaries,\n    relay.datas,\n",
    )


def write_spec(work: Path, arguments: Sequence[str]) -> Path:
    """PyInstaller に spec を作らせ、端末用の exe を足して書き直す 書いた spec の場所を返す

    spec を手で持たない 積む物の指定（``--collect-all`` など）を spec と引数の 2 か所に書くと、
    片方だけ直したときに配る物が食い違う 引数から作らせて、足りない所だけを書き足す
    """
    import PyInstaller.building.makespec
    from PyInstaller.utils.cliutils.makespec import generate_parser

    options = generate_parser().parse_args(makespec_arguments(arguments))
    spec = Path(PyInstaller.building.makespec.main(options.scriptname, **vars(options)))
    spec.write_text(
        with_cli_executable(spec.read_text(encoding="utf-8"), work / CLI_VERSION_FILE_NAME),
        encoding="utf-8",
    )
    return spec


def assemble(bundle: Path) -> None:
    """組み立てたフォルダへ、使う人が触る物を足す"""
    scripts = bundle / PORTABLE_SCRIPTS_DIR
    scripts.mkdir(exist_ok=True)
    (scripts / "README.txt").write_text(SCRIPTS_README, encoding="utf-8")
    (bundle / "README.txt").write_text(README_TEXT, encoding="utf-8")
    shutil.copyfile(ROOT / "LICENSE", bundle / "LICENSE.txt")
    shutil.copyfile(NOTICES_SOURCE, bundle / NOTICES_NAME)
    # 自動更新が、落として展開した物が目録の言う版と Python かを確かめるのに読む
    # 組み立てた Python の印を書く 配った版の中の Python と同じ物
    # 入れ替え係の台本も積み、受け渡しの版と場所を書く 1 つ前の版がこの版を入れるとき、自分の
    # 台本ではなくこの台本を使う（#279 台本の直しが、1 つ前の版からの更新にも効くように）
    script = bundle / BUNDLED_SCRIPT
    script.parent.mkdir(parents=True, exist_ok=True)
    script.write_text(HELPER_SCRIPT, encoding="utf-8-sig")
    write_build_info(
        bundle,
        __version__,
        python_abi(),
        swap_contract=SWAP_CONTRACT,
        swap_script=BUNDLED_SCRIPT,
    )
    for relative in repository_license_files():
        destination = bundle / LICENSES_DIR / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / LICENSES_DIR / relative, destination)


def repository_license_files() -> list[str]:
    """リポジトリの ``licenses`` に置いた写し（``licenses`` からの相対の綴り）

    GNU の全文と、wheel が写しを持っていない部品（av.libs の DLL・LuaJIT）の写し
    zip から確かめるときの見本にもする
    """
    root = ROOT / LICENSES_DIR
    return sorted(path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file())


def bundled_sources(record: Path) -> list[Path]:
    """組み立ての記録（PyInstaller の TOC）から、積んだファイルの元の場所を読む

    exe の隣に並ぶファイル（``COLLECT``）だけでは足りない 純 Python の包みは
    exe の中の書庫（``PYZ``）に入り、フォルダには現れない
    """
    collected = ast.literal_eval((record / "COLLECT-00.toc").read_text(encoding="utf-8"))[0]
    _, modules = ast.literal_eval((record / "PYZ-00.toc").read_text(encoding="utf-8"))
    sources: list[Path] = []
    for entry in [*collected, *modules]:
        source = entry[1]
        # Linux の組み立てが置くリンク（tools/build_linux.py）は、元の場所ではなく行き先が書いて
        # ある 指す物の方は別の行にあるので、ここでは数えない
        if entry[2] == "SYMLINK":
            continue
        # 名前空間の包みはファイルを持たず "-" で記録される 辿る物が無い
        if source and source != "-":
            sources.append(Path(source))
    return sources


def _key(path: Path) -> str:
    # 記録の綴りと dist-info の綴りで大文字小文字や区切りが揺れる 揃えないと同じ
    # ファイルを別物と見て、出どころが分からないと言って止まる
    # resolve は使わない 数千のファイルごとに実体を辿ると遅く、辿らなくても揃う
    return os.path.normcase(os.path.normpath(path.absolute()))


def _inside(path: Path, root: Path) -> bool:
    return _key(path).startswith(_key(root) + os.sep)


def distribution_owners() -> dict[str, importlib.metadata.Distribution]:
    """入っているファイル 1 つずつから、それを入れた包みを引く表"""
    owners: dict[str, importlib.metadata.Distribution] = {}
    for distribution in importlib.metadata.distributions():
        for file in distribution.files or ():
            owners[_key(Path(str(file.locate())))] = distribution
    return owners


def license_files(
    distribution: importlib.metadata.Distribution,
) -> tuple[list[tuple[str, Path]], list[str]]:
    """包みが dist-info に持っている使用許諾の写し（置く名前、元の場所）と、見つからない物

    名前は METADATA の ``License-File`` から引く PEP 639 以降は ``licenses`` の下、
    それより前は dist-info の直下に置かれる 書いていない古い包みは名前で拾う
    書いてあるのに無い物は 2 つ目に返す 1 つでも見つかれば良しとすると、写しの
    欠けた一式を黙って配る
    """
    inside: dict[PurePosixPath, Path] = {}
    for file in distribution.files or ():
        if len(file.parts) > 1 and file.parts[0].endswith(".dist-info"):
            inside[PurePosixPath(*file.parts[1:])] = Path(str(file.locate()))
    declared = distribution.metadata.get_all("License-File") or []
    found: list[tuple[str, Path]] = []
    missing: list[str] = []
    for name in declared:
        for candidate in (PurePosixPath("licenses", name), PurePosixPath(name)):
            if candidate in inside:
                found.append((name, inside[candidate]))
                break
        else:
            missing.append(name)
    if not declared:
        found = [
            (str(relative), path)
            for relative, path in inside.items()
            if relative.name.upper().startswith(("LICEN", "COPYING", "NOTICE"))
        ]
    return found, missing


def collect_licenses(
    bundle: Path,
    sources: Iterable[Path],
    own_roots: Sequence[Path],
    *,
    owners: Mapping[str, importlib.metadata.Distribution] | None = None,
    notices: str | None = None,
    python_license: Path | None = None,
    without_files: Collection[str] | None = None,
) -> list[str]:
    """積んだファイルの出どころの包みを数え、使用許諾の写しを ``licenses`` へ集める

    戻り値は配れない理由の一覧 空なら配ってよい 包みの名前を決め打ちの一覧で持つと、
    組み立てる機械に入っている包みが変わったとき（PyInstaller は入っていれば拾う）に
    写しの無い物を黙って配る そのため毎回、実際に積んだ物から数える

    ``own_roots`` は Sashimono 自身のファイルの置き場（ソースと組み立ての作業フォルダ）
    Python 本体のファイルは ``sys.base_prefix`` の下にあり、使用許諾はそこの
    ``LICENSE.txt`` を写す（置き場の違う Linux は ``python_license`` で渡す）
    """
    owners = distribution_owners() if owners is None else owners
    notices = NOTICES_SOURCE.read_text(encoding="utf-8") if notices is None else notices
    allowed = WITHOUT_LICENSE_FILES if without_files is None else without_files
    python_root = Path(sys.base_prefix)
    found: dict[str, importlib.metadata.Distribution] = {}
    problems: list[str] = []
    for source in sources:
        distribution = owners.get(_key(source))
        if distribution is not None:
            found.setdefault(distribution.metadata["Name"].lower(), distribution)
        elif not any(_inside(source, root) for root in (*own_roots, python_root)):
            # 開発機の PATH から拾った DLL などがここに来る どの使用許諾で配るのか
            # 決められない物は配らない
            problems.append(f"出どころの分からないファイルを積んでいる: {source}")
    for name in ALWAYS_BUNDLED:
        with contextlib.suppress(importlib.metadata.PackageNotFoundError):
            found.setdefault(name, importlib.metadata.distribution(name))

    listed = listed_versions(notices)
    target = bundle / LICENSES_DIR
    # 前の組み立ての写し（上げる前の版のフォルダ）を残すと、今は積んでいない版の
    # 写しまで zip に入る
    shutil.rmtree(target, ignore_errors=True)
    for key, distribution in sorted(found.items()):
        name = distribution.metadata["Name"]
        # 一覧に書いていない包みは、ソースの入手先も書いていない 版が違えば、書いてある
        # 使用許諾も違うかもしれない どちらも一覧を直してから配る
        version = listed.get(canonical_name(name))
        if version is None:
            problems.append(f"{name} が {NOTICES_SOURCE.name} の一覧に無い")
        elif version != distribution.version:
            problems.append(
                f"{name} は {distribution.version} を積んでいるが、"
                f"{NOTICES_SOURCE.name} の一覧は {version}"
            )
        files, missing = license_files(distribution)
        if not files and key not in allowed:
            problems.append(f"{name} {distribution.version} の使用許諾の写しが見つからない")
        problems += [
            f"{name} {distribution.version} が書いている使用許諾の写しが無い: {relative}"
            for relative in missing
        ]
        folder = target / f"{name}-{distribution.version}"
        for relative, path in files:
            destination = folder / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, destination)

    python_license = python_root / "LICENSE.txt" if python_license is None else python_license
    if python_license.exists():
        (target / "Python").mkdir(parents=True, exist_ok=True)
        shutil.copyfile(python_license, target / "Python" / "LICENSE.txt")
    else:
        problems.append(f"Python 本体の使用許諾が無い: {python_license}")
    return problems


def missing_notices(home: Path) -> list[str]:
    """展開した zip に、使用許諾の一覧と全文がそろっているか

    GPL の部品を積んで配る以上、使用許諾の全文を一緒に渡さなければならない
    組み立ての途中の段を飛ばしても zip は作れてしまうので、配る物の側で確かめる
    """
    expected = [
        "LICENSE.txt",
        NOTICES_NAME,
        f"{LICENSES_DIR}/Python/LICENSE.txt",
        *(f"{LICENSES_DIR}/{name}" for name in repository_license_files()),
    ]
    return [name for name in expected if not (home / name).is_file()]


#: wheel の中の DLL と、その使用許諾の写しを置いたリポジトリの ``licenses`` のフォルダ
#: DLL の名前（版と、delvewheel が付ける印を外した物）で引く PyAV を上げて DLL が
#: 増えたり版が変わったりしたら、ここと写しと一覧を一緒に直す
NATIVE_LICENSES: dict[str, str] = {
    **dict.fromkeys(
        ("avcodec", "avdevice", "avfilter", "avformat", "avutil", "swresample", "swscale"),
        "ffmpeg-8.1.2",
    ),
    "libx264": "x264-b35605ac",
    "libx265": "x265-4.2",
    "libdav1d": "dav1d-1.5.3",
    "libmp3lame": "lame-3.100",
    "libopencore-amrnb": "opencore-amr-0.1.6",
    "libopencore-amrwb": "opencore-amr-0.1.6",
    "libopus": "opus-1.6.1",
    "libsvtav1enc": "SVT-AV1-4.1.0",
    "libvpx": "libvpx-1.16.0",
    "libwebp": "libwebp-1.6.0",
    "libwebpmux": "libwebp-1.6.0",
    "libsharpyuv": "libwebp-1.6.0",
    "libvpl": "libvpl-2.16.0",
    "libiconv": "libiconv-1.19",
    "zlib1": "zlib-1.3.2",
    "libgcc_s_seh": "gcc-16.1.0",
    "libstdc++": "gcc-16.1.0",
    "libwinpthread": "winpthreads-mingw-w64-14.0.0",
    # lupa の中の LuaJIT（Lua 5.x の分は lupa 自身の写しにある）
    "luajit20": "LuaJIT-2.0-e4c7d8b3",
    "luajit21": "LuaJIT-2.1-18b087cd",
}

#: 写しを見張る DLL の置き場（``_internal`` からの相対） どれも wheel が写しを持たない
NATIVE_FOLDERS = ("av.libs", "lupa")


def native_base_name(filename: str) -> str:
    """``libx264-165-f3a9....dll`` → ``libx264`` 版の番号と delvewheel の印を外す"""
    stem = filename.lower().split(".", 1)[0]
    stem = re.sub(r"-[0-9a-f]{32}$", "", stem)
    return re.sub(r"(-\d+)+$", "", stem)


def native_license_problems(internal: Path) -> list[str]:
    """wheel の中の DLL に、リポジトリに置いた使用許諾の写しが対応しているか

    DLL の使用許諾は wheel が持っていないので、dist-info から集めても入らない
    表に無い DLL が増えていたら止める 黙って通すと、写しの無い部品を配る
    """
    problems = []
    for folder in NATIVE_FOLDERS:
        for path in sorted((internal / folder).glob("*")):
            if path.suffix.lower() not in (".dll", ".pyd"):
                continue
            base = native_base_name(path.name)
            if folder == "lupa" and not base.startswith("luajit"):
                continue
            copy = NATIVE_LICENSES.get(base)
            if copy is None:
                problems.append(f"{folder}/{path.name} の使用許諾の写しが決まっていない")
            elif not (ROOT / LICENSES_DIR / copy).is_dir():
                problems.append(f"{folder}/{path.name} の写し licenses/{copy} が無い")
    return problems


#: 組み立ての記録に載らないが、zip に入れてよい物（:func:`assemble` と
#: :func:`collect_licenses` が置く物）
ASSEMBLED = ("README.txt", "LICENSE.txt", NOTICES_NAME)
#: 積んだファイルごとの出どころ（:func:`bundle_record`） 部品の一覧（tools/sbom.py #517）が読む
BUNDLED_FILES_NAME = "bundled-files.json"
#: 使用許諾ではないが :func:`assemble` が置く物（使用許諾の照合には混ぜない）
ASSEMBLED_INFO = (BUILD_INFO_NAME, BUNDLED_SCRIPT, BUNDLED_FILES_NAME)
ASSEMBLED_FOLDERS = (PORTABLE_SCRIPTS_DIR, LICENSES_DIR)


#: :func:`bundle_record` の出どころの名前 包みは配布名（PEP 503 でそろえた物）で書く
OWNER_OWN = "sashimono"
OWNER_BUILD = "build"
OWNER_PYTHON = "python"
OWNER_UNKNOWN = "unknown"


def bundle_record(
    bundle: Path,
    record: Path,
    *,
    owners: Mapping[str, importlib.metadata.Distribution] | None = None,
    executables: Sequence[str] = EXECUTABLES,
) -> dict[str, object]:
    """積んだファイル 1 つずつの出どころと、積んだ包みの版（部品の一覧の元 #517）

    部品の一覧を zip の中身から推して作ると、フォルダの名前や拡張子の当てはめに漏れが出る
    （PR #548 のレビューで 3 度続いた） 出どころは組み立ての記録（PyInstaller の TOC）と
    包みのファイルの表で、組み立てるときにだけ正しく分かる ここで書いて zip に入れ、一覧は
    これを読む 出どころの分からないファイルは :func:`collect_licenses` が先に止める
    外した Qt の部品のように、記録にあってもフォルダに無い物は書かない
    """
    owners = distribution_owners() if owners is None else owners
    collected = ast.literal_eval((record / "COLLECT-00.toc").read_text(encoding="utf-8"))[0]
    python_root = Path(sys.base_prefix)
    files: dict[str, str] = {}
    packages: dict[str, dict[str, str]] = {}
    for entry in collected:
        if entry[2] == "SYMLINK":  # Linux の組み立てだけ 指す物の方の行で数える
            continue
        inner = PureWindowsPath(entry[0]).as_posix()
        placed = inner if inner in executables else f"_internal/{inner}"
        if not (bundle / placed).is_file():
            continue
        source = Path(entry[1])
        distribution = owners.get(_key(source))
        if distribution is not None:
            name = distribution.metadata["Name"]
            key = canonical_name(name)
            packages[key] = {"name": name, "version": distribution.version}
            files[placed] = key
        elif _inside(source, ROOT / "src"):
            files[placed] = OWNER_OWN
        elif _inside(source, record):
            files[placed] = OWNER_BUILD
        elif _inside(source, python_root):
            files[placed] = OWNER_PYTHON
        else:
            files[placed] = OWNER_UNKNOWN
    # 包みは :func:`collect_licenses` と同じ数え方にする（exe の中の書庫 PYZ に入った純 Python の
    # 包みと、外した Qt の部品の包みも数える） 数え方が違うと、写しのフォルダと記録の包みが食い違う
    for source in bundled_sources(record):
        distribution = owners.get(_key(source))
        if distribution is not None:
            name = distribution.metadata["Name"]
            packages[canonical_name(name)] = {"name": name, "version": distribution.version}
    # 起動部（Sashimono.exe と Sashimono-cli.exe）は作業フォルダから来るので、ファイルを辿っても
    # 包みに行き着かない
    for name in ALWAYS_BUNDLED:
        with contextlib.suppress(importlib.metadata.PackageNotFoundError):
            distribution = importlib.metadata.distribution(name)
            packages[canonical_name(name)] = {
                "name": distribution.metadata["Name"],
                "version": distribution.version,
            }
    return {"packages": dict(sorted(packages.items())), "files": dict(sorted(files.items()))}


def write_bundle_record(bundle: Path, data: Mapping[str, object]) -> Path:
    path = bundle / BUNDLED_FILES_NAME
    path.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    return path


def untracked_files(bundle: Path, record: Path) -> list[str]:
    """組み立てたフォルダにあるのに、組み立ての記録に無いファイル

    ``--skip-build`` で前の組み立てを使うと、手で足した DLL や前の組み立ての残りが
    フォルダに混ざっていても zip に入る 記録に無い物は出どころを辿れず、使用許諾を
    そろえられない
    """
    collected = ast.literal_eval((record / "COLLECT-00.toc").read_text(encoding="utf-8"))[0]
    # 記録の置き先は exe（窓のアプリと端末用）だけがフォルダの直下で、ほかは ``_internal`` の下
    known = {
        PurePosixPath(PureWindowsPath(entry[0]).as_posix()).as_posix().lower()
        for entry in collected
    }
    found = []
    for path in sorted(bundle.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(bundle)
        if (
            relative.parts[0] in ASSEMBLED_FOLDERS
            or relative.as_posix() in ASSEMBLED + ASSEMBLED_INFO
        ):
            continue
        inner = (
            PurePosixPath(*relative.parts[1:]).as_posix()
            if relative.parts[0] == "_internal"
            else relative.as_posix()
        )
        if inner.lower() not in known:
            found.append(relative.as_posix())
    return found


def notice_digests(bundle: Path) -> dict[str, str]:
    """zip に入れる使用許諾の一覧・写しと、その sha256（``Sashimono`` からの相対）

    zip から確かめる段で、全部そろっていて中身も同じかを見る 名前だけ見ると、
    途中で消えた写しや壊れた写しに気付けない
    """
    paths = [bundle / name for name in ASSEMBLED if (bundle / name).is_file()]
    paths += [path for path in (bundle / LICENSES_DIR).rglob("*") if path.is_file()]
    return {
        path.relative_to(bundle).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(paths)
    }


def changed_notices(home: Path, expected: Mapping[str, str]) -> list[str]:
    """展開した zip の使用許諾が、組み立てたときの物と違う・無い物"""
    changed = []
    for relative, digest in expected.items():
        path = home / relative
        if not path.is_file():
            changed.append(f"無い: {relative}")
        elif hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            changed.append(f"中身が違う: {relative}")
    return changed


def make_zip(bundle: Path, target: Path) -> Path:
    """フォルダごと zip にする 展開すると ``Sashimono\\`` が 1 つできる形

    中身をばらで入れると、展開した場所に部品が散らばる
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    # 前の組み立ての zip を先に消す 残したまま今回が途中で落ちると、
    # 前の物が今回の版の名前で残り、新しい物と取り違えて配ることになる
    # （消しても組み立て直せば戻る） 開いたままで消せなければ、ここで止まる
    target.unlink(missing_ok=True)
    temporary = target.with_name(target.name + ".writing")
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            # 入れ方の説明は一番上に置く 展開したフォルダの外なので、自動更新は読まない
            # （update/package.py の extract_package は exe のあるフォルダだけを選ぶ）
            archive.writestr(INSTALL_NOTE_NAME, INSTALL_NOTE_TEXT.encode("utf-8"))
            for path in sorted(bundle.rglob("*")):
                if path.is_file():
                    archive.write(path, Path(APP_NAME) / path.relative_to(bundle))
        # 途中で止まった zip を完成品と取り違えないよう、書き終えてから名前を付ける
        # 名前を付ける所も後始末の中に入れる 前の zip を開いたままだと Windows は
        # 置き換えを断り、書き終えた 100 MB がそのまま残る
        temporary.replace(target)
    except BaseException:
        # 書きかけも残さない 名前が違うので完成品とは取り違えないが、
        # 100 MB ずつ溜まるうえ、手で配るときに紛れる
        temporary.unlink(missing_ok=True)
        raise
    return target


def minimal_environment(environ: Mapping[str, str]) -> dict[str, str]:
    """確かめるときの環境変数 Windows が動くのに要る分だけ残す

    開発機の ``PATH`` には Python や FFmpeg が載っている 残したまま確かめると、
    zip に積み忘れた DLL をそちらから拾って通ってしまう
    """
    keep = (
        "SYSTEMROOT",
        "WINDIR",
        "TEMP",
        "TMP",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "HOMEDRIVE",
        "HOMEPATH",
        "USERNAME",
        "COMPUTERNAME",
        # 素の Windows の利用者なら誰でも持っている変数 中身は Windows の物で開発の道具を
        # 指さない 外すと PowerShell 5.1 の起動が遅くなり（CI で 22 秒が 34 秒）、
        # 使う人の機械では起きない遅さで入れ替え係の確かめが落ちる（Issue #33）
        "ALLUSERSPROFILE",
        "PUBLIC",
        "COMSPEC",
        "PATHEXT",
        "OS",
        "NUMBER_OF_PROCESSORS",
        "PROCESSOR_ARCHITECTURE",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "PROGRAMW6432",
        "COMMONPROGRAMFILES",
        "COMMONPROGRAMFILES(X86)",
        "COMMONPROGRAMW6432",
    )
    upper = {key.upper(): value for key, value in environ.items()}
    minimal = {key: upper[key] for key in keep if key in upper}
    system_root = minimal.get("SYSTEMROOT", r"C:\Windows")
    minimal["PATH"] = os.pathsep.join(
        [
            str(Path(system_root) / "System32"),
            system_root,
            str(Path(system_root) / "System32" / "Wbem"),
        ]
    )
    return minimal


#: zip から確かめるときに置き場へ置く見本 読まれた本数で確かめる
SAMPLE_SCRIPT_NAME = "確かめる用.anm2"
SAMPLE_SCRIPT = """--track@amount:量,0,100,50
obj.ox = amount
"""

#: pip で入れてみる小さな包み ネットにつながずに入れられるよう、ここで作る
SAMPLE_PACKAGE = "sashimono_check_sample"


def write_sample_wheel(folder: Path) -> Path:
    """中身が 1 行だけの wheel を作る

    導入ボタンと同じ ``--target`` の入れ方を、ネットにつながずに通すため
    PyPI から落とすと、確かめるたびに外へ取りに行くことになる
    """
    name = f"{SAMPLE_PACKAGE}-0.1-py3-none-any.whl"
    info = f"{SAMPLE_PACKAGE}-0.1.dist-info"
    files = {
        f"{SAMPLE_PACKAGE}/__init__.py": "VALUE = 1\n",
        f"{info}/METADATA": f"Metadata-Version: 2.1\nName: {SAMPLE_PACKAGE}\nVersion: 0.1\n",
        f"{info}/WHEEL": "Wheel-Version: 1.0\nGenerator: sashimono\nRoot-Is-Purelib: true\n"
        "Tag: py3-none-any\n",
    }
    record = "".join(f"{path},,\n" for path in files) + f"{info}/RECORD,,\n"
    target = folder / name
    with zipfile.ZipFile(target, "w") as wheel:
        for path, text in files.items():
            wheel.writestr(path, text)
        wheel.writestr(f"{info}/RECORD", record)
    return target


def _run(
    executable: Path, arguments: list[str], folder: str, *, timeout: float = 600
) -> subprocess.CompletedProcess[str]:
    """展開した exe を走らせる

    渡すのは、この道具が展開した exe の場所と、この道具の中で決めた引数だけ
    外から来た文字列は混ざらず、shell も通さない（引数は並びのまま渡す）
    """
    # 監査済み 引数の出どころは上のとおりで、外から来た文字列は混ざらない
    return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        [str(executable), *arguments],
        cwd=folder,
        env=minimal_environment(os.environ),
        capture_output=True,
        text=True,
        # exe はこの機械の既定の文字コード（日本語の Windows なら cp932）で書く
        # 配布版は ``PYTHONIOENCODING`` を見ない（PyInstaller が環境変数から
        # 切り離している 実際に渡して確かめた）ので、読む側を合わせる
        # 使う人がコマンドで結果を見るときも、この既定の文字コードで正しく出る
        # getpreferredencoding は使わない この道具を UTF-8 モード（PYTHONUTF8=1）で
        # 動かすと UTF-8 を返し、exe の書いた cp932 を読み違える
        encoding=locale.getencoding(),
        errors="replace",
        timeout=timeout,
        check=False,
    )


def smoke_test(archive: Path, notices: Mapping[str, str]) -> int:
    """zip を別の場所へ展開し、中の exe で確かめる

    ``notices`` は組み立てたときの使用許諾の一覧と写しの sha256（:func:`notice_digests`）

    1. 自己診断（描く・書き出す・Lua・pip の有無）
    2. exe の隣の置き場へ見本を置き、**読まれた**こと
    3. exe に pip を走らせ、導入ボタンと同じ入れ方で**実際に入る**こと
    4. 後から入れる部品（AI 連携・字幕起こし）を exe の pip で入れ、exe の中で import できること
       **ネットにつなぐ**（:func:`runtime_import_failures`）
    """
    with tempfile.TemporaryDirectory(prefix="sashimono-zip-check-") as folder:
        with zipfile.ZipFile(archive) as opened:
            opened.extractall(folder)
        home = Path(folder) / APP_NAME
        executable = home / f"{APP_NAME}.exe"
        print(f"展開した先で確かめる: {executable}")

        (home / PORTABLE_SCRIPTS_DIR / SAMPLE_SCRIPT_NAME).write_text(
            SAMPLE_SCRIPT, encoding="utf-8"
        )
        checked = _run(executable, [SELF_CHECK_FLAG], folder)
        print(checked.stdout.rstrip())
        if checked.stderr.strip():
            print(checked.stderr.rstrip())
        failures = [] if checked.returncode == 0 else ["自己診断"]
        failures += install_note_failures(Path(folder))
        failures += [f"使用許諾が入っていない: {name}" for name in missing_notices(home)]
        failures += [f"使用許諾の写しが{change}" for change in changed_notices(home, notices)]

        beside = f"{home / PORTABLE_SCRIPTS_DIR}（1 本）"
        if beside not in checked.stdout:
            failures.append("exe の隣の置き場に置いたスクリプトが読まれていない")
        failures += update_failures(home, checked.stdout)
        failures += cli_failures(home, folder)

        failures += runtime_import_failures(executable, folder)
        failures += mcp_failures(executable, folder)

        wheel = write_sample_wheel(Path(folder))
        target = Path(folder) / "runtime"
        installed = _run(
            executable,
            ["-m", "pip", "install", "--no-index", "--target", str(target), str(wheel)],
            folder,
        )
        # 終了コードも見る ファイルを置いたあとで落ちた pip を「入った」と数えない
        if installed.returncode == 0 and (target / SAMPLE_PACKAGE / "__init__.py").exists():
            print(f"[ok] exe の pip で入れられた: {target}")
        else:
            print(installed.stdout.rstrip())
            print(installed.stderr.rstrip())
            failures.append("exe の pip で入れられない（導入ボタンが動かない）")

        for failure in failures:
            print(f"[NG] {failure}")
        return 1 if failures else 0


#: 外の AI が ``--mcp`` へ最初に送る 1 行（#559）
MCP_INITIALIZE = (
    json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        }
    )
    + "\n"
)


def mcp_failures(
    executable: Path,
    folder: str,
    run: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
) -> list[str]:
    """配る exe の ``--mcp`` が、パイプで渡した標準入出力で MCP に答えるか（#559）

    配る exe は窓のアプリ（``--windowed``）として組むので、標準入出力が使えるかは組んだ exe で
    しか確かめられない 素の Python で走らせる試験は、この条件を通らない アプリは起動していない
    ので、初期化はアプリへ届かない訳（-32002）で答えれば、標準入出力は使えている
    """
    # 監査済み 渡すのはこの道具が展開した exe と、この道具の中で決めた引数と 1 行だけ
    answered = run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        [str(executable), MCP_FLAG],
        cwd=folder,
        env=minimal_environment(os.environ),
        input=MCP_INITIALIZE.encode("utf-8"),
        capture_output=True,
        timeout=120,
        check=False,
    )
    lines = answered.stdout.decode("utf-8", "replace").splitlines()
    try:
        reply = json.loads(lines[0]) if lines else None
    except ValueError:
        reply = None
    if isinstance(reply, dict) and reply.get("id") == 1 and ("result" in reply or "error" in reply):
        print(f"[ok] exe の {MCP_FLAG} が標準入出力で答えた（終了コード {answered.returncode}）")
        return []
    print(answered.stdout.decode("utf-8", "replace").rstrip())
    print(answered.stderr.decode(locale.getencoding(), "replace").rstrip())
    return [f"exe の {MCP_FLAG} が標準入出力で答えない（外の AI から繋げない）"]


def install_note_failures(unpacked: Path) -> list[str]:
    """展開した zip の一番上に、入れ方の説明がこの版の中身で入っているか

    無いと、exe だけを取り出して起動できない人に、zip を開いた所で注意が届かない（#485）
    """
    note = unpacked / INSTALL_NOTE_NAME
    if not note.is_file():
        return [f"zip の一番上に {INSTALL_NOTE_NAME} が無い"]
    if note.read_text(encoding="utf-8") != INSTALL_NOTE_TEXT:
        return [f"zip の一番上の {INSTALL_NOTE_NAME} の中身が違う"]
    return []


def update_failures(home: Path, self_check_output: str) -> list[str]:
    """展開した zip で、自動更新の部品が動くか ネットワークへは出ない

    - 自己診断の「自動更新」の項目が通った（使い捨ての鍵と見本のリリースで、署名・照合・
      展開・PowerShell の入れ替えまでを配布版の exe の中で通す）
    - zip に版と Python の書き付けが入っていて、この版と同じ 無いと、配った版がこの zip を
      新しい版として受け取れない（展開した物を確かめる所で止まる）
    - 入れ替え係の台本が書き付けの言う場所にあり、この版の台本と同じ 無いと、1 つ前の版は
      自分の台本で入れ替え、台本の直しが効かない
    """
    failures = []
    if f"[ok] {UPDATE_CHECK_NAME}:" not in self_check_output:
        failures.append("自動更新の部品が配布版の中で動かない（自己診断の項目が通らない）")
    try:
        written = json.loads((home / BUILD_INFO_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        written = None
    expected = {
        "version": __version__,
        "python_abi": python_abi(),
        "swap_contract": SWAP_CONTRACT,
        "swap_script": BUNDLED_SCRIPT,
    }
    if written != expected:
        failures.append(f"{BUILD_INFO_NAME} が無いか違う（{written} / {expected}）")
    try:
        script = (home / BUNDLED_SCRIPT).read_text(encoding="utf-8-sig")
    except OSError:
        script = None
    if script != HELPER_SCRIPT:
        failures.append(f"入れ替え係の台本（{BUNDLED_SCRIPT}）が無いか、この版の物と違う")
    return failures


#: PE の頭の Subsystem の値 窓のアプリ（WINDOWS_GUI）とコンソールのアプリ（WINDOWS_CUI）
GUI_SUBSYSTEM = 2
CONSOLE_SUBSYSTEM = 3


def pe_subsystem(data: bytes) -> int:
    """exe の頭（PE の optional header）の Subsystem 端末が終わりを待つかはこれで決まる

    窓のアプリ（2）は端末が待たずに戻り、標準出力も端末へ届かない コンソールのアプリ（3）は待つ
    """
    offset = int.from_bytes(data[0x3C:0x40], "little")
    if data[offset : offset + 4] != b"PE\0\0":
        raise ValueError("PE の印が無い")
    # 署名（4）と COFF の頭（20）の後が optional header で、Subsystem はその 68 バイト目
    start = offset + 24 + 68
    return int.from_bytes(data[start : start + 2], "little")


#: 端末用の exe で確かめるコマンド（引数・終了コード・status） 作る・読む・上書きを断る
_CLI_STEPS = (
    ("new", 0, "ok"),
    ("info", 0, "ok"),
    ("new", 3, "refused"),
)


def cli_failures(home: Path, folder: str) -> list[str]:
    """展開した zip の端末用の exe が、コンソールのアプリとして作品を作って読めるか

    窓のアプリのまま組んでしまうと、端末から打っても待たずに戻り、結果も終了コードも受け取れない
    結果の JSON は UTF-8 で読む（CLI は端末の文字コードに任せず UTF-8 で書く）
    """
    failures: list[str] = []
    cli = home / f"{CLI_EXECUTABLE}.exe"
    for path, expected in ((cli, CONSOLE_SUBSYSTEM), (home / f"{APP_NAME}.exe", GUI_SUBSYSTEM)):
        try:
            found = pe_subsystem(path.read_bytes()[:4096])
        except (OSError, ValueError) as exc:
            failures.append(f"{path.name} の頭を読めない: {exc}")
            continue
        if found != expected:
            failures.append(f"{path.name} の Subsystem が {found}（{expected} のはず）")
    if failures:
        return failures
    project = Path(folder) / "端末 確かめ" / "作品.sme"
    project.parent.mkdir(parents=True, exist_ok=True)
    for command, code, status in _CLI_STEPS:
        # 監査済み 引数は展開した exe の場所と、この道具の中で決めた物だけ shell も通さない
        result = (
            subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                [str(cli), command, str(project)],
                cwd=folder,
                env=minimal_environment(os.environ),
                capture_output=True,
                timeout=300,
                check=False,
            )
        )
        try:
            answer = json.loads(result.stdout.decode("utf-8"))
        except ValueError:
            answer = None
        if (
            result.returncode != code
            or not isinstance(answer, dict)
            or answer.get("status") != status
        ):
            print(result.stdout.decode("utf-8", errors="replace").rstrip())
            print(result.stderr.decode("utf-8", errors="replace").rstrip())
            failures.append(
                f"端末用の exe の {command} が終了コード {result.returncode}"
                f"（{code} と status {status} のはず）"
            )
    if not failures:
        print(f"[ok] 端末用の exe で作品を作って読めた: {cli}")
    return failures


def runtime_import_failures(executable: Path, folder: str) -> list[str]:
    """後から入れる部品を、使う人と同じ道で入れて読む **ネットにつなぐ**

    入れ方と読み方は exe 自身が持つ（``--add-on-check`` :mod:`sashimono.addon_check`）
    導入ボタンと同じ引数と走らせ方（exe の中の pip 子は起こさない）で一時の導入先へ入れ、
    起動のときと同じ読み方で import する CI の確かめ（tools/check_clean_machine.ps1）も同じ口を使う

    前は開発の .venv の置き場を足して読んでいた 開発の .venv は pip の ``--target`` とは
    並びが違い（pywin32 の DLL の置き場など）、そこに入っている物で組んだ zip は、
    CI で組んだ zip と中身まで違った 0.1.0 では手元の zip で通り、配った zip では AI 連携が
    読めなかった 本物の道で入れれば、使う人の手元で落ちる物はここでも落ちる

    落とした物は pip の控え（%LOCALAPPDATA%\\pip\\Cache）に残るので、2 回目からはほとんど
    落とさない
    """
    target = Path(folder) / "add-ons"
    # exe の側は段（機能ごとの pip と読む所）を 1 つずつ待つ その全部と、exe の起動の分を待つ
    # 先に待ちきれずに止めると、exe が書くはずの [NG] の行が残らない
    children = len(ADD_ON_PACKS) + 1
    result = _run(
        executable,
        [ADD_ON_CHECK_FLAG, str(target)],
        folder,
        timeout=children * INSTALL_TIMEOUT + 600,
    )
    if result.returncode == 0:
        # pip の進み具合は長いので、通ったときは結果の行だけを出す
        print("\n".join(line for line in result.stdout.splitlines() if line.startswith("[")))
        return []
    print(result.stdout.rstrip())
    if result.stderr.strip():
        print(result.stderr.rstrip())
    return [
        "後から入れる部品を exe の pip で入れて読めない（導入ボタンを押した人と同じ所で落ちる）"
    ]


def package(bundle: Path, target: Path, *, check: bool = True) -> int:
    """組み立てたフォルダを zip にし、zip から確かめる 戻り値は終了コード"""
    assemble(bundle)
    notices = notice_digests(bundle)
    archive = make_zip(bundle, target)
    print(f"できた: {archive}（{_size(archive)} 展開すると {_size(bundle)}）")
    if not check:
        return 0
    try:
        result = smoke_test(archive, notices)
    except BaseException:
        # 確かめる途中で落ちた（展開できない・exe が返ってこない）ときも同じ
        # 確かめ終えていない zip を完成品の名前で残さない
        archive.unlink(missing_ok=True)
        raise
    if result != 0:
        # 確かめて落ちた zip は残さない **dist に zip がある＝確かめ済み** に
        # そろえる 残すと、動かない物を完成品と取り違えて配る 中身を調べたい
        # ときは、組み立てたフォルダがそのまま残っている
        archive.unlink(missing_ok=True)
        print(f"確かめて落ちたので {archive.name} を消した（{bundle} は残してある）")
    return result


def _size(path: Path) -> str:
    total = (
        path.stat().st_size
        if path.is_file()
        else sum(item.stat().st_size for item in path.rglob("*") if item.is_file())
    )
    return f"{total / (1024 * 1024):.0f} MB"


#: 配る物を組み立てる Python の版の下限（#410） 配る zip には組み立てた Python がそのまま入り、
#: 使う人の手元の ssl・zipfile・urllib はこの版の物になる 0.2.2 は 3.14.8 の脆弱性の修正が出た後に
#: 3.14.7 で組まれていた（setup-python が実行機に先に入っていた版を選んだ）
#: Python のセキュリティリリースが出たら上げる
#: 手順は docs/development.md の「組み立てる Python の版」
#: 組み立て（:func:`main`）とリリースの確かめ（tools/release.py）の両方がここを見る
MINIMUM_PYTHON = (3, 14, 9)

#: Windows の版情報（VS_VERSIONINFO）の名前と、固定の欄（VS_FIXEDFILEINFO）の頭の印
#: python3XX.dll の版は文字の欄にもあるが、言語ごとの表を辿らずに読める固定の欄を使う
_VERSION_INFO_KEY = "VS_VERSION_INFO\0".encode("utf-16-le")
_FIXED_FILE_INFO_SIGNATURE = (0xFEEF04BD).to_bytes(4, "little")

#: 組み立てたフォルダと zip の中の Python 本体の DLL（python3.dll は除く 版は同じだが、
#: 名前に版の数字が無いので、どちらが本体かを取り違えないよう本体だけを見る）
_PYTHON_DLL = re.compile(r"python3\d+\.dll", re.IGNORECASE)


def running_python() -> tuple[int, int, int]:
    """この道具を走らせている Python の版 組み立てはこの Python を zip へ積む"""
    return (sys.version_info.major, sys.version_info.minor, sys.version_info.micro)


def version_text(version: Sequence[int]) -> str:
    return ".".join(str(part) for part in version)


def dll_python_version(data: bytes) -> tuple[int, int, int] | None:
    """python3XX.dll の中身から Python の版（3 つの数）を読む 読めなければ None

    固定の欄の 3 つ目は ``micro * 1000 + 段階 * 10 + 番号`` で書かれる（CPython の
    PC/python_ver_rc.h 正式版の 3.14.7 は 7150） 1000 で割れば micro が出る
    開発機にある python314.dll（3.14.6 → 6150）と配った zip の物（3.14.7 → 7150）で確かめた
    """
    start = data.find(_VERSION_INFO_KEY)
    while start >= 0:
        end = start + len(_VERSION_INFO_KEY)
        # 名前の後は 4 バイト境界まで詰め物が入る 印はその直後なので、少し先まで探す
        found = data.find(_FIXED_FILE_INFO_SIGNATURE, end, end + 8)
        if found >= 0 and len(data) >= found + 16:
            high = int.from_bytes(data[found + 8 : found + 12], "little")
            low = int.from_bytes(data[found + 12 : found + 16], "little")
            return (high >> 16, high & 0xFFFF, (low >> 16) // 1000)
        start = data.find(_VERSION_INFO_KEY, end)
    return None


def bundled_python_version(internal: Path) -> tuple[int, int, int] | None:
    """組み立てたフォルダ（``_internal``）に入った Python の版 本体の DLL が無ければ None"""
    for path in sorted(internal.glob("python3*.dll")):
        if _PYTHON_DLL.fullmatch(path.name):
            return dll_python_version(path.read_bytes())
    return None


def zip_python_version(archive: Path) -> tuple[int, int, int] | None:
    """配る zip に入った Python の版 本体の DLL が無ければ None

    zip の中の DLL を読む 組み立てた機械の Python ではなく、使う人の手元へ届く物を見る
    """
    with zipfile.ZipFile(archive) as opened:
        for name in sorted(opened.namelist()):
            parts = PurePosixPath(name).parts
            if len(parts) >= 2 and parts[-2] == "_internal" and _PYTHON_DLL.fullmatch(parts[-1]):
                return dll_python_version(opened.read(name))
    return None


def python_problem(
    found: Sequence[int] | None, where: str, minimum: Sequence[int] = MINIMUM_PYTHON
) -> str | None:
    """組み立てに使う Python が下限より古い・版が読めないときの文言 足りていれば None

    版が読めないときも止める 読めないのを通すと、DLL の名前や形が変わった日から黙って
    確かめなくなる
    """
    if found is None:
        return f"{where} の版が読めない（_internal の python3XX.dll が無いか形が違う）"
    if tuple(found) < tuple(minimum):
        return (
            f"{where} {version_text(found)} は下限 {version_text(minimum)} より古い"
            " 脆弱性の修正が入っていない Python で配る物を組まない"
            "（CI なら setup-python の check-latest を見る 手元なら Python を上げて"
            " .venv を作り直す 下限は tools/build_package.py の MINIMUM_PYTHON）"
        )
    return None


def main(argv: list[str] | None = None, *, dist: Path | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-build", action="store_true", help="組み立て済みを使う")
    parser.add_argument(
        "--skip-check",
        action="store_true",
        help="zip からの確認を省く（できた zip は確かめていない物になる）",
    )
    args = parser.parse_args(argv)

    work = ROOT / "build" / "pyinstaller"
    dist = dist if dist is not None else ROOT / "dist"
    bundle = dist / APP_NAME
    target = dist / f"{ARCHIVE_PREFIX}-{__version__}-windows-x64.zip"

    # **組み立てる前に**前の zip を消す 組み立て（PyInstaller）で落ちると
    # zip を作る所まで進まないので、そこで消していては前の物が残り、
    # 今回の完成品に見えてしまう
    target.unlink(missing_ok=True)

    if not args.skip_build:
        # 組み立てに 10 分ほど掛かるので、古い Python なら組む前に止める 手元の開発（verify）は
        # ここを通らないので、開発機の Python が古くても試験は走る
        problem = python_problem(running_python(), "組み立てに使う Python")
        if problem:
            print(f"[NG] {problem}")
            return 1
        import PyInstaller.__main__

        # Rust の部品を、配る設定（--release）で今の crate から組んでから積む 前に組んだ物を
        # 黙って積むと、直した Rust が配る zip に入らない 変わっていなければ組まない
        try:
            build_native.build()
        except build_native.NativeBuildError as exc:
            print(f"[NG] {exc}")
            return 1
        write_version_file(work)
        spec = write_spec(work, pyinstaller_arguments(work, dist))
        with _without_developer_path():
            PyInstaller.__main__.run(build_arguments(spec, work, dist))
    for name in EXECUTABLES:
        if not (bundle / name).exists():
            print(f"{bundle} に {name} が無い 組み立てに失敗している")
            return 1
    # --skip-build では前に組んだ物を zip にするので、積んだ DLL の版でも見る 前に古い
    # Python で組んだ物を、今の Python が新しいからといって通さない
    problem = python_problem(bundled_python_version(bundle / "_internal"), "組み立てた物の Python")
    if problem:
        print(f"[NG] {problem}")
        return 1

    drop_unused_qt(bundle)
    dangling = dangling_imports(bundle / "_internal", UNUSED_QT_PARTS)
    if dangling:
        # 外した DLL を読む物が残っていると、それを使った時点で落ちる 外した判断が誤り
        for user, name in dangling:
            print(f"[NG] 外した {name} を {user} が読む")
        return 1

    record = work / APP_NAME
    try:
        sources = bundled_sources(record)
        untracked = untracked_files(bundle, record)
    except FileNotFoundError:
        # 記録が無いと、何を積んだかを数えられず使用許諾をそろえられない
        print(f"{record} に組み立ての記録が無い --skip-build を外して組み立て直す")
        return 1
    problems = [f"組み立ての記録に無いファイルがある: {name}" for name in untracked]
    problems += [
        f"後から入れる部品が使う標準ライブラリが無い: {name}" for name in missing_stdlib(record)
    ]
    problems += native_license_problems(bundle / "_internal")
    problems += native_extension_problems(bundle / "_internal")
    problems += collect_licenses(bundle, sources, (ROOT / "src", record))
    if problems:
        for problem in problems:
            print(f"[NG] {problem}")
        return 1

    write_bundle_record(bundle, bundle_record(bundle, record))
    return package(bundle, target, check=not args.skip_check)


#: 積まない Qt の部品（``_internal`` からの相対の綴り）と、外してよいと言える理由
#: PyInstaller の PySide6 の差し込みはプラグインをまとめて積み、プラグインが読む DLL も
#: 付いてくる どの DLL を誰が読むかは、組み立てた zip の DLL の import 表で確かめた
#: 外した物を読む物が残っていないかは、組み立てのたびに :func:`dangling_imports` が見る
UNUSED_QT_PARTS: dict[str, str] = {
    "PySide6/plugins/imageformats/qpdf.dll": (
        "PDF を絵として読むプラグイン Sashimono は PDF を素材にしない"
        "（読み込める拡張子にも、読み込みの窓の絞り込みにも無い）"
    ),
    "PySide6/Qt6Pdf.dll": "qpdf.dll だけが読む",
    "PySide6/plugins/platforminputcontexts/qtvirtualkeyboardplugin.dll": (
        "画面に出す仮想キーボード 環境変数 QT_IM_MODULE で選んだときだけ読まれ、"
        "Sashimono は選ばない（日本語の入力は Windows の IME が受ける）"
    ),
    "PySide6/Qt6VirtualKeyboard.dll": "仮想キーボードのプラグインだけが読む",
    "PySide6/Qt6Quick.dll": "仮想キーボードだけが読む（QML の画面部品）",
    "PySide6/Qt6Qml.dll": "仮想キーボードと Qt6Quick だけが読む",
    "PySide6/Qt6QmlMeta.dll": "Qt6Quick だけが読む",
    "PySide6/Qt6QmlModels.dll": "Qt6Quick と Qt6QmlMeta だけが読む",
    "PySide6/Qt6QmlWorkerScript.dll": "Qt6QmlMeta だけが読む",
    "PySide6/opengl32sw.dll": (
        "Qt が GPU の無い機械で使うソフトウェアの GL（Mesa llvmpipe 20 MB） Sashimono の"
        "描画には使えない 取れるのは OpenGL 3.0 までで、描画に要る 4.1 に届かない うえに、"
        "描く関数は PyOpenGL が Windows の opengl32.dll から引くので、Qt がこちらで作った"
        "コンテキストへは届かない（2026-10 に手元で AA_UseSoftwareOpenGL を立てて確かめた）"
        " GPU の無い機械では積んでいても描けず、プレビューの所に理由を出す（Issue #33）"
    ),
}


def drop_unused_qt(bundle: Path) -> list[str]:
    """使わない Qt の部品を組み立てたフォルダから外す 戻り値は外した物

    外さないと 18 MB ほど zip が膨らむうえ、LGPL の部品として対応するソースを
    添付しなければならない（Qt6Pdf の入っている qtwebengine のソースは 580 MB ある）
    """
    removed = []
    for relative in UNUSED_QT_PARTS:
        path = bundle / "_internal" / relative
        if path.exists():
            path.unlink()
            removed.append(relative)
    return removed


def _imported_dlls(path: Path) -> list[str]:
    """DLL / pyd が読む DLL の名前（小文字）"""
    import pefile

    image = pefile.PE(str(path), fast_load=True)
    try:
        image.parse_data_directories(
            directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"]]
        )
        return [
            entry.dll.decode().lower() for entry in getattr(image, "DIRECTORY_ENTRY_IMPORT", [])
        ]
    finally:
        image.close()


def dangling_imports(
    internal: Path,
    removed: Iterable[str],
    *,
    reader: Callable[[Path], list[str]] = _imported_dlls,
) -> list[tuple[str, str]]:
    """外した DLL を、まだ残っている DLL / pyd が読んでいないか（読む物、読まれる DLL）"""
    names = {Path(relative).name.lower() for relative in removed}
    found = []
    for path in sorted([*internal.rglob("*.dll"), *internal.rglob("*.pyd")]):
        for name in reader(path):
            if name in names:
                found.append((path.relative_to(internal).as_posix(), name))
    return found


@contextlib.contextmanager
def _without_developer_path() -> Iterator[None]:
    """組み立てる間だけ ``PATH`` を Windows の分にする

    PyInstaller は Qt の通信部品のために OpenSSL の DLL を ``PATH`` から探す
    開発機では Git for Windows の物（``C:\\Program Files\\Git\\mingw64\\bin``）が
    見つかって積まれていた Sashimono は Qt で通信しないので要らないうえ、出どころが
    組み立てる機械で変わる物は使用許諾をそろえられない
    """
    before = os.environ.get("PATH")
    os.environ["PATH"] = minimal_environment(os.environ)["PATH"]
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("PATH", None)
        else:
            os.environ["PATH"] = before


if __name__ == "__main__":
    raise SystemExit(main())
