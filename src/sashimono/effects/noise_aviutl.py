"""ノイズの AviUtl2 と同じ効き方（#598）

標準のノイズは画素ごとの粒を足す AviUtl2 のノイズは、絵の不透明度（または明るさ）に
0〜1 の模様を掛ける 模様は乱数なので画素までは合わせず、白い四角に描かせた絵の明るさの
平均と散らばり・度数分布・自己相関（粒の大きさ）で合わせた

測って分かった事（AviUtl2 v2.1.6a 白い四角 300 と 800 #598）

- 既定（Type1・周期 1）は大きさの違う模様を重ねたなめらかな雲 自己相関は 32 画素で 0.48、
  64 画素で 0.08 明るさは平均 0.51・散らばり 0.115
- 周期X・周期Y は模様の細かさ（3 で 3 倍細かい） 横だけ・縦だけも効く
- Type2 は雲の明るい筋（平均 0.66） Type3 は Type2 をちょうど反転した物
- Type4 は 1 画素ごとの粒 Type5 は 128 画素ごとの縦縞を雲で揺らした物（散らばり 0.35）
- Type6 は雲を細かい等高線の帯にした物
- 合成モード アルファ値と乗算 は不透明度に、明るさと乗算 は色に模様を掛ける（灰の板の上で
  前は透け、後は暗くなった）
- 強さ は模様の効き（50 で ``1 - 0.5 x (1 - 模様)``） しきい値 は模様のうち越えた分だけを残す
"""

from __future__ import annotations

from sashimono.core.i18n import tr_later

__all__ = ["NOISE_BLENDS", "NOISE_KINDS", "NOISE_MANNERS", "NOISE_SHADER_AVIUTL"]

#: 効き方 番号をシェーダへ渡すので、足すときは後ろへ
NOISE_MANNERS: tuple[tuple[str, str], ...] = (
    ("native", tr_later("標準")),
    ("aviutl", tr_later("AviUtl2 と同じ")),
)

#: ノイズの種類（AviUtl2 の名前のまま）
NOISE_KINDS: tuple[tuple[str, str], ...] = (
    ("type1", "Type1"),
    ("type2", "Type2"),
    ("type3", "Type3"),
    ("type4", "Type4"),
    ("type5", "Type5"),
    ("type6", "Type6"),
)

#: 合成モード
NOISE_BLENDS: tuple[tuple[str, str], ...] = (
    ("alpha", tr_later("アルファ値と乗算")),
    ("brightness", tr_later("明るさと乗算")),
)

