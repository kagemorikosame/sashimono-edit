"""動きのエフェクト 揺らす・繰り返す・登場と退場・歪める・複製する

YMM4 の配布テンプレートに出てくるものを、同じ効き方になるように作ったもの
（:mod:`sashimono.compat.ymm4.effects` が写す） YMM4 の実装は公開されていないので、
**値の意味は配布物に入っていた値の並びから読み取っている** 例えば ``InOutZoom`` の
``X`` が 0 と 100 の 2 通りで入っていたことから、「その軸を縮めるかどうかの割合」と
読んでいる 並べて見比べて違いが見つかったら、ここを直す

どれも絵を置いたバッファ（画面と同じ大きさ）の上で、出力の画素から入力の画素を
逆算する 前へ写すと隙間が空く 位置の Y は上が正（ほかのエフェクトと同じ）
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

from sashimono.core.i18n import fill_later, tr_later
from sashimono.core.model import ParamValue
from sashimono.effects.builtin import PIECE_PRELUDE, PRELUDE
from sashimono.effects.definition import ClockMoment, EffectDefinition, Pieces, registry
from sashimono.effects.easing import EASING_KINDS, EASING_MODES
from sashimono.effects.long_clip import (
    MOVED_CELLS,
    TICK_LIMIT,
    TICKS,
    Vector,
    column,
    flowing,
    moved_cells,
    random_clock,
    tick,
    turn,
)
from sashimono.effects.manner import AVIUTL, AVIUTL_TREMBLE, manner_spec
from sashimono.effects.spec import CheckSpec, GridSpec, SelectSpec, TrackSpec, ValueSpec

__all__ = ["EASING_KINDS", "EASING_MODES", "MESH_MAX_POINTS", "register_motion_effects"]


def _shader(body: str) -> str:
    return PRELUDE + body


def _easing() -> tuple[SelectSpec, SelectSpec]:
    return (
        SelectSpec("easing", tr_later("イージング"), EASING_KINDS, "linear"),
        SelectSpec("easing_mode", tr_later("イージングの向き"), EASING_MODES, "in"),
    )


def _interval() -> TrackSpec:
    return TrackSpec("interval", tr_later("間隔"), 0, 60, 0, step=0.01, unit=tr_later("秒"))


def _seed() -> ValueSpec:
    return ValueSpec("seed", tr_later("シード"), 0, 0, 9999)


#: 登場・退場の進み具合 1 で隠れきった状態、0 で元の位置
#: 登場は始まりから ``time`` 秒、退場は終わりの ``time`` 秒 どちらも効くときは強い方
#: 退場は登場を時間で裏返した動き 終わりから数えた残りで登場と同じ曲線を引く
#: （YMM4 の木製看板テロップの退場 回転 174 度・Back・Out は、終わりの 4 フレーム前で
#: 43 度だった 残り 0.22 で 1 - Back_Out(0.22) = 0.25 進み具合を曲線へそのまま渡すと
#: 183 度まで回り切って上下が逆になる #177） 直線と InOut は対称なので どちらでも同じ
#: 形を変える動き（移動・拡大・回転・傾き）は曲線の行き過ぎ（Elastic や Back）をそのまま
#: 使う :func:`hidden_signed` 木製看板テロップの登場（回転 174 度・Elastic・Out）は、
#: 2 フレーム目で YMM4 が逆向きに 55 度ほど回っていた 0 で止めると回らずに立ったまま
#: 濃さとぼかしは 0〜1 に収める :func:`hidden_amount` 行き過ぎると 100% を超えた濃さになる
_IN_OUT = """
uniform bool effect_in;
uniform bool effect_out;
uniform float effect_time;
uniform int easing;
uniform int easing_mode;

float hidden_signed() {
    float span = max(effect_time, 0.0001);
    float amount = 0.0;
    if (effect_in && u_time < span) amount = 1.0 - ease(u_time / span, easing, easing_mode);
    if (effect_out) {
        float remaining = u_remaining / span;
        if (remaining < 1.0) {
            float leaving = 1.0 - ease(remaining, easing, easing_mode);
            // 登場と退場が重なる短いクリップは、大きく動いている方を取る
            if (abs(leaving) > abs(amount)) amount = leaving;
        }
    }
    return amount;
}

float hidden_amount() {
    return clamp(hidden_signed(), 0.0, 1.0);
}
"""

#: 乱数を取り直す区切り 間隔が 0 なら毎フレーム
#: 回数の少ないうちは前からの式、先は整数のまま混ぜる乱数（:mod:`sashimono.effects.long_clip`）
_STEP = (
    TICKS
    + """
int random_tick() {
    float near_number = interval > 0.0 ? floor(u_time / interval) : floor(u_frame + 0.5);
    return tick_number(random_column, near_number);
}
float column_random(int number, float salt) {
    if (tick_far(random_column, number)) return far_hash(ivec3(number, seed, 0), salt);
    return hash(vec2(float(number) * 0.731 + float(seed) * 13.1, salt));
}
float random_signed(int number, float salt) {
    return column_random(number, salt) * 2.0 - 1.0;
}
"""
)

#: 行って戻る動き 0 → 1 → 0 を ``interval`` 秒で 1 往復
#: 中央揃え（元の位置を挟んで振れる）は :func:`repeat_swing` で -0.5〜0.5 を返す
#: InOut の中央揃えは、元の位置から振れ始める（周期の 4 分の 1 だけ進めた所から）
#: YMM4 の書き出しを 1 コマずつ測ると、反復回転（Sine と Jump）・反復移動と反復拡大
#: （呼吸アニメーション Sine）はどれも頭のコマが元の位置で、4 分の 1 周期で振れ切った
#: 頭から振れ切った所にいると、動きが 4 分の 1 周期ずれて縁の差が 45 ほど出ていた（#205）
#: Out の中央揃え（ジャンプ繰り返し Circ・Out）は頭で振れ切った所にいて、今の式と合う
#: In と、中央揃えでない往復は測った物が無いので今の式のまま
#: 周期の中のどこかは CPU の倍精度で出す（:func:`_wave_clock`） シェーダで割ると、長いクリップの
#: 後ろで何フレームも同じ所に留まってから飛ぶ
_WAVE = """
uniform vec4 wave_turn;
float repeat_wave_at(float shift) {
    float phase = fract(wave_turn.x + shift);
    float there = phase < 0.5 ? phase * 2.0 : 2.0 - phase * 2.0;
    return ease(there, easing, easing_mode);
}
float repeat_wave() {
    return repeat_wave_at(0.0);
}
float repeat_swing() {
    return repeat_wave_at(easing_mode == 2 ? 0.25 : 0.0) - 0.5;
}
"""


def _wave_clock(
    numbers: Mapping[str, float], moment: ClockMoment
) -> Mapping[str, Sequence[Vector]]:
    """行って戻る動きの、周期の中のどこか"""
    return {"wave_turn": [(turn(moment.time, max(numbers["interval"], 0.0001)), 0.0, 0.0, 0.0)]}


def _shake_clock(
    numbers: Mapping[str, float], moment: ClockMoment
) -> Mapping[str, Sequence[Vector]]:
    """ランダム移動の乱数の番号 AviUtl2 の 振動 と 震える は周期をフレームで数える"""
    manner = int(numbers["manner"])
    if manner == 0:
        now, place = 0, 0.0
        shown = random_clock(numbers, moment)["random_column"]
    else:
        # 振動の周期はフレームの整数へ丸める（shake_offset と同じ）
        period = numbers["period"]
        if manner == 1:
            period = max(math.floor(period + 0.5), 1.0)
        still = manner == 2 and period < 0.5
        now = moment.frame if still else tick(moment.frame / period)
        place = 0.0 if still else max(moment.frame / period - now, 0.0)
        shown = [column(now, TICK_LIMIT)]
    return {
        "random_column": shown,
        "random_place": [(place, 0.0, 0.0, 0.0)],
    }


_RANDOM_MOVE = _shader(
    """
uniform float range_x;
uniform float range_y;
uniform float range_z;
uniform float interval;
uniform int seed;
"""
    + _STEP
    + """
uniform float angle;
uniform bool random_strength;
uniform float period;
uniform int manner;
uniform vec4 random_place;   // 番号の間のどこか（0〜1） 番号と一組で使う

// 番号の間のどこか 番号が CPU の物なら CPU の、シェーダで割った物ならシェーダの端数を取る
// 別々に取ると、丸めで番号が 1 つ違ったフレームだけ、隣の区間の端数と組んで跳ぶ
float place_after(float near_place) {
    return random_column.w > 0.5 ? random_place.x : near_place;
}

// AviUtl2 の 振動 周期（フレーム）ごとに向きを裏返し、半周期の正弦で行って戻る
// ランダムに強さを変える は半周期ごと・軸ごとに振れ幅を 0〜1 倍で選び直す 周期 1 は正弦が
// どのフレームでも 0 になり、AviUtl2 でも強さを変えないときは動かなかった 変えるときは
// フレームごとに向きを裏返して選んだ振れ幅の所にいた X と画面の下向きの Y は同じ向きに振れる
// （#604 ``tools/aviutl_motion_effect_probes.py`` の m6sh）
vec3 shake_offset() {
    float n = max(floor(period + 0.5), 1.0);
    int k = tick_number(random_column, floor(u_frame / n + 1e-4));
    float side = (k & 1) == 0 ? 1.0 : -1.0;
    vec3 amount = vec3(1.0);
    if (random_strength) {
        amount = vec3(column_random(k, 11.0),
                      column_random(k, 12.0),
                      column_random(k, 13.0));
    }
    float swing = n < 1.5 ? (random_strength ? 1.0 : 0.0)
                          : sin(PI * place_after((u_frame - float(k) * n) / n));
    vec3 v = side * swing * amount;
    return vec3(v.x * range_x, -v.y * range_y, v.z * range_z);
}

// AviUtl2 の 震える 間隔（フレーム）が 0 なら、毎フレーム一様に選んだ整数の画素だけずらし、
// 整数の度だけ回す それより長ければ間隔ごとに選んだ点を余弦の形で結ぶ 間隔 3 では 3 フレーム
// 離れたずれの相関がほぼ 0 だった（#604 m6tr）
// 間隔のあるときも、位置はどのフレームも整数の画素だった（間隔 1 と 3 の 120 フレームすべて）
// 角度は整数の度にならなかった（間隔 3・角度 30 で 21.14 や 22.71 間隔 0 は同じ測り方で
// 0.01 度以内に整数） 位置だけを結んだ後に画素へ丸め、角度は結んだ値のまま使う
// （#645 のレビュー ``tools/aviutl_motion_effect_probes.py`` の m6tr02 m6tr05 m6tr06）
float tremble_pick(int k, float salt, float reach) {
    float r = column_random(k, salt);
    return floor(r * (2.0 * floor(reach + 0.5) + 1.0)) - floor(reach + 0.5);
}
float tremble_value(float salt, float reach) {
    if (period < 0.5) {
        return tremble_pick(tick_number(random_column, floor(u_frame + 0.5)), salt, reach);
    }
    int k = tick_number(random_column, floor(u_frame / period));
    // 位置は画素へ丸めるので、端数の出し方を変えると、頭の絵でも丸めの向きが変わる所が出る
    float w = place_after(u_frame / period - float(k));
    float a = (column_random(k, salt) * 2.0 - 1.0) * reach;
    float b = (column_random(k + 1, salt) * 2.0 - 1.0) * reach;
    return mix(a, b, 0.5 - 0.5 * cos(PI * w));
}
// 位置のずれは画面の画素で整数にしてから合成の画素へ縮める 振幅（px）は画質を落とした
// プレビューでは縮めて届くので、そのまま整数にすると振幅 1 が 1/4 画質で 0 に丸まって止まる
// 角度は画素の長さでなく、AviUtl2 でも丸めないので :func:`tremble_value` をそのまま使う
float tremble_shift(float salt, float reach) {
    float scale = max(u_pixel_scale, 1e-3);
    return floor(tremble_value(salt, reach / scale) + 0.5) * scale;
}

void main() {
    vec2 pixel = v_uv * u_size;
    if (manner == 1) {
        vec3 v = shake_offset();
        vec2 centre = object_center() + v.xy;
        frag_color = sample_pixel(object_center() + (pixel - centre) / depth_scale(v.z));
        return;
    }
    if (manner == 2) {
        vec2 offset = vec2(tremble_shift(21.0, range_x), -tremble_shift(22.0, range_y));
        float turn_ = radians(tremble_value(23.0, angle));
        vec2 centre = object_center() + offset;
        vec2 p = pixel - centre;
        float c = cos(turn_);
        float s = sin(turn_);
        frag_color = sample_pixel(object_center() + mat2(c, s, -s, c) * p);
        return;
    }
    int tick = random_tick();
    vec2 offset = vec2(random_signed(tick, 1.0) * range_x, random_signed(tick, 2.0) * range_y);
    float scale = depth_scale(random_signed(tick, 3.0) * range_z);
    vec2 centre = object_center() + offset;
    frag_color = sample_pixel(object_center() + (pixel - centre) / scale);
}
"""
)

#: 変形の支点 既定は絵の中央 YMM4 の中心点エフェクトは端や画面の中央も選ぶ
_PIVOT = """
uniform float anchor_x;
uniform float anchor_y;
uniform int pivot_h;
uniform int pivot_v;

