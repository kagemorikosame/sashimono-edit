r"""フィルタと中身の意味を AviUtl2 に描かせて測る（#184・#188・#192・#195）

    .venv\Scripts\python.exe tools\aviutl_filter_probes.py --work .work\aviutl-filters build
    .venv\Scripts\python.exe tools\aviutl2_export.py --project .work\aviutl-filters\compare.aup2 ^
        --output .work\aviutl-filters\aviutl --aviutl2 J:\aviutl2_v2.1.6a\aviutl2.exe
    .venv\Scripts\python.exe tools\aviutl_filter_probes.py --work .work\aviutl-filters measure

測るもの

- 文字装飾の縁と影の太さ（``縁取り文字`` などを Arial 100 の H で） 縦に伸ばした字の切れ方
- 斜めクリッピングの向きと幅、色調補正の各項目、レンズブラーの光の強さ、ぼかしとレンズブラーの
  サイズ固定
- 縁取りのぼかし
- 中身の フレームバッファ と 直前オブジェクト（下のレイヤーに置いた白い四角をどう写すか）

見本は合成の物だけ（白の図形と、その場で作る色の画像） 配布物は使わないので、測った数を試験の
定数へそのまま写せる 1 本の見本が 2 つのレイヤーを使うことがあるので、プロジェクトは
``tools/aviutl_compare.py`` の並べ方を借りずにここで書く（レイヤー 0 と 1 を同じ区間に置く）
AviUtl2 を起こす回数を減らすため、測るものを 1 つのプロジェクトにまとめてある
3 回目と 4 回目の見本は ``--third`` ``--fourth`` で選ぶ（どちらか 1 つ） 4 回目は ``--only`` で
名前の頭（``lb,po`` ``sc``）ごとに分けて書き出す 時間制御（``tc``）の見本は AviUtl2 を落とすので、
``--crashing`` を付けたときだけ並べる
"""

from __future__ import annotations

import argparse
import json
import struct
import sys
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import numpy as np

if TYPE_CHECKING:
    from sashimono.compat.aviutl.exo import ExoObject
    from sashimono.compat.mapped import MappedObject

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
sys.path.insert(0, str(ROOT / "src"))

import aviutl_compare  # noqa: E402

from sashimono.compat.aviutl.report import CompatibilityReport  # noqa: E402
from sashimono.core.timebase import FrameRate  # noqa: E402

#: 見本の長さ（フレーム） 動かないので短くてよい
LENGTH = 6
#: 見本どうしの間
GAP = 4

#: 1 つのオブジェクトの節の並び（中身・フィルタ…・描画） 行は ``項目=値``
Blocks = list[list[str]]


@dataclass(frozen=True)
class Probe:
    """見本 1 本 ``layers`` はレイヤー 0 から順のオブジェクト"""

    name: str
    layers: tuple[Blocks, ...] = field(default_factory=tuple)
    #: 見本の長さ（フレーム） 時間で変わる物（時間制御・シーン・残像）は長くする
    length: int = LENGTH


#: レイヤーの頭に置くと、中身ではなくオブジェクトの見出し（``[N]`` の下）へ書く行の組
#: ``clipping.upper=1`` は 上のオブジェクトでクリッピング（本体の文字列から読んだ名前）
HEADER = "#header"
#: 空いたレイヤー 何も置かない
EMPTY: Blocks = []


def draw(x: float = 0.0, y: float = 0.0, zoom: float = 100.0) -> list[str]:
    """標準描画 AviUtl2 が書いたエイリアスと同じ並び"""
    return [
        "effect.name=標準描画",
        f"X={x:.2f}",
        f"Y={y:.2f}",
        "Z=0.00",
        "Group=1",
        "中心X=0.00",
        "中心Y=0.00",
        "中心Z=0.00",
        "Group3=1",
        "X軸回転=0.00",
        "Y軸回転=0.00",
        "Z軸回転=0.00",
        "Group2=1",
        f"拡大率={zoom:.3f}",
        "縦横比=0.000",
        "透明度=0.00",
        "合成モード=通常",
    ]


def square(size: int = 300, colour: str = "ffffff") -> list[str]:
    return [
        "effect.name=図形",
        "図形の種類=四角形",
        f"サイズ={size}",
        "縦横比=0.00",
        "ライン幅=4000",
        f"色={colour}",
        "角を丸くする=0",
    ]


def circle(size: int, colour: str = "ffffff") -> list[str]:
    """白い円の図形 周りは透明（画像の見本の周りは不透明な黒）"""
    return [*square(size, colour)[:1], "図形の種類=円", *square(size, colour)[2:]]


def image(path: Path) -> list[str]:
    return ["effect.name=画像ファイル", f"ファイル={path}"]


def text(
    content: str, decoration: str = "標準文字", size: float = 100.0, edge: str = "ff0000"
) -> list[str]:
    """``tools/aviutl_tag_probes.py`` の見本と同じ項目（AviUtl2 v2.1.6a に作らせた形）"""
    return [
        "effect.name=テキスト",
        f"サイズ={size:.2f}",
        "字間=0.00",
        "行間=0.00",
        "表示速度=0.00",
        "フォント=Arial",
        "文字色=ffffff",
        f"影・縁色={edge}",
        f"文字装飾={decoration}",
        "文字揃え=中央揃え[中]",
        "B=0",
        "I=0",
        f"テキスト={content}",
        "文字毎に個別オブジェクト=0",
        "自動スクロール=0",
        "移動座標上に表示=0",
        "オブジェクトの長さを自動調節=0",
    ]


def filter_block(name: str, **values: object) -> list[str]:
    return [f"effect.name={name}", *(f"{key}={value}" for key, value in values.items())]


def single(*blocks: list[str]) -> tuple[Blocks, ...]:
    return (list(blocks),)


#: 文字装飾の名前（AviUtl2 の一覧の並び）
DECORATIONS = (
    "標準文字",
    "影付き文字",
    "影付き文字（薄）",
    "縁取り文字",
    "縁取り文字（細）",
    "縁取り文字（太）",
    "縁取り文字（角）",
)


def probes(folder: Path) -> tuple[Probe, ...]:
    patches = (folder / "patches.png").resolve()
    dots = (folder / "dots.png").resolve()
    blue = (folder / "blue.png").resolve()
    found: list[Probe] = []

    # --- #184 文字装飾の太さ Arial 100 の H ---
    for index, decoration in enumerate(DECORATIONS):
        found.append(Probe(f"fp01_deco{index}", single(text("H", decoration), draw())))
    found.append(Probe("fp02_border_size50", single(text("H", "縁取り文字", 50.0), draw())))
    found.append(Probe("fp03_border_size200", single(text("H", "縁取り文字", 200.0), draw())))
    # 縦に伸ばした字 文字の枠を青で塗って、枠のどこで切れるかを見る
    framed = text("H<th2>H<th>H")
    frame_fill = filter_block(
        "画像合成",
        X="0.0",
        Y="0.0",
        Group="1",
        拡大率="100.00",
        合成モード="後方から合成",
        画像=str(blue),
        ループ画像="1",
        ループ再生="1",
    )
    found.append(Probe("fp04_tall_th2", single(framed, frame_fill, draw())))
    # 1 回目は 影付き文字（薄） と 縁取り文字（細）（太）（角） が標準文字のまま描かれた
    # 設定欄の名前を読まなかったので、制御文字の番号（``<@Arial,番号>``）と半角の括弧で測り直す
    for number in range(1, 7):
        found.append(Probe(f"fp05_deco_tag{number}", single(text(f"<@Arial,{number}>H"), draw())))
    for index, decoration in enumerate(DECORATIONS[2:], start=2):
        half = decoration.replace("（", "(").replace("）", ")")
        found.append(Probe(f"fp06_deco_half{index}", single(text("H", half), draw())))

    # --- #188 斜めクリッピング 白い四角 300 の中心を通る線 ---
    def slant(angle: float, width: float = 0.0, blur: float = 0.0) -> list[str]:
        return filter_block(
            "斜めクリッピング",
            中心X="0.0",
            中心Y="0.0",
            角度=f"{angle:.1f}",
            ぼかし=f"{blur:.0f}",
            幅=f"{width:.0f}",
        )

    found.append(Probe("fp10_slant_a0", single(square(), slant(0.0), draw())))
    found.append(Probe("fp11_slant_a30", single(square(), slant(30.0), draw())))
    found.append(Probe("fp12_slant_a-30", single(square(), slant(-30.0), draw())))
    found.append(Probe("fp13_slant_a90", single(square(), slant(90.0), draw())))
    found.append(Probe("fp14_slant_a0_w100", single(square(), slant(0.0, 100.0), draw())))
    found.append(Probe("fp15_slant_a0_wm100", single(square(), slant(0.0, -100.0), draw())))

    # --- #188 色調補正 3 色の升（灰 128・橙・青） ---
    neutral = {
        "明るさ": "100.0",
        "コントラスト": "100.0",
        "色相": "0.0",
        "輝度": "100.0",
        "彩度": "100.0",
        "飽和する": "0",
    }
    for label, change in (
        ("neutral", {}),
        ("bright150", {"明るさ": "150.0"}),
        ("bright50", {"明るさ": "50.0"}),
        ("contrast150", {"コントラスト": "150.0"}),
        ("luma150", {"輝度": "150.0"}),
        ("sat50", {"彩度": "50.0"}),
        ("hue90", {"色相": "90.0"}),
    ):
        values = {**neutral, **change}
        found.append(
            Probe(
                f"fp20_color_{label}",
                single(image(patches), filter_block("色調補正", **values), draw()),
            )
        )
    # 何も掛けない升 色の基準
    found.append(Probe("fp29_color_plain", single(image(patches), draw())))

    # --- #188 レンズブラーの光の強さ 黒地に白い点 ---
    for strength in (0, 10, 25, 50, 100):
        found.append(
            Probe(
                f"fp30_lens_light{strength}",
                single(
                    image(dots),
                    filter_block("レンズブラー", 範囲="20", 光の強さ=str(strength), サイズ固定="0"),
                    draw(),
                ),
            )
        )
    # サイズ固定 白い四角の外へにじむかどうか
    for fixed in (0, 1):
        found.append(
            Probe(
                f"fp33_blur_fixed{fixed}",
                single(
                    square(),
                    filter_block(
                        "ぼかし", 範囲="30", 縦横比="0.0", 光の強さ="0", サイズ固定=str(fixed)
                    ),
                    draw(),
                ),
            )
        )
        found.append(
            Probe(
                f"fp35_lens_fixed{fixed}",
                single(
                    square(),
                    filter_block("レンズブラー", 範囲="30", 光の強さ="0", サイズ固定=str(fixed)),
                    draw(),
                ),
            )
        )

    # --- #192 縁取りのぼかし ---
    for blur in (0, 5, 20):
        found.append(
            Probe(
                f"fp40_border_blur{blur}",
                single(
                    square(),
                    filter_block("縁取り", サイズ="10", ぼかし=str(blur), 縁色="ff0000"),
                    draw(),
                ),
            )
        )

    # --- #195 中身 下のレイヤーの白い四角（左）をどう写すか ---
    below = [square(200), draw(x=-400.0)]
    found.append(
        Probe(
            "fp50_framebuffer",
            (
                below,
                [["effect.name=フレームバッファ", "フレームバッファをクリア=0"], draw(zoom=50.0)],
            ),
        )
    )
    found.append(
        Probe(
            "fp51_framebuffer_clear",
            (
                below,
                [["effect.name=フレームバッファ", "フレームバッファをクリア=1"], draw(zoom=50.0)],
            ),
        )
    )
    found.append(Probe("fp52_previous", (below, [["effect.name=直前オブジェクト"], draw(x=400.0)])))
    # 直前オブジェクト は下のオブジェクトのフィルタまで写すか 下の四角を赤く塗っておく
    painted = [square(200), filter_block("単色化", 強さ="100.0", 色="ff0000", 輝度を保持する="0")]
    found.append(
        Probe(
            "fp53_previous_filtered",
            ([*painted, draw(x=-400.0)], [["effect.name=直前オブジェクト"], draw(x=400.0)]),
        )
    )
    return tuple(found)


