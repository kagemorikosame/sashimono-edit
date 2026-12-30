"""範囲を決めて掛けるエフェクト 部分モザイク・ぼかしと部分フィルタ（Issue #27）

顔や画面の一部を隠す用途のためのもの 範囲は四角か楕円で、位置・幅・高さ・回転・
境目のなじませ幅・内外の反転をどれもキーフレームで動かせる

- 部分モザイク・ぼかし（``region_blur``） 範囲の中だけにモザイクかぼかしを掛ける
  1 つ積めば済む 隠す用途で一番よく使う形なので、部分フィルタと 2 つ積ませない
- 部分フィルタ（``partial_filter``） 後ろに積んだエフェクトを範囲の中だけに効かせる
  AviUtl の拡張編集の 部分フィルタ と同じ考え方 色調補正や反転なども範囲へ絞れる
  次の部分フィルタか、エフェクトの並びの終わりまでが 1 つの範囲

位置は絵の原点（素材や図形なら絵の中央）から数える フィルタのクリップに積むと
原点は画面の中央なので、画面（プロジェクトの解像度）の中央から右と上が正になる
Y を上が正にするのは、ほかの座標（テキスト・変形・マスク）と向きをそろえるため

範囲の形と式は 2 つで同じ物（:data:`REGION_GLSL`）を使う 別々に書くと、同じ値を
入れたのに部分フィルタとモザイクで範囲がずれる
"""

from __future__ import annotations

from sashimono.core.i18n import tr_later
from sashimono.effects.builtin import PRELUDE
from sashimono.effects.definition import EffectDefinition, registry
from sashimono.effects.manner import manner_spec
from sashimono.effects.spec import CheckSpec, ParameterSpec, SelectSpec, TrackSpec

__all__ = [
    "FEATHER_ASPECT_LIMIT",
    "PARTIAL_FILTER",
    "REGION_BLUR",
    "REGION_GLSL",
    "register_region_effects",
]

#: 部分フィルタの種別 エンジンがこの種別の後ろを範囲の中だけに効かせる
PARTIAL_FILTER = "partial_filter"
REGION_BLUR = "region_blur"

#: 縦の境目のぼかしの倍率（%）の上限 AviUtl2 の部分フィルタの縦横比 99.99 で横が 1 万分の 1 に
#: 縮むときの 1 万倍まで入れる（それより縮んだ範囲は 1 画素に満たない幅の線になる）
FEATHER_ASPECT_LIMIT = 1_000_000.0

#: 範囲の項目 2 つのエフェクトで同じ並び・同じ名前にする
#: 名前がそろっていれば、片方で決めた範囲をもう片方へ写すときに読み替えが要らない
_REGION_PARAMETERS: tuple[ParameterSpec, ...] = (
    SelectSpec(
        "shape",
        tr_later("形"),
        (("rect", tr_later("四角")), ("ellipse", tr_later("円（楕円）"))),
        "rect",
    ),
    TrackSpec("center_x", tr_later("中心 X（中央から 右が正）"), -8000, 8000, 0, step=1, unit="px"),
    TrackSpec("center_y", tr_later("中心 Y（中央から 上が正）"), -8000, 8000, 0, step=1, unit="px"),
    TrackSpec("region_width", tr_later("幅"), 0, 16000, 400, step=1, unit="px"),
    TrackSpec("region_height", tr_later("高さ"), 0, 16000, 300, step=1, unit="px"),
    TrackSpec("rotation", tr_later("回転"), -3600, 3600, 0, unit=tr_later("度")),
    TrackSpec("feather", tr_later("境目のぼかし"), 0, 1000, 0, step=1, unit="px"),
    # 縦の境目のぼかしを横の何倍にするか AviUtl2 の部分フィルタは縦横比で範囲を縮めたとき、
    # 縮めた向きのぼけだけが縮む（#595 の opf05） 1 つの幅では片方が合わない
    TrackSpec(
        "feather_aspect",
        tr_later("縦の境目のぼかし（横に対して）"),
        0,
        FEATHER_ASPECT_LIMIT,
        100,
        step=1,
        unit="%",
    ),
    CheckSpec("invert", tr_later("範囲の外側に掛ける"), False),
    # AviUtl2 から読んだ物だけが、境目を AviUtl2 と同じ曲線で落とす（#595）
    manner_spec(),
)

