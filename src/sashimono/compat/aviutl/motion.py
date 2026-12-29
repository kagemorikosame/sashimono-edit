"""AviUtl のトラックバーに付く「移動方法」を読む

AviUtl は動きの付いた数値項目を 1 行で書く 値を並べ、最後に移動方法と旗を足す形

.. code-block:: none

    X=-0.01,149.16,300.00,直線移動,0
    中心X=0.00,0.00,0.00,補間移動,3
    Z軸回転=0.00,90.00,反復移動,4|15
    拡大率=100.000,100.000,200.000,瞬間移動,8|100+time*10
    縦横比=0.000
    再生位置=0.967,6.151,再生範囲,0

書き方は AviUtl2（v2.1.6a）に実際に作らせたエイリアスから読み取った
（``tests/fixtures/aviutl/README.md`` に作り方を書いてある）

- 値は中間点の数だけ並ぶ オブジェクトの ``frame=開始,中間点…,終了`` と対になる
  時間制御やスクリプトで動く移動方法は中間点を見ないので、値は 2 つのまま
- 旗はビットで、``1`` が加速、``2`` が減速、``4`` がスクリプトの設定値あり、
  ``8`` が参照式 ``|`` の後ろに設定値か式が入る
- 移動方法が書かれていなければ、ただの 1 つの値

**ここで写せるのは、値の並びと中間点までの補間と、AviUtl2 に描かせて決まりを測った
動き（反復移動・ランダム移動・移動量指定 #460、補間移動・回転・(回転) の付く物 #605 #606）**
参照式は再現できないので、先頭の値で写して未対応として記録する 中間点のある補間移動は
式を突き止めきれていないので、測った形に寄せた近似で写して記録する 黙って直線で動かすと、
実物と違う動きが出たまま気付けない
"""

from __future__ import annotations

import itertools
import math
import random
import re
import zlib
from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from sashimono.compat.aviutl import crt
from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.core.model import AnimatedValue, Interpolation, Keyframe

__all__ = [
    "BakeTally",
    "Motion",
    "Unkept",
    "animated_value",
    "bake_budget",
    "baked_object",
    "borrowed_object",
    "claimed_points",
    "from_aviutl1",
    "has_room",
    "parse_motion",
    "unkept",
]

#: ``値,値,…[,移動方法,旗[|設定値]]``
#: 参照式にはカンマが入りうるので、``|`` の後ろは切らずに丸ごと持つ
_LINE = re.compile(
    r"^(?P<values>-?\d+(?:\.\d+)?(?:\s*,\s*-?\d+(?:\.\d+)?)*)"
    r"(?:\s*,\s*(?P<method>[^,]+?)\s*,\s*(?P<flags>\d+)(?:\|(?P<extra>.*))?)?$"
)

#: 旗のビット
FLAG_ACCELERATE = 1
FLAG_DECELERATE = 2
FLAG_SCRIPT = 4
FLAG_EXPRESSION = 8

#: そのまま補間できる移動方法 値は中間点ごとの補間の仕方
_INTERPOLATIONS: dict[str, Interpolation] = {
    "直線移動": Interpolation.LINEAR,
    "直線移動(時間制御)": Interpolation.LINEAR,
    "直線移動(回転)": Interpolation.LINEAR,
    "補間移動": Interpolation.EASE_IN_OUT,
    "補間移動(時間制御)": Interpolation.EASE_IN_OUT,
    "補間移動(回転)": Interpolation.EASE_IN_OUT,
    "瞬間移動": Interpolation.HOLD,
    # 素材の再生範囲 値は秒で、動きではなく切り出す区間を表す
    "再生範囲": Interpolation.LINEAR,
}

#: 値が 1 つだけ並ぶときの書かれ方 空は移動方法そのものが書かれていない行
_STILL = frozenset({"", "移動無し"})

#: 中身を写せない移動方法 先頭の値で止めて記録に残す 今は無い（回転 は #606 で測って写した）
_UNSUPPORTED: frozenset[str] = frozenset()

#: 本体の隣の台本の移動方法 回転（#606） 始めの値を終わりの値の周りに回す
_SPIN = "回転"
#: 回転 の設定値の既定 AviUtl2 v2.1.6a は名前だけ書いた行を ``|360`` で保存し、設定値の無い行も
#: 360 と同じ動きだった（#606 の m6rt07）
_SPIN_DEGREES = 360.0

#: AviUtl2 に描かせて決まりを測ったスクリプトの移動方法（#460 の 5 回目 f5mv05 06 08）
#: 1 フレームずつの値をキーフレームに焼いて写す
_SCRIPTED = frozenset({"ランダム移動", "反復移動", "移動量指定"})

#: 反復移動とランダム移動の設定値の既定 AviUtl2 v2.1.6a は名前だけ書いた行を ``|15`` で保存した
_SCRIPT_PERIOD = 15.0

#: 1 フレームずつ焼くフレームの上限 越える長さは区切りの点だけをイージングで結ぶ
#: （余弦の形と 3 次ベジェのイージングの差は振れ幅の 2% ほど 近似として記録する）
_BAKE_LIMIT = 3600

#: 折り返し点の数の上限 60fps で 15 フレームごとなら 7 時間ほど これを越える細かさは写さずに数える
_TURN_LIMIT = 100_000

#: 長い物の、周期の途中で終わる最後の区間に打つ点の数
_TAIL_SAMPLES = 32

#: 時間制御の曲線を持つもの 値の並びは読めるが、時間の伸縮は写せない
_TIME_CONTROLLED = frozenset({"直線移動(時間制御)", "補間移動(時間制御)"})

#: 組の値を角度の組として回すもの（#606） 組（X Y Z など）の値を X → Y → Z の回転の角度と見て、
#: 始めと終わりの向きの間を最短の向きで回し、また角度の組へ戻した値を使う
_ROTATED = frozenset({"直線移動(回転)", "補間移動(回転)"})

#: 補間移動 の値が 2 つのときの形（#605） CSS の ``cubic-bezier`` と同じ 4 つの数で、旗ごとに違う
#: AviUtl2 v2.1.6a に 30・60・120 フレームと振れ幅 100・600 で描かせると、どれも同じ形へ
#: 0.6 画素以内で重なった 旗の 1（加速）は始めの傾きが 0、2（減速）は終わりの傾きが 0 になる
_HOKAN_TWO: dict[int, tuple[float, float, float, float]] = {
    0: (0.23, 0.205, 0.77, 0.795),
    FLAG_ACCELERATE: (0.288, 0.0, 0.721, 0.749),
    FLAG_DECELERATE: (0.275, 0.247, 0.712, 1.0),
    FLAG_ACCELERATE | FLAG_DECELERATE: (0.289, 0.0, 0.711, 1.0),
}

#: 補間移動(回転) の値が 2 つのときの、回す割合の形（#606 の m6lr06 0.6 画素以内）
_HOKAN_ROTATED_TWO = (0.324, 0.181, 0.671, 0.81)

#: 中間点のある補間移動の近似（#605） 中間点での速さは、前後の点を結んだ傾きの何倍か
#: 向きが同じ側へ続く中間点で、測った速さは傾きの 1.1〜1.15 倍だった
_HOKAN_SPEED = 1.13
#: 折り返す中間点（前後で向きが変わるか、片側が止まっている）の、曲がりの時間の長さ
#: 前後の区間の短い方に対する割合 折り返しの前後 10 フレームほどで曲がり、その外は真っ直ぐに近かった
_HOKAN_TURN = 0.35
#: 両端の曲がりの時間の長さ 区間に対する割合
_HOKAN_END = 0.3
#: 旗で止まって始まる（終わる）端の曲がりの時間の長さ 区間に対する割合
_HOKAN_STILL_END = 0.25


#: AviUtl1 のトラックバーの行 ``始点,終点,移動方法の番号``
#: AviUtl1 は中間点で区切った区間を別のオブジェクトとして書くので、1 行に並ぶ値は
#: いつも 2 つ 移動方法は名前ではなく番号で書く
_AVIUTL1_LINE = re.compile(
    r"^(?P<start>-?\d+(?:\.\d+)?)\s*,\s*(?P<end>-?\d+(?:\.\d+)?)\s*,\s*(?P<method>\d+)$"
)

#: AviUtl1 の移動方法の番号と、AviUtl2 での呼び名
#:
#: 実物で確かめられたのは 3 だけ PSDToolKit の多目的スライダーのエイリアスが
#: ``track0=0.00,0.00,3`` と書いており、同じ配布物の CHANGELOG（0.2beta45）に
#: 「多目的スライダーの値の変化方法がデフォルトで瞬間移動になるように変更」とある
#: ほかの番号は資料の並びから推測するしかないので名前を付けない 番号のまま
#: 未対応として記録に残り、実物が来たときに数えて埋められる
_AVIUTL1_METHODS: dict[int, str] = {3: "瞬間移動"}


def from_aviutl1(raw: str) -> str:
    """AviUtl1 の ``始点,終点,番号`` を、AviUtl2 と同じ ``値,値,移動方法,旗`` へ

    書き直さずに読むと、番号が 3 つ目の**値**に見える ``0.00,0.00,3`` が
    0 から 3 へ動く値として読まれ、中間点と数が合わないと記録されたうえ、
    実物では動かない値に動きがあるように見えていた

    形が合わない行（ただの数や文字）はそのまま返す
    """
    matched = _AVIUTL1_LINE.match(raw.strip())
    if matched is None:
        return raw
    number = int(matched["method"])
    method = _AVIUTL1_METHODS.get(number, f"AviUtl1 の番号 {number}")
    return f"{matched['start']},{matched['end']},{method},0"


