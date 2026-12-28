"""OS によらず同じ端数を出す sin・cos・atan2（AviUtl2 の 回転 の端数をそろえるため）

AviUtl2 の 回転 は、始めの値へ戻るコマで 1e-14 ほどの端数を持ち、カメラが目標の真上か目標
そのものに来るコマの向きはその端数で決まる（#664） 端数は数学の関数の最後のビットで決まるのに、
``math`` の関数は OS の C ライブラリの物で、Windows と Linux で最後のビットが違う（#670 の CI で
Linux だけ符号が変わった） ここでは十進の多い桁で計算して倍精度へ正しく丸めるので、どの OS でも
同じ値になる

AviUtl2 は Windows の物なので、測った端数は Windows の C ライブラリの値 正しく丸めた値と
Windows の値が違う入力のうち、回転 で出る物は :data:`_WINDOWS` に並べ、Windows の値を返す
"""

from __future__ import annotations

import math
from decimal import Decimal, localcontext
from functools import cache

#: 正しく丸めるのに足す桁 倍精度は 17 桁なので、丸めの境目に近い入力でも十分に離れる
_DIGITS = 60

#: Windows の C ライブラリが正しく丸めた値と違う値を返す入力（関数の名前・入力 → 値）
#: 回転 の組の相手が 回転 でないとき、始めの角は ±π/4 か ±3π/4 の倍精度にしかならない
#: （相手の差は自分の差と同じなので） その 8 通り（sin と cos）を Windows 11 の Python で
#: 計算させ（Windows の Python と AviUtl2 の本体の Lua は 3000 通りで同じ値だった #664）、
#: 違ったのは sin(±π/4) の 2 つだけだった（正しく丸めると 0x1.6a09e667f3bccp-1 Windows は
#: 1 ビット上の cos(π/4) と同じ値） #664 の箱の見本 r10 と r11 の符号は、この値でないと合わない
#: 測った見本を読むときに 回転 が呼んだ 76 通りの入力も、ほかは正しく丸めた値と同じだった
_WINDOWS: dict[tuple[str, float], float] = {
    ("sin", math.pi / 4.0): float.fromhex("0x1.6a09e667f3bcdp-1"),
    ("sin", -math.pi / 4.0): float.fromhex("-0x1.6a09e667f3bcdp-1"),
}


@cache
def _pi(digits: int) -> Decimal:
    """π を ``digits`` 桁で Machin の式から 大きな角を π/2 で割る余りに桁が要る"""
    with localcontext() as context:
        context.prec = digits + 10

        def arctan_inverse(n: int) -> Decimal:
            total = term = Decimal(1) / n
            square = n * n
            k = 1
            limit = Decimal(10) ** -(digits + 5)
            while abs(term) > limit:
                term /= -square
                total += term / (2 * k + 1)
                k += 1
            return total

        value = 4 * (4 * arctan_inverse(5) - arctan_inverse(239))
    return +value


def _limit(digits: int) -> Decimal:
    return Decimal(10) ** -(digits + 5)


def _sin_cos(x: float) -> tuple[Decimal, Decimal]:
    """sin と cos を多い桁で 角が大きいと π/2 で割る余りの桁が減るので、その分の桁を足す"""
    digits = _DIGITS + max(0, math.frexp(x)[1]) // 3 + 1
    with localcontext() as context:
        context.prec = digits + 10
        half = _pi(digits + 10) / 2
        exact = Decimal(x)
        quarter = (exact / half).to_integral_value()
        rest = exact - quarter * half
        square = rest * rest
        limit = _limit(digits)
        sine = term = rest
        k = 1
        while abs(term) > limit:
            term = -term * square / ((2 * k) * (2 * k + 1))
            sine += term
            k += 1
        cosine = term = Decimal(1)
        k = 1
        while abs(term) > limit:
            term = -term * square / ((2 * k - 1) * (2 * k))
            cosine += term
            k += 1
        turns = [(sine, cosine), (cosine, -sine), (-sine, -cosine), (-cosine, sine)]
        return turns[int(quarter) % 4]


def _arctan(t: Decimal, digits: int) -> Decimal:
    """``0 <= t <= 1`` の arctan 半角の式で小さくしてから級数で"""
    halvings = 0
    while t > Decimal("0.05"):
        t = t / (1 + (1 + t * t).sqrt())
        halvings += 1
    total = term = t
    square = t * t
    limit = _limit(digits)
    k = 1
    while abs(term) > limit:
        term = -term * square
        total += term / (2 * k + 1)
        k += 1
    return total * Decimal(2**halvings)


def sin(x: float) -> float:
    """正しく丸めた sin（:data:`_WINDOWS` の入力は Windows の値）"""
    if not math.isfinite(x) or x == 0.0:
        # 無限は例外、数でない値はそのまま、±0 は符号ごと返す どれも OS によらない
        return math.sin(x)
    known = _WINDOWS.get(("sin", x))
    if known is not None:
        return known
    return float(_sin_cos(x)[0])


def cos(x: float) -> float:
    """正しく丸めた cos（:data:`_WINDOWS` の入力は Windows の値）"""
    if not math.isfinite(x):
        return math.cos(x)
    known = _WINDOWS.get(("cos", x))
    if known is not None:
        return known
    return float(_sin_cos(x)[1])


def atan2(y: float, x: float) -> float:
    """正しく丸めた atan2"""
    if not (math.isfinite(y) and math.isfinite(x)) or (y == 0.0 and x == 0.0):
        # 無限と 0 どうしは決まった角（0・±π/2・±π など）を返し、OS によらない
        return math.atan2(y, x)
    with localcontext() as context:
        context.prec = _DIGITS + 10
        rise, run = abs(Decimal(y)), abs(Decimal(x))
        if rise <= run:
            angle = _arctan(rise / run, _DIGITS)
        else:
            angle = _pi(_DIGITS + 10) / 2 - _arctan(run / rise, _DIGITS)
        if math.copysign(1.0, x) < 0.0:
            angle = _pi(_DIGITS + 10) - angle
        if math.copysign(1.0, y) < 0.0:
            # 単項の - は 0 の符号を落とし、-0 の角が +0 になる（PR #670 の CodeRabbit の指摘）
            angle = angle.copy_negate()
        return float(angle)
