"""絵を歪めるエフェクト AviUtl の変形まわりの効果に当たるもの

値の意味は **AviUtl2 に描かせた絵を測って**決めた（推測していない）
測り方は ``tools/aviutl_compare.py`` の見本を作り、``田田田`` と並べた大きな文字に
効果を 1 つだけ掛けて、どこがどう動いたかを読む
（一色の面に掛けると、変形しても絵が変わらず何も読めない）

シェーダはリニア空間・ストレートアルファで受け取り、同じ形で返す
"""

from __future__ import annotations

from sashimono.core.i18n import tr_later
from sashimono.effects.builtin import PRELUDE
from sashimono.effects.definition import EffectDefinition, registry
from sashimono.effects.spec import CheckSpec, SelectSpec, TrackSpec

__all__ = ["register_warp_effects"]


def _shader(body: str) -> str:
    return PRELUDE + body


_EXPAND = _shader("""
uniform float top;
uniform float bottom;
uniform float left;
uniform float right;
uniform bool fill;

void main() {
    // AviUtl の 領域拡張 はオブジェクトの入れ物を四方へ広げる
    // 絵は入れ物の真ん中に置かれたままなので、**片側だけ広げると絵が半分ずれる**
    //
    // AviUtl2 に 上=200 を描かせると絵が下へ 100、右=300 で左へ 150 動いた
    // 入れ物の大きさそのものは、こちらでは初めから画面より広く取ってあるので、
    // 見た目に残るのはこのずれだけ
    //
    // 画素の Y は上が正 下へ動かすには負を足す
    vec2 shift = vec2(-(right - left), -(top - bottom)) * 0.5;
    vec2 source = v_uv * u_size - shift;
    if (fill) {
        // 塗りつぶし は広げた所を縁の画素で埋める（スクリプトの obj.effect と同じ）
        // 埋めるのは広げた入れ物の中だけ 外まで縁を伸ばすと画面の端まで帯が伸びる
        vec4 grown = u_object + vec4(-left, -bottom, right, top);
        if (all(greaterThanEqual(source, grown.xy)) && all(lessThan(source, grown.zw))) {
            source = clamp(source, u_object.xy + 0.5, u_object.zw - 0.5);
        }
    }
    frag_color = sample_pixel(source);
}
""")


_MIRROR = _shader("""
uniform int side;
uniform float opacity;
uniform float falloff;
uniform float gap;

void main() {
    vec2 pixel = v_uv * u_size;
    vec4 base = texture(u_texture, v_uv);

    // 折り返す線は絵の置かれた範囲（u_object）の縁
    //
    // AviUtl のテキストの入れ物は字の形ではなく文字の枠で、線はその縁にある
    // AviUtl2 から読んだテキストは u_object に文字の枠が届く（#64） 字の形の縁で
    // 折り返すと、鏡像が AviUtl より 20px ほど内側に寄る
    //
    // 境目調整 は線をさらに外へ動かす 鏡像はその倍だけ離れる
    // （実測 40 で 80px 離れた）
    float line_;
    float away;      // 線から外への距離（正なら鏡像の側）
    if (side == 0) {            // 下側
        line_ = u_object.y - gap;
        away = line_ - pixel.y;
    } else if (side == 1) {     // 上側
        line_ = u_object.w + gap;
        away = pixel.y - line_;
    } else if (side == 2) {     // 左側
        line_ = u_object.x - gap;
        away = line_ - pixel.x;
    } else {                    // 右側
        line_ = u_object.z + gap;
        away = pixel.x - line_;
    }

    if (away <= 0.0) {
        frag_color = base;
        return;
    }

    vec2 mirrored = pixel;
    if (side == 0 || side == 1) {
        mirrored.y = 2.0 * line_ - pixel.y;
    } else {
        mirrored.x = 2.0 * line_ - pixel.x;
    }
    vec4 image = sample_pixel(mirrored);

    // 減衰 は線から離れるほど薄くする 0 なら薄くならない
    float span = max((side < 2 ? object_size().y : object_size().x), 1.0);
    float fade = clamp(1.0 - (away / span) * (falloff * 0.01), 0.0, 1.0);
    image.a *= fade * clamp(1.0 - opacity * 0.01, 0.0, 1.0);
    frag_color = over(base, image);
}
""")