vec2 pivot_point() {
    vec2 p = object_center();
    if (pivot_h == 0) p.x = u_size.x * 0.5;
    if (pivot_h == 1) p.x = u_object.x;
    if (pivot_h == 2) p.x = u_object.z;
    if (pivot_v == 0) p.y = u_size.y * 0.5;
    if (pivot_v == 1) p.y = u_object.w;
    if (pivot_v == 2) p.y = u_object.y;
    if (pivot_h == 4) p.x = object_origin().x;
    if (pivot_v == 4) p.y = object_origin().y;
    return p + vec2(anchor_x, anchor_y);
}

// 支点が既定（絵の中央）から動かされているか
bool pivot_chosen() {
    return pivot_h != 3 || pivot_v != 3 || anchor_x != 0.0 || anchor_y != 0.0;
}
"""


def _pivot_specs() -> tuple[TrackSpec | SelectSpec, ...]:
    return (
        TrackSpec("anchor_x", tr_later("中心 X"), -4000, 4000, 0, step=1, unit="px"),
        TrackSpec("anchor_y", tr_later("中心 Y"), -4000, 4000, 0, step=1, unit="px"),
        SelectSpec(
            "pivot_h",
            tr_later("中心の横"),
            (
                ("screen", tr_later("画面の中央")),
                ("left", tr_later("絵の左端")),
                ("right", tr_later("絵の右端")),
                ("center", tr_later("絵の中央")),
                ("origin", tr_later("絵の原点")),
            ),
            "center",
        ),
        SelectSpec(
            "pivot_v",
            tr_later("中心の縦"),
            (
                ("screen", tr_later("画面の中央")),
                ("top", tr_later("絵の上端")),
                ("bottom", tr_later("絵の下端")),
                ("middle", tr_later("絵の中央")),
                ("origin", tr_later("絵の原点")),
            ),
            "middle",
        ),
    )


_RANDOM_ZOOM = _shader(
    """
uniform float zoom;
uniform float zoom_x;
uniform float zoom_y;
uniform float interval;
uniform int seed;
"""
    + _PIVOT
    + _STEP
    + """
void main() {
    // 拡大率は 100% から zoom% までの間で揺れる 軸ごとの値はその軸に掛かる倍率
    // （配布物では 0 → 100 と瞬間移動させて「出現」に使われていた）
    float r = random_signed(random_tick(), 4.0);
    float swing = 1.0 + r * (zoom / 100.0 - 1.0);
    vec2 scale = vec2(zoom_x, zoom_y) / 100.0 * swing;
    if (scale.x <= 0.0001 || scale.y <= 0.0001) { frag_color = vec4(0.0); return; }
    vec2 centre = pivot_point();
    frag_color = sample_pixel(centre + (v_uv * u_size - centre) / scale);
}
"""
)

_RANDOM_ROTATE = _shader(
    """
uniform float angle_x;
uniform float angle_y;
uniform float angle_z;
uniform bool three_d;
uniform float interval;
uniform int seed;
"""
    + _PIVOT
    + _STEP
    + """
void main() {
    int tick = random_tick();
    vec3 angles = vec3(0.0, 0.0, random_signed(tick, 7.0) * angle_z);
    if (three_d) {
        angles.x = random_signed(tick, 5.0) * angle_x;
        angles.y = random_signed(tick, 6.0) * angle_y;
    }
    vec2 centre = pivot_point();
    frag_color = sample_pixel(centre + untilt(v_uv * u_size - centre, angles));
}
"""
)

_REPEAT_MOVE = _shader(
    """
uniform float move_x;
uniform float move_y;
uniform float move_z;
uniform float interval;
uniform bool centering;
uniform int easing;
uniform int easing_mode;
"""
    + _WAVE
    + """
void main() {
    // 中心揃えなら元の位置を挟んで往復する 揃えなければ元の位置から片側へ
    float k = centering ? repeat_swing() : repeat_wave();
    vec2 centre = object_center() + vec2(move_x, move_y) * k;
    float scale = depth_scale(move_z * k);
    frag_color = sample_pixel(object_center() + (v_uv * u_size - centre) / scale);
}
"""
)

_REPEAT_ROTATE = _shader(
    """
uniform float angle_x;
uniform float angle_y;
uniform float angle_z;
uniform bool three_d;
uniform float interval;
uniform bool centering;
uniform int easing;
uniform int easing_mode;
"""
    + _PIVOT
    + _WAVE
    + """
void main() {
    float k = centering ? repeat_swing() : repeat_wave();
    vec3 angles = vec3(0.0, 0.0, angle_z) * k;
    if (three_d) angles.xy = vec2(angle_x, angle_y) * k;
    vec2 centre = pivot_point();
    frag_color = sample_pixel(centre + untilt(v_uv * u_size - centre, angles));
}
"""
)

#: AviUtl2 の 点滅 周期（1 / ``rate`` 秒）の頭から ``duty`` の割合だけ点き、残りは消える
#: 点く所は頭から ``(1 - rise) x 点いている長さ`` かけて 0 から 1 へ、消える所は点き終わりから
#: ``(1 - fall) x 消えている長さ`` かけて 1 から 0 へ直線で変わる 速さ 100 で一瞬
#: AviUtl2 に 速さ・点滅割合・点灯速度・消灯速度 を変えた白い四角を描かせ、1 フレームずつの
#: 濃さから読んだ（#604 ``tools/aviutl_motion_effect_probes.py`` の m6bl） 時刻は 1 フレーム先の
#: 終わり（``(フレーム + 1) / fps``）で数え、周期の区切りのフレームは前の周期の終わりに入る
#: 頭のフレームから数えると、点滅割合 50 の白い四角が 1 フレーム早く消えた
_BLINK = """
uniform vec4 blink_place;   // 周期の中の時刻と、周期の長さ（_opacity_clock）
float blink_level() {
    float u = blink_place.x;
    float span = blink_place.y;
    float on_span = clamp(duty / 100.0, 0.0, 1.0) * span;
    if (duty >= 100.0 || u <= on_span + 1e-5) {
        float ramp = (1.0 - clamp(rise / 100.0, 0.0, 1.0)) * on_span;
        return ramp > 1e-5 ? clamp(u / ramp, 0.0, 1.0) : 1.0;
    }
    float ramp = (1.0 - clamp(fall / 100.0, 0.0, 1.0)) * (span - on_span);
    return ramp > 1e-5 ? clamp(1.0 - (u - on_span) / ramp, 0.0, 1.0) : 0.0;
}
"""


def _opacity_clock(
    numbers: Mapping[str, float], moment: ClockMoment
) -> Mapping[str, Sequence[Vector]]:
    """行って戻る濃さと、AviUtl2 の 点滅 の周期の中のどこか"""
    # 速さ（1 秒の回数）のまま持って描くときに逆数にする 周期へ直してから値を結ぶと、
    # 速さを動かしたときの途中の周期が AviUtl2 と違う（1 から 4 の途中 2.5 で 0.625 秒）
    # 0 は止まった点滅 周期の頭のまま進まない
    span = 1.0 / numbers["rate"] if numbers["rate"] > 1e-4 else 1e6
    # 周期の中の時刻はフレームの終わりの時刻から求め、区切りちょうどは前の周期の終わりにする
    # 周期の番号を頭の時刻で数えると、周期がフレームの長さで割り切れないとき
    # （60fps・速さ 7）に周期より先の時刻を見て、点滅割合 100 でも消えた
    # 周期の終わりで止め、点滅割合 100 は消える側へ入れない
    until = moment.time + 1.0 / max(moment.fps, 1.0)
    cycle = max(math.ceil(until / span - 1e-4) - 1, 0)
    place = min(until - cycle * span, span)
    return {**_wave_clock(numbers, moment), "blink_place": [(place, span, 0.0, 0.0)]}


_REPEAT_OPACITY = _shader(
    """
uniform float opacity;
uniform float interval;
uniform int easing;
uniform int easing_mode;
uniform float rate;
uniform float duty;
uniform float rise;
uniform float fall;
uniform int manner;
"""
    + _WAVE
    + _BLINK
    + """
void main() {
    vec4 color = texture(u_texture, v_uv);
    if (manner == 1) {
        frag_color = vec4(color.rgb, color.a * blink_level());
        return;
    }
    // 100% と opacity% の間を往復する
    float level = mix(1.0, clamp(opacity / 100.0, 0.0, 1.0), repeat_wave());
    frag_color = vec4(color.rgb, color.a * level);
}
"""
)

_INOUT_MOVE = _shader(
    """
uniform int direction;
"""
    + _IN_OUT
    + """
void main() {
    // 画面の外から入ってくる 横は画面の幅、縦は画面の高さだけずらす
    // YMM4 に 640 の四角を右と左から直線で入れさせると、真ん中のコマで 992 ずれていた
    // （1920 x 残り 0.517 #216） 絵の端から数えると 1280 しかずれない 上と下からも
    // 640x360 の四角が残り 0.25 で 270（1080 x 0.25）ずれ、Y 200 に置いても同じだった
    // 絵の端が画面の端を越えるだけのずらし方（前の縦）では 720 の所から入り、早く見えてくる
    vec2 shift = vec2(0.0);
    if (direction == 0) shift = vec2(0.0, u_size.y);
    if (direction == 1) shift = vec2(0.0, -u_size.y);
    if (direction == 2) shift = vec2(-u_size.x, 0.0);
    if (direction == 3) shift = vec2(u_size.x, 0.0);
    frag_color = sample_pixel(v_uv * u_size - shift * hidden_signed());
}
"""
)

_INOUT_ZOOM = _shader(
    """
uniform float zoom;
uniform float zoom_x;
uniform float zoom_y;
"""
    + _PIVOT
    + _IN_OUT
    + """
void main() {
    // 隠れきった状態の大きさが「拡大率 × 軸の割合」 100% どうしなら大きさは変わらない
    // （YMM4 に描かせて確かめた 0 の軸はその向きに潰れた所から広がる）
    vec2 target = vec2(zoom_x, zoom_y) / 100.0 * (zoom / 100.0);
    vec2 scale = mix(vec2(1.0), target, hidden_signed());
    if (scale.x <= 0.0001 || scale.y <= 0.0001) { frag_color = vec4(0.0); return; }
    vec2 centre = pivot_point();
    frag_color = sample_pixel(centre + (v_uv * u_size - centre) / scale);
}
"""
)

#: 跳ねる動きの 1 周期（跳ねる と 跳ねて登場 で同じ） YMM4 の書き出しを 1 コマずつ測って
#: 合わせた（#205）
#: - 宙にいる間（周期の頭から period 秒）は、真ん中が 高さ × sin(π × 経過 / period) だけ上がり、
#:   真ん中を支点に縦へ 1 + 伸び縮み / 100 倍、横へその逆数倍に伸びる 伸びは宙にいる間ずっと同じ
#: - 着いてから interval 秒は、足元を支点に縦へ 1 - 歪み / 100 × sin(π × 経過 / interval) 倍、
#:   横へその逆数倍に潰れる
#: - 周期の頭と着いた瞬間はどちらでもない元の形
#: 前は周期の頭（地面にいる間）から潰し、宙では伸ばしていなかった 着いてからの潰れが
#: 無く、縦横 3〜5 画素ずれて縁の差が 45 を超えていた
#: 周期の境目の比べは少しゆとりを持つ 経過が 0.3 秒と period 0.3 秒のように同じはずでも、
#: 浮動小数の丸めで宙の側へ入ると、跳ねていないのに伸びた形が 1 コマ出る
_JUMP_SHAPE = """
const float JUMP_EDGE = 0.0001;

uniform vec4 jump_place;   // 周期の中の時刻（jump_clock）

void jump_shape(
    float height, float stretch, float period, float distortion, float interval,
    out vec2 lifted, out vec2 tall, out vec2 flat_
) {
    lifted = vec2(0.0);
    tall = vec2(1.0);
    flat_ = vec2(1.0);
    float flight = max(period, 0.01);
    float rest = max(interval, 0.0);
    float phase = jump_place.x;
    if (phase > JUMP_EDGE && phase < flight - JUMP_EDGE) {
        lifted = vec2(0.0, height * sin(PI * phase / flight));
        float grow = max(1.0 + stretch / 100.0, 0.0001);
        tall = vec2(1.0 / grow, grow);
    } else if (rest > 0.0 && phase > flight + JUMP_EDGE) {
        float press = max(1.0 - distortion / 100.0 * sin(PI * (phase - flight) / rest), 0.0001);
        flat_ = vec2(1.0 / press, press);
    }
}
"""


def jump_clock(numbers: Mapping[str, float], moment: ClockMoment) -> Mapping[str, Sequence[Vector]]:
    """跳ねる動きの、周期の中の時刻"""
    span = max(numbers["period"], 0.01) + max(numbers["interval"], 0.0)
    return {"jump_place": [(moment.time % span, 0.0, 0.0, 0.0)]}


_INOUT_JUMP = _shader(
    """
uniform bool effect_in;
uniform bool effect_out;
uniform bool reverse_in;
uniform bool reverse_out;
uniform float effect_time;
uniform float height;
uniform float stretch;
uniform float period;
uniform float distortion;
uniform float interval;
uniform float offset_x;
uniform float offset_y;
"""
    + _JUMP_SHAPE
    + """
