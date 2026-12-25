"""互換性の穴を記録する

AviUtl の ``obj`` API は広く、全部を一度に実装することはできない 大事なのは
「動かない」ことではなく、**何が足りなくて動かないのかが分かること**

スクリプトが未対応の関数を呼んだら、落とさずに記録して先へ進む あとで一覧を
見れば、実際に使われている API が使用回数つきで並ぶので、次に何を実装すべきかを
勘ではなくデータで決められる
"""

from __future__ import annotations

import threading
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

__all__ = [
    "AVIUTL_OBJ_NAMES",
    "FIELD_LUA_KEPT_STATE",
    "FIELD_LUA_TAG",
    "FIELD_LUA_UNCOPIED",
    "FIELD_LUA_UNKNOWN_FILTER",
    "KNOWN_RECORDS",
    "NO_RECORDS",
    "CompatibilityReport",
    "RecordPlace",
    "RecordTarget",
    "ReportRecords",
    "ScriptFailure",
    "at_clip",
    "at_effect",
    "current_target",
    "current_work",
    "field_lua_item_record",
    "field_lua_origin",
    "from_field_lua",
    "global_report",
    "is_field_lua_record",
    "is_known_record",
    "rendering",
    "set_work_marker",
    "start_field_lua_origin",
    "summary_of",
]


#: :meth:`CompatibilityReport.records` の写し（未実装の API・制御文字・失敗）
#: 管を越えて渡せる形（文字と数だけ）にしてある
ReportRecords = tuple[
    tuple[tuple[str, int], ...], tuple[tuple[str, int], ...], tuple[tuple[str, str], ...]
]

#: 記録が無いときの写し
NO_RECORDS: ReportRecords = ((), (), ())


@dataclass(frozen=True, slots=True)
class RecordPlace:
    """作品の欄の Lua の記録を書いた所（:meth:`CompatibilityReport.records` の ``target``）

    欄の Lua の記録は画面の画素から作れるので、AI へは確かめた作品とフレームで出た物だけを送る
    印が無いと、今のフレームを送ってよいと確かめても、先に別のフレームや前の作品で出た記録まで
    一緒に送る（PR #649 の 30 回目のレビュー）
    """

    #: 作品の印（:func:`set_work_marker` 作品を開き直すと替わる） 置いていなければ ``None``
    work: object
    #: 描いた時刻（:func:`rendering` 描く側の根のフレーム） 描く外で書いた記録は ``None``
    frame: int | None
    #: 走らせていたクリップと欄（:func:`at_clip`・:func:`at_effect`） 分からなければ空
    clip: str = ""
    effect: str = ""


#: 送る記録を絞る対象 （作品の印, フレーム）
RecordTarget = tuple[object, int]


@dataclass(frozen=True, slots=True)
class ScriptFailure:
    """スクリプトの実行が失敗した記録"""

    script: str
    message: str


