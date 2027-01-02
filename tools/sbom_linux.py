r"""Linux の試験版（tar.gz #688）の部品の一覧（SBOM）を、tar.gz そのものから作る

使い方は tools/sbom.py と同じ（``write`` ``check`` ``diff`` は tar.gz を渡すとここを使う）
形も Windows の一覧とそろえ、release.py の照らし合わせと比べが同じ道具で済むようにする

違うのは部品の当て方 Windows は DLL の名前と版の資源から、Linux は tar.gz に入れた使用許諾の
一覧の表（``linux/notices.md`` から作る）のファイルの名前の型から当てる

次のどれかがあれば一覧を書かずに止まる

- 出どころの記録（``bundled-files.json``）に無いファイル・記録にあるのに無いファイル
- どの部品の物か表に無い共有の部品（``.so``）・表にあるのに積んでいない部品
- 一覧に無い包み・版の違う包み・写しの無い部品
- tar.gz の中の、外を指すリンク
"""

from __future__ import annotations

import hashlib
import json
import tarfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

import build_package
import linux_parts
import sbom
from package_notices import canonical_name, rust_crates

from sashimono.app import CLI_EXECUTABLE
from sashimono.update.package import BUILD_INFO_NAME

_APP = build_package.APP_NAME
_LICENSES = f"{build_package.LICENSES_DIR}/"
#: 組み立ての記録に載らないが build_linux.py が置く物（``Sashimono`` からの相対）
_ASSEMBLED = frozenset(
    (
        *build_package.ASSEMBLED,
        BUILD_INFO_NAME,
        build_package.BUNDLED_FILES_NAME,
        CLI_EXECUTABLE,
    )
)
_ASSEMBLED_FOLDERS = tuple(f"{folder}/" for folder in build_package.ASSEMBLED_FOLDERS)
#: Python 本体の共有の部品 版は build_linux.py が組み立てる時に照らす
_PYTHON_LIBRARY = "_internal/libpython"


@dataclass
class Contents:
    """tar.gz の中身 ``files`` と ``links`` は ``Sashimono`` からの相対"""

    #: ファイル → SHA-256
    files: dict[str, str]
    #: リンク → 行き先（同じく ``Sashimono`` からの相対 外を指すなら ``None``）
    links: dict[str, str | None]
    #: 読む物の中身（使用許諾の一覧・書き付け・記録）
    texts: dict[str, bytes]
    #: ``Sashimono`` の外にある物
    outside: list[str]


def _resolved(link: PurePosixPath, target: str) -> str | None:
    if target.startswith("/"):
        return None
    parts: list[str] = list(link.parent.parts)
    for step in PurePosixPath(target).parts:
        if step == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(step)
    return "/".join(parts)


def read(path: Path) -> Contents:
    """tar.gz を展開せずに読む"""
    wanted = {build_package.NOTICES_NAME, BUILD_INFO_NAME, build_package.BUNDLED_FILES_NAME}
    found = Contents({}, {}, {}, [])
    with tarfile.open(path, "r:gz") as archive:
        for member in archive:
            name = PurePosixPath(member.name)
            if member.isdir():
                continue
            if name.parts[0] != _APP or len(name.parts) < 2:
                found.outside.append(member.name)
                continue
            relative = PurePosixPath(*name.parts[1:])
            if member.issym():
                found.links[str(relative)] = _resolved(relative, member.linkname)
                continue
            opened = archive.extractfile(member) if member.isfile() else None
            if opened is None:
                found.outside.append(member.name)
                continue
            data = opened.read()
            found.files[str(relative)] = hashlib.sha256(data).hexdigest()
            if str(relative) in wanted:
                found.texts[str(relative)] = data
    return found


def _coverage(contents: Contents, files: Mapping[str, str], owners: set[str]) -> list[str]:
    """tar.gz のファイルと出どころの記録が 1 対 1 で合うか"""
    problems = [
        f"{name} は組み立ての記録に無い"
        for name in contents.outside
        if name != build_package.INSTALL_NOTE_NAME
    ]
    for relative in sorted(contents.files):
        owner = files.get(relative)
        if owner is None:
            if relative not in _ASSEMBLED and not relative.startswith(_ASSEMBLED_FOLDERS):
                problems.append(f"{relative} は組み立ての記録に無い")
        elif owner not in owners:
            problems.append(f"{relative} の出どころ（{owner}）が分からない")
    problems += [
        f"{relative} は組み立ての記録にあるが tar.gz に無い"
        for relative in sorted(set(files) - set(contents.files))
    ]
    have = set(contents.files)
    folders = {str(parent) for name in have for parent in PurePosixPath(name).parents}
    problems += [
        f"{link} が指す物が tar.gz に無い"
        for link, target in sorted(contents.links.items())
        if target is None or (target not in have and target not in folders)
    ]
    return problems


def _json(contents: Contents, name: str) -> dict[str, Any]:
    try:
        data = json.loads(contents.texts[name])
    except (KeyError, ValueError) as exc:
        raise sbom.BomError([f"tar.gz に読める {name} が無い（{exc!r}）"]) from exc
    if not isinstance(data, dict):
        raise sbom.BomError([f"tar.gz の {name} の形が違う"])
    return data


