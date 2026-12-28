"""カメラ制御（#592）の板を、奥行きで前後を決めて描く

カメラ制御が受け持つクリップは、1 本ずつ絵にしてから板として 3D に置く（板の置き方は
:mod:`sashimono.engine.camera3d`） ここは置いた板を合成先へ描く所

前後の決まりは AviUtl2 に描かせて測った

- 不透明な所は画素ごとに奥行きで決まる 交わる 2 枚は交わった線で前後が入れ替わる
  → 不透明な画素だけで深さのバッファを作る（1 回目）
- 半透明の所は描く順に依らず奥から手前へ重なる 透明な所（円の角）は奥の物を隠さない
  → 2 回目に、半透明の画素だけを板の奥行きの順（奥から）に、深さを書かずに重ねる
  1 回目の深さで試すので、不透明な物の後ろへ回った半透明は隠れる
  立体は 1 つの中の三角形も奥から並べ直して描く（材質の並びに依らない）

同じ奥行きの不透明な 2 枚は、既定では後のレイヤーが前（深さの比べを「以下」にして後から
描く） AviUtl2 は半分ずつ混ぜる（3 枚なら後の物ほど半分ずつ重なる） カメラ制御の効き方で
AviUtl2 と同じを選ぶと、1 回目に 1 枚描くたびに深さを写し取り、前の物と同じ奥行きの画素
だけを半分の濃さで重ねる
写し取りは 1 枚ごとに要るので、.aup2 から読んだ物だけが使う

深さは線形の奥行き（カメラからの距離を :data:`~sashimono.engine.camera3d.FAR` で割った値）で
書く GL の既定の深さは奥ほど粗くなり、1024 画素先で 1 画素の違いが 1e-6 ほどしか無く、
同じ奥行きかどうかを見分けられない
"""

from __future__ import annotations

import ctypes
import functools
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace

import numpy as np
from OpenGL import GL

from sashimono.engine.camera3d import FAR, CameraView
from sashimono.engine.gpu.glutil import Framebuffer, Program, ScreenQuad, ShaderError
from sashimono.engine.lighting import DIFFUSE, MAX_LIGHTS, Light, Lighting
from sashimono.native import MESH_STRIDE

__all__ = ["DepthScene", "Mesh", "Plane"]

#: 不透明と見なす下限 8 ビットに書き出したとき 255 に丸まる幅
_OPAQUE = 254.5 / 255.0

#: 深度ぼけの奥行きに入れる濃さの下限 8 ビットで 0 に丸まる所は入れない
_VISIBLE = 0.5 / 255.0

#: ブルームの元にする光の余り（明るさ − 1）の上限とべき
#: AviUtl2 で平行光源の明るさを 20・35・50 と上げると、にじみは余りの 1.3 乗ほどで強まり、
#: 65 から上（余りが 0.57 ほど）では変わらなかった
GLOW_CAP = 0.57
GLOW_POWER = 1.3

#: 影の絵の数（シェーダの配列の長さ） 光 1 つに 1 枚 広く照らすスポットは 5 か 6 枚を使う
MAX_SHADOWS = 8

#: 1 枚の写し方で受け持てるスポットの広がり（光の軸からの度） これより広いスポットは、
#: 90 度ずつの写し方（前と横の 4 つ、さらに広ければ後ろも）に分けて影を描く 1 枚で写す角度を
#: 抑えると、照らす範囲（最大で軸から 135 度）の外れで光は届くのに影の絵の外になり、遮る物が
#: あっても明るいまま残る（#653 の CodeRabbit）
_ONE_VIEW_ANGLE = 80.0
#: 前と横の 4 つの写し方で、どの向きでも受け持てる広がり（立方体の角の向き 125 度より狭く取る）
_FIVE_VIEW_ANGLE = 120.0

#: 同じ奥行きと見なす幅（画素） 同じ面の 2 枚でも、四隅から補間した奥行きはわずかにずれる
_SAME_DEPTH = 0.05

_VERTEX_SHADER = """
#version 430 core
layout(location = 0) in vec2 a_position;
out vec2 v_uv;
out float v_depth;
out vec3 v_world;
out vec3 v_normal;
out vec4 v_color;
// 面の向き（表 Y 下向き）
uniform vec4 u_normal;
// 四隅のクリップ空間の位置 並びは左下・右下・左上・右上（ScreenQuad の頂点の順）
uniform vec4 u_clip[4];
// 四隅のカメラからの奥行き（画素）
uniform float u_depth[4];
// 四隅の空間の位置（Y 下向き 画素） 光を当てるときに使う
uniform vec4 u_world[4];
void main() {
    gl_Position = u_clip[gl_VertexID];
    v_depth = u_depth[gl_VertexID];
    v_world = u_world[gl_VertexID].xyz;
    v_normal = u_normal.xyz;
    v_color = vec4(1.0);
    // 板の絵は GL の向き（下が 0）で写してある
    v_uv = a_position * 0.5 + 0.5;
}
"""

#: 立体（立方体・球体・簡易変形・小物・モデルファイル）の頂点 並びは
#: :data:`sashimono.native.MESH_STRIDE` の 12 個（位置・面の向き・絵の位置・色）
_MESH_VERTEX_SHADER = """
#version 430 core
layout(location = 0) in vec3 a_position;
layout(location = 1) in vec3 a_normal;
layout(location = 2) in vec2 a_uv;
layout(location = 3) in vec4 a_color;
out vec2 v_uv;
out float v_depth;
out vec3 v_world;
out vec3 v_normal;
out vec4 v_color;
// 形の座標を空間へ（変形の置き方） 面の向きは回転だけを掛けて長さを戻す
uniform mat4 u_model;
uniform mat3 u_turn;
// 形の座標をそのままクリップ空間へ 置き方とカメラを倍精度で掛けてから渡す 空間の座標を
// 単精度で通すと、カメラと物が原点から遠いほど奥行きの丸めが大きくなり、手前の限りちょうどの
// 面が立体だけ消える（PR #670 の CodeRabbit の指摘）
uniform mat4 u_model_to_clip;
// 3 行目が空間の点のカメラからの奥行き
uniform vec4 u_depth_row;
// 絵の位置は左上が 0 板の絵（GL の向き）は返し、読み込んだ絵（上の行から並ぶ）は返さない
uniform bool u_flip_v;
void main() {
    vec4 world = u_model * vec4(a_position, 1.0);
    gl_Position = u_model_to_clip * vec4(a_position, 1.0);
    v_depth = dot(u_depth_row, world);
    v_world = world.xyz;
    v_normal = normalize(u_turn * a_normal);
    v_color = a_color;
    v_uv = vec2(a_uv.x, u_flip_v ? 1.0 - a_uv.y : a_uv.y);
}
"""