void main() {
    float span = max(effect_time, 0.0001);

    // 登場は offset の位置から跳ねながら元の位置へ、退場は元の位置から offset へ
    float travel = 0.0;
    bool jumping = false;
    if (effect_in && u_time < span) {
        travel = (reverse_in ? -1.0 : 1.0) * (1.0 - u_time / span);
        jumping = true;
    }
    float from_end = span - u_remaining;
    if (effect_out && from_end > 0.0) {
        travel = (reverse_out ? -1.0 : 1.0) * clamp(from_end / span, 0.0, 1.0);
        jumping = true;
    }

    vec2 lifted = vec2(0.0);
    vec2 tall = vec2(1.0);
    vec2 flat_ = vec2(1.0);
    if (jumping) {
        jump_shape(height, stretch, period, distortion, interval, lifted, tall, flat_);
    }

    vec2 centre = object_center();
    vec2 foot = vec2(centre.x, centre.y - object_size().y * 0.5);
    vec2 p = v_uv * u_size - vec2(offset_x, offset_y) * travel - lifted;
    p = centre + (p - centre) / tall;
    frag_color = sample_pixel(foot + (p - foot) / flat_);
}
"""
)

#: AviUtl2 と同じ効き方の、起き上がる角度（1 で寝た 90 度）（#606）
#: AviUtl2 v2.1.6a に 200x100 の四角を描かせ、映った面積から傾きを逆に解いて測った（m6gu m7gu）
#: 角度は ``(1 - t)^2`` に掛けた形で寝た所から戻り、勢い があると先に立ち上がって向こう側へ
#: 行き過ぎ、揺れながら収まる 立ち上がる時刻 ``0.45 / (勢い + 0.4)``（時間に対する割合）は
#: 時間 を 0.6 秒から 1.2 秒に延ばすと 2 倍になった 勢い が負の物は 0 と同じ絵だった
#: 測った 6 通り（勢い 0・1・2・3・5 と 時間 1.2）との面積の差は 20000 画素のうち 1600 まで
_GETUP_AVIUTL2 = """
float aviutl2_tilt(float t) {
    if (t < 0.0 || t >= 1.0) return 0.0;
    float f = max(force, 0.0);
    float rise = 0.45 / (f + 0.4);
    float swing = t < rise
        ? 1.0 - pow(t / rise, 1.5)
        : -3.0 / (f + 4.5) * sin(3.1415927 * (t - rise) / rise);
    return (1.0 - t) * (1.0 - t) * swing;
}
float aviutl2_getup() {
    // 登場と退場は別々に出し、重なる短いクリップでは大きく傾いている方を取る
    // 片方で上書きすると、登場の頭から立った絵が出る（PR #647 の CodeRabbit の指摘
    // hidden_signed と同じ決め方）
    float span = max(effect_time, 0.0001);
    float coming = effect_in ? aviutl2_tilt(u_time / span) : 0.0;
    float leaving = effect_out ? aviutl2_tilt(u_remaining / span) : 0.0;
    return abs(leaving) > abs(coming) ? leaving : coming;
}
"""

_INOUT_GETUP = _shader(
    """
uniform int base;
uniform bool three_d;
uniform int manner;
uniform float force;
"""
    + _PIVOT
    + _IN_OUT
    + _GETUP_AVIUTL2
    + """
void main() {
    // 基準の辺を軸に、寝た状態から起き上がる 立体でなければ辺へ向かって潰す
    float amount = hidden_signed();
    if (manner == 1) {
        // AviUtl2 は手前ではなく奥へ寝かせる（上の辺が遠ざかり、下の辺の幅が変わらない）
        // 立体でないと奥へ寝た形にならないので、立体の切り替えは見ない
        amount = -aviutl2_getup();
    }
    vec2 pivot = object_center();
    if (base == 0) pivot.y = u_object.y;
    if (base == 1) pivot.y = u_object.w;
    if (base == 2) pivot.x = u_object.x;
    if (base == 3) pivot.x = u_object.z;
    // 中心点で支点を選んでいれば、そちらを軸にする
    if (pivot_chosen()) pivot = pivot_point();
    vec2 point = v_uv * u_size - pivot;

    if (three_d || manner == 1) {
        vec3 angles = vec3(0.0);
        if (base == 0) angles.x = -90.0 * amount;
        if (base == 1) angles.x = 90.0 * amount;
        if (base == 2) angles.y = 90.0 * amount;
        if (base == 3) angles.y = -90.0 * amount;
        frag_color = sample_pixel(pivot + untilt(point, angles));
        return;
    }
    vec2 scale = vec2(1.0);
    if (base < 2) scale.y = 1.0 - amount; else scale.x = 1.0 - amount;
    if (scale.x <= 0.0001 || scale.y <= 0.0001) { frag_color = vec4(0.0); return; }
    frag_color = sample_pixel(pivot + point / scale);
}
"""
)

_INOUT_FADE = _shader(
    """
uniform float opacity;
"""
    + _IN_OUT
    + """
void main() {
    // 隠れきった状態の不透明度が opacity 途中はその間を直線でつなぐ
    float keep = mix(1.0, clamp(opacity / 100.0, 0.0, 1.0), hidden_amount());
    // ストレートアルファなので薄めるのは不透明度だけ 色まで掛けると縁が黒ずむ
    vec4 color = sample_pixel(v_uv * u_size);
    frag_color = vec4(color.rgb, color.a * keep);
}
"""
)

_INOUT_ROTATE = _shader(
    """
uniform float angle_x;
uniform float angle_y;
uniform float angle_z;
uniform bool three_d;
"""
    + _PIVOT
    + _IN_OUT
    + """
void main() {
    float k = hidden_signed();
    vec3 angles = vec3(0.0, 0.0, angle_z) * k;
    if (three_d) angles.xy = vec2(angle_x, angle_y) * k;
    // 中心点のエフェクトが前にあれば、その点を支点に回る（木製看板テロップは釘の所 #177）
    vec2 centre = pivot_point();
    frag_color = sample_pixel(centre + untilt(v_uv * u_size - centre, angles));
}
"""
)

_INOUT_OFFSET = _shader(
    """
uniform float offset_x;
uniform float offset_y;
uniform float offset_z;
"""
    + _IN_OUT
    + """
void main() {
    // offset_z は手前へ出す量（YMM4 の Value3） 奥行きの拡大率で大きさだけが変わる
    // YMM4 に 300 を描かせると 300 の四角が 428、-300 で 230 になった（#198）
    float k = hidden_signed();
    vec2 centre = object_center() + vec2(offset_x, offset_y) * k;
    float scale = depth_scale(-offset_z * k);
    frag_color = sample_pixel(object_center() + (v_uv * u_size - centre) / scale);
}
"""
)

_INOUT_SKEW = _shader(
    """
uniform float angle_x;
uniform float angle_y;
"""
    + _IN_OUT
    + """
void main() {
    // 傾きの角度そのものを隠れ具合に比例させる tan を比例させると 90 度近くで跳ねる
    float k = hidden_signed();
    vec2 pivot = object_center();
    vec2 point = v_uv * u_size - pivot;
    float tx = tan(radians(clamp(angle_x * k, -89.0, 89.0)));
    float ty = tan(radians(clamp(angle_y * k, -89.0, 89.0)));
    float determinant = 1.0 + tx * ty;
    if (abs(determinant) < 1e-4) { frag_color = vec4(0.0); return; }
    vec2 source = vec2(point.x + tx * point.y, point.y - ty * point.x) / determinant;
    frag_color = sample_pixel(pivot + source);
}
"""
)

#: AviUtl2 と同じ効き方の 何処からともなく登場（#606）
#: AviUtl2 v2.1.6a に 200x100 の四角を描かせると、時間 のあいだはフレームごとに、絵の真ん中を
#: 横か縦に通る帯だけが、ばらばらの濃さと位置で出た（m6ap） 数えた物は
#: 横と縦は半々・帯の太さは絵の 0.1〜0.5・濃さは 0.25〜1・何も出ないフレームが 15% ほど
#: 位置 はずれの幅で、絵の大きさの 位置 / 2 倍まで（1.5 で横 ±130・4 で ±390 画素） 0 以下でずれない
#: ぼかし は帯に沿って伸びるぶれで、1 のとき帯の長さの 0.28 倍ほど伸びた
#: 乱数の並びは AviUtl2 と同じにできないので、数が合うように作った
_SCATTER = (
    TICKS
    + """
float scatter_random(float salt) {
    int number = tick_number(random_column, floor(u_frame + 0.5));
    if (tick_far(random_column, number)) return far_hash(number, salt);
    return hash(vec2(float(number) * 0.731 + 17.3, salt));
}
vec4 scatter_pixel(vec2 pixel) {
    vec2 size = object_size();
    vec2 centre = object_center();
    if (scatter_random(1.0) < 0.15) return vec4(0.0);
    bool across = scatter_random(2.0) < 0.5;
    float thick = mix(0.1, 0.5, scatter_random(3.0));
    float strength = mix(0.25, 1.0, scatter_random(4.0));
    vec2 shift = vec2(scatter_random(5.0), scatter_random(6.0)) * 2.0 - 1.0;
    shift *= max(spread, 0.0) * 0.5 * size;
    vec2 point = pixel - shift - centre;
    // 帯の外は何も無い 横の帯は縦の幅を、縦の帯は横の幅を切る
    float half_thick = thick * 0.5 * (across ? size.y : size.x);
    if (abs(across ? point.y : point.x) > half_thick) return vec4(0.0);
    vec2 along = across ? vec2(1.0, 0.0) : vec2(0.0, 1.0);
    // 範囲 は画素の欄なので画質の倍率が掛かって届く ここでは絵の長さ（倍率の掛かった画素）
    // に対する割合として使うので、倍率を外す 外さないと低い画質で 2 度縮む
    float ratio = max(radius, 0.0) / max(u_pixel_scale, 0.0001);
    float reach = ratio * 0.28 * (across ? size.x : size.y);
    vec4 sum = vec4(0.0);
    const int TAPS = 24;
    for (int i = 0; i < TAPS; i++) {
        float offset = reach * ((float(i) + 0.5) / float(TAPS) - 0.5);
        sum += premul(sample_pixel(centre + point + along * offset));
    }
    vec4 color = unpremul(sum / float(TAPS));
    return vec4(color.rgb, color.a * strength);
}
"""
)


def _scatter_clock(
    _numbers: Mapping[str, float], moment: ClockMoment
) -> Mapping[str, Sequence[Vector]]:
    """帯を選び直す番号（毎フレーム）"""
    return {"random_column": [column(moment.frame, TICK_LIMIT)]}


_INOUT_BLUR = _shader(
    """
uniform float radius;
uniform int manner;
uniform float spread;
"""
    + _IN_OUT
    + _SCATTER
    + """
void main() {
    if (manner == 1) {
        // 1 パス目で帯を描き、2 パス目はそのまま渡す
        // 帯の出る間はイージングで決めない 標準で 出だしが跳ぶ曲線 を選んだままだと、
        // 時間の途中で hidden_amount() が 0 になって帯が消える（欄は隠れて直せない）
        float span = max(effect_time, 0.0001);
        bool showing = (effect_in && u_time < span) || (effect_out && u_remaining < span);
        if (u_pass == 1 || !showing) {
            frag_color = texture(u_texture, v_uv);
            return;
        }
        frag_color = scatter_pixel(v_uv * u_size);
        return;
    }
    vec2 direction = u_pass == 0 ? vec2(1.0, 0.0) : vec2(0.0, 1.0);
    frag_color = blur1d(u_texture, v_uv, direction, radius * hidden_amount());
}
"""
)

_SKEW = _shader(
    """
uniform float angle_x;
uniform float angle_y;
uniform float center_x;
uniform float center_y;

void main() {
    // 横の傾きは上下で左右にずれる形 縦の傾きは左右で上下にずれる形
    vec2 pivot = object_center() + vec2(center_x, center_y);
    vec2 point = v_uv * u_size - pivot;
    float tx = tan(radians(clamp(angle_x, -89.0, 89.0)));
    float ty = tan(radians(clamp(angle_y, -89.0, 89.0)));
    // 逆算に使う行列 [[1, tx], [-ty, 1]] の行列式は 1 + tx*ty 符号を取り違えると、
    // 倍率が狂い、両方 45 度で 0 になって絵が消える
    float determinant = 1.0 + tx * ty;
    if (abs(determinant) < 1e-4) { frag_color = vec4(0.0); return; }
    vec2 source = vec2(point.x + tx * point.y, point.y - ty * point.x) / determinant;
    frag_color = sample_pixel(pivot + source);
}
"""
)

_SPIRAL = _shader(
    """
uniform float angle;
uniform bool outer;
"""
    + _PIVOT
    + """
void main() {
    // 中心ほど大きく回す 外側ほど大きく回す指定もある
    vec2 centre = pivot_point();
    vec2 point = v_uv * u_size - centre;
    float reach = max(length(object_size()) * 0.5, 1.0);
    float k = clamp(length(point) / reach, 0.0, 1.0);
    float turn = radians(angle) * (outer ? k : 1.0 - k);
    float c = cos(turn);
    float s = sin(turn);
    frag_color = sample_pixel(centre + mat2(c, s, -s, c) * point);
}
"""
)


def _distort_clock(
    numbers: Mapping[str, float], moment: ClockMoment
) -> Mapping[str, Sequence[Vector]]:
    """波の進みの小数部 周期 0 は進まない"""
    period = numbers["period"]
    return {"travelled": [(turn(moment.time, period) if period > 0.0 else 0.0, 0.0, 0.0, 0.0)]}


_WAVE_DISTORT = _shader(
    """