@dataclass
class CompatibilityReport:
    """未対応 API と失敗の記録

    複数のスクリプトが描画スレッドから同時に触るので、数える処理だけ錠を掛ける
    """

    #: 呼ばれた未対応 API の名前と回数
    missing: Counter[str] = field(default_factory=Counter)
    #: 解釈できなかった制御文字
    controls: Counter[str] = field(default_factory=Counter)
    #: 実行時の失敗 同じものが何度も出るので、最初の 1 件だけ残す
    failures: dict[str, ScriptFailure] = field(default_factory=dict)
    #: 消した回数 覚えた記録を器へ 1 度だけ伝える所（汎用プラグインの読めなかった
    #: 理由など）が、消されたことに気付いて伝え直すのに使う
    cleared: int = 0
    #: 作品の欄の Lua の記録ごとの、書いた所と回数（（種類, 記録の文） → 所 → 回数）
    #: 種類は ``missing``・``controls``・``failures`` 送る記録を絞るのに使う（:meth:`records`）
    places: dict[tuple[str, str], Counter[RecordPlace]] = field(default_factory=dict)
    #: 作品の欄の Lua の失敗の本文 書いた所ごとに最初の 1 件（スクリプト名 → 所 → 本文）
    #: ``failures`` はスクリプト名ごとに最初の 1 件だけなので、それを送ると、今の対象で同じ名前の
    #: 失敗が起きた時に、別のフレームや前の作品で取った本文（そこの画素から作れる）が出る
    #: 持つ所の数は :data:`MAX_PLACES` まで（書いた所の数え方と同じ上限）
    failure_texts: dict[str, dict[RecordPlace, str]] = field(default_factory=dict)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # 書く所では出どころ（:func:`field_lua_origin`）を見て印を付ける 呼ぶ所ごとに印を
    # 付けると、付け忘れた所（後で効果へ写すときの記録など）から印の無い記録が漏れる

    def note_missing(self, name: str) -> None:
        name = _tagged(name)
        place = _place()
        with self._lock:
            name = _bounded(self.missing, name)
            self.missing[name] += 1
            self._note_place("missing", name, place)

    def note_control(self, line: str) -> None:
        line = _tagged(line)
        place = _place()
        with self._lock:
            line = _bounded(self.controls, line)
            self.controls[line] += 1
            self._note_place("controls", line, place)

    def note_failure(self, script: str, message: str) -> None:
        script = _tagged(script)
        place = _place()
        with self._lock:
            self.failures.setdefault(script, ScriptFailure(script, message))
            self._note_place("failures", script, place)
            if place is not None and is_field_lua_record(script):
                texts = self.failure_texts.setdefault(script, {})
                if place not in texts and len(texts) < MAX_PLACES:
                    texts[place] = message

    def _note_place(self, kind: str, key: str, place: RecordPlace | None) -> None:
        """欄の Lua の記録の書いた所を数える 錠の中で呼ぶ 所の数は記録ごとに上限まで

        上限を越えた所は覚えない その所では送る物に入らない（送らない側へ寄る）
        """
        if place is None or not is_field_lua_record(key):
            return
        seen = self.places.setdefault((kind, key), Counter())
        if place in seen or len(seen) < MAX_PLACES:
            seen[place] += 1

    def clear(self) -> None:
        with self._lock:
            self.missing.clear()
            self.controls.clear()
            self.failures.clear()
            self.places.clear()
            self.failure_texts.clear()
            self.cleared += 1

    @property
    def is_empty(self) -> bool:
        return not (self.missing or self.controls or self.failures)

    def summary(self) -> str:
        """1 行の要約 ステータスバーに出す"""
        with self._lock:
            return summary_of(len(self.missing), len(self.controls), len(self.failures))

    def merge(self, records: ReportRecords) -> None:
        """:meth:`records` の写しを足し込む

        別のプロセスで書き出した子の記録を親へ戻すのに使う（#453） 子の記録は子が終わると
        消えるので、足し込まないと書き出しで素通しになった効果の原因が親の一覧に残らない
        上限（:data:`MAX_KINDS`）はここでも守る 子と親の種類を合わせると上限を超えうる
        印（:data:`FIELD_LUA_TAG`）は文字に入っているので、そのまま足せば出どころも残る
        ここでは出どころを見て足さない 子の記録の出どころは子が書いたときに決まっている
        """
        missing, controls, failures = records
        with self._lock:
            for name, count in missing:
                self.missing[_bounded(self.missing, name)] += count
            for line, count in controls:
                self.controls[_bounded(self.controls, line)] += count
            for script, message in failures:
                self.failures.setdefault(script, ScriptFailure(script, message))

    def records(self, target: RecordTarget | None = None) -> ReportRecords:
        """記録の写し（未実装の API・制御文字は多い順、失敗はスクリプトと文）

        AI が読む口（#352）が使う 3 つを同じ錠の中で写す 錠の外で辞書を辿ると、描く裏の
        スレッドが同じときに数え足して「辿る間に大きさが変わった」で落ちる

        ``target``（作品の印とフレーム）を渡すと、作品の欄の Lua の記録はその作品のそのフレームで
        書いた物だけを残し、回数もそこで書いた分だけにする 書いた所の分からない物（書き出しの
        子から戻った記録・上限を越えた所）は残さない ほかの記録はそのまま
        """
        with self._lock:
            missing = self.missing.most_common()
            controls = self.controls.most_common()
            failures = [(f.script, f.message) for f in self.failures.values()]
            if target is None:
                return tuple(missing), tuple(controls), tuple(failures)

            def count(kind: str, key: str, total: int) -> int:
                if not is_field_lua_record(key):
                    return total
                seen = self.places.get((kind, key), Counter())
                return sum(
                    times
                    for place, times in seen.items()
                    if place.work == target[0] and place.frame == target[1]
                )

            kept_missing = [(name, count("missing", name, n)) for name, n in missing]
            kept_controls = [(line, count("controls", line, n)) for line, n in controls]
            # 欄の Lua の失敗の本文は、対象で取れた物だけを出す 無ければ空（名前だけ送る）
            kept_failures = [
                (script, self._failure_text(script, message, target))
                for script, message in failures
                if count("failures", script, 1) > 0
            ]
        return (
            tuple(sorted(((k, n) for k, n in kept_missing if n > 0), key=lambda row: -row[1])),
            tuple(sorted(((k, n) for k, n in kept_controls if n > 0), key=lambda row: -row[1])),
            tuple(kept_failures),
        )

    def _failure_text(self, script: str, message: str, target: RecordTarget) -> str:
        """送る対象 ``target`` で取れた失敗の本文 錠の中で呼ぶ 欄の Lua の物でなければそのまま"""
        if not is_field_lua_record(script):
            return message
        for place, text in self.failure_texts.get(script, {}).items():
            if place.work == target[0] and place.frame == target[1]:
                return text
        return ""

    def lines(self) -> tuple[str, ...]:
        """一覧に出す行 多い順に並べる"""
        with self._lock:
            rows = [f"{name} — {count} 回" for name, count in self.missing.most_common()]
            rows.extend(f"{line} — {count} 回" for line, count in self.controls.most_common())
            rows.extend(f"{f.script}: {f.message}" for f in self.failures.values())
        return tuple(rows)