_FRAGMENT_SHADER = (
    (
        """
#version 430 core
#define MAX_LIGHTS {lights}
#define MAX_SHADOWS {shadows}
#define SELF_BASE 0.64
#define SELF_GAIN 0.86
in vec2 v_uv;
in float v_depth;
in vec3 v_world;
in vec3 v_normal;
in vec4 v_color;
layout(location = 0) out vec4 frag_color;
// ライトブルームの元 光が 1 を超えた分（事前乗算 a は覆う割合）
layout(location = 1) out vec4 glow_color;
uniform sampler2D u_texture;
// 0 不透明な所だけ（深さを作る） 1 半透明な所だけ 2 色の付いた所すべての奥行き（深度ぼけ用）
uniform int u_pass;
uniform float u_opaque;
// 2 回目で奥行きに入れる濃さの下限
uniform float u_visible;
// ブルームの元を作るか 光の余りの上限とべき
uniform bool u_glow;
uniform float u_glow_cap;
uniform float u_glow_power;
uniform float u_far;
// 同じ奥行きの物を半分ずつ混ぜる（AviUtl2 の決まり） u_previous は前までの深さの写し
uniform bool u_mix;
uniform sampler2D u_previous;
uniform float u_same;

// 裏から見ているときは裏の向き（v_normal を返した物）で光を受ける
uniform vec4 u_eye;
// 裏から見える所を描かない（カメラ制御オプション）
uniform bool u_cull;

// 光 u_lit が偽なら元の色のまま（光源が 1 つも無い）
uniform bool u_lit;
// 光源が無くても決まった光で陰を付ける（ランダム小物配置の球形 AviUtl2 は光源の無いカメラ
// でも右上の手前から当たったような陰を付けた 平らな形は陰を付けず白いままだった）
uniform bool u_self_lit;
// 撮り終えた絵の板（:attr:`Plane.shot`） 光は撮った時に当たっているので当て直さない
uniform bool u_shot;
// キャンバスがリニアの値を持つか 光は AviUtl2 と同じく sRGB の値に掛ける
uniform bool u_linear;
uniform vec4 u_base;
uniform int u_light_count;
// 種類（0 平行 1 点 2 スポット）・明るさ・減衰・影の番号（無ければ -1）
uniform vec4 u_light_a[MAX_LIGHTS];
uniform vec4 u_light_color[MAX_LIGHTS];
// 位置（w はスポットの内側の cos）
uniform vec4 u_light_pos[MAX_LIGHTS];
// 平行は光の来る向き、スポットは光の軸（w は外側の cos）
uniform vec4 u_light_dir[MAX_LIGHTS];
uniform float u_shininess;
uniform float u_diffuse;
uniform float u_specular;

// 影 光から見た奥行きの絵と、空間の点をその絵へ写す行列
uniform sampler2D u_shadow[MAX_SHADOWS];
uniform mat4 u_shadow_matrix[MAX_SHADOWS];
// 1 画素の空間の大きさ（平行） 0 ならスポットで、w から求める
uniform vec4 u_shadow_info[MAX_SHADOWS];
uniform int u_shadow_reach;

vec3 encode(vec3 c) {
    c = max(c, 0.0);
    return mix(c * 12.92, 1.055 * pow(c, vec3(1.0 / 2.4)) - 0.055, step(0.0031308, c));
}
vec3 decode(vec3 c) {
    c = max(c, 0.0);
    return mix(c / 12.92, pow((c + 0.055) / 1.055, vec3(2.4)), step(0.04045, c));
}

// 影の絵の 1 画素と比べて、光が届くなら 1
float shadow_hit(int index, ivec2 at, float depth) {
    ivec2 last = textureSize(u_shadow[index], 0) - 1;
    return depth <= texelFetch(u_shadow[index], clamp(at, ivec2(0), last), 0).r ? 1.0 : 0.0;
}

float shadow_of(int index, vec3 world, float facing) {
    vec4 q = u_shadow_matrix[index] * vec4(world, 1.0);
    if (q.w <= 0.0) return 1.0;
    vec2 uv = q.xy / q.w * 0.5 + 0.5;
    if (any(lessThan(uv, vec2(0.0))) || any(greaterThan(uv, vec2(1.0)))) return 1.0;
    vec4 info = u_shadow_info[index];
    float texel = info.x > 0.0 ? info.x : q.w * info.y;
    // 傾いた面ほど 1 画素の中で奥行きが変わる その分だけずらして、面が自分に影を落とさない
    float slope = sqrt(max(1.0 - facing * facing, 0.0)) / max(facing, 0.05);
    float bias = texel * (1.5 + min(slope, 20.0)) / info.z;
    float depth = q.z / info.z - bias;
    vec2 size = vec2(textureSize(u_shadow[index], 0));
    // 4 つの画素の比べを距離で混ぜる（双線形） 比べた結果を混ぜないと、影の縁が画素の
    // 四角のまま階段になる
    vec2 texel_pos = uv * size - 0.5;
    vec2 base = floor(texel_pos);
    vec2 f = texel_pos - base;
    float lit = 0.0;
    float count = 0.0;
    for (int y = -u_shadow_reach; y <= u_shadow_reach; ++y) {
        for (int x = -u_shadow_reach; x <= u_shadow_reach; ++x) {
            ivec2 at = ivec2(base) + ivec2(x, y);
            float a = shadow_hit(index, at, depth);
            float b = shadow_hit(index, at + ivec2(1, 0), depth);
            float c = shadow_hit(index, at + ivec2(0, 1), depth);
            float d = shadow_hit(index, at + ivec2(1, 1), depth);
            lit += mix(mix(a, b, f.x), mix(c, d, f.x), f.y);
            count += 1.0;
        }
    }
    return lit / count;
}

// 光の影の絵が何枚か（広いスポットは 90 度ずつの写し方に分ける）のうち、点を写せる物で見る
float shadow_for(int first, vec3 world, float facing) {
    int views = max(int(u_shadow_info[first].w), 1);
    for (int k = 0; k < views; ++k) {
        int index = first + k;
        vec4 q = u_shadow_matrix[index] * vec4(world, 1.0);
        if (q.w <= 0.0) continue;
        vec2 uv = q.xy / q.w * 0.5 + 0.5;
        if (any(lessThan(uv, vec2(0.0))) || any(greaterThan(uv, vec2(1.0)))) continue;
        return shadow_of(index, world, facing);
    }
    return 1.0;
}

vec3 light_at(vec3 world, vec3 normal, vec3 view) {
    vec3 total = u_base.rgb;
    for (int i = 0; i < u_light_count; ++i) {
        vec4 a = u_light_a[i];
        int kind = int(a.x);
        vec3 towards;
        float amount = a.y;
        if (kind == 0) {
            towards = u_light_dir[i].xyz;
        } else {
            vec3 offset = u_light_pos[i].xyz - world;
            float distance = length(offset);
            towards = offset / max(distance, 1e-6);
            float reach = distance * a.z;
            amount /= 1.0 + reach * reach;
            if (kind == 2) {
                float along = dot(-towards, u_light_dir[i].xyz);
                amount *= smoothstep(u_light_dir[i].w, u_light_pos[i].w, along);
            }
        }
        float facing = dot(normal, towards);
        if (facing <= 0.0 || amount <= 0.0) continue;
        if (a.w >= 0.0) amount *= shadow_for(int(a.w), world, facing);
        vec3 half_way = normalize(towards + view);
        float shine = pow(max(dot(normal, half_way), 0.0), u_shininess) * u_specular;
        total += u_light_color[i].rgb * amount * (u_diffuse * facing + shine);
    }
    return total;
}

void main() {
    // 事前乗算のまま 頂点の色（小物・モデルの材質 符号化した値）は、合成がリニアなら
    // 戻してから掛ける 濃さ（a）は色にも掛けて事前乗算を保つ
    vec3 tint = u_linear ? decode(v_color.rgb) : v_color.rgb;
    vec4 color = texture(u_texture, v_uv) * vec4(tint * v_color.a, v_color.a);
    bool opaque = color.a >= u_opaque;
    bool skip = u_pass == 0 ? !opaque
        : u_pass == 1 ? (opaque || color.a <= 0.0)
        : color.a < u_visible;
    if (skip) discard;
    vec3 view = normalize(u_eye.xyz - v_world);
    vec3 normal = normalize(v_normal);
    if (dot(normal, view) < 0.0) {
        if (u_cull) discard;
        normal = -normal;
    }
    float depth = v_depth / u_far;
    gl_FragDepth = depth;
    if (u_pass == 2) {
        // 深度ぼけ用の 3 回目は奥行きをそのまま書き、撮り終えた絵の板かを色の 1 つ目へ書く
        // 撮った時に深度ぼけは掛かっているので、後のぼけはその画素で掛け直さない 奥行きを
        // 焦点に置き換えると、奥の撮った絵の板が手前の物のぼけまで消す（#654 の CodeRabbit）
        frag_color = vec4(u_shot ? 1.0 : 0.0, 0.0, 0.0, 0.0);
        glow_color = vec4(0.0);
        return;
    }
    // 覆う所は奥のブルームの元を隠す 光が 1 を超えなければ色は 0 のまま
    vec4 glow = vec4(0.0, 0.0, 0.0, color.a);
    if (u_lit && !u_shot && color.a > 0.0) {
        vec3 straight = color.rgb / color.a;
        if (u_linear) straight = encode(straight);
        vec3 lit = straight * light_at(v_world, normal, view);
        straight = min(lit, vec3(1.0));
        if (u_glow) {
            // AviUtl2 は明るさ（sRGB の値の輝度）が 1 を超えた分だけをにじませる
            // 光の無い板・光沢度 0・灰色の板・赤い板はにじまなかった
            float over = dot(lit, vec3(0.299, 0.587, 0.114)) - 1.0;
            if (over > 0.0) {
                glow.rgb = straight * pow(min(over, u_glow_cap), u_glow_power) * color.a;
            }
        }
        if (u_linear) straight = decode(straight);
        color.rgb = straight * color.a;
    }
    if (!u_lit && u_self_lit && color.a > 0.0) {
        // 向きと強さは AviUtl2 の白い球の明るさを縁と中ほどで測って合わせた値
        vec3 towards = normalize(vec3(1.0, -1.0, -1.0));
        float facing = max(dot(normal, towards), 0.0);
        color.rgb = min(color.rgb * (SELF_BASE + SELF_GAIN * facing), vec3(color.a));
    }
    if (u_pass == 0 && u_mix) {
        float before = texelFetch(u_previous, ivec2(gl_FragCoord.xy), 0).r;
        if (before < 1.0 && abs(before - depth) * u_far <= u_same) {
            color *= 0.5;
            glow *= 0.5;
        }
    }
    frag_color = color;
    glow_color = glow;
}
"""
    )
    .replace("{lights}", str(MAX_LIGHTS))
    .replace("{shadows}", str(MAX_SHADOWS))
)