@dataclass(frozen=True, slots=True)
class Motion:
    """1 つの数値項目に書かれていた内容"""

    #: 中間点ごとの値 動きが無ければ 1 つだけ
    values: tuple[float, ...]
    #: 移動方法の名前 無ければ空
    method: str = ""
    #: 旗（加速・減速・スクリプト・参照式）
    flags: int = 0
    #: ``|`` の後ろ スクリプトの設定値か参照式
    extra: str = ""

    @property
    def first(self) -> float:
        return self.values[0]

    @property
    def last(self) -> float:
        return self.values[-1]

    @property
    def moves(self) -> bool:
        """値が動くか 同じ値が並ぶだけなら動かないのと同じ"""
        return len(self.values) > 1 and any(value != self.values[0] for value in self.values)


def parse_motion(raw: str | None) -> Motion | None:
    """1 行の値を読む 数として読めなければ ``None``"""
    if raw is None:
        return None
    matched = _LINE.match(raw.strip())
    if matched is None:
        return None
    values = tuple(float(part) for part in matched["values"].split(","))
    if not all(math.isfinite(value) for value in values):
        # 正規表現の形からは来ないはずだが、来たら補間の先で GL の値が壊れる
        return None
    method = (matched["method"] or "").strip()
    flags = int(matched["flags"]) if matched["flags"] else 0
    return Motion(values=values, method=method, flags=flags, extra=matched["extra"] or "")


def _interpolation(motion: Motion) -> Interpolation:
    """中間点から次の中間点までの補間の仕方

    加速と減速はどちらも旗で付く 両方立っていれば両端が滑らかになる
    """
    base = _INTERPOLATIONS.get(motion.method, Interpolation.LINEAR)
    if base is not Interpolation.EASE_IN_OUT:
        return base
    accelerate = bool(motion.flags & FLAG_ACCELERATE)
    decelerate = bool(motion.flags & FLAG_DECELERATE)
    if accelerate and decelerate:
        return Interpolation.EASE_IN_OUT
    if accelerate:
        return Interpolation.EASE_IN
    if decelerate:
        return Interpolation.EASE_OUT
    return Interpolation.LINEAR


def _note(motion: Motion, log: CompatibilityReport, label: str) -> bool:
    """写せない所を記録する 返り値は「値の並びを使えるか」"""
    if motion.flags & FLAG_EXPRESSION:
        log.note_missing(f"AviUtl の参照式: {label}")
        return False
    if motion.method in _UNSUPPORTED:
        log.note_missing(f"AviUtl の移動方法: {motion.method}")
        return False
    if motion.method not in _INTERPOLATIONS and motion.method not in _STILL:
        log.note_missing(f"AviUtl の移動方法: {motion.method}")
        return False
    if motion.method in _TIME_CONTROLLED and motion.extra:
        # 時間制御の曲線は ``|`` の後ろに来うる 既定の曲線（何も書かれていない行）は、
        # AviUtl2 に描かせると直線移動と 1 画素も違わなかった（#460 の 5 回目 f5mv10 f5mv12）
        log.note_missing("AviUtl の時間制御（時間の伸縮は写せない）")
    if motion.method in ("補間移動", "補間移動(回転)") and len(motion.values) > 2:
        # 値が 2 つの物は測った形で写せる 中間点のある物は、折り返しの近くで時間の進みが
        # 区間の中で変わり、区間ごとの 3 次の曲線では 11 画素ずれて式を決めきれなかった
        # （#605 の m6hk02 など） 測った形に寄せた近似なので記録に残す
        log.note_missing("AviUtl の補間移動の中間点（測った形に寄せた近似）")
    return True


def animated_value(
    raw: str | None,
    *,
    points: tuple[int, ...],
    log: CompatibilityReport,
    label: str,
    default: float = 0.0,
    convert: Callable[[float], float] | None = None,
    group: Sequence[str | None] | None = None,
    axis: int = 0,
    angular: bool = False,
    labels: Sequence[str] | None = None,
) -> AnimatedValue:
    """1 行の値を :class:`AnimatedValue` へ

    ``points`` はオブジェクトの開始・中間点・終了をクリップ先頭からのフレームで
    並べたもの 値の数がこれと合うときだけキーフレームを置く 合わないときは
    先頭と末尾を区間の両端に置く（時間制御やスクリプトの移動方法は中間点を
    見ないので、値が 2 つしか無い）

    ``convert`` は値を写すときの変換 Y のように向きが逆の項目で使う

    ``group`` は同じ組（``X`` ``Y`` ``Z`` のように ``Group`` の行で区切られた項目）の行の並びで、
    ``axis`` はその中でこの行が何番目か 回転 と (回転) の付く移動方法は組の相手の値も使う
    （#606） 組でない項目は ``None`` のまま渡す
    ``angular`` は角度として描く項目か（:func:`_turned`）
    ``labels`` は ``group`` の行を出力するときの項目名 組の相手の乱数の種を出力とそろえる
    """
    scale = convert if convert is not None else (lambda value: value)
    motion = parse_motion(raw)
    if motion is None:
        if raw is not None:
            # 項目はあるのに数として読めない 既定値へ置き換えたことを残す
            log.note_missing(f"AviUtl の数として読めない値: {label}")
        # 項目そのものが無い行 既定値にも変換を掛ける（透明度 0 は不透明 1）
        return AnimatedValue(scale(default))

    if _holding.get() and _bakes(motion, group):
        # 焼く点が枠に入らないオブジェクト（:func:`baked_object`） 焼く行は全部止める
        _too_many(log, label)
        return AnimatedValue(scale(motion.first))

    if motion.method in _SCRIPTED and not motion.flags & FLAG_EXPRESSION:
        scripted = _scripted(motion, points, log, label)
        if scripted is not None and not _finite(
            [scale(value) for _frame, value, _how in scripted], log, label
        ):
            _scrap(len(scripted))
            scripted = None
        if scripted is not None and not _take(len(scripted)):
            # 数えた後で枠が減ることは無いが、取るのはここ 数え方と作り方が食い違っても越えない
            _too_many(log, label)
            scripted = None
        if scripted is not None:
            keyframes = tuple(
                Keyframe(frame=frame, value=scale(value), interpolation=interpolation)
                for frame, value, interpolation in scripted
            )
            return AnimatedValue(keyframes[0].value, keyframes)
        return AnimatedValue(scale(motion.first))

    if motion.method == _SPIN and not motion.flags & FLAG_EXPRESSION:
        spun = _spun(motion, points, group, axis, log, label)
        if not spun:
            # 写せない（``None``）か、焼く枠に入らずに断った（空）
            return AnimatedValue(scale(motion.first))
        return _baked(spun, scale, log, label, motion.first)

    # 写せるかどうかは先に見る 値が動かなくても、参照式やスクリプトなら
    # 時間で変わりうる 記録に残さないと、静止したことに気付けない
    usable = _note(motion, log, label)
    if motion.method in _ROTATED and usable and group is not None:
        # 組の無い項目（拡大率 など）は角度の組にならず、(回転) の無い移動方法と同じに動く
        # （AviUtl2 v2.1.6a で 拡大率 100 から 200 の 直線移動(回転) は 200 へまっすぐ大きくなった
        # PR #647 の m8lr01）
        turned = _turned(motion, points, group, axis, log, label, angular=angular, labels=labels)
        if turned is not None:
            if not turned:
                # 焼く枠に入らずに断った 記録は済んでいる
                return AnimatedValue(scale(motion.first))
            return _baked(turned, scale, log, label, motion.first)
    if not motion.moves or not usable:
        return AnimatedValue(scale(motion.first))

    frames = _frames_for(motion, points)
    if frames is None:
        log.note_missing(f"AviUtl の中間点と値の数が合わない: {label}")
        return AnimatedValue(scale(motion.first))
    if len(motion.values) != len(points) and motion.method not in _TIME_CONTROLLED:
        # 両端へ寄せて動きは残す 中間点の値は落ちるので記録に残す
        # 時間制御は中間点を見ない決まりなので、値が 2 つでも壊れてはいない
        # （そちらは時間の伸縮を写せないことを別に記録している）
        log.note_missing(f"AviUtl の中間点より値が少ない: {label}")
    if motion.method in ("補間移動", "補間移動(回転)"):
        keyframes = _hokan(motion.values, frames, motion.flags, scale, log, label)
        _curved(sum(keyframe.control_points is not None for keyframe in keyframes))
        return AnimatedValue(keyframes[0].value, keyframes)
    interpolation = _interpolation(motion)
    keyframes = tuple(
        Keyframe(frame=frame, value=scale(value), interpolation=interpolation)
        for frame, value in zip(frames, motion.values, strict=True)
    )
    return AnimatedValue(scale(motion.first), keyframes)


def _bakes(motion: Motion, group: Sequence[str | None] | None) -> bool:
    """焼いてキーフレームを足す行か（回る動きとスクリプトの移動方法）"""
    if motion.flags & FLAG_EXPRESSION:
        return False
    if motion.method in _SCRIPTED or motion.method == _SPIN:
        return True
    return motion.method in _ROTATED and group is not None


