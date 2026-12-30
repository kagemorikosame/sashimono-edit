r"""AviUtl2 本体の生成物と、描画の作りの外にある物の効き方を AviUtl2 に描かせて測る（#595）

    .venv\Scripts\python.exe tools\aviutl_generator_probes.py --work .work\aviutl-595 build
    .venv\Scripts\python.exe tools\aviutl2_export.py --project .work\aviutl-595\compare.aup2 ^
        --output .work\aviutl-595\aviutl --aviutl2 J:\aviutl2_v2.1.6a\aviutl2.exe
    .venv\Scripts\python.exe tools\aviutl_generator_probes.py --work .work\aviutl-595 measure

測るもの

- 生成物 雲・雪・雨・水面・フレア・レンズフレア・走査線・周辺ボケ光量
  （既定と、値を 1 つずつ変えた物）
- グループ制御・部分フィルタ・画像合成(オブジェクト)・フレームバッファ の 基本出力・パーティクル出力

乱数で動く物は画素ではなく統計で比べる
（docs/development.md の「乱数ものは画素ではなく統計で合わせる」）
粒の数（明るい塊の数）・明るさの平均と散らばり・1 フレームの動き（となりのフレームとの全体のずれ）を
AviUtl2 と Sashimono で並べる 見本の並べ方と書き出しの読み方は ``tools/aviutl_filter_probes.py`` の
物を借りる 見本は合成の物（白の図形と、その場で作る升の絵）だけで、配布物は使わない

時間制御(オブジェクト) は AviUtl2 自身が開くと落ちた（#195） ``--crashing`` のときだけ並べる
"""

from __future__ import annotations

import argparse
import io
import itertools
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "src"))

import aviutl_compare  # noqa: E402
import aviutl_filter_probes as base  # noqa: E402
from aviutl_filter_probes import (  # noqa: E402
    HEADER,
    Probe,
    _with,
    draw,
    filter_block,
    image,
    single,
    square,
)

from sashimono.compat.aviutl.report import CompatibilityReport  # noqa: E402
from sashimono.core.timebase import FrameRate  # noqa: E402

if isinstance(sys.stdout, io.TextIOWrapper):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

#: 動く見本の長さ（フレーム 60fps で 1 秒）
MOVING = 60
#: 動かない見本の長さ
STILL = 6
#: AviUtl2 を落とすと分かっている見本の名前の頭（#195）
CRASHING = ("t",)

#: AviUtl2 v2.1.6a に名前だけ書いて保存させたときの既定の並び（#590 の全部入りの .aup2 から写した）
DEFAULTS: dict[str, list[str]] = {
    "雲": filter_block(
        "雲",
        速度="8.0",
        方向="0.0",
        濃さ="50.0",
        傾き="0.0",
        空気遠近="100.0",
        形状="4.0",
        変化速度="4.0",
        解像度="30.0",
        位置補正="25.0",
        色="ffffff",
    ),
    "雪": filter_block(
        "雪",
        個数="1500.0",
        速度="8.0",
        方向="0.0",
        ゆらぎ幅="2.0",
        ゆらぎ速度="2.0",
        奥行き="15.0",
        サイズ="15.0",
        色="ffffff",
        形状="円",
        単一オブジェクト化="0",
    ),
    "雨": filter_block(
        "雨",
        個数="1200.0",
        速度="4.0",
        方向="40.0",
        拡散="20.0",
        奥行き="10.0",
        長さ="4.0",
        色="ffffff",
        単一オブジェクト化="0",
    ),
    "水面": filter_block(
        "水面",
        速度="5.0",
        方向="-120.0",
        波紋="30.0",
        傾き="0.0",
        波紋幅="5",
        波紋位置="300",
        波紋速度="20",
        水平境界ぼかし="5",
        解像度="50",
        位置補正="25",
        色="005ab4",
    ),
    "フレア": filter_block(
        "フレア",
        サイズ="300.0",
        光芒長さ="85.0",
        光芒数="35.0",
        光芒強さ="0.50",
        光芒変化速度="0.2",
        水平光芒="800.0",
        水平光芒高さ="0.10",
        水平光芒数="1",
        点滅="0.0",
        光芒色="9999ff",
    ),
    "レンズフレア": filter_block(
        "レンズフレア",
        方向X="350.0",
        方向Y="300.0",
        サイズ="230.0",
        光芒強さ="0.50",
        光芒長さ="1.3",
        光芒数="30",
        光芒拡大率="1.1",
        光芒変化速度="1.1",
        虹輪強さ="0.60",
        虹輪拡大率="1.2",
        虹輪開閉率="1.1",
        虹輪数="1",
        光輪強さ="0.15",
        光輪拡大率="1.0",
        点滅="0.20",
        形状角度="20.00",
        形状="円",
        光芒色="ffffff",
        # 名前付きの引数で書くと、Python が半角の片仮名を全角へ直してしまい、別の項目になる
        **{"光輪ｽｸﾘｰﾝ合成": "0"},
    ),
    "走査線": filter_block("走査線", 濃さ="40.0", ライン幅="2.0", 間隔補正="0.0", 色="000000"),
    "周辺ボケ光量": filter_block(
        "周辺ボケ光量",
        ボケ="60.0",
        光量="90.0",
        半径="100.0",
        境界="150.0",
        光の強さ="8.0",
        色ずれ量="0.0",
        縦横比補正="0",
    ),
    "グループ制御": filter_block(
        "グループ制御",
        X="0.00",
        Y="0.00",
        Z="0.00",
        Group="1",
        X軸回転="0.00",
        Y軸回転="0.00",
        Z軸回転="0.00",
        拡大率="100.000",
        対象レイヤー数="0",
    ),
    "部分フィルタ": filter_block(
        "部分フィルタ",
        X="0",
        Y="0",
        Group="1",
        回転="0.00",
        サイズ="100",
        縦横比="0.00",
        ぼかし="0",
        マスクの種類="円",
        シーンの長さを合わせる="0",
        マスクの反転="0",
    ),
    "画像合成(オブジェクト)": filter_block("画像合成(オブジェクト)", 対象レイヤー数="0"),
    "フレームバッファ": filter_block(
        "フレームバッファ", アルファチャンネルを維持="1", フレームバッファをクリア="0"
    ),
    "基本出力": filter_block(
        "基本出力", X="0", Y="0", Group="1", 拡大率="100.000", 透明度="0.00", 合成モード="通常"
    ),
    "パーティクル出力": filter_block(
        "パーティクル出力",
        X="0.00",
        Y="0.00",
        Z="0.00",
        Group="1",
        出力頻度="20.0",
        出力速度="400.0",
        加速度="0.0",
        出力方向="0.00",
        拡散角度="30.00",
        透過率="0.00",
        透過速度="0.00",
        拡大率="100.000",
        拡大速度="0.000",
        回転角="0.00",
        回転速度="0.00",
        重力="0.00",
        生存時間="0.0",
        出力終了調整="0.0",
        合成モード="通常",
        移動範囲の座標からランダムに出力="0",
        出力方向の基準を移動方向にする="0",
        回転角の基準を移動方向にする="0",
        **{"3Dランダム回転": "0"},
    ),
    "時間制御(オブジェクト)": filter_block(
        "時間制御(オブジェクト)", 位置="0.000", 繰り返し="1", コマ落ち="1", 対象レイヤー数="0"
    ),
    "単色化": filter_block("単色化", 強さ="100.0", 色="ff0000", 輝度を保持する="0"),
    "ぼかし": filter_block("ぼかし", 範囲="20", 縦横比="0.00", 光の強さ="0.0", サイズ固定="0"),
}


#: 風景の生成物と周辺ボケ光量
SCENERY = ("雪", "雨", "雲", "水面", "フレア", "レンズフレア", "走査線", "周辺ボケ光量")


def generator(name: str, **changes: str) -> list[str]:
    return _with(DEFAULTS[name], **changes)


#: 周辺ボケ光量を見る市松の絵の升の一辺（画素）
CHECKER = 40