_SHADOW_VERTEX = """
#version 430 core
layout(location = 0) in vec2 a_position;
out vec2 v_uv;
out float v_depth;
out float v_alpha;
// 四隅を光から見たクリップ空間へ写した位置と、光からの奥行き（画素）
uniform vec4 u_clip[4];
uniform float u_depth[4];
void main() {
    vec4 clip = u_clip[gl_VertexID];
    gl_Position = vec4(clip.xy, 0.0, clip.w);
    v_depth = u_depth[gl_VertexID];
    v_uv = a_position * 0.5 + 0.5;
    // 板の不透明度は絵に入っている 頂点の側は 1
    v_alpha = 1.0;
}
"""

_MESH_SHADOW_VERTEX = """
#version 430 core
layout(location = 0) in vec3 a_position;
layout(location = 2) in vec2 a_uv;
layout(location = 3) in vec4 a_color;
out vec2 v_uv;
out float v_depth;
out float v_alpha;
uniform mat4 u_model;
uniform mat4 u_shadow;
uniform bool u_flip_v;
void main() {
    vec4 clip = u_shadow * (u_model * vec4(a_position, 1.0));
    gl_Position = vec4(clip.xy, 0.0, clip.w);
    v_depth = clip.z;
    v_uv = vec2(a_uv.x, u_flip_v ? 1.0 - a_uv.y : a_uv.y);
    // 立体の不透明度（クリップの不透明度と MTL の d・Tr）は頂点の色の濃さにある 絵だけで見ると、
    // 不透明度 0 の立体や透明にした材質も影を落とす（#654 の CodeRabbit）
    v_alpha = a_color.a;
}
"""

_SHADOW_FRAGMENT = """
#version 430 core
in vec2 v_uv;
in float v_depth;
in float v_alpha;
out vec4 frag_color;
uniform sampler2D u_texture;
uniform float u_far;
void main() {
    // 影を落とすのは半分より濃い所 薄い所まで落とすと、円の角のような透明な所まで影になる
    // 濃さは絵と頂点の不透明度の積
    if (texture(u_texture, v_uv).a * v_alpha < 0.5) discard;
    gl_FragDepth = clamp(v_depth / u_far, 0.0, 1.0);
    frag_color = vec4(0.0);
}
"""


@dataclass(frozen=True, slots=True)
class Plane:
    """1 枚の板

    ``texture`` は板の絵（事前乗算 GL の向き）、``corners`` は四隅の空間の位置
    （左下・右下・左上・右上 Y 下向きの空間 画素） ``order`` はレイヤーの順（奥の物ほど小さい）
    ``gloss`` は光沢度（0..100 材質設定）、``cull`` は裏から見える所を描かないか
    ``mirrored`` は置き方に反転を含む板（当てたグループ制御の左右・上下反転） 四隅の並びが
    裏返るので、表の向きを戻す 戻さないと、反転しただけの板が裏から見えたことになり、
    裏面を描かない設定で消え、光も裏から当たる
    """

    texture: int
    corners: tuple[tuple[float, float, float], ...]
    order: int
    gloss: float = 70.0
    cull: bool = False
    mirrored: bool = False
    #: 別のカメラで撮り終えた絵を、画面の同じ所へ戻すための板（四隅は撮ったカメラの射影を打ち消す
    #: 所） 光と影は撮った時に当たっているので、当て直さず影も落とさない
    shot: bool = False

    def normal(self) -> np.ndarray:
        """表の向き 何も回していない板はカメラ（Z の負）を向く"""
        points = np.asarray(self.corners, dtype=np.float64)
        normal = np.cross(points[1] - points[0], points[2] - points[0])
        if self.mirrored:
            normal = -normal
        length = float(np.linalg.norm(normal))
        return np.array([0.0, 0.0, -1.0]) if length < 1e-12 else normal / length