#: 範囲の式 ``region_coverage`` は画素（Y は上が正）が範囲にどれだけ入るかを 0..1 で返す
#: 画素は ``gl_FragCoord.xy`` で渡す ``v_uv * u_size`` で掛け戻すと丸めで少しずれ、幅が奇数で
#: 境がちょうど画素の真ん中に乗ると、縁の 1 列がどちらに入るかが描き手で変わる
REGION_GLSL = """
uniform int shape;
uniform float center_x;
uniform float center_y;
uniform float region_width;
uniform float region_height;
uniform float rotation;
uniform float feather;
uniform float feather_aspect;
uniform bool invert;
uniform int manner;

vec2 region_center() { return object_origin() + vec2(center_x, center_y); }

// 範囲を回す前の向きへ戻した、中心からの位置 回転は変形（transform）と同じく
// 正で時計回り 逆にすると、同じ角度を入れた絵と範囲が逆へ傾く
vec2 region_local(vec2 pixel) {
    vec2 delta = pixel - region_center();
    // cos(0) がちょうど 1 になる約束は無い（macOS の描き手は 1.2e-7 小さい） 掛けると点が少し
    // 縮み、境がちょうど画素の真ん中に乗る幅で、縁の 1 周が範囲の中へ薄く入る（#678）
    if (rotation == 0.0) return delta;
    float angle = radians(rotation);
    float c = cos(angle);
    float s = sin(angle);
    return vec2(c * delta.x - s * delta.y, s * delta.x + c * delta.y);
}

// AviUtl2 の ぼかし は、くっきりした形を三角の重み（箱のぼかし 2 回）で横と縦に畳んだ濃さ
// 境目から t（ぼかしの幅が 1）外の濃さは (1 - t)^2 / 2（#595 の pfb02〜pfb20）
float soft_edge(float t) {
    t = clamp(t, -1.0, 1.0);
    return t < 0.0 ? 0.5 * (1.0 + t) * (1.0 + t) : 1.0 - 0.5 * (1.0 - t) * (1.0 - t);
}
// 真ん中が 0 で片側 reach の帯を、幅 blur でぼかした at の濃さ 帯よりぼかしが広ければ
// 真ん中も薄くなる
float soft_band(float at, float reach, float blur) {
    return soft_edge((reach - at) / blur) - soft_edge((-reach - at) / blur);
}
float soft_ellipse(vec2 unit, vec2 blur) {
    vec2 core = max(1.0 - blur, vec2(0.0001));
    // ぼかしの重みの箱が、形の外か中に丸ごと入る画素は畳まない
    vec2 far = abs(unit) + blur;
    if (length(far / core) <= 1.0) return 1.0;
    vec2 near = max(abs(unit) - blur, vec2(0.0));
    if (length(near / core) >= 1.0) return 0.0;
    float sum = 0.0;
    float total = 0.0;
    // 縦は式で畳めるので、数えるのは横だけ
    for (int i = 0; i < 48; ++i) {
        float t = (float(i) + 0.5) / 24.0 - 1.0;
        float weight = 1.0 - abs(t);
        float x = (unit.x + t * blur.x) / core.x;
        total += weight;
        if (abs(x) < 1.0) sum += weight * soft_band(unit.y, core.y * sqrt(1.0 - x * x), blur.y);
    }
    return sum / total;
}

float region_coverage(vec2 pixel) {
    vec2 local = region_local(pixel);
    vec2 half_size = max(vec2(region_width, region_height) * 0.5, vec2(0.5));
    // なじませる幅は境目から内側へ取る 外へ広げると、隠したい所の縁が
    // 範囲の外まで薄く漏れ、決めた大きさより広く掛かって見える
    vec2 edge = max(vec2(feather, feather * feather_aspect / 100.0), vec2(0.0001));
    float inside;
    if (manner == 1 && min(edge.x, edge.y) > 0.001) {
        // 範囲は、くっきりした形をぼかしの幅だけ外へ広げた大きさで持つ（なじませる幅はその 2 倍）
        // 標準の効き方と同じ欄のまま切り替えられ、プレビューの枠も濃さが 0 になる所を指す
        vec2 blur = edge * 0.5;
        if (shape == 0) {
            vec2 core = max(half_size - blur, vec2(0.0));
            inside = soft_band(local.x, core.x, blur.x) * soft_band(local.y, core.y, blur.y);
        } else {
            inside = soft_ellipse(
                local / half_size, min(blur / min(half_size.x, half_size.y), vec2(1.0))
            );
        }
    } else if (shape == 0) {
        vec2 distance = half_size - abs(local);
        inside = min(smoothstep(0.0, edge.x, distance.x), smoothstep(0.0, edge.y, distance.y));
    } else {
        // 楕円は半径 1 の円に直して測る なじませる幅は短い方の半径で割って揃える
        // 縦と横で幅が違うときは、半径 1 の円の上の向きで 2 つの幅を混ぜる
        vec2 unit = local / half_size;
        float radius = length(unit);
        vec2 toward = radius > 0.0 ? unit / radius : vec2(1.0, 0.0);
        float scale = min(half_size.x, half_size.y);
        inside = smoothstep(0.0, length(toward * edge) / scale, 1.0 - radius);
    }
    return invert ? 1.0 - inside : inside;
}

// 掛ける前（before）と掛けた後（after）を範囲で混ぜる 事前乗算で混ぜないと、
// 透明な所の色（多くは黒）が境目に混ざって縁が黒ずむ
vec3 region_encode(vec3 c) {
    vec3 a = abs(c);
    return sign(c) * mix(a * 12.92, 1.055 * pow(a, vec3(1.0 / 2.4)) - 0.055, step(0.0031308, a));
}
vec3 region_decode(vec3 c) {
    vec3 a = abs(c);
    return sign(c) * mix(a / 12.92, pow((a + 0.055) / 1.055, vec3(2.4)), step(0.04045, a));
}
vec4 region_mix(vec4 before, vec4 after, float amount) {
    amount = clamp(amount, 0.0, 1.0);
    // 端は混ぜない 色を行き来した丸めで、範囲の外の絵が変わらないように
    if (manner == 1 && amount > 0.0 && amount < 1.0) {
        // AviUtl2 は表示の値（sRGB）のまま混ぜる 光の量で混ぜると境目の途中が明るく寄る
        vec4 mixed = unpremul(mix(
            premul(vec4(region_encode(before.rgb), before.a)),
            premul(vec4(region_encode(after.rgb), after.a)),
            amount
        ));
        return vec4(region_decode(mixed.rgb), mixed.a);
    }
    return unpremul(mix(premul(before), premul(after), amount));
}
"""


