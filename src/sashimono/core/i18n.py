r"""画面の文言を言語の表から引く（#570 #577 #578）

文言の鍵は**日本語の元の文そのもの** コードには今までどおり日本語を書き、:func:`tr` に通す
表に無い文言・壊れた表・選んだ言語が無いときは、元の日本語をそのまま返す 訳が欠けても
画面は壊れず、日本語が混ざるだけで済む

- :func:`tr` は出す所で呼ぶ 書式の埋め込みは ``tr("{count} 本", count=n)`` のように名前で渡す
- :func:`tr_later` は訳す文言の印だけを付け、そのまま返す モジュールの頭の定数（選択肢の表など）
  に使い、出す所で ``tr(text)`` を通す モジュールの頭で :func:`tr` を呼ぶと、言語を決める前に
  読まれたモジュールの文言が日本語のまま固まる
- 言語は起動の頭で 1 度だけ決める（:func:`use_language`） 変えたら再起動する 開いている窓を
  すべて訳し直す作りは重く、漏れやすい（#570 で決めた）

言語の表は 2 か所から読む

- 本体に入れた表 ``sashimono/locales/<言語>/*.json`` 1 つの言語を分野ごとの複数のファイルに分けて
  置ける（画面のまとまりごとに分けて、同時に作業する人が同じファイルを奪い合わない）
- 置いた言語パック ``%APPDATA%\Sashimono\languages`` の ``*.json`` か、``*.json`` を入れたフォルダ
  本体の同じ言語より先に引き、無い文言は本体の表で埋める 本体の版上げを待たずに訳の直しを試せる

このモジュールは PySide6 を読まない コア層・CLI・試験からも同じ引き方で使う
"""

from __future__ import annotations

import json
import re
import string
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from sashimono.core.userdirs import config_root

__all__ = [
    "FILE_LIMIT",
    "FORMAT",
    "PACK_FOLDER",
    "PACK_LIMIT",
    "SOURCE_LANGUAGE",
    "SOURCE_NAME",
    "Catalog",
    "Pack",
    "PackError",
    "Shelf",
    "SkippedPack",
    "active_language",
    "bundled_root",
    "field_names",
    "language_value",
    "pack_root",
    "read_pack",
    "scan",
    "suggested_language",
    "tr",
    "tr_later",
    "use_language",
    "using",
]

#: 元の文言の言語 言語パックにはできない（鍵そのものが日本語）
SOURCE_LANGUAGE = "ja"

#: 設定画面に出す元の言語の名前 どの言語で表示していても、その言語の人が読める名前で出す
SOURCE_NAME = "日本語"

#: 言語パックの形式の版 項目の意味を変えるときに上げ、知らない版は読まずに飛ばす
FORMAT = 1

#: 置いた言語パックの置き場の名前（設定の置き場の下）
PACK_FOLDER = "languages"

#: 表のファイル 1 つの大きさの上限 英語の表を全部の文言で作っても 1 MB に届かない見込みで、
#: その 4 倍を超える物は言語パックではないと見なす まるごと読むので、上限が無いと巨大な
#: ファイルを置かれただけで起動が止まる（4 章の「外から入る物の境目」）
FILE_LIMIT = 4 * 1024 * 1024

#: 置いた言語パックを読む数の上限 読むのは起動の頭なので、数千のファイルを置かれても
#: 起動を待たせない
PACK_LIMIT = 64

#: 名乗れる言語の名前 ``en`` ``pt-BR`` ``zh-Hant`` の形 Qt の訳の名前（``qtbase_pt_BR``）にも使う
_LANGUAGE_PATTERN = re.compile(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8})*")

#: 言語パックに書ける項目 文言以外（字体・文字の大きさ）は持たせない 見た目は言語と分けて
#: 設定画面で変える（#578 で決めた）
_PACK_KEYS = frozenset({"format", "language", "name", "version", "messages"})

