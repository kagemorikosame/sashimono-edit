"""グローの効き方（標準と、AviUtl2 のグロー・発光と同じ効き方 #597）

標準の効き方は前からのまま（明るい所をガウスでぼかして足す） AviUtl2 から読んだグローと発光は、
AviUtl2 に点と四角を描かせて測った効き方で描く 既にある作品の見た目を変えないよう、効き方は
欄（``manner``）で選び、既定は標準にする 読み込みだけが AviUtl2 の効き方を選ぶ

測って分かった事（AviUtl2 v2.1.6a 半径 6 の白い点と 100 の白い四角 #597）

- どちらも sRGB の値のまま足す 強さを 40 から 100 にすると、光の明るさ（sRGB の値）がちょうど
  2.5 倍になった
- しきい値は光の元の明るさを決める 白い点でしきい値 80・50・0 の光は 1 : 2.5 : 5 で、
  ``1 - しきい値`` に比例した グローは色の成分ごとにしきい値を越えたかだけを見る（橙の升から
  黄の光が出た） 形状 通常 と 発光 は色を保つ
- グローのクロスは、点から角度の向きへ伸びる片側の光の筋を本数ぶん並べた物 筋の明るさは
  根元から先へまっすぐ落ちる（三角の重み） 届く長さは 拡散 の 0.875 倍 筋の明るさは長さで
  割られ、拡散 100 は 50 の半分の明るさで倍まで届いた 本数を変えても 1 本の明るさは同じ
- 比率 は 1 本おきの筋の長さ（%） 角度 は 1 本目の筋の向きを真上から時計回りに回す
  ライン は クロス(4本) の 2 本目と 4 本目だけ（比率で縮む方）
- ぼかし は光の元を箱の形でぼかす（50 で点の周りに四角い薄い靄が出た）
- 形状 通常 は丸い光 σ が 拡散 の 0.26 倍のガウスでよく合った（明るさの差の二乗平均 2〜4）
- 光成分のみ は光だけを描き、光は強さの分だけさらに暗い（どこでも 0.39 倍 強さ 40）
- 発光 は大きさの違う 4 つのガウス（σ が 拡散 の 1/16・1/8・1/4・1/2）を同じ重みで足した形で
  よく合った（四角の周りの差の二乗平均 0.4） 強さ 200 は 100 の 4 倍ほど光ったので、強さが
  100 を越えると 2 乗で効く

4 つのガウスは 1 つずつ 2 方向に分けて畳み、パスの間で前の結果に足し直して重ねる
（:data:`LIGHT_STEPS`） 2 次元のまま畳むと半径の 2 乗の手間が掛かる
"""

from __future__ import annotations

from collections.abc import Mapping

from sashimono.core.i18n import tr_later
from sashimono.core.model import ParamValue

__all__ = [
    "GLOW_MANNERS",
    "GLOW_SHADER",
    "GLOW_SHAPES",
    "LIGHT_STEPS",
    "glow_passes",
]

#: 効き方 ``(識別子, 表示名)`` 並びの番号をシェーダへ渡すので、足すときは後ろへ
GLOW_MANNERS: tuple[tuple[str, str], ...] = (
    ("native", tr_later("標準")),
    ("aviutl_glow", tr_later("AviUtl2 のグロー")),
    ("aviutl_light", tr_later("AviUtl2 の発光")),
)

#: AviUtl2 のグローの形状 識別子・表示名・筋の本数（0 は丸い光 通常）
GLOW_SHAPES: tuple[tuple[str, str, int], ...] = (
    ("normal", tr_later("通常"), 0),
    ("cross4", tr_later("クロス(4本)"), 4),
    ("cross6", tr_later("クロス(6本)"), 6),
    ("cross8", tr_later("クロス(8本)"), 8),
    ("cross10", tr_later("クロス(10本)"), 10),
    ("cross12", tr_later("クロス(12本)"), 12),
    ("line", tr_later("ライン"), 2),
)