uniform float angle;
uniform float direction;
uniform float amplitude;
uniform float wavelength;
uniform vec4 travelled;

void main() {
    // angle の向きに進む波で、direction の向きへ揺らす
    vec2 pixel = v_uv * u_size;
    vec2 travel = vec2(cos(radians(angle)), sin(radians(angle)));
    vec2 sway = vec2(cos(radians(direction)), sin(radians(direction)));
    float distance = dot(pixel - object_center(), travel);
    float phase = distance / max(wavelength, 1.0) - travelled.x;
    frag_color = sample_pixel(pixel - sway * amplitude * sin(2.0 * PI * phase));
}
"""
)

#: 格子の 1 辺の点数の上限 シェーダの配列の大きさと
#: :class:`~sashimono.effects.spec.GridSpec` の上限を揃えること
#: 片方だけ増やすと、配列の外を読むか、渡したのに効かない点が出る
MESH_MAX_POINTS = 9
#: 升を三角で描くときの、升 1 つの 1 辺の割り数の上限（#594）
#: AviUtl2 の 分割数 30 は双一次との差がほとんど無かった（簡易変形の台形を三角で描いた形と
#: 双一次でどちらも 0.88） 細かくなるほど双一次へ寄るので、上限を越える 分割数 は双一次で描く
MESH_MAX_TRIANGLES = 100

_MESH = _shader(
    f"""
uniform float point0_x;
uniform float point0_y;
uniform float point1_x;
uniform float point1_y;
uniform float point2_x;
uniform float point2_y;
uniform float point3_x;
uniform float point3_y;
// 格子（grid）の点数と、各点のずれ 左上から行ごとに並ぶ
// 点数が 0 なら格子は無く、上の四隅のスライダで動く（既存のプロジェクトはこちら）
uniform int grid_columns;
uniform int grid_rows;
const int MESH_MAX = {MESH_MAX_POINTS};
uniform vec2 grid_points[MESH_MAX * MESH_MAX];
// 点を絵の真ん中から数えた位置として読むか（AviUtl2 の 簡易変形 と メッシュ変形 #594）
// 偽なら元の位置からのずれ（前からの読み方）
uniform bool absolute;
// 元の位置から点までをどれだけ動かすか（AviUtl2 の メッシュ変形 の 変形率）
uniform float amount;
// 0 なら升を双一次で埋める（既定） 1 から上は升を n x n に割り、小升を右上と左下を結ぶ
// 対角線で 2 つの三角に分けて描く（AviUtl2 の 分割数 #594）
uniform int triangles;
const int MESH_TRIANGLES = {MESH_MAX_TRIANGLES};
"""
    + """
float cross2(vec2 a, vec2 b) { return a.x * b.y - a.y * b.x; }

// 四隅を動かした四角形の中で、点が元のどこにあたるか（双一次補間の逆）
vec2 inverse_bilinear(vec2 p, vec2 a, vec2 b, vec2 c, vec2 d) {
    vec2 e = b - a;
    vec2 f = d - a;
    vec2 g = a - b + c - d;
    vec2 h = p - a;
    float k2 = cross2(g, f);
    float k1 = cross2(e, f) + cross2(h, g);
    float k0 = cross2(h, e);
    float v;
    if (abs(k2) < 1e-4) {
        // 潰れた四角形では割る数が 0 になる 範囲外を返して描かない
        if (abs(k1) < 1e-6) return vec2(-1.0);
        v = -k0 / k1;
    } else {
        float w = k1 * k1 - 4.0 * k0 * k2;
        if (w < 0.0) return vec2(-1.0);
        w = sqrt(w);
        v = (-k1 - w) / (2.0 * k2);
        if (v < 0.0 || v > 1.0) v = (-k1 + w) / (2.0 * k2);
    }
    float across_x = e.x + g.x * v;
    float across_y = e.y + g.y * v;
    if (abs(across_x) >= abs(across_y)) {
        if (abs(across_x) < 1e-6) return vec2(-1.0);
        return vec2((h.x - f.x * v) / across_x, v);
    }
    if (abs(across_y) < 1e-6) return vec2(-1.0);
    return vec2((h.y - f.y * v) / across_y, v);
}

// 三角の中の点 p を、頂点の升の中の位置（左から s・上から t）で補間する 外なら負
vec2 triangle_place(vec2 p, vec2 a, vec2 b, vec2 c, vec2 sa, vec2 sb, vec2 sc) {
    float area = cross2(b - a, c - a);
    if (abs(area) < 1e-6) return vec2(-1.0);
    float wa = cross2(b - p, c - p) / area;
    float wb = cross2(c - p, a - p) / area;
    float wc = 1.0 - wa - wb;
    // 隣り合う三角の境で画素が抜けないよう、わずかに外まで拾う
    if (wa < -1e-4 || wb < -1e-4 || wc < -1e-4) return vec2(-1.0);
    return sa * wa + sb * wb + sc * wc;
}

// 升を n x n の小升に割り、小升ごとに右上と左下を結ぶ対角線で 2 つの三角に分けて逆に引く
// 返すのは升の中の位置（左から s・上から t） どの三角にも入らなければ負
// AviUtl2 の 分割数 1 の台形と 3x3 の格子に重ねると、こちらの対角線で差 0.8 と 0.5、
// 左上と右下を結ぶ対角線では 76 と 46 だった
// 三角の頂点は双一次の面の上にあるので、凸な升なら双一次で引いた位置の小升とその隣だけを
// 見れば足りる 小升を総当たりにすると 分割数 30 で画素ごとに 1800 回の判定になる
// 小升 (i, j) の 2 つの三角を見る 入っていれば升の中の位置、外なら負
vec2 triangle_sub(vec2 p, vec2 tl, vec2 tr, vec2 bl, vec2 br, int i, int j, int n) {
    vec2 s0 = vec2(float(j) / float(n), float(i) / float(n));
    vec2 s1 = vec2(float(j + 1) / float(n), float(i + 1) / float(n));
    vec2 a = mix(mix(tl, tr, s0.x), mix(bl, br, s0.x), s0.y);
    vec2 b = mix(mix(tl, tr, s1.x), mix(bl, br, s1.x), s0.y);
    vec2 c = mix(mix(tl, tr, s1.x), mix(bl, br, s1.x), s1.y);
    vec2 d = mix(mix(tl, tr, s0.x), mix(bl, br, s0.x), s1.y);
    vec2 found = triangle_place(p, a, b, d, s0, vec2(s1.x, s0.y), vec2(s0.x, s1.y));
    if (found.x >= 0.0) return found;
    return triangle_place(p, b, c, d, vec2(s1.x, s0.y), s1, vec2(s0.x, s1.y));
}

// 点が辺 a→b のどちら側か 画素の距離で、升の向き（turn の符号）に合わせて内側が正
float edge_side(vec2 p, vec2 a, vec2 b, float turn) {
    return cross2(b - a, p - a) * sign(turn) / max(length(b - a), 1e-6);
}

// 点が三角 abc の中か 潰れた三角は中と見ない 判定は三角の判定より少し甘くする
bool in_triangle(vec2 p, vec2 a, vec2 b, vec2 c) {
    float area = cross2(b - a, c - a);
    if (abs(area) < 1e-6) return false;
    float wa = cross2(b - p, c - p) / area;
    float wb = cross2(c - p, a - p) / area;
    return wa >= -1e-3 && wb >= -1e-3 && 1.0 - wa - wb >= -1e-3;
}

// 点が 4 点の凸包の中か 4 点から 3 つ選ぶ三角を合わせると凸包になる
// 升の中の点は四隅を重みが 0 以上で足した物なので、三角はすべて凸包に収まる
// 4 つとも潰れた（点が並んだ）ときは外と言い切れないので中とする
bool in_hull(vec2 p, vec2 a, vec2 b, vec2 c, vec2 d) {
    bool collapsed = abs(cross2(b - a, c - a)) < 1e-6 && abs(cross2(b - a, d - a)) < 1e-6
        && abs(cross2(c - a, d - a)) < 1e-6 && abs(cross2(c - b, d - b)) < 1e-6;
    return collapsed || in_triangle(p, a, b, c) || in_triangle(p, a, b, d)
        || in_triangle(p, a, c, d) || in_triangle(p, b, c, d);
}

// 小升を総当たりで探す 分割数 n で画素ごとに 2n^2 回の判定になるので、近くの探しで
// 見つからず、升の中にあるかもしれない画素だけに使う
vec2 triangle_search(vec2 p, vec2 tl, vec2 tr, vec2 bl, vec2 br, int n) {
    for (int i = 0; i < MESH_TRIANGLES; ++i) {
        if (i >= n) break;
        for (int j = 0; j < MESH_TRIANGLES; ++j) {
            if (j >= n) break;
            vec2 found = triangle_sub(p, tl, tr, bl, br, i, j, n);
            if (found.x >= 0.0) return found;
        }
    }
    return vec2(-1.0);
}

// 双一次で引いた位置の小升とその隣だけを見る
vec2 triangle_near(vec2 p, vec2 tl, vec2 tr, vec2 bl, vec2 br, vec2 near, int n) {
    int near_j = int(floor(clamp(near.x, 0.0, 0.9999) * float(n)));
    int near_i = int(floor(clamp(near.y, 0.0, 0.9999) * float(n)));
    for (int di = -1; di <= 1; ++di) {
        for (int dj = -1; dj <= 1; ++dj) {
            int i = near_i + di;
            int j = near_j + dj;
            if (i < 0 || j < 0 || i >= n || j >= n) continue;
            vec2 found = triangle_sub(p, tl, tr, bl, br, i, j, n);
            if (found.x >= 0.0) return found;
        }
    }
    return vec2(-1.0);
}

// near は双一次で引いた升の中の位置（左から s・上から t） known は引けたか
vec2 triangle_cell(
    vec2 p, vec2 tl, vec2 tr, vec2 bl, vec2 br, vec2 near, bool known, int n
) {
    // 一周（左上・右上・右下・左下）の曲がりがすべて同じ向きなら凸
    float turn0 = cross2(tr - tl, br - tr);
    float turn1 = cross2(br - tr, bl - br);
    float turn2 = cross2(bl - br, tl - bl);
    float turn3 = cross2(tl - bl, tr - tl);
    bool convex = (turn0 > 0.0 && turn1 > 0.0 && turn2 > 0.0 && turn3 > 0.0)
        || (turn0 < 0.0 && turn1 < 0.0 && turn2 < 0.0 && turn3 < 0.0);
    if (convex) {
        // 凸な升の三角は四辺の内側に収まる 四辺の外の画素はどの三角にも入らないので探さない
        // 探すと、囲む四角の中で升の外にある画素ごとに総当たりが走り、分割数の 2 乗で重くなる
        // 0.01 画素の余りは、三角の判定がわずかに外まで拾う分
        if (edge_side(p, tl, tr, turn0) < -0.01 || edge_side(p, tr, br, turn0) < -0.01
            || edge_side(p, br, bl, turn0) < -0.01 || edge_side(p, bl, tl, turn0) < -0.01) {
            return vec2(-1.0);
        }
        if (known) {
            vec2 found = triangle_near(p, tl, tr, bl, br, near, n);
            if (found.x >= 0.0) return found;
        }
        // 升の中なのに近くで見つからないのは、辺の上の画素の丸めだけ 数は少ない
        return triangle_search(p, tl, tr, bl, br, n);
    }
    // ねじれた・凹んだ升は、双一次の逆が升の外の値や別の解を返し、近くの探しの根拠に
    // ならない 升の中の値が出たときだけ近くを先に見て、見つからなければ総当たりする
    // 四隅の凸包の外は三角が無いので探さない 凹んだ升で、囲む四角の中の空いた所まで
    // 総当たりすると 分割数 100 で 1 コマが 6 倍ほど重くなった
    if (!in_hull(p, tl, tr, bl, br)) return vec2(-1.0);
    bool inside = known && all(greaterThanEqual(near, vec2(-0.01)))
        && all(lessThanEqual(near, vec2(1.01)));
    if (inside) {
        vec2 found = triangle_near(p, tl, tr, bl, br, near, n);
        if (found.x >= 0.0) return found;
    }
    return triangle_search(p, tl, tr, bl, br, n);
}

// 格子の点 1 つのずれ 番号は左上から行ごと
// 格子が無いときは四隅のスライダを同じ順（左上・右上・左下・右下）に並べ替えて返す
vec2 mesh_offset(int index) {
    if (grid_columns >= 2 && grid_rows >= 2) {
        return grid_points[clamp(index, 0, MESH_MAX * MESH_MAX - 1)];
    }
    // スライダは一周の順（左上・右上・右下・左下）で持っている
    if (index == 0) return vec2(point0_x, point0_y);
    if (index == 1) return vec2(point1_x, point1_y);
    if (index == 2) return vec2(point3_x, point3_y);
    return vec2(point2_x, point2_y);
}

