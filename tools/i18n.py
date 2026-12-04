r"""言語の表の道具 文言の取り出しと、訳の抜けと古さの検査（#578）

    .venv\Scripts\python.exe tools\i18n.py check                  本体の言語の表を確かめる
    .venv\Scripts\python.exe tools\i18n.py check --list           抜けと古さを 1 件ずつ出す
    .venv\Scripts\python.exe tools\i18n.py check 置いた物.json    言語パックを数える
    .venv\Scripts\python.exe tools\i18n.py source --out 元.json   日本語の元の表を書く
    .venv\Scripts\python.exe tools\i18n.py template fr --name Français --out fr.json
    .venv\Scripts\python.exe tools\i18n.py template en --missing --files "ui/timeline*" --out t.json

文言の元はコードの ``tr("...")``・``tr_later("...")``・``fill_later("...")`` の
1 つ目の引数（日本語の元の文）
コードを読んで集めるので、元の表をリポジトリに置かない 置くと、画面のまとまりごとに同時に
文言を足す人が同じファイルを奪い合い、合わせるたびに食い違う

数える物

- 抜け 元の表にあって、言語の表に無い文言
- 古い 言語の表にあって、元の表に無い文言 元の文を直すと、鍵が変わるので抜け 1 件と古い 1 件に
  なる ``--list`` は古い物ごとに、近い抜けを「直した先の候補」として添える
- 食い違い 1 つの言語の 2 つのファイルが、同じ文言に違う訳を持つ（名前が先のファイルの訳を使う）
- 埋め込みの誤り 訳が元の文に無い ``{名前}`` を使う（読む時点で外し、日本語で出る）

本体の言語（``src/sashimono/locales/<言語>/``）は、どれも 0 でなければ落とす 元の表は
``tr`` に通した文言だけなので、移した範囲だけを見ることになり、まだ移していない画面では落ちない
置いた言語パックは数えて知らせるだけで、読めないときだけ落とす

コードの書き方の誤りも落とす ``tr`` に f 文字列を渡す・埋め込みと渡した名前が合わない・
モジュールの頭で ``tr`` を呼ぶ（言語を決める前に読まれると日本語のまま固まる）
"""

from __future__ import annotations

import argparse
import ast
import difflib
import fnmatch
import io
import json
import os
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "src" / "sashimono"
sys.path.insert(0, str(ROOT / "src"))

from sashimono import __version__  # noqa: E402
from sashimono.core.i18n import (  # noqa: E402
    FORMAT,
    SOURCE_LANGUAGE,
    Pack,
    PackError,
    field_names,
    read_pack,
)

#: 本体に入れた言語の表の置き場
LOCALES = PACKAGE / "locales"

#: 訳す文言を受け取る関数の名前
TRANSLATE = "tr"
MARK = "tr_later"
#: 埋め込みを済ませた日本語を返し、出す所で訳す（取り消しの名前など） 埋め込みの名前は tr と
#: 同じく渡した名前と合わせて見る モジュールの頭で呼んでも訳さないので、頭で呼んでもよい
FILL = "fill_later"


@dataclass(frozen=True, slots=True)
class Problem:
    """コードの書き方の誤り 1 つ"""

    where: str
    line: int
    text: str

    def __str__(self) -> str:
        return f"{self.where}:{self.line}: {self.text}"


@dataclass
class Source:
    """日本語の元の表 文言と、それを使うファイル（``src/sashimono`` からの道）"""

    messages: dict[str, set[str]] = field(default_factory=dict)
    problems: list[Problem] = field(default_factory=list)

    def add(self, text: str, where: str) -> None:
        self.messages.setdefault(text, set()).add(where)


def extract(root: Path = PACKAGE) -> Source:
    """``root`` の下の ``.py`` から訳す文言を集める"""
    source = Source()
    for path in sorted(root.rglob("*.py")):
        where = path.relative_to(root).as_posix()
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError) as exc:
            source.problems.append(Problem(where, 0, f"読めない: {exc}"))
            continue
        _Collector(source, where).visit(tree)
    return source


