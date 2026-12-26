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

__all__ = [
    "AVIUTL_OBJ_NAMES",
    "FIELD_LUA_HELD",
    "FIELD_LUA_KEPT_STATE",
    "FIELD_LUA_PROBE_ASIDE",
    "FIELD_LUA_PROBE_SKIPPED_DLL",
    "FIELD_LUA_SPOILED",
    "FIELD_LUA_TAG",
    "FIELD_LUA_UNCOPIED",
    "FIELD_LUA_UNKNOWN_FILTER",
    "KNOWN_RECORDS",
    "NO_RECORDS",
    "Captured",
    "CompatibilityReport",
    "ReportRecords",
    "ScriptFailure",
    "capturing",
    "drawing_elsewhen",
    "field_lua_item_record",
    "field_lua_origin",
    "from_field_lua",
    "global_report",
    "is_elsewhen",
    "is_field_lua_record",
    "is_known_record",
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
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    # 書く所では出どころ（:func:`field_lua_origin`）を見て印を付ける 呼ぶ所ごとに印を
    # 付けると、付け忘れた所（後で効果へ写すときの記録など）から印の無い記録が漏れる

    # 受け取る器（:func:`capturing`）があれば、そちらへ書く 描き直しの 1 枚の記録をアプリの記録へ
    # 混ぜず、その 1 回で出た物だけを取り出すため

    def note_missing(self, name: str, count: int = 1) -> None:
        """未実装の API などを ``count`` 回呼んだと書く（回数をまとめて書く時に ``count``）"""
        name = _tagged(name)
        target = _receiver(self)
        with target._lock:
            target.missing[_bounded(target.missing, name)] += count

    def note_control(self, line: str) -> None:
        line = _tagged(line)
        target = _receiver(self)
        with target._lock:
            target.controls[_bounded(target.controls, line)] += 1

    def note_failure(self, script: str, message: str) -> None:
        script = _tagged(script)
        target = _receiver(self)
        with target._lock:
            target.failures.setdefault(script, ScriptFailure(script, message))

    def clear(self) -> None:
        with self._lock:
            self.missing.clear()
            self.controls.clear()
            self.failures.clear()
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

    def records(self) -> ReportRecords:
        """記録の写し（未実装の API・制御文字は多い順、失敗はスクリプトと文）

        AI が読む口（#352）が使う 3 つを同じ錠の中で写す 錠の外で辞書を辿ると、描く裏の
        スレッドが同じときに数え足して「辿る間に大きさが変わった」で落ちる
        """
        with self._lock:
            return (
                tuple(self.missing.most_common()),
                tuple(self.controls.most_common()),
                tuple((f.script, f.message) for f in self.failures.values()),
            )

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

#: 前の欄の Lua の後片付けに失敗したので、そのコマの残りの欄の Lua を走らせなかった記録
#: （PR #649 の 37 回目 :meth:`~sashimono.engine.render.scripts.ScriptStage.end_frame`）
FIELD_LUA_SPOILED = "スクリプト制御（前の欄の後片付けに失敗したので、このコマでは走らせなかった）"

#: AI が開いた作品の欄の Lua を止めているので走らせなかった記録
#: （:attr:`~sashimono.core.model.Project.field_lua_held` PR #649 の 40 回目のレビュー）
FIELD_LUA_HELD = (
    "スクリプト制御（AI が開いた作品なので止めている 人が開き直すか、"
    "AI が作品の欄の Lua を書くのを許すと走る）"
)

#: 止まった欄の Lua を戻した後も、``obj.setoption`` の値に関数かコルーチンが残る その中の状態
#: （上値・止まった所）は写せないので、止まった欄が進めた分は後ろの欄へそのまま渡る
FIELD_LUA_KEPT_STATE = "スクリプト制御（止まった欄が obj.setoption の関数の中を変えた分は戻らない）"

#: 記録の文のうち、決まった名前だけで組み立てた物（``obj.名前`` と ``obj.名前 への代入``
#: :mod:`~sashimono.compat.aviutl.objapi` が書く形）
KNOWN_RECORDS: frozenset[str] = frozenset(
    {f"obj.{name}" for name in AVIUTL_OBJ_NAMES}
    | {f"obj.{name} への代入" for name in AVIUTL_OBJ_NAMES}
    # 決まった文で、利用者の書いた物も画素も入らない 伏せると、文やファイル名を送らない人の
    # 所で、AI が欄の Lua の描かれない訳を読めない（PR #649 の 41 回目のレビュー）
    | {FIELD_LUA_HELD}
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

#: AI へ返す欄の Lua の記録を取る描き直しで、DLL のモジュールを読まずにおいた印
#: （PR #649 の 34 回目）
#: 描き直しでは DLL を走らせないので、DLL の値で描く配布スクリプトは画面と違う道を通りうる
#: 印が無いと、AI は描き直しの記録を画面と同じ絵の物として読む
FIELD_LUA_PROBE_SKIPPED_DLL = (
    "描き直しでは DLL のモジュール {name} を読まず、DLL の部分は走らせていない"
)

#: AI へ返す欄の Lua の記録を取る描き直しで、再生ヘッドのコマとは別の時刻を描く間に出たので外した
#: 欄の Lua の記録 回数は外した記録の件数（PR #649 の 35 回目）
FIELD_LUA_PROBE_ASIDE = (
    "描き直しで別の時刻（残像の前のコマ・止めた前の場面）を描く間に出た欄の Lua の記録は外した"
)

#: いま書く記録の出どころが作品の欄の Lua か 描画のスレッドごとに分かれる
_FIELD_LUA: ContextVar[bool] = ContextVar("field_lua", default=False)


@dataclass
class Captured:
    """:func:`capturing` が集めた記録 描いているコマの物と、ほかの時刻を描いた間の物に分ける"""

    #: 描き直したコマそのものを描く間に書いた記録
    now: CompatibilityReport = field(default_factory=CompatibilityReport)
    #: 残像などのために、ほかの時刻を描いた間に書いた記録（:func:`drawing_elsewhen`）
    aside: CompatibilityReport = field(default_factory=CompatibilityReport)


#: いま書く記録を受け取る器（:func:`capturing`） 無ければ書いた器そのもの
_RECEIVER: ContextVar[Captured | None] = ContextVar("report_receiver", default=None)

#: いま描いているのが、描くコマとは別の時刻か（:func:`drawing_elsewhen`）
_ELSEWHEN: ContextVar[bool] = ContextVar("report_elsewhen", default=False)


def is_elsewhen() -> bool:
    """いま描いているのが、描くコマとは別の時刻か（:func:`drawing_elsewhen` の中か）"""
    return _ELSEWHEN.get()


def _receiver(report: CompatibilityReport) -> CompatibilityReport:
    captured = _RECEIVER.get()
    if captured is None:
        return report
    return captured.aside if _ELSEWHEN.get() else captured.now


@contextmanager
def capturing() -> Iterator[Captured]:
    """この中で書く記録を、どの器へ書いたものも、新しい器へ集める

    AI へ欄の Lua の記録を返すとき、1 枚を描き直す間だけ使う（PR #649 の 32 回目）
    アプリの記録は溜めた物で、どのシーン・どの作品の中身・どのフレームで出たかを持たない 持ち越した
    配布スクリプトの値から後で出た物もある 描き直した 1 回の記録だけなら、今のシーンと中身と
    フレームから出た物に限られる アプリの記録へは書かないので、人の窓の記録は増えない
    描き直しは呼んだスレッドで走るので、スレッドごとの値で足りる

    1 枚を描く中でも、残像などはほかの時刻のクリップを描く その間に書いた記録は
    :attr:`Captured.aside` へ分ける（PR #649 の 35 回目） 分けないと、前のコマで欄の Lua が
    読んだ画素から作った記録を、再生ヘッドのコマの物として AI へ返す
    """
    captured = Captured()
    token = _RECEIVER.set(captured)
    try:
        yield captured
    finally:
        _RECEIVER.reset(token)


@contextmanager
def drawing_elsewhen() -> Iterator[None]:
    """この中で描くのは、描くコマとは別の時刻（残像の前のコマ・止めた前の場面）

    :func:`capturing` の中でだけ効き、書いた記録を :attr:`Captured.aside` へ分ける 外では何もしない
    """
    token = _ELSEWHEN.set(True)
    try:
        yield
    finally:
        _ELSEWHEN.reset(token)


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