#: シーン 1 の長さ（フレーム） 白い四角が左から右へ動く
SCENE_LENGTH = 60
#: シーン 1 を読む見本の名前の頭
SCENE_PROBES = "sc"
#: 上のオブジェクトでクリッピングする見出しの行（本体の文字列から読んだ名前）
CLIP_UPPER = "clipping.upper=1"
#: グループ制御の対象から外す見出し AviUtl2 が保存しても残した（#595）
OFF_TARGET = "group.control=0"


def moving_square(colour: str = "ffffff") -> list[list[str]]:
    """左 -400 から右 400 へ直線で動く四角 時間の進み方を位置で読む"""
    moving = draw()
    moving[1] = "X=-400.00,400.00,直線移動,0"
    return [square(100, colour), moving]


def scene_one(first_number: int) -> list[str]:
    """シーン 1（白い四角が 60 フレームで左から右へ動く）の節 オブジェクトの番号は続きから"""
    lines = [
        "[scene.1]",
        "scene=1",
        "name=Probe",
        f"video.width={aviutl_compare.WIDTH}",
        f"video.height={aviutl_compare.HEIGHT}",
        f"video.rate={aviutl_compare.FPS}",
        "video.scale=1",
        f"audio.rate={aviutl_compare.AUDIO_RATE}",
        "cursor.frame=0",
        "cursor.layer=0",
        "preview.frame=0",
        "display.frame=0",
        "display.layer=0",
        "display.zoom=10000",
        # AviUtl2 が保存し直した形では 1 だった 4 回目に 1 にしても、中身はルートのシーンの
        # 頭に置かれた（並びの番号のせいではない）
        "display.order=1",
        "display.camera=",
        f"[{first_number}]",
        "layer=0",
        f"frame=0,{SCENE_LENGTH - 1}",
    ]
    for index, block in enumerate(moving_square()):
        lines.append(f"[{first_number}.{index}]")
        lines.extend(block)
    return lines


def probes_third(folder: Path) -> tuple[Probe, ...]:
    """3 回目（#188 #195 #210） レンズブラーの光の強さ・シーン・時間制御・直前オブジェクト"""
    greys = (folder / "greys.png").resolve()
    dot = (folder / "dot.png").resolve()
    found: list[Probe] = []
    # --- レンズブラーの光の強さ 7 段の灰の升（どの升も一様）と、黒地にひとつの白い点 ---
    for strength in (0, 25, 50, 100):
        found.append(
            Probe(
                f"lb01_greys_light{strength}",
                single(
                    image(greys),
                    filter_block("レンズブラー", 範囲="10", 光の強さ=str(strength), サイズ固定="1"),
                    draw(),
                ),
            )
        )
        found.append(
            Probe(
                f"lb02_dot_light{strength}",
                single(
                    image(dot),
                    filter_block("レンズブラー", 範囲="20", 光の強さ=str(strength), サイズ固定="1"),
                    draw(),
                ),
            )
        )
    # --- シーン シーン 1 を読む 項目の名前が分からないので 2 通り ---
    for label, key in (("ascii", "scene"), ("jp", "シーン")):
        found.append(
            Probe(
                f"sc01_scene_{label}",
                (
                    [
                        ["effect.name=シーン", f"{key}=1", "再生位置=0.000", "再生速度=100.00"],
                        draw(),
                    ],
                ),
                length=SCENE_LENGTH,
            )
        )
    found.append(
        Probe(
            "sc02_scene_half_speed",
            ([["effect.name=シーン", "scene=1", "シーン=1", "再生速度=50.00"], draw()],),
            length=SCENE_LENGTH,
        )
    )

    # --- 直前オブジェクト（#195 PR #219 の決めた点） 下の四角は左 -400、写しは右 400 ---
    def below(**draw_changes: str) -> list[list[str]]:
        placed = draw(x=-400.0)
        for key, value in draw_changes.items():
            placed = [f"{key}={value}" if line.startswith(f"{key}=") else line for line in placed]
        return [square(200), placed]

    previous = [["effect.name=直前オブジェクト"], draw(x=400.0)]
    found.append(Probe("po01_plain", (below(), previous)))
    found.append(Probe("po02_below_opacity50", (below(透明度="50.00"), previous)))
    found.append(Probe("po03_below_add", (below(合成モード="加算"), previous)))
    found.append(Probe("po04_empty_layer_between", (below(), EMPTY, previous)))
    found.append(
        Probe(
            "po05_framebuffer_below",
            (
                below(),
                [
                    ["effect.name=フレームバッファ", "フレームバッファをクリア=0"],
                    draw(y=-250.0, zoom=50.0),
                ],
                previous,
            ),
        )
    )
    # 上のオブジェクトでクリッピング 下の四角の上に縦長の細い四角を置き、その形で切る
    found.append(
        Probe(
            "po06_below_clipped",
            (
                below(),
                [[HEADER, "clipping.upper=1"], square(200), draw(x=-400.0)],
                previous,
            ),
        )
    )
    # 残像（モーションブラーの残像）がある下の四角
    moving = moving_square()
    moving.insert(1, filter_block("モーションブラー", 間隔="1.00", 分解能="10", 残像="1"))
    found.append(Probe("po07_below_afterimage", (moving, previous), length=60))
    # --- 時間制御(オブジェクト) 下の動く四角の時間をどう変えるか 最後に置く ---
    # 1 回目の書き出しは 位置=0.500（動かない値）の頭で AviUtl2 が落ちた（例外の自動控えが残った）
    # 落ちても前の見本が残るよう、ここを最後にし、落ちた並びは一番後ろへ回す
    for label, position in (
        ("linear_double", "0.000,2.000,直線移動,0"),
        ("range", "0.000,1.000,再生範囲,0"),
        ("still_half", "0.500"),
    ):
        found.append(
            Probe(
                f"tc01_{label}",
                (
                    [
                        [
                            "effect.name=時間制御(オブジェクト)",
                            f"位置={position}",
                            "繰り返し=0",
                            "コマ落ち=0",
                            "対象レイヤー数=1",
                        ]
                    ],
                    moving_square(),
                ),
                length=60,
            )
        )
    return tuple(found)


#: シーンの見本を並べるとき、頭に空ける長さ 節の書き方が違ってシーン 1 の中身がルートの頭に
#: 置かれても、ほかの見本と重ならず、ここに四角が出ることで分かる
SCENE_LEAD = SCENE_LENGTH
#: AviUtl2 を落とすと分かっている見本の名前の頭 3 回目も 4 回目も、時間制御(オブジェクト) を
#: 並べたプロジェクトで AviUtl2 が落ちた 原因が分かるまで ``--crashing`` のときだけ並べる
CRASHING_PROBES = ("tc",)


def probes_fourth(folder: Path) -> tuple[Probe, ...]:
    """4 回目（#195 #210） レンズブラーの光の強さ・直前オブジェクトの残り・シーン・時間制御

    名前の頭で分けて書き出す（``--only lb,po`` ``--only sc``）
    時間制御は 3 回目も 4 回目も AviUtl2 が落ちたので、``--crashing`` のときだけ並べる
    """
    dot = (folder / "dot.png").resolve()
    grey_dot = (folder / "grey_dot.png").resolve()
    found: list[Probe] = []
    # --- レンズブラーの光の強さ 黒地にひとつの点 3 回目は光の強さ 0 が別の絵と重なった ---
    for strength in (0, 10, 25, 50, 75, 100):
        found.append(
            Probe(
                f"lb03_dot_r20_light{strength}",
                single(
                    image(dot),
                    filter_block("レンズブラー", 範囲="20", 光の強さ=str(strength), サイズ固定="1"),
                    draw(),
                ),
            )
        )
    for size in (10, 40):
        found.append(
            Probe(
                f"lb04_dot_r{size}_light50",
                single(
                    image(dot),
                    filter_block("レンズブラー", 範囲=str(size), 光の強さ="50", サイズ固定="1"),
                    draw(),
                ),
            )
        )
    # 明るさで効き方が変わるか 点の明るさ 128
    for strength in (0, 50, 100):
        found.append(
            Probe(
                f"lb05_grey_dot_r20_light{strength}",
                single(
                    image(grey_dot),
                    filter_block("レンズブラー", 範囲="20", 光の強さ=str(strength), サイズ固定="1"),
                    draw(),
                ),
            )
        )

    # --- 直前オブジェクトの残り 下の四角は左 -400、写しは右 400 ---
    previous = [["effect.name=直前オブジェクト"], draw(x=400.0)]
    below_add = [square(200, "646464"), draw(x=-400.0)]
    below_add[1] = [line.replace("合成モード=通常", "合成モード=加算") for line in below_add[1]]
    # 灰 128 の下地の上で、下の四角（100）を加算にする 写しが加算なら 228、通常なら 100
    found.append(
        Probe(
            "po08_below_add_on_grey",
            ([square(1080, "808080"), draw()], below_add, previous),
        )
    )
    # 小さな青い四角（60）で下の白い四角（200）を切る 写しが切った絵なら 60、切る前なら 200
    found.append(
        Probe(
            "po09_below_clipped_small",
            (
                [square(60, "0000ff"), draw(x=-400.0)],
                [[HEADER, CLIP_UPPER], square(200), draw(x=-400.0)],
                previous,
            ),
        )
    )

    # --- シーン 項目の名前は 3 回目に AviUtl2 が保存し直した形 ---
    # 4 回目もシーン 1 の中身がルートに置かれ、どの見本にも何も写らなかった（節の書き方が違う）
    # 頭の空き（SCENE_LEAD）は見本にせず write_project が空ける 見本にすると ``--only sc03`` の
    # ように選んだときに外れ、選んだ見本がルートへ置かれた中身と重なる

    def scene(position: str = "0.000", speed: str = "100.00", loop: str = "0") -> Blocks:
        return [
            [
                "effect.name=シーン",
                f"再生位置={position}",
                f"再生速度={speed}",
                "シーン=1",
                f"ループ再生={loop}",
            ],
            draw(),
        ]

    found.append(Probe("sc03_plain", (scene(),), length=SCENE_LENGTH))
    found.append(Probe("sc04_half_speed", (scene(speed="50.00"),), length=SCENE_LENGTH))
    found.append(Probe("sc05_position_half", (scene(position="0.500"),), length=SCENE_LENGTH))
    found.append(Probe("sc06_double_loop", (scene(speed="200.00", loop="1"),), length=SCENE_LENGTH))

    # --- 時間制御(オブジェクト) 位置は AviUtl2 が保存し直した形の値だけ ---
    # 4 回目はこの 2 本だけでも、開いて主の窓を出す前に AviUtl2 が落ちた（3 回目は 位置=0.500）
    # 位置の値のせいではない 原因が分かるまで書き出さない
    for label, position in (
        ("linear_double", "0.000,2.000,直線移動,0"),
        ("range", "0.000,1.000,再生範囲,0"),
    ):
        found.append(
            Probe(
                f"tc02_{label}",
                (
                    [
                        [
                            "effect.name=時間制御(オブジェクト)",
                            f"位置={position}",
                            "繰り返し=0",
                            "コマ落ち=0",
                            "対象レイヤー数=1",
                        ]
                    ],
                    moving_square(),
                ),
                length=60,
            )
        )
    return tuple(found)


