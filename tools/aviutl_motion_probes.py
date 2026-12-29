r"""移動方法と登場の効果を AviUtl2 に描かせ、1 フレームずつの位置と向きを測る（#605 #606 #661）

    .venv\Scripts\python.exe tools\aviutl_motion_probes.py --work .work\aviutl-605 build
    .venv\Scripts\python.exe tools\aviutl2_export.py --project .work\aviutl-605\compare.aup2 ^
        --output .work\aviutl-605\aviutl --aviutl2 J:\aviutl2_v2.1.6a\aviutl2.exe
    .venv\Scripts\python.exe tools\aviutl_motion_probes.py --work .work\aviutl-605 measure

測るもの

- 補間移動 中間点の数と間隔を変えた X の動き（曲線の形を突き止める）
- 中間点のある補間移動の端と中間点の速さ、組の相手と旗（``--fourth`` #661）
- 回転 と (回転) の付く移動方法 横長の四角の位置と向き
- 起き上がって登場 の 勢い と 何処からともなく登場 の 位置

並べ方と Sashimono の側の写し方は ``tools/aviutl_filter_probes.py`` を借りる こちらは
どの見本も 1 フレームずつ追う（明るい所の真ん中・面積・向き・外形の幅と高さ）
見本は白い図形だけで、配布物は使わない
"""

from __future__ import annotations

import argparse
import io
import json
import math
import sys
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "src"))

import aviutl_compare  # noqa: E402
import aviutl_filter_probes as filters  # noqa: E402

from sashimono.compat.aviutl.report import CompatibilityReport  # noqa: E402
from sashimono.core.timebase import FrameRate  # noqa: E402

if isinstance(sys.stdout, io.TextIOWrapper):
    # 記録の文言に cp932 で出せない字が混じると、測り終えた結果を書く前に落ちる
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

#: 見本の長さ（フレーム 60fps で 1 秒）
LENGTH = 60
#: 回転を長く見る見本の長さ 1 周が秒で決まるのかフレームで決まるのかを分ける
LONG = 180


def rectangle(width_ratio: str = "-50.00") -> list[str]:
    """横長の四角 向きを 2 次のモーメントで読むので正方形にしない"""
    return filters._with(filters.square(200), 縦横比=width_ratio)


def moved(**lines: str) -> list[str]:
    """標準描画の項目を差し替えた写し ``X=-300.00,300.00,補間移動,0`` の形で渡す"""
    return filters._with(filters.draw(), **lines)


#: 補間移動の見本 名前・X の行・中間点（見本の中のフレーム）・ほかの項目
INTERPOLATED: tuple[tuple[str, str, str, dict[str, str]], ...] = (
    ("m6hk01_two", "-300.00,300.00,補間移動,0", "0,59", {}),
    ("m6hk02_f5mv03", "-300.00,300.00,-300.00,補間移動,0", "0,20,59", {}),
    ("m6hk03_line_even", "-300.00,0.00,300.00,補間移動,0", "0,30,59", {}),
    ("m6hk04_line_uneven", "-300.00,0.00,300.00,補間移動,0", "0,10,59", {}),
    ("m6hk05_zigzag4", "-300.00,300.00,-300.00,300.00,補間移動,0", "0,20,40,59", {}),
    ("m6hk06_rise4", "-300.00,-100.00,200.00,300.00,補間移動,0", "0,15,30,59", {}),
    ("m6hk07_wave5", "0.00,300.00,0.00,-300.00,0.00,補間移動,0", "0,15,30,45,59", {}),
    ("m6hk08_hold_then", "-300.00,-300.00,300.00,補間移動,0", "0,20,59", {}),
    ("m6hk09_flags3", "-300.00,300.00,-300.00,補間移動,3", "0,20,59", {}),
    ("m6hk10_half", "-150.00,150.00,-150.00,補間移動,0", "0,20,59", {}),
    (
        "m6hk11_xy",
        "-300.00,0.00,300.00,補間移動,0",
        "0,40,59",
        {"Y": "0.00,200.00,0.00,補間移動,0"},
    ),
    ("m6hk12_late_mid", "-300.00,300.00,-300.00,補間移動,0", "0,40,59", {}),
    ("m6hk13_flags1", "-300.00,300.00,-300.00,補間移動,1", "0,20,59", {}),
    ("m6hk14_two_flags1", "-300.00,300.00,補間移動,1", "0,59", {}),
    ("m6hk15_y_only", "0.00", "0,20,59", {"Y": "-200.00,200.00,-200.00,補間移動,0"}),
)