#: AviUtl のスクリプトから見える ``obj`` の名前（関数と値） AviUtl と AviUtl2 の決まった名前で、
#: アプリ側が持つ一覧（:mod:`~sashimono.compat.aviutl.objapi` が受ける名前もすべて入る 試験が見る）
#:
#: 互換性レポートを AI へ送るとき、記録の文がこれと決まった形（:data:`KNOWN_RECORDS`）に
#: ちょうど一致する物だけは、利用者の文字が入る余地が無いのでそのまま送る（#391） 記録の文は
#: 作品の中の名前や debug_print の文や場所を持ちうるので、ほかは送らない設定なら伏せる
#: 一致を見るので、ここへ足す名前は固定の文字だけにする（作品やスクリプトから組み立てない）
AVIUTL_OBJ_NAMES: frozenset[str] = frozenset(
    {
        # 関数
        "mes",
        "effect",
        "draw",
        "drawpoly",
        "load",
        "setfont",
        "getfont",
        "rand",
        "setoption",
        "getoption",
        "getvalue",
        "setanchor",
        "getaudio",
        "filter",
        "copybuffer",
        "getpixel",
        "putpixel",
        "copypixel",
        "pixeloption",
        "getpixeldata",
        "putpixeldata",
        "getinfo",
        "interpolation",
        "getpoint",
        "module",
        "pixelshader",
        "computeshader",
        "clearbuffer",
        "multiobject",
        "text",
        # 変えられる値
        "ox",
        "oy",
        "oz",
        "rx",
        "ry",
        "rz",
        "cx",
        "cy",
        "cz",
        "zoom",
        "alpha",
        "aspect",
        "sx",
        "sy",
        "sz",
        # 読むだけの値
        "x",
        "y",
        "z",
        "w",
        "h",
        "screen_w",
        "screen_h",
        "framerate",
        "frame",
        "time",
        "totalframe",
        "totaltime",
        "layer",
        "index",
        "num",
        "track0",
        "track1",
        "track2",
        "track3",
        "check0",
        "id",
        "effect_id",
        "objectindex",
    }
)
#: 作品の欄の Lua を、走らせる前の ``obj`` の控えを写せず（Lua のメモリや深さの上限）走らせなかった
#: 控えが無いまま走らせると、止まったときに戻せない
FIELD_LUA_UNCOPIED = "スクリプト制御（控えを写せず走らせなかった）"
#: 止まった欄の Lua を戻した後も、``obj.setoption`` の値に関数かコルーチンが残る その中の状態
#: （上値・止まった所）は写せないので、止まった欄が進めた分は後ろの欄へそのまま渡る
FIELD_LUA_KEPT_STATE = "スクリプト制御（止まった欄が obj.setoption の関数の中を変えた分は戻らない）"

#: 記録の文のうち、決まった名前だけで組み立てた物（``obj.名前`` と ``obj.名前 への代入``
#: :mod:`~sashimono.compat.aviutl.objapi` が書く形）
KNOWN_RECORDS: frozenset[str] = frozenset(
    {f"obj.{name}" for name in AVIUTL_OBJ_NAMES}
    | {f"obj.{name} への代入" for name in AVIUTL_OBJ_NAMES}
)