def generate(path: Path) -> sbom.Bom:
    """tar.gz から一覧を作る 誤った一覧になる理由があれば :class:`sbom.BomError`"""
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    try:
        contents = read(path)
    except (tarfile.TarError, EOFError, OSError) as exc:
        raise sbom.BomError([f"tar.gz を読めない（{exc}）"]) from exc
    info = _json(contents, BUILD_INFO_NAME)
    record = _json(contents, build_package.BUNDLED_FILES_NAME)
    try:
        version, abi = str(info["version"]), str(info["python_abi"])
        files = {str(key): str(value) for key, value in record["files"].items()}
        packages = {
            str(key): (str(value["name"]), str(value["version"]))
            for key, value in record["packages"].items()
        }
        text = contents.texts[build_package.NOTICES_NAME].decode("utf-8")
        parts = linux_parts.native_parts(text)
        embedded = linux_parts.embedded_parts(text)
        crates = [crate for crate in rust_crates(text).values() if crate.bundled]
        listed, _ = sbom.package_rows(text)
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise sbom.BomError([f"tar.gz の記録か使用許諾の一覧を読めない（{exc!r}）"]) from exc

    python = build_package.OWNER_PYTHON
    owners = {*packages, python, build_package.OWNER_OWN, build_package.OWNER_BUILD}
    problems = _coverage(contents, files, owners)
    copies = {name.removeprefix(_LICENSES) for name in contents.files if name.startswith(_LICENSES)}

    found: dict[str, sbom.Found] = {}
    for key, (name, package_version) in sorted(packages.items()):
        row = listed.get(key)
        if row is None or row.version != package_version:
            shown = "無い" if row is None else row.version
            problems.append(f"{name} {package_version} が使用許諾の一覧に無いか版が違う（{shown}）")
            continue
        found[key] = sbom.package_component(row, f"{_APP}/_internal")

    native: dict[str, sbom.Found] = {}
    order = 0
    for part in [*parts, *embedded]:
        order += 1
        part_version = sbom.version_of(part.version_cell)
        native[part.name] = sbom.Found(
            order,
            part.name,
            part_version,
            sbom.license_entry(part.license),
            cpe=sbom.cpe_of(part.name, part_version),
            evidence=f"{_APP}/{part.place}" if part.place else f"{_APP}/_internal",
            note="Python 本体に組み込まれた物"
            if not part.place
            else ("" if part_version else part.version_cell),
        )
        problems += [
            f"{part.name} の写し licenses/{copy} が tar.gz に無い"
            for copy in part.copies
            if copy not in copies
        ]
    native["Python"] = sbom.Found(
        0,
        "Python",
        linux_parts.PYTHON_VERSION,
        sbom.PYTHON_LICENSE,
        cpe=sbom.cpe_of("Python", linux_parts.PYTHON_VERSION),
        evidence=f"{_APP}/_internal",
    )
    for crate in crates:
        order += 1
        is_crate = crate.name != "Rust の標準ライブラリ"
        native[crate.name] = sbom.Found(
            order,
            crate.name,
            crate.version,
            sbom.license_entry(crate.license),
            purl=f"pkg:cargo/{crate.name}@{crate.version}" if is_crate else None,
            source=crate.source,
            evidence=f"{_APP}/_internal/sashimono/native",
            note="Rust の部品の拡張に組み込んだ物",
        )
        if not any(copy.startswith(f"{crate.copy}/") for copy in copies):
            problems.append(f"{crate.name} の写し licenses/{crate.copy} が tar.gz に無い")

    own: dict[str, str] = {}
    places = tuple(part.place for part in parts)
    for relative, owner in sorted(files.items()):
        if relative not in contents.files:
            continue
        if not linux_parts.is_library(relative) and relative != _APP:
            continue
        sha256 = contents.files[relative]
        matched = linux_parts.part_of(relative, parts)
        if matched is not None:
            native[matched.name].files[relative] = sha256
        elif relative.startswith(places):
            problems.append(f"{relative} がどの部品の物か、使用許諾の一覧の表に無い")
        elif owner in found:
            found[owner].files[relative] = sha256
        elif owner == python:
            native["Python"].files[relative] = sha256
        else:
            own[relative] = sha256
    problems += [
        f"{part.name} が使用許諾の一覧の表にあるが、積んでいない"
        for part in parts
        if not native[part.name].files
    ]
    if not any(name.startswith(_PYTHON_LIBRARY) for name in native["Python"].files):
        problems.append("Python 本体の部品（libpython）が無い")
    if problems:
        raise sbom.BomError(problems)

    components = [
        item.component()
        for item in [
            *sorted(found.values(), key=lambda item: canonical_name(item.name)),
            *sorted(native.values(), key=lambda item: item.order),
        ]
    ]
    left_out = [listed[key].name for key in sorted(set(listed) - set(packages))]
    return sbom.Bom(sbom.document(path.name, digest, version, abi, own, components), left_out)


def hashed_files(path: Path) -> set[str]:
    """ハッシュを載せるはずの物（共有の部品と本体の実行ファイル リンクは数えない）"""
    return {name for name in read(path).files if linux_parts.is_library(name) or name == _APP}
