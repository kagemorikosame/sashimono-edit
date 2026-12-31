"""風景を描く生成物（雪・雨・雲・水面・フレア・レンズフレア・走査線）と周辺ボケ光量

AviUtl2 の本体にある同じ名前の物を .aup2 から読めるように足した（#595） 読み込み専用では
なく、追加のメニューからだれでも置ける生成物として持つ

生成物は画面と同じ大きさの透明な絵から始まり、描く所はシェーダ（GLSL）が受け持つ
粒の位置は升目ごとの乱数で決めるので、粒を 1 つずつ CPU で動かす計算が無い（Rust へ
移す重さがそもそも無い） 粒は升目の中に 1 つだけ置き、画素は周りの升目だけを見る
粒の数が増えても 1 画素の手間は層の数 × 9 升で変わらない

形と数の決め方は AviUtl2 v2.1.6a に描かせた絵の測りから取った（コードは見ていない）
乱数で決まる物は 1 粒ずつは合わせられないので、粒の数・明るさ・落ちる速さ・
筋の長さといった数で合わせる 測りの値は ``tools/aviutl_generator_probes.py`` が出す
"""

from __future__ import annotations

import functools
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace

from sashimono.core.i18n import tr_later
from sashimono.core.model import (
    AnimatedValue,
    Clip,
    Effect,
    EffectId,
    ParamValue,
)
from sashimono.effects.builtin import PRELUDE
from sashimono.effects.definition import ClockMoment, EffectDefinition, registry
from sashimono.effects.sources import SourceDefinition, source_registry
from sashimono.effects.spec import (
    GPU_FLOAT_LIMIT,
    CheckSpec,
    ColorSpec,
    ParameterSpec,
    SelectSpec,
    TrackSpec,
)

__all__ = [
    "CLOUDS",
    "FLARE",
    "LENS_FLARE",
    "RAIN",
    "SCANLINES",
    "SCENERY",
    "SNOW",
    "VIGNETTE",
    "WATER",
    "drawing_kind",
    "is_drawing",
    "is_scenery",
    "register_scenery",
    "with_scenery",
]

_log = logging.getLogger(__name__)

#: 周辺ボケ光量のエフェクトの種類 下の絵に掛けるのでフィルタのクリップに積む
VIGNETTE = "vignette"

#: 生成物を描くエフェクトの種類の頭 一覧（メニュー・AI に渡す一覧）には出さない
_DRAW_PREFIX = "scenery."

#: 風景の生成物の共通の部品 画素の位置は画面の画素で数える
#: 画質を落としたプレビューでも書き出しと同じ所へ同じ大きさで描くよう、合成の画素を
#: 画面の画素へ戻してから測る 戻さないと 1/2 画質で粒が半分の大きさ・半分の数に見える
_COMMON = """
vec2 scenery_point() { return (v_uv * u_size - 0.5 * u_size) / max(u_pixel_scale, 1e-4); }
vec2 scenery_half() { return 0.5 * u_size / max(u_pixel_scale, 1e-4); }
float scenery_rand(vec2 cell, float salt) {
    return hash(mod(cell, 4096.0) * vec2(0.7313, 1.1971) + vec2(salt * 17.13, salt * 3.71));
}
vec3 scenery_to_srgb(vec3 c) {
    c = clamp(c, 0.0, 1.0);
    return mix(c * 12.92, 1.055 * pow(c, vec3(1.0 / 2.4)) - 0.055, step(0.0031308, c));
}
vec3 scenery_to_linear(vec3 c) {
    c = clamp(c, 0.0, 1.0);
    return mix(c / 12.92, pow((c + 0.055) / 1.055, vec3(2.4)), step(0.04045, c));
}
// 時間で変わる向き（z）の番号 大きいまま乱数へ渡すと sin の桁が落ち、1000 で 12 通り、30000 では
// どこも 0 になって雲が消える 512 ごとに巻き戻し、巻き戻すたびに別の所の乱数を読む
// もっと短く巻き戻すと乱数は良くなるが、前からの雲の形が早く（256 なら 25 秒で）変わる
vec3 scenery_depth_key(vec3 cell) {
    float z = mod(cell.z, 4096.0);
    float block = floor(z / 512.0);
    return vec3(cell.xy + block * vec2(61.0, 97.0), z - block * 512.0);
}
// cell は動いて過ぎた升目の数（整数） 動いた分を p に足すと、長く描くほど p の桁が落ちる
float scenery_value_noise(vec3 p, vec3 cell) {
    vec3 i = floor(p);
    vec3 f = fract(p);
    f = f * f * (3.0 - 2.0 * f);
    i += cell;
    vec3 near = scenery_depth_key(i);
    vec3 far = scenery_depth_key(i + vec3(0.0, 0.0, 1.0));
    float n000 = scenery_rand(near.xy, near.z);
    float n100 = scenery_rand(near.xy + vec2(1.0, 0.0), near.z);
    float n010 = scenery_rand(near.xy + vec2(0.0, 1.0), near.z);
    float n110 = scenery_rand(near.xy + vec2(1.0, 1.0), near.z);
    float n001 = scenery_rand(far.xy, far.z);
    float n101 = scenery_rand(far.xy + vec2(1.0, 0.0), far.z);
    float n011 = scenery_rand(far.xy + vec2(0.0, 1.0), far.z);
    float n111 = scenery_rand(far.xy + vec2(1.0, 1.0), far.z);
    float a = mix(mix(n000, n100, f.x), mix(n010, n110, f.x), f.y);
    float b = mix(mix(n001, n101, f.x), mix(n011, n111, f.x), f.y);
    return mix(a, b, f.z);
}
// 細かさを重ねた揺らぎ 0..1 重ねる数が多いほど縁が細かく割れる
// 動きは段ごとに、過ぎた升目（drift_cell）と升目の中の位置（drift_part）で受け取る（_drift）
uniform vec4 drift_cell[8];
uniform vec4 drift_part[8];
float scenery_fbm(vec2 at, int octaves) {
    vec3 p = vec3(at, 0.0);
    float sum = 0.0;
    float weight = 0.5;
    float total = 0.0;
    for (int i = 0; i < 8; ++i) {
        if (i >= octaves) break;
        sum += scenery_value_noise(p + drift_part[i].xyz, drift_cell[i].xyz) * weight;
        total += weight;
        p = p * 2.03 + vec3(17.0, 31.0, 0.0);
        weight *= 0.5;
    }
    return total > 0.0 ? sum / total : 0.5;
}
// 毎フレーム変わる明るさの揺れ 点滅の強さが 0 なら 1
float scenery_blink(float amount) {
    // 乱数の元は丸めが 1 つ違うだけで別の値になる 頭の 1 分は前からの式のまま残し、点滅を変えない
    if (u_frame < 4096.0) {
        return 1.0 - clamp(amount, 0.0, 1.0) * hash(vec2(floor(u_frame) * 0.618, 7.0));
    }
    // 巡らせないと、長いクリップの後ろで乱数の元が粗くなる（10 時間でどのフレームも同じ明るさ）
    // 4096 フレームごとに別の列へ移るので、同じ並びは続けて繰り返さない
    float frame = mod(floor(u_frame), 262144.0);
    float block = floor(frame / 4096.0);
    return 1.0 - clamp(amount, 0.0, 1.0)
        * hash(vec2((frame - block * 4096.0) * 0.618, 7.0 + block));
}
"""


#: 升目の乱数（``scenery_rand``）が一巡りする升目の数 動きをここで巡らせれば、絵は跳ばない
_KEY_PERIOD = 4096

#: 波の細かさを 1 段上げる倍率（``scenery_fbm`` と同じ数）
_OCTAVE_STEP = 2.03


def _cells(moved: float, period: int = _KEY_PERIOD) -> tuple[float, float]:
    """``moved``（升目の数で測った動き）を、巡らせた整数の升目と、升目の中の位置へ分ける

    画素の座標へ動きを足すと、時間とともに単精度の桁が落ちて、隣り合う行が同じ値になる
    整数の升目は乱数の番号にだけ足し、座標には 1 升に満たない残りだけを足す
    """
    if not math.isfinite(moved):
        return 0.0, 0.0
    turned = math.fmod(moved, period)
    whole = math.floor(turned)
    return float(whole % period), turned - whole


def _drift(
    x: float, y: float, z: float, octaves: int = 8
) -> dict[str, Sequence[tuple[float, ...]]]:
    """``scenery_fbm`` の段ごとの動き 段ごとに升目が違うので、段ごとに乱数の周期で巡らせる

    1 段目だけを巡らせて 2.03 倍していくと、2 段目からは周期が合わず、折り返しで模様が跳ぶ
    """
    cells = []
    parts = []
    for octave in range(octaves):
        split = [_cells(value * _OCTAVE_STEP**octave) for value in (x, y, z)]
        cells.append((*(cell for cell, _ in split), 0.0))
        parts.append((*(part for _, part in split), 0.0))
    return {"drift_cell": cells, "drift_part": parts}


def _phase(angle: float) -> float:
    """角（ラジアン）を 1 周の中へ巡らせる"""
    return math.fmod(angle, math.tau) if math.isfinite(angle) else 0.0


def _shader(body: str) -> str:
    return PRELUDE + _COMMON + body


#: 効き方 前からの形と、AviUtl2 に描かせた絵へ合わせた形 番号をシェーダへ渡すので、足すときは後ろへ
#: 既定を前からの形にするのは、置いてある物の見た目を変えないため（読み込みだけが後ろを選ぶ）
_MANNERS: tuple[tuple[str, str], ...] = (
    ("native", tr_later("標準")),
    ("aviutl", tr_later("AviUtl2 と同じ")),
)

#: 粒と光輪の形 番号をシェーダ（``shape_edge``）へ渡すので、並びを変えない
_SHAPES: tuple[tuple[str, str], ...] = (
    ("circle", tr_later("円")),
    ("square", tr_later("四角形")),
    ("triangle", tr_later("三角形")),
    ("hexagon", tr_later("六角形")),
    ("star", tr_later("星型")),
)

#: 形の縁までの距離（内が負 画素） r は外接する円の半径（四角は一辺の半分） 頂点は上に向く
#: 三角形は 80 の大きさで幅 70・高さ 60 になる AviUtl2 の図形と同じ寸法
_SHAPE_EDGE = """
float regular_edge(vec2 p, float r, float sides) {
    float half_turn = PI / sides;
    float a = angle_of(p.x, p.y);
    a = abs(mod(a, 2.0 * half_turn) - half_turn);
    return length(p) * cos(a) - r * cos(half_turn);
}
float star_edge(vec2 p, float r) {
    // 五芒星 へこむ頂点の半径は外の 0.382 倍
    float a = abs(mod(angle_of(p.x, p.y) + PI * 0.2, PI * 0.4) - PI * 0.2);
    vec2 q = length(p) * vec2(sin(a), cos(a));
    vec2 tip = vec2(0.0, r);
    vec2 dent = 0.381966 * r * vec2(sin(PI * 0.2), cos(PI * 0.2));
    vec2 edge = normalize(dent - tip);
    return dot(q - tip, vec2(-edge.y, edge.x));
}
float shape_edge(int shape, vec2 p, float r) {
    if (shape == 1) return max(abs(p.x), abs(p.y)) - r;
    if (shape == 2) return regular_edge(p, r, 3.0);
    if (shape == 3) return regular_edge(p, r, 6.0);
    if (shape == 4) return star_edge(p, r);
    return length(p) - r;
}
// 縁を外へ soft だけぼかした形の、中心から一番遠い所 描く範囲を絞る所はどこもこれで見る
// 尖った形ほど、ぼかした先が遠くへ伸びる（星の先の半角は 18 度なので soft / sin(18 度)）
// r + soft で切ると、小さい星や三角の先がまっすぐ欠ける
float shape_reach(int shape, float r, float soft) {
    if (shape == 1) return 1.4143 * (r + soft);
    if (shape == 2) return r + 2.0 * soft;
    if (shape == 3) return r + 1.1548 * soft;
    if (shape == 4) return r + 3.2361 * soft;
    return r + soft;
}
vec2 turned_back(vec2 p, float degrees) {
    // 時計回りに degrees だけ回して描くための、元の座標への戻し
    float a = radians(degrees);
    return vec2(p.x * cos(a) - p.y * sin(a), p.x * sin(a) + p.y * cos(a));
}
"""


#: 落ちる粒の層の数 奥行きを層に分け、層ごとに大きさと速さをそろえる
#: 層を増やすと奥行きのつながりはなめらかになるが、1 画素の手間が層の数に比例して増える
_SNOW_LAYERS = 12

#: 1 画素から左右へ調べる升目の数の上限 粒は自分の升目から ゆらぎ幅 と半径の分はみ出すので、
#: はみ出す分だけ遠くの升目まで調べる（調べないと、升目の境目で粒が欠けたり消えたりする）
#: GLSL の繰り返しは数が決まっていないと書けないので上限を置く 実際に回るのは要る数だけ
#: 雪は項目の上限（個数 20000・ゆらぎ幅 100 で 1000 画素）でも 640x360 の画面まで届く
#: 上げすぎると、極端な値で 1 枚の描画が GPU の待ちの上限（Windows は 2 秒）を越えて落ちる
_REACH_LIMIT = 96

