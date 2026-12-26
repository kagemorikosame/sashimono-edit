"""カメラ制御（#592）で撮った絵に後から掛ける物 深度ぼけとライトブルーム

どちらもカメラの絵 1 枚に掛ける 板ごとに掛けると、板の外へにじんだ所が奥の板に
隠れたり、手前の板の縁でぼけが切れたりする

深度ぼけ（AviUtl2 のカメラ制御の「深度ぼけ」）

- ぼけの半径は ``深度ぼけ × 3.66 × |奥行き - 焦点の奥行き| / 奥行き``（画素） 焦点は目標
  AviUtl2 で深度ぼけ 10 のとき、焦点から 500 奥の板（カメラから 1524）の縁が 12 画素、
  焦点を 500 奥へ置いて手前の板（1024）が 17 画素ぼけた 2 つとも同じ係数に乗る
- 散らばる円を集める形で描く 画素ごとに周りを渦の並びで拾い、拾った点の円がここまで
  届くときだけ足す 届く点の割合がそのまま濃さになるので、ぼけた物の外の透明な所にも
  薄くにじむ 手前のくっきりした物の上へ、奥のぼけた物はにじませない
- 拾う円は 4 倍ずつ狭まる輪に分ける 画面の中の一番大きい半径だけで散らすと、小さくぼけた物を
  拾えない ぼけた物の輪郭の内側は、何も無い所から届いた割合だけ薄くする 届いた重みが 1 を
  超えたら色と透明度をまとめて割る（#653 の CodeRabbit）

ライトブルーム

- にじませるのは光を当てて明るさが 1 を超えた分（:mod:`~sashimono.engine.gpu.scene3d` が
  板を描くときに別の絵へ書く） AviUtl2 では光源の無い白い板・光沢度 0 の板・灰色や赤の
  板はにじまず、照り返しで白く飛んだ所だけがにじんだ
- にじみは幅の違う 3 段の重ね 拡散が広いほど全体も強い（拡散 0 ではにじまない）
- 足すのは色だけ 透明度は「上に重ねる」形で 1 を超えないようにする 透明度まで足すと
  1 を超えた透明度が残り、後で不透明度を下げても薄くならない
  AviUtl2 はにじんだ所の透明度を逆に下げる（不透明な背景の上で 1 − にじみ） 透明度が
  崩れて後の合成が効かなくなるので、ここは写さない
"""

from __future__ import annotations

import math

from OpenGL import GL

from sashimono.engine.gpu.glutil import Framebuffer, Program, ScreenQuad

__all__ = ["DEPTH_BLUR_SCALE", "SceneFinish", "blur_reach"]

#: 深度ぼけの係数（640x360 の AviUtl2 で測った 1 あたりの画素）
DEPTH_BLUR_SCALE = 3.66

_VERTEX = """
#version 430 core
layout(location = 0) in vec2 a_position;
out vec2 v_uv;
void main() {
    gl_Position = vec4(a_position, 0.0, 1.0);
    v_uv = a_position * 0.5 + 0.5;
}
"""

