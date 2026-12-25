"""名前の付いたイージングの式

動きのエフェクト（シェーダの ``ease``）、場面切り替えの進み具合、キーフレームの
曲線（YMM4 の ``Back_InOut`` などの移動方法）で同じ式を使う 式が 2 か所に分かれると、
同じ名前の動きがキーフレームとエフェクトで食い違う

コア層に置くのは、キーフレームの補間（:class:`~sashimono.core.model.effect.AnimatedValue`）
がこれを使うため エフェクトの層からは :mod:`sashimono.effects.easing` が同じものを出す
"""

from __future__ import annotations

import math

__all__ = ["CURVES", "ease", "ease_range"]

#: キーフレームに持たせられる曲線の名前 YMM4 の移動方法の形（``Back_InOut`` の ``Back``）
#: 直線（Linear）と Jump も持たせる 向き（In・Out・InOut）と組むと補間方法だけでは表せない
#: （Jump_Out は頭で一気に行き着き、Jump_InOut は真ん中で行き着く 瞬間移動は終わりで行き着く）
CURVES: frozenset[str] = frozenset(
    {
        "linear",
        "sine",
        "quad",
        "cubic",
        "quart",
        "quint",
        "expo",
        "circ",
        "back",
        "elastic",
        "bounce",
        "jump",
    }
)


def _bounce_out(t: float) -> float:
    if t < 1.0 / 2.75:
        return 7.5625 * t * t
    if t < 2.0 / 2.75:
        t -= 1.5 / 2.75
        return 7.5625 * t * t + 0.75
    if t < 2.5 / 2.75:
        t -= 2.25 / 2.75
        return 7.5625 * t * t + 0.9375
    t -= 2.625 / 2.75
    return 7.5625 * t * t + 0.984375


def _ease_in(t: float, kind: str) -> float:
    if kind == "sine":
        return 1.0 - math.cos(t * math.pi * 0.5)
    if kind in ("quad", "cubic", "quart", "quint"):
        return float(t ** {"quad": 2, "cubic": 3, "quart": 4, "quint": 5}[kind])
    if kind == "expo":
        return 0.0 if t <= 0.0 else math.pow(2.0, 10.0 * (t - 1.0))
    if kind == "circ":
        return 1.0 - math.sqrt(max(1.0 - t * t, 0.0))
    if kind == "back":
        return t * t * (2.70158 * t - 1.70158)
    if kind == "elastic":
        if t <= 0.0 or t >= 1.0:
            return t
        return -math.pow(2.0, 10.0 * (t - 1.0)) * math.sin((t - 1.075) * 2.0 * math.pi / 0.3)
    if kind == "bounce":
        return 1.0 - _bounce_out(1.0 - t)
    if kind == "jump":
        return 1.0 if t >= 1.0 else 0.0
    return t


def ease(t: float, kind: str = "linear", mode: str = "in") -> float:
    """0..1 の進み具合をイージングに通す 知らない種類は直線"""
    t = min(max(t, 0.0), 1.0)
    if mode == "out":
        return 1.0 - _ease_in(1.0 - t, kind)
    if mode == "inout":
        if t < 0.5:
            return _ease_in(t * 2.0, kind) * 0.5
        return 1.0 - _ease_in(2.0 - t * 2.0, kind) * 0.5
    return _ease_in(t, kind)


#: 曲線の山や谷の手前で値を読む幅 跳ぶ曲線（jump・elastic の端）は、跳ぶ点の手前の値が
#: 跳んだ後の値と違う 跳ぶ点だけを読むと、その手前のフレームの値を囲めない
_NUDGE = 1e-9

#: elastic の傾きが 0 になる角 ``-2^(10(u-1)) sin(w (u - 1.075))`` を微分して
#: ``tan(w (u - 1.075)) = -w / (10 ln 2)`` から出す
_ELASTIC_W = 2.0 * math.pi / 0.3
_ELASTIC_ANGLE = math.atan(-_ELASTIC_W / (10.0 * math.log(2.0)))

#: bounce の out の放物線の頂点と継ぎ目（進み具合 v） 頂点が谷、継ぎ目が山（値 1）
_BOUNCE_TURNS = (
    0.0,
    1.0 / 2.75,
    1.5 / 2.75,
    2.0 / 2.75,
    2.25 / 2.75,
    2.5 / 2.75,
    2.625 / 2.75,
    1.0,
)


def _turns_in(kind: str) -> tuple[float, ...]:
    """``_ease_in(u, kind)`` の傾きが 0 になる所と折れる所（0..1） 式から出す"""
    if kind == "back":
        # u^2 (2.70158 u - 1.70158) の微分 u (3 x 2.70158 u - 2 x 1.70158) が 0
        return (0.0, 2.0 * 1.70158 / (3.0 * 2.70158))
    if kind == "elastic":
        turns = []
        # u = 1.075 + (角 + n pi) / w が 0..1 に入る n を全部
        first = math.floor((-1.075 * _ELASTIC_W - _ELASTIC_ANGLE) / math.pi)
        last = math.ceil((-0.075 * _ELASTIC_W - _ELASTIC_ANGLE) / math.pi)
        for n in range(first, last + 1):
            u = 1.075 + (_ELASTIC_ANGLE + n * math.pi) / _ELASTIC_W
            if 0.0 <= u <= 1.0:
                turns.append(u)
        return tuple(turns)
    if kind == "bounce":
        return tuple(1.0 - v for v in _BOUNCE_TURNS)
    # ほかは 0..1 で単調（jump も段のある単調）なので、端だけで囲める
    return ()


def ease_range(kind: str, mode: str, low: float, high: float) -> tuple[float, float]:
    """進み具合 ``low`` から ``high`` までで :func:`ease` が取る値の一番小さい物と大きい物

    行き過ぎる曲線（back・elastic・bounce）の山と谷は、式の傾きが 0 になる所と折れる所を
    式から出して読む 決まった点で読むと、点の間の山を取り逃す 跳ぶ所（jump・elastic の
    端）は、跳ぶ点の両側を読む
    """
    low, high = max(low, 0.0), min(high, 1.0)
    points = {low, high, min(low + _NUDGE, high), max(high - _NUDGE, low)}
    turns = _turns_in(kind)
    if mode == "out":
        mapped = [1.0 - u for u in turns] + [1.0 - _NUDGE, _NUDGE]
    elif mode == "inout":
        mapped = [u / 2.0 for u in turns] + [1.0 - u / 2.0 for u in turns]
        mapped += [0.5 - _NUDGE, 0.5, 0.5 + _NUDGE]
    else:
        mapped = [*turns, _NUDGE, 1.0 - _NUDGE]
    points.update(p for p in mapped if low <= p <= high)
    values = [ease(p, kind, mode) for p in points]
    return min(values), max(values)