// 変形後の格子の点 (column, row) row は上から数える Y は上が正なので下ほど小さい
vec2 mesh_point(int column, int row, int columns, int rows) {
    float u = float(column) / float(columns - 1);
    float v = float(row) / float(rows - 1);
    vec2 base = vec2(mix(u_object.x, u_object.z, u), mix(u_object.w, u_object.y, v));
    vec2 given = mesh_offset(row * columns + column);
    vec2 target = absolute ? object_center() + given : base + given;
    return base + (target - base) * (amount / 100.0);
}

void main() {
    // 格子が無ければ 2x2（四隅のスライダ）として扱う 既存のプロジェクトはこの道を通る
    int columns = grid_columns >= 2 ? min(grid_columns, MESH_MAX) : 2;
    int rows = grid_rows >= 2 ? min(grid_rows, MESH_MAX) : 2;
    vec2 pixel = v_uv * u_size;
    // 出力の画素が入る**変形後のセル**を探す セルを 1 つしか見ないと、真ん中の点を
    // 動かしたときに端まで一緒に歪む 上限は 8x8 = 64 回なので総当たりで足りる
    for (int row = 0; row + 1 < MESH_MAX; ++row) {
        if (row + 1 >= rows) break;
        for (int column = 0; column + 1 < MESH_MAX; ++column) {
            if (column + 1 >= columns) break;
            vec2 top_left = mesh_point(column, row, columns, rows);
            vec2 top_right = mesh_point(column + 1, row, columns, rows);
            vec2 bottom_left = mesh_point(column, row + 1, columns, rows);
            vec2 bottom_right = mesh_point(column + 1, row + 1, columns, rows);
            // 四隅を囲む四角から外れていれば、逆双一次補間まで行かずに次のセルへ
            // 画素ごとに最大 64 回の補間を回すと、大きな絵でプレビューが重くなる
            vec2 low = min(min(top_left, top_right), min(bottom_left, bottom_right));
            vec2 high = max(max(top_left, top_right), max(bottom_left, bottom_right));
            if (any(lessThan(pixel, low)) || any(greaterThan(pixel, high))) continue;
            vec2 uv = inverse_bilinear(pixel, bottom_left, bottom_right, top_right, top_left);
            if (triangles > 0) {
                // 三角の境は双一次の面から少しずれる 双一次で升の外に出た画素も、
                // 隣の三角に入ることがあるので、近くの小升を引いてから判定する
                // 双一次で引けなかった画素（失敗の印 -1 か NaN）も三角には入りうる
                bool known = !(any(isnan(uv)) || any(isinf(uv)) || uv == vec2(-1.0));
                vec2 place = triangle_cell(
                    pixel, top_left, top_right, bottom_left, bottom_right,
                    known ? vec2(uv.x, 1.0 - uv.y) : vec2(0.0), known,
                    min(triangles, MESH_TRIANGLES)
                );
                if (place.x < 0.0) continue;
                // 升の中の位置は上から数えている 下からの uv へ直す
                uv = vec2(place.x, 1.0 - place.y);
            }
            // NaN は比較がすべて偽になり範囲の判定をすり抜けるので、先に弾く
            bool broken = any(isnan(uv)) || any(isinf(uv));
            if (broken || uv.x < 0.0 || uv.x > 1.0 || uv.y < 0.0 || uv.y > 1.0) continue;
            // セルの中の位置を、絵全体の位置へ uv.y は下からなので、行は下から数え直す
            float across = (float(column) + uv.x) / float(columns - 1);
            float along = (float(rows - 2 - row) + uv.y) / float(rows - 1);
            frag_color = sample_pixel(u_object.xy + vec2(across, along) * object_size());
            return;
        }
    }
    frag_color = vec4(0.0);
}
"""
)

_CIRCULAR_DUPLICATE = _shader(
    """
uniform int count;
uniform float radius;
uniform float circumference;
uniform bool synced;

void main() {
    // 絵を円周に並べる 1 つ目は真上 手前ほど後に置いた複製
    vec2 centre = object_center();
    vec2 pixel = v_uv * u_size;
    int copies = clamp(count, 1, 64);
    float sweep = 2.0 * PI * clamp(circumference / 100.0, 0.0, 1.0);
    // 一周するなら最後の複製と最初の複製が重ならないよう個数で割る 一周しないなら
    // 両端に置くので 1 つ少なく割る
    float slots = circumference >= 100.0 ? float(copies) : float(max(copies - 1, 1));
    float spacing = sweep / slots;
    vec4 result = vec4(0.0);
    for (int i = 0; i < copies; ++i) {
        float a = spacing * float(i);
        vec2 place = centre + vec2(sin(a), cos(a)) * radius;
        vec2 point = pixel - place;
        if (synced) {
            float c = cos(a);
            float s = sin(a);
            point = mat2(c, -s, s, c) * point;
        }
        result = over(sample_pixel(centre + point), result);
    }
    frag_color = result;
}
"""
)

#: 欠片 1 つを四角として置く（:class:`~sashimono.effects.definition.Pieces`）
#: 前は出力の画素ごとに見込み位置の周りの欠片を探していた 遠くへ散った欠片まで拾うには
#: 探す範囲を広げるしかなく、1080p を 4 画素の欠片に割ると 1 コマ 90ms を超えた（#207）
#: 四角で置けば、どこまで散っても欠片 1 つは自分の面積だけ描けば済む
#:
#: 重さ・飛ぶ速さ・散る速さの定数は画面の画素で決めた値なので u_pixel_scale を掛ける
#: 欠片の大きさ（u_cell）だけ縮めてこちらを縮めないと、画質を落としたプレビューで
#: 欠片が 2 倍・4 倍の速さで飛び散り、書き出しと崩れ方が変わる
_CRASH_PIECE = (
    PIECE_PRELUDE
    + """
uniform float start;
uniform float speed;
uniform float fly;
uniform float fall;
uniform float delay;
uniform float impact;
uniform float spread;
uniform float spin;
uniform int manner;

// AviUtl2 の 砕け散る 時間差 と 距離影響 の分だけ遅れて崩れ始め、中心から外へ 速度 で飛びながら
// 重力 で落ちる ランダム方向 は外への向きを振り、ランダム回転 は欠片を奥行きの向きに回す
// （細い線に見えるほど傾く） 定数は AviUtl2 の白い四角 200 を割らせ、明るい所の重心の落ち方・
// 横の散らばり・面積の減り方に合わせた（#604 ``tools/aviutl_motion_effect_probes.py`` の m6cr
// 重心は 0.05 秒遅れて 600 x t^2 で落ち、横の散らばりは向きを振らずに 1 秒に 100 ほど広がった）
void crash_aviutl(vec2 index, vec2 home) {
    float elapsed = max(u_time - start, 0.0) * speed / 100.0;
    vec2 centre = object_center();
    vec2 half_size = max(abs(u_object.zw - u_object.xy) * 0.5, vec2(1.0));
    vec2 rel = home - centre;
    float reach = length(rel) / length(half_size);
    float wait = hash(index + 3.1) * 0.06 * delay / 100.0 + reach * 0.04 * impact / 100.0;
    float t = max(elapsed - wait, 0.0);
    float base_angle = atan(rel.y, rel.x + 0.001);
    float swing = (hash(index + 7.7) - 0.5) * PI * spread / 100.0;
    vec2 outward = vec2(cos(base_angle + swing), sin(base_angle + swing));
    float pace = 100.0 * u_pixel_scale * fly / 100.0 * (0.5 + hash(index + 1.7));
    float gravity = 1200.0 * u_pixel_scale * fall / 100.0;
    // ランダム方向 は向きを振るうえに速さも足す 横の散らばりは振らないときの 2 倍ほどで広がった
    float kick = hash(index + 2.9) * 2.0 * PI;
    vec2 scatter = vec2(cos(kick), sin(kick)) * 150.0 * u_pixel_scale * hash(index + 9.3)
                 * spread / 100.0;
    vec2 moved = home + (outward * pace + scatter) * t + vec2(0.0, -0.5 * gravity * t * t);
    // 奥行きの向きの回転 回す軸を欠片ごとに選び、軸と直角の向きを cos で縮めて見せる
    float axis = hash(index + 5.1) * PI;
    float tumble = (0.5 + hash(index + 6.3)) * 6.0 * PI * spin / 100.0 * t;
    float c = cos(axis);
    float s = sin(axis);
    vec2 corner = a_position * 0.5 * u_cell;
    vec2 local = mat2(c, s, -s, c) * corner;
    local.y *= cos(tumble);
    corner = mat2(c, -s, s, c) * local;
    vec2 pixel = moved + corner;
    v_source = home + a_position * 0.5 * u_cell;
    v_uv = pixel / u_size;
    gl_Position = vec4(v_uv * 2.0 - 1.0, 0.0, 1.0);
}

void main() {
    vec2 index = piece_index();
    vec2 home = piece_home();
    if (manner == 1) {
        crash_aviutl(index, home);
        return;
    }
    float elapsed = max(u_time - start, 0.0) * speed / 100.0;
    float gravity = 1500.0 * u_pixel_scale * fall / 100.0;
    float wait = hash(index + 3.1) * 0.5 * delay / 100.0;
    float t = max(elapsed - wait, 0.0);
    vec2 outward = normalize(home - object_center() + vec2(0.001)) * 300.0 * u_pixel_scale
                 * fly / 100.0 * impact / 100.0;
    vec2 scatter = (vec2(hash(index + 1.7), hash(index + 9.3)) - 0.5) * 400.0
                 * u_pixel_scale * impact / 100.0 * spread / 100.0;
    vec2 moved = home + (outward + scatter) * t + vec2(0.0, -0.5 * gravity * t * t);
    // 欠片ごとに向きと速さの違う回転 経過に比例して回る
    float turn_angle = (hash(index + 5.1) * 2.0 - 1.0) * 2.0 * PI * spin / 100.0 * t;
    place_piece(moved, turn_angle);
}
"""
)

_CRASH = _shader(
    """
in vec2 v_source;

void main() {
    // 欠片の中の画素だけがここへ来る 重なった欠片はエンジンが描いた順に重ねるので、
    // 事前乗算で返す
    frag_color = premul(sample_pixel(v_source));
}
"""
)

#: 粒子化（AviUtl2 の 粒子化） 起点から広がる境が届いた所の絵を粒にして飛ばす（#600）
#:
#: YMM4 のパーティクル（``particles`` 絵の写しを放ち口から放つ）とは別の効果で、写し先が無かった
#: 粒の動きは升目ごとの四角で描く（:class:`~sashimono.effects.definition.Pieces`） 飛んだ粒を
#: 出力の画素ごとに探すと、遠くへ飛ぶほど 1 画素で調べる粒が増える
#:
#: AviUtl2 に白い四角 100 を崩させ、1 フレームずつの穴の広がりと飛んだ粒の重心・散らばりから
#: 決めた（``tools/aviutl_motion_effect_probes.py`` の m6pa）
#:
#: - 速度 と 再生速度 は時間を速める 速度 100 で境は 1 秒に 400 画素進み（拡大速度 で倍になる）、
#:   放たれた粒は 47600 x 経過^2 だけ 角度（0 で上、90 で右）へ進む 速度 20 では境も粒も
#:   5 分の 1 の時間の進み方で、粒の高さは経過の 2 乗で伸びた
#: - ゆがみ 100 は境を 30〜50 画素遅らせ、場所でむらを付ける（ゆがみ 0 は崩れ始めが 6 フレーム早い）
#: - 粒は進む向きに対して左右へ 1 割ほど散る ゆらぎ は横へ揺らし、ぼかし は粒を広げて薄める
#: - 粒子速度 は粒の進む長さに掛かる（3 で同じフレームの重心が 1.5 倍ほど高い 画面の外へ早く出る）
#: 粒の升目の下限（画素） 1 画素の升目にすると 1920x1080 の絵で 200 万枚の四角になり、
#: 頂点の数で描くのが重くなる
_DISSOLVE_MIN_GRAIN = 2.0

_DISSOLVE_PIECE = (
    PIECE_PRELUDE
    + """
uniform float start;
uniform float play;
uniform float speed;
uniform float emitter_x;
uniform float emitter_y;
uniform float angle;
uniform float fly;
uniform float grow;
uniform float wobble;
uniform float distortion;
uniform float blur;
out float v_fade;

float smooth_noise(vec2 p) {
    vec2 cell = floor(p);
    vec2 f = fract(p);
    f = f * f * (3.0 - 2.0 * f);
    float a = hash(cell);
    float b = hash(cell + vec2(1.0, 0.0));
    float c = hash(cell + vec2(0.0, 1.0));
    float d = hash(cell + vec2(1.0, 1.0));
    return mix(mix(a, b, f.x), mix(c, d, f.x), f.y);
}