_SNOW = _shader(
    f"const int LAYERS = {_SNOW_LAYERS};\nconst int REACH_LIMIT = {_REACH_LIMIT};\n"
    + _SHAPE_EDGE
    + """
uniform float count;
uniform float sway_width;
uniform float depth;
uniform float size;
uniform int shape;
uniform float each_scale;
uniform float each_angle;
uniform vec4 color;
// 層ごとの動き（過ぎた升目 xy と升目の中の位置 zw）と、ゆらぎの位相（:func:`_snow_clock`）
uniform vec4 fallen[LAYERS];
uniform vec4 swayed;

// 形ごとの、粒の濃さの上限 三角と星は細い分だけ真ん中も薄い
// 三角がここに届くのは真ん中の狭い所だけ 星は真ん中まで縁のぼけが掛かり、どこも届かない（0.75）
float flake_most() { return shape == 4 ? 0.82 : shape == 2 ? 0.95 : 1.0; }
// 粒の濃さ 円の縁のぼけ（半径の 0.35 倍から 1 倍）と同じ幅で、ほかの形の縁もぼかす
// AviUtl2 の四角は横と縦に別々にぼかした形、三角と星は細い分だけ真ん中も薄かった（xsn_shape）
float flake(vec2 p, float r) {
    if (shape == 0) return 1.0 - smoothstep(0.35 * r, r, length(p));
    p = turned_back(p, each_angle);
    if (shape == 1) {
        return (1.0 - smoothstep(0.35 * r, r, abs(p.x)))
            * (1.0 - smoothstep(0.35 * r, r, abs(p.y)));
    }
    float soft = 0.325 * r;
    float body = 1.0 - smoothstep(-soft, soft, shape_edge(shape, p, 0.675 * r));
    return body * flake_most();
}

void main() {
    vec2 p = scenery_point();
    vec2 half_size = scenery_half();
    float per_layer = max(count, 0.0) / float(LAYERS);
    if (per_layer < 0.01 || size <= 0.0) { frag_color = vec4(0.0); return; }
    // 1 層の粒を画面へ均して置く升目の一辺 升目 1 つに粒 1 つなので、画面の粒の数が個数になる
    float cell = sqrt(4.0 * half_size.x * half_size.y / per_layer);
    float alpha = 0.0;
    for (int layer = 0; layer < LAYERS; ++layer) {
        float z = (float(layer) + 0.5) / float(LAYERS);
        // 奥ほど小さく遅い 奥行き 15 で、手前の粒の面積に対する平均の面積が 1/16 ほど（gsn01）
        float scale = 1.0 / (1.0 + max(depth, 0.0) * z);
        // 半径はサイズ 15 で 10 画素 奥行き 0 の画面の平均の明るさ（gsn05 の 24.9）に合わせた
        float radius = size * 0.67 * scale * max(each_scale, 0.0) * 0.01;
        // 粒は重なっても明るさの大きい方を取るので、この層の粒の一番濃い所に届いていれば先を
        // 調べても変わらない（奥の層ほど粒は小さく薄い） 粒の多い・大きく揺れる設定ほど早く
        // 届き、調べる升目の多さを打ち消す 1 で止めると、1 に届かない三角がいつも全部の層を回る
        // 下の r と peak をここへ移して使い回すと、GPU の丸めが変わって絵が 1/255 ずれる
        float thin = min(radius / 0.75, 1.0);
        if (alpha >= thin * thin * flake_most()) break;
        float sway = sway_width * 10.0 * scale;
        vec2 q = p + fallen[layer].zw * cell + vec2(float(layer) * 131.7, float(layer) * 71.3);
        vec2 base = floor(q / cell);
        // 粒の中心は自分の升目の中にあり、そこから左右へ sway、どの向きへも半径だけ広がる
        // 隣の升目より遠くは、その分の升目の数だけ調べる
        // 形の先は半径より遠くへ届く（flake の縁とぼかしの幅） 足りないと、升目の境で切れる
        float r_reach = max(radius, 0.75) * shape_reach(shape, 0.675, 0.325);
        int reach_y = min(int(floor(r_reach / cell)) + 1, REACH_LIMIT);
        int reach_x = min(int(floor((r_reach + abs(sway)) / cell)) + 1, REACH_LIMIT);
        for (int iy = 0; iy <= 2 * REACH_LIMIT; ++iy) {
            if (iy > 2 * reach_y) break;
            int dy = iy - reach_y;
            for (int ix = 0; ix <= 2 * REACH_LIMIT; ++ix) {
                if (ix > 2 * reach_x) break;
                int dx = ix - reach_x;
                vec2 c = base + vec2(float(dx), float(dy));
                float salt = float(layer) * 7.0;
                vec2 key = c + fallen[layer].xy;
                vec2 centre = (c + vec2(scenery_rand(key, salt + 1.0),
                    scenery_rand(key, salt + 2.0))) * cell;
                float phase = scenery_rand(key, salt + 3.0) * 6.2831853;
                centre.x += sin(swayed.x + phase) * sway;
                // 1 画素より小さい粒は面積の分だけ薄く描く 縮めて消すと奥の粒が見えなくなる
                float r = max(radius, 0.75);
                float peak = radius >= 0.75 ? 1.0 : (radius / 0.75) * (radius / 0.75);
                alpha = max(alpha, peak * flake(q - centre, r));
            }
        }
    }
    frag_color = vec4(color.rgb, alpha * color.a);
}
"""
)


def _snow_clock(
    numbers: Mapping[str, float], moment: ClockMoment
) -> dict[str, Sequence[tuple[float, ...]]]:
    """雪の層ごとの動きと、ゆらぎの位相 升目の大きさと層の倍率はシェーダと同じ式"""
    fallen = [(0.0, 0.0, 0.0, 0.0)] * _SNOW_LAYERS
    per_layer = max(numbers["count"], 0.0) / _SNOW_LAYERS
    if per_layer >= 0.01:
        cell = math.sqrt(moment.width * moment.height / per_layer)
        # AviUtl2 の方向 30 は縦から 23 度ほどの傾きで落ちた（gsn04） 角度そのままより浅い
        lean = math.atan(math.tan(math.radians(min(max(numbers["direction"], -89.0), 89.0))) * 0.73)
        for layer in range(_SNOW_LAYERS):
            scale = 1.0 / (1.0 + max(numbers["depth"], 0.0) * (layer + 0.5) / _SNOW_LAYERS)
            # 速度 8 で手前の粒が 1 秒に 900 画素落ちた（60fps で 1 フレーム 15 画素 gsn05）
            moved = numbers["speed"] * 112.5 * scale * moment.time / cell
            x, across = _cells(-math.sin(lean) * moved)
            y, down = _cells(math.cos(lean) * moved)
            fallen[layer] = (x, y, across, down)
    swayed = _phase(moment.time * numbers["sway_speed"] * 1.5)
    return {"fallen": fallen, "swayed": [(swayed, 0.0, 0.0, 0.0)]}


_RAIN_LAYERS = 10

#: 雨の項目の上限 項目の範囲（:data:`RAIN`）とシェーダの収め方で同じ数を使う
_RAIN_COUNT_MAX = 20000.0
_RAIN_SPEED_MAX = 100.0
_RAIN_LENGTH_MAX = 100.0
_RAIN_DEPTH_MAX = 100.0
#: 粒 1 つずつの大きさの範囲（%） 雨は筋の長さで調べる升目の数が決まるので、上限が要る
_EACH_MIN = 1.0
_EACH_MAX = 1000.0

#: 雨の筋を傾きで分ける組の数の上限 組ごとに、組の真ん中の傾きへ回した座標で升目を切る
#: 組の数を増やすと 1 組の傾きの幅が狭まり、粒の減った組の升目は横に広がるので、筋が升目から
#: 横へはみ出す分が組の数の 2 乗で減る 項目の上限（速さ 100・長さ 100）の筋まで届く数にする
_RAIN_BUCKETS = 4096

#: 拡散の上限（180 度）で 1 本の筋が真ん中から振れる角の幅（ラジアン） 組の数はこの幅で決める
#: 今の拡散で決めると、拡散を動かしたときに組の数が変わり、升目と乱数が入れ替わって筋が跳ぶ
_RAIN_DEV_CAP = math.radians(180.0) * 0.175

#: 1 回の描画で 1 画素が調べる升目の列の数 越える分は描画を分けて重ねる（:func:`rain_passes`）
#: 1 回で調べすぎると、1 枚が GPU の待ちの上限（Windows は 2 秒）を越えて落ちる
_RAIN_COLUMNS = 1024

#: 描画を分ける回数の上限 越える雨は升目を広げて収める（:func:`rain_cell_scale`）
#: 項目の上限の雨（速さ 100・長さ 100・個数 20000・拡散 180）は 1920x1080 で 200 回、192x108 で
#: 7000 回 小さい絵の 1 回は軽いので、192x108 の 7000 回でも 1 枚数秒で描ける
#: 上限を置くのは、2x2 のような絵では 3500 万回になり、書き出しが終わらないため
_RAIN_PASS_CEILING = 16384

#: 雪と雨の、粒 1 つずつの大きさの項目
EACH_SCALE = "each_scale"

#: 風景の描き方に渡す画面の大きさ（プロジェクトの画素） 描画を分ける回数を決めるのに使う
SCREEN_WIDTH = "_screen_width"
SCREEN_HEIGHT = "_screen_height"

#: 雨の組の数を決める拡散 クリップで描くフレームの拡散の一番大きい値（:func:`with_scenery`）
#: 補間の行き過ぎでキーの外へ出た値も入る キーの値だけで決めると、行き過ぎた所で組の数が変わる
#: 動く拡散の今の値で決めると、組の数が変わって升目と乱数が入れ替わり、筋が跳ぶ
#: 一番大きい値で決めれば、拡散 0 の雨まで 180 度の組の数で描く重さも負わない
SPREAD_PEAK = "spread_peak"

#: プレビューで雨を軽く描くときの拡散の上限（度） 書き出しでは入れない（180 で狭めない）
SPREAD_LIMIT = "spread_limit"
_SPREAD_LIMIT_SPEC = TrackSpec(SPREAD_LIMIT, tr_later("拡散"), 0, 180, 180, pixels=False)

#: プレビューで描く回数の上限を描き方へ運ぶ欄（シェーダの欄には無い）
PASS_LIMIT = "_pass_limit"

#: プレビューで雨を軽く描くときの描く回数の上限（設定 ``light_rain_preview``）
#: 越える雨は拡散を狭めて収める 1 回は 1920x1080 で 40ms ほどなので、2 回で 1 枚 0.1 秒に収まる
PREVIEW_RAIN_PASSES = 2
_SPREAD_PEAK_SPEC = TrackSpec(SPREAD_PEAK, tr_later("拡散"), 0, 180, 180, pixels=False)

#: 雨の升目を広げる面積の倍率（:func:`rain_cell_scale` が入れる） 描く回数が上限を越える雨だけ
#: 1 より大きい クリップの間は変えない
CELL_SCALE = "cell_scale"

#: AviUtl2 と同じ効き方の光に掛ける、クリップの不透明度（:func:`with_scenery` が移す）
#: 芯・筋・輪で薄くなり方が違うので、描いた絵にまとめて掛けられない
LIGHT_OPACITY = "light_opacity"
_LIGHT_OPACITY_SPEC = TrackSpec(LIGHT_OPACITY, tr_later("不透明度"), 0, 1, 1, pixels=False)
_CELL_SCALE_SPEC = TrackSpec(CELL_SCALE, tr_later("升目"), 1, 1e12, 1, pixels=False)