class _Collector(ast.NodeVisitor):
    def __init__(self, source: Source, where: str) -> None:
        self.source = source
        self.where = where
        #: 関数の中にいる深さ 0 ならモジュールかクラスの頭
        self.depth = 0

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._function(node, node.decorator_list, node.returns)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._function(node, node.decorator_list, node.returns)

    def visit_Lambda(self, node: ast.Lambda) -> None:
        self._function(node, [], None)

    def _function(
        self,
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda,
        decorators: list[ast.expr],
        returns: ast.expr | None,
    ) -> None:
        # 飾り・既定の引数・戻り値の注釈は、def を読んだ時（モジュールの頭）に評価される
        # 中身と同じ深さで数えると、そこに書いた tr を「関数の中」と見逃す
        for outer in (*decorators, *node.args.defaults, *node.args.kw_defaults, returns):
            if outer is not None:
                self.visit(outer)
        self.depth += 1
        body = node.body if isinstance(node.body, list) else [node.body]
        for statement in body:
            self.visit(statement)
        self.depth -= 1

    def visit_Call(self, node: ast.Call) -> None:
        name = node.func.id if isinstance(node.func, ast.Name) else None
        if name in (TRANSLATE, MARK, FILL):
            self._call(node, name)
        self.generic_visit(node)

    def _problem(self, node: ast.AST, text: str) -> None:
        self.source.problems.append(Problem(self.where, getattr(node, "lineno", 0), text))

    def _call(self, node: ast.Call, name: str) -> None:
        if not node.args:
            self._problem(node, f"{name} に文言が無い")
            return
        first = node.args[0]
        if name == TRANSLATE and self.depth == 0:
            self._problem(
                node,
                "モジュールの頭で tr を呼んでいる 言語を決める前に読まれると日本語のまま固まる"
                " tr_later で印を付け、出す所で tr を通す",
            )
        if isinstance(first, ast.JoinedStr):
            self._problem(node, f"{name} に f 文字列を渡している 埋め込みは名前で渡す")
            return
        if not (isinstance(first, ast.Constant) and isinstance(first.value, str)):
            if name in (MARK, FILL):
                self._problem(node, f"{name} には文字をそのまま書く（道具が読めない）")
            # tr(変数) は、tr_later で印を付けた定数を出す所 文言は印の側で集める
            return
        text = first.value
        if not text.strip():
            self._problem(node, f"{name} に空の文言を渡している")
            return
        self.source.add(text, self.where)
        if name == MARK:
            return
        given = {keyword.arg for keyword in node.keywords}
        if None in given:
            # **values で渡している 名前は読めないので見ない
            return
        wanted = field_names(text)
        if wanted is None:
            self._problem(node, "埋め込みは {名前} の形だけにする（{} や {名前.属性} は使わない）")
        elif node.keywords and wanted != given:
            self._problem(
                node,
                f"埋め込み {sorted(wanted)} と渡した名前"
                f" {sorted(str(g) for g in given)} が合わない",
            )
        elif not node.keywords and wanted and name != FILL:
            # fill_later は値を渡さないと形だけを覚える（モジュールの頭で使う） 誤りではない
            self._problem(
                node,
                f"埋め込み {sorted(wanted)} があるのに値を渡していない"
                " 波括弧を文字として出すなら値を渡さず {{ }} も使わない",
            )


# --- 数える ----------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Count:
    """1 つの言語の数え"""

    language: str
    name: str
    origin: Path
    translated: int
    missing: tuple[str, ...]
    stale: tuple[str, ...]
    conflicts: tuple[str, ...]
    dropped: tuple[str, ...]

    @property
    def clean(self) -> bool:
        return not (self.missing or self.stale or self.conflicts or self.dropped)


def count(pack: Pack, source: Source) -> Count:
    known = set(source.messages)
    have = set(pack.messages) | set(pack.dropped)
    return Count(
        language=pack.language,
        name=pack.name,
        origin=pack.origin,
        translated=len(known & set(pack.messages)),
        missing=tuple(sorted(known - have, key=lambda text: _order(text, source))),
        stale=tuple(sorted(have - known)),
        conflicts=tuple(sorted(set(pack.conflicts))),
        dropped=tuple(sorted(set(pack.dropped))),
    )


def _order(text: str, source: Source) -> tuple[str, str]:
    return (min(source.messages[text]), text)


def bundled_packs(root: Path = LOCALES) -> tuple[list[Pack], list[str]]:
    """本体の言語の表を読む 読めない物は理由を返す"""
    packs: list[Pack] = []
    broken: list[str] = []
    for folder in sorted(item for item in root.iterdir() if item.is_dir()):
        if folder.name.startswith(("_", ".")):
            continue
        try:
            pack = read_pack(folder, bundled=True)
        except PackError as exc:
            broken.append(f"{folder.name}: {exc}")
            continue
        if pack.language != folder.name:
            broken.append(f"{folder.name}: 表の言語が {pack.language}（フォルダの名前と合わせる）")
            continue
        packs.append(pack)
    return packs, broken


def report(counts: Iterable[Count], source: Source, *, detail: bool) -> list[str]:
    lines = [f"元の文言 {len(source.messages)} 件"]
    for item in counts:
        lines.append(
            f"{item.language}（{item.name}）: 訳 {item.translated} 抜け {len(item.missing)}"
            f" 古い {len(item.stale)} 食い違い {len(item.conflicts)}"
            f" 埋め込みの誤り {len(item.dropped)}"
        )
        if not detail:
            continue
        by_file: dict[str, list[str]] = {}
        for text in item.missing:
            by_file.setdefault(min(source.messages[text]), []).append(text)
        for where, texts in by_file.items():
            lines.append(f"  抜け {where}")
            lines.extend(f"    {json.dumps(text, ensure_ascii=False)}" for text in texts)
        for text in item.stale:
            lines.append(f"  古い {json.dumps(text, ensure_ascii=False)}")
            close = difflib.get_close_matches(text, item.missing, n=1, cutoff=0.6)
            if close:
                lines.append(f"    直した先の候補 {json.dumps(close[0], ensure_ascii=False)}")
        for text in item.conflicts:
            lines.append(f"  食い違い {json.dumps(text, ensure_ascii=False)}")
        for text in item.dropped:
            lines.append(f"  埋め込みの誤り {json.dumps(text, ensure_ascii=False)}")
    return lines