void main() {
    vec2 index = piece_index();
    vec2 home = piece_home();
    float scale = max(u_pixel_scale, 1e-4);
    float clock = max(u_time - start, 0.0) * play / 100.0 * speed / 100.0;
    vec2 origin = object_center() + vec2(emitter_x, emitter_y);
    float lag = distortion / 100.0 * (30.0 + 20.0 * smooth_noise(home / (24.0 * scale))) * scale;
    float front_pace = 400.0 * max(grow, 0.0) / 100.0 * scale;
    float release = front_pace > 0.0 ? (length(home - origin) + lag) / front_pace : 1e9;
    float age = clock - release;
    vec2 corner = a_position * 0.5 * u_cell;
    v_source = home + corner;
    v_fade = 1.0;
    if (age <= 0.0) {
        v_uv = (home + corner) / u_size;
        gl_Position = vec4(v_uv * 2.0 - 1.0, 0.0, 1.0);
        return;
    }
    float heading = radians(angle) + (hash(index + 4.4) - 0.5) * 0.4;
    vec2 ahead = vec2(sin(heading), cos(heading));
    vec2 side = vec2(ahead.y, -ahead.x);
    // 速度 を下げると時間の進みに加えて飛ぶ長さも縮む 速度 20 で時間だけを遅らせると
    // AviUtl2 より 2 倍ほど早く上へ抜けた
    float reach = 47600.0 * age * age * fly / 100.0 * clamp(speed / 100.0, 0.0, 1.0) * scale;
    float sway = wobble / 100.0 * 20.0 * scale * sin(age * 8.0 + hash(index + 8.8) * 6.2832)
               * min(age * 10.0, 1.0);
    // ぼかし は粒を広げて薄める 広げた面積の分だけ濃さを割り、明るさの合計を変えない
    // （AviUtl2 も粒が散る間の明るさの合計は崩れる前と同じだった）
    // ぼかし と u_cell はどちらも画質で縮めた合成の画素で来る（px の欄は縮めて渡される）
    // ここで画質の倍率を掛け直すと、1/2・1/4 画質で粒の広がりと濃さが書き出しと変わる
    float spread_ = 1.0 + max(blur, 0.0) / max(u_cell, 1e-3) * min(age * 10.0, 1.0);
    v_fade = 1.0 / (spread_ * spread_);
    vec2 pixel = home + ahead * reach + side * sway + corner * spread_;
    v_uv = pixel / u_size;
    gl_Position = vec4(v_uv * 2.0 - 1.0, 0.0, 1.0);
}
"""
)

_DISSOLVE = _shader(
    """
in vec2 v_source;
in float v_fade;

void main() {
    vec4 c = sample_pixel(v_source);
    frag_color = premul(vec4(c.rgb, c.a * v_fade));
}
"""
)


#: ノイズで歪める の粒の大きさ（大きさ 100% の画面の画素） シェーダの中の 50 と同じ
_WARP_CELL = 50.0
#: 画素ごとのばらばらな値（ランダム）は、粒を縦横 40 に分けて引く
_WARP_FINE = 40.0


def _warp_cell(numbers: Mapping[str, float], moment: ClockMoment) -> tuple[float, float]:
    """粒の大きさ（合成の画素） シェーダの ``scale`` と同じ"""
    size = _WARP_CELL * moment.pixel_scale / 100.0
    return max(numbers["scale_x"] * size, 1.0), max(numbers["scale_y"] * size, 1.0)


def _warp_clock(
    numbers: Mapping[str, float], moment: ClockMoment
) -> Mapping[str, Sequence[Vector]]:
    """流れるノイズの升目"""
    fine = int(numbers["noise"]) == 2
    return moved_cells(
        "warp",
        moment,
        travel=(
            numbers["offset_x"] + numbers["speed_x"] * moment.time,
            numbers["offset_y"] + numbers["speed_y"] * moment.time,
        ),
        flows=flowing(numbers, moment),
        cell=_warp_cell(numbers, moment),
        start_cell=_warp_cell(moment.start or numbers, moment),
        steps=[(_WARP_FINE if fine else 2.0**index, 0.0) for index in range(8)],
        depth=(numbers["offset_z"] + numbers["speed_z"] * moment.time)
        / max(numbers["scale_z"], 1.0),
    )


_NOISE_DISPLACEMENT = _shader(
    MOVED_CELLS
    + """
uniform float amount_x;
uniform float amount_y;
uniform int noise;
uniform float strength;
uniform float threshold;
uniform float levels;
uniform int octaves;
uniform float offset_x;
uniform float offset_y;
uniform float offset_z;
uniform float speed_x;
uniform float speed_y;
uniform float speed_z;
uniform float scale_x;
uniform float scale_y;
uniform float scale_z;

// 升目の値 step_ は奥行きの層のずれ、salt は横と縦のずれの別、extra は同じ升目の中の何個目か
float cell_hash(vec2 cell, int step_, float salt, float extra) {
    ivec2 at = cell_number(cell);
    int layer = layer_from + step_;
    if (cell_far(at, layer)) return far_hash(ivec3(at, layer), salt + extra);
    return hash(vec2(at) + (float(layer) * 17.0 + salt) + extra);
}

float value_noise(vec2 p, int step_, float salt) {
    vec2 cell = floor(p);
    vec2 f = fract(p);
    f = f * f * (3.0 - 2.0 * f);
    float a = cell_hash(cell, step_, salt, 0.0);
    float b = cell_hash(cell + vec2(1.0, 0.0), step_, salt, 0.0);
    float c = cell_hash(cell + vec2(0.0, 1.0), step_, salt, 0.0);
    float d = cell_hash(cell + vec2(1.0, 1.0), step_, salt, 0.0);
    return mix(mix(a, b, f.x), mix(c, d, f.x), f.y);
}

// p は u_time から出した位置、still は流れを抜いた位置（どちらも升目の数）
float channel(vec2 p, vec2 still, float z, float salt) {
    float blend = layers_at(z);
    if (noise == 2) {
        // 画素ごとのばらばらな値
        vec2 dot_ = floor(cells_at(0, p * 40.0, still * 40.0));
        return mix(cell_hash(dot_, 0, salt, 0.0), cell_hash(dot_, 1, salt, 0.0), blend);
    }
    if (noise != 1) p = cells_at(0, p, still);
    if (noise == 3 || noise == 4) {
        // ボロノイは近い点の面ごとの値、セルは近い点までの距離
        vec2 cell = floor(p);
        float nearest = 10.0;
        float value = 0.0;
        for (int j = -1; j <= 1; ++j) {
            for (int i = -1; i <= 1; ++i) {
                vec2 c = cell + vec2(i, j);
                vec2 point = c + vec2(cell_hash(c, 0, salt, 0.3), cell_hash(c, 0, salt, 0.7));
                float d = length(p - point);
                if (d < nearest) { nearest = d; value = cell_hash(c, 0, salt, 0.9); }
            }
        }
        return noise == 3 ? value : clamp(nearest, 0.0, 1.0);
    }
    if (noise == 0) {
        // ブロック 格子ごとに一様
        vec2 cell = floor(p);
        return mix(cell_hash(cell, 0, salt, 0.0), cell_hash(cell, 1, salt, 0.0), blend);
    }
    // パーリン風 オクターブを重ねた滑らかなノイズ
    float total = 0.0;
    float weight = 0.5;
    float norm = 0.0;
    float grown = 1.0;
    for (int i = 0; i < clamp(octaves, 1, 8); ++i) {
        vec2 q = cells_at(i, p * grown, still * grown);
        total += weight * mix(value_noise(q, 0, salt), value_noise(q, 1, salt), blend);
        norm += weight;
        weight *= 0.5;
        grown *= 2.0;
    }
    return total / max(norm, 0.0001);
}

void main() {
    // ノイズの値でずらす 100% のノイズの粒は 50 画素、移動量 100 で最大 40 画素ほど
    // どちらも YMM4 に縞を歪めさせた絵（tools/ymm4_probes.py の 3 回目）に合わせた
    // 50 画素は画面の画素なので合成の画素へ縮める 縮めないと、画質を落としたプレビューで
    // 粒が 2 倍・4 倍に粗く出る（位置と速さはエンジンが縮めて渡すので、ここと揃う）
    vec2 pixel = v_uv * u_size;
    vec2 scale = max(vec2(scale_x, scale_y) / 100.0 * 50.0 * u_pixel_scale, vec2(1.0));
    vec2 position = (pixel + vec2(offset_x, offset_y) + vec2(speed_x, speed_y) * u_time) / scale;
    float z = (offset_z + speed_z * u_time) / max(scale_z, 1.0);

    vec2 n = vec2(
        channel(position, pixel / scale, z, 0.0), channel(position, pixel / scale, z, 57.0)
    ) * 2.0 - 1.0;
    // しきい値は写さない（読み込みが記録に残す） 前は小さい値を 0 に切っていて、ずれが
    // しきい値の所で跳び、水の中風の縞が横の帯に切れた YMM4 の絵は切れず、しきい値 30 で
    // ずれがどこも 23〜155 の下向きになった（0 にならない） 式はまだ分かっていない（#210）
    // 段階は -1〜1 を (段階 - 1) / 2 刻みに丸める 段階 4 の YMM4 のずれは -67・0・66 の
    // 3 つだった（移動量 200 の半分 x -2/3・0・2/3）
    float half_steps = max(levels - 1.0, 1.0) * 0.5;
    n = floor(n * half_steps + 0.5) / half_steps;
    vec2 shift = n * vec2(amount_x, amount_y) * 0.4 * strength / 100.0;
    frag_color = sample_pixel(pixel - shift);
}
"""
)


#: 起き上がって登場 と ぼけて登場 の効き方（#606） 番号をシェーダへ渡すので、足すときは後ろへ
#: 欄の名前と値はグロー・ノイズなどの効き方（#597 #598 #602）とそろえ、作品とプリセットの版の
#: 決め方（標準でない効き方を選んだ物は前の版で開かせない）に乗せる
INOUT_MANNERS: tuple[tuple[str, str], ...] = (
    ("native", tr_later("標準")),
    ("aviutl", tr_later("AviUtl2 と同じ")),
)


def _getup_unused(params: Mapping[str, ParamValue]) -> frozenset[str]:
    """起き上がって登場 の効き方で使わない欄 AviUtl2 と同じは自前の曲線で奥へ寝かせる"""
    if params.get("manner", "native") == "aviutl":
        return frozenset({"three_d", "easing", "easing_mode"})
    return frozenset({"force"})


def _scatter_unused(params: Mapping[str, ParamValue]) -> frozenset[str]:
    """ぼけて登場 の効き方で使わない欄 AviUtl2 と同じは時間の中なら曲線によらず帯を出す"""
    if params.get("manner", "native") == "aviutl":
        return frozenset({"easing", "easing_mode"})
    return frozenset({"spread"})


def _scatter_passes(params: Mapping[str, ParamValue]) -> int:
    """AviUtl2 と同じは 1 パスで帯を描き切る 2 パス目は写すだけなので通さない"""
    return 1 if params.get("manner", "native") == "aviutl" else 2


def _in_out_specs() -> tuple[CheckSpec | TrackSpec | SelectSpec, ...]:
    return (
        CheckSpec("effect_in", tr_later("登場"), True),
        CheckSpec("effect_out", tr_later("退場"), False),
        TrackSpec("effect_time", tr_later("時間"), 0, 60, 0.5, step=0.01, unit=tr_later("秒")),
        *_easing(),
    )


#: ランダムな向きから飛んでくる 向きは ``seed`` で決まる（毎フレームは変えない）
_INOUT_RANDOM_DIRECTION = _shader(
    """
uniform int seed;
uniform float spin;
uniform float light;
"""
    + _IN_OUT
    + """
void main() {
    // 隠れているあいだは画面の外 進むにつれて元の場所へ戻る
    //
    // AviUtl2 に描かせると、時間の半ばではまだ画面の隅にいて、
    // 時間が終わる頃にちょうど元の場所へ収まっていた
    float hidden = hidden_amount();
    float turn = hash(vec2(float(seed) * 7.1, 3.3)) * 6.2831853;
    vec2 away = vec2(cos(turn), sin(turn)) * length(u_size) * hidden;

    // 回転 は飛んでくるあいだに回る**周**の数 着いたら 0 周（元の向き）
    float spun = radians(-spin * 360.0 * hidden);
    float cs = cos(spun);
    float sn = sin(spun);
    vec2 centre = object_center();
    vec2 local = v_uv * u_size - centre - away;
    vec4 color = sample_pixel(centre + vec2(local.x * cs - local.y * sn,
                                            local.x * sn + local.y * cs));

    // ライト は飛んでいるあいだの明るさの足し算（実測で 明 238 → 190 と変わった）
    frag_color = vec4(clamp(color.rgb + light * 0.01 * hidden, 0.0, 1.0), color.a);
}
"""
)


#: 上から落ちてきて濃くなる 落ち始めは ``interval`` 秒までの遅れが乗る
_INOUT_FALL = _shader(
    """
uniform int seed;
uniform float interval;
uniform float distance_;
"""
    + _IN_OUT
    + """