@dataclass(frozen=True, slots=True, eq=False)
class Mesh:
    """1 つの立体（立方体・球体・簡易変形の面・小物・モデルファイル）

    ``vertices`` は形の座標の頂点（:data:`sashimono.native.MESH_STRIDE` 個ずつ 三角形の列）
    ``pose`` は形の座標を空間へ置く 4x4（変形の置き方） ``parts`` は絵ごとの
    （テクスチャ, 始めの頂点, 頂点の数, 絵の上下を返すか） 板と同じく ``order`` はレイヤーの順
    """

    vertices: np.ndarray
    pose: np.ndarray
    parts: tuple[tuple[int, int, int, bool], ...]
    order: int
    gloss: float = 70.0
    cull: bool = False
    #: 光源が無いときも決まった光で陰を付けるか（ランダム小物配置）
    self_lit: bool = False

    def centre(self) -> np.ndarray:
        """置いた形の真ん中（半透明を奥から重ねる順に使う）"""
        if len(self.vertices) == 0:
            return np.asarray(self.pose[:3, 3], dtype=np.float64)
        local = self.vertices[:, :3].astype(np.float64).mean(axis=0)
        return np.asarray(self.pose[:3, :3] @ local + self.pose[:3, 3], dtype=np.float64)

    def corners(self) -> np.ndarray:
        """置いた形を囲む箱の 8 隅（空間の位置 ``(8, 3)``） 深度ぼけの半径が形の手前から奥まで
        届くかを見るのに使う 頂点を全部写すと、大きなモデルでコマごとに重い
        """
        if len(self.vertices) == 0:
            return np.asarray(self.pose[:3, 3], dtype=np.float64).reshape(1, 3)
        points = self.vertices[:, :3].astype(np.float64)
        low, high = points.min(axis=0), points.max(axis=0)
        box = np.array(
            [
                [x, y, z]
                for x in (low[0], high[0])
                for y in (low[1], high[1])
                for z in (low[2], high[2])
            ]
        )
        return np.asarray(box @ self.pose[:3, :3].T + self.pose[:3, 3], dtype=np.float64)

    def turn(self) -> np.ndarray:
        """面の向きへ掛ける 3x3（置き方の逆の転置 拡大の偏りで向きが歪まない）"""
        linear = np.asarray(self.pose[:3, :3], dtype=np.float64)
        try:
            return np.asarray(np.linalg.inv(linear).T, dtype=np.float64)
        except np.linalg.LinAlgError:
            return np.eye(3)


@dataclass(frozen=True, slots=True)
class _ShadowView:
    """光から見た写し方 ``matrix`` の 3 行目は光からの奥行き（画素） 4 行目は w"""

    matrix: np.ndarray
    #: 平行光源の 1 画素の空間の大きさ（スポットは 0）
    texel: float
    #: スポットの 1 画素の大きさを奥行きから求める係数（平行は 0）
    spread: float
    #: 同じ光の影の絵の数（光の 1 枚目にだけ意味がある）
    views: int = 1


def _look(forward: np.ndarray, tilt: float = 0.0) -> np.ndarray:
    """``forward`` を前とする右・下・前の 3 本（行）"""
    forward = forward / max(float(np.linalg.norm(forward)), 1e-12)
    up = np.array([0.0, -1.0, 0.0])
    if abs(float(np.dot(forward, up))) > 0.999:
        up = np.array([0.0, 0.0, 1.0])
    right = np.cross(forward, up)
    right /= float(np.linalg.norm(right))
    down = np.cross(forward, right)
    if tilt:
        angle = np.radians(tilt)
        c, s = float(np.cos(angle)), float(np.sin(angle))
        right, down = c * right - s * down, s * right + c * down
    return np.stack([right, down, forward])


def _shadow_views(light: Light, centre: Sequence[float], size: int) -> list[_ShadowView]:
    """影の絵の写し方 平行は ``影の範囲`` の四角を真っすぐ、スポットは光の広がりで写す

    広く照らすスポットは、光の軸と横の 4 つ（さらに広ければ後ろも）の 90 度ずつの写し方に分ける
    """
    if light.kind == 0:
        return [_parallel_view(light, centre, size)]
    towards = np.asarray(light.towards, dtype=np.float64)
    reach = float(np.degrees(np.arccos(max(light.cone_outer, -1.0))))
    if reach + 2.0 <= _ONE_VIEW_ANGLE:
        return [_spot_view(light, towards, reach + 2.0, size)]
    right, down, forward = _look(towards)
    faces = [forward, right, -right, down, -down]
    if reach > _FIVE_VIEW_ANGLE:
        faces.append(-forward)
    views = [_spot_view(light, face, 45.0, size) for face in faces]
    return [replace(views[0], views=len(views)), *views[1:]]


def _parallel_view(light: Light, centre: Sequence[float], size: int) -> _ShadowView:
    matrix = np.zeros((4, 4))
    rows = _look(-np.asarray(light.towards, dtype=np.float64), light.tilt)
    half = light.shadow_range / 2.0
    origin = np.asarray(centre, dtype=np.float64)
    matrix[0, :3] = rows[0] / half
    matrix[1, :3] = -rows[1] / half
    matrix[2, :3] = rows[2]
    matrix[0, 3] = -float(rows[0] @ origin) / half
    matrix[1, 3] = float(rows[1] @ origin) / half
    # 奥行きは 0..FAR へ収める 真ん中を範囲の中心に置く
    matrix[2, 3] = -float(rows[2] @ origin) + FAR / 2.0
    matrix[3, 3] = 1.0
    return _ShadowView(matrix=matrix, texel=light.shadow_range / size, spread=0.0)


def _spot_view(light: Light, forward: np.ndarray, angle: float, size: int) -> _ShadowView:
    """``forward`` を軸に、軸から ``angle`` 度までを写す 1 枚"""
    matrix = np.zeros((4, 4))
    rows = _look(forward)
    position = np.asarray(light.position, dtype=np.float64)
    scale = 1.0 / float(np.tan(np.radians(angle)))
    matrix[0, :3] = rows[0] * scale
    matrix[1, :3] = -rows[1] * scale
    matrix[2, :3] = rows[2]
    matrix[3, :3] = rows[2]
    matrix[0, 3] = -float(rows[0] @ position) * scale
    matrix[1, 3] = float(rows[1] @ position) * scale
    matrix[2, 3] = -float(rows[2] @ position)
    matrix[3, 3] = -float(rows[2] @ position)
    return _ShadowView(matrix=matrix, texel=0.0, spread=2.0 / scale / size)