#: 言語の名前の長さの上限 設定画面の選択肢に出すので、長すぎると窓が横へ伸びる
_NAME_LIMIT = 64


class PackError(ValueError):
    """言語パックを読めない 読む所はこれだけを投げる 理由は日本語で画面に出す"""


def tr_later(text: str) -> str:
    """訳す文言の印だけを付けて、そのまま返す 出す所で :func:`tr` を通す

    モジュールの頭の定数に使う 文言の取り出しの道具（``tools/i18n.py``）はこの印と
    :func:`tr` の両方から元の表を作る
    """
    return text


def tr(text: str, /, **values: object) -> str:
    """``text``（日本語の元の文）を今の言語にして返す 表に無ければ ``text`` のまま

    ``values`` を渡したときだけ ``{name}`` を埋める 渡さないときは波括弧も文字のまま返す
    訳の側の埋め込みが壊れていても（知らない名前・閉じていない括弧）、元の日本語で埋めて返す
    言語パックの誤りで画面の文言ごと例外にしない
    """
    catalog = _active
    translated = catalog.messages.get(text) if catalog is not None else None
    if not values:
        return translated if translated else text
    if translated:
        try:
            return translated.format_map(values)
        except (KeyError, IndexError, ValueError, AttributeError, TypeError):
            pass
    return text.format_map(values)


def field_names(text: str) -> set[str] | None:
    """``text`` の埋め込みの名前 書式として読めなければ ``None``

    ``{name.attr}`` や ``{name[0]}`` の形、名前の無い ``{}`` も ``None`` にする 外から置いた
    言語パックがそれを使うと、渡した値の中身（属性）を画面へ出せてしまう
    """
    try:
        parsed = list(string.Formatter().parse(text))
    except ValueError:
        return None
    names: set[str] = set()
    for _literal, name, spec, _conversion in parsed:
        if name is None:
            continue
        if not name.isidentifier():
            return None
        names.add(name)
        # 書式の指定の中の埋め込み（``{value:{width}}``）も名前に数える
        if spec and "{" in spec:
            inner = field_names(spec)
            if inner is None:
                return None
            names |= inner
    return names


# --- 言語パックを読む ---------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Pack:
    """読めた言語パック 1 つ（ファイル 1 つか、ファイルを入れたフォルダ 1 つ）"""

    language: str
    name: str
    messages: Mapping[str, str]
    origin: Path
    #: 本体に入れた表か
    bundled: bool = False
    #: 作った人が書いた、対応する Sashimono の版 無ければ空
    version: str = ""
    #: 2 つのファイルで違う訳を持っていた鍵 先のファイル（名前の順）の訳を使った
    conflicts: tuple[str, ...] = ()
    #: 埋め込みが元の文と合わず、使わなかった鍵
    dropped: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SkippedPack:
    """読まずに飛ばした言語パックと、その理由（設定画面に出す）"""

    path: Path
    reason: str


@dataclass(frozen=True, slots=True)
class Catalog:
    """1 つの言語で引く表 置いた言語パックを先に、本体の表で埋めてある"""

    language: str
    name: str
    messages: Mapping[str, str]
    #: 表の元 先に引く順
    packs: tuple[Pack, ...] = ()

    @property
    def placed(self) -> Pack | None:
        """使っている置いた言語パック 無ければ ``None``"""
        return next((pack for pack in self.packs if not pack.bundled), None)