def summary_of(missing: int, controls: int, failures: int) -> str:
    """記録の種類の数から作る 1 行の要約（:meth:`CompatibilityReport.summary`）

    AI へ渡す前に一部の行を除いたとき（:func:`is_field_lua_record`）も同じ形で作り直す
    除く前の要約を渡すと、除いた行の種類の数がそこから読める
    """
    if not (missing or controls or failures):
        return "未対応の呼び出しはありません"
    parts = []
    if missing:
        parts.append(f"未実装 API {missing} 種")
    if controls:
        parts.append(f"未対応の制御文字 {controls} 種")
    if failures:
        parts.append(f"失敗 {failures} 件")
    return "、".join(parts)


#: 作品の欄に書いた Lua（スクリプト制御 #594）が書いた記録の頭に付ける印
#: 欄の Lua は ``obj.getpixel`` や ``obj.copybuffer(…, "frm")`` で画面の画素を読める 読んだ値を
#: ``debug_print`` や ``error`` の文、``obj`` の名前、呼ぶ回数へ埋めると、記録を通って AI へ
#: 絵が届く 印を付けておけば、絵を送らない人の所では AI へ渡す前に行ごと除ける
#: （:mod:`sashimono.ai.operations` の互換性レポート） 名前と回数の両方に埋められるので、
#: 決まった形の記録だけに絞っても回数から漏れる
FIELD_LUA_TAG = "［作品の欄の Lua］"


#: 作品の欄の Lua が ``obj.effect`` へ表に無いフィルタの名前を渡したときの記録
#: 名前は Lua が組み立てられる（読んだ画素の値を入れられる）ので、決まった文だけを書く
FIELD_LUA_UNKNOWN_FILTER = "obj.effect（欄の Lua の未対応のフィルタ）"

#: いま書く記録の出どころが作品の欄の Lua か 描画のスレッドごとに分かれる
_FIELD_LUA: ContextVar[bool] = ContextVar("field_lua", default=False)

#: いま描いている根のフレーム・走らせているクリップと欄（:class:`RecordPlace`）
_FRAME: ContextVar[int | None] = ContextVar("report_frame", default=None)
_CLIP: ContextVar[str] = ContextVar("report_clip", default="")
_EFFECT: ContextVar[str] = ContextVar("report_effect", default="")
#: 描いている作品の印（:func:`rendering`） 置いていなければ ``_UNSET``
_UNSET = object()
_WORK: ContextVar[object] = ContextVar("report_work", default=_UNSET)

#: 作品の欄の Lua の記録 1 件ごとに覚える、書いた所の数の上限 フレームごとに増えるので、
#: 長い作品を流し見るだけで記録が膨らまないようにする
MAX_PLACES = 256


def _no_work() -> object:
    return None


#: 今の作品の印を返す関数（:func:`set_work_marker`）
_work_marker: Callable[[], object] = _no_work


def set_work_marker(marker: Callable[[], object]) -> None:
    """今の作品の印を返す関数を置く 画面は開いている作品と開き直した回数を返す

    記録には書いた時の印が付き、送るときは今の印と同じ物だけを送る（作品を替えたら前の作品の
    記録は送らない） 置かなければ印は ``None`` で、作品で分けない
    """
    global _work_marker
    _work_marker = marker


def current_work() -> object:
    """今の作品の印（:func:`set_work_marker`）"""
    return _work_marker()


def current_target(frame: int) -> RecordTarget:
    """今の作品の ``frame`` を送る対象（:meth:`CompatibilityReport.records`）"""
    return (_work_marker(), frame)


def _scoped(variable: ContextVar[Any], value: Any) -> Iterator[None]:
    token = variable.set(value)
    try:
        yield
    finally:
        variable.reset(token)


@contextmanager
def rendering(frame: int, work: object = _UNSET) -> Iterator[None]:
    """この中で書く記録は、作品 ``work`` の根のフレーム ``frame`` を描いた時の物

    描く側の 1 フレームの入口で使う ``work`` は描く作品を受け取った時の印（:func:`current_work`）
    書く時に今の印を引くと、作品を開き直した直後に前の作品を描き終えた記録へ新しい作品の印が付き、
    前の作品で出た記録を今の作品の物として送る
    """
    token = _WORK.set(work)
    try:
        yield from _scoped(_FRAME, frame)
    finally:
        _WORK.reset(token)


@contextmanager
def at_clip(clip: str) -> Iterator[None]:
    """この中で書く記録は、クリップ ``clip`` の効果を走らせた時の物"""
    yield from _scoped(_CLIP, clip)


@contextmanager
def at_effect(effect: str) -> Iterator[None]:
    """この中で書く記録は、欄 ``effect`` を走らせた時の物"""
    yield from _scoped(_EFFECT, effect)