class DepthScene:
    """深さのバッファを持つ描画先 色は渡された合成先のキャンバスへ書く"""

    def __init__(self) -> None:
        self._program = Program(_VERTEX_SHADER, _FRAGMENT_SHADER)
        #: 立体を描く係 立体を撮るときに初めて作る（板だけの作品で組み立てを待たない）
        self._mesh_program: Program | None = None
        self._mesh_shadow_program: Program | None = None
        #: 立体の頂点の置き場（VAO, VBO, 半透明を奥から描く三角形の並びの EBO） 立体ごとに 1 つ
        #: 毎コマ中身を送り直す
        self._mesh_buffers: list[tuple[int, int, int]] = []
        #: 半透明の 2 回目を描いている間か 立体は三角形を奥から並べ直して描く（:meth:`_draw_mesh`）
        self._back_to_front = False
        self._shadow_program: Program | None = None
        self._quad = ScreenQuad()
        self._framebuffer = 0
        self._depth = 0
        self._copy_framebuffer = 0
        self._copy = 0
        #: ブルームの元（色の 2 つ目の書き先） 使うときだけ作る
        self._glow = 0
        self._glow_attached = False
        #: 深度ぼけ用の奥行き 半透明の所も入る
        self._soft_framebuffer = 0
        self._soft = 0
        #: 深度ぼけ用の、撮り終えた絵の板の所の印（赤が 1）
        self._soft_shot = 0
        self._size = (0, 0)
        self._color = 0
        #: 影の絵（光ごと） 大きさは品質で変わる
        self._shadows: list[tuple[int, int, int]] = []

    @property
    def depth_texture(self) -> int:
        """最後に描いた絵の、不透明な所の奥行き（カメラからの距離 / FAR 何も無い所は 1）"""
        return self._depth

    @property
    def soft_depth_texture(self) -> int:
        """最後に ``soft_depth`` を付けて描いた絵の、色の付いた所すべての奥行き

        半透明の板も入る（いちばん手前の物） 前後の判定に使う :attr:`depth_texture` は
        不透明な所だけなので、半透明の板だけの場面では何も無いのと同じになる
        深度ぼけはこちらで半径を決める
        """
        return self._soft

    @property
    def soft_shot_texture(self) -> int:
        """:attr:`soft_depth_texture` と同じ時に描いた、撮り終えた絵の板が手前の所の印（赤が 1）

        撮った時にカメラの深度ぼけは掛かっている 後のぼけはこの印の所で掛け直さない
        """
        return self._soft_shot

    @property
    def glow_texture(self) -> int:
        """最後に ``glow`` を付けて描いた絵の、ブルームの元（事前乗算 a は覆う割合）"""
        return self._glow

    def _prepare(self, canvas: Framebuffer) -> None:
        """``canvas`` の色へ深さを添えた描画先を用意する 大きさか色が変われば作り直す"""
        size = (canvas.width, canvas.height)
        if self._framebuffer and size == self._size and canvas.color == self._color:
            return
        self._release_targets()
        # 完成を確かめてから控える 先に控えると、作れなかった描画先を次のコマが使い回す
        framebuffer, depth = _built_target(*size, color=canvas.color)
        self._framebuffer, self._depth = framebuffer, depth
        self._size, self._color = size, canvas.color

    def _prepare_glow(self) -> None:
        """ブルームの元を色の 2 つ目の書き先として結ぶ 結んだあとは描く前に 0 で埋める"""
        if not self._glow:
            self._glow = _color_texture(*self._size)
        if not self._glow_attached:
            GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self._framebuffer)
            GL.glFramebufferTexture2D(
                GL.GL_FRAMEBUFFER, GL.GL_COLOR_ATTACHMENT1, GL.GL_TEXTURE_2D, self._glow, 0
            )
            try:
                _check_complete()
            except ShaderError:
                # 結べなければ外して放す 結んだままだと次のコマも同じ描画先で崩れる
                GL.glFramebufferTexture2D(
                    GL.GL_FRAMEBUFFER, GL.GL_COLOR_ATTACHMENT1, GL.GL_TEXTURE_2D, 0, 0
                )
                GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
                GL.glDeleteTextures([self._glow])
                self._glow = 0
                raise
            self._glow_attached = True

    def _prepare_soft(self) -> None:
        """深度ぼけ用の奥行きの書き先"""
        if self._soft_framebuffer:
            return
        # 完成を確かめてから控える 先に控えると、確かめに失敗した次の呼び出しが確かめずに
        # 作りかけの描画先を使い回す（#653 の CodeRabbit）
        shot = _color_texture(*self._size)
        try:
            self._soft_framebuffer, self._soft = _built_target(*self._size, color=shot)
        except BaseException:
            GL.glDeleteTextures([shot])
            raise
        self._soft_shot = shot

    def _prepare_copy(self) -> None:
        """同じ奥行きを混ぜるときの、深さの写し先"""
        if self._copy_framebuffer:
            return
        self._copy_framebuffer, self._copy = _built_target(*self._size)

    def render(
        self,
        canvas: Framebuffer,
        planes: Sequence[Plane],
        view: CameraView,
        *,
        mix: bool = False,
        lighting: Lighting | None = None,
        linear: bool = False,
        shadow_size: int = 2048,
        shadow_reach: int = 1,
        meshes: Sequence[Mesh] = (),
        glow: bool = False,
        soft_depth: bool = False,
    ) -> None:
        """``planes`` と ``meshes`` を ``view`` から撮って ``canvas``（透明から始めた物）へ描く

        ``lighting`` が無ければ光を当てない ``linear`` はキャンバスがリニアの値を持つか
        ``shadow_size`` は影の絵の 1 辺、``shadow_reach`` は影の縁をならす幅（画素）
        ``glow`` はブルームの元（:attr:`glow_texture`）も描くか ``soft_depth`` は深度ぼけ用の
        奥行き（:attr:`soft_depth_texture`）も描くか どちらも使うときだけ描く
        """
        if not planes and not meshes:
            return
        self._prepare(canvas)
        width, height = self._size
        to_clip = view.clip_matrix() @ view.view_matrix()
        to_view = view.view_matrix()
        # 描く物を（レイヤーの順, 奥行き, 描き方）で並べる 板と立体は同じ決まりで前後が決まる
        items: list[tuple[int, float, Callable[[], None]]] = []
        for plane in planes:
            points = np.array([[*corner, 1.0] for corner in plane.corners], dtype=np.float64)
            clip = points @ to_clip.T
            depth = (points @ to_view.T)[:, 2]
            items.append(
                (
                    plane.order,
                    float(np.mean(depth)),
                    functools.partial(self._draw, plane, clip, depth),
                )
            )
        if meshes:
            slots = self._upload(meshes)
            for mesh, slot in zip(meshes, slots, strict=True):
                centre = to_view @ np.array([*mesh.centre(), 1.0])
                items.append(
                    (
                        mesh.order,
                        float(centre[2]),
                        functools.partial(self._draw_mesh, mesh, slot, to_clip, to_view),
                    )
                )
        # 撮り終えた絵の板は影を落とさない 平らな絵の形の影になり、撮った立体の影と食い違う
        casting = [plane for plane in planes if not plane.shot]
        shadows = self._render_shadows(casting, view, lighting, shadow_size, meshes)

        glow = glow and lighting is not None
        if glow:
            self._prepare_glow()
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self._framebuffer)
        GL.glViewport(0, 0, width, height)
        GL.glClearDepth(1.0)
        GL.glClear(GL.GL_DEPTH_BUFFER_BIT)
        if glow:
            GL.glDrawBuffers(2, [GL.GL_COLOR_ATTACHMENT0, GL.GL_COLOR_ATTACHMENT1])
            GL.glClearBufferfv(GL.GL_COLOR, 1, [0.0, 0.0, 0.0, 0.0])
        else:
            GL.glDrawBuffers(1, [GL.GL_COLOR_ATTACHMENT0])
        GL.glEnable(GL.GL_DEPTH_TEST)
        GL.glDisable(GL.GL_CULL_FACE)
        GL.glEnable(GL.GL_BLEND)
        GL.glBlendFuncSeparate(
            GL.GL_ONE, GL.GL_ONE_MINUS_SRC_ALPHA, GL.GL_ONE, GL.GL_ONE_MINUS_SRC_ALPHA
        )
        programs = [self._program]
        if meshes:
            programs.append(self._mesh_programs()[0])
        for program in programs:
            program.use()
            program.set_float("u_opaque", _OPAQUE)
            program.set_float("u_far", FAR)
            program.set_float("u_same", _SAME_DEPTH)
            program.set_float("u_visible", _VISIBLE)
            program.set_bool("u_glow", glow)
            program.set_float("u_glow_cap", GLOW_CAP)
            program.set_float("u_glow_power", GLOW_POWER)
            program.set_bool("u_mix", mix)
            program.set_vec4("u_eye", (*view.eye, 0.0))
            self._set_lighting(program, lighting, linear, shadows, shadow_reach)
            program.set_int("u_pass", 0)
        try:
            # 1 回目 不透明な所 描く順はレイヤーの順（同じ奥行きでは後の物が前）
            GL.glDepthFunc(GL.GL_LEQUAL)
            GL.glDepthMask(GL.GL_TRUE)
            if mix:
                self._prepare_copy()
            for _order, _depth, draw in sorted(items, key=lambda item: item[0]):
                if mix:
                    self._copy_depth()
                    for program in programs:
                        program.use()
                        program.bind_texture("u_previous", self._copy, unit=1)
                draw()
            # 2 回目 半透明な所 奥の物から（同じ奥行きならレイヤーの順）
            GL.glDepthMask(GL.GL_FALSE)
            for program in programs:
                program.use()
                program.set_bool("u_mix", False)
                program.set_int("u_pass", 1)
            self._back_to_front = True
            try:
                for _order, _depth, draw in sorted(items, key=lambda item: (-item[1], item[0])):
                    draw()
            finally:
                self._back_to_front = False
            if soft_depth:
                # 色の 1 回目と同じレイヤーの順で描く 同じ奥行きでは後の物の印が残る（色と同じ）
                # 並べずに描くと、同じ奥行きの撮った絵の板と普通の板で、色と印が別の板を表す
                # （#654 の CodeRabbit）
                ordered = sorted(items, key=lambda item: item[0])
                self._render_soft_depth(programs, [draw for _order, _depth, draw in ordered])
        finally:
            # 色の書き先を 1 つに戻す ブルームの元を結んだままでも、次に使わない描画で書かない
            GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self._framebuffer)
            GL.glDrawBuffers(1, [GL.GL_COLOR_ATTACHMENT0])
            GL.glDepthMask(GL.GL_TRUE)
            GL.glDisable(GL.GL_DEPTH_TEST)
            GL.glActiveTexture(GL.GL_TEXTURE0)
            GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)

    def _render_soft_depth(
        self, programs: Sequence[Program], draws: Sequence[Callable[[], None]]
    ) -> None:
        """色の付いた所すべての、いちばん手前の奥行きを描く（深度ぼけ用）

        前後を決める深さは不透明な所だけで作る 半透明の板はそこへ入らないので、
        不透明度 99% 以下の板だけの場面では深度ぼけが掛からなくなる 立体も板と同じく入れる
        （入れないと、立体だけの場面で深度ぼけが掛からない）
        """
        self._prepare_soft()
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self._soft_framebuffer)
        # 消す前に書けるようにする 半透明の 2 回目で深さを書かない設定のままだと消えない
        GL.glDepthMask(GL.GL_TRUE)
        GL.glClearColor(0.0, 0.0, 0.0, 0.0)
        GL.glClear(GL.GL_DEPTH_BUFFER_BIT | GL.GL_COLOR_BUFFER_BIT)
        # 色の 1 回目と同じく同じ奥行きでは後の物が勝つ
        GL.glDepthFunc(GL.GL_LEQUAL)
        GL.glDisable(GL.GL_BLEND)
        try:
            for program in programs:
                program.use()
                program.set_int("u_pass", 2)
                program.set_bool("u_lit", False)
            for draw in draws:
                draw()
        finally:
            GL.glEnable(GL.GL_BLEND)
            GL.glDepthFunc(GL.GL_LEQUAL)

    def _set_lighting(
        self,
        program: Program,
        lighting: Lighting | None,
        linear: bool,
        shadows: Sequence[_ShadowView],
        reach: int,
    ) -> None:
        program.set_bool("u_lit", lighting is not None)
        program.set_bool("u_linear", linear)
        # 使わない影の絵の口にも、何か深さの絵を結んでおく 結ばない口は実装によって読めない
        for index in range(MAX_SHADOWS):
            handle = self._shadows[index][1] if index < len(shadows) else self._depth
            program.bind_texture(f"u_shadow[{index}]", handle, unit=2 + index)
        GL.glActiveTexture(GL.GL_TEXTURE0)
        if lighting is None:
            program.set_int("u_light_count", 0)
            return
        program.set_vec4("u_base", (*lighting.base, 0.0))
        program.set_int("u_light_count", len(lighting.lights))
        program.set_float("u_diffuse", DIFFUSE)
        program.set_int("u_shadow_reach", reach)
        shadow_index = 0
        first: list[tuple[float, ...]] = []
        colors: list[tuple[float, ...]] = []
        positions: list[tuple[float, ...]] = []
        directions: list[tuple[float, ...]] = []
        for light in lighting.lights:
            slot = -1.0
            if light.shadow and shadow_index < len(shadows):
                slot = float(shadow_index)
                # 広いスポットは影の絵を何枚か続けて使う 枚数は 1 枚目に書いてある
                shadow_index += shadows[shadow_index].views
            first.append((float(light.kind), light.strength, light.decay, slot))
            colors.append((*light.color, 0.0))
            positions.append((*light.position, light.cone_inner))
            directions.append((*light.towards, light.cone_outer))
        program.set_vec4_array("u_light_a", first)
        program.set_vec4_array("u_light_color", colors)
        program.set_vec4_array("u_light_pos", positions)
        program.set_vec4_array("u_light_dir", directions)
        for index, shadow in enumerate(shadows):
            location = program.location(f"u_shadow_matrix[{index}]")
            if location >= 0:
                GL.glUniformMatrix4fv(
                    location, 1, GL.GL_TRUE, np.asarray(shadow.matrix, dtype=np.float32)
                )
            program.set_vec4(
                f"u_shadow_info[{index}]", (shadow.texel, shadow.spread, FAR, float(shadow.views))
            )

    def _render_shadows(
        self,
        planes: Sequence[Plane],
        view: CameraView,
        lighting: Lighting | None,
        size: int,
        meshes: Sequence[Mesh] = (),
    ) -> list[_ShadowView]:
        """影を落とす光ごとに、光から見た不透明な所の奥行きを描く"""
        if lighting is None:
            return []
        # 影の絵は光の並びの順に、入る数まで割り当てる 入らない光は影を落とさない
        planned: list[_ShadowView] = []
        for light in lighting.lights:
            if not light.shadow:
                continue
            wanted = _shadow_views(light, view.target, size)
            if len(planned) + len(wanted) > MAX_SHADOWS:
                break
            planned.extend(wanted)
        if not planned:
            return []
        if self._shadow_program is None:
            self._shadow_program = Program(_SHADOW_VERTEX, _SHADOW_FRAGMENT)
        program = self._shadow_program
        views: list[_ShadowView] = []
        GL.glEnable(GL.GL_DEPTH_TEST)
        GL.glDepthFunc(GL.GL_LESS)
        GL.glDepthMask(GL.GL_TRUE)
        GL.glDisable(GL.GL_BLEND)
        try:
            for index, shadow in enumerate(planned):
                framebuffer, _texture = self._shadow_target(index, size)
                views.append(shadow)
                GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, framebuffer)
                GL.glViewport(0, 0, size, size)
                GL.glClearDepth(1.0)
                GL.glClear(GL.GL_DEPTH_BUFFER_BIT)
                program.use()
                program.set_float("u_far", FAR)
                for plane in planes:
                    points = np.array(
                        [[*corner, 1.0] for corner in plane.corners], dtype=np.float64
                    )
                    clip = points @ shadow.matrix.T
                    program.set_vec4_array(
                        "u_clip", [(r[0], r[1], 0.0, r[3]) for r in clip.tolist()]
                    )
                    program.set_float_array("u_depth", [float(r[2]) for r in clip])
                    program.bind_texture("u_texture", plane.texture, unit=0)
                    self._quad.draw()
                if meshes:
                    self._mesh_shadows(meshes, shadow.matrix)
                    program.use()
        finally:
            GL.glDisable(GL.GL_DEPTH_TEST)
            GL.glEnable(GL.GL_BLEND)
            GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
        return views

    def _shadow_target(self, index: int, size: int) -> tuple[int, int]:
        while len(self._shadows) <= index:
            self._shadows.append((0, 0, 0))
        old_framebuffer, old_texture, made = self._shadows[index]
        if old_framebuffer and made == size:
            return old_framebuffer, old_texture
        # 新しい大きさの物を作って確かめてから、前の物を放して控えを替える 先に前の物を放すと、
        # 作れなかった後に前の品質へ戻した時、放した名前を返す（#653 の CodeRabbit）
        framebuffer, texture = _built_target(size, size)
        if old_framebuffer:
            GL.glDeleteFramebuffers(1, [old_framebuffer])
            GL.glDeleteTextures([old_texture])
        self._shadows[index] = (framebuffer, texture, size)
        return framebuffer, texture

    def _copy_depth(self) -> None:
        width, height = self._size
        GL.glBindFramebuffer(GL.GL_READ_FRAMEBUFFER, self._framebuffer)
        GL.glBindFramebuffer(GL.GL_DRAW_FRAMEBUFFER, self._copy_framebuffer)
        GL.glBlitFramebuffer(
            0, 0, width, height, 0, 0, width, height, GL.GL_DEPTH_BUFFER_BIT, GL.GL_NEAREST
        )
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, self._framebuffer)

    def _mesh_programs(self) -> tuple[Program, Program]:
        if self._mesh_program is None:
            self._mesh_program = Program(_MESH_VERTEX_SHADER, _FRAGMENT_SHADER)
        if self._mesh_shadow_program is None:
            self._mesh_shadow_program = Program(_MESH_SHADOW_VERTEX, _SHADOW_FRAGMENT)
        return self._mesh_program, self._mesh_shadow_program

    def _upload(self, meshes: Sequence[Mesh]) -> list[int]:
        """立体の頂点を GPU へ送る 返すのは立体ごとの置き場の番号"""
        slots: list[int] = []
        for index, mesh in enumerate(meshes):
            while len(self._mesh_buffers) <= index:
                self._mesh_buffers.append(_vertex_buffer())
            _vao, vbo, _ebo = self._mesh_buffers[index]
            data = np.ascontiguousarray(mesh.vertices, dtype=np.float32)
            GL.glBindBuffer(GL.GL_ARRAY_BUFFER, vbo)
            GL.glBufferData(
                GL.GL_ARRAY_BUFFER,
                max(data.nbytes, 4),
                data if data.size else None,
                GL.GL_STREAM_DRAW,
            )
            GL.glBindBuffer(GL.GL_ARRAY_BUFFER, 0)
            slots.append(index)
        return slots

    def _mesh_shadows(self, meshes: Sequence[Mesh], matrix: np.ndarray) -> None:
        """立体の不透明な所を、光から見た奥行きの絵へ描く"""
        program = self._mesh_programs()[1]
        program.use()
        program.set_float("u_far", FAR)
        _set_matrix(program, "u_shadow", matrix)
        for index, mesh in enumerate(meshes):
            vao, _vbo, _ebo = self._mesh_buffers[index]
            _set_matrix(program, "u_model", mesh.pose)
            GL.glBindVertexArray(vao)
            for texture, first, count, flip in mesh.parts:
                if count <= 0:
                    continue
                program.set_bool("u_flip_v", flip)
                program.bind_texture("u_texture", texture, unit=0)
                GL.glDrawArrays(GL.GL_TRIANGLES, first, count)
            GL.glBindVertexArray(0)

    def _draw_mesh(self, mesh: Mesh, slot: int, to_clip: np.ndarray, to_view: np.ndarray) -> None:
        program = self._mesh_programs()[0]
        program.use()
        _set_matrix(program, "u_model", mesh.pose)
        _set_matrix(program, "u_model_to_clip", to_clip @ np.asarray(mesh.pose, dtype=np.float64))
        program.set_vec4("u_depth_row", tuple(float(v) for v in to_view[2]))
        program.set_mat3("u_turn", mesh.turn().ravel().tolist())
        program.set_bool("u_cull", mesh.cull)
        program.set_bool("u_self_lit", mesh.self_lit)
        program.set_float("u_shininess", 2.0 ** (mesh.gloss / 100.0 * 12.0))
        program.set_float("u_specular", 1.1 * mesh.gloss / 70.0)
        vao, _vbo, ebo = self._mesh_buffers[slot]
        GL.glBindVertexArray(vao)
        runs = self._far_to_near(mesh, ebo, to_view) if self._back_to_front else None
        if runs is None:
            for texture, first, count, flip in mesh.parts:
                if count <= 0:
                    continue
                self._bind_part(program, texture, flip)
                GL.glDrawArrays(GL.GL_TRIANGLES, first, count)
        else:
            for part, start, count in runs:
                texture, _first, _count, flip = mesh.parts[part]
                self._bind_part(program, texture, flip)
                GL.glDrawElements(
                    GL.GL_TRIANGLES, count, GL.GL_UNSIGNED_INT, ctypes.c_void_p(start * 4)
                )
        GL.glBindVertexArray(0)

    @staticmethod
    def _bind_part(program: Program, texture: int, flip: bool) -> None:
        program.set_bool("u_flip_v", flip)
        GL.glActiveTexture(GL.GL_TEXTURE0)
        GL.glBindTexture(GL.GL_TEXTURE_2D, texture)
        program.set_int("u_texture", 0)

    @staticmethod
    def _far_to_near(
        mesh: Mesh, ebo: int, to_view: np.ndarray
    ) -> list[tuple[int, int, int]] | None:
        """半透明の 2 回目で、立体の三角形をカメラから奥の物から並べ直して ``ebo`` へ送る

        返すのは（絵の番号, 並びの始め, 頂点の数）の列 並べる物が 1 つ以下なら ``None``
        （送った順のまま描く） 材質ごとにまとめて描くと、同じモデルの中で奥の面を後の材質に
        書いた所だけ、奥の面が手前の面に重なる（#654 の Codex P2） 同じ奥行きの三角形は
        ファイルの順を保つ（並べ直しで前後が入れ替わって見えないように）
        """
        triangles = len(mesh.vertices) // 3
        part_of = np.full(triangles, -1, dtype=np.int64)
        for index, (_texture, first, count, _flip) in enumerate(mesh.parts):
            if count > 0:
                part_of[first // 3 : (first + count) // 3] = index
        drawn = np.flatnonzero(part_of >= 0)
        if drawn.size <= 1:
            return None
        local = mesh.vertices[: triangles * 3, :3].astype(np.float64)
        centres = local.reshape(triangles, 3, 3).mean(axis=1)
        # カメラから見た奥行き（大きいほど奥） 置き方を掛けてから奥行きの行と内積を取る
        row = np.asarray(to_view[2], dtype=np.float64) @ np.asarray(mesh.pose, dtype=np.float64)
        depth = centres[drawn] @ row[:3] + row[3]
        order = drawn[np.argsort(-depth, kind="stable")]
        indices = np.ascontiguousarray((order[:, None] * 3 + np.arange(3)).ravel(), dtype=np.uint32)
        # VAO を結んだまま送る 並びの置き場は VAO が覚えるので、描くときに結び直さずに済む
        GL.glBindBuffer(GL.GL_ELEMENT_ARRAY_BUFFER, ebo)
        GL.glBufferData(GL.GL_ELEMENT_ARRAY_BUFFER, indices.nbytes, indices, GL.GL_STREAM_DRAW)
        parts = part_of[order]
        cuts = np.flatnonzero(np.diff(parts)) + 1
        starts = np.concatenate(([0], cuts))
        ends = np.concatenate((cuts, [parts.size]))
        return [
            (int(parts[start]), int(start) * 3, int(end - start) * 3)
            for start, end in zip(starts, ends, strict=True)
        ]

    def _draw(self, plane: Plane, clip: np.ndarray, depth: np.ndarray) -> None:
        program = self._program
        program.use()
        program.set_vec4_array("u_clip", [tuple(float(v) for v in row) for row in clip])
        program.set_float_array("u_depth", [float(v) for v in depth])
        program.set_vec4_array("u_world", [(*corner, 1.0) for corner in plane.corners])
        program.set_vec4("u_normal", (*plane.normal(), 0.0))
        program.set_bool("u_cull", plane.cull)
        program.set_bool("u_self_lit", False)
        program.set_bool("u_shot", plane.shot)
        # 光沢度 0..100 を鋭さ 1..4096 へ 既定の 70 は 337 で、AviUtl2 の照り返しの広がり
        # （平行光源 50 の正面の板で、画面の中央から 100 画素で 0.37 170 画素で 0.19）に合う
        program.set_float("u_shininess", 2.0 ** (plane.gloss / 100.0 * 12.0))
        # 照り返しの強さも光沢度に比べる 光沢度 0 の板は拡散の光だけになった（AviUtl2）
        program.set_float("u_specular", 1.1 * plane.gloss / 70.0)
        GL.glActiveTexture(GL.GL_TEXTURE0)
        GL.glBindTexture(GL.GL_TEXTURE_2D, plane.texture)
        program.set_int("u_texture", 0)
        self._quad.draw()

    def _release_targets(self) -> None:
        for framebuffer in (self._framebuffer, self._copy_framebuffer, self._soft_framebuffer):
            if framebuffer:
                GL.glDeleteFramebuffers(1, [framebuffer])
        for texture in (self._depth, self._copy, self._glow, self._soft, self._soft_shot):
            if texture:
                GL.glDeleteTextures([texture])
        self._framebuffer = self._copy_framebuffer = self._soft_framebuffer = 0
        self._depth = self._copy = self._glow = self._soft = self._soft_shot = 0
        self._glow_attached = False
        self._size = (0, 0)
        self._color = 0

    def release(self) -> None:
        self._release_targets()
        for framebuffer, texture, _size in self._shadows:
            if framebuffer:
                GL.glDeleteFramebuffers(1, [framebuffer])
                GL.glDeleteTextures([texture])
        self._shadows.clear()
        if self._shadow_program is not None:
            self._shadow_program.release()
            self._shadow_program = None
        for vao, vbo, ebo in self._mesh_buffers:
            GL.glDeleteVertexArrays(1, [vao])
            GL.glDeleteBuffers(2, [vbo, ebo])
        self._mesh_buffers.clear()
        for mesh_program in (self._mesh_program, self._mesh_shadow_program):
            if mesh_program is not None:
                mesh_program.release()
        self._mesh_program = self._mesh_shadow_program = None
        self._program.release()
        self._quad.release()


def _vertex_buffer() -> tuple[int, int, int]:
    """立体の頂点の置き場（VAO と VBO と EBO） 並びは位置 3・面の向き 3・絵の位置 2・色 4 の f32

    EBO は半透明の 2 回目で三角形を奥から描く並び（:meth:`DepthScene._far_to_near`）
    """
    vao = int(GL.glGenVertexArrays(1))
    vbo = int(GL.glGenBuffers(1))
    ebo = int(GL.glGenBuffers(1))
    GL.glBindVertexArray(vao)
    GL.glBindBuffer(GL.GL_ELEMENT_ARRAY_BUFFER, ebo)
    GL.glBindBuffer(GL.GL_ARRAY_BUFFER, vbo)
    stride = MESH_STRIDE * 4
    for location, (size, offset) in enumerate(((3, 0), (3, 3), (2, 6), (4, 8))):
        GL.glEnableVertexAttribArray(location)
        GL.glVertexAttribPointer(
            location, size, GL.GL_FLOAT, GL.GL_FALSE, stride, ctypes.c_void_p(offset * 4)
        )
    GL.glBindVertexArray(0)
    GL.glBindBuffer(GL.GL_ARRAY_BUFFER, 0)
    return vao, vbo, ebo


def _set_matrix(program: Program, name: str, matrix: np.ndarray) -> None:
    location = program.location(name)
    if location >= 0:
        GL.glUniformMatrix4fv(location, 1, GL.GL_TRUE, np.asarray(matrix, dtype=np.float32))


def _color_texture(width: int, height: int) -> int:
    """浮動小数の色の絵 ブルームの元は 1 を超えないが、縮めて読むので線形で拾う"""
    texture = int(GL.glGenTextures(1))
    GL.glBindTexture(GL.GL_TEXTURE_2D, texture)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MIN_FILTER, GL.GL_LINEAR)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MAG_FILTER, GL.GL_LINEAR)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_S, GL.GL_CLAMP_TO_EDGE)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_T, GL.GL_CLAMP_TO_EDGE)
    GL.glTexImage2D(
        GL.GL_TEXTURE_2D, 0, GL.GL_RGBA16F, width, height, 0, GL.GL_RGBA, GL.GL_FLOAT, None
    )
    GL.glBindTexture(GL.GL_TEXTURE_2D, 0)
    return texture


