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
import itertools
import logging
import math
from collections.abc import Mapping
from dataclasses import replace

from sashimono.core.i18n import tr_later
from sashimono.core.model import (
    AnimatedValue,
    Clip,
    Effect,
    EffectId,
    Interpolation,
    Keyframe,
    ParamValue,
)
from sashimono.effects.builtin import PRELUDE
from sashimono.effects.definition import EffectDefinition, registry
from sashimono.effects.sources import SourceDefinition, source_registry
from sashimono.effects.spec import (
    GPU_FLOAT_LIMIT,
    CheckSpec,
    ColorSpec,
    ParameterSpec,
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
float scenery_value_noise(vec3 p) {
    vec3 i = floor(p);
    vec3 f = fract(p);
    f = f * f * (3.0 - 2.0 * f);
    float n000 = scenery_rand(i.xy, i.z);
    float n100 = scenery_rand(i.xy + vec2(1.0, 0.0), i.z);
    float n010 = scenery_rand(i.xy + vec2(0.0, 1.0), i.z);
    float n110 = scenery_rand(i.xy + vec2(1.0, 1.0), i.z);
    float n001 = scenery_rand(i.xy, i.z + 1.0);
    float n101 = scenery_rand(i.xy + vec2(1.0, 0.0), i.z + 1.0);
    float n011 = scenery_rand(i.xy + vec2(0.0, 1.0), i.z + 1.0);
    float n111 = scenery_rand(i.xy + vec2(1.0, 1.0), i.z + 1.0);
    float a = mix(mix(n000, n100, f.x), mix(n010, n110, f.x), f.y);
    float b = mix(mix(n001, n101, f.x), mix(n011, n111, f.x), f.y);
    return mix(a, b, f.z);
}
// 細かさを重ねた揺らぎ 0..1 重ねる数が多いほど縁が細かく割れる
float scenery_fbm(vec3 p, int octaves) {
    float sum = 0.0;
    float weight = 0.5;
    float total = 0.0;
    for (int i = 0; i < 8; ++i) {
        if (i >= octaves) break;
        sum += scenery_value_noise(p) * weight;
        total += weight;
        p = p * 2.03 + vec3(17.0, 31.0, 0.0);
        weight *= 0.5;
    }
    return total > 0.0 ? sum / total : 0.5;
}
// 毎フレーム変わる明るさの揺れ 点滅の強さが 0 なら 1
float scenery_blink(float amount) {
    return 1.0 - clamp(amount, 0.0, 1.0) * hash(vec2(floor(u_frame) * 0.618, 7.0));
}
"""


def _shader(body: str) -> str:
    return PRELUDE + _COMMON + body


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
    + """
uniform float count;
uniform float speed;
uniform float direction;
uniform float sway_width;
uniform float sway_speed;
uniform float depth;
uniform float size;
uniform vec4 color;

void main() {
    vec2 p = scenery_point();
    vec2 half_size = scenery_half();
    float per_layer = max(count, 0.0) / float(LAYERS);
    if (per_layer < 0.01 || size <= 0.0) { frag_color = vec4(0.0); return; }
    // 1 層の粒を画面へ均して置く升目の一辺 升目 1 つに粒 1 つなので、画面の粒の数が個数になる
    float cell = sqrt(4.0 * half_size.x * half_size.y / per_layer);
    // AviUtl2 の方向 30 は縦から 23 度ほどの傾きで落ちた（gsn04） 角度そのままより浅い
    float lean = atan(tan(radians(clamp(direction, -89.0, 89.0))) * 0.73);
    vec2 heading = vec2(sin(lean), -cos(lean));
    float alpha = 0.0;
    for (int layer = 0; layer < LAYERS; ++layer) {
        // 粒は重なっても明るさの大きい方を取るので、一度 1 に届けば先を調べても変わらない
        // 粒の多い・大きく揺れる設定ほど早く届き、調べる升目の多さを打ち消す
        if (alpha >= 1.0) break;
        float z = (float(layer) + 0.5) / float(LAYERS);
        // 奥ほど小さく遅い 奥行き 15 で、手前の粒の面積に対する平均の面積が 1/16 ほど（gsn01）
        float scale = 1.0 / (1.0 + max(depth, 0.0) * z);
        // 半径はサイズ 15 で 10 画素 奥行き 0 の画面の平均の明るさ（gsn05 の 24.9）に合わせた
        float radius = size * 0.67 * scale;
        // 速度 8 で手前の粒が 1 秒に 900 画素落ちた（60fps で 1 フレーム 15 画素 gsn05）
        vec2 travel = heading * speed * 112.5 * scale * u_time;
        float sway = sway_width * 10.0 * scale;
        vec2 q = p - travel + vec2(float(layer) * 131.7, float(layer) * 71.3);
        vec2 base = floor(q / cell);
        // 粒の中心は自分の升目の中にあり、そこから左右へ sway、どの向きへも半径だけ広がる
        // 隣の升目より遠くは、その分の升目の数だけ調べる
        float r_reach = max(radius, 0.75);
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
                vec2 centre = (c + vec2(scenery_rand(c, salt + 1.0), scenery_rand(c, salt + 2.0)))
                    * cell;
                float phase = scenery_rand(c, salt + 3.0) * 6.2831853;
                centre.x += sin(u_time * sway_speed * 1.5 + phase) * sway;
                float d = length(q - centre);
                // 1 画素より小さい粒は面積の分だけ薄く描く 縮めて消すと奥の粒が見えなくなる
                float r = max(radius, 0.75);
                float peak = radius >= 0.75 ? 1.0 : (radius / 0.75) * (radius / 0.75);
                alpha = max(alpha, peak * (1.0 - smoothstep(0.35 * r, r, d)));
            }
        }
    }
    frag_color = vec4(color.rgb, alpha * color.a);
}
"""
)

_RAIN_LAYERS = 10

#: 雨の項目の上限 項目の範囲（:data:`RAIN`）とシェーダの収め方で同じ数を使う
_RAIN_COUNT_MAX = 20000.0
_RAIN_SPEED_MAX = 100.0
_RAIN_LENGTH_MAX = 100.0
_RAIN_DEPTH_MAX = 100.0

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
_CELL_SCALE_SPEC = TrackSpec(CELL_SCALE, tr_later("升目"), 1, 1e12, 1, pixels=False)

_RAIN = _shader(
    f"const int LAYERS = {_RAIN_LAYERS};\n"
    f"const int BUCKET_LIMIT = {_RAIN_BUCKETS};\n"
    f"const float DEV_CAP = {_RAIN_DEV_CAP!r};\n"
    f"const int COLUMNS = {_RAIN_COLUMNS};\n"
    f"const float COUNT_MAX = {_RAIN_COUNT_MAX!r};\n"
    f"const float SPEED_MAX = {_RAIN_SPEED_MAX!r};\n"
    f"const float LENGTH_MAX = {_RAIN_LENGTH_MAX!r};\n"
    f"const float DEPTH_MAX = {_RAIN_DEPTH_MAX!r};\n"
    + """