_DISPLACEMENT = _shader("""
uniform float size;
uniform float blur;
uniform float move_x;
uniform float move_y;
uniform int map_kind;

// 歪ませる元になる形 AviUtl の マップの種類 に当たる
// 真ん中で 1、縁で 0 になる値を返す
float edge_of(float far, float radius) {
    // ぼかし 0 は本当にぼかさない 下限を 1px にすると、0 が 1px のぼかしになり
    // 「ぼかさない」を選べなくなる
    if (blur <= 0.0) {
        return far <= radius ? 1.0 : 0.0;
    }
    return 1.0 - smoothstep(radius - blur, radius, far);
}

float map_at(vec2 offset, float radius) {
    if (map_kind == 1) {        // 四角
        return edge_of(max(abs(offset.x), abs(offset.y)), radius);
    }
    if (map_kind == 2) {        // 横（横に伸びた帯 上下で切れる）
        return edge_of(abs(offset.y), radius);
    }
    if (map_kind == 3) {        // 縦（縦に伸びた帯 左右で切れる）
        return edge_of(abs(offset.x), radius);
    }
    return edge_of(length(offset), radius);  // 円
}

void main() {
    vec2 pixel = v_uv * u_size;
    vec2 offset = pixel - object_center();
    float radius = max(size, 1.0) * 0.5;
    float amount = map_at(offset, radius);

    // 変形X と 変形Y のぶん、マップの濃い所ほど大きくずらす
    // 画素の Y は上が正 AviUtl の Y は下が正なので、呼ぶ側で向きを直してある
    vec2 shift = vec2(move_x, move_y) * amount;
    frag_color = sample_pixel(pixel - shift);
}
""")


#: ミラーの向き AviUtl2 は名前で書く（``ミラーの方向=下側``）
_SIDES = (
    ("bottom", tr_later("下側")),
    ("top", tr_later("上側")),
    ("left", tr_later("左側")),
    ("right", tr_later("右側")),
)

#: ディスプレイスメントマップの形 AviUtl2 の ``マップの種類``
#:
#: **円だけが実物と突き合わせて確かめたもの** AviUtl2 に 四角・横・縦 を描かせて
#: 比べたところ、**3 つとも 1 画素も違わず**、円との差も縁の 576 画素だけだった
#: （この見本では形の違いが絵に出ない）
#: そのため 四角・横・縦 の形はこちらの読み方で、実物の写しではない
_MAP_KINDS = (
    ("circle", tr_later("円")),
    ("rect", tr_later("四角")),
    ("horizontal", tr_later("横")),
    ("vertical", tr_later("縦")),
)


