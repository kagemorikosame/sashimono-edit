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
        光輪ｽｸﾘｰﾝ合成="0",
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
    picked = chosen(probes(folder), only, crashing=crashing)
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