#: 時間を追って測る見本の名前の頭 1 フレームずつ外形の真ん中と面積を読む
#: 5 回目（#460）の動きと登場、6 回目（#594）の 簡易変形 の 時間経過（f6sd10〜14 60 フレーム）
#: 6 回目は番号まで書く ``f6sd1`` で切ると 1 枚で足りる f6sd15 f6sd16 まで 60 倍の枚数を描く
TRACKED_PROBES = ("f5mv", "f5an", *(f"f6sd1{digit}_" for digit in range(5)))
#: 5 回目の時間で変わる見本の長さ
FIFTH_LENGTH = 60


def _with(block: list[str], **changes: str) -> list[str]:
    """AviUtl2 が書いた既定の並びのまま、項目を差し替えた写し"""
    out = list(block)
    for key, value in changes.items():
        for index, line in enumerate(out):
            if line.split("=", 1)[0] == key:
                out[index] = f"{key}={value}"
                break
        else:
            out.append(f"{key}={value}")
    return out


#: AviUtl2 v2.1.6a に名前だけ書いて保存させたときの既定の並び（#460 の全部入りの .aup2 から写した）
FIFTH_DEFAULTS: dict[str, list[str]] = {
    "色調補正": filter_block(
        "色調補正",
        明るさ="100.00",
        コントラスト="100.00",
        ガンマ="0.00",
        色相="0.00",
        輝度="100.00",
        彩度="100.00",
        飽和する="1",
        色空間="YUV",
    ),
    "マスク": filter_block(
        "マスク",
        X="0.0",
        Y="0.0",
        Group="1",
        回転="0.00",
        サイズ="100",
        縦横比="0.00",
        ぼかし="0",
        マスクの種類="円",
        シーンの長さを合わせる="0",
        マスクの反転="0",
        元のサイズに合わせる="0",
    ),
    "レンズブラー": filter_block(
        "レンズブラー", 範囲="5", 光の強さ="32.0", 形状="円", サイズ固定="0"
    ),
    "モーションブラー": filter_block("モーションブラー", 間隔="1.00", 分解能="10", 残像="0"),
    "グロー": filter_block(
        "グロー",
        強さ="40.00",
        拡散="50",
        角度="25.00",
        しきい値="80.0",
        比率="100.0",
        ぼかし="1",
        形状="クロス(4本)",
        光色="",
        光成分のみ="0",
        サイズ固定="0",
    ),
    "発光": filter_block(
        "発光", 強さ="100.0", 拡散="250", しきい値="80.0", 拡散速度="0", 光色="", サイズ固定="0"
    ),
    "色ずれ": filter_block("色ずれ", ずれ幅="5.0", 角度="90.00", 強さ="100", 色ずれの種類="赤緑A"),
    "カラーキー": filter_block(
        "カラーキー", 輝度範囲="400", 色差範囲="400", 境界補正="1", 基準色="c86432"
    ),
    "エッジ抽出": filter_block(
        "エッジ抽出",
        強さ="100.0",
        しきい値="0.00",
        色="ffffff",
        輝度エッジを抽出="1",
        透明度エッジを抽出="0",
    ),
    "極座標変換": filter_block(
        "極座標変換", 中心幅="0", 拡大率="100.00", 回転="0.00", 渦巻="0.000"
    ),
    "ノイズ": filter_block(
        "ノイズ",
        強さ="100.0",
        速度X="0.0",
        速度Y="0.0",
        変化速度="0.0",
        周期X="1.00",
        周期Y="1.00",
        しきい値="0.0",
        シード="0",
        合成モード="アルファ値と乗算",
        ノイズの種類="Type1",
    ),
    "振動": filter_block(
        "振動", X="10", Y="10", Z="0", 周期="1", ランダムに強さを変える="1", 複雑に振動="0"
    ),
    "震える": filter_block("震える", 振幅="5.0", 角度="10.0", 間隔="0.0"),
    "砕け散る": filter_block(
        "砕け散る",
        開始時間="0.00",
        再生速度="1.00",
        中心X="0.0",
        中心Y="0.0",
        中心Z="0.0",
        破片サイズ="50.0",
        速度="100.0",
        重力="100.0",
        時間差="100.0",
        距離影響="100.0",
        ランダム回転="100.0",
        ランダム方向="100.0",
    ),
    "点滅": filter_block("点滅", 速さ="1.00", 点滅割合="50.0", 点灯速度="100.0", 消灯速度="75.0"),
    "リール回転": filter_block("リール回転", 回転数="1", ブラー="100.0", 横回転="0"),
    "粒子化": filter_block(
        "粒子化",
        開始時間="0.00",
        再生速度="1.00",
        起点X="0.0",
        起点Y="0.0",
        速度="20.0",
        角度="0.0",
        粒子速度="1.00",
        拡大速度="1.00",
        ゆらぎ="100",
        ゆがみ="100",
        ぼかし="10",
    ),
}

#: 移動方法の見本 白い四角 60 の X を -300 から 300 へ（3 つの値は中間点つき）
FIFTH_MOVEMENTS: tuple[tuple[str, str, str], ...] = (
    ("f5mv01_linear", "-300.00,300.00,直線移動,0", "0,59"),
    ("f5mv02_hokan2", "-300.00,300.00,補間移動,0", "0,59"),
    ("f5mv03_hokan3", "-300.00,300.00,-300.00,補間移動,0", "0,20,59"),
    ("f5mv04_linear3", "-300.00,300.00,-300.00,直線移動,0", "0,20,59"),
    ("f5mv05_random", "-300.00,300.00,ランダム移動,0", "0,59"),
    ("f5mv06_repeat", "-300.00,300.00,反復移動,0", "0,59"),
    ("f5mv07_rotate", "-300.00,300.00,回転,0", "0,59"),
    ("f5mv08_amount", "-300.00,300.00,移動量指定,0", "0,59"),
    ("f5mv09_line_rot", "-300.00,300.00,直線移動(回転),0", "0,59"),
    ("f5mv10_line_time", "-300.00,300.00,直線移動(時間制御),0", "0,59"),
    ("f5mv11_hokan_rot", "-300.00,300.00,補間移動(回転),0", "0,59"),
    ("f5mv12_hokan_time", "-300.00,300.00,補間移動(時間制御),0", "0,59"),
)


#: グローの 形状 の候補（#597） 本体（aviutl2.exe）の文字列でグローの項目の近くに並ぶ名前
#: 知らない名前は AviUtl2 が既定へ戻すので、既定と同じ絵になった物は選択肢ではないと読む
GLOW_SHAPES = (
    "通常",
    "クロス(4本)",
    "クロス(6本)",
    "クロス(8本)",
    "クロス(10本)",
    "クロス(12本)",
    "ライン",
    "逆光",
)
#: グローの項目を 1 つずつ振った見本（名前の番号と、差し替える値）
GLOW_VARIANTS: tuple[tuple[str, dict[str, str]], ...] = (
    ("20_ratio50", {"比率": "50.0"}),
    ("21_ratio0", {"比率": "0.0"}),
    ("22_angle0", {"角度": "0.00"}),
    ("23_angle45", {"角度": "45.00"}),
    ("24_blur0", {"ぼかし": "0"}),
    ("25_blur10", {"ぼかし": "10"}),
    ("26_blur50", {"ぼかし": "50"}),
    ("27_spread10", {"拡散": "10"}),
    ("28_spread100", {"拡散": "100"}),
    ("29_strength100", {"強さ": "100.00"}),
    ("30_threshold0", {"しきい値": "0.0"}),
    ("31_threshold50", {"しきい値": "50.0"}),
    ("32_light_only", {"光成分のみ": "1"}),
    ("33_normal_spread100", {"形状": "通常", "拡散": "100"}),
    ("34_normal_blur10", {"形状": "通常", "ぼかし": "10"}),
    ("35_normal_ratio50", {"形状": "通常", "比率": "50.0"}),
)
#: 発光の項目を 1 つずつ振った見本（点 1 つ #597）
LIGHT_VARIANTS: tuple[tuple[str, dict[str, str]], ...] = (
    ("10_dot", {}),
    ("11_dot_spread50", {"拡散": "50"}),
    ("12_dot_spread500", {"拡散": "500"}),
    ("13_dot_strength50", {"強さ": "50.0"}),
    ("14_dot_strength200", {"強さ": "200.0"}),
    ("15_dot_threshold50", {"しきい値": "50.0"}),
    ("16_dot_threshold0", {"しきい値": "0.0"}),
)
#: 色ずれの種類（#602） 本体の文字列から拾った 6 つ
SHIFT_KINDS = ("赤緑A", "赤青A", "緑青A", "赤緑B", "赤青B", "緑青B")
SHIFT_VARIANTS: tuple[tuple[str, dict[str, str]], ...] = (
    ("10_angle0", {"角度": "0.00"}),
    ("11_angle45", {"角度": "45.00"}),
    ("12_width20", {"ずれ幅": "20.0"}),
    ("13_strength50", {"強さ": "50"}),
    ("14_kindB_angle0", {"色ずれの種類": "赤緑B", "角度": "0.00"}),
    ("15_width20_B", {"色ずれの種類": "赤緑B", "ずれ幅": "20.0"}),
)
#: ノイズの種類（#598） 本体の文字列に Type6 まで並ぶ
NOISE_KINDS = ("Type1", "Type2", "Type3", "Type4", "Type5", "Type6")
NOISE_VARIANTS: tuple[tuple[str, dict[str, str]], ...] = (
    ("20_periodx3", {"周期X": "3.00"}),
    ("21_periody3", {"周期Y": "3.00"}),
    ("22_period10", {"周期X": "10.00", "周期Y": "10.00"}),
    ("23_period_half", {"周期X": "0.50", "周期Y": "0.50"}),
    ("24_bright", {"合成モード": "明るさと乗算"}),
    ("25_strength50", {"強さ": "50.0"}),
    ("26_threshold50", {"しきい値": "50.0"}),
    ("27_seed1", {"シード": "1"}),
    ("28_type3_period10", {"ノイズの種類": "Type3", "周期X": "10.00", "周期Y": "10.00"}),
    ("29_type5_period10", {"ノイズの種類": "Type5", "周期X": "10.00", "周期Y": "10.00"}),
)