_KALEIDOSCOPE = _shader("""
uniform float center_x;
uniform float center_y;
uniform float span;
uniform float angle;
uniform float corners;
uniform float repeats;
uniform float fixed_size;
uniform bool circle_mask;
uniform bool spin_pattern;
uniform bool clip_outside;

void main() {
    vec2 origin = object_center();
    vec2 p = v_uv * u_size - origin;

    // 角数は偶数に丸める 鏡を交互に返して 1 周させるので、奇数では継ぎ目が合わない
    // 下限を 4 にする 2 だと三角の頂角が 180 度になり、範囲の内接円の半径が 0 で何も描けない
    // （AviUtl2 で 2 を描かせた見本はまだ無い 設定 UI も 4 からにしてある）
    float n = max(4.0, floor(corners * 0.5 + 0.5) * 2.0);
    float half_ = PI / n;
    float length_ = max(span, 1.0);
    // 覆う範囲は、鏡の三角を 繰り返し回数 + 1 段ぶん並べた正多角形
    // 実測で 繰り返し 2・長さ 100 の端が 300、3・200 が 800 の辺に乗った
    float outer = (max(floor(repeats + 0.5), 1.0) + 1.0) * length_;
    // 固定サイズ は覆う範囲の差し渡しをその大きさへ縮める（実測 200 で半分）
    float zoom = fixed_size > 0.0 ? fixed_size / (2.0 * outer) : 1.0;
    p /= zoom;

    // 回転 は元の絵を時計回りに回してから鏡に映す 範囲と鏡の向きは動かない
    // 回転同期 を入れると、模様（範囲と鏡）もいっしょに時計回りに回る
    // 実測 回転 30 で範囲は横 600 のまま（差 13.5 → 4.0）、同期ありで縦 600 に
    // 変わった（差 14.9 → 4.0） 同期ありで元の絵を回さない読み方は差 12.8
    float turn = radians(angle);
    mat2 counter = mat2(cos(turn), sin(turn), -sin(turn), cos(turn));
    if (spin_pattern) {
        p = counter * p;
    }

    // 鏡の軸は真下 三角の頂点は軸から ±180/角数 の線の上に乗る
    // 田の縦棒が軸に沿って残り、横棒は鏡の線に消えることから軸が縦だと読んだ
    // 上か下かは、田の上半分と下半分の違いで決めた（真上だと差が 8.0、真下で 3.3）
    const float AXIS = -PI * 0.5;

    // 範囲の外は描かない 角を鏡の線へ畳んでから、軸へ下ろした長さで測る
    // 畳む式は、もともと軸の側の三角にある角をそのまま返す形にする
    // 符号を逆にすると軸の側の三角が左右に返り、底辺で折り返す回数の偶奇で
    // 返ったり返らなかったりする 回した絵で模様が崩れる（差 8.6）
    float phi = angle_of(p.y, p.x) - AXIS;
    float folded = half_ - abs(mod(phi + half_, 4.0 * half_) - 2.0 * half_);
    float along = length(p) * cos(folded);
    float apothem = outer * cos(half_);
    if (circle_mask ? length(p) > apothem : along > apothem) {
        frag_color = vec4(0.0);
        return;
    }

    // 角数 の三角で畳むのは中心のまわりだけで、その先は角数 6 の万華鏡として読む
    // 鏡の三角（頂角 360/角数、辺 長さ）を、辺 長さ の正三角形へ引き伸ばしてから畳む
    // 横は 1/(2 sin(180/角数)) 倍、軸に沿っては cos 30/cos(180/角数) 倍で、角数 6 では両方 1
    //
    // AviUtl2 の 角数 4 と 12 では、中心の外の頂点に集まる三角がどれも 6 枚で、
    // 横か縦へ潰れた六角形の模様が並び、角数 4 の中心の田は 0.8 倍に縮んでいた
    // 角数 の三角のまま底辺で折り返すと、外の頂点にも 角数 枚の三角が集まり、
    // 差は角数 4 で 10.4、12 で 12.3 引き伸ばすと 2.5 と 5.2
    // 三角の高さを保つ引き伸ばし方（横だけ tan 30/tan(180/角数) 倍）は 8.5 と 10.7、
    // 軸に沿った倍率を 3% 増減させると、どちらの角数でも差が増える
    // 中心ちょうどは角が決まらない（atan(0, 0) は実装しだいで NaN になる）ので畳まない
    if (length(p) >= 0.0001) {
        p = length(p) * vec2(cos(AXIS + folded), sin(AXIS + folded));
    }
    const float SIXTH = PI / 6.0;
    p *= vec2(0.5 / sin(half_), cos(SIXTH) / cos(half_));

    // 畳む 角を 1 つの三角へ折り返し、三角の底辺を越えたら底辺で折り返す
    // 繰り返せば、鏡を三角に組んだ万華鏡と同じ模様になる
    float base = length_ * cos(SIXTH);
    for (int i = 0; i < 256; ++i) {
        float radius = length(p);
        // 中心ちょうどは角が決まらない（atan(0, 0) は実装しだいで NaN になる）
        if (radius < 0.0001) break;
        phi = angle_of(p.y, p.x) - AXIS;
        folded = SIXTH - abs(mod(phi + SIXTH, 4.0 * SIXTH) - 2.0 * SIXTH);
        p = radius * vec2(cos(AXIS + folded), sin(AXIS + folded));
        // 軸が真下なので、軸に沿った長さは -p.y
        if (-p.y <= base) break;
        p.y = -2.0 * base - p.y;
    }

    // 読む所を反時計回りに回すと、映る絵は時計回りに回る
    p = counter * p;
    // 下の三角は左右を返して読む 田の字では見分けが付かず、F の字で分かった
    // （返さないと、三角の模様が中心の右へ逆向きに並んで差 4.4、返すと 2.6）
    p.x = -p.x;

    // 中心 は読む所をずらし、模様はオブジェクトの真ん中に置いたままにする
    // 実測 中心X 60・中心Y 30 で、範囲の端は動かず差は 1.7
    vec2 source = origin + vec2(center_x, center_y) + p;
    if (!clip_outside) {
        // 領域外を透過 を外すと、絵の外は縁の色を引き伸ばして埋める
        // 実測 白い四角で外すと範囲いっぱいが白く（光る割合 25.4%）、入れると
        // 四角の模様が並んだ（15.0%） どちらもこの読み方で差 0.1 未満
        source = clamp(source, u_object.xy + 0.5, u_object.zw - 0.5);
    }
    frag_color = sample_pixel(source);
}
""")


