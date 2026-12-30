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
中間点のある補間移動と 補間移動(回転) は #661 で突き止めた AviUtl2 と同じ式で写す
（:class:`_HokanTrack` と :func:`_rotated_inner`） 参照式は再現できないので、先頭の値で
写して未対応として記録する 黙って直線で動かすと、実物と違う動きが出たまま気付けない
"""

from __future__ import annotations

import bisect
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
from functools import cache
from typing import Literal

import numpy as np
from numpy.polynomial import Polynomial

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
    "borrowed_pair",
    "claimed_points",
    "from_aviutl1",
    "has_curve_room",
    "has_room",
    "is_curved",
    "parse_motion",
    "turned_by_partner",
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
#: 旗のある 3 つは、#661 で突き止めた式（:class:`_HokanTrack`）の形へ寄せ直した 600 動く中で
#: 0.3 画素の内（前の数は 1 画素ずれた m6hk14 m7hk04） 1 本のベジェのまま画面から直せる
_HOKAN_TWO: dict[int, tuple[float, float, float, float]] = {
    0: (0.23, 0.205, 0.77, 0.795),
    FLAG_ACCELERATE: (0.292, 0.0, 0.715, 0.742),
    FLAG_DECELERATE: (0.285, 0.258, 0.708, 1.0),
    FLAG_ACCELERATE | FLAG_DECELERATE: (0.291, 0.0, 0.709, 1.0),
}

#: 補間移動(回転) の内側の点の寄せ方（#661） 中間点の向きから、前後の区間の回転の差のこの数倍だけ
#: 戻した所に内側の点を置く 1 軸の物では、区間の端の速さが「その区間の回転の 1/√3 と、隣の区間の
#: 回転の 1 - 1/√3 を足した物」になる数 AviUtl2 v2.1.6a に描かせた 31 本（m6lr05 m6lr06
#: m9lr01〜m9lr29）のどれも 0.6 画素の内に重なった
_ROTATED_INNER = (1.0 - 1.0 / math.sqrt(3.0)) / 4.0

#: 中間点のある補間移動の時間の進み（#661） 区間ごとに進み具合を 3 次の式で曲げる強さ
#: 中間点では前後の点の間のフレーム数の半分、両端では端の区間のフレーム数で 1 つ進む速さを、
#: この数だけ速くする AviUtl2 v2.1.6a に描かせた 67 本（m6hk m9hk）のどれも、この数で
#: 0.5 画素（測った位置の丸め）の内に重なった 1.13 や 1.12 にすると、600 動く中で
#: 1 画素ずれる物が出る
_HOKAN_PACE = 1.125
#: 中間点のある補間移動を区切ったベジェで写すときの、式との差の上限（AviUtl の値の単位）
#: 画素なら 0.05 で、描いた位置は 1 画素も動かない 0.01 にしても絵は変わらず、点が 4 割増えた
#: （600 動く 60 フレームの物で 1 行 13 点ほど）
_HOKAN_TOLERANCE = 0.05
#: 振れ幅の小さい物の差の上限は、振れ幅のこの割合まで（25 より小さい振れ幅で効く）
#: 0.05 のままだと、秒や倍率のように 1 前後で動く項目が粗い曲線になる 音量フェード の イン を
#: 0.20,0.90,0.40 と動かすと、音の大きさが AviUtl2 から 0.039 ずれた（#595 の ``curve_fade``）
_HOKAN_FINE = 1.0 / 500.0
#: 振れ幅の大きい物の差の上限は、振れ幅に対する割合で決める 絶対の差だけで区切ると、
#: 振れ幅が桁違いの物（1e300 など）は 1 フレームずつまで区切り、長いオブジェクトで点が溢れる
_HOKAN_RELATIVE = 1e-6
#: 補間移動の値の大きさの上限 これより大きい値の行は、曲線を求める入口で 2 の冪で割って
#: 1 より小さくしてから求める（:func:`_hokan`） 2 の冪で割っても仮数は変わらないので、ずれ・傾き・
#: 制御点の計算がどれも溢れずに同じ形になる 普通の大きさの値は割らないので、結果のビットも変わらない
#: 値の大きさごとに演算の順を変えて溢れを避けると、別の式で溢れが残る（PR #669 の CodeRabbit の
#: 3 回の指摘 振れ幅・傾き・制御点）
_HOKAN_SAFE = 2.0**500
#: 区切りを 1 つ確かめる手間を、焼く点いくつぶんと数えるか（補間移動の枠 :data:`_CURVE_BUDGET`）
#: 回る動きの 1 点は 2 マイクロ秒ほど、区切りを確かめる :meth:`_HokanTrack._piece` は 330 マイクロ
#: 秒ほど、1 フレームの区切りを寄せる :meth:`_HokanTrack._closest` は 1.3 ミリ秒ほどかかった
_PIECE_WORK = 200
_CLOSEST_WORK = 800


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

    @property
    def varies(self) -> bool:
        """時間で変わりうるか 値を 1 つに決めてよいかは、並んだ値でなく必ずこれで見る

        値が同じでも、参照式やスクリプトの移動方法なら変わる（``100,100,回転,4|360`` や
        ``1,1,直線移動,8|obj.frame``） 並んだ値だけで見ると、先頭の値で止めたことが記録に
        残らない 見る所ごとに書くと旗を忘れるので、ここ 1 つにまとめる
        旗の無い行で、同じ値でも変わると見るのは 移動量指定 だけ 0 でなければ 1 フレームに
        その値ずつ進む 反復移動 と ランダム移動 は 2 つの値の間しか動かず、回転 は終わりの値の周りを
        回るので、同じ値なら固定 これも変わると見ると、動かない拡大率 100 が未対応に数えられ、
        簡易変形の形まで変わる（PR #672 の CodeRabbit の指摘）
        同じ値の 回転 が動くのは組（X と Y など）の相手が回る時だけで、1 行からは分からない
        相手のある項目を見る所は :func:`turned_by_partner` も見る
        """
        return (
            self.moves
            or bool(self.flags & (FLAG_EXPRESSION | FLAG_SCRIPT))
            or (self.method == "移動量指定" and len(self.values) == 2 and self.last != 0.0)
        )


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
        keyframes = _hokan(
            motion.values,
            frames,
            motion.flags,
            scale,
            log,
            label,
            _hokan_partners(motion, group, axis, len(points)) if frames == points else (),
        )
        _curved(sum(keyframe.control_points is not None for keyframe in keyframes))
        return AnimatedValue(keyframes[0].value, keyframes)
    interpolation = _interpolation(motion)
    keyframes = tuple(
        Keyframe(frame=frame, value=scale(value), interpolation=interpolation)
        for frame, value in zip(frames, motion.values, strict=True)
    )
    return AnimatedValue(scale(motion.first), keyframes)


def _hokan_partners(
    motion: Motion, group: Sequence[str | None] | None, axis: int, count: int
) -> list[tuple[float, ...]]:
    """補間移動の組の相手のうち、中間点の速さを一緒に決める行の値

    AviUtl2 は、組（X Y Z・中心X 中心Y 中心Z など）の中で移動方法と旗が同じ行どうしの値を
    合わせて中間点の速さを決めた（#661 の m9hk19〜m9hk58 X Y・X Z・中心X 中心Y・
    X軸回転 Z軸回転 で確かめた）
    旗の違う行は 1 行ずつ決まり、相手の値を見なかった（m9hk53 m9hk54）
    軸が 2 つだけの組（部分フィルタ の X Y など）では、相手を 2 度数えた形になった（#595 の
    ``opf16`` 1 度だけだと 9 画素、相手を見ないと 33 画素ずれ、2 度数えると 0.5 画素の内）
    2 つだけの組の 補間移動(回転) も同じで、相手も (回転) の時だけ混ざった（``opf21`` ``opf22``）
    値の数が中間点と合わない行・参照式の行は、AviUtl2 の書いた物ではないので混ぜない
    """
    if group is None or not (
        motion.method == "補間移動" or (motion.method == "補間移動(回転)" and _flat(group))
    ):
        return []
    found: list[tuple[float, ...]] = []
    for index, raw in enumerate(group):
        if index == axis:
            continue
        other = parse_motion(raw)
        if (
            other is None
            or other.flags & FLAG_EXPRESSION
            or other.method != motion.method
            or other.flags != motion.flags
            or len(other.values) != count
        ):
            continue
        found.append(other.values)
    return found * 2 if _flat(group) else found


def _flat(group: Sequence[str | None]) -> bool:
    """軸が 2 つだけの組か（部分フィルタ と 基本出力 の X Y など） 無い軸の行が ``None``"""
    return sum(raw is not None for raw in group) == 2


def _bakes(motion: Motion, group: Sequence[str | None] | None) -> bool:
    """焼いてキーフレームを足す行か（回る動きとスクリプトの移動方法）"""
    if motion.flags & FLAG_EXPRESSION:
        return False
    if motion.method in _SCRIPTED or motion.method == _SPIN:
        return True
    # 軸が 2 つだけの組はまっすぐ動くので焼かない 焼くと数えると、枠が尽きた時に余計に止まる
    return motion.method in _ROTATED and group is not None and not _flat(group)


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
    partners: Sequence[tuple[float, ...]] = (),
) -> tuple[Keyframe, ...]:
    """補間移動をベジェのキーフレームへ 読み込んだ後も Sashimono の画面から曲線を直せる

    値が 2 つなら測った形（:data:`_HOKAN_TWO`）をそのまま使う 中間点があれば、AviUtl2 と同じ
    式（:class:`_HokanTrack`）を区間ごとに細かいベジェへ区切って写す 1 本の 3 次の曲線では
    式の形（時間の進みも曲がる）を表せず、折り返しのそばで 11 画素ずれた（#605）

    ``partners`` は組（X Y Z など）の中で同じ移動方法と旗を持つ相手の行の値 AviUtl2 は組の
    相手の値も中間点の速さに使う（:func:`_hokan_slope`）
    """
    ends = flags & (FLAG_ACCELERATE | FLAG_DECELERATE)
    if len(values) == 2:
        # 値が 2 つの物は組の相手によらなかった（m9hk30 m9hk31） 1 本のベジェのまま画面から直せる
        return (
            Keyframe(
                frame=frames[0],
                value=scale(values[0]),
                interpolation=Interpolation.BEZIER,
                control_points=_HOKAN_TWO[ends],
            ),
            Keyframe(frame=frames[1], value=scale(values[1])),
        )
    if _straight.get():
        # 焼いた点と合わせると枠に入らなかったオブジェクトの写し直し（:func:`baked_object`）
        # 区切って足す点をやめて、回る動きや反復移動を先頭の値で止めずに済ませる
        if log is not None:
            log.note_missing(
                f"AviUtl の補間移動の区切りが焼く枠に入らない（中間点を直線で結んだ）: {label}"
            )
        return _lined(values, frames, scale)
    size = max((abs(value) for line in (values, *partners) for value in line), default=0.0)
    shift = math.frexp(size)[1] if size > _HOKAN_SAFE else 0
    track = _HokanTrack.build(
        tuple(math.ldexp(value, -shift) for value in values),
        frames,
        [tuple(math.ldexp(value, -shift) for value in line) for line in partners],
        still_start=bool(flags & FLAG_ACCELERATE),
        still_end=bool(flags & FLAG_DECELERATE),
    )
    if track is None:
        # 差や傾きが数として扱えない（1e308 の両側を行き来する値など） 曲線を作れないので
        # 中間点を直線で結ぶ 作品を開くときは無限の値を断るので、そのまま置くと開き直せない
        if log is not None:
            log.note_missing(f"AviUtl の補間移動の曲線を作れない区間を直線にした: {label}")
        return tuple(
            Keyframe(frame=frame, value=scale(value), interpolation=Interpolation.LINEAR)
            for frame, value in zip(frames, values, strict=True)
        )
    pieces, used = track.pieces(shift, _work_room(), _point_room())
    _worked(used)
    if pieces is None:
        # 区切って足す点が焼く枠に入らない 区切らずに中間点を直線で結ぶ（区切る前の写し方）
        # 区切る手間も作品の大きさも、読み込みの枠の内に収める（PR #669 の CodeRabbit の指摘）
        if log is not None:
            log.note_missing(
                f"AviUtl の補間移動の区切りが焼く枠に入らない（中間点を直線で結んだ）: {label}"
            )
        return tuple(
            Keyframe(frame=frame, value=scale(value), interpolation=Interpolation.LINEAR)
            for frame, value in zip(frames, values, strict=True)
        )
    try:
        pieces = [
            (frame, math.ldexp(value, shift), control, rough)
            for frame, value, control, rough in pieces
        ]
    except OverflowError:
        # 割った値を戻すと、組の相手のせいで行き過ぎた途中の値が数の上限を越えうる
        # （PR #669 の CodeRabbit の指摘 1e308 から 1.79e308 の X と 1e308 へ動く Y）
        pieces = [(frames[0], math.inf, None, False)]
    if not all(math.isfinite(value) for _, value, _, _ in pieces):
        # 値の端（1e308 ほど）では、曲線の途中の値が溢れる 区切りの値が無限だと作品を開けない
        if log is not None:
            log.note_missing(f"AviUtl の補間移動の曲線を作れない区間を直線にした: {label}")
        return tuple(
            Keyframe(frame=frame, value=scale(value), interpolation=Interpolation.LINEAR)
            for frame, value in zip(frames, values, strict=True)
        )
    keyframes: list[Keyframe] = []
    lined = False
    if any(rough for _, _, _, rough in pieces) and log is not None:
        # 1 フレームの区間はそれ以上キーを打てず、AviUtl2 の式（9 次）を 1 本のベジェで表せない
        # ことがある 整数のフレームの値は合うが、モーションブラーの読むフレームの間が少しずれる
        log.note_missing(f"AviUtl の補間移動の 1 フレームの区間（フレームの間は近い形）: {label}")
    for frame, value, control, _ in pieces:
        if control is not None and not all(math.isfinite(part) for part in control):
            # 差がごく小さい区切りでは、有限の値からでも制御点が無限になりうる（PR #647 の
            # CodeRabbit の指摘） 開く側と同じ条件で確かめ、その区切りは直線にする
            lined = True
            control = None
        if control is None:
            keyframes.append(
                Keyframe(frame=frame, value=scale(value), interpolation=Interpolation.LINEAR)
            )
        else:
            keyframes.append(
                Keyframe(
                    frame=frame,
                    value=scale(value),
                    interpolation=Interpolation.BEZIER,
                    control_points=control,
                )
            )
    if lined and log is not None:
        log.note_missing(f"AviUtl の補間移動の曲線を作れない区間を直線にした: {label}")
    # 中間点のキーは区切らなくても打つ 区切って足した分だけを作品に残る点として数える
    _added(len(keyframes) - len(frames))
    return tuple(keyframes)


def _lined(
    values: tuple[float, ...], frames: tuple[int, ...], scale: Callable[[float], float]
) -> tuple[Keyframe, ...]:
    """中間点を直線で結ぶキーフレーム 補間移動の曲線を作れないか、区切りが枠に入らないとき"""
    return tuple(
        Keyframe(frame=frame, value=scale(value), interpolation=Interpolation.LINEAR)
        for frame, value in zip(frames, values, strict=True)
    )


#: 1 フレームの区切りをベジェへ寄せるときに比べる時刻の数（:meth:`_HokanTrack._closest`）
_CLOSEST_SAMPLES = 24

#: 1 フレームの区切りで選ぶ横の制御点の升目の細かさ（0..1 をこの数で割る）
_CLOSEST_GRID = 50

#: 1 フレームの区切りで、選んだベジェが式から外れるかを見る媒介変数の数
#: ベジェの時刻は媒介変数の 3 次式なので、媒介変数を細かく刻めば時刻の側も隙間なく見られる
_CLOSEST_CHECK = 1024


@cache
def _closest_grid() -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """横の制御点の升目（候補ごとの ``x1`` ``x2``）と、比べる時刻での縦の制御点の重み

    返すのは候補の ``(x1, x2)`` と、比べる時刻ごとの ``y1`` の重み・``y2`` の重み・
    終わりの値 1 の重み 比べる時刻は決まっているので、媒介変数を時刻から戻す二分法は 1 回だけ
    解いて使い回す 区切りごとに解くと、中間点を 1 フレームごとに打った行で 1 区切り 28 ミリ秒
    かかり、600 フレームで 18 秒止まった（PR #669 の CodeRabbit の指摘）
    """
    steps = np.arange(_CLOSEST_GRID + 1) / _CLOSEST_GRID
    first, second = (part.ravel() for part in np.meshgrid(steps, steps, indexing="ij"))
    times = np.arange(1, _CLOSEST_SAMPLES) / _CLOSEST_SAMPLES
    low = np.zeros((first.size, times.size))
    high = np.ones_like(low)
    # 横の制御点が 0..1 なら、媒介変数に対して時刻は増えるだけなので二分法で戻せる
    for _ in range(40):
        middle = (low + high) / 2.0
        below = _bezier_part(middle, first[:, None], second[:, None]) < times[None, :]
        low = np.where(below, middle, low)
        high = np.where(below, high, middle)
    at = (low + high) / 2.0
    rest = 1.0 - at
    return (
        np.stack([first, second], axis=1),
        3.0 * rest * rest * at,
        3.0 * rest * at * at,
        at * at * at,
    )


def _bezier_part(
    at: np.ndarray, first: np.ndarray | float, second: np.ndarray | float
) -> np.ndarray:
    """(0, first, second, 1) を制御点とする 3 次ベジェの媒介変数 ``at`` での値"""
    rest = 1.0 - at
    found: np.ndarray = 3.0 * rest * rest * at * first + 3.0 * rest * at * at * second + at**3
    return found


def _hermite_polynomial(start: float, out: float, end: float, into: float) -> Polynomial:
    """:func:`_hermite` の値を ``at`` の多項式にした物"""
    return Polynomial(
        [
            start,
            out,
            3.0 * (end - start) - 2.0 * out - into,
            2.0 * (start - end) + out + into,
        ]
    )


def _largest(polynomial: Polynomial) -> float:
    """``polynomial`` の 0..1 でのいちばん大きい絶対値 数でなければ無限

    両端と、傾きが 0 になる所（多項式の導関数の実の根）を比べる 根を求める誤差に備えて、
    虚部の小さい根と 0..1 を 32 に割った時刻も見る
    """
    if not np.all(np.isfinite(polynomial.coef)):
        # 係数が溢れると根を求める所で落ちる 越えたと見て、区切るか近い形へ回す
        # （PR #669 の CodeRabbit の指摘）
        return math.inf
    turning = polynomial.deriv().roots() if polynomial.degree() > 1 else np.array([])
    candidates = [
        np.linspace(0.0, 1.0, 33),
        np.real(turning[np.abs(np.imag(turning)) < 1e-6]),
    ]
    times = np.clip(np.concatenate(candidates), 0.0, 1.0)
    found = float(np.max(np.abs(polynomial(times))))
    return found if math.isfinite(found) else math.inf


def _hokan_slope(before: Sequence[float], after: Sequence[float]) -> list[float]:
    """中間点の前後の差（組の軸ごと）から、その点での傾き（中間点 1 つぶん進むあたりの値）

    AviUtl2 v2.1.6a に描かせた 67 本（#661 の m9hk）から突き止めた 軸ごとに、前の差と後ろの差を、
    相手の側の重みで混ぜる 重みは組の差の長さの 2 乗に、その軸の差の 2 乗を足した物の平方根

    - 1 軸だけなら調和平均（2ab/(a+b)）になり、向きが変わるか片側が止まっていれば 0
    - 組の相手が動くと、この軸が止まっている側でも 0 にならない（直角に曲がる角で 96 など）

    組の長さ（相手の軸を含めた長さ）だけで重みを取ると、直角の角で 2 割大きく、60 度と
    120 度の曲がりで向きが逆へ 2 度ずれた（m9hk38 m9hk50 m9hk51）
    両側の差に同じ数を掛けると傾きも同じ数倍になるので、大きい値は割ってから数える
    2 乗が溢れて無限になると、重みが無限どうしの割り算になって値が壊れる
    """
    size = max((abs(part) for part in (*before, *after)), default=0.0)
    if size == 0.0:
        return [0.0] * len(before)
    left = [part / size for part in before]
    right = [part / size for part in after]
    left_square = sum(part * part for part in left)
    right_square = sum(part * part for part in right)
    slope: list[float] = []
    for one, other in zip(left, right, strict=True):
        weight_left = math.sqrt(left_square + one * one)
        weight_right = math.sqrt(right_square + other * other)
        total = weight_left + weight_right
        slope.append((weight_right * one + weight_left * other) / total * size if total else 0.0)
    return slope


def _hermite(start: float, out: float, end: float, into: float, at: float) -> tuple[float, float]:
    """3 次のエルミート曲線の値と傾き（``at`` は 0..1）"""
    square = at * at
    cube = square * at
    value = (
        (2.0 * cube - 3.0 * square + 1.0) * start
        + (cube - 2.0 * square + at) * out
        + (3.0 * square - 2.0 * cube) * end
        + (cube - square) * into
    )
    slope = (
        (6.0 * square - 6.0 * at) * (start - end)
        + (3.0 * square - 4.0 * at + 1.0) * out
        + (3.0 * square - 2.0 * at) * into
    )
    return value, slope


@dataclass(frozen=True, slots=True)
class _HokanTrack:
    """中間点のある補間移動 1 行の、AviUtl2 と同じ式（#661）

    AviUtl2 v2.1.6a に 67 本（中間点の数・間隔・値の比・旗・組の相手を変えた物 #661 の m9hk）を
    描かせ、1 フレームずつの位置からこの形を突き止めた どれも 0.5 画素（測った位置の丸め）の内

    - 値は中間点を 1 つずつ進む 3 次のエルミート曲線 中間点の傾きは :func:`_hokan_slope`
      両端の傾きは、端の区間の差 ``d0`` と次の区間の差 ``d1`` から作った ``(2 d0 - d1) / 3`` と
      ``d0`` を同じ式で混ぜた物（値が 2 つなら ``d1`` を 0 として 0.8 d0）
      加速の旗で始め、減速の旗で終わりの傾きが 0
    - 時間は区間ごとに 3 次の式で曲がる（:data:`_HOKAN_PACE`） 中間点での進む速さは前後の
      点の間のフレーム数で決まるので、区間の長さが違うと、短い側は中間点のそばで速く、
      長い側は遅く進む 折り返しのそばの曲がりが区間の長さによらず 10 フレームほどに
      見えたのはこのため
    """

    frames: tuple[int, ...]
    values: tuple[float, ...]
    #: 中間点ごとの値の傾き（中間点 1 つぶん進むあたり）
    slopes: tuple[float, ...]
    #: 中間点ごとの進む速さ（1 フレームあたり 中間点 1 つぶんを 1 とする）
    paces: tuple[float, ...]

    @classmethod
    def build(
        cls,
        values: tuple[float, ...],
        frames: tuple[int, ...],
        partners: Sequence[tuple[float, ...]] = (),
        *,
        still_start: bool = False,
        still_end: bool = False,
    ) -> _HokanTrack | None:
        """値の並びから作る 差や傾きが数として扱えなければ ``None``"""
        lines = [values, *partners]
        count = len(values)
        rows = [tuple(line[index] for line in lines) for index in range(count)]
        steps = [
            tuple(after - before for before, after in zip(before_row, after_row, strict=True))
            for before_row, after_row in itertools.pairwise(rows)
        ]
        slopes = [0.0] * count
        for index in range(1, count - 1):
            slopes[index] = _hokan_slope(steps[index - 1], steps[index])[0]
        zero = (0.0,) * len(lines)
        for index, step, beside in (
            (0, steps[0], steps[1] if count > 2 else zero),
            (count - 1, steps[-1], steps[-2] if count > 2 else zero),
        ):
            # 2 倍してから割ると、1e308 ほどの差で溢れて無限になる 先に割れば有限のまま
            guess = tuple(
                own * (2.0 / 3.0) - other / 3.0 for own, other in zip(step, beside, strict=True)
            )
            slopes[index] = _hokan_slope(guess, step)[0]
        if still_start:
            slopes[0] = 0.0
        if still_end:
            slopes[-1] = 0.0
        paces = [0.0] * count
        for index in range(1, count - 1):
            paces[index] = _HOKAN_PACE * 2.0 / (frames[index + 1] - frames[index - 1])
        paces[0] = _HOKAN_PACE / (frames[1] - frames[0])
        paces[-1] = _HOKAN_PACE / (frames[-1] - frames[-2])
        numbers = (*slopes, *(part for step in steps for part in step))
        if not all(math.isfinite(number) for number in numbers):
            return None
        return cls(tuple(frames), tuple(values), tuple(slopes), tuple(paces))

    def at(self, frame: float) -> tuple[float, float]:
        """``frame``（オブジェクトの頭からのフレーム）での値と、1 フレームあたりの傾き"""
        index = max(0, min(bisect.bisect_right(self.frames, frame) - 1, len(self.frames) - 2))
        left, right = self.frames[index], self.frames[index + 1]
        span = right - left
        moved, speed = _hermite(
            0.0,
            self.paces[index] * span,
            1.0,
            self.paces[index + 1] * span,
            (frame - left) / span,
        )
        value, slope = _hermite(
            self.values[index],
            self.slopes[index],
            self.values[index + 1],
            self.slopes[index + 1],
            moved,
        )
        # 掛けてから割ると、値も傾きも有限なのに途中で溢れる（PR #669 の CodeRabbit の指摘）
        return value, slope * (speed / span)

    def pieces(
        self, shift: int, work: int | None, points: int | None
    ) -> tuple[list[tuple[int, float, tuple[float, float, float, float] | None, bool]] | None, int]:
        """キーフレームにする点（フレーム・値・次の点までのベジェの制御点・式から外れるか）

        区間ごとに、両端の値と傾きで作った 3 次の曲線が式と :data:`_HOKAN_TOLERANCE` の内で重なる
        まで、真ん中のフレームで区切る 値が変わらず両端の傾きも 0 の区間は止まったまま（AviUtl2 も
        1 画素も動かなかった） 最後の点は制御点を持たない 1 フレームの区切りで上限に収まらない物は
        いちばん近いベジェにして、外れると印を付ける（:meth:`_closest`）

        値は :func:`_hokan` が 2 の冪（``2 ** shift``）で割った物 上限の 0.05 も同じ数で割って比べる
        確かめた手間（:data:`_PIECE_WORK` :data:`_CLOSEST_WORK`）が ``work`` を、区切って足す点
        （中間点のほかのキー）が ``points`` を越えると分かったら止めて ``None``
        どちらも ``None`` なら抑えない 止めたときも、それまでの手間を 2 つ目に返す
        捨てた区切りの手間も枠から引かないと、次の行やオブジェクトで同じ計算を何度も繰り返せる
        （PR #669 の CodeRabbit の指摘）
        """
        used = 0
        found: list[tuple[int, float, tuple[float, float, float, float] | None, bool]] = []
        spread = max(self.values) - min(self.values)
        reach = max(abs(slope) for slope in self.slopes)
        size = max(spread, reach)
        tolerance = min(math.ldexp(_HOKAN_TOLERANCE, -shift), _HOKAN_FINE * size)
        tolerance = max(tolerance, _HOKAN_RELATIVE * size)
        for index in range(len(self.frames) - 1):
            left, right = self.frames[index], self.frames[index + 1]
            if (
                self.values[index] == self.values[index + 1]
                and self.slopes[index] == 0.0
                and self.slopes[index + 1] == 0.0
            ):
                found.append((left, self.values[index], None, False))
                continue
            waiting = [(left, right)]
            while waiting:
                # 待っている区切りも 1 つ以上のキーになる 中間点のキー（ここまでの区間と、この
                # 区間の頭）を除いた数が、区切って足す点
                if points is not None and len(found) + len(waiting) - index - 1 > points:
                    return None, used
                if work is not None and used + _PIECE_WORK > work:
                    return None, used
                start, end = waiting.pop()
                used += _PIECE_WORK
                control = self._piece(start, end, tolerance)
                rough = False
                if control is False:
                    if end - start > 1:
                        middle = (start + end) // 2
                        waiting.append((middle, end))
                        waiting.append((start, middle))
                        continue
                    if work is not None and used + _CLOSEST_WORK > work:
                        return None, used
                    used += _CLOSEST_WORK
                    control, rough = self._closest(start, tolerance)
                found.append((start, self.at(start)[0], control, rough))
        found.append((self.frames[-1], self.values[-1], None, False))
        return found, used

    def _shape(self, start: int, end: int) -> tuple[Polynomial, float]:
        """``start`` から ``end`` の式を、区切りの中の進み具合（0..1）の多項式にした物と、割った数

        区切りは中間点をまたがないので、時間の 3 次式に値の 3 次式を重ねた 9 次の多項式になる
        大きい値は 2 乗で溢れるので、両端の値と傾きのいちばん大きい物で割って作る
        """
        index = max(0, min(bisect.bisect_right(self.frames, start) - 1, len(self.frames) - 2))
        left, right = self.frames[index], self.frames[index + 1]
        span = right - left
        scale = max(
            1.0,
            *(abs(number) for number in self.values[index : index + 2]),
            *(abs(number) for number in self.slopes[index : index + 2]),
        )
        moved = _hermite_polynomial(
            0.0, self.paces[index] * span, 1.0, self.paces[index + 1] * span
        )
        value = _hermite_polynomial(
            self.values[index] / scale,
            self.slopes[index] / scale,
            self.values[index + 1] / scale,
            self.slopes[index + 1] / scale,
        )
        local = Polynomial([(start - left) / span, (end - start) / span])
        shape: Polynomial = value(moved(local))
        return shape, scale

    def _piece(
        self, start: int, end: int, tolerance: float
    ) -> tuple[float, float, float, float] | Literal[False] | None:
        """``start`` から ``end`` を 1 本のベジェで表した制御点 表せなければ ``False``

        両端の値と傾きで作った 3 次の曲線と式の差を、区切りの中のすべての時刻で上限と比べる
        フレームの間も比べるのは、モーションブラーがフレームの間の時刻でも位置を読むため
        いくつかの時刻だけで比べると、その間で越えても気付かない（PR #669 の CodeRabbit の指摘
        314,-341,-169 の 74 から 77 は 7 つの時刻では収まり、75.65 フレームの辺りで 0.051 ずれた）
        式も 3 次の曲線も多項式なので、差のいちばん大きい所は差の導関数の根から求まる
        """
        first, out = self.at(start)
        last, into = self.at(end)
        span = end - start
        rise = last - first
        shape, scale = self._shape(start, end)
        if rise == 0.0:
            # 値の戻ってくる区切りは、止まったままと比べる（下の ``None``）
            guess = Polynomial([first / scale])
        else:
            guess = _hermite_polynomial(
                first / scale, out / scale * span, last / scale, into / scale * span
            )
        if not _largest(shape - guess) <= tolerance / scale:
            return False
        if rise == 0.0:
            # 値が戻ってくる区切り（組の相手のせいで、止まる軸が行き過ぎて戻る所） ベジェは差を
            # 掛けて動くので表せない 両端の傾きが 0 で、中の差も上限の内なら止まったまま
            return None
        return (1.0 / 3.0, out * span / (3.0 * rise), 2.0 / 3.0, 1.0 - into * span / (3.0 * rise))

    def _closest(
        self, start: int, tolerance: float
    ) -> tuple[tuple[float, float, float, float] | None, bool]:
        """1 フレームの区切りにいちばん近いベジェの制御点と、上限を越えて外れるか

        整数のフレームにしかキーを打てないので、これ以上は区切れない 両端の傾きで作る形だと
        0,600,0 を 1 フレームずつ動かす物は 11 ずれるが、制御点の横の位置も動かすと 0.6 まで寄る
        横の位置を升目（:func:`_closest_grid`）から選び、縦の位置は最小二乗で決める 値が行って
        戻る区切り（両端が同じ値）はベジェで表せないので止めたままにする 外れるかは、選んだ
        ベジェの媒介変数を細かく刻んで、その時刻の式と比べて決める
        """
        shape, scale = self._shape(start, start + 1)
        first = self.at(start)[0] / scale
        rise = self.at(start + 1)[0] / scale - first
        bound = tolerance / scale
        if rise == 0.0:
            return None, not _largest(shape - first) <= bound
        corners, near, far, end = _closest_grid()
        times = np.arange(1, _CLOSEST_SAMPLES) / _CLOSEST_SAMPLES
        rest = (shape(times) - first) / rise - end
        aa = np.sum(near * near, axis=1)
        ab = np.sum(near * far, axis=1)
        bb = np.sum(far * far, axis=1)
        ar = np.sum(near * rest, axis=1)
        br = np.sum(far * rest, axis=1)
        determinant = aa * bb - ab * ab
        usable = np.abs(determinant) >= 1e-15
        if not np.any(usable) or not math.isfinite(rise):
            return None, True
        safe = np.where(usable, determinant, 1.0)
        first_height = (ar * bb - br * ab) / safe
        second_height = (aa * br - ab * ar) / safe
        misses = np.abs(near * first_height[:, None] + far * second_height[:, None] - rest)
        worst = np.where(usable, np.max(misses, axis=1), np.inf)
        if not np.any(np.isfinite(worst)):
            return None, True
        best = int(np.argmin(worst))
        x1, x2 = (float(part) for part in corners[best])
        y1, y2 = float(first_height[best]), float(second_height[best])
        sweep = np.linspace(0.0, 1.0, _CLOSEST_CHECK + 1)
        along = _bezier_part(sweep, x1, x2)
        height = _bezier_part(sweep, y1, y2)
        missed = float(np.max(np.abs(shape(along) - (first + rise * height))))
        return (x1, y1, x2, y2), not missed <= bound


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

#: 1 回の読み込みで、補間移動の区切りを確かめるのに使ってよい手間の合計
#: 単位は :data:`_PIECE_WORK` と同じ（焼く点いくつぶん）
#: 焼いてみる枠（:data:`_SCRATCH_BUDGET`）とは分ける 分けないと、補間移動の多い読み込みで枠を
#: 使い切り、後ろのオブジェクトの回転や反復移動が先頭の値で止まる（PR #669 の CodeRabbit の指摘）
#: 尽きたら、その先の補間移動は区切らずに中間点を直線で結ぶ 単位の 1 は 1.65 マイクロ秒ほどで、
#: 焼く点の 1 つ（2 マイクロ秒ほど）と同じ桁なので、2 つの枠を使い切る読み込みも同じ桁の時間で終わる
_CURVE_BUDGET = 5_000_000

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
    #: 補間移動の区切りを確かめるのに使える残りの手間（:data:`_CURVE_BUDGET`）
    curve_work: int = field(default_factory=lambda: _CURVE_BUDGET)

    @property
    def grew(self) -> bool:
        """この読み込みで、作品の大きさを大きく増やしうる点を足したか"""
        return bool(self.baked or self.curves)


@dataclass
class _Trial:
    """1 つのオブジェクトを焼いてみる間の数え（:func:`baked_object`）"""

    #: 焼いてみるのに使える残り
    room: int
    #: 出力に残る焼いた点（組の相手の軸を除く）
    out: int = 0
    #: 出力に残る、補間移動を区切って足したキー（中間点のキーは入らない） 焼いた点と同じく
    #: 作品に残るので、採るかどうかは ``out`` と合わせて決める
    added: int = 0
    #: 補間移動のベジェのキー 保存の大きさを確かめるきっかけ（``BakeTally.grew``）だけに使う
    curves: int = 0
    #: 焼いてみる枠が尽きた
    failed: bool = False
    #: 補間移動の枠が尽きて、写した曲線の点を作れなかった 焼いた動きは止めずに、まず直線へ戻す
    starved: bool = False
    #: 今出しているのが出力に残る値か（組の相手の軸を作る間は偽）
    counting: bool = True
    #: 組の相手の値
    partners: OrderedDict[tuple[str, tuple[int, ...], str], Callable[[int], float]] = field(
        default_factory=OrderedDict
    )


#: 作品に残る点の数えと、その欄 写した物を捨てたら、捨てる前の値へ戻す（:func:`claimed_points`）
_KEPT_COUNTS: dict[type, frozenset[str]] = {
    BakeTally: frozenset({"left", "baked", "curves"}),
    _Trial: frozenset({"out", "added", "curves"}),
}
#: 捨てても戻さない欄 使った手間・止めた記録・焼いてみている間の状態 欄を足したら、上かここの
#: どちらかへ必ず書く（書かないと試験が落ちる） どちらにも無いと、戻し忘れた枠が減り続ける
_SPENT_COUNTS: dict[type, frozenset[str]] = {
    BakeTally: frozenset({"stopped", "scratch", "curve_work"}),
    _Trial: frozenset({"room", "failed", "starved", "counting", "partners"}),
}


#: 今の読み込みの枠 :func:`bake_budget` の中だけ持つ
_budget: ContextVar[BakeTally | None] = ContextVar("aviutl_bake_budget", default=None)
#: 今焼いてみているオブジェクト :func:`baked_object` の中だけ持つ
_trial: ContextVar[_Trial | None] = ContextVar("aviutl_bake_trial", default=None)
#: 焼かずに止めるオブジェクトを写している間は真
_holding: ContextVar[bool] = ContextVar("aviutl_bake_holding", default=False)
#: 先頭の値だけを使い、作品に残さない値を出している間は真（:func:`unkept`）
_unkept: ContextVar[Unkept | None] = ContextVar("aviutl_bake_unkept", default=None)
#: 補間移動を区切らずに中間点を直線で結んで写し直している間は真（:func:`baked_object`）
_straight: ContextVar[bool] = ContextVar("aviutl_bake_straight", default=False)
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
    before = tally.scratch
    # 外で直線に決めてある（:func:`borrowed_pair`）なら、始めから直線で写す
    already = _straight.get()
    for straight in (False, True):
        # 区切って足す点と焼いた点を合わせて枠を越えたら、まず補間移動を直線へ戻して数え直す
        # 焼いた点だけなら入る物を、曲線のせいで回る動きや反復移動ごと先頭の値で止めない
        # （PR #669 の CodeRabbit の指摘 main で動いていた物を失わない）
        if straight:
            # 直線へ戻して焼き直す分は、焼いてみる枠から 2 度引かない 1 度目に焼いた点も
            # 2 度目と同じなので、main と同じだけ焼ける 手間は多くて 2 倍に収まる
            tally.scratch = before
        if tally.scratch <= 0:
            break
        trial = _Trial(tally.scratch)
        notes = CompatibilityReport()
        token = _trial.set(trial)
        lined = _straight.set(straight or already)
        try:
            result = build(notes)
        finally:
            _straight.reset(lined)
            _trial.reset(token)
        tally.scratch = trial.room
        fits = trial.out + trial.added <= tally.left
        if fits and not trial.failed and not trial.starved:
            tally.left -= trial.out + trial.added
            tally.baked += trial.out
            tally.curves += trial.curves
            log.merge(notes.records())
            return result
        curved = trial.added > 0 or trial.starved
        if trial.failed or not curved or trial.out > tally.left:
            # 直線へ戻しても入らない（焼いた点だけで越えるか、焼いてみる枠が尽きた）
            break
    held = _holding.set(True)
    try:
        return build(log)
    finally:
        _holding.reset(held)


@dataclass
class Claim:
    """:func:`claimed_points` の中で取った点を、作品に残すか"""

    dropped: bool = False
    #: 捨てた後、同じ物を写し直すか
    retried: bool = False

    def drop(self, *, retried: bool = False) -> None:
        """中で写した物を捨てる 取った点は抜けるときに枠へ戻る

        ``retried`` は、すぐ後に同じ物を曲線だけ直線にして写し直す時に真にする 同じ点の手間は
        写し直しが払うので、ここでは引かない（:func:`baked_object` の写し直しと同じ決まり
        手間は多くて 2 倍に収まる） 引くと写し直しの枠が 1 度目より狭くなり、1 度目に入った動きまで
        先頭の値で止まる
        """
        self.dropped = True
        self.retried = retried


@contextmanager
def claimed_points() -> Iterator[Claim]:
    """この中で写した物を捨てたら（:meth:`Claim.drop`）、出力の枠を入る前の値へ戻す

    戻さないと、作品に 1 つも残らない点が枠を使い続け、後ろの物まで入らずに止まる
    （PR #672 の CodeRabbit の指摘） 控えて戻すのはここだけにし、どの欄を戻すかは
    :data:`_KEPT_COUNTS` に書く

    手間は戻さない 焼いてみる枠を通さずに出力の枠から直に取った点は、戻す分だけ焼いてみる枠から
    引く 引かないと、作っては捨てるのを物の数だけ繰り返しても、どの枠も減らず読み込みが
    終わらない 焼いてみる枠で足りない分は、出力の枠へ戻さない
    補間移動の点は引かない 手間は取った時に補間移動の枠から引いてある 焼いてみる枠からも引くと、
    曲線を捨てただけで後ろの回転や反復移動が止まる（#669 で分けた決まり） 出力の枠の減りには
    補間移動の点も入るので、払っていない手間は焼いた点の数（``baked``）で見る
    """
    tally = _budget.get()
    counts = [count for count in (tally, _trial.get()) if count is not None]
    before = [
        (count, name, getattr(count, name))
        for count in counts
        for name in _KEPT_COUNTS[type(count)]
    ]
    baked, scratch = (tally.baked, tally.scratch) if tally is not None else (0, 0)
    claim = Claim()
    try:
        yield claim
    finally:
        if claim.dropped:
            unpaid = 0
            if tally is not None and not claim.retried:
                unpaid = max(0, (tally.baked - baked) - (scratch - tally.scratch))
            for count, name, value in before:
                setattr(count, name, value)
            if tally is not None:
                tally.left -= max(0, unpaid - tally.scratch)
                tally.scratch -= min(unpaid, tally.scratch)


@dataclass
class Lined[T]:
    """中間点のある補間移動を直線で結んで読み直した物（:func:`borrowed_pair`）"""

    value: T
    #: 1 度目の読み込みには無かった記録と、止めた動きの数
    _notes: CompatibilityReport
    _stopped: int
    _told: bool = False

    def adopt(self, log: CompatibilityReport) -> None:
        """直線の物を使えた時に呼ぶ 読み直しで変わったことはここで 1 度だけ記録する

        読み直した時や、枠に入ると分かる前に記録すると、曲線のまま写せた物や、当てずに終わった物まで
        直線にした、止めたと数える 捨てると、読み直しで止まった動きに気付けない
        """
        if not self._told:
            self._told = True
            log.merge(self._notes.records())
            tally = _budget.get()
            if tally is not None:
                tally.stopped += self._stopped


def _borrowed[T](build: Callable[[CompatibilityReport], T], log: CompatibilityReport) -> T:
    """作品にそのまま残らない物を読む 枠に入るかは :func:`baked_object` と同じに決め、取った分は返す

    音のグループの動きは、受け持つ音へ写した時の点だけが作品に残る（:func:`take_keyframes` が
    その時に数える） 読んだ分も引いたままだと、同じ動きが枠を 2 回使い、入るはずの動きが止まる
    焼いてみる枠（手間の上限）は返さない
    """
    with claimed_points() as claim:
        claim.drop()
        return baked_object(build, log)


def borrowed_pair[T](
    build: Callable[[CompatibilityReport], T],
    log: CompatibilityReport,
    bends: Callable[[T], bool],
) -> tuple[T, Lined[T] | None]:
    """作品にそのまま残らない物を読み、曲線が枠に入らない時に使う直線の写しも添える

    ``bends`` は、読んだ物に直線へ戻せる曲線（中間点のある補間移動）があるか 無ければ、
    直線の写しは ``None``

    読み直しは、1 度目と同じ残りの枠から始める 1 度目が使った残りから始めると、1 度目に焼けた
    反復移動が先頭の値で止まる（PR #672 の CodeRabbit の指摘） 焼く点は 1 度目と同じなので手間は
    2 度引かない（どちらも :func:`baked_object` が直線へ戻す時と同じ決まり） 始まりの枠を呼ぶ側に
    控えさせると忘れるので、2 つの読み込みをここにまとめる
    """
    tally = _budget.get()
    if tally is None:
        # 枠の外では曲線が入らないことが無い
        return _borrowed(build, log), None
    scratch, stopped = tally.scratch, tally.stopped
    notes = CompatibilityReport()
    value = _borrowed(build, notes)
    log.merge(notes.records())
    if not bends(value):
        return value, None
    spent, halted = tally.scratch, tally.stopped
    tally.scratch = scratch
    again = CompatibilityReport()
    token = _straight.set(True)
    try:
        straight = _borrowed(build, again)
    finally:
        _straight.reset(token)
        more = max(0, (tally.stopped - halted) - (halted - stopped))
        tally.scratch, tally.stopped = spent, halted
    extra = CompatibilityReport()
    for name, count in (again.missing - notes.missing).items():
        extra.note_missing(name, count)
    return value, Lined(straight, extra, more)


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


def is_curved(value: AnimatedValue) -> bool:
    """補間移動のベジェのキーを持つか その点は焼いた点と分けて数える（:func:`take_keyframes`）"""
    return any(key.control_points is not None for key in value.keyframes)


def has_curve_room(count: int) -> bool:
    """補間移動の点 ``count`` 個を写せるか 出力の枠と、補間移動の枠の両方を見る"""
    tally = _budget.get()
    if tally is None:
        return True
    return tally.curve_work >= count and (_trial.get() is not None or tally.left >= count)


def _take_curved(count: int) -> bool:
    """写した補間移動の点 ``count`` 個を取る 手間は補間移動の枠から引き、焼いてみる枠は減らさない

    焼いた点として取ると、合わせて枠を越えた時に補間移動を直線へ戻さず、回る動きごと止める
    （#669 で決めた順と逆になる）
    """
    if not has_curve_room(count):
        return False
    tally, trial = _budget.get(), _trial.get()
    if tally is not None:
        tally.curve_work -= count
    if trial is not None:
        if trial.counting:
            trial.added += count
            trial.curves += count
    elif tally is not None:
        tally.left -= count
        tally.curves += count
    return True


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


def take_keyframes(
    count: int, log: CompatibilityReport, label: str, *, curved: bool = False
) -> bool:
    """読んだ値から作り直したキーフレーム ``count`` 個を作品に残してよいか 駄目なら数えて ``False``

    1 つの値を何本ものクリップへ写す所（音のグループ）と、式で組み直してフレームごとに持つ所
    （部分フィルタの範囲）が使う 読むときの枠に数えないと、点が受け持つ物の数だけ増えても止まらない
    ``curved`` は補間移動の曲線のために打つ点か
    """
    if curved:
        if count == 0 or _take_curved(count):
            return True
        trial = _trial.get()
        if trial is not None:
            trial.starved = True
            return False
        _too_many(log, label)
        return False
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


def _work_room() -> int | None:
    """補間移動の区切りを確かめるのに使える手間（:data:`_CURVE_BUDGET`） 枠の外なら ``None``

    焼いてみている間も写し直している間も、読み込みの補間移動の枠を使う 焼いてみる枠
    （回転や反復移動の点）からは取らない
    """
    tally = _budget.get()
    return None if tally is None else tally.curve_work


def _worked(count: int) -> None:
    """補間移動の区切りを確かめた手間を :func:`_work_room` と同じ枠から引く 捨てた物の分も引く"""
    tally = _budget.get()
    if tally is not None:
        tally.curve_work -= min(count, tally.curve_work)


def _point_room() -> int | None:
    """補間移動を区切って足せるキーの数 焼いてみている間と枠の外は ``None``（ここでは抑えない）

    焼いてみている間は、焼いた点と合わせて :func:`baked_object` が決める
    """
    if _trial.get() is not None:
        return None
    tally = _budget.get()
    return None if tally is None else tally.left


def _added(count: int) -> None:
    """補間移動を区切って足したキーを、作品に残る点として数える

    焼いてみている間は数えるだけで、採るかどうかは :func:`baked_object` が焼いた点と合わせて決める
    そうでなければ出力の枠から取る（区切る前に :func:`_point_room` で入ると確かめている）
    """
    trial = _trial.get()
    if trial is not None:
        if trial.counting:
            trial.added += count
        return
    tally = _budget.get()
    if tally is not None:
        tally.left -= min(count, tally.left)


def _curved(count: int) -> None:
    """補間移動のベジェのキーを数える 保存の大きさを確かめるきっかけにする（枠からは取らない）"""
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


def turned_by_partner(raw: str | None, group: Sequence[str | None] | None, axis: int) -> bool:
    """同じ値の並んだ 回転 の行が、組の相手の振れ幅で動くか（:func:`_spun` の ``d``）

    ``0,0,回転,0`` の X も、相手の Y が ``0,100,回転,0`` なら 100 の円を描く
    """
    motion, partner = parse_motion(raw), _partner(group, axis)
    return (
        motion is not None
        and motion.method == _SPIN
        and partner is not None
        and partner.method == _SPIN
        and len(partner.values) > 1
        and partner.values[0] != partner.values[1]
    )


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


def _multiply(a: Quaternion, b: Quaternion) -> Quaternion:
    """4 元数の積 ``a`` の後に ``b`` を回す（体に付いた軸で ``b`` を回す）"""
    w1, x1, y1, z1 = a
    w2, x2, y2, z2 = b
    return (
        w1 * w2 - x1 * x2 - y1 * y2 - z1 * z2,
        w1 * x2 + x1 * w2 + y1 * z2 - z1 * y2,
        w1 * y2 - x1 * z2 + y1 * w2 + z1 * x2,
        w1 * z2 + x1 * y2 - y1 * x2 + z1 * w2,
    )


def _logarithm(q: Quaternion) -> tuple[float, float, float]:
    """単位 4 元数の回転の軸に、回す角度の半分（ラジアン）を掛けた物"""
    w, x, y, z = q
    size = math.sqrt(x * x + y * y + z * z)
    if size < 1e-12:
        return 0.0, 0.0, 0.0
    angle = math.atan2(size, w)
    return x / size * angle, y / size * angle, z / size * angle


def _exponent(vector: Sequence[float]) -> Quaternion:
    """:func:`_logarithm` の逆"""
    x, y, z = vector
    size = math.sqrt(x * x + y * y + z * z)
    if size < 1e-12:
        return 1.0, 0.0, 0.0, 0.0
    scale = math.sin(size) / size
    return math.cos(size), x * scale, y * scale, z * scale


def _continuous(nodes: Sequence[Quaternion]) -> list[Quaternion]:
    """隣と内積が負にならないよう裏返した向きの並び

    同じ向きでも符号で内側の点（:func:`_rotated_inner`）の置き場所が変わる 裏返さないと、
    区間の回転を 180 度より大きい向きで数え、AviUtl2 の回らない遠回りをする
    """
    found = [nodes[0]]
    for node in nodes[1:]:
        if sum(left * right for left, right in zip(found[-1], node, strict=True)) < 0.0:
            node = (-node[0], -node[1], -node[2], -node[3])
        found.append(node)
    return found


def _rotated_inner(nodes: Sequence[Quaternion]) -> list[Quaternion]:
    """補間移動(回転) の中間点ごとの内側の点（#661）

    AviUtl2 v2.1.6a に描かせた 31 本（1 軸の折り返し・比・遠回り・旗・X と Y の組）から突き止めた
    区間 k の回転（体に付いた軸）を ``v_k`` として、中間点 i の内側の点は向き ``q_i`` から
    ``v_i - v_(i-1)`` の :data:`_ROTATED_INNER` 倍だけ戻した所 両端の外は回転 0 と見る
    区間の中は :func:`_turned` が両端の回転と内側の点どうしの回転を 4t(1-t) で寄せる
    1 軸だけなら角度の 3 次の曲線になり、端の速さは区間の回転の 1/√3 と隣の 1 - 1/√3 の和
    """
    turns = [(0.0, 0.0, 0.0)]
    for left, right in itertools.pairwise(nodes):
        conjugate = (left[0], -left[1], -left[2], -left[3])
        turns.append(_logarithm(_multiply(conjugate, right)))
    turns.append((0.0, 0.0, 0.0))
    found: list[Quaternion] = []
    for index, node in enumerate(nodes):
        before, after = turns[index], turns[index + 1]
        step = [-_ROTATED_INNER * (late - early) for early, late in zip(before, after, strict=True)]
        found.append(_multiply(node, _exponent(step)))
    return found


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
    補間移動(回転) は中間点の前後の向きも使って曲げて回す（:func:`_rotated_inner`）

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
    if group is None or axis > 2 or _flat(group):
        # 軸が 2 つだけの組は向きを持たず、(回転) の無い移動方法と同じに動いた（#595 の ``opf18``）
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
    nodes = _continuous([ends[0][2], *(b for _, _, _, b in ends)])
    inner = _rotated_inner(nodes) if motion.method.startswith("補間移動") else None
    spans = [
        (left, right, _turn_amount(nodes[index], nodes[index + 1], inner, index))
        for index, (left, right, _, _) in enumerate(ends)
    ]
    if not _fits(spans):
        # 打つ点の数を値を出す前に数えて止める 数え方は下で打つ物と同じ :func:`_turn_amount`
        # 折り返しで足す点は値を出すまで分からないので、越えたかどうかの最後は
        # :func:`_baked` が実際の数で決める
        _too_many(log, label)
        return []
    origin = points[0]
    samples: list[tuple[int, float]] = []
    for index, (left, right, amount) in enumerate(spans):
        a, b = nodes[index], nodes[index + 1]
        near = None if inner is None else (inner[index], inner[index + 1])

        def turn_at(
            frame: int,
            left: int = left,
            right: int = right,
            a: Quaternion = a,
            b: Quaternion = b,
            near: tuple[Quaternion, Quaternion] | None = near,
        ) -> float:
            amount = (frame - left) / (right - left)
            turned = _slerp(a, b, amount)
            if near is not None:
                # 区間の両端を結ぶ回転と、内側の点どうしを結ぶ回転の間を 4t(1-t) で寄せる
                # 内側の点どうしが 180 度より離れると短い向きで結ぶので、AviUtl2 と同じく遠回りする
                # （m9lr14 の 0 から 170 は -190 回った）
                bent = _slerp(near[0], near[1], amount)
                turned = _slerp(turned, bent, 4.0 * amount * (1.0 - amount))
            return _angles(turned)[own]

        # 区間の頭も入れて折り返しを調べてから、前の区間の終わりと重なる頭を除く 頭を先に除くと、
        # 前の区間の終わりから次の点までの飛びを調べず、直線でつないでしまう
        # （PR #647 の CodeRabbit の指摘 170 180 190 の X は 180 の中間点の直後で -180 へ飛ぶ）
        part = _segment(left, right, amount, turn_at, True)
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


def _turn_amount(
    a: Quaternion, b: Quaternion, inner: Sequence[Quaternion] | None, index: int
) -> float:
    """区間 ``index``（向き ``a`` から ``b``）で打つ点の数を決める回る量

    単位は :func:`_between` と同じ（度の 4 倍）

    補間移動(回転) は内側の点へ寄って曲がるので、両端の向きが同じでも途中が動く 両端の差だけで
    数えると 0,0,90 の始めの区間に頭と終わりしか打たず、フレーム 19 が 4.8 ずれた
    （PR #669 の CodeRabbit の指摘） 曲線は両端の回転と内側の点どうしの回転の間を動くので、
    両端と内側の点を結ぶ折れ線の長さを回る量と見る
    """
    if inner is None:
        return _between(a, b)
    near, far = inner[index], inner[index + 1]
    bent = _between(a, near) + _between(near, far) + _between(far, b)
    return max(_between(a, b), bent)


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