#: AviUtl2 と同じ効き方の模様（標準のシェーダの前に置く）
NOISE_SHADER_AVIUTL = """
uniform int manner;
uniform float period_x;
uniform float period_y;
uniform int noise_type;
uniform int blend;
uniform float threshold;

// 周期 1 の模様のいちばん大きな升（画面の画素） 自己相関が 32 画素で半分になる大きさ
const float CLOUD_CELL = 96.0;

vec2 cloud_gradient(vec2 cell, float salt) {
    float turn = 6.28318530718 * hash(cell + vec2(salt * 0.731, salt * 1.379));
    return vec2(cos(turn), sin(turn));
}

// 勾配の乱数の模様 -0.7〜0.7 ほど
float cloud_layer(vec2 p, float salt) {
    vec2 i = floor(p);
    vec2 f = p - i;
    vec2 u = f * f * f * (f * (f * 6.0 - 15.0) + 10.0);
    float a = dot(cloud_gradient(i, salt), f);
    float b = dot(cloud_gradient(i + vec2(1.0, 0.0), salt), f - vec2(1.0, 0.0));
    float c = dot(cloud_gradient(i + vec2(0.0, 1.0), salt), f - vec2(0.0, 1.0));
    float d = dot(cloud_gradient(i + vec2(1.0, 1.0), salt), f - vec2(1.0, 1.0));
    return mix(mix(a, b, u.x), mix(c, d, u.x), u.y);
}

// 大きさの違う模様を半分ずつの重みで重ねた雲 散らばりがおよそ 1 になるよう割る
float cloud(vec2 p, float salt) {
    float sum = 0.0;
    float weight = 1.0;
    for (int octave = 0; octave < 6; ++octave) {
        sum += weight * cloud_layer(p, salt + float(octave) * 11.0);
        p = p * 2.0 + vec2(17.31, 9.17);
        weight *= 0.5;
    }
    return sum / 0.25;
}

// 0〜1 の模様 p は画面の画素（周期を掛けた後）
float aviutl_pattern(vec2 p, float salt) {
    vec2 q = p / CLOUD_CELL;
    if (noise_type == 3) {
        // 1 画素ごとの粒 縦の隣と 0.38、横の隣と 0.15 だけ似ていた（自己相関）ので、
        // 上と左の粒を少し混ぜる 度数分布も山の形になる
        vec2 cell = floor(p);
        float here = hash(cell + salt);
        float above = hash(cell + vec2(0.0, -1.0) + salt);
        float left = hash(cell + vec2(-1.0, 0.0) + salt);
        return (here + 0.48 * above + 0.15 * left) / 1.63;
    }
    float n = cloud(q, salt);
    // Type2 は平均 0.66・散らばり 0.14 Type3 はそのちょうど反転
    if (noise_type == 1) return clamp(0.843 - 0.217 * abs(n), 0.0, 1.0);
    if (noise_type == 2) return clamp(0.157 + 0.217 * abs(n), 0.0, 1.0);
    if (noise_type == 4) {
        // 128 画素ごとの縦縞を雲で揺らす 縦に 128 画素離れても 0.52 似ていた揺れの大きさ
        return 0.5 + 0.5 * sin(6.28318530718 * p.x / 128.0 + 0.8 * n);
    }
    // Type6 は雲の細かい帯 隣の画素と 0.65 似ていた帯の細かさ
    if (noise_type == 5) return 0.5 + 0.5 * sin(12.0 * n);
    return clamp(0.51 + 0.115 * n, 0.0, 1.0);
}

// 画面の画素 here での模様の効き（しきい値と強さを当てた後 1 は元のまま）
float aviutl_keep(vec2 here) {
    vec2 p = here * vec2(period_x, period_y);
    float n = aviutl_pattern(p, float(seed) * 7.13);
    float edge = clamp(threshold / 100.0, 0.0, 0.999);
    n = clamp((n - edge) / (1.0 - edge), 0.0, 1.0);
    return mix(1.0, n, clamp(strength / 100.0, 0.0, 1.0));
}

// 明るさと乗算 は見た目（sRGB）の明るさに掛ける
vec3 aviutl_encode(vec3 colour) {
    vec3 c = max(colour, 0.0);
    return mix(c * 12.92, 1.055 * pow(c, vec3(1.0 / 2.4)) - 0.055, step(0.0031308, c));
}
vec3 aviutl_decode(vec3 encoded) {
    return mix(encoded / 12.92, pow((encoded + 0.055) / 1.055, vec3(2.4)),
               step(0.04045, encoded));
}

vec4 aviutl_noise(vec4 color) {
    // 模様は絵の原点から画面の画素で数える 画質を落としても同じ所に同じ模様が出る
    vec2 here = (v_uv * u_size - object_origin()) / max(u_pixel_scale, 1e-3);
    // AviUtl2 の Y は下向き 上が正のまま数えると模様が上下に裏返る
    here.y = -here.y;
    // Type4 は 1 画素ごとの粒 画質を落とすと出力の 1 画素が等倍の何画素も覆うので、1 点だけ
    // 読むと縮めて書き出した絵より粒が濃く出る 覆う等倍の画素の結果を平均する
    // 雲の種類はなめらかなので 1 点で足り、読む数を増やさない
    int grid = 1;
    if (noise_type == 3 && u_pixel_scale < 0.99) {
        grid = int(clamp(floor(1.0 / max(u_pixel_scale, 0.125) + 0.5), 1.0, 8.0));
    }
    float span = 1.0 / max(u_pixel_scale, 1e-3);
    float kept = 0.0;
    for (int j = 0; j < 8; ++j) {
        if (j >= grid) break;
        for (int i = 0; i < 8; ++i) {
            if (i >= grid) break;
            vec2 offset = grid == 1 ? vec2(0.0)
                                    : ((vec2(i, j) + 0.5) / float(grid) - 0.5) * span;
            float keep = aviutl_keep(here + offset);
            kept += keep;
        }
    }
    float count = float(grid * grid);
    // 明るさと乗算 は掛けた結果を sRGB のまま平均してから 1 回だけ戻す 縮めて書き出した絵は
    // sRGB の値で平均されるので、リニアへ戻してから平均するとそれより明るく出る
    // 色は sRGB で効きの平均に比例するので、効きの平均を掛けるのと同じ
    if (blend == 1) {
        return vec4(aviutl_decode(aviutl_encode(color.rgb) * (kept / count)), color.a);
    }
    return vec4(color.rgb, color.a * kept / count);
}
"""