def _summary(lines: Sequence[str]) -> None:
    """CI の要約へ数を残す 落とさない言語パックの数も、後から見返せるように"""
    place = os.environ.get("GITHUB_STEP_SUMMARY")
    if not place:
        return
    with Path(place).open("a", encoding="utf-8") as stream:
        stream.write("### 言語の表\n\n```\n" + "\n".join(lines) + "\n```\n")


def check(paths: Sequence[Path], *, detail: bool) -> int:
    source = extract()
    for problem in source.problems:
        print(f"書き方の誤り {problem}")
    if paths:
        packs: list[Pack] = []
        broken: list[str] = []
        for path in paths:
            try:
                packs.append(read_pack(path))
            except PackError as exc:
                broken.append(f"{path}: {exc}")
        strict = False
    else:
        packs, broken = bundled_packs()
        strict = True
        if not packs and not broken:
            # 本体の表が 1 つも無いと、下の「全部きれいか」が空で真になり、表を消しても通る
            broken.append(f"{LOCALES}: 本体の言語の表が 1 つも無い")
    counts = [count(pack, source) for pack in packs]
    lines = report(counts, source, detail=detail)
    print("\n".join(lines))
    for reason in broken:
        print(f"読めない {reason}")
    if strict:
        _summary(lines + [f"読めない {reason}" for reason in broken])
    failed = bool(broken or source.problems)
    if strict and not all(item.clean for item in counts):
        failed = True
        print(
            "本体の言語の表に抜けか古い物がある tr に通した文言は、本体のどの言語にも訳を足す"
            " 1 件ずつ見るには check --list"
        )
    return 1 if failed else 0


# --- 表を書き出す ------------------------------------------------------------------


def write_source(out: Path) -> int:
    source = extract()
    data = {
        "version": __version__,
        "messages": {
            text: sorted(places)
            for text, places in sorted(
                source.messages.items(), key=lambda pair: (min(pair[1]), pair[0])
            )
        },
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{out} に {len(source.messages)} 件")
    return 0


def write_template(
    language: str,
    out: Path,
    *,
    name: str,
    start: Path | None,
    missing: bool,
    files: Sequence[str],
) -> int:
    """言語パックの雛形 訳は空 ``start`` の訳があれば写す ``missing`` なら訳の無い物だけ"""
    if language == SOURCE_LANGUAGE:
        print("日本語は元の文言なので、雛形は作らない", file=sys.stderr)
        return 1
    source = extract()
    existing: dict[str, str] = {}
    if start is not None:
        existing.update(read_pack(start).messages)
    elif (LOCALES / language).is_dir():
        existing.update(read_pack(LOCALES / language, bundled=True).messages)
    messages: dict[str, str] = {}
    for text, places in sorted(source.messages.items(), key=lambda pair: (min(pair[1]), pair[0])):
        if files and not any(
            fnmatch.fnmatch(place, pattern) for place in places for pattern in files
        ):
            continue
        if missing and text in existing:
            continue
        messages[text] = existing.get(text, "")
    data = {
        "format": FORMAT,
        "language": language,
        "name": name or language,
        "version": __version__,
        "messages": messages,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{out} に {len(messages)} 件")
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="言語の表の取り出しと検査")
    commands = parser.add_subparsers(dest="command", required=True)
    checking = commands.add_parser("check", help="抜けと古さを数える")
    checking.add_argument("packs", nargs="*", type=Path, help="数える言語パック 省くと本体の表")
    checking.add_argument("--list", action="store_true", help="1 件ずつ出す")
    sourcing = commands.add_parser("source", help="日本語の元の表を書く")
    sourcing.add_argument("--out", type=Path, required=True)
    templating = commands.add_parser("template", help="言語パックの雛形を書く")
    templating.add_argument("language", help="言語の名前（en pt-BR など）")
    templating.add_argument("--out", type=Path, required=True)
    templating.add_argument("--name", default="", help="設定画面に出す言語の名前")
    templating.add_argument("--from", dest="start", type=Path, help="訳を写す元の言語パック")
    templating.add_argument("--missing", action="store_true", help="訳の無い文言だけ")
    templating.add_argument(
        "--files",
        action="append",
        default=[],
        help="文言を使うファイルで絞る（src/sashimono からの道 ui/timeline* など 何度でも）",
    )
    arguments = parser.parse_args(argv)
    if arguments.command == "check":
        return check(arguments.packs, detail=arguments.list)
    if arguments.command == "source":
        return write_source(arguments.out)
    return write_template(
        arguments.language,
        arguments.out,
        name=arguments.name,
        start=arguments.start,
        missing=arguments.missing,
        files=arguments.files,
    )


if __name__ == "__main__":
    sys.exit(main())