@dataclass(frozen=True, slots=True)
class Shelf:
    """使える言語の一覧 起動の頭と設定画面で読む"""

    bundled: Mapping[str, Pack] = field(default_factory=dict)
    placed: Mapping[str, Pack] = field(default_factory=dict)
    skipped: tuple[SkippedPack, ...] = ()

    def languages(self) -> list[tuple[str, str]]:
        """選べる言語の ``(名前, 表示名)`` 日本語は含まない 置いた物の名前を先に使う"""
        codes = sorted(set(self.bundled) | set(self.placed))
        return [(code, self._first(code).name) for code in codes]

    def catalog(self, language: str) -> Catalog | None:
        """``language`` で引く表 無い言語・日本語なら ``None``（元の文のまま出す）"""
        packs = tuple(
            pack
            for pack in (self.placed.get(language), self.bundled.get(language))
            if pack is not None
        )
        if not packs:
            return None
        messages: dict[str, str] = {}
        # 後ろ（本体）から重ね、前（置いた物）で上書きする 置いた物に無い文言は本体の訳が残る
        for pack in reversed(packs):
            messages.update(pack.messages)
        return Catalog(language, packs[0].name, messages, packs)

    def _first(self, code: str) -> Pack:
        return self.placed.get(code) or self.bundled[code]


def bundled_root() -> Path:
    """本体に入れた言語の表の置き場 配布版でも同じ形で積む（``--collect-data``）"""
    from sashimono.locales import path_to_locales

    return path_to_locales()


def pack_root() -> Path:
    r"""置いた言語パックの置き場 ``%APPDATA%\Sashimono\languages``

    設定と同じ所に置く 自動更新でも、zip を展開し直しても消えない
    """
    return config_root() / PACK_FOLDER


def read_pack(path: Path, *, bundled: bool = False) -> Pack:
    """``path``（``.json`` か、``.json`` を入れたフォルダ）を読む 読めなければ :class:`PackError`

    フォルダは直下の ``*.json`` を名前の順にすべて読んで合わせる どのファイルも同じ言語を
    名乗る 同じ鍵が 2 つのファイルにあれば、訳が同じなら 1 つにまとめ、違えば名前が先の
    ファイルの訳を使って :attr:`Pack.conflicts` に残す（起動は止めない 本体の表では道具が落とす）
    """
    if path.is_dir():
        files = sorted(
            (item for item in path.glob("*.json") if item.is_file()), key=lambda item: item.name
        )
        if not files:
            raise PackError(tr("フォルダの中に .json が無い"))
    else:
        files = [path]
    parts = [(item, _read_file(item)) for item in files]
    language, name, version, _messages, _dropped = parts[0][1]
    messages: dict[str, str] = {}
    conflicts: list[str] = []
    dropped: list[str] = []
    for item, (other, _name, _version, part, lost) in parts:
        if other != language:
            raise PackError(
                tr(
                    "{name} が別の言語（{other}）を名乗っている（先の物は {language}）",
                    name=item.name,
                    other=other,
                    language=language,
                )
            )
        dropped.extend(lost)
        for key, value in part.items():
            if key in messages:
                if messages[key] != value:
                    conflicts.append(key)
                continue
            messages[key] = value
    return Pack(
        language=language,
        name=name,
        messages=messages,
        origin=path,
        bundled=bundled,
        version=version,
        conflicts=tuple(conflicts),
        dropped=tuple(dropped),
    )


def scan(placed: Path | None = None, bundled: Path | None = None) -> Shelf:
    """本体の表と置いた言語パックを読んで並べる 読めない物は理由を付けて飛ばす

    ここで例外を出さない 置き場が読めない・壊れた物しか無いときも、空の一覧で起動を続ける
    """
    skipped: list[SkippedPack] = []
    bundled_packs = _scan_bundled(bundled if bundled is not None else bundled_root(), skipped)
    placed_packs: dict[str, Pack] = {}
    folder = placed if placed is not None else pack_root()
    try:
        entries = sorted(
            (item for item in folder.iterdir() if not item.name.startswith(".")),
            key=lambda item: item.name.casefold(),
        )
    except OSError:
        entries = []
    count = 0
    for entry in entries:
        if not (entry.is_dir() or entry.suffix.lower() == ".json"):
            continue
        count += 1
        if count > PACK_LIMIT:
            skipped.append(
                SkippedPack(entry, tr("言語パックは {limit} 個までしか読まない", limit=PACK_LIMIT))
            )
            continue
        try:
            pack = read_pack(entry)
        except PackError as exc:
            skipped.append(SkippedPack(entry, str(exc)))
            continue
        if pack.language == SOURCE_LANGUAGE:
            skipped.append(SkippedPack(entry, tr("日本語は元の文言なので、言語パックにできない")))
            continue
        first = placed_packs.get(pack.language)
        if first is not None:
            skipped.append(
                SkippedPack(
                    entry,
                    tr(
                        "同じ言語（{language}）の言語パックが先にある: {name}",
                        language=pack.language,
                        name=first.origin.name,
                    ),
                )
            )
            continue
        placed_packs[pack.language] = pack
    return Shelf(bundled_packs, placed_packs, tuple(skipped))