#: 発光の 4 つのガウスを重ねる畳み方の σ（いちばん小さい σ を 1 とする）
#: パス k の後の絵は ``光の元 + ガウス(σ_k) * 前の絵`` 最後に光の元を引くと、後ろから足した
#: σ の 2 乗の和が 1・4・16・64（σ が 1・2・4・8）のガウスが 1 つずつ残る
LIGHT_STEPS: tuple[float, ...] = (48.0**0.5, 12.0**0.5, 3.0**0.5, 1.0)


def glow_passes(params: Mapping[str, ParamValue]) -> int:
    """効き方ごとのパスの数 標準 2・グローのクロス 3・グローの通常 4・発光 8"""
    manner = params.get("manner", "native")
    if manner == "aviutl_light":
        return 2 * len(LIGHT_STEPS)
    if manner == "aviutl_glow":
        return 4 if params.get("shape", "cross4") == "normal" else 3
    return 2


#: グローのシェーダの本体（PRELUDE の後ろに付く） 標準の効き方は前からの式のまま
GLOW_SHADER = """
uniform float threshold;
uniform float intensity;
uniform float radius;
uniform float spread;
uniform bool tinted;
uniform vec4 tint;
uniform int manner;
uniform int shape;
uniform float angle;
uniform float ratio;
uniform float blur;
uniform bool light_only;

// AviUtl2 の光は sRGB の値のまま足す（強さと光の明るさが sRGB で比例した）
vec3 glow_encode(vec3 c) {
    c = max(c, 0.0);
    return mix(c * 12.92, 1.055 * pow(c, vec3(1.0 / 2.4)) - 0.055, step(0.0031308, c));
}
vec3 glow_decode(vec3 c) {
    c = max(c, 0.0);
    return mix(c / 12.92, pow((c + 0.055) / 1.055, vec3(2.4)), step(0.04045, c));
}

// 筋の向きの数 0 は丸い光
int ray_count() {
    if (shape == 0) return 0;
    if (shape == 6) return 2;
    return 2 + 2 * shape;
}

// 光の元の色 sRGB の値（事前乗算）
vec3 light_colour(vec4 c) {
    vec3 s = glow_encode(c.rgb);
    float edge = clamp(threshold, 0.0, 1.0);
    float lift = 1.0 - edge;
    if (manner == 1 && shape != 0) {
        // グローのクロスは成分ごとに越えたかだけを見る 越えた成分は 1 - しきい値
        // ちょうどしきい値の値（8 ビットで丸まった 204 など）を越えた側へ倒さないよう、
        // 半段の遊びを持つ
        return step(vec3(edge + 0.5 / 255.0), s) * lift * c.a;
    }
    float luma = dot(s, vec3(0.299, 0.587, 0.114));
    if (manner == 1) {
        // 通常 は色を持たない白い光（橙・灰・青の升の光がどれも同じ白になった）
        return vec3(step(edge + 0.5 / 255.0, luma) * lift * c.a);
    }
    // 発光 は色を保ったまま、明るさがしきい値を越えた分だけ光る
    return s * max(luma - edge, 0.0) * c.a;
}

// 光の元 sRGB の値（事前乗算） a は元の不透明度（光の届く所の不透明度を決める）
vec4 light_source(vec2 uv) {
    vec4 c = texture(u_source, uv);
    return vec4(light_colour(c), c.a);
}

// 光を元の絵へ足す 光は sRGB の事前乗算の値 limit は光の明るさの上限
// AviUtl2 のグローは透明な所へ伸びた光を、元の不透明度を光と同じ形で広げた値で止める
// 不透明な黒の上の白い四角の光は点から測った式どおりだったが、周りが透明な図形の四角では
// 0.46 倍（どの大きさでも） 不透明度を広げた値で止めるとこの差が出る（#597）
// 上限は明るさを止めるだけで、出す不透明度には使わない 使うと光の無い所まで不透明な黒になり、
// 下のトラックを隠す（強さ 0 でも図形の周りに黒い縁が付いた）
vec4 add_light(vec3 halo, float limit) {
    if (tinted) halo = glow_encode(tint.rgb) * dot(halo, vec3(0.299, 0.587, 0.114));
    halo = min(halo, vec3(clamp(limit, 0.0, 1.0)));
    vec4 base = texture(u_source, v_uv);
    vec3 lit;
    float alpha;
    // 光成分のみ はグローだけの項目 発光では欄を隠すので、残った値で元の絵を消さない
    if (light_only && manner == 1) {
        // 光成分のみ の光は強さの分だけさらに暗い（どこでも強さ倍 #597）
        lit = min(halo * (intensity / 100.0), vec3(1.0));
        alpha = max(max(lit.r, lit.g), lit.b);
    } else {
        lit = min(glow_encode(base.rgb) * base.a + halo, vec3(1.0));
        // 光は足し込む明るさなので、不透明度は元の不透明度と光のいちばん明るい成分の大きい方
        // 黒の上に重ねた色（lit）は変わらず、光の無い透明な所は透明のまま残る
        alpha = max(base.a, max(max(lit.r, lit.g), lit.b));
    }
    if (alpha <= 0.5 / 255.0) return vec4(0.0);
    return vec4(glow_decode(lit / alpha), alpha);
}

// 1 方向のガウス 広い σ は間を空けて読む（読む数を 2 x 128 までに抑える）
vec4 gauss1d(vec2 direction, float sigma, bool from_source) {
    if (sigma < 0.3) return from_source ? light_source(v_uv) : texture(u_texture, v_uv);
    float reach = ceil(3.0 * sigma);
    float stride = max(1.0, reach / 128.0);
    vec2 step = direction / u_size;
    vec4 sum = vec4(0.0);
    float total = 0.0;
    for (float t = -reach; t <= reach; t += stride) {
        float w = exp(-0.5 * t * t / (sigma * sigma));
        vec2 uv = v_uv + step * t;
        sum += (from_source ? light_source(uv) : texture(u_texture, uv)) * w;
        total += w;
    }
    return sum / max(total, 1e-6);
}

// 箱の形のぼかし（AviUtl2 のグローの ぼかし）
// 半分の幅は欄の上限（200）で切る キーフレームの値は範囲で切られずに届くので、
// 切らないと桁外れの値で 1 画素に何万回も読み、GPU が止まる 幅は画質の倍率を掛けた後の
// 値で届くので、上限にも同じ倍率を掛ける 掛けないと 1/2 画質で切った広がりが書き出しの倍になる
vec4 box1d(vec2 direction, float half_width, bool from_source) {
    float widest = 200.0 * max(u_pixel_scale, 1e-3);
    int reach = int(floor(clamp(half_width, 0.0, widest) + 0.5));
    vec2 step = direction / u_size;
    vec4 sum = vec4(0.0);
    for (int i = -reach; i <= reach; ++i) {
        vec2 uv = v_uv + step * float(i);
        sum += from_source ? light_source(uv) : texture(u_texture, uv);
    }
    return sum / float(2 * reach + 1);
}

// クロスの筋 点から 1 本目は真上を 角度 だけ時計回りに回した向き 1 本おきに 比率 で縮む
vec4 cross_rays() {
    int count = ray_count();
    float full = 0.875 * spread;
    vec4 sum = vec4(0.0);
    for (int k = 0; k < count; ++k) {
        bool short_ray = shape == 6 || (k % 2) == 1;
        float reach = full * (short_ray ? clamp(ratio / 100.0, 0.0, 10.0) : 1.0);
        if (reach < 0.5) continue;
        float spoke = shape == 6 ? 180.0 - angle + 180.0 * float(k)
                                 : 90.0 - angle + 360.0 * float(k) / float(count);
        vec2 toward = vec2(cos(radians(spoke)), sin(radians(spoke)));
        // 光は元から筋の向きへ伸びる ここへ届く光は筋の逆向きの所から来る
        float stride = max(1.0, reach / 96.0);
        vec4 ray = vec4(0.0);
        for (float t = 0.0; t <= reach; t += stride) {
            ray += texture(u_texture, v_uv - toward * t / u_size) * (1.0 - t / reach) * stride;
        }
        sum += ray / reach;
    }
    return sum;
}

void main() {
    if (manner == 0) {
        vec2 direction = u_pass == 0 ? vec2(1.0, 0.0) : vec2(0.0, 1.0);

        if (u_pass == 0) {
            // 明るい部分だけを抜き出してから、横方向にぼかす
            float sigma = max(radius * 0.5, 0.5);
            vec2 step = direction / u_size;
            vec4 sum = vec4(0.0);
            float total = 0.0;
            int taps = int(min(radius, 96.0));
            for (int i = -taps; i <= taps; ++i) {
                float w = exp(-0.5 * float(i * i) / (sigma * sigma));
                vec4 c = texture(u_texture, v_uv + step * float(i));
                float luma = dot(c.rgb, LUMA);
                float keep = smoothstep(threshold, threshold + 0.1, luma);
                sum += vec4(c.rgb * c.a * keep, c.a * keep) * w;
                total += w;
            }
            frag_color = sum / max(total, 0.0001);
            return;
        }

        // 縦方向にぼかしてから、元の絵へ加算する
        float sigma = max(radius * 0.5, 0.5);
        vec2 step = direction / u_size;
        vec4 sum = vec4(0.0);
        float total = 0.0;
        int taps = int(min(radius, 96.0));
        for (int i = -taps; i <= taps; ++i) {
            float w = exp(-0.5 * float(i * i) / (sigma * sigma));
            sum += texture(u_texture, v_uv + step * float(i)) * w;
            total += w;
        }
        vec4 halo = sum / max(total, 0.0001);
        // 色付けは光の明るさだけを残して色を塗り替える（YMM4 のブルームの色付け）
        if (tinted) halo.rgb = tint.rgb * dot(halo.rgb, LUMA);

        vec4 base = texture(u_source, v_uv);
        vec3 lit = base.rgb * base.a + halo.rgb * (intensity / 100.0);
        float alpha = clamp(base.a + halo.a * (intensity / 100.0), 0.0, 1.0);
        frag_color = unpremul(vec4(lit, alpha));
        return;
    }

    float strength = intensity / 100.0;
    if (manner == 1) {
        if (u_pass == 0) {
            frag_color = box1d(vec2(1.0, 0.0), blur, true);
            return;
        }
        if (u_pass == 1) {
            frag_color = box1d(vec2(0.0, 1.0), blur, false);
            return;
        }
        if (shape != 0) {
            // 明るさは測った倍率（強さ 40・しきい値 80 の白い点で、筋の根元が sRGB で 140）
            // 届いた所の不透明度は周りが透明な白い四角で測った倍率
            vec4 rays = cross_rays();
            frag_color = add_light(rays.rgb * 29.4 * strength, rays.a * 1.08);
            return;
        }
        float sigma = 0.26 * spread;
        if (u_pass == 2) {
            frag_color = gauss1d(vec2(1.0, 0.0), sigma, false);
            return;
        }
        // 丸い光の明るさも同じ点と四角で測った倍率
        vec4 round_light = gauss1d(vec2(0.0, 1.0), sigma, false);
        frag_color = add_light(round_light.rgb * 240.0 * strength, round_light.a * 3.4);
        return;
    }

    // 発光 4 つのガウスを 1 つずつ足し重ねる（LIGHT_STEPS と同じ並び）
    float steps[4] = float[4](6.92820323, 3.46410162, 1.73205081, 1.0);
    int level = u_pass / 2;
    float sigma = steps[level] * spread / 16.0;
    if (u_pass % 2 == 0) {
        frag_color = vec4(gauss1d(vec2(1.0, 0.0), sigma, level == 0).rgb, 1.0);
        return;
    }
    vec3 here = light_source(v_uv).rgb;
    vec3 sum = here + gauss1d(vec2(0.0, 1.0), sigma, false).rgb;
    if (level < 3) {
        frag_color = vec4(sum, 1.0);
        return;
    }
    // 4 つのガウスの重みは同じ 強さが 100 を越えると 2 乗で効く（200 で 4 倍）
    // 発光は周りが透明な四角でも測った式どおりだった（差 0.97 倍）ので、光を止めない
    float gain = 1.225 * strength * max(strength, 1.0);
    frag_color = add_light((sum - here) * gain, 1.0);
}
"""