def probes_fifth(folder: Path) -> tuple[Probe, ...]:
    """5 回目（#460） 写したフィルタの既定の項目と、移動方法

    項目はどれも AviUtl2 が名前だけの効果を保存したときに埋める既定の値（全部入りの .aup2）
    既定のまま Sashimono と絵が合うかと、値を変えたときに AviUtl2 で何が変わるかを並べる
    """
    patches = (folder / "patches.png").resolve()
    dots = (folder / "dots.png").resolve()
    dot = (folder / "dot.png").resolve()
    d = FIFTH_DEFAULTS
    white = square(300)
    found: list[Probe] = []

    def add(name: str, subject: list[str], block: list[str], length: int = LENGTH) -> None:
        found.append(Probe(name, single(subject, block, draw()), length))

    add("f5cc01_default", image(patches), d["色調補正"])
    add("f5cc02_bright_sat", image(patches), _with(d["色調補正"], 明るさ="180.00"))
    add("f5cc03_bright_nosat", image(patches), _with(d["色調補正"], 明るさ="180.00", 飽和する="0"))
    add("f5cc04_chroma_yuv", image(patches), _with(d["色調補正"], 彩度="50.00"))
    add("f5cc05_chroma_rgb", image(patches), _with(d["色調補正"], 彩度="50.00", 色空間="RGB"))
    add("f5mk01_default", white, d["マスク"])
    add("f5mk02_size200", white, _with(d["マスク"], サイズ="200"))
    add("f5lb01_default", image(dot), _with(d["レンズブラー"], 範囲="20"))
    moving = draw()
    moving[1] = "X=-400.00,400.00,直線移動,0"
    found.append(
        Probe("f5mb01_default", single(square(100), d["モーションブラー"], moving), FIFTH_LENGTH)
    )
    found.append(
        Probe(
            "f5mb02_interval3",
            single(square(100), _with(d["モーションブラー"], 間隔="3.00"), moving),
            FIFTH_LENGTH,
        )
    )
    add("f5gl01_default", image(dots), d["グロー"])
    add("f5gl02_ratio50", image(dots), _with(d["グロー"], 比率="50.0"))
    add("f5gl03_angle0", image(dots), _with(d["グロー"], 角度="0.00"))
    add("f5gl04_blur10", image(dots), _with(d["グロー"], ぼかし="10"))
    # 光の形と広がりは点 1 つで読む（#597） 点が並ぶと隣の光と重なり、届く距離が読めない
    glow = d["グロー"]
    for index, shape in enumerate(GLOW_SHAPES, start=5):
        add(f"f5gl{index:02d}_shape_{index - 5}", image(dot), _with(glow, 形状=shape))
    for name, changes in GLOW_VARIANTS:
        add(f"f5gl{name}", image(dot), _with(glow, **changes))
    add("f5hk01_default", image(dots), d["発光"])
    add("f5hk02_spread50", image(dots), _with(d["発光"], 拡散="50"))
    for name, changes in LIGHT_VARIANTS:
        add(f"f5hk{name}", image(dot), _with(d["発光"], **changes))
    add("f5hk20_square", square(100), d["発光"])
    add("f5gl40_square", square(100), glow)
    add("f5cs01_default", white, d["色ずれ"])
    # 色ずれの種類は本体の文字列に並ぶ 6 つ（#602） 白い四角なら 3 つの色がどちらへ動くかが見える
    for index, kind in enumerate(SHIFT_KINDS, start=2):
        add(f"f5cs{index:02d}_kind_{index - 2}", white, _with(d["色ずれ"], 色ずれの種類=kind))
    for name, changes in SHIFT_VARIANTS:
        add(f"f5cs{name}", white, _with(d["色ずれ"], **changes))
    add("f5ck01_default", image(patches), d["カラーキー"])
    add("f5ck02_luma0", image(patches), _with(d["カラーキー"], 輝度範囲="0"))
    add("f5ed01_default", white, d["エッジ抽出"])
    add("f5ed02_noluma", white, _with(d["エッジ抽出"], 輝度エッジを抽出="0"))
    add("f5ed03_alpha", white, _with(d["エッジ抽出"], 輝度エッジを抽出="0", 透明度エッジを抽出="1"))
    add("f5pc01_default", image(patches), d["極座標変換"])
    add("f5pc02_zoom200", image(patches), _with(d["極座標変換"], 拡大率="200.00"))
    add("f5nz01_default", white, d["ノイズ"])
    add("f5nz02_period3", white, _with(d["ノイズ"], 周期X="3.00", 周期Y="3.00"))
    # 乱数なので画素ではなく明るさの散らばりと粒の大きさで比べる（#598）
    for index, kind in enumerate(NOISE_KINDS, start=3):
        add(f"f5nz{index:02d}_type_{index - 3}", white, _with(d["ノイズ"], ノイズの種類=kind))
    for name, changes in NOISE_VARIANTS:
        add(f"f5nz{name}", white, _with(d["ノイズ"], **changes))
    add("f5nz40_patches", image(patches), d["ノイズ"])
    add("f5nz41_patches_bright", image(patches), _with(d["ノイズ"], 合成モード="明るさと乗算"))
    # 合成モードは黒の上では見分けられない（アルファ値を掛けても明るさを掛けても同じ暗さ）
    # 灰の板の上に重ね、透けて灰が見えるか暗くなるかで読む
    grey = [square(1000, "808080"), draw()]
    for name, mode in (("42_over_alpha", "アルファ値と乗算"), ("43_over_bright", "明るさと乗算")):
        found.append(
            Probe(f"f5nz{name}", (grey, [white, _with(d["ノイズ"], 合成モード=mode), draw()]))
        )
    # 粒の大きさは広い所で自己相関を取る 300 の四角では周期 1 の粒が数個しか入らない
    for index, kind in enumerate(NOISE_KINDS):
        add(f"f5nz{50 + index}_wide_{index}", square(800), _with(d["ノイズ"], ノイズの種類=kind))
    # 色ずれの A と B は白い不透明な四角では同じ絵になった 半透明と色のある絵で分かれるかを見る
    faint = draw()
    faint[faint.index("透明度=0.00")] = "透明度=50.00"
    for kind in ("赤緑A", "赤緑B"):
        tag = "a" if kind.endswith("A") else "b"
        found.append(
            Probe(
                f"f5cs20_faint_{tag}", single(white, _with(d["色ずれ"], 色ずれの種類=kind), faint)
            )
        )
        add(
            f"f5cs21_patches_{tag}",
            image(patches),
            _with(d["色ずれ"], 色ずれの種類=kind, ずれ幅="20.0"),
        )
        found.append(
            Probe(
                f"f5cs22_over_{tag}",
                (grey, [white, _with(d["色ずれ"], 色ずれの種類=kind, ずれ幅="20.0"), draw()]),
            )
        )
    # 発光は点 1 つでは暗すぎて 8 ビットに丸まる 四角で強さとしきい値と拡散を振る
    for name, changes in (
        ("21_square_strength50", {"強さ": "50.0"}),
        ("22_square_strength200", {"強さ": "200.0"}),
        ("23_square_threshold50", {"しきい値": "50.0"}),
        ("24_square_spread50", {"拡散": "50"}),
        ("25_square_spread500", {"拡散": "500"}),
        ("26_square_tint", {"光色": "ff0000"}),
    ):
        add(f"f5hk{name}", square(100), _with(d["発光"], **changes))
    add("f5hk27_patches", image(patches), _with(d["発光"], しきい値="30.0"))
    for name, changes in (
        ("41_cross6_ratio50", {"形状": "クロス(6本)", "比率": "50.0"}),
        ("42_cross8_ratio50", {"形状": "クロス(8本)", "比率": "50.0"}),
        ("43_line_ratio50", {"形状": "ライン", "比率": "50.0"}),
        ("44_line_angle0", {"形状": "ライン", "角度": "0.00"}),
        ("45_tint", {"光色": "ff0000"}),
        ("46_normal_angle0", {"形状": "通常", "角度": "0.00"}),
    ):
        add(f"f5gl{name}", image(dot), _with(glow, **changes))
    # 大きな四角の光は点から測った光の半分ほどだった 透けた周りか大きさのどちらで決まるかを見る
    add("f5gl50_square200", square(200), glow)
    add("f5gl51_square50", square(50), glow)
    add("f5gl52_square_image", image(folder / "square_on_black.png"), glow)
    add("f5gl53_circle", circle(13), glow)
    add("f5gl54_square_normal", square(100), _with(glow, 形状="通常"))
    add("f5gl47_patches", image(patches), _with(glow, しきい値="30.0"))
    add("f5gl48_patches_normal", image(patches), _with(glow, しきい値="30.0", 形状="通常"))
    for key, name in (
        ("振動", "f5an01_shake"),
        ("震える", "f5an02_tremble"),
        ("砕け散る", "f5an03_crash"),
        ("点滅", "f5an04_blink"),
        ("リール回転", "f5an05_reel"),
        ("粒子化", "f5an06_particles"),
    ):
        add(name, square(100), d[key], FIFTH_LENGTH)
    add(
        "f5an07_blink_fast",
        square(100),
        _with(d["点滅"], 点灯速度="0.0", 消灯速度="0.0"),
        FIFTH_LENGTH,
    )
    add("f5an08_reel_noblur", square(100), _with(d["リール回転"], ブラー="0.0"), FIFTH_LENGTH)
    for name, values, frames in FIFTH_MOVEMENTS:
        moved = draw()
        moved[1] = f"X={values}"
        found.append(
            Probe(name, ([[HEADER, f"#frames={frames}"], square(60), moved],), FIFTH_LENGTH)
        )
    return tuple(found)


#: 6 回目（#594）の既定の並び AviUtl2 v2.1.6a に名前だけ書いて保存させた全部入りの .aup2 から写した
SIXTH_DEFAULTS: dict[str, list[str]] = {
    "拡張色設定": filter_block("拡張色設定", R="255", G="255", B="255", Group="1"),
    "ライト": filter_block("ライト", 強さ="100.0", 拡散="25", 比率="0.0", 逆光="0", 色="ffffff"),
    "簡易変形": filter_block("簡易変形", 時間経過="0.0", 分割数="30", 座標=""),
    "メッシュ変形": filter_block(
        "メッシュ変形", 変形率="100.0", 横格子点="5", 縦格子点="5", 分割数="50", 座標=""
    ),
    "ノイズ除去": filter_block("ノイズ除去", 強さ="100.0", 範囲="2", しきい値="20"),
    "インターレース解除": filter_block("インターレース解除", 解除方法="奇数"),
    "オフスクリーン描画": filter_block("オフスクリーン描画"),
    "スクリプト制御": filter_block("スクリプト制御", スクリプト=""),
    "クリッピング": filter_block(
        "クリッピング", 上="0", 下="0", 左="0", 右="0", 中心の位置を変更="0"
    ),
    "縁取り": filter_block("縁取り", サイズ="5", ぼかし="5", 縁色="ffffff", パターン画像=""),
    "反転": filter_block(
        "反転", 上下反転="0", 左右反転="0", 輝度反転="0", 色相反転="0", 透明度反転="0"
    ),
    "ルミナンスキー": filter_block(
        "ルミナンスキー", 基準輝度="2048", 輝度範囲="512", モード="暗い部分を透過"
    ),
}


def _points(*values: float) -> str:
    """座標の欄の書き方 AviUtl2 が書く数の並び（``,`` 区切り）"""
    return ",".join(f"{value:g}" for value in values)


def _grid(columns: int, rows: int, half: float = 150.0) -> list[list[float]]:
    """格子の点の既定の位置 左上から行ごと（AviUtl2 の Y は下が正）"""
    return [
        [-half + 2 * half * column / (columns - 1), -half + 2 * half * row / (rows - 1)]
        for row in range(rows)
        for column in range(columns)
    ]


