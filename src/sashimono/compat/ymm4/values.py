"""YMM4 の JSON に出てくる値の読み方

YMM4 は .NET のシリアライザで書き出しているので、型の名前が ``$type`` に入る

.. code-block:: json

    {"$type": "YukkuriMovieMaker.Project.Items.TextItem, YukkuriMovieMaker"}

**振り分けにはクラス名だけを使う** 名前空間もアセンブリ名も版で変わる（実物には
``Version=4.32.0.2, Culture=neutral, PublicKeyToken=null`` まで入っていた） 丸ごと
突き合わせると、YMM4 が更新されただけで全部読めなくなる

数値は素の数でも「アニメーション」でも書かれる 後者はこの形

.. code-block:: json

    {"Values": [{"Value": -90.0}, {"Value": 0.0}], "Span": 0.0, "AnimationType": "Expo_Out"}

**``Values`` にフレーム番号は入っていない** YMM4 はアイテムの長さと「中間点」で
位置が決まる仕組みで、値の並びはその区切りに 1 対 1 で対応する

.. code-block:: text

    KeyFrames.Frames = [60, 240]、Length = 300
    → 区切りは 0, 60, 240, 300 の 4 点 → Values も 4 個

だから :func:`animated` はフレーム位置を**外から**受け取る ここを取り違えると、
300 フレームかけて動くはずのものが 2 フレームで終わる
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from fractions import Fraction
from typing import Any

from sashimono.compat.aviutl.report import CompatibilityReport, global_report
from sashimono.core.model import AnimatedValue, Interpolation, Keyframe
from sashimono.core.model.easing import CURVES

__all__ = [
    "INTERPOLATIONS",
    "animated",
    "colour",
    "curve_of",
    "frame_positions",
    "interpolation_of",
    "number",
    "reporting",
    "timespan",
    "type_name",
    "whole",
]

#: .NET の TimeSpan の文字列 ``[-][日.]時:分:秒[.小数]``
#: 日を落とすと、9 分 24 秒のつもりが 1 日 9 分 24 秒の素材で頭から鳴る
#: 数字は ASCII だけ ``\d`` は Unicode の十進数字も拾うので、``٠٠:٠٠:٠٦`` のような
#: .NET が書かない形まで 6 秒として通り、数えないまま別の場面が再生される
#: 時分秒は 2 桁で固定 .NET が書く形（``c``）は必ず 2 桁なので、``0:0:0`` のような
#: 書き間違いを読めるものとして受けると、数え落として別の場面が再生される
#: 小数は 7 桁まで（.NET は 100 ナノ秒まで） 桁を無制限にすると、長い数字で ``int`` が
#: 桁数の上限に当たって投げ、テンプレートの読み込みごと止まる（Python の既定は 4300 桁）
_TIMESPAN = re.compile(
    r"^(?P<sign>-)?(?:(?P<days>[0-9]{1,8})\.)?(?P<hours>[0-9]{2}):(?P<minutes>[0-9]{2})"
    r":(?P<seconds>[0-9]{2})(?:\.(?P<fraction>[0-9]{1,7}))?$"
)

#: .NET の ``TimeSpan`` が表せる長さの上限（``TimeSpan.MaxValue`` は
#: ``10675199.02:48:05.4775807`` ＝ 100 ナノ秒が 9223372036854775807 個）
#: 日だけを見ると ``10675199.23:59:59`` のような .NET が書けない値が通る
MAX_TIMESPAN_SECONDS = Fraction(9223372036854775807, 10**7)

#: YMM4 の移動方法と、こちらの補間方法
#:
#: 日本語の名前（YMM4 の UI がそのまま出る）と、英語のイージング名が混ざる
#: 英語のほうは ``Expo_Out`` ``Sine_In`` ``Quart_InOut`` のように
#: ``<曲線>_<向き>`` の形なので、向きだけを見れば足りる
INTERPOLATIONS: dict[str, Interpolation] = {
    "なし": Interpolation.HOLD,
    "瞬間移動": Interpolation.HOLD,
    "直線移動": Interpolation.LINEAR,
    "曲線移動": Interpolation.BEZIER,
    "加速": Interpolation.EASE_IN,
    "減速": Interpolation.EASE_OUT,
    "加減速": Interpolation.EASE_IN_OUT,
}

#: 英語のイージング名の末尾と、こちらの補間方法
_EASING_SUFFIXES: tuple[tuple[str, Interpolation], ...] = (
    ("_InOut", Interpolation.EASE_IN_OUT),
    ("_Out", Interpolation.EASE_OUT),
    ("_In", Interpolation.EASE_IN),
)


def type_name(value: Any) -> str:
    """``$type`` からクラス名だけを取り出す

    ``"名前空間.クラス名, アセンブリ, Version=…"`` の形なので、最初のカンマの前を
    取って最後の ``.`` から後ろを見る ``$type`` が無ければ空文字
    """
    if not isinstance(value, dict):
        return ""
    raw = value.get("$type")
    if not isinstance(raw, str):
        return ""
    return raw.partition(",")[0].strip().rpartition(".")[2]


def number(value: Any, default: float = 0.0) -> float:
    """素の数として読む アニメーションなら最初の値"""
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, int | float):
        try:
            return float(value)
        except OverflowError:
            # Python の整数には桁の上限が無い 数百桁の整数を float へ直すと例外になり、
            # 同じテンプレートの正常なアイテムまで読めなくなるので、既定へ戻す
            return default
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return default
    if isinstance(value, dict):
        values = value.get("Values")
        if isinstance(values, list) and values:
            first = values[0]
            return number(first.get("Value") if isinstance(first, dict) else first, default)
    return default


def whole(value: Any, default: int) -> int:
    """整数として読む（長さ・レイヤー・フレーム） 有限でない値（NaN・無限大）は既定へ戻す

    JSON の読みは ``NaN`` ``Infinity`` も数として通す :func:`number` はそれをそのまま返す
    （呼び手が壊れた値を見分けて記録に残せるように） 整数へ直す所で直に ``int`` を掛けると
    ValueError か OverflowError で落ち、同じテンプレートの正常なアイテムまで読めなくなる（#515）
    """
    found = number(value, float(default))
    return int(found) if math.isfinite(found) else default


def interpolation_of(name: str) -> Interpolation:
    """移動方法の名前を補間方法へ 知らない名前は直線にする

    動きの形は違っても、始点と終点は合う 知らないものを止めてしまうと、
    そこだけ動かないアニメーションになって原因が分かりにくい
    """
    found = INTERPOLATIONS.get(name)
    if found is not None:
        return found
    for suffix, interpolation in _EASING_SUFFIXES:
        if name.endswith(suffix):
            return interpolation
    return Interpolation.LINEAR


def curve_of(name: str, report: CompatibilityReport | None = None) -> str:
    """英語のイージング名（``Back_InOut`` など）の曲線の名前 無ければ空

    向き（``_InOut``）は :func:`interpolation_of` が補間方法として読む ここでは
    ``Back`` ``Expo`` のような形の名前だけを取る 取らずに向きだけで描くと、
    どの曲線も同じ加減速になり、行き過ぎて戻る Back や急に立ち上がる Expo が消える

    知らない形の名前は記録してから空を返す（向きだけの加減速で描く） 黙って丸めると、
    YMM4 が形を足したときに動きが違うことに誰も気付けない ``report`` を省くと、
    いま読んでいるテンプレートの記録（:func:`reporting`）へ、それも無ければ
    アプリ全体の記録へ書く
    """
    kind, separator, _ = name.partition("_")
    if not separator:
        return ""
    lowered = kind.lower()
    if lowered in CURVES:
        return lowered
    (report or _reporting.get() or global_report).note_missing(f"YMM4 の移動方法の形: {kind}")
    return ""


#: いま読んでいるテンプレートの記録 値を読む関数はあちこちから呼ばれ、どれも記録を
#: 受け取るわけではない 読み込みの入口で置いておけば、知らない形の名前がその読み込みの
#: 記録に残る（アプリ全体の記録へ混ざらない）
_reporting: ContextVar[CompatibilityReport | None] = ContextVar("ymm4_reporting", default=None)


@contextmanager
def reporting(report: CompatibilityReport) -> Iterator[None]:
    """この中で読んだ値の、知らない形の名前を ``report`` へ書く"""
    token = _reporting.set(report)
    try:
        yield
    finally:
        _reporting.reset(token)


def frame_positions(keyframes: Any, length: int, count: int) -> list[int]:
    """値の並びに対応するフレーム位置

    YMM4 の「中間点」（``KeyFrames.Frames``）がアイテムを区切り、その境目が
    そのまま値の位置になる 中間点が無ければ、先頭と末尾に均等に割る
    """
    middle: list[int] = []
    if isinstance(keyframes, dict):
        raw = keyframes.get("Frames")
        if isinstance(raw, list):
            middle = [whole(frame, 0) for frame in raw]

    positions = [0, *middle, max(1, length)]
    if len(positions) == count:
        return positions

    # 中間点の数と値の数が食い違うファイルもありうる 等間隔に割り振って、
    # 少なくとも始点と終点は合わせる
    span = max(1, length)
    return [round(span * index / max(1, count - 1)) for index in range(count)]


#: 形の名前（``Keyframe.curve``）を持てる補間方法
_EASINGS = frozenset({Interpolation.EASE_IN, Interpolation.EASE_OUT, Interpolation.EASE_IN_OUT})


def animated(
    value: Any,
    default: float = 0.0,
    *,
    length: int = 1,
    keyframes: Any = None,
    scale: float = 1.0,
    report: CompatibilityReport | None = None,
) -> AnimatedValue:
    """アニメーションを :class:`AnimatedValue` へ

    ``length`` と ``keyframes`` はアイテムの長さと中間点 値が 2 つ以上あるときに
    だけ使う ``scale`` は単位をそろえるための倍率（YMM4 の百分率をこちらの
    0..1 にするなど）
    """
    if not isinstance(value, dict):
        return AnimatedValue(number(value, default) * scale)

    values = value.get("Values")
    if not isinstance(values, list) or not values:
        return AnimatedValue(number(value, default) * scale)

    numbers = [
        number(item.get("Value") if isinstance(item, dict) else item, default) * scale
        for item in values
    ]
    if len(numbers) == 1:
        return AnimatedValue(numbers[0])

    style = str(value.get("AnimationType") or "")
    interpolation = interpolation_of(style)
    control = (0.42, 0.0, 0.58, 1.0) if interpolation is Interpolation.BEZIER else None
    # 形の名前はイージング 3 種にだけ付く 向きの読めない名前（``Back_Sideways``）は
    # 直線で描くので、形も持たせない
    curve = curve_of(style, report) if interpolation in _EASINGS else ""

    positions = frame_positions(keyframes, length, len(numbers))
    built: list[Keyframe] = []
    for frame, amount in zip(positions, numbers, strict=True):
        # 同じフレームに 2 つは置けない 中間点が端に重なると起きる
        if built and built[-1].frame >= frame:
            continue
        built.append(
            Keyframe(
                frame=frame,
                value=amount,
                interpolation=interpolation,
                control_points=control,
                curve=curve,
            )
        )

    if len(built) < 2:
        return AnimatedValue(numbers[0])
    return AnimatedValue(static=built[0].value, keyframes=tuple(built))


def colour(
    value: Any, default: tuple[float, float, float, float] = (1.0, 1.0, 1.0, 1.0)
) -> tuple[float, float, float, float]:
    """``#AARRGGBB`` / ``#RRGGBB`` を 0..1 の組へ

    YMM4 はアルファを**先頭**に置く 後ろだと思って読むと、不透明のつもりの色が
    透明になる
    """
    if not isinstance(value, str):
        return default
    text = value.strip().lstrip("#")
    if len(text) not in (6, 8):
        return default
    try:
        channels = [int(text[i : i + 2], 16) / 255.0 for i in range(0, len(text), 2)]
    except ValueError:
        return default
    if len(channels) == 4:
        alpha, red, green, blue = channels
        return (red, green, blue, alpha)
    red, green, blue = channels
    return (red, green, blue, 1.0)


def brush_colour(
    brush: Any, default: tuple[float, float, float, float] = (0.0, 0.0, 0.0, 1.0)
) -> tuple[float, float, float, float]:
    """ブラシから色を取り出す

    YMM4 のブラシは差し替え式（単色・格子・ノイズ…）で、こういう形をしている

    .. code-block:: json

        {"Type": "…SolidColorBrushPlugin, …",
         "Parameter": {"$type": "…SolidColorBrushParameter, …", "Color": "#FFFFFFFF"}}

    単色以外は色 1 つで表せないので、既定のままにする
    """
    if not isinstance(brush, dict):
        return default
    parameter = brush.get("Parameter")
    if not isinstance(parameter, dict):
        return default
    if "Color" not in parameter:
        return default
    return colour(parameter.get("Color"), default)


def timespan(value: Any) -> Fraction | None:
    """.NET の ``TimeSpan`` の文字列を秒にする 読めなければ ``None``

    YMM4 は素材のどこから再生するか（``ContentOffset``）をこの形で書く
    実物は ``"00:09:24.1999999"`` ``"00:00:39.6000000"`` ``"00:00:06"`` の形だった

    小数は 10 の累乗で割る 浮動小数にすると、7 桁の ``0.1999999`` が丸まって
    長い素材では数フレームずれる こちらの ``source_in`` は :class:`~fractions.Fraction`
    なので、丸めずに渡せる

    .NET が書かない形は ``None`` 数字が ASCII でない・時分秒が 2 桁でない・時が 24 以上・
    分や秒が 60 以上・全体が :data:`MAX_TIMESPAN_SECONDS` を超える・桁が長すぎる
    受けてしまうと、書き間違いから別の場面が再生される
    """
    if isinstance(value, Fraction | int) and not isinstance(value, bool):
        return Fraction(value)
    if not isinstance(value, str):
        return None
    found = _TIMESPAN.match(value.strip())
    if found is None:
        return None
    parts = found.groupdict()
    # .NET が書く形（``c``）では 時は 0〜23、分と秒は 0〜59 で、超える分は日と時へ繰り上がる
    # 読めるものとして受けると、``00:99:00`` のような書き間違いから別の場面が再生される
    if int(parts["hours"]) > 23 or int(parts["minutes"]) > 59 or int(parts["seconds"]) > 59:
        return None

    seconds = Fraction(int(parts["days"] or 0) * 86400)
    seconds += Fraction(int(parts["hours"]) * 3600 + int(parts["minutes"]) * 60)
    seconds += Fraction(int(parts["seconds"]))
    if parts["fraction"]:
        seconds += Fraction(int(parts["fraction"]), 10 ** len(parts["fraction"]))
    if seconds > MAX_TIMESPAN_SECONDS:
        return None
    return -seconds if parts["sign"] else seconds
