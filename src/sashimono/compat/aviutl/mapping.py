"""``.exo`` / ``.exa`` の中身を、こちらのモデルへ写す

AviUtl のオブジェクトは「中身 1 つ + フィルタの列」でできている こちらの
:class:`~sashimono.core.model.Clip` も「生成物または素材 + エフェクトの列」なので、
構造はそのまま対応する 写すのは値の名前と単位だけ

対応が無いものは**捨てずに記録する**（:mod:`sashimono.compat.aviutl.report`）
読めなかったことに気付けないまま「なんとなく違う絵」が出るのが一番困る
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from fractions import Fraction
from functools import partial
from pathlib import Path

from sashimono.compat.aviutl.aup2 import Aup2Layer
from sashimono.compat.aviutl.catalog import ScriptEntry
from sashimono.compat.aviutl.control import lua_string, split_dialog
from sashimono.compat.aviutl.custom_object import empty_object
from sashimono.compat.aviutl.encoding import decode_utf16_hex
from sashimono.compat.aviutl.exo import ExoEntry, ExoFile, ExoObject
from sashimono.compat.aviutl.group_reach import (
    AUDIO_BUFFER,
    COMPOSITE,
    GROUP_CONTROL,
    REACH_KEY,
    SOUND_GROUP,
    SoundControl,
    before_levels,
    nested_composites,
    omitted_reach,
    still_in_composites,
    widened_groups,
    with_sound_controls,
)
from sashimono.compat.aviutl.motion import (
    Motion,
    animated_value,
    bake_budget,
    baked_object,
    borrowed_pair,
    claimed_points,
    is_curved,
    parse_motion,
    take_keyframes,
    turned_by_partner,
    unkept,
)
from sashimono.compat.aviutl.report import CompatibilityReport, global_report
from sashimono.compat.aviutl.retouch import (
    DEFORM_FILTERS,
    EXTENDED_COLOUR,
    SCRIPT_CONTROL,
    deform_effect,
    extended_colour,
    script_control_effect,
)
from sashimono.compat.aviutl.text_fill import text_gradient_fill
from sashimono.compat.decoration import decoration_params, find_decoration
from sashimono.compat.layers import heard_stream, layer_tracks
from sashimono.compat.mapped import MappedObject
from sashimono.core.commands import AddClip, AddTrack, Command, RenameTrack, SetTrackState
from sashimono.core.commands.fixed import fixed_rank, takes_picture_items, with_fixed_items
from sashimono.core.commands.layers import places_mixed
from sashimono.core.model import (
    CAMERA_KIND,
    CAMERA_LAYERS,
    GROUP_AS_ONE,
    GROUP_LAYERS,
    AnimatedValue,
    Clip,
    Effect,
    GeneratedSource,
    Keyframe,
    MediaId,
    MediaItem,
    ParamValue,
    Project,
    SceneId,
    Track,
    TrackKind,
    group_as_one,
)
from sashimono.core.timebase import FrameRate
from sashimono.effects.definition import EffectDefinition, registry
from sashimono.effects.edges import CAMERA_DISTANCE
from sashimono.effects.manner import AVIUTL, AVIUTL_TREMBLE, MANNER, NATIVE
from sashimono.effects.optics import MAX_PARTICLES
from sashimono.effects.particle_output import (
    MAX_DRAWN,
    PARTICLE_OUTPUT,
    drawn_at_head,
    drawn_range,
    highest_rate,
)
from sashimono.effects.region import FEATHER_ASPECT_LIMIT, PARTIAL_FILTER
from sashimono.effects.scenery import (
    CLOUDS,
    EACH_SCALE,
    FLARE,
    LENS_FLARE,
    RAIN,
    SCANLINES,
    SNOW,
    VIGNETTE,
    WATER,
    is_light,
)
from sashimono.effects.sources import (
    CAMERA,
    FILTER,
    GROUP,
    MODEL,
    MODEL_KIND,
    PREVIOUS_OBJECT,
    PROPS,
    PROPS_KIND,
    TRANSITION,
    SourceDefinition,
)
from sashimono.effects.spec import (
    IMAGE_SUFFIXES,
    CheckSpec,
    ColorSpec,
    FileSpec,
    ParameterSpec,
    ParamInput,
    TrackSpec,
    ValueSpec,
)

__all__ = [
    "MappedObject",
    "map_exo",
    "map_object",
    "media_paths",
    "script_filter_effects",
    "script_filter_kind",
]

#: AviUtl1 の図形の種類（``type`` の番号）
_FIGURES = ("ellipse", "rect", "triangle", "pentagon", "hexagon", "star", "background")

#: AviUtl2 の図形の種類 **名前で書かれる**（``図形の種類=ハート``）
#: AviUtl2 に図形を置いたエイリアスを作らせて読み取った
#: ハート に当たる形はこちらに無いので、記録に残して矩形にする
#:
#: 三角形は**円に内接する形**（頂点が上） AviUtl2 に描かせて測ると、サイズ 400 で
#: 頂点が中心の 200 上・底辺が 100 下・底辺の幅 346 だった（縦横比 ±50 でも同じ形を
#: 縦か横に縮めただけ） 四角に合わせた三角形で写すと、底辺が 100 下へはみ出して
#: 幅も 54 広がる
_FIGURE_NAMES: dict[str, str] = {
    "背景": "background",
    "円": "ellipse",
    "四角形": "rect",
    "三角形": "inscribed_triangle",
    "五角形": "pentagon",
    "六角形": "hexagon",
    "星型": "star",
}

#: 図形の線の太さがこれ以上なら塗りつぶし AviUtl2 の既定値がこの値
#: そのまま線の太さとして渡すと、画面いっぱいの輪郭になる
_FILLED_LINE = 4000.0

#: 合成方法の番号
_BLEND_MODES = (
    "normal",
    "add",
    "subtract",
    "multiply",
    "screen",
    "overlay",
    "lighten",
    "darken",
)

#: **読んだうえで捨てる**項目 記録にも残さない
#:
#: 落としても絵が変わらないと**実物で確かめた**ものだけを並べる
#: 記録に残すと、本当に写せていない項目の並びがこれで埋まって役に立たなくなる
_IGNORED: dict[str, frozenset[str]] = {
    # 拡張色調補正の 色空間 AviUtl2 に YUV と RGB の両方を描かせたが、
    # 出力は 1 バイトも違わなかった（輝度のゲインと彩度のゲインで確認）
    "拡張色調補正": frozenset({"色空間"}),
    # 色調補正の 飽和する と 色空間 明るさ 180 を 飽和する 1 と 0 で、彩度 50 を YUV と RGB で
    # AviUtl2 に描かせたが、どちらの組も絵が 1 画素も違わず、Sashimono の絵とも差が 0 だった
    # （#460 の 5 回目 ``aviutl_filter_probes.py --fifth`` の f5cc）
    "色調補正": frozenset({"飽和する", "色空間"}),
}

#: 選ぶ項目のうち、こちらの描き方と同じになる選択肢 この値なら写せたことにする
#:
#: どれも AviUtl2 v2.1.6a が保存するときに書く既定の値で（#460 で名前だけ書いた効果を
#: 保存させて確かめた）、こちらの写し方はこれまでこの値のまま AviUtl2 に描かせて合わせてきた
#: 本人の .aup2 22 本では、どの項目もこの値しか出なかった（色補間 42・変形方法 15・
#: 閃光 の 合成モード 9） 値を見ずに記録すると、写せている物が穴の一覧の上位を埋めてしまう
#: 既定でない値（色補間 の HSV など）は今までどおり記録に残る
_SAME_CHOICES: dict[str, dict[str, frozenset[str]]] = {
    # 開始色から終了色へ RGB のまま混ぜる こちらのグラデーションも RGB で混ぜる
    "グラデーション": {"色補間": frozenset({"RGB"})},
    "グラデーションマップ": {"色補間": frozenset({"RGB"})},
    # 変形X 変形Y で絵をずらす こちらの displacement_map が写すのはこの変形だけ
    "ディスプレイスメントマップ": {"変形方法": frozenset({"移動変形"})},
    # 光を絵の前へ重ねる こちらの flash の重ね方 X Y を写さない訳は上の _PARAMS の 閃光
    "閃光": {"合成モード": frozenset({"前方に合成"})},
}

#: 写し先の効果に AviUtl2 と同じ効き方（:mod:`sashimono.effects.manner`）を選ばせるフィルタ
#: 写し先の今の効き方は AviUtl2 と違うが、変えると今までの作品の見た目が変わるので欄で分ける
#: （本人の決定 2026-12-19 #600 #604）
_AVIUTL_MANNER: dict[str, str] = {
    "点滅": AVIUTL,
    "振動": AVIUTL,
    "震える": AVIUTL_TREMBLE,
    "砕け散る": AVIUTL,
    "リール回転": AVIUTL,
    "エッジ抽出": AVIUTL,
    # 輝度を保持する の明るさのそろえ方（#593 灰色の階調に 6 色を掛けさせて測った）
    # 台本の obj.effect では本体の台本だけ（:func:`script_filter_effects`）
    "単色化": AVIUTL,
    # AviUtl2 に描かせた絵で決まりを測った（#599 #601 ``aviutl_filter_probes.py --key-polar-blur``）
    "カラーキー": AVIUTL,
    "極座標変換": AVIUTL,
    "レンズブラー": AVIUTL,
    # 白・灰の升と赤・緑・青の升で測った（#594 ``aviutl_filter_probes.py --sixth`` の f6lk）
    "ルミナンスキー": AVIUTL,
}

#: 中身として扱う要素の名前 これ以外はフィルタ
_CONTENT_NAMES = frozenset(
    {
        "テキスト",
        "図形",
        "動画ファイル",
        "画像ファイル",
        "音声ファイル",
        "シーン",
        "フレームバッファ",
        "直前のオブジェクト",
        "時間制御",
        # AviUtl2 v2.1.6a の本体（aviutl2.exe）に入っている名前 上の 2 つは一覧の呼び名で、
        # AviUtl2 は ``直前オブジェクト`` を中身として読んで下の絵の写しを置いた（#195）
        "直前オブジェクト",
        "時間制御(オブジェクト)",
    }
)

#: 位置と大きさを決める要素 エフェクトではなくクリップの配置として扱う
#:
#: ``映像再生`` は AviUtl2 の 動画ファイル の置き方で、標準描画 と同じ項目（X〜合成モード）に
#: ``音量`` と ``左右`` が足されている（v2.1.6a に保存させた既定の値で確かめた #460）
#: 絵の側はここで、音の側は :func:`_playback_sound` が読む 手元の本人の .aup2 22 本で
#: 104 回出ていて、読まないと動画ファイルの位置と大きさがどれも既定へ戻っていた
_PLAYBACK_DRAW = "映像再生"
#: ``基本出力`` は フレームバッファ の置き方 項目は 標準描画 のうち X Y 拡大率 透明度 合成モード
#: だけで、AviUtl2 に描かせると下の四角の写しを X と拡大率どおりに置き、透明度 50 で半分の濃さ、
#: 加算で下と足し合わせた（#595 の ``obo01``〜``obo03``） 標準描画 と同じ写し方で合う
_BASIC_OUTPUT = "基本出力"
_DRAW_NAMES = frozenset({"標準描画", "拡張描画", _PLAYBACK_DRAW, _BASIC_OUTPUT})

#: 先頭に来ても中身ではなく効果として読む要素
#: AviUtl1 の効果のエイリアス（sigma_aviutl_scripts の ``exa/anm`` の 30 本）は
#: ``[vo.0]`` に アニメーション効果 が 1 つだけ入っており、中身も 標準描画 も無い
_EFFECT_ONLY = frozenset({"アニメーション効果"})

#: スクリプトが中身を作る要素 ``name=矩形@単純図形σ`` のようにスクリプトを名前で指す
#: シーンチェンジもスクリプトで絵を作るが、場面切り替えとして置く（:func:`_scene_change`）
_SCRIPTED_CONTENTS = frozenset({"カスタムオブジェクト"})

#: 手元にスクリプトがあれば、右クリックの〔追加〕と同じ形で置く中身
#: （:mod:`sashimono.compat.aviutl.custom_object`）
_CUSTOM_OBJECT = "カスタムオブジェクト"

#: 場面切り替え（生成オブジェクト ``transition``）として置く中身（#196）
_SCENE_CHANGE = "シーンチェンジ"

#: 別のシーンを 1 枚の絵と音として映す中身（AviUtl2 ``シーン=番号``）
_SCENE = "シーン"

#: 下のオブジェクトの絵を自分の位置へ写す中身（生成オブジェクト ``previous_object`` #195）
#: AviUtl2 v2.1.6a の本体の名前 AviUtl2 に書き出させて確かめたのはこの名前だけ
_PREVIOUS_OBJECT = "直前オブジェクト"

#: 手前のレイヤーのオブジェクトを 1 本ずつ動かす（生成オブジェクト ``group_control``）
_GROUP_CONTROL = GROUP_CONTROL

#: 手前のレイヤーを 1 枚に重ねてから置く（グループ制御の「1 枚の絵として扱う」）
_IMAGE_COMPOSITE = COMPOSITE

#: 範囲を持つフィルタオブジェクト（フィルタ ``filter`` の頭に ``partial_filter`` を積む）
_PARTIAL_FILTER_OBJECT = "部分フィルタ"

#: 手前のレイヤーの時刻を動かす（位置 0 のままの物だけ読める）
_TIME_CONTROL = "時間制御(オブジェクト)"

#: 受け持つ物の音のエフェクトに写す中身 置き物にはしない（:mod:`.group_reach`）
_SOUND_CONTROLS = frozenset({SOUND_GROUP, AUDIO_BUFFER})

#: 自分の絵を粒にして放つ置き方（標準描画の代わりに積む 粒は ``particles`` で描く）
_PARTICLE_OUTPUT = "パーティクル出力"

#: パーティクル出力の項目のうち、``particles`` に無い物と AviUtl2 の既定の値
#: 既定から動かした物だけを記録に残す（加速度・透過速度などは粒の動きの式が違う #595）
_PARTICLE_FIXED: dict[str, str] = {
    "Z": "0",
    "加速度": "0",
    "透過率": "0",
    "透過速度": "0",
    "拡大速度": "0",
    "回転速度": "0",
    "出力終了調整": "0",
    "合成モード": "通常",
    "移動範囲の座標からランダムに出力": "0",
    "出力方向の基準を移動方向にする": "0",
    "回転角の基準を移動方向にする": "0",
    "3Dランダム回転": "0",
}

#: 生存時間 0（画面の外へ出るまで）のときに持たせる寿命の上限（秒） 粒のエフェクトは寿命の
#: 間に生まれた粒をすべて調べるので、長いほど重い 画面の対角線を進むのに足りる長さにする
_PARTICLE_LIFE_LIMIT = 30.0

#: 下のレイヤーを重ねた絵の周りを暗くぼかすフィルタオブジェクト（フィルタに ``vignette`` を積む）
_VIGNETTE_OBJECT = "周辺ボケ光量"

#: AviUtl2 の風景の生成物と、こちらの生成物の項目（AviUtl2 の項目名 → こちらの項目名）
#: 色の項目は別に読む（:func:`_scenery`） 方向 Y は下が正なので向きを返す
_SCENERY_ITEMS: dict[str, tuple[SourceDefinition, dict[str, str]]] = {
    "雪": (
        SNOW,
        {
            "個数": "count",
            "速度": "speed",
            "方向": "direction",
            "ゆらぎ幅": "sway_width",
            "ゆらぎ速度": "sway_speed",
            "奥行き": "depth",
            "サイズ": "size",
        },
    ),
    "雨": (
        RAIN,
        {
            "個数": "count",
            "速度": "speed",
            "方向": "direction",
            "拡散": "spread",
            "奥行き": "depth",
            "長さ": "streak_length",
        },
    ),
    "雲": (
        CLOUDS,
        {
            "速度": "speed",
            "方向": "direction",
            "濃さ": "density",
            "傾き": "tilt",
            "空気遠近": "aerial",
            "形状": "detail",
            "変化速度": "change_speed",
            "解像度": "resolution",
            "位置補正": "position",
        },
    ),
    "水面": (
        WATER,
        {
            "速度": "speed",
            "方向": "direction",
            "波紋": "ripple",
            "傾き": "tilt",
            "波紋幅": "ripple_width",
            "波紋位置": "ripple_position",
            "波紋速度": "ripple_speed",
            "水平境界ぼかし": "horizon_blur",
            "解像度": "resolution",
            "位置補正": "position",
        },
    ),
    "フレア": (
        FLARE,
        {
            "サイズ": "size",
            "光芒長さ": "ray_length",
            "光芒数": "ray_count",
            "光芒強さ": "ray_strength",
            "光芒変化速度": "ray_change",
            "水平光芒": "streak_length",
            "水平光芒高さ": "streak_height",
            "水平光芒数": "streak_count",
            "点滅": "blink",
        },
    ),
    "レンズフレア": (
        LENS_FLARE,
        {
            "方向X": "direction_x",
            "方向Y": "direction_y",
            "サイズ": "size",
            "光芒強さ": "ray_strength",
            "光芒長さ": "ray_length",
            "光芒数": "ray_count",
            "光芒変化速度": "ray_change",
            "虹輪強さ": "ring_strength",
            "虹輪拡大率": "ring_scale",
            "虹輪開閉率": "ring_open",
            "虹輪数": "ring_count",
            "光輪強さ": "halo_strength",
            "光輪拡大率": "halo_scale",
            "点滅": "blink",
            "光芒拡大率": "ray_scale",
            "形状角度": "halo_angle",
        },
    ),
    "走査線": (SCANLINES, {"濃さ": "strength", "ライン幅": "line_width", "間隔補正": "gap"}),
}

#: 風景の生成物の、選ぶ項目と入切の項目（AviUtl2 の項目名 → こちらの項目名）
_SCENERY_SHAPES: dict[str, tuple[str, str]] = {"雪": ("形状", "shape")}
_SCENERY_SHAPES["レンズフレア"] = ("形状", "halo_shape")

#: 粒と光輪の形の名前（AviUtl2 の表示名 → こちらの値）
_GRAIN_SHAPES: dict[str, str] = {
    "円": "circle",
    "四角形": "square",
    "三角形": "triangle",
    "六角形": "hexagon",
    "星型": "star",
}

#: 光輪をスクリーンで重ねるか 名前の片仮名は半角（保存した .aup2 のとおり）
_HALO_SCREEN = "光輪ｽｸﾘｰﾝ合成"

#: 切ると、描画の拡大率と回転が粒 1 つずつに効く項目
_AS_ONE_OBJECT = "単一オブジェクト化"
_GRAINS = ("雪", "雨")

#: 粒 1 つずつの大きさの欄が持てる範囲（%）
_EACH_SCALES = (1.0, 1000.0)

#: 下の絵へ光を足す生成物
_LIGHTS = ("フレア", "レンズフレア")

#: AviUtl2 の物だけ写す項目と、その既定の値 AviUtl1 の物は測っていないので前の読み方のまま、
#: 既定から動かした時に数える 当てると、今まで読めていた .exo の絵が開き直すだけで変わる
_SCENERY_MEASURED: dict[str, dict[str, str]] = {
    "雪": {"形状": "円", _AS_ONE_OBJECT: "0"},
    "雨": {_AS_ONE_OBJECT: "0"},
    "雲": {"位置補正": "25"},
    "水面": {"位置補正": "25"},
    "レンズフレア": {
        "光芒拡大率": "1.1",
        "虹輪開閉率": "1.1",
        "虹輪数": "1",
        "形状角度": "20",
        "形状": "円",
        _HALO_SCREEN: "0",
    },
}

#: 組み込みのシーンチェンジのうち、場面切り替えの切り替え方でそのまま描ける物
#: 名前は AviUtl の一覧の表示名 実物の配布物には 1 回も出てこない（sigma の 4 本は
#: どれもスクリプト） ワイプや押し出しの向きは確かめる物が無いので、ここへは足さない
_BUILT_IN_SCENE_CHANGES = {"クロスフェード": "fade"}


@dataclass(frozen=True, slots=True)
class _Param:
    """写し先の項目

    ``convert`` は値の直し方（Y の向きや、透明度と不透明度のように意味が逆のとき）
    ``also`` は同じ値を入れるもう 1 つの項目（AviUtl が縦横をまとめて持つとき）
    """

    name: str
    convert: Callable[[float], float] | None = None
    also: str | None = None


def _flip(value: float) -> float:
    """AviUtl の下向き正の Y を、こちらの上向き正へ"""
    return -value


def _toward_down(value: float) -> float:
    """AviUtl2 の出力方向（0 が真下・90 が左）を、粒の放つ角度（90 が真下・180 が左）へ"""
    return 90.0 + value


def _turns_per_second(value: float) -> float:
    """AviUtl2 の パーティクル出力 の回転速度（1 秒の回転の数）を、度/秒 へ

    範囲は ±10 回転 外の値は範囲へ収めてから動かしていた（``-90,45`` の動きは -10 から 10 への
    動きと同じ速さの並びになった #595 の ``vpt_across``）
    """
    return min(max(value, -10.0), 10.0) * 360.0


def _rest(value: float) -> float:
    """透明度（0 で不透明）を不透明度（100 で不透明）へ"""
    return 100.0 - value


def _luma_percent(value: float) -> float:
    """AviUtl の輝度（0〜4096）を、こちらの輝度キーの百分率へ

    AviUtl2 が保存した ルミナンスキー の初期値は 基準輝度 2048・輝度範囲 512 で、0〜100 の
    百分率では読めない AviUtl1 から輝度は 12 ビット（0〜4096）で持ち、2048 が真ん中の灰
    値のまま入れると百分率の上限で切られ、しきい値 100（白も半分透ける）になっていた
    """
    return value * 100.0 / 4096.0


def _turn(one: int, other: int) -> int:
    """2 つの角度の近さ 1 周でつながっているので短い側を見る"""
    gap = abs(one - other) % 360
    return min(gap, 360 - gap)


def _quarter(value: float) -> float:
    """90 度単位の回し方（0〜3）を角度へ"""
    return value * 90.0


def _turns(value: float) -> float:
    """周の数を角度へ"""
    return value * 360.0


def _hundredfold(value: float) -> float:
    """AviUtl の倍率（1.00 で等倍）を % へ"""
    return value * 100.0


def _percent(value: float) -> float:
    """0..100 の割合を 0..1 へ"""
    return value / 100.0


def _byte_percent(value: float) -> float:
    """AviUtl の 0..255 の刻みを 0..100% へ"""
    return value * 100.0 / 255.0


#: フィルタのパラメータの対応 **AviUtl の効果名で引く**
#:
#: 種別で引くと、同じエフェクトへ写す効果（``座標`` ``拡大率`` ``回転`` は
#: どれも変形）の項目名がぶつかる AviUtl では ``X`` が効果ごとに別の意味を持つ
#:
#: 項目名は AviUtl2 に効果を積んだエイリアスを作らせて読み取った（推測していない）
_PARAMS: dict[str, dict[str, _Param]] = {
    # カメラ制御の光源と効果（#592） 位置の Y は下向き正なので返す 緯度は正で上から当たり、
    # Sashimono の緯度も同じ向き（AviUtl2 に緯度 20 で影が下へ落ちるのを描かせた）
    **{
        name: {
            "緯度": _Param("latitude"),
            "経度": _Param("longitude"),
            "傾き": _Param("tilt"),
            "明るさ": _Param("brightness"),
            "影を付ける": _Param("shadow"),
            "影の範囲": _Param("shadow_range"),
        }
        for name in ("平行光源(カメラ制御)", "並行光源(カメラ制御)")
    },
    "スポット光源(カメラ制御)": {
        "X": _Param("pos_x"),
        "Y": _Param("pos_y", _flip),
        "Z": _Param("pos_z"),
        "目標X": _Param("target_x"),
        "目標Y": _Param("target_y", _flip),
        "目標Z": _Param("target_z"),
        "明るさ": _Param("brightness"),
        "減衰": _Param("decay"),
        "範囲": _Param("range"),
        "ぼかし": _Param("blur"),
        "影を付ける": _Param("shadow"),
    },
    "点光源(カメラ制御)": {
        "X": _Param("pos_x"),
        "Y": _Param("pos_y", _flip),
        "Z": _Param("pos_z"),
        "明るさ": _Param("brightness"),
        "減衰": _Param("decay"),
    },
    "環境光(カメラ制御)": {"明るさ": _Param("brightness")},
    "ライトブルーム(カメラ制御)": {"強さ": _Param("strength"), "拡散": _Param("spread")},
    "材質設定(カメラ制御)": {"光沢度": _Param("gloss")},
    "カメラ制御オプション": {"裏面を表示しない": _Param("cull")},
    "手ぶれ": {"振幅": _Param("amplitude"), "角度": _Param("angle"), "間隔": _Param("interval")},
    "目標中心回転": {
        "水平回転": _Param("horizontal"),
        "垂直回転": _Param("vertical"),
        "距離": _Param("distance"),
    },
    "目標サイズ固定視野角": {"増減値": _Param("amount")},
    # 立方体のサイズは 1 辺の半分、球体のサイズは半径
    # （AviUtl2 で 150 が 1 辺 300 画素・直径 300 画素）
    "立方体(カメラ制御)": {"サイズ": _Param("size")},
    "球体(カメラ制御)": {"サイズ": _Param("size")},
    # サイズ固定 は絵の範囲の外を読まない（外へにじまず端も薄れない AviUtl2 で測った #188）
    "ぼかし": {
        "範囲": _Param("radius"),
        "サイズ固定": _Param("fixed_size"),
        "縦横比": _Param("aspect"),
    },
    # 発光 と グロー は AviUtl2 と同じ効き方で描く（:data:`_FIXED_PARAMS` #597）
    # しきい値 は 0..100 で、こちらは 0..1 前は値のまま入れていて、既定の 80 が上限の 1 に
    # 止まり、白の点でもほとんど光らなかった（AviUtl2 の平均の明るさ 3.54 に対し 0.69）
    "発光": {
        "強さ": _Param("intensity"),
        "しきい値": _Param("threshold", _percent),
        # 広がりは標準の 範囲（上限 96）と分けた 拡散 へ入れる（発光の既定は 250）
        "範囲": _Param("spread"),
        "拡散": _Param("spread"),
    },
    "グロー": {
        "強さ": _Param("intensity"),
        "しきい値": _Param("threshold", _percent),
        "拡散": _Param("spread"),
        "角度": _Param("angle"),
        "比率": _Param("ratio"),
        "ぼかし": _Param("blur"),
        "光成分のみ": _Param("light_only"),
    },
    "拡散光": {"強さ": _Param("intensity"), "拡散": _Param("radius")},
    # 色調補正 どれも 100 で元のまま（色相だけ 0） AviUtl2 に 3 色の升を描かせて式を測った
    # （:data:`sashimono.effects.builtin._COLOR_CORRECT` #188） 前は Sashimono の色調補正へ
    # 値のまま入れていて、元のままの 100 が「明るさ +100%」になり升が白く飛んだ
    # AviUtl1 の .exa はコントラストを半角で書く（``ｺﾝﾄﾗｽﾄ``）
    "色調補正": {
        "明るさ": _Param("brightness"),
        "コントラスト": _Param("contrast"),
        "ｺﾝﾄﾗｽﾄ": _Param("contrast"),
        "色相": _Param("hue"),
        "輝度": _Param("luma"),
        "彩度": _Param("saturation"),
    },
    "クロマキー": {
        "色相範囲": _Param("hue_range"),
        "彩度範囲": _Param("saturation_range"),
        "境界補正": _Param("softness"),
    },
    # AviUtl2 の縁取りは ``サイズ`` ``ぼかし`` ``縁色`` 色は数値ではないので
    # 対応表とは別に扱う（:func:`_filter` を参照）
    # パターン画像 は縁を塗る模様 パスをそのまま渡し、描くときに読む
    "縁取り": {"サイズ": _Param("width"), "パターン画像": _Param("pattern")},
    "枠線": {"サイズ": _Param("width")},
    # 画像合成 X と Y は画像をずらす量（画面の画素のまま、拡大率で縮まない）
    # AviUtl2 に X=50 Y=30 を描かせると、画像は右へ 50、**下へ** 30 動いた
    "画像合成": {
        "X": _Param("offset_x"),
        "Y": _Param("offset_y", _flip),
        "拡大率": _Param("zoom"),
        "画像": _Param("image_file"),
        "ループ画像": _Param("loop"),
    },
    "グラデーション": {
        "強さ": _Param("strength"),
        "中心X": _Param("center_x"),
        "中心Y": _Param("center_y", _flip),
        "角度": _Param("angle"),
        "幅": _Param("span"),
    },
    "影": {"X": _Param("offset_x"), "Y": _Param("offset_y", _flip), "濃さ": _Param("opacity")},
    "シャドー": {
        "X": _Param("offset_x"),
        "Y": _Param("offset_y", _flip),
        "濃さ": _Param("opacity"),
    },
    "ドロップシャドウ": {
        "X": _Param("offset_x"),
        "Y": _Param("offset_y", _flip),
        "濃さ": _Param("opacity"),
        "拡散": _Param("blur"),
    },
    "シャープ": {"強さ": _Param("strength"), "範囲": _Param("radius")},
    # ノイズ は AviUtl2 と同じ効き方で描く（:data:`_FIXED_PARAMS` #598）
    "ノイズ": {
        "強さ": _Param("strength"),
        "周期X": _Param("period_x"),
        "周期Y": _Param("period_y"),
        "しきい値": _Param("threshold"),
        "シード": _Param("seed"),
    },
    # 閃光 X と Y は写さない 0 でなければ :func:`_note_dropped` が記録に残す
    # AviUtl2 で X=300 Y=-200 を描かせると、光が動くのではなく画面いっぱいの
    # 薄い靄になった 光のもとをずらして写すと、かえって差が開く（6.9 → 9.9）
    "閃光": {
        "強さ": _Param("strength"),
        "サイズ固定": _Param("fixed_size"),
    },
    "グラデーションマップ": {"強さ": _Param("strength"), "パターン画像": _Param("pattern")},
    # 拡張色調補正 1 つずつ動かした見本を AviUtl2 に描かせて意味を測った
    # ゲインは倍率、オフセットは足し算、リフトは黒の持ち上げ、ガンマは冪
    "拡張色調補正": {
        "輝度::ゲイン": _Param("luma_gain"),
        "輝度::ガンマ": _Param("luma_gamma"),
        "輝度::リフト": _Param("luma_lift"),
        "輝度::オフセット": _Param("luma_offset"),
        "彩度::ゲイン": _Param("sat_gain"),
        "彩度::ガンマ": _Param("sat_gamma"),
        "彩度::リフト": _Param("sat_lift"),
        "彩度::オフセット": _Param("sat_offset"),
        "赤::ゲイン": _Param("red_gain"),
        "赤::ガンマ": _Param("red_gamma"),
        "赤::リフト": _Param("red_lift"),
        "赤::オフセット": _Param("red_offset"),
        "緑::ゲイン": _Param("green_gain"),
        "緑::ガンマ": _Param("green_gamma"),
        "緑::リフト": _Param("green_lift"),
        "緑::オフセット": _Param("green_offset"),
        "青::ゲイン": _Param("blue_gain"),
        "青::ガンマ": _Param("blue_gamma"),
        "青::リフト": _Param("blue_lift"),
        "青::オフセット": _Param("blue_offset"),
        "色相::オフセット": _Param("hue_offset"),
        "飽和する": _Param("clamped"),
    },
    # 領域拡張 四方へ広げる量 絵は入れ物の真ん中に残るので、片側だけ広げるとずれる
    "領域拡張": {
        "上": _Param("top"),
        "下": _Param("bottom"),
        "左": _Param("left"),
        "右": _Param("right"),
        "塗りつぶし": _Param("fill"),
    },
    # ミラー 境目調整 は折り返す線を外へ動かす量（鏡像はその倍だけ離れる）
    "ミラー": {
        "透明度": _Param("opacity"),
        "減衰": _Param("falloff"),
        "境目調整": _Param("gap"),
    },
    "音声再生": {"音量": _Param("volume"), "左右": _Param("pan")},
    # AviUtl1 の音声オブジェクトの置き方 AviUtl2 の 音声再生 に当たり、項目の名前も同じ
    # （PSDToolKit の wav.exa が ``音量=100.0`` ``左右=0.0`` と書く）
    "標準再生": {"音量": _Param("volume"), "左右": _Param("pan")},
    "音量調整": {"音量": _Param("volume"), "左右": _Param("pan")},
    "音量フェード": {"イン": _Param("fade_in"), "アウト": _Param("fade_out")},
    # AviUtl2 の モノラル化 は 1 つのエフェクトに写せない（:func:`_monaural`） ここを引くのは
    # AviUtl1 だけで、あちらの 比率 は音を測っていないので前の読み方（0 が元のまま）のままにする
    "モノラル化": {"比率": _Param("ratio")},
    "ランダム配置": {
        "数": _Param("count"),
        "範囲": _Param("span"),
        "回転": _Param("angle"),
        "拡散": _Param("spread"),
        "ランダム角度": _Param("random_angle"),
    },
    # マスク の サイズ は円の直径 白い四角 300 に掛けると、サイズ 100 で直径 98、200 で 198 の
    # 円が残った（#460 の 5 回目 f5mk） 縦横比 0 の円なので幅と高さの両方へ入れる
    "マスク": {"サイズ": _Param("mask_width", also="mask_height")},
    # ディスプレイスメントマップ 変形X と 変形Y はずらす量 Y は下が正
    "ディスプレイスメントマップ": {
        "サイズ": _Param("size"),
        "ぼかし": _Param("blur"),
        "変形X": _Param("move_x"),
        "変形Y": _Param("move_y", _flip),
    },
    # 特定色域変換 色相まわりは**度** 彩度だけが 0..255 の刻み
    # AviUtl2 に 色相範囲 16 と 90 を描かせて、塗り替わる所の境目から読んだ
    # 0..255 の刻みとして 360/256 を掛けると、範囲 16 が 22 度に広がって
    # 残るはずの色まで塗り替わる
    "特定色域変換": {
        "色相範囲": _Param("hue_range"),
        "彩度範囲": _Param("saturation_range", _byte_percent),
        "境界補正": _Param("feather"),
    },
    "モザイク": {"サイズ": _Param("size")},
    "クリッピング": {
        "上": _Param("top"),
        "下": _Param("bottom"),
        "左": _Param("left"),
        "右": _Param("right"),
    },
    "境界ぼかし": {"範囲": _Param("blur")},
    # エッジ抽出 は AviUtl2 と同じ効き方（:data:`_AVIUTL_MANNER`）で描く しきい値 は残す境の
    # 下限（%） 輝度エッジ と 透明度エッジ はどちらの境を拾うか（#604 の m6ed）
    "エッジ抽出": {
        "強さ": _Param("strength"),
        "しきい値": _Param("threshold"),
        "輝度エッジを抽出": _Param("luma_edges"),
        "透明度エッジを抽出": _Param("alpha_edges"),
    },
    "凸エッジ": {"幅": _Param("thickness"), "高さ": _Param("elevation"), "角度": _Param("azimuth")},
    "方向ブラー": {"範囲": _Param("radius"), "角度": _Param("angle")},
    "放射ブラー": {
        "範囲": _Param("amount"),
        "X": _Param("center_x"),
        "Y": _Param("center_y", _flip),
    },
    # 光の強さ は明るさの倍率（brightness 100% が元のまま）ではなく、明るい所を強めてぼかす
    # 強さ（light） 倍率へ入れると、既定の 32 で暗い板になっていた（#170） 読んだ物は
    # AviUtl2 と同じ効き方（method の aviutl2）で描く（:func:`_filter` #603）
    "レンズブラー": {
        "範囲": _Param("radius"),
        "光の強さ": _Param("light"),
        "サイズ固定": _Param("fixed_size"),
    },
    "色ずれ": {"ずれ幅": _Param("shift"), "角度": _Param("angle"), "強さ": _Param("strength")},
    # 範囲はどちらも 8 ビットの値を 0〜4096 に引き伸ばした段 AviUtl2 と同じ測り方
    # （manner の aviutl）で抜く 前は 色差範囲 を色の差の % へ入れ、既定の 400 が上限の
    # 100% に張り付いて絵が全部抜けていた（#599）
    "カラーキー": {
        "輝度範囲": _Param("luma_range"),
        "色差範囲": _Param("chroma_range"),
        "境界補正": _Param("feather"),
    },
    # 輝度は 0〜4096 で持つ（:func:`_luma_percent`）
    "ルミナンスキー": {
        "基準輝度": _Param("threshold", _luma_percent),
        "輝度範囲": _Param("smoothness", _luma_percent),
    },
    # 斜めクリッピング は線の片側を切り落とす（:data:`_FILTERS` の crop_slant）
    # AviUtl2 に描かせて向きを確かめた 角度 0 で下を消し、30 と -30 と 90 も線の向きどおり
    # 幅 は正で線を真ん中にした帯だけを残し、負で帯を消す（#188）
    "斜めクリッピング": {
        "中心X": _Param("center_x"),
        "中心Y": _Param("center_y", _flip),
        "角度": _Param("angle"),
        "ぼかし": _Param("blur"),
        "幅": _Param("width"),
    },
    "波紋": {
        "中心X": _Param("center_x"),
        "中心Y": _Param("center_y", _flip),
        "幅": _Param("amplitude"),
        "高さ": _Param("wavelength"),
        "速度": _Param("period"),
    },
    "ラスター": {
        "横幅": _Param("wavelength"),
        "高さ": _Param("amplitude"),
        "周期": _Param("period"),
    },
    # 外形の大きさは周の長さで決める（manner の aviutl :func:`_filter` #601）
    # 拡大率 は 50 でも 100 と 1 画素も違わなかった 100 より下を 100 にするのは描く側
    # （AviUtl2 の効き方の極座標）で、キーの間を補間した後に切る
    # 渦巻 は外の端で何周ねじるか 1 で外の端が反時計回りに 1 周ずれた（AviUtl2 で測った）
    # 回転 は正で時計回り
    "極座標変換": {
        "中心幅": _Param("core"),
        "拡大率": _Param("zoom"),
        "回転": _Param("rotation"),
        "渦巻": _Param("twist", _turns),
    },
    # 間隔 はぶらす時間の長さ（フレーム） 分解能 は重ねる枚数（#603）
    "モーションブラー": {"間隔": _Param("shutter"), "分解能": _Param("samples")},
    # リール回転 回転数 は回す数（写し先は 100% で 1 回） 横回転 で横に送る ブラー は送る速さに
    # 比べた均しの長さ（#604 の m6re）
    "リール回転": {
        "回転数": _Param("rotation", _hundredfold),
        "ブラー": _Param("blur"),
        "横回転": _Param("sideways"),
    },
    # 砕け散る 再生速度 は倍率（1.00 で等速 写し先は %） 1.00 をそのまま入れると 1% の速さで
    # 崩れ、AviUtl2 では 1 秒で 390 画素落ちる破片が元の位置に残っていた（#604 の f5an03）
    "砕け散る": {
        "開始時間": _Param("start"),
        "再生速度": _Param("speed", _hundredfold),
        "破片サイズ": _Param("size"),
        "速度": _Param("fly"),
        "重力": _Param("fall"),
        "時間差": _Param("delay"),
        "距離影響": _Param("impact"),
        "ランダム回転": _Param("spin"),
        "ランダム方向": _Param("spread"),
    },
    # 粒子化 は YMM4 のパーティクルとは別の効果（起点から崩れて散る）で、写し先は ``dissolve``
    # 倍率の項目（再生速度・粒子速度・拡大速度）は % へ、起点Y は上を正へ直す（#600 の m6pa）
    "粒子化": {
        "開始時間": _Param("start"),
        "再生速度": _Param("play", _hundredfold),
        "起点X": _Param("emitter_x"),
        "起点Y": _Param("emitter_y", _flip),
        "速度": _Param("speed"),
        "角度": _Param("angle"),
        "粒子速度": _Param("fly", _hundredfold),
        "拡大速度": _Param("grow", _hundredfold),
        "ゆらぎ": _Param("wobble"),
        "ゆがみ": _Param("distortion"),
        "ぼかし": _Param("blur"),
    },
    # 振動 周期 はフレーム数（半周期で向きを裏返す） 秒として読むと 1 秒に 1 度しか動かず、
    # AviUtl2 で毎フレーム跳ねる四角が止まって見えていた（#604 の f5an01 m6sh）
    "振動": {
        "X": _Param("range_x"),
        "Y": _Param("range_y"),
        "Z": _Param("range_z"),
        "周期": _Param("period"),
        "ランダムに強さを変える": _Param("random_strength"),
    },
    # 震える は縦横をまとめて 1 つの振幅で持つ 本人の回答（2026-09-19）で
    # 手ぶれ・振動・震えるは 1 つにまとめる 間隔 はフレーム数 角度 は回す幅（度）
    "震える": {
        "振幅": _Param("range_x", also="range_y"),
        "間隔": _Param("period"),
        "角度": _Param("angle"),
    },
    "反復移動": {"距離": _Param("move_x"), "速さ": _Param("interval")},
    # 点滅 速さ は 1 秒に点く回数 回数のまま写し、描くときに逆数にする（#604 の m6bl）
    "点滅": {
        "速さ": _Param("rate"),
        "点滅割合": _Param("duty"),
        "点灯速度": _Param("rise"),
        "消灯速度": _Param("fall"),
    },
    "弾む": {"速さ": _Param("period"), "高さ": _Param("height")},
    "円形配置": {
        "円周": _Param("circumference"),
        "半径": _Param("radius"),
        "数": _Param("count"),
    },
    "画像ループ": {"横回数": _Param("count_x"), "縦回数": _Param("count_y")},
    "単色化": {"強さ": _Param("amount"), "輝度を保持する": _Param("keep_luma")},
    # 反転は軸ごとの旗と透明度の反転 輝度・色相の反転は当たるものが無いので記録に回る
    "反転": {
        "上下反転": _Param("vertical"),
        "左右反転": _Param("horizontal"),
        "透明度反転": _Param("alpha"),
    },
    # 振り子は元の角度を挟んで往復する回転 速さは 1 往復の長さ
    "振り子": {"角度": _Param("angle_z"), "速さ": _Param("interval")},
    # ローテーションは 90 度単位の回し方を数で持つ
    "ローテーション": {"90度回転": _Param("rotation", _quarter)},
    "扇クリッピング": {
        "中心X": _Param("center_x"),
        "中心Y": _Param("center_y", _flip),
        "基準角": _Param("rotation"),
        "範囲角": _Param("span"),
        "ぼかし": _Param("blur"),
    },
    "座標": {"X": _Param("pos_x"), "Y": _Param("pos_y", _flip)},
    # 拡大率 と リサイズ は拡大率と縦横別の X Y を掛け合わせるので表では写さない
    # （:func:`_zoom_filter`）
    "透明度": {"透明度": _Param("amount", _rest)},
    "回転": {"Z": _Param("rotation"), "X": _Param("rotation_x"), "Y": _Param("rotation_y")},
    # 万華鏡 長さ は鏡の三角の辺 繰り返し回数 は覆う範囲を三角何段ぶんにするか
    # AviUtl2 に長さと繰り返しを変えた見本を描かせ、模様の間隔と端の位置から読んだ
    "万華鏡": {
        "中心X": _Param("center_x"),
        "中心Y": _Param("center_y", _flip),
        "長さ": _Param("span"),
        "回転": _Param("angle"),
        "角数(偶数)": _Param("corners"),
        "繰り返し回数": _Param("repeats"),
        "固定サイズ": _Param("fixed_size"),
        "円形マスク": _Param("circle_mask"),
        "回転同期": _Param("spin_pattern"),
        "領域外を透過": _Param("clip_outside"),
    },
    # 個別オブジェクトの 2 つは、オブジェクト分割 で切ったマスの**位置**を動かす
    # 分け方は :func:`map_object` が前にある オブジェクト分割 から渡す
    "座標の拡大縮小(個別オブジェクト)": {
        "拡大率": _Param("scale"),
        "中心X": _Param("center_x"),
        "中心Y": _Param("center_y", _flip),
    },
    "座標の回転(個別オブジェクト)": {
        "角度": _Param("angle"),
        "中心X": _Param("center_x"),
        "中心Y": _Param("center_y", _flip),
    },
}

#: AviUtl のフィルタ名と、こちらのエフェクト種別
_FILTERS: dict[str, str] = {
    "平行光源(カメラ制御)": "light_directional",
    # AviUtl2 の古い版の名前（本体の中に別名として残っている）
    "並行光源(カメラ制御)": "light_directional",
    "スポット光源(カメラ制御)": "light_spot",
    "点光源(カメラ制御)": "light_point",
    "環境光(カメラ制御)": "light_ambient",
    "ライトブルーム(カメラ制御)": "light_bloom",
    "材質設定(カメラ制御)": "material_3d",
    "カメラ制御オプション": "camera_option",
    "手ぶれ": "camera_shake",
    "目標中心回転": "camera_orbit",
    "目標サイズ固定視野角": "camera_dolly_zoom",
    "立方体(カメラ制御)": "shape_cube_3d",
    "球体(カメラ制御)": "shape_sphere_3d",
    "ぼかし": "blur",
    "発光": "glow",
    "グロー": "glow",
    "拡散光": "glow",
    "色調補正": "color_correct",
    "クロマキー": "chroma_key",
    "縁取り": "border",
    "枠線": "border",
    "画像合成": "image_blend",
    "影": "shadow",
    "シャドー": "shadow",
    "ドロップシャドウ": "shadow",
    "シャープ": "sharpen",
    "ノイズ": "noise",
    "閃光": "flash",
    "グラデーションマップ": "gradient_map",
    "拡張色調補正": "color_grade",
    "特定色域変換": "color_range_shift",
    "領域拡張": "expand_area",
    "ミラー": "mirror",
    "ディスプレイスメントマップ": "displacement_map",
    "ランダム配置": "scatter",
    # 音声 AviUtl2 v2.1.6a の音声フィルタはこの 3 つだけ
    # 音声再生 は音声オブジェクトの置き方（映像の 標準描画 に当たる）で、
    # 項目が 音量調整 と同じなので同じエフェクトへ写す
    "音声再生": "audio_volume",
    "標準再生": "audio_volume",
    "音量調整": "audio_volume",
    "音量フェード": "audio_fade",
    "モノラル化": "audio_monaural",
    "モザイク": "mosaic",
    "マスク": "mask",
    "クリッピング": "crop",
    "リサイズ": "transform",
    "グラデーション": "gradient",
    "境界ぼかし": "border_blur",
    "エッジ抽出": "edge_detect",
    "凸エッジ": "bevel_light",
    "方向ブラー": "directional_blur",
    "放射ブラー": "radial_blur",
    "レンズブラー": "lens_blur",
    # 前は 残像（after_image）へ写していた AviUtl2 の絵は前のフレームの絵を積んで指数で
    # 薄れる尾だったが、本人の決め（#603）で AviUtl2 の再現ではなく、シャッターが開いている
    # 間の動きを重ねる本来のモーションブラー（motion_blur）へ写す
    "モーションブラー": "motion_blur",
    "色ずれ": "color_shift",
    # 単色化は「色」と「強さ」を持つ 単色塗り（fill）がそのまま当たる
    "単色化": "fill",
    # 反転は上下・左右の旗 AviUtl の ミラー は鏡像を映す別の効果なので写さない
    # （項目が 透明度・減衰・境目調整・ミラーの方向 で、こちらに当たるものが無い）
    "反転": "flip",
    "カラーキー": "color_key",
    "ルミナンスキー": "luminance_key",
    "斜めクリッピング": "crop_slant",
    "波紋": "ripple",
    "ラスター": "wave",
    "極座標変換": "polar",
    "リール回転": "reel_spin",
    "砕け散る": "crash",
    "粒子化": "dissolve",
    "振動": "random_move",
    "震える": "random_move",
    "反復移動": "repeat_move",
    "点滅": "repeat_opacity",
    "弾む": "jump",
    "円形配置": "circular_duplicate",
    "画像ループ": "tile",
    "振り子": "repeat_rotate",
    "ローテーション": "transform",
    "扇クリッピング": "shape_mask",
    "座標": "transform",
    "拡大率": "transform",
    "透明度": "opacity",
    "回転": "transform",
    "万華鏡": "kaleidoscope",
    "座標の拡大縮小(個別オブジェクト)": "split_pieces",
    "座標の回転(個別オブジェクト)": "split_pieces",
}

#: 絵を切るだけで、それ自体は絵を変えないフィルタ 後ろの 個別オブジェクト の効果へ分け方を渡す
_SPLIT = "オブジェクト分割"

#: AviUtl2 本体のフィルタのうち、写す先を新しく作った物（#594 :mod:`sashimono.effects.retouch`）
#: 値を組み直す 簡易変形・メッシュ変形・スクリプト制御・拡張色設定 は
#: :mod:`sashimono.compat.aviutl.retouch` が読む
_FILTERS |= {
    "ライト": "light",
    "ノイズ除去": "noise_reduction",
    "インターレース解除": "deinterlace",
    "オフスクリーン描画": "offscreen",
}
_PARAMS |= {
    "ライト": {
        "強さ": _Param("strength"),
        "拡散": _Param("spread"),
        "比率": _Param("ratio"),
        "逆光": _Param("backlight"),
    },
    "ノイズ除去": {
        "強さ": _Param("strength"),
        "範囲": _Param("range"),
        "しきい値": _Param("threshold"),
    },
}


#: 絵や音をそのまま素材として持つ中身 素材一覧へ載せる側（media_paths）と、
#: クリップを素材と結ぶ側（_content）の両方がここを見る 片方だけに足すと、
#: 一覧には載るのにクリップが空のまま、ということが起きる
_MEDIA_NAMES = frozenset({"動画ファイル", "画像ファイル", "音声ファイル"})

#: 左右を混ぜる音のフィルタ（:func:`_monaural`）
_MONAURAL = "モノラル化"

#: 音量の欄の上限（% ``audio_volume`` の ``volume``）
_LOUDEST = 400.0

#: 音声オブジェクトの置き方（映像の 標準描画 に当たる） オブジェクトが最初から持つ音量の欄
#: なので、写した音量調整に固定の印を付ける 音量調整 のフィルタは本人が足した物なので付けない
_SOUND_PLACEMENT = frozenset({"音声再生", "標準再生"})

#: ``音量`` と ``左右`` だけを持つ音の要素（:func:`_loudness`）
_SOUND_LEVELS = _SOUND_PLACEMENT | {"音量調整"}

#: 素材一覧へ載せる中身 音声波形表示は自分では素材にならないが、``ファイル`` の音を描く
#: 読み込ませないと、別の機械へ持っていったときに探し直せない
_LISTED_NAMES = _MEDIA_NAMES | {"音声波形表示"}


def media_paths(exo: ExoFile) -> tuple[str, ...]:
    """このファイルが参照している素材のパス

    読み込みは呼び出し側に任せる 互換層はファイルを開かない（開くと、
    素材が見つからないだけで対応付け全体が失敗しうる）
    """
    found: list[str] = []
    for obj in exo.objects:
        content = obj.content
        if content is None or content.name not in _LISTED_NAMES:
            continue
        path = _media_file(content)
        if path and path not in found:
            found.append(path)
    return tuple(found)


def _located_model(item: MappedObject, files: Mapping[str, str]) -> MappedObject:
    """モデルファイルのクリップの ``file`` を、読み込み元のフォルダで解いたパスにする"""
    source = item.clip.source
    if source is None or source.kind != MODEL_KIND:
        return item
    written = source.params.get("file")
    located = files.get(written) if isinstance(written, str) else None
    if located is None or located == written:
        return item
    return replace(item, clip=replace(item.clip, source=source.with_param("file", located)))


def model_paths(exo: ExoFile) -> tuple[str, ...]:
    """このファイルのモデルファイルが書いたパス（書いてあるまま 重なりを除いて出てきた順）

    素材とは別に、呼び出し側が読み込み元のフォルダから解く（:func:`map_exo` の ``files``）
    互換層はファイルを開かない
    """
    found: dict[str, None] = {}
    for obj in exo.objects:
        content = obj.content
        if content is not None and content.name == _MODEL:
            path = _media_file(content)
            if path:
                found.setdefault(path, None)
    return tuple(found)


def _media_file(entry: ExoEntry) -> str:
    """中身が読み込む素材ファイルのパス

    AviUtl2 は ``ファイル=``、AviUtl1 は ``file=`` と書く（AviUtl2 v2.1.6a に動画・画像・
    音声ファイルを置いて保存させ、3 つとも ``ファイル=`` だと確かめた） ``file`` だけを
    見ていたので、AviUtl2 の素材は素材一覧にもクリップにも載らず、中身の無い
    クリップになっていた
    """
    return entry.value("ファイル", "file").strip()


#: 音の無い素材を指すので置かなかった音声ファイルの記録 テンプレートの配置
#: （:func:`~sashimono.compat.catalog.place`）と同じ行に数える
SILENT_SOUND = "音の無い素材を指す音声ファイル（置かずに飛ばした）"


def map_exo(
    exo: ExoFile,
    project: Project,
    *,
    at_frame: int = 0,
    media: dict[str, MediaId] | None = None,
    items: Iterable[MediaItem] = (),
    report: CompatibilityReport | None = None,
    scenes: Mapping[int, SceneId] | None = None,
    layer_settings: Iterable[Aup2Layer] = (),
    files: Mapping[str, str] | None = None,
) -> list[Command]:
    """ファイル全体を、タイムラインへ置くコマンドの列にする

    ``scenes`` は AviUtl2 のシーンの番号から、読み込んで作ったこちらのシーンへの対応
    ``シーン`` オブジェクトはそのシーンのクリップになる（.aup2 の読み込み
    :func:`~sashimono.compat.looks.aup2_commands`） 結べない物は数えて置かない
    ``layer_settings`` は .aup2 のレイヤーの設定 新しく作ったトラックへ名前・非表示・ロックを写す
    ``files`` はモデルファイルが書いたパス（:func:`model_paths`）から、読み込み元のフォルダで解いた
    パスへの対応 描く側は書いたパスをそのまま開くので、相対のままだと作業中のフォルダしだいで
    見つからない（#654 の CodeRabbit）

    レイヤーはそのままトラックに対応させる AviUtl のレイヤー 1 が一番奥なので、
    こちらの映像トラックの並び（先頭が一番奥）と同じ向きになる

    混合の方式のプロジェクト（:func:`~sashimono.core.commands.layers.places_mixed`）では、
    レイヤー n を n 本目の混合トラック（レイヤー）にする
    （:func:`~sashimono.compat.layers.layer_tracks`）
    音声ファイル は絵を隠して、素材の 1 本目の音を鳴らす 動画ファイル は音を持たせない
    AviUtl は動画の音を別の 音声ファイル として書くので、持たせると二重に鳴る
    ``items`` はこれから登録する素材 鳴らす音の番号を素材から引くのに使う
    （登録済みの素材はプロジェクトから引く）

    分ける方式では 音声ファイル を音声トラックへ置く（テンプレートを置く
    :func:`~sashimono.compat.catalog.place` と同じ） 映像トラックへ置くと、音だけの素材は
    ``AddClip`` に断られて読み込み全体が失敗し、動画を指すものは動画がもう 1 枚描かれる
    """
    # catalog はこのモジュールを読み込むので、頭で読むと輪になる
    from sashimono.compat.catalog import _layer_clip, _split_sound, _tracks_for

    log = report if report is not None else global_report
    settings = tuple(layer_settings)
    # 非表示のレイヤーのグループは AviUtl2 でも効かなかった
    hidden = frozenset(setting.layer for setting in settings if setting.hidden)
    known = media or {}
    mixed = places_mixed(project)
    library = {item.id: item for item in (*project.media, *items)}

    def content(item: MappedObject) -> MediaItem | None:
        media_id = known.get(item.media_path) if item.media_path else None
        return library.get(media_id) if media_id is not None else None

    def silent(item: MappedObject) -> bool:
        # 分ける方式で音の無い素材を指す音声ファイルは、元のソフトでも何も鳴らさない
        # 音声トラックへ置くと断られる（混合のレイヤーは絵を隠して鳴らさずに置ける）
        # 黙って落とすと、読み込んだ数が合わない理由を追えないので数えて残す
        linked = content(item) if not mixed and _heard(item) else None
        if linked is None or linked.audio_streams:
            return False
        log.note_missing(SILENT_SOUND)
        return True

    def settled(item: MappedObject) -> MappedObject | None:
        bound = _bind_scene(item, scenes or {}, log)
        return None if bound is None or silent(bound) else _located_model(bound, files or {})

    # 焼くキーフレームの合計を 1 回の読み込みで枠に収める（:func:`motion.bake_budget`）
    with bake_budget():
        mapped = map_objects(exo, project.rate, report=log, hidden=hidden, settle=settled)
    if not mapped:
        return []

    commands: list[Command] = []
    layers = {item.layer for item in mapped}
    drawn = {item.layer for item in mapped if not _heard(item)}

    placements: list[tuple[MappedObject, Clip]] = []
    # 分ける方式で、音声付きの 動画ファイル から分けた音のクリップ 音声トラックへ置く
    split_sounds: list[tuple[MappedObject, Clip]] = []
    for item in mapped:
        linked = content(item)
        placed = Clip(
            timeline_start=item.clip.timeline_start + at_frame,
            duration=item.clip.duration,
            media_id=known.get(item.media_path) if item.media_path else None,
            source=item.clip.source,
            source_in=item.clip.source_in,
            speed=item.clip.speed,
            effects=item.clip.effects,
            opacity=item.clip.opacity,
            blend_mode=item.clip.blend_mode,
            native_size=item.clip.native_size,
            scene_id=item.clip.scene_id,
            group_target=item.clip.group_target,
        )
        # 素材を置いたときと同じ欄を持たせる 標準描画 と 音声再生 から写した物は印が
        # 付いているので、既定のままで写さなかった欄だけが足される
        # 中身の無いエイリアス（効果だけ）は置いても何も映らないので、欄も持たせない
        if item.with_sound and linked is not None and linked.has_video and linked.has_audio:
            # 音声付きの 動画ファイル（AviUtl2） 素材を置いたときと同じく絵と音に分けて置く
            # 組み立ては棚の配置（:func:`~sashimono.compat.catalog.place`）と同じ物を使う
            # 混合の方式では 1 本のクリップで絵と音を持ち、分ける方式ではリンクした 2 本にする
            if mixed:
                placed = _layer_clip(project, item, placed, linked, {item.media_path: linked}, log)
                # 音のグループが足したエフェクトは、絵の固定の欄の後ろに並ぶ ふつうの
                # エフェクトを固定の欄の前へそろえる 絵と音は互いに読まないので結果は同じ
                own = placed.effects
                if any(not e.fixed for e in item.audio_effects):
                    placed = replace(
                        placed,
                        effects=(*(e for e in own if not e.fixed), *(e for e in own if e.fixed)),
                    )
            else:
                placed, heard_part = _split_sound(placed, item, linked)
                if takes_picture_items(placed):
                    placed = with_fixed_items(placed, picture=True)
                if heard_part is not None:
                    split_sounds.append((item, with_fixed_items(heard_part, sound=True)))
            placements.append((item, placed))
            continue
        sound = _heard(item)
        picture = not sound and item.kind != "effects" and takes_picture_items(placed)
        placed = with_fixed_items(placed, picture=picture, sound=sound)
        if mixed and sound:
            stream = heard_stream(linked, 0, log)
            placed = replace(
                placed,
                show_picture=False,
                audio_stream=stream,
                stream_index=placed.stream_index if stream is None else stream,
            )
        elif sound and linked is not None:
            # 動画を指すときに 0 番のまま鳴らすと、映像のストリームを音として読みに行く
            placed = replace(placed, stream_index=linked.audio_streams[0].index)
        placements.append((item, placed))

    # レイヤーのトラックは置く物の時刻を見て決める 元の番号の所が埋まっていれば、全部を
    # 一番手前の新しいトラックへ並べる（棚の配置と同じ決まり :mod:`sashimono.compat.layers`）
    spans: dict[int, list[tuple[int, int]]] = {}
    for item, clip in placements:
        if mixed or not _heard(item):
            spans.setdefault(item.layer, []).append((clip.timeline_start, clip.timeline_end))
    if mixed:
        tracks = layer_tracks(project, layers, commands, heard_only=layers - drawn, spans=spans)
    else:
        # 分ける方式の音声ファイルは音声トラックへ置くので、映像トラックは作らない
        tracks = _tracks_for(project, drawn, commands, spans) if drawn else {}

    # 分ける方式の音声トラックは重なりを見て空いている所を探す 映像と同じくレイヤー番号を
    # そのまま番号にすると、10 段目の効果音のために音声トラックを 10 本作ることになる
    heard = (
        {}
        if mixed
        else _sound_tracks(
            project,
            [(item, clip) for item, clip in placements if _heard(item)] + split_sounds,
            hidden,
            commands,
        )
    )
    for item, clip in placements:
        track = heard[id(clip)] if not mixed and _heard(item) else tracks[item.layer]
        commands.append(AddClip(track.id, clip))
    for _item, clip in split_sounds:
        commands.append(AddClip(heard[id(clip)].id, clip))
    heard_layers = {item.layer for item, _clip in placements if not mixed and _heard(item)}
    heard_layers |= {item.layer for item, _clip in split_sounds}
    _copy_layer_settings(
        project,
        tracks,
        settings,
        commands,
        log,
        heard_layers=heard_layers,
        pictures=None if mixed else drawn,
    )
    return commands


def _sound_tracks(
    project: Project,
    sounds: list[tuple[MappedObject, Clip]],
    hidden: frozenset[int],
    commands: list[Command],
) -> dict[int, Track]:
    """分ける方式の音のクリップを置く音声トラック 非表示のレイヤーの音はミュートした別のトラックへ

    音声トラックはレイヤーの番号ではなく空きで選ぶので、非表示のレイヤーの音を同じ決め方で
    置くと、表示しているレイヤーの音と同じトラックに並び、ミュートできずに鳴る（PR #590 の
    Codex の指摘） 先に表示している物を置き、非表示の物は今あるトラックとさっき足した
    トラックを使わずに新しいトラックへ置いて、そのトラックだけをミュートする
    """
    # catalog はこのモジュールを読み込むので、頭で読むと輪になる
    from sashimono.compat.catalog import _sound_tracks_for

    shown = [pair for pair in sounds if pair[0].layer not in hidden]
    quiet = [pair for pair in sounds if pair[0].layer in hidden]
    chosen = _sound_tracks_for(project, shown, commands)
    if not quiet:
        return chosen
    added = [
        command.track
        for command in commands
        if isinstance(command, AddTrack) and command.track.kind is TrackKind.AUDIO
    ]
    # 今あるトラックと足したトラックをロックした写しで選ばせる ロックした物は選ばないので
    # 必ず新しいトラックになり、名前の番号も足した物の続きになる
    view = project.with_timeline(
        replace(
            project.timeline,
            tracks=tuple(
                replace(track, locked=True) if track.kind is TrackKind.AUDIO else track
                for track in (*project.timeline.tracks, *added)
            ),
        )
    )
    muted = _sound_tracks_for(view, quiet, commands)
    for track in {track.id: track for track in muted.values()}.values():
        commands.append(SetTrackState(track.id, muted=True))
    return {**chosen, **muted}


def _bind_scene(
    item: MappedObject, scenes: Mapping[int, SceneId], log: CompatibilityReport
) -> MappedObject | None:
    """``シーン`` オブジェクトを、読み込んだシーンのクリップにする 結べなければ置かない

    映すシーンが無いクリップは何も映さず、中身の無い枠だけが残る 置かずに数える
    """
    if item.scene_number is None:
        return item
    scene_id = scenes.get(item.scene_number)
    if scene_id is None:
        log.note_missing("未対応の中身: シーン")
        return None
    # シーンの中の時刻は秒で持つ（棚の配置のまとめたシーンと同じ決まり） 再生位置 は
    # 素材と同じく秒で書かれているので、写した切り出し位置をそのまま使う
    return replace(item, clip=replace(item.clip, scene_id=scene_id, native_size=False))


def _copy_layer_settings(
    project: Project,
    tracks: Mapping[int, Track],
    settings: Iterable[Aup2Layer],
    commands: list[Command],
    log: CompatibilityReport,
    *,
    heard_layers: Iterable[int] = (),
    pictures: Iterable[int] | None = None,
) -> None:
    """.aup2 のレイヤーの名前・非表示・ロックを、この読み込みで作ったトラックへ写す

    分ける方式で音だけを置いたレイヤー（``heard_layers``）は、音声トラックを空きで選んでほかの
    レイヤーの音と分け合うので、名前とロックは写さずに数える（非表示はミュートしたトラックへ
    分けてある :func:`_sound_tracks`）

    ``pictures`` は分ける方式で絵を置いたレイヤー 映像トラックは番号の間も埋めて作るので、
    絵を置かなかったレイヤーにも空のトラックが当たる そこへ名前やロックを付けると、音の側で
    落とした設定に気付けない（PR #590 の CodeRabbit の指摘） 混合の方式では ``None``
    （レイヤーのトラックが絵も音も持つ）

    非表示はミュートにする こちらはミュートしたトラックを描かず鳴らさない（AviUtl2 の非表示も
    そのレイヤーを描かない） 写さないと、作者が隠していた下書きや控えのオブジェクトが表に出る
    本人が元から持っていたトラックへ置いたときは、本人のトラックの状態を変えずに数える
    """
    existing = {track.id for track in project.timeline.tracks}
    sound_only = set(heard_layers)
    drawn = None if pictures is None else set(pictures)
    for setting in settings:
        track = tracks.get(setting.layer)
        if drawn is not None and setting.layer not in drawn and setting.layer in sound_only:
            # 音だけのレイヤーの名前を、番号の間を埋めた空の映像トラックへ付けない 何も置かない
            # レイヤーは、その番号のトラックへ今までどおり写す（黙って落とさない）
            track = None
        if track is None:
            if setting.layer in sound_only:
                for wanted, what in ((setting.locked, "ロック"), (bool(setting.name), "名前")):
                    if wanted:
                        log.note_missing(
                            f"AviUtl2 のレイヤーの{what}（音声トラックは分け合うので写さない）"
                        )
            continue
        if track.id in existing:
            # 本人のトラックの状態は変えない 写さなかった物は 1 つずつ数える（PR #590 の
            # Sourcery の指摘 名前とロックも黙って落とさない）
            for wanted, what in (
                (setting.hidden, "非表示"),
                (setting.locked, "ロック"),
                (bool(setting.name), "名前"),
            ):
                if wanted:
                    log.note_missing(
                        f"AviUtl2 のレイヤーの{what}（今あるトラックへ置いたので写さない）"
                    )
            continue
        if setting.name:
            commands.append(RenameTrack(track.id, setting.name))
        if setting.hidden or setting.locked:
            commands.append(
                SetTrackState(
                    track.id,
                    muted=True if setting.hidden else None,
                    locked=True if setting.locked else None,
                )
            )


def _heard(item: MappedObject) -> bool:
    """音声トラックへ置くものか 音声ファイルは指す素材に映像があっても音だけを使う"""
    return item.kind == "音声ファイル"


def map_objects(
    exo: ExoFile,
    rate: FrameRate,
    *,
    report: CompatibilityReport | None = None,
    hidden: frozenset[int] = frozenset(),
    settle: Callable[[MappedObject], MappedObject | None] | None = None,
) -> list[MappedObject]:
    """ファイルのオブジェクトをまとめて写す ほかのレイヤーへ効く物もここで解く

    ``settle`` は置く側が 1 つずつ仕上げる手 ``None`` を返した物は置かない 全部を写してから除くと、
    置かない物の点が焼く枠を使ったままになり、後ろの物の動きが止まる

    1 つずつ写す :func:`map_object` では、音のグループやオーディオバッファがどの音を受け持つかが
    分からない それ自身は置いても何も出さないので、並びからは除く
    測ったのは AviUtl2 だけなので、AviUtl1 の .exo と .exa には当てず 1 つずつ写す
    """
    log = report if report is not None else global_report

    def one(obj: ExoObject) -> MappedObject | None:
        with claimed_points() as claim:
            item = map_object(obj, rate, report=log)
            if item is not None and item.kind == _TIME_CONTROL and exo.generation >= 2:
                item = None
            if item is not None and settle is not None:
                item = settle(item)
            if item is None:
                claim.drop()
            return item

    if exo.generation < 2:
        return [item for obj in exo.objects if (item := one(obj)) is not None]
    objects = nested_composites(widened_groups(exo.objects, log, hidden), log, hidden)
    composed = still_in_composites(objects, log, hidden)
    mapped: list[MappedObject] = []
    controls: list[SoundControl] = []
    for obj in objects:
        if obj.content is None or obj.content.name not in _SOUND_CONTROLS:
            item = one(obj)
            if item is not None:
                if (item.layer, item.clip.timeline_start) in composed:
                    item = replace(item, clip=_off_target(item.clip, item.kind))
                mapped.append(item)
            continue
        # 読むのは 1 度だけ :func:`map_object` にも通して 2 度読むと、焼く枠を 2 重に使い、
        # 2 度目だけ枠に入らずに止まった動きが、記録に残らないまま先頭の値になる
        control, lined = borrowed_pair(partial(_sound_control, obj), log, _bends)
        if control is not None:
            # 受け持つ音へ写す時に枠へ入らなければ、動きを止める前に補間移動だけを直線へ戻す
            control = replace(control, lined=lined)
        # 非表示のレイヤーの物は効かない 写せない所は、表示へ戻す時のために数えておく
        if control is not None and obj.layer not in hidden:
            controls.append(control)
    off_target = frozenset((obj.layer, obj.start) for obj in objects if not obj.group_target)
    _note_blurred_lights(mapped, log, hidden)
    return with_sound_controls(mapped, controls, log, fps=float(rate.fps), off_target=off_target)


def _note_blurred_lights(
    mapped: Sequence[MappedObject],
    log: CompatibilityReport,
    hidden: frozenset[int],
) -> None:
    """グループ制御に積んだ モーションブラー が掛かる光を記録する

    描く側はグループに積んだ効果を光に当てない（``engine/render/groups.py``） AviUtl2 でも
    ほかの効果は効かないが、これだけは直に積んだ時と同じだけ光を明るくした（#595 の
    ``fad_by_group_motion_*``） 光を 1 つずつ写す所からはグループが見えないので、ここで数える
    """
    groups = sorted(
        (item for item in mapped if item.clip.is_group and item.layer not in hidden),
        key=lambda item: -item.layer,
    )
    blurring = {
        id(item)
        for item in groups
        if any(effect.enabled and effect.kind == "motion_blur" for effect in item.clip.effects)
    }
    if not blurring:
        return
    for item in mapped:
        clip = item.clip
        if not is_light(clip):
            continue
        for group in groups:
            assert group.clip.source is not None
            if not clip.group_target and not group_as_one(group.clip):
                # 外した光も、1 枚の絵にまとめるグループには入る
                continue
            reach = group.clip.source.params.get(GROUP_LAYERS)
            if (
                isinstance(reach, int)
                and group.layer < item.layer
                and (reach == 0 or item.layer - group.layer <= reach)
                and group.clip.timeline_start < clip.timeline_end
                and clip.timeline_start < group.clip.timeline_end
            ):
                if id(group) in blurring:
                    log.note_missing(f"{item.kind}に掛かるグループ制御のモーションブラー")
                    break
                if (
                    not group.clip.group_target
                    and group.clip.timeline_start <= clip.timeline_start
                    and clip.timeline_end <= group.clip.timeline_end
                ):
                    # 対象から外したグループより外は、受け持つ物に効かない
                    break


def _bends(control: SoundControl | None) -> bool:
    """中間点のある補間移動を持つか 値が 2 つの物は 1 本のベジェで、直線へ戻しても点は減らない"""
    return control is not None and any(
        isinstance(value, AnimatedValue) and is_curved(value) and len(value.keyframes) > 2
        for effect in (*control.filters, *control.volume)
        for value in effect.params.values()
    )


def _sound_control(obj: ExoObject, log: CompatibilityReport) -> SoundControl | None:
    """グループ制御(音声) と オーディオバッファ を読む 音を変え方の分からない物は ``None``

    AviUtl2 v2.1.6a に正弦波を書き出させて測った（``tools/aviutl_sound_probes.py``）

    - 音量 と 左右 は 音声再生 と同じ掛かり方で、受け持つ物の値へさらに掛かる（50 と 50 で 0.25）
    - 値と動きはグループの時刻で読む 頭のずれた音でも、動きはグループの頭から数える
    - 積んだ 音量調整 も同じ所で掛かる モノラル化 より前に積んでも、混ぜた後に振った
    - 積んだフィルタも受け持つ音に掛かり、音量フェード はグループの両端で上がり下がりする
    - オーディオバッファ は奥のレイヤーまでの音に 音声再生 の値を掛けて鳴らし直す
      ``オーディオバッファをクリア`` を切ると、元の音に重ねて鳴る（1 と 0.5 で 1.5）
    """
    content = obj.content
    assert content is not None
    points = obj.relative_points()
    buffer = content.name == AUDIO_BUFFER
    if buffer:
        if _is_off(content.params.get("オーディオバッファをクリア", "1")):
            log.note_missing("オーディオバッファをクリアせずに重ねる")
            return None
        _note_dropped(content, {"オーディオバッファをクリア"}, log)
        volume: list[Effect] = []
    else:
        _note_dropped(content, {"音量", "左右", REACH_KEY}, log)
        volume = _loudness(content, points, log)
    filters: list[Effect] = []
    for entry in obj.filters():
        if entry.name in _SOUND_PLACEMENT:
            _note_dropped(entry, {"音量", "左右"}, log)
            volume += _loudness(entry, points, log)
        elif entry.name == _MONAURAL:
            filters += _monaural(entry, points, log)
        elif entry.name == "音量調整":
            _note_dropped(entry, {"音量", "左右"}, log)
            volume += _loudness(entry, points, log)
        elif entry.name == "音量フェード":
            fade = _filter(entry, points, log)
            if fade is not None:
                filters.append(fade)
        else:
            log.note_missing(f"{content.name}に積んだフィルタ: {entry.name}")
    return SoundControl(
        layer=max(1, obj.layer),
        start=obj.start,
        end=obj.start + obj.duration,
        reach=0 if buffer else _target_layers(content, log, unreadable=0),
        buffer=buffer,
        group_target=obj.group_target,
        filters=tuple(filters),
        volume=tuple(volume),
    )


def _loudness(entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport) -> list[Effect]:
    """``音量`` と ``左右`` を音量調整へ 400% を越える分はもう 1 つ重ねる

    AviUtl2 は 500 で 5 倍に鳴った こちらの音量の欄は 400% までなので、1 つでは切られる
    """
    level = animated_value(
        entry.params.get("音量"),
        points=points,
        log=log,
        label=f"{entry.name}の音量",
        default=100.0,
    )
    pan = animated_value(
        entry.params.get("左右"), points=points, log=log, label=f"{entry.name}の左右"
    )
    definition = registry.require("audio_volume")
    top = max((key.value for key in level.keyframes), default=level.static)
    if top <= _LOUDEST:
        return [definition.create(volume=level, pan=pan)]
    boost = min(top / _LOUDEST, _LOUDEST / 100.0)
    return [
        definition.create(volume=_mapped(level, lambda value: value / boost), pan=pan),
        definition.create(volume=100.0 * boost),
    ]


def _monaural(entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport) -> list[Effect]:
    """モノラル化 を、音量調整とモノラル化の 2 つへ

    AviUtl2 に左だけの音と右だけの音を鳴らさせると、``比率`` 0 はどちらも両側から元の大きさで
    鳴り（左 + 右）、100 は右だけ、-100 は左だけが両側から鳴った 25 は左が 0.75・右が 1
    こちらのモノラル化は左右の平均なので、先に 2 倍にし、比率の向きへ振ってから混ぜる
    """
    ratio = animated_value(
        entry.params.get("比率"),
        points=points,
        log=log,
        label="モノラル化の比率",
        convert=lambda value: min(max(value, -100.0), 100.0),
    )
    _note_dropped(entry, {"比率"}, log)
    return [
        registry.require("audio_volume").create(volume=200.0, pan=ratio),
        registry.require("audio_monaural").create(ratio=100.0),
    ]


def map_object(
    obj: ExoObject, rate: FrameRate, *, report: CompatibilityReport | None = None
) -> MappedObject | None:
    """1 オブジェクトをクリップへ 写せなければ ``None``

    回る動きとスクリプトの移動方法は、オブジェクトを丸ごと焼いてみて、残る点が読み込みの枠に
    入るかで採るか止めるかを決める（:func:`~sashimono.compat.aviutl.motion.baked_object`）
    """
    log = report if report is not None else global_report
    return baked_object(lambda notes: _map_object(obj, rate, notes), log)


def _off_target(clip: Clip, kind: str) -> Clip:
    """グループ制御の対象から外したクリップ もともと動かされない物はそのまま

    フィルタ・カメラ制御・場面切り替えにまで印を付けると、絵が変わらないのに新しい版で書く
    音声ファイルも同じ 受け持つ音のグループは読み込みで解き終えている（:func:`with_sound_controls`）
    """
    if kind == "音声ファイル" or clip.is_filter or clip.is_camera or clip.is_transition:
        return clip
    return replace(clip, group_target=False)


def _map_object(obj: ExoObject, rate: FrameRate, log: CompatibilityReport) -> MappedObject | None:
    """:func:`map_object` の中身 ``log`` は焼いてみる間は仮の記録先"""
    content = obj.content
    if content is None:
        return None
    if content.name in _SOUND_CONTROLS and _measured(content):
        # 置き物にはならない 受け持つ物へ写すのは :func:`map_objects` ここでは写せない所だけ数える
        _sound_control(obj, log)
        return None

    if content.name in _EFFECT_ONLY:
        # 中身を持たず、効果だけを入れたエイリアス 置いても何も映らず、今のクリップへ
        # 着せて使う（YMM4 のエフェクトだけのテンプレートと同じ扱い）
        # 中身として読むと、効果が丸ごと「未知のオブジェクト」として捨てられていた
        source, media_path, kind = None, "", "effects"
        stacked: tuple[ExoEntry, ...] = obj.entries
    else:
        source, media_path, kind = _content(content, obj.relative_points(), log)
        stacked = tuple(obj.filters())
    effects: list[Effect] = []
    if content.name == _VIGNETTE_OBJECT:
        effects.append(_vignette(content, obj.relative_points(), log))
    if content.name == _PARTIAL_FILTER_OBJECT:
        # 部分フィルタ は範囲を自分で持つフィルタオブジェクト 範囲を列の頭に積むと、後ろの
        # フィルタ効果は範囲の中だけに掛かる（エンジンの部分フィルタの決まりと同じ）
        effects.append(_partial_filter(content, obj.relative_points(), log))
    if kind == _CUSTOM_OBJECT and source is not None:
        # 中身を作るスクリプトは列の先頭 後ろのフィルタは、スクリプトが作った絵に掛かる
        found = _find_script(content.params.get("name", ""), "obj")
        script = _script_values(found, content, obj.relative_points(), log) if found else None
        if script is not None:
            effects.append(script)
    scene_name = _scene_change_name(content)
    if kind == _SCENE_CHANGE and scene_name and scene_name not in _BUILT_IN_SCENE_CHANGES:
        # 切り替えを描くスクリプトは場面切り替えの効果の列に積む 描く側は種類（.scn）で
        # 見分け、前の場面へ掛ける効果とは別に走らせる 見つからない物は :func:`_scene_change`
        # が数えてある
        found = _find_script(scene_name, "scn")
        if found is not None:
            scene = _script_values(found, _adjust_as_track0(content), obj.relative_points(), log)
            if scene is not None:
                effects.append(scene)
    opacity = AnimatedValue(1.0)
    blend = "normal"
    # 中間点はオブジェクトの持ち物 トラックバーの値はこの点の数だけ並ぶ
    points = obj.relative_points()
    placement: dict[str, AnimatedValue] | None = None
    if content.name == _GROUP_CONTROL:
        # グループ制御は自分の項目に位置・拡大率・回転を持つ 標準描画 と同じ名前なので同じく読む
        # AviUtl2 に描かせると、受け持つ四角は画面の中央を支点に拡大・回転してからグループの
        # 位置だけずれた（#595 の ``ogr01``〜``ogr03``） こちらのグループ制御の決まりと同じ
        # 奥行き（Z）と X・Y 軸の傾きも同じ所に出た（``ogr05``〜``ogr10`` と ``ogr13``）
        placement = _placement(content, points, log)
        if not _measured(content) and _moves_off_zero(content.params.get("Z")):
            log.note_missing("グループ制御の Z")
    # オブジェクト分割 の分け方 切らないうちは 1 マスなので、個別の効果は何も動かさない
    # （AviUtl2 でも分割なしの 個別の拡大 50 は元の絵のままだった）
    grid: dict[str, ParamValue] = {}
    #: まだ中身のすぐ後ろか テキストの塗りへ写せるのは、中身のすぐ後ろの
    #: グラデーション 1 つだけ（#312） 読めないフィルタ・オブジェクト分割・写した塗りの
    #: 後ろの物は、前の物が変えた絵に掛かるので写さない
    at_head = True
    #: 音として鳴らすときに掛けるエフェクト 音声付きの 動画ファイル の 映像再生 の音量と左右
    heard_effects: list[Effect] = []
    with_sound = _with_sound(content)

    for entry in stacked:
        if entry.name == _SPLIT:
            at_head = False
            grid = _split_grid(entry, points, log)
            continue
        if entry.name == _PARTICLE_OUTPUT and _measured(entry):
            # 位置も粒ごとに生まれた時の値で決まるので、置く所（変形）へは渡さない 渡すと、
            # 放つ所を動かしたときに、もう放った粒まで一緒に動く
            seed = (obj.layer * 1009 + obj.start) % 100000
            effects.append(
                _measured_particles(
                    entry,
                    points,
                    log,
                    seed,
                    duration=obj.duration,
                    fps=float(rate.fps),
                    # 前のフィルタは絵を広げうるので、図形をそのまま放つ時だけ大きさが分かる
                    reach=None if effects else _shape_reach(source),
                )
            )
            blend = _blend_of(entry, log)
            continue
        if entry.name == _PARTICLE_OUTPUT:
            # 置き方の 1 つ 位置だけを置く所へ、粒の動きは粒のエフェクトへ分ける
            # 拡大率と回転角は粒 1 つずつの物なので、置く所（全体を拡大・回す）へは渡さない
            placement = _placement(
                replace(
                    entry, params={k: entry.params[k] for k in ("X", "Y", "Z") if k in entry.params}
                ),
                points,
                log,
            )
            effects.append(_particle_output(entry, points, log))
            continue
        if entry.name in _DRAW_NAMES:
            placement = _placement(entry, points, log)
            opacity = animated_value(
                entry.params.get("透明度"),
                points=points,
                log=log,
                label="描画設定の透明度",
                convert=lambda value: 1.0 - value / 100.0,
            )
            blend = _blend_of(entry, log)
            if content.name in _LIGHTS and blend == "normal" and _measured(content):
                # 光は 合成モード が通常でも下の絵へ足される（灰 128 の上で、黒の上の値が
                # そのまま足された #595 の wfl_gray wlf_gray0）
                # 光輪だけをスクリーンにしても、下の絵とは足した方が近い（差 0.72 と 3.37）
                blend = "add"
            if entry.name == _PLAYBACK_DRAW and with_sound:
                heard_effects.extend(_playback_sound(entry, points, log))
            elif entry.name == _PLAYBACK_DRAW and kind == _SCENE and _measured(entry):
                # シーンは絵と音が 1 つのクリップなので、音量もそのクリップに積む 既定のまま
                # なら欄を増やさない
                effects.extend(
                    effect
                    for effect in _loudness(entry, points, log)
                    if effect.params != registry.require(effect.kind).default_params()
                )
            continue

        if entry.name == EXTENDED_COLOUR:
            # 中身の色を塗り替える 中身のすぐ後ろでなければ AviUtl2 でも何も変わらなかった（#594）
            source = extended_colour(entry, source, at_head=at_head, log=log)
            at_head = False
            continue
        if entry.name == _MONAURAL and _measured(entry):
            effects = before_levels(effects, _monaural(entry, points, log))
            at_head = False
            continue
        if entry.name in _SOUND_LEVELS and _measured(entry):
            # 固定の欄にするのは 1 つ目だけ 400% を越える分は、ふつうのエフェクトで重ねる
            level, *boost = _loudness(entry, points, log)
            _note_dropped(entry, {"音量", "左右"}, log)
            effects.extend((replace(level, fixed=entry.name in _SOUND_PLACEMENT), *boost))
            at_head = False
            continue
        effect = _filter(entry, points, log)
        if effect is not None and effect.kind == "camera_shake" and entry.generation >= 2:
            # AviUtl2 の揺れはレイヤーごとに違い、同じレイヤーならどこから始めても同じだった
            # （#671） 種の欄にレイヤーの番号（AviUtl2 の 0 始まり）を入れ、作品の側でも
            # レイヤーの違うカメラが同じ揺れにならないようにする
            effect = replace(
                effect, params={**effect.params, "seed": AnimatedValue(float(obj.layer - 1))}
            )
        head, at_head = at_head, False
        if effect is not None and source is not None and head:
            # テキストのすぐ後ろのグラデーションは、テキストの塗りとして読む（#312）
            # 写せない物（縁のある字など）はエフェクトのまま並びに残る
            folded = text_gradient_fill(effect, source)
            if folded is not None:
                source = replace(source, params={**source.params, **folded})
                continue
        if effect is not None and entry.name in _SOUND_PLACEMENT:
            effect = replace(effect, fixed=True)
        if effect is not None and effect.kind == "split_pieces":
            effect = replace(effect, params={**effect.params, **grid})
            merged = _merge_pieces(effects[-1], effect, log) if effects else None
            if merged is not None:
                effects[-1] = merged
                continue
        if effect is not None and effects and _hides_fill(effects[-1], effect):
            # 輝度を保持する 単色化 を続けて置くと、AviUtl2 は前の色を残さず後の色だけで塗る
            # （#593 黒→赤→灰色が黒になる 測った差 0.00〜0.14） こちらの塗りは明るさを
            # 0〜1 で切るので、順に掛けると前の色の明るさが残って最大 27 ずれる
            effects[-1] = effect
            continue
        if effect is not None:
            effects.append(effect)
            if entry.name == "クリッピング":
                recentred = _clip_recentre(entry, points, log)
                if recentred is not None:
                    effects.append(recentred)

    if (
        placement is not None
        and source is not None
        and content.name in _GRAINS
        and _measured(content)
        and _is_off(content.params.get(_AS_ONE_OBJECT, "0"))
    ):
        source, placement = _grain_by_grain(content, source, placement, log)

    if (
        placement is not None
        and source is not None
        and source.params.get("shape") == "motion_trail"
    ):
        # 移動軌跡は自分の位置の**動き**をたどって線を引く 位置は図形へ渡し、
        # 変形からは外す 両方に残すと、線を描いた絵をもう一度その位置へずらして
        # 軌跡が 2 倍の所に出る
        source = source.with_param("pos_x", placement["pos_x"]).with_param(
            "pos_y", placement["pos_y"]
        )
        placement = {**placement, "pos_x": AnimatedValue(0.0), "pos_y": AnimatedValue(0.0)}

    if content.name in _LIGHTS and _measured(content):
        # AviUtl2 の光は、積んだフィルタを通らずに直に下の絵へ描かれる 透明度・フェード・
        # 拡大率・ぼかし・単色化・震える など 18 種を積んでも絵は同じだった（#595 の
        # fad_by_*） 切って残すと、同じ絵のまま、積んであった物も見える
        if any(effect.enabled and effect.kind == "motion_blur" for effect in effects):
            # これだけは光を重ね描きして明るくした（頭のコマは弱く、次のコマから一定）
            # 重ね方の決まりが分からない
            log.note_missing(f"{content.name}に積んだモーションブラー")
        effects = [replace(effect, enabled=False) for effect in effects]

    # 位置・拡大・回転は変形エフェクトへ AviUtl では描画設定だが、こちらでは
    # クリップの持ち物ではないので、同じ見た目になるエフェクトへ写す
    if placement is not None and any(
        value.is_animated or value.static != _PLACEMENT_DEFAULTS[name]
        for name, value in placement.items()
    ):
        transform = registry.get("transform")
        if transform is not None:
            # 標準描画 はオブジェクトが最初から持つ欄 置くときに同じ種類を足さないよう
            # 印を付ける（:func:`sashimono.core.commands.fixed.with_fixed_items`）
            # 効き方は AviUtl2 と同じ 傾ける順が Y 軸から先になる（変形の標準は X 軸が先）
            centred: dict[str, ParamInput] = {}
            if any(
                placement[name].is_animated or placement[name].static != 0.0 for name in _ANCHORS
            ):
                centred = {"pivot_h": "center", "pivot_v": "middle", "move_to_pivot": True}
            effects.append(
                replace(transform.create(**placement, **centred, manner="aviutl"), fixed=True)
            )
    if with_sound and _measured(content):
        # 動画に積んだ音のフィルタは音の側へ 絵の側に残すと、絵と音を分けて置く方式で
        # 絵のクリップに付いて鳴らない（音量調整 50 の動画が元の大きさで鳴った #595）
        heard_effects = [e for e in effects if _changes_sound(e)] + heard_effects
        effects = [e for e in effects if not _changes_sound(e)]
    # 固定の欄（配置・音量）は列の末尾へ集める AviUtl も フィルタを掛けた絵を最後に
    # 標準描画 で置き、音声再生 で鳴らす 先頭や途中に残すと、読み込んだフィルタが
    # 欄の後ろに閉じ込められ、あとで足したエフェクトと並べ替えられない
    effects = [e for e in effects if not e.fixed] + sorted(
        (e for e in effects if e.fixed), key=lambda e: fixed_rank(e.kind)
    )

    source_in, speed = _playback(content, rate, log)
    clip = Clip(
        timeline_start=obj.start,
        duration=obj.duration,
        source=source,
        source_in=source_in,
        speed=speed,
        effects=tuple(effects),
        opacity=opacity,
        blend_mode=blend,
        # AviUtl は画像・動画を拡大率 100 で素材の画素の大きさに置く
        native_size=bool(media_path) and source is None and kind != "音声ファイル",
    )
    if not obj.group_target:
        clip = _off_target(clip, kind)
    return MappedObject(
        clip=clip,
        layer=max(1, obj.layer),
        media_path=media_path,
        kind=kind,
        has_span=obj.span_given,
        with_sound=with_sound,
        audio_effects=tuple(heard_effects),
        scene_number=content.integer(_SCENE, 0) if kind == _SCENE else None,
    )


def _measured(entry: ExoEntry) -> bool:
    """AviUtl2 の物か 音とグループの決まり（#595）は AviUtl2 でだけ測った

    AviUtl1 の物へ推測で当てると、今まで読めていた .exo の音と絵が理由なく変わる
    """
    return entry.generation >= 2


def _changes_sound(effect: Effect) -> bool:
    definition = registry.get(effect.kind)
    return definition is not None and definition.audio_process is not None


def _with_sound(content: ExoEntry) -> bool:
    """動画ファイル が自分の音も鳴らすか（AviUtl2 の ``音声付き=1``）

    AviUtl2 は 動画ファイル を ``音声付き=1`` にすると、別の 音声ファイル を置かずに動画の
    音を鳴らす 本人の .aup2 22 本では 104 本の動画ファイルがどれも音声付きで、同じ動画を指す
    音声ファイル は無かった 持たせないと、録画を並べた作品の音が全部消える
    AviUtl1 の .exo は同じ動画の音を 音声ファイル として別に書くので、この項目は無く偽のまま
    """
    if content.name != "動画ファイル":
        return False
    return content.params.get("音声付き", "0").strip() not in ("", "0")


def _playback_sound(
    entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport
) -> list[Effect]:
    """映像再生 の 音量 と 左右 を、音のクリップの音量の欄へ

    項目は 音声再生 と同じ名前と単位なので、同じ写し方（``audio_volume``）を通す 欄として
    最初から持つ物なので固定の印を付ける（:data:`_SOUND_PLACEMENT` と同じ扱い）
    """
    sound = ExoEntry(
        name="音声再生",
        params={key: entry.params[key] for key in ("音量", "左右") if key in entry.params},
        generation=entry.generation,
    )
    if not _measured(entry):
        effect = _filter(sound, points, log)
        return [] if effect is None else [replace(effect, fixed=True)]
    level, *boost = _loudness(sound, points, log)
    return [*boost, replace(level, fixed=True)]


def _split_grid(
    entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport
) -> dict[str, ParamValue]:
    """オブジェクト分割 の横と縦の数を、個別の効果のパラメータとして読む"""
    grid: dict[str, ParamValue] = {}
    for source_name, target in (("横分割数", "columns"), ("縦分割数", "rows")):
        grid[target] = animated_value(
            entry.params.get(source_name),
            points=points,
            log=log,
            label=f"{_SPLIT}の{source_name}",
            default=1.0,
        )
    # 横と縦の数のほかに使われている項目があれば記録する 黙って捨てると、
    # 写せたつもりのまま違う絵が出る（ほかのフィルタと同じ扱い）
    _note_dropped(entry, {"横分割数", "縦分割数"}, log)
    return grid


def _merge_pieces(previous: Effect, effect: Effect, log: CompatibilityReport) -> Effect | None:
    """続けて積んだ 個別オブジェクト の拡大と回転を 1 つにまとめる

    2 つ目の効果は、1 つ目で動いた後のマスを動かす こちらのエフェクトは
    分けた升目の位置から動かすので、別々に並べると 2 つ目が元の升目を基準に
    読み直し、動いた後の断片が欠けたり元の場所に残ったりする

    値が動かなければ、マスの真ん中の行き先は「拡大・回転 + 平行移動」の 1 つの式に
    畳める（軸の違う変形や、拡大どうしが続いても同じ） 値が動くときは、軸が同じで
    片方が拡大だけ・もう片方が回転だけの組に限って畳む（順番を入れ替えても同じ所へ行く）
    それ以外は畳めないので、分けて並べたうえで記録に残す
    """
    if previous.kind != "split_pieces":
        return None
    if any(previous.params.get(key) != effect.params.get(key) for key in ("columns", "rows")):
        return None
    first, second = _piece_stage(previous), _piece_stage(effect)
    if first is not None and second is not None:
        return replace(previous, params={**previous.params, **_compose(first, second)})
    same = ("center_x", "center_y", "offset_x", "offset_y")
    unit = {"scale": AnimatedValue(100.0), "angle": AnimatedValue(0.0)}
    params = dict(previous.params)
    merged = all(previous.params.get(key) == effect.params.get(key) for key in same)
    for name, idle in unit.items():
        mine, theirs = previous.params.get(name), effect.params.get(name)
        if theirs is None or theirs == idle:
            continue
        if mine != idle:
            merged = False
        params[name] = theirs
    if merged:
        return replace(previous, params=params)
    log.note_missing("個別オブジェクトの効果を、動く値で続けて積んだもの")
    return None


#: 分けたマスを動かす 1 段 拡大率（倍）・時計回りの角度（度）・軸・ずらし（画素 Y は上が正）
_Stage = tuple[float, float, tuple[float, float], tuple[float, float]]


def _piece_stage(effect: Effect) -> _Stage | None:
    """動かない値だけでできていれば、その段の式を返す"""
    numbers: dict[str, float] = {}
    for name, idle in (
        ("scale", 100.0),
        ("angle", 0.0),
        ("center_x", 0.0),
        ("center_y", 0.0),
        ("offset_x", 0.0),
        ("offset_y", 0.0),
    ):
        value = effect.params.get(name, AnimatedValue(idle))
        if not isinstance(value, AnimatedValue) or value.is_animated:
            return None
        numbers[name] = value.static
    return (
        numbers["scale"] / 100.0,
        numbers["angle"],
        (numbers["center_x"], numbers["center_y"]),
        (numbers["offset_x"], numbers["offset_y"]),
    )


def _compose(first: _Stage, second: _Stage) -> dict[str, ParamValue]:
    """2 段を続けたものを、軸をオブジェクトの中心に置いた 1 段で表す

    1 段は ``c → P + s·R(θ)(c − P) + d``（R は時計回り） 続けると
    ``c → s₂s₁·R(θ₂+θ₁)·c + b`` になり、``b = A₂b₁ + b₂``（``bₖ = Pₖ − AₖPₖ + dₖ``）
    """

    def linear(stage: _Stage) -> tuple[tuple[float, float, float, float], tuple[float, float]]:
        scale, angle, (px, py), (dx, dy) = stage
        turn = math.radians(angle)
        # Y が上向きの座標で時計回りに回す行列
        a, b, c, d = (
            scale * math.cos(turn),
            scale * math.sin(turn),
            -scale * math.sin(turn),
            scale * math.cos(turn),
        )
        return (a, b, c, d), (px - (a * px + b * py) + dx, py - (c * px + d * py) + dy)

    _, shift1 = linear(first)
    (a, b, c, d), shift2 = linear(second)
    offset = (
        a * shift1[0] + b * shift1[1] + shift2[0],
        c * shift1[0] + d * shift1[1] + shift2[1],
    )
    return {
        "scale": AnimatedValue(first[0] * second[0] * 100.0),
        "angle": AnimatedValue(first[1] + second[1]),
        "center_x": AnimatedValue(0.0),
        "center_y": AnimatedValue(0.0),
        "offset_x": AnimatedValue(offset[0]),
        "offset_y": AnimatedValue(offset[1]),
    }


#: 変形エフェクトへ写す描画設定と、その既定値（既定のままなら変形を足さない）
_PLACEMENT_DEFAULTS: dict[str, float] = {
    "pos_x": 0.0,
    "pos_y": 0.0,
    "scale": 100.0,
    "scale_y": 100.0,
    "rotation": 0.0,
    "pos_z": 0.0,
    "rotation_x": 0.0,
    "rotation_y": 0.0,
    "anchor_x": 0.0,
    "anchor_y": 0.0,
    "anchor_z": 0.0,
}

#: 描画設定の中心 X・Y・Z の欄
_ANCHORS = ("anchor_x", "anchor_y", "anchor_z")


def _placement(
    entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport
) -> dict[str, AnimatedValue]:
    """描画設定（位置・奥行き・拡大・回転）を変形エフェクトのパラメータへ

    AviUtl2 は回転を軸ごとに分けて持つ Z 軸は平面の回転、X 軸と Y 軸は板を傾ける回転
    Z（奥行き）は奥が正で、カメラ制御が無くても画面の中央へ向かって縮む（AviUtl2 で
    Z 1024 の 200 画素の四角が 100 画素だった #592） カメラ制御の中では 3D の位置になる
    """

    rate = animated_value(
        entry.params.get("拡大率"), points=points, log=log, label="描画設定の拡大率", default=100.0
    )
    with unkept() as stopped:
        # 縦横比は先頭の値だけを使う 動きの点は作品に残らないので、残る点に数えない
        aspect = animated_value(
            entry.params.get("縦横比"), points=points, log=log, label="描画設定の縦横比"
        )
    # 止めて写し直したときは値に動きが残らない 止めたかどうかも見ないと、動きを捨てた記録が消える
    if aspect.is_animated or stopped.held:
        log.note_missing("描画設定の縦横比が動く（最初の値で止める）")
    # 縦横比は正で横を、負で縦を縮める（AviUtl2 v2.1.6a で 200x200 の四角が 50 で 100x200、
    # -50 で 200x100 拡大率 200 と 50 を重ねると 200x400 だった Issue #167）
    ratio = min(max(aspect.static, -100.0), 100.0) / 100.0
    scale, scale_y = _axis_scales(
        rate,
        AnimatedValue(100.0 * (1.0 - max(ratio, 0.0))),
        AnimatedValue(100.0 * (1.0 - max(-ratio, 0.0))),
        "描画設定",
        log,
    )
    return {
        "pos_x": _drawn(entry, "X", points, log),
        # Y は AviUtl が下向き正 こちらは上向き正なので符号を反転する
        "pos_y": _drawn(entry, "Y", points, log, convert=lambda value: -value),
        "scale": scale,
        "scale_y": scale_y,
        "rotation": _drawn(entry, "Z軸回転", points, log, label="描画設定の回転"),
        "pos_z": _drawn(entry, "Z", points, log),
        # 中心 は回転と拡大の中心を絵の中央からずらし、その点を X・Y・Z の位置へ置く
        # （AviUtl2 で 中心X 50 の四角が回さなくても 50 画素左へ寄った） 変形の
        # 「中心を絵の中央の位置へ寄せる」と同じ置き方 Y は下向き正なので返す
        "anchor_x": _drawn(entry, "中心X", points, log),
        "anchor_y": _drawn(entry, "中心Y", points, log, convert=lambda value: -value),
        "anchor_z": _drawn(entry, "中心Z", points, log),
        # AviUtl2 の X軸回転 と Y軸回転 は、変形の X 軸回転・Y 軸回転と傾く向きが逆
        # （Y は正で右端が手前へ来た X 字に交わる 2 枚の前後と、傾けた四角の台形の
        # 向きで確かめた） 符号を返して写す
        "rotation_x": _drawn(entry, "X軸回転", points, log, convert=lambda value: -value),
        "rotation_y": _drawn(entry, "Y軸回転", points, log, convert=lambda value: -value),
    }


#: 描画設定の組 回転 と (回転) の付く移動方法は、組の相手の行も使う（#606）
#: 1 つ目の版の 回転 は Z軸回転 の古い名前
_DRAW_GROUPS: tuple[tuple[tuple[str, ...], ...], ...] = (
    (("X",), ("Y",), ("Z",)),
    (("中心X",), ("中心Y",), ("中心Z",)),
    (("X軸回転",), ("Y軸回転",), ("回転", "Z軸回転")),
)
#: 角度として描く組（:data:`_DRAW_GROUPS` の何番目か） 焼いた角度を ±180 で折り返さずにつなぐ
_ANGULAR_GROUP = 2


#: AviUtl2 が描画設定とカメラ制御の位置・中心・回転を読むときの小数の桁（#664）
#: 書かれた桁より細かい値は、この桁へ四捨五入して読んだ（0.004 は 0・0.005 と 0.0051 は 0.01・
#: 0.015 は 0.02・0.025 は 0.03・-0.005 は -0.01 #664 の r12 標準描画の X とカメラ制御の X）
#: AviUtl2 が書いた物はいつもこの桁なので、変わるのは手で書いた物だけ
_DRAWN_STEP = Decimal("0.01")
#: 位置（描画設定の X Y Z とカメラ制御の位置と目標）の範囲 AviUtl2 は外の値をこの端へ寄せて
#: 読んだ（#664 の r15 r16 Z 150000 と 100000 が同じ大きさに写り、X Y とカメラの位置も同じ）
#: 前はそのまま読み、Y 1000000 のカメラが AviUtl2 では 100000 の所から写す物を写さなかった（g02）
_POSITION_LIMIT = Decimal(100000)
#: 範囲へ寄せる組（:data:`_DRAW_GROUPS` と :data:`_CAMERA_GROUPS` の項目の名前）
_POSITION_NAMES = frozenset({"X", "Y", "Z", "目標X", "目標Y", "目標Z"})


def _aviutl2_rounded(line: str | None, *, position: bool = False) -> str | None:
    """行の頭の値の並びを AviUtl2 が読む桁へ丸めた行 移動方法の名前から後ろはそのまま

    ``position`` なら位置の範囲（:data:`_POSITION_LIMIT`）へも寄せる
    """
    if line is None:
        return None
    parts = line.split(",")
    for index, part in enumerate(parts):
        try:
            number = Decimal(part.strip())
        except InvalidOperation:
            break
        if not number.is_finite():
            break
        # 偶数への丸め（Python の round）にすると 0.025 が 0.02 になり、AviUtl2 の 0.03 と食い違う
        if position:
            number = max(-_POSITION_LIMIT, min(_POSITION_LIMIT, number))
        try:
            parts[index] = str(number.quantize(_DRAWN_STEP, rounding=ROUND_HALF_UP))
        except InvalidOperation:
            # 桁が多すぎて 2 桁へ丸められない値は書いたまま渡す 移動方法を読む所が数でない値を
            # 記録して既定の値で読む ここで止めると作品全体が読めない
            # （PR #670 の CodeRabbit の指摘）
            continue
    return ",".join(parts)


def _drawn_label(names: tuple[str, ...]) -> str:
    """描画設定の項目を出力するときの名前 :func:`_placement` が渡す名前とそろえる

    組の相手の ランダム移動 は、この名前を乱数の種に使う 出力と違う名前で相手を作ると、回る軸が
    前提にした相手の動きと、出力された相手の動きが食い違う（PR #647 の CodeRabbit の指摘）
    """
    return "描画設定の回転" if "回転" in names else f"描画設定の {names[0]}"


def _drawn(
    entry: ExoEntry,
    key: str,
    points: tuple[int, ...],
    log: CompatibilityReport,
    *,
    label: str | None = None,
    convert: Callable[[float], float] | None = None,
    default: float = 0.0,
    groups: tuple[tuple[tuple[str, ...], ...], ...] = _DRAW_GROUPS,
    angular_group: int | None = _ANGULAR_GROUP,
    label_of: Callable[[tuple[str, ...]], str] = _drawn_label,
) -> AnimatedValue:
    """描画設定の 1 項目を、組の相手の行も添えて読む

    描画設定の項目は、どれもここを通して読む 組を添えずに :func:`animated_value` を呼ぶと、
    回転 と (回転) の付く移動方法が組の何番目か分からず、1 つ目の決まりで動く（回転 の Z が
    0 から 300 へ動いて縮んだ AviUtl2 は Z を始めの値のまま動かさない #606 の m7rt03）
    描画設定のほかに同じ組を持つ物（カメラ制御の位置と目標）は ``groups`` に組を、
    ``label_of`` に出力の名前の決め方を渡す ``angular_group`` は角度として描く組の番号
    """

    def raw(names: tuple[str, ...]) -> str | None:
        # 前の名前（回転）に値があればそちらを使い、無いか空なら新しい名前を見る
        # 空の新しい名前が値のある前の名前を隠すと、読めない値として 0 度になる
        # （PR #647 の CodeRabbit の指摘）
        present = [entry.params[name] for name in names if name in entry.params]
        if entry.generation == 2:
            # .aup2 だけ AviUtl1 の .exo は X を小数 1 桁で書く別の形なので、測るまで丸めない
            position = any(name in _POSITION_NAMES for name in names)
            present = [
                line
                for line in (_aviutl2_rounded(each, position=position) for each in present)
                if line is not None
            ]
        for found in present:
            if found.strip():
                return found
        return present[0] if present else None

    for number, group in enumerate(groups):
        for axis, names in enumerate(group):
            if key in names:
                lines = tuple(raw(each) for each in group)
                own = lines[axis]
                if entry.name != _BASIC_OUTPUT:
                    # 行が抜けていても、組の軸は 3 つ 2 軸の組と見ると補間移動の形が変わる
                    # （:func:`~sashimono.compat.aviutl.motion._hokan_partners`）
                    lines = tuple("0" if line is None else line for line in lines)
                return animated_value(
                    own,
                    points=points,
                    log=log,
                    label=label or f"描画設定の {key}",
                    convert=convert,
                    default=default,
                    group=lines,
                    axis=axis,
                    angular=number == angular_group,
                    labels=tuple(label_of(each) for each in group),
                )
    return animated_value(
        entry.params.get(key),
        points=points,
        log=log,
        label=label or f"描画設定の {key}",
        convert=convert,
        default=default,
    )


#: 横の拡大率が 0 のときに割る数 AviUtl2 では幅が無くなって何も映らない 変形の縦の比を
#: 無限にせず、横をほぼ 0 にしたまま縦の大きさを保つ
_THINNEST = 1e-4


def _axis_scales(
    rate: AnimatedValue,
    wide: AnimatedValue,
    tall: AnimatedValue,
    label: str,
    log: CompatibilityReport,
    *,
    wide_held: bool = False,
) -> tuple[AnimatedValue, AnimatedValue]:
    """拡大率と縦横別の拡大率（どれも %）を、変形の ``scale`` と ``scale_y`` へ

    AviUtl2 は横を ``拡大率 × X`` 縦を ``拡大率 × Y`` で掛ける 変形の ``scale_y`` は
    ``scale`` に**重ねて掛かる**縦の比（シェーダは縦を ``scale × scale_y`` で掛ける）なので、
    拡大率を両方へ入れると縦にだけ 2 回掛かる（拡大率 200 の 200x200 が AviUtl2 で 400x400、
    こちらは 400x800 だった Issue #167 YMM4 の #166 と同じ誤り）

    ``scale_y`` は縦と横の比なので、横が動くと 1 本の値で表せない 横が動くときは最初の値で
    止めて記録に残す 拡大率と縦は動いたまま写せる ``wide_held`` は横の動きを焼かずに止めたか
    （:class:`~sashimono.compat.aviutl.motion.Unkept`） 止めた値には動きが残らない
    """
    if wide.is_animated or wide_held:
        log.note_missing(f"{label}の横の拡大率が動く（最初の値で止める）")
    across = wide.static / 100.0
    if any(_turns_negative(value) for value in (rate, wide, tall)):
        # 負の拡大率は AviUtl2 では裏返す 変形は裏返せないので、大きさだけ写して残す
        # 途中のキーフレームだけが負（100 から -100 へ動く）でも裏返しは消えるので数える
        log.note_missing(f"{label}の負の拡大率（裏返しは写さない）")
    across = abs(across)
    scale = _mapped(rate, lambda value: value * across)
    divisor = max(across, _THINNEST)
    scale_y = _mapped(tall, lambda value: abs(value) / divisor)
    return scale, scale_y


def _turns_negative(value: AnimatedValue) -> bool:
    """初めの値かどれかのキーフレームが負か"""
    return value.static < 0.0 or any(keyframe.value < 0.0 for keyframe in value.keyframes)


#: 拡大率と縦横別の X Y を持つフィルタ 2026-09-25 に AviUtl2 v2.1.6a で 200x200 の四角へ
#: 拡大率 100・X 200・Y 50 を掛けて 400x100、拡大率 150 を足して 600x150 だった
#: リサイズ も X 50・Y 150 で 100x300 と同じ掛かり方
_ZOOM_FILTERS = frozenset({"拡大率", "リサイズ"})


def _zoom_filter(
    entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport
) -> Effect | None:
    """拡大率 と リサイズ を変形へ 横は拡大率 × X 縦は拡大率 × Y"""
    definition = registry.get("transform")
    if definition is None:  # pragma: no cover - 変形は必ずある
        return None

    def read(key: str) -> AnimatedValue:
        return animated_value(
            entry.params.get(key),
            points=points,
            log=log,
            label=f"{entry.name}の{key}",
            default=100.0,
        )

    rate = read("拡大率")
    with unkept() as stopped:
        # 横の拡大率は先頭の値だけを使う（:func:`_axis_scales`） 動きの点は作品に残らない
        wide = read("X")
    scale, scale_y = _axis_scales(rate, wide, read("Y"), entry.name, log, wide_held=stopped.held)
    handled = {"拡大率", "X", "Y"}
    # Z は奥行きの拡大 板のままの絵には効かない 100 のままなら写せたことにする
    # （実物の配布物の 拡大率 は X Y Z がどれも 100 で書かれていた）
    if _hundred(entry.params.get("Z")):
        handled.add("Z")
    _note_dropped(entry, handled, log)
    return definition.create(scale=scale, scale_y=scale_y)


def _hundred(raw: str | None) -> bool:
    """項目が無いか、動かない 100 か"""
    if raw is None:
        return True
    motion = parse_motion(raw)
    return motion is not None and not motion.varies and all(v == 100.0 for v in motion.values)


def _clip_recentre(
    entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport
) -> Effect | None:
    """クリッピング の 中心の位置を変更 を、切った後に残りを真ん中へ戻す平行移動へ

    AviUtl2 は既定（切）では残りをその場に残し、入にすると残りの真ん中を元の中心へ置く
    （300x300 の四角を上 10 下 40 左 20 右 80 で切ると、切では 830〜1030 × 400〜650、
    入では 860〜1060 × 415〜665 2026-09-25 AviUtl2 v2.1.6a Issue #167） 動かす量は
    横が ``(右 − 左) / 2`` 下向きに ``(下 − 上) / 2``
    """
    flag = entry.params.get("中心の位置を変更")
    if flag is None or _is_off(flag):
        return None
    amounts: dict[str, float] = {}
    for key in ("上", "下", "左", "右"):
        with unkept() as stopped:
            # 切る量は先頭の値だけを使う 動きの点は作品に残らない
            value = animated_value(
                entry.params.get(key), points=points, log=log, label=f"{entry.name}の{key}"
            )
        if value.is_animated or stopped.held:
            log.note_missing(f"{entry.name}の中心の位置を変更で切る量が動く（最初の値で止める）")
        amounts[key] = value.static
    transform = registry.get("transform")
    if transform is None:  # pragma: no cover - 変形は必ずある
        return None
    # こちらの Y は上が正 下へ動かすので符号を返す
    return transform.create(
        pos_x=(amounts["右"] - amounts["左"]) / 2.0,
        pos_y=(amounts["上"] - amounts["下"]) / 2.0,
    )


#: 項目の組が決まっているフィルタ 書かれていない軸があっても、残りの軸は組の中の位置で動く
#: 書かれた項目の数で組を見分けると、回転 の Z だけが書かれたときに組にならず、Z が組の
#: 1 つ目の決まりで回る（PR #647 の CodeRabbit の指摘） 書かれていない軸は 0 と見る
_FILTER_AXES: dict[str, tuple[str, ...]] = {
    "回転": ("X", "Y", "Z"),
    "座標": ("X", "Y", "Z"),
}

#: 項目がどれも角度のフィルタ 項目の名前に 回転 が入っていなくても角度として描く
#: （回転 の Z を 170 から 190 へ 直線移動(回転) にすると、180 を越えて -180 へ折り返さずに
#: 回る PR #647 の CodeRabbit の指摘）
_ANGULAR_FILTERS = frozenset({"回転"})


def _angular(entry: ExoEntry, source: str) -> bool:
    """フィルタの項目が角度か フィルタの意味か項目の名前で決める"""
    return entry.name in _ANGULAR_FILTERS or "回転" in source


def _axis_group(
    params: dict[str, str], key: str, known: tuple[str, ...] = ()
) -> tuple[tuple[str | None, ...] | None, int, tuple[str, ...]]:
    """``key`` の属する X Y Z の組の行の並びと、その中で何番目かと、組の項目の名前

    組でなければ ``(None, 0, ())`` ``known`` はフィルタの決まった組（:data:`_FILTER_AXES`）
    ``key`` がその中にあれば、書かれた軸の数によらず 3 軸の組にする 書かれていない軸は 0
    決まった組でなければ、書かれていない軸は ``None``（2 軸の組）

    AviUtl2 の 回転 と (回転) の付く移動方法は組の相手の値も使う（#606） 組は名前の頭か末尾の
    X Y Z だけが違う項目（``中心X`` ``中心Y`` ``中心Z`` ``X軸回転`` ``Y軸回転`` ``Z軸回転``）
    """
    if key in known:
        return tuple(params.get(name, "0") for name in known), known.index(key), known
    if not key:
        return None, 0, ()
    for head, letter, tail in ((key[:-1], key[-1], ""), ("", key[0], key[1:])):
        if letter in "XYZ":
            names = [head + each + tail for each in "XYZ"]
            if sum(name in params for name in names) >= 2:
                return tuple(params.get(name) for name in names), "XYZ".index(letter), tuple(names)
    return None, 0, ()


def _spec_value(
    spec: ParameterSpec,
    raw: str,
    points: tuple[int, ...],
    log: CompatibilityReport,
    label: str,
    convert: Callable[[float], float] | None = None,
    group: tuple[str | None, ...] | None = None,
    axis: int = 0,
    angular: bool = False,
    labels: tuple[str, ...] | None = None,
) -> ParamInput:
    """仕様に合わせて値を渡す形へ

    動きを読めるのはトラックバーだけ チェックや選択肢まで
    :class:`AnimatedValue` に包むと、``coerce`` が型違いとして既定値へ落とす

    ``convert`` は対応表が持つ値の直し（Y の向きなど） 直してから範囲へ収める
    ``group`` と ``axis`` は :func:`_axis_group` が返す組 ``angular`` は角度として描く項目か
    """
    motion = parse_motion(raw)
    if isinstance(spec, TrackSpec | ValueSpec):
        if motion is None:
            # 数として読めない 写し先の既定値をそのまま使う
            # （既定値に変換を掛けると、透明度 100 が不透明度 0 になって全透明になる）
            # 空の値も記録する 既定値へ置き換えたことに変わりはない
            log.note_missing(f"AviUtl の数として読めない値: {label}")
            return spec.default_value()
        if isinstance(spec, ValueSpec):
            # スライダーを持たない数値は動かせない 先頭の値だけ使う
            if motion.varies:
                log.note_missing(f"AviUtl の動く値を写せない項目: {label}")
            value = motion.first if convert is None else convert(motion.first)
            return value
        adjust = spec.clamp if convert is None else (lambda value: spec.clamp(convert(value)))
        return animated_value(
            raw,
            points=points,
            log=log,
            label=label,
            convert=adjust,
            default=spec.default,
            group=group,
            axis=axis,
            angular=angular,
            labels=labels,
        )
    if isinstance(spec, ColorSpec):
        # エイリアスの色は ``ffd400`` のような 16 進の文字 そのまま渡すと
        # ``coerce`` が色として読めず、既定の色（多くは黒）へ落ちる
        # テレビ字幕の板が黒の上に黒で描かれ、何も出ていないように見えていた
        parsed = _hex_color(raw)
        if parsed is None:
            # 読めない色は、そのスクリプトが決めた既定の色にして記録する
            # 白へ倒すと、既定が白でない色欄（板の色など）の見た目が変わる
            log.note_missing(f"AviUtl の色として読めない値: {label}")
            return spec.default_value()
        return parsed
    return raw


def _note_sound_choice(entry: ExoEntry, log: CompatibilityReport) -> None:
    """素材オブジェクトの、まだ写していない音と道の選び方を数えて残す

    AviUtl2 の 動画ファイル の ``音声付き`` は :func:`_with_sound` が読む（#460）
    ``トラック`` は素材の中のどの道を読むか 0（1 本目）以外は選び直していない
    """
    if entry.params.get("トラック", "0").strip() not in ("", "0"):
        log.note_missing(f"AviUtl の{entry.name}のトラックの選択")


def _content(
    entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport
) -> tuple[GeneratedSource | None, str, str]:
    """中身を生成オブジェクトへ 素材ファイルの場合はパスだけ返す"""
    if entry.name == "テキスト":
        return _text(entry, log), "", "text"
    if entry.name == "図形":
        return _figure(entry, log), "", "shape"
    if entry.name == "集中線":
        return _concentration(entry, points, log), "", "shape"
    if entry.name == "扇型":
        return _fan(entry, log), "", "shape"
    if entry.name == "多角形":
        return _polygon(entry, log), "", "shape"
    if entry.name == "カウンター":
        return _counter(entry, log), "", "text"
    if entry.name == "ライン(移動軌跡)":
        return _motion_trail(entry, points, log), "", "shape"
    if entry.name == "星":
        return _star_field(entry, points, log), "", "shape"
    if entry.name == "音声波形表示":
        path = _media_file(entry)
        return _waveform(entry, path, points, log), path, "shape"
    if entry.name == _SCENE:
        # 映すシーンは置く側が結ぶ（:func:`map_exo` の ``scenes``） 結べなければそこで数える
        if entry.params.get("ループ再生", "0").strip() not in ("", "0"):
            log.note_missing("AviUtl2 のシーンのループ再生")
        return None, "", _SCENE
    if entry.name in _MEDIA_NAMES:
        _note_sound_choice(entry, log)
        return None, _media_file(entry), entry.name
    if entry.name == _CUSTOM_OBJECT and _find_script(entry.params.get("name", ""), "obj"):
        # 手元にあるスクリプトは、右クリックの〔追加〕と同じ形（空のテキスト）で置く
        # スクリプトは :func:`map_object` が最初のエフェクトとして積む
        return empty_object(), "", entry.name
    if entry.name == _SCENE_CHANGE or _is_scene_change_item(entry.name):
        return _scene_change(entry, log), "", _SCENE_CHANGE
    if entry.name == _CAMERA:
        return _camera(entry, points, log), "", CAMERA_KIND
    if entry.name == _PROPS:
        return _props(entry, points, log), "", PROPS_KIND
    if entry.name == _MODEL:
        return _model(entry, log), "", MODEL_KIND
    if entry.name == "フレームバッファ":
        # それまでに重ねた画面を素材にする（YMM4 の FrameBufferItem と同じ写し先）
        # AviUtl2 に下のレイヤーの白い四角を拡大率 50 で写させると、元の四角の上に半分の
        # 大きさの写しが重なった（#195） フレームバッファをクリア を立てると元の四角が
        # 消えて写しだけが残るが、こちらは下の絵を消せないので数えて残す
        if entry.params.get("フレームバッファをクリア", "0").strip() not in ("", "0"):
            log.note_missing("フレームバッファをクリア")
        # 何も無い所は透明のまま写す AviUtl2 で下の四角の上へ写しを半分に縮めて重ねると、
        # 写しの黒いはずの所が下の四角を隠さなかった（#195 の探り po05）
        return (
            GeneratedSource(kind="framebuffer", params={"transparent": True}),
            "",
            "framebuffer",
        )
    if entry.name == _GROUP_CONTROL:
        return _group_control(entry, log), "", GROUP.kind
    if entry.name == _IMAGE_COMPOSITE:
        # 受け持つレイヤーを 1 枚に重ねてから、自分の 標準描画 で置く（#595 の ``oic01``）
        # AviUtl2 に 200 の四角を 対象レイヤー数 1・X 200・拡大率 50 で描かせると、100 の四角が
        # X 200 に出て、受け持ちの外の赤い四角は動かなかった グループ制御の「1 枚の絵として扱う」
        # と同じ形 下のレイヤーの絵との重ね方は変わらなかった（``oic03`` 青の上の白は白のまま）
        _note_dropped(entry, {"対象レイヤー数"}, log)
        return (
            GROUP.create(**{GROUP_LAYERS: _target_layers(entry, log), GROUP_AS_ONE: True}),
            "",
            GROUP.kind,
        )
    if entry.name == _PARTIAL_FILTER_OBJECT:
        # 範囲は :func:`map_object` がエフェクトの列の頭に積む 後ろに積んだフィルタ効果は、
        # 下のレイヤーを重ねた絵の範囲の中にだけ掛かる（#595 の ``opf01``〜``opf05``）
        return FILTER.create(), "", FILTER.kind
    if entry.name == SOUND_GROUP:
        # ここへ来るのは AviUtl1 の物だけ 音量 100・左右 0 は掛けても音を変えない ほかの値は
        # 測っていないので数えて残す
        volume = entry.params.get("音量", "100")
        pan = entry.params.get("左右", "0")
        if not (_equal_setting(volume, "100") and _equal_setting(pan, "0")):
            log.note_missing(f"オブジェクト: {entry.name}（音量・左右を既定から動かした物）")
        return None, "", entry.name
    if entry.name in _SCENERY_ITEMS:
        source = _scenery(entry, points, log)
        return source, "", source.kind
    if entry.name == _VIGNETTE_OBJECT:
        # 下のレイヤーを重ねた絵に掛かる 黒の上に 1 つだけ置くと何も出なかった（#595 の gvg08）
        # 掛ける効果は :func:`map_object` がフィルタの列の頭に積む
        return FILTER.create(), "", FILTER.kind
    if entry.name == _TIME_CONTROL and _still_time_control(entry):
        # 位置 0 のまま（AviUtl2 の既定）なら、受け持つレイヤーはそのままの時刻で動いた
        # （#595 の ``tc01`` 直線移動の四角が 1 秒で -600 から 600 へ進み、置かない時と同じ）
        # 何も描かないので置かない 位置を動かした物は AviUtl2 が開くと落ちて測れていない（#195）
        return None, "", entry.name
    if entry.name == _PREVIOUS_OBJECT:
        # AviUtl2 は下のレイヤーの四角を、下の位置を足さずに自分の位置へ同じ大きさで写し、
        # 下に掛けた単色化の赤も写した（#195） 測った物は項目を持たないので、書いてあれば数える
        # 一覧の呼び名 ``直前のオブジェクト`` はファイルに出るのを見ていないので、ここでは読まない
        _note_dropped(entry, set(), log)
        return PREVIOUS_OBJECT.create(), "", PREVIOUS_OBJECT.kind
    if entry.name in _SCRIPTED_CONTENTS:
        # スクリプトで中身を作るもの（手元にスクリプトの無い AviUtl1 の カスタムオブジェクト）
        # どのスクリプトかで出来る絵がまるで違うので、名前ごとに数える
        # 種類だけで数えると、どのスクリプトから手を付ければよいかが分からない
        log.note_missing(f"{entry.name}: {entry.params.get('name', '') or '名前なし'}")
        return None, "", entry.name

    if entry.name not in _CONTENT_NAMES:
        log.note_missing(f"オブジェクト: {entry.name}")
    else:
        log.note_missing(f"未対応の中身: {entry.name}")
    return None, "", entry.name


#: AviUtl2 のカメラ制御（#592）
_CAMERA = "カメラ制御"
#: カメラ制御の組 位置と目標は .aup2 で Group の行に区切られた X Y Z の組
_CAMERA_GROUPS: tuple[tuple[tuple[str, ...], ...], ...] = (
    (("X",), ("Y",), ("Z",)),
    (("目標X",), ("目標Y",), ("目標Z",)),
)
#: カメラ制御の立体の生成オブジェクト（#592 の 3 本目）
_PROPS = "ランダム小物配置(カメラ制御)"
_MODEL = "モデルファイル"

#: 3D の簡易変形 ``名前 -> 1 つの角の数の個数``（X・Y・Z） カメラ制御でない 簡易変形 は
#: #649 の 2D の四隅の変形（:func:`~sashimono.compat.aviutl.retouch.deform_effect`）が読む
_DEFORMS = {"簡易変形(カメラ制御)": 3}

#: ランダム小物配置の 形状 の文字列（本体の中の物 7 つとも AviUtl2 に描かせた）
_PROP_SHAPES = {
    "球形": "sphere",
    "三角形": "triangle",
    "四角形": "square",
    "星型": "star",
    "破片": "shard",
    "立方体": "cube",
    "ひし形": "diamond",
}


def _deform(entry: ExoEntry, log: CompatibilityReport) -> Effect | None:
    """簡易変形(カメラ制御)を 3D の四隅の変形（``deform_3d``）へ

    座標 は四隅（左上・右上・右下・左下）の画素を並べた物 AviUtl2 に描かせると、カメラ制御で
    ない物は X・Y の 8 個、カメラ制御の物は X・Y・Z の 12 個のときだけ形が変わり、ほかの数
    （空・6 個・16 個・カメラ制御で 8 個）では絵がそのままだった そのときは何も積まない
    時間経過 は 0・50・100 で絵が変わらなかったので読まない Y は下向き正なので返す
    """
    per_corner = _DEFORMS[entry.name]
    text = entry.params.get("座標", "").strip()
    handled = {"座標", "時間経過", "分割数"}
    try:
        numbers = [float(part) for part in text.split(",")] if text else []
    except ValueError:
        numbers = None
    if numbers is None or not all(math.isfinite(v) for v in numbers):
        # 数でない・有限でない座標は、数の違う時（AviUtl2 も形を変えない）と分けて記録する
        # 黙って捨てると、変形の付いていない絵が読めた物として残る（#654 の CodeRabbit）
        log.note_missing(f"{entry.name}の読めない座標")
        _note_dropped(entry, handled, log)
        return None
    if len(numbers) != 4 * per_corner:
        _note_dropped(entry, handled, log)
        return None
    definition = registry.get("deform_3d")
    if definition is None:  # pragma: no cover - 3D の効果は必ず登録されている
        return None
    values: dict[str, ParamInput] = {}
    for index in range(4):
        corner = numbers[index * per_corner : (index + 1) * per_corner]
        values[f"corner{index}_x"] = corner[0]
        values[f"corner{index}_y"] = -corner[1]
        values[f"corner{index}_z"] = corner[2] if per_corner == 3 else 0.0
    values["divisions"] = max(1, min(100, entry.integer("分割数", 30)))
    _note_dropped(entry, handled, log)
    return definition.create(**values)


def _props(entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport) -> GeneratedSource:
    """ランダム小物配置を小物の生成オブジェクトへ 色は ``ffffff`` の形"""

    def value(key: str, default: float) -> AnimatedValue:
        return animated_value(
            entry.params.get(key),
            points=points,
            log=log,
            label=f"ランダム小物配置の{key}",
            default=default,
        )

    params: dict[str, ParamValue] = dict(PROPS.default_params())
    params.update(
        {
            "count": value("数", 1000.0),
            "range": value("範囲", 4000.0),
            "size": value("サイズ", 20.0),
            "spin": value("回転速度", 50.0),
            "random_color": entry.params.get("ランダム色", "0").strip() not in ("", "0"),
        }
    )
    handled = {"数", "範囲", "サイズ", "回転速度", "ランダム色"}
    colour = _hex_color(entry.params.get("色", ""))
    if colour is not None:
        params["color"] = colour
        handled.add("色")
    shape = _PROP_SHAPES.get(entry.params.get("形状", "").strip())
    if shape is not None:
        params["shape"] = shape
        handled.add("形状")
    _note_dropped(entry, handled, log)
    return GeneratedSource(kind=PROPS_KIND, params=params)


def _model(entry: ExoEntry, log: CompatibilityReport) -> GeneratedSource:
    """モデルファイルをモデルの生成オブジェクトへ ファイルは書かれたパスのまま持つ"""
    params: dict[str, ParamValue] = dict(MODEL.default_params())
    params["file"] = _media_file(entry)
    params["adjust"] = entry.params.get("座標系を調整", "0").strip() not in ("", "0")
    _note_dropped(entry, {"ファイル", "座標系を調整"}, log)
    return GeneratedSource(kind=MODEL_KIND, params=params)


def _camera(entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport) -> GeneratedSource:
    """カメラ制御をカメラ制御のクリップへ

    位置と目標の Y は AviUtl2 が下向き正なので符号を返す 視野角 0 は既定の遠近
    （AviUtl2 に描かせて、視野角 30・60・90・120 が画面の高さに対する縦の角度だった）
    同じ奥行きの 2 枚は AviUtl2 と同じく半分ずつ混ぜる（効き方 Sashimono の標準は後の物が前）
    """

    def value(key: str, label: str, *, flip: bool = False, default: float = 0.0) -> AnimatedValue:
        # 位置と目標は描画設定と同じ X Y Z の組として読む AviUtl2 に 回転 と 直線移動(回転) を
        # 掛けた見本を描かせ、組の相手の行を使う動きと画素まで重なった（.work/aviutl-592/probe10
        # 回転 の Z は始めの値のまま動かず、組にしないと差が 138 だった） 組の無い項目
        # （傾き・視野角など）は組に当たらないので、そのまま 1 行で読む
        return _drawn(
            entry,
            key,
            points,
            log,
            label=f"カメラ制御の{label}",
            default=default,
            convert=(lambda number: -number) if flip else None,
            groups=_CAMERA_GROUPS,
            angular_group=None,
            label_of=lambda names: f"カメラ制御の{names[0]}",
        )

    params: dict[str, ParamValue] = {
        CAMERA_LAYERS: _camera_layers(entry, log),
        "pos_x": value("X", "X"),
        "pos_y": value("Y", "Y", flip=True),
        "pos_z": value("Z", "Z", default=-1024.0),
        "target_x": value("目標X", "目標X"),
        "target_y": value("目標Y", "目標Y", flip=True),
        "target_z": value("目標Z", "目標Z"),
        "roll": value("傾き", "傾き"),
        "fov": value("視野角", "視野角"),
        "depth_blur": value("深度ぼけ", "深度ぼけ"),
        # 真上・手前の限りなどの決まりは AviUtl2 に描かせて測った物で、AviUtl1 では測っていない
        # （PR #670 の CodeRabbit の指摘） AviUtl1 の .exo は今までどおり混ぜ方だけを合わせる
        "manner": "aviutl2" if entry.generation >= 2 else "aviutl",
    }
    handled = {
        "対象レイヤー数",
        "X",
        "Y",
        "Z",
        "目標X",
        "目標Y",
        "目標Z",
        "傾き",
        "視野角",
    }
    # 深度ぼけは写す（上の depth_blur 参照式は _drawn が数える） 目標レイヤー・焦点レイヤーは
    # 写さない 処理済みに入れず _note_dropped へ渡す（生の値が動かない 0 の物だけを _is_off が
    # 外す） 読んだ数で 0 かを見ると、0 から始まる参照式や読めない値（読めないと 0 になる）まで
    # 写せたことになり、記録から消える
    handled.add("深度ぼけ")
    _note_dropped(entry, handled, log)
    source = CAMERA.create()
    return GeneratedSource(kind=CAMERA_KIND, params={**source.params, **params})


def _camera_layers(entry: ExoEntry, log: CompatibilityReport) -> int:
    """カメラ制御の対象レイヤー数 無い・空なら 0（手前の全部）

    数として読めない値も 0 にするが、記録に残す 0 は手前の全部を撮る値なので、黙って 0 に
    すると、限った範囲の外の物までカメラで撮った絵になったことに気付けない
    """
    raw = entry.params.get("対象レイヤー数", "").strip()
    if not raw:
        return 0
    number = _as_number(raw)
    if number is None:
        log.note_missing("AviUtl の数として読めない値: カメラ制御の対象レイヤー数")
        return 0
    return max(0, int(number))


def _target_layers(entry: ExoEntry, log: CompatibilityReport, *, unreadable: int = 1) -> int:
    """``対象レイヤー数`` 0 は手前のすべて（AviUtl2 で 0 のグループ制御が 2 本とも動かした）"""
    if REACH_KEY not in entry.params:
        return omitted_reach(entry)
    motion = entry.motion(REACH_KEY)
    if motion is None:
        if _measured(entry) and _as_number(entry.params[REACH_KEY]) is None:
            # 入れ子を広げる側は読めない数を外す 数えないと、外の動きが届かない理由が残らない
            log.note_missing(f"AviUtl の数として読めない値: {entry.name}の対象レイヤー数")
        return max(0, entry.integer(REACH_KEY, unreadable))
    if motion.varies:
        log.note_missing(f"{entry.name}の対象レイヤー数が動く（最初の値で止める）")
    # 動きの書かれた値（``2,3,直線移動,0``）は整数として読めず、``entry.integer`` だと省略値へ
    # 落ちる 記録した「最初の値で止める」と違い、2 本目が対象から外れる
    first = motion.first
    return max(0, int(first)) if math.isfinite(first) and abs(first) < 1e9 else unreadable


def _group_control(entry: ExoEntry, log: CompatibilityReport) -> GeneratedSource:
    """グループ制御 位置・拡大率・回転は :func:`map_object` が配置として読む"""
    _note_dropped(
        entry,
        {"X", "Y", "Z", "Group", "X軸回転", "Y軸回転", "Z軸回転", "拡大率", "対象レイヤー数"},
        log,
    )
    return GROUP.create(**{GROUP_LAYERS: _target_layers(entry, log)})


def _moves_off_zero(raw: str | None) -> bool:
    """項目が 0 のまま動かないのでなければ真 書いていなければ偽"""
    if raw is None:
        return False
    motion = parse_motion(raw)
    return motion is None or motion.varies or any(v != 0.0 for v in motion.values)


def _still_time_control(entry: ExoEntry) -> bool:
    """時間制御(オブジェクト) が受け持つレイヤーの時刻を動かさないか

    AviUtl2 に描かせて確かめたのは 位置 0・繰り返し 1・コマ落ち 1（どれも AviUtl2 の既定）だけ
    ほかの値は効き方を測れていない（位置を変えた見本で AviUtl2 が落ちた #195）
    """
    measured = {"位置": "0", "繰り返し": "1", "コマ落ち": "1"}
    for key, expected in measured.items():
        motion = parse_motion(entry.params.get(key, expected))
        if motion is None or motion.varies or motion.first != float(expected):
            return False
    return not (set(entry.params) - set(measured) - {"対象レイヤー数"})


#: 部分フィルタ の マスクの種類 と、こちらの範囲の形 AviUtl2 に円と四角形を描かせて合わせた
_PARTIAL_SHAPES = {"円": "ellipse", "四角形": "rect"}


def _partial_filter(entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport) -> Effect:
    """部分フィルタ の範囲を ``partial_filter`` へ

    AviUtl2 に市松の絵の上で描かせて測った（#595 の ``opf01``〜``opf05``）

    - 後ろにフィルタ効果が無ければ何も変わらない 単色化を積むと サイズ 400 の円の中だけが赤い
    - X Y は画面の中央から（Y は下が正） 四角形の X 300 は右へ 300 動いた
    - 縦横比 は 標準描画 と同じく正で横を縮める（50 で幅 200・高さ 400 の楕円）
    - マスクの反転 で範囲の外に掛かる
    """
    track = _tracks_of(entry, points, log)
    with unkept() as read:
        # 読んだ値の点は作品に残らず、組み直した欄の点が残る（:func:`_combined` が数える）
        size = track("サイズ", 100.0)
        aspect = animated_value(
            entry.params.get("縦横比"), points=points, log=log, label="部分フィルタの縦横比"
        )
    # 止めたかどうかは ぼかし と分けて見る まとめると、止まっていない方まで動くと数える
    with unkept() as blurred:
        blur = track("ぼかし", 0.0)
    if not _measured(entry):
        # AviUtl1 の動きは測っていないので、前のまま最初の値で止めて数える
        if aspect.is_animated or size.is_animated or read.held:
            log.note_missing("部分フィルタの大きさが動く（最初の値で止める）")
        if blur.is_animated or blurred.held:
            log.note_missing("部分フィルタのぼかしが動く（最初の値で止める）")
        size, blur, aspect = (AnimatedValue(item.static) for item in (size, blur, aspect))
        if not _is_off(entry.params.get("シーンの長さを合わせる", "0")):
            log.note_missing("部分フィルタのシーンの長さを合わせる")
    elif read.held or blurred.held:
        # 焼く点が枠に入らず止めて写し直した 値に動きが残らないので、ここで書かないと気付けない
        log.note_missing("部分フィルタの範囲が動く（焼く点が多すぎるので最初の値で止める）")

    def region(value: Callable[[float, float, float, float], float]) -> AnimatedValue:
        """サイズ・ぼかし・横と縦の縮みから 1 つの欄を作る 動きもそのまま持つ"""

        def at(size: float, blur: float, aspect: float) -> float:
            ratio = min(max(aspect, -100.0), 100.0) / 100.0
            return value(size, max(blur, 0.0), 1.0 - max(ratio, 0.0), 1.0 - max(-ratio, 0.0))

        return _combined(at, size, blur, aspect, log)

    # AviUtl2 は ぼかし を境目の内と外へ同じだけ広げ（サイズ 400 の円の ぼかし 50 は半径 150〜250 で
    # 移った）、縦横比で縮めると、ぼけ幅も同じ向きに縮んだ（``opf05`` 横 ±25・縦 ±50）
    # こちらのなじませ幅は境目から内側へ取るので、範囲を ぼかし だけ広げ、幅を 2 倍にする
    width = region(lambda size, blur, across, _down: (size + 2.0 * blur) * across)
    height = region(lambda size, blur, _across, down: (size + 2.0 * blur) * down)
    name = entry.params.get("マスクの種類", "円").strip()
    shape = _PARTIAL_SHAPES.get(name)
    if shape is None:
        log.note_missing(f"部分フィルタのマスクの種類: {name}")
        shape = "ellipse"
    # シーンの長さを合わせる は写さなくても同じ絵 保存された区間（``frame=``）の間だけ掛かり、
    # 立てても外のフレームには掛からなかった（``opf11``）
    # なじませ幅は横を 2 x ぼかし x 横の縮み、縦を 2 x ぼかし x 縦の縮みにする
    # 楕円は半径 1 の円に直して短い方の半径で割るので、短い方の幅を 1 つ渡せば縦と横の
    # どちらも縮みに合う 四角は縦と横の境目を別に測るので、縦の幅を倍率で渡す
    feather_aspect = AnimatedValue(100.0)
    if shape != "rect":
        feather = region(lambda _size, blur, across, down: 2.0 * blur * min(across, down))
    else:
        # 楕円の幅を先に作って捨てない 捨てた点も焼く枠を使う
        feather = region(lambda _size, blur, across, _down: 2.0 * blur * across)
        if blur.is_animated or blur.static > 0.0 or not aspect.is_animated:
            # ぼかさないときの倍率は何にも効かない 動く縦横比の点をそこへ残さない
            # 縦横比 99.99 で 1 万倍になる 切ると縦のぼかしが AviUtl2 より狭くなる
            feather_aspect = region(
                lambda _size, _blur, across, down: (
                    min(down / across * 100.0, FEATHER_ASPECT_LIMIT) if across > 0.0 else 100.0
                )
            )
    _note_dropped(
        entry,
        {
            "X",
            "Y",
            "Group",
            "回転",
            "サイズ",
            "縦横比",
            "ぼかし",
            "マスクの種類",
            "マスクの反転",
            "シーンの長さを合わせる",
        },
        log,
    )
    definition = registry.require(PARTIAL_FILTER)

    def place(key: str, convert: Callable[[float], float] | None = None) -> AnimatedValue:
        # X と Y は組で動く AviUtl1 は測っていないので、前のまま 1 行ずつ読む
        group, axis, members = _axis_group(entry.params, key) if _measured(entry) else (None, 0, ())
        return animated_value(
            entry.params.get(key),
            points=points,
            log=log,
            label=f"部分フィルタの {key}" if key == "Y" else f"{entry.name}の{key}",
            convert=convert,
            group=group,
            axis=axis,
            labels=tuple(f"{entry.name}の{member}" for member in members),
        )

    def kept(value: AnimatedValue) -> ParamInput:
        # 数で渡すと、作る所が項目の範囲（なじませ幅は 1000 まで）へ収める AviUtl1 は測って
        # いないので、前のまま収めた値にする AviUtl2 は収めない値で絵が合った
        return value if _measured(entry) else value.static

    return definition.create(
        shape=shape,
        center_x=place("X"),
        center_y=place("Y", _flip),
        region_width=kept(width),
        region_height=kept(height),
        rotation=track("回転", 0.0),
        feather=kept(feather),
        feather_aspect=kept(feather_aspect),
        # 境目の落ち方は AviUtl2 で測った曲線にする ぼかさない範囲はどちらの効き方でも同じ絵なので、
        # 前の版で開けるよう標準のまま AviUtl1 は測っていない
        manner=AVIUTL if _measured(entry) and _ever_positive(blur) else NATIVE,
        invert=not _is_off(entry.params.get("マスクの反転", "0")),
    )


def _combined(
    value: Callable[[float, float, float], float],
    size: AnimatedValue,
    blur: AnimatedValue,
    aspect: AnimatedValue,
    log: CompatibilityReport,
) -> AnimatedValue:
    """部分フィルタの サイズ・ぼかし・縦横比 から作る値 動く項目があれば動きも持つ

    サイズ と ぼかし は足し合わせるだけなので、動く点と動き方がそろっていれば、点の値を
    作り直せば途中も合う 縦横比 は掛かり、0 で縮む向きが入れ替わるので、点の値だけでは
    途中がずれる フレームごとの値で持つ ぼかし の 0 止めも同じで、曲線は点がどれも 0 以上でも
    点の間で負になりうるので、曲線の全体で見る
    """
    moving = [item for item in (size, blur, aspect) if item.is_animated]
    if not moving:
        return AnimatedValue(value(size.static, blur.static, aspect.static))

    def shape_of(item: AnimatedValue) -> list[Keyframe]:
        return [replace(key, value=0.0) for key in item.keyframes]

    def at(frame: int) -> float:
        return value(size.at(frame), blur.at(frame), aspect.at(frame))

    first = moving[0].keyframes
    # 補間移動の曲線があるために打つ点は、焼いた点と分けて取る まとめると、枠を越えた時に
    # 曲線を直線へ戻さず、同じオブジェクトの回る動きまで止まる
    curved = any(is_curved(item) for item in moving)
    with claimed_points() as claim:
        if (
            not aspect.is_animated
            and all(shape_of(item) == shape_of(moving[0]) for item in moving)
            and _never_negative(blur)
        ):
            if not take_keyframes(len(first), log, "部分フィルタの範囲", curved=curved):
                return AnimatedValue(at(first[0].frame))
            keys = tuple(replace(key, value=at(key.frame)) for key in first)
        else:
            low = min(item.keyframes[0].frame for item in moving)
            high = max(item.keyframes[-1].frame for item in moving)
            frames = high - low + 1
            if not take_keyframes(frames, log, "部分フィルタの範囲", curved=curved):
                return AnimatedValue(at(low))
            keys = tuple(Keyframe(frame, at(frame)) for frame in range(low, high + 1))
        if all(key.value == keys[0].value for key in keys):
            # 動かない欄（ぼかし 0 の幅など）は数 1 つで持つ 取った点は作品に残らない
            claim.drop()
            return AnimatedValue(keys[0].value)
    return AnimatedValue(static=keys[0].value, keyframes=keys)


def _ever_positive(value: AnimatedValue) -> bool:
    """0 より大きくなることがあるか"""
    if not value.is_animated:
        return value.static > 0.0
    return value.bounds(value.keyframes[0].frame, value.keyframes[-1].frame)[1] > 0.0


def _never_negative(value: AnimatedValue) -> bool:
    """点の間も含めて 0 を下回らないか 曲線の幅は少し広めに出るので、100 分の 1 画素は見逃す"""
    if not value.is_animated:
        return True
    low, _ = value.bounds(value.keyframes[0].frame, value.keyframes[-1].frame)
    return low >= -0.01 and all(key.value >= 0.0 for key in value.keyframes)


def _equal_setting(value: str, expected: str) -> bool:
    """項目の値が ``expected`` と同じか 数は数として比べる（``25`` と ``25.0``）"""
    try:
        return float(value) == float(expected)
    except ValueError:
        return value.strip() == expected


def _scenery(entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport) -> GeneratedSource:
    """雪・雨・雲・水面・フレア・レンズフレア・走査線を風景の生成物へ（#595）

    形と数は AviUtl2 に描かせた絵の測りで合わせた（:mod:`sashimono.effects.scenery`）
    項目は名前を付け替えるだけ 値の意味の換算は生成物の側で持つ（だれが置いても同じ絵）
    """
    definition, names = _SCENERY_ITEMS[entry.name]
    track = _tracks_of(entry, points, log)
    measured = _measured(entry)
    held = {} if measured else _SCENERY_MEASURED.get(entry.name, {})
    for name, expected in held.items():
        if not _equal_setting(entry.params.get(name, expected), expected):
            log.note_missing(f"{entry.name}の項目: {name}")
    names = {key: name for key, name in names.items() if key not in held}
    values: dict[str, ParamInput] = {}
    for source_name, name in names.items():
        spec = definition.spec(name)
        default = spec.default if isinstance(spec, TrackSpec) else 0.0
        if source_name == "方向Y":
            # AviUtl2 の Y は下が正 こちらは上が正 項目が無いときの既定にも向きの変換が掛かる
            values[name] = animated_value(
                entry.params.get(source_name),
                points=points,
                log=log,
                label=f"{entry.name}の{source_name}",
                convert=_flip,
                default=-default,
            )
            continue
        values[name] = track(source_name, default)
    for color_name in ("色", "光芒色"):
        if color_name in entry.params:
            values["color"] = _color(entry.params[color_name])
    handled = {*names, *held, "色", "光芒色"}
    if not measured:
        _note_dropped(entry, handled, log)
        return definition.create(**values)
    if entry.name in _SCENERY_SHAPES:
        key, name = _SCENERY_SHAPES[entry.name]
        written = entry.params.get(key, "円").strip()
        shape = _GRAIN_SHAPES.get(written)
        if shape is None:
            log.note_missing(f"{entry.name}の{key}: {written}")
        values[name] = shape or "circle"
        handled.add(key)
    if entry.name in _GRAINS:
        # 拡大率と回転の効かせ方だけを変えるので、置く所を読んでから当てる（_grain_by_grain）
        handled.add(_AS_ONE_OBJECT)
    if definition in (FLARE, LENS_FLARE):
        values["manner"] = "aviutl"
    if definition is LENS_FLARE:
        values["halo_screen"] = not _is_off(entry.params.get(_HALO_SCREEN, "0"))
        handled.add(_HALO_SCREEN)
    _note_dropped(entry, handled, log)
    return definition.create(**values)


def _grain_by_grain(
    content: ExoEntry,
    source: GeneratedSource,
    placement: dict[str, AnimatedValue],
    log: CompatibilityReport,
) -> tuple[GeneratedSource, dict[str, AnimatedValue]]:
    """雪と雨の描画の拡大率と回転を、粒 1 つずつの大きさと回転へ移す

    AviUtl2 は 単一オブジェクト化 を切った既定で、粒を 1 つずつ別のオブジェクトとして描く
    拡大率 50 で粒が半分になり、散らばる幅は変わらなかった（#595 の ``ysn_single0_zoom``）
    変形のままにすると、画面いっぱいの雪が真ん中の四角に縮む
    """
    plain = dict(_PLACEMENT_DEFAULTS)
    # 粒の側の欄は縦横比と奥行きを持たない 位置と一緒に動く物（中心）も分けられない
    others = ("scale_y", "rotation_x", "rotation_y", "pos_z", *_ANCHORS)
    moved = [placement[name] for name in ("scale", "rotation")]
    if all(not v.is_animated and v.static == plain[n] for n, v in placement.items()):
        return source, placement
    # 雨は粒の大きさと向きで升目を決めるので、動かすと筋が跳ぶ
    held = content.name == "雨" and any(value.is_animated for value in moved)
    if held or any(
        placement[name].is_animated or placement[name].static != plain[name] for name in others
    ):
        log.note_missing(f"{content.name}の項目: {_AS_ONE_OBJECT}（粒ごとの傾き・縦横比・動き）")
        return source, placement
    low, high = _range(placement["scale"])
    if low < _EACH_SCALES[0] or high > _EACH_SCALES[1]:
        # 粒の欄の範囲で切られる 黙って違う大きさで描かないよう記録する
        log.note_missing(f"{content.name}の拡大率（粒ごとの大きさの範囲の外）")
    source = source.with_param(EACH_SCALE, placement["scale"]).with_param(
        "each_angle", placement["rotation"]
    )
    still = {name: AnimatedValue(plain[name]) for name in ("scale", "rotation")}
    return source, {**placement, **still}


def _particle_output(entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport) -> Effect:
    """パーティクル出力 を ``particles`` へ（#595 の opo01〜opo06）

    AviUtl2 に 40 の四角を放たせて測った

    - 出力頻度 20 で 3 フレームに 1 つ（60fps） 1 秒の数そのもの
    - 出力方向 0 で真下へ、90 で左へ出た こちらの放つ角度は 90 が真下
    - 出力速度 400 で 1 フレーム 6.7 画素 1 秒の画素
    - 拡散角度 30 で画面の下の端までに左右 ±15 度へ散った（広がりの全幅）
    - 生存時間 0 は画面の外へ出るまで消えない
    """
    track = _tracks_of(entry, points, log)
    held: dict[str, float] = {}
    for key, default in (("生存時間", 0.0), ("出力速度", 400.0), ("重力", 0.0)):
        with unkept() as stopped:
            # 先頭の値だけを使うので、動きの点は作品に残らない 残る点に数えない
            moving = track(key, default)
        if moving.is_animated or stopped.held:
            log.note_missing(f"{entry.name}の{key}が動く（最初の値で止める）")
        # 3 つとも最初の値で止める 寿命だけ止めて速さと重力を動かすと、画面の外へ出るまでの
        # 寿命を、測っていない速さで決めることになる（記録の文言とも合わなくなる）
        held[key] = moving.at(0)
    speed = held["出力速度"]
    lifetime = held["生存時間"]
    if lifetime <= 0.0:
        # 画面の外へ出るまで 対角線（1920x1080 で 2203 画素）を進む時間で足りる
        reach = 2203.0 / max(speed, 1.0) + 0.5
        if reach > _PARTICLE_LIFE_LIMIT:
            # 遅い粒は画面の中に居るうちに寿命で消える AviUtl2 では画面の外へ出るまで残る
            log.note_missing(
                f"{entry.name}の生存時間 0（遅い粒は {_PARTICLE_LIFE_LIMIT:g} 秒で消える）"
            )
        lifetime = min(_PARTICLE_LIFE_LIMIT, reach)
    else:
        spec = registry.require("particles").spec("lifetime")
        longest = spec.maximum if isinstance(spec, TrackSpec) else lifetime
        if lifetime > longest:
            # 描く側の寿命の上限で切られ、古い粒が AviUtl2 より早く消える 黙って切ると
            # 同時に居る粒の数の記録も出ず、写せなかった所に気付けない
            log.note_missing(
                f"{entry.name}の生存時間（{longest:g} 秒より長い粒は {longest:g} 秒で消える）"
            )
            lifetime = longest
    held["生存時間"] = lifetime
    particles = registry.require("particles")
    for key, name in (("生存時間", "lifetime"), ("出力速度", "speed"), ("重力", "gravity")):
        # 止めた値は素の数で渡すので、作る所（TrackSpec.coerce）が項目の範囲へ黙って収める
        # 収めた値は AviUtl2 と違う速さ・重さ・寿命で描くので、記録してから先へ進む
        limits = particles.spec(name)
        if not isinstance(limits, TrackSpec):
            continue
        kept = limits.clamp(held[key])
        if kept != held[key]:
            log.note_missing(f"{entry.name}の{key}（{held[key]:g} は {kept:g} で描く）")
    speed = held["出力速度"]
    lifetime = held["生存時間"]
    rate = track("出力頻度", 20.0)
    # 同時に居る粒は 1 秒の数 x 寿命 描く側は MAX_PARTICLES を超えた古い粒を描かないので、
    # 黙って消さずに記録する 頻度が動くなら、いちばん多い所で数える（YMM4 の読み込みと同じ）
    alive = max(_peak(rate), 0.0) * lifetime
    if not math.isfinite(alive) or alive > MAX_PARTICLES:
        log.note_missing(
            f"{entry.name}の同時に居る粒の数（上限 {MAX_PARTICLES} を超えた古い粒は描かない）"
        )
    for name, expected in _PARTICLE_FIXED.items():
        value = entry.params.get(name)
        if value is not None and not _equal_setting(value, expected):
            log.note_missing(f"{entry.name}の項目: {name}")
    _note_dropped(
        entry,
        {
            "X",
            "Y",
            "Group",
            "出力頻度",
            "出力速度",
            "出力方向",
            "拡散角度",
            "拡大率",
            "回転角",
            "重力",
            "生存時間",
            *_PARTICLE_FIXED,
        },
        log,
    )
    return registry.require("particles").create(
        rate=rate,
        lifetime=lifetime,
        size=track("拡大率", 100.0),
        end_scale=100.0,
        emit_angle=animated_value(
            entry.params.get("出力方向"),
            points=points,
            log=log,
            label=f"{entry.name}の出力方向",
            convert=_toward_down,
        ),
        spread=track("拡散角度", 30.0),
        speed=speed,
        gravity=held["重力"],
        rotation=track("回転角", 0.0),
        randomness=0.0,
    )


#: パーティクル出力の項目と、``particle_output`` の項目・AviUtl2 の既定の値
_PARTICLE_TRACKS: dict[str, tuple[str, float]] = {
    "出力頻度": ("rate", 20.0),
    "出力速度": ("speed", 400.0),
    "加速度": ("acceleration", 0.0),
    "出力方向": ("emit_angle", 0.0),
    "拡散角度": ("spread", 30.0),
    "重力": ("gravity", 0.0),
    "生存時間": ("lifetime", 0.0),
    "出力終了調整": ("stop_before", 0.0),
    "拡大率": ("size", 100.0),
    "拡大速度": ("growth", 0.0),
    "回転角": ("rotation", 0.0),
    "透過率": ("transparency", 0.0),
    "透過速度": ("fade_speed", 0.0),
}

_PARTICLE_CHECKS: dict[str, str] = {
    "移動範囲の座標からランダムに出力": "random_place",
    "出力方向の基準を移動方向にする": "follow_direction",
    "回転角の基準を移動方向にする": "follow_rotation",
    "3Dランダム回転": "tumble",
}


def _measured_particles(
    entry: ExoEntry,
    points: tuple[int, ...],
    log: CompatibilityReport,
    seed: int,
    *,
    duration: int,
    fps: float,
    reach: float | None,
) -> Effect:
    """AviUtl2 の パーティクル出力 を ``particle_output`` へ（#595 の ``xpt`` から ``vpt``）

    項目は名前を付け替えるだけ 動き方は :mod:`sashimono.effects.particle_output` が持つ
    合成モード は粒どうしには効かず、重ね終えた絵を下へ混ぜるときに効いた（半分透けた粒を
    重ねて 13 通りを測った）ので、クリップの合成に写す
    """
    track = _tracks_of(entry, points, log)
    values: dict[str, ParamInput] = {
        name: track(key, default) for key, (name, default) in _PARTICLE_TRACKS.items()
    }
    values["emitter_x"] = _drawn(entry, "X", points, log)
    values["emitter_y"] = _drawn(entry, "Y", points, log, convert=_flip)
    values["emitter_z"] = _drawn(entry, "Z", points, log)
    values["spin"] = animated_value(
        entry.params.get("回転速度"),
        points=points,
        log=log,
        label=f"{entry.name}の回転速度",
        convert=_turns_per_second,
    )
    for key, name in _PARTICLE_CHECKS.items():
        values[name] = not _is_off(entry.params.get(key, "0"))
    for key, (name, _) in _PARTICLE_TRACKS.items():
        # 1e100 のような数は描く側が既定へ戻す 黙って戻すと、書いた数と違う絵の訳が分からない
        if _as_drawn(values, name) != _range(values[name]):
            log.note_missing(f"{entry.name}の{key}（桁外れに大きい数は既定の値で描く）")
    # 描く側は上限を越えた古い粒を描かないので、黙って消さずに記録する
    if _most_particles(values, duration, fps, reach) > MAX_DRAWN:
        log.note_missing(
            f"{entry.name}の同時に居る粒の数（上限 {MAX_DRAWN} を超えた古い粒は描かない）"
        )
    handled = {"X", "Y", "Z", "Group", "回転速度", "合成モード"}
    handled |= {*_PARTICLE_TRACKS, *_PARTICLE_CHECKS}
    _note_dropped(entry, handled, log)
    return registry.require(PARTICLE_OUTPUT).create(**values, seed=float(seed))


#: 粒が画面の外へ出切ったと言うための、画面の広さ（一辺） 読み込む時には置く先の画面が
#: 分からないので、8K より広く取る 狭く見ると、大きい画面で記録が漏れる
_WIDEST_SCREEN = 8192.0


def _most_particles(
    values: Mapping[str, ParamInput], duration: int, fps: float, reach: float | None
) -> float:
    """``particle_output`` が 1 枚で描く粒の、これより多くはならない数

    放つ期間と寿命だけで、描く側（:class:`~sashimono.effects.particle_output._Births`）と同じく
    粒 0 と寿命ちょうどの粒も入れて数える それより短く居ると見てよいのは、画面の外へ出たまま
    戻らないと言える時だけ（:func:`_gone_after`） 速さから見積もると、止まる粒や打ち消し合う
    粒が上限を越えても、記録も無く古い方から消える
    """
    stop = values["stop_before"]
    assert isinstance(stop, AnimatedValue)
    # 終わりの 出力終了調整 秒は放たない
    emitting = min((duration - 1) / fps, duration / fps - drawn_at_head("stop_before", stop))
    shortest, longest = _as_drawn(values, "lifetime")
    stay = _gone_after(values, reach)
    if shortest > 0.0:
        stay = min(stay, longest)
    most = min(max(_as_drawn(values, "rate")[1], 0.0), highest_rate(duration, fps))
    if emitting < 0.0 or most <= 0.0:
        return 0.0
    # 描く側の端数の幅（1e-6）より広く取る
    found = most * (min(stay, emitting) + 1e-5) + 1e-5
    # 有限の頻度でも、桁外れに大きいと掛けて無限大になる 整数にする所で例外が出ると、
    # そのファイルの読み込みが丸ごと止まる
    return math.floor(found) + 1 if math.isfinite(found) else math.inf


def _as_drawn(values: Mapping[str, ParamInput], name: str) -> tuple[float, float]:
    """描く側が使う値の幅 見積もりはどの項目もここから読む

    生の値で見ると、描く側が既定へ戻す桁外れの数で、描く数と見積もりが食い違う
    """
    value = values[name]
    assert isinstance(value, AnimatedValue)
    return drawn_range(name, value)


def _gone_after(values: Mapping[str, ParamInput], reach: float | None) -> float:
    """生まれてからこの秒数を過ぎた粒は画面に掛からない、と言える秒数 言えなければ無限大

    ``reach`` は粒の絵の、中心から一番遠い所までの長さ 分からなければ ``None`` で、いつも無限大
    速さ・加速度・重力は生まれた時の値のまま動くので、その幅の一番遅い組で見る
    """
    names = ("speed", "acceleration", "gravity", "size", "growth", "emitter_x", "emitter_y")
    spans = {name: _as_drawn(values, name) for name in (*names, "emitter_z")}
    if reach is None or any(not abs(end) < 1e8 for span in spans.values() for end in span):
        return math.inf
    if spans["growth"][1] > 0.0:
        # 育つ粒は、中心が遠くへ行っても縁が画面に残りうる
        return math.inf
    radius = reach * max(spans["size"][1], 0.0) * 0.01
    near, far = spans["emitter_z"]
    if near - radius <= -0.9 * CAMERA_DISTANCE:
        # カメラの近くをまたぐ粒は、どこにあっても描かれうる
        return math.inf
    # 奥の粒ほど、画面の中央へ寄って見える
    wide = math.sqrt(0.5) * _WIDEST_SCREEN * max(1.0 + (far + radius) / CAMERA_DISTANCE, 1.0)
    edge = wide + 1.5 * radius
    edge += math.hypot(*(max(map(abs, spans[name])) for name in ("emitter_x", "emitter_y")))

    (slow, fast), (weak, strong) = spans["speed"], spans["acceleration"]
    pull = max(map(abs, spans["gravity"]))
    down = (
        0.0
        if spans["gravity"][0] <= 0.0 <= spans["gravity"][1]
        else min(map(abs, spans["gravity"]))
    )
    # (初めの速さ, 加速度) の下の端 重力は、放つ向きの動きを一番じゃまする向きと見る
    # 先頭の 1 つは縦だけを見て、放つ向きの動きが重力を一番じゃますると見た物
    ways = [(-max(abs(slow), abs(fast)), down - max(abs(weak), abs(strong)))]
    if values["follow_direction"] is not True:
        # 動く向きに合わせる物は、放つ所が止まっていると放つ向きが無く、その場に残る
        ways += [(slow, weak - pull), (-fast, -strong - pull)]
    found = math.inf
    for speed, push in ways:
        if speed >= 0.0 and push >= 0.0:
            if speed > 0.0 or push > 0.0:
                # 下の式の分子を有理化した形 加速度がごく小さいと、下の式は根と speed が同じ
                # 数になって 0 秒と出て、上限を越える粒が 1 粒と見積もられる
                root = math.sqrt(speed * speed + 2.0 * push * edge)
                found = min(found, 2.0 * edge / (root + speed))
        elif push > 0.0:
            # speed t + push t^2 / 2 が edge を最後に越える時 この先は増え続ける
            found = min(found, (math.sqrt(speed * speed + 2.0 * push * edge) - speed) / push)
    return found


def _peak(value: AnimatedValue) -> float:
    """動く値のいちばん大きい所 :func:`_range` の上の端"""
    return _range(value)[1]


#: 絵が 幅 と 高さ の枠の中に収まる図形 ほかは画面の大きさや点・音で広がりが決まるか（背景・線・
#: 集中線・移動軌跡・星空・音声波形）、割合の項目で枠の外へ伸びる（矢印・スーパーフォーミュラ）
_BOXED_SHAPES = frozenset(
    {
        "rect",
        "rounded",
        "ellipse",
        "triangle",
        "pentagon",
        "hexagon",
        "star",
        "inscribed_triangle",
        "fan",
    }
)

#: 図形を絵の中央からずらす項目
_SHAPE_SHIFTS = ("pos_x", "pos_y")


def _shape_reach(source: GeneratedSource | None) -> float | None:
    """図形の絵の、中心から一番遠い所までの長さ（多めに見る） 寸法から言えなければ ``None``

    短く見ると、まだ画面に掛かる粒を出て行った物と数え、上限で切れた記録が漏れる
    """
    if source is None or source.kind != "shape":
        return None
    if source.params.get("shape") not in _BOXED_SHAPES:
        return None
    still = AnimatedValue(0.0)
    if source.params.get("line_align") != "inside" and source.params.get("line_width") != still:
        # 輪郭の中央に引く線は、太さの分だけ枠の外へ出る
        return None
    if any(source.params.get(name, still) != still for name in _SHAPE_SHIFTS):
        return None
    sizes = [source.params.get(name) for name in ("width", "height")]
    if not all(isinstance(size, AnimatedValue) for size in sizes):
        return None
    return math.hypot(*(_range(size)[1] for size in sizes if isinstance(size, AnimatedValue))) + 8.0


def _range(value: ParamInput) -> tuple[float, float]:
    """動く値のいちばん小さい所と大きい所

    補間移動 のベジェはキーの値の外へ出る（``400,399,0`` でも 600F は 440 ほど） キーの値だけ
    見ると、その行き過ぎで超える数を見落とす 曲線の山は :meth:`AnimatedValue.bounds` が式から
    出す フレームごとに ``at`` で引くと、長い尺や中間点の多い物（反復移動で 3601 キー）で
    読み込みが返らなくなる
    """
    assert isinstance(value, AnimatedValue)
    if not value.is_animated:
        return value.static, value.static
    keys = value.keyframes
    # 粒はフレームの間にも生まれる
    return value.bounds(keys[0].frame, keys[-1].frame, between=True)


def _vignette(entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport) -> Effect:
    """周辺ボケ光量 を ``vignette`` へ（#595 の ``gvg`` ``xvg`` ``yvg`` ``uvg`` ``svg``）

    AviUtl1 の物は測っていないので前の効き方のまま読み、光の強さ は動かした時だけ記録する
    """
    track = _tracks_of(entry, points, log)
    measured = _measured(entry)
    strength = entry.params.get("光の強さ")
    if not measured and strength is not None and not _equal_setting(strength, "8"):
        log.note_missing(f"{entry.name}の項目: 光の強さ")
    _note_dropped(
        entry,
        {"ボケ", "光量", "半径", "境界", "色ずれ量", "縦横比補正", "光の強さ"},
        log,
    )
    return registry.require(VIGNETTE).create(
        blur=track("ボケ", 60.0),
        light=track("光量", 90.0),
        radius=track("半径", 100.0),
        boundary=track("境界", 150.0),
        color_shift=track("色ずれ量", 0.0),
        aspect=not _is_off(entry.params.get("縦横比補正", "0")),
        manner="aviutl" if measured else "native",
        light_power=track("光の強さ", 8.0) if measured else 8.0,
    )


def _scene_change(entry: ExoEntry, log: CompatibilityReport) -> GeneratedSource:
    """シーンチェンジを場面切り替えにする（#196）

    下のレイヤーの絵を、区間の頭より前の場面から今の場面へ切り替える所は YMM4 の
    場面切り替えと同じ作りに乗せる スクリプトは :func:`map_object` が効果として積み、
    描く側が前後の場面を渡して走らせる（:meth:`FrameRenderer._draw_scene_change`）

    スクリプトの物は、走らないとき（ffi が要る物など）に真ん中で入れ替えるだけにする
    切り替えずに前の場面を流し続けるより、区間の終わりに後の場面が出ていた方が元の作品に近い

    名前の無い物は組み込みを ``type`` の番号で指していると思われるが、番号と種類の対応は
    確かめていないので番号のまま数える 前後の場面の取り方も実物の AviUtl で測っていない
    """
    name = _scene_change_name(entry)
    if entry.params.get("反転", "0").strip() not in ("", "0"):
        # 前後を入れ替えるのか進み方を逆にするのかを確かめていない 配布物 4 本はどれも 0
        log.note_missing("シーンチェンジの反転")
    style = _BUILT_IN_SCENE_CHANGES.get(name)
    if style is not None and not _is_off(entry.params.get("調整", "")):
        # 組み込みの 調整 の意味（クロスフェードなら何が変わるのか）は確かめておらず、
        # 写し先の切り替え方にも当てる欄が無い 黙って捨てると違う切り替わり方に気付けない
        log.note_missing(f"シーンチェンジの調整: {name}")
    if style is None:
        style = "switch"
        if not name:
            log.note_missing(
                f"シーンチェンジ: 組み込みの番号 {entry.params.get('type', '').strip()}"
            )
        elif _find_script(name, "scn") is None:
            log.note_missing(f"シーンチェンジ: {name}{_builtin_missing(name)}")
    return TRANSITION.create(style=style)


def _builtin_missing(name: str) -> str:
    """本体のシーンチェンジが見つからなかった理由（記録の後ろに添える） 本体の物でなければ空

    本体の台本は利用者の手元の AviUtl2 から読む（#593） 理由が分かれば、設定画面で本体の
    フォルダを選ぶ・読むを入れる、のどちらで直るかが互換性レポートから分かる
    """
    if not name.endswith(_SCENE_CHANGE_SUFFIX):
        return ""
    from sashimono.compat.aviutl.catalog import builtin_script_folder, builtin_script_setting

    if not builtin_script_setting()[1]:
        return "（本体の台本を読まない設定）"
    if builtin_script_folder() is None:
        return "（AviUtl2 本体の場所が分からない）"
    return "（本体の台本に無い）"


#: AviUtl2 本体のシーンチェンジのスクリプトの名前の終わり 本体の ``script.scn2`` の 10 本は
#: どれも ``発光(シーンチェンジ)`` のようにこれで終わり、.aup2 には中身の名前としてそのまま
#: 書かれる（#460 で AviUtl2 に保存させた） 本体の場所が分からない・読まない設定の人もいるので、
#: スクリプトが見つからなくても名前で見分ける 見分けないと「知らないオブジェクト」として
#: 捨てられ、場面の切り替わりそのものが無くなる
_SCENE_CHANGE_SUFFIX = "(シーンチェンジ)"


def _is_scene_change_item(name: str) -> bool:
    """AviUtl2 のシーンチェンジのスクリプトを中身の名前に書いた物か"""
    return name.endswith(_SCENE_CHANGE_SUFFIX) or _find_script(name, "scn") is not None


def _scene_change_name(entry: ExoEntry) -> str:
    """切り替え方の名前

    AviUtl1 は ``シーンチェンジ`` の ``name`` にスクリプトの名前を書く AviUtl2 は組み込みの
    切り替え方を ``シーンチェンジ`` の ``種類``（``種類=クロスフェード``）に書き、スクリプトの
    物は中身の名前そのものにする（どちらも v2.1.6a に保存させて確かめた #460）
    """
    if entry.name != _SCENE_CHANGE:
        return entry.name
    return entry.value("name", "種類").strip()


def _adjust_as_track0(entry: ExoEntry) -> ExoEntry:
    """シーンチェンジの ``調整`` を、スクリプトの 1 本目のトラックバー（``track0``）として読む

    AviUtl1 はシーンチェンジのスクリプトの track0 を ``調整`` の名前で書く（配布物 4 本とも
    ``track0`` の行が無く、``調整`` と ``track1`` だけがある） 組み込みのシーンチェンジが
    持つ欄の名前をそのまま使っていると読んだ 4 本とも既定の 0 なので値では確かめていない
    """
    adjust = entry.params.get("調整")
    if adjust is None or "track0" in entry.params:
        return entry
    return replace(entry, params={**entry.params, "track0": adjust})


#: AviUtl1 の ``type``（文字装飾の番号）と、AviUtl2 での呼び名
#: 番号で持っているのは AviUtl1 だけで、中身は同じものを指す
_DECORATION_BY_INDEX = ("標準文字", "影付き文字", "影付き文字（薄）", "縁取り文字")

#: AviUtl2 の ``文字揃え`` ``中央揃え[下]`` のように横と縦を 1 つにまとめてある
_ALIGNMENTS: dict[str, tuple[str, str]] = {
    "左寄せ[上]": ("left", "top"),
    "中央揃え[上]": ("center", "top"),
    "右寄せ[上]": ("right", "top"),
    "左寄せ[中]": ("left", "middle"),
    "中央揃え[中]": ("center", "middle"),
    "右寄せ[中]": ("right", "middle"),
    "左寄せ[下]": ("left", "bottom"),
    "中央揃え[下]": ("center", "bottom"),
    "右寄せ[下]": ("right", "bottom"),
}

#: AviUtl2 の縦書きの ``文字揃え``（``縦書 上寄[右]`` など 名前は AviUtl2 v2.1.6a の本体から読んだ）
#: 値は（縦の揃え, 横の基準） 2026-10-15 に 9 通りを AviUtl2 に描かせると、上寄・中央・下寄は
#: 塊の上端・真ん中・下端を位置に合わせ、列どうしも同じ向きに揃えた（短い列が上・真ん中・下に寄る）
#: [右]・[中]・[左] は塊の右端・真ん中・左端を位置に合わせた 前は名前を知らずに横書きの
#: 中央揃え[下] で読み、縦書きの字幕が横書きで出ていた
_VERTICAL_ALIGNMENTS: dict[str, tuple[str, str]] = {
    "縦書 上寄[右]": ("top", "right"),
    "縦書 中央[右]": ("middle", "right"),
    "縦書 下寄[右]": ("bottom", "right"),
    "縦書 上寄[中]": ("top", "center"),
    "縦書 中央[中]": ("middle", "center"),
    "縦書 下寄[中]": ("bottom", "center"),
    "縦書 上寄[左]": ("top", "left"),
    "縦書 中央[左]": ("middle", "left"),
    "縦書 下寄[左]": ("bottom", "left"),
}


def _text(entry: ExoEntry, log: CompatibilityReport) -> GeneratedSource:
    """テキストオブジェクト 世代でパラメータ名がまるごと違う"""
    size = entry.numeric("サイズ", "size", default=48.0)
    align, valign = _text_alignment(entry)
    params: dict[str, ParamValue] = {
        "text": entry.text(),
        "size": AnimatedValue(size),
        "color": _color(entry.value("文字色", "color", default="ffffff")),
        "bold": entry.integer("B"),
        "italic": entry.integer("I"),
        "line_spacing": AnimatedValue(entry.numeric("行間", "spacing_y")),
        "letter_spacing": AnimatedValue(entry.numeric("字間", "spacing_x")),
        "align": align,
        "valign": valign,
        # 入れ物と太字を AviUtl2 に合わせる 字の形を入れ物にすると、画像合成や
        # 万華鏡の基準が AviUtl2 より 22〜24 画素内側になる（#64）
        # AviUtl1 は測っていないので標準のまま 推測で AviUtl2 の決まりを当てると、
        # 今まで読めていた AviUtl1 の字幕の位置が黙って動く
        "layout": "aviutl" if entry.generation >= 2 else "native",
    }
    named = (entry.params.get("文字揃え") or "").strip()
    if named in _VERTICAL_ALIGNMENTS:
        valign, anchor = _VERTICAL_ALIGNMENTS[named]
        params.update({"vertical": True, "valign": valign, "anchor": anchor})
    elif named and named not in _ALIGNMENTS:
        # 知らない名前は中央揃え[下] で読む 黙って読むと、置き場所のずれが数に上がらない
        log.note_missing(f"テキストの文字揃え: {named}")
    font = entry.value("フォント", "font")
    if font:
        params["font"] = font

    params.update(_decoration_of(entry, size, log))
    _note_unread_text(entry, log)
    # テキスト欄に埋め込んだ Lua（``<?...?>``）は本文のまま持つ 時刻で結果が
    # 変わるので、読み込む時点ではなく描くたびに走らせる（engine.render.scripts）
    return GeneratedSource(kind="text", params=params)


#: テキストで読んでいない項目（#284） 報告に出す名前と、ファイルでの名前（世代で違う物は全部）
#:
#: 0 なら何もしない設定なので、落としても見た目は変わらない 0 以外を黙って落とすと、
#: 実物を数えて多い順に埋める（CLAUDE.md の決まり 7）ときに数に上がらない
#: AviUtl1 の英語版の名前は :mod:`.exo` が日本語へ寄せてから渡す
_UNREAD_TEXT: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("表示速度", ("表示速度",)),
    ("文字毎に個別オブジェクト", ("文字毎に個別オブジェクト",)),
    ("自動スクロール", ("自動スクロール",)),
    # AviUtl2 は「表示」、AviUtl1 は「表示する」で終わる
    ("移動座標上に表示", ("移動座標上に表示", "移動座標上に表示する")),
    # AviUtl1 は英字の ``autoadjust`` と書く（日本語版でも同じ）
    ("オブジェクトの長さを自動調節", ("オブジェクトの長さを自動調節", "autoadjust")),
)


def _note_unread_text(entry: ExoEntry, log: CompatibilityReport) -> None:
    """読んでいないテキストの項目のうち、0 以外の物を未対応として記録する

    表示速度はトラックバーなので動きが付きうる 始めの値だけ見ると、0 から動かす行を
    見落とす 生の値で見る 数として読めない値（``表示速度=速い`` など）を
    「使っていない」と捨てると、知らない書き方の実物が数に上がらない
    """
    for label, keys in _UNREAD_TEXT:
        raw = entry.value(*keys)
        if not _is_off(raw):
            log.note_missing(f"テキストの{label}")


def _text_alignment(entry: ExoEntry) -> tuple[str, str]:
    """``文字揃え`` を横と縦に分ける"""
    named = entry.params.get("文字揃え")
    if named is not None:
        return _ALIGNMENTS.get(named.strip(), ("center", "bottom"))
    # AviUtl1 は番号 0..2 が上、3..5 が中、6..8 が下
    index = entry.integer("align")
    return _align(index), ("top", "middle", "bottom")[min(index // 3, 2)]


def _decoration_of(entry: ExoEntry, size: float, log: CompatibilityReport) -> dict[str, ParamValue]:
    """``文字装飾`` を縁取りと影のパラメータへ

    カウンター（カスタムオブジェクト）は同じものを ``装飾タイプ`` と書く
    読まないと、縁取りや影の付いたカウンターが素の文字になる
    """
    name = entry.params.get("文字装飾", entry.params.get("装飾タイプ"))
    if name is None:
        index = entry.integer("type")
        name = _DECORATION_BY_INDEX[index] if 0 <= index < len(_DECORATION_BY_INDEX) else ""

    decoration = find_decoration(name)
    if decoration is None:
        log.note_missing(f"文字装飾: {name}")
        return {}
    colour = _color(entry.value("影・縁色", "color2", default="000000"))
    params = decoration_params(decoration, size, (colour[0], colour[1], colour[2], colour[3]))
    # 縁の無い装飾でも影・縁色は持っておく 本文の <@書体,3> で縁を付けた字は、この色で
    # 縁取られる（見本 tag21 設定欄が標準文字でも 影・縁色 の赤で縁が付いた）
    params.setdefault("border_color", colour)
    return params


def _figure(entry: ExoEntry, log: CompatibilityReport) -> GeneratedSource:
    """図形オブジェクト

    世代で書き方が違う AviUtl1 は種類を番号（``type``）と ``color`` で書き、
    AviUtl2 は名前（``図形の種類``）と ``色`` で書く 前者だけを読んでいたので、
    **AviUtl2 の図形は種類も色も落ちて、白い円になっていた**
    """
    size = entry.number("サイズ", 100.0)
    ratio = entry.number("縦横比", 0.0) / 100.0
    width = size * (1.0 - max(0.0, ratio))
    height = size * (1.0 - max(0.0, -ratio))

    for key in ("サイズ", "縦横比", "ライン幅"):
        motion = parse_motion(entry.params.get(key))
        # 値が同じでも式やスクリプトなら時間で変わる（Motion.varies で見る）
        if motion is not None and motion.varies:
            # 大きさは サイズ と 縦横比 から計算してから渡すので、動きを残せない
            log.note_missing(f"図形の動く{key}")

    named = entry.params.get("図形の種類")
    if named is not None:
        shape = _FIGURE_NAMES.get(named.strip())
        if shape is None:
            log.note_missing(f"図形の種類: {named.strip()}")
            shape = "rect"
    else:
        index = entry.integer("type")
        shape = _FIGURES[index] if 0 <= index < len(_FIGURES) else "rect"

    # 角を丸くする は矩形のときだけ意味がある
    if shape == "rect" and entry.number("角を丸くする") != 0.0:
        shape = "rounded"

    # 線の太さが図形より大きければ塗りつぶし そのまま渡すと画面を覆う輪郭になる
    # 項目が無いか 0 のときも塗りつぶし AviUtl1 の図形には ライン幅 が無く、
    # 輪郭だけにすると、塗ってあった図形が中抜きになる
    line = entry.number("ライン幅")
    filled = line <= 0.0 or line >= min(_FILLED_LINE, max(width, height))
    return GeneratedSource(
        kind="shape",
        params={
            "shape": shape,
            "width": AnimatedValue(max(1.0, width)),
            "height": AnimatedValue(max(1.0, height)),
            "color": _color(entry.value("色", "color", default="ffffff")),
            "line_width": AnimatedValue(0.0 if filled else line),
            "outline_only": not filled,
            # AviUtl2 は輪郭を図形の内側に引く 中央に引くと外へ太さの半分はみ出す（#87）
            # AviUtl1 は測っていないので今までどおり中央 AviUtl1 の図形に
            # ライン幅 は無いが、書き足したファイルがあっても見た目を変えない
            "line_align": "inside" if entry.generation >= 2 else "center",
        },
    )


def _note_frozen(entry: ExoEntry, keys: tuple[str, ...], log: CompatibilityReport) -> None:
    """動きの付いた項目を先頭の値で止めたことを記録する

    生成オブジェクトの値は計算してから渡すものが多く、キーフレームを残せない
    黙って止めると、動くはずの絵が止まったまま気付けない
    """
    for key in keys:
        motion = parse_motion(entry.params.get(key))
        if motion is not None and motion.varies:
            log.note_missing(f"{entry.name}の動く{key}")


def _fan(entry: ExoEntry, log: CompatibilityReport) -> GeneratedSource:
    """扇型 AviUtl2 のカスタムオブジェクト

    項目は ``中心角`` ``サイズ`` ``ライン幅`` ``色`` AviUtl2 に置かせて読み取った
    """
    _note_frozen(entry, ("中心角", "サイズ", "ライン幅"), log)
    size = max(1.0, entry.number("サイズ", 100.0))
    line = entry.number("ライン幅")
    # 塗りつぶしの判定は、幅と高さに渡すのと同じ値で見る
    filled = line <= 0.0 or line >= min(_FILLED_LINE, size)
    return GeneratedSource(
        kind="shape",
        params={
            "shape": "fan",
            "span": AnimatedValue(entry.number("中心角", 360.0)),
            "width": AnimatedValue(size),
            "height": AnimatedValue(size),
            "color": _color(entry.value("色", default="ffffff")),
            "line_width": AnimatedValue(0.0 if filled else line),
            "outline_only": not filled,
            # 図形と同じく輪郭は内側（#87） kumiki_p9_fan_s400_l40 を AviUtl2 に
            # 描かせると、中心の行の帯が -200..-160 で円のときと 1 画素も変わらなかった
            # 中央に引いたままだと差が 6.7 残る（内側にすると 2.0）
            # AviUtl1 に 扇型 は無く、同じ名前で出てくるのは別人の配布スクリプト
            # 測っていないものへ AviUtl2 の決まりを当てると、今まで読めていた絵が黙って変わる
            "line_align": "inside" if entry.generation >= 2 else "center",
        },
    )


def _polygon(entry: ExoEntry, log: CompatibilityReport) -> GeneratedSource:
    """多角形 AviUtl2 のカスタムオブジェクト

    頂点は ``座標=0,-150,130,75,-130,75`` と x と y を並べて書く（Y は下が正）
    こちらの線の図形（``polyline``）は ``x,y;x,y`` なので組み直す
    """
    _note_frozen(entry, ("ライン幅",), log)
    raw = [part.strip() for part in entry.params.get("座標", "").split(",") if part.strip()]
    # 読めない値だけを捨てると、その後ろの x と y が入れ替わって別の形になる
    # 非有限（NaN や無限大）も同じ 描画の側で落ちて、黙って違う形が出る
    numbers = [value for part in raw if (value := _as_number(part)) is not None]
    usable = len(numbers) == len(raw) and len(numbers) % 2 == 0 and numbers
    pairs: list[tuple[float, float]] = []
    if usable:
        pairs = [(numbers[index], numbers[index + 1]) for index in range(0, len(numbers), 2)]
    else:
        # 組にできない並びは、まるごと諦めて記録に残す
        log.note_missing("多角形の座標（読めない）")

    corners = round(entry.number("頂点数", float(len(pairs))))
    if corners != len(pairs):
        # 頂点数と座標の数が食い違うファイル 余分な点まで描くと形が変わるので、
        # 頂点数が正でかつ少ないときだけそのぶんを使う どちらにしても記録に残す
        log.note_missing("多角形の頂点数と座標の数が合わない")
        if 0 < corners < len(pairs):
            pairs = pairs[:corners]

    # Y は AviUtl が下向き正 こちらは上向き正なので符号を反転する
    points = ";".join(f"{x},{_flip(y)}" for x, y in pairs)

    repeats = entry.number("繰り返し描画数", 1.0)
    if repeats != 1.0:
        log.note_missing("多角形の繰り返し描画")

    line = entry.number("ライン幅")
    filled = entry.number("簡易塗り潰し") != 0.0
    colour = _color(entry.value("色", default="ffffff"))
    return GeneratedSource(
        kind="shape",
        params={
            "shape": "polyline",
            "points": points,
            "closed": True,
            "line_width": AnimatedValue(max(1.0, line)),
            "color": colour,
            # 簡易塗り潰し のときだけ中を塗る 既定は線だけ
            "fill_color": colour if filled else (0.0, 0.0, 0.0, 0.0),
        },
    )


def _counter(entry: ExoEntry, log: CompatibilityReport) -> GeneratedSource:
    """カウンター AviUtl2 のカスタムオブジェクト 数を数えて出すテキスト

    項目は ``初期値`` ``速度`` ``サイズ`` ``表示形式`` ``フォント名``
    ``装飾タイプ`` ``文字色`` ``影・縁色``
    """
    _note_frozen(entry, ("初期値", "速度", "サイズ"), log)
    style = entry.params.get("表示形式", "標準").strip()
    if style != "標準":
        # 書式（時分秒など）の書き方が分からないものは記録に残す
        log.note_missing(f"カウンターの表示形式: {style}")
    params: dict[str, ParamValue] = {
        "text": "",
        "size": AnimatedValue(entry.number("サイズ", 34.0)),
        "font": entry.params.get("フォント名", "").strip(),
        "color": _color(entry.value("文字色", default="ffffff")),
        # ``s`` は 60 で分へ繰り上がる カウンターはただ数を数えるので通算の ``n``
        # 負の初めの値や数え下げもそのまま出せる（:func:`format_time` が符号を付ける）
        "timer_format": "n",
        "timer_start": AnimatedValue(entry.number("初期値")),
        # 速度は 1 秒あたりの進み方 こちらは百分率で持つ
        "timer_rate": AnimatedValue(entry.number("速度", 1.0) * 100.0),
        # テキストと同じく AviUtl2 の入れ物で組む
        "layout": "aviutl",
    }
    # 装飾はテキストと同じ仕組みで写す（縁取りや影が消えないように）
    params.update(_decoration_of(entry, entry.number("サイズ", 34.0), log))
    return GeneratedSource(kind="text", params=params)


def _concentration(
    entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport
) -> GeneratedSource:
    """集中線 AviUtl2 ではカスタムオブジェクト（図形の仲間）

    項目は ``濃さ`` ``速さ`` ``中心幅`` ``色`` AviUtl2 に置かせて読み取った

    ``濃さ`` は本数でも太さでもなく、その両方に効く AviUtl2 に 40・80・160 を
    描かせて角度の占有率を測ると 18%・約 65%・100% と 2 乗で増えたので、
    本数と 1 本の太さの両方へ掛ける 片方だけに渡すと、濃くしたときに
    線がただ増える（または太るだけの）別の絵になる
    """
    density = animated_value(
        entry.params.get("濃さ"), points=points, log=log, label="集中線の濃さ", default=40.0
    )
    return GeneratedSource(
        kind="shape",
        params={
            "shape": "concentration",
            # AviUtl の集中線は画面いっぱい 中心幅（真ん中の空き）が 0 でも同じ
            # 空きの有無で描き方を変えると、空きを 0 にしたものだけが
            # YMM4 の作り（大きさの円に収まる小さな絵）に落ちる
            "fill_frame": True,
            # 濃さ 40 で 64 本・占有率 18%（実測）に合わせた係数
            # 太さは 2 乗 100% を超えると線が重なり、濃さ 160 で画面が埋まる
            "density": _mapped(density, lambda value: value * 1.6),
            "line_thickness": _mapped(density, _line_thickness),
            "center_gap": animated_value(
                entry.params.get("中心幅"),
                points=points,
                log=log,
                label="集中線の中心幅",
                default=300.0,
            ),
            "flicker": animated_value(
                entry.params.get("速さ"), points=points, log=log, label="集中線の速さ", default=25.0
            ),
            "color": _color(entry.value("色", default="ffffff")),
        },
    )


#: カスタムオブジェクトが読み込む図形（``--figure``）の名前と、こちらの形
#: 三角形は円に内接する形 ライン(移動軌跡) の先端を AviUtl2 に描かせて測ると、
#: 大きさ 48 で高さ 36・底辺 41 だった（四角に合わせた三角形なら 48 と 48）
_SCRIPT_FIGURES: dict[str, str] = {
    "円": "ellipse",
    "四角形": "rect",
    "三角形": "inscribed_triangle",
    "五角形": "pentagon",
    "六角形": "hexagon",
    "星型": "star",
}


def _script_figure(entry: ExoEntry, key: str, default: str, log: CompatibilityReport) -> str:
    """図形の名前を形へ 知らない図形（ハートや、自分で足した画像の図形）は記録して既定へ"""
    named = entry.params.get(key, "").strip()
    if not named:
        return default
    shape = _SCRIPT_FIGURES.get(named)
    if shape is None:
        log.note_missing(f"{entry.name}の{key}: {named}")
        return default
    return shape


def _tracks_of(
    entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport
) -> Callable[[str, float], AnimatedValue]:
    """カスタムオブジェクトの項目を、名前と既定値だけで動く値として読む道具

    項目ごとに ``animated_value`` の引数を並べると、ラベルの付け忘れで記録に
    どの項目か分からない行が残る 名前を 1 か所で組み立てる
    """

    def track(key: str, default: float) -> AnimatedValue:
        return animated_value(
            entry.params.get(key),
            points=points,
            log=log,
            label=f"{entry.name}の{key}",
            default=default,
        )

    return track


def _motion_trail(
    entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport
) -> GeneratedSource:
    """ライン(移動軌跡) AviUtl2 のカスタムオブジェクト

    名前は「ライン」だが折れ線ではなく、**オブジェクトが通った跡**を描く
    （本体の ``script.obj2`` の式を読んで確かめた） たどる位置は描画設定の X と Y で、
    それは :func:`map_object` が図形へ渡す ここでは線と先端の見た目だけを読む
    """

    track = _tracks_of(entry, points, log)
    return GeneratedSource(
        kind="shape",
        params={
            "shape": "motion_trail",
            "line_width": track("ライン幅", 16.0),
            "trail_head_size": track("先端", 48.0),
            "trail_head_angle": track("先端角度", 0.0),
            "trail_head_offset": track("先端位置補正", 70.0),
            "trail_head_shape": _script_figure(entry, "先端図形", "inscribed_triangle", log),
            "trail_speed": track("固定速度", 0.0),
            "trail_interval": track("描画間隔", 10.0),
            "trail_min_step": track("最小間隔", 2.0),
            "trail_core": track("主線描画(%)", 100.0),
            "trail_band": track("補助描画(%)", 0.0),
            "color": _color(entry.value("色", default="ffffff")),
        },
    )


def _star_field(
    entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport
) -> GeneratedSource:
    """星 AviUtl2 のカスタムオブジェクト

    名前は「星」だが星形ではなく、**奥から手前へ流れてくる星空** 本体の
    ``script.obj2`` の式を移した（:func:`sashimono.engine.motion_shapes.star_field`）
    粒の置き場所は乱数なので 1 枚ずつは合わない 数・流れる向き・速さを実物の絵で確かめた
    """

    track = _tracks_of(entry, points, log)
    return GeneratedSource(
        kind="shape",
        params={
            "shape": "starfield",
            "star_count": track("個数", 1500.0),
            "star_speed": track("速度", 6.0),
            "star_spread": track("広がり", 12.0),
            "star_depth": track("奥行き", 20.0),
            "star_size": track("サイズ", 30.0),
            "star_shape": _script_figure(entry, "形状", "ellipse", log),
            "star_fade_in": track("フェードイン時間", 0.15),
            "star_fade_out": track("フェードアウト時間", 0.15),
            "color": _color(entry.value("色", default="ddddff")),
        },
    )


def _waveform(
    entry: ExoEntry, path: str, points: tuple[int, ...], log: CompatibilityReport
) -> GeneratedSource:
    """音声波形表示 AviUtl2 の**メディアオブジェクト**（フィルタではない）

    自分の ``ファイル`` の音を、今の時刻から 1 画素 1 サンプルで横に並べて線にする
    AviUtl2 に描かせた絵を素材のサンプルと突き合わせて読んだ（44.1kHz のプロジェクトで
    横幅 800 の線が 800 サンプル、最後のフレームではクリップの終わりから先が 0 だった）
    再生位置と再生速度は音声ファイルと同じくクリップの切り出しへ写す（:func:`_playback`）

    ``波形のプリセット`` は**読まずに捨てる** UI の上だけの道具で、選ぶとスペクトラム表示・
    ミラー表示・解像度・スペースの値を項目へ書き込み、名前の欄は空に戻る（v2.1.6a で
    Type1〜5 を選んで保存させると、どれも ``波形のプリセット=`` で値の方が変わっていた）
    ファイルに名前だけを書いても絵は変わらなかった（Type1〜5 の 5 本とも既定と同じ絵）
    名前から値を引き直すと、名前を書き換えただけのファイルで AviUtl2 と違う絵になる

    ``ミラー表示`` は線では絵が変わらなかった（差は圧縮の揺れの 0.02） スペクトラムでは
    棒を上下の真ん中に置く（:func:`~sashimono.engine.audio_shapes.spectrum_cells`）
    """
    spectrum = entry.number("スペクトラム表示") != 0.0
    track = _tracks_of(entry, points, log)
    # 再生範囲の 2 つ目の値は、素材をどこまで読むか 始めと同じ値（10,10）の見本は
    # AviUtl2 で何も描かれなかった 読まずに素材の続きを描くと、無いはずの波形が出る
    position = parse_motion(entry.params.get("再生位置"))
    end = -1
    if position is not None and position.method == "再生範囲" and len(position.values) >= 2:
        end = max(0, round(position.values[-1] * 1000.0))
    return GeneratedSource(
        kind="shape",
        params={
            "shape": "waveform",
            "audio_end_ms": end,
            "width": track("横幅", 800.0),
            "height": track("高さ", 400.0),
            "wave_volume": track("音量", 100.0),
            "wave_spectrum": spectrum,
            "wave_mirror": entry.number("ミラー表示") != 0.0,
            # 解像度とスペースは素の値のまま渡す（スペースは升の幅に対する %）
            # 横 16 升・スペース 4 で、幅 50 の升の境目に 2 画素のすき間だった
            "wave_columns": track("横解像度", 0.0),
            "wave_rows": track("縦解像度", 0.0),
            "wave_gap_x": track("横スペース", 0.0),
            "wave_gap_y": track("縦スペース", 0.0),
            "audio_path": path,
            "color": _color(entry.value("波形の色", default="ffffff")),
        },
    )


#: 色として読むパラメータ ``ffffff`` の形で入っている **AviUtl の効果名で引く**
_COLOR_PARAMS: dict[str, dict[str, str]] = {
    "ライト": {"色": "color"},
    "平行光源(カメラ制御)": {"色": "color"},
    "並行光源(カメラ制御)": {"色": "color"},
    "スポット光源(カメラ制御)": {"色": "color"},
    "点光源(カメラ制御)": {"色": "color"},
    "環境光(カメラ制御)": {"色": "color"},
    "縁取り": {"縁色": "color", "色": "color"},
    "枠線": {"枠色": "color"},
    "グラデーション": {"開始色": "start_color", "終了色": "end_color"},
    "影": {"影色": "color", "色": "color"},
    "シャドー": {"影色": "color", "色": "color"},
    "ドロップシャドウ": {"影色": "color"},
    "クロマキー": {"色": "key_color"},
    "カラーキー": {"基準色": "key_color"},
    "単色化": {"色": "color"},
    "エッジ抽出": {"色": "color"},
    "発光": {"光色": "tint"},
    "グロー": {"光色": "tint"},
    "拡散光": {"光色": "tint"},
    "凸エッジ": {"光色": "color"},
    "閃光": {"光色": "light_color"},
    "グラデーションマップ": {"暗部色": "dark_color", "明部色": "light_color"},
    "特定色域変換": {"変換前の色": "key_color", "変換後の色": "to_color"},
}

#: AviUtl2 の ``合成モード`` 番号ではなく表示名で入っている
_BLEND_NAMES: dict[str, str] = {
    "通常": "normal",
    "加算": "add",
    "減算": "subtract",
    "乗算": "multiply",
    "スクリーン": "screen",
    "オーバーレイ": "overlay",
    "比較(明)": "lighten",
    "比較(暗)": "darken",
}

#: 読み込んだ効果に必ず入れる値 **AviUtl の効果名で引く**
#:
#: 効き方そのものが AviUtl2 と違う効果は、効果に「AviUtl2 と同じ効き方」の欄を足してあり、
#: 読み込んだ物だけがそれを選ぶ（本人の決定 2026-12-19） 既定は前からの効き方なので、
#: 手で置いた効果と前の版の作品の見た目は変わらない
_FIXED_PARAMS: dict[str, dict[str, ParamValue]] = {
    "グロー": {"manner": "aviutl_glow"},
    "発光": {"manner": "aviutl_light"},
    "色ずれ": {"manner": "aviutl"},
    "ノイズ": {"manner": "aviutl"},
}

#: AviUtl2 のグローの 形状 の名前（本体の文字列から拾い、1 つずつ描かせて確かめた #597）
#: 一覧に無い名前（``逆光``）は AviUtl2 が既定の クロス(4本) で描いた
_GLOW_SHAPE_NAMES = {
    "通常": "normal",
    "クロス(4本)": "cross4",
    "クロス(6本)": "cross6",
    "クロス(8本)": "cross8",
    "クロス(10本)": "cross10",
    "クロス(12本)": "cross12",
    "ライン": "line",
}

#: 選択肢として読むパラメータ ``元の名前 -> (こちらの名前, 表示名の対応)``
_SELECT_PARAMS: dict[str, dict[str, tuple[str, dict[str, str]]]] = {
    # 名前は AviUtl2 v2.1.6a の本体（aviutl2.exe）の文字列 3 つとも描かせて確かめた（#594）
    "インターレース解除": {
        "解除方法": ("field", {"奇数": "odd", "偶数": "even", "二重化": "double"})
    },
    # 形状 の名前は AviUtl2 に描かせて、円と違う形になった物だけ（八角形 は円のまま描かれた）
    "レンズブラー": {
        "形状": (
            "shape",
            {
                "円": "circle",
                "四角形": "square",
                "六角形": "hexagon",
                "五角形": "pentagon",
                "三角形": "triangle",
                "星型": "star",
            },
        )
    },
    "グロー": {"形状": ("shape", _GLOW_SHAPE_NAMES)},
    # ノイズ の種類と合成モード 本体の文字列にある名前を 1 つずつ描かせた（#598）
    "ノイズ": {
        "ノイズの種類": (
            "noise_type",
            {f"Type{number}": f"type{number}" for number in range(1, 7)},
        ),
        "合成モード": ("blend", {"アルファ値と乗算": "alpha", "明るさと乗算": "brightness"}),
    },
    # 色ずれの種類 本体の文字列にある 6 つを 1 つずつ描かせた（#602） 赤緑 は赤を角度の向きへ、
    # 緑を逆へずらす A と B は不透明な白では同じ絵で、半透明の縁の色の持ち方が違う
    "色ずれ": {
        "色ずれの種類": (
            "pair",
            {
                "赤緑A": "rg_a",
                "赤青A": "rb_a",
                "緑青A": "gb_a",
                "赤緑B": "rg_b",
                "赤青B": "rb_b",
                "緑青B": "gb_b",
            },
        )
    },
    # 選択肢の文字列は本体の中の物（向き方の違いは AviUtl2 に 4 つ描かせて確かめた #592）
    "カメラ制御オプション": {
        "オブジェクトの向き": (
            "facing",
            {
                "標準": "standard",
                "カメラの方を向く(横方向のみ)": "yaw",
                "カメラの方を向く(縦横方向のみ)": "upright",
                "カメラの方を向く": "face",
            },
        )
    },
    "グラデーション": {
        "形状": ("shape", {"線形": "linear", "円形": "radial"}),
        # 配布物は加算や乗算で重ねる使い方が多い 通常のままだと見た目が別物になる
        "合成モード": ("blend", _BLEND_NAMES),
    },
    # AviUtl2 は ``マスクの種類`` と書く（AviUtl1 は ``種類``） 円 は AviUtl2 に描かせて確かめた
    # （#460 の 5 回目 f5mk） ほかの名前（四角形 など）はまだ描かせていないので写さずに数える
    "マスク": {
        "種類": ("shape", {"矩形": "rect", "円": "ellipse", "楕円": "ellipse"}),
        "マスクの種類": ("shape", {"円": "ellipse"}),
    },
    # 画像合成の 合成モード 名前は AviUtl2 v2.1.6a の一覧から読み、1 つずつ描かせた
    "画像合成": {
        "合成モード": (
            "blend",
            {
                "前方から合成": "front",
                "後方から合成": "back",
                "色情報を上書き": "overwrite",
                "輝度をアルファ値として上書き": "luma_alpha",
                "輝度をアルファ値として乗算": "luma_multiply",
            },
        )
    },
    "ミラー": {
        "ミラーの方向": ("side", {"下側": "bottom", "上側": "top", "左側": "left", "右側": "right"})
    },
    "ディスプレイスメントマップ": {
        "マップの種類": (
            "map_kind",
            {"円": "circle", "四角": "rect", "横": "horizontal", "縦": "vertical"},
        )
    },
    "ルミナンスキー": {
        # 暗い部分を透過 ＝ 明るい所が残る こちらの旗は「暗いところを残す」
        "モード": ("invert", {"暗い部分を透過": "", "明るい部分を透過": "1"}),
    },
}


#: 登場・退場の効果と、こちらのエフェクト種別
#:
#: AviUtl は ``フェード`` ``ワイプ`` だけ「イン」「アウト」を**秒**で持ち、
#: ほかは ``時間`` 1 つで登場だけに掛かる こちらは登場と退場を旗で選び、
#: 時間は 1 つしか持てないので、食い違うときは記録に残す
_APPEARANCE: dict[str, str] = {
    "フェード": "inout_fade",
    "ワイプ": "inout_wipe",
    "画面外から登場": "inout_move",
    "拡大縮小して登場": "inout_zoom",
    "広がって登場": "inout_zoom",
    "起き上がって登場": "inout_getup",
    "弾んで登場": "inout_jump",
    "何処からともなく登場": "inout_blur",
    "ランダム方向から登場": "inout_random_direction",
    "ランダム間隔で落ちながら登場": "inout_fall",
    "点滅して登場": "inout_blink",
}

#: ``ワイプの種類`` の対応 付属の絵は式で作ってある（[[互換性の穴]]）
_WIPE_PATTERNS: dict[str, str] = {
    "ワイプ(横)": "horizontal",
    "ワイプ(縦)": "vertical",
    "ワイプ(円)": "circle",
    "ワイプ(四角)": "square",
    "ワイプ(時計回り)": "clockwise",
}

#: ``画面外から登場`` の角度と向き AviUtl の角度は画面で時計回り
#: （Y が下向き正なので 90 度は下）
_MOVE_DIRECTIONS: dict[int, str] = {0: "right", 90: "bottom", 180: "left", 270: "top"}


def _appearance(
    entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport
) -> Effect | None:
    """登場・退場の効果をエフェクトへ"""
    kind = _APPEARANCE[entry.name]
    definition = registry.get(kind)
    if definition is None:  # pragma: no cover - 対応表の種別は必ずある
        return None

    params = definition.default_params()
    if entry.name in ("フェード", "ワイプ"):
        enter = entry.number("イン")
        leave = entry.number("アウト")
        if enter > 0.0 and leave > 0.0 and enter != leave:
            # こちらは時間を 1 つしか持てない 長い方に合わせる
            log.note_missing(f"{entry.name}の登場と退場で違う時間")
        seconds = max(enter, leave)
    else:
        enter = leave = 0.0
        seconds = entry.number("時間")
        enter = seconds
    params["effect_in"] = enter > 0.0
    params["effect_out"] = leave > 0.0
    if entry.name in ("フェード", "ワイプ") or not _put_raw(
        definition, params, "effect_time", entry, "時間", points, log
    ):
        _put(definition, params, "effect_time", seconds)

    # 加減速の旗は、両端を滑らかにするイージング（時間制御のプリセットと同じ考え方）
    if entry.number("加減速") != 0.0:
        params["easing"] = "sine"
        params["easing_mode"] = "inout"

    _appearance_extras(entry, definition, params, points, log)
    return Effect(kind=kind, params=params)


def _appearance_extras(
    entry: ExoEntry,
    definition: EffectDefinition,
    params: dict[str, ParamValue],
    points: tuple[int, ...],
    log: CompatibilityReport,
) -> None:
    """効果ごとの追加の項目 写せないものはここで記録に残す"""
    if entry.name == "ワイプ":
        shape = entry.params.get("ワイプの種類", "").strip()
        pattern = _WIPE_PATTERNS.get(shape)
        if pattern is None:
            # 付属の 5 枚以外の絵は作れない フェードで代わりにする
            log.note_missing(f"ワイプの種類: {shape}")
            pattern = "fade"
        params["pattern"] = pattern
        _put_raw(definition, params, "tolerance", entry, "ぼかし", points, log)
        params["reverse_in"] = entry.number("反転(イン)") != 0.0
        params["reverse_out"] = entry.number("反転(アウト)") != 0.0
        return

    if entry.name == "画面外から登場":
        angle = round(entry.number("角度")) % 360
        direction = _MOVE_DIRECTIONS.get(angle)
        if direction is None:
            # 向きは上下左右の 4 つしか持てない 近い方へ丸める
            # 角度は 1 周でつながっているので、差は 0 度をまたぐ側も見る
            # （まっすぐ引き算すると 359 度が右ではなく上になる）
            log.note_missing(f"画面外から登場の角度: {entry.number('角度')}")
            direction = _MOVE_DIRECTIONS[min(_MOVE_DIRECTIONS, key=lambda key: _turn(key, angle))]
        params["direction"] = direction
        if entry.number("数", 1.0) != 1.0:
            log.note_missing("画面外から登場の数（何回も出入りする）")
        if entry.number("ランダム方向") != 0.0:
            log.note_missing("画面外から登場のランダム方向")
        return

    if entry.name == "ランダム方向から登場":
        # 回転 は飛んでくるあいだに回る周の数 ライト は明るさの足し算
        # AviUtl2 に描かせると、ライト 30 のとき途中の明るさが 238 → 190 と落ちた
        _put_raw(definition, params, "spin", entry, "回転", points, log)
        _put_raw(definition, params, "light", entry, "ライト", points, log)
        return

    if entry.name == "ランダム間隔で落ちながら登場":
        # 距離 は落ち始めの高さ 間隔 は落ち始めが遅れる幅（秒）
        # 遅れ 0・距離 200・加減速なしの見本で、真っ直ぐ落ちて濃くなった
        _put_raw(definition, params, "distance_", entry, "距離", points, log)
        _put_raw(definition, params, "interval", entry, "間隔", points, log)
        return

    if entry.name == "点滅して登場":
        # 点滅間隔 はフレーム数 一定にする を外すと区切りごとに長さが揺れる
        _put_raw(definition, params, "interval", entry, "点滅間隔", points, log)
        params["even"] = entry.number("点滅間隔を一定にする") != 0.0
        return

    if entry.name == "拡大縮小して登場":
        _put_raw(definition, params, "zoom", entry, "拡大率", points, log)
        return

    if entry.name == "広がって登場":
        # 隠れたときに片方の軸だけ 0 になる 縦方向の旗で軸が入れ替わる
        vertical = entry.number("縦方向") != 0.0
        _put(definition, params, "zoom", 100.0)
        _put(definition, params, "zoom_x", 100.0 if vertical else 0.0)
        _put(definition, params, "zoom_y", 0.0 if vertical else 100.0)
        return

    if entry.name == "起き上がって登場":
        # 奥へ寝かせて、勢い で行き過ぎて揺れる AviUtl2 の動き（#606） 時間の曲線も自前で持つ
        # 書かれていなければ AviUtl2 の既定（勢い 2）で動く 0 にすると揺れが消える
        params["manner"] = "aviutl"
        if not _put_raw(definition, params, "force", entry, "勢い", points, log):
            _put(definition, params, "force", 2.0)
        return

    if entry.name == "弾んで登場":
        _put_raw(definition, params, "height", entry, "高さ", points, log)
        count = entry.number("回数")
        if count > 0.0:
            # 1 回の長さ ＝ 全体の時間 ÷ 回数
            _put(definition, params, "period", entry.number("時間") / count)
        return

    if entry.name == "何処からともなく登場":
        # フレームごとにばらばらの帯が出る AviUtl2 の動き（#606） ぼかし は帯に沿うぶれの長さ
        params["manner"] = "aviutl"
        _put_raw(definition, params, "radius", entry, "ぼかし", points, log)
        # 位置 が書かれていなければ AviUtl2 の既定（1.5）でずれる
        if not _put_raw(definition, params, "spread", entry, "位置", points, log):
            _put(definition, params, "spread", 1.5)
        return


def _put(
    definition: EffectDefinition, params: dict[str, ParamValue], name: str, value: float
) -> None:
    """項目へ 1 つの数を入れる 仕様が無ければ何もしない

    こちらで計算した数（回数から出した 1 回の長さなど）を入れるときに使う
    ファイルの値をそのまま入れるときは :func:`_put_raw` を使う 動きが落ちるため
    """
    spec = definition.spec(name)
    if spec is not None:
        params[spec.name] = spec.coerce(value)


def _put_fixed(
    definition: EffectDefinition, params: dict[str, ParamValue], name: str, value: ParamValue
) -> None:
    """選択肢やチェックの項目へ決まった値を入れる 仕様が無ければ何もしない"""
    spec = definition.spec(name)
    if spec is not None:
        params[spec.name] = spec.coerce(value)


def _put_raw(
    definition: EffectDefinition,
    params: dict[str, ParamValue],
    name: str,
    entry: ExoEntry,
    source: str,
    points: tuple[int, ...],
    log: CompatibilityReport,
    convert: Callable[[float], float] | None = None,
) -> bool:
    """ファイルの項目をそのまま写す 動きが付いていればキーフレームも残す

    返り値は写せたか（項目がファイルに無ければ ``False``）
    """
    spec = definition.spec(name)
    raw = entry.params.get(source)
    if spec is None or raw is None:
        return False
    group, axis, members = _axis_group(entry.params, source, _FILTER_AXES.get(entry.name, ()))
    params[spec.name] = spec.coerce(
        _spec_value(
            spec,
            raw,
            points,
            log,
            f"{entry.name}の{source}",
            convert=convert,
            group=group,
            axis=axis,
            angular=_angular(entry, source),
            labels=tuple(f"{entry.name}の{member}" for member in members),
        )
    )
    return True


#: スクリプトの ``obj.effect`` で頼まれたときの、#600 #604 より前の写し方
#: スクリプトは描くたびに写すので、写し方を変えると保存済みの作品の見た目まで変わる
#: スクリプトの道には読み込み元が届かないので、前の写し方のままにして今の見た目を残す
#: （今の見た目を残すのは本人の決定 2026-12-19）
_LEGACY_PARAMS: dict[str, dict[str, _Param]] = {
    # #597 #598 #602 より前の写し方 しきい値は割合へ直さず、広がりは標準の 範囲 へ入れる
    # 効き方も標準のまま（:data:`_FIXED_PARAMS` を入れない） 配布のスクリプトの obj.effect だけ
    # AviUtl2 の効き方にすると、0.2.9 までに保存した作品のスクリプトのグローやノイズの見た目が
    # 変わる（統合の宿題 #643 と #644 #645 の写し方をそろえた 保存済みの作品の見た目を変えない側）
    # 本体の台本（#593）は前から AviUtl2 の効き方で測ったので、そのまま（``fixed_manner``）
    "発光": {
        "強さ": _Param("intensity"),
        "しきい値": _Param("threshold"),
        "範囲": _Param("radius"),
    },
    "グロー": {
        "強さ": _Param("intensity"),
        "しきい値": _Param("threshold"),
        "拡散": _Param("radius"),
    },
    "ノイズ": {"強さ": _Param("strength")},
    "エッジ抽出": {"強さ": _Param("strength"), "しきい値": _Param("radius")},
    "リール回転": {"回転数": _Param("rotation")},
    "砕け散る": {
        "開始時間": _Param("start"),
        "再生速度": _Param("speed"),
        "破片サイズ": _Param("size"),
        "速度": _Param("fly"),
        "重力": _Param("fall"),
        "時間差": _Param("delay"),
        "距離影響": _Param("impact"),
    },
    "粒子化": {
        "開始時間": _Param("preroll"),
        "起点X": _Param("emitter_x"),
        # 放つ位置の Y は YMM4 に合わせて下が正のまま持つ（表示名にも書いてある）
        "起点Y": _Param("emitter_y"),
        "粒子速度": _Param("speed"),
        "角度": _Param("emit_angle"),
        "ゆらぎ": _Param("turbulence"),
    },
    "振動": {
        "X": _Param("range_x"),
        "Y": _Param("range_y"),
        "Z": _Param("range_z"),
        "周期": _Param("interval"),
    },
    "震える": {"振幅": _Param("range_x", also="range_y"), "間隔": _Param("interval")},
    "点滅": {"速さ": _Param("interval"), "点滅割合": _Param("opacity")},
    # #599 #601 #603 より前の写し方 光の強さ・輝度範囲・拡大率・回転は写さず、渦巻 は度のまま
    "レンズブラー": {"範囲": _Param("radius"), "サイズ固定": _Param("fixed_size")},
    "カラーキー": {"色差範囲": _Param("tolerance"), "境界補正": _Param("feather")},
    "極座標変換": {"中心幅": _Param("core"), "渦巻": _Param("twist")},
    # #594 より前の写し方 輝度を 0〜4096 から百分率へ直さない
    "ルミナンスキー": {"基準輝度": _Param("threshold"), "輝度範囲": _Param("smoothness")},
    # 前は残像へ写し、間隔 と 分解能 は写していなかった
    "モーションブラー": {},
}

#: 前の写し方での写し先が今と違うフィルタ
_LEGACY_FILTERS: dict[str, str] = {"粒子化": "particles", "モーションブラー": "after_image"}


def _filter(
    entry: ExoEntry,
    points: tuple[int, ...],
    log: CompatibilityReport,
    *,
    names: dict[str, _Param] | None = None,
    aviutl_manner: bool = True,
    fixed_manner: bool | None = None,
) -> Effect | None:
    """フィルタをエフェクトへ

    ``names`` は項目の対応を差し替えるとき（:func:`script_filter_effects`）
    ``aviutl_manner`` を外すと、AviUtl2 と同じ効き方を選ばず #600 #604 より前の写し方にする
    （:data:`_LEGACY_PARAMS`）
    ``fixed_manner`` はグロー・発光・ノイズ・色ずれ（:data:`_FIXED_PARAMS`）だけを AviUtl2 の
    効き方で写すか 省けば ``aviutl_manner`` と同じ 本体の台本は前からこの 4 つを
    AviUtl2 の効き方で描いた
    """
    if fixed_manner is None:
        fixed_manner = aviutl_manner
    if entry.name == "音量フェード" and _measured(entry):
        # 行を抜いて書き出させると、両端で 0.5 秒ずつ掛かった（``none_clip_fade``）
        entry = replace(entry, params={**_SCRIPT_DEFAULTS[entry.name], **entry.params})
    if entry.name == "アニメーション効果":
        return _animation(entry, points, log)
    if "@" in entry.name:
        # AviUtl2 のエイリアスはスクリプトを ``表示名@ファイル名`` で書く
        return _script_filter(entry, points, log)
    if entry.name in _APPEARANCE:
        return _appearance(entry, points, log)

    if entry.name in _ZOOM_FILTERS:
        return _zoom_filter(entry, points, log)
    if entry.name in DEFORM_FILTERS:
        return deform_effect(entry, points, log)
    if entry.name == SCRIPT_CONTROL:
        return script_control_effect(entry)

    if entry.name in _DEFORMS:
        return _deform(entry, log)

    kind = _FILTERS.get(entry.name)
    if kind is None:
        log.note_missing(f"フィルタ: {entry.name}")
        return None
    if not aviutl_manner:
        kind = _LEGACY_FILTERS.get(entry.name, kind)

    definition = registry.get(kind)
    if definition is None:  # pragma: no cover - 対応表の種別は必ずある
        return None

    params = definition.default_params()
    manner = _AVIUTL_MANNER.get(entry.name)
    if manner is not None and aviutl_manner:
        params[MANNER] = manner
    for name, fixed in (_FIXED_PARAMS.get(entry.name, {}) if fixed_manner else {}).items():
        _put_fixed(definition, params, name, fixed)
    if entry.name == "扇クリッピング":
        # 形は扇で固定 中心を通る角度の範囲だけを残す
        params["shape"] = "fan"
    if entry.name == "振り子":
        # 元の角度を挟んで振れる（片側だけに振れるのではない）
        params["centering"] = True
    if entry.name in ("立方体(カメラ制御)", "球体(カメラ制御)"):
        # 拡大率がサイズにも掛かる効き方（AviUtl2 で拡大率 50 の立方体が 1/4 になった）
        params["manner"] = "aviutl"
    enabled = True
    if aviutl_manner and entry.name == "カラーキー" and not entry.params.get("基準色", "").strip():
        # 基準色を選んでいないカラーキーは何も抜かない（AviUtl2 で 3 色の升が全部残った）
        # 色を読めないまま白で抜くと白い所が消えるので、効果は置いて切っておく
        # スクリプトの obj.effect は前の写し方のまま（有効で既定の色を抜く 今の見た目を残す）
        enabled = False
    if entry.name == "クリッピング":
        # 中心の位置を変更 は切った後に続ける変形で写す（:func:`_clip_recentre`）
        handled_extra: tuple[str, ...] = ("中心の位置を変更",)
    else:
        handled_extra = ()
    legacy = not (fixed_manner if entry.name in _FIXED_PARAMS else aviutl_manner)
    if names is None and legacy:
        names = _LEGACY_PARAMS.get(entry.name)
    if names is None:
        names = _PARAMS.get(entry.name, {})
    colours = _COLOR_PARAMS.get(entry.name, {})
    choices = _SELECT_PARAMS.get(entry.name, {})
    handled: set[str] = set(_IGNORED.get(entry.name, ())) | set(handled_extra)
    handled |= {
        key
        for key, same in _SAME_CHOICES.get(entry.name, {}).items()
        if entry.params.get(key, "").strip() in same
    }
    for source_name, value in entry.params.items():
        target = names.get(source_name)
        if target is not None:
            handled.add(source_name)
            group, axis, members = _axis_group(
                entry.params, source_name, _FILTER_AXES.get(entry.name, ())
            )
            for field in (target.name, target.also):
                spec = definition.spec(field) if field is not None else None
                if spec is not None:
                    params[spec.name] = spec.coerce(
                        _spec_value(
                            spec,
                            value,
                            points,
                            log,
                            f"{entry.name}の{source_name}",
                            convert=target.convert,
                            group=group,
                            axis=axis,
                            angular=_angular(entry, source_name),
                            labels=tuple(f"{entry.name}の{member}" for member in members),
                        )
                    )
            continue

        colour_target = colours.get(source_name)
        if colour_target is not None:
            handled.add(source_name)
            spec = definition.spec(colour_target)
            if spec is not None:
                params[spec.name] = spec.coerce(_color(value))
            if colour_target == "tint" and fixed_manner and entry.name in _FIXED_PARAMS:
                # 光色 が空なら元の色のまま光る 色を書いたときだけ光を塗り替える（AviUtl2 の
                # 効き方で描くグローと発光だけ 拡散光 は前からの写し方のまま）
                _put_fixed(definition, params, "tinted", bool(value.strip()))
            continue

        choice = choices.get(source_name)
        if choice is not None:
            target_name, table = choice
            chosen = table.get(value.strip())
            if chosen is None:
                # 表に無い選択肢 既定値のままになるので、写せたことにしない
                continue
            handled.add(source_name)
            spec = definition.spec(target_name)
            if spec is not None:
                params[spec.name] = spec.coerce(chosen)

    fade_out = params.get("fade_out")
    if (
        entry.name == "音量フェード"
        and _measured(entry)
        and isinstance(fade_out, AnimatedValue)
        and _ever_positive(fade_out)
    ):
        # アウト は最後のフレームの頭で 0 になる（:mod:`sashimono.effects.audio`）
        # 消さないフェードはどちらの効き方でも同じ音なので、前の版で開けるよう標準のまま
        params[MANNER] = AVIUTL
    if entry.name == "縁取り" and _border_blur(entry, params):
        handled.add("ぼかし")
    _check_images(entry, definition, params, handled, log)
    _note_dropped(entry, handled, log)
    return Effect(kind=kind, params=params, enabled=enabled)


def _border_blur(entry: ExoEntry, params: dict[str, ParamValue]) -> bool:
    """縁取りの ぼかし を写す 動かない値だけ 写せたら真

    ぼかし は縁の太さに対する割合（%）で、縁の外の端は動かさずに内側へなだらかにする
    AviUtl2 に白い四角 300 へ サイズ 10 を描かせると、ぼかし 0 は外の端 1 画素で落ち、
    5 で端の画素が 46、20 で 3・40・156 と 3 画素かけて落ちた（#192） こちらの縁のぼかしは
    太さの前後へ等しく広がるので、広がる幅だけ太さを細めて外の端をそろえる
    """
    blur_text = entry.params.get("ぼかし", "")
    size_text = entry.params.get("サイズ", "")
    try:
        blur = float(blur_text)
        size = float(size_text)
    except ValueError:
        return False
    if not (math.isfinite(blur) and math.isfinite(size)) or blur <= 0.0 or size <= 0.0:
        return blur == 0.0
    soft = size * min(blur, 100.0) / 100.0
    params["width"] = AnimatedValue(max(size - soft, 0.0))
    params["blur"] = AnimatedValue(soft)
    return True


#: ``obj.effect`` からだけ使う項目の読み方 今は無い（エイリアスと同じ表を引く）
#:
#: 色調補正 は前はここで Sashimono の色調補正（足す量と倍率）へ別に写していた AviUtl2 に
#: 描かせて測ると、エイリアスもスクリプトも同じ 100 が元のままの式で、エイリアスの表を
#: 同じ写し先（``color_correct``）へ直したので分けておく理由が無くなった（#188）
_SCRIPT_PARAMS: dict[str, dict[str, _Param]] = {}

#: ``obj.effect`` で渡さなかった項目の AviUtl2 の既定（設定のダイアログの書き方の文字）
#:
#: ``obj.effect`` は渡さなかった項目をそのフィルタの初期値で掛ける エイリアスは全部の項目を
#: 書くので読み込みでは要らないが、スクリプトは渡した項目しか書かない 埋めないと、こちらの
#: 効果の既定で掛かる（``反転`` の 上下反転 だけを渡すと、こちらの既定の 左右 真 で左右にも
#: 裏返っていた） 値は AviUtl2 v2.1.6a に全部のフィルタを 1 つずつ置かせて保存させた .aup2
#: （``tools/aup2_probes.py`` の ``saved.aup2``）が書いた初期値 載せるのは、こちらの効果の
#: 既定と読み方が違う項目だけ（その項目を足すか除くかで写した効果が変わる物）
#: 書くのは AviUtl2 の書き方の値 前の写し方で写すときは :data:`_LEGACY_DEFAULTS` で差し替える
_SCRIPT_DEFAULTS: dict[str, dict[str, str]] = {
    "ぼかし": {"範囲": "5"},
    "エッジ抽出": {"強さ": "100.0"},
    "カラーキー": {"色差範囲": "400", "基準色": ""},
    "グラデーション": {"角度": "0.00", "終了色": ""},
    "グロー": {"強さ": "40.00", "しきい値": "80.0"},
    "シャープ": {"強さ": "50.0"},
    "ドロップシャドウ": {"X": "-40", "Y": "24", "濃さ": "40.0", "拡散": "10"},
    "ノイズ": {"強さ": "100.0"},
    "マスク": {"サイズ": "100"},
    "モザイク": {"サイズ": "12"},
    "ラスター": {"高さ": "100"},
    "ランダム配置": {"数": "50", "範囲": "800.0"},
    "ルミナンスキー": {"基準輝度": "2048", "輝度範囲": "512"},
    "レンズブラー": {"範囲": "5"},
    "万華鏡": {"繰り返し回数": "2"},
    "凸エッジ": {"幅": "4", "高さ": "1.00", "角度": "45.00"},
    "単色化": {"輝度を保持する": "1"},
    "反復移動": {"速さ": "20.0", "距離": "100.0"},
    "反転": {"左右反転": "0"},
    "境界ぼかし": {"範囲": "5"},
    "弾む": {"速さ": "20.0", "高さ": "150.0"},
    "扇クリッピング": {"範囲角": "90.00", "ぼかし": "1"},
    "拡散光": {"強さ": "50.0", "拡散": "12"},
    "振り子": {"速さ": "2.0"},
    "振動": {"周期": "1"},
    "斜めクリッピング": {"ぼかし": "1"},
    "方向ブラー": {"範囲": "20", "角度": "50.00"},
    "枠線": {"サイズ": "10"},
    "波紋": {"幅": "30.0", "高さ": "15.0", "速度": "150.0"},
    "点滅": {"点滅割合": "50.0"},
    "特定色域変換": {"色相範囲": "16", "彩度範囲": "96", "変換前の色": ""},
    "画像ループ": {"横回数": "1", "縦回数": "1"},
    "発光": {"拡散": "250", "しきい値": "80.0"},
    "砕け散る": {"再生速度": "1.00"},
    "粒子化": {"角度": "0.0", "粒子速度": "1.00", "ゆらぎ": "100"},
    "縁取り": {"サイズ": "5", "ぼかし": "5"},
    "色ずれ": {"ずれ幅": "5.0", "角度": "90.00"},
    "震える": {"振幅": "5.0"},
    "音量フェード": {"イン": "0.50", "アウト": "0.50"},
}

#: 前の写し方（:data:`_LEGACY_PARAMS`）で写すときに :data:`_SCRIPT_DEFAULTS` を差し替える値
#: ``None`` は埋めない 前の写し方はその単位で書く 砕け散る と 粒子化 の速さは倍率（1.00 で等速）
#: だが、前の写し方は値をそのまま % の欄へ入れるので 100 と書く 1.00 のままだと、渡さなかった
#: だけで 1% の速さになり、破片も粒子もほとんど動かない カラーキー と ルミナンスキー の範囲と
#: 輝度は 0〜4096 で、前の写し方の百分率では書けない（色差範囲 400 を % へ入れると上限に張り付き、
#: 絵が全部抜ける）
#: 単色化 の 輝度を保持する は、前からある台本では前の省略値（切）のまま 入れると保存済みの作品が
#: 台本を変えずに淡い色へ変わる 本体の台本は AviUtl2 の省略値で写す（#593 の決め
#: :data:`_SCRIPT_FILTER_DEFAULTS`） 作品の欄の Lua は AviUtl2 の写し方なので入る
_LEGACY_DEFAULTS: dict[str, dict[str, str | None]] = {
    "単色化": {"輝度を保持する": None},
    "砕け散る": {"再生速度": "100"},
    "粒子化": {"粒子速度": "100"},
    "カラーキー": {"色差範囲": None, "基準色": None},
    "ルミナンスキー": {"基準輝度": None, "輝度範囲": None},
}


def _script_defaults(name: str, *, aviutl_manner: bool) -> dict[str, str]:
    """``obj.effect`` で渡さなかった項目を埋める値 写し方の単位で返す"""
    defaults: dict[str, str | None] = dict(_SCRIPT_DEFAULTS.get(name, {}))
    if not aviutl_manner:
        defaults |= _LEGACY_DEFAULTS.get(name, {})
    return {key: text for key, text in defaults.items() if text is not None}


#: ``obj.effect`` で色を渡すときの項目名 ダイアログの名前（``色``）ではなくこれで渡す
_SCRIPT_COLOR = "color"


def script_filter_kind(name: str) -> str | None:
    """``obj.effect`` の名前を写す先のエフェクト種別 写せなければ ``None``"""
    return _FILTERS.get(name)


def _hides_fill(earlier: Effect, later: Effect) -> bool:
    """後の 単色化 が前の 単色化 を覆い隠すか（どちらも強さ 100 で輝度を保持する AviUtl2 の物）"""
    return _full_fill(earlier) and _full_fill(later)


def _full_fill(effect: Effect) -> bool:
    """強さ 100 で輝度を保持する、AviUtl2 の効き方の 単色化 か 強さが動く物は違う"""
    if effect.kind != "fill" or effect.params.get("manner") != "aviutl":
        return False
    keep = effect.params.get("keep_luma")
    value = effect.params.get("amount")
    if isinstance(value, AnimatedValue):
        if value.is_animated:
            return False
        amount = float(value.static)
    elif isinstance(value, (int, float)):
        amount = float(value)
    else:
        return False
    return keep is True and amount >= 100.0


def script_filter_effects(
    name: str,
    values: dict[str, float | str],
    *,
    report: CompatibilityReport | None = None,
    aviutl_manner: bool = False,
    builtin: bool = False,
) -> tuple[Effect, ...]:
    """``obj.effect(名前, 項目, 値, …)`` をエフェクトにする 写せなければ空

    エイリアスの読み込み（:func:`_filter`）と同じ対応表を引く 項目名はどちらも設定の
    ダイアログの名前で、表を 2 つ持つと片方だけ直して食い違う 色だけは ``color`` と
    いう名前の数（0xRRGGBB）で来るので、そのフィルタの色の項目へ移す

    クリッピング の 中心の位置を変更 は、読み込みと同じく切った後の平行移動を続けて返す
    （:func:`_clip_recentre`） 返さないと、先に効果を積んでから切るスクリプトで、
    残りを真ん中へ戻す動きだけが落ちる

    ``aviutl_manner`` は作品の欄の Lua が頼んだか 欄の Lua だけ読み込みと同じ AviUtl2 の
    効き方（:data:`_AVIUTL_MANNER`）と単位で写す 配布のスクリプトは前の写し方のまま
    （:data:`_LEGACY_PARAMS` 変えると 0.2.9 までに保存した作品の見た目が変わる 欄の Lua は
    まだ保存された作品が無い）
    ``builtin`` は AviUtl2 本体の台本が頼んだか 本体の台本だけ AviUtl2 と同じ効き方と、
    渡さなかった項目の AviUtl2 の省略値（:data:`_SCRIPT_FILTER_DEFAULTS`）で写す 前からある
    台本は前の写し方のまま（変えると保存済みの作品の見た目が変わる）
    """
    if name not in _FILTERS:
        return ()
    log = report if report is not None else global_report
    colours = _COLOR_PARAMS.get(name, {})
    params: dict[str, str] = {}
    for key, value in values.items():
        if (key == _SCRIPT_COLOR and colours) or (key in colours and not isinstance(value, str)):
            # 色の欄の名前（``縁色``）でも数（0xRRGGBB）で渡せる AviUtl2 の スクリプト制御 で
            # ``obj.effect("縁取り","縁色",0xff0000)`` が赤い縁になった（#594） 数を 16 進の
            # 文字にしないと、10 進の数字を色として読んで別の色になる
            field = key if key != _SCRIPT_COLOR else next(iter(colours))
            if isinstance(value, int | float):
                if not math.isfinite(value):
                    # int() が例外を出してフレームの描画ごと止まる 色の欄は既定のまま
                    log.note_missing(f"{name}の color（数ではない）")
                    continue
                params[field] = f"{int(value) & 0xFFFFFF:06x}"
            else:
                params[field] = str(value)
            continue
        params[key] = _number_text(value)
    if builtin:
        # 本体の台本の省略値を先に入れる 後の埋める値（前の写し方の省略値）で塞がれないように
        for key, value in _SCRIPT_FILTER_DEFAULTS.get(name, {}).items():
            params.setdefault(key, value)
    # 写す先がもう決まっている項目は埋めない 別名（発光の 範囲 と 拡散 はどちらも spread）を
    # 渡したのに既定の 拡散 を足すと、後から読んだ既定が渡した値を上書きする
    # 埋めるのは欄の Lua と本体の台本だけ 配布のスクリプトは前の版と同じく埋めず、効果の側の
    # 既定のまま（埋めると、保存済みの作品の obj.effect("ぼかし") の範囲が 8 から 5 に、
    # モザイクの大きさが 16 から 12 に変わる PR #649 の 43 回目のレビュー）
    given = {field for key in params for field in _script_targets(name, key)}
    if aviutl_manner or builtin:
        for key, text in _script_defaults(name, aviutl_manner=aviutl_manner).items():
            if key not in params and not (_script_targets(name, key) & given):
                params[key] = text
    if name == "クリッピング":
        # 読み込みの _clip_recentre は 4 辺が揃っている前提（エイリアスは全部書く）
        # スクリプトは渡した辺しか書かないので、渡さなかった辺は切らない
        for side in ("上", "下", "左", "右"):
            params.setdefault(side, "0")
    entry = ExoEntry(name=name, params=params)
    # 配布のスクリプトの道には読み込み元が届かない 保存済みの作品の見た目を変えないよう
    # 前の写し方にする
    effect = _filter(
        entry,
        (),
        log,
        names=_SCRIPT_PARAMS.get(name),
        aviutl_manner=aviutl_manner,
        fixed_manner=aviutl_manner or builtin,
    )
    if effect is None:
        return ()
    manner = _BUILTIN_SCRIPT_MANNERS.get(name)
    if builtin and manner is not None:
        # 本体の台本だけ AviUtl2 と同じ効き方にする ほかの効果の効き方（#600 #604）は本体の台本でも
        # 前の写し方のまま（本体の台本の測り #593 は単色化だけを合わせた）
        effect = replace(effect, params={**effect.params, MANNER: manner})
    if name == "クリッピング":
        recentred = _clip_recentre(entry, (), log)
        if recentred is not None:
            return (effect, recentred)
    return (effect,)


def _script_targets(name: str, key: str) -> frozenset[str]:
    """フィルタ ``name`` の項目 ``key`` を写す先のエフェクトの項目名 写さない項目は空"""
    target = _PARAMS.get(name, {}).get(key)
    if target is not None:
        return frozenset(field for field in (target.name, target.also) if field is not None)
    colour = _COLOR_PARAMS.get(name, {}).get(key)
    if colour is not None:
        return frozenset({colour})
    choice = _SELECT_PARAMS.get(name, {}).get(key)
    if choice is not None:
        return frozenset({choice[0]})
    return frozenset()


#: 本体の台本の ``obj.effect`` で選ぶ AviUtl2 と同じ効き方 効果の名前 → 効き方
_BUILTIN_SCRIPT_MANNERS: dict[str, str] = {"単色化": AVIUTL}

#: ``obj.effect`` で渡さなかった項目の AviUtl2 の既定 こちらの既定と違う物だけ
#: AviUtl2 v2.1.6a に既定のまま保存させた .aup2（``tools/aup2_probes.py save``）から読んだ
#: 当てるのは本体の台本だけ 前からある台本は前の省略値（切）のまま
#: 単色化 は 輝度を保持する が入りで、本体の 図形で隠す(シーンチェンジ) は色だけを渡して
#: 白い図形を淡い色にする こちらの既定（切）のままだと濃い原色になった（#593）
_SCRIPT_FILTER_DEFAULTS: dict[str, dict[str, str]] = {
    "単色化": {"輝度を保持する": "1"},
}


def _number_text(value: float | str) -> str:
    """数をエイリアスの書き方の文字へ 整数は小数点を付けない

    ``1.0`` のまま渡すと、チェックの項目が真と読まれない（``1`` だけを真とする）
    """
    if isinstance(value, str):
        return value
    number = float(value)
    if number.is_integer():
        return str(int(number))
    text = repr(number)
    if "e" in text or "E" in text:
        # ``5e-15`` は値の読み方（:func:`parse_motion`）が数として読めず、既定の値へ落ちる
        # 本体の 発光(シーンチェンジ) は頭のコマで強さに 50*t^4 のような小さな数を渡す（#593）
        # 小数で書き直す 桁は倍精度の有効桁が収まる分だけ取る
        text = f"{number:.20f}".rstrip("0").rstrip(".") or "0"
        if text in ("-0", ""):
            text = "0"
    return text


def _check_images(
    entry: ExoEntry,
    definition: EffectDefinition,
    params: dict[str, ParamValue],
    handled: set[str],
    log: CompatibilityReport,
) -> None:
    """画像として読むパス（画像合成の 画像、縁取りの パターン画像）を確かめる

    中身は開かない（開くのは描くとき） 在るかどうかと拡張子だけを見る
    エイリアスは作った人の機械のパスをそのまま持っているので、別の機械では
    見つからないことが多い 描くときは画像なしで描くので、黙っていると
    模様の消えた絵が出たことに気付けない

    ``ループ再生`` は動画を繰り返すかどうか 静止画か画像なしなら絵は変わらないので
    写せたことにする 動画は先頭のコマしか使わないので、そのときは項目ごと記録に残る
    """
    movie = False
    images = False
    for spec in definition.parameters:
        if not (isinstance(spec, FileSpec) and spec.texture):
            continue
        images = True
        path = params.get(spec.name)
        if not isinstance(path, str) or not path:
            continue
        if Path(path).suffix.lower() not in IMAGE_SUFFIXES:
            movie = True
            log.note_missing(f"{entry.name}の画像が静止画でない（先頭のコマだけ使う）")
        if not Path(path).is_file():
            log.note_missing(f"{entry.name}の画像が見つからない")
    # 画像を読まないエフェクトでは写せたことにしない（ほかのフィルタの同じ名前の
    # 項目が、写していないのに記録から消える）
    if images and not movie:
        handled.add("ループ再生")


#: 値ではなく並びの区切りに使われる項目 写せなくても困らない
_STRUCTURAL = ("Group", "詳細設定")


def _is_off(value: str) -> bool:
    """その項目が「使っていない」状態か

    空か、値が全部 0 なら、写さなくても見た目は変わらない
    手元の配布物では ``縁取り`` の ``ぼかし`` が 26 本とも 0 で、これを記録に
    出していたせいで、本当に埋めるべき穴が埋もれていた

    **動きが付いていれば 0 でも使っている** ``0,0,回転,4|360`` や
    ``0`` から始まる参照式は、時間が進むと 0 ではなくなる
    移動方法の名前だけでは見ない（``0,0,直線移動,0`` は名前が付いていても動かない）
    加速と減速の旗も同じで、値が動かなければ見た目は変わらない
    """
    text = value.strip()
    if not text:
        return True
    motion = parse_motion(text)
    if motion is None or motion.varies:
        return False
    return all(number == 0.0 for number in motion.values)


def _note_dropped(entry: ExoEntry, handled: set[str], log: CompatibilityReport) -> None:
    """対応表に無い項目のうち、**使われているもの**を記録する

    効果そのものを写せても、項目を落としていれば見た目は変わる（``震える`` の
    ``角度`` など） 黙って捨てると、写せたつもりのまま違う絵が出る

    **選ぶ項目は 0 でも記録する** AviUtl1 世代は選択肢を名前ではなく番号で書くので、
    ``ミラーの方向=0`` のような値が「使っていない」と見なされて消えていた
    番号がどの選択肢かは実物で確かめていないため、既定値のまま黙って進むと
    向きの違う絵が出たことに気付けない
    """
    choices = _SELECT_PARAMS.get(entry.name, {})
    for source_name, value in entry.params.items():
        if source_name in handled:
            continue
        if source_name.startswith(_STRUCTURAL) or source_name.endswith(".hide"):
            continue
        if source_name not in choices and _is_off(value):
            # 0 のままの 回転 でも、組の相手が回っていれば動く 組の相手があるのは、値を 1 つに
            # 決める所のうちここだけ（ほかは 拡大率 の Z や 時間経過 のような 1 行の項目）
            group, axis, _ = _axis_group(
                entry.params, source_name, _FILTER_AXES.get(entry.name, ())
            )
            if not turned_by_partner(value, group, axis):
                continue
        log.note_missing(f"{entry.name}の項目: {source_name}")


def _script_filter(
    entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport
) -> Effect | None:
    """``表示名@ファイル名`` で書かれたスクリプトを繋ぐ

    AviUtl2 のエイリアスはアニメーション効果を専用の名前ではなく、この形で
    直接書く 手元にスクリプトが無ければ、何を要求されたかだけ残す
    """
    from sashimono.compat.aviutl.catalog import script_catalog

    label, _, _file = entry.name.partition("@")
    found = next((item for item in script_catalog().all() if item.label == label), None)
    if found is None:
        log.note_missing(f"スクリプト: {entry.name}")
        return None

    definition = registry.get(found.identifier)
    if definition is None:  # pragma: no cover - 登録済みのはず
        return None

    params = definition.default_params()
    for source_name, value in entry.params.items():
        spec = definition.spec(source_name)
        if spec is None:
            # 制御文字で名前を付けていないスクリプトは track0..3 で並ぶ
            spec = next((s for s in definition.parameters if s.label == source_name), None)
        if spec is not None:
            params[spec.name] = spec.coerce(
                _spec_value(spec, value, points, log, f"{entry.name}の{source_name}")
            )
    return Effect(kind=found.identifier, params=params)


def _animation(entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport) -> Effect | None:
    """アニメーション効果 スクリプトが手元にあれば繋ぐ

    AviUtl1 の書き方は配布されている ``.exa`` から読んだ

    .. code-block:: none

        name=内側シャドー@効果集σ     ← スクリプト名@ファイル名（``@効果集σ.anm`` の中の 1 本）
        track0=-40.00                 ← スライダー 4 本
        check0=0
        param=_1=0x000000;_2=[[]];_3=1;_0=nil;   ← ``--dialog`` の変数と値

    以前は ``name`` をスクリプトの表示名とそのまま比べ、値を ``param0`` から読んでいた
    どちらも実物には無い書き方で、配布物のアニメーション効果は 1 本も繋がらなかった
    """
    name = entry.params.get("name", "")
    if not name:
        # 組み込みのアニメーション効果（震える など）は ``type`` の番号で指す
        # 番号と効果の対応は実物で確かめていないので、番号のまま数える
        log.note_missing(f"アニメーション効果: 組み込みの番号 {entry.params.get('type', '')}")
        return None
    found = _find_script(name, "anm")
    if found is None:
        log.note_missing(f"アニメーション効果: {name}")
        return None
    return _script_values(found, entry, points, log)


def _script_values(
    found: ScriptEntry, entry: ExoEntry, points: tuple[int, ...], log: CompatibilityReport
) -> Effect | None:
    """AviUtl1 の書き方（track0..3・check0・param）の値を、見つけたスクリプトへ入れる

    アニメーション効果とカスタムオブジェクトは同じ書き方をする
    """
    definition = registry.get(found.identifier)
    if definition is None:  # pragma: no cover - 登録済みのはず
        return None

    params = definition.default_params()
    label = found.label
    for index in range(4):
        spec = definition.spec(f"track{index}")
        raw = entry.params.get(f"track{index}")
        if spec is not None and raw is not None:
            params[spec.name] = spec.coerce(
                _spec_value(spec, raw, points, log, f"{label}の track{index}")
            )
    check = definition.spec("check0")
    raw_check = entry.params.get("check0")
    if check is not None and raw_check is not None:
        params[check.name] = check.coerce(raw_check.strip() not in ("", "0"))
    _dialog_values(definition, params, entry.params.get("param", ""), points, log, label)
    _labelled_values(definition, params, entry, points, log, label)
    return Effect(kind=found.identifier, params=params)


def _labelled_values(
    definition: EffectDefinition,
    params: dict[str, ParamValue],
    entry: ExoEntry,
    points: tuple[int, ...],
    log: CompatibilityReport,
    label: str,
) -> None:
    """AviUtl2 の書き方（欄の表示名 ``明るさ=33.0``）の値を入れる

    AviUtl2 はスクリプトの欄を ``track0`` ではなく制御文字の表示名で保存する（#593 で本体の
    シーンチェンジ 10 本を v2.1.6a に保存させて確かめた） AviUtl1 の名前で読める物は上で
    入れてあり、表示名が ``track0`` などと重ならないので両方を見てよい
    """
    for spec in definition.parameters:
        raw = entry.params.get(spec.label)
        if raw is None or spec.label in _AVIUTL1_SCRIPT_KEYS:
            continue
        if isinstance(spec, CheckSpec):
            params[spec.name] = spec.coerce(raw.strip() not in ("", "0"))
        elif isinstance(spec, ColorSpec) and spec.optional and not raw.strip():
            # 空の色は「指定なし」 スクリプトは nil と比べて色を自分で決める（図形で隠す の
            # 色ごとに変わる図形） 白にすると全部が白い図形になる
            params[spec.name] = spec.default_value()
        else:
            params[spec.name] = spec.coerce(
                _spec_value(spec, raw, points, log, f"{label}の{spec.label}")
            )


#: AviUtl1 のスクリプトの値の行の名前 表示名として読まない
_AVIUTL1_SCRIPT_KEYS = frozenset(
    {"track0", "track1", "track2", "track3", "check0", "param", "name", "type", "調整"}
)


def _find_script(name: str, kind: str) -> ScriptEntry | None:
    """``スクリプト名@ファイル名`` を手元のスクリプトから探す

    ``@`` の後ろは 1 ファイルに何本も入れたスクリプトのファイル名（``@効果集σ.anm``
    の ``効果集σ``） ``@`` が無ければファイル 1 本で 1 つのスクリプト
    種類（``anm`` ``obj`` …）も合わせる PSDToolKit は ``多目的スライダー`` を
    ``@PSDToolKit.anm`` と ``@PSDToolKit.obj`` の両方に持っており、名前だけで
    選ぶと、効果として置いたものにカスタムオブジェクトの方が繋がる
    """
    from sashimono.compat.aviutl.catalog import script_catalog

    label, separator, owner = name.partition("@")
    candidates = script_catalog().of_kind(kind)
    if separator:
        return next(
            (
                item
                for item in candidates
                if item.label == label and item.path.stem in (f"@{owner}", owner)
            ),
            None,
        )
    # ``@`` が無ければ、ファイル名がそのまま表示名になる 1 本きりのスクリプト
    # 何本も入れるファイルは名前が ``@`` で始まる（配布物の 9 本はどれもそうで、
    # エイリアスはそれを ``表示名@ファイル名`` と書く） なので見るのはファイル名だけで、
    # 中に ``@表示名`` の行があるかどうかでは選ばない 以前は中の見出しが空のものに
    # 限っていたので、``ゆれ.anm`` の頭に ``@ゆれ`` と書いたスクリプトが見つからなかった
    # 見出しが表示名と同じもの、無ければ見出しの無いもの（ファイル全体で 1 本）を選ぶ
    # どちらも無ければ選ばない ``foo.anm`` に ``@bar`` ``@baz`` しか無いとき、先頭の
    # ``bar`` を走らせると、頼まれていない効果が黙って掛かる 見つからないと記録する方がよい
    singles = [item for item in candidates if item.path.stem == label]
    return (
        next((item for item in singles if item.name == label), None)
        or next((item for item in singles if not item.name), None)
        # AviUtl2 本体の ``script.*2`` の物は ``発光(シーンチェンジ)`` のように名前だけで
        # 書かれる（#593） ファイル名で引けないので見出しで引く 利用者の物より後に見る
        # 本体の物を利用者が差し替えた物も同じ名前で書かれるので、そちらも引く
        or next((item for item in candidates if item.by_name and item.name == label), None)
    )


def _dialog_values(
    definition: EffectDefinition,
    params: dict[str, ParamValue],
    raw: str,
    points: tuple[int, ...],
    log: CompatibilityReport,
    label: str,
) -> None:
    """``param=_1=0x000000;_2=[[]];_0=nil;`` を ``--dialog`` の設定欄へ

    値は Lua の書き方のまま入っている 文字は ``"円"`` か ``[[…]]``、色は ``0x…``
    ``nil`` は「値なし」で、スクリプトの既定のままにする（``TRACK,_0=nil`` は
    sigma のスクリプトがダイアログの終わりの印に置いている）
    """
    for chunk in split_dialog(raw):
        variable, separator, value = chunk.strip().partition("=")
        variable = variable.strip()
        value = value.strip()
        if not separator or not variable or value == "nil":
            continue
        spec = definition.spec(variable)
        if spec is None:
            log.note_missing(f"{label}のダイアログに無い変数: {variable}")
            continue
        text = lua_string(value)
        if isinstance(spec, CheckSpec):
            params[spec.name] = spec.coerce(text not in ("", "0"))
            continue
        params[spec.name] = spec.coerce(
            _spec_value(spec, text, points, log, f"{label}の {variable}")
        )


#: こちらの合成器が持っている方法 AviUtl の合成モードはすべて揃った
_SUPPORTED_BLENDS = frozenset(
    {"normal", "add", "subtract", "multiply", "screen", "overlay", "lighten", "darken"}
)


def _whole_number(raw: str) -> int:
    """整数を表す文字（``1`` ``1.0`` ``1e0``）なら番号 それ以外は -1

    数でない値や ``1.5`` を 0 や 1 と読むと、対応済みの合成に見えて記録から漏れる
    """
    try:
        value = float(raw)
    except ValueError:
        return -1
    if not math.isfinite(value) or not value.is_integer():
        return -1
    return int(value)


def _blend_of(entry: ExoEntry, log: CompatibilityReport) -> str:
    named = entry.params.get("合成モード")
    if named is not None:
        # 知らない名前を既定で「通常」にすると、下の判定で対応済みに見えて
        # 記録に残らない 未知の名前はそのまま渡して記録させる
        mode = _BLEND_NAMES.get(named.strip(), named.strip())
    else:
        raw = entry.params.get("blend", "0").strip()
        index = _whole_number(raw)
        # 表に無い番号（輝度・色差など）も記録に残るよう、番号のまま渡す
        mode = _BLEND_MODES[index] if 0 <= index < len(_BLEND_MODES) else f"番号 {raw}"

    # こちらに無い合成方法は通常扱いにする 似た別のもので代用すると、
    # 直したつもりの無い違いが出る
    if mode not in _SUPPORTED_BLENDS:
        log.note_missing(f"合成モード: {named or mode}")
        return "normal"
    return mode


def _align(index: int) -> str:
    return ("center", "left", "right")[index % 3] if 0 <= index < 9 else "center"


def _line_thickness(density: float) -> float:
    """集中線の ``濃さ`` を、線 1 本の太さ（間隔に対する %）へ

    濃さ 40 のとき 33%（実測の占有率 18% に当たる） そこから 2 乗で増やす
    線形にすると、濃さ 160 で埋まるはずの画面が半分しか埋まらない
    """
    return min((density / 40.0) ** 2 * 33.0, 400.0)


def _mapped(value: AnimatedValue, convert: Callable[[float], float]) -> AnimatedValue:
    """動く値の中身を、キーフレームごと作り直す

    1 つの項目が 2 つの値へ効くとき（集中線の ``濃さ`` は本数と太さの両方）に使う
    元の欄を 2 回読ませると、読めなかったときの記録が二重に残る
    """
    return AnimatedValue(
        static=convert(value.static),
        keyframes=tuple(
            replace(keyframe, value=convert(keyframe.value)) for keyframe in value.keyframes
        ),
    )


def _color(value: str) -> tuple[float, ...]:
    """``ffffff`` の形の色を 0..1 の組へ

    頭の飾りは ``removeprefix`` で 1 つずつ落とす ``lstrip`` は文字の集合として
    削るので、``000000``（黒）が空文字になって「読めない色」＝白へ落ちる
    黒は縁取りと影の既定色なので、配布物のほとんどが白く塗り潰される
    """
    parsed = _hex_color(value)
    return parsed if parsed is not None else (1.0, 1.0, 1.0, 1.0)


def _hex_color(value: str) -> tuple[float, ...] | None:
    """``ffffff`` の形の色を 0..1 の組へ 読めなければ ``None``

    読めないときにどの色へ倒すかは、呼ぶ側が決める（組み込みのフィルタは白、
    スクリプトの色欄はそのスクリプトが決めた既定の色）
    """
    text = value.strip().removeprefix("#")
    for prefix in ("0x", "0X"):
        text = text.removeprefix(prefix)
    try:
        number = int(text, 16)
    except ValueError:
        return None
    return (
        ((number >> 16) & 0xFF) / 255.0,
        ((number >> 8) & 0xFF) / 255.0,
        (number & 0xFF) / 255.0,
        1.0,
    )


def _as_number(value: str) -> float | None:
    """数として読む 読めなければ ``None``

    多角形の座標のように「読めない要素は落とす」場面があるので、0 では返さない
    """
    try:
        number = float(value)
    except ValueError:
        return None
    # NaN と無限大は数として扱わない 座標や大きさに入ると描画の側で落ちる
    return number if math.isfinite(number) else None


#: 0 秒 いちいち ``Fraction(0)`` と書かずに済ませる
ZERO = Fraction(0)


#: 再生の項目で「止まっている」と言い切れる移動方法 これ以外は中身を知らない
_STILL_PLAYBACK = frozenset({"", "移動無し", "再生範囲"})


def _playback_value(
    entry: ExoEntry, key: str, log: CompatibilityReport, label: str
) -> Motion | None:
    """再生の項目を読む 写せないものはここで記録に残す

    :class:`Clip` の切り出し位置と速度は 1 つの値しか持てない 動くもの・式・
    スクリプトの移動方法・知らない移動方法は先頭の値で止まるので、黙って落とさない
    """
    raw = entry.params.get(key)
    if raw is None:
        return None
    motion = parse_motion(raw)
    if motion is None:
        log.note_missing(f"AviUtl の数として読めない{label}")
        return None
    # 再生範囲の 2 つの値は素材の切り出しの始めと終わりで、動きではない
    varies = motion.varies if motion.method != "再生範囲" else bool(motion.flags)
    if varies or motion.method not in _STILL_PLAYBACK:
        log.note_missing(f"AviUtl の{label}（1 つの値しか持てない）")
    return motion


def _playback(
    entry: ExoEntry, rate: FrameRate, log: CompatibilityReport
) -> tuple[Fraction, Fraction]:
    """素材の切り出し位置（秒）と再生速度

    AviUtl2 は ``再生位置=0.967,6.151,再生範囲,0`` と**秒**で書く
    AviUtl1 は ``再生位置`` にフレーム番号（1 始まり）で書く（古い ``開始位置``
    という書き方も受ける） 世代 1 の実物は手元に無いので、そちらは確かめていない
    以前はどちらも読めておらず、素材が必ず頭から始まっていた

    :class:`Clip` の切り出し位置と速度は 1 つの値しか持てない 動く再生位置や
    変速は写せないので、記録に残してから先頭の値で止める
    """
    position = _playback_value(entry, "再生位置", log, "動く再生位置")
    if entry.generation >= 2:
        start = Fraction(position.first).limit_denominator(10_000) if position is not None else ZERO
    else:
        frames = position.first if position is not None else float(entry.integer("開始位置", 1))
        start = Fraction(frames - 1).limit_denominator(10_000) * rate.frame_duration

    speed_motion = _playback_value(entry, "再生速度", log, "変速")
    percent = speed_motion.first if speed_motion is not None else 100.0
    if percent <= 0.0:
        # 0 や負の速度は AviUtl では「止める」 こちらは速度に 0 を置けない
        log.note_missing(f"再生速度: {percent}")
        percent = 100.0
    speed = Fraction(percent / 100.0).limit_denominator(1_000)
    return max(ZERO, start), speed


def decode_text_param(value: str) -> str:
    """``.exo`` のテキスト欄を読む 外からも使えるように公開しておく"""
    return decode_utf16_hex(value)
