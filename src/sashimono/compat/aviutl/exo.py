"""AviUtl のオブジェクトファイル（``.exo``）とエイリアス（``.exa`` ``.object``）を読む

どちらも INI に似た形で、節の名前が構造を表す

- ``[exedit]`` — 全体の設定（解像度・フレームレート）
- ``[0]`` ``[1]`` … — オブジェクト 1 つ
- ``[0.0]`` ``[0.1]`` … — そのオブジェクトに積まれたフィルタ 1 つ

エイリアスは中身がほぼ同じで、ふつうはオブジェクト 1 つ分だけが入っている 同じ読み手で
扱えるので、区別せずに読んでから使う側で解釈する AviUtl2 で複数を選んで保存した物だけは
``[0]`` ``[1]`` と番号で並び、レイヤーが 0 始まりになる（:func:`_from_zero_layers`）

世代が 2 つある 読み方が変わるのは次の 4 点だけで、あとは同じ

============  =======================  ==============================
              AviUtl1 (``.exa``)       AviUtl2 (``.object``)
============  =======================  ==============================
節の名前      ``[vo]`` ``[vo.1]``      ``[Object]`` ``[Object.1]``
要素の名前    ``_name=テキスト``       ``effect.name=テキスト``
区間          ``length=64``            ``frame=0,179``
テキスト欄    UTF-16LE の 16 進        素のまま（改行は ``\\n``）
============  =======================  ==============================

AviUtl1 の ``.exo`` は ``[0]`` ``[0.1]`` と番号で書き、区間を ``start=`` ``end=`` で持つ
``.exa`` の節の名前と区間の書き方は、配布されている ``.exa`` 67 本から読んだ
（sigma_aviutl_scripts・PSDToolKit・localfont2・FPS カウンタ）

開始フレームの数え方も違う（1 始まり／0 始まり） ここで **0 始まりに揃えて**
から返す 使う側が世代を気にしなくて済むようにするため

ここでは**解釈しない** 値は文字列のまま持ち、内部のモデルへの対応付けは
:mod:`sashimono.compat.aviutl.mapping` が行う 分けておくと、未知のフィルタが
来ても読み込み自体は成功する
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

from sashimono.compat.aviutl.encoding import decode_utf16_hex, read_text
from sashimono.compat.aviutl.motion import Motion, from_aviutl1, parse_motion

__all__ = [
    "ALIAS_SUFFIXES",
    "LAYER_LIMIT",
    "ExoEntry",
    "ExoFile",
    "ExoObject",
    "ExoParseError",
    "build_objects",
    "load_exo",
    "parse_exo",
    "section_number",
]

#: エイリアスとして読む拡張子 ``.object`` は AviUtl2 世代のエイリアス
ALIAS_SUFFIXES = (".exa", ".exa2", ".object", ".exo", ".exo2")

#: AviUtl2 の節の名前の頭 ``[Object]`` ``[Object.1]``
_ALIAS_SECTION = "object"

#: AviUtl1 の ``.exa`` の節の名前の頭 ``[vo]`` ``[vo.0]`` は映像、``[ao]`` ``[ao.0]`` は
#: 音声、``[v.0]`` はシーンチェンジだけのエイリアス
#: 以前は数字の節しか受けず、これらを全体設定として読んでいた ファイルは開けるのに
#: オブジェクトが 0 個になり、配布物 67 本がどれも何も置かないまま通っていた
#: 1 本の中に 2 種類が混ざったものは無いので、どれもオブジェクト 0 番として扱う
_ALIAS1_SECTIONS = frozenset({"vo", "ao", "v"})

#: 英語版の AviUtl1 が書く要素の名前と、日本語版での名前
#: PSDToolKit は同じエイリアスを日本語版と英語版（``*_en.exa``）で配っており、
#: 2 本を行ごとに突き合わせると、名前だけが違い並びも値も同じだった
#: 日本語の名前へ寄せておくと、写す側は 1 つの対応表で済む
_ENGLISH_NAMES: dict[str, str] = {
    "Text": "テキスト",
    "Standard drawing": "標準描画",
    "Custom object": "カスタムオブジェクト",
    "Animation effect": "アニメーション効果",
    "Audio file": "音声ファイル",
    "Standard playback": "標準再生",
}

#: 英語版の項目名 要素ごとに引く（同じ英語が別の要素で別の意味を持ちうるため）
#: どれも上と同じ突き合わせで、日本語版の同じ行にあった名前
_ENGLISH_KEYS: dict[str, dict[str, str]] = {
    "テキスト": {
        "Size": "サイズ",
        "vDisplay": "表示速度",
        "1char1obj": "文字毎に個別オブジェクト",
        "Show on motion coordinate": "移動座標上に表示する",
        "Automatic scrolling": "自動スクロール",
    },
    "標準描画": {"Zoom%": "拡大率", "Clearness": "透明度", "Rotation": "回転"},
    "音声ファイル": {
        "Playback position": "再生位置",
        "vPlay": "再生速度",
        "Loop playback": "ループ再生",
        "Sync with video files": "動画ファイルと連携",
    },
    "標準再生": {"Volume": "音量", "Left-Right": "左右"},
}


#: レイヤーの番号の上限 越える物は読まずに断る
#:
#: 置く側はレイヤーの番号までトラックを作る（間が空いていても埋める） ``layer=1000000000`` の
#: 1 行で 10 億本のトラックを作りに行き、読み込みが止まる（PR #590 の Sourcery の指摘）
#: 手元の実物（本人の .aup2 22 本・AviUtl2 のエイリアス）は多くて 6 本目で、この値は人の作る
#: 物では届かない
LAYER_LIMIT = 10_000

#: 節の番号として読む桁の上限 Python の int は 4300 桁を越える文字を断り、ValueError が
#: 読み込みの外へ漏れる（PR #590 の Sourcery の指摘）
_SECTION_DIGITS = 9


def section_number(text: str) -> int | None:
    """節の名前の番号を読む 番号でなければ ``None``

    ``str.isdigit`` は ``²`` のような ASCII の外の数字も真にし、``int`` はそれを断る
    ASCII の 0〜9 だけを、桁の上限まで受ける
    """
    if not text or len(text) > _SECTION_DIGITS or not (text.isascii() and text.isdigit()):
        return None
    return int(text)


class ExoParseError(ValueError):
    """``.exo`` / ``.exa`` として読めない"""


@dataclass(frozen=True, slots=True)
class ExoEntry:
    """オブジェクトに積まれた 1 つの要素

    先頭の 1 つは中身（テキスト・動画・図形など）で、以降がフィルタ 最後は
    ふつう ``標準描画`` か ``拡張描画`` になる
    """

    #: ``_name`` / ``effect.name`` の値 ``テキスト`` ``標準描画`` など
    name: str
    params: dict[str, str] = field(default_factory=dict)
    #: ``1`` か ``2`` テキスト欄の入り方とパラメータ名がこれで変わる
    generation: int = 1

    def number(self, key: str, default: float = 0.0) -> float:
        """数値として読む 読めなければ ``default``

        動きの付いた項目（``X=0,300,直線移動,0``）は先頭の値を返す
        以前はここで例外になり、既定値へ落ちて黙って消えていた
        """
        raw = self.params.get(key)
        if raw is None:
            return default
        try:
            return float(raw)
        except ValueError:
            motion = parse_motion(raw)
            return motion.first if motion is not None else default

    def motion(self, *keys: str) -> Motion | None:
        """動きの付いた項目として読む 名前が世代で違うものは順に試す"""
        for key in keys:
            raw = self.params.get(key)
            if raw is not None:
                found = parse_motion(raw)
                if found is not None:
                    return found
        return None

    def integer(self, key: str, default: int = 0) -> int:
        raw = self.params.get(key)
        if raw is None:
            return default
        try:
            return int(float(raw))
        # 1e400 や inf は float で無限大になり、int が OverflowError で断る ValueError だけを
        # 受けると、桁の大きい値を書いた .exo 1 つで読み込みごと落ちる（#515）
        except (ValueError, OverflowError):
            return default

    def text(self, key: str = "") -> str:
        """テキスト欄を読む

        AviUtl1 は UTF-16LE の 16 進、AviUtl2 は素のまま入っている 後者は
        改行が ``\\n`` の 2 文字として書かれているので、そこだけ戻す
        """
        if self.generation >= 2:
            raw = self.params.get(key or "テキスト", "")
            return _unescape(raw)
        stored = self.params.get(key or "text")
        return decode_utf16_hex(stored) if stored else ""

    def value(self, *keys: str, default: str = "") -> str:
        """名前が世代で違う項目を、どちらの名前でも引く"""
        for key in keys:
            found = self.params.get(key)
            if found is not None:
                return found
        return default

    def numeric(self, *keys: str, default: float = 0.0) -> float:
        for key in keys:
            if key in self.params:
                return self.number(key, default)
        return default


@dataclass(frozen=True, slots=True)
class ExoObject:
    """タイムライン上の 1 オブジェクト"""

    index: int
    #: 開始・終了フレーム **0 始まりに揃えてある**（終端は含む側）
    #: AviUtl1 の ``start=1`` も AviUtl2 の ``frame=0,…`` もここでは 0 になる
    start: int
    end: int
    #: 開始・中間点・終了のフレーム（0 始まり） 中間点が無ければ開始と終了の 2 つ
    #: AviUtl2 は ``frame=244,333,423`` のように中間点も同じ行に書く
    #: トラックバーの値はこの点の数だけ並ぶので、動きを読むときに対で使う
    points: tuple[int, ...] = ()
    layer: int = 1
    group: int = 0
    overlay: int = 1
    camera: int = 0
    #: グループ制御に動かされるか（AviUtl2 の見出しの ``group.control`` 外した物だけ 0 と書く）
    group_target: bool = True
    entries: tuple[ExoEntry, ...] = ()
    #: ファイルが区間を書いていたか エイリアスは書かないことがある
    span_given: bool = True

    @property
    def duration(self) -> int:
        """フレーム数 AviUtl の終端は含む側なので 1 足す"""
        return max(1, self.end - self.start + 1)

    def relative_points(self) -> tuple[int, ...]:
        """中間点をクリップ先頭からのフレームで 動きのキーフレームを置く位置"""
        points = self.points or (self.start, self.end)
        return tuple(point - self.start for point in points)

    @property
    def content(self) -> ExoEntry | None:
        """中身（先頭の要素）"""
        return self.entries[0] if self.entries else None

    def find(self, name: str) -> ExoEntry | None:
        return next((entry for entry in self.entries if entry.name == name), None)

    def filters(self) -> Iterator[ExoEntry]:
        """中身を除いた、積まれているフィルタ"""
        return iter(self.entries[1:])


@dataclass(frozen=True, slots=True)
class ExoFile:
    """読み込んだファイル全体"""

    settings: dict[str, str] = field(default_factory=dict)
    objects: tuple[ExoObject, ...] = ()
    #: 読み込みに使った文字コード 書き戻すときに合わせる
    encoding: str = "utf-8"
    #: ``1`` か ``2`` どちらの世代の書き方だったか
    generation: int = 1

    @property
    def width(self) -> int:
        return _as_int(self.settings.get("width"), 1920)

    @property
    def height(self) -> int:
        return _as_int(self.settings.get("height"), 1080)

    @property
    def frame_rate(self) -> tuple[int, int]:
        """``(分子, 分母)`` ``scale`` が分母"""
        rate = _as_int(self.settings.get("rate"), 30)
        scale = _as_int(self.settings.get("scale"), 1)
        return rate, max(1, scale)

    @property
    def is_alias(self) -> bool:
        """エイリアス（``.exa``）か

        エイリアスはオブジェクト 1 つ分だけを持ち、全体設定を持たない
        """
        return "width" not in self.settings and len(self.objects) <= 1


def parse_exo(text: str, *, encoding: str = "utf-8") -> ExoFile:
    """本文を読む"""
    settings: dict[str, str] = {}
    # 節ごとの値 キーは ``(オブジェクト番号, 要素番号 or None)``
    sections: dict[tuple[int, int | None], dict[str, str]] = {}
    order: list[tuple[int, int | None]] = []
    current: dict[str, str] | None = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(";"):
            continue

        if line.startswith("[") and line.endswith("]"):
            key = _section_key(line[1:-1])
            if key is None:
                current = settings
                continue
            if key not in sections:
                sections[key] = {}
                order.append(key)
            current = sections[key]
            continue

        if current is None:
            # 節の外の値 エイリアスでは先頭に置かれることがある
            current = settings
        name, separator, value = line.partition("=")
        if separator:
            current[name.strip()] = value.strip()

    generation = _generation_of(sections)
    objects = build_objects(sections, order, generation)
    if generation >= 2 and "width" not in settings:
        objects = _from_zero_layers(objects, sections)
    if not objects and not settings:
        raise ExoParseError("オブジェクトも設定も見つからない")
    return ExoFile(settings=settings, objects=objects, encoding=encoding, generation=generation)


def load_exo(path: Path) -> ExoFile:
    """ファイルを読む 文字コードは中身から判別する"""
    target = Path(path)
    try:
        text, encoding = read_text(target)
    except OSError as exc:
        raise ExoParseError(f"開けない: {target} ({exc})") from exc
    try:
        return parse_exo(text, encoding=encoding)
    except ExoParseError as exc:
        raise ExoParseError(f"{target.name}: {exc}") from exc


def _section_key(name: str) -> tuple[int, int | None] | None:
    """節の名前を ``(オブジェクト, 要素)`` へ 全体設定なら ``None``

    ``[0.1]``（AviUtl1 の ``.exo``）、``[vo.1]``（AviUtl1 の ``.exa``）、
    ``[Object.1]``（AviUtl2）を受ける 後の 2 つは物が 1 つの
    エイリアスにしか現れないので 0 番として扱う（AviUtl2 の複数入りは番号で書く）
    """
    head, separator, tail = name.partition(".")
    lowered = head.strip().lower()
    index = 0 if lowered == _ALIAS_SECTION or lowered in _ALIAS1_SECTIONS else None
    if index is None:
        index = section_number(head)
        if index is None:
            return None
    if not separator:
        return index, None
    part = section_number(tail)
    return (index, part) if part is not None else None


def _generation_of(sections: dict[tuple[int, int | None], dict[str, str]]) -> int:
    """どちらの世代で書かれているか

    要素の名前がどのキーに入っているかで決まる ``effect.name`` は AviUtl2 に
    しか無く、``_name`` は AviUtl1 にしか無い
    """
    for values in sections.values():
        if "effect.name" in values:
            return 2
        if "_name" in values:
            return 1
    return 1


def build_objects(
    sections: dict[tuple[int, int | None], dict[str, str]],
    order: list[tuple[int, int | None]],
    generation: int = 1,
) -> tuple[ExoObject, ...]:
    """節の値をオブジェクトへ AviUtl2 のプロジェクト（:mod:`~sashimono.compat.aviutl.aup2`）も
    オブジェクトの節は同じ書き方なので、ここを使い回す 2 か所に書くと区間や中間点の読み方が割れる
    """
    indices = sorted({index for index, part in order if part is None})
    if not indices:
        # 要素だけがある形（壊れたエイリアス） オブジェクト 0 として扱う
        indices = sorted({index for index, _ in order})

    # 要素の節を先にオブジェクトごとに分けておく オブジェクトごとに全部の節を見に行くと、
    # 数の 2 乗の手間になり、節の多いファイルで読み込みが止まる（PR #590 の Sourcery の指摘）
    owned: dict[int, list[int]] = {}
    for owner, part in sections:
        if part is not None:
            owned.setdefault(owner, []).append(part)

    built = []
    for index in indices:
        header = sections.get((index, None), {})
        parts = sorted(owned.get(index, ()))
        entries = tuple(_build_entry(sections[(index, part)], generation) for part in parts)
        points = _span(header, generation)
        layer = _as_int(header.get("layer"), 1)
        if layer > LAYER_LIMIT:
            raise ExoParseError(f"レイヤーの番号 {layer} が大きすぎる（{LAYER_LIMIT} まで）")
        built.append(
            ExoObject(
                index=index,
                start=points[0],
                end=points[-1],
                points=points,
                layer=layer,
                group=_as_int(header.get("group"), 0),
                overlay=_as_int(header.get("overlay"), 1),
                camera=_as_int(header.get("camera"), 0),
                group_target=_as_int(header.get("group.control"), 1) != 0,
                entries=entries,
                span_given=bool(header.keys() & {"frame", "start", "end", "length"}),
            )
        )
    return tuple(built)


def _from_zero_layers(
    objects: tuple[ExoObject, ...], sections: dict[tuple[int, int | None], dict[str, str]]
) -> tuple[ExoObject, ...]:
    """物を複数入れた AviUtl2 のエイリアスのレイヤーを 1 始まりへ揃える

    AviUtl2（v2.1.6a）は複数を選んで保存したときだけ節を番号にし、``layer=`` へ置いてあった
    レイヤーを **0 始まり**のまま書く（1・2 本目の物は 0 と 1、3・5 本目の物は 2 と 4 先頭からの
    差にはしない） そのまま読むと、写す側が 0 を 1 へ丸めるので 1 本目と 2 本目が同じレイヤーに
    重なり、1 本目のグループ制御は隣の物に届かなくなる

    物が 1 つの物は ``[Object]`` で ``layer=`` を書かないので触らない
    """
    if len(objects) < 2:
        return objects
    shifted = tuple(
        replace(obj, layer=obj.layer + 1) if "layer" in sections.get((obj.index, None), {}) else obj
        for obj in objects
    )
    top = max(obj.layer for obj in shifted)
    if top > LAYER_LIMIT:
        raise ExoParseError(f"レイヤーの番号 {top} が大きすぎる（{LAYER_LIMIT} まで）")
    return shifted


def _span(header: dict[str, str], generation: int) -> tuple[int, ...]:
    """開始・中間点・終了を 0 始まりで返す

    AviUtl1 は ``start=1`` ``end=60``（1 始まり）、AviUtl2 は ``frame=0,179``
    数え方の違いをここで吸収しておかないと、写した先が 1 フレームずれる

    AviUtl2 は中間点も同じ行に並べる（``frame=244,333,423``） 以前は 2 つ目を
    終了として読んでいたので、中間点のあるオブジェクトが 1 フレームになっていた
    """
    if generation >= 2:
        parts = [part for part in header.get("frame", "").split(",") if part.strip()]
        numbers = [_as_int(part, 0) for part in parts]
        if not numbers:
            return (0, 0)
        start = numbers[0]
        # 並びが崩れたファイルでも、前の点より手前へは戻さない
        points = [start]
        for number in numbers[1:]:
            points.append(max(points[-1], number))
        return tuple(points) if len(points) > 1 else (start, start)
    if "start" not in header and "length" in header:
        # AviUtl1 の ``.exa`` は置く場所を持たず、長さだけを ``length=64`` と書く
        # 読まないと 1 フレームのクリップになり、テンプレートとして尺を合わせられない
        return 0, max(0, _as_int(header.get("length"), 1) - 1)
    start = max(0, _as_int(header.get("start"), 1) - 1)
    return start, max(start, _as_int(header.get("end"), 1) - 1)


def _build_entry(values: dict[str, str], generation: int = 1) -> ExoEntry:
    name = values.get("effect.name") or values.get("_name", "")
    params = {key: value for key, value in values.items() if key not in ("_name", "effect.name")}
    if generation == 1:
        name = _ENGLISH_NAMES.get(name, name)
        keys = _ENGLISH_KEYS.get(name, {})
        # 移動方法の書き方も AviUtl2 の形へ揃える 値を読む側（motion）は 1 つの文法だけを知る
        params = {keys.get(key, key): from_aviutl1(value) for key, value in params.items()}
    return ExoEntry(name=name, params=params, generation=generation)


def _unescape(value: str) -> str:
    r"""AviUtl2 のテキスト欄に書かれた ``\n`` を本物の改行へ"""
    return value.replace(chr(92) + "n", chr(10)).replace(chr(92) + chr(92), chr(92))


def _as_int(value: str | None, default: int) -> int:
    if value is None:
        return default
    try:
        return int(float(value))
    # 無限大になる値（1e400・inf）は OverflowError で来る 受けないと開始や長さの欄 1 つで
    # .exo の読み込みごと落ちる（#515）
    except (ValueError, OverflowError):
        return default