def probes_sixth(folder: Path) -> tuple[Probe, ...]:
    """6 回目（#594） 写す先の無かった 8 つのフィルタ

    拡張色設定 ライト ノイズ除去 インターレース解除 は絵の色を、簡易変形 メッシュ変形 は升目の絵の
    曲がり方を、オフスクリーン描画 は後ろのフィルタが置いた後の絵に掛かるかを、スクリプト制御 は
    1 行の Lua が ``obj`` をどう動かすかを読む 座標の欄の書き方は数の並びと ``{}`` の両方を置き、
    AviUtl2 が変形して描いた方を書き方として読む
    """
    d = SIXTH_DEFAULTS
    patches = image((folder / "patches.png").resolve())
    greys = image((folder / "greys.png").resolve())
    checker = image((folder / "checker.png").resolve())
    noisy = image((folder / "noisy.png").resolve())
    steps = image((folder / "steps.png").resolve())
    impulse = image((folder / "impulse.png").resolve())
    fields = image((folder / "fields.png").resolve())
    luma = image((folder / "luma.png").resolve())
    primaries = image((folder / "primaries.png").resolve())
    grey = square(300, "808080")
    white = square(200)
    found: list[Probe] = []

    def add(
        name: str, subject: list[str], *blocks: list[str], placed: list[str] | None = None
    ) -> None:
        found.append(Probe(name, single(subject, *blocks, placed or draw())))

    ex = d["拡張色設定"]
    add("f6ex01_default", patches, ex)
    add("f6ex02_red", patches, _with(ex, G="0", B="0"))
    add("f6ex03_half", patches, _with(ex, R="128", G="128", B="128"))
    add("f6ex04_mixed", patches, _with(ex, R="200", G="100", B="50"))
    add("f6ex05_square_mixed", white, _with(ex, R="200", G="100", B="50"))
    add("f6ex06_black", patches, _with(ex, R="0", G="0", B="0"))
    add("f6ex07_greys_red", greys, _with(ex, G="0", B="0"))
    add("f6ex08_greys_mixed", greys, _with(ex, R="200", G="100", B="50"))

    lt = d["ライト"]
    add("f6lt01_default", grey, lt)
    add("f6lt02_patches", patches, lt)
    add("f6lt03_back", grey, _with(lt, 逆光="1"))
    add("f6lt04_ratio50", grey, _with(lt, 比率="50.0"))
    add("f6lt05_ratio100", grey, _with(lt, 比率="100.0"))
    add("f6lt06_ratio_neg50", grey, _with(lt, 比率="-50.0"))
    add("f6lt07_spread100", grey, _with(lt, 拡散="100"))
    add("f6lt08_spread0", grey, _with(lt, 拡散="0"))
    add("f6lt09_strength50", grey, _with(lt, 強さ="50.0"))
    add("f6lt10_strength200", grey, _with(lt, 強さ="200.0"))
    add("f6lt11_red", grey, _with(lt, 色="ff0000"))
    add("f6lt12_back_spread100", grey, _with(lt, 逆光="1", 拡散="100"))
    add("f6lt13_patches_back", patches, _with(lt, 逆光="1"))

    dn = d["ノイズ除去"]
    add("f6dn01_default", noisy, dn)
    add("f6dn02_range5", noisy, _with(dn, 範囲="5"))
    add("f6dn03_threshold50", noisy, _with(dn, しきい値="50"))
    add("f6dn04_threshold5", noisy, _with(dn, しきい値="5"))
    add("f6dn05_strength50", noisy, _with(dn, 強さ="50.0"))
    add("f6dn06_steps", steps, dn)
    add("f6dn07_steps_threshold50", steps, _with(dn, しきい値="50"))
    add("f6dn08_impulse", impulse, dn)
    add("f6dn09_impulse_range5", impulse, _with(dn, 範囲="5"))

    il = d["インターレース解除"]
    for index, manner in enumerate(("奇数", "偶数", "二重化"), start=1):
        add(f"f6il{index:02d}_{index}", fields, _with(il, 解除方法=manner))
    add("f6il04_odd_shift", fields, il, placed=draw(y=1.0))

    sd = d["簡易変形"]
    moved = _points(-200, -200, 150, -150, 150, 150, -150, 150)
    trapezoid = _points(-60, -150, 60, -150, 150, 150, -150, 150)
    identity = _points(-150, -150, 150, -150, 150, 150, -150, 150)
    add("f6sd01_default", checker, sd)
    add("f6sd02_comma", checker, _with(sd, 座標=moved))
    add("f6sd03_brace", checker, _with(sd, 座標="{" + moved + "}"))
    add("f6sd04_trapezoid", checker, _with(sd, 座標=trapezoid))
    add("f6sd05_trapezoid_div1", checker, _with(sd, 座標=trapezoid, 分割数="1"))
    add("f6sd06_two_t50", checker, _with(sd, 座標=identity + "," + trapezoid, 時間経過="50.0"))
    add("f6sd07_two_t100", checker, _with(sd, 座標=identity + "," + trapezoid, 時間経過="100.0"))
    add("f6sd08_patches", patches, _with(sd, 座標=_points(-150, -50, 150, -80, 150, 50, -150, 80)))
    # 座標を 16 個並べると 2 組の四隅になる 時間経過 の効き方は 1 コマの絵では読めなかったので、
    # 60 フレームの見本でコマごとに外形を追う（2 回目）
    for name, progress in (("f6sd10_two_t0", "0.0"), ("f6sd11_two_t50", "50.0")):
        found.append(
            Probe(
                name,
                single(
                    checker, _with(sd, 座標=identity + "," + trapezoid, 時間経過=progress), draw()
                ),
                FIFTH_LENGTH,
            )
        )
    # 動かない 時間経過 では 2 組目へ寄らず、0 から 100 へ動かすと値のとおりに寄った 始まりの値から
    # 数えるのか、値そのものかを 50 から 100 と 100 から 0 で分ける（3 回目）
    for name, track in (
        ("f6sd12_two_track", "0.0,100.0,直線移動,0"),
        ("f6sd13_two_track_half", "50.0,100.0,直線移動,0"),
        ("f6sd14_two_track_back", "100.0,0.0,直線移動,0"),
    ):
        found.append(
            Probe(
                name,
                single(checker, _with(sd, 座標=identity + "," + trapezoid, 時間経過=track), draw()),
                FIFTH_LENGTH,
            )
        )
    # 拡張色設定 は画像に効かず、図形の色だけを変えた（1 回目） 文字・色の付いた図形・ぼかしの
    # 前後で効くかを見る
    blur = filter_block("ぼかし", 範囲="20", 縦横比="0.00", 光の強さ="0.0", サイズ固定="0")
    add("f6ex10_text", text("H"), _with(ex, R="200", G="100", B="50"))
    add("f6ex11_red_square", square(200, "ff0000"), _with(ex, R="0", G="0", B="255"))
    add("f6ex12_after_blur", white, blur, _with(ex, R="200", G="100", B="50"))
    add("f6ex13_before_blur", white, _with(ex, R="200", G="100", B="50"), blur)
    circle = [*square(200)[:1], "図形の種類=円", *square(200)[2:]]
    add("f6ex14_circle", circle, _with(ex, R="0", G="255", B="0"))
    add(
        "f6ex15_after_clip",
        white,
        _with(d["クリッピング"], 上="20"),
        _with(ex, R="200", G="100", B="50"),
    )

    ms = d["メッシュ変形"]
    three = _grid(3, 3)
    three[4] = [60.0, -50.0]
    corner = _grid(3, 3)
    corner[2] = [220.0, -220.0]
    five = _grid(5, 5)
    five[8] = [125.0, -125.0]
    wide = _grid(3, 2)
    wide[1] = [0.0, -220.0]

    def mesh(points: list[list[float]], columns: int, rows: int, **changes: str) -> list[str]:
        flat = [value for point in points for value in point]
        return _with(ms, 横格子点=str(columns), 縦格子点=str(rows), 座標=_points(*flat), **changes)

    add("f6ms01_default", checker, ms)
    add("f6ms02_3x3", checker, mesh(three, 3, 3))
    add("f6ms03_3x3_rate50", checker, mesh(three, 3, 3, 変形率="50.0"))
    add("f6ms04_3x3_div1", checker, mesh(three, 3, 3, 分割数="1"))
    add("f6ms05_5x5", checker, mesh(five, 5, 5))
    add("f6ms06_3x3_corner", checker, mesh(corner, 3, 3))
    add("f6ms07_3x2", checker, mesh(wide, 3, 2))
    # 分割数 が格子の升ごとか全体かと、割った小升の三角の向きを読む（3 回目）
    add("f6ms08_3x3_div2", checker, mesh(three, 3, 3, 分割数="2"))
    add("f6ms09_3x3_div4", checker, mesh(three, 3, 3, 分割数="4"))
    add("f6sd15_trapezoid_div2", checker, _with(sd, 座標=trapezoid, 分割数="2"))
    add("f6sd16_trapezoid_div4", checker, _with(sd, 座標=trapezoid, 分割数="4"))

    # 奇数の大きさの絵の置き方（3 回目） 1 画素の升目は、半画素ずれて置かれると灰に混ざる
    # 位置の端数で、どの画素の格子へ寄せるかを読む
    fine_odd = image((folder / "fine101.png").resolve())
    fine_even = image((folder / "fine100.png").resolve())
    add("f6pl01_odd", fine_odd)
    add("f6pl02_even", fine_even)
    add("f6pl03_odd_quarter", fine_odd, placed=draw(x=0.25, y=0.25))
    add("f6pl04_odd_half", fine_odd, placed=draw(x=0.5, y=0.5))
    add("f6pl05_even_half", fine_even, placed=draw(x=0.5, y=0.5))
    add("f6pl06_odd_minus_half", fine_odd, placed=draw(x=-0.5, y=-0.5))

    of = d["オフスクリーン描画"]
    clip = _with(d["クリッピング"], 上="60")
    edge = _with(d["縁取り"], サイズ="20", ぼかし="0", 縁色="ff0000")
    turned = _with(draw(), Z軸回転="45.00")
    shrunk = draw(x=300.0, zoom=50.0)
    faint = _with(draw(x=200.0), 透明度="50.00")
    add("f6of01_clip_base", white, clip, placed=turned)
    add("f6of02_clip_off", white, of, clip, placed=turned)
    add("f6of03_clip_then_off", white, clip, of, placed=turned)
    add("f6of04_edge_base", white, edge, placed=shrunk)
    add("f6of05_edge_off", white, of, edge, placed=shrunk)
    add("f6of06_alpha_off", white, of, placed=faint)
    add("f6of07_side_off", white, of, _with(d["クリッピング"], 左="1000"), placed=draw(x=300.0))
    add("f6of08_side_base", white, _with(d["クリッピング"], 左="1000"), placed=draw(x=300.0))

    sc = d["スクリプト制御"]
    for name, script in (
        ("f6sc01_ox", "obj.ox=200"),
        ("f6sc02_zoom_rot", "obj.zoom=0.5 obj.rz=30"),
        ("f6sc03_alpha", "obj.alpha=0.5"),
        ("f6sc04_effect", 'obj.effect("縁取り","サイズ",20,"縁色",0xff0000)'),
        ("f6sc05_draw", "obj.draw(-300,0) obj.draw(300,0)"),
        ("f6sc06_lines", "obj.ox=100\\nobj.oy=-100"),
        ("f6sc07_track", "obj.ox=obj.x+obj.w"),
        # 渡さなかった項目の既定（PR #649 の 6 回目の後） 上下だけを渡した 反転 と、何も渡さない
        # ぼかし 上下だけなら左右は裏返らず、ぼかしは 範囲 5 で掛かるかを読む
        ("f6sc08_flip_v", 'obj.effect("反転","上下反転",1)'),
        ("f6sc09_blur_default", 'obj.effect("ぼかし")'),
    ):
        add(name, patches if name == "f6sc08_flip_v" else white, _with(sc, スクリプト=script))
    # 透明度反転 を オフスクリーン描画 の後ろで掛けると、絵の外（画面の残り）も入れ替わるか
    alpha = _with(sc, スクリプト='obj.effect("反転","透明度反転",1)')
    add("f6sc10_off_alpha", white, of, alpha)
    add("f6sc11_alpha", white, alpha)
    add("f6iv01_alpha", white, _with(d["反転"], 透明度反転="1"))
    add("f6iv02_off_alpha", white, of, _with(d["反転"], 透明度反転="1"))
    # クリッピング の後ろの 透明度反転（PR #649 の 7 回目の後） 切った所が透明のままか、
    # 白く不透明になるか（オフスクリーン描画の後ろの画面の残りと同じか）を読む
    cut = _with(clip, 上="0", 左="60")
    add("f6ci01_crop_alpha", white, cut, _with(d["反転"], 透明度反転="1"))
    add("f6ci02_crop_lua_alpha", white, cut, alpha)
    add(
        "f6ci03_lua_crop_alpha",
        white,
        _with(
            sc, スクリプト='obj.effect("クリッピング","左",60) obj.effect("反転","透明度反転",1)'
        ),
    )
    # ルミナンスキー の 基準輝度 と 輝度範囲 の単位 白・中間の灰・暗い灰の升で抜け方を読む
    # 黒の地へ書き出すので、黒の升は抜けても残っても同じに見える 暗い升は 40 にした
    lk = d["ルミナンスキー"]
    add("f6lk01_default", luma, lk)
    add("f6lk02_lua_default", luma, _with(sc, スクリプト='obj.effect("ルミナンスキー")'))
    add("f6lk03_bright_out", luma, _with(lk, モード="明るい部分を透過"))
    add("f6lk04_low", luma, _with(lk, 基準輝度="1024"))
    add("f6lk05_wide", luma, _with(lk, 輝度範囲="2048"))
    # 色の重み 赤・緑・青の升 抜ける幅を広げ、残る量が輝度にまっすぐ比べられる所で読む
    # 範囲 2048 なら 輝度 / 2048、基準と範囲が 4096 なら 輝度 / 4096 だけ残る
    add("f6lk06_rgb_wide", primaries, _with(lk, 輝度範囲="2048"))
    add("f6lk07_rgb_full", primaries, _with(lk, 基準輝度="4096", 輝度範囲="4096"))
    return tuple(found)