def _depth_texture(width: int, height: int) -> int:
    texture = int(GL.glGenTextures(1))
    GL.glBindTexture(GL.GL_TEXTURE_2D, texture)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MIN_FILTER, GL.GL_NEAREST)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MAG_FILTER, GL.GL_NEAREST)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_S, GL.GL_CLAMP_TO_EDGE)
    GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_WRAP_T, GL.GL_CLAMP_TO_EDGE)
    GL.glTexImage2D(
        GL.GL_TEXTURE_2D,
        0,
        GL.GL_DEPTH_COMPONENT32F,
        width,
        height,
        0,
        GL.GL_DEPTH_COMPONENT,
        GL.GL_FLOAT,
        None,
    )
    GL.glBindTexture(GL.GL_TEXTURE_2D, 0)
    return texture


def _built_target(width: int, height: int, *, color: int = 0) -> tuple[int, int]:
    """奥行きの絵を結んだ描画先を作り、完成を確かめて (描画先, 奥行きの絵) を返す

    ``color`` を渡せば色の書き先にも結ぶ（渡さなければ色を書かない） 完成しなければ作った物を
    放してから上げる 放さないと、描画器の控えに入らず :meth:`DepthScene.release` でも放せない
    """
    texture = _depth_texture(width, height)
    framebuffer = int(GL.glGenFramebuffers(1))
    GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, framebuffer)
    try:
        if color:
            GL.glFramebufferTexture2D(
                GL.GL_FRAMEBUFFER, GL.GL_COLOR_ATTACHMENT0, GL.GL_TEXTURE_2D, color, 0
            )
        GL.glFramebufferTexture2D(
            GL.GL_FRAMEBUFFER, GL.GL_DEPTH_ATTACHMENT, GL.GL_TEXTURE_2D, texture, 0
        )
        if not color:
            GL.glDrawBuffer(GL.GL_NONE)
            GL.glReadBuffer(GL.GL_NONE)
        _check_complete()
    except BaseException:
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
        GL.glDeleteFramebuffers(1, [framebuffer])
        GL.glDeleteTextures([texture])
        raise
    GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
    return framebuffer, texture


def _check_complete() -> None:
    status = GL.glCheckFramebufferStatus(GL.GL_FRAMEBUFFER)
    if status != GL.GL_FRAMEBUFFER_COMPLETE:
        raise ShaderError(f"奥行きの描画先を構成できない: 0x{status:x}")