uniform float count;
uniform float speed;
uniform float direction;
uniform float spread;
uniform float depth;
uniform float streak_length;
uniform float spread_peak;
uniform float spread_limit;
uniform float cell_scale;
uniform vec4 color;

// 項目の範囲へ収めた値（:func:`_tidy` と同じ） 描く回数の見積もりは範囲の中の値で数えるので、
// 範囲の外の値をそのまま使うと、見積もりより多い列を調べることになり筋が欠ける
float rain_count;
float rain_speed;
float rain_length;
float rain_depth;

// 角度 a だけ戻した座標（a の向きがまっすぐ下になる）
vec2 rain_turn(vec2 v, float a) {
    float c = cos(a);
    float s = sin(a);
    return vec2(v.x * c + v.y * s, -v.x * s + v.y * c);
}

// 1 層の形 組の数・升目・1 画素が横に調べる升目の数（:func:`rain_passes` と同じ式）
struct RainLayer {
    float scale;
    float velocity;
    float reach;
    float width;
    int buckets;
    vec2 cell;
    int need;
};

RainLayer rain_layer(int layer, float area, float dev, float dev_peak) {
    RainLayer l;
    float z = (float(layer) + 0.5) / float(LAYERS);
    l.scale = 1.0 / (1.0 + rain_depth * z);
    // 速度 4 で奥行き 0 の筋が 1 フレーム 112 画素動いた（60fps grn05）
    l.velocity = rain_speed * 1680.0 * l.scale;
    // 長さ 4 の筋は 1 フレームに動く距離の 2.2 倍（grn05 の縦の筋の長さ 246 画素）
    l.reach = max(rain_length * 0.55 * l.velocity / 60.0, 2.0 * l.scale + 1.0);
    l.width = 0.8 + 1.2 * l.scale;
    // 組の数はクリップの中で一番大きい拡散で決める（拡散を動かしても升目と乱数が変わらない）
    // 調べる升目の数（組の数 x 横の升目の数）が一番少ない物を 2 の累乗から選ぶ
    float best = 1e30;
    l.buckets = 1;
    for (int k = 1; k <= BUCKET_LIMIT; k *= 2) {
        float group_area = area * float(k);
        float h = max(sqrt(group_area), l.reach + 4.0);
        float w = group_area / h;
        float across = l.reach * sin(dev_peak / float(k)) + l.width + 1.0;
        float cost = float(k) * (2.0 * (floor(across / w) + 1.0) + 1.0);
        if (cost < best) {
            best = cost;
            l.buckets = k;
        }
    }
    float group_area = area * float(l.buckets);
    float cell_h = max(sqrt(group_area), l.reach + 4.0);
    l.cell = vec2(group_area / cell_h, cell_h);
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
    float per_layer = rain_count / float(LAYERS);
    if (per_layer < 0.01) { frag_color = vec4(color.rgb, alpha); return; }
    // AviUtl2 の方向 40 は縦から 16 度ほどの傾きの筋になった（grn01）
    float lean = atan(tan(radians(clamp(direction, -89.0, 89.0))) * 0.35);
    // 拡散は 1 本ずつの傾きを lean の周りに一様に散らす（片側の幅 dev）
    // プレビューで軽く描くときは、拡散を spread_limit で止める（書き出しは 180 で止めない）
    float limit = min(abs(spread_limit), 180.0);
    float wanted = min(min(abs(spread), 180.0), limit);
    float peak = min(max(min(abs(spread_peak), 180.0), wanted), limit);
    float dev_peak = min(radians(peak) * 0.175, DEV_CAP);
    float dev = min(radians(wanted) * 0.175, dev_peak);
    // 描く回数が上限を越える雨は升目を広げて描く（:func:`rain_cell_scale`）
    float area = 4.0 * half_size.x * half_size.y / per_layer * max(cell_scale, 1.0);
    float diagonal = length(half_size) * 2.0;
    // この描画が受け持つ升目の列（層・組・横の位置を通しで数えた番号）
    int first = u_pass * COLUMNS;
    int last = first + COLUMNS;
    int start = 0;
    float found = 0.0;
    for (int layer = 0; layer < LAYERS; ++layer) {
        RainLayer l = rain_layer(layer, area, dev, dev_peak);
        int span = 2 * l.need + 1;
        int columns = l.buckets * span;
        int lo = max(first, start);
        int hi = min(last, start + columns);
        start += columns;
        if (lo >= hi) continue;
        float band = 2.0 * dev / float(l.buckets);
        // 縦は升目を絵の外へ出るまでの長さで巡らせる 動いた分を巡らせないと、時間とともに
        // 座標が大きくなり、拡散を動かして組を回したときに筋が大きく跳ぶ
        float rows = ceil((diagonal + l.reach) / l.cell.y) + 2.0;
        float travel = mod(l.velocity * u_time, rows * l.cell.y);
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
            vec2 q = rain_turn(p, lean + centre) + vec2(0.0, travel);
            vec2 base = floor(q / l.cell);
            float bucket_salt = salt + float(b) * 0.37;
            for (int dy = -1; dy <= 1; ++dy) {
                vec2 c = base + vec2(float(dx), float(dy));
                vec2 key = vec2(c.x, mod(c.y, rows));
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


#: 行き過ぎる曲線の形を調べる点の数 曲線の形ごとに 1 度だけ調べて覚える
_CURVE_SAMPLES = 1024
_CURVE_SLACK = 1e-6


@functools.lru_cache(maxsize=256)
def _curve_range(
    interpolation: Interpolation,
    control_points: tuple[float, float, float, float] | None,
    curve: str,
) -> tuple[float, float]:
    """この補間で 0 から 1 へ動くときに取る値の幅（行き過ぎを含む）

    曲線の形はキーの値や区間の長さによらないので、形ごとに 1 度だけ調べて覚える
    直線と保持は端の値の間に収まる 曲線（``back`` ``elastic`` やベジェ）は決まった数の点で
    読み、端の 0 と 1 も入れる
    """
    if interpolation in (Interpolation.LINEAR, Interpolation.HOLD):
        return 0.0, 1.0
    shape = AnimatedValue(
        keyframes=(
            Keyframe(
                frame=0,
                value=0.0,
                interpolation=interpolation,
                control_points=control_points,
                curve=curve,
            ),
            Keyframe(frame=_CURVE_SAMPLES, value=1.0),
        )
    )
    values = [shape.at(step) for step in range(_CURVE_SAMPLES + 1)]
    # 点の間の山は、どの曲線でも 1e-7 より低い（20 万点で読んだ山と比べた） 少し広げて
    # 整数のフレームがたまたま山の頂に当たっても幅の外へ出ないようにする
    return min(0.0, *values) - _CURVE_SLACK, max(1.0, *values) + _CURVE_SLACK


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
    描くフレームと食い違う フレームごとに読むと、長いクリップに多くのキーがあるときに
    フレームの数 x キーの数の手間になり、プレビューの初めの 1 枚が待たされる
    キーの区間を 1 度ずつ辿り、区間ごとに曲線の形の幅（:func:`_curve_range`）から端を出す
    手間はキーの数に比例し、区間の長さによらない 曲線の幅は連続した曲線の幅なので、
    整数のフレームで描く値はその中に収まる
    """
    if not value.keyframes:
        return _tidy(value.static, spec, sign_free=sign_free)
    start, end = span
    # キーの外は端の値のまま動かない クリップの両端の値で、キーの外の分を受け持つ
    found = [
        _bound(value.at(start), value.at(start), spec, lowest, sign_free),
        _bound(value.at(end), value.at(end), spec, lowest, sign_free),
    ]
    for left, right in itertools.pairwise(value.keyframes):
        if right.frame < start or left.frame > end:
            continue
        bottom, top = _curve_range(left.interpolation, left.control_points, left.curve)
        change = right.value - left.value
        ends = (left.value + change * bottom, left.value + change * top)
        found.append(_bound(min(ends), max(ends), spec, lowest, sign_free))
    return min(found) if lowest else max(found)


def _rain_spec(name: str) -> TrackSpec:
    for spec in (*RAIN.parameters, _SPREAD_PEAK_SPEC, _SPREAD_LIMIT_SPEC, _CELL_SCALE_SPEC):
        if spec.name == name and isinstance(spec, TrackSpec):
            return spec
    raise KeyError(name)


def _read(
    params: Mapping[str, ParamValue],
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


def _screen(params: Mapping[str, ParamValue], name: str, default: int) -> int:
    value = params.get(name)
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return default


@functools.lru_cache(maxsize=1024)
def _rain_columns_of(
    width: int,
    height: int,
    count: float,
    speed: float,
    length: float,
    depth: float,
    spread: float,
    peak: float,
    cell_scale: float,
) -> int:
    """雨を描くのに 1 画素が調べる升目の列の数 シェーダの ``rain_layer`` と同じ式

    値は :func:`_tidy` で整えた物を受ける どれも有限で、範囲の中に収まっている
    """
    per_layer = count / _RAIN_LAYERS
    if per_layer < 0.01:
        return 0
    dev = min(math.radians(spread) * 0.175, _RAIN_DEV_CAP)
    dev_peak = min(math.radians(max(peak, spread)) * 0.175, _RAIN_DEV_CAP)
    area = width * height / per_layer * max(cell_scale, 1.0)
    total = 0
    for layer in range(_RAIN_LAYERS):
        scale = 1.0 / (1.0 + depth * (layer + 0.5) / _RAIN_LAYERS)
        velocity = speed * 1680.0 * scale
        reach = max(length * 0.55 * velocity / 60.0, 2.0 * scale + 1.0)
        line = 0.8 + 1.2 * scale
        best = math.inf
        columns = 0
        k = 1
        while k <= _RAIN_BUCKETS:
            group_area = area * k
            cell_w = group_area / max(math.sqrt(group_area), reach + 4.0)
            cost = k * (
                2.0 * (math.floor((reach * math.sin(dev_peak / k) + line + 1.0) / cell_w) + 1.0)
                + 1.0
            )
            if cost < best:
                best = cost
                # シェーダは +1 で数える 1 つ多く取るのは、float の丸めで境目の列が
                # 1 つ増えたときに受け持ちの無い列を作らないため
                need = math.floor((reach * math.sin(dev / k) + line + 1.0) / cell_w) + 2
                columns = k * (2 * need + 1)
            k *= 2
        total += columns
    return total


def _passes_of_columns(columns: int) -> int:
    return max(math.ceil(columns / _RAIN_COLUMNS), 1)


def _rain_numbers(
    params: Mapping[str, ParamValue], span: tuple[int, int] | None = None
) -> tuple[int, int, float, float, float, float, float, float, float]:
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
def _spread_limit_of(
    numbers: tuple[int, int, float, float, float, float, float, float, float], passes: int
) -> float:
    width, height, count, speed, length, depth, spread, peak, cell_scale = numbers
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
def _cell_scale_of(
    numbers: tuple[int, int, float, float, float, float, float, float, float],
) -> float:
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
    width, height, count, speed, length, _, spread, _, _ = numbers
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
uniform float speed;
uniform float direction;
uniform float density;
uniform float tilt;
uniform float aerial;
uniform float detail;
uniform float change_speed;
uniform float resolution;
uniform vec4 color;

void main() {
    vec2 p = scenery_point();
    vec2 half_size = scenery_half();
    float unit = half_size.y / 540.0;
    float x = p.x / half_size.x;
    float from_top = half_size.y - p.y;
    // 傾き 0 で地平線は上から 728 画素（端は 674）、傾き 60 で画面の下を越えた（gcl04）
    float horizon = (728.0 + 6.0 * tilt) * unit - (54.0 + 1.9 * tilt) * unit * x * x;
    float above = horizon - from_top;
    if (above <= 0.0) { frag_color = vec4(0.0); return; }
    vec2 ground = plane_point(p / unit, horizon / unit, above / unit, resolution);
    float heading = radians(direction);
    vec2 wind = vec2(sin(heading), cos(heading)) * speed * 0.3 * u_time;
    int octaves = int(clamp(detail, 1.0, 8.0));
    float n = scenery_fbm(vec3(ground * 0.12 + wind, u_time * change_speed * 0.3), octaves);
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
uniform float speed;
uniform float direction;
uniform float ripple;
uniform float tilt;
uniform float ripple_width;
uniform float ripple_position;
uniform float ripple_speed;
uniform float horizon_blur;
uniform float resolution;
uniform vec4 color;

void main() {
    vec2 p = scenery_point();
    vec2 half_size = scenery_half();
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
    float heading = radians(direction);
    vec2 flow = vec2(sin(heading), cos(heading)) * speed * 0.3 * u_time;
    float n = scenery_fbm(vec3(ground * vec2(0.08, 0.3) + flow, u_time * 0.2), 4);
    // 波紋は手前の 1 点から広がる輪 波紋位置は手前からの距離、波紋幅は輪の間隔
    vec2 centre = vec2(0.0, 600.0 * 600.0 / max(ripple_position, 1.0)) / max(resolution, 1.0);
    float rings = sin(length(ground - centre) * 6.2831853 / max(ripple_width, 0.5)
                      - u_time * ripple_speed * 0.3);
    n += rings * clamp(ripple, 0.0, 100.0) * 0.0015;
    // 水の色の 0.41 倍に明るさ 0.267 を足した色（sRGB）になった 白でも青でも同じ式で
    // 平均が合う（gwt02 は R 68 G 105 B 142、gwt05 は 173）
    vec3 tint = scenery_to_srgb(color.rgb) * 0.41 + vec3(0.267 + (n - 0.5) * 0.35);
    frag_color = vec4(scenery_to_linear(tint), edge * color.a);
}
"""
)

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
float scenery_rays(vec2 d, float count, float reach, float change) {
    float r = length(d);
    if (r < 0.5 || reach <= 0.0) return 0.0;
    float angle = atan(d.y, d.x);
    float sum = 0.0;
    int n = int(clamp(count, 0.0, 128.0));
    for (int i = 0; i < 128; ++i) {
        if (i >= n) break;
        float a = scenery_rand(vec2(float(i), 3.0), 11.0) * 6.2831853
            + u_time * change * (scenery_rand(vec2(float(i), 5.0), 13.0) - 0.5);
        float len = reach * mix(0.4, 1.0, scenery_rand(vec2(float(i), 7.0), 17.0));
        float across = r * abs(sin(angle - a));
        if (cos(angle - a) <= 0.0) continue;
        sum += exp(-across * across * 0.5) * max(1.0 - r / len, 0.0);
    }
    return clamp(sum, 0.0, 1.0);
}
"""

_FLARE = _shader(
    _GLOW
    + """
uniform float size;
uniform float ray_length;
uniform float ray_count;
uniform float ray_strength;
uniform float ray_change;
uniform float streak_length;
uniform float streak_height;
uniform float streak_count;
uniform float blink;
uniform vec4 color;

void main() {
    vec2 p = scenery_point();
    float r = length(p);
    float glow = scenery_glow(r, size, 0.45);
    // 芯は白く、外へ行くほど光芒色になる サイズの半分の半径で光芒色になりきった（gfl02）
    float tint = clamp(r / max(0.5 * size, 1.0), 0.0, 1.0);
    vec3 srgb = mix(vec3(1.0), scenery_to_srgb(color.rgb), tint);
    vec4 result = vec4(scenery_to_linear(srgb), glow);
    float rays = scenery_rays(p, ray_count, size * ray_length * 0.01, ray_change)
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
    _GLOW
    + """
uniform float direction_x;
uniform float direction_y;
uniform float size;
uniform float ray_strength;
uniform float ray_length;
uniform float ray_count;
uniform float ray_change;
uniform float ring_strength;
uniform float ring_scale;
uniform float halo_strength;
uniform float halo_scale;
uniform float blink;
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

void main() {
    vec2 p = scenery_point();
    float s = max(size, 1.0);
    float r = length(p);
    vec4 result = vec4(color.rgb, scenery_glow(r, s, 0.4));
    float rays = scenery_rays(p, ray_count, s * ray_length * 0.8, ray_change)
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

// 事前乗算で読む 外は透明
vec4 vignette_read(vec2 pixel) {
    vec2 uv = pixel / u_size;
    if (uv.x < 0.0 || uv.x > 1.0 || uv.y < 0.0 || uv.y > 1.0) return vec4(0.0);
    return premul(texture(u_texture, uv));
}

void main() {
    vec2 pixel = v_uv * u_size;
    vec2 centre = 0.5 * u_size;
    float scale = max(u_pixel_scale, 1e-4);
    vec2 p = (pixel - centre) / scale;
    vec2 half_size = centre / scale;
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
        _color("color", tr_later("色"), (0, 90, 180)),
    ),
)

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
    ),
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

#: 風景の生成物（追加のメニューに出す順）
SCENERY: tuple[SourceDefinition, ...] = tuple(source for source, _ in _DRAWN)

_KINDS = frozenset(source.kind for source in SCENERY)


def drawing_kind(source_kind: str) -> str:
    """生成物 ``source_kind`` を描くエフェクトの種類"""
    return _DRAW_PREFIX + source_kind


_VIGNETTE_PARAMETERS: tuple[ParameterSpec, ...] = (
    _number("blur", tr_later("ボケ"), 0, 500, 60),
    _number("light", tr_later("光量"), 0, 100, 90, unit="%"),
    _number("radius", tr_later("半径"), 0, 1000, 100),
    _number("boundary", tr_later("境界"), 0, 1000, 150),
    _number("color_shift", tr_later("色ずれ量"), 0, 1000, 0),
    CheckSpec("aspect", tr_later("縦横比補正（画面に合わせた楕円にする）"), False),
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
                else source.parameters,
                fragment_shader=shader,
                # 雨は調べる升目が多いときに描画を分けて重ねる（:func:`rain_passes`）
                passes=_RAIN_PASS_CEILING if source is RAIN else 1,
                pass_count=rain_passes if source is RAIN else None,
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
    """
    source = clip.source
    if source is None or source.kind not in _KINDS:
        return clip
    # 画面の大きさは雨の描画を分ける回数に使う 描く側の欄には無いので絵には効かない
    params: dict[str, ParamValue] = dict(source.params)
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
    drawing = Effect(
        kind=drawing_kind(source.kind),
        params=params,
        id=EffectId(f"scenery:{clip.id}"),
    )
    return replace(clip, effects=(drawing, *clip.effects))