def checker_png(size: int = 300, cell: int = 30) -> bytes:
    """白と灰の升目 変形の曲がり方を升の線で読む 外の黒と見分けるため黒は使わない"""
    ys, xs = np.mgrid[0:size, 0:size]
    light = ((xs // cell) + (ys // cell)) % 2 == 0
    pixels = np.where(light[..., None], 255, 100).astype(np.uint8).repeat(3, axis=2)
    return _png(size, size, b"".join(b"\x00" + pixels[y].tobytes() for y in range(size)))


#: ノイズ除去の見本の帯の揺れ幅（左から） 0 は揺れの無い帯で、変わらないことを見る
NOISE_SPREADS = (0, 4, 8, 16, 32, 64)


def noisy_png(width: int = 600, height: int = 200) -> bytes:
    """灰 128 に帯ごとの揺れ幅の一様な乱数を足した絵 揺れは種を決めて毎回同じにする"""
    generator = np.random.default_rng(594)
    band = width // len(NOISE_SPREADS)
    pixels = np.full((height, width), 128.0)
    for index, spread in enumerate(NOISE_SPREADS):
        part = generator.uniform(-spread, spread, (height, band))
        pixels[:, index * band : (index + 1) * band] += part
    grey = np.clip(np.round(pixels), 0, 255).astype(np.uint8)[..., None].repeat(3, axis=2)
    return _png(width, height, b"".join(b"\x00" + grey[y].tobytes() for y in range(height)))


#: 段の明るさ 隣との差が 5 から 30 まで 5 ずつ増える しきい値と比べる差の測り方を読む
STEP_LEVELS = (100, 105, 115, 130, 150, 175, 205)


def steps_png(width: int = 70, height: int = 100) -> bytes:
    row = b"".join(bytes((level, level, level)) * width for level in STEP_LEVELS)
    return _png(width * len(STEP_LEVELS), height, (b"\x00" + row) * height)


def impulse_png(size: int = 101, base: int = 128, peak: int = 146) -> bytes:
    """灰の真ん中の 1 画素だけ少し明るい絵 しきい値より小さい差なので、ならす重みの形が出る"""
    pixels = np.full((size, size, 3), base, np.uint8)
    pixels[size // 2, size // 2] = peak
    return _png(size, size, b"".join(b"\x00" + pixels[y].tobytes() for y in range(size)))


def fine_png(size: int) -> bytes:
    """1 画素ごとに白と灰が入れ替わる升目 置いた位置が画素の格子からずれると、混ざって平らになる"""
    ys, xs = np.mgrid[0:size, 0:size]
    pixels = np.where(((xs + ys) % 2 == 0)[..., None], 255, 100).astype(np.uint8).repeat(3, axis=2)
    return _png(size, size, b"".join(b"\x00" + pixels[y].tobytes() for y in range(size)))


def fields_png(width: int = 300, height: int = 200) -> bytes:
    """偶数の行は赤（明るさが下へ増える）、奇数の行は青（緑が下へ増える）

    どちらの行を残し、抜いた行を何で埋めたか（上下の平均か写しか）を色で読む
    """
    pixels = np.zeros((height, width, 3), np.uint8)
    ramp = (np.arange(height) * 255 // (height - 1)).astype(np.uint8)
    for y in range(height):
        if y % 2 == 0:
            pixels[y, :, 0] = ramp[y]
        else:
            pixels[y, :, 1] = ramp[y]
            pixels[y, :, 2] = 255
    return _png(width, height, b"".join(b"\x00" + pixels[y].tobytes() for y in range(height)))


#: カラーキーの升の基準色 3 色とも上下に 100 ほど余りがあり、升をどちらへずらしても飽和しない
KEY_BASE = (140, 100, 120)
#: カラーキーの升 1 つの大きさ（画素）
KEY_PATCH = 24
#: 升の並びのずらし幅（8 ビットの段 輝度の行は 3 色へ同じ量 色差の行は BT.601 の Cb か Cr の量）
KEY_STEPS = tuple(range(-40, 45, 5))
#: 行ごとの 1 段あたりの RGB の動き 輝度・Cb・Cr・Cb と Cr を同じだけ
#: 色差の行は Y と残りの色差を動かさない向き（BT.601） BT.709 で測る効き方なら、Cb と Cr の
#: 行にわずかな輝度の動きが乗るので、行どうしの抜け方の違いから行列も見分けられる
KEY_ROWS: tuple[tuple[float, float, float], ...] = (
    (1.0, 1.0, 1.0),
    (0.0, -0.344136, 1.772),
    (1.402, -0.714136, 0.0),
    (1.402, -1.058272, 1.772),
)


def key_grid_png() -> bytes:
    """カラーキーの升の並び 行は :data:`KEY_ROWS` の向き、列は :data:`KEY_STEPS` のずらし"""
    width = KEY_PATCH * len(KEY_STEPS)
    height = KEY_PATCH * len(KEY_ROWS)
    pixels = np.zeros((height, width, 3), np.uint8)
    for row, direction in enumerate(KEY_ROWS):
        for column, step in enumerate(KEY_STEPS):
            colour = [
                min(max(round(base + step * part), 0), 255)
                for base, part in zip(KEY_BASE, direction, strict=True)
            ]
            pixels[
                row * KEY_PATCH : (row + 1) * KEY_PATCH,
                column * KEY_PATCH : (column + 1) * KEY_PATCH,
            ] = colour
    rows = [b"\x00" + pixels[y].tobytes() for y in range(height)]
    return _png(width, height, b"".join(rows))


def solid_png(width: int, height: int, colour: tuple[int, int, int] = (255, 255, 255)) -> bytes:
    """一色の四角 極座標変換の外形を辺の長さごとに測る"""
    return _png(width, height, (b"\x00" + bytes(colour) * width) * height)


#: 極座標変換の模様 上の半分は左から赤・緑・青、下の半分は同じ並びの半分の明るさ
POLAR_COLOURS = ((255, 0, 0), (0, 255, 0), (0, 0, 255))


def polar_pattern_png(width: int = 300, height: int = 100) -> bytes:
    """巻いた向き（角度がどちらへ進むか）と、上下のどちらが外へ来るかを読む模様"""
    pixels = np.zeros((height, width, 3), np.uint8)
    third = width // len(POLAR_COLOURS)
    for index, colour in enumerate(POLAR_COLOURS):
        pixels[: height // 2, index * third : (index + 1) * third] = colour
        pixels[height // 2 :, index * third : (index + 1) * third] = [c // 2 for c in colour]
    rows = [b"\x00" + pixels[y].tobytes() for y in range(height)]
    return _png(width, height, b"".join(rows))


#: レンズブラーの 形状 に試す名前 本体の一覧は見えないので、図形の種類の名前を当てて絵が
#: 円と変わる物を拾う 変わらなければ本体が知らない名前として円で描いたと見る
LENS_SHAPES = ("四角形", "六角形", "五角形", "三角形", "八角形", "星型")

#: カラーキー・極座標変換・ブラー（#599 #601 #603）の時間で変わる見本の長さ
KPB_LENGTH = 60


def probes_key_polar_blur(folder: Path) -> tuple[Probe, ...]:
    """カラーキー・極座標変換・レンズブラー・モーションブラーの効き方（#599 #601 #603）

    カラーキーは輝度と色差をずらした升を並べ、どこまで抜けるかを範囲の値ごとに読む
    極座標変換は辺の長さの違う四角の外形と、色を分けた模様の巻き方を読む
    レンズブラーは黒地の白い点と、透明な地の白い四角のぼけ方を光の強さごとに読む
    モーションブラーは速く動かした四角の尾の長さと段の数を、間隔と分解能ごとに読む
    """
    key = (folder / "key_grid.png").resolve()
    patches = (folder / "patches.png").resolve()
    pattern = (folder / "polar_pattern.png").resolve()
    dot = (folder / "dot.png").resolve()
    d = FIFTH_DEFAULTS
    found: list[Probe] = []

    def add(name: str, subject: list[str], block: list[str], length: int = LENGTH) -> None:
        found.append(Probe(name, single(subject, block, draw()), length))

    colour_key = _with(d["カラーキー"], 基準色="8c6478")
    add("kpbck01_default", image(key), colour_key)
    add("kpbck02_nofix", image(key), _with(colour_key, 境界補正="0"))
    add("kpbck03_luma0", image(key), _with(colour_key, 輝度範囲="0"))
    add("kpbck04_chroma0", image(key), _with(colour_key, 色差範囲="0"))
    add("kpbck05_l800_c200", image(key), _with(colour_key, 輝度範囲="800", 色差範囲="200"))
    add("kpbck06_l200_c800", image(key), _with(colour_key, 輝度範囲="200", 色差範囲="800"))
    add("kpbck07_unset", image(patches), _with(d["カラーキー"], 基準色=""))
    add("kpbck08_orange", image(patches), d["カラーキー"])

    for width, height in ((300, 100), (100, 300), (200, 200), (400, 100), (200, 50)):
        plain = (folder / f"solid_{width}x{height}.png").resolve()
        add(f"kpbpc_{width}x{height}", image(plain), d["極座標変換"])
    wide = (folder / "solid_300x100.png").resolve()
    add("kpbpc_zoom200", image(wide), _with(d["極座標変換"], 拡大率="200.00"))
    add("kpbpc_zoom50", image(wide), _with(d["極座標変換"], 拡大率="50.00"))
    add("kpbpc_core50", image(wide), _with(d["極座標変換"], 中心幅="50"))
    add("kpbpc_core25", image(wide), _with(d["極座標変換"], 中心幅="25"))
    add("kpbpc_core100", image(wide), _with(d["極座標変換"], 中心幅="100"))
    square_plain = (folder / "solid_200x200.png").resolve()
    add("kpbpc_core50_square", image(square_plain), _with(d["極座標変換"], 中心幅="50"))
    add("kpbpc_core50_pattern", image(pattern), _with(d["極座標変換"], 中心幅="50"))
    add("kpbpc_pattern", image(pattern), d["極座標変換"])
    add("kpbpc_pattern_turn90", image(pattern), _with(d["極座標変換"], 回転="90.00"))
    add("kpbpc_pattern_twist1", image(pattern), _with(d["極座標変換"], 渦巻="1.000"))

    lens = d["レンズブラー"]
    for strength in ("0.0", "10.0", "32.0", "60.0"):
        add(
            f"kpblb_dot_r20_s{strength[:-2]}", image(dot), _with(lens, 範囲="20", 光の強さ=strength)
        )
    add("kpblb_dot_r5_s32", image(dot), lens)
    add("kpblb_dot_r40_s32", image(dot), _with(lens, 範囲="40"))
    add("kpblb_square_r20_s0", square(200), _with(lens, 範囲="20", 光の強さ="0.0"))
    add("kpblb_square_r20_s32", square(200), _with(lens, 範囲="20"))
    add("kpblb_square_r20_fixed", square(200), _with(lens, 範囲="20", サイズ固定="1"))
    for index, shape in enumerate(LENS_SHAPES):
        add(f"kpblb_shape{index}", image(dot), _with(lens, 範囲="40", 形状=shape))

    # 1 フレームに 27 画素ほど進む 分解能の段が 3 画素ほどの刻みで見える速さ
    moving = draw()
    moving[1] = "X=-800.00,800.00,直線移動,0"
    turning = draw()
    turning[11] = "Z軸回転=0.00,720.00,直線移動,0"
    blur = d["モーションブラー"]
    for name, block in (
        ("kpbmb01_default", blur),
        ("kpbmb02_interval3", _with(blur, 間隔="3.00")),
        ("kpbmb03_interval05", _with(blur, 間隔="0.50")),
        ("kpbmb04_res3", _with(blur, 分解能="3")),
        ("kpbmb05_res30", _with(blur, 分解能="30")),
        ("kpbmb06_trail", _with(blur, 残像="1")),
    ):
        found.append(Probe(name, single(square(100), block, moving), KPB_LENGTH))
    bar = (folder / "solid_300x40.png").resolve()
    found.append(Probe("kpbmb07_turn", single(image(bar), blur, turning), KPB_LENGTH))
    return tuple(found)


def greys_png(levels: tuple[int, ...] = (0, 32, 64, 128, 192, 224, 255), size: int = 60) -> bytes:
    """一様な灰の升を横に並べた絵 レンズブラーで升の真ん中が変わらなければ一様な所は保たれる"""
    row = b"".join(bytes((value, value, value)) * size for value in levels)
    return _png(size * len(levels), size, (b"\x00" + row) * size)


def chosen(found: tuple[Probe, ...], only: str, *, crashing: bool = False) -> tuple[Probe, ...]:
    """``--only`` で選んだ見本 名前の頭で選ぶ（``fp05,fp31`` 空なら全部）

    AviUtl2 を起こすたびに自動控えが回るので、足した見本だけを書き出せるようにする
    AviUtl2 を落とす見本（:data:`CRASHING_PROBES`）は ``crashing`` のときだけ残す
    ``--only tc`` だけで並べると、案内どおりに開いた人の AviUtl2 が落ちる
    """
    if not crashing:
        found = tuple(probe for probe in found if not probe.name.startswith(CRASHING_PROBES))
    heads = tuple(head.strip() for head in only.split(",") if head.strip())
    if not heads:
        return found
    return tuple(probe for probe in found if probe.name.startswith(heads))


def _png(width: int, height: int, pixels: bytes) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(pixels))
        + chunk(b"IEND", b"")
    )


#: 色調補正の升の色 灰は真ん中、橙と青は彩度と色相の動きが見える色
PATCH_COLOURS = ((128, 128, 128), (200, 100, 50), (50, 150, 220))
#: 升 1 つの大きさ（画素）
PATCH = 100


#: ルミナンスキー の見本の升（白・中間の灰・暗い灰） 升の場所は :data:`PATCH_COLOURS` と同じ
LUMA_COLOURS = ((255, 255, 255), (128, 128, 128), (40, 40, 40))
#: ルミナンスキー の色の重みを読む升（赤・緑・青）
PRIMARY_COLOURS = ((255, 0, 0), (0, 255, 0), (0, 0, 255))


def patches_png(colours: tuple[tuple[int, int, int], ...] = PATCH_COLOURS) -> bytes:
    rows = []
    for _ in range(PATCH):
        row = b"".join(bytes(colour) * PATCH for colour in colours)
        rows.append(b"\x00" + row)
    return _png(PATCH * len(PATCH_COLOURS), PATCH, b"".join(rows))


def dots_png(
    width: int = 600, height: int = 300, span: int = 60, radius: int = 6, value: int = 255
) -> bytes:
    ys, xs = np.mgrid[0:height, 0:width]
    local_x = (xs % span) - span / 2
    local_y = (ys % span) - span / 2
    lit = (local_x**2 + local_y**2) <= radius**2
    pixels = np.where(lit[..., None], value, 0).astype(np.uint8).repeat(3, axis=2)
    rows = [b"\x00" + pixels[y].tobytes() for y in range(height)]
    return _png(width, height, b"".join(rows))


def square_on_black_png(size: int = 200, inner: int = 100) -> bytes:
    """不透明な黒の上の白い四角 図形の四角（周りが透明）と光り方を比べる"""
    pixels = np.zeros((size, size, 3), np.uint8)
    low = (size - inner) // 2
    pixels[low : low + inner, low : low + inner] = 255
    return _png(size, size, b"".join(b"\x00" + pixels[y].tobytes() for y in range(size)))


def blue_png() -> bytes:
    return _png(1, 1, b"\x00\x00\x00\xff")


def write_project(work: Path, chosen: tuple[Probe, ...]) -> dict[str, object]:
    """見本を並べた .aup2 と、見本の区間の一覧を書く"""
    target = work / "compare.aup2"
    out = [
        aviutl_compare._HEADER.format(
            file=target,
            width=aviutl_compare.WIDTH,
            height=aviutl_compare.HEIGHT,
            rate=aviutl_compare.FPS,
            audio_rate=aviutl_compare.AUDIO_RATE,
        )
    ]
    cases: list[dict[str, object]] = []
    number = 0
    scenes = any(probe.name.startswith(SCENE_PROBES) for probe in chosen)
    # シーン 1 の中身がルートの頭に置かれても重ならないよう、シーンの見本があれば頭を空ける
    cursor = SCENE_LEAD + GAP if scenes else 0
    for probe in chosen:
        end = cursor + probe.length - 1
        for layer, blocks in enumerate(probe.layers):
            if not blocks:
                continue
            out.append(f"[{number}]")
            out.append(f"layer={layer}")
            body = list(blocks)
            header: list[str] = []
            if body[0] and body[0][0] == HEADER:
                header = list(body[0][1:])
                body = body[1:]
            frames = next((line for line in header if line.startswith("#frames=")), None)
            if frames is not None:
                # 中間点つき 見本の中の相対のフレームを、並べた位置へずらして書く
                header.remove(frames)
                points = [cursor + int(part) for part in frames.removeprefix("#frames=").split(",")]
                out.append("frame=" + ",".join(str(point) for point in points))
            else:
                out.append(f"frame={cursor},{end}")
            out.extend(header)
            for index, block in enumerate(body):
                out.append(f"[{number}.{index}]")
                out.extend(block)
            number += 1
        cases.append(
            {"name": probe.name, "start": cursor, "length": probe.length, "layers": probe.layers}
        )
        cursor += probe.length + GAP
    # シーン 1 の節は、シーンを読む見本を並べたときだけ足す 書き方がまだ違っていて、中身が
    # ルートのシーンの頭に置かれる（#221） 足すと頭の 60 フレームの見本に動く四角が重なる
    if scenes:
        out.extend(scene_one(number))
    target.write_text("\n".join(out) + "\n", encoding="utf-8")
    manifest: dict[str, object] = {"cases": cases}
    (work / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8"
    )
    return manifest


def frame_count(manifest: dict[str, Any]) -> int:
    """並べたプロジェクトの長さ（フレーム） 最後の見本の終わりまで

    本数 x 6 で数えると、シーンの頭の空きや 60 フレームの見本の分が抜け、書き出す長さを
    短く案内する
    """
    cases = manifest["cases"]
    return max((int(case["start"]) + int(case["length"]) for case in cases), default=0)


def command_build(
    work: Path,
    only: str = "",
    *,
    third: bool = False,
    fourth: bool = False,
    fifth: bool = False,
    sixth: bool = False,
    key_polar_blur: bool = False,
    crashing: bool = False,
) -> int:
    if sum((third, fourth, fifth, sixth, key_polar_blur)) > 1:
        # 片方だけを黙って選ぶと、頼んだ見本の一部が無いプロジェクトを出して正常に終わる
        raise ValueError("--third と --fourth は同時に選べない")
    folder = work / "probes"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "patches.png").write_bytes(patches_png())
    (folder / "luma.png").write_bytes(patches_png(LUMA_COLOURS))
    (folder / "primaries.png").write_bytes(patches_png(PRIMARY_COLOURS))
    (folder / "dots.png").write_bytes(dots_png())
    (folder / "blue.png").write_bytes(blue_png())
    (folder / "greys.png").write_bytes(greys_png())
    (folder / "dot.png").write_bytes(dots_png(200, 200, 200, 6))
    (folder / "square_on_black.png").write_bytes(square_on_black_png())
    (folder / "grey_dot.png").write_bytes(dots_png(200, 200, 200, 6, value=128))
    for name, picture in (
        ("checker.png", checker_png),
        ("noisy.png", noisy_png),
        ("steps.png", steps_png),
        ("impulse.png", impulse_png),
        ("fields.png", fields_png),
    ):
        (folder / name).write_bytes(picture())
    (folder / "fine101.png").write_bytes(fine_png(101))
    (folder / "fine100.png").write_bytes(fine_png(100))
    (folder / "key_grid.png").write_bytes(key_grid_png())
    (folder / "polar_pattern.png").write_bytes(polar_pattern_png())
    for width, height in ((300, 100), (100, 300), (200, 200), (400, 100), (200, 50), (300, 40)):
        (folder / f"solid_{width}x{height}.png").write_bytes(solid_png(width, height))
    builder = (
        probes_sixth
        if sixth
        else probes_key_polar_blur
        if key_polar_blur
        else probes_fifth
        if fifth
        else probes_fourth
        if fourth
        else probes_third
        if third
        else probes
    )
    source = builder(folder)
    picked = chosen(source, only, crashing=crashing)
    if not picked:
        # 前に書いたプロジェクトを消す 残すと、--crashing で並べた落ちるプロジェクトを
        # 選び直しに失敗したあとでも案内どおりに開けてしまう
        for stale in ("compare.aup2", "manifest.json"):
            (work / stale).unlink(missing_ok=True)
        print(f"--only {only} に当たる見本がありません（時間制御は --crashing のときだけ）")
        return 1
    if any(probe.name.startswith(CRASHING_PROBES) for probe in picked):
        print("!!! AviUtl2 を落とすと分かっている見本（時間制御）を並べた 開くと落ちる")
    manifest = write_project(work, picked)
    print(f"{len(picked)} 本を並べた（{frame_count(manifest)} フレーム）")
    print(
        f"AviUtl2 で {work / 'compare.aup2'} を開き、{work / aviutl_compare.PNG_FOLDER} へ書き出す"
    )
    return 0


def object_text(blocks: Blocks, length: int = LENGTH) -> str:
    """1 レイヤーの見本を Sashimono の読み込みへ渡す ``.object`` の形 長さは見本の長さ"""
    frames = f"0,{length - 1}"
    if blocks and blocks[0] and blocks[0][0] == HEADER:
        marked = [line for line in blocks[0][1:] if line.startswith("#frames=")]
        if marked:
            frames = marked[0].removeprefix("#frames=")
        blocks = blocks[1:]
    lines = ["[Object]", f"frame={frames}"]
    for index, block in enumerate(blocks):
        lines.append(f"[Object.{index}]")
        lines.extend(block)
    return "\r\n".join(lines) + "\r\n"


def layer_objects(
    case: dict[str, Any], scratch: Path, rate: FrameRate, report: CompatibilityReport
) -> list[MappedObject]:
    """見本 1 本のレイヤーを Sashimono の読み込みで写す レイヤーは下から 1 番

    長さは見本ごとの長さ（時間で変わる見本は 60 フレーム） 決まった 6 フレームで書くと、
    6 フレームより後ろを比べるときに Sashimono の側だけ何も無い
    見出しの ``clipping.upper=1`` は読み込み（エイリアスの形）に無いので、ここでクリップへ移す
    移さないと、AviUtl2 が切り抜いた見本を Sashimono だけ切らずに描く
    """
    from dataclasses import replace

    from sashimono.compat.aviutl.exo import ExoFile, load_exo
    from sashimono.compat.aviutl.mapping import map_objects

    length = int(case.get("length", LENGTH))
    found: list[ExoObject] = []
    clipping: set[int] = set()
    for layer, blocks in enumerate(case["layers"]):
        path = scratch / f"{case['name']}_{layer}.object"
        path.write_bytes(object_text(blocks, length).encode("utf-8"))
        clipped = (
            bool(blocks)
            and bool(blocks[0])
            and blocks[0][0] == HEADER
            and (CLIP_UPPER in blocks[0][1:])
        )
        if clipped:
            clipping.add(layer + 1)
        header = blocks[0] if blocks and blocks[0] and blocks[0][0] == HEADER else []
        found += [
            replace(obj, layer=layer + 1, group_target=OFF_TARGET not in header)
            for obj in load_exo(path).objects
        ]
    # 入れ子のグループと音のグループは、ほかのレイヤーの物と合わせないと写せない
    return [
        replace(item, clip=replace(item.clip, clip_to_below=True))
        if item.layer in clipping
        else item
        for item in map_objects(ExoFile(objects=tuple(found), generation=2), rate, report=report)
    ]


def command_measure(work: Path) -> int:
    """AviUtl2 の書き出しと Sashimono の絵で、見本ごとの明るい外形と升の色を並べる"""
    from sashimono.core.model import ProjectSettings
    from sashimono.engine.render import FrameRenderer

    manifest = json.loads((work / "manifest.json").read_text(encoding="utf-8"))
    cases = manifest["cases"]
    frames = {
        case["name"]: int(case["start"]) + int(case.get("length", LENGTH)) // 2 for case in cases
    }
    tracked = {
        str(case["name"]): range(int(case["start"]), int(case["start"]) + int(case["length"]))
        for case in cases
        if str(case["name"]).startswith(TRACKED_PROBES)
    }
    centres = set(frames.values())
    moments = {frame for span in tracked.values() for frame in span}
    # 書き出しは 1 回だけ頭から読む 比べて保存する真ん中のフレームだけ絵のまま持ち、追う見本の
    # フレームは読んだ所で数へ直して手放す まとめて持つと 1920x1080 の絵が 1000 枚を越えて
    # 8GB 近く使い、見本ごとに読み直すと動画を何度も頭から復号する（PR #590 の CodeRabbit の指摘）
    stream = aviutl_compare.each_reference_frame(work, centres | moments)
    if stream is None:
        print(f"{work / aviutl_compare.PNG_FOLDER} に書き出しがありません 先に書き出してください")
        return 1
    references: dict[int, np.ndarray] = {}
    traced: dict[int, list[float]] = {}
    for index, image in stream:
        if index in centres:
            references[index] = image
        if index in moments:
            traced[index] = trace(np.asarray(image)[..., :3])
    # 欠けたフレームは描く前に知らせる 描いてから気付くと結果を保存せずに落ちる
    for name, span in tracked.items():
        missing = sorted(set(span) - set(traced))
        if missing:
            print(f"{name}: 書き出しにフレーム {missing[0]} がありません（欠け {len(missing)} 枚）")
            return 1
    tracks = {name: [traced[moment] for moment in span] for name, span in tracked.items()}
    settings = ProjectSettings(
        width=aviutl_compare.WIDTH,
        height=aviutl_compare.HEIGHT,
        frame_rate=FrameRate(aviutl_compare.FPS),
        sample_rate=aviutl_compare.AUDIO_RATE,
    )
    report = CompatibilityReport()
    scratch = work / "objects"
    scratch.mkdir(exist_ok=True)
    rows: list[dict[str, object]] = []
    pictures: dict[str, np.ndarray] = {}
    renderer: FrameRenderer | None = None
    try:
        for case in cases:
            name = str(case["name"])
            frame = frames[name]
            reference = references.get(frame)
            if reference is None:
                print(f"{name}: 書き出しにフレーム {frame} がありません")
                return 1
            objects = layer_objects(case, scratch, settings.frame_rate, report)
            project, _ = aviutl_compare.placed_project(objects, settings, int(case["start"]))
            if renderer is None:
                renderer = FrameRenderer(project)
            else:
                renderer.set_project(project)
            ours = np.asarray(renderer.render(frame))[..., :3]
            theirs = np.asarray(reference)[..., :3]
            pictures[f"{name}_aviutl"] = theirs
            pictures[f"{name}_sashimono"] = ours
            row: dict[str, object] = {
                "name": name,
                "aviutl": describe(theirs),
                "sashimono": describe(ours),
                # 縮めずに平均した差 既定の値で絵が合うかを見る数
                "diff": round(float(np.abs(theirs.astype(int) - ours.astype(int)).mean()), 3),
            }
            if name in tracked:
                row["track_aviutl"] = tracks[name]
                row["track_sashimono"] = [
                    trace(np.asarray(renderer.render(moment))[..., :3]) for moment in tracked[name]
                ]
            rows.append(row)
            print(name)
            print(f"  AviUtl2   {row['aviutl']}")
            print(f"  Sashimono {row['sashimono']}")
    finally:
        if renderer is not None:
            renderer.close()
    (work / "measure.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), "utf-8")
    # 絵の名前はどれも `<ケース>_aviutl` の形で、savez の引数（allow_pickle）とは重ならない
    # 型の上では重なりうるので、名前と絵の組として渡す
    arrays: dict[str, Any] = dict(pictures)
    np.savez_compressed(work / "measure.npz", **arrays)
    for line in report.lines():
        print(f"  記録: {line}")
    return 0


def outline_difference(theirs: np.ndarray, ours: np.ndarray) -> tuple[float, float] | None:
    """2 つの絵の外形の中の差（色の差の平均と、どれかの色が 2 より大きく違う画素の割合）

    外形は、どちらかの絵で何か描かれた画素を囲む四角 画面全体で平均すると、何も描かない所が
    差を薄め、小さな見本ほど差が見えなくなる（``measure`` の ``diff``） どちらも何も描かなければ
    ``None``
    """
    a = theirs[..., :3].astype(int)
    b = ours[..., :3].astype(int)
    drawn = (a.max(axis=2) > 0) | (b.max(axis=2) > 0)
    if not drawn.any():
        return None
    ys, xs = np.nonzero(drawn)
    box = (slice(ys.min(), ys.max() + 1), slice(xs.min(), xs.max() + 1))
    difference = np.abs(a[box] - b[box])
    return float(difference.mean()), float((difference.max(axis=2) > 2).mean())


def command_compare(work: Path, only: str) -> int:
    """``measure`` が残した絵（``measure.npz``）から、見本ごとの外形の中の差を並べる

    docs/development.md の 6 回目の表の 2 つの指標（外形の中の平均の差と、どれかの色が 2 より
    大きく違う画素の割合）はここで出す
    """
    saved = work / "measure.npz"
    if not saved.is_file():
        print(f"{saved} がありません 先に measure を走らせてください")
        return 1
    heads = tuple(head for head in only.split(",") if head)
    with np.load(saved) as pictures:
        names = sorted({key.rsplit("_", 1)[0] for key in pictures.files})
        for name in names:
            if heads and not name.startswith(heads):
                continue
            found = outline_difference(pictures[f"{name}_aviutl"], pictures[f"{name}_sashimono"])
            if found is None:
                print(f"{name}: どちらも描いていない")
                continue
            mean, over = found
            print(f"{name}: 外形の中の平均の差 {mean:.3f} 2 より大きく違う画素 {over * 100:.2f}%")
    return 0


def trace(image: np.ndarray) -> list[float]:
    """明るい所の真ん中（X は右が正 Y は上が正 画面の真ん中が 0）と面積と明るさの合計"""
    lit = image.max(axis=2) >= 64
    height, width = image.shape[:2]
    if not lit.any():
        return [0.0, 0.0, 0.0, 0.0]
    ys, xs = np.nonzero(lit)
    return [
        round(float(xs.mean()) - width / 2, 1),
        round(height / 2 - float(ys.mean()), 1),
        float(lit.sum()),
        round(float(image.astype(float).sum() / 255.0), 1),
    ]


def _box(mask: np.ndarray) -> list[int] | None:
    rows = np.nonzero(mask.any(axis=1))[0]
    columns = np.nonzero(mask.any(axis=0))[0]
    if rows.size == 0 or columns.size == 0:
        return None
    return [int(columns[0]), int(rows[0]), int(columns[-1]) + 1, int(rows[-1]) + 1]


def describe(image: np.ndarray) -> dict[str, object]:
    """明るい所・白・赤の外形と、升 3 つの真ん中の色（色調補正の見本用）"""
    pixels = image.astype(int)
    red, green, blue = pixels[..., 0], pixels[..., 1], pixels[..., 2]
    height, width = image.shape[:2]
    centre_y = height // 2
    patches = []
    for index in range(len(PATCH_COLOURS)):
        centre_x = width // 2 + (index - 1) * PATCH
        spot = image[centre_y - 10 : centre_y + 10, centre_x - 10 : centre_x + 10]
        patches.append([round(float(v), 1) for v in spot.reshape(-1, 3).mean(axis=0)])
    return {
        "lit": _box(image.max(axis=2) >= 128),
        "white": _box((red > 200) & (green > 200) & (blue > 200)),
        "red": _box((red > 100) & (green < 90) & (blue < 90)),
        "blue": _box((blue > 150) & (red < 80) & (green < 80)),
        "patches": patches,
        "mean": round(float(image.mean()), 2),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--work", type=Path, required=True, help="作業フォルダ")
    parser.add_argument("command", choices=("build", "measure", "compare"))
    parser.add_argument(
        "--only", default="", help="並べる見本の名前の頭（fp05,fp31 のように , で区切る）"
    )
    # 3 回目と 4 回目は同時に選べない 片方を黙って捨てず、使い方の誤りとして止める
    rounds = parser.add_mutually_exclusive_group()
    rounds.add_argument(
        "--third",
        action="store_true",
        help="3 回目の見本（レンズブラーの光の強さ・シーン・時間制御・直前オブジェクト）を並べる",
    )
    rounds.add_argument(
        "--fifth",
        action="store_true",
        help="5 回目の見本（写したフィルタの既定の項目と移動方法 #460）を並べる",
    )
    rounds.add_argument(
        "--sixth",
        action="store_true",
        help="6 回目の見本（写す先の無かった 8 つのフィルタ #594）を並べる",
    )
    rounds.add_argument(
        "--key-polar-blur",
        action="store_true",
        help="カラーキー・極座標変換・レンズブラー・モーションブラーの見本（#599 #601 #603）",
    )
    rounds.add_argument(
        "--fourth",
        action="store_true",
        help="4 回目の見本（レンズブラーの光の強さ・直前オブジェクトの残り・シーン）",
    )
    parser.add_argument(
        "--crashing",
        action="store_true",
        help="AviUtl2 を落とすと分かっている見本（時間制御）も並べる 落ちる所を確かめるときだけ",
    )
    arguments = parser.parse_args(argv)
    # 丸ごとの道にする 相対のまま渡すと、プロジェクトに書く自分の道（``file=``）が相対になる
    work: Path = arguments.work.resolve()
    work.mkdir(parents=True, exist_ok=True)
    if arguments.command == "build":
        return command_build(
            work,
            arguments.only,
            third=arguments.third,
            fourth=arguments.fourth,
            fifth=arguments.fifth,
            sixth=arguments.sixth,
            key_polar_blur=arguments.key_polar_blur,
            crashing=arguments.crashing,
        )
    if arguments.command == "compare":
        return command_compare(work, arguments.only)
    return command_measure(work)


if __name__ == "__main__":
    raise SystemExit(main())
