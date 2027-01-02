"""絵の手直しのエフェクト ライト・映像のノイズ除去・インターレース解除・オフスクリーン描画（#594）

どれも AviUtl2 本体のフィルタに同じ名前の物があり、AviUtl2 に描かせた絵を測って効き方を
決めた（``tools/aviutl_filter_probes.py --sixth``） AviUtl2 から読まない人も使えるよう、
名前と欄は Sashimono の決まり（画素で決める長さは画面の画素・Y は上が正）で持つ

測って分かった事（AviUtl2 v2.1.6a 灰の四角 300 と色の升・升目の絵）

- ライト は絵の不透明度を ``2 x 拡散 + 1`` 画素の四角でならした量（縁で半分・内へ 拡散 で 1）
  だけ光の色を足す 足す量は sRGB の値で ``0.5 x 強さ/100``（灰 128 が 255 になった）
  外にも同じならした量を不透明度にした光の色が出る（外へ 拡散 だけ広がった）
  比率 が正なら中の光だけ、負なら外の光だけを ``1 - |比率|/100`` に弱める
  逆光 は横にならした量と縦横にならした量の差の 2 倍だけ中を照らす（上と下の縁だけが光った）
- ノイズ除去 は ``2 x 範囲 + 1`` 画素の四角の中の差を、しきい値の半分までは差のまま、半分から
  しきい値までは ``しきい値 - 差`` に縮め、越えた差は 0 にして平均し、強さの割合だけ足す
  差は sRGB の 8 ビットの値で数える 段の差 15 と 30 の縁の残り方と、揺れ幅を変えた乱数の帯で
  画素ごとに 1 以内で合った
- インターレース解除 は絵の上から数えた行のうち、奇数 は 1・3・5…行目（上から 0 始まりで偶数）
  を残して間の行を上下の平均で埋め、偶数 はその逆、二重化 は上下の行と 1:2:1 で混ぜた
  上と下の端は自分の行を隣として数えた
- オフスクリーン描画 は、そこまでの絵を配置（位置・回転・拡大率）して画面の大きさの絵にし、
  後ろのフィルタを画面の絵に掛けた 後ろの クリッピング 上 60 は画面の上を切って絵は切れず、
  縁取り 20 は 拡大率 50 で縮めずに付いた 透明度 は最後に 1 度だけ掛かった
"""

from __future__ import annotations

from sashimono.core.i18n import tr_later
from sashimono.effects.builtin import PRELUDE
from sashimono.effects.definition import EffectDefinition, registry
from sashimono.effects.spec import CheckSpec, ColorSpec, SelectSpec, TrackSpec

__all__ = [
    "DEINTERLACE_FIELDS",
    "OFFSCREEN_KIND",
    "register_retouch_effects",
]

#: オフスクリーン描画 エンジンがこの種類を見て、配置をここへ前倒しする
#: （:meth:`sashimono.engine.gpu.effects.EffectStack.apply`）
OFFSCREEN_KIND = "offscreen"

#: インターレース解除の残し方 番号をシェーダへ渡すので、足すときは後ろへ
DEINTERLACE_FIELDS: tuple[tuple[str, str], ...] = (
    ("odd", tr_later("奇数の行を残す")),
    ("even", tr_later("偶数の行を残す")),
    ("double", tr_later("上下の行と混ぜる（二重化）")),
)


def _shader(body: str) -> str:
    return PRELUDE + body


#: sRGB の値で足したり平均したりするための行き来 AviUtl2 は 8 ビットの値のまま計算していた
_SRGB = """
vec3 to_encoded(vec3 c) {
    c = clamp(c, 0.0, 1.0);
    return mix(c * 12.92, 1.055 * pow(c, vec3(1.0 / 2.4)) - 0.055, step(0.0031308, c));
}
vec3 to_linear(vec3 c) {
    c = clamp(c, 0.0, 1.0);
    return mix(c / 12.92, pow((c + 0.055) / 1.055, vec3(2.4)), step(0.04045, c));
}
"""

#: 四角でならすときに 1 画素で読む数の上限 拡散を大きくしても 1 画素の手間がこれで止まる
#: 越えたら間を飛ばして読む（ならした量の形は同じで、細かな段が出るだけ）
_LIGHT_TAPS = 257

