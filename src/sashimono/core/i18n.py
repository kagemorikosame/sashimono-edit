r"""画面の文言を言語の表から引く（#570 #577 #578）

文言の鍵は**日本語の元の文そのもの** コードには今までどおり日本語を書き、:func:`tr` に通す
表に無い文言・壊れた表・選んだ言語が無いときは、元の日本語をそのまま返す 訳が欠けても
画面は壊れず、日本語が混ざるだけで済む

- :func:`tr` は出す所で呼ぶ 書式の埋め込みは ``tr("{count} 本", count=n)`` のように名前で渡す
- :func:`tr_later` は訳す文言の印だけを付け、そのまま返す モジュールの頭の定数（選択肢の表など）
  に使い、出す所で ``tr(text)`` を通す モジュールの頭で :func:`tr` を呼ぶと、言語を決める前に
  読まれたモジュールの文言が日本語のまま固まる
- :func:`fill_later` は埋め込みを済ませた日本語を返す 取り消しの名前のように、日本語のまま
  持って AI にも渡す値を作る所に使い、出す所で :func:`tr_filled` を通す 返すのは形と値を運ぶ
  :class:`Filled` なので、出す所でその形の訳へ埋め直す 文字だけで届く文（別のプロセスの
  例外）だけは、値を渡さずに覚えた形と照らす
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
    "FOLDER_FILE_LIMIT",
    "FORMAT",
    "LANGUAGE_LENGTH_LIMIT",
    "MATCH_LIMIT",
    "PACK_FOLDER",
    "PACK_LIMIT",
    "PACK_SIZE_LIMIT",
    "SOURCE_LANGUAGE",
    "SOURCE_NAME",
    "SPEC_DEPTH_LIMIT",
    "Catalog",
    "Filled",
    "Pack",
    "PackError",
    "Shelf",
    "SkippedPack",
    "active_language",
    "bundled_root",
    "field_names",
    "fill_later",
    "language_value",
    "pack_root",
    "read_pack",
    "scan",
    "shorten",
    "suggested_language",
    "tr",
    "tr_error",
    "tr_filled",
    "tr_later",
    "use_language",
    "using",
]

#: 元の文言の言語 言語パックにはできない（鍵そのものが日本語）
SOURCE_LANGUAGE = "ja"

#: 設定画面に出す元の言語の名前 どの言語で表示していても、その言語の人が読める名前で出す
SOURCE_NAME = "日本語"

#: 書式の指定の中に埋め込みを入れられる深さ Python の format が埋められるのは 1 段まで
#: （``{value:{width}}``） それより深い文は埋めるときに必ず落ちる（Max string recursion exceeded）
SPEC_DEPTH_LIMIT = 1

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

#: フォルダの言語パック 1 つの中で読む ``.json`` の数の上限 本体の英語の表を画面のまとまりごとに
#: 分けても 20 に届かない見込みで、その 3 倍余り 置き場の直下の数（:data:`PACK_LIMIT`）だけを
#: 数えると、1 つのフォルダに数千のファイルを入れられて起動画面の前に全部読む
FOLDER_FILE_LIMIT = 64

#: 言語パック 1 つ（フォルダなら中の合計）の大きさの上限 ファイル 1 つの上限の 4 倍
PACK_SIZE_LIMIT = 16 * 1024 * 1024

#: 言語の名前の長さの上限 BCP 47 で実際に使われる長さ（``zh-Hant-TW`` など）に十分足りる
LANGUAGE_LENGTH_LIMIT = 35

#: 名乗れる言語の名前 ``en`` ``pt-BR`` ``zh-Hant`` の形 Qt の訳の名前（``qtbase_pt_BR``）にも使う
_LANGUAGE_PATTERN = re.compile(r"[a-z]{2,3}(-[A-Za-z0-9]{2,8})*")

#: 訳の書式の指定（``{size:>9}``）の幅と精度の桁の上限 3 桁を超える幅は画面の文言に要らない
#: 上限が無いと ``{name:>9223372036854775807}`` の訳 1 つで、埋めるたびに MemoryError で落ちるか
#: 数億字の文字列を作る
_SPEC_DIGITS = re.compile(r"\d{4,}")

#: 飛ばした理由に入れる鍵や名前の長さの上限 3 MB の鍵をそのまま理由に入れると、設定画面の
#: 1 行が 300 万字になる
_REASON_PART_LIMIT = 40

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
        # 書式の指定の上限は読む時に見ているが、本体の表のように読む時を通らない表もあるので、
        # 大きすぎる幅の誤り（MemoryError・OverflowError）もここで受けて日本語へ戻す
        except (
            KeyError,
            IndexError,
            ValueError,
            AttributeError,
            TypeError,
            MemoryError,
            OverflowError,
        ):
            pass
    return text.format_map(values)


#: 埋めた値も訳す名前 取り消しの名前の中に別の取り消しの名前を埋める所（「{label}を初期値に戻す」
#: など）で使う 利用者が付けた名前（クリップやトラックの名前・AviUtl のスクリプトの名前）は
#: ``{name}`` で埋めて訳さない 名前で分ける ``{more}`` は取り消しの名前を並べてつなぐ所
#: （トラックのミュートとソロを一度に変えた時など）で、後ろに続く名前を埋める ``{head}`` は
#: 取り消しの名前の頭に付ける名前（外の AI の編集の「〔外の AI 名乗り〕」 #583）を埋める
_NESTED_FIELDS = frozenset({"label", "more", "head"})

#: 照らす文の長さの上限 これより長い文は照らさずにそのまま出す 例外の文に長い出力が混ざると、
#: 照らす式の後戻りで画面が止まる（6 万字で 2.6 秒掛かった）
MATCH_LIMIT = 2000


class Filled(str):
    """:func:`fill_later` で埋めた日本語 埋める前の形と値を一緒に運ぶ

    ``str`` なので、比べる・覚える・JSON に書く・AI へ渡すのは日本語の文のまま 出す所で
    :func:`tr_filled` がこの形と値で訳す 文字列から逆に照らすと、末尾だけの形
    （「{label}を変更」）が印の無い名前にまで当たり、覚えた形の数でセッションの途中から
    表示が変わった（PR #584 のレビュー） 形を運べば、照らす必要が無い
    """

    template: str
    values: Mapping[str, object]

    def __new__(cls, template: str, values: Mapping[str, object]) -> Filled:
        made = super().__new__(cls, template.format_map(values))
        made.template = template
        made.values = dict(values)
        return made

    def __reduce__(self) -> tuple[object, ...]:
        # 別のプロセスへ送ったり写したりしても、形と値を失わない
        return (Filled, (self.template, self.values))


@dataclass(frozen=True, slots=True)
class _Form:
    """値を渡さない :func:`fill_later` で覚えた形 別のプロセスから来る文だけを照らす"""

    template: str
    pattern: re.Pattern[str]
    names: frozenset[str]


#: 覚えた形 照らす順（埋め込みを除いた文字の多い順 同じなら形の文字列の順）に並べて持つ
#: 覚えるのはモジュールの頭で書いた形だけなので、読み込んだ時点で出そろう
_FORMS: list[_Form] = []


def fill_later(template: str, /, **values: object) -> str:
    """``template`` に ``values`` を埋めた日本語を返す 出す所で :func:`tr_filled` を通すと訳す

    取り消しの名前のように、値そのものは日本語のまま持つ（AI へ送る操作の履歴と同じ値で、
    言語で変わると AI の読みと人の画面が食い違う）が、画面には今の言語で出したい文に使う
    返すのは :class:`Filled`（``str``） 形と値を運ぶので、出す所でその形のまま訳せる
    ``template`` は :func:`tr` と同じく文字をそのまま書く

    ``values`` を渡さないときは ``template`` をそのまま返し、照らす形として覚える 別の
    プロセスで作って文字だけで届く文（子のプロセスの書き出しの失敗など）に使う モジュールの
    頭で形を覚えさせ、投げる所で ``.format`` で埋める
    """
    if values:
        return Filled(template, values)
    _remember(template)
    return template


def tr_filled(text: str) -> str:
    """:func:`fill_later` で作った文か、:func:`tr_later` の印を付けた文を今の言語で返す

    :class:`Filled` なら運んできた形の訳へ値を埋める 文字だけの文は、表にそのまま当たれば
    その訳、当たらなければ値を渡さずに覚えた形とだけ照らす どれにも当たらない・訳が無い・
    訳の形が壊れているときは ``text`` のまま返す
    """
    catalog = _active
    if catalog is None:
        return str(text)
    if isinstance(text, Filled):
        return _filled_text(catalog, text) or str(text)
    direct = catalog.messages.get(text)
    if direct:
        return direct
    if len(text) > MATCH_LIMIT:
        return text
    for form in _FORMS:
        found = form.pattern.fullmatch(text)
        if found is None:
            continue
        translated = catalog.messages.get(form.template)
        refilled = _refill(translated, found.groupdict()) if translated else None
        # 当たった形で訳せないなら、ほかの形にも頼らず元の文を出す 中途半端に訳すと、
        # 値の側に日本語の切れ端が残った英語の文になる
        return refilled if refilled is not None else text
    return text


def tr_error(error: BaseException) -> str:
    """例外の理由を今の言語で返す 投げた所で :func:`fill_later` か :func:`tr_later` で作った文を訳す

    ``str(error)`` は :class:`Filled` を文字だけにする（``KeyError`` なら引用符も付く）ので、
    理由 1 つで投げた例外は 1 つ目の引数から訳す
    """
    if len(error.args) == 1 and isinstance(error.args[0], str):
        return tr_filled(error.args[0])
    return tr_filled(str(error))


def _filled_text(catalog: Catalog, text: Filled) -> str | None:
    translated = catalog.messages.get(text.template)
    if not translated:
        return None
    # 埋めた例外と、fill_later で作った値（Filled）も名前に関わらず訳す 断りの文に捕まえた例外の
    # 理由や、別の所で作った文（上限の量「30 枚」など）を埋める所で、そこだけ日本語に残る
    # （PR #615 のレビュー） 本人が付けた名前は Filled ではないので訳されない
    values = {
        name: _nested(value)
        if name in _NESTED_FIELDS or isinstance(value, Filled | BaseException)
        else value
        for name, value in text.values.items()
    }
    try:
        return translated.format_map(values)
    # 訳の形の誤り（知らない名前・合わない書式の指定）では、日本語のまま出す
    except (KeyError, IndexError, ValueError, AttributeError, TypeError, OverflowError):
        return None


def _nested(value: object) -> object:
    """埋めた値のうち訳す物を訳す 文字と例外だけ 数などはそのまま"""
    if isinstance(value, BaseException):
        return tr_error(value)
    if isinstance(value, str):
        return tr_filled(value)
    return value


def _remember(template: str) -> None:
    if any(form.template == template for form in _FORMS):
        return
    parts: list[str] = []
    names: set[str] = set()
    try:
        for literal, name, _spec, _conversion in string.Formatter().parse(template):
            parts.append(re.escape(literal))
            if name is None:
                continue
            if not name.isidentifier():
                return
            parts.append(f"(?P={name})" if name in names else f"(?P<{name}>.+?)")
            names.add(name)
    except ValueError:
        return
    _FORMS.append(_Form(template, re.compile("".join(parts), re.DOTALL), frozenset(names)))
    # 並べるのは覚えた時の 1 度だけ 埋め込みを除いた文字が多い形ほど狭いので先に照らす
    # 生の文字数で並べると、名前の長い埋め込みを持つ広い形が先に当たった
    _FORMS.sort(key=lambda form: (-_literal_length(form.template), form.template))


def _literal_length(template: str) -> int:
    return sum(len(literal) for literal, *_ in string.Formatter().parse(template))


def _refill(translated: str, values: Mapping[str, str]) -> str | None:
    """訳の形へ、照らして取り出した値を埋める 書式の指定は日本語の側で済んでいるので使わない

    入れ子の名前（``{label}``）の値が訳せないときは ``None`` 照らし違いで、別の文の一部を
    名前と取り違えている見込みが高い
    """
    pieces: list[str] = []
    try:
        for literal, name, _spec, _conversion in string.Formatter().parse(translated):
            pieces.append(literal)
            if name is None:
                continue
            if name not in values:
                return None
            value = values[name]
            if name in _NESTED_FIELDS:
                nested = tr_filled(value)
                if nested == value:
                    return None
                value = nested
            pieces.append(value)
    except ValueError:
        return None
    return "".join(pieces)


def shorten(text: str, limit: int = _REASON_PART_LIMIT) -> str:
    """画面に出す、外から来た文字（鍵・名前・ファイルの名前）を短くし、制御文字を除く

    除かないと、改行や制御文字の入った名前で設定画面の 1 行が崩れる
    """
    cleaned = "".join(char if char.isprintable() else " " for char in text)
    return cleaned if len(cleaned) <= limit else cleaned[: limit - 1] + "…"


def field_names(text: str) -> set[str] | None:
    """``text`` の埋め込みの名前 書式として読めなければ ``None``

    ``{name.attr}`` や ``{name[0]}`` の形、名前の無い ``{}`` も ``None`` にする 外から置いた
    言語パックがそれを使うと、渡した値の中身（属性）を画面へ出せてしまう
    書式の指定の中の埋め込みが :data:`SPEC_DEPTH_LIMIT` より深い物も ``None`` 深さに上限が
    無いと、``"{count:" * 2000`` のような訳で再帰が尽き、RecursionError が読み込みの外へ漏れて
    起動や設定画面が落ちる（PR #584 の Codex の指摘）
    """
    return _field_names(text, 0)


def _field_names(text: str, depth: int) -> set[str] | None:
    if depth > SPEC_DEPTH_LIMIT:
        return None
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
            inner = _field_names(spec, depth + 1)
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
        if len(files) > FOLDER_FILE_LIMIT:
            raise PackError(
                tr(
                    "フォルダの中の .json が多すぎる（{count} 個 {limit} 個まで）",
                    count=len(files),
                    limit=FOLDER_FILE_LIMIT,
                )
            )
    else:
        files = [path]
    # 読む前に合計の大きさを見る 1 つずつの上限だけでは、上限近くのファイルを並べられると
    # 起動画面の前に数百 MB を読む
    total = 0
    for item in files:
        try:
            total += item.stat().st_size
        except OSError as exc:
            raise PackError(
                tr(
                    "{file} を読めない: {reason}",
                    file=shorten(item.name),
                    reason=exc.strerror or exc,
                )
            ) from exc
    if total > PACK_SIZE_LIMIT:
        raise PackError(tr("言語パックが大きすぎる（合わせて {size} KB）", size=total // 1024))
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
                    name=shorten(item.name),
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
    # 訳が 1 つも無いかは言語パックの単位で見る フォルダの中に雛形をそのまま置いたファイルが
    # 1 つあるだけで、訳したほかのファイルまで飛ばさない
    if not messages:
        raise PackError(tr("{file} に訳した文言が 1 つも無い", file=shorten(path.name)))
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
    candidates = [entry for entry in entries if entry.is_dir() or entry.suffix.lower() == ".json"]
    if len(candidates) > PACK_LIMIT:
        # 上限を超えた分は 1 行にまとめる 1 つずつ並べると、数百置いた人の設定画面が理由で埋まる
        skipped.append(
            SkippedPack(
                candidates[PACK_LIMIT],
                tr(
                    "言語パックは {limit} 個までしか読まない（ほか {count} 個は読まなかった）",
                    limit=PACK_LIMIT,
                    count=len(candidates) - PACK_LIMIT,
                ),
            )
        )
    for entry in candidates[:PACK_LIMIT]:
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
                        name=shorten(first.origin.name),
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
                tr("{file} が大きすぎる（{size} KB）", file=shorten(path.name), size=size // 1024)
            )
        raw = path.read_bytes()
    except OSError as exc:
        raise PackError(
            tr("{file} を読めない: {reason}", file=shorten(path.name), reason=exc.strerror or exc)
        ) from exc
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise PackError(tr("{file} が UTF-8 で書かれていない", file=shorten(path.name))) from exc
    try:
        data = json.loads(text, object_pairs_hook=_unique_pairs)
    except _DuplicateKeyError as exc:
        raise PackError(
            tr("{file} に同じ鍵が 2 回ある: {key}", file=shorten(path.name), key=shorten(exc.key))
        ) from exc
    # 4300 桁を超える数・深すぎる入れ子は JSONDecodeError ではない形で来る
    except (ValueError, RecursionError) as exc:
        raise PackError(tr("{file} が JSON として読めない", file=shorten(path.name))) from exc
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
    where = shorten(path.name)
    if not isinstance(data, dict):
        raise PackError(tr("{file} の一番外が {{ }} の形ではない", file=where))
    unknown = sorted(str(key) for key in data if key not in _PACK_KEYS)
    if unknown:
        raise PackError(
            tr(
                "{file} に知らない項目がある（{keys}） 言語パックは文言だけを持つ",
                file=where,
                keys=_listed(unknown),
            )
        )
    version_of_format = data.get("format")
    if version_of_format != FORMAT or isinstance(version_of_format, bool):
        raise PackError(
            tr(
                "{file} の format が {FORMAT} ではない（{version_of_format}）",
                file=where,
                FORMAT=FORMAT,
                version_of_format=shorten(repr(version_of_format)),
            )
        )
    language = data.get("language")
    if not isinstance(language, str) or not _is_language(language):
        raise PackError(tr("{file} の language が言語の名前（en や pt-BR）ではない", file=where))
    name = data.get("name")
    # 制御文字（改行など）は空白にしてから確かめる 設定画面の選択肢と窓の 1 行を崩さない
    if isinstance(name, str):
        name = " ".join("".join(c if c.isprintable() else " " for c in name).split())
    if not isinstance(name, str) or not name or len(name) > _NAME_LIMIT:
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
            raise PackError(tr("{file} の訳が文字ではない: {key}", file=where, key=shorten(key)))
        if not value:
            # 空の訳は「まだ訳していない」 雛形をそのまま置いた人の画面を空白だらけにしない
            continue
        if not _fits(key, value):
            dropped.append(key)
            continue
        table[key] = value
    return language, name, version, table, dropped


def _fits(source: str, translated: str) -> bool:
    """訳の埋め込みが元の文の埋め込みに収まるか

    元の文に無い名前を使う訳は、埋めるときに必ず落ちる 属性や添字を使う訳は、渡した値の中身を
    画面へ出せてしまう 書式の指定の幅や精度が 4 桁以上の訳は、埋めるたびに巨大な文字列を作る
    （``{name:>9223372036854775807}`` で MemoryError） どれも読む時点で外す

    元の文に埋め込みが無いのに ``{{`` ``}}`` を書いた訳も外す 値を渡さない文言は埋めずに
    そのまま出すので、波括弧が 2 つずつ画面に出る

    元の文に無い ``<`` を書いた訳も外す 補足（setToolTip）などは文字の飾り（HTML）として読まれ、
    ``<img src="//host/share/a.png">`` のような訳で、補足を出すたびに共有の場所の画像を
    読みに行ける 元の文に ``<`` がある文言（本体が飾りを使う所）は本体の訳と同じに扱う
    """
    try:
        wanted = field_names(source)
        used = field_names(translated)
    # 深さの上限で止めているが、念のため再帰の尽きも不正な訳として外す 漏れると言語パック
    # 1 つで起動が落ちる
    except RecursionError:
        return False
    if used is None or not _specs_are_small(source, translated):
        return False
    if "<" in translated and "<" not in source:
        return False
    if not wanted:
        if ("{{" in translated or "}}" in translated) and "{{" not in source:
            return False
        return not used
    return used <= wanted


def _specs_are_small(source: str, translated: str) -> bool:
    """訳の書式の指定が小さいか 元の文と同じ指定ならそのまま認める（本体が書いた物）"""
    try:
        theirs = [spec for _l, name, spec, _c in string.Formatter().parse(translated) if name]
        ours = {spec for _l, name, spec, _c in string.Formatter().parse(source) if name}
    except ValueError:
        return False
    for spec in theirs:
        if not spec or spec in ours:
            continue
        # 書式の指定の中の埋め込み（``{value:{width}}``）は、元の文に同じ形が無ければ認めない
        # 渡した値で幅を決められると、上限を見られない
        if "{" in spec or _SPEC_DIGITS.search(spec):
            return False
    return True


def _is_language(value: str) -> bool:
    return len(value) <= LANGUAGE_LENGTH_LIMIT and _LANGUAGE_PATTERN.fullmatch(value) is not None


def _listed(items: list[str], shown: int = 3) -> str:
    """飛ばした理由に並べる名前 多ければ「ほか N 件」にまとめ、1 つずつ短く切る"""
    head = ", ".join(shorten(item) for item in items[:shown])
    rest = len(items) - shown
    return head if rest <= 0 else tr("{head} ほか {count} 件", head=head, count=rest)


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
    if isinstance(value, str) and (value == SOURCE_LANGUAGE or _is_language(value)):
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