def _shader(body: str) -> str:
    return PRELUDE + REGION_GLSL + body


_REGION_BLUR = _shader("""
uniform int mode;
uniform float mosaic_size;
uniform float blur_radius;

void main() {
    if (mode == 1) {
        // ぼかしは横と縦に分けて畳む 1 回目は横だけ、2 回目で縦に畳んでから範囲で混ぜる
        // 画面全体を畳むのは、範囲の境目の内側でも外の色を拾ってなめらかにつなぐため
        if (u_pass == 0) {
            frag_color = blur1d(u_texture, v_uv, vec2(1.0, 0.0), blur_radius);
            return;
        }
        vec4 blurred = blur1d(u_texture, v_uv, vec2(0.0, 1.0), blur_radius);
        frag_color = region_mix(texture(u_source, v_uv), blurred, region_coverage(gl_FragCoord.xy));
        return;
    }
    // モザイクは 1 回で足りる 1 回目は素通しにして、2 回目で元の絵（u_source）から作る
    if (u_pass == 0) {
        frag_color = texture(u_texture, v_uv);
        return;
    }
    vec2 pixel = gl_FragCoord.xy;
    vec4 original = texture(u_source, v_uv);
    float amount = region_coverage(pixel);
    // 範囲の外は粒を作らない 画面の大半が範囲の外なので、ここで返すと粒を平らす手間が
    // 範囲の中だけで済む
    if (amount <= 0.0) {
        frag_color = original;
        return;
    }
    // 升目は範囲の中心に合わせる 画面の左下に合わせると、範囲を動かしたときに
    // 升目が範囲の中で滑り、隠している顔の上で粒がちらつく
    float block = max(mosaic_size, 1.0);
    vec2 anchor = region_center();
    vec2 corner = floor((pixel - anchor) / block) * block + anchor;
    // 粒の色は升目の中の平均 真ん中の 1 点だけを採ると、細い線（字や髪）がその点に
    // 掛かるかどうかで粒ごと消えたり残ったりし、動画では粒がちらつく
    // 読む点は縦横 8 つまで 線形補間で読むので 1 点が周りの 4 画素を平らす
    int taps = int(clamp(ceil(block / 2.0), 1.0, 8.0));
    float spacing = block / float(taps);
    vec4 sum = vec4(0.0);
    for (int y = 0; y < taps; ++y) {
        for (int x = 0; x < taps; ++x) {
            vec2 at = corner + (vec2(float(x), float(y)) + 0.5) * spacing;
            sum += premul(texture(u_source, clamp(at / u_size, vec2(0.0), vec2(1.0))));
        }
    }
    vec4 tiled = unpremul(sum / float(taps * taps));
    frag_color = region_mix(original, tiled, amount);
}
""")