#: 回転 と (回転) の付く移動方法の見本 名前・標準描画の差し替え・中間点・長さ
ROTATING: tuple[tuple[str, dict[str, str], str, int], ...] = (
    ("m6rt01_x_wide", {"X": "-300.00,300.00,回転,0|360"}, "0,59", LENGTH),
    ("m6rt02_x_0_100", {"X": "0.00,100.00,回転,0|360"}, "0,59", LENGTH),
    ("m6rt03_x_set180", {"X": "0.00,100.00,回転,0|180"}, "0,59", LENGTH),
    ("m6rt04_x_same", {"X": "100.00,100.00,回転,0|360"}, "0,59", LENGTH),
    (
        "m6rt05_xy",
        {"X": "0.00,100.00,回転,0|360", "Y": "0.00,100.00,回転,0|360"},
        "0,59",
        LENGTH,
    ),
    ("m6rt06_angle", {"Z軸回転": "0.00,90.00,回転,0|360"}, "0,59", LENGTH),
    ("m6rt07_f5mv07", {"X": "-300.00,300.00,回転,0"}, "0,59", LENGTH),
    ("m6rt08_mid", {"X": "0.00,100.00,200.00,回転,0|360"}, "0,30,59", LENGTH),
    ("m6rt09_long", {"X": "0.00,100.00,回転,0|360"}, f"0,{LONG - 1}", LONG),
    ("m6rt10_set90", {"X": "0.00,100.00,回転,0|90"}, "0,59", LENGTH),
    ("m6rt11_zoom", {"拡大率": "100.000,200.000,回転,0|360"}, "0,59", LENGTH),
    ("m6lr01_line_x", {"X": "-300.00,300.00,直線移動(回転),0"}, "0,59", LENGTH),
    (
        "m6lr02_line_xy",
        {"X": "-300.00,300.00,直線移動(回転),0", "Y": "-150.00,150.00,直線移動(回転),0"},
        "0,59",
        LENGTH,
    ),
    ("m6lr03_line_angle", {"Z軸回転": "0.00,350.00,直線移動(回転),0"}, "0,59", LENGTH),
    ("m6lr04_plain_angle", {"Z軸回転": "0.00,350.00,直線移動,0"}, "0,59", LENGTH),
    ("m6lr05_hokan_mid", {"X": "-300.00,300.00,-300.00,補間移動(回転),0"}, "0,20,59", LENGTH),
    ("m6lr06_hokan_x", {"X": "-300.00,300.00,補間移動(回転),0"}, "0,59", LENGTH),
    ("m6lr07_line_y", {"Y": "-200.00,200.00,直線移動(回転),0"}, "0,59", LENGTH),
    (
        "m6lr08_line_x_only",
        {"X": "-300.00,300.00,直線移動(回転),0", "Y": "-150.00,150.00,直線移動,0"},
        "0,59",
        LENGTH,
    ),
    ("m6lr09_line_x_0_100", {"X": "0.00,100.00,直線移動(回転),0"}, "0,59", LENGTH),
    ("m6lr10_line_mid", {"X": "-300.00,300.00,-300.00,直線移動(回転),0"}, "0,20,59", LENGTH),
)

#: 登場の効果の見本 名前・効果の項目
APPEARING: tuple[tuple[str, list[str]], ...] = (
    ("m6gu01_force0", ["effect.name=起き上がって登場", "時間=0.6", "勢い=0.0"]),
    ("m6gu02_force2", ["effect.name=起き上がって登場", "時間=0.6", "勢い=2.0"]),
    ("m6gu03_force5", ["effect.name=起き上がって登場", "時間=0.6", "勢い=5.0"]),
    ("m6gu04_force1", ["effect.name=起き上がって登場", "時間=0.6", "勢い=1.0"]),
    ("m6gu05_force_neg", ["effect.name=起き上がって登場", "時間=0.6", "勢い=-2.0"]),
    ("m6ap01_pos0", ["effect.name=何処からともなく登場", "時間=0.6", "ぼかし=0.0", "位置=0.0"]),
    ("m6ap02_pos15", ["effect.name=何処からともなく登場", "時間=0.6", "ぼかし=0.0", "位置=1.5"]),
    ("m6ap03_pos4", ["effect.name=何処からともなく登場", "時間=0.6", "ぼかし=0.0", "位置=4.0"]),
    ("m6ap04_default", ["effect.name=何処からともなく登場", "時間=0.3", "ぼかし=1.0", "位置=1.5"]),
    (
        "m6ap05_blur_only",
        ["effect.name=何処からともなく登場", "時間=0.6", "ぼかし=1.0", "位置=0.0"],
    ),
    ("m6ap06_pos_neg", ["effect.name=何処からともなく登場", "時間=0.6", "ぼかし=0.0", "位置=-1.5"]),
)