_DEPTH_BLUR = """
#version 430 core
in vec2 v_uv;
out vec4 frag_color;
uniform sampler2D u_color;
uniform sampler2D u_depth;
// 撮り終えた絵の板の所の印（赤が 1） 撮った時にぼけは掛かっているので、その画素は広げない
uniform sampler2D u_shot;
uniform bool u_has_shot;
// 奥行き（0..1）に掛けて画素へ戻す数
uniform float u_far;
uniform float u_focus;
// ぼけの半径の係数（画素） 0 なら掛けない
uniform float u_strength;
uniform float u_radius;
uniform int u_samples;

// ぼけの半径は拾う半径（u_radius 最大 256 画素 blur_reach）で抑える 抑えないと、強いぼけで
// 自分の円が拾う範囲より大きくなり、届く重みがわずかで足りない分を元の画素で埋め、元の画素が
// 99% 残って輪郭がくっきり戻る（#653 の Codex）
float coc(float depth) {
    if (depth >= 1.0) return 0.0;
    float z = max(depth * u_far, 1.0);
    return min(u_strength * abs(z - u_focus) / z, u_radius);
}

// 前後は奥行きのまま決め、撮った絵の板の所だけ半径を 0 にする
float coc_at(vec2 uv, float depth) {
    if (u_has_shot && texture(u_shot, uv).r > 0.5) return 0.0;
    return coc(depth);
}

void main() {
    vec2 size = vec2(textureSize(u_color, 0));
    vec4 centre = texture(u_color, v_uv);
    float depth = texture(u_depth, v_uv).r;
    float own = coc_at(v_uv, depth);
    vec4 total = vec4(0.0);
    float weight = 0.0;
    // 何も無い所（奥行き 1）から届いた割合 ぼけた物の輪郭の内側では、外の透明な所の分だけ
    // 薄くする 元の画素で埋めると、輪郭の内側の透明度が 1 のまま残って段差になる
    float empty = 0.0;
    // 周りが自分と同じ物だけなら届く重み 拾う点がまばらでも、ぼけた物の中が薄くならないよう
    // これを 1 として割る
    float expected = 0.0;
    // 円を 4 倍ずつ狭まる輪に分けて拾う 1 つの渦だけだと、画面の中で一番大きい半径に合わせた
    // 最初の点が中心から遠く（半径 256 で 14 画素）、小さくぼけた物の点をどれも拾えずぼけが消える
    int rings = max(1, int(ceil(log(max(u_radius, 1.0)) / log(4.0))));
    rings = min(rings, max(u_samples / 8, 1));
    int per = max(u_samples / rings, 1);
    for (int i = 0; i < per * rings; ++i) {
        int ring = i / per;
        float outer = u_radius / pow(4.0, float(ring));
        float inner = ring == rings - 1 ? 0.0 : outer * 0.25;
        float band = outer * outer - inner * inner;
        // 輪の中に偏りなく散らばる渦の並び（黄金角） 1 点が受け持つ広さは輪ごとに違う
        float r = sqrt(inner * inner + band * (float(i - ring * per) + 0.5) / float(per));
        float area = band / float(per);
        if (own >= r) expected += min(area / (own * own), 1.0);
        float a = float(i) * 2.39996323;
        vec2 offset = vec2(cos(a), sin(a)) * r;
        vec2 uv = v_uv + offset / size;
        float other_depth = texture(u_depth, uv).r;
        if (other_depth >= 1.0) {
            if (own >= r && own >= 0.5) empty += min(area / (own * own), 1.0);
            continue;
        }
        float spread = coc_at(uv, other_depth);
        if (spread < r || spread < 0.5) continue;
        // 奥でぼけた物は、手前でくっきりした物の上へにじませない
        if (other_depth > depth + 1e-6 && own < r) continue;
        float w = min(area / (spread * spread), 1.0);
        total += texture(u_color, uv) * w;
        weight += w;
    }
    float reached = weight + empty;
    // 自分の円に点がほとんど入らない（くっきりした所 小さくぼけた所）なら 1 を基準にする
    float whole = expected >= 0.5 ? expected : 1.0;
    // 足りない分は元の画素で埋める（透明な所へのにじみは残す） 重なって基準を超えたら色と
    // 透明度をまとめて割る 足したままだと不透明な面の中で透明度が 1 を超えて後の合成へ渡る
    frag_color = (total + centre * max(whole - reached, 0.0)) / max(whole, reached);
}
"""

_DOWN = """
#version 430 core
in vec2 v_uv;
out vec4 frag_color;
uniform sampler2D u_texture;
// 元の絵の 1 画素
uniform vec2 u_step;
void main() {
    // 縮めた 1 画素が覆う 4x4 を、双線形の 4 点で平均する 1 点で拾うと細い光を取りこぼす
    frag_color = 0.25 * (texture(u_texture, v_uv + u_step * vec2(-1.0, -1.0))
        + texture(u_texture, v_uv + u_step * vec2(1.0, -1.0))
        + texture(u_texture, v_uv + u_step * vec2(-1.0, 1.0))
        + texture(u_texture, v_uv + u_step * vec2(1.0, 1.0)));
}
"""

_GAUSS = """
#version 430 core
in vec2 v_uv;
out vec4 frag_color;
uniform sampler2D u_texture;
uniform vec2 u_step;
uniform float u_sigma;
void main() {
    int reach = int(ceil(u_sigma * 3.0));
    vec4 total = vec4(0.0);
    float weight = 0.0;
    for (int i = -reach; i <= reach; ++i) {
        float w = exp(-0.5 * float(i * i) / (u_sigma * u_sigma));
        total += texture(u_texture, v_uv + u_step * float(i)) * w;
        weight += w;
    }
    frag_color = total / weight;
}
"""