def _scan_bundled(root: Path, skipped: list[SkippedPack]) -> dict[str, Pack]:
    packs: dict[str, Pack] = {}
    try:
        folders = sorted(item for item in root.iterdir() if item.is_dir())
    except OSError:
        return packs
    for folder in folders:
        if folder.name.startswith(("_", ".")):
            continue
        try:
            pack = read_pack(folder, bundled=True)
        except PackError as exc:
            skipped.append(SkippedPack(folder, str(exc)))
            continue
        if pack.language != folder.name:
            skipped.append(
                SkippedPack(
                    folder,
                    tr("フォルダの名前と、表の言語（{language}）が違う", language=pack.language),
                )
            )
            continue
        packs[pack.language] = pack
    return packs


def _read_file(path: Path) -> tuple[str, str, str, dict[str, str], list[str]]:
    """表のファイル 1 つを読む ``(言語, 名前, 版, 文言, 使わなかった鍵)``"""
    try:
        size = path.stat().st_size
        if size > FILE_LIMIT:
            raise PackError(
                tr("{file} が大きすぎる（{size} KB）", file=path.name, size=size // 1024)
            )
        raw = path.read_bytes()
    except OSError as exc:
        raise PackError(
            tr("{file} を読めない: {reason}", file=path.name, reason=exc.strerror or exc)
        ) from exc
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise PackError(tr("{file} が UTF-8 で書かれていない", file=path.name)) from exc
    try:
        data = json.loads(text, object_pairs_hook=_unique_pairs)
    except _DuplicateKeyError as exc:
        raise PackError(
            tr("{file} に同じ鍵が 2 回ある: {key}", file=path.name, key=exc.key)
        ) from exc
    # 4300 桁を超える数・深すぎる入れ子は JSONDecodeError ではない形で来る
    except (ValueError, RecursionError) as exc:
        raise PackError(tr("{file} が JSON として読めない", file=path.name)) from exc
    return _check_pack(path, data)


class _DuplicateKeyError(ValueError):
    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # 標準の読み方は同じ鍵の後の値で黙って上書きする 訳を 2 つ書いた誤りに気付けない
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKeyError(key)
        result[key] = value
    return result


def _check_pack(path: Path, data: object) -> tuple[str, str, str, dict[str, str], list[str]]:
    where = path.name
    if not isinstance(data, dict):
        raise PackError(tr("{file} の一番外が {{ }} の形ではない", file=where))
    unknown = sorted(str(key) for key in data if key not in _PACK_KEYS)
    if unknown:
        raise PackError(
            tr(
                "{file} に知らない項目がある（{keys}） 言語パックは文言だけを持つ",
                file=where,
                keys=", ".join(unknown),
            )
        )
    version_of_format = data.get("format")
    if version_of_format != FORMAT or isinstance(version_of_format, bool):
        raise PackError(
            tr(
                "{file} の format が {FORMAT} ではない（{version_of_format!r}）",
                file=where,
                FORMAT=FORMAT,
                version_of_format=version_of_format,
            )
        )
    language = data.get("language")
    if not isinstance(language, str) or _LANGUAGE_PATTERN.fullmatch(language) is None:
        raise PackError(tr("{file} の language が言語の名前（en や pt-BR）ではない", file=where))
    name = data.get("name")
    if not isinstance(name, str) or not name.strip() or len(name) > _NAME_LIMIT:
        raise PackError(
            tr("{file} の name（設定画面に出す言語の名前）が無いか長すぎる", file=where)
        )
    version = data.get("version", "")
    if not isinstance(version, str):
        raise PackError(tr("{file} の version が文字ではない", file=where))
    messages = data.get("messages")
    if not isinstance(messages, dict):
        raise PackError(tr("{file} の messages が {{ }} の形ではない", file=where))
    table: dict[str, str] = {}
    dropped: list[str] = []
    for key, value in messages.items():
        if not isinstance(value, str):
            raise PackError(tr("{file} の訳が文字ではない: {key}", file=where, key=key))
        if not value:
            # 空の訳は「まだ訳していない」 雛形をそのまま置いた人の画面を空白だらけにしない
            continue
        if not _fits(key, value):
            dropped.append(key)
            continue
        table[key] = value
    if not table:
        raise PackError(tr("{file} に訳した文言が 1 つも無い", file=where))
    return language, name.strip(), version, table, dropped


def _fits(source: str, translated: str) -> bool:
    """訳の埋め込みが元の文の埋め込みに収まるか

    元の文に無い名前を使う訳は、埋めるときに必ず落ちる 属性や添字を使う訳は、渡した値の中身を
    画面へ出せてしまう どちらも読む時点で外す
    """
    wanted = field_names(source)
    used = field_names(translated)
    if used is None:
        return False
    if wanted is None:
        return not used
    return used <= wanted


# --- 今の言語 ------------------------------------------------------------------

#: 今引いている表 ``None`` なら元の日本語のまま 起動の頭で 1 度だけ決める
_active: Catalog | None = None


def use_language(language: str, shelf: Shelf | None = None) -> Catalog | None:
    """``language`` を今の言語にする 使えない言語なら日本語のままにして ``None`` を返す"""
    global _active
    if language == SOURCE_LANGUAGE:
        _active = None
        return None
    catalog = (shelf if shelf is not None else scan()).catalog(language)
    _active = catalog
    return catalog


def active_language() -> str:
    """今表示している言語 表が無ければ日本語"""
    return _active.language if _active is not None else SOURCE_LANGUAGE


@contextmanager
def using(catalog: Catalog | None) -> Iterator[Catalog | None]:
    """試験で言語を一時だけ替える 抜けると前の言語へ戻す"""
    global _active
    before = _active
    _active = catalog
    try:
        yield catalog
    finally:
        _active = before


def language_value(value: object, default: str = SOURCE_LANGUAGE) -> str:
    """設定の言語の値を確かめる 言語の名前の形でなければ ``default``

    ここでは置き場に在るかを見ない 言語パックを一時だけ外した人の設定を、黙って日本語へ
    書き換えない（起動の頭で使えなければ日本語で出すだけ）
    """
    if isinstance(value, str) and (
        value == SOURCE_LANGUAGE or _LANGUAGE_PATTERN.fullmatch(value) is not None
    ):
        return value
    return default


def suggested_language(system: str, available: Iterable[str]) -> str | None:
    """OS の言語（``en_US`` ``pt-BR`` など）から勧める言語 日本語の OS・勧める物が無ければ ``None``

    同じ言語が無ければ英語を勧める 日本語の読めない人には、知らない言語の中では英語が
    一番読める見込みが高い
    """
    code = system.replace("_", "-")
    primary = code.split("-", 1)[0].lower()
    if not primary or primary == SOURCE_LANGUAGE or primary in ("c", "posix"):
        return None
    choices = set(available)
    for candidate in (code, primary, "en"):
        if candidate in choices:
            return candidate
    return None