_RAIN = _shader(
    f"const int LAYERS = {_RAIN_LAYERS};\n"
    f"const float DEV_CAP = {_RAIN_DEV_CAP!r};\n"
    f"const int COLUMNS = {_RAIN_COLUMNS};\n"
    f"const float COUNT_MAX = {_RAIN_COUNT_MAX!r};\n"
    f"const float SPEED_MAX = {_RAIN_SPEED_MAX!r};\n"
    f"const float LENGTH_MAX = {_RAIN_LENGTH_MAX!r};\n"
    f"const float DEPTH_MAX = {_RAIN_DEPTH_MAX!r};\n"
    f"const float EACH_MIN = {_EACH_MIN!r};\n"
    f"const float EACH_MAX = {_EACH_MAX!r};\n"
    + """
uniform float count;
uniform float speed;
uniform float direction;
uniform float spread;
uniform float depth;
uniform float streak_length;
uniform float spread_limit;
uniform float each_scale;
uniform float each_angle;
uniform vec4 color;
// 層ごとの升目（幅・高さ・組の数・縦に巡る升目の数）と、動き（過ぎた升目 xy と升目の中の
// 位置 zw） どちらも CPU で決める（:func:`_rain_clock`） 動きは升目の数で測るので、両方で
// 別々に升目を決めると、丸めで組の数が食い違ったときに落ちる速さが変わる
uniform vec4 rain_cells[LAYERS];
uniform vec4 rain_moved[LAYERS];

// 項目の範囲へ収めた値（:func:`_tidy` と同じ） 描く回数の見積もりは範囲の中の値で数えるので、
// 範囲の外の値をそのまま使うと、見積もりより多い列を調べることになり筋が欠ける
float rain_count;
float rain_speed;
float rain_length;
float rain_depth;
float rain_each;

// 角度 a だけ戻した座標（a の向きがまっすぐ下になる）
vec2 rain_turn(vec2 v, float a) {
    float c = cos(a);
    float s = sin(a);
    return vec2(v.x * c + v.y * s, -v.x * s + v.y * c);
}

// 1 層の形 升目と、1 画素が横に調べる升目の数（:func:`rain_passes` と同じ式）
struct RainLayer {
    float scale;
    float reach;
    float width;
    int buckets;
    vec2 cell;
    int need;
};

RainLayer rain_layer(int layer, float dev) {
    RainLayer l;
    float z = (float(layer) + 0.5) / float(LAYERS);
    l.scale = 1.0 / (1.0 + rain_depth * z);
    // 速度 4 で奥行き 0 の筋が 1 フレーム 112 画素動いた（60fps grn05）
    float velocity = rain_speed * 1680.0 * l.scale;
    // 長さ 4 の筋は 1 フレームに動く距離の 2.2 倍（grn05 の縦の筋の長さ 246 画素）
    l.reach = max(rain_length * 0.55 * velocity / 60.0, 2.0 * l.scale + 1.0) * rain_each;
    l.width = (0.8 + 1.2 * l.scale) * rain_each;
    l.cell = rain_cells[layer].xy;
    l.buckets = int(rain_cells[layer].z + 0.5);
    float across = l.reach * sin(dev / float(l.buckets)) + l.width + 1.0;
    l.need = int(floor(across / l.cell.x)) + 1;
    return l;
}

void main() {
    // 前の描画までに重ねた分 1 回目は自分の絵（透明）を読まない
    float alpha = u_pass == 0 ? 0.0 : texture(u_texture, v_uv).a;
    vec2 p = scenery_point();
    vec2 half_size = scenery_half();
    rain_count = clamp(count, 0.0, COUNT_MAX);
    rain_speed = clamp(speed, 0.0, SPEED_MAX);
    rain_length = clamp(streak_length, 0.0, LENGTH_MAX);
    rain_depth = clamp(depth, 0.0, DEPTH_MAX);
    rain_each = clamp(each_scale, EACH_MIN, EACH_MAX) * 0.01;
    float turn = radians(each_angle);
    float per_layer = rain_count / float(LAYERS);
    if (per_layer < 0.01) { frag_color = vec4(color.rgb, alpha); return; }
    // AviUtl2 の方向 40 は縦から 16 度ほどの傾きの筋になった（grn01）
    float lean = atan(tan(radians(clamp(direction, -89.0, 89.0))) * 0.35);
    // 拡散は 1 本ずつの傾きを lean の周りに一様に散らす（片側の幅 dev）
    // プレビューで軽く描くときは、拡散を spread_limit で止める（書き出しは 180 で止めない）
    float limit = min(abs(spread_limit), 180.0);
    float wanted = min(min(abs(spread), 180.0), limit);
    float dev = min(radians(wanted) * 0.175, DEV_CAP);
    // この描画が受け持つ升目の列（層・組・横の位置を通しで数えた番号）
    int first = u_pass * COLUMNS;
    int last = first + COLUMNS;
    int start = 0;
    float found = 0.0;
    for (int layer = 0; layer < LAYERS; ++layer) {
        RainLayer l = rain_layer(layer, dev);
        int span = 2 * l.need + 1;
        int columns = l.buckets * span;
        int lo = max(first, start);
        int hi = min(last, start + columns);
        start += columns;
        if (lo >= hi) continue;
        float band = 2.0 * dev / float(l.buckets);
        float rows = rain_cells[layer].w;
        vec2 passed = rain_moved[layer].xy;
        vec2 travel = rain_moved[layer].zw * l.cell;
        float bright = 0.35 * mix(0.55, 1.0, l.scale);
        float salt = float(layer) * 5.0 + 40.0;
        for (int i = 0; i < COLUMNS; ++i) {
            int column = lo - (start - columns) + i;
            if (lo + i >= hi) break;
            int b = column / span;
            int dx = column - b * span - l.need;
            // 組の真ん中の傾き 組が 1 つなら 0
            float centre = -dev + (float(b) + 0.5) * band;
            // 筋は組の真ん中の向きへ落ちる 組ごとに回した座標で、まっすぐ下へ動く
            vec2 q = rain_turn(p, lean + centre - turn) + travel;
            vec2 base = floor(q / l.cell);
            float bucket_salt = salt + float(b) * 0.37;
            for (int dy = -1; dy <= 1; ++dy) {
                vec2 c = base + vec2(float(dx), float(dy));
                vec2 key = vec2(c.x + passed.x, mod(c.y + passed.y, rows));
                vec2 head = (c + vec2(scenery_rand(key, bucket_salt + 1.0),
                    scenery_rand(key, bucket_salt + 2.0))) * l.cell;
                float tilt = (scenery_rand(key, bucket_salt + 3.0) - 0.5) * band;
                vec2 along = vec2(sin(tilt), -cos(tilt));
                vec2 tail = head - along * l.reach;
                vec2 offset = q - tail;
                float t = clamp(dot(offset, along) / l.reach, 0.0, 1.0);
                float d = length(offset - along * l.reach * t);
                float cover = 1.0 - smoothstep(0.5 * l.width, 0.5 * l.width + 1.0, d);
                // 筋は尾が薄く、頭の手前で一番明るい（grn05 の縦の明るさの山）
                float body = smoothstep(0.0, 0.8, t) * (1.0 - smoothstep(0.92, 1.0, t));
                found = max(found, cover * body * bright);
            }
        }
    }
    // 不透明度は色の不透明度を掛けてから重ねる 大きい方を取るので、掛ける順によらない
    frag_color = vec4(color.rgb, max(alpha, found * clamp(color.a, 0.0, 1.0)));
}
"""
)


#: 描く回数を決める数の並び（:func:`_rain_columns_of` の引数）
_RainNumbers = tuple[float, float, float, float, float, float, float, float, float, float]


def _tidy(number: float, spec: TrackSpec, *, sign_free: bool = False) -> float:
    """``number`` を、シェーダが受け取って使う値に整える（:meth:`TrackSpec.scaled_at` と、雨の
    シェーダの頭で範囲へ収める所）

    壊れた数と GPU の float に収まらない大きさは既定へ戻し、項目の範囲へ収める ファイルの値は
    変えない 収めないと、速さ 1e308 のような値で見積もりの途中が無限大や 0 割りになって止まる
    ``sign_free`` の項目（拡散）は向きを持たないので、絶対値で読む
    """
    if not math.isfinite(number) or abs(number) > GPU_FLOAT_LIMIT:
        number = spec.default
    if sign_free:
        number = abs(number)
    return min(max(number, spec.minimum), spec.maximum)


def _bound(low: float, high: float, spec: TrackSpec, lowest: bool, sign_free: bool) -> float:
    """``low`` から ``high`` まで動く値を :func:`_tidy` で整えたときの一番大きい（小さい）値"""
    if sign_free:
        magnitudes = (abs(low), abs(high))
        low, high = (0.0 if low <= 0.0 <= high else min(magnitudes)), max(magnitudes)
    candidates = []
    for number in (low, high):
        if math.isfinite(number) and abs(number) <= GPU_FLOAT_LIMIT:
            candidates.append(_tidy(number, spec))
        else:
            # 収まらない値は既定で描く 幅の中の収まる側の端も入れる
            candidates.append(_tidy(spec.default, spec))
            candidates.append(_tidy(math.copysign(GPU_FLOAT_LIMIT, number), spec))
    return min(candidates) if lowest else max(candidates)


@functools.lru_cache(maxsize=1024)
def _extreme(
    value: AnimatedValue, spec: TrackSpec, lowest: bool, sign_free: bool, span: tuple[int, int]
) -> float:
    """``span``（クリップの頭からのフレーム 両端を含む）で描く値のうち一番大きい（``lowest`` なら
    小さい）物 行き過ぎて戻る曲線の山や谷まで入る

    キーの値だけを見ると、行き過ぎの曲線（``back``）でキーの外へ出た値を見落とし、組の数が
    描くフレームと食い違う 幅は :meth:`AnimatedValue.bounds` が、``span`` に重なるキーの区間
    だけから式で出す（手間はキーの数に比例し、クリップの長さによらない）
    """
    if not value.keyframes:
        # キーの無い値は 1 つに決まる GPU へ渡す時と同じく既定へ戻してから収める
        # 幅として読むと、収まらない値で既定と上限の両方が候補に入り、描かない上限で見積もる
        return _tidy(value.static, spec, sign_free=sign_free)
    low, high = value.bounds(*span)
    return _bound(low, high, spec, lowest, sign_free)


def _rain_spec(name: str) -> TrackSpec:
    for spec in (*RAIN.parameters, _SPREAD_PEAK_SPEC, _SPREAD_LIMIT_SPEC, _CELL_SCALE_SPEC):
        if spec.name == name and isinstance(spec, TrackSpec):
            return spec
    raise KeyError(name)


def _read(
    params: Mapping[str, ParamValue | float],
    name: str,
    *,
    lowest: bool = False,
    sign_free: bool = False,
    span: tuple[int, int] | None = None,
) -> float:
    """雨の項目の値 描くフレームの値（:meth:`EffectDefinition.passes_for` がフレームで読んで
    渡す）ならそのまま整え、動く値なら ``span`` の中の一番大きい（小さい）値を読む

    ``span`` を渡さないときはキーの間を全部読む（フレームを知らない呼び出し）
    """
    spec = _rain_spec(name)
    value = params.get(name)
    if isinstance(value, AnimatedValue):
        if span is None:
            keys = value.keyframes
            span = (keys[0].frame, keys[-1].frame) if keys else (0, 0)
        return _extreme(value, spec, lowest, sign_free, span)
    if isinstance(value, int | float) and not isinstance(value, bool):
        return _tidy(float(value), spec, sign_free=sign_free)
    return _tidy(spec.default, spec, sign_free=sign_free)


def _screen(params: Mapping[str, ParamValue | float], name: str, default: int) -> int:
    value = params.get(name)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return default


@functools.lru_cache(maxsize=1024)
def _rain_columns_of(
    width: float,
    height: float,
    count: float,
    speed: float,
    length: float,
    depth: float,
    spread: float,
    peak: float,
    each: float,
    cell_scale: float,
) -> int:
    """雨を描くのに 1 画素が調べる升目の列の数 シェーダの ``rain_layer`` と同じ式

    値は :func:`_tidy` で整えた物を受ける どれも有限で、範囲の中に収まっている
    """
    per_layer = count / _RAIN_LAYERS
    if per_layer < 0.01:
        return 0
    total = 0
    for layer in _rain_layers(
        width, height, count, speed, length, depth, spread, peak, each, cell_scale
    ):
        # シェーダは +1 で数える 1 つ多く取るのは、float の丸めで境目の列が
        # 1 つ増えたときに受け持ちの無い列を作らないため
        need = math.floor(layer.across / layer.cell_w) + 2
        total += layer.buckets * (2 * need + 1)
    return total


@dataclass(frozen=True, slots=True)
class _RainLayer:
    """雨の 1 層 升目の形と、今の拡散で筋が横へはみ出す幅"""

    velocity: float
    reach: float
    buckets: int
    cell_w: float
    cell_h: float
    across: float


@functools.lru_cache(maxsize=1024)
def _rain_layers(
    width: float,
    height: float,
    count: float,
    speed: float,
    length: float,
    depth: float,
    spread: float,
    peak: float,
    each: float,
    cell_scale: float,
) -> tuple[_RainLayer, ...]:
    """雨の層ごとの組の数と升目 描く回数の見積もりと、シェーダへ渡す升目の両方がこれを使う"""
    per_layer = count / _RAIN_LAYERS
    if per_layer < 0.01:
        return ()
    dev = min(math.radians(spread) * 0.175, _RAIN_DEV_CAP)
    dev_peak = min(math.radians(max(peak, spread)) * 0.175, _RAIN_DEV_CAP)
    # 描く回数が上限を越える雨は升目を広げて描く（:func:`rain_cell_scale`）
    area = width * height / per_layer * max(cell_scale, 1.0)
    layers = []
    for layer in range(_RAIN_LAYERS):
        scale = 1.0 / (1.0 + depth * (layer + 0.5) / _RAIN_LAYERS)
        velocity = speed * 1680.0 * scale
        reach = max(length * 0.55 * velocity / 60.0, 2.0 * scale + 1.0) * each * 0.01
        line = (0.8 + 1.2 * scale) * each * 0.01
        # 組の数はクリップの中で一番大きい拡散で決める（拡散を動かしても升目と乱数が変わらない）
        # 調べる升目の数（組の数 x 横の升目の数）が一番少ない物を 2 の累乗から選ぶ
        best = math.inf
        buckets = 1
        k = 1
        while k <= _RAIN_BUCKETS:
            cell_w = area * k / max(math.sqrt(area * k), reach + 4.0)
            cost = k * (
                2.0 * (math.floor((reach * math.sin(dev_peak / k) + line + 1.0) / cell_w) + 1.0)
                + 1.0
            )
            if cost < best:
                best = cost
                buckets = k
            k *= 2
        cell_h = max(math.sqrt(area * buckets), reach + 4.0)
        layers.append(
            _RainLayer(
                velocity=velocity,
                reach=reach,
                buckets=buckets,
                cell_w=area * buckets / cell_h,
                cell_h=cell_h,
                across=reach * math.sin(dev / buckets) + line + 1.0,
            )
        )
    return tuple(layers)