_LIGHT = _shader(
    _SRGB
    + f"""
uniform float strength;
uniform float spread;
uniform float ratio;
uniform bool backlight;
uniform vec4 color;

const int LIGHT_TAPS = {_LIGHT_TAPS};
"""
    + """
// 1 回目は横に、2 回目は縦に、不透明度を四角でならす 1 回目の結果は赤へ入れて渡す
float box(vec2 direction, bool first) {
    int radius = int(floor(max(spread, 0.0) + 0.5));
    int stride = max(1, (2 * radius + LIGHT_TAPS) / LIGHT_TAPS);
    float sum = 0.0;
    float count = 0.0;
    for (int i = -radius; i <= radius; i += stride) {
        vec2 uv = v_uv + direction * float(i) / u_size;
        float value = 0.0;
        if (uv.x >= 0.0 && uv.x <= 1.0 && uv.y >= 0.0 && uv.y <= 1.0) {
            vec4 c = texture(u_texture, uv);
            value = first ? c.a : c.r;
        }
        sum += value;
        count += 1.0;
    }
    return sum / max(count, 1.0);
}

void main() {
    if (u_pass == 0) {
        frag_color = vec4(box(vec2(1.0, 0.0), true), 0.0, 0.0, 1.0);
        return;
    }
    float across = texture(u_texture, v_uv).r;
    float spread_light = box(vec2(0.0, 1.0), false);
    float power = max(strength, 0.0) / 100.0;
    float inner = power * (1.0 - clamp(ratio, 0.0, 100.0) / 100.0);
    float outer = power * (1.0 + clamp(ratio, -100.0, 0.0) / 100.0);
    // 逆光は上と下の縁だけが光った 横にならした量のうち、縦にもならすと減る分だけ照らす
    float lit = backlight ? min(2.0 * max(across - spread_light, 0.0), 1.0) : spread_light;
    vec4 base = texture(u_source, v_uv);
    vec3 encoded = to_encoded(base.rgb) + 0.5 * inner * lit * to_encoded(color.rgb);
    vec4 inside = vec4(to_linear(encoded), base.a);
    // 外の光は絵の後ろに敷く 絵の中では見えず、縁の外へだけ広がる
    vec4 halo = vec4(color.rgb, clamp(outer * spread_light, 0.0, 1.0));
    frag_color = over(inside, halo);
}
"""
)

#: ノイズ除去で 1 画素が読む四角の一辺の上限 範囲を大きくしたら間を飛ばして読む
_DENOISE_SIDE = 25

_DENOISE = _shader(
    _SRGB
    + f"""
uniform float strength;
uniform float range;
uniform float threshold;
// いまの絵の範囲（画素、左・下・右・上） 前の変形で動いた後の範囲を渡す
// u_object は変形では動かないので、そちらで切ると動かした絵が元の位置の画素を読む
uniform vec4 u_picture;

const int DENOISE_SIDE = {_DENOISE_SIDE};
"""
    + """
void main() {
    vec4 here = texture(u_texture, v_uv);
    if (here.a <= 0.0) {
        frag_color = here;
        return;
    }
    vec2 pixel = v_uv * u_size;
    int radius = int(floor(max(range, 0.0) + 0.5));
    int stride = max(1, (2 * radius + DENOISE_SIDE) / DENOISE_SIDE);
    vec3 centre = to_encoded(here.rgb) * 255.0;
    // 絵の外は透明 そこを読むと縁が暗くなる AviUtl2 は絵の端の画素を読み直していた
    // 自分の画素は切らずに読む（範囲 0 で何も変わらないように）
    vec2 low = u_picture.xy + 0.5;
    vec2 high = max(u_picture.zw - 0.5, low);
    vec3 sum = vec3(0.0);
    float count = 0.0;
    for (int dy = -radius; dy <= radius; dy += stride) {
        for (int dx = -radius; dx <= radius; dx += stride) {
            vec2 at = (dx == 0 && dy == 0)
                ? pixel
                : clamp(pixel + vec2(float(dx), float(dy)), low, high);
            vec4 other = texture(u_texture, at / u_size);
            count += 1.0;
            if (other.a <= 0.0) continue;
            vec3 gap = to_encoded(other.rgb) * 255.0 - centre;
            vec3 size = abs(gap);
            // しきい値の半分までは差のまま、そこからしきい値までは小さくし、越えたら数えない
            sum += sign(gap) * min(size, max(vec3(threshold) - size, 0.0));
        }
    }
    vec3 moved = centre + clamp(strength, 0.0, 100.0) / 100.0 * sum / max(count, 1.0);
    frag_color = vec4(to_linear(moved / 255.0), here.a);
}
"""
)