def _place() -> RecordPlace | None:
    """いま書く記録の所 欄の Lua の出どころでなければ ``None``（所を覚えない）"""
    if not from_field_lua():
        return None
    work = _WORK.get()
    if work is _UNSET:
        work = _work_marker()
    return RecordPlace(work, _FRAME.get(), _CLIP.get(), _EFFECT.get())


@contextmanager
def field_lua_origin(active: bool = True) -> Iterator[None]:
    """この中で書く記録の出どころを作品の欄の Lua にする（``active`` が偽なら変えない）

    別の記録へ分けず、同じ記録へ印を付けて書く 書き出しの子のプロセスの記録は文字と数だけで
    親へ戻る（:meth:`CompatibilityReport.merge`）ので、印も文字に入れておけば戻った後も
    見分けられる 人が見る一覧にも、どの記録が欄の Lua の物かが出る
    欄の Lua の実行の中（:meth:`~sashimono.compat.aviutl.runtime.LuaScriptRuntime.run`）と、
    欄の Lua が積んだ ``obj.effect`` の要求を後で効果へ写すとき（``EffectRequest.field_lua``）に使う
    """
    if not active:
        yield
        return
    token = _FIELD_LUA.set(True)
    try:
        yield
    finally:
        _FIELD_LUA.reset(token)


def start_field_lua_origin() -> Callable[[], None]:
    """ここから後に書く記録の出どころを作品の欄の Lua にする 返す関数で元へ戻す

    実行の途中から出どころを変えるとき（欄の Lua が描いた画面を配布スクリプトが読んだ所から）
    に使う ``with`` で包めない所のための :func:`field_lua_origin` 戻すのは同じスレッドで、
    後に始めた物から先に戻す
    """
    token = _FIELD_LUA.set(True)
    return lambda: _FIELD_LUA.reset(token)


def from_field_lua() -> bool:
    """いま書く記録の出どころが作品の欄の Lua か（:func:`field_lua_origin`）"""
    return _FIELD_LUA.get()


def field_lua_item_record(name: str) -> str:
    """作品の欄の Lua が積んだ要求を写すときに書く、決まった記録 ``name`` は表にあるフィルタ名

    項目の名前や値は Lua が組み立てられるので、写したときの記録の文（``ぼかしの項目: …``）を
    そのまま書かない 印があっても、映像の絵を送ってよい人の所では AI へ渡るため
    """
    return f"obj.effect({name})（欄の Lua の未対応の項目）"


def is_field_lua_record(text: str) -> bool:
    """作品の欄の Lua が書いた記録か（:data:`FIELD_LUA_TAG`）"""
    return text.startswith(FIELD_LUA_TAG)


def _tagged(text: str) -> str:
    """出どころが作品の欄の Lua なら印を付ける 2 重には付けない"""
    if from_field_lua() and not is_field_lua_record(text):
        return FIELD_LUA_TAG + text
    return text


def is_known_record(text: str) -> bool:
    """記録の文が、アプリ側の決まった名前とちょうど一致するか（利用者の文字が入らない）"""
    return text in KNOWN_RECORDS


#: 記録する種類の上限と、1 件の長さの上限 名前はスクリプトが決められる
#: （``debug_print`` の中身、``obj.effect`` の名前など） ループで毎回違う名前を
#: 出されると、記録だけでメモリを使い切る
MAX_KINDS = 500
MAX_NAME = 200
#: 上限を超えた分をまとめて数える行
OVERFLOW = "（記録の種類が多すぎるため、ほかは省略）"


def _bounded(counter: Counter[str], name: str) -> str:
    """上限の中の名前 越えたら出どころごとの省略の行

    上限は出どころ（:data:`FIELD_LUA_TAG`）ごとに数える 1 つに数えると、欄の Lua が種類を
    使い切って配布スクリプトの記録まで省略の行に入る 省略の行にも印を付ける 付けないと、
    欄の Lua が数を埋めた行が絵を送らない人の所でも AI へ渡る
    """
    name = name[:MAX_NAME]
    if name in counter:
        return name
    field_lua = is_field_lua_record(name)
    if len(counter) >= MAX_KINDS:
        same = sum(1 for key in counter if is_field_lua_record(key) == field_lua)
        if same >= MAX_KINDS:
            return FIELD_LUA_TAG + OVERFLOW if field_lua else OVERFLOW
    return name


#: アプリ全体で 1 つ スクリプトはどこから走っても同じ場所へ記録する
global_report = CompatibilityReport()