def _rain_clock(
    numbers: Mapping[str, float], moment: ClockMoment
) -> dict[str, Sequence[tuple[float, ...]]]:
    """雨の層ごとの升目と動き

    縦は絵の外へ出るまでの升目の数（``rows``）で、横は乱数の周期で巡らせる 縦だけを短く
    巡らせるのは、筋を回さないときの前からの絵を変えないため
    """
    # 筋だけをその場で回す 升目も筋の向きへ回し、落ちる向きだけを元のまま残す 回さない
    # ときは落ちる向きが升目の縦とぴったり重なり、前と同じ絵になる
    turn = math.radians(numbers["each_angle"])
    diagonal = math.hypot(moment.width, moment.height)
    cells = []
    moved = []
    shape = (moment.width, moment.height, *_rain_numbers(numbers)[2:])
    for layer in _rain_layers(*shape):
        rows = math.ceil((diagonal + layer.reach) / layer.cell_h) + 2
        gone = layer.velocity * moment.time
        x, across = _cells(-math.sin(turn) * gone / layer.cell_w)
        y, down = _cells(math.cos(turn) * gone / layer.cell_h, rows)
        cells.append((layer.cell_w, layer.cell_h, float(layer.buckets), float(rows)))
        moved.append((x, y, across, down))
    return {"rain_cells": cells, "rain_moved": moved}


def _passes_of_columns(columns: int) -> int:
    return max(math.ceil(columns / _RAIN_COLUMNS), 1)


def _rain_numbers(
    params: Mapping[str, ParamValue | float], span: tuple[int, int] | None = None
) -> _RainNumbers:
    """描く回数を決める数 :func:`_rain_columns_of` の引数の並び

    描くフレームの値なら、そのフレームでシェーダが使う値そのもの 動く値なら、列が一番
    多くなる側（個数・速さ・長さ・拡散は大きい方、奥行きは小さい方）
    """
    limit = _read(params, SPREAD_LIMIT, sign_free=True, span=span)
    spread = min(_read(params, "spread", sign_free=True, span=span), limit)
    peak = min(max(_read(params, SPREAD_PEAK, sign_free=True, span=span), spread), limit)
    return (
        _screen(params, SCREEN_WIDTH, 1920),
        _screen(params, SCREEN_HEIGHT, 1080),
        _read(params, "count", span=span),
        _read(params, "speed", span=span),
        _read(params, "streak_length", span=span),
        _read(params, "depth", lowest=True, span=span),
        spread,
        peak,
        _read(params, EACH_SCALE, span=span),
        _read(params, CELL_SCALE, span=span),
    )


def rain_passes(params: Mapping[str, ParamValue]) -> int:
    """雨を描く回数 シェーダ（``rain_layer``）と同じ式で、調べる升目の列を数えて分ける

    描くときは :meth:`EffectDefinition.passes_for` が描くフレームの値で呼ぶので、そのフレームで
    シェーダが調べる列の数そのものから決まる 動く値の見込みの倍率に頼らない
    """
    passes = _passes_of_columns(_rain_columns_of(*_rain_numbers(params)))
    limit = params.get(PASS_LIMIT)
    if isinstance(limit, int) and not isinstance(limit, bool) and limit >= 1:
        # 拡散 0 まで狭めても収まらない雨（粒が多く長い筋）は、回数で切る 後ろの回が受け持つ
        # 奥の層の筋は描かれない プレビューを固めないための形で、書き出しでは置かない
        passes = min(passes, limit)
    return passes


@functools.lru_cache(maxsize=256)
def _spread_limit_of(numbers: _RainNumbers, passes: int) -> float:
    width, height, count, speed, length, depth, spread, peak, each, cell_scale = numbers
    if _passes_of_columns(_rain_columns_of(*numbers)) <= passes:
        return 180.0
    low, high = 0.0, max(peak, spread)
    # 描く回数は拡散について単調に増えるので、半分ずつ狭めて収まる一番広い角を探す
    for _ in range(24):
        middle = (low + high) / 2.0
        narrowed = (
            width,
            height,
            count,
            speed,
            length,
            depth,
            min(spread, middle),
            min(peak, middle),
            each,
            cell_scale,
        )
        if _passes_of_columns(_rain_columns_of(*narrowed)) <= passes:
            low = middle
        else:
            high = middle
    return low


def rain_spread_limit(
    params: Mapping[str, ParamValue], passes: int, span: tuple[int, int] | None = None
) -> float:
    """描く回数を ``passes`` に収める拡散の上限（度） 狭めなくて済むなら 180

    ``span`` はクリップの頭からのフレーム（両端を含む） その中で一番重いフレームで決める
    拡散 0 でも収まらない雨（粒が多く長い筋）は 0 を返す そのときの回数は収まらないまま
    """
    return _spread_limit_of(_rain_numbers(params, span), passes)


@functools.lru_cache(maxsize=256)
def _cell_scale_of(numbers: _RainNumbers) -> float:
    """描く回数を :data:`_RAIN_PASS_CEILING` に収める升目の広げ方（面積の倍率） 収まるなら 1

    広げた升目にも粒は 1 つなので、広げた分だけ粒が減る 筋が欠けたり升目の境で切れたりはしない
    """
    if _passes_of_columns(_rain_columns_of(*numbers)) <= _RAIN_PASS_CEILING:
        return 1.0
    head = numbers[:-1]
    low, high = 1.0, 2.0
    while _passes_of_columns(_rain_columns_of(*head, high)) > _RAIN_PASS_CEILING:
        low, high = high, high * 2.0
    # 列の数は升目を広げるほど減る 収まる一番小さい倍率を、半分ずつ狭めて探す
    for _ in range(40):
        middle = (low + high) / 2.0
        if _passes_of_columns(_rain_columns_of(*head, middle)) <= _RAIN_PASS_CEILING:
            high = middle
        else:
            low = middle
    width, height, count, speed, length, _, spread, _, _, _ = numbers
    _log.warning(
        "雨の描く回数が上限 %d 回を越えるので、升目を %.3g 倍に広げて描く"
        "（画面 %dx%d・個数 %g・速度 %g・長さ %g・拡散 %g）",
        _RAIN_PASS_CEILING,
        high,
        width,
        height,
        count,
        speed,
        length,
        spread,
    )
    return high


def rain_cell_scale(params: Mapping[str, ParamValue], span: tuple[int, int] | None = None) -> float:
    """``span`` の中のどのフレームも :data:`_RAIN_PASS_CEILING` 回で描ける升目の広げ方

    クリップの中で一番重いフレームで決めて、クリップの間は変えない フレームごとに変えると、
    升目と乱数が入れ替わって筋が跳ぶ
    """
    numbers = _rain_numbers({**params, CELL_SCALE: AnimatedValue(1.0)}, span)
    return _cell_scale_of(numbers)


#: 空の板と水の板に共通の、画面の行から板の上の位置を求める部品
#: 地平線は画面の上から測った画素で、中央が一番遠く、端ほど曲がる（AviUtl2 の雲と水面の
#: 地平線は真ん中と端で 50 画素あまり違った gcl02 gwt02）
_PLANE = """
vec2 plane_point(vec2 p, float horizon, float distance_px, float scale) {
    // distance_px は地平線からの画素 小さいほど遠い 遠いほど板の上の幅が広がる
    float far = 600.0 / max(distance_px, 0.5);
    return vec2(p.x * far, 600.0 * far) / max(scale, 1.0);
}
"""

_CLOUDS = _shader(
    _PLANE
    + """
uniform float density;
uniform float tilt;
uniform float aerial;
uniform float detail;
uniform float resolution;
uniform float position;
uniform vec4 color;

void main() {
    vec2 p = scenery_point();
    vec2 half_size = scenery_half();
    // 位置補正 1 につき画面の高さの 1/100 だけ、絵の全体が下へ動く（xcl_pos で測った）
    p.y += (position - 25.0) * 0.02 * half_size.y;
    float unit = half_size.y / 540.0;
    float x = p.x / half_size.x;
    float from_top = half_size.y - p.y;
    // 傾き 0 で地平線は上から 728 画素（端は 674）、傾き 60 で画面の下を越えた（gcl04）
    float horizon = (728.0 + 6.0 * tilt) * unit - (54.0 + 1.9 * tilt) * unit * x * x;
    float above = horizon - from_top;
    if (above <= 0.0) { frag_color = vec4(0.0); return; }
    vec2 ground = plane_point(p / unit, horizon / unit, above / unit, resolution);
    int octaves = int(clamp(detail, 1.0, 8.0));
    float n = scenery_fbm(ground * 0.12, octaves);
    // 濃さ 50 で行の平均の不透明度が 0.2、100 で 0.86 ほど（gcl02 gcl03）
    float cut = 0.56 - clamp(density, 0.0, 100.0) * 0.0042;
    float alpha = smoothstep(cut, cut + 0.4, n) * clamp(density * 0.012, 0.0, 1.0);
    // 地平線の手前は空気でかすむ 空気遠近 100 で地平線から 100 画素ほどで消えた
    alpha *= smoothstep(0.0, max(aerial, 1.0) * unit, above);
    frag_color = vec4(color.rgb, clamp(alpha, 0.0, 1.0) * color.a);
}
"""
)

_WATER = _shader(
    _PLANE
    + """
uniform float ripple;
uniform float tilt;
uniform float ripple_width;
uniform float ripple_position;
uniform float horizon_blur;
uniform float resolution;
uniform float position;
uniform vec4 color;
// 波紋の広がりの位相（:func:`_water_clock`）
uniform vec4 ripple_turned;

void main() {
    vec2 p = scenery_point();
    vec2 half_size = scenery_half();
    // 雲とは逆に、増やすと上へ動く（xwt_pos）
    p.y -= (position - 25.0) * 0.02 * half_size.y;
    float unit = half_size.y / 540.0;
    float x = p.x / half_size.x;
    float from_top = half_size.y - p.y;
    // 傾き 0 で水平線は上から 347 画素（端は 405）、傾き 60 で画面の上の端に来た（gwt03）
    float horizon = (347.0 - 6.0 * tilt) * unit + (58.0 + 0.8 * tilt) * unit * x * x;
    float below = from_top - horizon;
    float edge = smoothstep(-0.5 * max(horizon_blur, 0.0) * unit - 0.5,
                            0.5 * max(horizon_blur, 0.0) * unit + 0.5, below);
    if (edge <= 0.0) { frag_color = vec4(0.0); return; }
    vec2 ground = plane_point(p / unit, horizon / unit, max(below, 0.5) / unit, resolution);
    float n = scenery_fbm(ground * vec2(0.08, 0.3), 4);
    // 波紋は手前の 1 点から広がる輪 波紋位置は手前からの距離、波紋幅は輪の間隔
    vec2 centre = vec2(0.0, 600.0 * 600.0 / max(ripple_position, 1.0)) / max(resolution, 1.0);
    float rings = sin(length(ground - centre) * 6.2831853 / max(ripple_width, 0.5)
                      - ripple_turned.x);
    n += rings * clamp(ripple, 0.0, 100.0) * 0.0015;
    // 水の色の 0.41 倍に明るさ 0.267 を足した色（sRGB）になった 白でも青でも同じ式で
    // 平均が合う（gwt02 は R 68 G 105 B 142、gwt05 は 173）
    vec3 tint = scenery_to_srgb(color.rgb) * 0.41 + vec3(0.267 + (n - 0.5) * 0.35);
    frag_color = vec4(scenery_to_linear(tint), edge * color.a);
}
"""
)


def _clouds_clock(
    numbers: Mapping[str, float], moment: ClockMoment
) -> dict[str, Sequence[tuple[float, ...]]]:
    heading = math.radians(numbers["direction"])
    blown = numbers["speed"] * 0.3 * moment.time
    changed = numbers["change_speed"] * 0.3 * moment.time
    return _drift(math.sin(heading) * blown, math.cos(heading) * blown, changed)


def _water_clock(
    numbers: Mapping[str, float], moment: ClockMoment
) -> dict[str, Sequence[tuple[float, ...]]]:
    heading = math.radians(numbers["direction"])
    flown = numbers["speed"] * 0.3 * moment.time
    clocks = _drift(math.sin(heading) * flown, math.cos(heading) * flown, moment.time * 0.2)
    turned = _phase(moment.time * numbers["ripple_speed"] * 0.3)
    clocks["ripple_turned"] = [(turned, 0.0, 0.0, 0.0)]
    return clocks