#: 2 回目の見本 1 回目で分かった決まりが、長さ・振れ幅・相手の項目を変えても崩れないかを見る
#: 名前・標準描画の差し替え・中間点・長さ・横長の四角で描くか
SECOND: tuple[tuple[str, dict[str, str], str, int, bool], ...] = (
    ("m7hk01_two_30", {"X": "-300.00,300.00,補間移動,0"}, "0,29", 30, False),
    ("m7hk02_two_120", {"X": "-300.00,300.00,補間移動,0"}, "0,119", 120, False),
    ("m7hk03_two_small", {"X": "0.00,100.00,補間移動,0"}, "0,59", LENGTH, False),
    ("m7hk04_two_flags2", {"X": "-300.00,300.00,補間移動,2"}, "0,59", LENGTH, False),
    ("m7hk05_two_flags3", {"X": "-300.00,300.00,補間移動,3"}, "0,59", LENGTH, False),
    ("m7rt01_y_alone", {"Y": "0.00,100.00,回転,0|360"}, "0,59", LENGTH, True),
    (
        "m7rt02_xy_unequal",
        {"X": "0.00,100.00,回転,0|360", "Y": "0.00,50.00,回転,0|360"},
        "0,59",
        LENGTH,
        True,
    ),
    ("m7rt03_z_alone", {"Z": "0.00,300.00,回転,0|360"}, "0,59", LENGTH, True),
    ("m7rt04_centre_x", {"中心X": "0.00,100.00,回転,0|360"}, "0,59", LENGTH, True),
    ("m7rt05_xrot", {"X軸回転": "0.00,60.00,回転,0|360"}, "0,59", LENGTH, True),
    (
        "m7lr01_xyz",
        {
            "X": "-300.00,300.00,直線移動(回転),0",
            "Y": "-150.00,150.00,直線移動(回転),0",
            "Z": "0.00,0.00,直線移動(回転),0",
        },
        "0,59",
        LENGTH,
        True,
    ),
    (
        "m7lr02_angles",
        {
            "X軸回転": "0.00,60.00,直線移動(回転),0",
            "Y軸回転": "0.00,60.00,直線移動(回転),0",
            "Z軸回転": "0.00,60.00,直線移動(回転),0",
        },
        "0,59",
        LENGTH,
        True,
    ),
    ("m7lr03_y_only_value", {"Y": "-50.00,120.00,直線移動(回転),0"}, "0,59", LENGTH, True),
)

#: 2 回目の登場の効果 勢いの効く速さが 時間 に比べてか、フレームの数でかを分ける
SECOND_APPEARING: tuple[tuple[str, list[str]], ...] = (
    ("m7gu01_long_force2", ["effect.name=起き上がって登場", "時間=1.2", "勢い=2.0"]),
    ("m7gu02_force3", ["effect.name=起き上がって登場", "時間=0.6", "勢い=3.0"]),
)


#: 3 回目の見本（PR #647 のレビュー） 組の無い項目の (回転)・±180 をまたぐ (回転)
THIRD: tuple[tuple[str, dict[str, str], str, int, bool], ...] = (
    ("m8lr01_zoom_alone", {"拡大率": "100.00,200.00,直線移動(回転),0"}, "0,59", LENGTH, True),
    ("m8lr02_x_wrap", {"X": "170.00,190.00,直線移動(回転),0"}, "0,59", LENGTH, True),
    ("m8lr03_angle_wrap", {"Z軸回転": "170.00,190.00,直線移動(回転),0"}, "0,59", LENGTH, True),
    (
        "m8lr04_y_wrap",
        {"X": "0.00,0.00,直線移動(回転),0", "Y": "60.00,120.00,直線移動(回転),0"},
        "0,59",
        LENGTH,
        True,
    ),
)