void main() {
    // 遅れ 0・距離 200・加減速なしの見本で、10 フレーム目が 134px 上、
    // 20 フレーム目が 67px 上、30 フレーム目で元の位置だった（＝直線で落ちる）
    // 同時に濃さも 118 → 205 → 239 と上がる
    // 登場と退場の両方を見る 登場側にだけ遅れが乗る
    // hidden_amount() をそのまま使えないのは、遅れを足した時間で測るため
    // 退場を見落とすと、クリップの終わりで絵が残り続ける
    float span = max(effect_time, 0.0001);
    float wait_ = hash(vec2(float(seed) * 3.7, 9.1)) * max(interval, 0.0);
    float hidden = 0.0;
    if (effect_in) hidden = max(hidden, 1.0 - ease((u_time - wait_) / span, easing, easing_mode));
    if (effect_out) {
        hidden = max(hidden, ease((span - u_remaining) / span, easing, easing_mode));
    }
    float along = 1.0 - clamp(hidden, 0.0, 1.0);

    // **上から**落ちてくる 画素の Y は上が正なので、引く先を下へずらすと
    // 絵は上に見える 符号を逆にすると下から浮き上がってくる別の動きになる
    // （AviUtl2 の実物は 距離 200 で 200px 上から降りてきた）
    vec4 color = sample_pixel(v_uv * u_size - vec2(0.0, distance_ * (1.0 - along)));
    frag_color = vec4(color.rgb, color.a * along);
}
"""
)


#: 点いたり消えたりしながら現れる
_INOUT_BLINK = _shader(
    """
uniform float interval;
uniform bool even;
"""
    + _IN_OUT
    + """