def _ray_clock(
    numbers: Mapping[str, float], moment: ClockMoment
) -> dict[str, Sequence[tuple[float, ...]]]:
    """光芒の回り（周の数）を、12 ビットずつの整数 2 つと残りに分ける

    回る速さは筋ごとの乱数でシェーダの中にしか無いので、ここでは 1 周の余りにできない 分けて
    渡せば、筋ごとの掛け算が単精度でも丸まらず、シェーダの中で正しい余りを取れる
    乱数は 2 の -24 乗の刻みなので、2 の 24 乗で巡らせても跳ばない
    """
    turns = numbers["ray_change"] * moment.time / math.tau
    turns = math.fmod(turns, 2.0**24) if math.isfinite(turns) else 0.0
    whole = math.floor(turns)
    high, low = divmod(whole, 4096)
    return {"ray_clock": [(float(high), float(low), turns - whole, 0.0)]}


#: 光芒の 1 本が回った角（:func:`_ray_clock` で分けた数から） rate は筋ごとの速さ -0.5..0.5
_RAY_TURN = """
uniform vec4 ray_clock;
float ray_turned(float rate) {
    // rate を 12 ビットずつに分ける どの掛け算も 24 ビットに収まるので丸まらない
    float coarse = floor(rate * 4096.0) / 4096.0;
    float fine = rate - coarse;
    float turns = fract(ray_clock.x * fract(fine * 4096.0)) + fract(ray_clock.y * coarse)
        + ray_clock.y * fine + ray_clock.z * rate;
    return fract(turns) * 6.2831853;
}
"""

#: フレアとレンズフレアの光の芯と、そのまわりのにじみの形
#: 芯（ガウス）と、半径の 2 乗で落ちるにじみを足した物 AviUtl2 のサイズ 300 と 600 の
#: 半径ごとの不透明度に合わせた（gfl02 gfl05 残る差は 0.02 以下）
_GLOW = """
float scenery_glow(float r, float size, float core) {
    float s = max(size, 1.0);
    float inner = exp(-(r / (0.16 * s)) * (r / (0.16 * s)));
    float outer = 1.0 / (1.0 + (r / (0.39 * s)) * (r / (0.39 * s)));
    return (core * inner + (1.0 - core) * outer) * (1.0 - smoothstep(1.6 * s, 2.7 * s, r));
}
// 中心から放つ細い光の筋 角度は筋ごとの乱数で、ゆっくり回る
float scenery_rays(vec2 d, float count, float reach) {
    float r = length(d);
    if (r < 0.5 || reach <= 0.0) return 0.0;
    float angle = angle_of(d.y, d.x);
    float sum = 0.0;
    int n = int(clamp(count, 0.0, 128.0));
    for (int i = 0; i < 128; ++i) {
        if (i >= n) break;
        float a = scenery_rand(vec2(float(i), 3.0), 11.0) * 6.2831853
            + ray_turned(scenery_rand(vec2(float(i), 5.0), 13.0) - 0.5);
        float len = reach * mix(0.4, 1.0, scenery_rand(vec2(float(i), 7.0), 17.0));
        float across = r * abs(sin(angle - a));
        if (cos(angle - a) <= 0.0) continue;
        sum += exp(-across * across * 0.5) * max(1.0 - r / len, 0.0);
    }
    return clamp(sum, 0.0, 1.0);
}
"""

#: AviUtl2 と同じ効き方の、フレアとレンズフレアの光 どれも sRGB の値の足し算
_LIGHT = """
// 芯とにじみ サイズと 光芒拡大率 の 6 通りの半径ごとの明るさに合わせた（差は平均 1.4/255）
// core_amount は白で止める前の量（真ん中は 1.04） x は半径をサイズで割った物
float core_amount(float x) {
    return max(0.365 * exp(-(x / 0.174) * (x / 0.174)) + 0.698 / (1.0 + pow(x / 0.367, 1.563))
        - 0.023, 0.0);
}
float light_core(float r, float size) { return min(core_amount(r / size), 1.0); }

// 細い光芒 芯の近くでは見えず、長さの 4 割あたりがいちばん明るい（xlf_rays_scale の筋の形）
float light_rays(vec2 p, float reach, float count) {
    float r = length(p);
    if (r < 0.5 || r >= reach) return 0.0;
    float t = r / reach;
    float along = 1.98 * pow(t, 0.8) * pow(1.0 - t, 1.2);
    float angle = angle_of(p.y, p.x);
    float sum = 0.0;
    int n = int(clamp(count, 0.0, 128.0));
    for (int i = 0; i < 128; ++i) {
        if (i >= n) break;
        float a = scenery_rand(vec2(float(i), 3.0), 11.0) * 6.2831853
            + ray_turned(scenery_rand(vec2(float(i), 5.0), 13.0) - 0.5);
        if (cos(angle - a) <= 0.0) continue;
        float across = r * sin(angle - a);
        float bright = mix(0.3, 1.0, scenery_rand(vec2(float(i), 7.0), 17.0));
        sum += exp(-across * across * 0.35) * bright;
    }
    return sum * along;
}

// 足す光（sRGB）を、クリップの色と不透明度へ直す AviUtl2 が何も無い所へ書いた絵も、不透明度が
// いちばん明るい色と同じ値で、色は白まで明るかった（blf_black bfl_black）
// 重ねる側は、色に不透明度を掛けた光をそのまま足す（is_light）
uniform float light_opacity;
vec4 light_added(vec3 light) {
    light = clamp(light, 0.0, 1.0);
    float alpha = max(light.r, max(light.g, light.b));
    return vec4(alpha > 0.0 ? scenery_to_linear(light / alpha) : vec3(0.0), alpha);
}

// 芯と光芒に 透明度 を掛けた時の、残る割合 l は薄くする前の光の量（白で止める前の芯で数える
// 止めた後で数えると、芯の真ん中の白い所がどこも縁と同じに見えて暗くなる） shown は描く量
// AviUtl2 は一律には薄めず、真ん中を残して外から消し、透明度 2/3 で全部消した（fad_wide）
// 真ん中の残り方と、芯の半径の縮み方の 2 つで、サイズ 230〜900 の芯が 1 本の決まりに乗った
// 光芒も同じ光の量の所は同じだけ薄くなった（fad_rays）ので、光の量を芯の半径に読み替える
float core_left(float l, float shown) {
    float t = 1.0 - clamp(light_opacity, 0.0, 1.0);
    if (t <= 0.0) return 1.0;
    float shrink = (1.0 - 1.5 * t) * (1.0 - 0.5 * t);
    if (t >= 2.0 / 3.0 || shrink <= 0.0 || shown <= 0.0) return 0.0;
    // light_core は遠いほど暗いので、挟んで半径へ戻す（4 倍より外は 0）
    float near = 0.0, far = 16.0;
    for (int i = 0; i < 18; ++i) {
        float middle = 0.5 * (near + far);
        if (core_amount(middle) >= l) near = middle; else far = middle;
    }
    return (1.0 - 0.3 * t * (1.0 + 2.0 * t)) * light_core(near / shrink, 1.0) / min(shown, 1.0);
}

// 横の筋に 透明度 を掛けた時の、残る割合 5% 刻みで測った値（fad_line の x = 200 の明るさ）を
// 直線でつなぐ 10% ごとに段が付いて落ち、半分で消えた 1 つの式では段の所が 1 割ほど外れる
const float STREAK_LEFT[11] = float[](1.0, 0.857, 0.823, 0.837, 0.793, 0.552, 0.512, 0.350, 0.315,
    0.089, 0.0);
float streak_left() {
    float at = clamp((1.0 - light_opacity) * 20.0, 0.0, 10.0);
    int low = int(min(floor(at), 9.0));
    return mix(STREAK_LEFT[low], STREAK_LEFT[low + 1], at - float(low));
}
"""

_FLARE = _shader(
    _RAY_TURN
    + _GLOW
    + _LIGHT
    + """
uniform float size;
uniform float ray_length;
uniform float ray_count;
uniform float ray_strength;
uniform float streak_length;
uniform float streak_height;
uniform float streak_count;
uniform float blink;
uniform int manner;
uniform vec4 color;

// AviUtl2 と同じ効き方 光が白から光芒色へ変わる速さと、横の筋の形を測りに合わせた（wfl gfl）
vec4 flare_light(vec2 p) {
    float s = max(size, 1.0);
    float r = length(p);
    vec3 hue = scenery_to_srgb(color.rgb);
    float away = 1.0 - 1.0 / (1.0 + pow(r / (0.18 * s), 2.2));
    float core = light_core(r, s / 1.13);
    float rays = light_rays(p, s * ray_length * 0.007, ray_count)
        * clamp(ray_strength, 0.0, 1.0) * 0.06;
    float left = core_left(core_amount(r * 1.13 / s) + rays, core + rays);
    vec3 light = (mix(vec3(1.0), hue, away) * core + hue * rays) * left;
    float streak = 0.9 * streak_left();
    int lines = int(clamp(streak_count, 0.0, 16.0));
    for (int i = 0; i < 16; ++i) {
        if (i >= lines || streak_length <= 0.0) break;
        float a = PI * float(i) / max(float(lines), 1.0);
        vec2 along = vec2(cos(a), sin(a));
        float t = abs(dot(p, along)) / streak_length;
        float y = dot(p, vec2(-along.y, along.x)) / max(streak_height * 42.0, 0.3);
        float line = streak * (1.0 - smoothstep(0.0, 1.0, t)) / (1.0 + y * y);
        vec3 tinted = mix(vec3(1.0), hue, smoothstep(0.0, 0.8, t)) * line;
        // 筋と芯は、足して白を越えないように重なっていた（どちらも明るい所で足し算より暗い）
        light = 1.0 - (1.0 - min(light, 1.0)) * (1.0 - tinted);
    }
    return light_added(light * scenery_blink(blink) * clamp(color.a, 0.0, 1.0));
}

void main() {
    vec2 p = scenery_point();
    if (manner == 1) {
        frag_color = flare_light(p);
        return;
    }
    float r = length(p);
    float glow = scenery_glow(r, size, 0.45);
    // 芯は白く、外へ行くほど光芒色になる サイズの半分の半径で光芒色になりきった（gfl02）
    float tint = clamp(r / max(0.5 * size, 1.0), 0.0, 1.0);
    vec3 srgb = mix(vec3(1.0), scenery_to_srgb(color.rgb), tint);
    vec4 result = vec4(scenery_to_linear(srgb), glow);
    float rays = scenery_rays(p, ray_count, size * ray_length * 0.01)
        * clamp(ray_strength, 0.0, 1.0) * 0.6;
    result = over(vec4(color.rgb, rays), result);
    // 水平の光芒 長さの所で消え、高さ 0.1 で縦の広がりが 5 画素ほど（gfl04）
    int lines = int(clamp(streak_count, 0.0, 16.0));
    for (int i = 0; i < 16; ++i) {
        if (i >= lines || streak_length <= 0.0) break;
        float a = 3.14159265 * float(i) / max(float(lines), 1.0);
        vec2 along = vec2(cos(a), sin(a));
        float x = abs(dot(p, along));
        float y = abs(dot(p, vec2(-along.y, along.x)));
        float sigma = max(streak_height * 50.0, 0.3);
        float line = pow(max(1.0 - x / streak_length, 0.0), 1.3)
            * exp(-0.5 * (y / sigma) * (y / sigma));
        result = over(vec4(color.rgb, line * 0.75), result);
    }
    // 色の不透明度も光に掛ける 色の欄は不透明度まで選べるので、無視すると透明にしても光る
    result.a *= scenery_blink(blink) * clamp(color.a, 0.0, 1.0);
    frag_color = result;
}
"""
)