_DEINTERLACE = _shader(
    _SRGB
    + """
uniform int field;
// いまの絵の範囲（画素、左・下・右・上） 前の変形で動いた後の範囲を渡す
uniform vec4 u_picture;
// 行を数え始める上の端 モーションブラーで入れ物を裾まで広げても、広げる前の上の端のまま
uniform float u_row_top;

// 行の色 sRGB の値で平均するので、ここで符号化しておく
vec4 row_at(vec2 pixel) {
    vec2 low = u_picture.xy + 0.5;
    vec2 high = max(u_picture.zw - 0.5, low);
    vec4 c = texture(u_texture, clamp(pixel, low, high) / u_size);
    return vec4(to_encoded(c.rgb), c.a);
}

void main() {
    vec2 pixel = v_uv * u_size;
    if (any(lessThan(pixel, u_picture.xy)) || any(greaterThan(pixel, u_picture.zw))) {
        // 絵の外は触らない 行を読み直すと、端の行の色が画面の外まで伸びる
        frag_color = texture(u_texture, v_uv);
        return;
    }
    if (u_pixel_scale < 0.999) {
        // 縮めた絵がここへ来るのは、画面の大きさで描く GPU のメモリが足りなかったときだけ（#655）
        // 1 画素が画面の 2 行以上を混ぜた物で、偶奇で選ぶと全部の画素が同じ偶奇になり、片方の
        // 方法は何もせず、もう片方は全部の行を混ぜて絵が崩れる そのまま通す
        frag_color = texture(u_texture, v_uv);
        return;
    }
    float step_y = 1.0;
    // 行は絵の上から数える
    int row = int(floor(u_row_top - pixel.y));
    vec4 here = row_at(pixel);
    // Y は上が正 上の行は Y が大きい
    vec4 above = row_at(pixel + vec2(0.0, step_y));
    vec4 below = row_at(pixel - vec2(0.0, step_y));
    if (pixel.y + step_y > u_picture.w) above = here;
    if (pixel.y - step_y < u_picture.y) below = here;
    vec4 result = here;
    // 広げた裾は行の基準より上にあり負の行になる 負の数の % は GLSL で決まっていないので & で見る
    bool even_row = (row & 1) == 0;
    if (field == 2) {
        result = (above + 2.0 * here + below) * 0.25;
    } else if ((field == 0) != even_row) {
        result = (above + below) * 0.5;
    }
    frag_color = vec4(to_linear(result.rgb), result.a);
}
"""
)


def register_retouch_effects() -> None:
    """ライト・映像のノイズ除去・インターレース解除・オフスクリーン描画を一覧へ入れる"""
    if "light" in registry:
        return
    definitions = (
        EffectDefinition(
            kind="light",
            label=tr_later("ライト"),
            category=tr_later("色"),
            parameters=(
                TrackSpec("strength", tr_later("強さ"), 0, 1000, 100, unit="%"),
                TrackSpec("spread", tr_later("拡散"), 0, 2000, 25, step=1, unit="px"),
                TrackSpec("ratio", tr_later("比率"), -100, 100, 0, unit="%"),
                CheckSpec("backlight", tr_later("逆光"), False),
                ColorSpec("color", tr_later("色"), (1.0, 1.0, 1.0, 1.0), with_alpha=False),
            ),
            fragment_shader=_LIGHT,
            passes=2,
            idle_when=(("strength", 0.0),),
        ),
        EffectDefinition(
            kind="noise_reduction",
            label=tr_later("映像のノイズ除去"),
            category=tr_later("ぼかし"),
            parameters=(
                TrackSpec("strength", tr_later("強さ"), 0, 100, 100, unit="%"),
                TrackSpec("range", tr_later("範囲"), 0, 50, 2, step=1, unit="px"),
                TrackSpec("threshold", tr_later("しきい値"), 0, 255, 20, step=1),
            ),
            fragment_shader=_DENOISE,
            keeps_content=True,
            idle_when=(("strength", 0.0),),
        ),
        EffectDefinition(
            kind="deinterlace",
            label=tr_later("インターレース解除"),
            category=tr_later("ぼかし"),
            parameters=(SelectSpec("field", tr_later("解除方法"), DEINTERLACE_FIELDS, "odd"),),
            fragment_shader=_DEINTERLACE,
            keeps_content=True,
            # 縮めた合成の 1 画素は画面の 2 行以上を混ぜた物で、行の偶奇で選ぶと全部の画素が同じ
            # 偶奇になる レンダラに画面の大きさで描かせる
            picks_rows=True,
        ),
        # 描くシェーダは持たない エンジンが種類を見て、クリップが最初から持つ配置（反転・変形）を
        # ここで掛け、後ろのエフェクトには画面を絵の範囲として渡す
        EffectDefinition(
            kind=OFFSCREEN_KIND,
            label=tr_later("オフスクリーン描画（ここで配置する）"),
            category=tr_later("変形"),
        ),
    )
    for definition in definitions:
        registry.register(definition)