_ADD = """
#version 430 core
in vec2 v_uv;
out vec4 frag_color;
uniform sampler2D u_source;
uniform sampler2D u_glow0;
uniform sampler2D u_glow1;
uniform sampler2D u_glow2;
uniform vec4 u_weights;
uniform float u_strength;
uniform float u_cover;
// キャンバスがリニアの値を持つか 光と同じく sRGB の値に足す
uniform bool u_linear;

vec3 encode(vec3 c) {
    c = max(c, 0.0);
    return mix(c * 12.92, 1.055 * pow(c, vec3(1.0 / 2.4)) - 0.055, step(0.0031308, c));
}
vec3 decode(vec3 c) {
    c = max(c, 0.0);
    return mix(c / 12.92, pow((c + 0.055) / 1.055, vec3(2.4)), step(0.04045, c));
}

void main() {
    vec4 c = texture(u_source, v_uv);
    vec3 glow = (texture(u_glow0, v_uv).rgb * u_weights.x
        + texture(u_glow1, v_uv).rgb * u_weights.y
        + texture(u_glow2, v_uv).rgb * u_weights.z) * u_strength;
    vec3 straight = c.a > 0.0 ? c.rgb / c.a : vec3(0.0);
    if (u_linear) straight = encode(straight);
    // にじみは光なので色に足す（下の物にも足し算で重なる） 透明度はにじみを上に重ねた形に
    // して 1 を超えさせない 透明な所のにじみの透明度は AviUtl2 の透明のままの書き出しに
    // 合わせて色の u_cover 倍（白い板の外で色 0.48 に透明度 0.26）
    float cover = clamp(max(max(glow.r, glow.g), glow.b) * u_cover, 0.0, 1.0);
    float alpha = c.a + cover * (1.0 - c.a);
    vec3 color = straight * c.a + glow;
    if (u_linear && alpha > 0.0) color = decode(color / alpha) * alpha;
    frag_color = vec4(color, alpha);
}
"""

#: ぶれを小さい絵で求めるときの縮め方 広いにじみは細かさが要らない
_BLOOM_DOWN = 4

#: にじみ 3 段の幅（拡散に対する割合）と重み
#: AviUtl2 に平行光源の明るさ（20〜100）・強さ（25〜200）・拡散（100〜800）・板の大きさを
#: 変えて描かせ、黒い背景の上の板の外のにじみに当てはめた
_BLOOM_WIDTHS = (0.077, 0.235, 0.332)
_BLOOM_WEIGHTS = (2.19, 1.17, 0.667)
#: にじみの透明度（色に対する割合）
_BLOOM_COVER = 0.53
#: 拡散が広いほど全体も強い（拡散 400 を 1 とした拡散の何乗か）
_BLOOM_SPREAD_POWER = 0.96