_LENS_FLARE = _shader(
    _RAY_TURN
    + _GLOW
    + _LIGHT
    + _SHAPE_EDGE
    + """
uniform float direction_x;
uniform float direction_y;
uniform float size;
uniform float ray_strength;
uniform float ray_length;
uniform float ray_count;
uniform float ring_strength;
uniform float ring_scale;
uniform float halo_strength;
uniform float halo_scale;
uniform float blink;
uniform int manner;
uniform float ray_scale;
uniform float ring_open;
uniform float ring_count;
uniform int halo_shape;
uniform float halo_angle;
uniform bool halo_screen;
uniform vec4 color;

// 光輪（芯と向きを結ぶ線の上に並ぶ円） 位置は向きの長さに対する割合、大きさはサイズに対する割合
// AviUtl2 の向き (350, 300) で並んだ円の位置と大きさを測って決めた（glf05）
const int GHOSTS = 14;
const float GHOST_AT[GHOSTS] = float[](-0.2, 0.0, 0.17, 0.25, 0.38, 0.44, 0.53, 0.66, 0.8,
                                       0.86, 0.97, 1.12, 1.3, 1.48);
const float GHOST_SIZE[GHOSTS] = float[](0.48, 0.45, 0.16, 0.09, 0.05, 0.06, 0.04, 0.11, 0.05,
                                         0.06, 0.06, 0.03, 0.06, 0.04);
const vec3 GHOST_TINT[GHOSTS] = vec3[](vec3(0.9, 0.95, 1.0), vec3(0.95, 0.95, 1.0), vec3(1.0),
    vec3(0.8, 0.8, 1.0), vec3(0.7, 1.0, 0.7), vec3(0.7, 1.0, 0.8), vec3(0.7, 1.0, 0.7),
    vec3(0.7, 1.0, 0.75), vec3(0.7, 0.7, 1.0), vec3(0.75, 1.0, 0.7), vec3(0.8, 1.0, 0.8),
    vec3(0.7, 0.7, 1.0), vec3(0.75, 1.0, 0.75), vec3(0.75, 1.0, 0.75));

vec3 rainbow(float t) {
    // 内が青、外が赤の帯（glf06 の半径 150 から 175 の色の並び） 色相を青から赤へ回す
    float h = (1.0 - clamp(t, 0.0, 1.0)) * 4.0;
    return clamp(vec3(abs(h - 3.0) - 1.0, 2.0 - abs(h - 2.0), 2.0 - abs(h - 4.0)), 0.0, 1.0);
}

// --- AviUtl2 と同じ効き方 ---
// 光はどれも sRGB の値の足し算（灰 128 の上で、黒の上の値がそのまま足された wlf_gray0）

// 光輪 位置は向きの長さに対する割合、大きさは一辺をサイズで割った物、色は sRGB
// 1 つずつ離した四角（wlf_box_small ほか）から読んだ 置き方も色も 光芒色 によらない
const int HALOS = 20;
const float HALO_AT[HALOS] = float[](-0.2, 0.08, 0.18, 0.29, 0.40, 0.45, 0.56, 0.66, 0.68, 0.82,
    0.85, 0.97, 1.13, 1.25, 1.30, 1.48, 1.68, 1.88, 2.12, 2.42);
const float HALO_SIZE[HALOS] = float[](1.04, 1.56, 0.37, 0.205, 0.105, 0.163, 0.125, 0.073, 0.283,
    0.112, 0.109, 0.167, 0.083, 0.062, 0.174, 0.102, 0.058, 0.116, 0.08, 0.06);
const vec3 HALO_COLOR[HALOS] = vec3[](vec3(46, 64, 73), vec3(66, 51, 39), vec3(82, 156, 89),
    vec3(127, 127, 255), vec3(191, 191, 127), vec3(127, 203, 178), vec3(178, 203, 127),
    vec3(127, 178, 203), vec3(97, 196, 97), vec3(165, 216, 127), vec3(127, 203, 178),
    vec3(152, 229, 127), vec3(127, 127, 255), vec3(127, 229, 152), vec3(178, 203, 127),
    vec3(127, 255, 127), vec3(127, 152, 229), vec3(178, 203, 127), vec3(127, 229, 152),
    vec3(127, 152, 229));

// 虹輪の帯の内から外への色（sRGB 0..255） 9 点を直線でつなぐ（xlf_ring_open4 の切り口）
const vec3 RAINBOW[9] = vec3[](vec3(1, 1, 6), vec3(5, 6, 40), vec3(11, 27, 74), vec3(17, 76, 75),
    vec3(30, 119, 45), vec3(56, 94, 18), vec3(63, 39, 11), vec3(38, 8, 5), vec3(6, 1, 1));

vec3 ring_light(vec2 p, vec2 toward, float s) {
    // 外の円と、芯の側へずれた内の円に挟まれた三日月 開閉率を上げると外の円だけが大きくなり、
    // 閉じた輪になる 内の円の方が大きい向きは欠ける
    vec3 light = vec3(0.0);
    int count = int(clamp(floor(ring_count + 0.5), 0.0, 5.0));
    float unit = s * max(ring_scale, 0.0);
    float reach = length(toward);
    vec2 along = reach > 0.0 ? toward / reach : vec2(1.0, 0.0);
    for (int i = 0; i < 5; ++i) {
        if (i >= count) break;
        // 輪が n 個なら、1 個のときの 2/(n+1), 4/(n+1), … 倍の大きさと位置に並ぶ
        // 6 個から先は AviUtl2 でも出ない
        float at = 2.0 * float(i + 1) / float(count + 1);
        vec2 centre = toward * 0.591 * at;
        float outer = (0.0362 + 0.5616 * ring_open) * unit * at;
        float inner = (0.465 + 0.0424 * ring_open) * unit * at;
        vec2 slip = along * reach * (0.077 + 0.0061 * ring_open) * at;
        vec2 q = p - centre;
        float distance = length(q);
        if (distance < 1e-3 || distance > outer) continue;
        // 同じ向きへ伸ばした線が内の円を出る所
        vec2 way = q / distance;
        float side = dot(way, slip);
        float square = side * side - dot(slip, slip) + inner * inner;
        if (square < 0.0) continue;
        float from = -side + sqrt(square);
        if (from >= outer || distance < from) continue;
        float t = (distance - from) / (outer - from) * 8.0;
        int step_ = int(min(floor(t), 7.0));
        light += mix(RAINBOW[step_], RAINBOW[step_ + 1], t - float(step_)) / 255.0;
    }
    // 虹輪と光輪は、芯と違って 1 つずつ一律に薄くなってから足される（fad_ring fad_box）
    return light * clamp(ring_strength, 0.0, 1.0) * clamp(light_opacity, 0.0, 1.0);
}

vec3 with_halos(vec3 light, vec2 p, vec2 toward, float s) {
    float reach = length(toward);
    vec2 along = reach > 0.0 ? toward / reach : vec2(1.0, 0.0);
    float strength = clamp(halo_strength, 0.0, 1.0) * clamp(light_opacity, 0.0, 1.0);
    if (strength <= 0.0) return light;
    for (int i = 0; i < HALOS; ++i) {
        vec2 at = toward * HALO_AT[i];
        float r = 0.5 * HALO_SIZE[i] * s * max(halo_scale, 0.0);
        vec2 q = p - at;
        if (r <= 0.0 || length(q) > shape_reach(halo_shape, r, 0.5)) continue;
        float cover;
        if (halo_shape == 0) {
            // 円だけは、芯から離れるほど芯へ向かう向きに潰れる（画面の高さの半分で 1/2）
            float flat_ = 540.0 / (540.0 + length(at) * 540.0 / scenery_half().y);
            q = vec2(dot(q, along) / flat_, dot(q, vec2(-along.y, along.x)));
            float soft = i < 2 ? 0.12 * r : 1.0;
            cover = 1.0 - smoothstep(r - soft, r, length(q));
        } else {
            cover = clamp(0.5 - shape_edge(halo_shape, turned_back(q, halo_angle), r), 0.0, 1.0);
        }
        vec3 added = HALO_COLOR[i] / 255.0 * cover * strength;
        light += halo_screen ? added * (1.0 - min(light, 1.0)) : added;
    }
    return light;
}

vec4 lens_light(vec2 p) {
    float s = max(size, 1.0);
    vec3 light = vec3(0.0);
    if (ray_scale > 0.0) {
        // 光芒拡大率 は芯と光芒をまとめて伸ばす 既定の 1.1 が測りの元の大きさ
        float grown = s * ray_scale / 1.1;
        float r = length(p);
        float rays = light_rays(p, grown * ray_length * 0.8, ray_count)
            * clamp(ray_strength, 0.0, 1.0) * 0.122 * ray_scale;
        float core = light_core(r, grown) + rays;
        light = core * core_left(core_amount(r / grown) + rays, core) * scenery_to_srgb(color.rgb);
    }
    vec2 toward = vec2(direction_x, direction_y);
    light += ring_light(p, toward, s);
    light = with_halos(light, p, toward, s);
    return light_added(min(light, 1.0) * scenery_blink(blink) * clamp(color.a, 0.0, 1.0));
}

void main() {
    vec2 p = scenery_point();
    if (manner == 1) {
        frag_color = lens_light(p);
        return;
    }
    float s = max(size, 1.0);
    float r = length(p);
    vec4 result = vec4(color.rgb, scenery_glow(r, s, 0.4));
    float rays = scenery_rays(p, ray_count, s * ray_length * 0.8)
        * clamp(ray_strength, 0.0, 1.0) * 0.5;
    result = over(vec4(color.rgb, rays), result);
    vec2 toward = vec2(direction_x, direction_y);
    float reach = length(toward);
    vec2 along = reach > 0.0 ? toward / reach : vec2(1.0, 0.0);
    vec2 side = vec2(-along.y, along.x);
    // 虹の輪 中心は向きの 0.57 倍の所、半径はサイズの 0.74 倍（glf04 glf06）
    vec2 ring_centre = toward * 0.57;
    float ring_radius = 0.74 * s * ring_scale / 1.2;
    vec2 from_ring = p - ring_centre;
    float band = (length(from_ring) - ring_radius) / max(0.11 * s, 1.0);
    if (abs(band) < 1.0 && ring_strength > 0.0) {
        // 芯の側は欠ける 向きが 0 のときは欠けずに丸い輪になる
        float facing = dot(normalize(from_ring + vec2(1e-4)), along);
        float shown = mix(1.0, smoothstep(-0.45, 0.35, facing), clamp(reach / 200.0, 0.0, 1.0));
        float bump = 1.0 - band * band;
        vec3 hue = scenery_to_linear(rainbow(band * 0.5 + 0.5));
        result = over(vec4(hue, bump * shown * clamp(ring_strength, 0.0, 1.0) * 0.6), result);
    }
    if (halo_strength > 0.0 && reach > 0.0) {
        for (int i = 0; i < GHOSTS; ++i) {
            vec2 at = toward * GHOST_AT[i];
            // 2 つ目の大きな円は線から外れた所に出た（芯の右上）
            if (i == 1) at = along * reach * 0.108 + side * reach * 0.207;
            float radius = GHOST_SIZE[i] * s * halo_scale;
            float d = length(p - at) / max(radius, 1.0);
            float disc = 1.0 - smoothstep(0.75, 1.0, d);
            float strength = (i == 0 || i == 1 ? 0.35 : 0.6) * clamp(halo_strength, 0.0, 1.0);
            result = over(vec4(scenery_to_linear(GHOST_TINT[i]), disc * strength), result);
        }
    }
    // 色の不透明度も光に掛ける 色の欄は不透明度まで選べるので、無視すると透明にしても光る
    result.a *= scenery_blink(blink) * clamp(color.a, 0.0, 1.0);
    frag_color = result;
}
"""
)

_SCANLINES = _shader(
    """
uniform float strength;
uniform float line_width;
uniform float gap;
uniform vec4 color;

// 画面の上から y 画素までに、線が何画素ぶん入っているか
float covered(float y, float period, float width) {
    float lead = 0.5 * (period - width);
    return floor(y / period) * width + clamp(mod(y, period) - lead, 0.0, width);
}

void main() {
    // 線の幅 W に対して 2W + 間隔補正 ごとに 1 本、周期の真ん中に引く（gsc01〜gsc04）
    // 周期が幅以下になると隙間が無くなり、全面を塗った
    vec2 half_size = scenery_half();
    float span = 1.0 / max(u_pixel_scale, 1e-4);
    float top = half_size.y - scenery_point().y - 0.5 * span;
    float width = max(line_width, 0.0);
    float period = 2.0 * width + gap;
    float cover = width <= 0.0 ? 0.0
        : period <= width ? 1.0
        : (covered(top + span, period, width) - covered(top, period, width)) / span;
    float dark = clamp(strength * 0.01, 0.0, 1.0);
    frag_color = vec4(color.rgb, clamp(cover, 0.0, 1.0) * dark * color.a);
}
"""
)