def checker_png(width: int = 1920, height: int = 1080) -> bytes:
    """画面いっぱいの市松（64 と 192） 周辺のぼけを、升の境目のなだらかさで読む"""
    ys, xs = np.mgrid[0:height, 0:width]
    lit = ((xs // CHECKER) + (ys // CHECKER)) % 2 == 0
    pixels = np.where(lit, 192, 64).astype(np.uint8)[..., None].repeat(3, axis=2)
    rows = [b"\x00" + pixels[y].tobytes() for y in range(height)]
    return base._png(width, height, b"".join(rows))


def flat_png(value: int = 200, width: int = 1920, height: int = 1080) -> bytes:
    """画面いっぱいの一様な灰 周辺の光量の落ち方を半径ごとの明るさで読む"""
    row = b"\x00" + bytes((value, value, value)) * width
    return base._png(width, height, row * height)


def probes(folder: Path) -> tuple[Probe, ...]:
    checker = (folder / "checker.png").resolve()
    flat = (folder / "flat.png").resolve()
    found: list[Probe] = []

    def add(name: str, block: list[str], length: int = MOVING) -> None:
        found.append(Probe(name, single(block, draw()), length))

    # --- 雲 ---
    add("gcl01_default", generator("雲"))
    add("gcl02_still", generator("雲", 速度="0.0", 変化速度="0.0"), STILL)
    add("gcl03_dense", generator("雲", 濃さ="100.0", 速度="0.0", 変化速度="0.0"), STILL)
    add("gcl04_tilt", generator("雲", 傾き="60.0", 速度="0.0", 変化速度="0.0"), STILL)
    add("gcl05_fast", generator("雲", 速度="40.0", 変化速度="0.0"))
    add("gcl06_shape9", generator("雲", 形状="9.0", 速度="0.0", 変化速度="0.0"), STILL)
    add("gcl07_red", generator("雲", 色="ff0000", 速度="0.0", 変化速度="0.0"), STILL)
    add("gcl08_dir90", generator("雲", 方向="90.0", 速度="40.0", 変化速度="0.0"))
    # --- 雪 ---
    add("gsn01_default", generator("雪"))
    add("gsn02_few", generator("雪", 個数="200.0", サイズ="30.0"))
    add("gsn03_fast", generator("雪", 速度="30.0", ゆらぎ幅="0.0"))
    add("gsn04_side", generator("雪", 方向="30.0", ゆらぎ幅="0.0"))
    add("gsn05_flat", generator("雪", 奥行き="0.0", ゆらぎ幅="0.0"))
    add("gsn06_still", generator("雪", 速度="0.0", ゆらぎ幅="0.0"), STILL)
    # --- 雨 ---
    add("grn01_default", generator("雨"))
    add("grn02_down", generator("雨", 方向="0.0", 拡散="0.0"))
    add("grn03_few", generator("雨", 個数="200.0", 長さ="5.0", 方向="0.0", 拡散="0.0"))
    add("grn04_still", generator("雨", 速度="0.0", 方向="0.0", 拡散="0.0"), STILL)
    add("grn05_flat", generator("雨", 奥行き="0.0", 方向="0.0", 拡散="0.0"))
    # --- 水面 ---
    add("gwt01_default", generator("水面"))
    add("gwt02_still", generator("水面", 速度="0.0", 波紋速度="0"), STILL)
    add("gwt03_tilt", generator("水面", 傾き="60.0", 速度="0.0", 波紋速度="0"), STILL)
    add("gwt04_noripple", generator("水面", 波紋="0.0", 速度="0.0", 波紋速度="0"), STILL)
    add("gwt05_white", generator("水面", 色="ffffff", 速度="0.0", 波紋速度="0"), STILL)
    # --- フレア ---
    add("gfl01_default", generator("フレア"))
    add("gfl02_norays", generator("フレア", 光芒数="0.0", 水平光芒="0.0"), STILL)
    add("gfl03_rays", generator("フレア", 水平光芒="0.0", 光芒変化速度="0.0"), STILL)
    add("gfl04_horizon", generator("フレア", 光芒数="0.0"), STILL)
    add("gfl05_big", generator("フレア", サイズ="600.0", 光芒数="0.0", 水平光芒="0.0"), STILL)
    add("gfl06_white", generator("フレア", 光芒色="ffffff", 光芒変化速度="0.0"), STILL)
    # --- レンズフレア ---
    add("glf01_default", generator("レンズフレア"))
    add("glf02_still", generator("レンズフレア", 点滅="0.00", 光芒変化速度="0.0"), STILL)
    add(
        "glf03_rays",
        generator(
            "レンズフレア", 点滅="0.00", 光芒変化速度="0.0", 虹輪強さ="0.00", 光輪強さ="0.00"
        ),
        STILL,
    )
    add(
        "glf04_ring",
        generator("レンズフレア", 点滅="0.00", 光芒強さ="0.00", 光輪強さ="0.00"),
        STILL,
    )
    add(
        "glf05_halo",
        generator("レンズフレア", 点滅="0.00", 光芒強さ="0.00", 虹輪強さ="0.00"),
        STILL,
    )
    add(
        "glf06_centre",
        generator("レンズフレア", 方向X="0.0", 方向Y="0.0", 点滅="0.00", 光芒変化速度="0.0"),
        STILL,
    )
    # --- 走査線 ---
    white = [square(4000), draw()]
    found.append(Probe("gsc01_default", (white, [generator("走査線"), draw()]), STILL))
    found.append(Probe("gsc02_wide", (white, [generator("走査線", ライン幅="6.0"), draw()]), STILL))
    found.append(Probe("gsc03_gap", (white, [generator("走査線", 間隔補正="50.0"), draw()]), STILL))
    found.append(
        Probe("gsc04_gapneg", (white, [generator("走査線", 間隔補正="-50.0"), draw()]), STILL)
    )
    found.append(
        Probe(
            "gsc05_red_dense",
            (white, [generator("走査線", 濃さ="100.0", 色="ff0000"), draw()]),
            STILL,
        )
    )
    add("gsc06_alone", generator("走査線", 色="ffffff", 濃さ="100.0"), STILL)
    # --- 周辺ボケ光量 ---
    for picture, head in ((flat, "flat"), (checker, "chk")):
        under = [image(picture), draw()]
        found.append(Probe(f"gvg01_{head}", (under, [generator("周辺ボケ光量"), draw()]), STILL))
        found.append(
            Probe(
                f"gvg02_{head}_light",
                (under, [generator("周辺ボケ光量", ボケ="0.0"), draw()]),
                STILL,
            )
        )
        found.append(
            Probe(
                f"gvg03_{head}_blur",
                (under, [generator("周辺ボケ光量", 光量="0.0"), draw()]),
                STILL,
            )
        )
        found.append(
            Probe(
                f"gvg04_{head}_radius",
                (under, [generator("周辺ボケ光量", 半径="50.0", 境界="50.0"), draw()]),
                STILL,
            )
        )
        found.append(
            Probe(
                f"gvg05_{head}_aspect",
                (under, [generator("周辺ボケ光量", 縦横比補正="1"), draw()]),
                STILL,
            )
        )
    found.append(
        Probe(
            "gvg06_chk_shift",
            ([image(checker), draw()], [generator("周辺ボケ光量", 色ずれ量="100.0"), draw()]),
            STILL,
        )
    )
    found.append(
        Probe(
            "gvg07_flat_bokeh",
            ([image(flat), draw()], [generator("周辺ボケ光量", 光の強さ="100.0"), draw()]),
            STILL,
        )
    )
    add("gvg08_alone", generator("周辺ボケ光量"), STILL)

    # --- グループ制御 対象のレイヤーの数と、拡大と回転の支点 ---
    def group(**changes: str) -> list[str]:
        return _with(DEFAULTS["グループ制御"], **changes)

    found.append(
        Probe(
            "ogr01_move",
            (
                [group(X="300.00", 拡大率="50.000", 対象レイヤー数="1")],
                [square(200), draw(x=200.0)],
                [square(100, "ff0000"), draw(x=-600.0)],
            ),
            STILL,
        )
    )
    found.append(
        Probe(
            "ogr02_turn",
            (
                [group(Y="100.00", Z軸回転="45.00", 対象レイヤー数="2")],
                [square(200), draw(x=300.0)],
                [square(100, "ff0000"), draw(x=-300.0)],
            ),
            STILL,
        )
    )
    found.append(
        Probe(
            "ogr03_all",
            (
                [group(X="-200.00", 拡大率="150.000")],
                [square(100), draw(x=100.0)],
                [square(100, "ff0000"), draw(x=-100.0, y=200.0)],
            ),
            STILL,
        )
    )
    found.append(
        Probe(
            "ogr04_blur",
            (
                [group(対象レイヤー数="2"), DEFAULTS["ぼかし"]],
                [square(200), draw(x=-200.0)],
                [square(200), draw(x=100.0)],
            ),
            STILL,
        )
    )

    # --- 部分フィルタ 範囲の中だけに後ろの効果を掛ける ---
    def partial(**changes: str) -> list[str]:
        return _with(DEFAULTS["部分フィルタ"], **changes)

    under = [image(checker), draw()]
    found.append(Probe("opf01_alone", (under, [partial(サイズ="400")]), STILL))
    found.append(Probe("opf02_mono", (under, [partial(サイズ="400"), DEFAULTS["単色化"]]), STILL))
    found.append(
        Probe(
            "opf03_rect_blur",
            (under, [partial(サイズ="400", マスクの種類="四角形", X="300"), DEFAULTS["ぼかし"]]),
            STILL,
        )
    )
    found.append(
        Probe(
            "opf04_invert",
            (under, [partial(サイズ="400", マスクの反転="1"), DEFAULTS["単色化"]]),
            STILL,
        )
    )
    found.append(
        Probe(
            "opf05_soft",
            (under, [partial(サイズ="400", ぼかし="50", 縦横比="50.00"), DEFAULTS["単色化"]]),
            STILL,
        )
    )

    # --- グループ制御の残り 奥行き・傾き・対象から外した物（見出しの group.control）---
    pair = [square(200), draw(x=200.0)]
    for name, changes in (
        ("ogr05_depth", {"Z": "400.00"}),
        ("ogr06_near", {"Z": "-300.00", "X": "100.00"}),
        ("ogr07_tilt_x", {"X軸回転": "50.00"}),
        ("ogr08_tilt_y", {"Y軸回転": "50.00"}),
        ("ogr09_tilt_all", {"X軸回転": "30.00", "Y軸回転": "40.00", "Z軸回転": "20.00"}),
        ("ogr10_tilt_depth", {"Y軸回転": "50.00", "Z": "200.00", "拡大率": "150.000"}),
    ):
        found.append(Probe(name, ([group(**changes)], pair), STILL))
    found.append(
        Probe(
            "ogr11_off_target",
            (
                [group(X="300.00", 拡大率="50.000")],
                [[HEADER, "group.control=0"], square(200), draw(x=-200.0)],
                [square(100, "ff0000"), draw(x=200.0)],
            ),
            STILL,
        )
    )
    # 対象から外した物も、自分の奥のレイヤーの数には入るか（2 本目まで届くか）
    found.append(
        Probe(
            "ogr12_off_counts",
            (
                [group(X="300.00", 拡大率="50.000", 対象レイヤー数="1")],
                [[HEADER, "group.control=0"], square(200), draw(x=-200.0)],
                [square(100, "ff0000"), draw(x=200.0)],
            ),
            STILL,
        )
    )
    # 外のグループが内のグループだけに届くとき、内のグループの受け持つ物も外で動くか（音は動いた）
    found.append(
        Probe(
            "ogr14_nested_reach",
            (
                [group(X="200.00", 対象レイヤー数="1")],
                [group(Y="100.00", 対象レイヤー数="1")],
                [square(100), draw()],
                [square(100, "ff0000"), draw(x=-300.0)],
            ),
            STILL,
        )
    )

    # 項目の行が無いときの既定 1 なら赤い四角は動かず、0（手前の全部）なら赤も動く
    def without(lines: list[str], key: str) -> list[str]:
        return [line for line in lines if not line.startswith(f"{key}=")]

    found += [
        Probe(
            "ogr15_no_reach",
            (
                [without(group(X="200.00"), "対象レイヤー数")],
                [square(100), draw()],
                [square(100, "ff0000"), draw(x=-300.0)],
            ),
            STILL,
        ),
        Probe(
            "ogr16_nested_no_reach",
            (
                [without(group(X="200.00"), "対象レイヤー数")],
                [group(Y="100.00", 対象レイヤー数="1")],
                [square(100), draw()],
                [square(100, "ff0000"), draw(x=-300.0)],
            ),
            STILL,
        ),
        Probe(
            "oic00_no_reach",
            (
                [
                    without(DEFAULTS["画像合成(オブジェクト)"], "対象レイヤー数"),
                    draw(x=200.0, zoom=50.0),
                ],
                [square(200), draw()],
                [square(100, "ff0000"), draw(x=-500.0)],
            ),
            STILL,
        ),
    ]
    found.append(Probe("ogr13_moving_depth", ([group(Z="0.00,600.00,直線移動,0")], pair), MOVING))

    # --- 部分フィルタの残り 動く大きさ・動くぼかし・シーンの長さを合わせる ---
    for name, changes in (
        ("opf06_size_moves", {"サイズ": "200,600,直線移動,0"}),
        ("opf07_blur_moves", {"サイズ": "400", "ぼかし": "0,100,直線移動,0"}),
        ("opf08_both_move", {"サイズ": "200,600,直線移動,0", "ぼかし": "0,100,直線移動,0"}),
        ("opf09_aspect_moves", {"サイズ": "400", "縦横比": "-50.00,50.00,直線移動,0"}),
        (
            "opf10_rect_moves",
            {
                "サイズ": "200,600,直線移動,0",
                "ぼかし": "0,60,直線移動,0",
                "縦横比": "30.00",
                "マスクの種類": "四角形",
            },
        ),
    ):
        found.append(Probe(name, (under, [partial(**changes), DEFAULTS["単色化"]]), MOVING))
    # 長さを合わせる物は、短く置いてもシーンの間ずっと掛かるか 置いた所の外の絵も見る
    short = [HEADER, "#frames=20,39"]
    found.append(
        Probe(
            "opf11_scene_length",
            (
                under,
                [short, partial(サイズ="400", シーンの長さを合わせる="1"), DEFAULTS["単色化"]],
            ),
            MOVING,
        )
    )

    # 中間点のある 補間移動
    for name, changes in (
        ("opf12_size_curve", {"サイズ": "200,700,300,補間移動,0"}),
        ("opf13_blur_curve", {"サイズ": "400", "ぼかし": "0,100,20,補間移動,0"}),
        ("opf14_aspect_curve", {"サイズ": "400", "縦横比": "-50.00,50.00,0.00,補間移動,0"}),
        (
            "opf15_all_curve",
            {
                "サイズ": "200,700,300,補間移動,0",
                "ぼかし": "0,60,10,補間移動,0",
                "縦横比": "-50.00,50.00,0.00,補間移動,0",
                "マスクの種類": "四角形",
            },
        ),
        (
            "opf16_place_curve",
            {"サイズ": "300", "X": "-500,500,0,補間移動,0", "Y": "0,300,-300,補間移動,0"},
        ),
    ):
        bent = [[HEADER, "#frames=0,20,59"], partial(**changes), DEFAULTS["単色化"]]
        found.append(Probe(name, (under, bent), MOVING))
    # 組の相手も動くとき X と Y だけの組と、Z もある組 回る移動方法も見る
    both = {"X": "-500,500,0,補間移動,0", "Y": "0,300,-300,補間移動,0"}
    ways = {
        "opf17_place_spin": {"X": "0,200,回転,0", "Y": "0,100,回転,0"},
        "opf18_place_turn": {"X": "-300,300,直線移動(回転),0", "Y": "0,200,直線移動(回転),0"},
        "opf19_place_x_only": {"X": both["X"]},
        "opf21_place_curve_turn": {
            "X": "-500,500,0,補間移動(回転),0",
            "Y": "0,300,-300,補間移動(回転),0",
        },
        "opf22_place_mixed": {"X": both["X"], "Y": "0,300,-300,補間移動(回転),0"},
        "opf20_place_flags": {"X": both["X"], "Y": "0,300,-300,補間移動,3"},
    }
    curved = [HEADER, "#frames=0,20,59"]
    for name, changes in ways.items():
        begin = curved if "補間移動" in changes["X"] else [HEADER, "#frames=0,59"]
        block = [begin, partial(サイズ="300", **changes), DEFAULTS["単色化"]]
        found.append(Probe(name, (under, block), MOVING))
    shape = square(100)
    buffer = _with(DEFAULTS["フレームバッファ"], フレームバッファをクリア="1")
    placed = _with(DEFAULTS["基本出力"], **both)
    found.append(Probe("cur01_basic_output", ([shape, draw()], [curved, buffer, placed]), MOVING))
    laid = _with(DEFAULTS["パーティクル出力"], **both, 出力速度="0.0", 出力頻度="10.0")
    found.append(Probe("cur02_particles", ([curved, square(40), laid],), MOVING))
    # 描く側の粒の上限（4096）を越える数 AviUtl2 がどの粒を残すかを、道筋の跡の長さで見る
    for name, changes in (
        ("cap01_many", {}),
        ("cap02_stopped", {"出力終了調整": "3.0"}),
        ("cap03_wide", {"出力頻度": "100.0"}),
    ):
        crowd = {"X": "-900,900,直線移動,0", "出力速度": "0.0", "出力頻度": "2000.0", **changes}
        block = [square(4), _with(DEFAULTS["パーティクル出力"], **crowd)]
        found.append(Probe(name, (block,), 240))
    no_z = [line for line in _with(draw(), **both) if not line.startswith("Z=")]
    found.append(Probe("cur03_no_z", ([curved, shape, no_z],), MOVING))
    # 項目の行を 1 つも書かない物 既定の並びを書いた物と同じ絵になるかで、省略の値を見る
    bare = {name: [DEFAULTS[name], [DEFAULTS[name][0]]] for name in SCENERY}
    for index, (name, forms) in enumerate(bare.items()):
        for form, lines in zip(("full", "bare"), forms, strict=True):
            # 走査線は黒い線 黒の上では、省略の値が違っても差が見えない
            seen = name in ("周辺ボケ光量", "走査線")
            below = (under,) if seen else ()
            found.append(Probe(f"omt{index:02d}_{form}", (*below, [lines, draw()]), STILL))
    for form, lines in (
        ("full", DEFAULTS["パーティクル出力"]),
        ("bare", [DEFAULTS["パーティクル出力"][0]]),
    ):
        found.append(Probe(f"omt08_{form}", ([square(40), lines],), 120))
    masked = DEFAULTS["部分フィルタ"]
    for form, lines in (("full", masked), ("bare", [masked[0]])):
        found.append(Probe(f"omt09_{form}", (under, [lines, DEFAULTS["単色化"]]), STILL))

    # --- 画像合成(オブジェクト) ---
    def blend(**changes: str) -> list[str]:
        return _with(DEFAULTS["画像合成(オブジェクト)"], **changes)

    found.append(
        Probe(
            "oic01_one",
            (
                [blend(対象レイヤー数="1"), draw(x=200.0, zoom=50.0)],
                [square(200), draw()],
                [square(100, "ff0000"), draw(x=-500.0)],
            ),
            STILL,
        )
    )
    found.append(
        Probe(
            "oic02_all",
            (
                [blend(), draw()],
                [square(300), draw()],
                [square(200, "ff0000"), draw(x=100.0)],
            ),
            STILL,
        )
    )
    found.append(
        Probe(
            "oic03_under",
            (
                [square(600, "0000ff"), draw()],
                [blend(対象レイヤー数="1"), draw()],
                [square(200), draw(x=200.0)],
            ),
            STILL,
        )
    )

    # --- フレームバッファ の 基本出力 ---
    def framebuffer(**changes: str) -> list[list[str]]:
        return [DEFAULTS["フレームバッファ"], _with(DEFAULTS["基本出力"], **changes)]

    found.append(
        Probe(
            "obo01_move",
            ([square(300), draw()], framebuffer(X="400", 拡大率="50.000")),
            STILL,
        )
    )
    found.append(
        Probe(
            "obo02_fade",
            ([square(300), draw()], framebuffer(Y="-300", 透明度="50.00")),
            STILL,
        )
    )
    found.append(
        Probe(
            "obo03_add",
            ([square(300, "808080"), draw()], framebuffer(X="100", 合成モード="加算")),
            STILL,
        )
    )

    # --- パーティクル出力 ---
    def particles(**changes: str) -> list[str]:
        return _with(DEFAULTS["パーティクル出力"], **changes)

    dot = square(40)
    found.append(Probe("opo01_default", single(dot, particles()), 120))
    found.append(Probe("opo02_line", single(dot, particles(拡散角度="0.00", 出力頻度="10.0")), 120))
    found.append(
        Probe(
            "opo03_gravity",
            single(
                dot, particles(拡散角度="0.00", 出力頻度="10.0", 出力方向="90.00", 重力="400.00")
            ),
            120,
        )
    )
    found.append(
        Probe(
            "opo04_life",
            single(dot, particles(拡散角度="0.00", 出力頻度="10.0", 生存時間="0.5")),
            120,
        )
    )
    found.append(
        Probe(
            "opo05_fade_grow",
            single(
                dot,
                particles(
                    拡散角度="0.00",
                    出力頻度="10.0",
                    透過率="20.00",
                    透過速度="50.00",
                    拡大速度="100.000",
                ),
            ),
            120,
        )
    )
    found.append(
        Probe(
            "opo06_accel_turn",
            single(
                dot,
                particles(拡散角度="0.00", 出力頻度="10.0", 加速度="400.0", 回転速度="180.00"),
            ),
            120,
        )
    )

    # --- 時間制御(オブジェクト) AviUtl2 が落ちる（#195） ---
    def control(**changes: str) -> list[str]:
        return _with(DEFAULTS["時間制御(オブジェクト)"], **changes)

    mover = [HEADER, "#frames=0,59"]
    found.append(
        Probe(
            "tc01_still",
            (
                [control(対象レイヤー数="1")],
                [
                    mover,
                    square(100),
                    _with(draw(), X="-600.00,600.00,直線移動,0"),
                ],
            ),
            MOVING,
        )
    )
    return tuple(found)


def rest_probes(folder: Path) -> tuple[Probe, ...]:
    """#652 で数えて残した項目を 1 つずつ既定から動かす（風景・周辺ボケ光量・パーティクル出力）"""
    checker = (folder / "checker.png").resolve()
    tile = (folder / "tile.png").resolve()
    found: list[Probe] = []

    def add(name: str, *layers: list[list[str]], length: int = STILL) -> None:
        found.append(Probe(name, layers, length))

    # --- 雲と水面の 位置補正 ---
    for name, head, still in (
        ("雲", "xcl", {"速度": "0.0", "変化速度": "0.0"}),
        ("水面", "xwt", {"速度": "0.0", "波紋速度": "0"}),
    ):
        for value in (0, 50, 100):
            add(f"{head}_pos{value}", [generator(name, 位置補正=str(value), **still), draw()])
    # --- 雪と雨の 形状 と 単一オブジェクト化 ---
    few = {"個数": "150.0", "サイズ": "60.0", "速度": "0.0", "ゆらぎ幅": "0.0", "奥行き": "2.0"}
    for index, shape in enumerate(("円", "四角形", "三角形", "六角形", "星型")):
        add(f"xsn_shape{index}", [generator("雪", 形状=shape, **few), draw()])
    line = {"個数": "150.0", "速度": "0.0", "方向": "0.0", "拡散": "0.0"}
    for name, head, values in (("雪", "xsn", few), ("雨", "xrn", line)):
        for single_one in ("0", "1"):
            snow = generator(name, 単一オブジェクト化=single_one, **values)
            add(f"{head}_single{single_one}", [snow, draw()])
            add(f"{head}_single{single_one}_zoom", [snow, draw(x=300.0, zoom=50.0)])
            add(f"{head}_single{single_one}_blur", [snow, DEFAULTS["ぼかし"], draw()])
    # --- レンズフレア 1 つの部品だけを光らせる ---
    quiet = {"点滅": "0.00", "光芒変化速度": "0.0"}
    rays = {**quiet, "虹輪強さ": "0.00", "光輪強さ": "0.00"}
    ring = {**quiet, "光芒強さ": "0.00", "光輪強さ": "0.00", "虹輪強さ": "1.00"}
    halo = {**quiet, "光芒強さ": "0.00", "虹輪強さ": "0.00", "光輪強さ": "1.00"}
    for name, part, changes in (
        ("xlf_rays_base", rays, {}),
        ("xlf_rays_scale0", rays, {"光芒拡大率": "0.0"}),
        ("xlf_rays_scale1", rays, {"光芒拡大率": "1.0"}),
        ("xlf_rays_scale2", rays, {"光芒拡大率": "2.0"}),
        ("xlf_rays_scale4", rays, {"光芒拡大率": "4.0"}),
        ("xlf_ring_base", ring, {}),
        ("xlf_ring_open0", ring, {"虹輪開閉率": "0.0"}),
        ("xlf_ring_open05", ring, {"虹輪開閉率": "0.5"}),
        ("xlf_ring_open2", ring, {"虹輪開閉率": "2.0"}),
        ("xlf_ring_open4", ring, {"虹輪開閉率": "4.0"}),
        ("xlf_ring_two", ring, {"虹輪数": "2"}),
        ("xlf_ring_four", ring, {"虹輪数": "4"}),
        ("xlf_halo_base", halo, {}),
        ("xlf_halo_square", halo, {"形状": "四角形", "形状角度": "0.00"}),
        ("xlf_halo_square30", halo, {"形状": "四角形", "形状角度": "30.00"}),
        ("xlf_halo_six", halo, {"形状": "六角形"}),
        ("xlf_halo_tri", halo, {"形状": "三角形", "形状角度": "0.00"}),
        ("xlf_halo_star", halo, {"形状": "星型", "形状角度": "0.00"}),
        ("xlf_halo_screen", halo, {"光輪ｽｸﾘｰﾝ合成": "1"}),
    ):
        add(name, [generator("レンズフレア", **{**part, **changes}), draw()])
    for on in ("0", "1"):
        lens = generator("レンズフレア", **{**halo, "光輪ｽｸﾘｰﾝ合成": on})
        add(f"xlf_screen{on}_over", [image(checker), draw()], [lens, draw()])
    # --- 周辺ボケ光量 の 光の強さ ぼけを大きくして明るい所の広がりを見る ---
    for power in ("0.0", "8.0", "30.0", "60.0"):
        bokeh = generator(
            "周辺ボケ光量", ボケ="400.0", 光量="0.0", 半径="50.0", 境界="50.0", 光の強さ=power
        )
        add(f"xvg_power{power[:-2]}", [image(checker), draw()], [bokeh, draw()])

    # --- パーティクル出力 1 つずつ動かす 粒を 1 列に並べて、生まれた後の動きを読む ---
    def particles(**changes: str) -> list[str]:
        line_up = {"拡散角度": "0.00", "出力頻度": "10.0"}
        return _with(DEFAULTS["パーティクル出力"], **{**line_up, **changes})

    slide = {"X": "-600.00,600.00,直線移動,0"}
    random_place = "移動範囲の座標からランダムに出力"
    follow = "出力方向の基準を移動方向にする"
    turn = "回転角の基準を移動方向にする"
    for name, changes in (
        ("base", {}),
        ("accel", {"加速度": "400.0"}),
        ("brake", {"加速度": "-600.0"}),
        ("alpha", {"透過率": "50.00"}),
        ("fade", {"透過速度": "80.00"}),
        ("fade_life", {"透過速度": "80.00", "生存時間": "0.5"}),
        ("grow", {"拡大速度": "100.000"}),
        ("shrink", {"拡大速度": "-80.000"}),
        ("angle", {"回転角": "30.00"}),
        ("spin", {"回転速度": "90.00"}),
        ("spin_angle", {"回転速度": "90.00", "回転角": "20.00"}),
        ("end", {"生存時間": "0.5", "出力終了調整": "0.3"}),
        ("end_only", {"出力終了調整": "0.5"}),
        ("z", {"Z": "500.00"}),
        ("z_moves", {"Z": "0.00,1000.00,直線移動,0"}),
        ("x_moves", slide),
        ("x_random", {**slide, random_place: "1", "出力頻度": "60.0", "出力速度": "0.0"}),
        ("x_follow", {**slide, follow: "1"}),
        ("x_turn", {**slide, turn: "1"}),
        ("diagonal_follow", {**slide, "Y": "-300.00,300.00,直線移動,0", follow: "1"}),
        ("diagonal_turn", {**slide, "Y": "-300.00,300.00,直線移動,0", turn: "1"}),
        ("turn_still", {"出力方向": "30.00", turn: "1"}),
        ("random3d", {"3Dランダム回転": "1", "出力速度": "900.0"}),
        ("speed_moves", {"出力速度": "100.0,800.0,直線移動,0"}),
        ("way_moves", {"出力方向": "0.00,180.00,直線移動,0"}),
        ("zoom_moves", {"拡大率": "50.000,200.000,直線移動,0"}),
        ("alpha_moves", {"透過率": "0.00,100.00,直線移動,0"}),
        ("gravity", {"重力": "400.00", "出力方向": "90.00"}),
        ("gravity_moves", {"重力": "0.00,800.00,直線移動,0", "出力方向": "90.00"}),
        ("accel_moves", {"加速度": "0.0,800.0,直線移動,0"}),
        ("life_moves", {"生存時間": "0.2,1.0,直線移動,0"}),
        ("rate_moves", {"出力頻度": "5.0,40.0,直線移動,0"}),
        ("angle_moves", {"回転角": "0.00,180.00,直線移動,0"}),
        ("spin_moves", {"回転速度": "0.00,360.00,直線移動,0"}),
    ):
        add(f"xpt_{name}", [square(40), particles(**changes)], length=MOVING)
    slow = {"出力速度": "100.0", "出力頻度": "10.0"}
    add("xpt_order", [image(tile), particles(**slow)], length=MOVING)
    for index, mode in enumerate(("通常", "加算", "乗算", "スクリーン")):
        # 下に灰の板を敷き、粒どうしの重なりと下の絵との重なりを分けて見る
        add(
            f"xpt_blend{index}",
            [square(500, "404040"), draw()],
            [square(120, "808080"), particles(**slow, 合成モード=mode)],
            length=MOVING,
        )
    return tuple(found)


def dots_png(width: int = 1920, height: int = 1080) -> bytes:
    """暗い灰の上に離れた白い点 ぼけの広がりと、明るい所の残り方を 1 つの点の形で読む"""
    pixels = np.full((height, width, 3), 40, np.uint8)
    for y in range(60, height, 120):
        for x in range(60, width, 120):
            pixels[y - 4 : y + 4, x - 4 : x + 4] = 255
    return base._png(width, height, b"".join(b"\x00" + row.tobytes() for row in pixels))


def second_rest_probes(folder: Path) -> tuple[Probe, ...]:
    """1 回目の測りで決めきれなかった所 粒を 1 つずつ離して置き、向きと時刻を読む"""
    dots = (folder / "dots.png").resolve()
    found: list[Probe] = []

    def add(name: str, *layers: list[list[str]], length: int = STILL) -> None:
        found.append(Probe(name, layers, length))

    def particles(**changes: str) -> list[str]:
        line_up = {"拡散角度": "0.00", "出力頻度": "10.0"}
        return _with(DEFAULTS["パーティクル出力"], **{**line_up, **changes})

    def triangle(size: int) -> list[str]:
        return _with(square(size), 図形の種類="三角形")

    # 放つ所を横へ動かし、速さ 0 で置いて行く 粒が重ならないので 1 つずつ読める
    laid = {"X": "-700.00,700.00,直線移動,0", "出力速度": "0.0"}
    rise = {"X": "-600.00,600.00,直線移動,0", "Y": "300.00,-300.00,直線移動,0"}
    turn = "回転角の基準を移動方向にする"
    follow = "出力方向の基準を移動方向にする"
    random_place = "移動範囲の座標からランダムに出力"
    for name, shape, length, changes in (
        ("tri", triangle(80), MOVING, {**laid}),
        ("tri_angle", triangle(80), MOVING, {**laid, "回転角": "30.00"}),
        ("tri_turn", triangle(80), MOVING, {**laid, turn: "1"}),
        (
            "tri_turn_back",
            triangle(80),
            MOVING,
            {**laid, "X": "700.00,-700.00,直線移動,0", turn: "1"},
        ),
        ("tri_turn_rise", triangle(80), MOVING, {**laid, **rise, turn: "1", "回転角": "20.00"}),
        ("tri_angle_moves", triangle(80), MOVING, {**laid, "回転角": "0.00,180.00,直線移動,0"}),
        ("tri_spin_moves", triangle(80), MOVING, {**laid, "回転速度": "0.00,360.00,直線移動,0"}),
        ("fade_moves", square(40), MOVING, {**laid, "透過速度": "0.00,100.00,直線移動,0"}),
        ("grow_moves", square(40), MOVING, {**laid, "拡大速度": "0.000,200.000,直線移動,0"}),
        ("zoom_grow", square(40), MOVING, {**laid, "拡大率": "50.000", "拡大速度": "100.000"}),
        ("alpha_fade", square(40), MOVING, {**laid, "透過率": "50.00", "透過速度": "50.00"}),
        ("random3d", square(28), 120, {**laid, "出力頻度": "20.0", "3Dランダム回転": "1"}),
        (
            "random3d_spin",
            square(80),
            MOVING,
            {**laid, "3Dランダム回転": "1", "回転速度": "180.00"},
        ),
        ("brake", square(20), 120, {"加速度": "-400.0", "X": "-700.00,700.00,直線移動,0"}),
        ("rate_moves", square(8), MOVING, {"出力頻度": "5.0,40.0,直線移動,0"}),
        ("rate_drop", square(8), MOVING, {"出力頻度": "40.0,0.0,直線移動,0"}),
        (
            "return",
            square(20),
            120,
            {**laid, "出力方向": "180.00", "出力速度": "1600.0", "重力": "1600.00"},
        ),
        (
            "all_forces",
            square(20),
            MOVING,
            {"出力方向": "90.00", "加速度": "400.0", "重力": "400.00"},
        ),
        ("spread", square(8), 120, {"拡散角度": "60.00", "出力頻度": "60.0"}),
        ("random_xy", square(8), MOVING, {**laid, **rise, random_place: "1", "出力頻度": "60.0"}),
        ("follow_45", square(20), MOVING, {**rise, follow: "1", "出力方向": "45.00"}),
        ("z_zoom", square(40), MOVING, {**laid, "Z": "-500.00", "Y": "200.00"}),
    ):
        add(f"ypt_{name}", [shape, particles(**changes)], length=length)
    # 前の半分だけ動いて止まる 止まった間の向きの基準を見る
    stops = {"X": "-300.00,300.00,300.00,直線移動,0", follow: "1", "出力速度": "300.0"}
    add(
        "ypt_follow_stops",
        [[HEADER, "#frames=0,30,59"], square(20), particles(**stops)],
        length=MOVING,
    )

    # --- 雪と雨の 単一オブジェクト化 描画の拡大と回転が粒ごとか、全体か ---
    snow = {"個数": "60.0", "サイズ": "80.0", "速度": "0.0", "ゆらぎ幅": "0.0", "奥行き": "1.0"}
    rain = {"個数": "60.0", "方向": "0.0", "拡散": "0.0", "奥行き": "0.0", "速度": "2.0"}
    for name, head, values in (
        ("雪", "ysn", {**snow, "形状": "四角形"}),
        ("雨", "yrn", rain),
    ):
        for single_one in ("0", "1"):
            block = generator(name, 単一オブジェクト化=single_one, **values)
            turned = _with(draw(), Z軸回転="30.00")
            add(f"{head}_single{single_one}", [block, draw()])
            add(f"{head}_single{single_one}_zoom", [block, draw(zoom=50.0)])
            add(f"{head}_single{single_one}_turn", [block, turned])
    # --- レンズフレアの残り ---
    quiet = {"点滅": "0.00", "光芒変化速度": "0.0", "光芒強さ": "0.00"}
    ring = {**quiet, "光輪強さ": "0.00", "虹輪強さ": "1.00"}
    for name, changes in (
        ("ylf_ring_open1", {"虹輪開閉率": "1.0"}),
        ("ylf_ring_open15", {"虹輪開閉率": "1.5"}),
        ("ylf_ring_open3", {"虹輪開閉率": "3.0"}),
        ("ylf_ring_three", {"虹輪数": "3"}),
        ("ylf_ring_eight", {"虹輪数": "8"}),
        ("ylf_glow", {"虹輪強さ": "0.00"}),
        ("ylf_glow_scale15", {"虹輪強さ": "0.00", "光芒拡大率": "1.5"}),
        ("ylf_glow_scale3", {"虹輪強さ": "0.00", "光芒拡大率": "3.0"}),
    ):
        add(name, [generator("レンズフレア", **{**ring, **changes}), draw()])
    # --- 周辺ボケ光量 の 光の強さ 暗くせず（光量 100）、点のぼけだけを見る ---
    for blur in ("60.0", "300.0"):
        for power in ("0.0", "8.0", "30.0", "60.0"):
            bokeh = generator(
                "周辺ボケ光量", ボケ=blur, 光量="100.0", 半径="50.0", 境界="50.0", 光の強さ=power
            )
            add(f"yvg_{blur[:-2]}_{power[:-2]}", [image(dots), draw()], [bokeh, draw()])
    return tuple(found)


def third_rest_probes() -> tuple[Probe, ...]:
    """3D の回転速度と、重なった粒の合成モード・端数の時刻に生まれた粒"""
    found: list[Probe] = []
    laid = {
        "X": "-700.00,700.00,直線移動,0",
        "出力速度": "0.0",
        "拡散角度": "0.00",
        "出力頻度": "10.0",
    }
    triangle = _with(square(80), 図形の種類="三角形")
    turning = {**laid, "3Dランダム回転": "1", "出力頻度": "20.0"}
    for name, shape, length, changes in (
        ("spin10", square(28), 120, {**turning, "回転速度": "10.00"}),
        ("spin45", square(28), 120, {**turning, "回転速度": "45.00"}),
        ("spin90", square(28), 120, {**turning, "回転速度": "90.00"}),
        ("spin_angle", square(28), 120, {**turning, "回転角": "30.00"}),
        ("fraction", square(20), 120, {**laid, "出力頻度": "7.0", "出力速度": "200.0"}),
        ("fade_back", square(40), MOVING, {**laid, "透過率": "80.00", "透過速度": "-200.00"}),
        ("shrink", triangle, MOVING, {**laid, "拡大速度": "-200.000"}),
    ):
        block = _with(DEFAULTS["パーティクル出力"], **changes)
        found.append(Probe(f"zpt_{name}", ([shape, block],), length))
    # 半分透けた粒を重ね、粒どうしと下の板への重なりを合成モードごとに読む
    slow = {"出力速度": "100.0", "出力頻度": "10.0", "拡散角度": "0.00", "透過率": "40.00"}
    modes = ("通常", "加算", "減算", "乗算", "スクリーン", "オーバーレイ", "比較(明)", "比較(暗)")
    for index, mode in enumerate((*modes, "輝度", "色差", "陰影", "明暗", "差分")):
        block = _with(DEFAULTS["パーティクル出力"], **slow, 合成モード=mode)
        layers = ([square(500, "406080"), draw()], [square(120, "a08040"), block])
        found.append(Probe(f"zpt_mode{index}", layers, 30))
    return tuple(found)


def faded_light_probes() -> tuple[Probe, ...]:
    """透明度を付けたフレアとレンズフレア 光の量をそのまま割らない所を、部品ごとに離して読む"""
    found: list[Probe] = []

    def add(name: str, *layers: list[list[str]]) -> None:
        found.append(Probe(f"fad_{name}", layers, STILL))

    # 光を 2 枚重ねる 何も無い所の 2 枚目は不透明度で止まり、黒を先に敷いた時より暗い
    black = [_with(square(1080, "000000"), 縦横比="0.00"), draw()]
    for kind, name in (("flare", "フレア"), ("lens", "レンズフレア")):
        still = {"点滅": "0.00"} | ({"光芒変化速度": "0.0"} if kind == "lens" else {})
        light = [generator(name, **still), draw()]
        add(f"twice_{kind}_bare", light, light)
        add(f"twice_{kind}_black", black, light, light)

    none = {"点滅": "0.00", "光芒変化速度": "0.0", "光芒強さ": "0.00"}
    none |= {"虹輪強さ": "0.00", "光輪強さ": "0.00"}
    empty = {**none, "光芒拡大率": "0.0"}
    # 色の分かっている平らな四角 20 個 明るさと透明度だけの関係がそのまま読める
    box = {**empty, "光輪強さ": "1.00", "光輪拡大率": "0.3", "形状": "四角形", "形状角度": "0.00"}
    lens = {
        "lens": {"点滅": "0.00", "光芒変化速度": "0.0"},
        "box": box,
        "weak": {**box, "光輪強さ": "0.50"},
        "ring": {**empty, "虹輪強さ": "1.00", "虹輪開閉率": "1.5"},
        "core": none,
        "rays": {**none, "光芒強さ": "0.50"},
    }
    still = {"点滅": "0.00", "光芒変化速度": "0.0"}
    flare = {
        "flare": still,
        "round": {**still, "光芒強さ": "0.00", "水平光芒": "0.0"},
        "streak": {**still, "光芒強さ": "0.00"},
    }
    parts = {name: generator("レンズフレア", **values) for name, values in lens.items()}
    parts |= {name: generator("フレア", **values) for name, values in flare.items()}
    for faded in ("0.00", "10.00", "25.00", "50.00", "75.00", "90.00"):
        for name, block in parts.items():
            add(f"{name}_{faded[:-3]}", [block, _with(draw(), 透明度=faded)])
    # 芯だけが曲線で減る 曲線を細かく読むため、芯を大きくして透明度を 5 ずつ動かす
    wide = generator("レンズフレア", **{**none, "サイズ": "900.0"})
    wide_flare = generator("フレア", **{**flare["round"], "サイズ": "900.0", "光芒色": "ffffff"})
    for name, block in (("wide", wide), ("wideflare", wide_flare)):
        for percent in range(0, 80, 5):
            add(f"{name}_{percent}", [block, _with(draw(), 透明度=f"{percent}.00")])
    # 下の絵と、透明度の掛け方 どれも同じ形に減るかを見る
    plate = [_with(square(1080, "808080"), 縦横比="0.00"), draw()]
    for name in ("box", "lens"):
        block = parts[name]
        half = _with(draw(), 透明度="50.00")
        add(f"{name}_plate", plate, [block, half])
        add(f"{name}_plate_add", plate, [block, _with(half, 合成モード="加算")])
        add(f"{name}_add", [block, _with(half, 合成モード="加算")])
    # 筋の減り方 サイズを変えると筋の長さと太さも変わるので、サイズは既定のままにする
    line = {**flare["streak"], "光芒色": "ffffff"}
    for percent in range(0, 60, 5):
        block = _with(draw(), 透明度=f"{percent}.00")
        add(f"line_{percent}", [generator("フレア", **line), block])
    for size in ("100.0", "600.0"):
        add(f"line_size{size[:-2]}", [generator("フレア", **{**line, "サイズ": size}), draw()])
    # 後ろのフィルタ・台本・グループ制御・部分フィルタ・置き方が光に効くか
    # 光に効かない物があるので、ふつうの四角を対にして書き方が正しい事も確かめる
    bright = [_with(square(1080, "606060"), 縦横比="0.00"), draw()]
    shown = {"square": square(300), "lens": parts["lens"], "flare": parts["flare"]}
    clear = filter_block("透明度", 透明度="50.00")
    pieces = {
        "none": [],
        "clear": [clear],
        "fade": [filter_block("フェード", イン="0.20", アウト="0.00")],
        "zoom": [filter_block("拡大率", 拡大率="50.000")],
        "blur": [filter_block("ぼかし", 範囲="60", 縦横比="0.00")],
        "mono": [DEFAULTS["単色化"]],
        "clip": [filter_block("クリッピング", 上="500", 下="0", 左="0", 右="0")],
        "shake": [filter_block("震える", 振幅="200.0", 角度="40.0", 間隔="0.0")],
    }
    more = {**base.FIFTH_DEFAULTS, **base.SIXTH_DEFAULTS}
    others = (
        *("縁取り", "グロー", "発光", "色ずれ", "極座標変換", "ノイズ", "振動", "砕け散る"),
        *("オフスクリーン描画", "簡易変形", "マスク", "モーションブラー", "点滅"),
    )
    pieces |= {f"more{index:02d}": [more[key]] for index, key in enumerate(others)}
    pieces["shadow"] = [filter_block("ドロップシャドウ", X="40", Y="40", 濃さ="100.0", 拡散="0")]
    pieces["invert"] = [_with(more["反転"], 上下反転="1", 輝度反転="1")]
    pieces["split"] = [filter_block("オブジェクト分割", 横分割数="4", 縦分割数="4")]
    placing = {
        "half": _with(draw(), 透明度="50.00"),
        "moved": _with(draw(), X="300.00"),
        "small": _with(draw(), 拡大率="50.000"),
        "turned": _with(draw(), Z軸回転="30.00"),
    }
    groups = {
        "clear": [generator("グループ制御"), clear],
        "mono": [generator("グループ制御"), DEFAULTS["単色化"]],
        "motion": [generator("グループ制御"), more["モーションブラー"]],
        "moved": [generator("グループ制御", X="300.00")],
        "small": [generator("グループ制御", 拡大率="50.000")],
        "turned": [generator("グループ制御", Z軸回転="30.00")],
    }
    for name, block in shown.items():
        for key, filters in pieces.items():
            add(f"by_{key}_{name}", bright, [block, *filters, draw()])
        for key, placed in placing.items():
            add(f"by_draw_{key}_{name}", bright, [block, placed])
        for key, group in groups.items():
            add(f"by_group_{key}_{name}", bright, group, [block, draw()])
        area = _with(DEFAULTS["部分フィルタ"], サイズ="400")
        add(f"by_area_{name}", bright, [block, draw()], [area, DEFAULTS["単色化"]])
    return tuple(found)


def fourth_rest_probes(folder: Path) -> tuple[Probe, ...]:
    """レンズフレアの虹輪と光輪を光芒なしで離して読む 下の絵への重ね方と、止まる道筋の粒も見る"""
    dots = (folder / "dots.png").resolve()
    found: list[Probe] = []

    def add(name: str, *layers: list[list[str]], length: int = STILL) -> None:
        found.append(Probe(name, layers, length))

    # 光芒拡大率 0 で芯が消えるので、輪だけが黒の上に残る
    alone = {"点滅": "0.00", "光芒変化速度": "0.0", "光芒強さ": "0.00", "光芒拡大率": "0.0"}
    halo = {**alone, "虹輪強さ": "0.00", "光輪強さ": "1.00"}
    small = {**halo, "光輪拡大率": "0.3"}
    boxes = {"形状": "四角形", "形状角度": "0.00"}
    ring = {**alone, "光輪強さ": "0.00", "虹輪強さ": "1.00", "虹輪開閉率": "1.5"}
    for name, changes in (
        ("wlf_box_small", {**small, **boxes}),
        ("wlf_circle_small", small),
        ("wlf_circle", halo),
        ("wlf_box_near", {**small, **boxes, "方向X": "175.0", "方向Y": "150.0"}),
        ("wlf_box_flat", {**small, **boxes, "方向X": "600.0", "方向Y": "0.0"}),
        ("wlf_box_size", {**small, **boxes, "サイズ": "460.0"}),
        ("wlf_box_weak", {**small, **boxes, "光輪強さ": "0.15"}),
        ("wlf_box_color", {**small, **boxes, "光芒色": "ff8000"}),
        ("wlf_ring", ring),
        ("wlf_ring_still", {**ring, "方向X": "0.0", "方向Y": "0.0"}),
        ("wlf_ring_far", {**ring, "方向X": "600.0", "方向Y": "0.0"}),
        ("wlf_ring_size", {**ring, "サイズ": "400.0"}),
        ("wlf_ring_scale", {**ring, "虹輪拡大率": "2.0"}),
        ("wlf_ring_weak", {**ring, "虹輪強さ": "0.60"}),
        ("wlf_ring_color", {**ring, "光芒色": "ff8000"}),
    ):
        add(name, [generator("レンズフレア", **changes), draw()])
    # 灰の板に重ねて、足すのか上に載せるのかを分ける
    gray = [_with(square(1080, "808080"), 縦横比="0.00"), draw()]
    for on in ("0", "1"):
        lens = generator("レンズフレア", **{**halo, "光輪ｽｸﾘｰﾝ合成": on})
        add(f"wlf_gray{on}", gray, [lens, draw()])
    few = {"個数": "150.0", "サイズ": "60.0", "速度": "0.0", "ゆらぎ幅": "0.0", "奥行き": "2.0"}
    for name, head, values in (
        ("レンズフレア", "wlf", {}),
        ("フレア", "wfl", {"点滅": "0.00"}),
        ("雪", "wsn", few),
        ("雲", "wcl", {}),
        ("水面", "wwt", {}),
    ):
        block = generator(name, **values)
        add(f"{head}_black", [block, draw()])
        add(f"{head}_gray", gray, [block, draw()])
    # 明るい板の上で、足した光がどこで白に止まるか 半分透けた光と、合成モードを選んだ物も見る
    for level in ("404040", "c0c0c0", "e6e6e6"):
        plate = [_with(square(1080, level), 縦横比="0.00"), draw()]
        for name, head, values in (
            ("レンズフレア", "blf", {"点滅": "0.00", "光芒変化速度": "0.0"}),
            ("フレア", "bfl", {"点滅": "0.00"}),
        ):
            block = generator(name, **values)
            add(f"{head}_{level}", plate, [block, draw()])
            add(f"{head}_{level}_half", plate, [block, _with(draw(), 透明度="50.00")])
            add(f"{head}_{level}_add", plate, [block, _with(draw(), 合成モード="加算")])
    add("blf_black", [generator("レンズフレア", 点滅="0.00", 光芒変化速度="0.0"), draw()])
    add("bfl_black", [generator("フレア", 点滅="0.00"), draw()])
    for blur, power in (("60.0", "100.0"), ("60.0", "15.0"), ("150.0", "30.0"), ("150.0", "0.0")):
        bokeh = generator(
            "周辺ボケ光量", ボケ=blur, 光量="100.0", 半径="50.0", 境界="50.0", 光の強さ=power
        )
        add(f"wvg_{blur[:-2]}_{power[:-2]}", [image(dots), draw()], [bokeh, draw()])
    # 前の半分だけ動いて止まる道筋（中間点を真ん中に打つ）
    header = [HEADER, "#frames=0,60,119"]
    laid = {"出力速度": "0.0", "拡散角度": "0.00"}
    stops = {**laid, "X": "-600.00,600.00,600.00,直線移動,0"}
    waits = {**laid, "X": "-600.00,-600.00,600.00,直線移動,0", "出力頻度": "60.0"}
    slowly = {**laid, "X": "-600.00,-300.00,600.00,直線移動,0", "出力頻度": "60.0"}
    headed = "回転角の基準を移動方向にする"
    anywhere = "移動範囲の座標からランダムに出力"
    triangle = _with(square(80), 図形の種類="三角形")
    for name, shape, changes in (
        ("turn_stops", triangle, {**stops, headed: "1", "出力頻度": "10.0"}),
        ("random_waits", square(2), {**waits, anywhere: "1"}),
        ("random_slowly", square(2), {**slowly, anywhere: "1"}),
    ):
        block = _with(DEFAULTS["パーティクル出力"], **changes)
        add(f"wpt_{name}", [header, shape, block], length=120)
    return tuple(found)


def spin_probes() -> tuple[Probe, ...]:
    """回転速度 が 1 秒に何度か 三角形で向きを読む 出力頻度を変えて、頻度に比例するかも見る

    四角は 90 度で元に戻るので、10 倍の速さで回っていても見分けられなかった
    """
    laid = {"X": "-700.00,700.00,直線移動,0", "出力速度": "0.0", "拡散角度": "0.00"}
    triangle = _with(square(80), 図形の種類="三角形")
    found: list[Probe] = []
    for name, changes in (
        ("rate10", {"回転速度": "12.00", "出力頻度": "10.0"}),
        ("rate5", {"回転速度": "12.00", "出力頻度": "5.0"}),
        ("rate15", {"回転速度": "12.00", "出力頻度": "15.0"}),
        ("back", {"回転速度": "-12.00", "出力頻度": "10.0", "回転角": "20.00"}),
        ("one", {"回転速度": "1.00", "出力頻度": "10.0"}),
        ("three", {"回転速度": "3.00", "出力頻度": "10.0"}),
        ("slow", {"回転速度": "0.00,4.00,直線移動,0", "出力頻度": "10.0"}),
        ("tumble_slow", {"回転速度": "2.00", "出力頻度": "10.0", "3Dランダム回転": "1"}),
        # 範囲（±10 回転）の外の値 両端を範囲へ収めてから動かしている
        ("down", {"回転速度": "360.00,0.00,直線移動,0", "出力頻度": "10.0"}),
        ("half", {"回転速度": "100.00,50.00,直線移動,0", "出力頻度": "10.0"}),
        ("across", {"回転速度": "-90.00,45.00,直線移動,0", "出力頻度": "10.0"}),
        ("tumble5", {"回転速度": "12.00", "出力頻度": "5.0", "3Dランダム回転": "1"}),
        ("tumble15", {"回転速度": "12.00", "出力頻度": "15.0", "3Dランダム回転": "1"}),
    ):
        block = _with(DEFAULTS["パーティクル出力"], **{**laid, **changes})
        shape = square(80) if name.startswith("tumble") else triangle
        found.append(Probe(f"vpt_{name}", ([shape, block],), 120))
    return tuple(found)


def bokeh_probes(folder: Path) -> tuple[Probe, ...]:
    """周辺ボケ光量 のぼけの広がりと、ぼかした絵と元の絵の混ざり方 点と市松で読む"""
    pictures = {"dots": dots_png(), "chk": checker_png()}
    found: list[Probe] = []
    for kind, blur, light, radius, boundary, power in (
        ("dots", 30, 100, 50, 50, 30),
        ("dots", 100, 100, 50, 50, 30),
        ("dots", 200, 100, 50, 50, 30),
        ("dots", 400, 100, 50, 50, 30),
        ("dots", 150, 0, 50, 50, 30),
        ("dots", 150, 50, 50, 50, 30),
        ("dots", 150, 100, 50, 50, 5),
        ("dots", 150, 100, 0, 200, 0),
        ("dots", 150, 100, 0, 0, 0),
        ("dots", 150, 100, 20, 200, 0),
        ("dots", 150, 100, 100, 100, 0),
        ("chk", 60, 100, 50, 50, 0),
        ("chk", 60, 0, 50, 50, 0),
        ("chk", 150, 100, 50, 50, 0),
        ("chk", 150, 100, 50, 50, 30),
        ("chk", 400, 100, 50, 50, 0),
        ("chk", 150, 100, 0, 0, 60),
    ):
        path = folder / f"{kind}.png"
        path.write_bytes(pictures[kind])
        bokeh = generator(
            "周辺ボケ光量",
            ボケ=f"{blur}.0",
            光量=f"{light}.0",
            半径=f"{radius}.0",
            境界=f"{boundary}.0",
            光の強さ=f"{power}.0",
        )
        name = f"uvg_{kind}_{blur}_{light}_{radius}_{boundary}_{power}"
        found.append(Probe(name, ([image(path), draw()], [bokeh, draw()]), 4))
    return tuple(found)


def dimming_probes(folder: Path) -> tuple[Probe, ...]:
    """周辺ボケ光量 の暗くなり方・範囲の形・色のずれ 半径 0 境界 0 は画面の全部が周辺"""
    pictures = {"dots": dots_png(), "chk": checker_png(), "flat": flat_png()}
    whole = {"半径": "0.0", "境界": "0.0", "光の強さ": "0.0"}
    wide = {"縦横比補正": "1"}
    found: list[Probe] = []
    for name, kind, changes in (
        *(
            (f"light{light}_{kind}", kind, {**whole, "ボケ": "0.0", "光量": f"{light}.0"})
            for light in (0, 20, 50, 70, 80, 90, 95)
            for kind in ("dots", "chk")
        ),
        *(
            (f"shift{shift}", "dots", {**whole, "光量": "100.0", "ボケ": blur, "色ずれ量": shift})
            for shift, blur in (
                ("50.0", "0.0"),
                ("100.0", "0.0"),
                ("100.0", "60.0"),
                ("50.0", "60.0"),
                ("100.0", "150.0"),
            )
        ),
        ("hard", "flat", {"光量": "0.0", "半径": "80.0", "境界": "0.0"}),
        ("hard_wide", "flat", {"光量": "0.0", "半径": "80.0", "境界": "0.0", **wide}),
        ("soft_wide", "flat", {"光量": "0.0", "半径": "50.0", "境界": "50.0", **wide}),
        ("broad", "flat", {"光量": "0.0", "半径": "150.0", "境界": "200.0"}),
        ("soft_wider", "flat", {"光量": "0.0", "半径": "50.0", "境界": "200.0", **wide}),
        ("soft_edge", "flat", {"光量": "0.0", "半径": "50.0", "境界": "100.0"}),
    ):
        path = folder / f"{kind}.png"
        path.write_bytes(pictures[kind])
        blur = "" if "ボケ" not in changes else f"_{changes['ボケ'][:-2]}"
        bokeh = generator("周辺ボケ光量", **changes)
        found.append(Probe(f"svg_{name}{blur}", ([image(path), draw()], [bokeh, draw()]), 4))
    return tuple(found)


def crossing_probes(
    placed: list[list[str]],
    blend: Callable[..., list[str]],
    group: Callable[..., list[str]],
    white: list[list[str]],
    red: list[list[str]],
    off: list[str],
    camera: list[str],
) -> tuple[tuple[str, tuple[list[Any], ...]], ...]:
    """画像合成の受け持つ範囲の端がグループ制御をまたぐ並びと、合成とグループとカメラの入れ子"""

    def reach(layers: int) -> list[list[str]]:
        return [blend(対象レイヤー数=str(layers)), *placed[1:]]

    right, up = group(X="100.00"), group(Y="100.00")
    near = group(X="100.00", 対象レイヤー数="1")
    green = [square(100, "00ff00"), draw(y=-200.0)]
    return (
        ("gxu01_blend1_a_b", (reach(1), [right], [up], white)),
        ("gxu02_blend2_a_b", (reach(2), [right], [up], white)),
        ("gxu03_blend3_a_b", (reach(3), [right], [up], white)),
        ("gxu04_blend1_b_a", (reach(1), [up], [right], white)),
        ("gxu05_blend2_b_a", (reach(2), [up], [right], white)),
        ("gxu06_blend3_b_a", (reach(3), [up], [right], white)),
        # 外のグループが内のグループにしか届かない時 範囲の外の物へ外の動きが伝わるか
        ("gxu07_blend2_near_b", (reach(2), [near], [up], white)),
        ("gxu08_blend2_a_off_b", (reach(2), [right], [off, up], white)),
        ("gxu09_blend2_off_a_b", (reach(2), [off, right], [up], white)),
        # 範囲の中と外に 1 つずつ
        ("gxu10_blend3_two", (reach(3), [right], [up], white, red)),
        ("gxu11_a_blend1_b", ([right], reach(1), [up], white)),
        ("gxu12_a_blend1", ([right], reach(1), white, red)),
        ("gxu13_a_off_blend", ([right], [off, *reach(0)], white, red)),
        ("gxu14_blend_blend", (reach(0), [right], reach(0), white)),
        ("gxu15_blend_blend1", (reach(0), reach(1), white, red)),
        ("gxu16_blend_off_blend", (reach(0), [right], [off, *reach(0)], white)),
        ("gxu17_blend1_blend", (reach(1), [right], reach(0), white)),
        ("gxu18_blend2_blend", (reach(2), [right], reach(0), white)),
        ("gxu19_camera_blend", ([camera], reach(0), [up], white)),
        ("gxu20_blend_camera", (reach(0), [camera], [up], white)),
        ("gxu21_group_camera", ([right], [camera], [up], white)),
        # 入れ子の合成 外の合成の届く先は、内の合成の届く先で決まるか
        ("gxu22_blend_off_blend1", (reach(0), [off, *reach(1)], white, red)),
        ("gxu23_blend_red_blend1", (reach(0), red, reach(1), white, green)),
        ("gxu24_blend_three", (reach(0), reach(1), reach(1), white, red)),
        ("gxu25_blend1_blend1", (reach(1), reach(1), white, red)),
        ("gxu26_blend2_camera", (reach(2), [camera], [up], white)),
        ("gxu27_blend1_camera", (reach(1), [camera], white)),
        ("gxu28_near_blend", ([near], reach(0), white, red)),
        ("gxu29_near_blend1", ([near], reach(1), white, red)),
        ("gxu30_blend_camera_only", (reach(0), [camera], white, red)),
    )


def excluded_probes(folder: Path) -> tuple[Probe, ...]:
    """グループの対象から外した物の描かれ方と、部分フィルタの ぼかし の落ち方（#595 の残り）

    外した物が 1 枚にまとめる 画像合成・カメラ・入れ子のグループでどう扱われるかと、範囲の外から
    中までの濃さの曲線（無地の板に 単色化 を掛けるので、緑の明るさがそのまま範囲の濃さになる）
    """
    found: list[Probe] = []
    off = [HEADER, "group.control=0"]
    white, red = [square(200), draw(x=-200.0)], [square(100, "ff0000"), draw(x=200.0)]

    def group(**changes: str) -> list[str]:
        return _with(DEFAULTS["グループ制御"], **changes)

    def blend(**changes: str) -> list[str]:
        return _with(DEFAULTS["画像合成(オブジェクト)"], **changes)

    camera = filter_block(
        "カメラ制御",
        X="300.00",
        Y="0.00",
        Z="-1024.00",
        Group="1",
        目標X="0.00",
        目標Y="0.00",
        目標Z="0.00",
        Group2="1",
        目標レイヤー="0",
        焦点レイヤー="0",
        傾き="0.00",
        深度ぼけ="0.00",
        視野角="0.00",
        対象レイヤー数="0",
    )
    outer = [group(X="300.00", 拡大率="50.000")]
    placed = [blend(), draw(x=200.0, zoom=50.0)]
    cover = [square(300, "0000ff"), draw()]
    for name, layers in (
        # 内のグループを外すと、その受け持つ物へ外の動きが届くか 受け持たない物はどうか
        ("gxt01_inner_off", (outer, [off, group(Y="100.00")], white, red)),
        (
            "gxt02_inner_off_short",
            (outer, [off, group(Y="100.00", 対象レイヤー数="1")], white, red),
        ),
        ("gxt03_item_off_inner", (outer, [group(Y="100.00")], [off, *white], red)),
        (
            "gxt04_filter",
            ([group(), DEFAULTS["単色化"]], [off, *white], [*white[:1], draw(x=300.0)]),
        ),
        # 1 枚にまとめる物から外すと、別に描かれるか 重なりの順はどうなるか
        ("gxt05_blend", (placed, [off, *white], red)),
        ("gxt06_blend_front", (placed, cover, [off, *white])),
        ("gxt07_blend_back", (placed, [off, *white], cover)),
        ("gxt08_blend_inner_off", (placed, [off, group(Y="100.00")], white)),
        ("gxt09_blend_in_group", (outer, [off, *placed], white)),
        # カメラは対象から外した物も撮るか
        ("gxt10_camera", ([camera], [off, *white], red)),
        ("gxt11_three_deep", (outer, [off, group(Y="100.00")], [group(Y="-300.00")], white)),
        # 画像合成 の中のグループ 外さない時・外した時・奥にもう 1 つある時
        ("gxt12_blend_inner", (placed, [group(Y="100.00")], white)),
        ("gxt13_blend_inner_pair", (placed, [off, group(Y="100.00")], white, red)),
        ("gxt14_blend_two_inner", (placed, [group(X="100.00")], [off, group(Y="100.00")], white)),
        ("gxt15_group_blend_inner", (outer, placed, [group(Y="100.00")], white)),
        ("gxt16_group_blend_off", (outer, placed, [off, group(Y="100.00")], white)),
        (
            "gxt17_blend_limited",
            (
                [blend(対象レイヤー数="1"), draw(x=200.0, zoom=50.0)],
                [off, group(Y="100.00")],
                white,
            ),
        ),
        ("gxt18_camera_inner_off", ([camera], [off, group(Y="100.00")], white)),
        *crossing_probes(placed, blend, group, white, red, off, camera),
    ):
        found.append(Probe(name, layers, STILL))

    flat = [image((folder / "flat.png").resolve()), draw()]
    box = {"マスクの種類": "四角形"}
    for name, changes in (
        ("pfb01_circle_0", {}),
        ("pfb02_circle_10", {"ぼかし": "10"}),
        ("pfb03_circle_50", {"ぼかし": "50"}),
        ("pfb04_circle_100", {"ぼかし": "100"}),
        ("pfb05_circle_200", {"ぼかし": "200"}),
        ("pfb06_circle_300", {"ぼかし": "300"}),
        ("pfb07_circle_small", {"サイズ": "60", "ぼかし": "50"}),
        ("pfb08_circle_wide", {"ぼかし": "100", "縦横比": "-50.00"}),
        ("pfb09_circle_tall", {"ぼかし": "100", "縦横比": "50.00"}),
        ("pfb10_circle_invert", {"ぼかし": "100", "マスクの反転": "1"}),
        ("pfb11_rect_0", box),
        ("pfb12_rect_10", {**box, "ぼかし": "10"}),
        ("pfb13_rect_50", {**box, "ぼかし": "50"}),
        ("pfb14_rect_100", {**box, "ぼかし": "100"}),
        ("pfb15_rect_200", {**box, "ぼかし": "200"}),
        ("pfb16_rect_300", {**box, "ぼかし": "300"}),
        ("pfb17_rect_tall", {**box, "ぼかし": "100", "縦横比": "50.00"}),
        ("pfb18_rect_turned", {**box, "ぼかし": "100", "縦横比": "-50.00", "回転": "30.00"}),
        ("pfb19_rect_invert", {**box, "ぼかし": "100", "マスクの反転": "1"}),
        ("pfb20_circle_big", {"サイズ": "800", "ぼかし": "60"}),
    ):
        region = _with(DEFAULTS["部分フィルタ"], **{"サイズ": "400", **changes})
        found.append(Probe(name, (flat, [region, DEFAULTS["単色化"]]), STILL))
    return tuple(found)


def chosen(found: tuple[Probe, ...], only: str, *, crashing: bool) -> tuple[Probe, ...]:
    if not crashing:
        found = tuple(probe for probe in found if not probe.name.startswith(CRASHING))
    heads = tuple(head.strip() for head in only.split(",") if head.strip())
    if not heads:
        return found
    return tuple(probe for probe in found if probe.name.startswith(heads))


def command_build(work: Path, only: str, *, crashing: bool) -> int:
    folder = work / "probes"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "checker.png").write_bytes(checker_png())
    (folder / "flat.png").write_bytes(flat_png())
    (folder / "tile.png").write_bytes(base.checker_png(100, 50))
    (folder / "dots.png").write_bytes(dots_png())
    every = probes(folder) + rest_probes(folder) + second_rest_probes(folder)
    every += (
        third_rest_probes()
        + fourth_rest_probes(folder)
        + faded_light_probes()
        + spin_probes()
        + bokeh_probes(folder)
        + dimming_probes(folder)
        + excluded_probes(folder)
    )
    picked = chosen(every, only, crashing=crashing)
    if not picked:
        for stale in ("compare.aup2", "manifest.json"):
            (work / stale).unlink(missing_ok=True)
        print(f"--only {only} に当たる見本がありません（時間制御は --crashing のときだけ）")
        return 1
    manifest = base.write_project(work, picked)
    print(f"{len(picked)} 本を並べた（{base.frame_count(manifest)} フレーム）")
    print(
        f"AviUtl2 で {work / 'compare.aup2'} を開き、{work / aviutl_compare.PNG_FOLDER} へ書き出す"
    )
    return 0


# --- 測る ---


def blobs(grey: np.ndarray, floor: float = 48.0) -> int:
    """明るい粒の数 まわりの 8 画素より明るい山（``floor`` 以上）を数える

    つながった所を数える道具（scipy）を足さずに済む形 粒の真ん中が平らな山になっても 1 つと
    数えるよう、左と上の同じ明るさの画素は山に数えない
    """
    padded = np.pad(grey, 1, mode="constant", constant_values=-1.0)
    centre = padded[1:-1, 1:-1]
    peak = centre >= floor
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            if dy == 0 and dx == 0:
                continue
            other = padded[1 + dy : padded.shape[0] - 1 + dy, 1 + dx : padded.shape[1] - 1 + dx]
            if (dy, dx) < (0, 0):
                peak &= centre > other
            else:
                peak &= centre >= other
    return int(peak.sum())


def shift_between(before: np.ndarray, after: np.ndarray) -> tuple[float, float]:
    """2 枚の明るさの全体のずれ（右と上が正 画素） 位相相関の山から読む

    粒の 1 つ 1 つを追わず、絵の全体がどちらへどれだけ動いたかを読む 奥の粒と手前の粒の速さが
    違っても、山はいちばん多く居る速さに立つ
    """
    a = before.astype(np.float32) - before.mean()
    b = after.astype(np.float32) - after.mean()
    spectrum = np.fft.fft2(b) * np.conj(np.fft.fft2(a))
    spectrum /= np.abs(spectrum) + 1e-6
    peak = np.abs(np.fft.ifft2(spectrum))
    y, x = np.unravel_index(int(np.argmax(peak)), peak.shape)
    height, width = peak.shape
    dy = y - height if y > height // 2 else y
    dx = x - width if x > width // 2 else x
    return float(dx), float(-dy)


def frame_stats(rgb: np.ndarray) -> dict[str, float]:
    """1 枚の数 明るさの平均と散らばり・明るい所の割合と塊の数・色の平均・明るい所の外形"""
    grey = rgb.astype(np.float32).mean(axis=2)
    lit = grey >= 48
    out: dict[str, float] = {
        "mean": round(float(grey.mean()), 2),
        "std": round(float(grey.std()), 2),
        "lit": round(float(lit.mean()), 4),
        "blobs": float(blobs(grey)),
        "r": round(float(rgb[..., 0].mean()), 2),
        "g": round(float(rgb[..., 1].mean()), 2),
        "b": round(float(rgb[..., 2].mean()), 2),
    }
    if lit.any():
        ys, xs = np.nonzero(lit)
        height, width = grey.shape
        out.update(
            {
                "cx": round(float(xs.mean()) - width / 2, 1),
                "cy": round(height / 2 - float(ys.mean()), 1),
                "w": float(xs.max() - xs.min() + 1),
                "h": float(ys.max() - ys.min() + 1),
            }
        )
    return out


def profiles(rgb: np.ndarray) -> dict[str, list[float]]:
    """真ん中を通る横と縦の明るさ（16 画素ごとの平均） 形のある物（フレア・水面・周辺）を見る"""
    grey = rgb.astype(np.float32).mean(axis=2)
    height, width = grey.shape
    row = grey[height // 2 - 4 : height // 2 + 4].mean(axis=0)
    column = grey[:, width // 2 - 4 : width // 2 + 4].mean(axis=1)
    return {
        "row": [round(float(v), 1) for v in row.reshape(-1, 16).mean(axis=1)],
        "column": [
            round(float(v), 1) for v in column[: height // 8 * 8].reshape(-1, 8).mean(axis=1)
        ],
    }


def summary(frames: list[np.ndarray]) -> dict[str, Any]:
    """見本 1 本の数 頭と真ん中と終わりの 1 枚の数・となりのフレームのずれの中央値"""
    picked = [frames[0], frames[len(frames) // 2], frames[-1]]
    out: dict[str, Any] = {"frames": [frame_stats(frame) for frame in picked]}
    out["profile"] = profiles(frames[len(frames) // 2])
    if len(frames) > 2:
        greys = [frame.astype(np.float32).mean(axis=2) for frame in frames]
        shifts = [shift_between(a, b) for a, b in itertools.pairwise(greys)]
        out["shift_x"] = float(np.median([s[0] for s in shifts]))
        out["shift_y"] = float(np.median([s[1] for s in shifts]))
        diffs = [float(np.abs(a - b).mean()) for a, b in itertools.pairwise(greys)]
        out["change"] = round(float(np.median(diffs)), 3)
    return out


def command_measure(work: Path, only: str, *, pictures: bool) -> int:
    """見本ごとに AviUtl2 と Sashimono の数を並べて ``measure.json`` へ書く

    ``pictures`` なら真ん中のフレームの絵を ``measure.npz`` に残す（形を目で見る）
    """
    from sashimono.core.model import ProjectSettings
    from sashimono.engine.render import FrameRenderer

    manifest = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
    cases: list[dict[str, Any]] = manifest["cases"]
    heads = tuple(head.strip() for head in only.split(",") if head.strip())
    if heads:
        cases = [case for case in cases if str(case["name"]).startswith(heads)]
    spans = {
        str(case["name"]): range(int(case["start"]), int(case["start"]) + int(case["length"]))
        for case in cases
    }
    wanted = {frame for span in spans.values() for frame in span}
    stream = aviutl_compare.each_reference_frame(work, wanted)
    if stream is None:
        print(f"{work / aviutl_compare.PNG_FOLDER} に書き出しがありません 先に書き出してください")
        return 1
    settings = ProjectSettings(
        width=aviutl_compare.WIDTH,
        height=aviutl_compare.HEIGHT,
        frame_rate=FrameRate(aviutl_compare.FPS),
        sample_rate=aviutl_compare.AUDIO_RATE,
    )
    report = CompatibilityReport()
    scratch = work / "objects"
    scratch.mkdir(exist_ok=True)
    rows: dict[str, Any] = {}
    kept: dict[str, np.ndarray] = {}
    renderer: FrameRenderer | None = None
    # 書き出しの絵は見本ごとに集め、揃ったらすぐ比べて手放す 全部の見本を持つと 1920x1080 の
    # 絵が 2000 枚近くになり（11GiB あまり）、測る前に記憶が尽きる 書き出しは 1 回だけ読む
    owner = {frame: name for name, span in spans.items() for frame in span}
    gathered: dict[str, dict[int, np.ndarray]] = {name: {} for name in spans}
    by_name = {str(case["name"]): case for case in cases}

    def measure_case(name: str, theirs: dict[int, np.ndarray]) -> None:
        nonlocal renderer
        case = by_name[name]
        span = spans[name]
        objects = base.layer_objects(case, scratch, settings.frame_rate, report)
        project, _ = aviutl_compare.placed_project(objects, settings, int(case["start"]))
        if renderer is None:
            renderer = FrameRenderer(project)
        else:
            renderer.set_project(project)
        ours = [renderer.render(frame)[..., :3].copy() for frame in span]
        aviutl = [theirs[frame] for frame in span]
        middle = len(span) // 2
        rows[name] = {
            "aviutl": summary(aviutl),
            "sashimono": summary(ours),
            "diff": round(
                float(
                    np.abs(
                        aviutl[middle].astype(np.float32) - ours[middle].astype(np.float32)
                    ).mean()
                ),
                2,
            ),
        }
        if pictures:
            kept[f"{name}_aviutl"] = aviutl[middle]
            kept[f"{name}_sashimono"] = ours[middle]
        print(_line(name, rows[name]))

    try:
        for index, picture in stream:
            name = owner.get(index)
            if name is None or name not in gathered:
                continue
            frames = gathered[name]
            frames[index] = np.asarray(picture)[..., :3].copy()
            if len(frames) == len(spans[name]):
                measure_case(name, gathered.pop(name))
        for name, frames in gathered.items():
            missing = [frame for frame in spans[name] if frame not in frames]
            print(f"{name}: 書き出しにフレーム {missing[0]} がありません")
    finally:
        if renderer is not None:
            renderer.close()
    (work / "measure.json").write_text(
        json.dumps({"cases": rows, "missing": report.summary()}, ensure_ascii=False, indent=1),
        encoding="utf-8",
    )
    if kept:
        # 絵の名前はどれも `<見本>_aviutl` の形で savez の引数（allow_pickle）とは重ならない
        # 型の上では重なりうるので、名前と絵の組として渡す（aviutl_filter_probes と同じ）
        arrays: dict[str, Any] = dict(kept)
        np.savez_compressed(work / "measure.npz", **arrays)
    print(f"写せない所: {report.summary() or 'なし'}")
    return 0


def _line(name: str, row: dict[str, Any]) -> str:
    def brief(side: dict[str, Any]) -> str:
        middle = side["frames"][1]
        moved = (
            f" ずれ({side['shift_x']:+.0f},{side['shift_y']:+.0f}) 変化{side['change']:.1f}"
            if "shift_x" in side
            else ""
        )
        return (
            f"平均{middle['mean']:.1f} 散{middle['std']:.1f} 明{middle['lit']:.3f} "
            f"塊{middle['blobs']:.0f}{moved}"
        )

    ours = brief(row["sashimono"])
    return f"{name:22} AviUtl2 {brief(row['aviutl'])} | Sashimono {ours} 差{row['diff']}"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--work", type=Path, required=True, help="作業フォルダ")
    parser.add_argument("command", choices=("build", "measure"))
    parser.add_argument(
        "--only", default="", help="並べる見本の名前の頭（gsn,grn のように , で区切る）"
    )
    parser.add_argument(
        "--crashing",
        action="store_true",
        help="AviUtl2 を落とすと分かっている見本（時間制御）も並べる 落ちる所を確かめるときだけ",
    )
    parser.add_argument("--pictures", action="store_true", help="真ん中のフレームの絵を残す")
    arguments = parser.parse_args(argv)
    work: Path = arguments.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if arguments.command == "build":
        return command_build(work, arguments.only, crashing=arguments.crashing)
    return command_measure(work, arguments.only, pictures=arguments.pictures)


if __name__ == "__main__":
    raise SystemExit(main())