#: 4 回目の見本（#661） 中間点のある補間移動の式を決める 1 回目の 15 本で、区間ごとの時間の
#: 曲がりと中間点の速さの決まりは 0.5 画素で合ったが、端の速さだけが合わない物が残った
#: 端の区間と次の区間の値の差の比・区間の長さ・相手の軸の有無・旗を変えて、端の速さの決まりを分ける
#: 名前・標準描画の差し替え・中間点・長さ
FOURTH: tuple[tuple[str, dict[str, str], str, int], ...] = (
    # 端の区間と次の区間の値の差の比（区間の長さは同じ）
    ("m9hk01_ratio5", {"X": "-300.00,-200.00,300.00,補間移動,0"}, "0,30,59", LENGTH),
    ("m9hk02_ratio2", {"X": "-300.00,-100.00,300.00,補間移動,0"}, "0,30,59", LENGTH),
    ("m9hk03_ratio05", {"X": "-300.00,100.00,300.00,補間移動,0"}, "0,30,59", LENGTH),
    ("m9hk04_ratio02", {"X": "-300.00,200.00,300.00,補間移動,0"}, "0,30,59", LENGTH),
    ("m9hk05_hold_end", {"X": "-300.00,300.00,300.00,補間移動,0"}, "0,30,59", LENGTH),
    ("m9hk06_ratio15", {"X": "-300.00,-60.00,300.00,補間移動,0"}, "0,30,59", LENGTH),
    # 区間の長さと相手の軸（m6hk11 は Y も動き、端の速さが m6hk04 と違った）
    ("m9hk07_long_first", {"X": "-300.00,0.00,300.00,補間移動,0"}, "0,40,59", LENGTH),
    (
        "m9hk08_short_first_y",
        {"X": "-300.00,0.00,300.00,補間移動,0", "Y": "0.00,200.00,0.00,補間移動,0"},
        "0,10,59",
        LENGTH,
    ),
    (
        "m9hk09_long_first_y_line",
        {"X": "-300.00,0.00,300.00,補間移動,0", "Y": "-100.00,0.00,100.00,直線移動,0"},
        "0,40,59",
        LENGTH,
    ),
    # 中間点の数と間隔
    (
        "m9hk10_rise5",
        {"X": "-300.00,-200.00,0.00,100.00,300.00,補間移動,0"},
        "0,8,30,38,59",
        LENGTH,
    ),
    (
        "m9hk11_zigzag_uneven",
        {"X": "-300.00,300.00,-100.00,200.00,-300.00,補間移動,0"},
        "0,10,35,45,59",
        LENGTH,
    ),
    ("m9hk12_long", {"X": "-300.00,-200.00,250.00,300.00,補間移動,0"}, "0,20,100,119", 120),
    ("m9hk13_rise_fall", {"X": "-300.00,0.00,300.00,0.00,補間移動,0"}, "0,15,30,59", LENGTH),
    # 旗と中間点
    ("m9hk14_turn_flags2", {"X": "-300.00,300.00,-300.00,補間移動,2"}, "0,20,59", LENGTH),
    ("m9hk15_line_flags1", {"X": "-300.00,0.00,300.00,補間移動,1"}, "0,30,59", LENGTH),
    ("m9hk16_line_flags2", {"X": "-300.00,0.00,300.00,補間移動,2"}, "0,30,59", LENGTH),
    ("m9hk17_line_flags3", {"X": "-300.00,0.00,300.00,補間移動,3"}, "0,30,59", LENGTH),
    (
        "m9hk18_rise4_flags3",
        {"X": "-300.00,-100.00,200.00,300.00,補間移動,3"},
        "0,15,30,59",
        LENGTH,
    ),
    # 組の相手も補間移動のとき（m6hk11 と m9hk08 は X の端の速さだけが 1 軸の決まりと違った）
    (
        "m9hk19_pair_turn",
        {"X": "-300.00,0.00,300.00,補間移動,0", "Y": "0.00,200.00,0.00,補間移動,0"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk20_pair_line",
        {"X": "-300.00,0.00,300.00,補間移動,0", "Y": "0.00,100.00,200.00,補間移動,0"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk21_pair_small_turn",
        {"X": "-300.00,0.00,300.00,補間移動,0", "Y": "0.00,50.00,0.00,補間移動,0"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk22_pair_hold",
        {"X": "-300.00,0.00,300.00,補間移動,0", "Y": "0.00,200.00,200.00,補間移動,0"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk23_pair_still",
        {"X": "-300.00,0.00,300.00,補間移動,0", "Y": "0.00,0.00,0.00,補間移動,0"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk24_pair_ratio2",
        {"X": "-300.00,-100.00,300.00,補間移動,0", "Y": "0.00,200.00,0.00,補間移動,0"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk25_pair_ratio05",
        {"X": "-300.00,100.00,300.00,補間移動,0", "Y": "0.00,200.00,0.00,補間移動,0"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk26_pair_turn_neg",
        {"X": "-300.00,0.00,300.00,補間移動,0", "Y": "0.00,-200.00,0.00,補間移動,0"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk27_pair_big_turn",
        {"X": "-300.00,0.00,300.00,補間移動,0", "Y": "0.00,400.00,0.00,補間移動,0"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk28_pair_uneven_turn",
        {"X": "-300.00,0.00,300.00,補間移動,0", "Y": "0.00,200.00,100.00,補間移動,0"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk29_pair_four",
        {"X": "-300.00,0.00,300.00,0.00,補間移動,0", "Y": "0.00,200.00,0.00,200.00,補間移動,0"},
        "0,20,40,59",
        LENGTH,
    ),
    (
        "m9hk30_pair_two",
        {"X": "-300.00,300.00,補間移動,0", "Y": "0.00,200.00,補間移動,0"},
        "0,59",
        LENGTH,
    ),
    (
        "m9hk31_pair_two_still",
        {"X": "-300.00,300.00,補間移動,0", "Y": "0.00,0.00,補間移動,0"},
        "0,59",
        LENGTH,
    ),
    # 組の中間点の速さだけを見る 旗 3 で両端の速さを 0 にする
    (
        "m9hk32_mid_hold",
        {"X": "-300.00,0.00,300.00,補間移動,3", "Y": "0.00,200.00,200.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk33_mid_uneven",
        {"X": "-300.00,0.00,300.00,補間移動,3", "Y": "0.00,200.00,100.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk34_mid_ratio",
        {"X": "-300.00,-100.00,300.00,補間移動,3", "Y": "0.00,200.00,0.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk35_mid_rise",
        {"X": "-300.00,0.00,300.00,補間移動,3", "Y": "0.00,100.00,300.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk36_mid_slant",
        {"X": "-300.00,200.00,300.00,補間移動,3", "Y": "0.00,100.00,300.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk37_mid_start_still",
        {"X": "-300.00,0.00,300.00,補間移動,3", "Y": "0.00,0.00,200.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk38_mid_corner",
        {"X": "-300.00,0.00,0.00,補間移動,3", "Y": "0.00,0.00,200.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk39_mid_corner_long",
        {"X": "-300.00,300.00,300.00,補間移動,3", "Y": "-200.00,-200.00,200.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    # 曲がり角の向きと長さの比だけを変える（旗 3）
    (
        "m9hk47_corner_equal",
        {"X": "-300.00,0.00,0.00,補間移動,3", "Y": "-150.00,-150.00,150.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk48_corner_half",
        {"X": "-300.00,0.00,0.00,補間移動,3", "Y": "-75.00,-75.00,75.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk49_corner_double",
        {"X": "-300.00,-100.00,-100.00,補間移動,3", "Y": "-200.00,-200.00,200.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk50_bend60_equal",
        {"X": "-300.00,0.00,150.00,補間移動,3", "Y": "-130.00,-130.00,130.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk51_bend120_equal",
        {"X": "-150.00,150.00,0.00,補間移動,3", "Y": "-130.00,-130.00,130.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk52_bend60_half",
        {"X": "-300.00,100.00,200.00,補間移動,3", "Y": "-87.00,-87.00,87.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    # 組の始めの端の速さだけを見る 旗 2 で終わりの速さを 0 にする
    (
        "m9hk40_start_turn",
        {"X": "-300.00,0.00,300.00,補間移動,2", "Y": "0.00,200.00,0.00,補間移動,2"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk41_start_small_turn",
        {"X": "-300.00,0.00,300.00,補間移動,2", "Y": "0.00,50.00,0.00,補間移動,2"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk42_start_hold",
        {"X": "-300.00,0.00,300.00,補間移動,2", "Y": "0.00,200.00,200.00,補間移動,2"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk43_start_ratio",
        {"X": "-300.00,-100.00,300.00,補間移動,2", "Y": "0.00,200.00,0.00,補間移動,2"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk44_start_corner",
        {"X": "-300.00,300.00,300.00,補間移動,2", "Y": "-200.00,-200.00,200.00,補間移動,2"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk45_start_big_turn",
        {"X": "-300.00,0.00,300.00,補間移動,2", "Y": "0.00,400.00,0.00,補間移動,2"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk46_start_rise",
        {"X": "-300.00,0.00,300.00,補間移動,2", "Y": "0.00,100.00,300.00,補間移動,2"},
        "0,30,59",
        LENGTH,
    ),
    # 旗の違う組と、中心の組
    (
        "m9hk53_pair_mixed_flags",
        {"X": "-300.00,0.00,300.00,補間移動,1", "Y": "0.00,200.00,0.00,補間移動,0"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk54_pair_corner_mixed",
        {"X": "-300.00,0.00,0.00,補間移動,3", "Y": "0.00,0.00,200.00,補間移動,0"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk55_centre_corner",
        {"中心X": "-300.00,0.00,0.00,補間移動,3", "中心Y": "0.00,0.00,200.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk56_centre_turn",
        {"中心X": "-300.00,0.00,300.00,補間移動,0", "中心Y": "0.00,200.00,0.00,補間移動,0"},
        "0,30,59",
        LENGTH,
    ),
    # 奥行きと角度の組 片方が止まる区間で、組にすると止まる軸が動き、組にしなければ動かない
    (
        "m9hk57_z_corner",
        {"X": "-300.00,0.00,0.00,補間移動,3", "Z": "0.00,0.00,200.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9hk58_angle_corner",
        {"X軸回転": "-60.00,0.00,0.00,補間移動,3", "Z軸回転": "0.00,0.00,90.00,補間移動,3"},
        "0,30,59",
        LENGTH,
    ),
    # 補間移動(回転) の中間点 角度が小さい物は向きへ直しても値のまま動くので、進み方がそのまま見える
    ("m9lr01_line", {"X": "-300.00,0.00,300.00,補間移動(回転),0"}, "0,30,59", LENGTH),
    ("m9lr02_ratio", {"X": "-300.00,-100.00,300.00,補間移動(回転),0"}, "0,30,59", LENGTH),
    ("m9lr03_four", {"X": "-300.00,300.00,-300.00,300.00,補間移動(回転),0"}, "0,20,40,59", LENGTH),
    ("m9lr04_small_line", {"X": "-60.00,0.00,60.00,補間移動(回転),0"}, "0,30,59", LENGTH),
    ("m9lr05_small_ratio", {"X": "-60.00,40.00,60.00,補間移動(回転),0"}, "0,30,59", LENGTH),
    ("m9lr06_small_turn", {"X": "-60.00,60.00,-60.00,補間移動(回転),0"}, "0,20,59", LENGTH),
    # 値の書き方だけを変える m9lr02 と同じ向きを -180〜180 で書くと、回る向きが変わるか
    ("m9lr07_ratio_wrapped", {"X": "60.00,-100.00,-60.00,補間移動(回転),0"}, "0,30,59", LENGTH),
    ("m9lr08_long_step", {"X": "0.00,170.00,-20.00,補間移動(回転),0"}, "0,30,59", LENGTH),
    ("m9lr09_y_turn", {"Y": "-60.00,60.00,-60.00,補間移動(回転),0"}, "0,20,59", LENGTH),
    # 1 つの区間で回る角度を変え、遠回りに変わる所を探す
    ("m9lr14_two_170", {"X": "0.00,170.00,補間移動(回転),0"}, "0,59", LENGTH),
    ("m9lr15_two_150", {"X": "0.00,150.00,補間移動(回転),0"}, "0,59", LENGTH),
    ("m9lr16_turn130", {"X": "-65.00,65.00,-65.00,補間移動(回転),0"}, "0,30,59", LENGTH),
    ("m9lr17_turn140", {"X": "-70.00,70.00,-70.00,補間移動(回転),0"}, "0,30,59", LENGTH),
    ("m9lr18_turn150", {"X": "-75.00,75.00,-75.00,補間移動(回転),0"}, "0,30,59", LENGTH),
    ("m9lr19_turn155", {"X": "-77.50,77.50,-77.50,補間移動(回転),0"}, "0,30,59", LENGTH),
    ("m9lr20_turn165", {"X": "-82.50,82.50,-82.50,補間移動(回転),0"}, "0,30,59", LENGTH),
    ("m9lr21_two_132", {"X": "0.00,132.00,補間移動(回転),0"}, "0,59", LENGTH),
    ("m9lr22_two_134", {"X": "0.00,134.00,補間移動(回転),0"}, "0,59", LENGTH),
    ("m9lr23_two_136", {"X": "0.00,136.00,補間移動(回転),0"}, "0,59", LENGTH),
    ("m9lr24_two_138", {"X": "0.00,138.00,補間移動(回転),0"}, "0,59", LENGTH),
    ("m9lr25_two_140", {"X": "0.00,140.00,補間移動(回転),0"}, "0,59", LENGTH),
    ("m9lr26_two_130", {"X": "0.00,130.00,補間移動(回転),0"}, "0,59", LENGTH),
    # 旗（加速と減速）が 補間移動(回転) にも効くか
    ("m9lr27_turn_flags3", {"X": "-60.00,60.00,-60.00,補間移動(回転),3"}, "0,20,59", LENGTH),
    ("m9lr28_two_flags1", {"X": "-60.00,60.00,補間移動(回転),1"}, "0,59", LENGTH),
    ("m9lr29_two_flags2", {"X": "-60.00,60.00,補間移動(回転),2"}, "0,59", LENGTH),
    # 2 つの軸が両方 補間移動(回転) のとき 向きの弧の上を進むか、弧を外れるか
    (
        "m9lr10_pair_turn",
        {"X": "-40.00,40.00,-40.00,補間移動(回転),0", "Y": "-30.00,0.00,30.00,補間移動(回転),0"},
        "0,20,59",
        LENGTH,
    ),
    (
        "m9lr11_pair_bend",
        {"X": "-60.00,0.00,60.00,補間移動(回転),0", "Y": "0.00,45.00,0.00,補間移動(回転),0"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9lr12_pair_corner",
        {"X": "0.00,60.00,60.00,補間移動(回転),0", "Y": "0.00,0.00,60.00,補間移動(回転),0"},
        "0,30,59",
        LENGTH,
    ),
    (
        "m9lr13_pair_mixed",
        {"X": "-60.00,20.00,60.00,補間移動(回転),0", "Y": "30.00,-30.00,40.00,補間移動(回転),0"},
        "0,25,59",
        LENGTH,
    ),
)


def probes_fourth() -> tuple[filters.Probe, ...]:
    return tuple(
        filters.Probe(
            name,
            ([[filters.HEADER, f"#frames={frames}"], filters.square(60), moved(**lines)],),
            length,
        )
        for name, lines, frames, length in FOURTH
    )


def probes_third() -> tuple[filters.Probe, ...]:
    found: list[filters.Probe] = []
    for name, lines, frames, length, _ in THIRD:
        found.append(
            filters.Probe(
                name,
                ([[filters.HEADER, f"#frames={frames}"], rectangle(), moved(**lines)],),
                length,
            )
        )
    return tuple(found)


def probes_second() -> tuple[filters.Probe, ...]:
    found: list[filters.Probe] = []
    for name, lines, frames, length, wide in SECOND:
        shape = rectangle() if wide else filters.square(60)
        found.append(
            filters.Probe(
                name, ([[filters.HEADER, f"#frames={frames}"], shape, moved(**lines)],), length
            )
        )
    for name, effect in SECOND_APPEARING:
        found.append(filters.Probe(name, filters.single(rectangle(), filters.draw(), effect), 90))
    return tuple(found)


def probes() -> tuple[filters.Probe, ...]:
    found: list[filters.Probe] = []
    for name, x, frames, extra in INTERPOLATED:
        block = moved(X=x, **extra)
        found.append(
            filters.Probe(
                name,
                ([[filters.HEADER, f"#frames={frames}"], filters.square(60), block],),
                LENGTH,
            )
        )
    for name, lines, frames, length in ROTATING:
        found.append(
            filters.Probe(
                name,
                ([[filters.HEADER, f"#frames={frames}"], rectangle(), moved(**lines)],),
                length,
            )
        )
    for name, effect in APPEARING:
        found.append(
            filters.Probe(name, filters.single(rectangle(), filters.draw(), effect), LENGTH)
        )
    return tuple(found)


def trace(image: np.ndarray) -> dict[str, float] | None:
    """明るい所の真ん中・面積・向き・外形 何も無ければ ``None``

    X は右が正 Y は上が正 画面の真ん中が 0 向きは長い辺の向き（度 反時計回りが正 -90〜90）
    明るさの合計は、ぼかしで広がっても変わらない量として持つ
    """
    lit = image.max(axis=2) >= 64
    if not lit.any():
        return None
    height, width = image.shape[:2]
    ys, xs = np.nonzero(lit)
    cx = float(xs.mean())
    cy = float(ys.mean())
    dx = xs - cx
    dy = cy - ys
    xx = float((dx * dx).mean())
    yy = float((dy * dy).mean())
    xy = float((dx * dy).mean())
    angle = 0.5 * math.degrees(math.atan2(2.0 * xy, xx - yy))
    return {
        "x": round(cx - width / 2, 2),
        "y": round(height / 2 - cy, 2),
        "area": float(lit.sum()),
        "angle": round(angle, 2),
        "w": float(xs.max() - xs.min() + 1),
        "h": float(ys.max() - ys.min() + 1),
        "sum": round(float(image.astype(float).sum() / 255.0), 1),
    }


def command_build(
    work: Path, only: str, second: bool = False, third: bool = False, fourth: bool = False
) -> int:
    chosen = (
        probes_fourth()
        if fourth
        else probes_third()
        if third
        else probes_second()
        if second
        else probes()
    )
    picked = filters.chosen(chosen, only)
    if not picked:
        print(f"--only {only} に当たる見本がありません")
        return 1
    manifest = filters.write_project(work, picked)
    print(f"{len(picked)} 本を並べた（{filters.frame_count(manifest)} フレーム）")
    print(
        f"AviUtl2 で {work / 'compare.aup2'} を開き、{work / aviutl_compare.PNG_FOLDER} へ書き出す"
    )
    return 0


def command_measure(work: Path, sashimono: bool, only: str = "") -> int:
    """AviUtl2 の書き出しを 1 フレームずつ数へ直し、Sashimono の絵も同じに数える

    ``only`` で名前の頭を選ぶと、その見本だけを数え、前に数えた残りの見本は ``measure.json``
    に残す 描き直しは見本ごとに数十秒かかるので、直した所だけを測り直せるようにする
    """
    from sashimono.core.model import ProjectSettings
    from sashimono.engine.render import FrameRenderer

    manifest = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
    heads = tuple(head.strip() for head in only.split(",") if head.strip())
    cases: list[dict[str, Any]] = [
        case for case in manifest["cases"] if not heads or str(case["name"]).startswith(heads)
    ]
    if not cases:
        # 何も測らずに 0 で終わると、前の measure.json がそのまま残り、測り直した物と見分けられない
        print(
            f"選んだ見本がありません（{only or '全部'}） 作業フォルダの見本の名前を確かめてください"
        )
        return 1
    spans = {
        str(case["name"]): range(int(case["start"]), int(case["start"]) + int(case["length"]))
        for case in cases
    }
    wanted = {frame for span in spans.values() for frame in span}
    stream = aviutl_compare.each_reference_frame(work, wanted)
    if stream is None:
        print(f"{work / aviutl_compare.PNG_FOLDER} に書き出しがありません 先に書き出してください")
        return 1
    traced = {index: trace(np.asarray(image)[..., :3]) for index, image in stream}
    missing = sorted(wanted - set(traced))
    if missing:
        print(f"書き出しにフレーム {missing[0]} がありません（欠け {len(missing)} 枚）")
        return 1
    previous = work / "measure.json"
    rows: dict[str, dict[str, Any]] = (
        json.loads(previous.read_text(encoding="utf-8")) if heads and previous.is_file() else {}
    )
    for name, span in spans.items():
        rows[name] = {"aviutl": [traced[frame] for frame in span]}
    if sashimono:
        settings = ProjectSettings(
            width=aviutl_compare.WIDTH,
            height=aviutl_compare.HEIGHT,
            frame_rate=FrameRate(aviutl_compare.FPS),
            sample_rate=aviutl_compare.AUDIO_RATE,
        )
        report = CompatibilityReport()
        scratch = work / "objects"
        scratch.mkdir(exist_ok=True)
        renderer: FrameRenderer | None = None
        try:
            for case in cases:
                name = str(case["name"])
                objects = filters.layer_objects(case, scratch, settings.frame_rate, report)
                project, _ = aviutl_compare.placed_project(objects, settings, int(case["start"]))
                if renderer is None:
                    renderer = FrameRenderer(project)
                else:
                    renderer.set_project(project)
                rows[name]["sashimono"] = [
                    trace(np.asarray(renderer.render(frame))[..., :3]) for frame in spans[name]
                ]
                print(name, summary(rows[name]))
        finally:
            if renderer is not None:
                renderer.close()
        for line in report.lines():
            print(f"  記録: {line}")
    (work / "measure.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), "utf-8")
    return 0


def summary(row: dict[str, Any]) -> str:
    """位置・向き・面積の差の最大 比べる相手が無ければ空"""
    theirs, ours = row.get("aviutl"), row.get("sashimono")
    if not theirs or not ours:
        return ""
    worst = {"x": 0.0, "y": 0.0, "angle": 0.0, "area": 0.0}
    for left, right in zip(theirs, ours, strict=True):
        if left is None or right is None:
            if left is not right:
                worst["area"] = math.inf
            continue
        for key in worst:
            gap = abs(float(left[key]) - float(right[key]))
            if key == "angle":
                gap = min(gap, 180.0 - gap)
            worst[key] = max(worst[key], gap)
    return " ".join(f"{key}={value:.1f}" for key, value in worst.items())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--work", type=Path, required=True, help="作業フォルダ")
    parser.add_argument("command", choices=("build", "measure"))
    parser.add_argument("--only", default="", help="並べる見本の名前の頭（m6hk,m6rt）")
    parser.add_argument(
        "--aviutl-only",
        action="store_true",
        help="AviUtl2 の書き出しだけを数へ直す（Sashimono の絵は描かない）",
    )
    parser.add_argument(
        "--second", action="store_true", help="2 回目の見本（長さと相手の項目を変えた物）を並べる"
    )
    parser.add_argument(
        "--third", action="store_true", help="3 回目の見本（組の無い (回転) と ±180 の折り返し）"
    )
    parser.add_argument(
        "--fourth", action="store_true", help="4 回目の見本（中間点のある補間移動の端の速さ #661）"
    )
    arguments = parser.parse_args(argv)
    work: Path = arguments.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if arguments.command == "build":
        return command_build(
            work, arguments.only, arguments.second, arguments.third, arguments.fourth
        )
    return command_measure(work, not arguments.aviutl_only, arguments.only)


if __name__ == "__main__":
    raise SystemExit(main())