_VIGNETTE = _shader(
    """
uniform float blur;
uniform float light;
uniform float radius;
uniform float boundary;
uniform float color_shift;
uniform bool aspect;
uniform int manner;
uniform float light_power;

// 事前乗算で読む 外は透明
vec4 vignette_read(vec2 pixel) {
    vec2 uv = pixel / u_size;
    if (uv.x < 0.0 || uv.x > 1.0 || uv.y < 0.0 || uv.y > 1.0) return vec4(0.0);
    return premul(texture(u_texture, uv));
}

// --- AviUtl2 と同じ効き方 ---
// 画面の全部を同じ強さでぼかした絵を 1 枚作り、縁のなだらかな円の外で元の絵と混ぜる
// 標準のように外ほどぼけを広げるのではないので、途中では元の絵のくっきりした縁が残る（xvg uvg）

// ぼけの核は、真ん中がいちばん濃い円錐の形 半径は ボケ 1 につき 0.22 画素（200 から先は同じ）
float bokeh_radius() { return clamp(blur, 0.0, 200.0) * 0.22 * max(u_pixel_scale, 1e-4); }

// 光の強さ は明るい所ほど重く数える平均 exp(q * 明るさ) の平均の対数がいちばん合った
// q は 5・8・15・30・60 で 1.62・2.12・3.22・5.45・10.1 0 はただの平均で、60 から先は同じ
float bokeh_power() {
    float power = clamp(light_power, 0.0, 60.0);
    return 0.92 * min(power, 1.0) + 0.153 * power;
}

// 画面の外は、縁の色が続いていると読む 透明と読むと、縁がぼけの半径の分だけ暗くなる
vec4 bokeh_read(vec2 pixel) {
    return premul(texture(u_texture, clamp(pixel, vec2(0.5), u_size - 0.5) / u_size));
}

// 円の中を 64 点で拾うだけだと、小さな明るい点が拾えたり落ちたりしてまだらになる 先に小さな円で
// ならしてから大きな円で拾う この平均は 2 回重ねても同じ形の平均なので、1 回と同じ絵になる
// 戻り値の rgb は sRGB
vec4 bokeh_picture(vec2 pixel) {
    bool first = u_pass == 0;
    float radius = bokeh_radius();
    float power = bokeh_power();
    // 赤は右へ、緑は左へ、ぼけの半径の 色ずれ量 % だけずれる 向きは画面のどこでも同じ（svg_shift）
    vec2 shift = first ? vec2(0.0) : vec2(radius * max(color_shift, 0.0) * 0.01, 0.0);
    // 1 回目の円の広がり（0.2 倍の円）の分だけ、2 回目の円錐を縮める
    float reach = first ? 0.2 * radius : 0.966 * (radius + max(u_pixel_scale, 1e-4));
    int taps = radius < 0.05 ? 1 : 64;
    vec4 sum = vec4(0.0);
    float total = 0.0;
    for (int i = 0; i < 64; ++i) {
        if (i >= taps) break;
        float r = taps > 1 ? sqrt((float(i) + 0.5) / float(taps)) : 0.0;
        float a = float(i) * 2.39996323;
        vec2 at = pixel + vec2(cos(a), sin(a)) * r * reach;
        float w = first ? 1.0 : 1.0 - r;
        vec4 here = bokeh_read(at);
        if (shift.x > 0.0) {
            vec4 red = bokeh_read(at - shift);
            vec4 green = bokeh_read(at + shift);
            // 透けた絵では、ずれた先に元の絵が無い 不透明度も 3 つの大きい方にしないと色が消える
            here = vec4(red.r, green.g, here.b, max(here.a, max(red.a, green.a)));
        }
        vec3 c = scenery_to_srgb(unpremul(here).rgb);
        // 大きい指数でも桁が落ちないよう、白を 1 として数える
        if (power > 0.0) c = exp(power * (c - 1.0));
        sum += vec4(c * here.a, here.a) * w;
        total += w;
    }
    vec3 c = sum.a > 0.0001 ? sum.rgb / sum.a : vec3(0.0);
    if (power > 0.0 && sum.a > 0.0001) c = log(max(c, 1e-9)) / power + 1.0;
    return vec4(clamp(c, 0.0, 1.0), sum.a / max(total, 1e-6));
}

// 周辺の割合 0 で元の絵、1 でぼかした絵 円（半径 100 で画面の幅と高さの平均の半分）を、
// (1-r)^1.5 の核でぼかした物の外側 1 点ずつ数えずに、核の輪ごとに円の外にある割合を式で出す
// （半径と境界の組 5 つで、測りとの差が平均 0.003 svg_broad svg_soft）
float vignette_outside(vec2 p, vec2 half_size) {
    vec2 q = aspect ? p / half_size : p * 2.0 / (half_size.x + half_size.y);
    float away = length(q);
    float inside = max(radius, 0.0) * 0.01;
    float soft = max(boundary, 0.0) * 0.00593;
    if (inside <= 0.0) return 1.0;
    if (soft < 1e-4) return step(inside, away);
    float sum = 0.0;
    float total = 0.0;
    for (int i = 0; i < 24; ++i) {
        float r = (float(i) + 0.5) / 24.0;
        float w = r * pow(1.0 - r, 1.5);
        float d = r * soft;
        float c = (inside * inside - away * away - d * d) / max(2.0 * away * d, 1e-6);
        sum += w * acos(clamp(c, -1.0, 1.0)) / PI;
        total += w;
    }
    return sum / total;
}

vec4 vignette_measured(vec2 pixel, vec2 p, vec2 half_size) {
    vec4 soft = bokeh_picture(pixel);
    // 1 回目はならすだけ 混ぜて暗くするのは 2 回目
    if (u_pass == 0) return vec4(scenery_to_linear(soft.rgb), soft.a);
    vec4 sharp = texture(u_source, v_uv);
    float s = vignette_outside(p, half_size);
    // 光量 はぼかした絵から同じだけ引く（90 なら 0.1 svg_light）
    vec3 dim = max(soft.rgb - (1.0 - clamp(light, 0.0, 100.0) * 0.01), 0.0);
    float alpha = mix(sharp.a, soft.a, s);
    vec3 c = scenery_to_srgb(sharp.rgb) * sharp.a * (1.0 - s) + dim * soft.a * s;
    return vec4(scenery_to_linear(alpha > 0.0001 ? c / alpha : vec3(0.0)), alpha);
}

void main() {
    vec2 pixel = v_uv * u_size;
    vec2 centre = 0.5 * u_size;
    float scale = max(u_pixel_scale, 1e-4);
    vec2 p = (pixel - centre) / scale;
    vec2 half_size = centre / scale;
    if (manner == 1) {
        frag_color = vignette_measured(pixel, p, half_size);
        return;
    }
    // 縦横比補正は画面に合わせた楕円 切ると円（gvg05 と gvg01） 楕円でも画面の角までの
    // 距離は円と同じにそろう（gvg05 の横 880 画素と縦 495 画素が、円の 690 画素と同じ暗さ）
    vec2 q = aspect
        ? vec2(p.x, p.y * half_size.x / half_size.y) * length(half_size)
            / (1.41421356 * half_size.x)
        : p;
    float r = length(q) * 540.0 / half_size.y;
    // 半径は暗くなる途中の真ん中、境界は暗くなる幅 1 につき 7.0 画素と 6.75 画素
    // （1080 の高さで 半径 100 境界 150 と 半径 50 境界 50 と 光量 0 に合わせた）
    float middle = radius * 7.0;
    float width = max(boundary * 6.75, 1.0);
    float t = clamp((r - (middle - 0.5 * width)) / width, 0.0, 1.0);
    float s = t * t * (3.0 - 2.0 * t);
    // 暗くする量は sRGB で「掛ける分」と「引く分」の和 光量 0 は明るさに比例して暗くなり
    // （192 も 64 も端で 0.074 倍）、光量 90 はどの明るさからも同じだけ引いた（端で 24）
    // 1 つの式で両方に合う形が L(1-L) の引く分と (1-L)^3 の掛ける分（gvg02 gvg03 gvg04 の灰と市松）
    float kept = clamp(light, 0.0, 100.0) * 0.01;
    float scaled = 1.0 - pow(1.0 - kept, 3.0) * s;
    float lowered = kept * (1.0 - kept) * 1.1045 * s;
    // ぼけは外ほど強い ボケ 60 で、半径 500 のぼけの幅（σ）が 0.8 画素、端で 3.2 画素ほど
    // （gvg01_chk の升の境目の傾き） 半径 50 境界 50 では端のぼけがもう少し強かった（gvg04_chk）
    float sigma = max(blur, 0.0) * 0.06 * s * scale;
    vec2 outward = length(p) > 0.0 ? normalize(pixel - centre) : vec2(0.0);
    // 色ずれは端で 12 画素（色ずれ量 100） 中ほどではほとんどずれない（gvg06）
    float shift = max(color_shift, 0.0) * 0.30 * pow(s, 2.5) * scale;
    vec4 sum = vec4(0.0);
    vec4 red = vec4(0.0);
    vec4 green = vec4(0.0);
    float total = 0.0;
    int taps = sigma > 0.3 ? 32 : 1;
    for (int i = 0; i < 32; ++i) {
        if (i >= taps) break;
        // 黄金角で円の中へ散らした点 半径 2σ まで
        float k = float(i) + 0.5;
        float rr = taps > 1 ? sqrt(k / float(taps)) * 2.0 * sigma : 0.0;
        float a = float(i) * 2.39996323;
        vec2 o = vec2(cos(a), sin(a)) * rr;
        float w = taps > 1 ? exp(-0.5 * (rr / sigma) * (rr / sigma)) : 1.0;
        // 色ずれは赤が外へ、緑が内へ動き、青は動かない（gvg06）
        sum += vignette_read(pixel + o) * w;
        red += vignette_read(pixel + o - outward * shift) * w;
        green += vignette_read(pixel + o + outward * shift) * w;
        total += w;
    }
    vec4 c = vec4(red.r, green.g, sum.b, sum.a) / max(total, 1e-6);
    vec4 straight = c.a > 0.0001 ? vec4(c.rgb / c.a, c.a) : vec4(0.0);
    vec3 srgb = max(scenery_to_srgb(straight.rgb) * scaled - lowered, 0.0);
    frag_color = vec4(scenery_to_linear(srgb), straight.a);
}
"""
)


def _color(name: str, label: str, rgb: tuple[int, int, int]) -> ColorSpec:
    return ColorSpec(name, label, (rgb[0] / 255.0, rgb[1] / 255.0, rgb[2] / 255.0, 1.0))


def _number(
    name: str,
    label: str,
    minimum: float,
    maximum: float,
    default: float,
    *,
    step: float = 0.1,
    unit: str = "",
) -> TrackSpec:
    # 画素の項目も合成の画素へ縮めずに受け取る シェーダが画面の画素で測り直すので、
    # ここで縮めると 1/2 画質で 2 度縮む
    return TrackSpec(name, label, minimum, maximum, default, step=step, unit=unit, pixels=False)


_DEGREE = tr_later("度")

#: 粒 1 つずつをその場で拡大・回転する項目 変形で拡大すると散らばりごと縮むので、別に持つ
#: AviUtl2 の雪と雨は、単一オブジェクト化を切った既定で描画の拡大率と回転がこう効く
_EACH = (
    _number(EACH_SCALE, tr_later("粒の大きさ"), _EACH_MIN, _EACH_MAX, 100, unit="%"),
    _number("each_angle", tr_later("粒の回転"), -3600, 3600, 0, unit=_DEGREE),
)

_LENS_FLARE_MEASURED = frozenset(
    {
        "ray_scale",
        "ring_open",
        "ring_count",
        "halo_shape",
        "halo_angle",
        "halo_screen",
    }
)


def _lens_flare_unused(params: Mapping[str, ParamValue]) -> frozenset[str]:
    """標準の効き方で使わない項目 出したままだと、動かしても絵が変わらず壊れて見える"""
    return frozenset() if params.get("manner") == "aviutl" else _LENS_FLARE_MEASURED


def _vignette_unused(params: Mapping[str, ParamValue]) -> frozenset[str]:
    return frozenset() if params.get("manner") == "aviutl" else frozenset({"light_power"})


def _vignette_passes(params: Mapping[str, ParamValue]) -> int:
    """標準は 1 回 AviUtl2 と同じ効き方だけが、ならしてからぼかす"""
    return 2 if params.get("manner") == "aviutl" else 1


SNOW = SourceDefinition(
    kind="snow",
    label=tr_later("雪"),
    parameters=(
        _number("count", tr_later("個数"), 0, 20000, 1500, step=1),
        _number("speed", tr_later("速度"), 0, 200, 8),
        _number("direction", tr_later("方向"), -89, 89, 0, unit=_DEGREE),
        _number("sway_width", tr_later("ゆらぎ幅"), 0, 100, 2),
        _number("sway_speed", tr_later("ゆらぎ速度"), 0, 100, 2),
        _number("depth", tr_later("奥行き"), 0, 100, 15),
        _number("size", tr_later("サイズ"), 0, 500, 15, unit="px"),
        SelectSpec("shape", tr_later("形"), _SHAPES, "circle"),
        *_EACH,
        _color("color", tr_later("色"), (255, 255, 255)),
    ),
)

RAIN = SourceDefinition(
    kind="rain",
    label=tr_later("雨"),
    parameters=(
        _number("count", tr_later("個数"), 0, _RAIN_COUNT_MAX, 1200, step=1),
        _number("speed", tr_later("速度"), 0, _RAIN_SPEED_MAX, 4),
        _number("direction", tr_later("方向"), -89, 89, 40, unit=_DEGREE),
        _number("spread", tr_later("拡散"), 0, 180, 20, unit=_DEGREE),
        _number("depth", tr_later("奥行き"), 0, _RAIN_DEPTH_MAX, 10),
        _number("streak_length", tr_later("長さ"), 0, _RAIN_LENGTH_MAX, 4),
        *_EACH,
        _color("color", tr_later("色"), (255, 255, 255)),
    ),
)

CLOUDS = SourceDefinition(
    kind="clouds",
    label=tr_later("雲"),
    parameters=(
        _number("speed", tr_later("速度"), 0, 500, 8),
        _number("direction", tr_later("方向"), -360, 360, 0, unit=_DEGREE),
        _number("density", tr_later("濃さ"), 0, 100, 50),
        _number("tilt", tr_later("傾き"), 0, 90, 0, unit=_DEGREE),
        _number("aerial", tr_later("空気遠近"), 0, 1000, 100),
        _number("detail", tr_later("形状"), 1, 8, 4, step=1),
        _number("change_speed", tr_later("変化速度"), 0, 100, 4),
        _number("resolution", tr_later("解像度"), 1, 500, 30),
        _number("position", tr_later("位置補正"), -500, 500, 25),
        _color("color", tr_later("色"), (255, 255, 255)),
    ),
)