#: 部分フィルタの閉じ方 ``u_source`` に部分フィルタへ来たときの絵、``u_texture`` に
#: 後ろのエフェクトを掛け終えた絵が入る（:class:`~sashimono.engine.gpu.EffectProcessor`）
_PARTIAL_FILTER = _shader("""
void main() {
    vec4 before = texture(u_source, v_uv);
    vec4 after = texture(u_texture, v_uv);
    frag_color = region_mix(before, after, region_coverage(gl_FragCoord.xy));
}
""")


def register_region_effects() -> None:
    """範囲を決めて掛けるエフェクトを一覧へ登録する 何度呼んでも 1 回だけ"""
    if REGION_BLUR in registry:
        return

    registry.register(
        EffectDefinition(
            kind=REGION_BLUR,
            label=tr_later("部分モザイク・ぼかし"),
            category=tr_later("ぼかし"),
            parameters=(
                SelectSpec(
                    "mode",
                    tr_later("掛け方"),
                    (("mosaic", tr_later("モザイク")), ("blur", tr_later("ぼかし"))),
                    "mosaic",
                ),
                TrackSpec(
                    "mosaic_size", tr_later("モザイクの粒の大きさ"), 1, 400, 24, step=1, unit="px"
                ),
                TrackSpec("blur_radius", tr_later("ぼかしの強さ"), 0, 96, 24, unit="px"),
                *_REGION_PARAMETERS,
            ),
            fragment_shader=_REGION_BLUR,
            passes=2,
        )
    )
    registry.register(
        EffectDefinition(
            kind=PARTIAL_FILTER,
            label=tr_later("部分フィルタ（後ろのエフェクトを範囲だけに掛ける）"),
            category=tr_later("合成"),
            parameters=_REGION_PARAMETERS,
            fragment_shader=_PARTIAL_FILTER,
            scopes_following=True,
        )
    )