def _scripted(
    motion: Motion, points: tuple[int, ...], log: CompatibilityReport, label: str
) -> list[tuple[int, float, Interpolation]] | None:
    """測った決まりで動くスクリプトの移動方法をキーフレームの並びに 写せなければ数えて ``None``

    どれも AviUtl2 v2.1.6a に 60fps で白い四角の X を -300 から 300 へ動かさせて測った（#460 の
    5 回目） 設定値は 30fps のプロジェクトでも同じフレーム数で効いた
    （``docs/development.md`` の「写したフィルタの項目と移動方法を AviUtl2 で測る」）

    - 反復移動 始めと終わりの値の間を余弦の形で往復する 設定値は片道のフレーム数
      （``|15`` で 15 フレームごとに端へ着いた）
    - ランダム移動 始めと終わりの値の範囲の中を、設定値のフレームごとに選び直した点へ
      余弦の形で寄っていく 乱数の作り方は公開されていないので、同じ範囲と間隔で統計を合わせる
      （``docs/development.md`` の「乱数ものは画素ではなく統計で合わせる」）
    - 移動量指定 始めの値から、1 フレームごとに終わりの値ずつ進む（-300 から 3 フレームで 600）
    """
    if len(motion.values) != 2 or len(points) < 2:
        log.note_missing(f"AviUtl の移動方法: {motion.method}（中間点つき）")
        return None
    start, stop = motion.values
    length = max(1, points[-1] - points[0])
    if motion.method == "移動量指定":
        return [
            (0, start, Interpolation.LINEAR),
            (length, start + stop * length, Interpolation.LINEAR),
        ]
    period = _script_setting(motion.extra, _SCRIPT_PERIOD)
    if period is None or period <= 0:
        log.note_missing(f"AviUtl の移動方法の設定値: {motion.method} {motion.extra}")
        return None
    count = length / period
    if not math.isfinite(count) or count > _TURN_LIMIT:
        # 周期がごく短いと折り返し点が何千万にもなり、読み込みがメモリを使い切って止まる
        # （PR #590 の CodeRabbit の指摘 ``|0.000001`` の 60 フレームで約 5900 万個）
        log.note_missing(f"AviUtl の移動方法の設定値が細かすぎる: {motion.method} {motion.extra}")
        return None
    # 打つフレームを先に決めて数える フレームは整数を並べるだけで、値を出す（折り返し点を作る）
    # より軽い 見積もりで多めに数えると、枠に入る動きまで止める（PR #647 の CodeRabbit の指摘
    # 7200 フレームを周期 30 で動く物は 241 点なのに 274 点と数えていた）
    if length <= _BAKE_LIMIT:
        steps = list(range(length + 1))
        tail: list[int] = []
    else:
        steps = list(dict.fromkeys(round(k * period) for k in range(int(count) + 1)))
        tail = _tail_frames(steps[-1], length)
    if not has_room(len(steps) + len(tail)):
        # 枠に入らない物は、折り返し点を作る前に断る 作ってから数えると、捨てる点のために
        # 読み込みの時間とメモリを使う（PR #647 の CodeRabbit の指摘）
        _too_many(log, label)
        return None
    if motion.method == "反復移動":
        turns = [start + (stop - start) * (k % 2) for k in range(int(count) + 2)]
    else:
        # 種は書かれた値から決める 同じ行は何度読んでも同じ動きになる
        chooser = random.Random(zlib.crc32(f"{label}|{motion.values}|{period}".encode()))
        low, high = min(start, stop), max(start, stop)
        turns = [chooser.uniform(low, high) for _ in range(int(count) + 2)]

    def at(frame: float) -> float:
        step = int(frame // period)
        part = (frame - step * period) / period
        weight = (1.0 - math.cos(math.pi * part)) / 2.0
        return turns[step] + (turns[step + 1] - turns[step]) * weight

    if length <= _BAKE_LIMIT:
        return [(frame, at(frame), Interpolation.LINEAR) for frame in steps]
    log.note_missing(f"AviUtl の{motion.method}（長いのでイージングで代用した近似）")
    keys = [(frame, at(frame), Interpolation.EASE_IN_OUT) for frame in steps]
    if tail:
        # 周期の途中で終わる最後の区間 区切りの点だけだと最後の点の値で止まり、残りが
        # 動かない（PR #590 の CodeRabbit の指摘） 余弦の途中の形なので点を打って直線で結ぶ
        keys[-1] = (steps[-1], keys[-1][1], Interpolation.LINEAR)
        keys.extend((frame, at(frame), Interpolation.LINEAR) for frame in tail)
    return keys


def _tail_frames(last: int, length: int) -> list[int]:
    """最後の区切り ``last`` から終わり ``length`` までに打つフレーム 途中で終わらなければ空"""
    if last >= length:
        return []
    samples = min(length - last, _TAIL_SAMPLES)
    return list(
        dict.fromkeys(last + round((length - last) * k / samples) for k in range(1, samples + 1))
    )


def retimed_line(raw: str, ratio: float) -> str:
    """フレームの数で効くスクリプトの移動方法の行を、レートを ``ratio`` 倍に数え直した行へ

    反復移動とランダム移動の設定値と、移動量指定の 1 フレームの移動量は、AviUtl2 でそのシーンの
    フレームで効く（30fps のシーンの ``|15`` は 0.5 秒） 作品のレートへ置き直すシーンでそのまま
    読むと、往復の速さと進む速さが変わる（PR #590 の CodeRabbit の指摘） ほかの行は区間の換算で
    合うので、そのまま返す
    """
    motion = parse_motion(raw)
    if motion is None or motion.method not in _SCRIPTED or len(motion.values) != 2:
        return raw
    values = list(motion.values)
    extra = motion.extra
    if motion.method == "移動量指定":
        values[1] = values[1] / ratio
    else:
        period = _script_setting(extra, _SCRIPT_PERIOD)
        if period is None:
            return raw
        rest = extra.split(",", 1)[1:] if extra.strip() else []
        extra = ",".join([_plain(period * ratio), *rest])
    text = ",".join(_plain(value) for value in values)
    return (
        f"{text},{motion.method},{motion.flags}|{extra}"
        if extra
        else (f"{text},{motion.method},{motion.flags}")
    )


def _plain(value: float) -> str:
    """行の正規表現が読める形の数 指数の付く書き方（``1e-07``）は読めない"""
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _script_setting(extra: str, default: float) -> float | None:
    """``|`` の後ろの設定値 無ければ既定 数でなければ ``None``"""
    text = extra.strip()
    if not text:
        return default
    try:
        value = float(text.split(",")[0])
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def _frames_for(motion: Motion, points: tuple[int, ...]) -> tuple[int, ...] | None:
    """値 1 つずつを置くフレーム 置けなければ ``None``

    同じフレームが 2 つ並ぶ形は返さない ``AnimatedValue`` は同じフレームの
    キーフレームを拒む（例外になる） 1 フレームのオブジェクトや、中間点が
    前の点より手前にある壊れたファイルで起きる
    """
    if len(points) < 2:
        return None
    if len(motion.values) == len(points):
        chosen = points
    elif len(motion.values) == 2:
        # 値が 2 つなら区間の両端へ置く 実物では中間点の数だけ値が並ぶので、
        # 中間点があるのに 2 つしか無いのは別の書き手のファイル 動きは残すが
        # 呼び出し元が記録に残せるよう、合っていないことを知らせる
        chosen = (points[0], points[-1])
    else:
        return None
    if any(right <= left for left, right in itertools.pairwise(chosen)):
        return None
    return chosen


# --- 補間移動（#605） ---------------------------------------------------------------------


def _hokan(
    values: tuple[float, ...],
    frames: tuple[int, ...],
    flags: int,
    scale: Callable[[float], float],
    log: CompatibilityReport | None = None,
    label: str = "",
) -> tuple[Keyframe, ...]:
    """補間移動をベジェのキーフレームへ 読み込んだ後も Sashimono の画面から曲線を直せる

    値が 2 つなら測った形（:data:`_HOKAN_TWO`）をそのまま使う 中間点があれば、中間点ごとの
    速さと曲がりの時間の長さを測った決まりから決め、区間ごとのベジェにする
    （:func:`_hokan_handles`） 値の変わらない区間は止まったまま（AviUtl2 も 1 画素も動かなかった）
    """
    ends = flags & (FLAG_ACCELERATE | FLAG_DECELERATE)
    if len(values) == 2:
        points: list[tuple[float, float, float, float] | None] = [_HOKAN_TWO[ends]]
    else:
        points = _hokan_handles(
            values,
            frames,
            still_start=bool(flags & FLAG_ACCELERATE),
            still_end=bool(flags & FLAG_DECELERATE),
        )
    keyframes: list[Keyframe] = []
    for index, frame in enumerate(frames):
        control = points[index] if index < len(points) else None
        if control is not None and not all(math.isfinite(part) for part in control):
            # 値がすべて有限でも、傾きや区間の差から制御点が無限になりうる 作品を開くときは
            # 無限の制御点を断るので、そのまま置くと保存できた作品を開き直せない
            # （PR #647 の CodeRabbit の指摘） 開く側と同じ条件で確かめ、その区間は直線にする
            if log is not None:
                log.note_missing(f"AviUtl の補間移動の曲線を作れない区間を直線にした: {label}")
            control = None
            keyframes.append(
                Keyframe(
                    frame=frame, value=scale(values[index]), interpolation=Interpolation.LINEAR
                )
            )
            continue
        if control is None:
            keyframes.append(Keyframe(frame=frame, value=scale(values[index])))
        else:
            keyframes.append(
                Keyframe(
                    frame=frame,
                    value=scale(values[index]),
                    interpolation=Interpolation.BEZIER,
                    control_points=control,
                )
            )
    return tuple(keyframes)


def _hokan_handles(
    values: tuple[float, ...],
    frames: tuple[int, ...],
    *,
    still_start: bool,
    still_end: bool,
) -> list[tuple[float, float, float, float] | None]:
    """中間点のある補間移動の、区間ごとのベジェの制御点（値の変わらない区間は ``None``）

    AviUtl2 v2.1.6a に 11 通りの中間点の並びを描かせて測った（#605 の m6hk）

    - 中間点の速さ 前後で向きが変わるか片側が止まっていれば 0 そうでなければ前後の点を
      結んだ傾きの :data:`_HOKAN_SPEED` 倍
    - 両端の速さ 端の区間の値の差の 1.5 倍から次の区間の値の差の 0.5 倍を引いて端の区間の
      長さで割り、:data:`_HOKAN_SPEED` の半分を掛けた物 加速の旗で始めが、減速の旗で終わりが 0
      （旗 1 の m6hk13 は、始めの区間が旗 3 の m6hk09 と、終わりの区間が旗 0 の m6hk02 と
      同じ絵だった）
    - 曲がりの時間の長さ 折り返す中間点は前後の区間の短い方の :data:`_HOKAN_TURN`、
      両端は区間の :data:`_HOKAN_END`、そのほかは区間の 3 分の 1

    区間ごとの 3 次の曲線（時間に沿って一様）では、折り返しのそばで 11 画素ずれた
    曲がりの時間を変えた 2 次元のベジェにすると、測った 11 通りで最大 23 画素（600 動く中で）
    まで寄った 式そのものは突き止めきれていない
    """
    count = len(values)
    spans = [frames[index + 1] - frames[index] for index in range(count - 1)]
    speed = [0.0] * count
    turning = [False] * count
    for index in range(1, count - 1):
        before = values[index] - values[index - 1]
        after = values[index + 1] - values[index]
        if before * after <= 0.0:
            turning[index] = True
            continue
        speed[index] = (
            _HOKAN_SPEED
            * (values[index + 1] - values[index - 1])
            / (frames[index + 1] - frames[index - 1])
        )
    # 次の区間は長さで割らない 区間の長さを変えた m6hk04 m6hk12 で、こちらの方が合った
    half = _HOKAN_SPEED / 2.0
    first = values[1] - values[0]
    last = values[-1] - values[-2]
    speed[0] = (
        0.0 if still_start else half * (1.5 * first - 0.5 * (values[2] - values[1])) / spans[0]
    )
    speed[-1] = (
        0.0 if still_end else half * (1.5 * last - 0.5 * (values[-2] - values[-3])) / spans[-1]
    )

    def handle(index: int, span: int) -> float:
        if (index == 0 and still_start) or (index == count - 1 and still_end):
            return _HOKAN_STILL_END * span
        if index in (0, count - 1):
            return _HOKAN_END * span
        if turning[index]:
            return _HOKAN_TURN * min(spans[index - 1], spans[index])
        return span / 3.0

    controls: list[tuple[float, float, float, float] | None] = []
    for index in range(count - 1):
        rise = values[index + 1] - values[index]
        span = spans[index]
        if rise == 0.0:
            controls.append(None)
            continue
        out = handle(index, span)
        into = handle(index + 1, span)
        if out + into > span:
            # 区間より長い腕は時間が戻る曲線になる 区間に収まるよう縮める
            shrink = span / (out + into)
            out, into = out * shrink, into * shrink
        controls.append(
            (
                out / span,
                out * speed[index] / rise,
                1.0 - into / span,
                1.0 - into * speed[index + 1] / rise,
            )
        )
    return controls


# --- 回転 と (回転)（#606） ---------------------------------------------------------------


#: 回る動きを焼くときの、1 つの点から次の点までに回る角度の上限（度）
#: 回る動きは滑らかなので、フレームの数ではなく回る量で点を打つ 3 度ごとなら、直線で結んだ差は
#: 半径の 0.0004 倍（600 画素の半径で 0.2 画素） フレームごとに打つと、長い区間ほど点が増え、
#: 少ない点で表せた入力が何千倍のキーフレームになる（PR #647 の CodeRabbit の指摘）
_BAKE_DEGREES = 3.0

#: 1 回の読み込みで焼いて残してよいキーフレームの数の合計（:func:`bake_budget`）
#: 1 つは保存で 70 バイトほどなので、100 万で 70 MB 作品の大きさの上限（512 MB
#: ``serialize.PROJECT_SIZE_LIMIT``）の内に収め、ほかの中身の分を残す 読み込みは通るのに、
#: 保存で作品ごと断られるのを防ぐ 数えるのはオブジェクトを焼いてみて実際に残る点
#: （:func:`baked_object`）で、見積もりは使わない
_BAKE_BUDGET = 1_000_000

#: 1 回の読み込みで、焼いてみるのに使ってよい点の数の合計 出力に残さない組の相手の軸と、
#: 枠に入らずに捨てる試しの点もここから取る 尽きたら、それ以上は焼かずに止める
#: 出力の枠だけでは、捨てる計算の量に上限が無く、読み込みが止まらない
#: （PR #647 の CodeRabbit の指摘）
_SCRATCH_BUDGET = 5_000_000

#: 取っておく組の相手の値の数（行・区切り・項目名の組） 1 つのオブジェクトの中で、同じ相手を
#: 複数の軸から読むのに使い回す 取り置きはオブジェクトを焼き終えたら捨てる
_PARTNER_KEEP = 8


@dataclass
class BakeTally:
    """1 回の読み込みの焼く枠 :func:`bake_budget` が渡す"""

    #: 残っている焼いて残せる数
    left: int
    #: 枠に入らずに先頭の値で止めた項目の数 読み込みの終わりの知らせと AI の道具の戻り値に
    #: 載せる 互換性レポートは前の読み込みの記録も残すので、今の読み込みの分はここで数える
    stopped: int = 0
    #: 焼いて残した点の数
    baked: int = 0
    #: 補間移動で足したベジェの点の数 焼いた点と同じく、作品を保存の上限へ近づける
    curves: int = 0
    #: 焼いてみるのに使える残りの数（:data:`_SCRATCH_BUDGET`）
    #: 既定は作ったときの値（試験で小さくできるように、定義のときに決めない）
    scratch: int = field(default_factory=lambda: _SCRATCH_BUDGET)

    @property
    def grew(self) -> bool:
        """この読み込みで、作品の大きさを大きく増やしうる点を足したか"""
        return bool(self.baked or self.curves)


@dataclass
class _Trial:
    """1 つのオブジェクトを焼いてみる間の数え（:func:`baked_object`）"""

    #: 焼いてみるのに使える残り
    room: int
    #: 出力に残る点（組の相手の軸を除く）
    out: int = 0
    #: 補間移動で足したベジェの点
    curves: int = 0
    #: 焼いてみる枠が尽きた
    failed: bool = False
    #: 今出しているのが出力に残る値か（組の相手の軸を作る間は偽）
    counting: bool = True
    #: 組の相手の値
    partners: OrderedDict[tuple[str, tuple[int, ...], str], Callable[[int], float]] = field(
        default_factory=OrderedDict
    )


#: 作品に残る点の数えと、その欄 写した物を捨てたら、捨てる前の値へ戻す（:func:`claimed_points`）
_KEPT_COUNTS: dict[type, frozenset[str]] = {
    BakeTally: frozenset({"left", "baked", "curves"}),
    _Trial: frozenset({"out", "curves"}),
}
#: 捨てても戻さない欄 使った手間・止めた記録・焼いてみている間の状態 欄を足したら、上かここの
#: どちらかへ必ず書く（書かないと試験が落ちる） どちらにも無いと、戻し忘れた枠が減り続ける
_SPENT_COUNTS: dict[type, frozenset[str]] = {
    BakeTally: frozenset({"stopped", "scratch"}),
    _Trial: frozenset({"room", "failed", "counting", "partners"}),
}


#: 今の読み込みの枠 :func:`bake_budget` の中だけ持つ
_budget: ContextVar[BakeTally | None] = ContextVar("aviutl_bake_budget", default=None)
#: 今焼いてみているオブジェクト :func:`baked_object` の中だけ持つ
_trial: ContextVar[_Trial | None] = ContextVar("aviutl_bake_trial", default=None)
#: 焼かずに止めるオブジェクトを写している間は真
_holding: ContextVar[bool] = ContextVar("aviutl_bake_holding", default=False)
#: 先頭の値だけを使い、作品に残さない値を出している間は真（:func:`unkept`）
_unkept: ContextVar[Unkept | None] = ContextVar("aviutl_bake_unkept", default=None)
#: 組の相手の値を出している間は真（:func:`_member_values`）
_partnering: ContextVar[bool] = ContextVar("aviutl_bake_partnering", default=False)


@contextmanager
def bake_budget(limit: int | None = None) -> Iterator[BakeTally]:
    """この中で焼いて残すキーフレームの合計を ``limit`` までにする 入れ子では外の枠をそのまま使う

    1 つの読み込み（.aup2 の全部のシーン、.exo の全部のオブジェクト）を 1 つの枠で囲む
    外で呼ばれた :func:`animated_value` は、区間ごとの上限（:data:`_BAKE_LIMIT`）だけで焼く
    ``limit`` を省くと :data:`_BAKE_BUDGET` 渡す :class:`BakeTally` で止めた数を読める
    """
    outer = _budget.get()
    if outer is not None:
        yield outer
        return
    tally = BakeTally(_BAKE_BUDGET if limit is None else limit)
    token = _budget.set(tally)
    try:
        yield tally
    finally:
        _budget.reset(token)


def baked_object[T](build: Callable[[CompatibilityReport], T], log: CompatibilityReport) -> T:
    """1 つのオブジェクトを焼いてみて、残る点が枠に入れば丸ごと採り、入らなければ丸ごと止める

    ``build`` はオブジェクトを写す処理で、渡された記録先へ書く まず焼いてみる枠の中で写し、
    出力に残る点（組の相手の軸や、写さない軸は入らない）を数える 枠に入れば、その結果と記録を
    そのまま使う 入らないか、焼いてみる枠が尽きれば、回る動きとスクリプトの移動方法を全部
    先頭の値で止めて写し直し、止めた項目を数える

    軸ごとに決めると、組の 1 つの軸だけが止まって円にも止まった組にもならず、回る軸が、止まる
    相手の軸の動きを前提に回る 見積もりで決めると、見積もりと実際の点がずれる
    （PR #647 の CodeRabbit の指摘） :func:`bake_budget` の外では何もせずに写す
    """
    tally = _budget.get()
    if tally is None or _trial.get() is not None or _holding.get():
        return build(log)
    if tally.scratch > 0:
        trial = _Trial(tally.scratch)
        notes = CompatibilityReport()
        token = _trial.set(trial)
        try:
            result = build(notes)
        finally:
            _trial.reset(token)
        tally.scratch = trial.room
        if not trial.failed and trial.out <= tally.left:
            tally.left -= trial.out
            tally.baked += trial.out
            tally.curves += trial.curves
            log.merge(notes.records())
            return result
    held = _holding.set(True)
    try:
        return build(log)
    finally:
        _holding.reset(held)


@dataclass
class Claim:
    """:func:`claimed_points` の中で取った点を、作品に残すか"""

    dropped: bool = False

    def drop(self) -> None:
        """中で写した物を捨てる 取った点は抜けるときに枠へ戻る"""
        self.dropped = True


@contextmanager
def claimed_points() -> Iterator[Claim]:
    """この中で写した物を捨てたら（:meth:`Claim.drop`）、出力の枠を入る前の値へ戻す

    戻さないと、作品に 1 つも残らない点が枠を使い続け、後ろの物まで入らずに止まる
    （PR #672 の CodeRabbit の指摘） 控えて戻すのはここだけにし、どの欄を戻すかは
    :data:`_KEPT_COUNTS` に書く

    手間は戻さない 焼いてみる枠を通さずに出力の枠から直に取った点は、戻す分だけ焼いてみる枠から
    引く 引かないと、作っては捨てるのを物の数だけ繰り返しても、どの枠も減らず読み込みが
    終わらない 焼いてみる枠で足りない分は、出力の枠へ戻さない
    """
    tally = _budget.get()
    counts = [count for count in (tally, _trial.get()) if count is not None]
    before = [
        (count, name, getattr(count, name))
        for count in counts
        for name in _KEPT_COUNTS[type(count)]
    ]
    left, scratch = (tally.left, tally.scratch) if tally is not None else (0, 0)
    claim = Claim()
    try:
        yield claim
    finally:
        if claim.dropped:
            unpaid = 0
            if tally is not None:
                unpaid = max(0, (left - tally.left) - (scratch - tally.scratch))
            for count, name, value in before:
                setattr(count, name, value)
            if tally is not None:
                tally.left -= max(0, unpaid - tally.scratch)
                tally.scratch -= min(unpaid, tally.scratch)


def borrowed_object[T](build: Callable[[CompatibilityReport], T], log: CompatibilityReport) -> T:
    """作品にそのまま残らない物を読む 枠に入るかは :func:`baked_object` と同じに決め、取った分は返す

    音のグループの動きは、受け持つ音へ写した時の点だけが作品に残る（:func:`take_keyframes` が
    その時に数える） 読んだ分も引いたままだと、同じ動きが枠を 2 回使い、入るはずの動きが止まる
    焼いてみる枠（手間の上限）は返さない
    """
    with claimed_points() as claim:
        claim.drop()
        return baked_object(build, log)


@dataclass
class Unkept:
    """:func:`unkept` の中で出した値のうち、焼かずに止めた物があったか"""

    #: 止めて写し直している間に、動く行を先頭の値で止めた 値には動きが残らないので、
    #: 呼ぶ側は ``is_animated`` だけでなくこれも見て、動きを捨てた記録を残す
    held: bool = False


@contextmanager
def unkept() -> Iterator[Unkept]:
    """この中で出す値は先頭の値（``static``）だけを使い、作品に残さない

    縦横比 や 拡大率 の X のように、動いても最初の値で止める項目は、値を出しても点が作品に残らない
    残る点に数えると、捨てる点のせいでオブジェクトが枠に入らずに止まる（PR #647 の CodeRabbit の
    指摘） 計算の手間は焼いてみる枠で抑えるので、焼いてみている間は枠から取るが残る点には数えない
    止めて写し直している間は、止めた数にも記録にも足さない（どのみち先頭の値しか使わない）
    止めたことは返す :class:`Unkept` に残す 動きを捨てた記録は呼ぶ側が書く
    """
    trial = _trial.get()
    before = trial.counting if trial is not None else True
    if trial is not None:
        trial.counting = False
    # 焼いてみていない読み込みの中では、出力の枠から取らない
    budget = _budget.set(None) if trial is None else None
    mark = Unkept()
    token = _unkept.set(mark)
    try:
        yield mark
    finally:
        _unkept.reset(token)
        if budget is not None:
            _budget.reset(budget)
        if trial is not None:
            trial.counting = before


def has_room(count: int) -> bool:
    """焼く枠に ``count`` 個が入るか 取りはしない 値を出す前に見て、入らない物の計算を省く"""
    trial = _trial.get()
    if trial is not None:
        return trial.room >= count
    tally = _budget.get()
    return tally is None or tally.left >= count


def _take(count: int) -> bool:
    """焼く枠から ``count`` 個を取る 足りなければ取らずに ``False``

    オブジェクトを焼いてみている間は、焼いてみる枠から取り、出力に残る分を数える
    :func:`bake_budget` の中で :func:`baked_object` を通さずに呼ばれたときは、出力の枠から直に取る
    """
    trial = _trial.get()
    if trial is not None:
        if trial.room < count:
            trial.failed = True
            return False
        trial.room -= count
        if trial.counting:
            trial.out += count
        return True
    tally = _budget.get()
    if tally is None:
        return True
    if tally.left < count:
        return False
    tally.left -= count
    tally.baked += count
    return True


def take_keyframes(count: int, log: CompatibilityReport, label: str) -> bool:
    """読んだ値から作り直したキーフレーム ``count`` 個を作品に残してよいか 駄目なら数えて ``False``

    1 つの値を何本ものクリップへ写す所（音のグループ）と、式で組み直してフレームごとに持つ所
    （部分フィルタの範囲）が使う 読むときの枠に数えないと、点が受け持つ物の数だけ増えても止まらない
    """
    if count == 0 or _take(count):
        return True
    _too_many(log, label)
    return False


def _scrap(count: int) -> None:
    """作って捨てた ``count`` 個を、焼いてみる枠からだけ引く 出力に残る点には数えない

    有限でない値を捨てても、作る手間は掛かっている 引かないと、捨てる点を何度作っても
    焼いてみる枠が減らず、手間の上限にならない（PR #647 の CodeRabbit の指摘）
    焼いてみていないときは、出力の枠から取らない（点は残らない）
    """
    trial = _trial.get()
    if trial is None:
        return
    if trial.room < count:
        trial.failed = True
        trial.room = 0
        return
    trial.room -= count


def _curved(count: int) -> None:
    """補間移動で足したベジェの点を数える 保存の大きさを確かめるきっかけにする"""
    trial = _trial.get()
    if trial is not None:
        if trial.counting:
            trial.curves += count
        return
    tally = _budget.get()
    if tally is not None:
        tally.curves += count


def _too_many(log: CompatibilityReport, label: str) -> None:
    """焼く枠に入らずに先頭の値で止めたことを記録し、今の読み込みの止めた数に足す

    焼いてみている間は、オブジェクトを止めると決めるだけ 記録と数えは止めて写し直すときにする
    """
    trial = _trial.get()
    if trial is not None:
        trial.failed = True
        return
    mark = _unkept.get()
    if mark is not None:
        # 作品に残らない値（:func:`unkept`） 止めても写す物は変わらないので数えない
        # 動きを捨てたことは呼ぶ側が記録する（キーが無くなるので、呼ぶ側は値からは分からない）
        mark.held = True
        return
    log.note_missing(f"AviUtl の回る動きを焼く点が多すぎる（先頭の値で止めた）: {label}")
    tally = _budget.get()
    if tally is not None:
        tally.stopped += 1


def _baked(
    samples: list[tuple[int, float]],
    scale: Callable[[float], float],
    log: CompatibilityReport,
    label: str,
    first: float,
) -> AnimatedValue:
    """測った決まりで出した値を、直線で結ぶキーフレームへ 焼く枠を越えたら先頭の値で止める

    ``first`` は行の先頭の値 点の値が数でなくなったときに止める値で、読み込んだ数なので有限
    """
    values = [scale(value) for _frame, value in samples]
    if not _finite(values, log, label):
        _scrap(len(samples))
        return AnimatedValue(scale(first))
    if not _take(len(samples)):
        _too_many(log, label)
        return AnimatedValue(values[0])
    keyframes = tuple(
        Keyframe(frame=frame, value=value, interpolation=Interpolation.LINEAR)
        for (frame, _raw), value in zip(samples, values, strict=True)
    )
    return AnimatedValue(keyframes[0].value, keyframes)


def _finite(values: Iterable[float], log: CompatibilityReport, label: str) -> bool:
    """作品へ渡す値がどれも有限か 有限でなければ記録して偽

    入力の値と差が有限でも、回した後に中心（終わりの値）を足した値や、変換（透明度の割合など）を
    掛けた値は無限になりうる 作品の読み込みは有限でない値を断るので、そのまま渡すと、保存は
    できても開けない作品になる（PR #647 の CodeRabbit の指摘）
    """
    if _partnering.get() or all(math.isfinite(value) for value in values):
        # 組の相手の値は作品へ渡さない 先頭の値へ置き換えると、無限の相手を前提に回る軸が
        # 0 の相手で回ったまま記録も残らないので、そのまま返して :func:`_turn_plan` に断らせる
        return True
    log.note_missing(f"AviUtl の動きの値が大きすぎる（先頭の値で止めた）: {label}")
    return False


def _sample_count(length: int, degrees: float) -> int:
    """長さ ``length`` で ``degrees`` 回る区間を分ける数（:func:`_sample_frames`）"""
    return max(1, min(length, _BAKE_LIMIT, math.ceil(abs(degrees) / _BAKE_DEGREES)))


def _fits(spans: Iterable[tuple[int, int, float]]) -> bool:
    """区間（始め・終わり・回る量）の並びを焼く点が枠に入りうるか 値を出す前に数える

    数えるのは :func:`_segment` が打つフレームそのもので、区間どうしが共有する境の点は 1 つと
    数える 多めに数えると枠に入る動きまで止める（PR #647 の CodeRabbit の指摘 4 フレームの
    回転 は 4 点なのに 5 点と数えていた） 折り返しで足す点（:func:`_split_jumps`）は値を出すまで
    分からないので数えず、越えたかどうかの最後は :func:`_baked` が実際の数で決める
    """
    trial = _trial.get()
    if trial is not None:
        return _span_count(spans, trial.room) <= trial.room
    tally = _budget.get()
    return tally is None or _span_count(spans, tally.left) <= tally.left


def _span_count(spans: Iterable[tuple[int, int, float]], limit: int) -> int:
    """区間の並びで :func:`_segment` が打つ点の数 ``limit`` を越えたら数えるのを止めて返す"""
    total = 0
    for index, (start, stop, degrees) in enumerate(spans):
        total += len(_segment_frames(start, stop, degrees)) - (1 if index > 0 else 0)
        if total > limit:
            # 越えた所で止める 残りの区間のフレームを並べる手間も省く
            return total
    return total


def _sample_frames(start: int, stop: int, degrees: float) -> list[int]:
    """区間の中で値を出すフレーム 回る量 ``degrees`` の :data:`_BAKE_DEGREES` ごとに 1 つ

    区間のフレームの数と :data:`_BAKE_LIMIT` を越えない 区間の頭と終わりは必ず入る
    """
    length = stop - start
    count = _sample_count(length, degrees)
    return sorted({start + round(length * k / count) for k in range(count + 1)})


def _segment(
    left: int,
    right: int,
    degrees: float,
    value: Callable[[int], float],
    first: bool,
) -> list[tuple[int, float]]:
    """1 つの区間の点 中間点で頭から回り直す物は、前の区間の終わりの 1 つ手前も打つ

    前の区間の終わりと次の区間の頭は同じフレームで、値が飛ぶ 間を空けて打つと、前の点から
    次の区間の頭までを直線で結び、飛ぶはずの所がなだらかに動く
    """
    frames = _segment_frames(left, right, degrees)
    if not first:
        frames = frames[1:]
    return [(frame, value(frame)) for frame in frames]


def _segment_frames(left: int, right: int, degrees: float) -> list[int]:
    """:func:`_segment` が値を出すフレーム 数えるとき（:func:`_fits`）も同じ物を使う"""
    frames = _sample_frames(left, right, degrees)
    if right - 1 > left and right - 1 not in frames:
        frames.insert(-1, right - 1)
    return frames


def _partner(group: Sequence[str | None] | None, axis: int) -> Motion | None:
    """組の中の相手の行（``axis`` が 0 なら 1 番目、1 なら 0 番目） 無ければ ``None``"""
    if group is None or axis not in (0, 1) or len(group) < 2:
        return None
    partner = parse_motion(group[1 - axis])
    if partner is None or partner.flags & FLAG_EXPRESSION:
        # 参照式の行は先頭の値で止める（:func:`_note`） 値の並びで相手の振れ幅を変えない
        return None
    return partner


def _spun(
    motion: Motion,
    points: tuple[int, ...],
    group: Sequence[str | None] | None,
    axis: int,
    log: CompatibilityReport,
    label: str,
) -> list[tuple[int, float]] | None:
    """回転 の行を 1 フレームずつの値へ 写せなければ記録して ``None`` 焼く枠に入らなければ記録して空

    AviUtl2 v2.1.6a に描かせて測った（#606 の m6rt m7rt）

    - 始めの値 ``s`` を、終わりの値 ``e`` の周りに回す 回す角度は設定値（度）を区間の中の
      進み具合に掛けた物で、中間点ごとに頭から回り直す（値は始めの 2 つだけを使う）
    - 組の 0 番目（X など）は ``e + (s - e)cosθ - d sinθ``、1 番目（Y など）は
      ``e + d sinθ + (s - e)cosθ`` ``d`` は相手の行も 回転 ならその ``s - e``、そうでなければ自分の
      ``s - e`` 組でない項目（拡大率 など）は 0 番目と同じ 組の 2 番目（Z など）は 0
    """
    start = motion.values[0]
    end = motion.values[1] if len(motion.values) > 1 else start
    own = start - end
    partner = _partner(group, axis)
    other = own
    if partner is not None and partner.method == _SPIN and len(partner.values) > 1:
        other = partner.values[0] - partner.values[1]

    if not (math.isfinite(own) and math.isfinite(other)):
        # 値どうしの差が無限になると、点の値が数でなくなる（PR #647 の CodeRabbit の指摘）
        log.note_missing(f"AviUtl の回る動きの値が大きすぎる（先頭の値で止めた）: {label}")
        return None
    if len(points) < 2 or any(b < a for a, b in itertools.pairwise(points)):
        # 区間を確かめてから組の Z へ進む 先に Z を返すと、逆順の区間でも点を出してしまう
        # （PR #670 の CodeRabbit の指摘）
        log.note_missing(f"AviUtl の移動方法の設定値: {motion.method} {motion.extra}")
        return None
    third = group is not None and axis >= 2
    if points[-1] == points[0]:
        # 1 コマだけの物は回す前の値（AviUtl2 も端数の付いた始めの値で撮った #664 の f06）
        # 組の Z の 2 点を返すと同じフレームのキーが重なり、読み込みが例外で止まる
        # （PR #670 の CodeRabbit の指摘）
        if third:
            return [(0, 0.0)]
    elif any(b == a for a, b in itertools.pairwise(points)):
        log.note_missing(f"AviUtl の移動方法の設定値: {motion.method} {motion.extra}")
        return None
    if third:
        # 組の 3 番目は回らず 0 になる（Z軸回転 を 0 から 90 へ 回転 にしても 0 のままだった
        # m6rt06 始めの値が 0 でない物も 0 だった カメラ制御の Z -1024 から -500・標準描画の
        # Z 200 から 500 と -300 から 200 #592 の probe10 probe11）
        # 回るときの点の数で枠を確かめると、2 点しか出さない軸のせいでほかの動きまで止まる
        # ので、枠を見る前に返す（PR #647 の CodeRabbit の指摘）
        return [(0, 0.0), (points[-1] - points[0], 0.0)]

    # 式の形は cos と sin で書いた上の 2 つと同じだが、差の長さと向きの角で回す 端数まで
    # AviUtl2 にそろえるため 始めの値へ戻るコマ（回す前と 1 周した所）は、cos と sin の形
    # ではちょうど始めの値になるのに、AviUtl2 では長さの丸めの分だけ外れる（X を 0 から 100
    # は負へ、3 はちょうど 0 #664 の r10 の 54 本と r11 の 16 本が全部この形の符号と合った）
    # カメラが目標の真上や目標そのものに来るコマは、この端数で向きが決まる
    # 三角関数は OS の C ライブラリだと最後のビットが OS ごとに違い、端数の符号が変わる
    # （#670 の CI で Linux だけ外れた） 平方根は IEEE で正しく丸めると決まっているので math で
    # 長さと始めの角はコマによらないので 1 度だけ求める（多い桁の atan2 は重い）
    if axis == 1:
        # hypot は丸めが違い、端数がそろわない
        length = math.sqrt(other * other + own * own)
        origin_angle = crt.atan2(other, -own)
    else:
        length = math.sqrt(own * own + other * other)
        origin_angle = crt.atan2(own, -other)
    if not math.isfinite(length):
        # 差は有限でも二乗だけがあふれると半径が無限になり、動きが全部捨てられる そのときだけ
        # あふれない hypot で求める 端数がそろうのは二乗があふれない値だけで足りる（AviUtl2 の
        # 位置は ±100000 で止まる） AviUtl1 の位置は止めないので届く（PR #670 の CodeRabbit の指摘）
        length = math.hypot(own, other)

    def spin_value(progress: float, degrees: float) -> float:
        turn = math.pi * progress * degrees / 180.0
        if not math.isfinite(turn):
            # 設定値がとても大きいと、π を先に掛けた途中が無限になる そのときだけ度を先に
            # 割る（いつもこの順にすると、測った端数のビットが変わる PR #670 の CodeRabbit の指摘）
            turn = math.pi * (progress * degrees / 180.0)
        if axis == 1:
            return end - length * crt.cos(origin_angle + turn)
        return end + length * crt.sin(origin_angle + turn)

    if points[-1] == points[0]:
        return [(0, spin_value(0.0, 0.0))]
    degrees = _spin_degrees(motion, points)
    if degrees is None:
        log.note_missing(f"AviUtl の移動方法の設定値: {motion.method} {motion.extra}")
        return None
    if not math.isfinite(degrees * (points[-1] - points[0])):
        # 設定値は有限でも、区間の長さを掛けると無限になり、三角関数が例外で読み込みごと止まる
        # （PR #647 の CodeRabbit の指摘）
        log.note_missing(f"AviUtl の移動方法の設定値が大きすぎる: {motion.method} {motion.extra}")
        return None
    if not _fits((left, right, degrees) for left, right in itertools.pairwise(points)):
        # 値を出す前に断る（:func:`_fits`）
        _too_many(log, label)
        return []
    samples: list[tuple[int, float]] = []
    origin = points[0]
    for index, (left, right) in enumerate(itertools.pairwise(points)):

        def spin_at(
            frame: int, left: int = left, right: int = right, degrees: float = degrees
        ) -> float:
            return spin_value((frame - left) / (right - left), degrees)

        if index > 0:
            # 区間の頭は前の区間の終わりと同じフレーム 後から来る値（回り直した頭）を使う
            samples.pop()
        part = _segment(left, right, degrees, spin_at, True)
        samples.extend((frame - origin, value) for frame, value in part)
    return samples


def _spin_degrees(motion: Motion, points: tuple[int, ...]) -> float | None:
    """回転 の 1 区間で回す角度（設定値） 区切りが読めなければ ``None``"""
    if motion.flags & FLAG_SCRIPT and motion.extra.strip() == "":
        degrees: float | None = _SPIN_DEGREES
    else:
        degrees = _script_setting(motion.extra, _SPIN_DEGREES)
    if degrees is None or len(points) < 2 or any(b <= a for a, b in itertools.pairwise(points)):
        return None
    return degrees


#: 角度の組の向きを表す 4 元数（w, x, y, z）
Quaternion = tuple[float, float, float, float]


def _quaternion(x: float, y: float, z: float) -> Quaternion:
    """X → Y → Z の角度（度）の組の向き 行列で書くと ``Rx(x) Ry(y) Rz(z)``

    並びは AviUtl2 に描かせて決めた（#606 の m7lr01） Z を含めて回すと、``Rz Ry Rx`` では
    奥行きの符号が逆になり、絵の大きさが測った物と合わなかった
    """

    def half(degrees: float) -> tuple[float, float]:
        radians = math.radians(degrees) / 2.0
        return math.cos(radians), math.sin(radians)

    cx, sx = half(x)
    cy, sy = half(y)
    cz, sz = half(z)
    # (cx + sx i)(cy + sy j)(cz + sz k)
    w1, x1, y1, z1 = cx * cy, sx * cy, cx * sy, sx * sy
    return (
        w1 * cz - z1 * sz,
        x1 * cz + y1 * sz,
        y1 * cz - x1 * sz,
        w1 * sz + z1 * cz,
    )


def _angles(q: Quaternion) -> tuple[float, float, float]:
    """4 元数を X → Y → Z の角度（度）の組へ Y は -90〜90、X と Z は -180〜180

    AviUtl2 は Y を 90 度の内側へ収める並びで戻した（Y が -200 の行は X と Z が 180、Y が 20
    になった #606 の m6lr07）
    """
    w, x, y, z = q
    m02 = 2.0 * (x * z + y * w)
    m12 = 2.0 * (y * z - x * w)
    m22 = 1.0 - 2.0 * (x * x + y * y)
    m01 = 2.0 * (x * y - z * w)
    m00 = 1.0 - 2.0 * (y * y + z * z)
    pitch = math.degrees(math.asin(max(-1.0, min(1.0, m02))))
    if abs(m02) > 1.0 - 1e-9:
        # Y が ±90 度では X と Z の回転が同じ軸になり、上の 2 つの成分がどちらも 0 になる
        # 丸めの残りから別々に解くと、元と違う向きになる（PR #647 の CodeRabbit の指摘）
        # X を 0 に決め、残りを Z へまとめる Rx(0) Ry(±90) Rz(z) の 1 行目と 2 行目から解く
        m10 = 2.0 * (x * y + z * w)
        m11 = 1.0 - 2.0 * (x * x + z * z)
        return 0.0, pitch, math.degrees(math.atan2(m10, m11))
    roll = math.degrees(math.atan2(-m12, m22))
    yaw = math.degrees(math.atan2(-m01, m00))
    return roll, pitch, yaw


def _slerp(a: Quaternion, b: Quaternion, amount: float) -> Quaternion:
    """近い向きを通って回す 内積が負なら片方を裏返す（AviUtl2 も短い向きで回った）"""
    dot = sum(left * right for left, right in zip(a, b, strict=True))
    if dot < 0.0:
        b = (-b[0], -b[1], -b[2], -b[3])
        dot = -dot
    if dot > 0.9999:
        mixed = tuple(left + (right - left) * amount for left, right in zip(a, b, strict=True))
    else:
        theta = math.acos(dot)
        far = math.sin(theta)
        first = math.sin((1.0 - amount) * theta) / far
        second = math.sin(amount * theta) / far
        mixed = tuple(first * left + second * right for left, right in zip(a, b, strict=True))
    norm = math.sqrt(sum(part * part for part in mixed))
    return (mixed[0] / norm, mixed[1] / norm, mixed[2] / norm, mixed[3] / norm)


def _still(frame: int) -> float:
    """組の相手の行が無いときの値 書かれていない項目は 0 と見る（既定の位置と角度が 0 なので）"""
    del frame
    return 0.0


def _member_values(
    raw: str | None, points: tuple[int, ...], label: str = ""
) -> Callable[[int], float] | None:
    """組の相手の行の、クリップ先頭からのフレームでの値 動きが写せない行は先頭の値のまま

    ``label`` は相手の行を出力するときと同じ項目名 ランダム移動 の乱数の種に使うので、違うと
    回る軸が前提にした相手の動きと、出力された相手の動きが食い違う（PR #647 の CodeRabbit の指摘）
    焼いてみる枠が尽きて相手を作れなければ ``None``
    """
    motion = parse_motion(raw)
    if motion is None:
        return _still
    if motion.flags & FLAG_EXPRESSION:
        # 参照式の行は先頭の値で止める（:func:`_note`） 区切りの値を角度に使わない
        first = motion.first
        return lambda _frame: first
    if motion.method in _ROTATED or motion.method == _SPIN:
        # 回す行どうしは角度の組として一緒に回す 区切りの値は書かれた値そのもの
        values = motion.values
        if len(values) == len(points):
            table = dict(zip((point - points[0] for point in points), values, strict=True))
            return lambda frame: table.get(frame, values[0])
        return lambda frame: values[0] if frame == 0 else values[-1]
    quiet = CompatibilityReport()
    trial = _trial.get()
    partnering = _partnering.set(True)
    try:
        return _partner_values(raw, points, label, quiet, trial)
    finally:
        _partnering.reset(partnering)


def _partner_values(
    raw: str | None,
    points: tuple[int, ...],
    label: str,
    quiet: CompatibilityReport,
    trial: _Trial | None,
) -> Callable[[int], float] | None:
    """:func:`_member_values` の、行を値へする所 焼いてみている間は作った相手を取っておく"""
    if trial is None:
        # 焼いてみていない（:func:`bake_budget` の外か、直に呼ばれた） 相手の点は残さないので、
        # 出力の枠から取らない
        token = _budget.set(None)
        try:
            return animated_value(raw, points=points, log=quiet, label=label).at
        finally:
            _budget.reset(token)
    key = (raw or "", points, label)
    kept = trial.partners.get(key)
    if kept is not None:
        trial.partners.move_to_end(key)
        return kept
    # 相手の点は焼いてみる枠から取るが、出力に残る点には数えない
    before = trial.counting
    trial.counting = False
    try:
        animated = animated_value(raw, points=points, log=quiet, label=label)
    finally:
        trial.counting = before
    if trial.failed:
        return None
    trial.partners[key] = animated.at
    while len(trial.partners) > _PARTNER_KEEP:
        trial.partners.popitem(last=False)
    return animated.at


def _turned(
    motion: Motion,
    points: tuple[int, ...],
    group: Sequence[str | None] | None,
    axis: int,
    log: CompatibilityReport,
    label: str,
    *,
    angular: bool = False,
    labels: Sequence[str] | None = None,
) -> list[tuple[int, float]] | None:
    """(回転) の付く行を 1 フレームずつの値へ 写せなければ ``None`` 焼く枠に入らなければ記録して空

    組の 3 つの行の値を X → Y → Z の回転の角度と見て向きにし、区間の始めと終わりの向きの間を
    短い向きで回して、角度の組へ戻した値のうちこの行の物を使う AviUtl2 v2.1.6a に描かせて
    測った（#606 の m6lr m7lr X が -300 から 300 へ動く行は 60 から -60 へ 0 を通って動き、
    Y も (回転) で -150 から 150 なら X は -120 から ±180 をまたいで 120 へ動いた）
    組の相手が (回転) でなければ、その行の区切りの値を角度に使い、相手の行はそのまま動く
    補間移動(回転) は回す割合を測った形（:data:`_HOKAN_ROTATED_TWO`）で進める

    戻した角度は ±180 で折り返す ``angular`` の項目（角度として描く）は、隣の点と同じ周へ
    そろえて逆向きに 1 周しないようにする 位置の項目は折り返しの前後が別の位置なので、
    飛ぶ所の前後のフレームを打って、間を直線でつながない（PR #647 の Codex の指摘）
    """
    frames = _frames_for(motion, points)
    if frames is None:
        return None
    if len(motion.values) != len(points):
        # 両端へ寄せて回す 中間点の値は落ちるので記録に残す（:func:`animated_value` と同じ）
        log.note_missing(f"AviUtl の中間点より値が少ない: {label}")
    if group is None or axis > 2:
        return None
    if not _fits((left, right, 0.0) for left, right in itertools.pairwise(frames)):
        # 回らなくても区間の両端（と終わりの 1 つ手前）は打つ それだけで枠を越えるなら、
        # 組の相手の値を作る前に止める
        _too_many(log, label)
        return []
    plan = _turn_plan(motion, points, group, axis, labels)
    if plan == "full":
        _too_many(log, label)
        return []
    if plan == "bad":
        log.note_missing(f"AviUtl の組の相手の値が大きすぎる（先頭の値で止めた）: {label}")
        return []
    if plan is None or isinstance(plan, str):
        return None
    ends, own = plan
    if not _fits((left, right, _between(a, b)) for left, right, a, b in ends):
        # 区間の両端の向きから打つ点の数を数え、値を出す前に止める 折り返しで足す点は値を出す
        # まで分からないので、越えたかどうかの最後は :func:`_baked` が実際の数で決める
        _too_many(log, label)
        return []
    curve = _HOKAN_ROTATED_TWO if motion.method.startswith("補間移動") else None
    origin = points[0]
    samples: list[tuple[int, float]] = []
    for index, (left, right, a, b) in enumerate(ends):

        def turn_at(
            frame: int,
            left: int = left,
            right: int = right,
            a: Quaternion = a,
            b: Quaternion = b,
        ) -> float:
            amount = (frame - left) / (right - left)
            if curve is not None:
                amount = _ease_curve(amount, curve)
            return _angles(_slerp(a, b, amount))[own]

        # 区間の頭も入れて折り返しを調べてから、前の区間の終わりと重なる頭を除く 頭を先に除くと、
        # 前の区間の終わりから次の点までの飛びを調べず、直線でつないでしまう
        # （PR #647 の CodeRabbit の指摘 170 180 190 の X は 180 の中間点の直後で -180 へ飛ぶ）
        part = _segment(left, right, _between(a, b), turn_at, True)
        part = _split_jumps(part, turn_at, wraps=angular)
        if index > 0:
            part = part[1:]
        samples.extend((frame - origin, value) for frame, value in part)
    if angular:
        samples = _unwrapped(samples)
    return samples


#: 区間ごとの両端（始め・終わり・始めの向き・終わりの向き）
_Ends = list[tuple[int, int, Quaternion, Quaternion]]


def _turn_plan(
    motion: Motion,
    points: tuple[int, ...],
    group: Sequence[str | None],
    axis: int,
    labels: Sequence[str] | None = None,
) -> tuple[_Ends, int] | str | None:
    """(回転) の行の区間ごとの両端の向きと、組の中のこの行の番号

    写せなければ ``None`` 相手の値を作る一時の枠が尽きれば ``"full"`` 相手の値が数として
    扱えなければ ``"bad"`` 移動量指定 の相手は有限の入力から無限の値を作りうる そのまま
    三角関数へ渡すと例外で読み込みごと止まる（PR #647 の CodeRabbit の指摘）
    """
    frames = _frames_for(motion, points)
    if frames is None or axis > 2:
        return None
    lines = list(group)
    members: list[Callable[[int], float]] = []
    for index in range(3):
        raw = _line_of(motion) if index == axis else (lines[index] if index < len(lines) else None)
        name = labels[index] if labels is not None and index < len(labels) else ""
        member = _member_values(raw, points, name)
        if member is None:
            return "full"
        members.append(member)
    origin = points[0]
    values = {frame: tuple(member(frame - origin) for member in members) for frame in set(frames)}
    if not all(math.isfinite(value) for row in values.values() for value in row):
        return "bad"
    ends = [
        (left, right, _quaternion(*values[left]), _quaternion(*values[right]))
        for left, right in itertools.pairwise(frames)
    ]
    return ends, axis


def _between(a: Quaternion, b: Quaternion) -> float:
    """2 つの向きの間の角度（度） 戻した角度の組はこの何倍かまで速く動きうるので 4 倍で見る"""
    dot = min(1.0, abs(sum(left * right for left, right in zip(a, b, strict=True))))
    return 4.0 * math.degrees(2.0 * math.acos(dot))


#: 飛ぶと見る差（度） Y が ±90 をまたぐと X と Z がちょうど 180 飛ぶ 180 を越える物だけを
#: 見ると、この飛びを直線で結んで途中が -90 になる（PR #647 の Codex の指摘） 点は回る量
#: 3 度ごとに打つので、滑らかな動きの隣どうしはこれに届かない 届いても前後を打つだけで、
#: 動きは変わらない
_JUMP = 179.0


def _jumps(low: float, high: float, wraps: bool) -> bool:
    """``low`` から ``high`` の間で値が飛ぶか ``wraps`` の角度は 360 の倍数の差を飛びと見ない"""
    change = high - low
    if wraps:
        # 179 から -179 は同じ周へそろえれば 2 度（:func:`_unwrapped`） 飛ぶのは周をそろえても
        # 残る 180 の飛び（Y が ±90 をまたぐ所）だけ
        change -= 360.0 * round(change / 360.0)
    return abs(change) >= _JUMP


def _split_jumps(
    part: list[tuple[int, float]], value: Callable[[int], float], *, wraps: bool = False
) -> list[tuple[int, float]]:
    """値が飛ぶ所をまたぐ点の間に、飛ぶ所の前後のフレームを足す

    飛ぶのは ±180 の折り返しと、Y が ±90 をまたぐときの X と Z の 180 の飛び ``wraps`` は
    角度として描く項目で、折り返しは :func:`_unwrapped` がそろえるので 180 の飛びだけを見る
    """
    found: list[tuple[int, float]] = []
    for (left, low), (right, high) in itertools.pairwise(part):
        if not found:
            found.append((left, low))
        if _jumps(low, high, wraps) and right - left > 1:
            # 飛ぶ所を半分ずつ狭めて探す 値は区間の中で滑らかなので、飛ぶのはここだけ
            begin, stop = left, right
            while stop - begin > 1:
                middle = (begin + stop) // 2
                if _jumps(low, value(middle), wraps):
                    stop = middle
                else:
                    begin = middle
            for frame in (begin, stop):
                if left < frame < right:
                    found.append((frame, value(frame)))
        found.append((right, high))
    return found if found else part


def _unwrapped(samples: list[tuple[int, float]]) -> list[tuple[int, float]]:
    """角度の点を、隣の点と同じ周の続いた値へ（179 の次の -179 は 181）"""
    found: list[tuple[int, float]] = []
    for frame, value in samples:
        if found:
            previous = found[-1][1]
            value += 360.0 * round((previous - value) / 360.0)
        found.append((frame, value))
    return found


def _line_of(motion: Motion) -> str:
    """読んだ行を、``parse_motion`` が読み直せる形へ戻す 組の相手と同じ道で値を引くため"""
    text = ",".join(_plain(value) for value in motion.values)
    if not motion.method:
        return text
    tail = f"|{motion.extra}" if motion.extra else ""
    return f"{text},{motion.method},{motion.flags}{tail}"


def _ease_curve(amount: float, curve: tuple[float, float, float, float]) -> float:
    """``cubic-bezier`` の形で進み具合を曲げる キーフレームの補間と同じ計算を使う"""
    probe = AnimatedValue(
        0.0,
        (
            Keyframe(
                frame=0,
                value=0.0,
                interpolation=Interpolation.BEZIER,
                control_points=curve,
            ),
            Keyframe(frame=1_000_000, value=1.0),
        ),
    )
    return probe.at(amount * 1_000_000)