WATER = SourceDefinition(
    kind="water_surface",
    label=tr_later("水面"),
    parameters=(
        _number("speed", tr_later("速度"), 0, 500, 5),
        _number("direction", tr_later("方向"), -360, 360, -120, unit=_DEGREE),
        _number("ripple", tr_later("波紋"), 0, 100, 30),
        _number("tilt", tr_later("傾き"), 0, 90, 0, unit=_DEGREE),
        _number("ripple_width", tr_later("波紋幅"), 0, 100, 5),
        _number("ripple_position", tr_later("波紋位置"), 0, 5000, 300),
        _number("ripple_speed", tr_later("波紋速度"), 0, 500, 20),
        _number("horizon_blur", tr_later("水平境界ぼかし"), 0, 200, 5, unit="px"),
        _number("resolution", tr_later("解像度"), 1, 500, 50),
        _number("position", tr_later("位置補正"), -500, 500, 25),
        _color("color", tr_later("色"), (0, 90, 180)),
    ),
)

#: フレアとレンズフレアの効き方
_FLARE_MANNER = SelectSpec("manner", tr_later("効き方"), _MANNERS, "native")

FLARE = SourceDefinition(
    kind="flare",
    label=tr_later("フレア"),
    parameters=(
        _number("size", tr_later("サイズ"), 0, 4000, 300, unit="px"),
        _number("ray_length", tr_later("光芒長さ"), 0, 1000, 85, unit="%"),
        _number("ray_count", tr_later("光芒数"), 0, 128, 35, step=1),
        _number("ray_strength", tr_later("光芒強さ"), 0, 1, 0.5, step=0.01),
        _number("ray_change", tr_later("光芒変化速度"), 0, 10, 0.2, step=0.01),
        _number("streak_length", tr_later("水平光芒"), 0, 8000, 800, unit="px"),
        _number("streak_height", tr_later("水平光芒高さ"), 0, 10, 0.1, step=0.01),
        _number("streak_count", tr_later("水平光芒数"), 0, 16, 1, step=1),
        _number("blink", tr_later("点滅"), 0, 1, 0, step=0.01),
        _color("color", tr_later("光芒色"), (153, 153, 255)),
        _FLARE_MANNER,
    ),
)

LENS_FLARE = SourceDefinition(
    kind="lens_flare",
    label=tr_later("レンズフレア"),
    parameters=(
        _number("direction_x", tr_later("方向 X"), -8000, 8000, 350, step=1, unit="px"),
        _number("direction_y", tr_later("方向 Y"), -8000, 8000, -300, step=1, unit="px"),
        _number("size", tr_later("サイズ"), 0, 4000, 230, unit="px"),
        _number("ray_strength", tr_later("光芒強さ"), 0, 1, 0.5, step=0.01),
        _number("ray_length", tr_later("光芒長さ"), 0, 10, 1.3, step=0.01),
        _number("ray_count", tr_later("光芒数"), 0, 128, 30, step=1),
        _number("ray_change", tr_later("光芒変化速度"), 0, 10, 1.1, step=0.01),
        _number("ring_strength", tr_later("虹輪強さ"), 0, 1, 0.6, step=0.01),
        _number("ring_scale", tr_later("虹輪拡大率"), 0, 10, 1.2, step=0.01),
        _number("halo_strength", tr_later("光輪強さ"), 0, 1, 0.15, step=0.01),
        _number("halo_scale", tr_later("光輪拡大率"), 0, 10, 1.0, step=0.01),
        _number("blink", tr_later("点滅"), 0, 1, 0.2, step=0.01),
        _color("color", tr_later("光芒色"), (255, 255, 255)),
        _FLARE_MANNER,
        _number("ray_scale", tr_later("光芒拡大率"), 0, 10, 1.1, step=0.01),
        _number("ring_open", tr_later("虹輪開閉率"), 0, 10, 1.1, step=0.01),
        _number("ring_count", tr_later("虹輪数"), 0, 5, 1, step=1),
        SelectSpec("halo_shape", tr_later("光輪の形"), _SHAPES, "circle"),
        _number("halo_angle", tr_later("光輪の角度"), -3600, 3600, 20, unit=_DEGREE),
        CheckSpec("halo_screen", tr_later("光輪をスクリーンで重ねる"), False),
    ),
    unused=_lens_flare_unused,
)

SCANLINES = SourceDefinition(
    kind="scanlines",
    label=tr_later("走査線"),
    parameters=(
        _number("strength", tr_later("濃さ"), 0, 100, 40, unit="%"),
        _number("line_width", tr_later("ライン幅"), 0, 500, 2, unit="px"),
        _number("gap", tr_later("間隔補正"), -500, 2000, 0, step=1, unit="px"),
        _color("color", tr_later("色"), (0, 0, 0)),
    ),
)

#: 風景の生成物と、それを描くシェーダ 並びは追加のメニューに出す順
_DRAWN: tuple[tuple[SourceDefinition, str], ...] = (
    (SNOW, _SNOW),
    (RAIN, _RAIN),
    (CLOUDS, _CLOUDS),
    (WATER, _WATER),
    (FLARE, _FLARE),
    (LENS_FLARE, _LENS_FLARE),
    (SCANLINES, _SCANLINES),
)

#: 時刻に比例して大きくなる量を、倍精度で巡らせる物（走査線は動かない）
_CLOCKS = {
    SNOW.kind: _snow_clock,
    RAIN.kind: _rain_clock,
    CLOUDS.kind: _clouds_clock,
    WATER.kind: _water_clock,
    FLARE.kind: _ray_clock,
    LENS_FLARE.kind: _ray_clock,
}

#: 風景の生成物（追加のメニューに出す順）
SCENERY: tuple[SourceDefinition, ...] = tuple(source for source, _ in _DRAWN)

_KINDS = frozenset(source.kind for source in SCENERY)
#: 生成物の種類ごとの、利用者が決める欄の名前 描くエフェクトへはこれだけを写す
_PUBLIC = {source.kind: frozenset(spec.name for spec in source.parameters) for source in SCENERY}


def drawing_kind(source_kind: str) -> str:
    """生成物 ``source_kind`` を描くエフェクトの種類"""
    return _DRAW_PREFIX + source_kind


def is_drawing(effect: Effect) -> bool:
    """風景を描く内部のエフェクトか 保存された物は描かない（:func:`with_scenery`）"""
    return effect.kind.startswith(_DRAW_PREFIX)


_VIGNETTE_PARAMETERS: tuple[ParameterSpec, ...] = (
    _number("blur", tr_later("ボケ"), 0, 500, 60),
    _number("light", tr_later("光量"), 0, 100, 90, unit="%"),
    _number("radius", tr_later("半径"), 0, 1000, 100),
    _number("boundary", tr_later("境界"), 0, 1000, 150),
    _number("color_shift", tr_later("色ずれ量"), 0, 1000, 0),
    CheckSpec("aspect", tr_later("縦横比補正（画面に合わせた楕円にする）"), False),
    SelectSpec("manner", tr_later("効き方"), _MANNERS, "native"),
    _number("light_power", tr_later("光の強さ"), 0, 60, 8),
)


def is_light(clip: Clip) -> bool:
    """AviUtl2 と同じ効き方の光（フレア・レンズフレア）を描くクリップか

    加算の時は下の絵へ光をそのまま足し（``BlendMode.ADD_LIGHT``）、グループ制御に積んだ効果は
    掛けない 標準の効き方は、今ある作品の見た目を守るため前の重ね方のまま
    効果の並びでなくクリップの中身で見る 台本を積むと、光は先に描いて絵として渡すので、
    並びからは描く効果が抜ける
    """
    source = clip.source
    if source is None or source.kind not in (FLARE.kind, LENS_FLARE.kind):
        return False
    return _FLARE_MANNER.coerce(source.params.get("manner")) == "aviutl"


def at_full_opacity(clip: Clip) -> Clip:
    """不透明度を 1 に戻した写し 描くための写しで不透明度を外す所はどこもこれを使う

    ``with_scenery`` は光の不透明度を描くエフェクトの中へ移す ``Clip.opacity`` だけを戻すと、光では
    薄さが残り、切り抜きの形や直前オブジェクトの写しが光と一緒に消える
    """
    return replace(
        clip,
        opacity=AnimatedValue(1.0),
        effects=tuple(
            replace(e, params={**e.params, LIGHT_OPACITY: AnimatedValue(1.0)})
            if is_drawing(e) and LIGHT_OPACITY in e.params
            else e
            for e in clip.effects
        ),
    )


def register_scenery() -> None:
    """生成物と描くシェーダを一覧へ登録する 何度呼んでも 1 回だけ"""
    if VIGNETTE in registry:
        return
    for source, shader in _DRAWN:
        source_registry.register(source)
        registry.register(
            EffectDefinition(
                kind=drawing_kind(source.kind),
                label=source.label,
                category=tr_later("生成"),
                parameters=(
                    *source.parameters,
                    _SPREAD_PEAK_SPEC,
                    _SPREAD_LIMIT_SPEC,
                    _CELL_SCALE_SPEC,
                )
                if source is RAIN
                else (*source.parameters, _LIGHT_OPACITY_SPEC)
                if source in (FLARE, LENS_FLARE)
                else source.parameters,
                fragment_shader=shader,
                # 雨は調べる升目が多いときに描画を分けて重ねる（:func:`rain_passes`）
                passes=_RAIN_PASS_CEILING if source is RAIN else 1,
                pass_count=rain_passes if source is RAIN else None,
                clock=_CLOCKS.get(source.kind),
                # 生成物の中から呼ぶ物 エフェクトの一覧に出すと、ふつうのクリップに掛けて
                # 絵が消える（描く物は自分の絵を読まずに上書きする）
                listed=False,
            )
        )
    registry.register(
        EffectDefinition(
            kind=VIGNETTE,
            label=tr_later("周辺ボケ光量"),
            category=tr_later("ぼかし"),
            parameters=_VIGNETTE_PARAMETERS,
            fragment_shader=_VIGNETTE,
            unused=_vignette_unused,
            passes=2,
            pass_count=_vignette_passes,
        )
    )


def is_scenery(clip: Clip) -> bool:
    """風景の生成物のクリップか"""
    return clip.source is not None and clip.source.kind in _KINDS


def with_scenery(
    clip: Clip, screen: tuple[int, int] = (1920, 1080), rain_passes_limit: int | None = None
) -> Clip:
    """風景の生成物なら、描くエフェクトをエフェクトの先頭に足したクリップを返す

    描く所をエフェクトにするのは、生成物の絵をシェーダで作る道がエフェクトにしか無いため
    先頭に置くので、利用者が積んだエフェクトは描いた絵に掛かる 種類が違えばそのまま返す
    識別子はクリップから決める 毎回変わると、エフェクトごとに覚えた物を作り直す

    クリップに保存されていた描くエフェクトは、どのクリップからも外す 一覧に出さない内部の
    描き方で、直接は足させない（AI の add_effect も断る） 配布のエイリアスやプリセットの中に
    書かれていると、読み込みや見本の配置ではそのまま入り、下の絵を読まずに上書きして元の絵が
    消える 雨なら描く回数の上限も付かず、プレビューを軽くする設定も効かない 描く所はここで
    足す物だけにする（書き出し・プレビュー・見本のどの道もここを通る）
    """
    if any(is_drawing(e) for e in (*clip.effects, *clip.after_effects)):
        clip = replace(
            clip,
            effects=tuple(e for e in clip.effects if not is_drawing(e)),
            after_effects=tuple(e for e in clip.after_effects if not is_drawing(e)),
        )
    source = clip.source
    if source is None or source.kind not in _KINDS:
        return clip
    # 写すのは利用者が決める欄だけ 描く回数の上限や拡散の山などの内部の欄は、書き出しか
    # プレビューかで描く側がここで決める ファイルに書かれた物を写すと、軽くする指定の無い
    # 書き出しでも保存された上限で雨の一部が描かれない
    public = _PUBLIC[source.kind]
    params: dict[str, ParamValue] = {
        name: value for name, value in source.params.items() if name in public
    }
    # 画面の大きさは雨の描画を分ける回数に使う 描く側の欄には無いので絵には効かない
    params[SCREEN_WIDTH] = int(screen[0])
    params[SCREEN_HEIGHT] = int(screen[1])
    if source.kind == RAIN.kind:
        # クリップの中で描くフレームを全部見る 補間の行き過ぎ（back の曲線）でキーの外へ出た
        # 値も入れないと、そのフレームで組の数や升目が変わり、筋が跳ぶ
        span = (0, max(clip.duration - 1, 0))
        params[SPREAD_PEAK] = AnimatedValue(
            _read(source.params, "spread", sign_free=True, span=span)
        )
        params[CELL_SCALE] = AnimatedValue(rain_cell_scale(params, span))
        if rain_passes_limit is not None:
            # プレビューで軽く描く 描く回数が上限を越える雨は拡散を狭める
            params[SPREAD_LIMIT] = AnimatedValue(rain_spread_limit(params, rain_passes_limit, span))
            params[PASS_LIMIT] = int(rain_passes_limit)
    if is_light(clip):
        # 重ねる時にもう一度掛けないよう、クリップの方は 1 にする グループ制御の不透明度と
        # フェードはこの後に掛かり、描いた絵を一律に薄める（AviUtl2 には無い掛け方）
        params[LIGHT_OPACITY] = clip.opacity
        clip = replace(clip, opacity=AnimatedValue(1.0))
    drawing = Effect(
        kind=drawing_kind(source.kind),
        params=params,
        id=EffectId(f"scenery:{clip.id}"),
    )
    return replace(clip, effects=(drawing, *clip.effects))
