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
スクリプトの動き（反復移動・ランダム移動・移動量指定 #460）**
回転・中間点の 3 つ以上ある補間移動・参照式は再現できないので、先頭の値（補間移動は
イージングの近似）で写して未対応として記録する 黙って直線で動かすと、実物と違う動きが
出たまま気付けない
"""

from __future__ import annotations

import itertools
import math
import random
import re
import zlib
from collections.abc import Callable
from dataclasses import dataclass

from sashimono.compat.aviutl.report import CompatibilityReport
from sashimono.core.model import AnimatedValue, Interpolation, Keyframe

__all__ = [
    "Motion",
    "animated_value",
    "from_aviutl1",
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

#: 中身を写せない移動方法 先頭の値で止めて記録に残す
#: 回転 は値の並びが位置ではなく回転として効き（-300 から 300 の X が画面の外まで回った）、
#: 決まりを突き止めていない（#460 の 5 回目 f5mv07）
_UNSUPPORTED = frozenset({"回転"})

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

#: 移動そのものを回転として扱うもの 中心の位置がファイルに出ないので写せない
_ROTATED = frozenset({"直線移動(回転)", "補間移動(回転)"})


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
    if motion.method in _ROTATED:
        log.note_missing("AviUtl の移動方法の回転（中心の位置が書かれていない）")
    if motion.method.startswith("補間移動"):
        # 値が 2 つでも AviUtl2 の動きは直線から最大 5 画素（600 動く中で）ずれ、中間点のある物は
        # 3 次の当てはめでも 11 画素ずれて決まりが分からない（#460 の 5 回目 f5mv02 f5mv03）
        log.note_missing("AviUtl の補間移動（イージングで代用した近似）")
    return True


def animated_value(
    raw: str | None,
    *,
    points: tuple[int, ...],
    log: CompatibilityReport,
    label: str,
    default: float = 0.0,
    convert: Callable[[float], float] | None = None,
) -> AnimatedValue:
    """1 行の値を :class:`AnimatedValue` へ

    ``points`` はオブジェクトの開始・中間点・終了をクリップ先頭からのフレームで
    並べたもの 値の数がこれと合うときだけキーフレームを置く 合わないときは
    先頭と末尾を区間の両端に置く（時間制御やスクリプトの移動方法は中間点を
    見ないので、値が 2 つしか無い）

    ``convert`` は値を写すときの変換 Y のように向きが逆の項目で使う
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
        if scripted is not None:
            keyframes = tuple(
                Keyframe(frame=frame, value=scale(value), interpolation=interpolation)
                for frame, value, interpolation in scripted
            )
            return AnimatedValue(keyframes[0].value, keyframes)
        return AnimatedValue(scale(motion.first))

    # 写せるかどうかは先に見る 値が動かなくても、参照式やスクリプトなら
    # 時間で変わりうる 記録に残さないと、静止したことに気付けない
    usable = _note(motion, log, label)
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
        return [(frame, at(frame), Interpolation.LINEAR) for frame in range(length + 1)]
    log.note_missing(f"AviUtl の{motion.method}（長いのでイージングで代用した近似）")
    steps = list(dict.fromkeys(round(k * period) for k in range(int(count) + 1)))
    keys = [(frame, at(frame), Interpolation.EASE_IN_OUT) for frame in steps]
    if steps[-1] < length:
        # 周期の途中で終わる最後の区間 区切りの点だけだと最後の点の値で止まり、残りが
        # 動かない（PR #590 の CodeRabbit の指摘） 余弦の途中の形なので点を打って直線で結ぶ
        last = steps[-1]
        keys[-1] = (last, keys[-1][1], Interpolation.LINEAR)
        samples = min(length - last, _TAIL_SAMPLES)
        tail = dict.fromkeys(
            last + round((length - last) * k / samples) for k in range(1, samples + 1)
        )
        keys.extend((frame, at(frame), Interpolation.LINEAR) for frame in tail)
    return keys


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
