"""OS によらず同じ端数を出す三角関数（``compat/aviutl/crt.py`` #664 #670）"""

from __future__ import annotations

import math

import pytest

from sashimono.compat.aviutl import crt


@pytest.mark.parametrize(
    ("name", "argument", "expected"),
    [
        # 正しく丸めた値（どの OS の C ライブラリにも頼らずに決まる 十進は数表の値）
        ("sin", 1.0, (0.8414709848078965).hex()),
        ("cos", 1.0, (0.5403023058681398).hex()),
        ("sin", 3.0, (0.1411200080598672).hex()),
        ("cos", 100.0, (0.8623188722876839).hex()),
        # Windows の C ライブラリの値（AviUtl2 の 回転 の端数はこれで決まる）
        ("sin", math.pi / 4.0, "0x1.6a09e667f3bcdp-1"),
        ("sin", -math.pi / 4.0, "-0x1.6a09e667f3bcdp-1"),
        ("cos", math.pi / 4.0, "0x1.6a09e667f3bcdp-1"),
        ("sin", 3.0 * math.pi / 4.0, "0x1.6a09e667f3bcdp-1"),
        ("cos", 3.0 * math.pi / 4.0, "-0x1.6a09e667f3bccp-1"),
    ],
)
def test_trigonometry_gives_the_same_bits_on_every_os(
    name: str, argument: float, expected: str
) -> None:
    # 壊れると、.aup2 の 回転 でカメラが目標に戻るコマの向きが OS ごとに変わり、Linux や macOS
    # だけ AviUtl2 と違う面を写す（#670 の CI で Linux の符号が外れた）
    assert getattr(crt, name)(argument) == float.fromhex(expected)


@pytest.mark.parametrize(
    ("y", "x", "expected"),
    [
        (1.0, 2.0, (0.4636476090008061).hex()),
        (-100.0, 100.0, "-0x1.921fb54442d18p-1"),
        (100.0, -100.0, "0x1.2d97c7f3321d2p+1"),
        (0.0, -1.0, "0x1.921fb54442d18p+1"),
        (-0.0, -1.0, "-0x1.921fb54442d18p+1"),
        (1.0, 0.0, "0x1.921fb54442d18p+0"),
    ],
)
def test_atan2_gives_the_same_bits_on_every_os(y: float, x: float, expected: str) -> None:
    # 壊れると、回転 の始めの角が OS ごとに違い、戻るコマの端数の符号が変わる
    assert crt.atan2(y, x) == float.fromhex(expected)


def test_large_angles_keep_their_remainder() -> None:
    # 壊れると、何周も回した 回転 で π/2 で割った余りの桁が足りず、値がでたらめになる
    assert crt.sin(1e22) == pytest.approx(-0.8522008497671888, abs=1e-15)
    assert crt.cos(1e300) == pytest.approx(math.cos(1e300), abs=1e-15)


def test_values_that_are_not_numbers_behave_like_math() -> None:
    # 壊れると、値が無限の 回転 で読み込みが別の例外で止まる（今までは math の ValueError）
    assert math.isnan(crt.sin(math.nan))
    with pytest.raises(ValueError):
        crt.sin(math.inf)
    assert math.copysign(1.0, crt.sin(-0.0)) < 0.0


@pytest.mark.parametrize(("y", "x"), [(-0.0, 1.0), (0.0, 1.0), (-0.0, 0.0), (-1e-300, 1.0)])
def test_atan2_keeps_the_sign_of_zero(y: float, x: float) -> None:
    # 壊れると、-0 の角が +0 になり、math.atan2 と符号が食い違う（PR #670 の CodeRabbit の指摘）
    assert math.copysign(1.0, crt.atan2(y, x)) == math.copysign(1.0, math.atan2(y, x))
