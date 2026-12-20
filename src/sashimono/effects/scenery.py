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

from dataclasses import replace

from sashimono.core.i18n import tr_later
from sashimono.core.model import Clip, Effect, EffectId
from sashimono.effects.builtin import PRELUDE
from sashimono.effects.definition import EffectDefinition, registry
from sashimono.effects.sources import SourceDefinition, source_registry
from sashimono.effects.spec import CheckSpec, ColorSpec, ParameterSpec, TrackSpec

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

_RAIN = _shader(
    f"const int LAYERS = {_RAIN_LAYERS};\nconst int REACH_LIMIT = {_REACH_LIMIT};\n"
    + """
uniform float count;
uniform float speed;
uniform float direction;
uniform float spread;
uniform float depth;
uniform float streak_length;
uniform vec4 color;

void main() {
    vec2 p = scenery_point();
    vec2 half_size = scenery_half();
    float per_layer = max(count, 0.0) / float(LAYERS);
    if (per_layer < 0.01) { frag_color = vec4(0.0); return; }
    // AviUtl2 の方向 40 は縦から 16 度ほどの傾きの筋になった（grn01）
    float lean = atan(tan(radians(clamp(direction, -89.0, 89.0))) * 0.35);
    // 筋の向きがまっすぐ下になるよう回した座標で升目を切る 画面の縦で切ると、傾いた長い筋が
    // 横へ何十升も伸び、調べる升目の上限で尾が切れる（PR #652） 回せば、横へ伸びるのは
    // 拡散で 1 本ずつずれた分だけになる 粒は回した座標でも一様なので、数と散らばりは変わらない
    float lean_c = cos(lean);
    float lean_s = sin(lean);
    vec2 turned = vec2(p.x * lean_c + p.y * lean_s, -p.x * lean_s + p.y * lean_c);
    float area = 4.0 * half_size.x * half_size.y / per_layer;
    float alpha = 0.0;
    for (int layer = 0; layer < LAYERS; ++layer) {
        float z = (float(layer) + 0.5) / float(LAYERS);
        float scale = 1.0 / (1.0 + max(depth, 0.0) * z);
        // 速度 4 で奥行き 0 の筋が 1 フレーム 112 画素動いた（60fps grn05）
        float velocity = speed * 1680.0 * scale;
        // 長さ 4 の筋は 1 フレームに動く距離の 2.2 倍（grn05 の縦の筋の長さ 246 画素）
        float reach = max(streak_length * 0.55 * velocity / 60.0, 2.0 * scale + 1.0);
        // 筋が升目に収まるよう、縦に長い升目にする 1 升の面積は変えない（粒の数を保つ）
        float cell_h = max(sqrt(area), reach + 4.0);
        float cell_w = area / cell_h;
        vec2 cell = vec2(cell_w, cell_h);
        vec2 travel = vec2(0.0, -velocity * u_time);
        vec2 q = turned - travel + vec2(float(layer) * 211.3, float(layer) * 97.1);
        vec2 base = floor(q / cell);
        float width = 0.8 + 1.2 * scale;
        float bright = 0.35 * mix(0.55, 1.0, scale);
        // 縦は升目を筋より長くしたので隣まででよい 横は拡散で筋が傾いた分だけ調べる
        float most_tilt = min(radians(abs(spread)) * 0.175, 1.5707963);
        float across = reach * sin(most_tilt) + width + 1.0;
        int reach_x = min(int(floor(across / cell_w)) + 1, REACH_LIMIT);
        for (int dy = -1; dy <= 1; ++dy) {
            for (int ix = 0; ix <= 2 * REACH_LIMIT; ++ix) {
                if (ix > 2 * reach_x) break;
                int dx = ix - reach_x;
                vec2 c = base + vec2(float(dx), float(dy));
                float salt = float(layer) * 5.0 + 40.0;
                vec2 head = (c + vec2(scenery_rand(c, salt + 1.0), scenery_rand(c, salt + 2.0)))
                    * cell;
                float tilt = (scenery_rand(c, salt + 3.0) - 0.5) * radians(spread) * 0.35;
                vec2 along = vec2(sin(tilt), -cos(tilt));
                vec2 tail = head - along * reach;
                vec2 offset = q - tail;
                float t = clamp(dot(offset, along) / reach, 0.0, 1.0);
                float d = length(offset - along * reach * t);
                float cover = 1.0 - smoothstep(0.5 * width, 0.5 * width + 1.0, d);
                // 筋は尾が薄く、頭の手前で一番明るい（grn05 の縦の明るさの山）
                float body = smoothstep(0.0, 0.8, t) * (1.0 - smoothstep(0.92, 1.0, t));
                alpha = max(alpha, cover * body * bright);
            }
        }
    }
    frag_color = vec4(color.rgb, alpha * color.a);
}
"""
)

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
        _number("count", tr_later("個数"), 0, 20000, 1200, step=1),
        _number("speed", tr_later("速度"), 0, 100, 4),
        _number("direction", tr_later("方向"), -89, 89, 40, unit=_DEGREE),
        _number("spread", tr_later("拡散"), 0, 180, 20, unit=_DEGREE),
        _number("depth", tr_later("奥行き"), 0, 100, 10),
        _number("streak_length", tr_later("長さ"), 0, 100, 4),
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
                parameters=source.parameters,
                fragment_shader=shader,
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


def with_scenery(clip: Clip) -> Clip:
    """風景の生成物なら、描くエフェクトをエフェクトの先頭に足したクリップを返す

    描く所をエフェクトにするのは、生成物の絵をシェーダで作る道がエフェクトにしか無いため
    先頭に置くので、利用者が積んだエフェクトは描いた絵に掛かる 種類が違えばそのまま返す
    識別子はクリップから決める 毎回変わると、エフェクトごとに覚えた物を作り直す
    """
    source = clip.source
    if source is None or source.kind not in _KINDS:
        return clip
    drawing = Effect(
        kind=drawing_kind(source.kind),
        params=dict(source.params),
        id=EffectId(f"scenery:{clip.id}"),
    )
    return replace(clip, effects=(drawing, *clip.effects))