def register_warp_effects() -> None:
    definitions = (
        EffectDefinition(
            kind="expand_area",
            label=tr_later("領域拡張"),
            category=tr_later("変形"),
            parameters=(
                TrackSpec("top", tr_later("上"), 0, 4000, 0, step=1, unit="px"),
                TrackSpec("bottom", tr_later("下"), 0, 4000, 0, step=1, unit="px"),
                TrackSpec("left", tr_later("左"), 0, 4000, 0, step=1, unit="px"),
                TrackSpec("right", tr_later("右"), 0, 4000, 0, step=1, unit="px"),
                CheckSpec("fill", tr_later("塗りつぶし"), False),
            ),
            fragment_shader=_EXPAND,
            expands_object=("top", "bottom", "left", "right"),
        ),
        EffectDefinition(
            kind="mirror",
            label=tr_later("ミラー"),
            category=tr_later("変形"),
            parameters=(
                SelectSpec("side", tr_later("映す向き"), _SIDES, "bottom"),
                TrackSpec("opacity", tr_later("透明度"), 0, 100, 0, unit="%"),
                TrackSpec("falloff", tr_later("減衰"), 0, 100, 0, unit="%"),
                TrackSpec("gap", tr_later("境目調整"), -2000, 2000, 0, step=1, unit="px"),
            ),
            fragment_shader=_MIRROR,
        ),
        EffectDefinition(
            kind="displacement_map",
            label=tr_later("ディスプレイスメントマップ"),
            category=tr_later("変形"),
            parameters=(
                TrackSpec("size", tr_later("サイズ"), 1, 8000, 200, step=1, unit="px"),
                TrackSpec("move_x", tr_later("変形 X"), -4000, 4000, 0, step=1, unit="px"),
                TrackSpec("move_y", tr_later("変形 Y"), -4000, 4000, 0, step=1, unit="px"),
                TrackSpec("blur", tr_later("ぼかし"), 0, 500, 5, step=1, unit="px"),
                SelectSpec("map_kind", tr_later("マップの種類"), _MAP_KINDS, "circle"),
            ),
            fragment_shader=_DISPLACEMENT,
        ),
        EffectDefinition(
            kind="kaleidoscope",
            label=tr_later("万華鏡"),
            category=tr_later("変形"),
            parameters=(
                TrackSpec("center_x", tr_later("中心 X"), -4000, 4000, 0, step=1, unit="px"),
                TrackSpec("center_y", tr_later("中心 Y"), -4000, 4000, 0, step=1, unit="px"),
                TrackSpec("span", tr_later("長さ"), 1, 4000, 100, step=1, unit="px"),
                TrackSpec("angle", tr_later("回転"), -3600, 3600, 0, unit=tr_later("度")),
                TrackSpec("corners", tr_later("角数"), 4, 64, 6, step=2),
                TrackSpec("repeats", tr_later("繰り返し回数"), 1, 32, 1, step=1),
                TrackSpec("fixed_size", tr_later("固定サイズ"), 0, 8000, 0, step=1, unit="px"),
                CheckSpec("circle_mask", tr_later("円形マスク"), False),
                CheckSpec("spin_pattern", tr_later("回転同期"), False),
                CheckSpec("clip_outside", tr_later("領域外を透過"), False),
            ),
            fragment_shader=_KALEIDOSCOPE,
        ),
    )
    for definition in definitions:
        registry.register(definition)
