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

from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.core.model import AnimatedValue, Interpolation, Keyframe

__all__ = [
    "BakeTally",
    "Motion",
    "animated_value",
    "bake_budget",
    "from_aviutl1",
    "next_object",
    "parse_motion",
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
    """
    scale = convert if convert is not None else (lambda value: value)
    motion = parse_motion(raw)
    if motion is None:
        if raw is not None:
            # 項目はあるのに数として読めない 既定値へ置き換えたことを残す
            log.note_missing(f"AviUtl の数として読めない値: {label}")
        # 項目そのものが無い行 既定値にも変換を掛ける（透明度 0 は不透明 1）
        return AnimatedValue(scale(default))

    if motion.method in _SCRIPTED and not motion.flags & FLAG_EXPRESSION:
        scripted = _scripted(motion, points, log, label)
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
        return _baked(spun, scale, log, label, group, points)

    # 写せるかどうかは先に見る 値が動かなくても、参照式やスクリプトなら
    # 時間で変わりうる 記録に残さないと、静止したことに気付けない
    usable = _note(motion, log, label)
    if motion.method in _ROTATED and usable and group is not None:
        # 組の無い項目（拡大率 など）は角度の組にならず、(回転) の無い移動方法と同じに動く
        # （AviUtl2 v2.1.6a で 拡大率 100 から 200 の 直線移動(回転) は 200 へまっすぐ大きくなった
        # PR #647 の m8lr01）
        turned = _turned(motion, points, group, axis, log, label, angular=angular)
        if turned is not None:
            if not turned:
                # 焼く枠に入らずに断った 記録は済んでいる
                return AnimatedValue(scale(motion.first))
            return _baked(turned, scale, log, label, group, points)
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
        keyframes = _hokan(motion.values, frames, motion.flags, scale)
        return AnimatedValue(keyframes[0].value, keyframes)
    interpolation = _interpolation(motion)
    keyframes = tuple(
        Keyframe(frame=frame, value=scale(value), interpolation=interpolation)
        for frame, value in zip(frames, motion.values, strict=True)
    )
    return AnimatedValue(scale(motion.first), keyframes)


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
    if not _room(len(steps) + len(tail)):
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

#: 1 回の読み込みで焼いてよいキーフレームの数の合計（:func:`bake_budget`）
#: 1 つは保存で 70 バイトほどなので、100 万で 70 MB 作品の大きさの上限（512 MB
#: ``serialize.PROJECT_SIZE_LIMIT``）の内に収め、ほかの中身の分を残す 超えた物は焼かずに
#: 先頭の値で止めて記録する 読み込みは通るのに、保存で作品ごと断られるのを防ぐ
_BAKE_BUDGET = 1_000_000

#: 1 回の読み込みで、組の相手の行を角度に使うために一時に作ってよい点の数の合計
#: 出力の枠（:data:`_BAKE_BUDGET`）とは別に数える 相手の点は保存しないので出力の枠から取ると
#: 枠に入る行まで止まり、取らないと、相手の長い反復移動を何度でも作れて読み込みが止まらない
#: （PR #647 の CodeRabbit の指摘） 尽きたら、その相手を使う (回転) の行を先頭の値で止める
_SCRATCH_BUDGET = 5_000_000

#: 取っておく組の相手の値の数（行と区切りの組） 1 つのオブジェクトの軸の組は続けて解くので、
#: 同じ相手を複数の軸から読む使い回しは数個で足りる 読み込みの終わりまで全部を残すと、
#: オブジェクトの数だけ相手の点がたまる（PR #647 の CodeRabbit の指摘 200 個で 2000 万点）
_PARTNER_KEEP = 8


@dataclass
class _Grant:
    """組で回る行を、組で丸ごと焼くか止めるかの決め（:func:`_group_grant`）"""

    #: ``"ok"`` は焼く ``"full"`` は枠に入らない ``"bad"`` は相手の値が数として扱えない
    state: str
    #: 組の行のために先に取っておいた焼ける数の残り
    reserve: int = 0
    #: まだ焼いていない組の行の数 0 になったら決めを捨てる 同じ行の並びの別の組が、使い
    #: 切った決めを引き継いで枠を通らずに焼くのを防ぐ
    members: int = 0


@dataclass
class BakeTally:
    """1 回の読み込みの焼く枠 :func:`bake_budget` が渡す"""

    #: 残っている焼ける数
    left: int
    #: 枠に入らずに先頭の値で止めた項目の数 読み込みの終わりの知らせと AI の道具の戻り値に
    #: 載せる 互換性レポートは前の読み込みの記録も残すので、今の読み込みの分はここで数える
    stopped: int = 0
    #: 焼いた点の数 作品が保存できる大きさに収まるかを読み込みの後に確かめる目安
    baked: int = 0
    #: 組の相手の値を一時に作れる残りの数（:data:`_SCRATCH_BUDGET`）
    #: 既定は作ったときの :data:`_SCRATCH_BUDGET`（試験で小さくできるように、定義のときに決めない）
    scratch: int = field(default_factory=lambda: _SCRATCH_BUDGET)
    #: 出した組の相手の値（行と区切りごと） 新しい物から :data:`_PARTNER_KEEP` 個だけ持つ
    partners: OrderedDict[tuple[str, tuple[int, ...]], Callable[[int], float]] = field(
        default_factory=OrderedDict
    )
    #: 組（組の行の並びと区切り）ごとの決め
    groups: dict[tuple[tuple[str | None, ...], tuple[int, ...]], _Grant] = field(
        default_factory=dict
    )


#: 今の読み込みの枠 :func:`bake_budget` の中だけ持つ
_budget: ContextVar[BakeTally | None] = ContextVar("aviutl_bake_budget", default=None)


@contextmanager
def bake_budget(limit: int | None = None) -> Iterator[BakeTally]:
    """この中で焼くキーフレームの合計を ``limit`` までにする 入れ子では外の枠をそのまま使う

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


def next_object() -> None:
    """次のオブジェクトへ移る 組の相手の値と組の決めを捨てる

    どちらも 1 つのオブジェクトの軸の組を解く間だけ使う 読み込みの終わりまで残すと、
    オブジェクトの数だけ相手の点がたまる（PR #647 の CodeRabbit の指摘）
    """
    tally = _budget.get()
    if tally is not None:
        tally.partners.clear()
        tally.groups.clear()


def _release(group: Sequence[str | None] | None, points: tuple[int, ...]) -> None:
    """組で焼くと決めた行を 1 つ済ませる 全部済んだら決めを捨てる"""
    tally = _budget.get()
    if tally is None:
        return
    key = _group_key(group, points)
    grant = tally.groups.get(key)
    if grant is None or grant.state != "ok":
        return
    grant.members -= 1
    if grant.members <= 0:
        del tally.groups[key]


def _room(count: int) -> bool:
    """焼く枠に ``count`` 個が入るか 取りはしない 値を出す前に見て、入らない物の計算を省く"""
    tally = _budget.get()
    return tally is None or tally.left >= count


def _take(count: int) -> bool:
    """焼く枠から ``count`` 個を取る 足りなければ取らずに ``False``"""
    tally = _budget.get()
    if tally is None:
        return True
    if tally.left < count:
        return False
    tally.left -= count
    tally.baked += count
    return True


def _too_many(log: CompatibilityReport, label: str) -> None:
    """焼く枠に入らずに先頭の値で止めたことを記録し、今の読み込みの止めた数に足す"""
    log.note_missing(f"AviUtl の回る動きを焼く点が多すぎる（先頭の値で止めた）: {label}")
    tally = _budget.get()
    if tally is not None:
        tally.stopped += 1


def _baked(
    samples: list[tuple[int, float]],
    scale: Callable[[float], float],
    log: CompatibilityReport,
    label: str,
    group: Sequence[str | None] | None = None,
    points: tuple[int, ...] = (),
) -> AnimatedValue:
    """測った決まりで出した値を、直線で結ぶキーフレームへ 焼く枠を越えたら先頭の値で止める

    組で焼くと決めた行（:func:`_group_grant`）は、先に取っておいた数から取る 折り返しで足す点
    （:func:`_split_jumps`）は取っておいた数に入らないので残りの枠から取り、枠が尽きていても
    止めない 組の 1 つの軸だけを止めると、円にも止まった組にもならない形になる
    """
    tally = _budget.get()
    grant = None if tally is None else tally.groups.get(_group_key(group, points))
    if tally is not None and grant is not None and grant.state == "ok":
        used = min(grant.reserve, len(samples))
        grant.reserve -= used
        extra = min(len(samples) - used, tally.left)
        tally.left -= extra
        tally.baked += len(samples)
        _release(group, points)
    elif not _take(len(samples)):
        _too_many(log, label)
        return AnimatedValue(scale(samples[0][1]))
    keyframes = tuple(
        Keyframe(frame=frame, value=scale(value), interpolation=Interpolation.LINEAR)
        for frame, value in samples
    )
    return AnimatedValue(keyframes[0].value, keyframes)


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
      ``s - e`` 組でない項目（拡大率 など）は 0 番目と同じ 組の 2 番目（Z など）は始めの値のまま
    """
    degrees = _spin_degrees(motion, points)
    if degrees is None:
        log.note_missing(f"AviUtl の移動方法の設定値: {motion.method} {motion.extra}")
        return None
    start = motion.values[0]
    end = motion.values[1] if len(motion.values) > 1 else start
    if not math.isfinite(degrees * (points[-1] - points[0])):
        # 設定値は有限でも、区間の長さを掛けると無限になり、三角関数が例外で読み込みごと止まる
        # （PR #647 の CodeRabbit の指摘）
        log.note_missing(f"AviUtl の移動方法の設定値が大きすぎる: {motion.method} {motion.extra}")
        return None
    own = start - end
    partner = _partner(group, axis)
    other = own
    if partner is not None and partner.method == _SPIN and len(partner.values) > 1:
        other = partner.values[0] - partner.values[1]
    if not (math.isfinite(own) and math.isfinite(other)):
        # 値どうしの差が無限になると、点の値が数でなくなる（PR #647 の CodeRabbit の指摘）
        log.note_missing(f"AviUtl の回る動きの値が大きすぎる（先頭の値で止めた）: {label}")
        return None
    if group is not None:
        if not _granted(group, points, log, label):
            return []
    elif not _fits((left, right, degrees) for left, right in itertools.pairwise(points)):
        # 値を出す前に断る（:func:`_fits`）
        _too_many(log, label)
        return []
    if group is not None and axis >= 2:
        # 組の 3 番目は回らない（Z軸回転 を 0 から 90 へ 回転 にしても 0 のままだった m6rt06）
        return [(0, start), (points[-1] - points[0], start)]
    samples: list[tuple[int, float]] = []
    origin = points[0]
    for index, (left, right) in enumerate(itertools.pairwise(points)):

        def spin_at(frame: int, left: int = left, right: int = right) -> float:
            angle = math.radians(degrees * (frame - left) / (right - left))
            if axis == 1:
                return end + other * math.sin(angle) + own * math.cos(angle)
            return end + own * math.cos(angle) - other * math.sin(angle)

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


def _group_key(
    group: Sequence[str | None] | None, points: tuple[int, ...]
) -> tuple[tuple[str | None, ...], tuple[int, ...]]:
    return (tuple(group) if group is not None else (), points)


def _granted(
    group: Sequence[str | None], points: tuple[int, ...], log: CompatibilityReport, label: str
) -> bool:
    """組で回る行を焼いてよいか 断るときは記録する（:func:`_group_grant`）"""
    grant = _group_grant(group, points)
    if grant.state == "full":
        _too_many(log, label)
        return False
    if grant.state == "bad":
        log.note_missing(f"AviUtl の組の相手の値が大きすぎる（先頭の値で止めた）: {label}")
        return False
    return True


def _group_grant(group: Sequence[str | None], points: tuple[int, ...]) -> _Grant:
    """組の中で回る行（回転 と (回転)）を、合わせて枠に入るときだけ丸ごと焼くと決める

    軸ごとに決めると、先の軸が枠を使って後の軸だけ止まり、円にも止まった組にもならない
    （PR #647 の CodeRabbit の指摘） 最初の軸を解くときに組の全部の行の点の数を数え、入れば
    その数を先に取っておく 決めは組ごとに 1 度だけで、後の軸は同じ決めに従う
    """
    tally = _budget.get()
    if tally is None:
        return _Grant("ok")
    key = _group_key(group, points)
    found = tally.groups.get(key)
    if found is not None:
        return found
    grant = _group_need(group, points, tally)
    tally.groups[key] = grant
    return grant


def _group_need(group: Sequence[str | None], points: tuple[int, ...], tally: BakeTally) -> _Grant:
    """:func:`_group_grant` の数え 枠に入れば取っておいた数を持つ決めを返す"""
    turning: list[tuple[int, Motion]] = []
    for index, raw in enumerate(group[:3]):
        motion = parse_motion(raw)
        if motion is None or motion.flags & FLAG_EXPRESSION:
            continue
        if motion.method == _SPIN or motion.method in _ROTATED:
            turning.append((index, motion))
    # 区切りごとに 1 点は打つ 値を出す前（相手の値を作る前）にこれだけで越えるなら止める
    if len(turning) * len(points) > tally.left:
        return _Grant("full")
    need = 0
    counted = 0
    for index, motion in turning:
        room = tally.left - need
        if motion.method == _SPIN:
            degrees = _spin_degrees(motion, points)
            if degrees is None or not math.isfinite(degrees * (points[-1] - points[0])):
                # 写せない行は焼かない 記録はその行を解くときに残す
                continue
            if index >= 2:
                need += 2
                counted += 1
                continue
            spans = [(left, right, degrees) for left, right in itertools.pairwise(points)]
        else:
            plan = _turn_plan(motion, points, group, index)
            if isinstance(plan, str):
                return _Grant(plan)
            if plan is None:
                continue
            spans = [(left, right, _between(a, b)) for left, right, a, b in plan[0]]
        need += _span_count(spans, room)
        counted += 1
        if need > tally.left:
            return _Grant("full")
    tally.left -= need
    return _Grant("ok", need, counted)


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


def _member_values(raw: str | None, points: tuple[int, ...]) -> Callable[[int], float] | None:
    """組の相手の行の、クリップ先頭からのフレームでの値 動きが写せない行は先頭の値のまま

    一時の計算の枠（:data:`_SCRATCH_BUDGET`）が尽きて相手を作れなければ ``None``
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
    tally = _budget.get()
    if tally is None:
        return animated_value(raw, points=points, log=quiet, label="").at
    key = (raw or "", points)
    kept = tally.partners.get(key)
    if kept is not None:
        tally.partners.move_to_end(key)
        return kept
    # 相手の点は保存しないので出力の枠から取らず、一時の計算の枠から取る 相手は自分の番に
    # 出力の枠から取る ここでも取ると同じ行を 2 度数え、枠に入る相手が止まる
    scratch = BakeTally(tally.scratch)
    token = _budget.set(scratch)
    try:
        animated = animated_value(raw, points=points, log=quiet, label="")
    finally:
        _budget.reset(token)
    tally.scratch = scratch.left
    if scratch.stopped:
        return None
    tally.partners[key] = animated.at
    while len(tally.partners) > _PARTNER_KEEP:
        tally.partners.popitem(last=False)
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
    if not _granted(group, points, log, label):
        return []
    plan = _turn_plan(motion, points, group, axis)
    if isinstance(plan, str) or plan is None:
        # 組の決めでは数えた行がここで写せなくなった（一時の枠が尽きたなど） 決めを済ませる
        _release(group, points)
    if plan == "full":
        _too_many(log, label)
        return []
    if plan == "bad":
        log.note_missing(f"AviUtl の組の相手の値が大きすぎる（先頭の値で止めた）: {label}")
        return []
    if plan is None or isinstance(plan, str):
        return None
    ends, own = plan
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
        if not angular:
            part = _split_jumps(part, turn_at)
        if index > 0:
            part = part[1:]
        samples.extend((frame - origin, value) for frame, value in part)
    if angular:
        samples = _unwrapped(samples)
    return samples


#: 区間ごとの両端（始め・終わり・始めの向き・終わりの向き）
_Ends = list[tuple[int, int, Quaternion, Quaternion]]


def _turn_plan(
    motion: Motion, points: tuple[int, ...], group: Sequence[str | None], axis: int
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
        member = _member_values(raw, points)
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


def _split_jumps(
    part: list[tuple[int, float]], value: Callable[[int], float]
) -> list[tuple[int, float]]:
    """±180 の折り返しをまたぐ点の間に、飛ぶ所の前後のフレームを足す"""
    found: list[tuple[int, float]] = []
    for (left, low), (right, high) in itertools.pairwise(part):
        if not found:
            found.append((left, low))
        if abs(high - low) > 180.0 and right - left > 1:
            # 飛ぶ所を半分ずつ狭めて探す 値は区間の中で滑らかなので、飛ぶのはここだけ
            begin, stop = left, right
            while stop - begin > 1:
                middle = (begin + stop) // 2
                if abs(value(middle) - low) > 180.0:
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