void main() {
    // 半端な濃さは通らない 実測でも見えるときは元の明るさのまま（239）で、
    // 見えないときは何も無い 薄く出す作りにすると、点滅ではなく溶け込みになる
    float hidden = hidden_amount();
    vec4 color = sample_pixel(v_uv * u_size);
    if (hidden <= 0.0) {
        frag_color = color;
        return;
    }

    // AviUtl2 の実物を 1 フレームずつ読むと、どちらも**乱数ではなかった**
    //
    // 一定にする を付けたとき（点滅間隔 5）
    //     .....#####.....#####.....#####
    //     間隔のぶん消えて、間隔のぶん点く（進み具合に関係なく同じ）
    //
    // 外したとき（点滅間隔 1）
    //     ..........#....#..#..#..#.#.#.#.##.##.####.######
    //     進むほど点いている時間が増える 50 フレーム目までに点いた数は 20 で、
    //     「点いている割合 ＝ 進み具合」を積み上げた量（f^2 / 2T）と一致する
    float step_ = max(interval, 1.0);
    if (even) {
        frag_color = mod(floor(u_frame / step_), 2.0) > 0.5 ? color : vec4(0.0);
        return;
    }

    // 積み上げた量が整数をまたぐフレームだけ点ける
    // 点滅間隔 を大きくすると、またぐ回数が減って 1 回が長くなる
    //
    // 測るのは「登場が始まってからの経過」と「終わりまでの残り」の**短い方**
    // クリップ先頭からのフレーム数で測ると、退場の頃には毎フレーム境界をまたいで
    // 点きっぱなしになり、退場しても絵が消えない
    float span_frames = max(effect_time * max(u_fps, 1.0), 1.0);
    float when = effect_in ? u_frame : span_frames;
    // フレームの数は整数なので、割った秒から戻す時の端数を落とす
    if (effect_out) when = min(when, floor(u_remaining * max(u_fps, 1.0) + 0.5));
    when = max(when, 0.0);

    // 数えるのは**次のフレームまで**の積み上げ 現在までで測ると、
    // 実物より 1 フレーム遅れて点き始める
    float scale = 2.0 * span_frames * step_;
    float now = (when + 1.0) * (when + 1.0) / scale;
    float before = when * when / scale;
    frag_color = floor(now) != floor(before) ? color : vec4(0.0);
}
"""
)


def register_motion_effects() -> None:
    """動きのエフェクトを一覧へ登録する 何度呼んでも 1 回だけ"""
    if "random_move" in registry:
        return

    definitions = (
        EffectDefinition(
            kind="inout_random_direction",
            label=tr_later("ランダム方向から登場"),
            category=tr_later("登場・退場"),
            parameters=(
                *_in_out_specs(),
                TrackSpec("spin", tr_later("回転"), -100, 100, 0, unit=tr_later("周")),
                TrackSpec("light", tr_later("ライト"), -100, 100, 0, unit="%"),
                _seed(),
            ),
            fragment_shader=_INOUT_RANDOM_DIRECTION,
        ),
        EffectDefinition(
            kind="inout_fall",
            label=tr_later("ランダム間隔で落ちながら登場"),
            category=tr_later("登場・退場"),
            parameters=(
                *_in_out_specs(),
                TrackSpec("distance_", tr_later("距離"), -8000, 8000, 400, step=1, unit="px"),
                TrackSpec("interval", tr_later("間隔"), 0, 60, 0, unit=tr_later("秒")),
                _seed(),
            ),
            fragment_shader=_INOUT_FALL,
        ),
        EffectDefinition(
            kind="inout_blink",
            label=tr_later("点滅して登場"),
            category=tr_later("登場・退場"),
            parameters=(
                *_in_out_specs(),
                TrackSpec(
                    "interval", tr_later("点滅間隔"), 1, 240, 1, step=1, unit=tr_later("フレーム")
                ),
                CheckSpec("even", tr_later("点滅間隔を一定にする"), False),
            ),
            fragment_shader=_INOUT_BLINK,
        ),
        EffectDefinition(
            kind="random_move",
            label=tr_later("ランダム移動"),
            category=tr_later("動き"),
            parameters=(
                TrackSpec("range_x", tr_later("X の幅"), 0, 4000, 10, step=1, unit="px"),
                TrackSpec("range_y", tr_later("Y の幅"), 0, 4000, 10, step=1, unit="px"),
                TrackSpec("range_z", tr_later("Z の幅"), 0, 4000, 0, step=1, unit="px"),
                _interval(),
                _seed(),
                # 下の 3 つは AviUtl2 と同じ効き方（振動・震える）のときだけ使う
                TrackSpec("angle", tr_later("回転の幅"), 0, 360, 0, step=1, unit=tr_later("度")),
                CheckSpec("random_strength", tr_later("強さを選び直す"), True),
                TrackSpec("period", tr_later("周期"), 0, 600, 1, step=1, unit=tr_later("フレーム")),
                manner_spec(
                    (AVIUTL, tr_later("AviUtl2 の振動と同じ")),
                    (AVIUTL_TREMBLE, tr_later("AviUtl2 の震えると同じ")),
                ),
            ),
            fragment_shader=_RANDOM_MOVE,
            clock=_shake_clock,
        ),
        EffectDefinition(
            kind="random_zoom",
            label=tr_later("ランダム拡大"),
            category=tr_later("動き"),
            parameters=(
                TrackSpec("zoom", tr_later("拡大率"), 0, 1000, 120, unit="%"),
                TrackSpec("zoom_x", tr_later("横の倍率"), 0, 1000, 100, unit="%"),
                TrackSpec("zoom_y", tr_later("縦の倍率"), 0, 1000, 100, unit="%"),
                _interval(),
                _seed(),
                *_pivot_specs(),
            ),
            fragment_shader=_RANDOM_ZOOM,
            clock=random_clock,
        ),
        EffectDefinition(
            kind="random_rotate",
            label=tr_later("ランダム回転"),
            category=tr_later("動き"),
            parameters=(
                TrackSpec("angle_x", tr_later("X 軸の幅"), 0, 360, 0, unit=tr_later("度")),
                TrackSpec("angle_y", tr_later("Y 軸の幅"), 0, 360, 0, unit=tr_later("度")),
                TrackSpec("angle_z", tr_later("回転の幅"), 0, 360, 10, unit=tr_later("度")),
                CheckSpec("three_d", tr_later("立体"), False),
                _interval(),
                _seed(),
                *_pivot_specs(),
            ),
            fragment_shader=_RANDOM_ROTATE,
            clock=random_clock,
        ),
        EffectDefinition(
            kind="repeat_move",
            label=tr_later("反復移動"),
            category=tr_later("動き"),
            parameters=(
                TrackSpec("move_x", "X", -4000, 4000, 0, step=1, unit="px"),
                TrackSpec("move_y", "Y", -4000, 4000, 100, step=1, unit="px"),
                TrackSpec("move_z", "Z", -4000, 4000, 0, step=1, unit="px"),
                TrackSpec(
                    "interval", tr_later("周期"), 0.01, 60, 1, step=0.01, unit=tr_later("秒")
                ),
                CheckSpec("centering", tr_later("元の位置を挟んで往復"), True),
                *_easing(),
            ),
            fragment_shader=_REPEAT_MOVE,
            clock=_wave_clock,
        ),
        EffectDefinition(
            kind="repeat_rotate",
            label=tr_later("反復回転"),
            category=tr_later("動き"),
            parameters=(
                TrackSpec("angle_x", tr_later("X 軸"), -3600, 3600, 0, unit=tr_later("度")),
                TrackSpec("angle_y", tr_later("Y 軸"), -3600, 3600, 0, unit=tr_later("度")),
                TrackSpec("angle_z", tr_later("回転"), -3600, 3600, 30, unit=tr_later("度")),
                CheckSpec("three_d", tr_later("立体"), False),
                TrackSpec(
                    "interval", tr_later("周期"), 0.01, 60, 1, step=0.01, unit=tr_later("秒")
                ),
                CheckSpec("centering", tr_later("元の角度を挟んで往復"), True),
                *_easing(),
                *_pivot_specs(),
            ),
            fragment_shader=_REPEAT_ROTATE,
            clock=_wave_clock,
        ),
        EffectDefinition(
            kind="repeat_opacity",
            label=tr_later("反復透明度"),
            category=tr_later("動き"),
            parameters=(
                TrackSpec("opacity", tr_later("不透明度"), 0, 100, 0, unit="%"),
                TrackSpec(
                    "interval", tr_later("周期"), 0.01, 60, 1, step=0.01, unit=tr_later("秒")
                ),
                *_easing(),
                # 下の 4 つは AviUtl2 と同じ効き方（点滅）のときだけ使う（:data:`_BLINK`）
                TrackSpec("rate", tr_later("1 秒の回数"), 0, 60, 1, step=0.01, unit=tr_later("回")),
                TrackSpec("duty", tr_later("点いている割合"), 0, 100, 50, unit="%"),
                TrackSpec("rise", tr_later("点く速さ"), 0, 100, 100, unit="%"),
                TrackSpec("fall", tr_later("消える速さ"), 0, 100, 100, unit="%"),
                manner_spec(),
            ),
            fragment_shader=_REPEAT_OPACITY,
            clock=_opacity_clock,
        ),
        EffectDefinition(
            kind="inout_move",
            label=tr_later("画面外から登場"),
            category=tr_later("登場・退場"),
            parameters=(
                SelectSpec(
                    "direction",
                    tr_later("方向"),
                    (
                        ("top", tr_later("上")),
                        ("bottom", tr_later("下")),
                        ("left", tr_later("左")),
                        ("right", tr_later("右")),
                    ),
                    "top",
                ),
                *_in_out_specs(),
            ),
            fragment_shader=_INOUT_MOVE,
        ),
        EffectDefinition(
            kind="inout_zoom",
            label=tr_later("拡大して登場"),
            category=tr_later("登場・退場"),
            parameters=(
                TrackSpec("zoom", tr_later("隠れたときの拡大率"), 0, 1000, 0, unit="%"),
                TrackSpec("zoom_x", tr_later("横の割合"), 0, 1000, 100, unit="%"),
                TrackSpec("zoom_y", tr_later("縦の割合"), 0, 1000, 100, unit="%"),
                *_pivot_specs(),
                *_in_out_specs(),
            ),
            fragment_shader=_INOUT_ZOOM,
        ),
        EffectDefinition(
            kind="inout_jump",
            label=tr_later("跳ねて登場"),
            category=tr_later("登場・退場"),
            parameters=(
                CheckSpec("effect_in", tr_later("登場"), True),
                CheckSpec("reverse_in", tr_later("登場を逆向きに"), False),
                CheckSpec("effect_out", tr_later("退場"), False),
                CheckSpec("reverse_out", tr_later("退場を逆向きに"), False),
                TrackSpec(
                    "effect_time", tr_later("時間"), 0, 36000, 2, step=0.01, unit=tr_later("秒")
                ),
                TrackSpec("height", tr_later("高さ"), 0, 4000, 150, step=1, unit="px"),
                TrackSpec("stretch", tr_later("伸び縮み"), 0, 100, 0, unit="%"),
                TrackSpec(
                    "period", tr_later("1 回の長さ"), 0.01, 60, 0.5, step=0.01, unit=tr_later("秒")
                ),
                TrackSpec("distortion", tr_later("歪み"), 0, 100, 0, unit="%"),
                TrackSpec("interval", tr_later("間隔"), 0, 60, 0, step=0.01, unit=tr_later("秒")),
                TrackSpec("offset_x", tr_later("開始 X"), -4000, 4000, 0, step=1, unit="px"),
                TrackSpec("offset_y", tr_later("開始 Y"), -4000, 4000, 0, step=1, unit="px"),
            ),
            fragment_shader=_INOUT_JUMP,
            clock=jump_clock,
        ),
        EffectDefinition(
            kind="inout_getup",
            label=tr_later("起き上がって登場"),
            category=tr_later("登場・退場"),
            parameters=(
                SelectSpec(
                    "base",
                    tr_later("基準の辺"),
                    (
                        ("bottom", tr_later("下")),
                        ("top", tr_later("上")),
                        ("left", tr_later("左")),
                        ("right", tr_later("右")),
                    ),
                    "bottom",
                ),
                CheckSpec("three_d", tr_later("立体"), True),
                *_in_out_specs(),
                *_pivot_specs(),
                # AviUtl2 から読んだ物だけが AviUtl2 と同じにする 既定の標準は今までの見た目のまま
                SelectSpec("manner", tr_later("効き方"), INOUT_MANNERS, "native"),
                TrackSpec("force", tr_later("勢い"), -10, 10, 0, step=0.1),
            ),
            fragment_shader=_INOUT_GETUP,
            unused=_getup_unused,
        ),
        EffectDefinition(
            kind="inout_fade",
            label=tr_later("フェードで登場"),
            category=tr_later("登場・退場"),
            parameters=(
                TrackSpec("opacity", tr_later("隠れたときの不透明度"), 0, 100, 0, unit="%"),
                *_in_out_specs(),
            ),
            fragment_shader=_INOUT_FADE,
        ),
        EffectDefinition(
            kind="inout_rotate",
            label=tr_later("回って登場"),
            category=tr_later("登場・退場"),
            parameters=(
                TrackSpec("angle_x", tr_later("X 軸"), -3600, 3600, 0, unit=tr_later("度")),
                TrackSpec("angle_y", tr_later("Y 軸"), -3600, 3600, 0, unit=tr_later("度")),
                TrackSpec("angle_z", tr_later("回転"), -3600, 3600, 360, unit=tr_later("度")),
                CheckSpec("three_d", tr_later("立体"), False),
                *_pivot_specs(),
                *_in_out_specs(),
            ),
            fragment_shader=_INOUT_ROTATE,
        ),
        EffectDefinition(
            kind="inout_offset",
            label=tr_later("ずれた所から登場"),
            category=tr_later("登場・退場"),
            parameters=(
                TrackSpec("offset_x", "X", -4000, 4000, 100, step=1, unit="px"),
                TrackSpec("offset_y", "Y", -4000, 4000, 0, step=1, unit="px"),
                TrackSpec("offset_z", tr_later("手前へ"), -4000, 4000, 0, step=1, unit="px"),
                *_in_out_specs(),
            ),
            fragment_shader=_INOUT_OFFSET,
        ),
        EffectDefinition(
            kind="inout_skew",
            label=tr_later("傾いて登場"),
            category=tr_later("登場・退場"),
            parameters=(
                TrackSpec("angle_x", tr_later("横の傾き"), -89, 89, 30, unit=tr_later("度")),
                TrackSpec("angle_y", tr_later("縦の傾き"), -89, 89, 0, unit=tr_later("度")),
                *_in_out_specs(),
            ),
            fragment_shader=_INOUT_SKEW,
        ),
        EffectDefinition(
            kind="inout_blur",
            label=tr_later("ぼけて登場"),
            category=tr_later("登場・退場"),
            parameters=(
                TrackSpec("radius", tr_later("範囲"), 0, 96, 20, unit="px"),
                *_in_out_specs(),
                # AviUtl2 から読んだ物だけが AviUtl2 と同じにする
                # そのときの 範囲 は帯の長さに対する割合
                SelectSpec("manner", tr_later("効き方"), INOUT_MANNERS, "native"),
                TrackSpec("spread", tr_later("位置のずれ"), -10, 10, 0, step=0.1),
            ),
            fragment_shader=_INOUT_BLUR,
            clock=_scatter_clock,
            passes=2,
            unused=_scatter_unused,
            pass_count=_scatter_passes,
        ),
        EffectDefinition(
            kind="skew",
            label=tr_later("斜め変形"),
            category=tr_later("変形"),
            parameters=(
                TrackSpec("angle_x", tr_later("横の傾き"), -89, 89, 0, unit=tr_later("度")),
                TrackSpec("angle_y", tr_later("縦の傾き"), -89, 89, 0, unit=tr_later("度")),
                TrackSpec("center_x", tr_later("中心 X"), -4000, 4000, 0, step=1, unit="px"),
                TrackSpec("center_y", tr_later("中心 Y"), -4000, 4000, 0, step=1, unit="px"),
            ),
            fragment_shader=_SKEW,
        ),
        EffectDefinition(
            kind="spiral",
            label=tr_later("渦巻き"),
            category=tr_later("変形"),
            parameters=(
                TrackSpec("angle", tr_later("角度"), -3600, 3600, 90, unit=tr_later("度")),
                CheckSpec("outer", tr_later("外側ほど回す"), False),
                *_pivot_specs(),
            ),
            fragment_shader=_SPIRAL,
            turns_object=True,
        ),
        EffectDefinition(
            kind="wave",
            label=tr_later("波"),
            category=tr_later("変形"),
            parameters=(
                TrackSpec("angle", tr_later("進む向き"), -360, 360, 0, unit=tr_later("度")),
                TrackSpec("direction", tr_later("揺れる向き"), -360, 360, 90, unit=tr_later("度")),
                TrackSpec("amplitude", tr_later("振幅"), 0, 2000, 20, step=1, unit="px"),
                TrackSpec("wavelength", tr_later("波長"), 1, 4000, 100, step=1, unit="px"),
                TrackSpec("period", tr_later("周期"), 0, 60, 1, step=0.01, unit=tr_later("秒")),
            ),
            fragment_shader=_WAVE_DISTORT,
            clock=_distort_clock,
        ),
        EffectDefinition(
            kind="mesh_deform",
            label=tr_later("四隅の変形"),
            category=tr_later("変形"),
            parameters=(
                *(
                    TrackSpec(
                        f"point{index}_{axis}",
                        fill_later("{label} {axis}", label=corner, axis=axis.upper()),
                        -4000,
                        4000,
                        0,
                        1,
                        "px",
                    )
                    for index, corner in enumerate(
                        (tr_later("左上"), tr_later("右上"), tr_later("右下"), tr_later("左下"))
                    )
                    for axis in ("x", "y")
                ),
                # 四隅より細かい格子 互換層が入れる 入っていなければ上の四隅で動く
                # 点は四隅のスライダと同じく画面の画素のずれ 縮めずに渡すと、画質を
                # 落としたプレビューでだけ格子の歪みが 2 倍・4 倍に出る
                GridSpec("grid", tr_later("格子"), maximum=MESH_MAX_POINTS, pixels=True),
                # AviUtl2 の 簡易変形 と メッシュ変形 は点を絵の真ん中からの位置で持つ（#594）
                # 既定は前からのずれのまま 足す前の作品はこの欄が無くても同じ絵で開く
                CheckSpec("absolute", tr_later("点を絵の真ん中からの位置で持つ"), False),
                TrackSpec("amount", tr_later("変形率"), 0, 100, 100, unit="%"),
                # AviUtl2 の粗い 分割数 は升を三角で描いた 読み込んだ物だけが使う（#594）
                # 既定の 0 は前からの双一次のまま
                ValueSpec(
                    "triangles",
                    tr_later("三角で描く分割数（0 でなめらか）"),
                    0,
                    0,
                    MESH_MAX_TRIANGLES,
                ),
            ),
            fragment_shader=_MESH,
        ),
        EffectDefinition(
            kind="circular_duplicate",
            label=tr_later("円形に複製"),
            category=tr_later("変形"),
            parameters=(
                ValueSpec("count", tr_later("個数"), 8, 1, 64),
                TrackSpec("radius", tr_later("半径"), 0, 4000, 100, step=1, unit="px"),
                TrackSpec("circumference", tr_later("円周の割合"), 0, 100, 100, unit="%"),
                CheckSpec("synced", tr_later("向きを揃えて回す"), True),
            ),
            fragment_shader=_CIRCULAR_DUPLICATE,
        ),
        EffectDefinition(
            kind="crash",
            label=tr_later("破片になって崩れる"),
            category=tr_later("登場・退場"),
            parameters=(
                TrackSpec("start", tr_later("開始"), 0, 3600, 0, step=0.01, unit=tr_later("秒")),
                TrackSpec("speed", tr_later("再生速度"), 0, 1000, 100, unit="%"),
                TrackSpec("size", tr_later("欠片の大きさ"), 4, 400, 50, step=1, unit="px"),
                TrackSpec("fly", tr_later("飛ぶ速さ"), 0, 1000, 100, unit="%"),
                TrackSpec("fall", tr_later("落ちる速さ"), 0, 1000, 100, unit="%"),
                TrackSpec("delay", tr_later("ばらつき"), 0, 1000, 100, unit="%"),
                TrackSpec("impact", tr_later("衝撃"), 0, 1000, 100, unit="%"),
                TrackSpec("spread", tr_later("散らばり"), 0, 1000, 100, unit="%"),
                TrackSpec("spin", tr_later("欠片の回転"), 0, 1000, 0, unit="%"),
                manner_spec(),
            ),
            fragment_shader=_CRASH,
            pieces=Pieces(size="size", minimum=4.0, vertex_shader=_CRASH_PIECE),
        ),
        EffectDefinition(
            kind="dissolve",
            label=tr_later("粒子化"),
            category=tr_later("登場・退場"),
            parameters=(
                TrackSpec("start", tr_later("開始"), 0, 3600, 0, step=0.01, unit=tr_later("秒")),
                TrackSpec("play", tr_later("再生速度"), 0, 1000, 100, unit="%"),
                TrackSpec("speed", tr_later("速度"), 0, 1000, 20, unit="%"),
                TrackSpec("emitter_x", tr_later("起点 X"), -4000, 4000, 0, step=1, unit="px"),
                TrackSpec("emitter_y", tr_later("起点 Y"), -4000, 4000, 0, step=1, unit="px"),
                TrackSpec("angle", tr_later("飛ぶ向き"), -360, 360, 0, unit=tr_later("度")),
                TrackSpec("fly", tr_later("粒の速さ"), 0, 1000, 100, unit="%"),
                TrackSpec("grow", tr_later("広がる速さ"), 0, 1000, 100, unit="%"),
                TrackSpec("wobble", tr_later("ゆらぎ"), 0, 1000, 100, unit="%"),
                TrackSpec("distortion", tr_later("ゆがみ"), 0, 1000, 100, unit="%"),
                TrackSpec("blur", tr_later("ぼかし"), 0, 200, 10, step=1, unit="px"),
                # 下限は描く側の升目の下限（:data:`_DISSOLVE_MIN_GRAIN`）とそろえる 1 を選べても
                # 描く側が 2 へ引き上げ、粒が小さくならない
                TrackSpec(
                    "grain", tr_later("粒の大きさ"), _DISSOLVE_MIN_GRAIN, 100, 2, step=1, unit="px"
                ),
            ),
            fragment_shader=_DISSOLVE,
            pieces=Pieces(size="grain", minimum=_DISSOLVE_MIN_GRAIN, vertex_shader=_DISSOLVE_PIECE),
        ),
        EffectDefinition(
            kind="noise_displacement",
            label=tr_later("ノイズで歪める"),
            category=tr_later("変形"),
            parameters=(
                TrackSpec("amount_x", tr_later("X のずれ"), -4000, 4000, 20, step=1, unit="px"),
                TrackSpec("amount_y", tr_later("Y のずれ"), -4000, 4000, 20, step=1, unit="px"),
                SelectSpec(
                    "noise",
                    tr_later("ノイズ"),
                    (
                        ("block", tr_later("ブロック")),
                        ("perlin", tr_later("パーリン")),
                        ("random", tr_later("ランダム")),
                        ("voronoi", tr_later("ボロノイ")),
                        ("cellular", tr_later("セル")),
                    ),
                    "perlin",
                ),
                TrackSpec("strength", tr_later("強さ"), 0, 400, 100, unit="%"),
                TrackSpec("threshold", tr_later("しきい値"), 0, 100, 0, unit="%"),
                TrackSpec("levels", tr_later("階調"), 2, 256, 256, step=1),
                ValueSpec("octaves", tr_later("重ねる数"), 5, 1, 8),
                TrackSpec("offset_x", tr_later("位置 X"), -10000, 10000, 0, step=1, unit="px"),
                TrackSpec("offset_y", tr_later("位置 Y"), -10000, 10000, 0, step=1, unit="px"),
                TrackSpec("offset_z", tr_later("位置 Z"), -10000, 10000, 0, step=1),
                # 1 秒に進む画面の画素 単位の px/秒 は PIXEL_UNITS に無いので明に書く
                # 縮めないと、画質を落としたプレビューでだけ模様が速く流れる
                TrackSpec(
                    "speed_x",
                    tr_later("速さ X"),
                    -10000,
                    10000,
                    0,
                    step=1,
                    unit=tr_later("px/秒"),
                    pixels=True,
                ),
                TrackSpec(
                    "speed_y",
                    tr_later("速さ Y"),
                    -10000,
                    10000,
                    0,
                    step=1,
                    unit=tr_later("px/秒"),
                    pixels=True,
                ),
                TrackSpec("speed_z", tr_later("速さ Z"), -10000, 10000, 0, step=1),
                TrackSpec("scale_x", tr_later("大きさ X"), 1, 10000, 100, unit="%"),
                TrackSpec("scale_y", tr_later("大きさ Y"), 1, 10000, 100, unit="%"),
                TrackSpec("scale_z", tr_later("大きさ Z"), 1, 10000, 100, unit="%"),
            ),
            fragment_shader=_NOISE_DISPLACEMENT,
            clock=_warp_clock,
        ),
    )
    for definition in definitions:
        registry.register(definition)