class SceneFinish:
    """深度ぼけとライトブルームを掛ける係 使うまで GL の物を作らない"""

    def __init__(self) -> None:
        self._quad: ScreenQuad | None = None
        self._programs: dict[str, Program] = {}
        self._copy: Framebuffer | None = None
        self._small: list[Framebuffer] = []

    def _program(self, name: str, source: str) -> Program:
        program = self._programs.get(name)
        if program is None:
            program = Program(_VERTEX, source)
            self._programs[name] = program
        return program

    def _screen(self) -> ScreenQuad:
        if self._quad is None:
            self._quad = ScreenQuad()
        return self._quad

    def _copy_of(self, canvas: Framebuffer) -> Framebuffer:
        if self._copy is None:
            self._copy = Framebuffer(canvas.width, canvas.height)
        self._copy.resize(canvas.width, canvas.height)
        GL.glBindFramebuffer(GL.GL_READ_FRAMEBUFFER, canvas.handle)
        GL.glBindFramebuffer(GL.GL_DRAW_FRAMEBUFFER, self._copy.handle)
        GL.glBlitFramebuffer(
            0,
            0,
            canvas.width,
            canvas.height,
            0,
            0,
            canvas.width,
            canvas.height,
            GL.GL_COLOR_BUFFER_BIT,
            GL.GL_NEAREST,
        )
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)
        return self._copy

    def depth_blur(
        self,
        canvas: Framebuffer,
        depth: int,
        *,
        far: float,
        focus: float,
        strength: float,
        radius: float,
        samples: int,
        shot: int = 0,
    ) -> None:
        """``canvas`` の絵を奥行き（``depth`` 0..1 の奥行きの絵）でぼかす

        ``shot`` は撮り終えた絵の板の所の印の絵（赤が 1 0 なら無い） 印の所は広げない
        """
        if strength <= 0.0 or radius < 0.5:
            return
        source = self._copy_of(canvas)
        program = self._program("depth", _DEPTH_BLUR)
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, canvas.handle)
        GL.glViewport(0, 0, canvas.width, canvas.height)
        GL.glDisable(GL.GL_BLEND)
        program.use()
        program.bind_texture("u_color", source.color, unit=0)
        program.bind_texture("u_depth", depth, unit=1)
        # 結ばない口は実装によって読めないので、印が無い時も何かを結び、使わない印を立てる
        program.bind_texture("u_shot", shot or depth, unit=2)
        program.set_bool("u_has_shot", bool(shot))
        program.set_float("u_far", far)
        program.set_float("u_focus", focus)
        program.set_float("u_strength", strength)
        program.set_float("u_radius", radius)
        program.set_int("u_samples", samples)
        self._screen().draw()
        GL.glActiveTexture(GL.GL_TEXTURE0)
        GL.glEnable(GL.GL_BLEND)
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)

    def bloom(
        self,
        canvas: Framebuffer,
        glow: int,
        *,
        strength: float,
        spread: float,
        scale: float,
        linear: bool = False,
    ) -> None:
        """``glow``（光が 1 を超えた分の絵）をにじませて ``canvas`` へ足す

        ``scale`` は合成の画素 / 画面の画素 ``linear`` は ``canvas`` がリニアの値を持つか
        """
        if strength <= 0.0 or spread <= 0.0:
            return
        width = max(1, canvas.width // _BLOOM_DOWN)
        height = max(1, canvas.height // _BLOOM_DOWN)
        source = self._copy_of(canvas)
        while len(self._small) < 5:
            self._small.append(Framebuffer(1, 1))
        for buffer in self._small:
            buffer.resize(width, height)
        bright, swap, *glows = self._small
        GL.glDisable(GL.GL_BLEND)
        down = self._program("down", _DOWN)
        self._pass(
            down,
            bright,
            {"u_texture": glow},
            step=(1.0 / canvas.width, 1.0 / canvas.height),
        )
        pixels = spread * scale / _BLOOM_DOWN
        gauss = self._program("gauss", _GAUSS)
        for target, part in zip(glows, _BLOOM_WIDTHS, strict=True):
            sigma = min(max(pixels * part, 0.5), 64.0)
            self._pass(
                gauss,
                swap,
                {"u_texture": bright.color},
                floats={"u_sigma": sigma},
                step=(1.0 / width, 0.0),
            )
            self._pass(
                gauss,
                target,
                {"u_texture": swap.color},
                floats={"u_sigma": sigma},
                step=(0.0, 1.0 / height),
            )
        add = self._program("add", _ADD)
        add.use()
        add.set_vec4("u_weights", (*_BLOOM_WEIGHTS, 0.0))
        add.set_bool("u_linear", linear)
        add.set_float("u_cover", _BLOOM_COVER)
        # 元の絵の写しと合わせて書き直すので、混ぜずに置く
        self._pass(
            add,
            canvas,
            {
                "u_source": source.color,
                "u_glow0": glows[0].color,
                "u_glow1": glows[1].color,
                "u_glow2": glows[2].color,
            },
            floats={"u_strength": strength * (spread / 400.0) ** _BLOOM_SPREAD_POWER},
        )
        GL.glEnable(GL.GL_BLEND)

    def _pass(
        self,
        program: Program,
        target: Framebuffer,
        textures: dict[str, int],
        *,
        floats: dict[str, float] | None = None,
        step: tuple[float, float] | None = None,
    ) -> None:
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, target.handle)
        GL.glViewport(0, 0, target.width, target.height)
        program.use()
        for unit, (name, handle) in enumerate(textures.items()):
            program.bind_texture(name, handle, unit=unit)
            GL.glBindTexture(GL.GL_TEXTURE_2D, handle)
            GL.glTexParameteri(GL.GL_TEXTURE_2D, GL.GL_TEXTURE_MIN_FILTER, GL.GL_LINEAR)
        for name, value in (floats or {}).items():
            program.set_float(name, value)
        if step is not None:
            program.set_vec2("u_step", step)
        self._screen().draw()
        GL.glActiveTexture(GL.GL_TEXTURE0)
        GL.glBindFramebuffer(GL.GL_FRAMEBUFFER, 0)

    def release(self) -> None:
        for program in self._programs.values():
            program.release()
        self._programs.clear()
        if self._copy is not None:
            self._copy.release()
            self._copy = None
        for buffer in self._small:
            buffer.release()
        self._small.clear()
        if self._quad is not None:
            self._quad.release()
            self._quad = None


def blur_reach(strength: float, focus: float, depths: list[float]) -> float:
    """板の奥行きの並びから、深度ぼけの半径の最大（画素）"""
    reach = 0.0
    for depth in depths:
        z = max(depth, 1.0)
        reach = max(reach, strength * abs(z - focus) / z)
    return min(reach, 256.0) if math.isfinite(reach) else 0.0
